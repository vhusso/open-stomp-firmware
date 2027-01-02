#!/usr/bin/env python3
"""Deterministic unit tests for tools/kit2os.py (WAV/FLAC/folder/Hydrogen conversion & hardening)."""
import gzip
import io
import lzma
import math
import os
import struct
import subprocess
import sys
import tarfile
import tempfile
import tracemalloc
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KIT2OS_PATH = Path(os.environ.get("KIT2OS_PATH", str(ROOT / "tools" / "kit2os.py")))
sys.path.insert(0, str(KIT2OS_PATH.parent))
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("kit2os", KIT2OS_PATH)
kit2os = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kit2os)

try:
    import numpy as _np
    import soundfile as _sf
except ImportError:
    _np = _sf = None


def mk_wav(freq=120.0, sr=48000, n=2400, ch=1, bits=16, tag=1):
    frames = bytearray()
    for i in range(n):
        v = 0.7 * math.exp(-i / max(1.0, n * 0.25)) * math.sin(2.0 * math.pi * freq * i / sr)
        for _ in range(ch):
            if tag == 1 and bits == 16:
                frames += struct.pack("<h", int(v * 32767))
            elif tag == 1 and bits == 24:
                frames += int(v * 8388607).to_bytes(3, "little", signed=True)
            elif tag == 3 and bits == 32:
                frames += struct.pack("<f", v)
            else:
                raise ValueError((tag, bits))
    align = ch * (bits // 8)
    hdr = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(frames), b"WAVE", b"fmt ", 16,
        tag, ch, sr, sr * align, align, bits, b"data", len(frames),
    )
    return hdr + bytes(frames)


def mk_fast_pcm8_wav(sr, n, ch=1):
    """Build a valid 8-bit PCM WAV of n frames quickly (for multi-second duration tests)."""
    data = bytes([128] * (n * ch))
    if n > 0:
        data = bytes([200] * ch) + data[ch:]
    align = ch
    hdr = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(data), b"WAVE", b"fmt ", 16,
        1, ch, sr, sr * align, align, 8, b"data", len(data),
    )
    return hdr + data


def main():
    passes = 0
    fails = 0

    def check(label, cond, detail=""):
        nonlocal passes, fails
        if cond:
            passes += 1
            print(f"PASS  {label}")
        else:
            fails += 1
            print(f"FAIL  {label}: {detail}")

    def raises_val(fn):
        try:
            fn()
            return False
        except ValueError:
            return True
        except Exception:
            return False

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)

        # 1. Valid folder with mixed WAV formats (16-bit 48k, 24-bit stereo 44.1k, 32-bit float)
        folder = td / "my_kit"
        folder.mkdir()
        (folder / "kick.wav").write_bytes(mk_wav(65.0, sr=48000, n=3000, ch=1, bits=16))
        (folder / "snare.wav").write_bytes(mk_wav(220.0, sr=44100, n=2600, ch=2, bits=24))
        (folder / "closed_hat.wav").write_bytes(mk_wav(6000.0, sr=48000, n=1200, ch=1, bits=32, tag=3))
        (folder / "open_hat.wav").write_bytes(mk_wav(4000.0, sr=48000, n=4000, ch=1, bits=16))
        (folder / "rim.wav").write_bytes(mk_wav(1500.0, sr=48000, n=1000, ch=1, bits=16))
        vb = kit2os.load_from_folder(folder)
        blob, rows = kit2os.build_oskit(vb, "Mixed WAV Kit")
        magic, ver, sr, voices, total, flags, nm_raw = struct.unpack_from("<4sIIIII32s", blob, 0)
        check("folder WAV (16/24/32f, 44.1->48k stereo->mono) builds valid .oskit",
              len(vb) == 5 and magic == b"OSKT" and ver == 1 and sr == 48000 and voices == 5
              and flags == 0 and 0 < total <= kit2os.DEFAULT_MAX_SAMPLES
              and len(blob) == 64 + 5 * 16 + total * 2
              and nm_raw.split(b"\x00", 1)[0] == b"Mixed WAV Kit",
              f"voices={len(vb)} total={total} len={len(blob)}")

        # 2. Valid Hydrogen .h2drumkit (tar.gz) with XML namespace, reversed velocity layers, non-hat "Open Conga",
        #    AND a huge unused member (> MAX_MEMBER_BYTES) proving selective lazy reading ignores unused files
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<drumkit_info xmlns="http://www.hydrogen-music.org/drumkit">
  <name>H2 Lazy Kit</name>
  <instrumentList>
    <instrument><name>Kick</name><instrumentComponent>
      <layer><max>1.0</max><filename>sub\\k_loud.wav</filename></layer>
      <layer><max>0.2</max><filename>sub\\k_soft.wav</filename></layer>
    </instrumentComponent></instrument>
    <instrument><name>Open Conga</name><filename>conga.wav</filename></instrument>
    <instrument><name>Open Hi-Hat</name><filename>ohat.wav</filename></instrument>
  </instrumentList>
