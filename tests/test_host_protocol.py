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


class _EarlyProc:
    pid = 4242
    args = ["mpv", "--idle=yes"]

    def wait(self, timeout=None):
        return 0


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

    def start(self, extra_args=None, **kw):
        self.started = True
        self.running = True
        self.extra_args = list(extra_args or [])
        return _EarlyProc()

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
    args = ["mpv", "--idle=yes"]

    def wait(self, timeout=None):
        return 0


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
    assert r["job_token"] and kw["env"]["MM_ONE_SHOT_JOB_TOKEN"] == r["job_token"]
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


# ---- v0.3: YouTube resolve, mpv logging, busy status, never-respawn ---------------------------

YT = "https://www.youtube.com/watch?v=abc123&list=PLx&t=30s"


@pytest.mark.parametrize("url,expected", [
    (YT, True),
    ("https://youtu.be/abc?t=5", True),
    ("https://music.youtube.com/watch?v=a", True),
    ("https://rr3---sn.googlevideo.com/videoplayback?x=1", False),
    ("https://vimeo.com/1", False),
    ("http://127.0.0.1:45869/get_files/file?file_id=1", False),
    ("ftp://youtube.com/x", False),
    ("", False),
])
def test_is_ytdlp_url(url, expected):
    assert mh.is_ytdlp_url(url) is expected


class FakePH:
    """Stands in for Medeia's pipeline_helper: records the url, drives _HELPER_SEND like the real op."""

    def __init__(self, result):
        self.result = result
        self.urls = []
        self.payloads = []
        self._HELPER_SEND = None

    def _run_op(self, op, payload):
        assert op == "ytdlp-resolve"
        self.urls.append(payload["url"])
        self.payloads.append(dict(payload))
        if self.result.get("success"):
            assert self._HELPER_SEND(["loadfile", "https://googlevideo/x", "replace", -1, {"ytdl": "no"}], "load")
        return self.result


def collect_events(host):
    events = []
    host.emit = events.append
    return events


def wait_event(events, name, timeout=5):
    import time as _t

    end = _t.time() + timeout
    while _t.time() < end:
        for e in events:
            if e.get("event") == name:
                return e
        _t.sleep(0.02)
    raise AssertionError("no %s event in %r" % (name, events))


def test_youtube_play_goes_through_medeia_resolver_with_raw_url(tmp_path):
    host, mpv, _ = make_host(tmp_path, FakeMpv(running=False))
    ph = FakePH({"success": True})
    host._ph = ph
    events = collect_events(host)
    reply = host.handle({"id": 1, "op": "play", "mode": "replace", "items": [{"url": YT, "title": "tab title"}]})
    assert reply["ok"] and reply["resolving"] == 1 and reply["loaded"] == 0
    ev = wait_event(events, "play-result")
    assert ev["ok"] is True
    assert ph.urls == [YT]  # not mangled: &list= and &t= intact
    # no plain loadfile of the page url (that would use mpv's ytdl_hook)
    assert not any(c[0] == "loadfile" and c[1] == YT for c in mpv.sent)
    assert any(c[0] == "loadfile" and c[1].startswith("https://googlevideo") for c in mpv.sent)


def test_youtube_resolve_failure_is_reported_to_popup(tmp_path):
    host, mpv, _ = make_host(tmp_path, FakeMpv(running=False))
    host._ph = FakePH({"success": False, "error": "yt-dlp failed: Sign in to confirm you're not a bot"})
    events = collect_events(host)
    assert host.handle({"id": 1, "op": "play", "items": [{"url": YT}]})["ok"]
    ev = wait_event(events, "play-result")
    assert ev["ok"] is False and "Sign in" in ev["error"]


def test_youtube_resolver_crash_is_reported(tmp_path):
    host, _, _ = make_host(tmp_path, FakeMpv(running=False))

    class Boom(FakePH):
        def _run_op(self, op, payload):
            raise RuntimeError("yt_dlp import failed")

    host._ph = Boom({})
    events = collect_events(host)
    host.handle({"id": 1, "op": "play", "items": [{"url": YT}]})
    ev = wait_event(events, "play-result")
    assert ev["ok"] is False and "yt_dlp import failed" in ev["error"]


