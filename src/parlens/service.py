"""The Parlens service: the live viewer and the shared rooms in one background process.

Claude Desktop starts the MCP bridges (`parlens serve`) and restarts them only when it
restarts itself. Rooms and the viewer live here instead, in a process the user starts with
Parlens-Servis.bat (`parlens service start`), so they work and update independently of it:

- `run`     the service itself, in the foreground (the .bat starts it hidden with pythonw)
- `start`   start `run` hidden in the background and wait until it answers
- `stop`    ask the running service to exit (POST /api/shutdown, token protected)
- `restart` stop, then start (e.g. after an update)
- `status`  say what answers on the viewer port

Bridges and the service share one config (PARLENS_CONFIG) and therefore one log_dir: the
chat log and live state of agy calls made from Claude Desktop show up in the service's viewer.
While the service is down, a bridge keeps a fallback viewer (live stream only, no rooms) and
gives the port to the service when it starts (POST /api/yield). Room tools of a bridge reach
the service over HTTP (ServiceClient) and say so clearly when it isn't running.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import IS_WINDOWS, BridgeConfig, load_config
from .runner import BridgeError

log = logging.getLogger("parlens.service")

TOKEN_FILE = "service.token"
SERVICE_LOG = "service.log"
SERVICE_DOWN = (
    "The Parlens room service is not running. Start it with Parlens-Servis.bat "
    "(or `parlens service start`); rooms run only there."
)


# --- Token ------------------------------------------------------------------------------

def token_path(log_dir: Path) -> Path:
    return Path(log_dir) / TOKEN_FILE


def read_token(log_dir: Path) -> str | None:
    try:
        tok = token_path(log_dir).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return tok or None


def load_or_create_token(log_dir: Path) -> str:
    """The shared secret for write requests, created once next to the logs.

    Every Parlens process with the same config reads the same file. Creation is exclusive,
    so two processes starting at once still end up with one token.
    """
    existing = read_token(log_dir)
    if existing:
        return existing
    path = token_path(log_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as f:
            f.write(secrets.token_urlsafe(32))
    except FileExistsError:
        pass
    tok = read_token(log_dir)
    if not tok:
        raise BridgeError(f"Could not create the service token at {path}")
    return tok


# --- Talking to a running viewer / service ------------------------------------------------

class ServiceClient:
    """Plain HTTP to the viewer port on 127.0.0.1, without any system proxy."""

    def __init__(self, cfg: BridgeConfig, timeout: float = 5.0) -> None:
        host = cfg.viewer_host if cfg.viewer_host not in ("0.0.0.0", "::", "") else "127.0.0.1"
        self.base = f"http://{host}:{cfg.viewer_port}"
        self.log_dir = cfg.log_dir
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, method: str, path: str, body: Any = None, timeout: float | None = None) -> tuple[int, Any]:
        headers = {"Accept": "application/json"}
        data = None
        if method != "GET":
            headers["Content-Type"] = "application/json"
            headers["X-Parlens-Token"] = read_token(self.log_dir) or ""
            data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            with e:
                raw, status = e.read(), e.code
        try:
            return status, json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            return status, None

    def health(self, timeout: float = 2.0) -> dict[str, Any] | None:
        """What answers on the viewer port: the service, a bridge's fallback viewer, or nothing."""
        try:
            status, data = self._request("GET", "/api/health", timeout=timeout)
        except (OSError, urllib.error.URLError):
            return None
        return data if status == 200 and isinstance(data, dict) else None

    def service_running(self) -> bool:
        h = self.health()
        return bool(h and h.get("service"))

    def call(self, method: str, path: str, body: Any = None) -> Any:
        """A room request to the service. Raises BridgeError (SERVICE_DOWN) if it isn't there."""
        if not self.service_running():
            raise BridgeError(SERVICE_DOWN)
        try:
            status, data = self._request(method, path, body)
        except (OSError, urllib.error.URLError) as e:
            raise BridgeError(f"{SERVICE_DOWN} ({e})") from None
        if status >= 400:
            msg = data.get("error") if isinstance(data, dict) else None
            raise BridgeError(msg or f"Parlens service answered HTTP {status}")
        return data


# --- The service process ------------------------------------------------------------------

def _setup_logging(log_dir: Path, console: bool) -> None:
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(
        Path(log_dir) / SERVICE_LOG, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if console and sys.stderr is not None:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)


def _bind(cfg: BridgeConfig, host: str, port: int, factory: Any, attempts: int = 40) -> Any:
    """Bind the viewer port, asking a bridge's fallback viewer to hand it over if needed.

    Returns the server, or None if another Parlens service already runs there.
    """
    client = ServiceClient(cfg)
    refused = False
    for _ in range(attempts):
        try:
            return factory()
        except OSError:
            pass
        h = client.health(timeout=1.0)
        if h and h.get("service"):
            return None
        if h is not None:
            try:
                status, _ = client._request("POST", "/api/yield", {}, timeout=2.0)
                if status == 200:
                    log.info("asked the bridge viewer (pid %s) to hand over port %s", h.get("pid"), port)
                else:
                    refused = True
            except (OSError, urllib.error.URLError):
                pass
        time.sleep(0.25)
    if refused:
        raise BridgeError(
            f"A Parlens bridge from an older version holds port {port} and can't hand it over; "
            "restart Claude Desktop once, then start the service again."
        )
    raise BridgeError(f"Port {port} stays in use by something that is not Parlens; set viewer_port in config.json.")