</drumkit_info>"""
        h2_tar = td / "valid.h2drumkit"
        with tarfile.open(h2_tar, "w:gz") as tf:
            def add_bytes(arcname, data):
                ti = tarfile.TarInfo(arcname)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            add_bytes("kit/drumkit.xml", xml.encode("utf-8"))
            add_bytes("kit/sub/k_loud.wav", mk_wav(65.0))
            add_bytes("kit/sub/k_soft.wav", mk_wav(95.0))
            add_bytes("kit/conga.wav", mk_wav(300.0))
            add_bytes("kit/ohat.wav", mk_wav(5000.0))
            add_bytes("kit/unused_room_stem.bin", b"\x00" * (kit2os.MAX_MEMBER_BYTES + 1024))
        kname, found = kit2os.load_from_h2drumkit(h2_tar)
        check("tar.gz Hydrogen kit parses namespace/velocity/backslash and ignores oversized unused members",
              kname == "H2 Lazy Kit" and set(found.keys()) == {0, 3}
              and found[0][0] == "k_loud.wav" and found[3][0] == "ohat.wav",
              f"name={kname!r} found={[(k, v[0]) for k, v in found.items()]}")

        # 3. P2 Hydrogen path resolution: exact relative to drumkit.xml beats earlier spares/k.wav; ambiguous rejected
        rel_zip = td / "rel_order.h2drumkit"
        k_spare = mk_wav(400.0, n=1200)
        k_real = mk_wav(65.0, n=2400)
        rel_xml = "<drumkit_info><name>Rel Kit</name><instrumentList><instrument><name>Kick</name><filename>k.wav</filename></instrument></instrumentList></drumkit_info>"
        with zipfile.ZipFile(rel_zip, "w") as zf:
            zf.writestr("spares/k.wav", k_spare)
            zf.writestr("kit/drumkit.xml", rel_xml)
            zf.writestr("kit/k.wav", k_real)
        _, rel_found = kit2os.load_from_h2drumkit(rel_zip)
        amb_zip = td / "ambiguous.h2drumkit"
        with zipfile.ZipFile(amb_zip, "w") as zf:
            zf.writestr("spares/k.wav", k_spare)
            zf.writestr("alt/k.wav", k_real)
            zf.writestr("kit/drumkit.xml", rel_xml)
        check("Hydrogen sample resolution prefers exact path relative to drumkit.xml and rejects ambiguous refs",
              rel_found.get(0, (None, None))[1] == k_real and raises_val(lambda: kit2os.load_from_h2drumkit(amb_zip)),
              f"selected_len={len(rel_found.get(0, (None, b''))[1])} want={len(k_real)}")

        # 4. P2 Duration limits across sample rates (22.05, 44.1, 48, 96 kHz)
        ok_96 = ok_22 = ok_44 = ok_48 = False
        try:
            s96, r96 = kit2os.read_wav_bytes(mk_fast_pcm8_wav(96000, 96000 * 16))  # valid 16s @ 96 kHz
            ok_96 = (r96 == 96000 and len(s96) == 96000 * 16)
        except Exception:
            ok_96 = False
        try:
            s22, r22 = kit2os.read_wav_bytes(mk_fast_pcm8_wav(22050, 22050 * 29))
            ok_22 = (r22 == 22050 and len(s22) == 22050 * 29)
            s44, r44 = kit2os.read_wav_bytes(mk_fast_pcm8_wav(44100, 44100 * 2))
            ok_44 = (r44 == 44100 and len(s44) == 44100 * 2)
            s48, r48 = kit2os.read_wav_bytes(mk_fast_pcm8_wav(48000, 48000 * 2))
            ok_48 = (r48 == 48000 and len(s48) == 48000 * 2)
        except Exception:
            pass
        rej_22 = raises_val(lambda: kit2os.read_wav_bytes(mk_fast_pcm8_wav(22050, 22050 * 31)))  # 31s @ 22.05 kHz
        rej_44 = raises_val(lambda: kit2os.read_wav_bytes(mk_fast_pcm8_wav(44100, 44100 * 31)))  # 31s @ 44.1 kHz
        rej_48 = raises_val(lambda: kit2os.read_wav_bytes(mk_fast_pcm8_wav(48000, 48000 * 31)))  # 31s @ 48 kHz
        rej_96 = raises_val(lambda: kit2os.read_wav_bytes(mk_fast_pcm8_wav(96000, 96000 * 31)))  # 31s @ 96 kHz
        check("duration limit is sample-rate aware across 22.05/44.1/48/96 kHz (16s@96k ok, 31s@22.05k rejected)",
              ok_96 and ok_22 and ok_44 and ok_48 and rej_22 and rej_44 and rej_48 and rej_96,
              f"ok={(ok_96, ok_22, ok_44, ok_48)} rej={(rej_22, rej_44, rej_48, rej_96)}")

        # 5. P2 Bounded FLAC decoding (when soundfile is installed): 35s stereo FLAC rejected with < 1 MiB peak alloc
        if _sf is not None and _np is not None:
            flac_buf = io.BytesIO()
            _sf.write(flac_buf, _np.zeros((48000 * 35, 2), dtype="int16"), 48000, format="FLAC")
            flac_bytes = flac_buf.getvalue()
            tracemalloc.start()
            rejected = raises_val(lambda: kit2os.read_audio_bytes(flac_bytes, "bomb.flac"))
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            check("bounded FLAC decoding rejects 35s stereo FLAC without decoding full buffer (< 1 MiB)",
                  rejected and len(flac_bytes) < 100_000 and peak_bytes < 1024 * 1024,
                  f"rejected={rejected} flac={len(flac_bytes)}B peak_alloc={peak_bytes}B")

        # 6. P3 Truncated .tar.gz raises ValueError (not EOFError) and CLI exits cleanly with no traceback
        trunc_tgz = td / "truncated.h2drumkit"
        raw_tgz = h2_tar.read_bytes()
        trunc_tgz.write_bytes(raw_tgz[:max(20, len(raw_tgz) // 3)])
        cli_res = subprocess.run(
            [sys.executable, "-S", str(KIT2OS_PATH), str(trunc_tgz), "-o", str(td / "out.oskit")],
            capture_output=True, text=True,
        )
        check("truncated .tar.gz raises ValueError and CLI fails cleanly without traceback",
              raises_val(lambda: kit2os.load_from_h2drumkit(trunc_tgz))
              and cli_res.returncode != 0 and "Traceback" not in cli_res.stderr and "error:" in cli_res.stderr,
              f"rc={cli_res.returncode} stderr={cli_res.stderr.strip()[:120]!r}")

        # 7. Hardening: zip-bomb selected member & _read_bounded streaming cap rejected cleanly without OOM
        bomb_zip = td / "bomb.h2drumkit"
        with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("kick.wav", b"\x00" * (kit2os.MAX_MEMBER_BYTES + 4096))
        check("zip-bomb oversized selected member and _read_bounded cap rejected",
              raises_val(lambda: kit2os.load_from_h2drumkit(bomb_zip))
              and raises_val(lambda: kit2os._read_bounded(io.BytesIO(b"x" * 1025), 1024, "stream"))
              and kit2os._read_bounded(io.BytesIO(b"x" * 1024), 1024, "stream") == b"x" * 1024)

        # 8. Hardening: oversized drumkit.xml, excessive archive members, path traversal rejected
        bigxml_zip = td / "bigxml.h2drumkit"
        with zipfile.ZipFile(bigxml_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("drumkit.xml", b" " * (kit2os.MAX_XML_BYTES + 4096))
        many_zip = td / "many.h2drumkit"
        with zipfile.ZipFile(many_zip, "w") as zf:
            for i in range(kit2os.MAX_ARCHIVE_MEMBERS + 5):
                zf.writestr(f"f{i}.txt", b"x")
        trav_zip = td / "trav.h2drumkit"
        with zipfile.ZipFile(trav_zip, "w") as zf:
            zf.writestr("../evil/kick.wav", mk_wav(80.0))
        check("oversized XML, excessive member count, and path traversal rejected",
              raises_val(lambda: kit2os.load_from_h2drumkit(bigxml_zip))
              and raises_val(lambda: kit2os.load_from_h2drumkit(many_zip))
              and raises_val(lambda: kit2os.load_from_h2drumkit(trav_zip)))

        # 9. Hardening: malformed archive, malformed XML, bad WAV headers/unsupported tag, NaN WAV rejected
        bad_arc = td / "corrupt.h2drumkit"
        bad_arc.write_bytes(b"not a tar or zip file at all")
        bad_xml = td / "badxml.h2drumkit"
        with zipfile.ZipFile(bad_xml, "w") as zf:
            zf.writestr("drumkit.xml", b"<drumkit_info><broken")
        nan_wav = struct.pack(
            "<4sI4s4sIHHIIHH4sIf",
            b"RIFF", 40, b"WAVE", b"fmt ", 16, 3, 1, 48000, 192000, 4, 32, b"data", 4, float("nan"),
        )
        bad_tag_wav = struct.pack(
            "<4sI4s4sIHHIIHH4sIH",
            b"RIFF", 38, b"WAVE", b"fmt ", 16, 6, 1, 48000, 96000, 2, 16, b"data", 2, 0,
        )
        bad_sr_wav = struct.pack(
            "<4sI4s4sIHHIIHH4sIH",
            b"RIFF", 38, b"WAVE", b"fmt ", 16, 1, 1, 1000, 2000, 2, 16, b"data", 2, 0,
        )
        check("malformed archive, malformed XML, bad WAV format/rate, and NaN WAV rejected",
              raises_val(lambda: kit2os.load_from_h2drumkit(bad_arc))
              and raises_val(lambda: kit2os.load_from_h2drumkit(bad_xml))
              and raises_val(lambda: kit2os.read_wav_bytes(nan_wav))
              and raises_val(lambda: kit2os.read_wav_bytes(bad_tag_wav))
              and raises_val(lambda: kit2os.read_wav_bytes(bad_sr_wav)))

        # 10. Hardening: oversized PAX / GNU longname tar headers rejected with bounded RAM, corrupt LZMA/xz clean, case-insensitive Hydrogen, 64-bit float stereo overflow
        def _mk_ext_tar_gz(out_path: Path, kind: bytes, payload_size: int):
            ti = tarfile.TarInfo("ext")
            ti.type = kind
            ti.size = payload_size
            hdr = ti.tobuf(tarfile.GNU_FORMAT)
            pad = (-payload_size) & 511
            with gzip.open(out_path, "wb", compresslevel=1) as gz:
                gz.write(hdr)
                chunk = b"a" * (1024 * 1024)
                rem = payload_size
                while rem > 0:
                    n = min(rem, len(chunk))
                    gz.write(chunk[:n])
                    rem -= n
                if pad:
                    gz.write(b"\x00" * pad)
                gz.write(b"\x00" * 1024)

        gnu_bomb = td / "gnu_long_bomb.h2drumkit"
        pax_bomb = td / "pax_bomb.h2drumkit"
        _mk_ext_tar_gz(gnu_bomb, tarfile.GNUTYPE_LONGNAME, 20 * 1024 * 1024)
        _mk_ext_tar_gz(pax_bomb, tarfile.XHDTYPE, 20 * 1024 * 1024)
        tracemalloc.start()
        gnu_rej = raises_val(lambda: kit2os.load_from_h2drumkit(gnu_bomb))
        pax_rej = raises_val(lambda: kit2os.load_from_h2drumkit(pax_bomb))
        _, ext_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        check("oversized GNU longname / PAX tar headers rejected with bounded memory (< 4 MiB)",
              gnu_rej and pax_rej and ext_peak < 4 * 1024 * 1024,
              f"gnu={gnu_rej} pax={pax_rej} peak={ext_peak / (1024 * 1024):.2f} MiB")

        bad_xz = td / "corrupt.tar.xz"
        xz_data = lzma.compress(b"x" * 4096)
        bad_xz.write_bytes(xz_data[:-6] + b"\xff\xff\xff\xff\xff\xff")
        bad_zip_lzma = td / "corrupt_lzma.h2drumkit"
        with zipfile.ZipFile(bad_zip_lzma, "w", compression=zipfile.ZIP_LZMA) as zf:
            zf.writestr("kick.wav", mk_wav(80.0))
        zraw = bytearray(bad_zip_lzma.read_bytes())
        zraw[40] ^= 0xFF
        bad_zip_lzma.write_bytes(bytes(zraw))
        check("corrupt .tar.xz and ZIP_LZMA raise ValueError cleanly (no uncaught LZMAError)",
              raises_val(lambda: kit2os.load_from_h2drumkit(bad_xz))
              and raises_val(lambda: kit2os.load_from_h2drumkit(bad_zip_lzma)))

        ci_zip = td / "case_insens.h2drumkit"
        with zipfile.ZipFile(ci_zip, "w") as zf:
            zf.writestr("kit/drumkit.xml",
                        "<drumkit_info><name>CaseTest</name><instrumentList>"
                        "<instrument><name>Kick</name><filename>Kick.WAV</filename></instrument>"
                        "</instrumentList></drumkit_info>")
            zf.writestr("kit/kick.wav", mk_wav(65.0))
        _, ci_found = kit2os.load_from_h2drumkit(ci_zip)
        f64_ovf = struct.pack(
            "<4sI4s4sIHHIIHH4sIdd",
            b"RIFF", 52, b"WAVE", b"fmt ", 16, 3, 2, 48000, 768000, 16, 64, b"data", 16, 1e308, 1e308,
        )
        check("case-insensitive Hydrogen lookup works and 64-bit float stereo overflow is rejected",
              0 in ci_found and ci_found[0][0] == "kick.wav" and raises_val(lambda: kit2os.read_wav_bytes(f64_ovf)))

        # 11. Edge cases: UTF-8 multi-byte name truncation & CLI parameter bounds
        utf_blob, _ = kit2os.build_oskit({0: ("kick.wav", mk_wav(70.0))}, "Ä" * 20)
        nm_field = utf_blob[24:56]
        decoded_nm = nm_field.split(b"\x00", 1)[0].decode("utf-8")
        check("UTF-8 name truncation preserves valid UTF-8 and NUL termination",
              nm_field[-1] == 0 and len(decoded_nm) == 15 and decoded_nm == "Ä" * 15,
              f"len={len(decoded_nm)}")
        check("invalid max_samples and gain rejected",
              raises_val(lambda: kit2os.build_oskit({0: ("k.wav", mk_wav())}, "X", max_samples=kit2os.DEFAULT_MAX_SAMPLES + 1))
              and raises_val(lambda: kit2os.build_oskit({0: ("k.wav", mk_wav())}, "X", gains=(5.0, 1, 1, 1, 1)))
              and raises_val(lambda: kit2os.build_oskit({0: ("k.wav", mk_wav())}, "X", gains=(float("nan"), 1, 1, 1, 1))))

    print(f"{'FAIL' if fails else 'PASS'} ({passes} passed, {fails} failed)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
