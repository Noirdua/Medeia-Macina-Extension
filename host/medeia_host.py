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

import importlib.util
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
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, List, Optional

HOST_NAME = "com.medeia.macina"
HOST_VERSION = "0.4.1"
# Timeouts (seconds). Everything that can hang has a short deadline and a clear error.
PROBE_TIMEOUT = 2.0        # one IPC round trip to decide ok / absent / unresponsive
UNRESPONSIVE_GRACE = 3.0   # how long an unresponsive mpv may stay busy before play recovers it
BUSY_TIMEOUT = 12.0        # watcher: "busy" turns into "not responding" after this
RESOLVE_TIMEOUT = 45.0     # yt-dlp resolve + load (plugin: 30 s + fallback)
PLAYBACK_DEADLINE = 25.0   # after loadfile, warn if mpv still has not started playing
MPV_NETWORK_TIMEOUT = 20   # mpv --network-timeout (default 60 s per stalled request)
LOG_NAME = "medeia-extension-host.log"
MPV_LOG_NAME = "mpv-extension.log"
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 2  # 1 MB x 3 files
MAX_MESSAGE = 1024 * 1024  # browser -> host limit is 4 GB, host -> browser 1 MB
HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "host_config.json"
DOWNLOADS_DIR = HERE.parent / "downloads" / "files"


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


_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_ERROR_LINE = re.compile(r"(error|fail|403|404|unable|forbidden|not found|unsupported|sign in|bot)", re.I)
# mpv --log-file lines look like "[  0.049][v][cplayer] ..."; verbose/debug/trace/info lines are
# chatter ("Failed sending hook command ...", "DR failed") and must not be reported as play errors.
_QUIET_LEVEL = re.compile(r"^\[\s*[\d.]+\]\[[vdti]\]")
# Non-fatal background Lua probe errors that can appear while the requested
# video is loading or already playing successfully.
_IGNORE_ERROR_LINE = re.compile(
    r"\[medeia\]\s+(?:fetch|prefetch)-formats:|client removed during hook handling",
    re.I,
)


