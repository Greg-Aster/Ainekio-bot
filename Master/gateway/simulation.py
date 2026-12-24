"""Virtual simulation server, pairing builder, and headless host runner.

Single Body Control owner for:
  1. Serving the static `simulator.ainek.io/dist` bundle locally on a dedicated
     HTTP port (default 8792) so LAN and headless browsers run without HTTPS
     mixed-content blocks or weakening Body Control's admin CSP on :8791.
  2. Provisioning scoped virtual robot tokens (`ainekio-v2-sim`, `ainekio-v3-sim`,
     `ainekio-v1-sim`) in `RobotTokenStore` without touching physical robot pairings.
  3. Generating zero-log `#hash` launch URLs and `ainekio-pair:` codes for both
     the local simulator server and remote `https://simulator.ainek.io`, including
     multiplayer room create/join options.
  4. Running a managed headless Chromium/Chrome process on the Brain host so an
     autonomous robot can wander the virtual world and stay in a multiplayer room
     24/7 even when all operator browsers are closed.
  5. Supervising an on-demand `/robot`-only Cloudflare tunnel connector so
     `https://simulator.ainek.io` connects in one click from the Virtual
     simulation tab without exposing `:8791` or `/environment`.
"""
from __future__ import annotations

import asyncio
import atexit
import base64
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit

from gateway.security import RobotTokenStore
from gateway.server.service import GatewayError, GatewayService


VALID_SIM_MODELS = ("v1", "v2", "v3")
VALID_SIM_LEVELS = (
    "v2_lab",
    "mars_jezero",
    "observatory",
    "yggdrasil",
    "miranda",
    "solitude",
    "sci-fi-room",
    "canyon_sunset",
    "ruined_city",
    "graveyard",
)
VALID_MP_MODES = ("solo", "host", "join")

DEFAULT_REMOTE_SIMULATOR_URL = "https://simulator.ainek.io"
DEFAULT_SIMULATOR_PORT = 8792
DEFAULT_CLOUDFLARE_ROBOT_HOSTNAME = "robot-gateway.ainek.io"

_ROOM_SANITIZE_RE = re.compile(r"[^a-z0-9-]+")
_ROBOT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")
_TUNNEL_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
_SAFE_CRED_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_SAFE_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9.-]+$")
_UNSET: Any = object()

_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".wasm": "application/wasm",
    ".glb": "model/gltf-binary",
    ".bin": "application/octet-stream",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}


def default_simulator_dist_dir() -> Path:
    env_dir = os.environ.get("AINEKIO_SIMULATOR_DIST", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root / "apps" / "simulator" / "dist",
        repo_root / "apps" / "simulator.ainek.io" / "dist",
        repo_root.parent / "Merkin" / "apps" / "simulator.ainek.io" / "dist",
    )
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate.resolve()
    return candidates[0].resolve()


def find_chrome_binary() -> str | None:
    env_bin = os.environ.get("AINEKIO_CHROME_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    for candidate in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
    ):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def find_cloudflared_binary() -> str | None:
    env_bin = os.environ.get("AINEKIO_CLOUDFLARE_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    return shutil.which("cloudflared")


def _load_repo_ainekio_env(repo_root: Path) -> dict[str, str]:
    """Read AINEKIO_* defaults from repo `.env` without mutating `os.environ`."""
    env_file = repo_root / ".env"
    if not env_file.is_file():
        return {}
    values: dict[str, str] = {}
    try:
        lines = env_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key.startswith("AINEKIO_"):
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def _env_value(name: str, dotenv: dict[str, str], default: str = "") -> str:
    if name in os.environ:
        return os.environ[name]
    return dotenv.get(name, default)


def _probe_relay_ready(metrics_port: int | None, pidfile: Path | None) -> bool:
    if pidfile is not None and pidfile.is_file():
        try:
            if pidfile.read_text(encoding="utf-8", errors="ignore").strip().isdigit():
                return True
        except OSError:
            pass
    if metrics_port is None or metrics_port <= 0:
        return False
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", metrics_port, timeout=0.3)
        conn.request("GET", "/ready")
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    except OSError:
        return False
    except http.client.HTTPException:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def normalize_room_name(room: str) -> str:
    collapsed = re.sub(r"\s+", "-", room.strip().lower())
    return _ROOM_SANITIZE_RE.sub("", collapsed)[:48]


def default_robot_id_for_model(model: str) -> str:
    if model not in VALID_SIM_MODELS:
        return "ainekio-v2-sim"
    return f"ainekio-{model}-sim"


def encode_pairing_code(bundle: dict[str, Any]) -> str:
    raw = json.dumps(bundle, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"ainekio-pair:{b64}"


def build_launch_url(base_url: str, bundle: dict[str, Any]) -> str:
    clean_base = base_url.strip().rstrip("/") + "/"
    params = {k: str(v) for k, v in bundle.items() if v is not None and str(v) != ""}
    return f"{clean_base}#{urlencode(params)}"


class _SimulatorStaticServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], dist_root: Path) -> None:
        self.dist_root = dist_root.resolve()
        super().__init__(server_address, _SimulatorStaticHandler)


class _SimulatorStaticHandler(BaseHTTPRequestHandler):
    server: _SimulatorStaticServer

    def log_message(self, format: str, *args: object) -> None:
        # Keep static asset requests quiet in gateway console logs.
        return

    def do_HEAD(self) -> None:
        self._serve(send_body=False)

    def do_GET(self) -> None:
        self._serve(send_body=True)

    def _serve(self, *, send_body: bool) -> None:
        raw_path = urlsplit(self.path).path
        rel = raw_path.lstrip("/")
        if not rel or raw_path.endswith("/"):
            rel = f"{rel}index.html"
        root = self.server.dist_root
        try:
            target = (root / rel).resolve()
            target.relative_to(root)
        except (ValueError, OSError):
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if target.is_dir():
            target = (target / "index.html").resolve()
        if not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content_type = _MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
        try:
            data = target.read_bytes()
        except OSError:
            self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if send_body:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                return


_HEADLESS_WATCHDOG_SCRIPT = """\
import os, shutil, signal, subprocess, sys, threading

lifeline_fd = int(sys.argv[1])
ready_fd = int(sys.argv[2])
profile_dir = sys.argv[3]
cmd = sys.argv[4:]
os.set_inheritable(lifeline_fd, False)
os.set_inheritable(ready_fd, False)

watchdog_pid = os.getpid()
cleanup_lock = threading.Lock()
cleaned = False
proc = None


def _bind_parent_death():
    if sys.platform.startswith("linux"):
        try:
            import ctypes
            ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM, 0, 0, 0)
            if os.getppid() != watchdog_pid:
                os._exit(1)
        except Exception:
            pass


def cleanup():
    global cleaned
    with cleanup_lock:
        if cleaned:
            return
        cleaned = True
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                signal.signal(sig, signal.SIG_IGN)
            except Exception:
                pass
        pgid = os.getpgrp()
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
        if proc is not None:
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
        try:
            for entry in os.listdir("/proc"):
                if entry.isdigit():
                    pid = int(entry)
                    if pid != watchdog_pid:
                        try:
                            if os.getpgid(pid) == pgid:
                                os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
        except OSError:
            pass
        if profile_dir:
            shutil.rmtree(profile_dir, ignore_errors=True)


def _on_signal(_signum, _frame):
    raise SystemExit(0)


for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(_sig, _on_signal)

try:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        preexec_fn=_bind_parent_death,
    )
except OSError as exc:
    try:
        os.write(ready_fd, f"ERR:{exc}".encode("utf-8", errors="replace"))
    except OSError:
        pass
    os.close(ready_fd)
    if profile_dir:
        shutil.rmtree(profile_dir, ignore_errors=True)
    os._exit(127)

try:
    os.write(ready_fd, f"OK:{proc.pid}".encode("ascii"))
except OSError:
    pass
os.close(ready_fd)


def _watch_lifeline():
    try:
        while os.read(lifeline_fd, 64):
            pass
    except OSError:
        pass
    try:
        os.close(lifeline_fd)
    except OSError:
        pass
    cleanup()
    os._exit(0)


threading.Thread(target=_watch_lifeline, daemon=True).start()
rc = 0
try:
    rc = proc.wait()
except SystemExit as exc:
    rc = int(exc.code or 0)
finally:
    cleanup()
os._exit(rc if rc >= 0 else 128 + (-rc))
"""


