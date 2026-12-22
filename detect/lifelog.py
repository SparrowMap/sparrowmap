"""Write down why a long-running program ended: logs/<name>.life.log gets one line per start and per end.

    if __name__ == "__main__":
        lifelog.run(main, "run_live")

12-21: the home camera detector restarted at 18:33 and nobody could say why. It runs in a hidden window, so its
last words went nowhere, and Windows only logs hard crashes. Now an error leaves its traceback and the free
memory at that moment, a hard crash leaves faulthandler's stack, and a START with no END above it means it was
stopped from outside (or the PC went down).
"""
from __future__ import annotations

import faulthandler
import os
import time
import traceback
from pathlib import Path

from detect import memguard

LOGS = Path(__file__).resolve().parent.parent / "logs"
MAX_BYTES = 2_000_000
_say = None                  # run()'s writer, for note()


def _gpu() -> str:
    try:
        import sys
        torch = sys.modules.get("torch")          # never load it just to say this
        if torch and torch.cuda.is_initialized():
            left, total = torch.cuda.mem_get_info()
            return f", graphics card {left / 2**30:.1f} of {total / 2**30:.1f} GB free"
    except Exception:                             # noqa: BLE001  - a broken card is a reason, not a second crash
        pass
    return ""


def note(text: str) -> None:
    """A line between START and END, for a state worth knowing later (waiting for the camera)."""
    print(text, flush=True)
    if _say:
        _say(text)


def run(main, name: str) -> None:
    """main(), with its start and its end on record. Exit codes and errors pass through unchanged."""
    global _say
    try:
        LOGS.mkdir(exist_ok=True)
        path = LOGS / f"{name}.life.log"
        if path.exists() and path.stat().st_size > MAX_BYTES:
            os.replace(path, path.with_suffix(".log.1"))
        f = open(path, "a", encoding="utf-8", buffering=1)
    except OSError:                               # no log is no reason not to run
        return main()

    def say(text: str) -> None:
        try:
            ram, commit = memguard.free()
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid {os.getpid()} {text} "
                    f"(free RAM {ram:.1f} GB, commit {commit:.1f} GB{_gpu()})\n")
        except Exception:                         # noqa: BLE001
            pass

    _say = say
    faulthandler.enable(f)
    say("START")
    try:
        main()
    except SystemExit as exc:
        say(f"END exit {exc.code}")
        raise
    except BaseException as exc:
        say(f"END {type(exc).__name__}: {exc}")
        try:
            traceback.print_exc(file=f)
        except Exception:                         # noqa: BLE001
            pass
        raise
    else:
        say("END finished by itself")
