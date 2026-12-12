"""Host -> real Medeia mpv plugin (mpv_ipc) -> real headless mpv.

Needs the Medeia-Macina and Medeia-Macina-Plugin checkouts (MEDEIA_MACINA_ROOT /
MEDEIA_PLUGIN_ROOT, default ../Medeia-Macina and ../Medeia-Macina-Plugin) and mpv
on PATH; skipped otherwise.
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
BASE = Path(os.environ.get("MEDEIA_MACINA_ROOT", str(HERE.parent / "Medeia-Macina")))
PLUGIN = Path(os.environ.get("MEDEIA_PLUGIN_ROOT", str(HERE.parent / "Medeia-Macina-Plugin")))

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("mpv") or not (BASE / "scripts" / "cli_entry.py").exists()
    or not (PLUGIN / "mpv" / "mpv_ipc.py").exists(),
    reason="needs mpv + Medeia base/plugin checkouts (POSIX)",
)


def frame(obj) -> bytes:
    body = json.dumps(obj).encode()
    return struct.pack("<I", len(body)) + body


class HostProc:
    def __init__(self, env):
        self.p = subprocess.Popen([sys.executable, str(HERE / "host" / "medeia_host.py")], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        self.n = 0

    def call(self, op, **kw):
        self.n += 1
        self.p.stdin.write(frame({"id": self.n, "op": op, **kw}))
        self.p.stdin.flush()
        (length,) = struct.unpack("<I", self.p.stdout.read(4))
        reply = json.loads(self.p.stdout.read(length))
        assert reply["id"] == self.n
        return reply

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=10)


@pytest.fixture()
def env():
    tmp = Path(tempfile.mkdtemp(prefix="mmext-"))
    root = tmp / "base"
    shutil.copytree(BASE, root, ignore=shutil.ignore_patterns(".git", "Log", "medios.db*", "logs*", "__pycache__",
                                                               ".venv", "venv", "tests", "plugins"))
    (root / "plugins").mkdir()
    if (BASE / "plugins" / "__init__.py").exists():
        shutil.copy2(BASE / "plugins" / "__init__.py", root / "plugins" / "__init__.py")
    for child in PLUGIN.iterdir():
        if child.is_dir() and (child / "__init__.py").exists():
            shutil.copytree(child, root / "plugins" / child.name, ignore=shutil.ignore_patterns("__pycache__"))
    sock = str(tmp / "mpv.sock")
    mpv = subprocess.Popen(["mpv", "--idle=yes", "--no-config", "--vo=null", "--ao=null", "--input-ipc-server=" + sock],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        if os.path.exists(sock):
            break
        time.sleep(0.1)
    e = {**os.environ, "MEDEIA_MPV_IPC": sock, "MEDEIA_MACINA_ROOT": str(root), "PYTHONPATH": ""}
    yield e
    mpv.terminate()
    mpv.wait(timeout=10)
    if not os.environ.get("KEEP_TMP"):
        shutil.rmtree(tmp, ignore_errors=True)


def wait_for(fn, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    return fn()


def test_play_control_status_against_real_mpv(env):
    h = HostProc(env)
    try:
        ping = h.call("ping")
        assert ping["ok"] and ping["mpv_running"] is True, ping
        tone = "av://lavfi:sine=frequency=440:duration=60"
        r = h.call("play", mode="replace", items=[{"url": tone, "title": "Tone A"}, {"url": tone, "title": "Tone B"}])
        assert r["ok"] and r["loaded"] == 2, r
        st = wait_for(lambda: (lambda s: s if s.get("media_title") == "Tone A" and s.get("duration") else None)(h.call("status")))
        assert st and st["running"] and len(st["playlist"]) == 2, st
        assert h.call("control", action="pause")["ok"]
        assert wait_for(lambda: h.call("status")["pause"] is True)
        assert h.call("control", action="volume", value=55)["ok"]
        assert wait_for(lambda: h.call("status")["volume"] == 55)
        assert h.call("control", action="seek", value=20, absolute=True)["ok"]
        assert wait_for(lambda: (h.call("status")["time_pos"] or 0) >= 19)
        assert h.call("control", action="next")["ok"]
        assert wait_for(lambda: h.call("status")["media_title"] == "Tone B")
        assert h.call("control", action="prev")["ok"]
        assert wait_for(lambda: h.call("status")["media_title"] == "Tone A")
    finally:
        h.close()


def test_watch_pushes_about_once_a_second_while_playing_and_stays_cheap(env):
    h = HostProc(env)
    try:
        assert h.call("play", mode="replace", items=[{"url": "av://lavfi:sine=frequency=440:duration=60", "title": "Tone"}])["ok"]
        assert h.call("watch", interval=1)["ok"]
        t0 = time.time()
        cpu0 = _cpu(h.p.pid)
        pushes = []
        while time.time() - t0 < 6:
            import select

            r, _, _ = select.select([h.p.stdout], [], [], 0.5)
            if r:
                (n,) = struct.unpack("<I", h.p.stdout.read(4))
                m = json.loads(h.p.stdout.read(n))
                if m.get("event") == "status":
                    pushes.append(m)
        cpu = _cpu(h.p.pid) - cpu0
        assert 3 <= len(pushes) <= 9, len(pushes)  # ~1/s (time-pos changes), never a flood
        assert pushes[-1]["media_title"] == "Tone" and pushes[-1]["running"]
        assert cpu < 0.5, cpu  # 6 s of playback status
        h.call("unwatch")
    finally:
        h.close()


def _cpu(pid):
    with open("/proc/%d/stat" % pid) as f:
        parts = f.read().rsplit(")", 1)[1].split()
    return (int(parts[11]) + int(parts[12])) / os.sysconf("SC_CLK_TCK")


def _network_and_ytdlp():
    try:
        import yt_dlp  # noqa: F401
        import urllib.request

        urllib.request.urlopen("https://www.youtube.com", timeout=5).read(10)
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _network_and_ytdlp(), reason="needs network + yt_dlp in the test interpreter")
def test_youtube_page_url_is_resolved_like_medeia_and_plays(env):
    url = "https://www.youtube.com/watch?v=jNQXAC9IVRw&t=5&list=PLnonexistent0000"
    h = HostProc(env)
    try:
        r = h.call("play", mode="replace", items=[{"url": url, "title": "ignored tab title"}])
        assert r["ok"] and r["resolving"] == 1, r
        ev = None
        end = time.time() + 90
        import select

        while time.time() < end and ev is None:
            ready, _, _ = select.select([h.p.stdout], [], [], 1.0)
            if ready:
                (n,) = struct.unpack("<I", h.p.stdout.read(4))
                m = json.loads(h.p.stdout.read(n))
                if m.get("event") == "play-result":
                    ev = m
        assert ev and ev["ok"], ev
        st = wait_for(lambda: (lambda s: s if s.get("duration") and "zoo" in (s.get("media_title") or "") else None)(h.call("status")), 30)
        assert st, h.call("status")
        assert st["duration"] > 10
        assert "Access-Key" not in json.dumps(st)
    finally:
        h.close()



def test_stuck_mpv_holding_the_pipe_is_replaced_on_play(env):
    """A real mpv frozen with SIGSTOP: socket accepts connections but never answers (the 'mpv busy' state)."""
    import signal

    sock = env["MEDEIA_MPV_IPC"]
    stuck = subprocess.Popen(["pgrep", "-f", "--", "--input-ipc-server=" + sock], stdout=subprocess.PIPE, text=True).communicate()[0].split()
    assert stuck
    for pid in stuck:
        os.kill(int(pid), signal.SIGSTOP)
    h = HostProc(env)
    try:
        t0 = time.time()
        r = h.call("play", mode="replace", items=[{"url": "av://lavfi:sine=frequency=440:duration=30", "title": "tone"}])
        took = time.time() - t0
        assert r["ok"], r
        assert took < 15, took
        st = wait_for(lambda: (lambda s: s if s.get("running") and s.get("duration") else None)(h.call("status")), 15)
        assert st and st["running"], st
    finally:
        for pid in stuck:
            try:
                os.kill(int(pid), signal.SIGCONT)
            except OSError:
                pass
        try:
            h.call("control", action="stop")
        except Exception:
            pass
        subprocess.run(["pkill", "-f", "--", "--input-ipc-server=" + sock])
        h.close()

