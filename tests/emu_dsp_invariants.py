#!/usr/bin/env python3
from __future__ import annotations
"""Verify compiled ARM DSP invariants on v7-ui.elf in Unicorn:

    python3 -I tests/emu_dsp_invariants.py firmware/build/v7-ui.elf

Checks:
  1. proc() places its static dsp_params buffer in OCRAM and keeps extra-instance parameters
     (and installed-module knobs / row / st_mono) live during free-chain reorder ducks even
     after an instance is removed from chain_list.
  2. proc() ISR stack high-water mark stays <= 2,048 B under dual-cab stereo Split + G10 + GEQ stress.
  3. ARM Cab IR (512, 1024, 2048, 4096) and Light Amp (512x512) match float64 direct convolution
     on both engines (0 in DTCM, 1 in OCRAM) with every sample finite.
  4. ARM Cab Length survives 1,000 shorten/restore cycles bit-identically on both engines.
"""
import math
import os
import random
import struct
import sys
import zlib

from elftools.elf.elffile import ELFFile
from unicorn import UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB, Uc, UcError
from unicorn.arm_const import (
    UC_ARM_REG_C1_C0_2,
    UC_ARM_REG_LR,
    UC_ARM_REG_PC,
    UC_ARM_REG_R0,
    UC_ARM_REG_R3,
    UC_ARM_REG_S0,
    UC_ARM_REG_SP,
    UC_CPU_ARM_CORTEX_M7,
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import thumb_it  # noqa: E402

STOP = 0x1FF000
SCRATCH = 0x20240000  # emulator-only region beyond the 256 KB OCRAM
STACK_SCAN = 16384    # paint 16 KB below SP with 0xA5 for exact ISR stack HWM
ISR_STACK_LIMIT = 2048


class ArmElf:
    """Minimal Cortex-M7 Unicorn runner for firmware/build/v7-ui.elf."""

    def __init__(self, path: str):
        self.mu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        self.mu.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M7)
        self.mu.reg_write(UC_ARM_REG_C1_C0_2, 0xF << 20)
        for base, size in (
            (0x00000000, 0x200000),
            (0x20000000, 0x40000),
            (0x20200000, 0x80000),   # 256 KB OCRAM + 256 KB emulator scratch
            (0x60000000, 0x1000000),
            (0x80000000, 0x2000000),
            (0xE0000000, 0x100000),
        ):
            self.mu.mem_map(base, size)

        self.sym: dict[str, int] = {}
        self.func: dict[str, int] = {}
        with open(path, "rb") as f:
            elf = ELFFile(f)
            for seg in elf.iter_segments():
                if seg["p_type"] == "PT_LOAD" and seg["p_filesz"]:
                    self.mu.mem_write(seg["p_vaddr"], seg.data())
            for sec in elf.iter_sections():
                if sec.name == ".data":
                    self.mu.mem_write(sec["sh_addr"], sec.data())
                elif sec.name == ".bss":
                    self.mu.mem_write(sec["sh_addr"], bytes(sec["sh_size"]))
            symtab = elf.get_section_by_name(".symtab")
            for s in symtab.iter_symbols():
                if s["st_shndx"] == "SHN_UNDEF":
                    continue
                self.sym[s.name] = s["st_value"]
                if s["st_info"]["type"] == "STT_FUNC":
                    self.func[s.name] = s["st_value"]
            init = elf.get_section_by_name(".init_array")
            init_pcs = [pc for (pc,) in struct.iter_unpack("<I", init.data())] if init else []
            thumb_it.install(self.mu, elf)

        self.stack = self.sym["__stack_top"]
        for pc in init_pcs:
            self.invoke(pc, ".init_array")

    def invoke(self, pc: int, name: str, timeout_us: int = 30_000_000) -> int:
        self.mu.reg_write(UC_ARM_REG_SP, self.stack)
        self.mu.reg_write(UC_ARM_REG_LR, STOP | 1)
        try:
            self.mu.emu_start(pc | 1, STOP, timeout=timeout_us)
        except UcError as exc:
            raise RuntimeError(f"{name} faulted (pc={self.mu.reg_read(UC_ARM_REG_PC):#x}): {exc}") from exc
        if self.mu.reg_read(UC_ARM_REG_PC) != STOP:
            raise RuntimeError(f"{name} did not return (pc={self.mu.reg_read(UC_ARM_REG_PC):#x})")
        return self.mu.reg_read(UC_ARM_REG_R0)

    def call(self, name: str, *args: int, s0: float | None = None) -> int:
        for i, v in enumerate(args):
            self.mu.reg_write(UC_ARM_REG_R0 + i, v & 0xFFFFFFFF)
        if s0 is not None:
            self.mu.reg_write(UC_ARM_REG_S0, struct.unpack("<I", struct.pack("<f", s0))[0])
        return self.invoke(self.func[name], name)

    def wf(self, name: str, *vals: float, idx: int = 0) -> None:
        self.mu.mem_write(self.sym[name] + 4 * idx, struct.pack(f"<{len(vals)}f", *vals))

    def wi(self, name: str, val: int) -> None:
        self.mu.mem_write(self.sym[name], struct.pack("<i", val))

    def init_audio_chain(self) -> None:
        self.call("dsp_init", s0=48000.0)
        self.call("drums_init", self.sym["DR"])
        self.stack -= 8
        self.mu.mem_write(self.stack, struct.pack("<II", 65536, self.sym["loop_pre"]))
        self.call("looper_init", self.sym["LP"], self.sym["loop_mem"], 2 * 0x637000, self.sym["loop_bk"])
        self.stack += 8
        self.wf("level", 0.75)
        for k in ("gate_on", "drive_on", "amp_on", "cab_on", "eq_on", "mod_on", "delay_on", "rev_on", "geq_on"):
            self.wf(k, 0.0)


