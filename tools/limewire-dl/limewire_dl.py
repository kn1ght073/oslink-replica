#!/usr/bin/env python3
"""
limewire_dl.py — download & decrypt any LimeWire E2E share link.

Reverse-engineered from the LimeWire web client (2026-10). Works for
"passphrase" share links of the form:

    https://limewire.com/d/<sharingId>#<passphrase>

Crypto chain (all client-side, this tool reproduces it exactly):
  1. PBKDF2-SHA256(passphrase, STATIC_SALT, 100_000)  -> 32B AES-KW key
  2. AES-KW unwrap  bucket.fileEncryptionKeys[0].passphraseWrappedPrivateKey
     -> raw P-256 private scalar (32B)
  3. ECDH P-256(bucket priv, item.ephemeralPublicKey) -> 32B shared secret
     == AES-256 key for this file
  4. AES-256-GCM(shared, IV_NAME) decrypt item.nameEncrypted  -> file name
     AES-256-GCM(shared, IV_SHA1) decrypt item.sha1Encrypted -> SHA-1
     AES-256-CTR(shared, 11B IV || 40-bit BE counter) decrypt the stream
  Static IVs + PBKDF2 salt are constants baked into the web app
  (content-item-decrypter worker + config chunk) — they are NOT per-link.

Transport:
  * bucket metadata: react-router loader data on the /d/<id> page
    (window.__reactRouterContext.state.loaderData["routes/__root/d/$id"])
  * presigned S3 URL: PUT /crossdomain/csrf for a token, then
    POST https://api.limewire.com/sharing/download/<bucketId>
    body {"contentItems":[{"id":"<itemId>"}]}  (browser cookies do the auth)

We drive a real browser tab through the `agent-browser` CLI for the parts
that need page context (loader data + credentialed API calls), and plain
curl/Python for the rest.

Usage:
  python3 limewire_dl.py URL [--out DIR] [--item N] [--keep-enc]

  URL      full link including #passphrase
  --item   content-item index if a bucket has several files (default: all)
  --keep-enc  keep the encrypted blob next to the plaintext

Requires:  pip install cryptography   +  agent-browser CLI on PATH.

Docs: see README.md in this directory.
"""
import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

try:
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.keywrap import aes_key_unwrap
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:
    sys.exit("pip install cryptography")

# ── constants extracted from the LimeWire web client ──────────────────────
SALT = base64.b64decode("wvsoOvbI854RHQMiSiPmnw==")      # config chunk
IV_NAME = base64.b64decode("EtrUFVLIRAW8aUCd")            # 16B, decrypter worker
IV_SHA1 = base64.b64decode("6Q+YlJkg8RFR/FHN")            # 16B
IV_FILE = base64.b64decode("C8aZG384/qPpBzg=")            # 11B + 5B counter
API = "https://api.limewire.com"

b64d = base64.b64decode


# ── agent-browser helpers ─────────────────────────────────────────────────
def ab(*args, check=True):
    r = subprocess.run(["agent-browser", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        sys.exit(f"agent-browser {' '.join(args)} failed:\n{r.stdout}{r.stderr}")
    return r.stdout.strip()


def ab_eval(js: str) -> str:
    """Run JS in the page; return raw stdout (may be an error line)."""
    return ab("eval", js, check=False)


def ab_json(js: str):
    """Run JS that returns a JSON string; parse and return the object.
    Raises on eval errors (caller decides whether to retry)."""
    out = ab("eval", js, check=False)
    if out.startswith("✗") or "Error" in out[:40]:
        raise RuntimeError(out[:200])
    try:
        v = json.loads(out)
        return v if not isinstance(v, str) else json.loads(v)
    except json.JSONDecodeError:
        raise


# ── crypto ────────────────────────────────────────────────────────────────
def derive_keys(loader: dict, passphrase: str) -> dict:
    """Reproduce the client-side E2E derivation. Returns per-item key table."""
    val = loader["sharingBucketContentData"]["value"]
    bucket = val["sharingBucket"]
    fek = val["fileEncryptionKeys"][0]
    items = val["contentItemList"]

    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=SALT, iterations=100000)
    wrapping = kdf.derive(passphrase.encode())
    priv_d = aes_key_unwrap(wrapping, b64d(fek["passphraseWrappedPrivateKey"]))
    priv = ec.derive_private_key(int.from_bytes(priv_d, "big"), ec.SECP256R1())

    table = []
    for it in items:
        eph = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), b64d(it["ephemeralPublicKey"]))
        shared = priv.exchange(ec.ECDH(), eph)
        name = gcm_dec(shared, IV_NAME, b64d(it["nameEncrypted"]))
        sha1 = gcm_dec(shared, IV_SHA1, b64d(it["sha1Encrypted"]))
        table.append({
            "id": it["id"],
            "name": name.decode(errors="replace"),
            "sha1": sha1.hex(),
            "size": it["size"],
            "aes_key_hex": shared.hex(),
        })
    return {"bucketId": bucket["id"], "sharingId": loader["sharingId"],
            "bucketName": bucket.get("name"), "items": table}


