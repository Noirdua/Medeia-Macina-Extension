"""Host resource behaviour: blocks on reads, exits on EOF, idle CPU, watch pushes, logging + redaction."""

from __future__ import annotations

import json
import logging
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import medeia_host as mh  # noqa: E402
from test_host_protocol import FakeMpv, frame, make_host, unframe_all  # noqa: E402

KEY = "deadbeef" * 8


def proc_cpu(pid: int) -> float:
    with open("/proc/%d/stat" % pid) as f:
        parts = f.read().rsplit(")", 1)[1].split()
    return (int(parts[11]) + int(parts[12])) / os.sysconf("SC_CLK_TCK")


def start_host(tmp_path, cfg=None, extra_env=None):
    root = tmp_path / "medeia"
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "cli_entry.py").write_text("")
    env = {**os.environ, "MEDEIA_MACINA_ROOT": str(root), "PYTHONPATH": ""}
    for key in ("MEDEIA_API_ROOT", "MEDEIA_ROOT", "MM_ROOT"):
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    p = subprocess.Popen([sys.executable, str(Path(mh.__file__))], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, env=env)
    return p, root


def call(p, msg):
    p.stdin.write(frame(msg))
    p.stdin.flush()
    (n,) = struct.unpack("<I", p.stdout.read(4))
    return json.loads(p.stdout.read(n))


@pytest.fixture(autouse=True)
def _reset_logging():
    yield
    for h in list(mh.log.handlers):
        mh.log.removeHandler(h)
        h.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc cpu accounting")
def test_idle_host_uses_no_cpu_and_exits_on_eof(tmp_path):
    p, root = start_host(tmp_path)
    assert call(p, {"id": 1, "op": "ping"})["ok"]
    time.sleep(0.5)
    c0 = proc_cpu(p.pid)
    time.sleep(3.0)
    assert proc_cpu(p.pid) - c0 < 0.05  # blocked on stdin, not spinning
    t0 = time.time()
    p.stdin.close()
    assert p.wait(timeout=10) == 0
    assert time.time() - t0 < 3
    log = (root / "Log" / mh.LOG_NAME).read_text()
    assert "browser disconnected" in log and "host exit code=0" in log


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc cpu accounting")
def test_failing_watch_backs_off_instead_of_spinning(tmp_path):
    root = tmp_path / "medeia"
    (root / "SYS").mkdir(parents=True, exist_ok=True)
    (root / "PluginCore").mkdir(parents=True, exist_ok=True)
    (root / "plugins").mkdir(parents=True, exist_ok=True)  # mpv plugin missing: every poll errors
    p, root = start_host(tmp_path, extra_env={"MEDEIA_API_ROOT": str(root)})
    r = call(p, {"id": 1, "op": "watch", "interval": 1})
    assert r["ok"]
    time.sleep(0.5)
    c0 = proc_cpu(p.pid)
    time.sleep(6.0)
    assert proc_cpu(p.pid) - c0 < 0.3
    p.stdin.close()
    assert p.wait(timeout=10) == 0
    log = (root / "Log" / mh.LOG_NAME).read_text()
    failures = log.count("watch poll failed")
    assert 1 <= failures <= 5, log  # exponential backoff, not one per tick


def test_eof_in_process_returns_zero_and_joins_watcher():
    import io

    host = mh.Host(config={}, mpv_factory=FakeMpv)
    out = io.BytesIO()
    assert mh.serve(io.BytesIO(frame({"id": 1, "op": "watch", "interval": 0.5})), out, host) == 0
    assert host._watch_thread is None or not host._watch_thread.is_alive()


class CountingMpv(FakeMpv):
    def __init__(self):
        super().__init__()
        self.status_calls = 0

    def is_running(self):
        self.status_calls += 1
        return True