def _atexit_close_simulation(ref: weakref.ReferenceType[SimulationManager]) -> None:
    mgr = ref()
    if mgr is not None:
        try:
            mgr.close()
        except Exception:
            pass


class SimulationManager:
    def __init__(
        self,
        *,
        gateway: GatewayService,
        event_loop: Any,
        token_store: RobotTokenStore,
        bind_host: str = "127.0.0.1",
        gateway_port: int = 8790,
        simulator_port: int | None = None,
        dist_dir: Path | None = None,
        chrome_bin: str | None = None,
        cloudflared_bin: Any = _UNSET,
        repo_root: Path | None = None,
        relay_runtime_dir: Path | None = None,
        relay_ready_timeout: float = 12.0,
        initial_settings: dict[str, Any] | None = None,
        save_settings_cb: Callable[[dict[str, Any]], None] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._gateway = gateway
        self._event_loop = event_loop
        self._token_store = token_store
        self._bind_host = bind_host
        self._gateway_port = int(gateway_port)
        env_port = os.environ.get("AINEKIO_SIMULATOR_PORT", "").strip()
        self._requested_port = (
            int(simulator_port)
            if simulator_port is not None
            else (int(env_port) if env_port else DEFAULT_SIMULATOR_PORT)
        )
        self._explicit_dist_dir = dist_dir.resolve() if dist_dir is not None else None
        self._chrome_bin = chrome_bin if chrome_bin is not None else find_chrome_binary()
        self._cloudflared_bin: str | None = (
            find_cloudflared_binary() if cloudflared_bin is _UNSET else cloudflared_bin
        )
        self._repo_root = (
            repo_root.resolve() if repo_root is not None else Path(__file__).resolve().parents[2]
        )
        self._relay_runtime_dir = (
            relay_runtime_dir.resolve()
            if relay_runtime_dir is not None
            else (self._repo_root / "build" / "gateway" / "cloudflare")
        )
        self._relay_ready_timeout = max(0.5, float(relay_ready_timeout))
        self._save_settings_cb = save_settings_cb
        self._on_event = on_event
        self._lock = threading.RLock()
        self._relay_start_lock = threading.Lock()

        dotenv = _load_repo_ainekio_env(self._repo_root)
        default_cf_host = _env_value(
            "AINEKIO_CLOUDFLARE_ROBOT_HOSTNAME", dotenv, DEFAULT_CLOUDFLARE_ROBOT_HOSTNAME
        ).strip()
        default_remote_ws = (
            f"wss://{default_cf_host}/robot"
            if default_cf_host
            else f"wss://{DEFAULT_CLOUDFLARE_ROBOT_HOSTNAME}/robot"
        )

        saved = dict(initial_settings or {})
        model = str(saved.get("model") or "v2")
        if model not in VALID_SIM_MODELS:
            model = "v2"
        level = str(saved.get("level") or "v2_lab")
        if level not in VALID_SIM_LEVELS:
            level = "v2_lab"
        mp = str(saved.get("mp") or "host")
        if mp not in VALID_MP_MODES:
            mp = "host"
        saved_room = normalize_room_name(str(saved.get("room") or ""))
        if mp == "host" and not saved_room:
            saved_room = "ainekio-world"
        saved_room_key = str(saved.get("room_key") or "").strip()[:64]
        if not saved_room_key:
            saved_room_key = secrets.token_urlsafe(16)

        env_auto_standby = os.environ.get("AINEKIO_SIMULATOR_AUTO_STANDBY", "").strip().lower()
        default_auto_standby = env_auto_standby in ("1", "true", "yes", "on")
        raw_auto_standby = saved.get("auto_standby", default_auto_standby)
        auto_standby = bool(raw_auto_standby) if isinstance(raw_auto_standby, bool) else default_auto_standby

        raw_resume_delay = saved.get("standby_resume_delay_s", 10.0)
        try:
            resume_delay_s = max(0.0, min(300.0, float(raw_resume_delay)))
        except (TypeError, ValueError):
            resume_delay_s = 10.0

        self._settings: dict[str, Any] = {
            "model": model,
            "robot_id": str(saved.get("robot_id") or default_robot_id_for_model(model)),
            "level": level,
            "mp": mp,
            "room": saved_room,
            "room_key": saved_room_key,
            "display_name": str(saved.get("display_name") or "Ainekio").strip()[:24],
            "remote_simulator_url": str(saved.get("remote_simulator_url") or DEFAULT_REMOTE_SIMULATOR_URL).strip()
            or DEFAULT_REMOTE_SIMULATOR_URL,
            "remote_ws_url": str(saved.get("remote_ws_url") or default_remote_ws).strip() or default_remote_ws,
            "auto_standby": auto_standby,
            "standby_resume_delay_s": resume_delay_s,
        }

        self._standby_running: bool = False
        self._standby_thread: threading.Thread | None = None
        self._standby_wake = threading.Event()
        self._standby_subscribed: bool = False
        self._manual_standby_paused: bool = False
        self._last_physical_seen_at: float | None = None
        self._last_standby_crash_at: float | None = None
        self._cloud_robot_ws_url: str | None = None
        self._cloud_simulator_url: str | None = None

        self._http_server: _SimulatorStaticServer | None = None
        self._http_thread: threading.Thread | None = None
        self._http_error: str | None = None

        self._headless_proc: subprocess.Popen[bytes] | None = None
        self._headless_lifeline_fd: int | None = None
        self._headless_browser_pid: int | None = None
        self._headless_profile_dir: Path | None = None
        self._headless_config: dict[str, Any] | None = None
        self._headless_started_at: float | None = None
        self._headless_last_error: str | None = None

        self._relay_proc: subprocess.Popen[bytes] | None = None
        self._relay_lifeline_fd: int | None = None
        self._relay_pid: int | None = None
        self._relay_metrics_port: int | None = None
        self._relay_pidfile: Path | None = None
        self._relay_logfile: Path | None = None
        self._relay_started_at: float | None = None
        self._relay_ready: bool = False
        self._relay_last_error: str | None = None
        atexit.register(_atexit_close_simulation, weakref.ref(self))

    def configure_cloud_target(
        self, *, robot_ws_url: str, simulator_url: str = DEFAULT_REMOTE_SIMULATOR_URL
    ) -> None:
        with self._lock:
            self._cloud_robot_ws_url = robot_ws_url.strip()
            self._cloud_simulator_url = simulator_url.strip()
            if self._cloud_robot_ws_url:
                self._settings["remote_ws_url"] = self._cloud_robot_ws_url

    def _emit(self, event: str, **data: Any) -> None:
        if self._on_event is not None:
            try:
                self._on_event(event, data)
            except Exception:
                pass

    @property
    def dist_dir(self) -> Path:
        return self._explicit_dist_dir if self._explicit_dist_dir is not None else default_simulator_dist_dir()

    def dist_available(self) -> bool:
        return (self.dist_dir / "index.html").is_file()

    @staticmethod
    def _resolve_simulator_bind_host(bind_host: str) -> str:
        explicit = os.environ.get("AINEKIO_SIMULATOR_HOST", "").strip()
        if explicit:
            candidate = explicit
        else:
            candidate = bind_host.strip()
            if (
                candidate.lower() in ("", "127.0.0.1", "localhost", "::1", "[::1]")
                and os.environ.get("AINEKIO_DASHBOARD_CONNECTION", "").strip().lower() == "lan"
            ):
                return "0.0.0.0"
        if candidate.lower() in ("", "127.0.0.1", "localhost", "::1", "[::1]"):
            return "127.0.0.1"
        if candidate.startswith("[") and candidate.endswith("]"):
            return candidate[1:-1]
        return candidate

    def ensure_local_server(self) -> int:
        with self._lock:
            if self._http_server is not None:
                return int(self._http_server.server_address[1])
            dist_root = self.dist_dir
            if not (dist_root / "index.html").is_file():
                self._http_error = f"Built simulator bundle not found at {dist_root}"
                raise GatewayError(self._http_error)
            bind = self._resolve_simulator_bind_host(self._bind_host)
            try:
                srv = _SimulatorStaticServer((bind, self._requested_port), dist_root)
            except OSError:
                # Fall back to an ephemeral port if the default port is already in use.
                srv = _SimulatorStaticServer((bind, 0), dist_root)
            self._http_server = srv
            self._http_error = None
            t = threading.Thread(target=srv.serve_forever, name="ainekio-local-simulator", daemon=True)
            self._http_thread = t
            t.start()
            port = int(srv.server_address[1])
            self._emit("local_simulator_server_started", bind=bind, port=port)
            return port

    def _validate_and_apply_options(self, payload: dict[str, Any]) -> dict[str, Any]:
        model = str(payload.get("model") or self._settings["model"]).strip().lower()
        if model not in VALID_SIM_MODELS:
            raise ValueError(f"Unsupported simulator robot model: {model}")
        prev_model = self._settings["model"]
        raw_robot_id = str(payload.get("robot_id") or "").strip()
        if not raw_robot_id:
            if model != prev_model and self._settings["robot_id"] == default_robot_id_for_model(prev_model):
                robot_id = default_robot_id_for_model(model)
            else:
                robot_id = self._settings["robot_id"]
        else:
            robot_id = raw_robot_id
        if not _ROBOT_ID_RE.fullmatch(robot_id):
            raise ValueError("Invalid virtual robot_id")

        level = str(payload.get("level") or self._settings["level"]).strip()
        if level not in VALID_SIM_LEVELS:
            raise ValueError(f"Unsupported simulator level: {level}")

        mp = str(payload.get("mp") or self._settings["mp"]).strip().lower()
        if mp not in VALID_MP_MODES:
            raise ValueError(f"Unsupported multiplayer mode: {mp}")

        room = normalize_room_name(
            str(payload["room"]) if "room" in payload and payload["room"] is not None else self._settings["room"]
        )
        if mp == "host" and not room:
            room = "ainekio-world"
        if mp in ("host", "join") and len(room) < 3:
            raise ValueError("Multiplayer room name must be at least 3 letters or numbers")

        display_name = (
            str(payload["display_name"]).strip()[:24]
            if "display_name" in payload and payload["display_name"] is not None
            else self._settings["display_name"]
        )
        remote_sim_url = (
            str(payload.get("remote_simulator_url") or self._settings["remote_simulator_url"]).strip()
            or DEFAULT_REMOTE_SIMULATOR_URL
        )
        if not (remote_sim_url.startswith("https://") or remote_sim_url.startswith("http://")):
            raise ValueError("Remote simulator URL must start with https:// or http://")

        remote_ws_url = str(payload.get("remote_ws_url") or self._settings["remote_ws_url"]).strip()
        if remote_ws_url and not (remote_ws_url.startswith("ws://") or remote_ws_url.startswith("wss://")):
            if remote_ws_url.startswith("https://"):
                remote_ws_url = "wss://" + remote_ws_url[len("https://") :]
            elif remote_ws_url.startswith("http://"):
                remote_ws_url = "ws://" + remote_ws_url[len("http://") :]
            else:
                remote_ws_url = f"wss://{remote_ws_url}"
        if remote_ws_url and urlsplit(remote_ws_url).path in ("", "/"):
            remote_ws_url = remote_ws_url.rstrip("/") + "/robot"

        auto_standby = self._settings.get("auto_standby", False)
        if "auto_standby" in payload and payload["auto_standby"] is not None:
            if not isinstance(payload["auto_standby"], bool):
                raise ValueError("auto_standby must be a boolean")
            auto_standby = payload["auto_standby"]
            if auto_standby:
                self._manual_standby_paused = False

        standby_resume_delay_s = float(self._settings.get("standby_resume_delay_s", 10.0))
        if "standby_resume_delay_s" in payload and payload["standby_resume_delay_s"] is not None:
            try:
                val = float(payload["standby_resume_delay_s"])
            except (TypeError, ValueError) as exc:
                raise ValueError("standby_resume_delay_s must be a number") from exc
            if not (0.0 <= val <= 300.0):
                raise ValueError("standby_resume_delay_s must be between 0 and 300 seconds")
            standby_resume_delay_s = val

        room_key = str(self._settings.get("room_key") or "").strip()[:64]
        if payload.get("rotate_room_key") is True or not room_key:
            room_key = secrets.token_urlsafe(16)
        elif "room_key" in payload and payload["room_key"] is not None:
            candidate_key = str(payload["room_key"]).strip()[:64]
            if candidate_key:
                room_key = candidate_key

        self._settings.update(
            {
                "model": model,
                "robot_id": robot_id,
                "level": level,
                "mp": mp,
                "room": room,
                "room_key": room_key,
                "display_name": display_name,
                "remote_simulator_url": remote_sim_url,
                "remote_ws_url": remote_ws_url,
                "auto_standby": bool(auto_standby),
                "standby_resume_delay_s": standby_resume_delay_s,
            }
        )
        if self._save_settings_cb is not None:
            try:
                self._save_settings_cb(dict(self._settings))
            except Exception:
                pass
        return dict(self._settings)

    def _ensure_token(self, robot_id: str, *, rotate: bool = False) -> str:
        existing = self._token_store.snapshot().get(robot_id)
        if existing and not rotate:
            self._event_loop.call_soon_threadsafe(self._gateway.set_token, robot_id, existing)
            return existing
        token = self._token_store.generate(robot_id)
        self._event_loop.call_soon_threadsafe(self._gateway.set_token, robot_id, token)
        self._emit("virtual_robot_token_provisioned", robot_id=robot_id, rotated=rotate)
        return token

    def _close_lifeline_locked(self) -> None:
        fd = self._headless_lifeline_fd
        self._headless_lifeline_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _reap_headless_locked(self) -> None:
        proc = self._headless_proc
        if proc is None:
            return
        rc = proc.poll()
        if rc is None:
            return
        self._headless_proc = None
        self._headless_browser_pid = None
        self._close_lifeline_locked()
        if rc != 0 and self._headless_last_error is None:
            self._headless_last_error = f"Headless browser exited (code {rc})"
        self._cleanup_profile_dir_locked()

    def _cleanup_profile_dir_locked(self) -> None:
        pdir = self._headless_profile_dir
        self._headless_profile_dir = None
        if pdir is not None:
            shutil.rmtree(pdir, ignore_errors=True)

    def _close_relay_lifeline_locked(self) -> None:
        fd = self._relay_lifeline_fd
        self._relay_lifeline_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _reap_relay_locked(self) -> None:
        proc = self._relay_proc
        if proc is None:
            return
        rc = proc.poll()
        if rc is None:
            return
        self._relay_proc = None
        self._relay_pid = None
        self._relay_metrics_port = None
        self._relay_ready = False
        self._relay_started_at = None
        self._close_relay_lifeline_locked()
        if self._relay_pidfile is not None:
            try:
                self._relay_pidfile.unlink(missing_ok=True)
            except OSError:
                pass
        if rc != 0 and self._relay_last_error is None:
            self._relay_last_error = f"Cloudflare /robot relay exited (code {rc})"

    def _resolve_relay_config(self) -> dict[str, Any]:
        dotenv = _load_repo_ainekio_env(self._repo_root)
        cloudflared_bin = self._cloudflared_bin
        bin_ok = bool(
            cloudflared_bin
            and os.path.isfile(cloudflared_bin)
            and os.access(cloudflared_bin, os.X_OK)
        )
        tunnel_id = _env_value("AINEKIO_CLOUDFLARE_TUNNEL_ID", dotenv).strip()
        credentials_file = _env_value("AINEKIO_CLOUDFLARE_CREDENTIALS_FILE", dotenv).strip()
        hostname = (
            _env_value("AINEKIO_CLOUDFLARE_ROBOT_HOSTNAME", dotenv, DEFAULT_CLOUDFLARE_ROBOT_HOSTNAME).strip()
            or DEFAULT_CLOUDFLARE_ROBOT_HOSTNAME
        )
        environment_hostname = _env_value("AINEKIO_CLOUDFLARE_ENVIRONMENT_HOSTNAME", dotenv).strip()
        public_ws_url = f"wss://{hostname}/robot"

        base: dict[str, Any] = {
            "configured": False,
            "config_error": None,
            "cloudflared_bin": cloudflared_bin if bin_ok else None,
            "cloudflared_available": bin_ok,
            "tunnel_id": tunnel_id,
            "credentials_realpath": None,
            "hostname": hostname,
            "public_ws_url": public_ws_url,
            "environment_hostname": environment_hostname,
        }

        if not tunnel_id and not credentials_file:
            return base
        if not bin_ok:
            base["config_error"] = "cloudflared is required to run the remote /robot relay"
            return base
        if not _TUNNEL_UUID_RE.fullmatch(tunnel_id):
            base["config_error"] = "AINEKIO_CLOUDFLARE_TUNNEL_ID must be a Cloudflare tunnel UUID"
            return base
        if not credentials_file or not credentials_file.startswith("/"):
            base["config_error"] = "AINEKIO_CLOUDFLARE_CREDENTIALS_FILE must be an absolute path"
            return base
        if not _SAFE_CRED_PATH_RE.fullmatch(credentials_file):
            base["config_error"] = "The Cloudflare credentials path contains unsupported characters"
            return base
        if not (os.path.isfile(credentials_file) and os.access(credentials_file, os.R_OK)):
            base["config_error"] = "Cloudflare tunnel credentials file is not readable"
            return base
        try:
            cred_real = Path(credentials_file).resolve()
        except OSError:
            base["config_error"] = "Could not resolve Cloudflare tunnel credentials file"
            return base
        if cred_real == self._repo_root or self._repo_root in cred_real.parents:
            base["config_error"] = "Refusing Cloudflare credentials stored inside the repository"
            return base
        if not _SAFE_HOSTNAME_RE.fullmatch(hostname):
            base["config_error"] = "Invalid AINEKIO_CLOUDFLARE_ROBOT_HOSTNAME"
            return base
        if environment_hostname and not _SAFE_HOSTNAME_RE.fullmatch(environment_hostname):
            base["config_error"] = "Invalid AINEKIO_CLOUDFLARE_ENVIRONMENT_HOSTNAME"
            return base

        base["configured"] = True
        base["credentials_realpath"] = cred_real
        return base

    def _find_external_relay_pid(self, tunnel_id: str, managed_pids: set[int]) -> int | None:
        if not tunnel_id or not sys.platform.startswith("linux"):
            return None
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return None
        try:
            entries = os.listdir(proc_root)
        except OSError:
            return None
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid in managed_pids:
                continue
            try:
                raw = (proc_root / entry / "cmdline").read_bytes()
            except OSError:
                continue
            if not raw:
                continue
            args = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
            if not args:
                continue
            exe_name = os.path.basename(args[0])
            if exe_name == "cloudflared" and "tunnel" in args and "run" in args and tunnel_id in args:
                return pid
        return None

    def _relay_status_locked(self) -> tuple[dict[str, Any], dict[str, Any]]:
        self._reap_relay_locked()
        rcfg = self._resolve_relay_config()
        managed_running = self._relay_proc is not None
        if managed_running and not self._relay_ready:
            if _probe_relay_ready(self._relay_metrics_port, self._relay_pidfile):
                self._relay_ready = True
        managed_pids = {
            p
            for p in (
                self._relay_pid,
                self._relay_proc.pid if self._relay_proc is not None else None,
            )
            if p is not None
        }
        ext_pid = (
            None
            if managed_running
            else self._find_external_relay_pid(rcfg["tunnel_id"], managed_pids)
        )
        running = managed_running or (ext_pid is not None)
        ready = (self._relay_ready if managed_running else False) or (ext_pid is not None)
        pid = (
            (self._relay_pid or self._relay_proc.pid)
            if managed_running and self._relay_proc is not None
            else ext_pid
        )
        relay_info = {
            "configured": bool(rcfg["configured"]),
            "cloudflared_available": bool(rcfg["cloudflared_available"]),
            "running": running,
            "ready": ready,
            "external": ext_pid is not None,
            "pid": pid,
            "started_at": self._relay_started_at if managed_running else None,
            "hostname": rcfg["hostname"],
            "public_ws_url": rcfg["public_ws_url"],
            "error": self._relay_last_error or rcfg["config_error"],
        }
        return rcfg, relay_info

    def _write_and_validate_relay_config(self, rcfg: dict[str, Any]) -> Path:
        runtime_dir = self._relay_runtime_dir
        runtime_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(runtime_dir, 0o700)
        except OSError:
            pass
        runtime_config = runtime_dir / "ainekio-robot.yml"
        origin_service = f"http://127.0.0.1:{self._gateway_port}"
        env_hostname = rcfg["environment_hostname"]
        env_service = f"tcp://127.0.0.1:{self._gateway_port}"

        lines = [
            f"tunnel: {rcfg['tunnel_id']}",
            f"credentials-file: {rcfg['credentials_realpath']}",
            "",
            "ingress:",
            f"  - hostname: {rcfg['hostname']}",
            "    path: ^/robot$",
            f"    service: {origin_service}",
        ]
        if env_hostname:
            lines.extend(
                [
                    f"  - hostname: {env_hostname}",
                    f"    service: {env_service}",
                ]
            )
        lines.append("  - service: http_status:404")
        content = ("\n".join(lines) + "\n").encode("utf-8")

        tmp_config = runtime_dir / f".ainekio-robot.{os.getpid()}.tmp"
        fd = os.open(tmp_config, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, content)
        finally:
            os.close(fd)
        os.replace(tmp_config, runtime_config)

        cf_bin = str(rcfg["cloudflared_bin"])
        hostname = str(rcfg["hostname"])
        try:
            val_res = subprocess.run(
                [cf_bin, "tunnel", "--config", str(runtime_config), "ingress", "validate"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if val_res.returncode != 0:
                detail = (val_res.stderr or val_res.stdout or "ingress validate failed").strip()
                raise GatewayError(f"Cloudflare relay ingress validation failed: {detail}")

            robot_res = subprocess.run(
                [
                    cf_bin,
                    "tunnel",
                    "--config",
                    str(runtime_config),
                    "ingress",
                    "rule",
                    f"https://{hostname}/robot",
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            robot_out = f"{robot_res.stdout}\n{robot_res.stderr}"
            if robot_res.returncode != 0 or origin_service not in robot_out:
                raise GatewayError("The /robot URL did not select the gateway origin rule")

            env_res = subprocess.run(
                [
                    cf_bin,
                    "tunnel",
                    "--config",
                    str(runtime_config),
                    "ingress",
                    "rule",
                    f"https://{hostname}/environment",
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            env_out = f"{env_res.stdout}\n{env_res.stderr}"
            if env_res.returncode != 0 or "http_status:404" not in env_out:
                raise GatewayError("The /environment URL did not select the blocking 404 rule")
        except subprocess.TimeoutExpired as exc:
            raise GatewayError("Timed out validating Cloudflare /robot relay ingress rules") from exc
        except OSError as exc:
            raise GatewayError(f"Failed to run cloudflared ingress validation: {exc}") from exc

        return runtime_config

    def ensure_remote_relay(self) -> bool:
        """Ensure the Cloudflare `/robot` tunnel connector is running and edge-ready.

        Returns True when a new managed connector was started by this call, or False
        when an active managed/external connector was already ready.
        """
        with self._relay_start_lock:
            with self._lock:
                rcfg, relay_info = self._relay_status_locked()
                if relay_info["running"] and relay_info["ready"]:
                    self._relay_last_error = None
                    return False
                if not rcfg["configured"]:
                    msg = (
                        rcfg["config_error"]
                        or "Remote /robot relay is not configured on this host (set AINEKIO_CLOUDFLARE_TUNNEL_ID and AINEKIO_CLOUDFLARE_CREDENTIALS_FILE in .env)"
                    )
                    self._relay_last_error = msg
                    raise GatewayError(msg)
                if self._relay_proc is not None:
                    self.stop_remote_relay_locked()

            try:
                runtime_config = self._write_and_validate_relay_config(rcfg)
            except GatewayError as exc:
                with self._lock:
                    self._relay_last_error = str(exc)
                raise

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                metrics_port = int(sock.getsockname()[1])

            pidfile = self._relay_runtime_dir / "cloudflared.pid"
            logfile = self._relay_runtime_dir / "cloudflared.log"
            try:
                pidfile.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                log_fd = os.open(logfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.close(log_fd)
            except OSError:
                pass

            cmd = [
                str(rcfg["cloudflared_bin"]),
                "tunnel",
                "--config",
                str(runtime_config),
                "--metrics",
                f"127.0.0.1:{metrics_port}",
                "--pidfile",
                str(pidfile),
                "--logfile",
                str(logfile),
                "--no-autoupdate",
                "run",
                str(rcfg["tunnel_id"]),
            ]

            lifeline_r, lifeline_w = os.pipe()
            ready_r, ready_w = os.pipe()
            try:
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-S",
                        "-c",
                        _HEADLESS_WATCHDOG_SCRIPT,
                        str(lifeline_r),
                        str(ready_w),
                        "",
                        *cmd,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    pass_fds=(lifeline_r, ready_w),
                    start_new_session=True,
                )
            except OSError as exc:
                for fd in (lifeline_r, lifeline_w, ready_r, ready_w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                with self._lock:
                    self._relay_last_error = str(exc)
                raise GatewayError(f"Failed to launch cloudflared relay: {exc}") from exc

            os.close(lifeline_r)
            os.close(ready_w)
            status_chunks: list[bytes] = []
            try:
                while True:
                    chunk = os.read(ready_r, 512)
                    if not chunk:
                        break
                    status_chunks.append(chunk)
            finally:
                os.close(ready_r)

            ready_msg = b"".join(status_chunks).decode("utf-8", errors="replace")
            if not ready_msg.startswith("OK:"):
                try:
                    os.close(lifeline_w)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                err_detail = (
                    ready_msg[4:]
                    if ready_msg.startswith("ERR:")
                    else (ready_msg or "relay watchdog failed to launch cloudflared")
                )
                with self._lock:
                    self._relay_last_error = err_detail
                raise GatewayError(f"Failed to start Cloudflare /robot relay: {err_detail}")

            relay_pid = int(ready_msg.split(":", 1)[1])
            with self._lock:
                self._relay_proc = proc
                self._relay_lifeline_fd = lifeline_w
                self._relay_pid = relay_pid
                self._relay_metrics_port = metrics_port
                self._relay_pidfile = pidfile
                self._relay_logfile = logfile
                self._relay_started_at = time.time()
                self._relay_ready = False
                self._relay_last_error = None

            deadline = time.monotonic() + self._relay_ready_timeout
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    with self._lock:
                        self._reap_relay_locked()
                        err = self._relay_last_error or "cloudflared exited before registering tunnel"
                    raise GatewayError(err)
                if _probe_relay_ready(metrics_port, pidfile):
                    with self._lock:
                        self._relay_ready = True
                        self._relay_last_error = None
                    self._emit(
                        "remote_relay_started",
                        pid=relay_pid,
                        hostname=rcfg["hostname"],
                    )
                    return True
                time.sleep(0.1)

            with self._lock:
                self.stop_remote_relay_locked()
                self._relay_last_error = (
                    "Timed out waiting for Cloudflare /robot relay to establish an edge connection"
                )
                err = self._relay_last_error
            raise GatewayError(err)

    def start_remote_relay(
        self,
        payload: dict[str, Any] | None = None,
        *,
        request_host: str | None = None,
        client_host: str | None = None,
    ) -> dict[str, Any]:
        if payload:
            with self._lock:
                self._validate_and_apply_options(payload)
        started = self.ensure_remote_relay()
        with self._lock:
            res = self.status(request_host=request_host, client_host=client_host, include_secrets=True)
            if started and "launch" in res:
                res["launch"]["started_relay"] = True
            return res

    def stop_remote_relay_locked(self) -> bool:
        proc = self._relay_proc
        relay_pid = self._relay_pid
        pidfile = self._relay_pidfile
        self._relay_proc = None
        self._relay_pid = None
        self._relay_metrics_port = None
        self._relay_ready = False
        self._relay_started_at = None
        self._close_relay_lifeline_locked()
        stopped = False
        if proc is not None and proc.poll() is None:
            stopped = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=4.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            self._emit("remote_relay_stopped", pid=relay_pid or proc.pid)
        if pidfile is not None:
            try:
                pidfile.unlink(missing_ok=True)
            except OSError:
                pass
        return stopped

    def stop_remote_relay(
        self, *, request_host: str | None = None, client_host: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            self.stop_remote_relay_locked()
            self._relay_last_error = None
            return self.status(request_host=request_host, client_host=client_host, include_secrets=False)

    def _host_from_request(self, request_host: str | None) -> str:
        if not request_host:
            return "127.0.0.1"
        raw = request_host.strip()
        if raw.startswith("[") and "]" in raw:
            return raw[: raw.index("]") + 1]
        return raw.split(":")[0] or "127.0.0.1"

    def _effective_local_host(self, request_host: str | None, client_host: str | None) -> str:
        """Prefer 127.0.0.1 when the browser is on the Brain host itself so
        Firefox/Chrome grant a Secure Context (`navigator.mediaDevices`) for Tap to Talk.
        """
        host_only = self._host_from_request(request_host)
        if client_host:
            clean_client = client_host.strip()
            if clean_client in ("127.0.0.1", "::1", "::ffff:127.0.0.1") or clean_client == host_only:
                return "127.0.0.1"
        return host_only

    def status(
        self,
        *,
        request_host: str | None = None,
        client_host: str | None = None,
        include_secrets: bool = False,
        robots: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._reap_headless_locked()
            rcfg, relay_info = self._relay_status_locked()
            cfg = dict(self._settings)
            sim_port: int | None = None
            if self._http_server is not None:
                sim_port = int(self._http_server.server_address[1])
            elif include_secrets and self.dist_available():
                try:
                    sim_port = self.ensure_local_server()
                except GatewayError:
                    sim_port = None

            host_only = self._effective_local_host(request_host, client_host)
            local_ws = f"ws://{host_only}:{self._gateway_port}/robot"
            local_sim_base = f"http://{host_only}:{sim_port}" if sim_port is not None else None
            remote_sim_base = cfg["remote_simulator_url"].rstrip("/")
            remote_ws = (
                local_ws
                if host_only in ("127.0.0.1", "localhost", "[::1]")
                and not rcfg["configured"]
                and not relay_info["running"]
                and cfg["remote_ws_url"] == rcfg["public_ws_url"]
                else cfg["remote_ws_url"]
            )

            if robots is not None:
                gw_robots = robots
            else:
                status_fn = getattr(self._gateway, "status", None)
                gw_robots = status_fn().get("robots", {}) if callable(status_fn) else {}
            active_id = cfg["robot_id"]
            conn_info = gw_robots.get(active_id)
            room = cfg["room"]
            room_key = str(cfg.get("room_key") or "")
            public_cfg = {k: v for k, v in cfg.items() if k != "room_key"}
            headless_running = self._headless_proc is not None
            hc = dict(self._headless_config) if (headless_running and self._headless_config) else None
            active_room = (hc.get("room") if hc else None) or (room if len(room) >= 3 else None)
            viewer_level = (hc.get("level") if hc else None) or cfg["level"]
            room_invite_url = (
                f"{remote_sim_base}/?room={active_room}" if active_room else None
            )
            local_room_invite_url = (
                f"{local_sim_base}/?room={active_room}" if local_sim_base and active_room else None
            )
            viewer_params = {
                "level": viewer_level,
                "mp": "join",
                "room": active_room,
                **({"roomKey": room_key} if include_secrets and room_key else {}),
            }
            local_viewer_url = (
                build_launch_url(local_sim_base, viewer_params)
                if local_sim_base and active_room
                else None
            )
            remote_viewer_url = (
                build_launch_url(remote_sim_base, viewer_params)
                if active_room
                else None
            )
            viewer_mode = bool(headless_running and hc and hc.get("room"))

            out: dict[str, Any] = {
                "settings": public_cfg,
                "models": list(VALID_SIM_MODELS),
                "levels": list(VALID_SIM_LEVELS),
                "local_server": {
                    "available": self.dist_available(),
                    "running": self._http_server is not None,
                    "port": sim_port,
                    "url": f"{local_sim_base}/" if local_sim_base else None,
                    "error": self._http_error,
                },
                "relay": relay_info,
                "headless": {
                    "supported": self._chrome_bin is not None and self.dist_available(),
                    "chrome_available": self._chrome_bin is not None,
                    "running": headless_running,
                    "pid": (
                        (self._headless_browser_pid or self._headless_proc.pid)
                        if self._headless_proc is not None
                        else None
                    ),
                    "started_at": self._headless_started_at if headless_running else None,
                    "config": hc,
                    "error": self._headless_last_error,
                },
                "standby": self._standby_status_locked(gw_robots),
                "robot": {
                    "robot_id": active_id,
                    "paired": active_id in self._token_store.snapshot(),
                    "connected": bool(conn_info and conn_info.get("connected")),
                    "epoch": conn_info.get("epoch") if isinstance(conn_info, dict) else None,
                    "model": conn_info.get("model") if isinstance(conn_info, dict) else None,
                },
                "links": {
                    "local_ws_url": local_ws,
                    "remote_ws_url": cfg["remote_ws_url"],
                    "room_invite_url": room_invite_url,
                    "local_room_invite_url": local_room_invite_url,
                },
            }

            if include_secrets:
                token = self._ensure_token(active_id, rotate=False)
                common_bundle = {
                    "robotId": active_id,
                    "token": token,
                    "model": cfg["model"],
                    "level": cfg["level"],
                    "mp": cfg["mp"],
                    **({"room": room} if room and cfg["mp"] != "solo" else {}),
                    **({"roomKey": room_key} if room and cfg["mp"] != "solo" and room_key else {}),
                    **({"name": cfg["display_name"]} if cfg["display_name"] else {}),
                }
                local_bundle = {"bc": local_ws, **common_bundle}
                remote_bundle = {"bc": cfg["remote_ws_url"], **common_bundle}
                same_machine_remote_bundle = {"bc": remote_ws, **common_bundle}
                out["launch"] = {
                    "robot_id": active_id,
                    "room_key": room_key,
                    "viewer_mode": viewer_mode,
                    "local_viewer_url": local_viewer_url,
                    "remote_viewer_url": remote_viewer_url,
                    "local_simulator_url": (
                        build_launch_url(local_sim_base, local_bundle) if local_sim_base else None
                    ),
                    "remote_simulator_url": build_launch_url(remote_sim_base, same_machine_remote_bundle),
                    "remote_wan_simulator_url": build_launch_url(remote_sim_base, remote_bundle),
                    "pairing_code": encode_pairing_code(remote_bundle),
                    "local_pairing_code": encode_pairing_code(local_bundle),
                }
            return out

    def start_local_server(
        self, *, request_host: str | None = None, client_host: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            self.ensure_local_server()
            return self.status(request_host=request_host, client_host=client_host, include_secrets=True)

    def prepare(
        self,
        payload: dict[str, Any],
        *,
        request_host: str | None = None,
        client_host: str | None = None,
        rotate: bool = False,
        for_tab: bool = False,
        ensure_relay: bool = False,
    ) -> dict[str, Any]:
        should_ensure_relay = False
        with self._lock:
            self._reap_headless_locked()
            rcfg, relay_info = self._relay_status_locked()
            cfg = self._validate_and_apply_options(payload)
            stopped_solo_headless = False
            if (
                for_tab
                and self._headless_proc is not None
                and self._headless_config is not None
                and (not self._headless_config.get("room") or cfg["mp"] == "solo")
                and self._headless_config.get("robot_id") == cfg["robot_id"]
            ):
                # A Solo background runner has no multiplayer room to view and
                # would otherwise compete with the newly opened interactive tab
                # for the same `/robot` session.
                self.stop_headless_locked()
                stopped_solo_headless = True
            headless_running = self._headless_proc is not None
            hc = dict(self._headless_config) if (headless_running and self._headless_config) else None
            viewer_mode = bool(headless_running and hc and hc.get("room"))
            if rotate:
                self._ensure_token(cfg["robot_id"], rotate=True)

            want_relay = ensure_relay or bool(payload.get("ensure_relay"))
            if want_relay and not (for_tab and viewer_mode):
                ws_host = (urlsplit(cfg["remote_ws_url"]).hostname or "").lower()
                if ws_host == str(rcfg["hostname"]).lower():
                    host_only = self._effective_local_host(request_host, client_host)
                    same_machine_unconfigured_fallback = (
                        for_tab
                        and host_only in ("127.0.0.1", "localhost", "[::1]")
                        and not rcfg["configured"]
                        and not relay_info["running"]
                        and rcfg["config_error"] is None
                    )
                    if not same_machine_unconfigured_fallback:
                        should_ensure_relay = True

        started_relay = False
        if should_ensure_relay:
            started_relay = self.ensure_remote_relay()

        with self._lock:
            res = self.status(request_host=request_host, client_host=client_host, include_secrets=True)
            if stopped_solo_headless and "launch" in res:
                res["launch"]["stopped_solo_headless"] = True
            if started_relay and "launch" in res:
                res["launch"]["started_relay"] = True
            return res

    def start_headless(
        self, payload: dict[str, Any], *, request_host: str | None = None, client_host: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            if payload.get("reuse_running") is True:
                robots = self._gateway.status().get("robots", {})
                current = self.status(request_host=request_host, client_host=client_host, robots=robots)
                robot = robots.get(current["robot"]["robot_id"], {})
                if current["headless"]["running"] or (robot.get("connected") and robot.get("virtual")):
                    return current
                if robot.get("connected"):
                    raise GatewayError("The configured simulator ID belongs to a connected physical robot")
            cfg = self._validate_and_apply_options(payload)
            if not self._chrome_bin:
                raise GatewayError("No Chrome or Chromium binary found on this host for background simulation")
            cloud_robot_ws = self._cloud_robot_ws_url
            cloud_sim_base = self._cloud_simulator_url
            sim_port = (
                self.ensure_local_server()
                if (self.dist_available() or not (cloud_robot_ws and cloud_sim_base))
                else None
            )
            self.stop_headless_locked()

            token = self._ensure_token(cfg["robot_id"], rotate=False)
            room = cfg["room"]
            room_key = str(cfg.get("room_key") or "")
            bundle = {
                "bc": cloud_robot_ws if (cloud_robot_ws and cloud_sim_base) else f"ws://127.0.0.1:{self._gateway_port}/robot",
                "robotId": cfg["robot_id"],
                "token": token,
                "model": cfg["model"],
                "level": cfg["level"],
                "mp": cfg["mp"],
                **({"room": room} if room and cfg["mp"] != "solo" else {}),
                **({"roomKey": room_key} if room and cfg["mp"] != "solo" and room_key else {}),
                **({"name": cfg["display_name"]} if cfg["display_name"] else {}),
            }
            launch_url = build_launch_url(
                f"http://127.0.0.1:{sim_port}" if sim_port is not None else cloud_sim_base,
                bundle,
            )
            profile_dir = Path(tempfile.mkdtemp(prefix="ainekio-headless-sim-"))
            gpu_flags = (
                ["--use-gl=angle", "--use-angle=vulkan", "--enable-features=Vulkan"]
                if Path("/dev/nvidiactl").exists()
                else ["--enable-unsafe-swiftshader"]
            )
            cmd = [
                self._chrome_bin,
                "--headless=new",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu-sandbox",
                "--enable-webgl",
                *gpu_flags,
                "--ignore-gpu-blocklist",
                "--mute-audio",
                "--use-fake-ui-for-media-stream",
                "--autoplay-policy=no-user-gesture-required",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--window-size=960,720",
                f"--user-data-dir={profile_dir}",
                launch_url,
            ]
            lifeline_r, lifeline_w = os.pipe()
            ready_r, ready_w = os.pipe()
            try:
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-S",
                        "-c",
                        _HEADLESS_WATCHDOG_SCRIPT,
                        str(lifeline_r),
                        str(ready_w),
                        str(profile_dir),
                        *cmd,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    pass_fds=(lifeline_r, ready_w),
                    start_new_session=True,
                )
            except OSError as exc:
                for fd in (lifeline_r, lifeline_w, ready_r, ready_w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                shutil.rmtree(profile_dir, ignore_errors=True)
                self._headless_last_error = str(exc)
                raise GatewayError(f"Failed to start headless browser: {exc}") from exc

            os.close(lifeline_r)
            os.close(ready_w)
            status_chunks: list[bytes] = []
            try:
                while True:
                    chunk = os.read(ready_r, 512)
                    if not chunk:
                        break
                    status_chunks.append(chunk)
            finally:
                os.close(ready_r)

            ready_msg = b"".join(status_chunks).decode("utf-8", errors="replace")
            if not ready_msg.startswith("OK:"):
                try:
                    os.close(lifeline_w)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                shutil.rmtree(profile_dir, ignore_errors=True)
                err_detail = (
                    ready_msg[4:]
                    if ready_msg.startswith("ERR:")
                    else (ready_msg or "headless watchdog failed to launch browser")
                )
                self._headless_last_error = err_detail
                raise GatewayError(f"Failed to start headless browser: {err_detail}")

            browser_pid = int(ready_msg.split(":", 1)[1])
            self._headless_proc = proc
            self._headless_lifeline_fd = lifeline_w
            self._headless_browser_pid = browser_pid
            self._headless_profile_dir = profile_dir
            self._headless_started_at = time.time()
            self._headless_last_error = None
            self._manual_standby_paused = False
            self._last_standby_crash_at = None
            self._headless_config = {
                "robot_id": cfg["robot_id"],
                "model": cfg["model"],
                "level": cfg["level"],
                "mp": cfg["mp"],
                "room": room if cfg["mp"] != "solo" else "",
            }
            self._emit(
                "headless_simulation_started",
                pid=browser_pid,
                robot_id=cfg["robot_id"],
                model=cfg["model"],
                level=cfg["level"],
                mp=cfg["mp"],
                room=room if cfg["mp"] != "solo" else "",
            )
            return self.status(request_host=request_host, client_host=client_host, include_secrets=True)

    def stop_headless_locked(self) -> None:
        proc = self._headless_proc
        browser_pid = self._headless_browser_pid
        self._headless_proc = None
        self._headless_browser_pid = None
        self._close_lifeline_locked()
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=4.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            self._emit("headless_simulation_stopped", pid=browser_pid or proc.pid)
        self._headless_started_at = None
        self._headless_config = None
        self._cleanup_profile_dir_locked()

    def stop_headless(
        self, *, request_host: str | None = None, manual_pause: bool = True
    ) -> dict[str, Any]:
        with self._lock:
            if manual_pause:
                self._manual_standby_paused = True
                if self._settings.get("auto_standby"):
                    self._settings["auto_standby"] = False
                    if self._save_settings_cb is not None:
                        try:
                            self._save_settings_cb(dict(self._settings))
                        except Exception:
                            pass
            self.stop_headless_locked()
            self._headless_last_error = None
            return self.status(request_host=request_host, include_secrets=False)

    @staticmethod
    def is_virtual_robot_entry(robot_id: str, robot: Any) -> bool:
        if isinstance(robot, dict) and robot.get("virtual") is True:
            return True
        return robot_id.endswith("-sim")

    def _connected_physical_robots_from_map(self, gw_robots: dict[str, Any]) -> list[str]:
        physical: list[str] = []
        for rid, info in gw_robots.items():
            if not isinstance(rid, str) or not isinstance(info, dict):
                continue
            if not info.get("connected"):
                continue
            if info.get("connection_state") == "stale":
                continue
            if self.is_virtual_robot_entry(rid, info):
                continue
            physical.append(rid)
        return sorted(physical)

    def _connected_virtual_robots_from_map(self, gw_robots: dict[str, Any]) -> list[str]:
        virtual_ids: list[str] = []
        for rid, info in gw_robots.items():
            if not isinstance(rid, str) or not isinstance(info, dict):
                continue
            if not info.get("connected"):
                continue
            if self.is_virtual_robot_entry(rid, info):
                virtual_ids.append(rid)
        return sorted(virtual_ids)

    def _standby_status_locked(self, gw_robots: dict[str, Any]) -> dict[str, Any]:
        physical = self._connected_physical_robots_from_map(gw_robots)
        resume_delay = float(self._settings.get("standby_resume_delay_s", 10.0))
        resume_in_s: float | None = None
        if (
            not physical
            and self._settings.get("auto_standby", False)
            and not self._manual_standby_paused
            and self._headless_proc is None
            and self._last_physical_seen_at is not None
        ):
            elapsed = time.monotonic() - self._last_physical_seen_at
            if elapsed < resume_delay:
                resume_in_s = round(max(0.0, resume_delay - elapsed), 1)
        return {
            "auto_standby": bool(self._settings.get("auto_standby", False)),
            "resume_delay_s": resume_delay,
            "supervisor_running": self._standby_running,
            "parked_for_physical": bool(physical),
            "physical_robot_ids": physical,
            "manual_paused": self._manual_standby_paused,
            "resume_in_s": resume_in_s,
        }

    def set_standby(
        self, payload: dict[str, Any], *, request_host: str | None = None, client_host: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            cfg = self._validate_and_apply_options(payload)
            if payload.get("auto_standby") is False and self._headless_proc is not None:
                self.stop_headless_locked()
            if payload.get("resume_now") is True and cfg.get("auto_standby"):
                self._manual_standby_paused = False
                self._last_physical_seen_at = None
            self._standby_wake.set()
            return self.status(request_host=request_host, client_host=client_host, include_secrets=False)

    def _on_gateway_event_for_standby(self, event: dict[str, Any]) -> None:
        if event.get("t") == "connection":
            self._standby_wake.set()

    def start_standby_supervisor(self, *, poll_interval_s: float = 1.0) -> None:
        with self._lock:
            if self._standby_running:
                return
            if bool(self._settings.get("auto_standby", False)) and not self._cloud_simulator_url and self.dist_available():
                try:
                    self.ensure_local_server()
                except GatewayError:
                    pass
            self._standby_running = True
            self._standby_wake.set()
            subscribe_fn = getattr(self._gateway, "subscribe_events", None)
            if callable(subscribe_fn) and not self._standby_subscribed:
                subscribe_fn(self._on_gateway_event_for_standby)
                self._standby_subscribed = True
            interval = max(0.02, float(poll_interval_s))
            t = threading.Thread(
                target=self._standby_loop,
                args=(interval,),
                name="ainekio-standby-simulator",
                daemon=True,
            )
            self._standby_thread = t
            t.start()

    def stop_standby_supervisor(self) -> None:
        thread: threading.Thread | None = None
        with self._lock:
            if not self._standby_running and self._standby_thread is None:
                return
            self._standby_running = False
            self._standby_wake.set()
            thread = self._standby_thread
            self._standby_thread = None
            unsubscribe_fn = getattr(self._gateway, "unsubscribe_events", None)
            if callable(unsubscribe_fn) and self._standby_subscribed:
                try:
                    unsubscribe_fn(self._on_gateway_event_for_standby)
                except Exception:
                    pass
                self._standby_subscribed = False
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _standby_loop(self, poll_interval_s: float) -> None:
        while True:
            self._standby_wake.wait(timeout=poll_interval_s)
            self._standby_wake.clear()
            with self._lock:
                if not self._standby_running:
                    return
            try:
                self._standby_tick()
            except Exception as exc:
                self._emit("standby_supervisor_error", error=str(exc))

    def _standby_tick(self) -> None:
        status_fn = getattr(self._gateway, "status", None)
        gw_robots = status_fn().get("robots", {}) if callable(status_fn) else {}
        if not isinstance(gw_robots, dict):
            gw_robots = {}

        disconnect_coro_needed = False
        should_start_standby = False

        with self._lock:
            was_running = self._headless_proc is not None
            self._reap_headless_locked()
            now_running = self._headless_proc is not None
            if was_running and not now_running:
                self._last_standby_crash_at = time.monotonic()

            physical = self._connected_physical_robots_from_map(gw_robots)
            virtual_connected = self._connected_virtual_robots_from_map(gw_robots)

            if physical:
                self._last_physical_seen_at = time.monotonic()
                if self._headless_proc is not None:
                    self.stop_headless_locked()
                    self._emit(
                        "standby_parked_for_physical_robot",
                        physical_robots=physical,
                    )
                if virtual_connected:
                    disconnect_coro_needed = True
            else:
                auto_on = bool(self._settings.get("auto_standby", False))
                supported = self._chrome_bin is not None and self.dist_available()
                if (
                    auto_on
                    and supported
                    and not self._manual_standby_paused
                    and self._headless_proc is None
                    and not virtual_connected
                ):
                    now_mono = time.monotonic()
                    resume_delay = float(self._settings.get("standby_resume_delay_s", 10.0))
                    physical_ready = (
                        self._last_physical_seen_at is None
                        or (now_mono - self._last_physical_seen_at) >= resume_delay
                    )
                    crash_ready = (
                        self._last_standby_crash_at is None
                        or (now_mono - self._last_standby_crash_at) >= 5.0
                    )
                    if physical_ready and crash_ready:
                        should_start_standby = True

        if disconnect_coro_needed:
            disconnect_fn = getattr(self._gateway, "disconnect_virtual_robots", None)
            if callable(disconnect_fn):
                try:
                    fut = asyncio.run_coroutine_threadsafe(
                        disconnect_fn("physical robot connected"),
                        self._event_loop,
                    )
                    fut.result(timeout=3.0)
                except Exception:
                    pass

        if should_start_standby:
            try:
                self.start_headless({"reuse_running": True})
                self._emit("standby_simulation_auto_started", settings=dict(self._settings))
            except Exception as exc:
                with self._lock:
                    self._last_standby_crash_at = time.monotonic()
                    self._headless_last_error = str(exc)
                self._emit("standby_simulation_start_failed", error=str(exc))

    def revoke_virtual_token(self, robot_id: str | None = None, *, request_host: str | None = None) -> dict[str, Any]:
        with self._lock:
            target = (robot_id or self._settings["robot_id"]).strip()
            if self._headless_proc is not None and self._headless_config and self._headless_config.get("robot_id") == target:
                self.stop_headless_locked()
            self._token_store.revoke(target)
            fut = asyncio.run_coroutine_threadsafe(self._gateway.revoke_token(target), self._event_loop)
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass
            self._emit("virtual_robot_token_revoked", robot_id=target)
            return self.status(request_host=request_host, include_secrets=False)

    def close(self) -> None:
        self.stop_standby_supervisor()
        with self._lock:
            self.stop_headless_locked()
            self.stop_remote_relay_locked()
            srv = self._http_server
            self._http_server = None
            if srv is not None:
                try:
                    srv.shutdown()
                    srv.server_close()
                except Exception:
                    pass
            t = self._http_thread
            self._http_thread = None
            if t is not None and t.is_alive():
                t.join(timeout=2.0)
