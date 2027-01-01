"""Whether a newer Parlens is out, and `parlens update`.

PyPI is asked when somebody opens the viewer, and every few hours while it stays open, but never with
`check_updates: false`. The question names this package and nothing else. Nothing is installed
unless the user asks for it.

What PyPI answers is only used to find a version number in it, so nothing else from there can
reach the page or a command.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import math
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from http.client import HTTPException
from importlib.metadata import PackageNotFoundError, distribution
from importlib.util import find_spec
from pathlib import Path
from site import getusersitepackages
from sysconfig import get_path
from typing import Any, Callable
from urllib.request import Request, urlopen

from . import __version__
from .backends import BridgeError
from .commands import commands_state
from .config import IS_WINDOWS, BridgeConfig, find_program, load_config
from .connect import claude_app
from .filelock import file_lock
from .live import LiveBoard, _read_with_retry, _replace_with_retry
from .processes import NESTED_ENV
from .terminal import _console_python, own_command, terminal_line

log = logging.getLogger("parlens.updates")

# The list that pip reads as well: what is found here, pip finds too.
INDEX_URL = "https://pypi.org/simple/parlens/"
MAX_BYTES = 5_000_000
EVERY_S = 14_400.0  # while the page stays open
OPENED_S = 600.0  # when it is opened: reloading it again and again asks only once
RETRY_S = 3_600.0  # after it failed
INSTALL_S = 900
WAIT_FOR_AGENTS_S = 1_800
RUN_FILE = "update-run.json"  # how an update goes that the page has started
NO_ANSWER = (OSError, ValueError, HTTPException)

_VERSION = r"(\d{1,4})\.(\d{1,4})\.(\d{1,4})(?:(a|b|rc)(\d{1,3}))?"
_FINAL = 3
_KINDS = {"a": 0, "b": 1, "rc": 2, None: _FINAL}


def _key(version: Any) -> tuple[int, ...] | None:
    """For comparing versions; None for anything that doesn't look like one of ours."""
    m = re.fullmatch(_VERSION, version) if isinstance(version, str) else None
    return (int(m[1]), int(m[2]), int(m[3]), _KINDS[m[4]], int(m[5] or 0)) if m else None


def _is_newer(version: Any, current: str) -> bool:
    """Trial versions such as 4.0.0b1 are only for whoever already has one."""
    new, own = _key(version), _key(current)
    return new is not None and own is not None and new > own and (new[3] == _FINAL or own[3] < _FINAL)


def _fits(file: dict[str, Any]) -> bool:
    needs = re.search(r">=\s*3\.(\d+)", str(file.get("requires-python") or ""))
    return not file.get("yanked") and (needs is None or int(needs[1]) <= sys.version_info[1])


def newest(listing: Any, current: str) -> str | None:
    """The newest version in PyPI's list that runs with this Python; None if `current` is as new."""
    files = listing.get("files") if isinstance(listing, dict) else None
    found = []
    for file in files if isinstance(files, list) else []:
        name = file.get("filename") if isinstance(file, dict) else None
        m = re.fullmatch(rf"parlens-({_VERSION})-py3-none-any\.whl", name) if isinstance(name, str) else None
        if m and _fits(file) and _is_newer(m[1], current):
            found.append(m[1])
    return max(found, key=lambda v: _key(v) or (), default=None)


def ask_pypi(timeout_s: float = 10.0) -> Any:
    """PyPI's list of the files of Parlens. Raises one of NO_ANSWER."""
    context = ssl.create_default_context()
    try:  # Python from python.org has no certificates on macOS until the user installs them
        import certifi

        context.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    request = Request(INDEX_URL, headers={"Accept": "application/vnd.pypi.simple.v1+json", "User-Agent": "parlens"})
    with urlopen(request, timeout=timeout_s, context=context) as answer:
        return json.loads(answer.read(MAX_BYTES))


# --- How this Parlens was installed ---------------------------------------------------------

@dataclass(frozen=True)
class Installation:
    run: list[str] | None = None  # the command that installs the version; None: Parlens can't do it itself
    show: str | None = None  # what the user types for it
    own: bool = False  # a checkout, or installed from a folder or a link: PyPI has nothing to say about it


def _in_venv() -> bool:
    return sys.prefix != sys.base_prefix


def _update_line(*args: str) -> str:
    """`parlens update` for a terminal. Windows locks parlens.exe while it runs, so it can't replace itself."""
    return terminal_line([_console_python(), "-m", "parlens", "update", *args]) if IS_WINDOWS else own_command("update", *args)