def test_watch_pushes_only_on_change_and_stops_on_unwatch(tmp_path):
    mpv = CountingMpv()
    host, _, _ = make_host(tmp_path, mpv)
    events = []
    host.emit = events.append
    assert host.handle({"op": "watch", "interval": 0.5})["ok"]
    time.sleep(1.8)
    n_status = [e for e in events if e.get("event") == "status"]
    assert len(n_status) == 1  # nothing changed -> a single push
    assert n_status[0]["media_title"] == "Song" and "SECRET" not in json.dumps(n_status[0])
    mpv.props["time-pos"] = 99.0
    host._kick.set()
    time.sleep(0.5)
    assert len([e for e in events if e.get("event") == "status"]) == 2
    host.handle({"op": "unwatch"})
    calls = mpv.status_calls
    time.sleep(1.5)
    assert mpv.status_calls == calls  # parked: no polling while nobody watches
    host.shutdown()
    assert not host._watch_thread.is_alive()


def test_status_is_not_polled_without_watch(tmp_path):
    mpv = CountingMpv()
    host, _, _ = make_host(tmp_path, mpv)
    time.sleep(1.0)
    assert mpv.status_calls == 0


def test_log_ops_timing_debug_toggle_and_redaction(tmp_path):
    host, _, root = make_host(tmp_path)
    path = mh.setup_logging(root)
    assert path == root / "Log" / mh.LOG_NAME
    host.handle({"op": "ping"})
    host.handle({"op": "status"})  # quiet op: debug only
    host.handle({"op": "nope"})
    mh.log.info("url http://h/get_files/file?file_id=1&Hydrus-Client-API-Access-Key=%s", KEY)
    try:
        raise RuntimeError("boom Hydrus-Client-API-Access-Key=%s" % KEY)
    except RuntimeError:
        mh.log.error("crashed", exc_info=True)
    text = path.read_text()
    assert KEY not in text and "REDACTED" in text
    assert "op=ping ok" in text and "ms" in text and "unknown op" in text and "Traceback" in text
    assert "op=status" not in text
    assert host.handle({"op": "set_debug", "debug": True})["debug"] is True
    host.handle({"op": "status"})
    assert "op=status ok" in path.read_text()
    host.handle({"op": "set_debug", "debug": False})


def test_log_is_size_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(mh, "LOG_MAX_BYTES", 2000)
    path = mh.setup_logging(tmp_path)
    for i in range(400):
        mh.log.info("line %d %s", i, "x" * 50)
    files = sorted(p.name for p in (tmp_path / "Log").glob(mh.LOG_NAME + "*"))
    assert files == [mh.LOG_NAME, mh.LOG_NAME + ".1", mh.LOG_NAME + ".2"]
    assert all(p.stat().st_size <= 2600 for p in (tmp_path / "Log").glob(mh.LOG_NAME + "*"))


def test_get_logs_returns_redacted_tails(tmp_path):
    host, _, root = make_host(tmp_path)
    mh.setup_logging(root)
    mh.log.info("request access_key=%s", KEY)
    (root / "Log").mkdir(exist_ok=True)
    old = root / "Log" / "medeia-oneshot-1-1.log"
    new = root / "Log" / "medeia-oneshot-2-2.log"
    old.write_text("old")
    new.write_text("new run Hydrus-Client-API-Access-Key=%s\nexit code: 1" % KEY)
    os.utime(old, (1, 1))
    r = host.handle({"op": "get_logs"})
    assert r["ok"] and r["host_version"] == mh.HOST_VERSION
    assert "request" in r["host_log"] and r["oneshot_log_path"].endswith("medeia-oneshot-2-2.log")
    assert "exit code: 1" in r["oneshot_log"]
    assert KEY not in json.dumps(r)


def test_python_redact_forms():
    for t in ("a=1&Hydrus-Client-API-Access-Key=%s&b=2" % KEY, "Hydrus-Client-API-Access-Key: %s" % KEY,
              '{"hydrusKey": "%s"}' % KEY, "access_key=%s" % KEY):
        assert KEY not in mh.redact(t)
    assert mh.redact("a=1&Hydrus-Client-API-Access-Key=%s&b=2" % KEY).endswith("&b=2")
