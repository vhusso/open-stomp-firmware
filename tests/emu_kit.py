#!/usr/bin/env python3
"""End-to-end Unicorn Cortex-M7 emulator test of sample drum kits on v7-ui.elf.

    python3 -I tests/emu_kit.py firmware/build/v7-ui.elf [kit.oskit]

Exercises the real compiled firmware against an emulated NOR flash:
  - Scratch & sentinel isolation invariants (0x20240000..0x20280000, STOP in ITCM guard)
  - kitlist -> kitput via real command() + link_poll() -> pool map 'k' -> Drums UI label
  - Protocol-accurate percent-encoding across spaces, &, %, punctuation, UTF-8, and 31-byte names
  - drums_process() sample finiteness (math.isfinite on every sample)
  - pooldrop slots persistence across rescan and reload
  - P1 preset DSP pause ownership (real audio_dsp_pause / paused variable)
  - P1 strict decimal command validation (overflow, decimals, trailing junk, extra args)
  - P2 PCM-only flash corruption detection via pool_verify(), zero-repeat fallback, and recovery
  - Empty-slot & structurally-corrupt kit fallback continuity and recovery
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


def pct_encode(s: str) -> str:
    """Match firmware put_pct() (apps/v7-ui/main.c): every UTF-8 byte outside A-Za-z0-9._- as %XX."""
    out = []
    for b in s.encode("utf-8"):
        ch = chr(b)
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "._-":
            out.append(ch)
        else:
            out.append(f"%{b:02X}")
    return "".join(out)


def make_synthetic_kit(name="Test Acoustic"):
    vlen = (2400, 2400, 1200, 4800, 1200)
    vgain = (1.1, 1.05, 0.72, 0.68, 0.95)
    vchoke = (0, 0, 1 << 3, 0, 0)
    total = sum(vlen)
    nm = bytearray()
    for ch in name:
        b = ch.encode("utf-8")
        if len(nm) + len(b) > 31:
            break
        nm += b
    nm += b"\x00" * (32 - len(nm))
    hdr = struct.pack("<4sIIIII32sII", b"OSKT", 1, 48000, 5, total, 0, bytes(nm), 0, 0)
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
    kit_bytes = Path(sys.argv[2]).read_bytes() if len(sys.argv) > 2 else make_synthetic_kit("Rock & Roll")
    kit_name = kit_bytes[24:56].split(b"\x00", 1)[0].decode("utf-8")

    elf = ELFFile(open(elf_path, "rb"))
    sym = {s.name: s["st_value"] for s in elf.get_section_by_name(".symtab").iter_symbols()
           if s["st_shndx"] != "SHN_UNDEF"}

    # Emulator-only scratch in 0x20240000..0x20280000 (past the app's 256 KiB OCRAM) and STOP in ITCM guard
    CMD_BUF = 0x20240000
    OUT_BUF = 0x20241000
    STOP = 0x3FF00
    SP_TOP = sym["__stack_top"]

    # Startup memory-isolation invariants
    assert sym["__ocram_end"] <= 0x20240000, f"OCRAM grew past 256 KiB: {sym['__ocram_end']:#x}"
    assert sym["__modcode_end"] <= STOP < 0x40000, f"STOP overlaps ITCM: {STOP:#x}"
    assert sym["__bss_end"] + 0x6000 <= SP_TOP <= 0x20040000, f"SP out of DTCM stack: {SP_TOP:#x}"
    scratch_ranges = (("CMD_BUF", CMD_BUF, 0x1000), ("OUT_BUF", OUT_BUF, 0x1000))
    for nm, a, sz in scratch_ranges:
        b = a + sz
        assert 0x20240000 <= a < b <= 0x20280000, f"{nm} outside emulator OCRAM: {a:#x}..{b:#x}"
        for sec in elf.iter_sections():
            if (sec["sh_flags"] & 0x2) and sec["sh_size"]:
                sa, sb = sec["sh_addr"], sec["sh_addr"] + sec["sh_size"]
                assert b <= sa or a >= sb, f"{nm} overlaps {sec.name} ({sa:#x}..{sb:#x})"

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
    mu.mem_write(STOP, b"\x00\xbf\x00\xbf")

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
    add_stub("ui_message", lambda uc: None)

    # Observe real audio_dsp_pause() without stubbing it so the real `paused` flag is exercised
    if "audio_dsp_pause" in sym:
        pa = sym["audio_dsp_pause"] & ~1
        mu.hook_add(
            UC_HOOK_CODE,
            lambda uc, a, sz, ud: counters.__setitem__("dsp_pause", counters["dsp_pause"] + (1 if uc.reg_read(UC_ARM_REG_R0) else 0)),
            begin=pa, end=pa,
        )

    def call(name, r0=0, r1=0, r2=0):
        mu.reg_write(UC_ARM_REG_SP, SP_TOP)
        mu.reg_write(UC_ARM_REG_LR, STOP | 1)
        mu.reg_write(UC_ARM_REG_R0, r0)
        mu.reg_write(UC_ARM_REG_R1, r1)
        mu.reg_write(UC_ARM_REG_R2, r2)
        mu.emu_start(sym[name] | 1, STOP, timeout=30_000_000)
        if mu.reg_read(UC_ARM_REG_PC) != STOP:
            raise RuntimeError(f"{name} did not return (pc={mu.reg_read(UC_ARM_REG_PC):#x})")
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

    # struct drums layout (firmware/dsp/drums.h): pat(0), bpm(4), level(8), cmd(12), kit(16), kit_gen(20)
    DR_KIT_OFF = 16
    DR_GEN_OFF = 20

    def cmd(line):
        usb_out.clear()
        mu.mem_write(CMD_BUF, line.encode("utf-8") + b"\x00")
        call("command", CMD_BUF)
        return usb_out.decode("utf-8", errors="replace").strip()

    def kitput(slot, data, crc=None):
        """Drive kit upload end-to-end through command() and link_poll()."""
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

    # 1. Upload kit to slot 1 via real command() + link_poll() (verifies protocol-accurate percent-encoding)
    r1 = kitput(1, kit_bytes)
    pct_name = pct_encode(kit_name)
    check("kitput slot 1 stores and activates kit via link_poll", r1 == f"ok kitput 1 {pct_name}", r1)

    r_list = cmd("kitlist")
    check("kitlist reports slot 1 and cur=1", "cur=1 " in r_list and f"1={pct_name}" in r_list, r_list)
    check("Drums UI lab_dr_kit(1) shows kit name", rd_cstr(call("lab_dr_kit", 1)) == kit_name, rd_cstr(call("lab_dr_kit", 1)))
    check("DR.kit points to dr_kit in SDRAM", rd_u32(sym["DR"] + DR_KIT_OFF) == sym["dr_kit"],
          hex(rd_u32(sym["DR"] + DR_KIT_OFF)))

    r_pool = cmd("pool")
    check("pool map marks POOL_KIT sectors with 'k'", "k" in r_pool.split("map=")[-1], r_pool[:80])

    # 2. Protocol percent-encoding matrix (spaces, &, %, punctuation, UTF-8, max 31-byte name)
    special_names = [
        "Rock & Roll",
        "100% Pure! (Live)",
        "Rumpu ÄÖ",
        "A" * 31,
    ]
    enc_ok = True
    enc_detail = []
    for nm in special_names:
        b = make_synthetic_kit(nm)
        exp = pct_encode(nm)
        rr = kitput(3, b)
        rl = cmd("kitlist")
        ui_nm = rd_cstr(call("lab_dr_kit", 3))
        if rr != f"ok kitput 3 {exp}" or f"3={exp}" not in rl or ui_nm != nm:
            enc_ok = False
            enc_detail.append((nm, rr, rl, ui_nm))
    cmd("kitdel 3")
    cmd("dr_kit 1")
    call("prefs_apply")
    check("kit name percent-encoding covers spaces, &, %, punctuation, UTF-8, and 31-byte max",
          enc_ok, str(enc_detail))

    # 3. Sampled audio check: every sample finite
    mu.mem_write(sym["DR"] + 0, struct.pack("<iff", 1, 120.0, 1.0))
    call("drums_cmd", sym["DR"], 1)
    peak, nf = run_audio(16)
    check("drums_process produces finite sampled audio from SDRAM kit", nf == 0 and 0.05 < peak < 1.05,
          f"peak={peak:.3f} nonfinite={nf}")

    # 4. P1 Regression: preset_hold DSP pause ownership preserved across boot/sync/upload/fail, resumed normally
    call("audio_dsp_pause", 1)
    wr_u32(sym["preset_hold"], 1)
    cmd("dr_kit 0")
    call("prefs_apply")
    counters["dsp_pause"] = 0
    cmd("dr_kit 1")
    call("prefs_apply")
    dp_hold_sync = counters["dsp_pause"]
    cur_hold_sync = rd_u32(sym["dr_kit_cur"])
    paused_after_sync = rd_u32(sym["paused"])
    r_hold_put = kitput(2, kit_bytes)
    dp_hold_put = counters["dsp_pause"]
    cur_hold_put = rd_u32(sym["dr_kit_cur"])
    paused_after_put = rd_u32(sym["paused"])
    # Release preset_hold as main loop does, then verify normal switch & upload resume DSP cleanly
    wr_u32(sym["preset_hold"], 0)
    call("audio_dsp_pause", 0)
    counters["dsp_pause"] = 0
    cmd("dr_kit 1")
    call("prefs_apply")
    dp_norm_sync = counters["dsp_pause"]
    cur_norm_sync = rd_u32(sym["dr_kit_cur"])
    paused_normal_sync = rd_u32(sym["paused"])
    r_norm_put = kitput(2, kit_bytes)
    dp_norm_put = counters["dsp_pause"]
    cur_norm_put = rd_u32(sym["dr_kit_cur"])
    paused_normal_put = rd_u32(sym["paused"])
    cmd("kitdel 2")
    cmd("dr_kit 1")
    call("prefs_apply")
    check("preset_hold preserves DSP pause across kit sync/upload; normal switch/upload resumes DSP",
          paused_after_sync == 1 and paused_after_put == 1
          and paused_normal_sync == 0 and paused_normal_put == 0
          and cur_hold_sync == 1 and cur_hold_put == 2 and r_hold_put == f"ok kitput 2 {pct_name}"
          and cur_norm_sync == 1 and cur_norm_put == 2 and r_norm_put == f"ok kitput 2 {pct_name}"
          and dp_hold_sync == 1 and dp_hold_put == 2 and dp_norm_sync == 1 and dp_norm_put == 2,
          f"hold=({paused_after_sync},{paused_after_put},cur={cur_hold_sync}/{cur_hold_put},dp={dp_hold_sync}/{dp_hold_put}) "
          f"normal=({paused_normal_sync},{paused_normal_put},cur={cur_norm_sync}/{cur_norm_put},dp={dp_norm_sync}/{dp_norm_put})")

    # 5. P1 Regression: strict numeric validation rejects malformed/overflow/trailing destructive kit commands
    flash_before = bytes(flash)
    c_valid = zlib.crc32(kit_bytes) & 0xFFFFFFFF
    n_valid = len(kit_bytes)
    bad_cmds = [
        "kitdel 1.5",
        "kitdel 4294967297",       # wraps to 1 without overflow check
        "kitdel 4294967298",       # wraps to 2 without overflow check
        "kitdel 1 extra",
        "kitdel 1abc",
        "kitdel",
        "kitdel 0",
        "kitdel 17",
        f"kitput 4294967297 {n_valid} {c_valid}",  # slot wraps to 1
        f"kitput 1 4294967296 {c_valid}",          # len overflow
        f"kitput 1 {n_valid} 4294967296",          # crc overflow
        f"kitput 1.5 {n_valid} {c_valid}",
        f"kitput 1 {n_valid} {c_valid} extra",
        f"kitput 1 {n_valid}",
        "kitput",
    ]
    bad_replies = [cmd(line) for line in bad_cmds]
    up_active = rd_u32(sym["up"])
    check("malformed/overflow/trailing kitdel and kitput rejected without touching flash, state, or upload",
          all(r.startswith("err kit") for r in bad_replies)
          and bytes(flash) == flash_before and up_active == 0
          and rd_u32(sym["dr_kit_cur"]) == 1 and rd_u32(sym["DR"] + DR_KIT_OFF) == sym["dr_kit"],
          f"replies={bad_replies} flash_same={bytes(flash) == flash_before} up={up_active}")

    # 6. Regression: pooldrop slots (Manager restore) must preserve uploaded POOL_KIT kits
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

    # 7. Regression: selecting an empty kit slot must NOT repeatedly bump kit_gen or cut off audio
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

    # 8. P2 Regression: PCM-only bit-flip in stored flash kit caught by pool_verify() BEFORE DSP pause
    r2 = kitput(2, kit_bytes)
    check("kitput slot 2 succeeds before PCM corruption test", r2 == f"ok kitput 2 {pct_name}", r2)
    pitem = call("pool_get", 8, 1)
    pfile = call("pool_file", pitem)
    flash[pfile + 145] ^= 0x80  # flip 1 bit inside PCM payload (header & voice table remain 100% valid!)
    call("pool_scan")
    call("dr_kits_scan")
    cmd("dr_kit 0")
    call("prefs_apply")
    call("drums_cmd", sym["DR"], 1)
    run_audio(1)

    counters["flash_read"] = 0
    counters["dsp_pause"] = 0
    cmd("dr_kit 2")  # PCM-corrupted slot 2
    call("prefs_apply")
    fr_pcm = counters["flash_read"]
    dp_pcm = counters["dsp_pause"]
    gen_pcm = rd_u32(sym["DR"] + DR_GEN_OFF)
    pcm_peaks, pcm_gens, pcm_nf = [], [], 0
    for _ in range(6):
        call("prefs_apply")
        p, n = run_audio(1)
        pcm_peaks.append(p)
        pcm_gens.append(rd_u32(sym["DR"] + DR_GEN_OFF))
        pcm_nf += n
    check("PCM-only flash corruption detected by pool_verify() before DSP pause with stable Synth fallback",
          rd_u32(sym["DR"] + DR_KIT_OFF) == 0 and rd_u32(sym["dr_kit_cur"]) == 0
          and fr_pcm > 0 and counters["flash_read"] == fr_pcm
          and dp_pcm == 0 and counters["dsp_pause"] == 0
          and pcm_nf == 0 and all(g == gen_pcm for g in pcm_gens)
          and all(p > 0.05 for p in pcm_peaks),
          f"cur={rd_u32(sym['dr_kit_cur'])} fr={fr_pcm}->{counters['flash_read']} dp={counters['dsp_pause']} "
          f"gens={pcm_gens} peaks={[round(x, 3) for x in pcm_peaks]}")

    # 9. Structurally-corrupted metadata with VALID pool record CRC exercises drums_kit_check() directly
    flash[pfile + 145] ^= 0x80                             # restore clean PCM so only metadata is bad
    flash[pfile + 64 + 8:pfile + 64 + 12] = struct.pack("<f", -1.0)
    rec_off = pfile - 64
    meta_whole = zlib.crc32(bytes(flash[pfile:pfile + len(kit_bytes)])) & 0xFFFFFFFF
    meta_whole = meta_whole if meta_whole else 1
    flash[rec_off + 44:rec_off + 48] = struct.pack("<I", meta_whole)
    meta_check = zlib.crc32(bytes(flash[rec_off:rec_off + 60])) & 0xFFFFFFFF
    flash[rec_off + 60:rec_off + 64] = struct.pack("<I", meta_check)
    cmd("dr_kit 0")
    call("prefs_apply")
    counters["flash_read"] = 0
    counters["dsp_pause"] = 0
    cmd("dr_kit 2")
    call("prefs_apply")
    fr_meta = counters["flash_read"]
    call("prefs_apply")
    check("metadata-corrupted flash kit (with valid pool CRC) rejected by drums_kit_check() once without DSP pauses",
          rd_u32(sym["dr_kit_cur"]) == 0 and fr_meta > 0 and counters["flash_read"] == fr_meta
          and counters["dsp_pause"] == 0,
          f"cur={rd_u32(sym['dr_kit_cur'])} fr={fr_meta}->{counters['flash_read']} dp={counters['dsp_pause']}")

    r2_rec = kitput(2, kit_bytes)
    call("drums_cmd", sym["DR"], 1)
    peak_rec, nf_rec = run_audio(16)
    check("valid kitput recovers previously corrupted selected slot",
          r2_rec == f"ok kitput 2 {pct_name}" and rd_u32(sym["DR"] + DR_KIT_OFF) == sym["dr_kit"]
          and rd_u32(sym["dr_kit_cur"]) == 2 and nf_rec == 0 and 0.05 < peak_rec < 1.05,
          f"{r2_rec!r} cur={rd_u32(sym['dr_kit_cur'])} peak={peak_rec:.3f} nf={nf_rec}")

    # 10. Error rejections leave currently playing kit undisturbed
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

    # 11. Delete slots 2 and 1 cleanly (including valid trailing spaces)
    r_del2 = cmd("kitdel 2  ")
    r_del1 = cmd("kitdel  1 ")
    r_list2 = cmd("kitlist")
    check("kitdel removes kits (with valid whitespace), falls back to Synth, updates UI labels",
          r_del2 == "ok kitdel 2" and r_del1 == "ok kitdel 1"
          and "1=" not in r_list2 and "2=" not in r_list2
          and rd_u32(sym["DR"] + DR_KIT_OFF) == 0 and rd_f32(sym["s_dr_kit"]) == 0.0
          and rd_cstr(call("lab_dr_kit", 1)) == "(empty)" and rd_cstr(call("lab_dr_kit", 2)) == "(empty)",
          f"{r_del2!r} {r_del1!r} {r_list2!r}")

    print(f"{'FAIL' if fails else 'PASS'} ({passes} passed, {fails} failed)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