def _through_exe() -> bool:
    """Whether this process was started through parlens.exe, which then waits for it."""
    return IS_WINDOWS and Path(getattr(sys.modules.get("__main__"), "__file__", None) or "").parent.suffix.lower() == ".exe"


def locked_programs() -> list[Path]:
    """The .exe files of Parlens that can't be replaced now, because one runs or belongs to somebody else.
    pip finds out too late: it stops halfway and leaves no working Parlens (seen with pip 25.1)."""
    if not IS_WINDOWS:
        return []
    locked = []
    try:
        dist = distribution("parlens")
        programs = [Path(str(dist.locate_file(f))) for f in dist.files or [] if str(f).lower().endswith(".exe")]
    except (PackageNotFoundError, OSError, ValueError):
        return []
    for program in programs:
        try:
            with open(program, "r+b"):
                pass
        except FileNotFoundError:
            pass
        except OSError:
            locked.append(program.resolve())
    return locked


def _tool(name: str) -> str | None:
    """pipx or uv. What is started from a menu on macOS and Linux often has a short PATH without their folder."""
    if found := find_program(name):
        return found
    folders = [Path.home() / ".local" / "bin", *([] if IS_WINDOWS else [Path("/opt/homebrew/bin"), Path("/usr/local/bin")])]
    return next((str(f) for folder in folders if (f := folder / (f"{name}.exe" if IS_WINDOWS else name)).is_file()), None)


def installation(version: str) -> Installation:
    """How to get from this Parlens to `version`."""
    try:
        dist = distribution("parlens")
        ours = Path(str(dist.locate_file("parlens"))).resolve() == Path(__file__).resolve().parent
        if not ours or dist.read_text("direct_url.json"):
            return Installation(own=True)
        installer = (dist.read_text("INSTALLER") or "").strip()
    except (PackageNotFoundError, OSError, ValueError):
        return Installation(own=True)
    prefix = Path(sys.prefix)
    show = _update_line()
    trial = (_key(version) or (0, 0, 0, _FINAL))[3] < _FINAL
    for file, tool, args in (
        ("pipx_metadata.json", "pipx", ["upgrade", "parlens", *(["--pip-args=--pre"] if trial else [])]),
        ("uv-receipt.toml", "uv", ["tool", "upgrade", "parlens", *(["--prerelease=allow"] if trial else [])]),
    ):
        if (prefix / file).is_file():
            program = _tool(tool)
            return Installation([program, *args], show) if program else Installation(show=" ".join([tool, *args]))
    managed = not _in_venv() and (Path(get_path("stdlib")) / "EXTERNALLY-MANAGED").is_file()
    if installer != "pip" or managed or find_spec("pip") is None:
        return Installation()
    user = Path(str(dist.locate_file(""))).resolve() == Path(getusersitepackages()).resolve()
    return Installation([
        _console_python(), "-m", "pip", "install", "--disable-pip-version-check", "--no-input", *(["--user"] if user else []),
        f"parlens=={version}",
    ], show)


# --- For the viewer -------------------------------------------------------------------------