def test_non_page_items_use_plain_loadfile_and_queue_resolves_pages(tmp_path):
    host, mpv, _ = make_host(tmp_path)
    host._ph = FakePH({"success": True})
    events = collect_events(host)
    host.handle({"id": 2, "op": "play", "items": [{"url": "http://h/a.mp3"}]})
    assert [c[1] for c in mpv.sent if c[0] == "loadfile"] == ["http://h/a.mp3"]
    assert host._ph.urls == []
    # queued YouTube page: resolved by Medeia's resolver (not mpv's own ytdl hook), told to append
    host.handle({"id": 1, "op": "play", "mode": "append", "items": [{"url": YT}]})
    ev = wait_event(events, "play-result")
    assert ev["ok"] and ev["queued"] is True
    assert host._ph.urls == [YT] and host._ph.payloads[-1]["append"] is True


def test_mpv_start_gets_log_file_and_python_script_opts(tmp_path):
    seen = {}

    class Mod:
        @staticmethod
        def _check_mpv_availability():
            return True, ""

    host, mpv, root = make_host(tmp_path, FakeMpv(running=False))
    host._mpv_factory = None
    host.mpv = lambda msg=None: mpv
    host.medeia_root = lambda msg=None: root
    host.python_exe = lambda msg=None: "C:\\Forgejo\\Medios-Macina\\.venv\\Scripts\\python.exe"
    host.ensure_running({})
    args = mpv.extra_args
    assert any(a.startswith("--log-file=") and a.endswith("mpv-extension.log") for a in args)
    assert any(a.startswith("--msg-level=") and "ytdl_hook=v" in a for a in args)
    so = [a for a in args if a.startswith("--script-opts=")][0]
    assert "medeia-python_path=C:/Forgejo/Medios-Macina/.venv/Scripts/python.exe" in so
    assert "medeia-cli_path=" in so


def test_mpv_exit_code_is_logged(tmp_path, caplog):
    host, _, _ = make_host(tmp_path)

    class P:
        pid = 77
        args = ["mpv", "--x"]

        def wait(self):
            return 3

    import logging
    import time

    with caplog.at_level(logging.INFO, logger=mh.log.name):
        host._track_mpv(P())
        end = time.time() + 3
        while time.time() < end and "exited with code 3" not in caplog.text:
            time.sleep(0.02)
    assert "pid=77" in caplog.text and "exited with code 3" in caplog.text


def test_only_play_starts_mpv(tmp_path):
    host, mpv, _ = make_host(tmp_path, FakeMpv(running=False))
    for op in ("status", "ping", "get_logs"):
        host.handle({"id": 1, "op": op})
    host.handle({"id": 2, "op": "control", "action": "pause"})
    host.handle({"id": 3, "op": "watch"})
    import time

    time.sleep(0.3)
    host.shutdown()
    assert mpv.started is False


def test_watch_treats_no_response_as_busy_not_dead(tmp_path):
    host, _, _ = make_host(tmp_path)
    events = collect_events(host)

    def slow(*a, **k):
        raise ConnectionError("no response for media-title")

    host.snapshot = slow
    host.handle({"id": 1, "op": "watch"})
    ev = wait_event(events, "status")
    host.shutdown()
    assert ev.get("busy") is True and ev.get("running") is True and "error" not in ev


def test_mpv_log_errors_extracts_ytdlp_failures(tmp_path):
    f = tmp_path / "mpv.log"
    f.write_text("old ERROR ignored\n")
    mark = f.stat().st_size
    f.write_text(f.read_text() + "[cplayer] playing\n[ytdl_hook] ERROR: [youtube] x: Sign in to confirm you're not a bot\n"
                 "[ytdl_hook] youtube-dl failed: unexpected error occurred\n[cplayer] Failed to recognize file format.\n"
                 "[x] Hydrus-Client-API-Access-Key=SECRET failed\n")
    errs = mh.mpv_log_errors(f, mark)
    assert any("Sign in" in e for e in errs) and not any("old ERROR" in e for e in errs)
    assert "SECRET" not in " ".join(errs)


def test_post_play_check_warns_when_mpv_goes_idle_with_errors(tmp_path):
    host, mpv, root = make_host(tmp_path)
    mpv.props["idle-active"] = True
    log_path = root / "Log" / "mpv-extension.log"
    log_path.parent.mkdir()
    log_path.write_text("")
    host.mpv_log_path = lambda msg=None: log_path
    log_path.write_text("[ytdl_hook] ERROR: unable to download\n")
    events = collect_events(host)

    class Stop:
        def wait(self, t):
            return False

    host._stop = Stop()
    host._post_play_check({}, "ytdlp", 0)
    ev = wait_event(events, "play-warning")
    assert ev["idle"] is True and "unable to download" in " ".join(ev["errors"])