def make_osir(length: int, seed: int = 123) -> tuple[bytes, list[float]]:
    rng = random.Random(seed)
    ir = [rng.uniform(-0.3, 0.3) * math.exp(-i / 600.0) for i in range(length)]
    ir[0] = 0.8  # guarantees zero leading-silence skip
    blob = struct.pack(f"<4sIIf{length}f", b"OSIR", 1, length, 48000.0, *ir)
    return blob, [struct.unpack("<f", struct.pack("<f", v))[0] for v in ir]


def make_oslt(n1: int = 512, n2: int = 512, seed: int = 456) -> tuple[bytes, int, dict]:
    rng = random.Random(seed)
    K, R, bias = 32, 2.0, 0.05
    s1 = s2 = 1.0 / 32768.0
    vals = [struct.unpack("<f", struct.pack("<f", math.tanh(-R + 2.0 * R * i / K)))[0] for i in range(K + 1)]
    g1_i = [int(max(-32767, min(32767, round(rng.uniform(-0.3, 0.3) * 32767)))) for _ in range(n1)]
    g2_i = [int(max(-32767, min(32767, round(rng.uniform(-0.3, 0.3) * 32767)))) for _ in range(n2)]
    g1_i[0] = 20000
    g2_i[0] = 20000
    crc_m = 0x12345678
    body = struct.pack(f"<IHHffffI{K + 1}f{n1}h{n2}h", crc_m, n1, n2, s1, s2, R, bias, K, *vals, *g1_i, *g2_i)
    crc = zlib.crc32(body) & 0xFFFFFFFF
    blob = struct.pack("<4sIII", b"OSLT", 1, 16 + len(body), crc) + body
    meta = {
        "g1": [v * s1 for v in g1_i],
        "g2": [v * s2 for v in g2_i],
        "vals": vals,
        "K": K,
        "R": R,
        "bias": struct.unpack("<f", struct.pack("<f", bias))[0],
    }
    return blob, crc_m, meta


def direct_conv(x: list[float], h: list[float]) -> list[float]:
    n, m = len(x), len(h)
    out = [0.0] * n
    for i in range(n):
        acc = 0.0
        kmax = min(i + 1, m)
        for k in range(kmax):
            acc += x[i - k] * h[k]
        out[i] = acc
    return out