def run_service(
    open_browser: bool = False,
    host: str | None = None,
    port: int | None = None,
    console: bool = True,
    cfg: BridgeConfig | None = None,
) -> int:
    """Run the Parlens service (viewer + rooms) in this process until stopped."""
    from .room import RoomManager
    from .runner import AgyRunner
    from .viewer import ViewerStore, _BridgeHTTPServer, _ViewerHandler

    cfg = cfg or load_config()
    _setup_logging(cfg.log_dir, console)
    eff_host = host or cfg.viewer_host
    eff_port = port or cfg.viewer_port
    url = f"http://{eff_host}:{eff_port}"
    token = load_or_create_token(cfg.log_dir)
    store = ViewerStore(cfg.log_dir)
    runner = AgyRunner(cfg, on_event=store.append_event)
    room_mgr = RoomManager(cfg, runner)

    def factory() -> Any:
        return _BridgeHTTPServer(
            (eff_host, eff_port), _ViewerHandler, store=store, runner=runner,
            room_mgr=room_mgr, token=token, is_service=True,
        )

    try:
        server = _bind(cfg, eff_host, eff_port, factory)
    except BridgeError as e:
        log.error("%s", e)
        room_mgr.cleanup_all()
        runner.cleanup_all()
        return 2
    if server is None:
        log.info("the Parlens service already runs at %s", url)
        room_mgr.cleanup_all()
        runner.cleanup_all()
        return 0

    stopping = threading.Event()

    def _shutdown() -> None:
        if stopping.is_set():
            return
        stopping.set()
        log.info("stopping the Parlens service")
        threading.Thread(target=server.shutdown, name="parlens-service-stop", daemon=True).start()

    server.on_shutdown = _shutdown
    for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, lambda *_a: _shutdown())
            except (OSError, ValueError):
                pass

    log.info("Parlens service %s running at %s (pid %s, logs in %s)", _version(), url, os.getpid(), cfg.log_dir)
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        room_mgr.cleanup_all()
        runner.cleanup_all()
        server.server_close()
        log.info("Parlens service stopped")
    return 0


def _version() -> str:
    from . import __version__
    return __version__


# --- Control commands (used by Parlens-Servis.bat) ----------------------------------------

def _pythonw() -> str:
    """pythonw.exe next to this interpreter on Windows (no console window), else python."""
    exe = Path(sys.executable)
    if IS_WINDOWS:
        cand = exe.with_name("pythonw.exe")
        if cand.is_file():
            return str(cand)
    return str(exe)


def start_service(cfg: BridgeConfig, open_browser: bool = False, wait_s: float = 20.0) -> int:
    """Start `parlens service run` hidden in the background and wait until it answers."""
    client = ServiceClient(cfg)
    url = client.base
    if client.service_running():
        print(f"Parlens service is already running: {url}")
        if open_browser:
            import webbrowser
            webbrowser.open(url)
        return 0
    env = dict(os.environ)
    if cfg.config_file:
        env["PARLENS_CONFIG"] = str(cfg.config_file)
    env.pop("PARLENS_IN_ROOM_TURN", None)
    kwargs: dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x8)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(
        [_pythonw(), "-m", "parlens", "service", "run", "--quiet"],
        env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, **kwargs,
    )
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        h = client.health(timeout=1.0)
        if h and h.get("service"):
            print(f"Parlens service started: {url} (pid {h.get('pid')})")
            if open_browser:
                import webbrowser
                webbrowser.open(url)
            return 0
        time.sleep(0.5)
    print(f"Parlens service did not answer within {wait_s:.0f}s; see {Path(cfg.log_dir) / SERVICE_LOG}")
    return 1


def stop_service(cfg: BridgeConfig, wait_s: float = 15.0) -> int:
    client = ServiceClient(cfg)
    h = client.health()
    if not (h and h.get("service")):
        print("Parlens service is not running.")
        return 0
    try:
        status, data = client._request("POST", "/api/shutdown", {})
    except (OSError, urllib.error.URLError) as e:
        print(f"Could not reach the Parlens service: {e}")
        return 1
    if status != 200:
        err = data.get("error") if isinstance(data, dict) else status
        print(f"The Parlens service refused to stop: {err}")
        return 1
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if not client.service_running():
            print("Parlens service stopped.")
            return 0
        time.sleep(0.3)
    print("The Parlens service did not stop in time.")
    return 1


def service_status(cfg: BridgeConfig) -> int:
    client = ServiceClient(cfg)
    h = client.health()
    if h and h.get("service"):
        print(f"Parlens service: running at {client.base} (pid {h.get('pid')}, version {h.get('version')})")
        return 0
    if h:
        print(f"Parlens service: not running. A bridge's fallback viewer (live stream only) answers at {client.base}.")
    else:
        print(f"Parlens service: not running. Nothing answers at {client.base}.")
    return 3


def service_command(action: str, open_browser: bool = False, quiet: bool = False) -> int:
    if action == "run":
        return run_service(open_browser=open_browser, console=not quiet)
    cfg = load_config()
    if action == "start":
        return start_service(cfg, open_browser=open_browser)
    if action == "stop":
        return stop_service(cfg)
    if action == "restart":
        rc = stop_service(cfg)
        return rc or start_service(cfg, open_browser=open_browser)
    if action == "status":
        return service_status(cfg)
    raise SystemExit(f"Unknown service action: {action}")