def gcm_dec(key, iv, ct):
    body, tag = ct[:-16], ct[-16:]
    c = Cipher(algorithms.AES(key), modes.GCM(iv, tag)).decryptor()
    return c.update(body) + c.finalize()


def ctr_decrypt_stream(key: bytes, enc_path: Path, out_path: Path, expect_sha1: str):
    counter = IV_FILE + b"\x00" * 5
    dec = Cipher(algorithms.AES(key), modes.CTR(counter)).decryptor()
    h = hashlib.sha1()
    with open(enc_path, "rb") as fin, open(out_path, "wb") as fout:
        while True:
            chunk = fin.read(1 << 20)
            if not chunk:
                break
            p = dec.update(chunk)
            h.update(p)
            fout.write(p)
    return h.hexdigest() == expect_sha1, h.hexdigest()


# ── page-context API calls ─────────────────────────────────────────────────
JS_LOADER = (
    "JSON.stringify(window.__reactRouterContext"
    ".state.loaderData['routes/__root/d/$id'])"
)

JS_DOWNLOAD = """(async () => {
  const csrf = (await (await fetch('%s/crossdomain/csrf',
      {method:'PUT', credentials:'include'})).json()).csrfToken;
  const r = await fetch('%s/sharing/download/%s', {
      method: 'POST', credentials: 'include',
      headers: {'content-type': 'application/json', 'x-csrf-token': csrf},
      body: JSON.stringify({contentItems: [{id: '%s'}]})
  });
  return JSON.stringify({status: r.status, body: await r.text()});
})()""" % (API, API, "%s", "%s")   # bucketId, itemId filled by caller


def get_download_url(bucket_id: str, item_id: str) -> str:
    js = JS_DOWNLOAD % (bucket_id, item_id)
    res = ab_json(js)
    body = json.loads(res["body"]) if isinstance(res["body"], str) else res
    items = body.get("contentItems") or []
    if res.get("status") != 200 or not items:
        sys.exit(f"download API failed: {json.dumps(res)[:400]}")
    return items[0]["downloadUrl"]


def open_page(url: str):
    ab("open", url)
    last = None
    for _ in range(30):                      # wait for loader data (hydration)
        try:
            loader = ab_json(JS_LOADER)
            if loader and "sharingBucketContentData" in loader:
                return loader
        except (json.JSONDecodeError, KeyError, TypeError, RuntimeError) as e:
            last = e
        time.sleep(1)
    sys.exit(f"could not read loader data from the page (link dead? JS off?) "
             f"last: {last}")


# ── main ──────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("url", help="https://limewire.com/d/<id>#<passphrase>")
    ap.add_argument("--out", default=".", help="output directory")
    ap.add_argument("--item", type=int, default=None,
                    help="content-item index (default: download every item)")
    ap.add_argument("--keep-enc", action="store_true",
                    help="keep the encrypted blob")
    args = ap.parse_args()

    if "#" not in args.url:
        sys.exit("URL must include the #passphrase fragment")
    url, passphrase = args.url.rsplit("#", 1)
    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    print(f"[1/4] opening {url} …")
    loader = open_page(url)
    bucket_name = loader["sharingBucketContentData"]["value"]["sharingBucket"].get("name")
    print(f"      bucket: {bucket_name!r}")

    print("[2/4] deriving E2E keys …")
    keys = derive_keys(loader, passphrase)
    for i, it in enumerate(keys["items"]):
        print(f"      item {i}: {it['name']}  ({it['size']:,} B, sha1 {it['sha1'][:12]}…)")
    json.dump(keys, open(out / "keys.json", "w"), indent=1)

    idxs = [args.item] if args.item is not None else range(len(keys["items"]))
    for i in idxs:
        it = keys["items"][i]
        print(f"[3/4] presigned URL for {it['name']} …")
        dl = get_download_url(keys["bucketId"], it["id"])

        enc = out / (it["name"] + ".enc")
        print(f"      downloading {it['size']:,} B …")
        r = subprocess.run(["curl", "-sL", dl, "-o", str(enc),
                            "-w", "%{http_code} %{size_download}"],
                           capture_output=True, text=True, timeout=3600)
        print("     ", r.stdout.strip())
        if not enc.exists() or enc.stat().st_size != it["size"]:
            sys.exit(f"size mismatch for {it['name']} (want {it['size']:,})")

        print(f"[4/4] AES-256-CTR decrypt + SHA1 …")
        plain = out / it["name"]
        ok, got = ctr_decrypt_stream(bytes.fromhex(it["aes_key_hex"]), enc, plain,
                                     it["sha1"])
        print(f"      sha1 {got}  match={ok}")
        if not ok:
            sys.exit("SHA-1 mismatch — wrong passphrase or corrupted download")
        if not args.keep_enc:
            enc.unlink()
        print(f"      saved: {plain}")

    print("\n[+] done:", out)


if __name__ == "__main__":
    main()
