from unicorn import *
from unicorn.arm_const import *
from elftools.elf.elffile import ELFFile
import random,struct,sys,hashlib,math
def model(c,L=8,k=3,h=16):
    rng=random.Random(434)
    n=c+L*(k*c*c+3*c+c*c)+h*c+1
    return (struct.pack('<4s4I2f32x',b'OSNM',1,c,L,h,1,48000)
            +b''.join(struct.pack('<IIf',k,1<<i,.1) for i in range(L))
            +struct.pack('<%df'%n,*(rng.uniform(-.25,.25) for _ in range(n))))
def bench(file):
    u=Uc(UC_ARCH_ARM,UC_MODE_THUMB|UC_MODE_MCLASS)
    u.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M7)
    u.mem_map(0,0x200000)
    u.reg_write(UC_ARM_REG_C1_C0_2,0xf00000)
    with open(file+'.elf','rb') as f:
        elf=ELFFile(f)
        for seg in elf.iter_segments():
            if seg['p_type']=='PT_LOAD': u.mem_write(seg['p_vaddr'],seg.data())
        sym={s.name:s['st_value'] for s in elf.get_section_by_name('.symtab').iter_symbols()}
        init=elf.get_section_by_name('.init_array')
        ctors=[x[0] for x in struct.iter_unpack('<I',init.data())] if init else []
    def call(pc,*args):
        for i,v in enumerate(args): u.reg_write(UC_ARM_REG_R0+i,v)
        u.reg_write(UC_ARM_REG_SP,0x1ff000)
        u.reg_write(UC_ARM_REG_LR,0x90001)
        u.emu_start(pc,0x90000)
        return u.reg_read(UC_ARM_REG_R0)
    for pc in ctors:call(pc)
    rng=random.Random(53)
    for c in (2,3,4,8):
        for L,k,h in [(1,1,1),(4,2,7),(8,3,16),(5,5,32),(2,9,3)]:
            blob=model(c,L,k,h)
            u.mem_write(0x100000,blob)
            for e in [0,1]:
                assert call(sym['nam_load_at'],e,0x100000,len(blob))==0
                for n in [1,2,3,4,5,7,8,15,16,31,32,33,63,64,127,255,513]:
                    x=struct.pack('<%df'%n,*(rng.uniform(-.45,.45) for _ in range(n)))
                    u.mem_write(0x110000,x)
                    call(sym['nam_process_at'],e,0x110000,0x110000,n)
                    out=bytes(u.mem_read(0x110000,4*n))
                    key=(c,L,k,h,e,n)
                    assert all(math.isfinite(a) for a in struct.unpack('<%df'%n,out))
                    assert reference.setdefault(key,out)==out, key
        print(file,c,'PASS',flush=True)
reference={}
bench('main')
bench('candidate')
print(len(reference),'cases',sum(len(v) for v in reference.values())//4,'samples')
