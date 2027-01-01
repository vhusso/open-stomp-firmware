#!/usr/bin/env python3
"""End-to-end Unicorn Cortex-M7 emulator test of sample drum kits on v7-ui.elf.

    python3 -I tests/emu_kit.py firmware/build/v7-ui.elf [kit.oskit]

Exercises the real compiled firmware against an emulated NOR flash:
  kitlist -> kitput (upload via command() + link_poll() + CRC + validation + POOL_KIT) ->
  pool map ('k' sectors) -> Drums UI label -> drums_process() finite sampled audio ->
  pooldrop slots persistence -> dr_kit 0 (Synth fallback) -> dr_kit 1 (reload from flash) ->
  empty-slot & corrupt-kit audio continuity (no repeated kit_gen/flash_read/DSP-pause) ->
  recovery via kitput -> error rejections -> kitdel.
"""
import math
import struct
import sys
import zlib
from pathlib import Path

from elftools.elf.elffile import ELFFile
from unicorn import UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB, Uc
from unicorn.arm_const import (
    UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_SP,
    UC_CPU_ARM_CORTEX_M7,
)


def make_synthetic_kit(name="Test Acoustic"):
    vlen = (2400, 2400, 1200, 4800, 1200)
    vgain = (1.1, 1.05, 0.72, 0.68, 0.95)
    vchoke = (0, 0, 1 << 3, 0, 0)
    total = sum(vlen)
    nm = name.encode("utf-8")[:31]
    nm += b"\x00" * (32 - len(nm))
    hdr = struct.pack("<4sIIIII32sII", b"OSKT", 1, 48000, 5, total, 0, nm, 0, 0)
    vt = bytearray()
    pcm = bytearray()
    off = 0
    freqs = (70.0, 220.0, 4200.0, 2800.0, 1200.0)
    for v in range(5):
        vt += struct.pack("<IIfI", off, vlen[v], vgain[v], vchoke[v])
        for i in range(vlen[v]):
            env = (1.0 - i / vlen[v]) * (i / 8.0 if i < 8 else 1.0)
            s = int(26000 * env * math.sin(2.0 * math.pi * freqs[v] * i / 48000.0))
            pcm += struct.pack("<h", s)
        off += vlen[v]
    return bytes(hdr + vt + pcm)


