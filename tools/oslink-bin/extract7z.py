#!/usr/bin/env python3
"""
extract7z.py — list and extract 7z archives (the OSLink installer's embedded
payload and the packaged deployment archive both use plain LZMA2 7z).

Usage:
  python3 extract7z.py archive.7z [outdir]     # no outdir = list only
Requires: pip install py7zr
"""
import sys
import py7zr

src = sys.argv[1]
out = sys.argv[2] if len(sys.argv) > 2 else None
with py7zr.SevenZipFile(src) as z:
    names = z.getnames()
    print(f'{len(names)} entries in {src}:')
    for n in names:
        print('  ', n)
    if out:
        z.extractall(out)
        print('-> extracted to', out)