def rms_err_db(got: list[float], ref: list[float]) -> float:
    err2 = sum((a - b) * (a - b) for a, b in zip(got, ref))
    ref2 = sum(b * b for b in ref)
    if err2 == 0.0:
        return float("-inf")
    return 10.0 * math.log10(err2 / max(ref2, 1e-30))


def check_reorder_duck_live_params(path: str) -> tuple[bool, str]:
    """Verify proc() keeps dsp_params in OCRAM and updates inactive/reordered instances live."""
    def run_variant(boost_during_duck: bool) -> tuple[list[float], int, bytes]:
        cpu = ArmElf(path)
        cpu.init_audio_chain()
        # Start with free chain [eq2] (instance 10 -> x[2]), 10-band EQ at 0 dB.
        cpu.wi("chain_len", 1)
        cpu.mu.mem_write(cpu.sym["chain_list"], bytes([10]))
        cpu.wf("x_on", 1.0, idx=2)
        cpu.wf("x_type", 2.0, idx=2)
        cpu.wf("xk", *([0.0] * 16), idx=2 * 16)
        cpu.wf("gate_thr", -42.5)
        cpu.wf("p_vol", -3.5)

        captured_p = [0]
        captured_bytes = [b""]
        dsp_entry = cpu.func["dsp_process"] & ~1

        def on_dsp_entry(uc, addr, size, _):
            if (addr & ~1) == dsp_entry:
                p_addr = uc.reg_read(UC_ARM_REG_R3)
                captured_p[0] = p_addr
                captured_bytes[0] = bytes(uc.mem_read(p_addr, 1508))

        hook = cpu.mu.hook_add(UC_HOOK_CODE, on_dsp_entry, begin=dsp_entry, end=dsp_entry + 2)
        inp, out_l, out_r = SCRATCH, SCRATCH + 512, SCRATCH + 1024

        # Settle chain [10] over 24 blocks so startup fade-in is complete.
        for blk in range(24):
            sig = [0.15 * math.sin(2.0 * math.pi * 440.0 * (blk * 32 + j) / 48000.0) for j in range(32)]
            cpu.mu.mem_write(inp, struct.pack("<32f", *sig))
            cpu.call("proc", inp, out_l, out_r, 32)

        # Remove eq2 (10) from chain_list -> replace with eq (4). During the 8 ms reorder duck,
        # dsp_process continues running the OLD chain [10], so x[2] MUST still be copied live!
        cpu.mu.mem_write(cpu.sym["chain_list"], bytes([4]))
        cpu.wf("eq_on", 1.0)
        if boost_during_duck:
            cpu.wf("xk", 12.0, idx=2 * 16 + 10)  # eq2 10-band level -> +12 dB
            cpu.wf("mk", 0.75, idx=0)            # od installed-module knob 0 (even with built-in od_type=0)
            cpu.wf("chain_row", 1.0, idx=10)     # row[10] = 1
            cpu.wf("st_mono", 1.0, idx=10)       # st_mono[10] = 1

        duck_out: list[float] = []
        for blk in range(24, 32):
            sig = [0.15 * math.sin(2.0 * math.pi * 440.0 * (blk * 32 + j) / 48000.0) for j in range(32)]
            cpu.mu.mem_write(inp, struct.pack("<32f", *sig))
            cpu.call("proc", inp, out_l, out_r, 32)
            duck_out.extend(struct.unpack("<32f", bytes(cpu.mu.mem_read(out_l, 128))))

        cpu.mu.hook_del(hook)
        return duck_out, captured_p[0], captured_bytes[0]

    out_flat, p_flat, bytes_flat = run_variant(False)
    out_boost, p_boost, bytes_boost = run_variant(True)

    if not all(math.isfinite(v) for v in out_flat + out_boost):
        return False, "non-finite samples during reorder duck"
    if not (0x20200000 <= p_boost < 0x20240000):
        return False, f"dsp_params at {p_boost:#x}, expected static OCRAM 0x20200000..0x20240000"

    rms_flat = math.sqrt(sum(v * v for v in out_flat) / len(out_flat))
    rms_boost = math.sqrt(sum(v * v for v in out_boost) / len(out_boost))
    ratio = rms_boost / max(rms_flat, 1e-12)
    # EQ level glides smoothly (~10 ms) during the 8 ms reorder duck; stale x[2] stays at 1.000x.
    if ratio < 1.2:
        return False, f"stale x[2] during reorder duck (rms ratio={ratio:.3f}, flat={rms_flat:.4f}, boost={rms_boost:.4f})"

    # Verify mk[0][0], row[10], and st_mono[10] also updated in static dsp_params.
    # Locate the unique sentinel words gate_thresh_db (-42.5) at offset 4 and vol_db (-3.5) near the tail.
    gate_thr = struct.unpack_from("<f", bytes_boost, 4)[0]
    vol_db = struct.unpack_from("<f", bytes_boost, len(bytes_boost) - 8)[0]
    if abs(gate_thr - (-42.5)) > 1e-5 or abs(vol_db - (-3.5)) > 1e-5:
        return False, f"unexpected dsp_params layout (gate_thr={gate_thr}, vol_db={vol_db})"

    # Tail of struct dsp_params (os_dsp.h):
    #   float mk[4][8] (128 B), int8_t row[21], int8_t st_mono[21], uint8_t tails, [1 B pad], float vol_db, float *meter
    tail_base = len(bytes_boost) - 8 - 44 - 128
    mk0_0 = struct.unpack_from("<f", bytes_boost, tail_base)[0]
    row10 = struct.unpack_from("<b", bytes_boost, tail_base + 128 + 10)[0]
    mono10 = struct.unpack_from("<b", bytes_boost, tail_base + 128 + 21 + 10)[0]
    if abs(mk0_0 - 0.75) > 1e-6 or row10 != 1 or mono10 != 1:
        return False, f"stale tail fields in dsp_params (mk[0][0]={mk0_0}, row[10]={row10}, st_mono[10]={mono10})"
    if bytes_flat[tail_base:tail_base + 4] == bytes_boost[tail_base:tail_base + 4]:
        return False, "mk[0][0] did not change between variants"

    return True, f"p={p_boost:#x}, duck rms ratio={ratio:.2f}x, mk/row/st_mono live"


