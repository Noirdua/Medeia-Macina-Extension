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
import logging
import logging.handlers
import os
import re
import struct
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, List, Optional

HOST_NAME = "com.medeia.macina"
HOST_VERSION = "0.3.0"
LOG_NAME = "medeia-extension-host.log"
MPV_LOG_NAME = "mpv-extension.log"
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 2  # 1 MB x 3 files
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


_SECRET_PATTERNS = [
    # query string / header / "key": "value" forms of the Hydrus access key
    re.compile(r"(Hydrus-Client-API-Access-Key\s*[=:]\s*)[^&\s\"',}]+", re.I),
    re.compile(r"(\"?(?:hydrusKey|hydrus_key|access_key|accessKey|api_key|apikey)\"?\s*[:=]\s*\"?)[^&\s\"',}]+", re.I),
]


def redact(text: Any) -> Any:
    """Never echo (or log) Hydrus access keys; titles/paths/urls can carry them."""
    if not isinstance(text, str):
        return text
    for pat in _SECRET_PATTERNS:
        text = pat.sub(r"\1REDACTED", text)
    return text


class _RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact(record.getMessage())
            record.args = ()
            if record.exc_info:
                record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)))
                record.exc_info = None
        except Exception:
            pass
        return True


log = logging.getLogger("medeia_host")
log.propagate = False


def log_path_for(root: Optional[Path]) -> Path:
    if root is not None:
        return Path(root) / "Log" / LOG_NAME
    return HERE / LOG_NAME


