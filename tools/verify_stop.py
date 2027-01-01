"""Check a Stop Recorder court packet without SparrowMap: python tools/verify_stop.py packet.zip

Same checks as check.html inside the packet, in a second language, so nobody has to trust one program.
Needs Python 3 and `cryptography`. Exit code 0 = intact, 1 = changed or incomplete."""
import base64
import hashlib
import json
import sys
import zipfile
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


def sha(b):
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()


def check(path):
    z, bad, prev, seen, receipts = zipfile.ZipFile(path), [], "0" * 64, {}, []
    c = json.loads(z.read("chain.json"))
    dev = serialization.load_der_public_key(base64.b64decode(c["device_key"]))
    srv = Ed25519PublicKey.from_public_bytes(base64.b64decode(c["server_key"])) if c.get("server_key") else None
    files = {t: z.open(f) for t, f in c["files"].items()}
    for i, l in enumerate(c["links"]):
        n = l["size"] - 28                                   # stored encrypted: 12 bytes nonce + 16 bytes tag
        b = files[l["track"]].read(n)
        text = "|".join(str(x) for x in ("sparrow-stop-1", c["id"], l["seq"], l["track"], l["t0"], l["t1"],
                                         l["sha"], l["csha"], l["size"], l["prev"]))
        if l["seq"] != i or l["prev"] != prev or sha(text) != l["head"]:
            bad.append(f"piece {i}: the chain is broken")
        if len(b) != n or sha(b) != l["sha"]:
            bad.append(f"piece {i} ({l['track']}): the file was changed")
        raw = base64.b64decode(l["sig"])
        try:
            dev.verify(utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                       text.encode(), ec.ECDSA(hashes.SHA256()))
        except InvalidSignature:
            bad.append(f"piece {i}: wrong device signature")
        if l.get("receipt") and srv:
            try:
                srv.verify(base64.b64decode(l["receipt"]),
                           f"sparrow-stop-receipt-1|{c['id']}|{l['seq']}|{l['head']}|{l['recv']}".encode())
                receipts.append(l["recv"])
            except InvalidSignature:
                bad.append(f"piece {i}: wrong server receipt")
        prev = l["head"]
    bad += [f"{c['files'][t]}: extra bytes that were never sealed" for t, f in files.items() if f.read(1)]
    return bad, len(c["links"]), receipts, prev


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        BAD, N, R, HEAD = check(sys.argv[1])
    except (KeyError, ValueError, OSError, zipfile.BadZipFile) as e:
        sys.exit(f"NOT INTACT: could not read the packet ({type(e).__name__}: {e})")
    for w in BAD[:20]:
        print("  " + w)
    if BAD:
        sys.exit("NOT INTACT")
    utc = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="seconds")   # noqa: E731
    print(f"INTACT: {N} pieces, all signed by the recording device, {len(R)} with a server receipt"
          + (f" ({utc(min(R))} to {utc(max(R))})" if R else "") + f"\nfinal fingerprint {HEAD}")