def check_isr_stack_hwm(path: str) -> tuple[bool, str]:
    """Verify exact ARM ISR stack high-water under dual-cab stereo Split + G10 + GEQ stress."""
    cpu = ArmElf(path)
    cpu.init_audio_chain()

    blob = SCRATCH + 4096
    ir1, _ = make_osir(4096, 1)
    cpu.mu.mem_write(blob, ir1)
    if cpu.call("ir_load_at", 0, blob, len(ir1)) != 0:
        return False, "ir_load_at(0) failed"
    ir2, _ = make_osir(1024, 2)
    cpu.mu.mem_write(blob, ir2)
    if cpu.call("ir_load_at", 1, blob, len(ir2)) != 0:
        return False, "ir_load_at(1) failed"

    eq10 = (2.0, -3.0, 5.0, -4.0, 3.0, 5.0, -6.0, 4.0, -7.0, 2.0, -1.0)
    cpu.wi("chain_len", 4)
    cpu.mu.mem_write(cpu.sym["chain_list"], bytes([18, 3, 20, 4]))  # Split, Cab1, Cab2, EQ
    cpu.wf("chain_row", 1.0, idx=3)
    cpu.wf("chain_row", 2.0, idx=20)
    cpu.wf("x_on", 1.0, idx=10)
    cpu.wf("xk", 0.0, 0.0, -1.0, 1.0, idx=10 * 16)
    cpu.wf("cab_on", 1.0)
    cpu.wf("cab_lcut", 90.0)
    cpu.wf("cab_hcut", 7500.0)
    cpu.wf("x_on", 1.0, idx=12)
    cpu.wf("xk", 0.0, 80.0, 8000.0, idx=12 * 16)
    cpu.wf("eq_on", 1.0)
    cpu.wf("eq_type", 2.0)
    cpu.wf("eq_g10", *eq10)
    cpu.wf("geq_on", 1.0)
    cpu.wf("geq", 80.0, 2.0, 120.0, -2.0, 400.0, 1.0, 3.0, 1000.0, 1.0, -2.0, 3000.0, 1.0, 1.5, 5000.0, 10000.0, 0.0)
    cpu.wi("out_st", 1)
    cpu.wi("mtr_on", 1)

    inp, out_l, out_r = SCRATCH, SCRATCH + 512, SCRATCH + 1024
    sp_base = cpu.stack
    cpu.mu.mem_write(sp_base - STACK_SCAN, b"\xa5" * STACK_SCAN)

    rng = random.Random(2027)
    peak = 0.0
    for i in range(64):
        s = [0.15 * math.sin(2.0 * math.pi * 220.0 * (i * 32 + j) / 48000.0) + rng.uniform(-0.05, 0.05) for j in range(32)]
        cpu.mu.mem_write(inp, struct.pack("<32f", *s))
        cpu.call("proc", inp, out_l, out_r, 32)
        vals = struct.unpack("<64f", bytes(cpu.mu.mem_read(out_l, 128)) + bytes(cpu.mu.mem_read(out_r, 128)))
        if not all(math.isfinite(v) for v in vals):
            return False, f"non-finite output at block {i}"
        peak = max(peak, max(abs(v) for v in vals))

    stack_mem = bytes(cpu.mu.mem_read(sp_base - STACK_SCAN, STACK_SCAN))
    first_touched = next((idx for idx, b in enumerate(stack_mem) if b != 0xA5), STACK_SCAN)
    hwm = STACK_SCAN - first_touched
    if peak < 1e-4:
        return False, f"silent output (peak={peak:.2e})"
    if hwm > ISR_STACK_LIMIT:
        return False, f"ISR stack HWM {hwm} B > limit {ISR_STACK_LIMIT} B"
    return True, f"hwm={hwm} B <= {ISR_STACK_LIMIT} B, peak={peak:.3f}"


