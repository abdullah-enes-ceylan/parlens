"""The user's MCP servers and agy.

When agy is started for one message, it first waits for every MCP server of the user, also for those that are
turned off, and for up to five minutes if one doesn't answer (agy 1.6.7). In its own window it doesn't wait, so
only Parlens seems slow, on every message. agy has no option to start without them.

Read-only agy may not use them anyway (PLAN_MODE_DENY). There it gets a home folder of its own, in which it finds
everything of the user except the servers. The sign-in isn't in that folder but in the system's own store.

- Only on Windows, where it was tried, and only if the user has servers. Anybody else's agy starts as ever.
- agy deletes the data of plugins that it doesn't find (antigravity-cli/plugin_data). So of its data only the
  conversations are the user's own folders, by a junction.
- Nothing in here is ever deleted with what is in it: behind a junction are the user's own files.

In the other modes the servers stay, and waiting_for() reads from agy's log which one it waits for.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path

from .live import _replace_with_retry

log = logging.getLogger("parlens.agy_home")
IS_WINDOWS = sys.platform == "win32"
HOMES_ENV = "PARLENS_HOMES"  # the user's own, for git (see agy_git.py)
NO_SERVERS = '{"mcpServers": {}}'
# Of agy's settings. Plugins and sidecars bring or are programs of their own.
_NOT_FILES = {"mcp_config.json", "config.json", "import_manifest.json"}
_NOT_FOLDERS = {"plugins", "sidecars"}
_CONVERSATIONS = ("brain", "conversations")
_lock = threading.Lock()

_WAITING = re.compile(r"MCP: \d+ server\(s\) still connecting after ([0-9hms.]{1,12}): (.{1,400})")
LOG_TAIL = 65_536


def _has_servers(config: Path) -> bool:
    try:
        text = (config / "mcp_config.json").read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        text = NO_SERVERS
    try:
        found = json.loads(text)
        if not isinstance(found, dict) or found.get("mcpServers"):
            return True
    except ValueError:  # agy also reads one with comments
        return True
    return any(
        (plugin / name).exists() for plugin in _inside(config / "plugins") for name in ("mcp_config.json", "mcp.json")
    )


def _inside(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except FileNotFoundError:
        return []


def _put(path: Path, data: bytes) -> None:
    try:
        if path.read_bytes() == data:
            return
    except FileNotFoundError:
        pass
    new = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        new.write_bytes(data)
        _replace_with_retry(new, path)  # another run may be reading it
    finally:
        new.unlink(missing_ok=True)


def _is_junction(path: Path) -> bool:
    try:
        os.readlink(path)
    except OSError:
        return False
    return True


def _link(path: Path, target: Path) -> None:
    """`path` as a junction to `target`. Raises if something else is there."""
    if os.path.lexists(path):
        if not _is_junction(path):
            raise OSError(f"{path} is not a link")
        if path.exists() and os.path.samefile(path, target):
            return
        os.rmdir(path)  # only the junction
    import _winapi

    try:
        _winapi.CreateJunction(str(target), str(path))
    except FileExistsError:  # another Parlens was faster
        if not os.path.samefile(path, target):
            raise


def _make(real: Path, made: Path) -> None:
    config, cli = real / "config", real / "antigravity-cli"
    for folder in (made / "config", made / "antigravity-cli"):
        folder.mkdir(parents=True, exist_ok=True)
    files = {made / "config/mcp_config.json": NO_SERVERS.encode()}
    if (config / "config.json").exists():
        settings = json.loads((config / "config.json").read_text(encoding="utf-8-sig"))
        files[made / "config/config.json"] = json.dumps({k: v for k, v in settings.items() if k not in _NOT_FOLDERS}).encode()
    links = {}
    for path in _inside(config):
        if path.is_dir():
            if path.name not in _NOT_FOLDERS:
                links[made / "config" / path.name] = path
        elif path.name not in _NOT_FILES:
            files[made / "config" / path.name] = path.read_bytes()
    for source, copy in ((real / "GEMINI.md", made / "GEMINI.md"), (cli / "settings.json", made / "antigravity-cli/settings.json")):
        if source.exists():
            files[copy] = source.read_bytes()
    for name in _CONVERSATIONS:
        (cli / name).mkdir(parents=True, exist_ok=True)
        links[made / "antigravity-cli" / name] = cli / name
    # What the user has removed since.
    for path in [*_inside(made / "config"), made / "GEMINI.md", made / "antigravity-cli/settings.json"]:
        if path in files or path in links or path.name.endswith(".tmp"):
            continue
        if _is_junction(path):
            os.rmdir(path)
        elif path.is_file():
            path.unlink()
    for path, data in files.items():
        _put(path, data)
    for path, target in links.items():
        _link(path, target)


def home_without_servers(log_dir: Path) -> Path | None:
    """The home folder for a read-only run. None: agy is started as ever."""
    real = Path.home() / ".gemini"
    place = Path(log_dir).resolve() / "agy-home"
    try:
        # A hook of the user may guard something, and finds its script from where hooks.json is.
        if not IS_WINDOWS or (real / "config/hooks.json").exists() or not _has_servers(real / "config"):
            return None
        with _lock:
            _make(real, place / ".gemini")
    except (OSError, ValueError, AttributeError) as e:
        log.warning("agy is started with the user's MCP servers: %s", e)
        return None
    return place


def with_home(env: dict[str, str], home: Path) -> dict[str, str]:
    """`env` with this home folder."""
    return {**env, HOMES_ENV: json.dumps({k: env.get(k) for k in ("USERPROFILE", "HOME")}), "USERPROFILE": str(home), "HOME": str(home)}


def restore_home() -> None:
    """In a program that such an agy has started: the user's own home again."""
    try:
        homes = json.loads(os.environ.pop(HOMES_ENV, "{}"))
    except ValueError:
        return
    for name, value in homes.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


