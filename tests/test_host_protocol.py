"""Native messaging protocol + op handling of host/medeia_host.py (no browser, no mpv)."""

from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import medeia_host as mh  # noqa: E402

HOST_PY = Path(mh.__file__)


def frame(obj) -> bytes:
    body = json.dumps(obj).encode()
    return struct.pack("<I", len(body)) + body


def unframe_all(data: bytes):
    out, i = [], 0
    while i < len(data):
        (n,) = struct.unpack("<I", data[i:i + 4])
        out.append(json.loads(data[i + 4:i + 4 + n]))
        i += 4 + n
    return out


class FakeMpv:
    def __init__(self, running=True):
        self.running = running
        self.sent = []
        self.started = False
        self.props = {"media-title": "Song", "pause": False, "time-pos": 12.5, "duration": 200.0, "volume": 80.0,
                      "path": "http://h/get_files/file?file_id=1&Hydrus-Client-API-Access-Key=SECRET",
                      "playlist-pos": 0, "idle-active": False}
        self.old_loadfile = False

    def is_running(self):
        return self.running

    def start(self):
        self.started = True
        self.running = True

    def wait_for_ipc(self, retries=0, delay_seconds=0):
        return True

    def send(self, cmd, silent=False, wait=True):
        c = cmd["command"]
        self.sent.append(c)
        if c[0] == "loadfile" and self.old_loadfile and len(c) == 5:
            return {"error": "invalid parameter"}
        return {"error": "success", "data": None}

    def get_property(self, name, default=None):
        return self.props.get(name, default)

    def get_playlist(self, silent=False):
        return [{"filename": "http://h/f?Hydrus-Client-API-Access-Key=SECRET", "current": True}, {"title": "Next"}]


def make_host(tmp_path, mpv=None, popen=None):
    root = tmp_path / "medeia"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "cli_entry.py").write_text("")
    mpv = mpv or FakeMpv()
    host = mh.Host(config={"medeia_path": str(root), "python_path": "py"}, mpv_factory=lambda: mpv,
                   **({"popen": popen} if popen else {}))
    return host, mpv, root


def test_framing_roundtrip():
    msg = {"id": 1, "op": "ping", "text": "héllo"}
    assert mh.read_message(io.BytesIO(frame(msg))) == msg
    assert mh.read_message(io.BytesIO(b"")) is None
    with pytest.raises(ValueError):
        mh.read_message(io.BytesIO(b"\x05\x00"))
    with pytest.raises(ValueError):
        mh.read_message(io.BytesIO(struct.pack("<I", 10) + b"{}"))
    enc = mh.encode_message({"id": 2, "ok": True})
    assert struct.unpack("<I", enc[:4])[0] == len(enc) - 4


def test_oversized_reply_is_replaced():
    enc = mh.encode_message({"id": 3, "ok": True, "blob": "x" * (mh.MAX_MESSAGE + 10)})
    reply = json.loads(enc[4:])
    assert reply == {"id": 3, "ok": False, "error": "reply too large"}


def test_serve_handles_sequence_and_eof(tmp_path):
    host, mpv, _ = make_host(tmp_path)
    stdin = io.BytesIO(frame({"id": "a", "op": "ping"}) + frame({"id": "b", "op": "nope"}))
    out = io.BytesIO()
    assert mh.serve(stdin, out, host) == 0
    a, b = unframe_all(out.getvalue())
    assert a["id"] == "a" and a["ok"] and a["mpv_running"] is True and a["version"] == mh.HOST_VERSION
    assert b == {"id": "b", "ok": False, "error": "unknown op: nope"}


def test_play_starts_mpv_and_loads_queue(tmp_path):
    host, mpv, _ = make_host(tmp_path, FakeMpv(running=False))
    r = host.handle({"id": 1, "op": "play", "mode": "replace",
                     "items": [{"url": "http://a/1", "title": "A, B"}, "http://a/2"]})
    assert r["ok"] and r["loaded"] == 2 and mpv.started
    loads = [c for c in mpv.sent if c[0] == "loadfile"]
    assert loads[0] == ["loadfile", "http://a/1", "replace", -1, "force-media-title=A  B"]
    assert loads[1] == ["loadfile", "http://a/2", "append-play", -1, ""]
    assert ["set_property", "pause", False] in mpv.sent


def test_play_falls_back_to_old_loadfile_syntax(tmp_path):
    mpv = FakeMpv()
    mpv.old_loadfile = True
    host, _, _ = make_host(tmp_path, mpv)
    r = host.handle({"id": 1, "op": "play", "mode": "append", "items": ["http://a/1"]})
    assert r["ok"]
    assert ["loadfile", "http://a/1", "append-play", ""] in mpv.sent


