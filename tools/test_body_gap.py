"""A POST body with a pause in the middle must be read, not spun on.

🚨 2026-12-03 OUTAGE CLASS: A TIMED-OUT SOCKET FILE NEVER READS AGAIN.
_body() shortened the socket timeout to 1 s and, on a timeout, `continue`d to
retry until its 10 s deadline. But CPython's SocketIO marks itself after the
first timeout and every later read raises OSError("cannot read from timed out
object") at once - so the retry loop became a busy spin holding the GIL for the
rest of the 10 s, and the body was thrown away anyway.

Ingest reaches the hub through Cloudflare (the pollers post to the public URL),
where a 1-2 s gap inside a body is ordinary. Each such POST cost ~10 s of a CPU
core and its ingest permit, enough of them starved every other thread, and the
map stalled behind it ("reconnecting"); the sighting itself was lost.

This asserts both halves:
  1. a body that pauses for 1.5 s mid-way is accepted whole, promptly;
  2. the server burns almost no CPU while it waits;
and that the slow-loris bound still holds (a trickler is cut off by the
deadline, not served forever). Run against the old _body it fails on 1 and 2.

    python tools/test_body_gap.py
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

GAP_S = 1.5


def _post_with_gap(port: int, body: bytes, gap: float) -> tuple[bytes, float]:
    s = socket.create_connection(("127.0.0.1", port), timeout=30)
    t0 = time.time()
    s.sendall(b"POST /gap HTTP/1.1\r\nHost: x\r\n"
              b"Content-Type: application/json\r\n"
              b"Content-Length: %d\r\n\r\n" % len(body))
    half = len(body) // 2
    s.sendall(body[:half])
    time.sleep(gap)
    s.sendall(body[half:])
    data = b""
    while b"\r\n\r\n" not in data or not data.rstrip().endswith(b"}"):
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    s.close()
    return data.split(b"\r\n\r\n", 1)[-1], time.time() - t0


def _trickle_cut_after(port: int) -> float | None:
    """Seconds until the server drops a client that never finishes its body."""
    s = socket.create_connection(("127.0.0.1", port), timeout=30)
    t0 = time.time()
    s.sendall(b"POST /slow HTTP/1.1\r\nHost: x\r\n"
              b"Content-Length: 100000\r\n\r\n")
    try:
        while time.time() - t0 < 25:
            s.sendall(b" ")
            s.settimeout(0.5)
            try:
                s.recv(65536)                    # a reply or a close: either
                return time.time() - t0          # way it stopped waiting
            except socket.timeout:
                pass
    except OSError:
        return time.time() - t0                  # reset by the server
    finally:
        s.close()
    return None


def main() -> int:
    import hub
    from dualstack import serve

    class H(hub.Handler):
        def _do_POST_inner(self):
            body = self._body()
            out = json.dumps({"got": len(body.get("pad", ""))}).encode()
            self._send(200, out, "application/json")

        def _do_GET_inner(self):
            self._send(200, b'{"ok":true}', "application/json")

    srv = serve(H, 0, "127.0.0.1")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.3)

    pad = "x" * 300_000                    # a camera crop's worth of bytes
    body = json.dumps({"pad": pad}).encode()

    cpu0 = time.process_time()
    reply, took = _post_with_gap(port, body, GAP_S)
    cpu = time.process_time() - cpu0
    try:
        got = json.loads(reply).get("got")
    except Exception:
        got = None

    cut = _trickle_cut_after(port)
    srv.shutdown()

    print(f"  body with a {GAP_S}s gap : got {got} of {len(pad)} bytes "
          f"in {took:.2f}s")
    print(f"  server CPU while waiting : {cpu:.2f}s")
    print(f"  trickler cut off after   : "
          f"{'NEVER (>25s)' if cut is None else f'{cut:.1f}s'}")

    bad = []
    if got != len(pad):
        bad.append("a legitimate body with a pause was thrown away")
    if took > GAP_S + 3:
        bad.append(f"the paused body took {took:.1f}s (should be ~{GAP_S}s)")
    if cpu > 1.0:
        bad.append(f"the server burned {cpu:.1f}s of CPU waiting for bytes "
                   "(busy spin on a timed-out socket)")
    if cut is None or cut > 15:
        bad.append("a trickling client was not cut off by the deadline")
    if bad:
        print("\nFAIL: " + "; ".join(bad))
        return 1
    print("\nok: a paused body is read whole, cheaply; a trickler is still cut off")
    return 0


if __name__ == "__main__":
    sys.exit(main())
