#!/usr/bin/env python3
"""Measure the native host's cost: process spawns and CPU, per call pattern.

  python scripts/measure_host.py spawn  [seconds] [interval]   # old: sendNativeMessage per poll
  python scripts/measure_host.py port   [seconds]              # new: one port, watch pushes
  python scripts/measure_host.py idle   [seconds]              # new: port open, no watch

Needs mpv + Medeia-Macina and Medeia-Macina-Plugin checkouts next to this repo
(MEDEIA_MACINA_ROOT / MEDEIA_PLUGIN_ROOT). Prints spawns/min and host CPU seconds.
"""
from __future__ import annotations

import json, os, resource, shutil, struct, subprocess, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
BASE = Path(os.environ.get("MEDEIA_MACINA_ROOT", HERE.parent / "Medeia-Macina"))
PLUGIN = Path(os.environ.get("MEDEIA_PLUGIN_ROOT", HERE.parent / "Medeia-Macina-Plugin"))


def frame(o):
    b = json.dumps(o).encode()
    return struct.pack("<I", len(b)) + b


def read(p):
    h = p.stdout.read(4)
    if len(h) < 4:
        return None
    return json.loads(p.stdout.read(struct.unpack("<I", h)[0]))


def setup():
    tmp = Path(tempfile.mkdtemp(prefix="mmext-meas-"))
    root = tmp / "base"
    shutil.copytree(BASE, root, ignore=shutil.ignore_patterns(".git", "Log", "medios.db*", "logs*", "__pycache__", ".venv", "venv", "tests", "plugins"))
    (root / "plugins").mkdir()
    if (BASE / "plugins" / "__init__.py").exists():
        shutil.copy2(BASE / "plugins" / "__init__.py", root / "plugins" / "__init__.py")
    shutil.copytree(PLUGIN / "mpv", root / "plugins" / "mpv", ignore=shutil.ignore_patterns("__pycache__"))
    sock = str(tmp / "mpv.sock")
    mpv = subprocess.Popen(["mpv", "--idle=yes", "--no-config", "--vo=null", "--ao=null", "--input-ipc-server=" + sock],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        if os.path.exists(sock):
            break
        time.sleep(0.1)
    env = {**os.environ, "MEDEIA_MPV_IPC": sock, "MEDEIA_MACINA_ROOT": str(root), "PYTHONPATH": ""}
    return tmp, mpv, env


def host_cmd():
    return [sys.executable, str(HERE / "host" / "medeia_host.py")]


def cpu_children():
    r = resource.getrusage(resource.RUSAGE_CHILDREN)
    return r.ru_utime + r.ru_stime


def main():
    mode = sys.argv[1]
    secs = float(sys.argv[2]) if len(sys.argv) > 2 else 30
    interval = float(sys.argv[3]) if len(sys.argv) > 3 else 1.5
    tmp, mpv, env = setup()
    base_cpu = cpu_children()  # includes setup copies (none) / mpv excluded until it exits
    spawns = 0
    try:
        if mode == "spawn":
            t0 = time.time()
            c0 = cpu_children()
            while time.time() - t0 < secs:
                p = subprocess.Popen(host_cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
                spawns += 1
                p.stdin.write(frame({"id": 1, "op": "status"}))
                p.stdin.flush()
                read(p)
                p.stdin.close()
                p.wait(timeout=20)
                time.sleep(max(0, interval))
            wall = time.time() - t0
            cpu = cpu_children() - c0
        else:
            p = subprocess.Popen(host_cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
            spawns = 1
            p.stdin.write(frame({"id": 1, "op": "ping"}))
            p.stdin.flush()
            read(p)
            if os.environ.get("PLAY"):
                p.stdin.write(frame({"id": 3, "op": "play", "mode": "replace", "items": [{"url": "av://lavfi:sine=frequency=440:duration=300"}]}))
                p.stdin.flush()
                read(p)
            if mode == "port":
                p.stdin.write(frame({"id": 2, "op": "watch"}))
                p.stdin.flush()
            time.sleep(1.0)
            t0 = time.time()
            ps0 = _proc_cpu(p.pid)
            pushes = 0
            end = t0 + secs
            import select
            while time.time() < end:
                r, _, _ = select.select([p.stdout], [], [], 0.5)
                if r:
                    if read(p) is not None:
                        pushes += 1
            wall = time.time() - t0
            cpu = _proc_cpu(p.pid) - ps0
            print("pushes:", pushes)
            p.stdin.close()
            t1 = time.time()
            p.wait(timeout=20)
            print("exit after EOF: %.2fs" % (time.time() - t1))
        print("mode=%s wall=%.0fs spawns=%d spawns/min=%.1f host_cpu=%.2fs cpu%%=%.2f" % (mode, wall, spawns, spawns * 60 / wall, cpu, 100 * cpu / wall))
    finally:
        mpv.terminate()
        mpv.wait(timeout=10)
        shutil.rmtree(tmp, ignore_errors=True)


def _proc_cpu(pid):
    with open("/proc/%d/stat" % pid) as f:
        parts = f.read().rsplit(")", 1)[1].split()
    return (int(parts[11]) + int(parts[12])) / os.sysconf("SC_CLK_TCK")


main()
