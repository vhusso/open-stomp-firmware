#!/usr/bin/env python3
"""Convert drum samples (WAV/FLAC, a folder, or a Hydrogen .h2drumkit) into an Open Stomp .oskit file.

    kit2os.py --kick k.wav --snare s.wav --hat h.wav --ohat oh.wav --rim r.wav -o kit.oskit [--name "Acoustic"]
    kit2os.py path/to/folder/ -o kit.oskit
    kit2os.py kit.h2drumkit -o kit.oskit

Format (.oskit v1, little-endian, see firmware/dsp/drums.h):
    Header (64 bytes):
        magic[4]        "OSKT"
        version         uint32 = 1
        sample_rate     uint32 = 48000
        voices          uint32 = 5 (kick, snare, closed hat, open hat, rim)
        total_samples   uint32 (<= 65536, 128 KiB of int16 PCM in SDRAM)
        flags           uint32 = 0
        name[32]        UTF-8/ASCII NUL-padded display name
        reserved[2]     uint32 = 0, 0
    Voice table (5 x 16 = 80 bytes):
        offset          uint32 (sample index in pcm[])
        length          uint32 (sample count; 0 = silent)
        gain            float32 (linear mix gain before drums.c MIX)
        choke_mask      uint32 (bitmask of voices choked on trigger; closed hat chokes open hat)
    PCM payload (total_samples x 2 bytes):
        pcm[]           int16 mono 48 kHz

Pure Python stdlib handles any WAV file (8/16/24/32-bit PCM, 32/64-bit float, any sample rate).
If `soundfile` is installed, FLAC/OGG/AIFF inputs are also supported.
"""
import argparse
import io
import math
import struct
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

try:
    import soundfile as _sf
except ImportError:
    _sf = None

FS = 48000
VOICES = ("kick", "snare", "hat", "ohat", "rim")
DEFAULT_MAX_SAMPLES = 65400                              # fits 32 flash pool sectors / rx_buf (130,944 <= 131,008 B)
DEFAULT_CAPS_MS = (280.0, 300.0, 110.0, 550.0, 110.0)   # total 1350 ms = 64800 samples < 65400
DEFAULT_GAINS = (1.10, 1.05, 0.72, 0.68, 0.95)
DEFAULT_CHOKES = (0, 0, 1 << 3, 0, 0)                    # DR_HAT (2) chokes DR_OHAT (3)


