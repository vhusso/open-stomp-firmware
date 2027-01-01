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
    rng=random.Random(43)
    data=struct.pack('<32f',*(rng.uniform(-.45,.45) for _ in range(32)))
    u.mem_write(0x110000,data)
    def count(*args):
        nonlocal ticks
        ticks+=1
    for c in (2,3,4,8,"A2"):
        blob=model(c) if c!="A2" else open("A2.osnam","rb").read()
        u.mem_write(0x100000,blob)
        assert call(sym['nam_load_at'],0,0x100000,len(blob))==0
        out=b''
        costs=[]
        for block in range(10):
            ticks=0
            u.ctl_flush_tb()
            if block>=2: h=u.hook_add(UC_HOOK_CODE,count)
            call(sym['nam_process_at'],0,0x110000,0x120000,32)
            if block>=2:
                u.hook_del(h)
                costs.append(ticks)
            out+=u.mem_read(0x120000,128)
        assert all(math.isfinite(x) for x in struct.unpack('<320f',out)) and any(out)
        assert reference.setdefault(c,out)==out, (file,c)
        print(file,c,sum(costs)/len(costs),min(costs),max(costs),hashlib.sha256(out).hexdigest()[:16],flush=True)
reference={}
if __name__ == "__main__":
    for f in sys.argv[1:]:bench(f)
