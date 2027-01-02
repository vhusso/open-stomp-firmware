"""Check that a representative dense ten-effect chain fits the real firmware allocator on v7-ui.elf.

    python3 -I tests/emu_chain_alloc.py firmware/build/v7-ui.elf

The linker script asserts at least 48 KiB of ITCM for effect modules, which can still pass when a
dense chain runs out of module code space at runtime. This loads the linked ELF into Unicorn with
empty external flash (flash_read -> 1) and stubbed module startup (modfx_start -> 0), builds the
built-in effect registry, requests ten effects in sequence, and checks that every slot stays ready
without evicting earlier effects.
"""
import struct
import sys

from elftools.elf.elffile import ELFFile
from unicorn import UC_ARCH_ARM, UC_MODE_MCLASS, UC_MODE_THUMB, Uc, UcError
from unicorn.arm_const import (UC_ARM_REG_C1_C0_2, UC_ARM_REG_LR, UC_ARM_REG_PC,
                               UC_ARM_REG_R0, UC_ARM_REG_SP, UC_CPU_ARM_CORTEX_M7)

STOP = 0x1FF000
EFFECT_RAM = 0x400000  # 0x80300000 .. 0x80700000 (drivers/fxmods.h)
# (slot, kind, type, name): dense ten-effect chain across Drive, Mod, Delay and Reverb.
CHAIN = [
    (0, 1, 3, "Yellow Dist"), (1, 1, 1, "Red Comp"), (2, 1, 2, "RS Comp"),
    (3, 5, 3, "Phaser"), (4, 5, 0, "Chorus"), (5, 5, 6, "Rotary"),
    (6, 6, 3, "Mod Delay"), (7, 6, 0, "Digital Delay"),
    (9, 7, 2, "Plate"), (10, 7, 3, "Spring"),
]


def run_chain(path, chain=CHAIN, timeout_us=30_000_000):
    """Run the real firmware allocator over chain (module startup stubbed) and return step measurements."""
    mu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    mu.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M7)
    mu.reg_write(UC_ARM_REG_C1_C0_2, 0xF << 20)
    for base, size in ((0, 0x200000), (0x20000000, 0x40000), (0x20200000, 0x40000),
                       (0x600C0000, 0x40000), (0x80000000, 0x2000000), (0xE0000000, 0x100000)):
        mu.mem_map(base, size)

    with open(path, "rb") as src:
        elf = ELFFile(src)
        for seg in elf.iter_segments():
            if seg["p_type"] == "PT_LOAD" and seg["p_filesz"]:
                mu.mem_write(seg["p_vaddr"], seg.data())
        sym = {s.name: s["st_value"] for s in elf.get_section_by_name(".symtab").iter_symbols()
               if s["st_shndx"] != "SHN_UNDEF"}
        init = elf.get_section_by_name(".init_array")
        init_pcs = [pc for (pc,) in struct.iter_unpack("<I", init.data())] if init else []

    stack = sym["__stack_top"]

    def invoke(pc, name):
        mu.reg_write(UC_ARM_REG_SP, stack)
        mu.reg_write(UC_ARM_REG_LR, STOP | 1)
        # Wall timeout avoids Unicorn's instruction-limit bug in Thumb IT blocks (tests/thumb_it.py).
        try:
            mu.emu_start(pc | 1, STOP, timeout=timeout_us)
        except UcError as exc:
            raise RuntimeError(f"{name} faulted (pc={mu.reg_read(UC_ARM_REG_PC):#x}): {exc}") from exc
        if mu.reg_read(UC_ARM_REG_PC) != STOP:
            raise RuntimeError(f"{name} did not return (pc={mu.reg_read(UC_ARM_REG_PC):#x})")
        return mu.reg_read(UC_ARM_REG_R0)

    def call(name, *args):
        for i, v in enumerate(args):
            mu.reg_write(UC_ARM_REG_R0 + i, v)
        return invoke(sym[name], name)

    for pc in init_pcs:
        invoke(pc, ".init_array")

    for name, val in (("flash_read", 1), ("modfx_start", 0)):
        addr = sym[name] & ~1
        mu.mem_write(addr, bytes((val, 0x20, 0x70, 0x47)))  # MOVS r0, #val; BX lr
        mu.ctl_remove_cache(addr, addr + 4)

    expected_code = sym["__modcode_end"] - sym["__modcode_start"]
    call("fxreg_build")
    code_capacity = call("fxmods_code_size")
    ram_capacity = call("fxmods_ram_free")

    steps = []
    for slot, kind, type_, name in chain:
        call("fxh_want", slot, kind, type_)
        call("fxmods_poll")
        state = call("fxh_state", slot)
        code = call("fxmods_code_free")
        ram = call("fxmods_ram_free")
        steps.append({"slot": slot, "kind": kind, "type": type_, "name": name,
                      "state": state, "free_code": code, "free_ram": ram})

    evicted = [name for slot, _, _, name in chain if call("fxh_state", slot) != 2]
    return {
        "expected_code": expected_code,
        "code_capacity": code_capacity,
        "ram_capacity": ram_capacity,
        "steps": steps,
        "evicted": evicted,
    }


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "firmware/build/v7-ui.elf"
    ok = True

    def check(label, cond, detail=""):
        nonlocal ok
        if not cond:
            ok = False
        print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f" ({detail})" if detail else ""))

    try:
        res = run_chain(path)
    except RuntimeError as exc:
        sys.exit(f"FAIL  {exc}")

    code_size = res["code_capacity"]
    ram_start = res["ram_capacity"]
    check("allocator capacity matches linker symbols",
          code_size == res["expected_code"] and ram_start == EFFECT_RAM,
          f"code={code_size} B, ram={ram_start} B")

    failed = [f"{s['name']} slot {s['slot']} state {s['state']}" for s in res["steps"] if s["state"] != 2]
    bounds_ok = all(0 <= s["free_code"] <= code_size and 0 <= s["free_ram"] <= EFFECT_RAM for s in res["steps"])
    last = res["steps"][-1]
    check("dense ten-effect chain fits in effect ITCM and RAM",
          not failed and bounds_ok,
          ", ".join(failed) if failed else f"code_free={last['free_code']} B, ram_free={last['free_ram']} B")

    check("later effects do not evict earlier slots", not res["evicted"], ", ".join(res["evicted"]))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
