"""box_puller pauses while his BeamNG runs (11-17). Run: python -m detect.test_box_puller_game

CPU only: no model is loaded (a fake vid stands in for CLIP), safe while he plays.
"""
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from detect import box_puller as bp  # noqa: E402

GAME = r'E:\SteamLibrary\steamapps\common\BeamNG.drive\Bin64\BeamNG.drive.x64.exe -gfx d3d12 --supportLaunchTokenId=x'
CEF = GAME.split(" ")[0] + ' --type=renderer --no-pre-read-main-dll'
TEST1 = GAME.split(" ")[0] + ' -userpath E:/ir/test_userfolder -nosteam'
TEST2 = GAME.split(" ")[0] + ' -userpath "E:\\ir\\lab\\uf" -console'
OTHER = GAME.split(" ")[0] + ' -userpath D:/elsewhere'
EXE = "BeamNG.drive.x64.exe"


def test_which_process_is_his_game():
    assert bp._is_his_game(GAME)
    assert not bp._is_his_game(CEF)
    assert not bp._is_his_game(TEST1)
    assert not bp._is_his_game(TEST2)
    assert bp._is_his_game(OTHER)            # only E:/ir/ marks a test copy
    assert bp._is_his_game(None)             # unreadable: pause to be safe
    assert bp.his_game_running([(EXE, GAME), (EXE, CEF)])
    assert not bp.his_game_running([(EXE, CEF), (EXE, TEST1), (EXE, TEST2)])
    assert not bp.his_game_running([("notepad.exe", GAME)])
    assert not bp.his_game_running([])


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_pause_checks_every_10s_and_resumes_after_a_closed_minute():
    clk = Clock()
    # game up for t < 100, a 30 s blip off (100..130), up again 130..200, then closed
    up = lambda: clk.t < 100 or 130 <= clk.t < 200
    sleeps = []
    gate = bp._GameGate(probe=up, clock=clk)

    def sleep(s):
        sleeps.append(s)
        clk.sleep(s)
    paused = bp.wait_while_game(gate=gate, sleep=sleep, clock=clk)
    assert set(sleeps) == {10.0}, sleeps     # checks every 10 s
    # last seen running at t=190, so resume at the first check >= 250
    assert paused == 250.0, paused           # the 30 s blip did NOT resume it
    assert bp.wait_while_game(gate=bp._GameGate(probe=lambda: False, clock=clk),
                              sleep=sleep, clock=clk) == 0.0


def test_gate_caches_for_10s():
    clk, calls = Clock(), []
    gate = bp._GameGate(probe=lambda: calls.append(1) or True, clock=clk)
    for _ in range(500):
        gate.running()                       # a 500-crop chunk in one instant
    assert len(calls) == 1
    clk.t = 10.0
    gate.running()
    assert len(calls) == 2


class FakeVid:
    def __init__(self, flip_after, gate_state):
        self.n, self.flip_after, self.gs = 0, flip_after, gate_state

    def classify(self, img):
        self.n += 1
        if self.n == self.flip_after:
            self.gs["on"] = True             # he starts the game mid-chunk
        return {"vclass": "car", "conf": 0.5, "margin": 0.1}


def test_game_starting_mid_chunk_stops_scoring_and_leaves_the_rest():
    import cv2
    import numpy as np
    gs = {"on": False}
    saved = bp._game, bp.VehicleIdentifier.gov_call
    bp._game = SimpleNamespace(running=lambda: gs["on"])
    bp.VehicleIdentifier.gov_call = staticmethod(lambda r: {"source": "clip"})
    try:
        with tempfile.TemporaryDirectory() as d:
            ok, jpg = cv2.imencode(".jpg", np.full((64, 64, 3), 128, np.uint8))
            for sid in range(1, 7):
                (Path(d) / f"{sid}.jpg").write_bytes(jpg.tobytes())
                (Path(d) / f"{sid}.json").write_text(json.dumps({"sighting_id": 900000 + sid}))
            args = SimpleNamespace(inbox=d, dry_run=True, limit=0, fleet_chunk=1200,
                                   box=None, key=None, remote=None)
            vid = FakeVid(flip_after=2, gate_state=gs)
            res = bp.run_once(vid, args)
            assert vid.n == 2, vid.n         # scored 2, then stopped
            assert res["discarded"] == 2, res  # only scored crops get a verdict
            # nothing deleted: the 4 unscored crops are still there for later
            assert len(list(Path(d).glob("*.jpg"))) == 6
    finally:
        bp._game, bp.VehicleIdentifier.gov_call = saved


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
    print("live now: his game running =", bp.his_game_running())