def main():
    elf_path = sys.argv[1] if len(sys.argv) > 1 else "firmware/build/v7-ui.elf"
    kit_bytes = Path(sys.argv[2]).read_bytes() if len(sys.argv) > 2 else make_synthetic_kit()
    kit_name = kit_bytes[24:56].split(b"\x00", 1)[0].decode("utf-8")

    elf = ELFFile(open(elf_path, "rb"))
    sym = {s.name: s["st_value"] for s in elf.get_section_by_name(".symtab").iter_symbols()}

    mu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    mu.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M7)
    for base, size in (
        (0, 0x40000), (0x20000000, 0x40000), (0x20200000, 0x80000),
        (0x40000000, 0x10000000), (0x600C0000, 0x40000),
        (0x80000000, 0x200000), (0x80200000, 0x100000), (0x80400000, 0x1C00000),
        (0xE0000000, 0x100000),
    ):
        mu.mem_map(base, size)
    for seg in elf.iter_segments():
        if seg["p_type"] == "PT_LOAD" and seg["p_filesz"]:
            mu.mem_write(seg["p_paddr"], seg.data())
    for sec in elf.iter_sections():
        if sec.name == ".data":
            mu.mem_write(sec["sh_addr"], sec.data())
        if sec.name in (".bss", ".usbram", ".ocram"):
            mu.mem_write(sec["sh_addr"], bytes(sec["sh_size"]))
    mu.mem_write(0xE000ED88, struct.pack("<I", 0xF << 20))  # enable FPU

    SENT = 0x2003FFF0
    mu.mem_write(SENT, b"\x00\xbe")
    FLASH_SIZE = 0x1000000
    flash = bytearray(b"\xff" * FLASH_SIZE)

    usb_out = bytearray()
    usb_rx = bytearray()
    counters = {"flash_read": 0, "dsp_pause": 0}

    def add_stub(name, fn):
        if name not in sym:
            return
        addr = sym[name] & ~1
        mu.hook_add(
            UC_HOOK_CODE,
            lambda uc, a, sz, ud, f=fn: (f(uc), uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR) | 1)),
            begin=addr, end=addr,
        )

    def st_flash_read(uc):
        counters["flash_read"] += 1
        off, dst, n = uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1), uc.reg_read(UC_ARM_REG_R2)
        if off + n > FLASH_SIZE:
            uc.reg_write(UC_ARM_REG_R0, 1)
            return
        uc.mem_write(dst, bytes(flash[off:off + n]))
        uc.reg_write(UC_ARM_REG_R0, 0)

    def st_flash_erase_4k(uc):
        off = uc.reg_read(UC_ARM_REG_R0) & ~0xFFF
        flash[off:off + 0x1000] = b"\xff" * 0x1000
        uc.reg_write(UC_ARM_REG_R0, 0)

    def st_flash_program(uc):
        off, src, n = uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1), uc.reg_read(UC_ARM_REG_R2)
        data = bytes(uc.mem_read(src, n))
        for i, b in enumerate(data):
            flash[off + i] &= b
        uc.reg_write(UC_ARM_REG_R0, 0)

    def st_flash_same(uc):
        off, src, n = uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1), uc.reg_read(UC_ARM_REG_R2)
        uc.reg_write(UC_ARM_REG_R0, 1 if bytes(flash[off:off + n]) == bytes(uc.mem_read(src, n)) else 0)

    def st_usb_write(uc):
        p = uc.reg_read(UC_ARM_REG_R0)
        b = bytearray()
        while True:
            ch = bytes(uc.mem_read(p + len(b), 1))
            if ch == b"\x00" or len(b) > 4096:
                break
            b += ch
        usb_out.extend(b)
        uc.reg_write(UC_ARM_REG_R0, len(b))

    def st_usb_read_raw(uc):
        dst, cap = uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1)
        if not usb_rx or cap <= 0:
            uc.reg_write(UC_ARM_REG_R0, 0)
            return
        n = min(len(usb_rx), cap, 4096)
        uc.mem_write(dst, bytes(usb_rx[:n]))
        del usb_rx[:n]
        uc.reg_write(UC_ARM_REG_R0, n)

    def st_audio_dsp_pause(uc):
        if uc.reg_read(UC_ARM_REG_R0):
            counters["dsp_pause"] += 1

    add_stub("flash_read", st_flash_read)
    add_stub("flash_erase_4k", st_flash_erase_4k)
    add_stub("flash_program", st_flash_program)
    add_stub("flash_same", st_flash_same)
    add_stub("usb_write", st_usb_write)
    add_stub("usb_connected", lambda uc: uc.reg_write(UC_ARM_REG_R0, 1))
    add_stub("usb_read_raw", st_usb_read_raw)
    add_stub("usb_read_line", lambda uc: uc.reg_write(UC_ARM_REG_R0, 0))
    add_stub("ble_read_line", lambda uc: uc.reg_write(UC_ARM_REG_R0, 0))
    add_stub("midi_poll", lambda uc: None)
    add_stub("audio_dsp_pause", st_audio_dsp_pause)
    add_stub("ui_message", lambda uc: None)

    def call(name, r0=0, r1=0, r2=0):
        mu.reg_write(UC_ARM_REG_SP, 0x2003FE00)
        mu.reg_write(UC_ARM_REG_LR, SENT | 1)
        mu.reg_write(UC_ARM_REG_R0, r0)
        mu.reg_write(UC_ARM_REG_R1, r1)
        mu.reg_write(UC_ARM_REG_R2, r2)
        mu.emu_start(sym[name] | 1, SENT)
        return mu.reg_read(UC_ARM_REG_R0)

    def rd_u32(a):
        return struct.unpack("<I", mu.mem_read(a, 4))[0]

    def wr_u32(a, v):
        mu.mem_write(a, struct.pack("<I", v & 0xFFFFFFFF))

    def rd_f32(a):
        return struct.unpack("<f", mu.mem_read(a, 4))[0]

    def rd_cstr(a):
        b = bytearray()
        while len(b) < 256:
            ch = bytes(mu.mem_read(a + len(b), 1))
            if ch == b"\x00":
                break
            b += ch
        return b.decode("utf-8", errors="replace")

    CMD_BUF = 0x2003F400
    OUT_BUF = 0x2003F000

    # struct drums layout (firmware/dsp/drums.h): pat(0), bpm(4), level(8), cmd(12), kit(16), kit_gen(20)
    DR_KIT_OFF = 16
    DR_GEN_OFF = 20

    def cmd(line):
        usb_out.clear()
        mu.mem_write(CMD_BUF, line.encode("utf-8") + b"\x00")
        call("command", CMD_BUF)
        return usb_out.decode("utf-8", errors="replace").strip()

    def kitput(slot, data, crc=None):
        """Drive kit upload end-to-end through command() and link_poll() (no struct offset pokes)."""
        c = (zlib.crc32(data) & 0xFFFFFFFF) if crc is None else crc
        r = cmd(f"kitput {slot} {len(data)} {c}")
        if r != "ready":
            return r
        usb_rx.clear()
        usb_rx.extend(data)
        usb_out.clear()
        ms = 100
        for _ in range((len(data) // 4096) + 4):
            call("link_poll", ms)
            ms += 10
            if usb_out:
                break
        return usb_out.decode("utf-8", errors="replace").strip()

    def run_audio(blocks=16):
        """Run drums_process() and check every sample with math.isfinite()."""
        peak = 0.0
        nonfinite = 0
        for _ in range(blocks):
            call("drums_process", sym["DR"], OUT_BUF, 32)
            for s in struct.unpack("<32f", mu.mem_read(OUT_BUF, 128)):
                if not math.isfinite(s):
                    nonfinite += 1
                elif abs(s) > peak:
                    peak = abs(s)
        return peak, nonfinite

    fails = 0
    passes = 0

    def check(label, cond, detail=""):
        nonlocal fails, passes
        if cond:
            passes += 1
            print(f"PASS  {label}")
        else:
            fails += 1
            print(f"FAIL  {label}: {detail}")

    # Initialise firmware state matching main()
    wr_u32(sym["flash_ok"], 1)
    call("drums_init", sym["DR"])
    wr_u32(sym["dr_kit_seen"], 0xFFFFFFFF)
    wr_u32(sym["dr_ready"], 1)
    call("dr_kits_scan")
    call("prefs_apply")

    r0 = cmd("kitlist")
    check("kitlist empty at start", r0.startswith("kitlist cur=0 max=") and "1=" not in r0, r0)
    check("lab_dr_kit(0) is Synth, lab_dr_kit(1) is (empty)",
          rd_cstr(call("lab_dr_kit", 0)) == "Synth" and rd_cstr(call("lab_dr_kit", 1)) == "(empty)")

    # 1. Upload kit to slot 1 via real command() + link_poll()
    r1 = kitput(1, kit_bytes)
    pct_name = kit_name.replace(" ", "%20")
    check("kitput slot 1 stores and activates kit via link_poll", r1 == f"ok kitput 1 {pct_name}", r1)

    r_list = cmd("kitlist")
    check("kitlist reports slot 1 and cur=1", "cur=1 " in r_list and f"1={pct_name}" in r_list, r_list)
    check("Drums UI lab_dr_kit(1) shows kit name", rd_cstr(call("lab_dr_kit", 1)) == kit_name, rd_cstr(call("lab_dr_kit", 1)))
    check("DR.kit points to dr_kit in SDRAM", rd_u32(sym["DR"] + DR_KIT_OFF) == sym["dr_kit"],
          hex(rd_u32(sym["DR"] + DR_KIT_OFF)))

    r_pool = cmd("pool")
    check("pool map marks POOL_KIT sectors with 'k'", "k" in r_pool.split("map=")[-1], r_pool[:80])

    # 2. Sampled audio check: every sample finite
    mu.mem_write(sym["DR"] + 0, struct.pack("<iff", 1, 120.0, 1.0))
    call("drums_cmd", sym["DR"], 1)
    peak, nf = run_audio(16)
    check("drums_process produces finite sampled audio from SDRAM kit", nf == 0 and 0.05 < peak < 1.05,
          f"peak={peak:.3f} nonfinite={nf}")

    # 3. Regression: pooldrop slots (Manager restore) must preserve uploaded POOL_KIT kits
    r_drop = cmd("pooldrop slots")
    call("pool_scan")
    r_list_after_drop = cmd("kitlist")
    cmd("dr_kit 0")
    call("prefs_apply")
    mu.mem_write(sym["dr_kit"], b"\x00" * 64)
    cmd("dr_kit 1")
    call("prefs_apply")
    reloaded_name = rd_cstr(sym["dr_kit"])
    call("drums_cmd", sym["DR"], 1)
    peak_after_drop, nf_after_drop = run_audio(16)
    check("pooldrop slots preserves uploaded kits across rescan and reload",
          r_drop == "ok pooldrop" and f"1={pct_name}" in r_list_after_drop
          and reloaded_name == kit_name and rd_u32(sym["DR"] + DR_KIT_OFF) == sym["dr_kit"]
          and nf_after_drop == 0 and 0.05 < peak_after_drop < 1.05,
          f"{r_drop!r} {r_list_after_drop!r} name={reloaded_name!r} peak={peak_after_drop:.3f}")

    # 4. Regression: selecting an empty kit slot must NOT repeatedly bump kit_gen or cut off audio
    cmd("dr_kit 0")
    call("prefs_apply")
    check("dr_kit 0 switches DR.kit back to NULL (Synth)",
          rd_u32(sym["DR"] + DR_KIT_OFF) == 0 and rd_u32(sym["dr_kit_cur"]) == 0)

    call("drums_cmd", sym["DR"], 1)
    cmd("dr_kit 2")  # empty slot 2
    call("prefs_apply")
    gen0 = rd_u32(sym["DR"] + DR_GEN_OFF)
    empty_peaks = []
    empty_gens = []
    empty_nf = 0
    for _ in range(6):
        call("prefs_apply")
        p, n = run_audio(1)
        empty_peaks.append(p)
        empty_gens.append(rd_u32(sym["DR"] + DR_GEN_OFF))
        empty_nf += n
    check("empty kit selection keeps kit_gen stable and Synth audio continuous",
          empty_nf == 0 and all(g == gen0 for g in empty_gens) and all(p > 0.05 for p in empty_peaks),
          f"gen0={gen0} gens={empty_gens} peaks={[round(x, 3) for x in empty_peaks]} nf={empty_nf}")

    # 5. Regression: corrupted kit in flash falls back once (no repeated flash reads/pauses/resets), recovers on kitput
    r2 = kitput(2, kit_bytes)
    check("kitput slot 2 succeeds before corruption test", r2 == f"ok kitput 2 {pct_name}", r2)
    # Find slot 2 in flash via pool_get(POOL_KIT=8, 1) and corrupt its voice table gain to -1.0 (OSKT header stays valid)
    pitem = call("pool_get", 8, 1)
    pfile = call("pool_file", pitem)
    flash[pfile + 64 + 8:pfile + 64 + 12] = struct.pack("<f", -1.0)
    cmd("dr_kit 0")
    call("prefs_apply")
    call("drums_cmd", sym["DR"], 1)
    run_audio(1)  # kick starts ringing on Synth

    counters["flash_read"] = 0
    counters["dsp_pause"] = 0
    cmd("dr_kit 2")  # corrupted slot 2
    call("prefs_apply")  # single failed attempt (caught by drums_kit_check before DSP pause)
    fr_after_first = counters["flash_read"]
    dp_after_first = counters["dsp_pause"]
    gen_corrupt = rd_u32(sym["DR"] + DR_GEN_OFF)
    corrupt_peaks = []
    corrupt_gens = []
    corrupt_nf = 0
    for _ in range(6):
        call("prefs_apply")
        p, n = run_audio(1)
        corrupt_peaks.append(p)
        corrupt_gens.append(rd_u32(sym["DR"] + DR_GEN_OFF))
        corrupt_nf += n
    check("corrupt kit selection avoids repeated flash reads, DSP pauses, and audio cutoff",
          fr_after_first > 0 and counters["flash_read"] == fr_after_first
          and dp_after_first == 0 and counters["dsp_pause"] == 0
          and corrupt_nf == 0 and all(g == gen_corrupt for g in corrupt_gens)
          and all(p > 0.05 for p in corrupt_peaks),
          f"fr={fr_after_first}->{counters['flash_read']} dp={counters['dsp_pause']} "
          f"gens={corrupt_gens} peaks={[round(x, 3) for x in corrupt_peaks]}")

    # Recover slot 2 by uploading a valid kit into it
    r2_rec = kitput(2, kit_bytes)
    call("drums_cmd", sym["DR"], 1)
    peak_rec, nf_rec = run_audio(16)
    check("valid kitput recovers previously corrupted selected slot",
          r2_rec == f"ok kitput 2 {pct_name}" and rd_u32(sym["DR"] + DR_KIT_OFF) == sym["dr_kit"]
          and rd_u32(sym["dr_kit_cur"]) == 2 and nf_rec == 0 and 0.05 < peak_rec < 1.05,
          f"{r2_rec!r} cur={rd_u32(sym['dr_kit_cur'])} peak={peak_rec:.3f} nf={nf_rec}")

    # 6. Error rejections leave currently playing kit undisturbed
    bad_magic = b"NOPE" + kit_bytes[4:]
    errs = [
        kitput(3, kit_bytes, crc=1),
        kitput(3, bad_magic),
        kitput(0, kit_bytes),
        kitput(17, kit_bytes),
        kitput(3, b"tiny"),
    ]
    check("kitput rejects bad crc/magic/slot/size without disturbing active kit",
          errs == ["err kitput crc", "err kitput not a kit", "err kitput size", "err kitput size", "err kitput size"]
          and rd_u32(sym["DR"] + DR_KIT_OFF) == sym["dr_kit"] and rd_u32(sym["dr_kit_cur"]) == 2,
          str(errs))

    # 7. Delete slots 2 and 1 cleanly
    r_del2 = cmd("kitdel 2")
    r_del1 = cmd("kitdel 1")
    r_list2 = cmd("kitlist")
    check("kitdel removes kits, falls back to Synth, updates UI labels",
          r_del2 == "ok kitdel 2" and r_del1 == "ok kitdel 1"
          and "1=" not in r_list2 and "2=" not in r_list2
          and rd_u32(sym["DR"] + DR_KIT_OFF) == 0 and rd_f32(sym["s_dr_kit"]) == 0.0
          and rd_cstr(call("lab_dr_kit", 1)) == "(empty)" and rd_cstr(call("lab_dr_kit", 2)) == "(empty)",
          f"{r_del2!r} {r_del1!r} {r_list2!r}")

    print(f"{'FAIL' if fails else 'PASS'} ({passes} passed, {fails} failed)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