def test_get_logs_includes_mpv_log(tmp_path):
    host, _, root = make_host(tmp_path)
    (root / "Log").mkdir()
    (root / "Log" / "mpv-extension.log").write_text("[cplayer] hello mpv\n")
    out = host.handle({"id": 1, "op": "get_logs"})
    assert "hello mpv" in out["mpv_log"] and out["mpv_log_path"].endswith("mpv-extension.log")


def test_get_hydrus_instance_from_medeia_config(tmp_path, monkeypatch):
    import types

    host, _, _ = make_host(tmp_path)
    host._import_medeia = lambda root, msg=None: None
    cfg = {"plugin": {"hydrusnetwork": {"rpi": {"NAME": "rpi", "URL": "http://100.1.1.1:45899", "API": "KEYVALUE"}}}}
    mod = types.ModuleType("SYS.config")
    mod.load_config = lambda: cfg
    monkeypatch.setitem(sys.modules, "SYS", types.ModuleType("SYS"))
    monkeypatch.setitem(sys.modules, "SYS.config", mod)
    out = host.handle({"id": 1, "op": "get_hydrus_instance", "instance": "rpi"})
    assert out["ok"] and out["url"] == "http://100.1.1.1:45899" and out["api_key"] == "KEYVALUE"
    bad = host.handle({"id": 2, "op": "get_hydrus_instance", "instance": "nope"})
    assert bad["ok"] is False


def test_one_shot_caller_eof_does_not_abandon_a_running_resolve(tmp_path):
    """Context menu uses sendNativeMessage: the port closes right after the reply."""
    import threading
    import time

    host, mpv, _ = make_host(tmp_path, FakeMpv(running=False))
    gate = threading.Event()

    class SlowPH(FakePH):
        def _run_op(self, op, payload):
            gate.wait(5)
            return super()._run_op(op, payload)

    host._ph = SlowPH({"success": True})
    out = io.BytesIO()
    threading.Timer(0.5, gate.set).start()
    t0 = time.time()
    mh.serve(io.BytesIO(frame({"id": 1, "op": "play", "items": [{"url": YT}]})), out, host)
    assert time.time() - t0 >= 0.4  # waited for the resolver
    assert any(c[0] == "loadfile" and c[1].startswith("https://googlevideo") for c in mpv.sent)


# ---- v0.3.1: stuck/dead pipe recovery, busy deadline, resolve deadline -------------------------


class ProbeMpv(FakeMpv):
    """FakeMpv with the v0.3.1 plugin API (probe / owner_pids / kill_owners)."""

    def __init__(self, states, owners=None):
        super().__init__(running=True)
        self.states = list(states)
        self.owners = list(owners or [])
        self.killed = []

    def probe(self, timeout=2.0):
        st = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"state": st}

    def owner_pids(self):
        return list(self.owners)

    def start(self, extra_args=None, **kw):
        self.states = ["ok"]
        return super().start(extra_args=extra_args, **kw)

    def kill_owners(self, extra_pids=None):
        self.killed.extend(extra_pids or self.owners)
        self.owners = []
        self.states = ["absent"]
        return self.killed


def test_play_recovers_unresponsive_mpv_by_killing_and_restarting(tmp_path, monkeypatch):
    monkeypatch.setattr(mh, "UNRESPONSIVE_GRACE", 0.6)
    mpv = ProbeMpv(["unresponsive"], owners=[777])
    host, _, _ = make_host(tmp_path, mpv=mpv)
    out = host.handle({"id": 1, "op": "play", "items": ["http://x/a.mp3"]})
    assert out["ok"], out
    assert mpv.killed == [777] and mpv.started is True


def test_play_kills_zombie_owner_when_pipe_is_absent(tmp_path):
    mpv = ProbeMpv(["absent"], owners=[555])
    host, _, _ = make_host(tmp_path, mpv=mpv)
    assert host.handle({"id": 1, "op": "play", "items": ["http://x/a.mp3"]})["ok"]
    assert mpv.killed == [555] and mpv.started


