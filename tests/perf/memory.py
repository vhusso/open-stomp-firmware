"""Build-198 memory contract and allocation-only effect-chain check.

The limits mirror apps/common/app.ld and drivers/fxmods.h. A layout change
requires reviewing this contract; unknown allocated sections fail closed.
USB is part of OCRAM. DTCM stack capacity is a reservation, not a measured peak.
"""
from collections import defaultdict

from elftools.elf.elffile import ELFFile


REGIONS = {
    "ITCM": (0, 0x3F000),
    "DTCM": (0x20000000, 0x20040000),
    "OCRAM": (0x20200000, 0x20240000),
    "RES": (0x600C0000, 0x60100000),
    "SDRAM": (0x80140000, 0x80200000),  # default external shell ends here
    "tuner": (0x80200000, 0x80300000),
    "looper": (0x80700000, 0x82000000),
}
SECTION_POOLS = {
    ".vectors": "ITCM", ".text": "ITCM", ".init_array": "ITCM",
    ".data": "DTCM", ".bss": "DTCM", ".usbram": "OCRAM",
    ".ocram": "OCRAM", ".res": "RES", ".sdram": "SDRAM",
    ".tuner": "tuner", ".looper": "looper",
}
RESERVES = {"ITCM": 48 * 1024, "DTCM": 24 * 1024}
DMA_END = 0x20202000
EFFECT_RAM = REGIONS["looper"][0] - REGIONS["tuner"][1]
LINKER_SYMBOLS = {
    '__data_start', '__data_end', '__data_load', '__bss_start', '__bss_end',
    '__usbram_start', '__usbram_end', '__ocram_start', '__ocram_end',
    '__stack_top', '__modcode_start', '__modcode_end', '__image_end',
}
# (slot, kind, type, name): the same dense chain used by memory-review/alloc.py.
CHAIN = [
    (0, 1, 3, "Yellow Dist"), (1, 1, 1, "Red Comp"), (2, 1, 2, "RS Comp"),
    (3, 5, 3, "Phaser"), (4, 5, 0, "Chorus"), (5, 5, 6, "Rotary"),
    (6, 6, 3, "Mod Delay"), (7, 6, 0, "Digital Delay"),
    (9, 7, 2, "Plate"), (10, 7, 3, "Spring"),
]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def disjoint(ranges, description):
    ranges = sorted((start, end, name) for start, end, name in ranges if end > start)
    for left, right in zip(ranges, ranges[1:]):
        require(left[1] <= right[0], f"{description} overlap: {left[2]} and {right[2]}")


