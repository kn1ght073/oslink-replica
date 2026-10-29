# oslink-bin — OSLink Windows binary analysis tooling

Small dependency-free helpers used during the Windows-exe reverse-engineering
session (see `docs/OSLINK_WINDOWS_ANALYSIS.md`). They are generic enough to
reuse on similar targets.

| Script | What it does |
|---|---|
| `pe_rsrc_dump.py file.exe [--out-dir d]` | Walks a PE file's `.rsrc` directory (handles both absolute-RVA and rsrc-relative entry styles used by packed builds) and dumps every embedded resource — this is how the 49 MB 7z payload was pulled out of `oslink_ens_889_inst.exe` |
| `extract7z.py archive.7z [outdir]` | List / extract the embedded payload and the packaged deployment archive (`pip install py7zr`) |
| `fingerprint_scan.py file` | Quick triage: PE headers, section table, overlay size, archive-signature scan (7z/ZIP/CAB/PE/gzip/lzma), PDB path and registry strings |

## Typical workflow used for the OSLink installer

```bash
# 1. what is it / is there an embedded payload?
python3 fingerprint_scan.py oslink_ens_889_inst.exe

# 2. list + dump resources (finds /ZIP = the 7z payload)
python3 pe_rsrc_dump.py oslink_ens_889_inst.exe --out-dir rsrc

# 3. extract the payload (the real application)
python3 extract7z.py rsrc/ZIP_id130_id2052.bin payload
```