def test_play_reuses_healthy_mpv(tmp_path):
    mpv = ProbeMpv(["ok"], owners=[1])
    host, _, _ = make_host(tmp_path, mpv=mpv)
    assert host.handle({"id": 1, "op": "play", "items": ["http://x/a.mp3"]})["ok"]
    assert mpv.killed == [] and mpv.started is False


def test_unresponsive_without_owner_on_windows_gives_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(mh, "UNRESPONSIVE_GRACE", 0.2)
    monkeypatch.setattr(mh.os, "name", "nt")
    mpv = ProbeMpv(["unresponsive"], owners=[])
    host, _, _ = make_host(tmp_path, mpv=mpv)
    out = host.handle({"id": 1, "op": "play", "items": ["http://x/a.mp3"]})
    assert not out["ok"] and "taskkill /IM mpv.exe /F" in out["error"]


def test_watch_busy_turns_into_not_responding_after_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(mh, "BUSY_TIMEOUT", 0.5)
    host, _, _ = make_host(tmp_path)
    events = collect_events(host)

    def slow(*a, **k):
        raise ConnectionError("no response for media-title")

    host.snapshot = slow
    host.handle({"id": 1, "op": "watch", "interval": 0.5})
    first = wait_event(events, "status")
    assert first.get("busy") is True
    import time as _t

    end = _t.time() + 6
    stuck = None
    while _t.time() < end and stuck is None:
        stuck = next((e for e in events if e.get("unresponsive")), None)
        _t.sleep(0.05)
    host.shutdown()
    assert stuck and stuck["running"] is False and "Restart mpv" in stuck["error"]


def test_resolve_has_a_hard_deadline(tmp_path, monkeypatch):
    import time as _t
    import types

    monkeypatch.setattr(mh, "RESOLVE_TIMEOUT", 0.5)
    host, mpv, _ = make_host(tmp_path)
    ph = types.SimpleNamespace(_HELPER_SEND=None, _run_op=lambda op, data: _t.sleep(5) or {"success": True})
    host._ph = ph
    events = collect_events(host)
    out = host.handle({"id": 1, "op": "play", "items": ["https://www.youtube.com/watch?v=abc"]})
    assert out["ok"] and out["resolving"] == 1
    ev = wait_event(events, "play-result", timeout=4)
    assert ev["ok"] is False and "did not finish within" in ev["error"]


def test_superseded_resolve_does_not_load_over_newer_play(tmp_path):
    import threading as _th
    import types

    host, mpv, _ = make_host(tmp_path)
    gate = _th.Event()

    def run_op(op, data):
        gate.wait(3)
        ok = host._ph._HELPER_SEND(["loadfile", "http://stale", "replace"], "ytdlp-loadfile")
        return {"success": ok}

    host._ph = types.SimpleNamespace(_HELPER_SEND=None, _run_op=run_op)
    events = collect_events(host)
    host.handle({"id": 1, "op": "play", "items": ["https://www.youtube.com/watch?v=old"]})
    host.handle({"id": 2, "op": "play", "items": ["http://x/new.mp3"]})
    gate.set()
    host.wait_pending(5)
    assert ["loadfile", "http://stale", "replace"] not in mpv.sent
    assert not [e for e in events if e.get("event") == "play-result"]


def test_restart_mpv_op_kills_stuck_and_starts_fresh(tmp_path):
    mpv = ProbeMpv(["unresponsive", "unresponsive", "unresponsive"], owners=[999])
    host, _, _ = make_host(tmp_path, mpv=mpv)
    out = host.handle({"id": 1, "op": "restart_mpv"})
    assert out["ok"] and out["killed"] == [999] and out["was"] == "unresponsive" and mpv.started



def test_mpv_log_errors_ignores_verbose_chatter(tmp_path):
    f = tmp_path / "mpv.log"
    f.write_text("[   0.049][v][cplayer] Failed sending hook command auto_profiles/on_load. Removing hook.\n"
                 "[   0.102][d][vd] DR failed - disabling.\n"
                 "[   1.500][e][ffmpeg] https: HTTP error 403 Forbidden\n")
    errs = mh.mpv_log_errors(f, 0)
    assert errs == ["[   1.500][e][ffmpeg] https: HTTP error 403 Forbidden"]