def inspect(elf):
    """Validate the static layout, returning JSON-compatible measurements."""
    require(elf['e_machine'] == 'EM_ARM' and elf.elfclass == 32 and elf.little_endian,
            "expected a little-endian 32-bit ARM ELF")
    table = elf.get_section_by_name('.symtab')
    require(table is not None, "ELF has no symbol table")
    values = {}
    symbol_sizes = defaultdict(int)
    for symbol in table.iter_symbols():
        name, index = symbol.name, symbol['st_shndx']
        if not name or index == 'SHN_UNDEF':
            continue
        if name in LINKER_SYMBOLS:
            if name in values:
                require(values[name] == symbol['st_value'], f"ambiguous linker symbol {name}")
            values[name] = symbol['st_value']
        if isinstance(index, int) and symbol['st_size'] and symbol['st_info']['type'] in ('STT_FUNC', 'STT_OBJECT'):
            section = elf.get_section(index)
            if section['sh_flags'] & 2:
                # Section-qualified sums preserve duplicate local names, without
                # pretending symbol sizes partition sections (aliases can overlap).
                symbol_sizes[f"{section.name}:{name}"] += symbol['st_size']

    def value(name):
        require(name in values, f"missing linker symbol {name}")
        return values[name]

    sections = {}
    intervals = []
    for section in elf.iter_sections():
        if not section['sh_flags'] & 2:
            continue
        name, start, size = section.name, section['sh_addr'], section['sh_size']
        require(name in SECTION_POOLS, f"unknown allocated section {name}: review memory contract")
        require(name not in sections, f"duplicate section {name}")
        low, high = REGIONS[SECTION_POOLS[name]]
        require(low <= start <= start + size <= high, f"{name} outside {SECTION_POOLS[name]} bounds")
        sections[name] = section
        intervals.append((start, start + size, name))
    disjoint(intervals, 'runtime sections')
    for name in SECTION_POOLS:
        require(name in sections, f"missing allocated section {name}")

    def start(name):
        return sections[name]['sh_addr']

    def end(name):
        return start(name) + sections[name]['sh_size']

    for prefix, section in (('data', '.data'), ('bss', '.bss'), ('usbram', '.usbram'), ('ocram', '.ocram')):
        require(value(f'__{prefix}_start') == start(section) and value(f'__{prefix}_end') == end(section),
                f"{section} does not match startup clearing/copy symbols")
    require(start('.vectors') == 0 and start('.data') == REGIONS['DTCM'][0], 'unexpected app origin')
    require(value('__stack_top') == REGIONS['DTCM'][1], 'unexpected stack top')
    require(value('__modcode_end') == REGIONS['ITCM'][1], 'unexpected effect code limit')
    require(start('.res') == REGIONS['RES'][0], 'unexpected resource origin')
    require(start('.sdram') == REGIONS['SDRAM'][0], 'unexpected SDRAM application origin')
    require(start('.tuner') == REGIONS['tuner'][0] and start('.looper') == REGIONS['looper'][0],
            'unexpected tuner/looper origin')
    require(start('.usbram') == REGIONS['OCRAM'][0] and end('.usbram') <= DMA_END,
            'USB DMA exceeds the uncached 8 KiB window')
    # Check the objects too. Dropping CFG_TUSB_MEM_SECTION can shrink .usbram
    # while silently moving a hardware buffer into cached or inaccessible RAM.
    for name in ('_dcd_data', '_ctrl_epbuf', '_cdcd_epbuf', '_midid_epbuf', 'lin_buf_in', 'lin_buf_out'):
        matches = table.get_symbol_by_name(name) or []
        require(len(matches) == 1, f"review TinyUSB DMA layout for {name}")
        obj = matches[0]
        addr = obj['st_value']
        require(start('.usbram') <= addr < addr + obj['st_size'] <= end('.usbram'),
                f"{name} outside USB DMA section")
    require(end('.data') <= start('.bss') and end('.usbram') <= start('.ocram'),
            'invalid runtime section ordering')

    # PT_LOAD physical addresses describe the flash/ITCM load image. NOLOAD
    # sections have no file bytes and must not be counted a second time here.
    segments = [s for s in elf.iter_segments() if s['p_type'] == 'PT_LOAD']
    load_ranges = []
    for segment in segments:
        require(segment['p_filesz'] <= segment['p_memsz'], 'PT_LOAD file exceeds memory size')
        if segment['p_filesz']:
            a, b = segment['p_paddr'], segment['p_paddr'] + segment['p_filesz']
            require(any(low <= a <= b <= high for low, high in (REGIONS['ITCM'], REGIONS['RES'])),
                    'load image outside ITCM/resource flash')
            load_ranges.append((a, b, f"PT_LOAD at {a:#x}"))
    disjoint(load_ranges, 'load segments')
    data_lma = None
    for section in sections.values():
        if not section['sh_size'] or section['sh_type'] == 'SHT_NOBITS':
            continue
        matches = [s for s in segments if s.section_in_segment(section)
                   and s['p_filesz'] and section['sh_offset'] + section['sh_size'] <= s['p_offset'] + s['p_filesz']]
        require(len(matches) == 1, f"{section.name} not covered by exactly one load segment")
        segment = matches[0]
        lma = segment['p_paddr'] + section['sh_addr'] - segment['p_vaddr']
        if section.name == '.data':
            data_lma = lma
        else:
            require(lma == section['sh_addr'], f"unexpected load address for {section.name}")
    require(data_lma == value('__data_load'), '.data LMA differs from startup copy source')
    require(value('__image_end') == data_lma + sections['.data']['sh_size'], 'invalid __image_end')
    require(value('__modcode_start') == (value('__image_end') + 63) & ~63, 'invalid module code alignment')
    require(all(b <= value('__image_end') for a, b, _ in load_ranges if a < REGIONS['ITCM'][1]),
            'ITCM load image extends into effect module reserve')

    code = value('__modcode_end') - value('__modcode_start')
    stack = value('__stack_top') - value('__bss_end')
    free = {'ITCM': code - RESERVES['ITCM'], 'DTCM': stack - RESERVES['DTCM'],
            'USB': DMA_END - end('.usbram')}
    for pool, section in (('OCRAM', '.ocram'), ('RES', '.res'), ('SDRAM', '.sdram'),
                          ('tuner', '.tuner'), ('looper', '.looper')):
        free[pool] = REGIONS[pool][1] - end(section)
    require(all(n >= 0 for n in free.values()), f"hard memory reservation exceeded: {free}")
    return {'free': free, 'sections': {name: sec['sh_size'] for name, sec in sections.items()},
            'symbols': dict(sorted(symbol_sizes.items())),
            'capacity': {'effect_code': code, 'stack_reserved_and_spare': stack,
                         'effect_ram': EFFECT_RAM},
            'layout': 'open-stomp-build198-v1'}


def allocation(path):
    """Exercise the real allocator; effect startup is deliberately stubbed."""
    from arm import Machine

    machine = Machine(path)
    machine.stub('flash_read', 1)  # No external flash files; built-in effects remain available.
    machine.stub('modfx_start', 0)  # Allocation-only: guest initialization is checked elsewhere.
    machine.call('fxreg_build')
    code_size = machine.call('fxmods_code_size')
    require(machine.call('fxmods_ram_free') == EFFECT_RAM, 'unexpected initial effect RAM pool')
    steps = []
    for slot, kind, type_, name in CHAIN:
        machine.call('fxh_want', slot, kind, type_)
        machine.call('fxmods_poll')
        state = machine.call('fxh_state', slot)
        require(state == 2, f"effect-chain allocation failed: {name}, slot {slot}, state {state}")
        code, ram = machine.call('fxmods_code_free'), machine.call('fxmods_ram_free')
        require(0 <= code <= code_size and 0 <= ram <= EFFECT_RAM, 'invalid allocator capacity')
        steps.append({'slot': slot, 'kind': kind, 'type': type_, 'name': name,
                      'state': state, 'free_code': code, 'free_ram': ram})
    # Recheck earlier allocations: a later request must not evict an existing effect.
    require(all(machine.call('fxh_state', slot) == 2 for slot, _, _, _ in CHAIN),
            'effect-chain allocation evicted an earlier effect')
    return {'mode': 'allocation-only; module startup stubbed', 'code_capacity': code_size, 'steps': steps}


def measure(path):
    with open(path, 'rb') as source:
        result = inspect(ELFFile(source))
    result['chain'] = allocation(path)
    require(result['chain']['code_capacity'] == result['capacity']['effect_code'],
            'allocator code capacity disagrees with linker')
    last = result['chain']['steps'][-1]
    result['free'].update(chain_code=last['free_code'], chain_ram=last['free_ram'])
    return result
