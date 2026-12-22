"""Wait for free memory before loading something big, so one more program cannot run this PC out of memory.

    from detect import memguard
    vid = memguard.load(lambda: VehicleIdentifier("cpu"), need_gb=3, what="review bot")   # waits, retries
    memguard.wait(6, "police head training", minutes=60) or sys.exit(memguard.NO_ROOM)    # waits, else gives up

12-21: the review bot was restarted while a training run and a render were going. The PC had nothing
left to promise (commit limit), the bot died with MemoryError and stayed down 45 minutes, and the home
camera detector restarted in the same minutes.

What counts is COMMIT (RAM + page file not yet promised), not only free RAM: that is what MemoryError
means on Windows. KEEP_GB is left over for everything else on this PC.
"""
from __future__ import annotations

import ctypes
import sys
import time

KEEP_GB = 2.0            # never take the last of it: the detector and his own programs live here too
MIN_RAM_GB = 1.0         # below this the disk thrashes even when the page file has room
NO_ROOM = 75             # exit code of a job that gave up waiting


class _Status(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + [
        (n, ctypes.c_ulonglong) for n in ("ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                                          "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]


def free() -> tuple[float, float]:
    """(free RAM, free commit) in GB; plenty of both where this cannot be read (not Windows)."""
    if not sys.platform.startswith("win"):
        return 1e6, 1e6
    s = _Status()
    s.dwLength = ctypes.sizeof(s)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)):
        return 1e6, 1e6
    return s.ullAvailPhys / 2**30, s.ullAvailPageFile / 2**30


def room(need_gb: float) -> bool:
    ram, commit = free()
    return commit >= need_gb + KEEP_GB and ram >= MIN_RAM_GB


def wait(need_gb: float, what: str, minutes: float | None = None, every: float = 20) -> bool:
    """True once there is room; False after `minutes` without it (None = wait as long as it takes)."""
    t0, told = time.time(), 0.0
    while not room(need_gb):
        if minutes is not None and time.time() - t0 > minutes * 60:
            print(f"{time.strftime('%H:%M:%S')} {what}: still no room after {minutes:g} min, giving up", flush=True)
            return False
        if time.time() - told > 600:
            told = time.time()
            ram, commit = free()
            print(f"{time.strftime('%H:%M:%S')} {what}: waiting for memory (needs {need_gb:g} GB + {KEEP_GB:g} spare; "
                  f"free {commit:.1f} GB, RAM {ram:.1f} GB)", flush=True)
        time.sleep(every)
    if told:
        print(f"{time.strftime('%H:%M:%S')} {what}: there is room again, starting", flush=True)
    return True


def load(make, need_gb: float, what: str, pause: float = 60):
    """make(), after waiting for room; tried again when the PC runs out halfway (another program was quicker)."""
    while True:
        wait(need_gb, what)
        try:
            return make()
        except (MemoryError, OSError) as exc:
            # 1455 = "the paging file is too small": the same shortage, met while loading a dll or a model file
            if not isinstance(exc, MemoryError) and getattr(exc, "winerror", None) != 1455:
                raise
            print(f"{time.strftime('%H:%M:%S')} {what}: ran out of memory while loading, trying again", flush=True)
        time.sleep(pause)