def read_wav_bytes(data: bytes):
    """Return (mono float list in [-1, 1], sample_rate) from raw WAV bytes."""
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a WAV file")
    pos, fmt, raw = 12, None, None
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack_from("<I", data, pos + 4)[0]
        body = data[pos + 8:pos + 8 + size]
        if cid == b"fmt ":
            fmt = body
        elif cid == b"data":
            raw = body
        pos += 8 + size + (size & 1)
    if fmt is None or raw is None:
        raise ValueError("WAV without fmt/data")
    if len(fmt) < 16:
        raise ValueError("truncated WAV fmt chunk")
    tag, ch, sr, _, align, bits = struct.unpack_from("<HHIIHH", fmt)
    if tag == 0xFFFE and len(fmt) >= 26:
        tag = struct.unpack_from("<H", fmt, 24)[0]
    if ch < 1 or sr <= 0 or bits not in (8, 16, 24, 32, 64) or align < ch * (bits // 8):
        raise ValueError("bad WAV header")
    n = len(raw) // align
    w = bits // 8
    out = []
    inv_ch = 1.0 / ch
    for i in range(n):
        acc = 0.0
        base = i * align
        for c in range(ch):
            b = raw[base + c * w:base + (c + 1) * w]
            if tag == 1 and bits == 16:
                v = struct.unpack("<h", b)[0] / 32768.0
            elif tag == 1 and bits == 24:
                v = int.from_bytes(b, "little", signed=True) / 8388608.0
            elif tag == 1 and bits == 32:
                v = struct.unpack("<i", b)[0] / 2147483648.0
            elif tag == 1 and bits == 8:
                v = (b[0] - 128) / 128.0
            elif tag == 3 and bits == 32:
                v = struct.unpack("<f", b)[0]
            elif tag == 3 and bits == 64:
                v = struct.unpack("<d", b)[0]
            else:
                raise ValueError(f"unsupported WAV format (tag {tag}, {bits} bit)")
            if not math.isfinite(v):
                raise ValueError("WAV contains non-finite samples")
            acc += v
        out.append(acc * inv_ch)
    if not out:
        raise ValueError("empty WAV")
    return out, sr


def read_audio_bytes(data: bytes, name: str = ""):
    """Read WAV (pure Python) or FLAC/OGG/AIFF (via soundfile if installed)."""
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return read_wav_bytes(data)
    if _sf is not None:
        arr, sr = _sf.read(io.BytesIO(data), dtype="float64", always_2d=True)
        mono = (arr.mean(axis=1)).tolist()
        if not mono:
            raise ValueError(f"empty audio: {name}")
        return mono, int(sr)
    raise ValueError(f"unsupported audio format for {name or 'input'} (install soundfile for FLAC/OGG)")


def resample(x, sr_in, sr_out=FS, half_taps=24):
    """Windowed-sinc (Blackman) resampling."""
    if sr_in == sr_out:
        return list(x)
    ratio = sr_out / sr_in
    cutoff = min(1.0, ratio)
    n_out = int(math.ceil(len(x) * ratio))
    width = half_taps / cutoff
    iwidth = int(width)
    y = [0.0] * n_out
    nx = len(x)
    for j in range(n_out):
        t = j / ratio
        c = int(math.floor(t))
        acc = 0.0
        lo = max(0, c - iwidth + 1)
        hi = min(nx, c + iwidth + 1)
        for k in range(lo, hi):
            d = t - k
            if abs(d) >= width:
                continue
            s = cutoff * (math.sin(math.pi * cutoff * d) / (math.pi * cutoff * d) if d else 1.0)
            win = 0.42 + 0.5 * math.cos(math.pi * d / width) + 0.08 * math.cos(2.0 * math.pi * d / width)
            acc += x[k] * s * win
        y[j] = acc
    return y


def process_voice(samples, sr_in, max_samples, drive=1.35):
    """Trim roughly before resampling for speed, then DC-filter, fine-trim, fade, saturate, and quantize."""
    # Pre-trim leading silence and cap input before windowed-sinc resampling (10x faster on long 44.1 kHz files)
    raw = list(samples)
    raw_peak = max((abs(v) for v in raw), default=0.0)
    if raw_peak < 1e-7:
        raise ValueError("sample is silent")
    pre_on = next((i for i, v in enumerate(raw) if abs(v) >= raw_peak * 0.002), 0)
    pad = max(64, int(0.005 * sr_in))
    pre_start = max(0, pre_on - pad)
    pre_limit = int(math.ceil((max_samples + 2048) * sr_in / float(FS)))
    raw = raw[pre_start:pre_start + pre_limit]

    x = resample(raw, sr_in, FS)
    # 1-pole DC blocker (~15 Hz at 48 kHz)
    a = 0.998
    px = 0.0
    py = 0.0
    for i, s in enumerate(x):
        py = a * (py + s - px)
        px = s
        x[i] = py

    peak = max((abs(v) for v in x), default=0.0)
    if peak < 1e-7:
        raise ValueError("sample is silent")

    # Trim leading silence (first sample >= -46 dB of peak, 8-sample pre-roll)
    on_th = peak * 0.005
    on = next((i for i, v in enumerate(x) if abs(v) >= on_th), 0)
    start = max(0, on - 8)
    x = x[start:]

    # Trim trailing silence (last sample >= -52 dB of peak)
    off_th = peak * 0.0025
    end = len(x)
    while end > 1 and abs(x[end - 1]) < off_th:
        end -= 1
    x = x[:max(1, end)]

    # Cap length with smooth raised-cosine fade-out
    if len(x) > max_samples:
        x = x[:max_samples]
        fade = min(int(0.015 * FS), len(x) // 4)   # up to 15 ms fade-out
        for i in range(fade):
            w = 0.5 * (1.0 + math.cos(math.pi * (i + 1) / (fade + 1)))
            x[len(x) - fade + i] *= w
    else:
        fade = min(int(0.004 * FS), len(x) // 4)   # 4 ms tail taper so end hits 0
        for i in range(fade):
            w = 0.5 * (1.0 + math.cos(math.pi * (i + 1) / (fade + 1)))
            x[len(x) - fade + i] *= w

    # Short linear ramp-in so sample 0 is exact 0 (zero click), without wiping ultra-short impulses
    ramp = min(8, len(x) // 2)
    for i in range(ramp):
        x[i] *= i / float(ramp)

    # Normalize to full scale, optional subtle transient soft-saturation so acoustic drums match Synth loudness
    peak = max((abs(v) for v in x), default=0.0)
    if peak < 1e-7:
        raise ValueError("sample became silent after trimming/ramping")
    inv = 1.0 / peak
    if drive > 0.0:
        norm = 1.0 / math.tanh(drive)
        x = [math.tanh(v * inv * drive) * norm for v in x]
    else:
        x = [v * inv for v in x]

    pcm = [max(-32767, min(32767, int(round(v * 32112.0)))) for v in x]   # -0.18 dBFS headroom
    return pcm


def _match_voice_name(name: str):
    """Heuristically map a filename or Hydrogen instrument name to a voice index, or None."""
    s = name.lower()
    is_hat = any(k in s for k in ("hat", "hihat", "hi-hat", "hi_hat", "hh", "ohh", "chh"))
    if any(k in s for k in ("ohat", "ohh", "openhat", "open_hat", "open-hat", "open hat", "hat_open", "hh_open")) or (
            is_hat and "open" in s):
        return 3
    if is_hat:
        return 2
    if any(k in s for k in ("kick", "bassdrum", "bd", "bass_drum", "bass drum")):
        return 0
    if any(k in s for k in ("rim", "stick", "sidestick", "crossstick", "clave", "click")):
        return 4
    if any(k in s for k in ("snare", "sd", "snr")):
        return 1
    return None


def _local_tag(elem):
    return elem.tag.rsplit("}", 1)[-1]


def _child_text(elem, tag):
    for ch in elem:
        if _local_tag(ch) == tag and ch.text:
            return ch.text.strip()
    return None


def _find_all_local(elem, tag):
    return [e for e in elem.iter() if _local_tag(e) == tag]


def load_from_folder(folder: Path):
    """Find the 5 voice files inside a folder."""
    audio_exts = {".wav", ".flac", ".ogg", ".aiff", ".aif"}
    found = {}
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.suffix.lower() not in audio_exts:
            continue
        idx = _match_voice_name(p.stem)
        if idx is not None and idx not in found:
            found[idx] = (p.name, p.read_bytes())
    return found


def load_from_h2drumkit(path: Path):
    """Extract the 5 voices from a Hydrogen .h2drumkit (tar.gz/tar/zip)."""
    members = {}
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist():
                    if not info.is_dir():
                        members[info.filename.replace("\\", "/")] = zf.read(info.filename)
        else:
            with tarfile.open(path, "r:*") as tf:
                for m in tf.getmembers():
                    if m.isfile():
                        f = tf.extractfile(m)
                        if f is not None:
                            members[m.name.replace("\\", "/")] = f.read()
    except (tarfile.TarError, zipfile.BadZipFile, OSError) as exc:
        raise ValueError(f"cannot open archive {path}: {exc}") from exc

    xml_key = next((k for k in members if Path(k).name == "drumkit.xml"), None)
    found = {}
    kit_name = path.stem
    if xml_key is not None:
        base_dir = str(Path(xml_key).parent)
        try:
            root = ET.fromstring(members[xml_key])
        except ET.ParseError as exc:
            raise ValueError(f"invalid drumkit.xml in {path}: {exc}") from exc
        nm = _child_text(root, "name")
        if nm:
            kit_name = nm
        for inst in _find_all_local(root, "instrument"):
            iname = _child_text(inst, "name") or ""
            idx = _match_voice_name(iname)
            if idx is None or idx in found:
                continue
            # Prefer first component (close mic) when Hydrogen 1.x instrumentComponents exist
            comps = _find_all_local(inst, "instrumentComponent")
            scope = comps[0] if comps else inst
            layers = _find_all_local(scope, "layer")
            chosen_fn = None
            if layers:
                def _layer_max(el):
                    try:
                        return float(_child_text(el, "max") or 1.0)
                    except ValueError:
                        return 1.0
                layers_sorted = sorted(layers, key=_layer_max)
                chosen = layers_sorted[min(len(layers_sorted) - 1, int(len(layers_sorted) * 0.75))]
                chosen_fn = _child_text(chosen, "filename")
            else:
                chosen_fn = _child_text(inst, "filename")
            if not chosen_fn:
                continue
            cand = chosen_fn.replace("\\", "/").lstrip("./")
            key = next((k for k in members if k.endswith("/" + cand) or k == cand or
                        (base_dir != "." and k == f"{base_dir}/{cand}")), None)
            if key is not None:
                found[idx] = (Path(key).name, members[key])
    # Fallback: match member filenames directly
    for k, blob in sorted(members.items()):
        p = Path(k)
        if p.suffix.lower() not in {".wav", ".flac", ".ogg", ".aiff", ".aif"}:
            continue
        idx = _match_voice_name(p.stem)
        if idx is not None and idx not in found:
            found[idx] = (p.name, blob)
    return kit_name, found


def _encode_name32(name: str) -> bytes:
    """UTF-8 encode display name into 32-byte NUL-padded field without splitting multi-byte chars."""
    out = bytearray()
    for ch in name:
        b = ch.encode("utf-8")
        if len(out) + len(b) > 31:
            break
        out += b
    return bytes(out) + b"\x00" * (32 - len(out))


def build_oskit(voice_blobs, name, max_samples=DEFAULT_MAX_SAMPLES, caps_ms=DEFAULT_CAPS_MS,
                gains=DEFAULT_GAINS, chokes=DEFAULT_CHOKES, drive=1.35):
    """Build .oskit v1 bytes and return (blob, summary_rows)."""
    if not (1 <= max_samples <= DEFAULT_MAX_SAMPLES):
        raise ValueError(f"max_samples must be in 1..{DEFAULT_MAX_SAMPLES}, got {max_samples}")
    for g in gains:
        if not (math.isfinite(g) and 0.0 <= g <= 4.0):
            raise ValueError(f"gain must be finite in 0..4, got {g}")

    present = [v for v in range(len(VOICES)) if v in voice_blobs and voice_blobs[v] is not None]
    caps = [max(1, int(round(ms * FS / 1000.0))) if v in present else 0 for v, ms in enumerate(caps_ms)]
    # Scale only present voices' caps proportionally if their sum exceeds max_samples
    if present and sum(caps) > max_samples:
        scale = max_samples / float(sum(caps))
        caps = [max(1, int(caps[v] * scale)) if v in present else 0 for v in range(len(VOICES))]
        while sum(caps) > max_samples:
            i = max(present, key=lambda v: caps[v])
            if caps[i] <= 1:
                raise ValueError(f"max_samples {max_samples} too small for {len(present)} voices")
            caps[i] -= 1

    pcms = []
    rows = []
    for v, vname in enumerate(VOICES):
        if v in voice_blobs and voice_blobs[v] is not None:
            fname, raw = voice_blobs[v]
            samples, sr = read_audio_bytes(raw, fname)
            pcm = process_voice(samples, sr, caps[v], drive=drive)
            pcms.append(pcm)
            rows.append((vname, fname, sr, len(pcm), gains[v], chokes[v]))
        else:
            pcms.append([])
            rows.append((vname, "(silent)", 0, 0, 0.0, 0))

    total = sum(len(p) for p in pcms)
    if total > max_samples:
        raise ValueError(f"total samples {total} exceeds max {max_samples}")

    name_field = _encode_name32(name)
    header = struct.pack("<4sIIIII32sII", b"OSKT", 1, FS, len(VOICES), total, 0, name_field, 0, 0)
    assert len(header) == 64

    table = bytearray()
    payload = bytearray()
    offset = 0
    for v in range(len(VOICES)):
        pcm = pcms[v]
        length = len(pcm)
        vgain = float(gains[v]) if length else 0.0
        choke = (chokes[v] & ~(1 << v) & ((1 << len(VOICES)) - 1)) if length else 0
        table += struct.pack("<IIfI", offset, length, vgain, choke)
        if length:
            payload += struct.pack(f"<{length}h", *pcm)
        offset += length

    return bytes(header + table + payload), rows


def main():
    ap = argparse.ArgumentParser(description="Convert drum samples to Open Stomp .oskit format")
    ap.add_argument("source", nargs="?", help="Optional folder of samples or Hydrogen .h2drumkit archive")
    for v in VOICES:
        ap.add_argument(f"--{v}", help=f"Audio file for {v} voice")
    ap.add_argument("-o", "--output", required=True, help="Output .oskit path")
    ap.add_argument("--name", help="Display name (max 31 chars)")
    ap.add_argument("--max-samples", type=int, default=DEFAULT_MAX_SAMPLES,
                    help=f"Total sample budget (default {DEFAULT_MAX_SAMPLES} = 128 KiB)")
    ap.add_argument("--caps-ms", help="Comma-separated max ms per voice (kick,snare,hat,ohat,rim)")
    ap.add_argument("--gains", help="Comma-separated linear gains (kick,snare,hat,ohat,rim)")
    ap.add_argument("--drive", type=float, default=1.35, help="Gentle tanh transient drive (0 = off, default 1.35)")
    a = ap.parse_args()

    voice_blobs = {}
    inferred_name = Path(a.output).stem
    if a.source:
        src = Path(a.source)
        if src.is_dir():
            voice_blobs.update(load_from_folder(src))
            inferred_name = src.name
        elif src.is_file():
            try:
                inferred_name, h2 = load_from_h2drumkit(src)
            except ValueError as exc:
                raise SystemExit(f"error: {exc}") from exc
            voice_blobs.update(h2)
        else:
            raise SystemExit(f"not found: {src}")

    for v, vname in enumerate(VOICES):
        arg = getattr(a, vname)
        if arg:
            p = Path(arg)
            voice_blobs[v] = (p.name, p.read_bytes())

    if not voice_blobs:
        raise SystemExit("no drum samples provided (pass a folder/.h2drumkit or --kick/--snare/--hat/--ohat/--rim)")

    caps_ms = tuple(float(x) for x in a.caps_ms.split(",")) if a.caps_ms else DEFAULT_CAPS_MS
    gains = tuple(float(x) for x in a.gains.split(",")) if a.gains else DEFAULT_GAINS
    if len(caps_ms) != len(VOICES) or len(gains) != len(VOICES):
        raise SystemExit(f"expected {len(VOICES)} comma-separated values")

    name = a.name or inferred_name
    try:
        blob, rows = build_oskit(voice_blobs, name, max_samples=a.max_samples, caps_ms=caps_ms,
                                 gains=gains, drive=a.drive)
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc
    Path(a.output).write_bytes(blob)

    total_samples = sum(r[3] for r in rows)
    print(f"Wrote {a.output}  ({name!r}, {len(blob)} bytes, {total_samples}/{a.max_samples} samples, "
          f"{total_samples * 2}/{a.max_samples * 2} B PCM)")
    for vname, fname, sr, n, g, ch in rows:
        ms = n / FS * 1000.0
        print(f"  {vname:5s}  {n:5d} samp ({ms:5.1f} ms, {n * 2:6d} B)  gain={g:.2f}  choke=0x{ch:02x}  <- {fname} ({sr} Hz)")


if __name__ == "__main__":
    main()