def setup_logging(root: Optional[Path], debug: bool = False) -> Path:
    """Rotating log in <Medeia>/Log (falls back to the host folder). Idempotent."""
    path = log_path_for(root)
    for h in list(log.handlers):
        log.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = logging.handlers.RotatingFileHandler(
            str(path), maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
    except Exception:
        path = HERE / LOG_NAME
        try:
            handler = logging.handlers.RotatingFileHandler(
                str(path), maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
        except Exception:
            handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(process)d] %(message)s"))
    handler.addFilter(_RedactFilter())
    log.addHandler(handler)
    log.setLevel(logging.DEBUG if debug else logging.INFO)
    return path


def tail_file(path: Path, max_bytes: int = 60000) -> str:
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            data = f.read()
        text = data.decode("utf-8", errors="replace")
        if size > max_bytes:
            text = text.split("\n", 1)[-1]
        return redact(text)
    except Exception:
        return ""


def quote_arg(value: str) -> str:
    """Quote a value for a Medeia pipeline string (double quotes, no escapes)."""
    text = str(value or "").replace('"', "%22").replace("\r", " ").replace("\n", " ")
    return '"' + text + '"'


STATUS_PROPS = ("media-title", "path", "pause", "time-pos", "duration", "volume", "playlist-pos", "idle-active")


_YTDLP_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
_DIRECT_HOSTS = ("googlevideo.com", "googleusercontent.com", "ytimg.com")


def is_ytdlp_url(url: str) -> bool:
    """Mirror of the Medeia Lua check: YouTube page URLs go through Medeia's yt-dlp
    resolver (mpv's own ytdl hook 403s googlevideo); everything else loads directly."""
    from urllib.parse import urlparse

    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if any(host == h or host.endswith("." + h) for h in _DIRECT_HOSTS):
        return False
    return any(host == h or host.endswith("." + h) for h in _YTDLP_HOSTS)


_ERROR_LINE = re.compile(r"(error|fail|403|404|unable|forbidden|not found|unsupported|sign in|bot)", re.I)


def mpv_log_errors(path: Path, offset: int, limit: int = 6) -> List[str]:
    """Error-looking lines mpv wrote to its log since `offset` (yt-dlp/ffmpeg failures)."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, offset))
            text = f.read().decode("utf-8", errors="replace")
    except Exception:
        return []
    lines = [redact(ln.strip()) for ln in text.splitlines() if _ERROR_LINE.search(ln) and "[statusline]" not in ln]
    return lines[-limit:]


class Host:
    def __init__(self, config: Optional[Dict[str, Any]] = None, mpv_factory: Optional[Callable[[], Any]] = None,
                 popen: Callable[..., Any] = subprocess.Popen) -> None:
        self.config = dict(config if config is not None else load_config())
        self._mpv_factory = mpv_factory
        self._popen = popen
        self._mpv = None
        self.emit: Callable[[Dict[str, Any]], None] = lambda obj: None  # set by serve()
        self._stop = threading.Event()
        self._kick = threading.Event()
        self._watch_thread: Optional[threading.Thread] = None
        self._watching = False
        self._client = None  # persistent mpv IPC connection used by the watcher
        self._rid = 1000
        self.debug = False
        self._mpv_proc = None
        self._mpv_mod = None
        self._ph = None
        self._pending: List[threading.Thread] = []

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
        t0 = time.time()
        try:
            from PluginCore.registry import import_plugin_module  # type: ignore
        except Exception as exc:
            raise HostError("Cannot import Medeia from %s: %s" % (root, exc))
        mod = import_plugin_module("mpv.mpv_ipc")
        if mod is None:
            raise HostError("Medeia mpv plugin not installed (expected %s)" % (root / "plugins" / "mpv"))
        try:
            # check_mpv=False: don't run `mpv --version` on every host start.
            self._mpv = mod.MPV(check_mpv=False)
        except Exception as exc:
            raise HostError("mpv unavailable: %s" % exc)
        self._mpv_mod = mod
        log.info("imported Medeia mpv plugin from %s in %.2fs", root, time.time() - t0)
        return self._mpv

    def reachable(self, mpv: Any) -> bool:
        """Cheap 'is mpv listening' (one connect; no Windows process listing)."""
        client_factory = getattr(mpv, "client", None)
        if client_factory is None:
            return bool(mpv.is_running())
        c = client_factory(silent=True)
        try:
            return bool(c.connect())
        except Exception:
            return False
        finally:
            try:
                c.disconnect()
            except Exception:
                pass

    def mpv_log_path(self, msg: Dict[str, Any]) -> Path:
        try:
            return self.medeia_root(msg) / "Log" / MPV_LOG_NAME
        except HostError:
            return HERE / MPV_LOG_NAME

    def ensure_running(self, msg: Dict[str, Any]):
        """Start mpv only here (an explicit play); never from status/watch/control."""
        mpv = self.mpv(msg)
        if mpv.is_running():
            return mpv
        mod = getattr(self, "_mpv_mod", None)
        if mod is not None and hasattr(mod, "_check_mpv_availability"):
            ok, reason = mod._check_mpv_availability()
            if not ok:
                raise HostError("mpv unavailable: %s" % reason)
        root = self.medeia_root(msg) if self._mpv_factory is None else None
        extra: List[str] = []
        mpv_log = self.mpv_log_path(msg)
        try:
            mpv_log.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        extra.append("--log-file=%s" % mpv_log)
        extra.append("--msg-level=all=info,cplayer=v,ytdl_hook=v,ffmpeg=v,stream=v")
        if root is not None:
            # Same interpreter/CLI the Medeia Lua would find, so its helper never falls
            # back to a bare `python` (Store alias / console window).
            py = self.python_exe(msg).replace("\\", "/")
            cli = str(root / "CLI.py").replace("\\", "/")
            extra.append("--script-opts=medeia-python_path=%s,medeia-cli_path=%s" % (py, cli))
        log.info("starting mpv (extra args: %s)", extra)
        proc = mpv.start(extra_args=extra)
        self._track_mpv(proc)
        if not mpv.wait_for_ipc(retries=50, delay_seconds=0.2):
            raise HostError("mpv started but its IPC pipe did not come up (see %s)" % mpv_log)
        return mpv

    def _track_mpv(self, proc: Any) -> None:
        if proc is None or not hasattr(proc, "wait"):
            log.info("mpv started (no process handle from this plugin version)")
            return
        self._mpv_proc = proc
        log.info("mpv pid=%s argv=%s", getattr(proc, "pid", "?"), redact(" ".join(map(str, getattr(proc, "args", []) or []))))

        def waiter() -> None:
            try:
                code = proc.wait()
                log.info("mpv pid=%s exited with code %s", getattr(proc, "pid", "?"), code)
                if self._mpv_proc is proc:
                    self._mpv_proc = None
            except Exception as exc:
                log.warning("mpv wait failed: %s", exc)

        threading.Thread(target=waiter, name="mpv-exit", daemon=True).start()

    def command(self, mpv: Any, *cmd: Any) -> Any:
        resp = mpv.send({"command": list(cmd)}, silent=True)
        if not resp or resp.get("error") != "success":
            raise HostError("mpv %s failed: %s" % (cmd[0], (resp or {}).get("error", "no response")))
        return resp.get("data")

    # -- ops -----------------------------------------------------------------
    def op_ping(self, msg):
        info = {"version": HOST_VERSION, "python": sys.executable, "log": str(self.log_file(msg))}
        try:
            info["medeia_path"] = str(self.medeia_root(msg))
        except HostError as exc:
            info["medeia_error"] = str(exc)
        try:
            info["mpv_running"] = self.reachable(self.mpv(msg))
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
        resolving = 0
        for idx, item in enumerate(items):
            if isinstance(item, str):
                item = {"url": item}
            url = str((item or {}).get("url") or "").strip()
            if not url:
                continue
            log.info("play %s mode=%s url=%s", "page" if is_ytdlp_url(url) else "direct", mode, redact(url))
            if mode == "replace" and loaded == 0 and resolving == 0 and is_ytdlp_url(url):
                self._resolve_async(msg, mpv, url)
                resolving += 1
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
        if not loaded and not resolving:
            raise HostError("no playable urls")
        if mode == "replace" and loaded:
            try:
                self.command(mpv, "set_property", "pause", False)
            except HostError:
                pass
        self._kick.set()
        if loaded:
            self._post_play_check(msg, "direct")
        return {"loaded": loaded, "resolving": resolving}

    # -- YouTube etc.: resolve with Medeia's yt-dlp plugin exactly like the Lua/helper does -----
    def _helper_module(self, msg):
        if self._ph is None:
            mod = self._mpv_mod
            root = self.medeia_root(msg)
            self._import_medeia(root)
            from PluginCore.registry import import_plugin_module  # type: ignore

            self._ph = import_plugin_module("mpv.pipeline_helper")
            if self._ph is None:
                raise HostError("Medeia mpv plugin has no pipeline_helper (update the plugin)")
        return self._ph

    def _resolve_async(self, msg, mpv, url: str) -> None:
        mark = None
        mpv_log = self.mpv_log_path(msg)
        try:
            mark = mpv_log.stat().st_size
        except Exception:
            pass

        def work() -> None:
            t0 = time.time()
            ok, error = False, ""
            try:
                ph = self._helper_module(msg)

                def send(command, label=""):
                    resp = mpv.send({"command": list(command)}, silent=True)
                    good = bool(resp and resp.get("error") == "success")
                    if not good:
                        log.warning("mpv ipc %s failed: %s", label or command[0], (resp or {}).get("error", "no response"))
                    return good

                ph._HELPER_SEND = send
                result = ph._run_op("ytdlp-resolve", {"url": url})
                ok = bool(result.get("success"))
                error = str(result.get("error") or "")
                if result.get("stderr"):
                    error = (error + " " + str(result["stderr"])).strip()
            except Exception as exc:
                error = "%s: %s" % (type(exc).__name__, exc)
                log.error("ytdlp resolve crashed\n%s", traceback.format_exc())
            took = time.time() - t0
            log.info("ytdlp resolve %s in %.1fs: %s url=%s", "ok" if ok else "FAILED", took, error, redact(url))
            self.emit({"event": "play-result", "ok": ok, "error": redact(error), "url": redact(url), "seconds": round(took, 1)})
            if ok:
                self._post_play_check(msg, "ytdlp", mark)
            self._kick.set()

        t = threading.Thread(target=work, name="ytdlp-resolve", daemon=True)
        self._pending.append(t)
        t.start()

    def wait_pending(self, timeout: float = 120.0) -> None:
        """A one-shot caller (context menu) closes the port right after the reply; finish loading first."""
        end = time.time() + timeout
        for t in list(self._pending):
            t.join(max(0.0, end - time.time()))
        self._pending = [t for t in self._pending if t.is_alive()]

    def _post_play_check(self, msg, kind: str, mark: Optional[int] = None) -> None:
        """Log what mpv is doing a few seconds after a play, and surface its own errors."""
        mpv_log = self.mpv_log_path(msg)
        if mark is None:
            try:
                mark = mpv_log.stat().st_size
            except Exception:
                mark = 0

        def check() -> None:
            for delay in (4.0, 8.0):
                if self._stop.wait(delay if delay == 4.0 else 4.0):
                    return
                try:
                    props = {p: self.mpv(msg).get_property(p, None) for p in ("idle-active", "core-idle", "path", "media-title", "time-pos")}
                except Exception as exc:
                    log.warning("post-play check (%s) failed: %s", kind, exc)
                    return
                errors = mpv_log_errors(mpv_log, mark)
                log.info("post-play check (%s) +%.0fs: %s errors=%s", kind, delay, redact(json.dumps(props, default=str)), errors)
                idle = props.get("idle-active") is True
                if idle or errors:
                    self.emit({"event": "play-warning", "ok": False, "kind": kind, "idle": idle, "errors": errors,
                               "error": "mpv is idle after loading; see %s" % mpv_log if idle else "; ".join(errors)})
                    return

        threading.Thread(target=check, name="post-play", daemon=True).start()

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
        if not self.reachable(mpv):
            raise HostError("mpv is not running")
        fn(self, mpv, msg)
        self._kick.set()
        return {"action": action}

    # -- status: one snapshot over one connection ---------------------------
    def _next_rid(self) -> int:
        self._rid += 1
        return self._rid

    def _get(self, client: Any, prop: str) -> Any:
        resp = client.send_command({"command": ["get_property", prop], "request_id": self._next_rid()})
        if resp is None:
            raise ConnectionError("no response for %s" % prop)
        return resp.get("data") if resp.get("error") == "success" else None

    def _playlist_view(self, playlist: Any) -> List[Dict[str, Any]]:
        return [
            {"title": redact(str(e.get("title") or e.get("filename") or "")), "current": bool(e.get("current"))}
            for e in (playlist or [])[:200] if isinstance(e, dict)
        ]

    def snapshot(self, msg: Dict[str, Any], persistent: bool = False) -> Dict[str, Any]:
        mpv = self.mpv(msg)
        client_factory = getattr(mpv, "client", None)
        if client_factory is None:  # test doubles
            if not mpv.is_running():
                return {"running": False}
            out: Dict[str, Any] = {"running": True}
            for prop in STATUS_PROPS:
                out[prop.replace("-", "_")] = redact(mpv.get_property(prop, None))
            out["playlist"] = self._playlist_view(mpv.get_playlist(silent=True))
            return out
        client = self._client if persistent else None
        if client is None:
            client = client_factory(silent=True)
            if not client.connect():
                return {"running": False}
            if persistent:
                self._client = client
        try:
            out = {"running": True}
            for prop in STATUS_PROPS:
                out[prop.replace("-", "_")] = redact(self._get(client, prop))
            out["playlist"] = self._playlist_view(self._get(client, "playlist"))
            return out
        except Exception:
            self._drop_client()
            raise
        finally:
            if not persistent:
                try:
                    client.disconnect()
                except Exception:
                    pass

    def _drop_client(self) -> None:
        c, self._client = self._client, None
        if c is not None:
            try:
                c.disconnect()
            except Exception:
                pass

    def op_status(self, msg):
        return self.snapshot(msg)

    # -- watcher: pushes status only while the popup asked for it ----------
    @staticmethod
    def _fingerprint(st: Dict[str, Any]):
        t = st.get("time_pos")
        return (st.get("running"), st.get("media_title"), st.get("pause"), int(t) if isinstance(t, (int, float)) else None,
                st.get("duration"), st.get("volume"), st.get("playlist_pos"), json.dumps(st.get("playlist"), sort_keys=True))

    def op_watch(self, msg):
        interval = max(0.5, min(10.0, float(msg.get("interval") or 1.0)))
        self._watch_msg = dict(msg)
        self._watch_interval = interval
        self._watching = True
        if self._watch_thread is None or not self._watch_thread.is_alive():
            self._watch_thread = threading.Thread(target=self._watch_loop, name="mpv-watch", daemon=True)
            self._watch_thread.start()
        self._kick.set()
        return {"watching": True, "interval": interval}

    def op_unwatch(self, msg):
        self._watching = False
        self._drop_client()
        return {"watching": False}

    def _watch_loop(self) -> None:
        last = None
        failures = 0
        delay = self._watch_interval
        log.info("watch started (interval %.1fs)", self._watch_interval)
        while not self._stop.is_set():
            if self._watching:
                try:
                    st = self.snapshot(self._watch_msg, persistent=True)
                    failures = 0
                    # mpv not running: back off 1s -> 2 -> 4 -> 5s instead of reconnecting every tick
                    delay = self._watch_interval if st.get("running") else min(5.0, max(delay, self._watch_interval) * 2)
                    fp = self._fingerprint(st)
                    if fp != last:
                        last = fp
                        self.emit({"event": "status", "ok": True, **st})
                except Exception as exc:
                    failures += 1
                    delay = min(10.0, self._watch_interval * (2 ** min(failures, 4)))
                    busy = "no response" in str(exc)  # mpv is busy (e.g. resolving a URL), not dead
                    (log.debug if busy and failures > 1 else log.warning)("watch poll failed (%d)%s: %s", failures, " [busy]" if busy else "", exc)
                    if failures == 1:
                        last = None
                        if busy:
                            self.emit({"event": "status", "ok": True, "running": True, "busy": True})
                        else:
                            self.emit({"event": "status", "ok": True, "running": False, "error": str(exc)})
            else:
                delay = 30.0  # parked until op_watch kicks us; no polling
            self._kick.wait(delay)
            self._kick.clear()
        self._drop_client()
        log.info("watch stopped")

    def shutdown(self) -> None:
        self._stop.set()
        self._kick.set()
        t = self._watch_thread
        if t is not None and t.is_alive():
            t.join(timeout=3)
        self._drop_client()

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
        log.info("started one-shot pid=%s: %s", proc.pid, command)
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

    # -- logging ops ----------------------------------------------------------
    def log_file(self, msg: Dict[str, Any]) -> Path:
        try:
            return log_path_for(self.medeia_root(msg))
        except HostError:
            return log_path_for(None)

    def op_set_debug(self, msg):
        self.debug = bool(msg.get("debug"))
        log.setLevel(logging.DEBUG if self.debug else logging.INFO)
        log.info("debug logging %s", "on" if self.debug else "off")
        return {"debug": self.debug}

    def op_get_logs(self, msg):
        """Tail of the host log + newest one-shot log, redacted (for bug reports)."""
        max_bytes = max(1000, min(200000, int(msg.get("max_bytes") or 60000)))
        out: Dict[str, Any] = {"host_version": HOST_VERSION, "python": sys.version, "executable": sys.executable,
                               "platform": sys.platform}
        path = self.log_file(msg)
        out["host_log_path"] = str(path)
        out["host_log"] = tail_file(path, max_bytes)
        mp = self.mpv_log_path(msg)
        out["mpv_log_path"] = str(mp)
        out["mpv_log"] = tail_file(mp, max_bytes)
        try:
            root = self.medeia_root(msg)
            out["medeia_path"] = str(root)
            logs = sorted((root / "Log").glob("medeia-oneshot-*.log"), key=lambda p: p.stat().st_mtime)
            if logs:
                out["oneshot_log_path"] = str(logs[-1])
                out["oneshot_log"] = tail_file(logs[-1], max_bytes)
        except HostError as exc:
            out["medeia_error"] = str(exc)
        return out

    def op_get_hydrus_instance(self, msg):
        """Read url/key of a Hydrus instance from Medeia's own config (to prefill Settings)."""
        name = str(msg.get("instance") or "rpi").strip().lower()
        root = self.medeia_root(msg)
        self._import_medeia(root)
        from SYS.config import load_config  # type: ignore

        inst = (((load_config() or {}).get("plugin") or {}).get("hydrusnetwork") or {})
        for key, entry in inst.items():
            if isinstance(entry, dict) and name in (str(key).lower(), str(entry.get("NAME") or "").lower()):
                return {"instance": key, "url": str(entry.get("URL") or ""), "api_key": str(entry.get("API") or "")}
        raise HostError("no Hydrus instance %r in Medeia config (have: %s)" % (name, ", ".join(map(str, inst)) or "none"))

    QUIET_OPS = {"status", "job", "watch", "unwatch"}

    def handle(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        rid = msg.get("id")
        op = str(msg.get("op") or "")
        fn = getattr(self, "op_" + op, None) if op.isidentifier() else None
        if fn is None:
            log.warning("unknown op %r", op)
            return {"id": rid, "ok": False, "error": "unknown op: %s" % op}
        t0 = time.time()
        quiet = op in self.QUIET_OPS
        try:
            result = fn(msg) or {}
            (log.debug if quiet else log.info)("op=%s ok %.0fms", op, (time.time() - t0) * 1000)
            return {"id": rid, "ok": True, **result}
        except HostError as exc:
            log.warning("op=%s failed %.0fms: %s", op, (time.time() - t0) * 1000, exc)
            return {"id": rid, "ok": False, "error": str(exc)}
        except Exception as exc:  # keep the host alive
            log.error("op=%s crashed %.0fms\n%s", op, (time.time() - t0) * 1000, traceback.format_exc())
            return {"id": rid, "ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def serve(stdin: BinaryIO, stdout: BinaryIO, host: Optional[Host] = None) -> int:
    """Blocking read loop. Returns on EOF (browser closed the port) or a bad frame."""
    host = host or Host()
    lock = threading.Lock()

    def emit(obj: Dict[str, Any]) -> None:
        with lock:
            try:
                write_message(stdout, obj)
            except Exception as exc:  # browser went away
                log.info("write failed (%s); stopping", exc)
                host._stop.set()

    host.emit = emit
    try:
        while True:
            try:
                msg = read_message(stdin)
            except Exception as exc:
                log.warning("bad message: %s", exc)
                emit({"id": None, "ok": False, "error": "bad message: %s" % exc})
                return 1
            if msg is None:
                log.info("browser disconnected (EOF); exiting")
                return 0
            emit(host.handle(msg))
            if host._stop.is_set():
                return 0
    finally:
        host.wait_pending()
        host.shutdown()


def main() -> int:
    # stdout carries the protocol: keep any stray prints off it.
    real_out = sys.stdout.buffer
    sys.stdout = sys.stderr
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(real_out.fileno(), os.O_BINARY)
    cfg = load_config()
    root = None
    raw = str(cfg.get("medeia_path") or os.environ.get("MEDEIA_MACINA_ROOT") or "").strip()
    if raw:
        root = Path(raw).expanduser()
    path = setup_logging(root, debug=bool(cfg.get("debug")))
    log.info("host %s starting: python=%s (%s) platform=%s medeia=%s log=%s",
             HOST_VERSION, sys.executable, sys.version.split()[0], sys.platform, root, path)
    try:
        code = serve(sys.stdin.buffer, real_out, Host(cfg))
    except Exception:
        log.error("host crashed\n%s", traceback.format_exc())
        code = 1
    log.info("host exit code=%s", code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
