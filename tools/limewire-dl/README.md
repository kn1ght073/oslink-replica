# limewire-dl — LimeWire E2E share-link downloader

A tiny, self-contained tool that downloads and decrypts any LimeWire
"passphrase" share link (`https://limewire.com/d/<id>#<passphrase>`) from
the command line. It exists because LimeWire's E2E links can *only* be
opened in their web app — the passphrase never leaves the browser — and
during reverse-engineering work we repeatedly needed the original binaries
outside a browser. This tool reproduces the web client's crypto exactly, so
what you get is byte-identical (SHA-1 verified) to clicking Download.

Reverse-engineered 2026-10 from the LimeWire production web client
(`file-sharing-provider-*.js`, `content-item-decrypter.worker-*.js`,
`config-*.js`). For interoperability / personal-file-recovery use on links
you own or were given — not a way around anyone's access control.

## How the E2E link works (what the web app does, in order)

```
link https://limewire.com/d/5CX9R#bAFPzrd1h7
                                └─ passphrase (URL fragment, never sent to server)

┌─ page load ─────────────────────────────────────────────────────────────┐
│ GET /d/<id>        server-renders the bucket metadata (react-router    │
│                    loader data): sharingBucket, contentItemList[],     │
│                    fileEncryptionKeys[] — all still encrypted           │
└─────────────────────────────────────────────────────────────────────────┘
┌─ key derivation (all client-side) ─────────────────────────────────────┐
│ 1. PBKDF2-SHA256(passphrase, STATIC_SALT, 100 000 iters) → 32 B       │
│    AES-KW wrapping key           (salt = constant in config chunk)     │
│ 2. AES-KW unwrap( fileEncryptionKeys[0].passphraseWrappedPrivateKey )  │
│    → raw P-256 private scalar                                           │
│ 3. per file: ECDH P-256( bucket private, item.ephemeralPublicKey )      │
│    → 32 B shared secret = the AES-256 key for that file                │
│ 4. decrypt with STATIC IVs (constants in the decrypter worker):         │
│    AES-GCM(key, IV_NAME) → item.nameEncrypted  → file name             │
│    AES-GCM(key, IV_SHA1) → item.sha1Encrypted  → expected SHA-1        │
│    AES-CTR(key, 11 B IV ‖ 40-bit BE counter)   → the file stream       │
└─────────────────────────────────────────────────────────────────────────┘
┌─ transport (needs the page's session) ──────────────────────────────────┐
│ PUT  /crossdomain/csrf                          → CSRF token            │
│ POST /sharing/download/<bucketId>                                       │
│      {"contentItems":[{"id":"<itemId>"}]}       → presigned S3 URL     │
│ GET  <presigned url>                            → encrypted blob       │
└─────────────────────────────────────────────────────────────────────────┘
```

Constants (same for every share link — they are compiled into the app, not
per-link):

| Constant | Base64 | Source |
|---|---|---|
| PBKDF2 salt | `wvsoOvbI854RHQMiSiPmnw==` | config chunk |
| name IV (GCM) | `EtrUFVLIRAW8aUCd` | decrypter worker |
| sha1 IV (GCM) | `6Q+YlJkg8RFR/FHN` | decrypter worker |
| file IV (CTR, 11 B) | `C8aZG384/qPpBzg=` | decrypter worker |

Notes / gotchas learned the hard way:

- The bucket metadata is in `window.__reactRouterContext.state
  .loaderData["routes/__root/d/$id"]` — it is *not* in the HTML and there
  is no public REST route for it without auth.
- `POST /sharing/download/<bucketId>` needs browser cookies (an anonymous
  session works) **and** the `x-csrf-token` header; a fresh token comes
  from `PUT /crossdomain/csrf`. Body items are `{"contentItems":
  [{"id": …}]}` — *not* `contentItemIds` (that shape returns an empty
  list silently).
- Short sharing ids (e.g. `5CX9R`) are passphrase-E2E links; 36-char UUID
  sharing ids use the managed/user-key path instead (different derivation —
  not implemented here, not needed for share links).
- The web app decrypts *streaming* through a service worker, which is why
  normal "view source / save as" never sees the plaintext.

## Usage

```bash
pip install cryptography          # only Python dependency
npm install -g agent-browser      # headless-Chrome driver (page context)

python3 limewire_dl.py "https://limewire.com/d/<id>#<passphrase>" --out dir/
```

Options: `--item N` (download only content-item N), `--keep-enc` (keep the
encrypted blob), see `--help`. Output: the decrypted file(s) named as the
original, plus `keys.json` (per-file AES key, name, sha1) for auditing.

Everything happens locally: the passphrase and derived keys never leave the
machine; only the presigned-URL request uses the browser session.

## Files

| File | Role |
|---|---|
| `limewire_dl.py` | The whole tool: drives the browser tab, derives keys, fetches, decrypts, SHA-1 verifies |
| `README.md` | This document — the full protocol write-up so the method survives |