def test_get_logs_includes_helper_and_lua_logs(tmp_path):
    host, _, root = make_host(tmp_path)
    (root / "Log").mkdir()
    (root / "Log" / "medeia-mpv-helper.log").write_text("[watch] mpv core NOT answering since 23:53:36\n")
    (root / "Log" / "medeia-mpv-lua.log").write_text("lua line\n")
    out = host.handle({"id": 1, "op": "get_logs"})
    assert "NOT answering" in out["helper_log"] and "lua line" in out["lua_log"]



# ---- v0.4.0: quality/format, start time, queue semantics, volume, domain list --------------------

def test_format_start_and_resolve_flag_reach_the_resolver(tmp_path):
    host, mpv, _ = make_host(tmp_path)
    host._ph = FakePH({"success": True})
    events = collect_events(host)
    fmt = "bv*[height<=720][vcodec^=avc1]+ba/b[height<=720]/b"
    out = host.handle({"id": 1, "op": "play", "items": [{"url": "https://example.org/v/1", "resolve": True, "format": fmt, "start": 621}]})
    assert out["ok"] and out["resolving"] == 1
    wait_event(events, "play-result")
    assert host._ph.payloads[-1] == {"url": "https://example.org/v/1", "format": fmt, "start": 621}


def test_resolve_false_forces_direct_load_even_for_youtube_hosts_and_start_option(tmp_path):
    host, mpv, _ = make_host(tmp_path)
    host._ph = FakePH({"success": True})
    host.handle({"id": 1, "op": "play", "items": [{"url": "https://h/a.mp3", "resolve": False, "start": 90, "title": "T"}]})
    load = [c for c in mpv.sent if c[0] == "loadfile"][0]
    assert load[1] == "https://h/a.mp3" and "start=90" in load[-1] and "force-media-title=T" in load[-1]
    assert host._ph.urls == []


def test_global_format_applies_to_resolved_items(tmp_path):
    host, _, _ = make_host(tmp_path)
    host._ph = FakePH({"success": True})
    events = collect_events(host)
    host.handle({"id": 1, "op": "play", "format": "bestaudio/best", "items": [{"url": YT}]})
    wait_event(events, "play-result")
    assert host._ph.payloads[-1]["format"] == "bestaudio/best"


def test_queue_when_nothing_is_playing_just_plays(tmp_path):
    mpv = FakeMpv()
    mpv.props["idle-active"] = True
    host, _, _ = make_host(tmp_path, mpv)
    out = host.handle({"id": 1, "op": "play", "mode": "append", "items": [{"url": "http://h/a.mp3"}]})
    assert out["ok"] and out["queued"] is False
    assert [c[2] for c in mpv.sent if c[0] == "loadfile"] == ["replace"]
    mpv2 = FakeMpv()
    mpv2.props["path"] = "C:\\Medeia\\plugins\\mpv\\splash.png"
    host2, _, _ = make_host(tmp_path / "b", mpv2)
    assert host2.handle({"id": 1, "op": "play", "mode": "append", "items": [{"url": "http://h/a.mp3"}]})["queued"] is False


def test_queue_while_playing_appends(tmp_path):
    host, mpv, _ = make_host(tmp_path)
    out = host.handle({"id": 1, "op": "play", "mode": "append", "items": [{"url": "http://h/a.mp3"}, {"url": "http://h/b.mp3"}]})
    assert out["queued"] is True
    assert [c[2] for c in mpv.sent if c[0] == "loadfile"] == ["append-play", "append-play"]
    assert ["set_property", "pause", False] not in mpv.sent


def test_replace_with_resolve_first_then_direct_items_do_not_race(tmp_path):
    host, mpv, _ = make_host(tmp_path)
    host._ph = FakePH({"success": True})
    host.handle({"id": 1, "op": "play", "items": [{"url": YT}, {"url": "http://h/b.mp3"}]})
    # the second item must not replace what the resolver is about to load
    assert [c[2] for c in mpv.sent if c[0] == "loadfile" and c[1] == "http://h/b.mp3"] == ["append-play"]


def test_remembered_volume_is_applied_on_play(tmp_path):
    host, mpv, _ = make_host(tmp_path)
    assert host.handle({"id": 1, "op": "play", "volume": 42, "items": [{"url": "http://h/a.mp3"}]})["ok"]
    assert ["set_property", "volume", 42.0] in mpv.sent
    mpv.sent.clear()
    host.handle({"id": 2, "op": "play", "volume": 999, "items": [{"url": "http://h/a.mp3"}]})
    assert ["set_property", "volume", 130.0] in mpv.sent
    mpv.sent.clear()
    host.handle({"id": 3, "op": "play", "items": [{"url": "http://h/a.mp3"}]})
    assert not any(c[:2] == ["set_property", "volume"] for c in mpv.sent)


