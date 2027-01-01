#!/usr/bin/env python3
"""Compare build 198 v7-ui ELFs. Optionally require named pools to retain baseline capacity."""
from pathlib import Path
import argparse
from elftools.elf.elffile import ELFFile

def free(path):
    with open(path, 'rb') as src:
        elf = ELFFile(src)
        symbols = {s.name:s['st_value'] for s in elf.get_section_by_name('.symtab').iter_symbols()}
        def remaining(section, limit):
            sec = elf.get_section_by_name(section)
            return limit - sec['sh_addr'] - sec['sh_size']
        return {
            'ITCM':symbols['__modcode_end'] - symbols['__modcode_start'] - 48*1024,
            'DTCM':symbols['__stack_top'] - symbols['__bss_end'] - 24*1024,
            'OCRAM':0x20240000 - symbols['__ocram_end'],
            'USB':0x20202000 - symbols['__usbram_end'],
            'RES':remaining('.res',0x60100000),
            'SDRAM':remaining('.sdram',0x80200000),
            'tuner':remaining('.tuner',0x80300000),
            'looper':remaining('.looper',0x82000000),
        }

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('images',nargs='+',type=Path)
    parser.add_argument('--protect',nargs='+',choices=['ITCM','DTCM','OCRAM','USB','RES','SDRAM','tuner','looper'],default=[])
    args = parser.parse_args()
    base = free(args.images[0])
    errors = []
    print('Available bytes after linker reserves (USB is a DMA boundary, not extra RAM)')
    print(f'{"ELF":22}',*(f'{k:>9}' for k in base))
    for image in args.images:
        vals = free(image)
        print(f'{image.name:22}',*(f'{v:9,d}' for v in vals.values()))
        for key,v in vals.items():
            if v < 0 or (key in args.protect and v < base[key]):
                errors.append(f'{image}: {key} has {v} bytes left (baseline {base[key]})')
    if errors:
        raise SystemExit('\n'.join(errors))

if __name__ == '__main__':
    main()
