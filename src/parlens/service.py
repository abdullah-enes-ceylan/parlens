"""The Parlens service: the live viewer and the shared rooms in one background process.

Claude Desktop starts the MCP bridges (`parlens serve`) and restarts them only when it
restarts itself. Rooms and the viewer live here instead, in a process the user starts with
Parlens-Service.bat (`parlens service start`), so they work and update independently of it:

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
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path
from typing import Any

from .backends import BridgeError
from .config import IS_WINDOWS, OPEN_VIEWER_TEXT, BridgeConfig, ConfigError, env as setting, is_port, load_config, only_this_computer, read_config_file, save_viewer_port
from .filelock import file_lock
from .live import _read_with_retry, _replace_with_retry
from .notify import done_notice
from .processes import NESTED_ENV

log = logging.getLogger("parlens.service")

TOKEN_FILE = "service.token"
SERVICE_LOG = "service.log"
# Why the service could not take its port. The service logs the one-line reason; `start`
# finds it in the log and prints the matching explanation (FAILURE_HELP).
OLD_BRIDGE = "Port {port} is held by a Parlens MCP server from an older version, which cannot hand it over."
PORT_TAKEN = "Port {port} is in use by another program."
FOREIGN_S = 10.0  # so long a Parlens that is just ending, with its agents, may keep silent
KEEP_PORT_ENV = "PARLENS_KEEP_PORT"  # after a restart: who holds the port is the service from before
FAILURE_HELP = {
    "is held by a Parlens MCP server from an older version": (
        "The app that runs your Parlens MCP server (for example Claude Desktop) still runs\n"
        "an older Parlens that cannot hand the port over to the service. Quit that app\n"
        "completely (on Windows also from the system tray), open it again, then start the\n"
        "service again. This is needed only once, after updating Parlens."
    ),
    "is in use by another program": (
        "Close the program that uses this port, or set another \"viewer_port\" in\n"
        "config.json (then restart the app that runs your Parlens MCP server as well)."
    ),
}
SERVICE_DOWN = (
    "The Parlens service is not running, and rooms run only there. "
    "Start it with `parlens service start --open` or the Parlens shortcut."
)


class PortTaken(BridgeError):
    """By a program that isn't Parlens."""


def free_port(host: str, port: int) -> int | None:
    """This port, or the next one that no program uses. None if there is none, as with a wrong `viewer_host`."""
    for candidate in (*range(port, min(port + 50, 65_536)), 0):  # 0: any
        with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as probe:
            # The same as for the server itself, see viewer_http.py.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE if IS_WINDOWS else socket.SO_REUSEADDR, 1)
            try:
                probe.bind((host, candidate))
            except OSError:
                continue
            return probe.getsockname()[1]
    return None


def _other_port(cfg: BridgeConfig) -> int | None:
    """Where the service goes instead, saved in the config: the next one goes there at once, and the
    bridges that run follow (see ServiceClient). None if it has to stay."""
    if cfg.config_file is None or setting("VIEWER_PORT") or os.environ.get(KEEP_PORT_ENV):
        return None
    try:
        saved = read_config_file(cfg.config_file).get("viewer_port")
        if is_port(saved) and saved != cfg.viewer_port:  # a second service has started at the same time, and was faster
            return saved
        port = free_port(cfg.viewer_host, cfg.viewer_port)
        if port is not None and port != cfg.viewer_port:
            save_viewer_port(cfg.config_file, port)
        return port
    except (OSError, ConfigError) as e:
        log.warning("the service can't move to another port: %s", e)
        return None


# --- Token ------------------------------------------------------------------------------

def token_path(log_dir: Path) -> Path:
    return Path(log_dir) / TOKEN_FILE


def read_token(log_dir: Path) -> str | None:
    try:
        tok = _read_with_retry(token_path(log_dir)).strip()
    except OSError:
        return None
    return tok or None