def test_start_time_fallback_seeks_when_plugin_ignored_it(tmp_path):
    import time as _t

    host, mpv, _ = make_host(tmp_path)
    mpv.props["time-pos"] = 0.8
    host._post_play_check({}, "ytdlp", 0, start=621)
    end = _t.time() + 6
    while _t.time() < end and not any(c[0] == "seek" for c in mpv.sent):
        _t.sleep(0.05)
    host.shutdown()
    assert ["seek", 621, "absolute"] in mpv.sent
    # honoured by the plugin: playing already near the start -> no seek
    host2, mpv2, _ = make_host(tmp_path / "b")
    mpv2.props["time-pos"] = 620.5
    host2._post_play_check({}, "ytdlp", 0, start=621)
    _t.sleep(2.0)
    host2.shutdown()
    assert not any(c[0] == "seek" for c in mpv2.sent)


def test_ytdlp_domains_op_returns_a_sanitized_sorted_list(tmp_path):
    host, _, _ = make_host(tmp_path)
    host._domains_provider = lambda: ["youtube.com", "Vimeo.com", "1.html", "bad domain", "", None, "youtube.com", "tiktok.com"]
    out = host.handle({"id": 1, "op": "ytdlp_domains"})
    assert out["ok"] and out["domains"] == ["1.html", "tiktok.com", "vimeo.com", "youtube.com"] and out["count"] == 4
    host._domains_provider = lambda: []
    out = host.handle({"id": 2, "op": "ytdlp_domains"})
    assert not out["ok"] and "no domains" in out["error"]


def test_queue_onto_a_just_started_mpv_with_no_path_yet_plays(tmp_path):
    mpv = FakeMpv()
    mpv.props.pop("path", None)
    host, _, _ = make_host(tmp_path, mpv)
    out = host.handle({"id": 1, "op": "play", "mode": "append", "items": [{"url": "http://h/a.mp3"}]})
    assert out["queued"] is False
    assert [c[2] for c in mpv.sent if c[0] == "loadfile"] == ["replace"]


# ---- v0.4.1: split CLI/API checkouts ---------------------------------------------------------

def split_layout(tmp_path):
    cli = tmp_path / "Medeia-Macina-CLI"
    api = tmp_path / "Medeia-Macina-API"
    (cli / "scripts").mkdir(parents=True)
    (cli / "scripts" / "cli_entry.py").write_text("")
    (api / "SYS").mkdir(parents=True)
    (api / "PluginCore").mkdir(parents=True)
    return cli, api


def test_split_layout_autodetects_sibling_api_core(tmp_path):
    cli, api = split_layout(tmp_path)
    host = mh.Host(config={"medeia_path": str(cli)})
    assert host.core_root({}, cli).resolve() == api.resolve()
    assert host.core_root({"api_path": str(api)}, cli).resolve() == api.resolve()
    bad = tmp_path / "not-api"
    bad.mkdir()
    with pytest.raises(mh.HostError):
        host.core_root({"api_path": str(bad)}, cli)


def test_one_shot_receives_api_core_as_mm_root(tmp_path):
    cli, api = split_layout(tmp_path)
    calls = []

    def popen(args, **kw):
        calls.append((args, kw))
        return FakeProc()

    host = mh.Host(config={"medeia_path": str(cli), "api_path": str(api), "python_path": "py"}, popen=popen)
    r = host.handle({"id": 1, "op": "send_to_hydrus", "url": "https://example.com/x", "instance": "rpi"})
    assert r["ok"]
    kw = calls[0][1]
    assert kw["env"]["MM_ROOT"] == str(api.resolve())
    assert kw["env"]["MEDEIA_ROOT"] == str(api.resolve())
    assert str(cli) in kw["env"]["PYTHONPATH"] and str(api) in kw["env"]["PYTHONPATH"]


