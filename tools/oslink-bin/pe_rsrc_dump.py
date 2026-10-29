#!/usr/bin/env python3
"""
pe_rsrc_dump.py — walk a PE file's resource directory and dump every entry.

Handles both absolute-RVA and relative-to-rsrc-base entry offsets (packed
builds use the latter). Writes each resource blob to --out-dir, named
TYPE_NAME_ID[_LANG].bin, and prints a table.

Used to pull the 49 MB 7z payload (resource /ZIP/#130) out of the OSLink
installer exe. No dependencies.

Usage: python3 pe_rsrc_dump.py file.exe [--out-dir extracted_rsrc]
"""
import argparse
import os
import struct

TYPES = {1: 'CURSOR', 2: 'BITMAP', 3: 'ICON', 4: 'MENU', 5: 'DIALOG',
         6: 'STRING', 9: 'ACCEL', 10: 'RCDATA', 14: 'GRPICON', 16: 'VERSION',
         23: 'HTML', 24: 'MANIFEST'}


def main():
    ap = argparse.ArgumentParser(description='PE resource directory dumper')
    ap.add_argument('file')
    ap.add_argument('--out-dir', default=None)
    args = ap.parse_args()

    d = open(args.file, 'rb').read()
    pe = struct.unpack_from('<I', d, 0x3c)[0]
    nsec = struct.unpack_from('<H', d, pe + 6)[0]
    optsz = struct.unpack_from('<H', d, pe + 20)[0]
    sec0 = pe + 24 + optsz

    secs = []
    for i in range(nsec):
        s = sec0 + 40 * i
        name = d[s:s + 8].rstrip(b'\x00').decode(errors='replace')
        vsz, va, rsz, ro = struct.unpack_from('<IIII', d, s + 8)
        secs.append((va, vsz, ro, rsz, name))

    rva_rsrc = struct.unpack_from('<I', d, pe + 24 + 96 + 8 * 2)[0]
    base = None

    def rva2off(rva):
        nonlocal base
        for va, vsz, ro, rsz, name in secs:
            if va <= rva < va + max(vsz, rsz):
                return rva - va + ro
        if base is not None and 0 <= rva < 0x10000:   # relative style
            return base + rva
        raise ValueError(f'rva 0x{rva:x} not mapped')

    base = rva2off(rva_rsrc)

    def walk(off, path):
        _, _, _, _, nnamed, nid = struct.unpack_from('<IIHHHH', d, off)
        out = []
        for i in range(nnamed + nid):
            e = off + 16 + 8 * i
            nameid, offval = struct.unpack_from('<II', d, e)
            if nameid & 0x80000000:
                noff = rva2off(nameid & 0x7fffffff)
                ln = struct.unpack_from('<H', d, noff)[0]
                nm = d[noff + 2:noff + 2 + ln * 2].decode('utf-16le')
            else:
                nm = f'#{nameid}'
            if offval & 0x80000000:
                out += walk(rva2off(offval & 0x7fffffff), path + '/' + nm)
            else:
                doff = rva2off(offval)
                dva, dsz, _, _ = struct.unpack_from('<IIII', d, doff)
                fo = rva2off(dva)
                print(f'{path}/{nm:16} off=0x{fo:08x} size={dsz:>11,} '
                      f'head={d[fo:fo + 8].hex()}')
                out.append((f'{path}/{nm}', fo, dsz))
        return out

    entries = walk(base, '')
    print(f'total {len(entries)} resources')
    if args.out_dir:
        os.makedirs(args.out_dir, exist_ok=True)
        for name, fo, sz in entries:
            clean = name.strip('/').replace('/', '_').replace('#', 'id')
            with open(os.path.join(args.out_dir, clean + '.bin'), 'wb') as f:
                f.write(d[fo:fo + sz])
        print('dumped to', args.out_dir)


if __name__ == '__main__':
    main()
