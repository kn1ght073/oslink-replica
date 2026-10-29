#!/usr/bin/env python3
"""
fingerprint_scan.py — one-shot triage of a Windows PE file.

Prints: architecture, section table with entropy, overlay size, embedded
archive signatures (7z/ZIP/CAB/PE/gzip/lzma) with file offsets, and notable
strings (PDB paths, registry keys, URLs).

Usage: python3 fingerprint_scan.py file.exe
"""
import math
import re
import struct
import sys


def entropy(b):
    if not b:
        return 0.0
    freq = [0] * 256
    for c in b:
        freq[c] += 1
    n = len(b)
    return -sum((f / n) * math.log2(f / n) for f in freq if f)


def main():
    path = sys.argv[1]
    d = open(path, 'rb').read()
    print(f'file: {path} ({len(d):,} bytes)')

    if d[:2] != b'MZ':
        print('not an MZ file'); return
    pe = struct.unpack_from('<I', d, 0x3c)[0]
    if d[pe:pe + 4] != b'PE\x00\x00':
        print('not a PE'); return
    mach = struct.unpack_from('<H', d, pe + 4)[0]
    print(f'machine: 0x{mach:x} '
          f'({"x64" if mach == 0x8664 else "i386" if mach == 0x14c else "?"})')

    nsec = struct.unpack_from('<H', d, pe + 6)[0]
    optsz = struct.unpack_from('<H', d, pe + 20)[0]
    sec0 = pe + 24 + optsz
    print('sections:')
    end = 0
    for i in range(nsec):
        s = sec0 + 40 * i
        name = d[s:s + 8].rstrip(b'\x00').decode(errors='replace')
        vsz, va, rsz, ro = struct.unpack_from('<IIII', d, s + 8)
        ent = entropy(d[ro:ro + min(rsz, 1 << 20)])
        print(f'  {name:8} va=0x{va:08x} raw=0x{ro:08x} '
              f'size={rsz:>11,} entropy={ent:.2f}')
        end = max(end, ro + rsz)
    over = len(d) - end
    print(f'overlay: {over:,} bytes after last section')

    sigs = {'7z': b'\x37\x7A\xBC\xAF\x27\x1C', 'zip': b'PK\x03\x04',
            'cab': b'MSCF', 'pe': b'PE\x00\x00', 'rar': b'Rar!',
            'gzip': b'\x1f\x8b\x08', 'lzma': b'\x5d\x00\x00'}
    print('embedded signatures:')
    for name, sig in sigs.items():
        hits, i = [], 0
        while len(hits) < 5:
            i = d.find(sig, i)
            if i < 0:
                break
            hits.append(hex(i))
            i += 1
        if hits:
            print(f'  {name}: {hits}')

    s = d.decode('latin1')
    pdbname = re.findall(r'[A-Za-z]:\\[^\x00]{3,120}\.pdb', s)
    print('pdb paths:', sorted(set(pdbname))[:5])
    urls = sorted(set(re.findall(r'https?://[\w./?=#&%-]{6,80}', s)))
    print(f'urls ({len(urls)}):')
    for u in urls[:25]:
        print('  ', u)


if __name__ == '__main__':
    main()