def test_get_logs_reads_helper_log_from_api_checkout(tmp_path):
    cli, api = split_layout(tmp_path)
    (api / "Log").mkdir()
    (cli / "Log").mkdir()
    (api / "Log" / "medeia-mpv-helper.log").write_text("[ytdlp-resolve] helper-core\n")
    (cli / "Log" / "medeia-mpv-lua.log").write_text("lua-cli\n")
    host = mh.Host(config={"medeia_path": str(cli), "api_path": str(api)}, mpv_factory=FakeMpv)
    out = host.handle({"id": 1, "op": "get_logs"})
    assert out["api_path"] == str(api.resolve())
    assert "helper-core" in out["helper_log"] and out["helper_log_path"].startswith(str(api.resolve()))
    assert "lua-cli" in out["lua_log"]
    ping = host.handle({"id": 2, "op": "ping"})
    assert ping["ok"] and ping["api_path"] == str(api.resolve())


def test_job_status_finds_redirector_child_status(tmp_path):
    cli, api = split_layout(tmp_path)
    (cli / "Log").mkdir()
    (cli / "Log" / "medeia-oneshot-20261219-1-900.status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0, "pid": 900}))
    host = mh.Host(config={"medeia_path": str(cli), "api_path": str(api)})
    host._jobs[500] = {"started": 0.0, "child_pids": [900], "status_file": ""}
    out = host.handle({"id": 1, "op": "job", "pid": 500})
    assert out["state"] == "completed" and out["log"] == "Log/medeia-oneshot-20261219-1-900.log"


def test_job_status_prefers_unique_job_token(tmp_path):
    cli, api = split_layout(tmp_path)
    (cli / "Log").mkdir()
    (cli / "Log" / "medeia-oneshot-20261219-1-901.status.json").write_text(
        json.dumps({"state": "failed", "exit_code": 1}))
    (cli / "Log" / "medeia-oneshot-20261219-1-902-tok42.status.json").write_text(
        json.dumps({"state": "completed", "exit_code": 0}))
    host = mh.Host(config={"medeia_path": str(cli), "api_path": str(api)})
    host._jobs[500] = {"started": 0.0, "token": "tok42", "child_pids": [901, 902], "status_file": ""}
    out = host.handle({"id": 1, "op": "job", "pid": 500})
    assert out["state"] == "completed" and out["log"] == "Log/medeia-oneshot-20261219-1-902-tok42.log"


def test_ensure_mpv_prefers_public_check_mpv_availability_with_legacy_fallback():
    import types

    calls = []
    mpv = FakeMpv(running=False)
    host = mh.Host(mpv_factory=lambda: mpv)
    host._mpv_mod = types.SimpleNamespace(
        check_mpv_availability=lambda: (calls.append('public') or True, None),
        _check_mpv_availability=lambda: (calls.append('private') or False, 'legacy'),
    )
    host.ensure_running({})
    assert calls == ['public']

    calls.clear()
    mpv2 = FakeMpv(running=False)
    host2 = mh.Host(mpv_factory=lambda: mpv2)
    host2._mpv_mod = types.SimpleNamespace(
        _check_mpv_availability=lambda: (calls.append('private') or True, None),
    )
    host2.ensure_running({})
    assert calls == ['private']


def test_ytdlp_resolve_prefers_public_run_op_with_legacy_fallback(monkeypatch):
    import threading
    import types

    calls = []
    done = threading.Event()
    mpv = FakeMpv(running=True)
    host = mh.Host(mpv_factory=lambda: mpv)
    def _pub(op, data):
        calls.append(('public', op))
        done.set()
        return {'ok': True, 'title': 'Public'}
    def _priv(op, data):
        calls.append(('private', op))
        done.set()
        return {'ok': True, 'title': 'Private'}
    pub_ph = types.SimpleNamespace(run_op=_pub, _run_op=_priv)
    monkeypatch.setattr(host, '_helper_module', lambda msg: pub_ph)
    host._resolve_async({}, mpv, 'https://www.youtube.com/watch?v=dQw4w9WgXcQ')
    assert done.wait(timeout=5)
    assert calls == [('public', 'ytdlp-resolve')]

    calls.clear()
    done.clear()
    priv_ph = types.SimpleNamespace(_run_op=_priv)
    monkeypatch.setattr(host, '_helper_module', lambda msg: priv_ph)
    host._resolve_async({}, mpv, 'https://www.youtube.com/watch?v=dQw4w9WgXcQ')
    assert done.wait(timeout=5)
    assert calls == [('private', 'ytdlp-resolve')]
