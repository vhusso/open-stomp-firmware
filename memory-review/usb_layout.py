"""Check the optional USB relocation in a linked Open Stomp v7-ui image."""
import sys
from elftools.elf.elffile import ELFFile


def check(path):
    with open(path, 'rb') as f:
        elf = ELFFile(f)
        table = elf.get_section_by_name('.symtab')
        groups = [
            ('.usbram', 0x20200000, 0x20202000,
             ['_ctrl_epbuf', '_cdcd_epbuf', '_midid_epbuf', 'lin_buf_in', 'lin_buf_out']),
            ('.ocram', 0x20202000, 0x20240000,
             ['_cdcd_itf', '_midid_itf', 'ep_in_sw_buf', 'ep_out_sw_buf']),
        ]
        for section, start, end, names in groups:
            for name in names:
                matches = table.get_symbol_by_name(name) or []
                if len(matches) != 1:
                    raise SystemExit(f'{path}: expected one {name} symbol, found {len(matches)}')
                obj = matches[0]
                addr, size = obj['st_value'], obj['st_size']
                actual = elf.get_section(obj['st_shndx']).name
                if actual != section or not start <= addr < addr + size <= end:
                    raise SystemExit(f'{path}: {name} in {actual} at {addr:#x} outside expected {section} range')
                print(f'{path} {name:16} {section:8} {addr:#x} {size:5} bytes')


if __name__ == '__main__':
    if len(sys.argv) < 2:
        raise SystemExit('Usage: python3 usb_layout.py patched.elf [other-patched.elf ...]')
    for image in sys.argv[1:]:
        check(image)