def check_arm_cab_and_light_accuracy(path: str) -> tuple[bool, str]:
    """Verify ARM Cab IR and Light Amp convolution accuracy vs float64 reference on both engines."""
    cpu = ArmElf(path)
    blob = SCRATCH + 4096
    inp = SCRATCH
    outp = SCRATCH + 1024

    rng = random.Random(99)
    n_blocks = 5
    x = [struct.unpack("<f", struct.pack("<f", rng.uniform(-0.4, 0.4)))[0] for _ in range(n_blocks * 32)]

    worst_cab_db = -999.0
    for en in (0, 1):
        for length in (512, 1024, 2048, 4096):
            ir_blob, ir = make_osir(length, seed=100 + en * 10 + length)
            cpu.mu.mem_write(blob, ir_blob)
            if cpu.call("ir_load_at", en, blob, len(ir_blob)) != 0:
                return False, f"ir_load_at({en}, {length}) failed"
            cpu.call("ir_set_len_at", en, 0)
            cpu.call("ir_reset_at", en)
            got: list[float] = []
            for b in range(n_blocks):
                cpu.mu.mem_write(inp, struct.pack("<32f", *x[b * 32:(b + 1) * 32]))
                cpu.call("ir_process_at", en, inp, outp, 32)
                got.extend(struct.unpack("<32f", bytes(cpu.mu.mem_read(outp, 128))))
            if not all(math.isfinite(v) for v in got):
                return False, f"non-finite Cab output (en={en}, len={length})"
            ref = direct_conv(x, ir)
            db = rms_err_db(got, ref)
            worst_cab_db = max(worst_cab_db, db)
            if db > -110.0:
                return False, f"Cab accuracy regression en={en} len={length}: {db:.2f} dB > -110 dB"

    worst_light_db = -999.0
    for en in (0, 1):
        oslt, crc_m, meta = make_oslt(512, 512, seed=456 + en)
        cpu.mu.mem_write(blob, oslt)
        if cpu.call("light_load_at", en, blob, len(oslt), crc_m) != 0:
            return False, f"light_load_at({en}) failed"
        cpu.call("light_reset_at", en)
        got = []
        for b in range(n_blocks):
            cpu.mu.mem_write(inp, struct.pack("<32f", *x[b * 32:(b + 1) * 32]))
            cpu.call("light_process_at", en, inp, outp, 32)
            got.extend(struct.unpack("<32f", bytes(cpu.mu.mem_read(outp, 128))))
        if not all(math.isfinite(v) for v in got):
            return False, f"non-finite Light output (en={en})"

        def curve_f64(u: float) -> float:
            t = (u + meta["R"]) * (meta["K"] / (2.0 * meta["R"]))
            if t <= 0.0:
                return meta["vals"][0]
            if t >= meta["K"]:
                return meta["vals"][meta["K"]]
            idx = int(t)
            fr = t - idx
            return meta["vals"][idx] + (meta["vals"][idx + 1] - meta["vals"][idx]) * fr

        fb = curve_f64(meta["bias"])
        stage1 = direct_conv(x, meta["g1"])
        nl = [curve_f64(v + meta["bias"]) - fb for v in stage1]
        ref = direct_conv(nl, meta["g2"])
        db = rms_err_db(got, ref)
        worst_light_db = max(worst_light_db, db)
        if db > -95.0:
            return False, f"Light accuracy regression en={en}: {db:.2f} dB > -95 dB"

    return True, f"worst Cab={worst_cab_db:.1f} dB, worst Light={worst_light_db:.1f} dB (both engines)"