def _write_token(path: Path) -> str:
    """Write a new token atomically (mode 0o600 on POSIX)."""
    tok = secrets.token_urlsafe(32)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok)
        if not IS_WINDOWS:
            os.chmod(tmp, 0o600)
        _replace_with_retry(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return tok


def load_or_create_token(log_dir: Path) -> str:
    """The shared secret for write requests, created once next to the logs.

    Every Parlens process with the same config reads the same file. Creation is exclusive,
    so two processes starting at once still end up with one token.
    """
    path = token_path(log_dir)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(secrets.token_urlsafe(32))
    elif not IS_WINDOWS:
        try:
            if path.stat().st_mode & 0o077:
                path.chmod(0o600)  # older versions left it readable for other users
        except OSError as e:
            log.warning("other users can read %s: %s", path, e)
    tok = read_token(log_dir)
    for _ in range(20):
        if tok:
            break
        time.sleep(0.05)  # another process has created it and is about to write it
        tok = read_token(log_dir)
    if not tok:
        # Likely left empty by a crash between creating and writing the file: recover under a lock.
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(path.with_name(f"{TOKEN_FILE}.lock")) as locked:
            tok = read_token(log_dir)
            if not tok and locked:
                try:
                    tok = _write_token(path)
                except OSError as e:
                    log.warning("could not replace empty token %s: %s", path, e)
    if not tok:
        raise BridgeError(f"Could not create the service token at {path}")
    return tok


# --- Talking to a running viewer / service ------------------------------------------------

class ServiceClient:
    """Plain HTTP to the viewer port on 127.0.0.1, without any system proxy."""

    def __init__(
        self,
        cfg: BridgeConfig,
        timeout: float = 5.0,
        host: str | None = None,
        port: int | None = None,
    ) -> None:
        raw_host = cfg.viewer_host if host is None else host
        eff_host = raw_host if raw_host not in ("0.0.0.0", "::", "") else "127.0.0.1"
        if ":" in eff_host and not eff_host.startswith("["):
            eff_host = f"[{eff_host}]"
        self._cfg, self._host, self._port = cfg, eff_host, port
        self.log_dir = cfg.log_dir
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def base(self) -> str:
        if self._port is None:
            self._cfg.refresh_allowed_roots()  # with the port: the service may have moved
        return f"http://{self._host}:{self._port or self._cfg.viewer_port}"

    def _request(self, method: str, path: str, body: Any = None, timeout: float | None = None) -> tuple[int, Any]:
        headers = {"Accept": "application/json"}
        data = None
        if method != "GET":
            headers["Content-Type"] = "application/json"
            headers["X-Parlens-Token"] = read_token(self.log_dir) or ""
            data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            try:
                with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                    raw = resp.read()
                    status = resp.status
            except urllib.error.HTTPError as e:
                with e:
                    raw, status = e.read(), e.code
        except HTTPException as e:  # it ended in the middle of its answer
            raise ConnectionError(f"the answer broke off: {type(e).__name__}") from None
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
        # Every Parlens says where its logs are. Another program may have such an address too, and
        # must not be asked for the port: the request carries the token.
        return data if status == 200 and isinstance(data, dict) and data.get("log_dir") else None

    def viewer_can_ask(self) -> bool:
        """A viewer that shows permission requests answers here and reads the same log_dir."""
        h = self.health()
        if not h or not h.get("permissions") or not h.get("log_dir"):
            return False
        return Path(h["log_dir"]).resolve() == Path(self.log_dir).resolve()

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
    client = ServiceClient(cfg, host=host, port=port)
    refused = False
    parlens_at = time.monotonic()  # when something on the port last answered like Parlens
    for _ in range(attempts):
        try:
            return factory()
        except OSError:
            pass
        h = client.health(timeout=1.0)
        if h and h.get("service"):
            return None
        if h is None and time.monotonic() - parlens_at > FOREIGN_S:
            break  # another program, or Windows keeps the port for itself
        if h is not None:
            parlens_at = time.monotonic()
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
        raise BridgeError(OLD_BRIDGE.format(port=port))
    raise PortTaken(PORT_TAKEN.format(port=port))


def run_service(
    open_browser: bool = False,
    host: str | None = None,
    port: int | None = None,
    console: bool = True,
    cfg: BridgeConfig | None = None,
) -> int:
    """Run the Parlens service (viewer + rooms) in this process until stopped."""
    from .chat_store import ViewerStore
    from .room import MAX_TURNS, RoomManager
    from .runner import AgyRunner
    from .viewer_http import _BridgeHTTPServer, _ViewerHandler

    cfg = cfg or load_config()
    _setup_logging(cfg.log_dir, console)
    eff_host = host or cfg.viewer_host
    eff_port = port or cfg.viewer_port
    token = load_or_create_token(cfg.log_dir)
    store = ViewerStore(cfg.log_dir, write_md=cfg.chat_md)
    runner = AgyRunner(cfg, on_event=store.append_event, max_jobs=MAX_TURNS)
    room_mgr = RoomManager(cfg, runner)

    def factory() -> Any:
        return _BridgeHTTPServer(
            (eff_host, eff_port), _ViewerHandler, store=store, runner=runner,
            room_mgr=room_mgr, token=token, is_service=True,
        )

    try:
        try:
            server = _bind(cfg, eff_host, eff_port, factory)
        except PortTaken as e:
            with file_lock(Path(cfg.log_dir) / "service-start.lock"):  # two at once must not take two ports
                if port or not (other := _other_port(cfg)):
                    raise
                log.warning("%s The service uses port %s from now on.", e, other)
                eff_port = other
                server = _bind(cfg, eff_host, eff_port, factory)
    except BridgeError as e:
        log.error("%s", e)
        if not console:  # for the notice on the desktop (--notify)
            _print_failure(str(e), Path(cfg.log_dir) / SERVICE_LOG)
        room_mgr.cleanup_all()
        runner.cleanup_all()
        return 2
    url = f"http://{eff_host}:{eff_port}"
    if server is None:
        log.info("the Parlens service already runs at %s", url)
        room_mgr.cleanup_all()
        runner.cleanup_all()
        return 0

    runner.on_done = room_mgr.on_done = done_notice(cfg)
    room_mgr.note_interrupted()
    stopping = threading.Event()

    def _shutdown() -> None:
        if stopping.is_set():
            return
        stopping.set()
        log.info("stopping the Parlens service")
        server.begin_close()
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
    if not only_this_computer(eff_host):
        log.warning(OPEN_VIEWER_TEXT.format(host=eff_host))
    if open_browser:
        open_in_browser(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log.exception("the Parlens service crashed: %s: %s", type(e).__name__, e)
        return 1
    finally:
        room_mgr.cleanup_all()
        runner.cleanup_all()
        server.server_close()
        log.info("Parlens service stopped")
    return 0


def _version() -> str:
    from . import __version__
    return __version__


# --- Control commands (used by Parlens-Service.bat) ----------------------------------------

def open_in_browser(url: str) -> None:
    if sys.platform.startswith("linux") and not any(os.environ.get(v) for v in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER")):
        # On a server Python would start a text browser in this terminal, or nothing at all.
        port = url.rsplit(":", 1)[-1].strip("/")
        print(f"This computer has no desktop, so open {url} yourself.")
        print(f"From another computer, first run there: ssh -L {port}:127.0.0.1:{port} <this computer>")
        return
    import webbrowser

    webbrowser.open(url)


def _pythonw() -> str:
    """pythonw.exe next to this interpreter on Windows (no console window), else python."""
    exe = Path(sys.executable)
    if IS_WINDOWS:
        cand = exe.with_name("pythonw.exe")
        if cand.is_file():
            return str(cand)
    return str(exe)


def detached() -> dict[str, Any]:
    """Popen options for a process that goes on without this one, and without a window."""
    if not IS_WINDOWS:
        return {"start_new_session": True}
    return {"creationflags": (
        getattr(subprocess, "DETACHED_PROCESS", 0x8)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )}


def start_service(cfg: BridgeConfig, open_browser: bool = False, wait_s: float = 30.0, again: bool = False) -> int:
    """Start `parlens service run` hidden in the background and wait until it answers. It can move to
    another port, but not `again`, after it was stopped."""
    client = ServiceClient(cfg)
    url = client.base
    if client.service_running():
        print(f"The Parlens service is already running at {url}")
        if open_browser:
            open_in_browser(url)
        return 0
    env = dict(os.environ)
    if cfg.config_file:
        env["PARLENS_CONFIG"] = str(cfg.config_file)
    if again:
        env[KEEP_PORT_ENV] = "1"
    env.pop(NESTED_ENV, None)  # the service outlives an agent that may have started it
    log_file = Path(cfg.log_dir) / SERVICE_LOG
    log_start = log_file.stat().st_size if log_file.is_file() else 0
    # What it prints before it can open its log (e.g. a broken installation) goes here.
    with tempfile.TemporaryFile() as early:
        proc = subprocess.Popen(
            [_pythonw(), "-m", "parlens", "service", "run", "--quiet"],
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=early, close_fds=True, **detached(),
        )
        return _wait_until_up(proc, client, open_browser, wait_s, log_file, log_start, early)


def _wait_until_up(
    proc: subprocess.Popen[Any], client: ServiceClient, open_browser: bool, wait_s: float,
    log_file: Path, log_start: int, early: Any,
) -> int:
    first = client.base
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        h = client.health(timeout=1.0)
        if h and h.get("service"):
            if (url := client.base) != first:
                print(f"{PORT_TAKEN.format(port=first.rsplit(':', 1)[1])} Parlens uses another one from now on.")
            print(f"The Parlens service is running at {url}")
            if open_browser:
                open_in_browser(url)
            return 0
        if proc.poll():  # not 0: then another one, started at the same time, is there or comes at once
            # It exited without serving: say why instead of waiting out the timeout.
            early.seek(0)
            printed = early.read().decode("utf-8", errors="replace").strip()
            reason = _last_error(log_file, log_start) or "\n".join(
                [f"It exited with code {proc.returncode}.", *printed.splitlines()[-5:]]
            )
            _print_failure(reason, log_file)
            return 1
        time.sleep(0.5)
    _print_failure(f"It did not respond within {wait_s:.0f} seconds.", log_file)
    return 1


def _print_failure(reason: str, log_file: Path) -> None:
    print("Could not start the Parlens service.")
    print()
    print(reason)
    help_text = next((text for key, text in FAILURE_HELP.items() if key in reason), None)
    if help_text:
        print()
        print(help_text)
    print()
    print(f"Log: {log_file}")


def _last_error(log_file: Path, start: int = 0) -> str | None:
    """The last ERROR message the service logged since `start` (a byte offset)."""
    try:
        with log_file.open("rb") as f:
            f.seek(start)
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    errors = [ln.split(" ERROR ", 1)[1].strip() for ln in text.splitlines() if " ERROR " in ln]
    return errors[-1] if errors else None


def stop_service(cfg: BridgeConfig, wait_s: float = 15.0) -> int:
    client = ServiceClient(cfg)
    h = client.health()
    if not (h and h.get("service")):
        print("The Parlens service is not running.")
        return 0
    lost = ""
    try:
        status, data = client._request("POST", "/api/shutdown", {})
    except (OSError, urllib.error.URLError) as e:
        status, data, lost = 200, None, str(e)  # it may have ended before its answer was through
    if status != 200:
        err = data.get("error") if isinstance(data, dict) else status
        print(f"The Parlens service did not accept the stop request: {err}")
        return 1
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if not client.service_running():
            print("The Parlens service has stopped.")
            return 0
        time.sleep(0.3)
    print(f"The Parlens service did not stop within {wait_s:.0f} seconds." + (f" ({lost})" if lost else ""))
    return 1


def service_status(cfg: BridgeConfig) -> int:
    client = ServiceClient(cfg)
    h = client.health()
    if h and h.get("service"):
        print(f"The Parlens service is running at {client.base} (version {h.get('version')}, pid {h.get('pid')}).")
        return 0
    if h:
        print("The Parlens service is not running.")
        print(f"The viewer at {client.base} is a fallback from a Parlens MCP server: live stream only, no rooms.")
    else:
        print("The Parlens service is not running.")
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
        return rc or start_service(cfg, open_browser=open_browser, again=True)
    if action == "status":
        return service_status(cfg)
    raise SystemExit(f"Unknown service action: {action}")