def mpv_log_errors(path: Path, offset: int, limit: int = 6) -> List[str]:
    """Error-looking lines mpv wrote to its log since `offset` (yt-dlp/ffmpeg failures)."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, offset))
            text = f.read().decode("utf-8", errors="replace")
    except Exception:
        return []
    lines = [redact(ln.strip()) for ln in text.splitlines() if _ERROR_LINE.search(ln) and "[statusline]" not in ln
             and not _IGNORE_ERROR_LINE.search(ln)
             and (not _QUIET_LEVEL.match(ln) or "ERROR:" in ln)]
    return lines[-limit:]


def _ytdlp_version() -> str:
    try:
        import yt_dlp  # type: ignore

        return str(getattr(getattr(yt_dlp, "version", None), "__version__", "?"))
    except Exception as exc:
        return "unavailable (%s)" % type(exc).__name__


def _looks_like_core(path: Optional[Path]) -> bool:
    """True for a Medeia-Macina-API checkout (or the old single-repo layout)."""
    try:
        return path is not None and (path / "SYS").is_dir() and (path / "PluginCore").is_dir()
    except Exception:
        return False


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
        self._play_gen = 0  # newest play request; older resolves must not load over it
        self._jobs: Dict[int, Dict[str, Any]] = {}  # launcher pid -> one-shot job metadata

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

    def core_root(self, msg: Dict[str, Any], root: Optional[Path] = None) -> Path:
        """Medeia-Macina-API checkout (SYS/, PluginCore/, plugins/, runtime DB).

        The CLI frontend lives in its own repo now; ``medeia_path`` points there and
        the API/core checkout is auto-detected unless Settings/config set ``api_path``.
        """
        msg = msg or {}
        root = root or self.medeia_root(msg)
        explicit = str(msg.get("api_path") or self.config.get("api_path") or os.environ.get("MEDEIA_API_ROOT") or "").strip()
        if explicit:
            candidate = Path(explicit).expanduser()
            if not _looks_like_core(candidate):
                raise HostError("Not a Medeia-Macina-API checkout: %s (SYS/ and PluginCore/ missing)" % candidate)
            return candidate.resolve()
        candidates: List[Path] = [root]
        for name in ("Medeia-Macina-API", "Medios-Macina"):
            candidates.append(root.parent / name)
        for env_name in ("MEDEIA_ROOT", "MM_ROOT"):
            raw_env = str(os.environ.get(env_name) or "").strip()
            if raw_env:
                candidates.append(Path(raw_env).expanduser())
        for module_name in ("SYS", "medeia_api"):
            try:
                spec = importlib.util.find_spec(module_name)
            except Exception:
                spec = None
            if spec is None:
                continue
            locations = list(getattr(spec, "submodule_search_locations", []) or [])
            if locations:
                try:
                    candidates.append(Path(locations[0]).resolve().parent)
                except Exception:
                    pass
            elif getattr(spec, "origin", None):
                try:
                    candidates.append(Path(spec.origin).resolve().parent.parent)
                except Exception:
                    pass
        for entry in sys.path:
            if entry:
                candidates.append(Path(entry))
        for candidate in candidates:
            try:
                resolved = candidate.expanduser().resolve()
            except Exception:
                continue
            if _looks_like_core(resolved):
                return resolved
        return root

    @staticmethod
    def _descendant_pids(pid: int) -> List[int]:
        """Child processes of ``pid`` (Windows venv python.exe redirects to a new PID)."""
        if os.name != "nt" or not pid:
            return []
        try:
            import ctypes
            import ctypes.wintypes as wt

            class PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wt.DWORD),
                    ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                    ("szExeFile", wt.WCHAR * 260),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
            kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
            kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
            kernel32.Process32FirstW.restype = wt.BOOL
            kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
            kernel32.Process32NextW.restype = wt.BOOL
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            snap = kernel32.CreateToolhelp32Snapshot(2, 0)
            if not snap or snap == ctypes.c_void_p(-1).value:
                return []
            try:
                children: Dict[int, List[int]] = {}
                entry = PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
                while ok:
                    children.setdefault(int(entry.th32ParentProcessID), []).append(int(entry.th32ProcessID))
                    ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
            finally:
                kernel32.CloseHandle(snap)
            out: List[int] = []
            queue = list(children.get(int(pid), []))
            while queue:
                child = queue.pop(0)
                if child not in out:
                    out.append(child)
                    queue.extend(children.get(child, []))
            return out
        except Exception:
            return []

    def _log_roots(self, msg: Dict[str, Any]) -> List[Path]:
        root = self.medeia_root(msg)
        core = self.core_root(msg, root)
        return [root, core] if core != root else [root]

    @staticmethod
    def _newest_file(paths: List[Path]) -> Optional[Path]:
        best: Optional[Path] = None
        best_mtime = -1.0
        for path in paths:
            try:
                mtime = path.stat().st_mtime
            except Exception:
                continue
            if mtime >= best_mtime:
                best, best_mtime = path, mtime
        return best

    def _import_medeia(self, root: Path, msg: Optional[Dict[str, Any]] = None) -> Path:
        core = self.core_root(msg or {}, root)
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        if core != root:
            core_text = str(core)
            if core_text not in sys.path:
                sys.path.insert(1 if sys.path and sys.path[0] == str(root) else 0, core_text)
        # SYS.database/config resolve runtime data (medios.db, logs) from MM_ROOT.
        # The CLI process must use the API checkout, not its own (config-less) repo.
        for key in ("MM_ROOT", "MEDEIA_ROOT"):
            os.environ[key] = str(core)
        return core

    def mpv(self, msg: Dict[str, Any]):
        if self._mpv is not None:
            return self._mpv
        if self._mpv_factory is not None:
            self._mpv = self._mpv_factory()
            return self._mpv
        root = self.medeia_root(msg)
        core = self._import_medeia(root, msg)
        t0 = time.time()
        try:
            from PluginCore.registry import import_plugin_module  # type: ignore
        except Exception as exc:
            raise HostError("Cannot import Medeia from %s: %s" % (root, exc))
        mod = import_plugin_module("mpv.mpv_ipc")
        if mod is None:
            raise HostError("Medeia mpv plugin not installed (expected %s)" % (core / "plugins" / "mpv"))
        try:
            # check_mpv=False: don't run `mpv --version` on every host start.
            self._mpv = mod.MPV(check_mpv=False)
        except Exception as exc:
            raise HostError("mpv unavailable: %s" % exc)
        self._mpv_mod = mod
        log.info("imported Medeia mpv plugin from %s (core %s) in %.2fs", root, core, time.time() - t0)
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

    def probe(self, mpv: Any, timeout: float = 0.0) -> Dict[str, Any]:
        """ok (answers IPC) / absent (nothing listening) / unresponsive (pipe open, no reply)."""
        fn = getattr(mpv, "probe", None)
        if callable(fn):
            try:
                return dict(fn(timeout=timeout or PROBE_TIMEOUT))
            except Exception as exc:
                return {"state": "unresponsive", "detail": "%s: %s" % (type(exc).__name__, exc)}
        # older plugin / test double: connect-only check
        return {"state": "ok" if self.reachable(mpv) else "absent"}

    def _owner_pids(self, mpv: Any) -> List[int]:
        pids: List[int] = []
        fn = getattr(mpv, "owner_pids", None)
        if callable(fn):
            try:
                pids = [int(p) for p in fn() or []]
            except Exception as exc:
                log.warning("listing mpv owner pids failed: %s", exc)
        proc = self._mpv_proc
        if proc is not None and getattr(proc, "poll", lambda: 0)() is None:
            pid = int(getattr(proc, "pid", 0) or 0)
            if pid and pid not in pids:
                pids.append(pid)
        return pids

    def recover_stuck(self, mpv: Any, why: str) -> List[int]:
        """Kill an mpv that holds our IPC pipe but no longer answers, then wait for the pipe to go away."""
        pids = self._owner_pids(mpv)
        log.warning("recovering stuck mpv (%s): killing pids=%s", why, pids)
        if not pids:
            if os.name == "nt":
                raise HostError(
                    "mpv's IPC pipe is open but not answering (%s), and no mpv process owning it was found. "
                    "Close it with: taskkill /IM mpv.exe /F  then try again." % why)
            return []  # POSIX: a new mpv simply replaces the stale socket
        killer = getattr(mpv, "kill_owners", None)
        if callable(killer):
            killer(extra_pids=pids)
        else:
            proc = self._mpv_proc
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
        end = time.time() + 5.0
        while time.time() < end:
            st = self.probe(mpv)
            if st.get("state") == "absent":
                break
            time.sleep(0.25)
        self._drop_client()
        log.info("stuck mpv recovery done; pipe state now %s", self.probe(mpv))
        return pids

    def ensure_running(self, msg: Dict[str, Any]):
        """Start mpv only here (an explicit play); never from status/watch/control.

        A healthy mpv is reused. A stuck one (pipe accepts connections but does not
        answer, or an mpv process owns the pipe name without serving it) is given
        UNRESPONSIVE_GRACE seconds, then killed and replaced.
        """
        t0 = time.time()
        mpv = self.mpv(msg)
        st = self.probe(mpv)
        log.info("mpv probe before play: %s (%.0fms)", st, (time.time() - t0) * 1000)
        if st.get("state") == "unresponsive":
            end = time.time() + UNRESPONSIVE_GRACE
            while time.time() < end and st.get("state") == "unresponsive":
                time.sleep(0.5)
                st = self.probe(mpv)
            if st.get("state") == "unresponsive":
                self.recover_stuck(mpv, "no IPC reply for %.0fs: %s" % (UNRESPONSIVE_GRACE, st.get("detail", "")))
                st = {"state": "absent"}
        if st.get("state") == "ok":
            self.point_downloads(mpv)
            return mpv
        # absent: a leftover mpv process may still own the pipe name (window closed, process alive)
        if getattr(mpv, "probe", None) is not None:
            stale = self._owner_pids(mpv)
            if stale:
                self.recover_stuck(mpv, "mpv process(es) %s own the pipe name but are not serving it" % stale)
        mod = getattr(self, "_mpv_mod", None)
        avail_fn = getattr(mod, "check_mpv_availability", None) or getattr(mod, "_check_mpv_availability", None)
        if callable(avail_fn):
            ok, reason = avail_fn()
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
        downloads = self.downloads_dir()
        extra.append("--screenshot-directory=%s" % downloads)
        extra.append("--msg-level=all=info,cplayer=v,ytdl_hook=v,ffmpeg=v,stream=v")
        extra.append("--network-timeout=%d" % MPV_NETWORK_TIMEOUT)
        if root is not None:
            # Same interpreter/CLI the Medeia Lua would find, so its helper never falls
            # back to a bare python (Store alias / console window).
            py = self.python_exe(msg).replace("\\", "/")
            cli = str(root / "CLI.py").replace("\\", "/")
            extra.append("--script-opts=medeia-python_path=%s,medeia-cli_path=%s" % (py, cli))
        log.info("starting mpv (extra args: %s)", extra)
        t1 = time.time()
        proc = mpv.start(extra_args=extra, cwd=str(downloads))
        self._track_mpv(proc)
        info = getattr(mpv, "last_start", None)
        if info:
            log.info("mpv start flags: %s", info)
        if getattr(mpv, "probe", None) is not None:
            # Wait for a real IPC *reply*: a bare connect can still reach the stale pipe/socket
            # of the process we just replaced.
            end = time.time() + 10.0
            st = {"state": "absent"}
            while time.time() < end:
                st = self.probe(mpv, timeout=0.5)
                if st.get("state") == "ok":
                    break
                time.sleep(0.1)
            if st.get("state") != "ok":
                raise HostError("mpv started but did not answer on its IPC pipe within 10s (%s; see %s)" % (st.get("state"), mpv_log))
            if proc is not None and st.get("pid") not in (None, getattr(proc, "pid", None)):
                log.warning("IPC answered from pid %s, not the mpv we started (pid %s)", st.get("pid"), getattr(proc, "pid", None))
        elif not mpv.wait_for_ipc(retries=50, delay_seconds=0.2):
            raise HostError("mpv started but its IPC pipe did not come up within 10s (see %s)" % mpv_log)
        log.info("mpv IPC up %.1fs after start (ensure_running total %.1fs)", time.time() - t1, time.time() - t0)
        self.point_downloads(mpv)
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
            cli_root = self.medeia_root(msg)
            info["medeia_path"] = str(cli_root)
            try:
                info["api_path"] = str(self.core_root(msg, cli_root))
            except HostError as exc:
                info["api_error"] = str(exc)
        except HostError as exc:
            info["medeia_error"] = str(exc)
        try:
            info["mpv_running"] = self.reachable(self.mpv(msg))
        except HostError as exc:
            info["mpv_running"] = False
            info["mpv_error"] = str(exc)
        return info

    @staticmethod
    def _start_seconds(item: Dict[str, Any]) -> Optional[float]:
        try:
            v = item.get("start")
            v = float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None

    def _idle_or_splash(self, mpv: Any) -> bool:
        """True when nothing real is playing (idle, or Medeia's splash image), so queueing should just play."""
        try:
            if mpv.get_property("idle-active", None) is True:
                return True
            path = str(mpv.get_property("path", "") or "").replace("\\", "/").lower()
            # no path yet = mpv was just started and has not loaded its splash image
            return not path or path.endswith("/splash.png") or path == "splash.png"
        except Exception:
            return False

    def op_play(self, msg):
        items = msg.get("items")
        if not isinstance(items, list) or not items:
            raise HostError("play needs a non-empty items list")
        mode = str(msg.get("mode") or "replace")
        if mode not in ("replace", "append"):
            raise HostError("mode must be replace or append")
        self._play_gen += 1
        t0 = time.time()
        mpv = self.ensure_running(msg)
        log.info("play: mpv ready in %.1fs", time.time() - t0)
        volume = msg.get("volume")
        if isinstance(volume, (int, float)) and not isinstance(volume, bool):
            try:
                self.command(mpv, "set_property", "volume", max(0.0, min(130.0, float(volume))))
            except HostError as exc:
                log.warning("could not set volume: %s", exc)
        effective = mode
        if mode == "append" and self._idle_or_splash(mpv):
            effective = "replace"
            log.info("queue requested but nothing is playing; playing instead")
        loaded = 0
        resolving = 0
        for idx, item in enumerate(items):
            if isinstance(item, str):
                item = {"url": item}
            url = str((item or {}).get("url") or "").strip()
            if not url:
                continue
            start = self._start_seconds(item)
            resolve = item.get("resolve")
            resolve = is_ytdlp_url(url) if resolve is None else bool(resolve)
            fmt = str(item.get("format") or msg.get("format") or "").strip()
            log.info("play %s mode=%s%s format=%s start=%s url=%s", "page" if resolve else "direct", effective,
                     " (queued as replace)" if effective != mode else "", fmt or "-", start or "-", redact(url))
            if resolve and resolving == 0 and (effective == "append" or loaded == 0):
                self._resolve_async(msg, mpv, url, fmt=fmt, start=start, append=(effective == "append"))
                resolving += 1
                continue
            flag = "replace" if (effective == "replace" and loaded == 0 and resolving == 0) else "append-play"
            title = str(item.get("title") or "").strip()
            opts = []
            if title:
                opts.append("force-media-title=%s" % title.replace(",", " "))
            if start:
                opts.append("start=%s" % (int(start) if float(start).is_integer() else start))
            options = ",".join(opts)
            try:
                # mpv >= 0.38: loadfile <url> <flags> <index> <options>
                self.command(mpv, "loadfile", url, flag, -1, options)
            except HostError:
                # older mpv: loadfile <url> <flags> <options>
                self.command(mpv, "loadfile", url, flag, options)
            loaded += 1
        if not loaded and not resolving:
            raise HostError("no playable urls")
        if effective == "replace" and loaded:
            try:
                self.command(mpv, "set_property", "pause", False)
            except HostError:
                pass
        self._kick.set()
        if loaded and effective == "replace":
            self._post_play_check(msg, "direct")
        return {"loaded": loaded, "resolving": resolving, "queued": effective == "append"}

    def op_ytdlp_domains(self, msg):
        """Domains Medeia's yt-dlp plugin supports (the extension caches this; it is not polled)."""
        provider = getattr(self, "_domains_provider", None)
        if provider is not None:
            raw = provider()
        else:
            root = self.medeia_root(msg)
            self._import_medeia(root, msg)
            t0 = time.time()
            try:
                from PluginCore.registry import get_plugin_class  # type: ignore

                cls = get_plugin_class("ytdlp")
                raw = list(cls.url_patterns()) if cls is not None else []
            except Exception as exc:
                raise HostError("Medeia yt-dlp plugin unavailable: %s" % exc)
            log.info("collected %d yt-dlp domain patterns in %.1fs", len(raw), time.time() - t0)
        domains = sorted({str(d).strip().lower() for d in raw if isinstance(d, str) and _DOMAIN_RE.match(str(d).strip().lower())})
        if not domains:
            raise HostError("Medeia's yt-dlp plugin returned no domains (is yt-dlp installed in its venv?)")
        return {"domains": domains, "count": len(domains), "ytdlp_version": _ytdlp_version()}

    # -- YouTube etc.: resolve with Medeia's yt-dlp plugin exactly like the Lua/helper does -----
    def _helper_module(self, msg):
        if self._ph is None:
            mod = self._mpv_mod
            root = self.medeia_root(msg)
            self._import_medeia(root, msg)
            from PluginCore.registry import import_plugin_module  # type: ignore

            self._ph = import_plugin_module("mpv.pipeline_helper")
            if self._ph is None:
                raise HostError("Medeia mpv plugin has no pipeline_helper (update the plugin)")
        return self._ph

    def _resolve_async(self, msg, mpv, url: str, fmt: str = "", start: Optional[float] = None, append: bool = False) -> None:
        mark = None
        mpv_log = self.mpv_log_path(msg)
        try:
            mark = mpv_log.stat().st_size
        except Exception:
            pass
        gen = self._play_gen

        def work() -> None:
            t0 = time.time()
            ok, error = False, ""
            box: Dict[str, Any] = {}
            try:
                ph = self._helper_module(msg)
                log.info("ytdlp resolve: helper module ready in %.1fs (yt-dlp %s)", time.time() - t0, _ytdlp_version())

                def send(command, label=""):
                    if gen != self._play_gen:
                        log.info("dropping %s from a superseded play request", label or command[0])
                        return False
                    ts = time.time()
                    resp = mpv.send({"command": list(command)}, silent=True)
                    good = bool(resp and resp.get("error") == "success")
                    took = time.time() - ts
                    if not good:
                        log.warning("mpv ipc %s failed after %.1fs: %s", label or command[0], took, (resp or {}).get("error", "no response"))
                    elif took > 1.0:
                        log.warning("mpv ipc %s slow: %.1fs", label or command[0], took)
                    return good

                ph._HELPER_SEND = send

                def run() -> None:
                    try:
                        data: Dict[str, Any] = {"url": url}
                        if fmt:
                            data["format"] = fmt
                        if start:
                            data["start"] = start
                        if append:
                            data["append"] = True
                        run_op_fn = getattr(ph, "run_op", None) or getattr(ph, "_run_op", None)
                        if not callable(run_op_fn):
                            raise HostError("mpv pipeline_helper does not expose run_op")
                        box["result"] = run_op_fn("ytdlp-resolve", data)
                    except Exception as exc:  # noqa: BLE001
                        box["exc"] = exc
                        box["tb"] = traceback.format_exc()

                inner = threading.Thread(target=run, name="ytdlp-resolve-op", daemon=True)
                inner.start()
                inner.join(RESOLVE_TIMEOUT)
                if inner.is_alive():
                    error = ("yt-dlp resolve did not finish within %.0fs (network, cookies or a YouTube challenge); "
                             "try again, or update yt-dlp: .venv\\Scripts\\pip install -U yt-dlp" % RESOLVE_TIMEOUT)
                    log.error("ytdlp resolve TIMEOUT after %.0fs url=%s", RESOLVE_TIMEOUT, redact(url))
                elif "exc" in box:
                    error = "%s: %s" % (type(box["exc"]).__name__, box["exc"])
                    log.error("ytdlp resolve crashed\n%s", box.get("tb", ""))
                else:
                    result = box.get("result") or {}
                    ok = bool(result.get("success"))
                    error = str(result.get("error") or "")
                    if result.get("stderr"):
                        error = (error + " " + str(result["stderr"])).strip()
            except Exception as exc:
                error = "%s: %s" % (type(exc).__name__, exc)
                log.error("ytdlp resolve crashed\n%s", traceback.format_exc())
            took = time.time() - t0
            if gen != self._play_gen and not ok:
                log.info("ytdlp resolve for a superseded play finished (%s) in %.1fs; not reporting", error, took)
                return
            log.info("ytdlp resolve %s in %.1fs: %s url=%s", "ok" if ok else "FAILED", took, error, redact(url))
            self.emit({"event": "play-result", "ok": ok, "error": redact(error), "url": redact(url), "seconds": round(took, 1), "queued": append})
            if ok and not append:
                self._post_play_check(msg, "ytdlp", mark, started=t0, start=start)
            self._kick.set()

        t = threading.Thread(target=work, name="ytdlp-resolve", daemon=True)
        self._pending.append(t)
        t.start()

    def wait_pending(self, timeout: float = RESOLVE_TIMEOUT + 5.0) -> None:
        """A one-shot caller (context menu) closes the port right after the reply; finish loading first."""
        end = time.time() + timeout
        for t in list(self._pending):
            t.join(max(0.0, end - time.time()))
        self._pending = [t for t in self._pending if t.is_alive()]

    def _post_play_check(self, msg, kind: str, mark: Optional[int] = None, started: Optional[float] = None,
                         start: Optional[float] = None) -> None:
        """Follow a play until mpv actually plays; log the time to first frame and surface stalls/errors."""
        mpv_log = self.mpv_log_path(msg)
        if mark is None:
            try:
                mark = mpv_log.stat().st_size
            except Exception:
                mark = 0
        t_load = time.time()
        t_req = started or t_load
        gen = self._play_gen

        def check() -> None:
            warned_stall = False
            while not self._stop.wait(1.0):
                if gen != self._play_gen:
                    return
                age = time.time() - t_load
                st = self.probe(self.mpv(msg))
                if st.get("state") != "ok":
                    if age >= BUSY_TIMEOUT:
                        log.warning("post-play (%s) +%.0fs: mpv %s %s", kind, age, st.get("state"), st.get("detail", ""))
                        self.emit({"event": "play-warning", "ok": False, "kind": kind, "unresponsive": st.get("state") == "unresponsive",
                                   "error": "mpv stopped answering %.0fs after loading (%s). Use Restart mpv in the popup." % (age, st.get("state"))})
                        return
                    continue
                try:
                    m = self.mpv(msg)
                    props = {p: m.get_property(p, None) for p in ("idle-active", "core-idle", "time-pos", "paused-for-cache", "demuxer-cache-duration", "media-title")}
                except Exception as exc:
                    log.warning("post-play check (%s) failed: %s", kind, exc)
                    return
                tp = props.get("time-pos")
                idle = props.get("idle-active") is True
                if not idle and isinstance(tp, (int, float)) and tp > 0:
                    log.info("post-play (%s): PLAYING %.1fs after loadfile, %.1fs after the play request", kind, age, time.time() - t_req)
                    if start and tp < start - 3:  # older plugin ignored the start option: seek ourselves
                        try:
                            self.command(m, "seek", start, "absolute")
                            log.info("seeked to requested start %ss", start)
                        except HostError as exc:
                            log.warning("seek to start %ss failed: %s", start, exc)
                    return
                errors = mpv_log_errors(mpv_log, mark)
                if idle and age >= 4.0:
                    log.info("post-play check (%s) +%.0fs: %s errors=%s", kind, age, redact(json.dumps(props, default=str)), errors)
                    self.emit({"event": "play-warning", "ok": False, "kind": kind, "idle": idle, "errors": errors,
                               "error": "mpv is idle after loading; see %s" % mpv_log if not errors else "; ".join(errors)})
                    return
                if age >= PLAYBACK_DEADLINE and not warned_stall:
                    warned_stall = True
                    log.warning("post-play (%s) +%.0fs: still not playing: %s errors=%s", kind, age, redact(json.dumps(props, default=str)), errors)
                    detail = "; ".join(errors) if errors else "buffering: %s" % props.get("paused-for-cache")
                    self.emit({"event": "play-warning", "ok": False, "kind": kind, "stalled": True,
                               "error": "mpv has not started playing %.0fs after loading (%s). See the mpv log in the bug report."
                               % (age, detail)})
                if age >= PLAYBACK_DEADLINE * 4:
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

    def op_restart_mpv(self, msg):
        """User-requested recovery: quit (or kill) the current mpv and start a fresh one."""
        mpv = self.mpv(msg)
        st = self.probe(mpv)
        killed: List[int] = []
        if st.get("state") == "ok":
            try:
                mpv.send({"command": ["quit"]}, silent=True)
            except Exception:
                pass
            end = time.time() + 3.0
            while time.time() < end and self.probe(mpv).get("state") != "absent":
                time.sleep(0.2)
        if self.probe(mpv).get("state") != "absent" or self._owner_pids(mpv):
            killed = self.recover_stuck(mpv, "restart requested (state %s)" % st.get("state"))
        self._play_gen += 1
        self.ensure_running(msg)
        self._kick.set()
        return {"restarted": True, "killed": killed, "was": st.get("state")}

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
        busy_since: Optional[float] = None
        unresponsive_sent = False
        was_running: Optional[bool] = None
        delay = self._watch_interval
        log.info("watch started (interval %.1fs)", self._watch_interval)
        while not self._stop.is_set():
            if self._watching:
                try:
                    st = self.snapshot(self._watch_msg, persistent=True)
                    if busy_since is not None:
                        log.info("mpv answered again after %.1fs busy", time.time() - busy_since)
                    failures, busy_since, unresponsive_sent = 0, None, False
                    running = bool(st.get("running"))
                    if was_running and not running:
                        proc = self._mpv_proc
                        log.info("mpv went away (tracked exit code %s)", getattr(proc, "returncode", None) if proc else "n/a")
                    was_running = running
                    # mpv not running: back off 1s -> 2 -> 4 -> 5s instead of reconnecting every tick
                    delay = self._watch_interval if running else min(5.0, max(delay, self._watch_interval) * 2)
                    fp = self._fingerprint(st)
                    if fp != last:
                        last = fp
                        self.emit({"event": "status", "ok": True, **st})
                except Exception as exc:
                    failures += 1
                    busy = "no response" in str(exc)  # pipe accepted the connection but mpv did not answer
                    last = None
                    if busy:
                        now = time.time()
                        busy_since = busy_since or now
                        age = now - busy_since
                        delay = min(2.0, self._watch_interval * 2)
                        self._drop_client()
                        if age < BUSY_TIMEOUT:
                            (log.debug if failures > 1 else log.warning)("watch poll failed (%d) [busy %.0fs]: %s", failures, age, exc)
                            self.emit({"event": "status", "ok": True, "running": True, "busy": True, "busy_seconds": round(age)})
                        elif not unresponsive_sent:
                            unresponsive_sent = True
                            pids = []
                            try:
                                pids = self._owner_pids(self.mpv(self._watch_msg))
                            except Exception:
                                pass
                            log.warning("mpv NOT RESPONDING for %.0fs (pipe open, no reply); owner pids=%s", age, pids)
                            self.emit({"event": "status", "ok": True, "running": False, "unresponsive": True, "busy_seconds": round(age),
                                       "error": "mpv is not responding (no reply for %.0fs). If you are dragging the mpv window, release it; otherwise click Restart mpv, or run: taskkill /IM mpv.exe /F" % age})
                    else:
                        delay = min(10.0, self._watch_interval * (2 ** min(failures, 4)))
                        log.warning("watch poll failed (%d): %s", failures, exc)
                        if failures == 1:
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

    def downloads_dir(self) -> Path:
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        return DOWNLOADS_DIR

    def point_downloads(self, mpv: Any) -> str:
        path = str(self.downloads_dir())
        try:
            self.command(mpv, "set_property", "screenshot-directory", path)
            self.command(mpv, "set_property", "user-data/medeia-downloads", path)
        except Exception as exc:
            log.warning("could not point mpv downloads at %s: %s", path, exc)
        return path

    def op_clear_downloads(self, msg):
        folder = self.downloads_dir()
        removed = 0
        for child in folder.iterdir():
            if not child.is_file():
                continue
            try:
                child.unlink()
                removed += 1
            except Exception as exc:
                log.warning("could not remove %s: %s", child, exc)
        return {"path": str(folder), "removed": removed}

    def op_pipeline(self, msg):
        command = str(msg.get("command") or "").strip()
        if not command:
            raise HostError("pipeline needs a command")
        root = self.medeia_root(msg)
        core = self.core_root(msg, root)
        metadata = {"kind": str(msg.get("kind") or "browser-extension")}
        notify = msg.get("notify")
        if isinstance(notify, dict):
            metadata["mpv_notify"] = notify
        args = [self.python_exe(msg), str(root / "scripts" / "cli_entry.py"), "pipeline", "--pipeline", command,
                "--metadata-json", json.dumps(metadata)]
        env = os.environ.copy()
        env["MM_ROOT"] = str(core)
        env["MEDEIA_ROOT"] = str(core)
        python_paths = [str(root), str(core)]
        if env.get("PYTHONPATH"):
            python_paths.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(python_paths))
        job_token = uuid.uuid4().hex[:12]
        env["MM_ONE_SHOT_JOB_TOKEN"] = job_token
        kwargs: Dict[str, Any] = {"cwd": str(root), "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                                  "stderr": subprocess.DEVNULL, "env": env}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        started = time.time()
        proc = self._popen(args, **kwargs)
        self._jobs[int(proc.pid)] = {
            "started": started,
            "token": job_token,
            "child_pids": [],
            "status_file": "",
        }
        log.info("started one-shot pid=%s token=%s (core %s): %s", proc.pid, job_token, core, command)
        return {"pid": proc.pid, "job_token": job_token, "log_glob": "Log/medeia-oneshot-*-%d.log" % proc.pid}

    @staticmethod
    def _token_matches(roots: List[Path], token: str) -> List[Path]:
        if not token:
            return []
        matches: List[Path] = []
        for root in roots:
            matches.extend((root / "Log").glob("medeia-oneshot-*-%s.status.json" % token))
        return matches

    @staticmethod
    def _status_matches(roots: List[Path], pid: int) -> List[Path]:
        matches: List[Path] = []
        for root in roots:
            matches.extend((root / "Log").glob("medeia-oneshot-*-%d.status.json" % pid))
        return matches

    def op_job(self, msg):
        pid = int(msg.get("pid") or 0)
        roots = self._log_roots(msg)
        job = self._jobs.get(pid)
        claimed = {
            str(other.get("status_file"))
            for other_pid, other in self._jobs.items()
            if other_pid != pid and other.get("status_file")
        }
        matches: List[Path] = []
        if job is not None and job.get("token"):
            matches = [p for p in self._token_matches(roots, str(job.get("token"))) if str(p) not in claimed]
        if not matches:
            matches = [p for p in self._status_matches(roots, pid) if str(p) not in claimed]
        if not matches and job is not None:
            children = list(job.get("child_pids") or [])
            if not children:
                children = self._descendant_pids(pid)
                job["child_pids"] = children
            for child in children:
                matches.extend(p for p in self._status_matches(roots, child) if str(p) not in claimed)
        if not matches and job is not None:
            # Windows venv python.exe can finish its child between polls; match by launch time.
            started = float(job.get("started") or 0.0)
            candidates: List[Path] = []
            for root in roots:
                for path in (root / "Log").glob("medeia-oneshot-*.status.json"):
                    if str(path) in claimed:
                        continue
                    try:
                        if path.stat().st_mtime >= started - 2.0:
                            candidates.append(path)
                    except Exception:
                        pass
            if candidates:
                candidates.sort(key=lambda p: p.stat().st_mtime)
                matches = [candidates[0]]
        newest = self._newest_file(matches)
        if newest is None:
            return {"state": "starting"}
        if job is not None:
            job["status_file"] = str(newest)
        try:
            status = json.loads(newest.read_text(encoding="utf-8"))
        except Exception:
            return {"state": "running"}
        status["log"] = "Log/" + newest.with_suffix("").with_suffix(".log").name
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
            core = self.core_root(msg, root)
            out["api_path"] = str(core)
            roots = [root, core] if core != root else [root]
            # mpv-side logs: the helper logs in the API checkout, Lua may log next to the CLI.
            for key, name in (("helper_log", "medeia-mpv-helper.log"), ("lua_log", "medeia-mpv-lua.log")):
                candidates = [r / "Log" / name for r in roots]
                found = self._newest_file(candidates)
                target = found or candidates[0]
                out[key + "_path"] = str(target)
                out[key] = tail_file(target, max_bytes // 2)
            logs: List[Path] = []
            for r in roots:
                logs.extend((r / "Log").glob("medeia-oneshot-*.log"))
            newest = self._newest_file(logs)
            if newest is not None:
                out["oneshot_log_path"] = str(newest)
                out["oneshot_log"] = tail_file(newest, max_bytes)
        except HostError as exc:
            out["medeia_error"] = str(exc)
        return out

    def op_get_hydrus_instance(self, msg):
        """Read url/key of a Hydrus instance from Medeia's own config (to prefill Settings)."""
        name = str(msg.get("instance") or "rpi").strip().lower()
        root = self.medeia_root(msg)
        self._import_medeia(root, msg)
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


def _protocol_payload(raw: str) -> Dict[str, Any]:
    import base64
    from urllib.parse import unquote, urlparse

    text = unquote(str(raw or "").strip().strip('"'))
    parsed = urlparse(text)
    parts = [part for part in (parsed.path or "").split("/") if part and part.lower() != "play"]
    if parsed.netloc and parsed.netloc.lower() != "play":
        parts.insert(0, parsed.netloc)
    token = parts[-1] if parts else ""
    pad = "=" * ((4 - len(token) % 4) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode((token + pad).encode("ascii")))
    except Exception as exc:
        raise HostError("bad protocol payload: %s" % exc) from exc
    if not isinstance(payload, dict):
        raise HostError("protocol payload must be an object")
    return payload


def open_requested_url(raw: str) -> int:
    """Play a URL handed to the medeia-macina:// protocol by the web player."""
    cfg = load_config()
    root = Path(str(cfg.get("medeia_path") or "")).expanduser() if cfg.get("medeia_path") else None
    setup_logging(root if root and root.exists() else None, debug=True)
    log.info("protocol open argv=%s", redact(str(raw or "")[:500]))
    try:
        payload = _protocol_payload(raw)
    except Exception:
        log.error("protocol payload failed\n%s", traceback.format_exc())
        return 2
    url = str(payload.get("url") or "").strip()
    title = str(payload.get("title") or "").strip()
    action = str(payload.get("type") or payload.get("action") or "play").strip() or "play"
    if not url.lower().startswith(("http://", "https://")):
        log.error("protocol play rejected url=%s", redact(url[:300]))
        return 2
    try:
        Host(cfg).op_play({
            "items": [{"url": url, "title": title}],
            "mode": "append" if action == "queue" else "replace",
        })
    except Exception:
        log.error("protocol play failed\n%s", traceback.format_exc())
        return 1
    return 0


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--open":
        return open_requested_url(sys.argv[2])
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
    log.info("host %s starting: pid=%s ppid=%s python=%s (%s) platform=%s medeia=%s log=%s",
             HOST_VERSION, os.getpid(), os.getppid(), sys.executable, sys.version.split()[0], sys.platform, root, path)
    try:
        code = serve(sys.stdin.buffer, real_out, Host(cfg))
    except Exception:
        log.error("host crashed\n%s", traceback.format_exc())
        code = 1
    log.info("host exit code=%s", code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