def check_cab_length_drift(path: str) -> tuple[bool, str]:
    """Verify 1,000 Cab Length shorten/restore cycles restore bit-identical output on both engines."""
    cpu = ArmElf(path)
    blob = SCRATCH + 4096
    inp = SCRATCH
    outp = SCRATCH + 1024

    rng = random.Random(314)
    n_blocks = 5
    x = [struct.unpack("<f", struct.pack("<f", rng.uniform(-0.4, 0.4)))[0] for _ in range(n_blocks * 32)]

    for en in (0, 1):
        ir_blob, _ = make_osir(4096, seed=700 + en)
        cpu.mu.mem_write(blob, ir_blob)
        if cpu.call("ir_load_at", en, blob, len(ir_blob)) != 0:
            return False, f"ir_load_at({en}) failed"
        cpu.call("ir_set_len_at", en, 0)
        cpu.call("ir_reset_at", en)

        def run_signal() -> bytes:
            raw = bytearray()
            for b in range(n_blocks):
                cpu.mu.mem_write(inp, struct.pack("<32f", *x[b * 32:(b + 1) * 32]))
                cpu.call("ir_process_at", en, inp, outp, 32)
                raw.extend(cpu.mu.mem_read(outp, 128))
            return bytes(raw)

        before = run_signal()
        for _ in range(1000):
            cpu.call("ir_set_len_at", en, 512)
            cpu.call("ir_set_len_at", en, 0)
        cpu.call("ir_reset_at", en)
        after = run_signal()

        if before != after:
            b_f = struct.unpack(f"<{n_blocks * 32}f", before)
            a_f = struct.unpack(f"<{n_blocks * 32}f", after)
            max_d = max(abs(u - v) for u, v in zip(b_f, a_f))
            return False, f"en={en} drifted after 1,000 cycles (max |diff|={max_d:.3e})"

    return True, "0 ULP drift after 1,000 cycles on engines 0 and 1"


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else "firmware/build/v7-ui.elf"
    ok = True

    def run(label: str, fn):
        nonlocal ok
        try:
            passed, detail = fn(path)
        except Exception as exc:
            passed, detail = False, f"{type(exc).__name__}: {exc}"
        if not passed:
            ok = False
        print(f"{'PASS' if passed else 'FAIL'}  {label} ({detail})")

    run("ISR dsp_params OCRAM placement and live reorder-duck updates", check_reorder_duck_live_params)
    run("ISR stack high-water under dual-cab stereo stress", check_isr_stack_hwm)
    run("ARM Cab IR and Light Amp accuracy vs float64", check_arm_cab_and_light_accuracy)
    run("ARM Cab Length 1,000-cycle exact restoration", check_cab_length_drift)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
