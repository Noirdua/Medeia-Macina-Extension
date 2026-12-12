#!/usr/bin/env python3
"""Native messaging host for the Medeia-Macina browser extension.

Protocol: Chrome/Edge native messaging (uint32 little-endian length + UTF-8
JSON on stdin/stdout). Every request is ``{"id": <any>, "op": <str>, ...}``
and every reply is ``{"id": <same>, "ok": bool, ...}`` (``error`` on failure).

It reuses Medeia-Macina: the mpv plugin's ``mpv_ipc`` (same fixed IPC pipe the
REPL and the mpv Lua script use) to start/reuse mpv and control it, and the
base CLI's one-shot ``pipeline`` entry for Medeia commands (``file -add``...).
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, List, Optional

HOST_NAME = "com.medeia.macina"
HOST_VERSION = "0.1.0"
MAX_MESSAGE = 1024 * 1024  # browser -> host limit is 4 GB, host -> browser 1 MB
HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "host_config.json"


# ---------------------------------------------------------------------------
# framing
# ---------------------------------------------------------------------------

def read_message(stream: BinaryIO) -> Optional[Dict[str, Any]]:
    header = stream.read(4)
    if not header:
        return None
    if len(header) < 4:
        raise ValueError("truncated length header")
    (length,) = struct.unpack("<I", header)
    if length > 64 * 1024 * 1024:
        raise ValueError("message too large: %d" % length)
    body = stream.read(length)
    if len(body) < length:
        raise ValueError("truncated message body")
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("message must be a JSON object")
    return data


def encode_message(obj: Dict[str, Any]) -> bytes:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_MESSAGE:
        body = json.dumps({"id": obj.get("id"), "ok": False, "error": "reply too large"}).encode("utf-8")
    return struct.pack("<I", len(body)) + body


def write_message(stream: BinaryIO, obj: Dict[str, Any]) -> None:
    stream.write(encode_message(obj))
    stream.flush()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

class HostError(Exception):
    pass


def load_config() -> Dict[str, Any]:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def redact(text: Any) -> Any:
    """Never echo Hydrus access keys back (titles/paths can carry them)."""
    if not isinstance(text, str):
        return text
    import re

    return re.sub(r"(Hydrus-Client-API-Access-Key=)[^&\s]+", r"\1REDACTED", text, flags=re.I)


def quote_arg(value: str) -> str:
    """Quote a value for a Medeia pipeline string (double quotes, no escapes)."""
    text = str(value or "").replace('"', "%22").replace("\r", " ").replace("\n", " ")
    return '"' + text + '"'


class Host:
    def __init__(self, config: Optional[Dict[str, Any]] = None, mpv_factory: Optional[Callable[[], Any]] = None,
                 popen: Callable[..., Any] = subprocess.Popen) -> None:
        self.config = dict(config if config is not None else load_config())
        self._mpv_factory = mpv_factory
        self._popen = popen
        self._mpv = None

    # -- settings ----------------------------------------------------------
    def medeia_root(self, msg: Dict[str, Any]) -> Path:
        raw = str(msg.get("medeia_path") or self.config.get("medeia_path") or os.environ.get("MEDEIA_MACINA_ROOT") or "").strip()
        if not raw:
            raise HostError("Medeia path not set (extension Settings, or install script -MedeiaPath)")
        root = Path(raw).expanduser()
        if not (root / "scripts" / "cli_entry.py").exists():
            raise HostError("Not a Medeia-Macina checkout: %s (scripts/cli_entry.py missing)" % root)
        return root

    def python_exe(self, msg: Dict[str, Any]) -> str:
        return str(msg.get("python_path") or self.config.get("python_path") or sys.executable)

    def _import_medeia(self, root: Path) -> None:
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        os.environ.setdefault("MM_ROOT", str(root))

    def mpv(self, msg: Dict[str, Any]):
        if self._mpv is not None:
            return self._mpv
        if self._mpv_factory is not None:
            self._mpv = self._mpv_factory()
            return self._mpv
        root = self.medeia_root(msg)
        self._import_medeia(root)
        try:
            from PluginCore.registry import import_plugin_module  # type: ignore
        except Exception as exc:
            raise HostError("Cannot import Medeia from %s: %s" % (root, exc))
        mod = import_plugin_module("mpv.mpv_ipc")
        if mod is None:
            raise HostError("Medeia mpv plugin not installed (expected %s)" % (root / "plugins" / "mpv"))
        try:
            self._mpv = mod.MPV()
        except Exception as exc:
            raise HostError("mpv unavailable: %s" % exc)
        return self._mpv

    def ensure_running(self, msg: Dict[str, Any]):
        mpv = self.mpv(msg)
        if mpv.is_running():
            return mpv
        mpv.start()
        if not mpv.wait_for_ipc(retries=50, delay_seconds=0.2):
            raise HostError("mpv started but its IPC pipe did not come up")
        return mpv

    def command(self, mpv: Any, *cmd: Any) -> Any:
        resp = mpv.send({"command": list(cmd)}, silent=True)
        if not resp or resp.get("error") != "success":
            raise HostError("mpv %s failed: %s" % (cmd[0], (resp or {}).get("error", "no response")))
        return resp.get("data")

    # -- ops -----------------------------------------------------------------
    def op_ping(self, msg):
        info = {"version": HOST_VERSION, "python": sys.executable}
        try:
            info["medeia_path"] = str(self.medeia_root(msg))
        except HostError as exc:
            info["medeia_error"] = str(exc)
        try:
            info["mpv_running"] = bool(self.mpv(msg).is_running())
        except HostError as exc:
            info["mpv_running"] = False
            info["mpv_error"] = str(exc)
        return info

    def op_play(self, msg):
        items = msg.get("items")
        if not isinstance(items, list) or not items:
            raise HostError("play needs a non-empty items list")
        mode = str(msg.get("mode") or "replace")
        if mode not in ("replace", "append"):
            raise HostError("mode must be replace or append")
        mpv = self.ensure_running(msg)
        loaded = 0
        for idx, item in enumerate(items):
            if isinstance(item, str):
                item = {"url": item}
            url = str((item or {}).get("url") or "").strip()
            if not url:
                continue
            flag = "replace" if (mode == "replace" and loaded == 0) else "append-play"
            title = str(item.get("title") or "").strip()
            options = "force-media-title=%s" % title.replace(",", " ") if title else ""
            try:
                # mpv >= 0.38: loadfile <url> <flags> <index> <options>
                self.command(mpv, "loadfile", url, flag, -1, options)
            except HostError:
                # older mpv: loadfile <url> <flags> <options>
                self.command(mpv, "loadfile", url, flag, options)
            loaded += 1
        if not loaded:
            raise HostError("no playable urls")
        if mode == "replace":
            try:
                self.command(mpv, "set_property", "pause", False)
            except HostError:
                pass
        return {"loaded": loaded}

    CONTROL = {
        "toggle": lambda h, m, msg: h.command(m, "cycle", "pause"),
        "pause": lambda h, m, msg: h.command(m, "set_property", "pause", True),
        "play": lambda h, m, msg: h.command(m, "set_property", "pause", False),
        "next": lambda h, m, msg: h.command(m, "playlist-next", "force"),
        "prev": lambda h, m, msg: h.command(m, "playlist-prev", "force"),
        "stop": lambda h, m, msg: h.command(m, "stop"),
        "seek": lambda h, m, msg: h.command(m, "seek", float(msg.get("value") or 0),
                                            "absolute" if msg.get("absolute") else "relative"),
        "volume": lambda h, m, msg: h.command(m, "set_property", "volume", max(0.0, min(130.0, float(msg.get("value") or 0)))),
        "jump": lambda h, m, msg: h.command(m, "set_property", "playlist-pos", int(msg.get("value") or 0)),
    }

    def op_control(self, msg):
        action = str(msg.get("action") or "")
        fn = self.CONTROL.get(action)
        if fn is None:
            raise HostError("unknown control action: %s" % action)
        mpv = self.mpv(msg)
        if not mpv.is_running():
            raise HostError("mpv is not running")
        fn(self, mpv, msg)
        return {"action": action}

    def op_status(self, msg):
        mpv = self.mpv(msg)
        if not mpv.is_running():
            return {"running": False}
        out: Dict[str, Any] = {"running": True}
        for prop in ("media-title", "path", "pause", "time-pos", "duration", "volume", "playlist-pos", "idle-active"):
            out[prop.replace("-", "_")] = redact(mpv.get_property(prop, None))
        playlist = mpv.get_playlist(silent=True) or []
        out["playlist"] = [
            {"title": redact(str(e.get("title") or e.get("filename") or "")), "current": bool(e.get("current"))}
            for e in playlist[:200] if isinstance(e, dict)
        ]
        return out

    def op_pipeline(self, msg):
        command = str(msg.get("command") or "").strip()
        if not command:
            raise HostError("pipeline needs a command")
        root = self.medeia_root(msg)
        metadata = {"kind": str(msg.get("kind") or "browser-extension")}
        notify = msg.get("notify")
        if isinstance(notify, dict):
            metadata["mpv_notify"] = notify
        args = [self.python_exe(msg), str(root / "scripts" / "cli_entry.py"), "pipeline", "--pipeline", command,
                "--metadata-json", json.dumps(metadata)]
        kwargs: Dict[str, Any] = {"cwd": str(root), "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                                  "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = self._popen(args, **kwargs)
        return {"pid": proc.pid, "log_glob": "Log/medeia-oneshot-*-%d.log" % proc.pid}

    def op_job(self, msg):
        root = self.medeia_root(msg)
        pid = int(msg.get("pid") or 0)
        matches = sorted((root / "Log").glob("medeia-oneshot-*-%d.status.json" % pid))
        if not matches:
            return {"state": "starting"}
        try:
            status = json.loads(matches[-1].read_text(encoding="utf-8"))
        except Exception:
            return {"state": "running"}
        status["log"] = "Log/" + matches[-1].with_suffix("").with_suffix(".log").name
        return status

    def op_send_to_hydrus(self, msg):
        url = str(msg.get("url") or "").strip()
        instance = str(msg.get("instance") or "rpi").strip()
        if not url.lower().startswith(("http://", "https://")):
            raise HostError("send_to_hydrus needs an http(s) url")
        command = "file -download -url %s | file -add -plugin hydrusnetwork -instance %s" % (quote_arg(url), quote_arg(instance))
        return self.op_pipeline({**msg, "command": command, "kind": "browser-send-to-hydrus"})

    def handle(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        rid = msg.get("id")
        op = str(msg.get("op") or "")
        fn = getattr(self, "op_" + op, None) if op.isidentifier() else None
        if fn is None:
            return {"id": rid, "ok": False, "error": "unknown op: %s" % op}
        try:
            result = fn(msg) or {}
            return {"id": rid, "ok": True, **result}
        except HostError as exc:
            return {"id": rid, "ok": False, "error": str(exc)}
        except Exception as exc:  # keep the host alive
            return {"id": rid, "ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def serve(stdin: BinaryIO, stdout: BinaryIO, host: Optional[Host] = None) -> int:
    host = host or Host()
    while True:
        try:
            msg = read_message(stdin)
        except Exception as exc:
            write_message(stdout, {"id": None, "ok": False, "error": "bad message: %s" % exc})
            return 1
        if msg is None:
            return 0
        write_message(stdout, host.handle(msg))


def main() -> int:
    # stdout carries the protocol: keep any stray prints off it.
    real_out = sys.stdout.buffer
    sys.stdout = sys.stderr
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(real_out.fileno(), os.O_BINARY)
    return serve(sys.stdin.buffer, real_out)


if __name__ == "__main__":
    raise SystemExit(main())