def test_play_validation(tmp_path):
    host, _, _ = make_host(tmp_path)
    assert not host.handle({"op": "play", "items": []})["ok"]
    assert "mode" in host.handle({"op": "play", "items": ["x"], "mode": "bogus"})["error"]


@pytest.mark.parametrize("action,extra,expected", [
    ("toggle", {}, ["cycle", "pause"]),
    ("next", {}, ["playlist-next", "force"]),
    ("prev", {}, ["playlist-prev", "force"]),
    ("seek", {"value": -10}, ["seek", -10.0, "relative"]),
    ("seek", {"value": 42, "absolute": True}, ["seek", 42.0, "absolute"]),
    ("volume", {"value": 500}, ["set_property", "volume", 130.0]),
    ("jump", {"value": 3}, ["set_property", "playlist-pos", 3]),
])
def test_controls(tmp_path, action, extra, expected):
    host, mpv, _ = make_host(tmp_path)
    r = host.handle({"op": "control", "action": action, **extra})
    assert r["ok"], r
    assert mpv.sent[-1] == expected


def test_control_errors(tmp_path):
    host, _, _ = make_host(tmp_path, FakeMpv(running=False))
    assert host.handle({"op": "control", "action": "toggle"})["error"] == "mpv is not running"
    assert "unknown control" in host.handle({"op": "control", "action": "explode"})["error"]


def test_status_redacts_access_key(tmp_path):
    host, _, _ = make_host(tmp_path)
    r = host.handle({"op": "status"})
    assert r["ok"] and r["running"] and r["media_title"] == "Song" and r["volume"] == 80.0
    assert "SECRET" not in json.dumps(r)
    assert r["playlist"][0]["current"] is True and r["playlist"][1]["title"] == "Next"
    host2, _, _ = make_host(tmp_path / "x", FakeMpv(running=False))
    assert host2.handle({"op": "status"}) == {"id": None, "ok": True, "running": False}


class FakeProc:
    pid = 4242


def test_send_to_hydrus_runs_oneshot_pipeline(tmp_path):
    calls = []

    def popen(args, **kw):
        calls.append((args, kw))
        return FakeProc()

    host, _, root = make_host(tmp_path, popen=popen)
    r = host.handle({"op": "send_to_hydrus", "url": 'https://youtu.be/x?a="b"', "instance": "rpi",
                     "notify": {"success_text": "ok"}})
    assert r["ok"] and r["pid"] == 4242
    args, kw = calls[0]
    assert args[:4] == ["py", str(root / "scripts" / "cli_entry.py"), "pipeline", "--pipeline"]
    assert args[4] == 'file -download -url "https://youtu.be/x?a=%22b%22" | file -add -plugin hydrusnetwork -instance "rpi"'
    meta = json.loads(args[6])
    assert meta["kind"] == "browser-send-to-hydrus" and meta["mpv_notify"] == {"success_text": "ok"}
    assert kw["cwd"] == str(root) and kw["stdin"] == subprocess.DEVNULL
    assert not host.handle({"op": "send_to_hydrus", "url": "file:///etc/passwd"})["ok"]


def test_job_status_reads_oneshot_status_file(tmp_path):
    host, _, root = make_host(tmp_path)
    assert host.handle({"op": "job", "pid": 77})["state"] == "starting"
    (root / "Log").mkdir()
    (root / "Log" / "medeia-oneshot-20261211-1-77.status.json").write_text(json.dumps({"state": "failed", "exit_code": 1}))
    r = host.handle({"op": "job", "pid": 77})
    assert r["state"] == "failed" and r["log"] == "Log/medeia-oneshot-20261211-1-77.log"


def test_bad_medeia_path_is_reported(tmp_path):
    host = mh.Host(config={"medeia_path": str(tmp_path / "nope")}, mpv_factory=FakeMpv)
    r = host.handle({"op": "pipeline", "command": ".help"})
    assert not r["ok"] and "Not a Medeia-Macina checkout" in r["error"]
    ping = host.handle({"op": "ping"})
    assert ping["ok"] and "medeia_error" in ping


def test_real_process_speaks_protocol(tmp_path):
    """The script itself, over real pipes (what the browser does)."""
    env = {**os.environ, "MEDEIA_MACINA_ROOT": ""}
    proc = subprocess.run([sys.executable, str(HOST_PY)], input=frame({"id": 9, "op": "bogus"}) + frame({"id": 10, "op": "pipeline"}),
                          capture_output=True, timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr
    r1, r2 = unframe_all(proc.stdout)
    assert r1 == {"id": 9, "ok": False, "error": "unknown op: bogus"}
    assert r2["id"] == 10 and not r2["ok"]
