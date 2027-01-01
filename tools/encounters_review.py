"""Police Encounters: what waits for the operator, from home.

    python tools/encounters_review.py pending
    python tools/encounters_review.py approve|refuse|takedown ID

Runs `stops.py` on the box over ssh, with SPARROW_BOX and SPARROW_KEY like deploy.py. There is no
operator route on the public site. Approving PUBLISHES the video: only on Matthew's word."""
import os
import re
import subprocess
import sys

CMDS = {"pending": 0, "approve": 1, "refuse": 1, "takedown": 1}


def main(a):
    if not a or a[0] not in CMDS or len(a) - 1 != CMDS[a[0]] or (a[1:] and not re.fullmatch(r"[a-z2-7]{12}", a[1])):
        sys.exit(__doc__)
    box, key = os.environ.get("SPARROW_BOX"), os.environ.get("SPARROW_KEY")
    if not box or not key:
        sys.exit("set SPARROW_BOX and SPARROW_KEY first (see tools/deploy.py)")
    # as the hub's own user, so the files it touches stay the hub's
    run = "cd /opt/sparrowmap && sudo -u sparrow .venv/bin/python3 stops.py " + " ".join(a)
    return subprocess.run(["ssh", "-i", key, "-o", "ConnectTimeout=15", box, run]).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
