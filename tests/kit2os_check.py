#!/usr/bin/env python3
"""Deterministic unit tests for tools/kit2os.py (WAV/folder/Hydrogen conversion & archive hardening)."""
import io
import math
import struct
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import kit2os  # noqa: E402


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
        #    AND a huge unused member (> MAX_MEMBER_BYTES) proving selective lazy reading ignores unused files!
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
            # Huge unused non-voice member (exceeds MAX_MEMBER_BYTES if decompressed!)
            add_bytes("kit/unused_room_stem.bin", b"\x00" * (kit2os.MAX_MEMBER_BYTES + 1024))
        kname, found = kit2os.load_from_h2drumkit(h2_tar)
        check("tar.gz Hydrogen kit parses namespace/velocity/backslash and ignores oversized unused members",
              kname == "H2 Lazy Kit" and set(found.keys()) == {0, 3}
              and found[0][0] == "k_loud.wav" and found[3][0] == "ohat.wav",
              f"name={kname!r} found={[(k, v[0]) for k, v in found.items()]}")

        # 3. Hardening: zip-bomb selected member & _read_bounded streaming cap rejected cleanly without OOM
        bomb_zip = td / "bomb.h2drumkit"
        with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("kick.wav", b"\x00" * (kit2os.MAX_MEMBER_BYTES + 4096))
        check("zip-bomb oversized selected member and _read_bounded cap rejected",
              raises_val(lambda: kit2os.load_from_h2drumkit(bomb_zip))
              and raises_val(lambda: kit2os._read_bounded(io.BytesIO(b"x" * 1025), 1024, "stream"))
              and kit2os._read_bounded(io.BytesIO(b"x" * 1024), 1024, "stream") == b"x" * 1024)

        # 4. Hardening: oversized drumkit.xml rejected
        bigxml_zip = td / "bigxml.h2drumkit"
        with zipfile.ZipFile(bigxml_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("drumkit.xml", b" " * (kit2os.MAX_XML_BYTES + 4096))
        check("oversized drumkit.xml rejected",
              raises_val(lambda: kit2os.load_from_h2drumkit(bigxml_zip)))

        # 5. Hardening: excessive archive member count rejected
        many_zip = td / "many.h2drumkit"
        with zipfile.ZipFile(many_zip, "w") as zf:
            for i in range(kit2os.MAX_ARCHIVE_MEMBERS + 5):
                zf.writestr(f"f{i}.txt", b"x")
        check("archive exceeding member count limit rejected",
              raises_val(lambda: kit2os.load_from_h2drumkit(many_zip)))

        # 6. Hardening: path traversal rejected
        trav_zip = td / "trav.h2drumkit"
        with zipfile.ZipFile(trav_zip, "w") as zf:
            zf.writestr("../evil/kick.wav", mk_wav(80.0))
        check("path traversal member rejected",
              raises_val(lambda: kit2os.load_from_h2drumkit(trav_zip)))

        # 7. Hardening: malformed archive, malformed XML, NaN float WAV, excessive sample count
        bad_arc = td / "corrupt.h2drumkit"
        bad_arc.write_bytes(b"not a tar or zip file at all")
        bad_xml = td / "badxml.h2drumkit"
        with zipfile.ZipFile(bad_xml, "w") as zf:
            zf.writestr("drumkit.xml", b"<drumkit_info><broken")
        nan_wav = struct.pack(
            "<4sI4s4sIHHIIHH4sIf",
            b"RIFF", 40, b"WAVE", b"fmt ", 16, 3, 1, 48000, 192000, 4, 32, b"data", 4, float("nan"),
        )
        big_hdr_wav = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF", 36, b"WAVE", b"fmt ", 16, 1, 1, 48000, 96000, 2, 16, b"data", 0,
        ) + (b"\x00\x00" * (kit2os.MAX_INPUT_SAMPLES + 2))
        big_hdr_wav = big_hdr_wav[:40] + struct.pack("<I", (kit2os.MAX_INPUT_SAMPLES + 2) * 2) + big_hdr_wav[44:]
        check("malformed archive, malformed XML, NaN WAV, and oversized sample count rejected",
              raises_val(lambda: kit2os.load_from_h2drumkit(bad_arc))
              and raises_val(lambda: kit2os.load_from_h2drumkit(bad_xml))
              and raises_val(lambda: kit2os.read_wav_bytes(nan_wav))
              and raises_val(lambda: kit2os.read_wav_bytes(big_hdr_wav)))

        # 8. Edge cases: UTF-8 multi-byte name truncation & CLI parameter bounds
        utf_blob, _ = kit2os.build_oskit({0: ("kick.wav", mk_wav(70.0))}, "Ä" * 20)
        nm_field = utf_blob[24:56]
        decoded_nm = nm_field.split(b"\x00", 1)[0].decode("utf-8")  # raises UnicodeDecodeError if split mid-char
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