# --- Where the servers stay ---

def new_log_file(log_dir: Path) -> Path:
    """For one run, which deletes it at its end. Not *.log: those are of npm. Older ones are from a crash."""
    for old in Path(log_dir).glob("*.agylog"):
        try:
            if time.time() - old.stat().st_mtime > 86_400:
                old.unlink()
        except OSError:
            pass
    return Path(log_dir) / f"agy-{uuid.uuid4().hex[:12]}.agylog"


def waiting_for(log_file: Path) -> tuple[str, list[str]] | None:
    """(how long, the names of the servers) that agy waits for, from its log. It says so every 30 seconds."""
    try:
        with log_file.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - LOG_TAIL))
            found = _WAITING.findall(f.read(LOG_TAIL).decode("utf-8", "replace"))
    except OSError:
        return None
    if not found:
        return None
    names = ["".join(c for c in name if c.isprintable()).strip()[:60] for name in found[-1][1].split(",")]
    return found[-1][0], [name for name in names if name]


def waited_note(waited: str, names: list[str]) -> str:
    """For the answer: who made it slow, and what to do."""
    try:
        own = json.loads((Path.home() / ".gemini/config/mcp_config.json").read_text(encoding="utf-8-sig")).get("mcpServers") or {}
    except (OSError, ValueError, AttributeError):
        own = {}
    listed = ", ".join(f"`{name}`" for name in names)
    # Only a name of the user's own may stand in a command: others come from a project or a plugin.
    removable = [name for name in names if name in own and re.fullmatch(r"[\w.-]+", name)]
    advice = []
    if removable:
        commands = " ".join(f"`agy mcp remove {name}`" for name in removable)
        advice.append(f"To remove it: {commands} (keep a copy of ~/.gemini/config/mcp_config.json; turning it off is not enough).")
    if len(removable) < len(names):
        which = "One of them" if removable else "It"
        advice.append(f"{which} comes from a plugin of agy or from this project (.agents/mcp_config.json): remove it there.")
    return (
        f"This took longer because agy waited {waited} for an MCP server of its own that doesn't answer: {listed}. It may be broken. "
        "agy waits again on every message from Parlens. " + " ".join(advice)
    )