def _write(file: Path, data: dict[str, Any]) -> None:
    """Best effort: nothing depends on it."""
    tmp = file.with_name(f".{file.stem}-{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        _replace_with_retry(tmp, file)
    except OSError as e:
        log.warning("%s could not be written: %s", file, e)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _agents_work(log_dir: Path, pid: Any = None) -> bool:
    """Whether agents work through Parlens right now; with `pid` only those of that process."""
    return any(snap["runs"] and pid in (None, snap.get("pid")) for snap in LiveBoard(log_dir / "live").snapshots())


class UpdateBoard:
    """Whether there is a newer version. What PyPI said is kept in the log folder, so that a restart
    doesn't ask again."""

    def __init__(self, log_dir: Path, enabled: bool = True) -> None:
        self._log_dir = Path(log_dir)
        self._file = self._log_dir / "update.json"
        self._enabled = enabled
        self._lock = threading.Lock()
        self._asked_at, self._newer = self._recall()
        self._wait_s = EVERY_S
        self._asking = False

    def _recall(self) -> tuple[float | None, str | None]:
        try:
            data = json.loads(_read_with_retry(self._file))
        except (OSError, ValueError):
            return None, None
        if not isinstance(data, dict):
            return None, None
        at, newer = data.get("asked_at"), data.get("newer")
        known = isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at)
        return (float(at) if known else None), (newer if _key(newer) else None)

    def _ask(self, now: float) -> None:
        newer, wait_s = self._newer, RETRY_S
        try:
            newer, wait_s = newest(ask_pypi(), __version__), EVERY_S
            _write(self._file, {"asked_at": now, "newer": newer})
        except NO_ANSWER as e:
            log.info("PyPI did not say which version is the newest: %s", e)
        finally:
            with self._lock:
                self._newer, self._wait_s, self._asking = newer, wait_s, False

    def _run(self) -> dict[str, str] | None:
        """How the update goes that was started from the page: `working`, `waiting` for agents, `done` or `failed`.
        `step` says what it works on: `install` or `restart`."""
        try:
            data = json.loads(_read_with_retry(self._log_dir / RUN_FILE))
            state, at = data["state"], float(data["at"])
        except (OSError, ValueError, TypeError, KeyError):
            return None
        if state in ("working", "waiting") and not 0 <= time.time() - at < INSTALL_S + WAIT_FOR_AGENTS_S:
            return None  # it ended without a word
        return {"state": str(state), "text": str(data.get("text") or ""), "step": str(data.get("step") or "")}

    def start(self, config_file: Path | None) -> None:
        """Start `parlens update` for the page. In a process of its own, because it restarts the service."""
        from .service import _pythonw, detached

        with self._lock:
            newer = self._newer
            if not self._enabled or installation(__version__).own or not _is_newer(newer, __version__):
                raise BridgeError("There is no newer version.", code="update_none")
            if installation(str(newer)).run is None:
                raise BridgeError("Parlens can't update itself here. Update it the way you installed it.", code="update_other")
            if (self._run() or {}).get("state") in ("working", "waiting"):
                raise BridgeError("Parlens is already being updated.", code="update_running")
            if _agents_work(self._log_dir):
                raise BridgeError("Agents are working right now. Try again when they are done.", code="update_busy")
            _write(self._log_dir / RUN_FILE, {"state": "working", "at": time.time(), "step": "install"})
            env = {**os.environ, **({"PARLENS_CONFIG": str(config_file)} if config_file else {})}
            env.pop(NESTED_ENV, None)
            try:
                subprocess.Popen(
                    [_pythonw(), "-m", "parlens", "update", "--for-page"], cwd=self._log_dir, env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, **detached(),
                )
            except OSError as e:
                _write(self._log_dir / RUN_FILE, {"state": "failed", "at": time.time(), "text": str(e)})
                raise BridgeError(f"The update could not be started: {e}") from None

    def snapshot(self, now: float | None = None, opened: bool = False) -> dict[str, Any]:
        """What is known now. Doesn't wait for PyPI: `asking` says that it is being asked.
        `opened`: the page was opened or loaded anew just now."""
        run = self._run()
        new_commands = run is not None and run["state"] == "done" and commands_state() == "old"
        nothing = {
            "current": __version__, "newer": None, "can": False, "command": None, "asking": False, "run": run,
            "connect": own_command("connect", claude_app()) if new_commands else None,
        }
        if not self._enabled or installation(__version__).own:
            return nothing
        now = time.time() if now is None else now
        with self._lock:
            wait_s = min(self._wait_s, OPENED_S) if opened else self._wait_s
            ask = not self._asking and (self._asked_at is None or not 0 <= now - self._asked_at < wait_s)
            if ask:
                self._asking, self._asked_at = True, now
        if ask:
            threading.Thread(target=self._ask, args=(now,), name="parlens-update", daemon=True).start()
        with self._lock:
            newer, asking = self._newer, self._asking
        if not _is_newer(newer, __version__):
            return {**nothing, "asking": asking}
        how = installation(str(newer))
        return {**nothing, "newer": newer, "can": how.run is not None, "command": how.show, "asking": asking}


# --- `parlens update` -----------------------------------------------------------------------

def _run(cmd: list[str], folder: Path, **options: Any) -> subprocess.CompletedProcess[str]:
    # In our own folder: `python -m` takes modules from the current one first, and that could be a project's.
    # Started from the page there is no console, and Windows would open one for each of them.
    return subprocess.run(
        cmd, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=INSTALL_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options,
    )


def _try(cmd: list[str], folder: Path) -> str:
    """Run an installation; gives back what went wrong."""
    try:
        done = _run(cmd, folder)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    return (done.stderr.strip() or done.stdout.strip() or f"exit code {done.returncode}") if done.returncode else ""


def _installed_version(python: str, folder: Path) -> str | None:
    """The version that starts now, asked in a new process; None if none does."""
    try:
        said = _run([python, "-m", "parlens", "--version"], folder).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return said.removeprefix("parlens ") if said.startswith("parlens ") and _key(said.removeprefix("parlens ")) else None


