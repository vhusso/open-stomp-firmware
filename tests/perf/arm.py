"""Call the firmware's C entry points on a Unicorn Cortex-M7."""
import struct

from elftools.elf.elffile import ELFFile
from unicorn import Uc, UcError, UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB
from unicorn.arm_const import (UC_ARM_REG_C1_C0_2, UC_ARM_REG_LR, UC_ARM_REG_PC,
                               UC_ARM_REG_R0, UC_ARM_REG_SP, UC_CPU_ARM_CORTEX_M7)


SCRATCH = 0x10000000   # Test buffers outside the firmware's address space
STOP = 0x1ff000        # Return address outside both the app and standalone NAM image


class Machine:
    def __init__(self, path):
        self.ticks = 0
        self._hook = None
        self.mu = mu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        mu.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M7)
        mu.reg_write(UC_ARM_REG_C1_C0_2, 0xf << 20)  # Enable the FPU
        for base, size in ((0, 0x200000), (SCRATCH, 0x100000), (0x20000000, 0x40000),
                           (0x20200000, 0x40000), (0x600c0000, 0x40000), (0x80000000, 0x2000000),
                           (0xe0000000, 0x100000)):
            mu.mem_map(base, size)
        with open(path, "rb") as src:
            elf = ELFFile(src)
            # Start after the boot copy. Fresh mappings already zero BSS and OCRAM.
            for seg in elf.iter_segments():
                if seg["p_type"] == "PT_LOAD" and seg["p_filesz"]:
                    mu.mem_write(seg["p_vaddr"], seg.data())
            self.symbols = {s.name: s["st_value"] for s in elf.get_section_by_name(".symtab").iter_symbols()
                            if s["st_shndx"] != "SHN_UNDEF"}
            self.stack = self.symbols.get("__stack_top", 0x20040000)
            init = elf.get_section_by_name(".init_array")
            if init:
                for (pc,) in struct.iter_unpack("<I", init.data()):
                    self._invoke(pc, ".init_array")

    def stub(self, name, return_value):
        """Replace one function with Thumb MOVS r0, #imm8 and BX lr."""
        address = self.symbols[name] & ~1
        self.mu.mem_write(address, bytes((return_value, 0x20, 0x70, 0x47)))
        self.mu.ctl_remove_cache(address, address + 4)

    def _instruction(self, mu, address, size, data):
        self.ticks += 1

    def call(self, name, *args, count=False):
        """Pass up to four integer/pointer arguments and return r0. Count instruction callbacks on request."""
        if len(args) > 4:
            raise ValueError(f"{name} requires stack arguments")
        if count != (self._hook is not None):
            if count:
                self._hook = self.mu.hook_add(UC_HOOK_CODE, self._instruction)
            else:
                self.mu.hook_del(self._hook)
                self._hook = None
            self.mu.ctl_flush_tb()  # Previously translated code would keep the old hook setting.
        for i, value in enumerate(args):
            self.mu.reg_write(UC_ARM_REG_R0 + i, value)
        self.ticks = 0
        result = self._invoke(self.symbols[name], name)
        if count and not self.ticks:
            raise RuntimeError(f"No instructions counted in {name}")
        return result

    def _invoke(self, pc, name):
        mu = self.mu
        mu.reg_write(UC_ARM_REG_SP, self.stack)
        mu.reg_write(UC_ARM_REG_LR, STOP | 1)
        # A wall timeout avoids Unicorn's instruction limit bug in Thumb IT blocks (tests/thumb_it.py).
        try:
            mu.emu_start(pc | 1, STOP, timeout=120_000_000)
        except UcError as exc:
            raise RuntimeError(f"{name} faulted (pc={mu.reg_read(UC_ARM_REG_PC):#x}): {exc}") from exc
        end = mu.reg_read(UC_ARM_REG_PC)
        if end != STOP:
            raise RuntimeError(f"{name} did not return (pc={end:#x})")
        return mu.reg_read(UC_ARM_REG_R0)
