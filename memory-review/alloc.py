if not __debug__: raise SystemExit("Run without Python optimization")
from unicorn import *
from unicorn.arm_const import *
from elftools.elf.elffile import ELFFile
import struct,sys
def bench(file):
    u=Uc(UC_ARCH_ARM,UC_MODE_THUMB|UC_MODE_MCLASS)
    u.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M7)
    for a,n in ((0,0x100000),(0x20000000,0x300000),(0x60000000,0x200000),(0x80000000,0x800000),(0xe0000000,0x100000)):u.mem_map(a,n)
    u.reg_write(UC_ARM_REG_C1_C0_2,0xf00000)
    with open(file,'rb') as f:
        elf=ELFFile(f)
        for seg in elf.iter_segments():
            if seg['p_type']=='PT_LOAD': u.mem_write(seg['p_vaddr'],seg.data())
        sym={s.name:s['st_value'] for s in elf.get_section_by_name('.symtab').iter_symbols()}
    def call(pc,*args):
        for i,v in enumerate(args): u.reg_write(UC_ARM_REG_R0+i,v)
        u.reg_write(UC_ARM_REG_SP,0x20040000)
        u.reg_write(UC_ARM_REG_LR,0x90001)
        u.emu_start(sym[pc]|1,0x90000,count=30000000)
        assert u.reg_read(UC_ARM_REG_PC)==0x90000
        return u.reg_read(UC_ARM_REG_R0)
    for name,val in [('flash_read',1),('modfx_start',0)]:
        u.mem_write(sym[name]&~1,bytes([val,0x20,0x70,0x47]))
    call('fxreg_build')
    print(file,call('fxreg_count'),call('fxmods_code_size'))
    for i,k,t in [(0,1,3),(1,1,1),(2,1,2),(3,5,3),(4,5,0),(5,5,6),(6,6,3),(7,6,0),(9,7,2),(10,7,3)]:
        call('fxh_want',i,k,t)
        call('fxmods_poll')
        print(i,call('fxh_state',i),call('fxmods_code_free'),call('fxmods_ram_free'))
for f in sys.argv[1:]:bench(f)