def update_command(now: bool = False, for_page: bool = False) -> int:
    """Install the newest version, then restart the service. Until the new one is there and runs,
    nothing is stopped. `for_page`: nobody sees what is printed, the page reads it from RUN_FILE."""
    cfg = load_config()
    if not for_page:
        return _update(cfg, now, lambda state, step="": None)

    def tell(state: str, step: str = "", text: str = "") -> None:
        _write(cfg.log_dir / RUN_FILE, {"state": state, "at": time.time(), "text": text, "step": step})

    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = _update(cfg, now, tell)
    except Exception as e:  # the page would wait for an answer
        log.exception("the update failed")
        rc = 1
        out.write(f"{type(e).__name__}: {e}")
    tell("failed" if rc else "done", text=out.getvalue().strip())
    return rc


def _update(cfg: BridgeConfig, now: bool, tell: Callable[..., None]) -> int:
    from .service import ServiceClient

    if installation(__version__).own:
        print(f"This Parlens ({__version__}) doesn't come from PyPI but from a folder or a link. Update it there, for example with `git pull`.")
        return 1
    try:
        version = newest(ask_pypi(), __version__)
    except NO_ANSWER as e:
        print(f"PyPI did not say which version is the newest: {e}")
        return 1
    health = ServiceClient(cfg).health() or {}
    service = bool(health.get("service"))
    if version is None:
        print(f"Parlens {__version__} is the newest version.")
        if service and health.get("version") != __version__:
            print(f"The Parlens service still runs version {health.get('version')}. To update it: {own_command('service', 'restart')}")
        return 0
    how = installation(version)
    if how.run is None:
        print(f"Parlens {version} is out, you have {__version__}. Update it the way you installed it" + (f": {how.show}" if how.show else "."))
        return 1
    if not now and _agents_work(cfg.log_dir):
        print(f"Parlens {version} is out, but agents are working right now. Try again when they are done,")
        print(f"or stop what the Parlens service is doing: {_update_line('--now')}")
        return 1
    if locked := locked_programs():
        print(f"Parlens {version} is out, but Windows doesn't let anybody replace a program while it runs:")
        print("\n".join(f"  {program}" for program in locked))
        if _through_exe():
            print(f"Run this command instead:\n\n{_update_line(*(['--now'] if now else []))}")
        else:
            print("Quit the apps that use Parlens, then try again. (Or the file belongs to another user of this computer.)")
        return 1

    print(f"Updating Parlens {__version__} to {version} ...", flush=True)
    tell("working", "install")
    python = _console_python()
    with file_lock(cfg.log_dir / "update.lock") as alone:
        if not alone:
            print("Another update is running. Wait until it is done.")
            return 1
        said = _try(how.run, cfg.log_dir)
    found = _installed_version(python, cfg.log_dir)
    if found != version:
        print(f"Parlens could not be updated.\n\n{said[-2000:] or 'The installation reported no error.'}\n")
        if not found:  # what was there is gone
            repair = [python, "-m", "pip", "install", "--force-reinstall", "--no-deps", f"parlens=={__version__}"]
            _try(repair, cfg.log_dir)
            found = _installed_version(python, cfg.log_dir)
            if not found:
                print(f"Parlens has to be installed again. Quit the apps that use it, then run:\n\n{terminal_line(repair)}")
                return 1
        print(f"You still have version {found}.")
        return 1
    print(f"Parlens {version} is installed.", flush=True)
    rc = 0
    if service:
        until = time.monotonic() + WAIT_FOR_AGENTS_S
        while not now and _agents_work(cfg.log_dir, health.get("pid")):  # they have begun meanwhile
            if time.monotonic() > until:
                print(f"The Parlens service still runs the old version, because agents are working. Later: {own_command('service', 'restart')}")
                return 1
            tell("waiting")
            time.sleep(2)
        tell("working", "restart")
        # The new version does it, not this process, which is still the old one.
        env = {**os.environ, **({"PARLENS_CONFIG": str(cfg.config_file)} if cfg.config_file else {})}
        done = _run([python, "-m", "parlens", "service", "restart"], cfg.log_dir, env=env)
        print((done.stdout + done.stderr).strip())
        rc = done.returncode
    print("\nRestart the apps that use Parlens (Claude, Codex, Antigravity and so on): until then they keep the old version.")
    print("Closing the window may not be enough: if an app has an icon in the system tray or the menu bar, quit it there.")
    if commands_state() != "none":
        print(f"For the newest ready commands in Claude: {own_command('connect', claude_app())}")
    return rc
