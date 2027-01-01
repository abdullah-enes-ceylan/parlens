"""`parlens connect`: add Parlens to the apps that can use it, so nobody has to edit their files.

Apps with a command for it (Claude Code, Codex, Antigravity CLI) are changed through that command,
the others (Claude Desktop, Grok Build) by changing their JSON file. An entry that already starts
Parlens is never doubled, and its own settings stay. The Claude apps also get the ready commands
(see commands.py), one set for both.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .commands import COMMAND_NAMES, commands_folder, commands_state, remove_commands, write_commands
from .config import ConfigError, default_config_home, discover_agy_path, find_config_file, write_config_file

NAME = "parlens"
CLAUDE_APPS = ("claude", "claude-desktop")  # they read the same folder for commands
CODEX_TOOL_TIMEOUT_S = 3600  # Codex stops a tool after 60 seconds by default


@dataclass(frozen=True)
class App:
    id: str
    name: str
    file: Callable[[], Path | None]  # where it keeps its MCP servers
    restart: str
    program: Callable[[], str | None] | None = None  # its own CLI, which changes that file

    def found(self) -> bool:
        if self.program:
            return bool(self.program())
        file = self.file()
        return bool(file and file.parent.is_dir())


def _claude() -> str | None:
    from .backends import discover_claude_path

    return discover_claude_path(None)


def _codex() -> str | None:
    from .backends import discover_codex_path

    return discover_codex_path(None)


def _claude_file() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"


def _codex_file() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"


def _desktop_file() -> Path | None:
    """The config of Claude Desktop. Depending on how it was installed, Windows has it in one of
    several folders, and an update can leave an unused one behind; the app changes its own often."""
    name = "claude_desktop_config.json"
    if sys.platform == "darwin":
        folders = [Path.home() / "Library" / "Application Support" / "Claude"]
    elif sys.platform == "win32":
        local, roaming = (Path(os.environ.get(v) or Path.home() / "AppData" / d) for v, d in (("LOCALAPPDATA", "Local"), ("APPDATA", "Roaming")))
        folders = [*local.glob("Claude-Data/*"), *local.glob("Packages/Claude_*/LocalCache/Roaming/Claude"), roaming / "Claude"]
    else:
        folders = [Path.home() / ".config" / "Claude"]
    folders = [f for f in folders if f.is_dir()]
    files = [f / name for f in folders if (f / name).is_file()]
    if files:
        return max(files, key=lambda f: f.stat().st_mtime)
    return folders[0] / name if folders else None


APPS = {app.id: app for app in (
    App("claude", "Claude Code", _claude_file, "Start a new Claude Code session.", _claude),
    App("claude-desktop", "Claude Desktop", _desktop_file,
        "Quit Claude Desktop (on Windows from the system tray, closing the window is not enough) and start it again."),
    App("codex", "Codex", _codex_file, "Start a new Codex session, and restart your editor if you use Codex there.", _codex),
    # Called Cursor until 2026-11-30. The file is still that one, and its terminal tool reads it as well.
    App("grok-build", "Grok Build (Cursor)", lambda: Path.home() / ".cursor" / "mcp.json", "Restart Grok Build."),
    App("agy", "Antigravity CLI", lambda: Path.home() / ".gemini" / "config" / "mcp_config.json",
        "Start a new agy session.", lambda: discover_agy_path(None)),
)}
OLD_IDS = {"cursor": "grok-build"}


def new_entry(config: Path | None) -> dict[str, Any]:
    """How an app starts this Parlens. `config` is left out if Parlens finds it by itself."""
    from .terminal import _console_python

    entry: dict[str, Any] = {"command": _console_python(), "args": ["-m", "parlens"]}
    if config and config.resolve() != (default_config_home() / "config.json").resolve():
        entry["env"] = {"PARLENS_CONFIG": str(config.resolve())}
    return entry


# --- What is there -------------------------------------------------------------------------

def _read(file: Path) -> dict[str, Any]:
    try:
        text = file.read_text(encoding="utf-8-sig") if file.is_file() else ""
        data = (tomllib.loads if file.suffix == ".toml" else json.loads)(text) if text.strip() else {}
    except (OSError, ValueError) as e:
        raise ConfigError(f"{file} can't be read, so it was left as it is: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{file} doesn't hold a JSON object, so it was left as it is.")
    return data


def _servers(app: App, file: Path) -> dict[str, Any]:
    servers = _read(file).get("mcp_servers" if app.id == "codex" else "mcpServers") or {}
    if not isinstance(servers, dict):
        raise ConfigError(f"The MCP servers in {file} are not in the expected form, so it was left as it is.")
    return servers


def _starts_parlens(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    args = [str(a) for a in entry.get("args") or []]
    return Path(str(entry.get("command") or "").replace("\\", "/")).stem.lower() in (NAME, "agy-lens") or any(
        a == "-m" and b in (NAME, "agy_lens") for a, b in zip(args, args[1:])
    )


def connected_as(app: App, file: Path | None = None) -> tuple[str, dict[str, Any]] | None:
    """The name and entry under which an app already starts Parlens (it may be an old name)."""
    file = file or app.file()
    return next(((n, e) for n, e in _servers(app, file).items() if _starts_parlens(e)), None) if file else None


def _has_parlens(app: App, file: Path | None = None) -> bool:
    try:
        return connected_as(app, file) is not None
    except ConfigError:  # said elsewhere
        return False


def claude_app() -> str:
    """The Claude that has Parlens. `connect` with this name renews the ready commands and changes nothing else."""
    return next((i for i in CLAUDE_APPS if _has_parlens(APPS[i])), "claude")


# --- Changing it ---------------------------------------------------------------------------

def _call(app: App, *args: str, stdin: str | None = None) -> None:
    program = app.program() if app.program else None
    if not program:
        raise ConfigError(f"{app.name} was not found on this computer.")
    try:
        done = subprocess.run(
            [program, "mcp", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, cwd=Path.home(), **({"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}),
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise ConfigError(f"{app.name} could not be changed: {e}") from e
    if done.returncode:
        raise ConfigError(f"{app.name} could not be changed: {(done.stderr.strip() or done.stdout.strip())[-600:]}")


def _check_signs(app: App, args: list[str]) -> None:
    """npm starts a program through a .cmd file, and Windows reads some signs in its arguments as commands."""
    program = str(app.program() or "") if app.program else ""
    if not program.lower().endswith((".cmd", ".bat")):
        return
    if signs := sorted({c for a in args for c in str(a) if c in '&|<>^%!"\r\n'}):
        raise ConfigError(
            f"{app.name} can't be changed from here, because a path or a setting contains {' '.join(repr(c) for c in signs)}. "
            "`parlens init` prints what to add by hand."
        )


def _backup(file: Path) -> Path:
    copy = file.with_name(file.name + ".parlens-bak")
    if file.is_file():
        shutil.copy2(file, copy)
    return copy


def _change_json(file: Path, name: str, entry: dict[str, Any] | None) -> None:
    file = file.resolve()  # a link stays a link
    data = _read(file)
    servers = dict(data.get("mcpServers") or {})
    if entry is None:
        servers.pop(name, None)
    else:
        servers[name] = entry
    _backup(file)
    write_config_file(file, {**data, "mcpServers": servers})


def _toml_lines(options: dict[str, Any], line_end: str = "\n") -> str | None:
    """The options as lines of a TOML table; None if they can't be written that simply."""
    try:
        lines = "".join(f"{key} = {json.dumps(value, ensure_ascii=False)}{line_end}" for key, value in options.items())
        return lines if tomllib.loads(lines) == options else None
    except (TypeError, ValueError):
        return None


def _codex_options(name: str, options: dict[str, Any]) -> None:
    """Set what `codex mcp add` has no option for. The rest of the file, comments too, stays."""
    file = _codex_file().resolve()
    text = file.read_bytes().decode("utf-8")
    mark, text = text[:text.startswith("\ufeff")], text.removeprefix("\ufeff")  # some Windows editors put it there
    lines = _toml_lines(options, "\r\n" if "\r\n" in text else "\n") or ""
    new, count = re.subn(rf"(?m)^\[mcp_servers\.\"?{re.escape(name)}\"?\][^\n]*\n", lambda m: m.group() + lines, text)
    try:
        wanted = tomllib.loads(text)
        wanted["mcp_servers"][name].update(options)
        right = count == 1 and tomllib.loads(new) == wanted
    except (ValueError, KeyError):
        right = False
    if not right:
        raise ConfigError(f"Add this to [mcp_servers.{name}] in {file} yourself:\n{lines}")
    tmp = file.with_name(file.name + ".parlens-tmp")
    tmp.touch()
    shutil.copymode(file, tmp)  # it may hold keys
    tmp.write_bytes((mark + new).encode("utf-8"))
    os.replace(tmp, file)


def _replace_in_claude(app: App, file: Path, name: str, entry: dict[str, Any], old: dict[str, Any]) -> None:
    """Claude Code refuses a name that is taken, so the old entry has to go first."""

    def put(what: dict[str, Any]) -> None:
        try:
            _call(app, "add-json", "-s", "user", name, "-", stdin=json.dumps(what))
        except ConfigError:  # an older version, or inside a session of Claude Code, which refuses stdin there
            env = [a for k, v in (what.get("env") or {}).items() for a in ("-e", f"{k}={v}")]
            _call(app, "add", "-s", "user", name, *env, "--", str(what["command"]), *map(str, what.get("args") or []))

    saved = _backup(file)
    _call(app, "remove", "-s", "user", name)
    try:
        put({**old, **entry})
    except ConfigError as e:
        try:
            put(old)
        except ConfigError:
            raise ConfigError(f"{e}\nThe old entry could not be put back either. It is in mcpServers in {saved}") from e
        raise
    if lost := old.keys() - _servers(app, file).get(name, {}).keys():
        print(f"{app.name}: these settings of the entry were not kept: {', '.join(sorted(lost))}")


def _add(app: App, file: Path, name: str, entry: dict[str, Any], old: dict[str, Any] | None = None) -> None:
    env = [f"{k}={v}" for k, v in (entry.get("env") or {}).items()]
    start = ["--", entry["command"], *entry["args"]]
    if app.program:
        old_env = [f"{k}={v}" for k, v in ((old or {}).get("env") or {}).items()] if app.id == "claude" else []
        _check_signs(app, [*env, *old_env, *start])
    if app.id == "claude" and old:
        _replace_in_claude(app, file, name, entry, old)
    elif app.id == "claude":
        _call(app, "add", "-s", "user", name, *(a for e in env for a in ("-e", e)), *start)
    elif app.id == "codex":
        kept = {k: v for k, v in (old or {}).items() if k not in ("command", "args", "env")}
        if _toml_lines(kept) is None or any(isinstance(v, dict) for v in kept.values()):
            raise ConfigError(f"Its entry in {file} has settings of its own; change `command` there to:\n{json.dumps(entry['command'])}")
        _backup(file)
        _call(app, "add", name, *(a for e in env for a in ("--env", e)), *start)
        _codex_options(name, {"tool_timeout_sec": CODEX_TOOL_TIMEOUT_S, **kept})
    elif app.id == "agy" and not old:  # it would drop what else an old entry has
        _backup(file)
        _call(app, "add", *(a for e in env for a in ("--env", e)), name, *start)
    else:
        _change_json(file, name, {**(old or {}), **entry})


def _remove(app: App, file: Path, name: str) -> None:
    if app.program:
        _call(app, "remove", *(["-s", "user"] if app.id == "claude" else []), name)
    else:
        _change_json(file, name, None)


# --- The command ---------------------------------------------------------------------------

def ask(question: str, default: bool = True) -> bool:
    try:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    except EOFError:  # nobody is there to answer
        print()
        return False
    return answer in ("y", "yes") if answer else default


def _same_program(a: Any, b: Any) -> bool:
    return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))


def _entry_for(app: App, entry: dict[str, Any]) -> dict[str, Any]:
    from .cli import path_for_apps

    # Apps started from the menu may miss an agent without this terminal's PATH.
    path = None if app.program else path_for_apps()
    return {**entry, "env": {**entry.get("env", {}), "PATH": path}} if path else entry


def connect(app: App, entry: dict[str, Any], sure: bool = False, file: Path | None = None, commands: bool = False) -> bool:
    """Add Parlens to one app; whether it has Parlens afterwards. `sure`: don't ask. `commands`:
    the app will get the ready commands as well, so name them in the question."""
    file = file or app.file()
    if file is None or not (app.found() or file.parent.is_dir()):
        raise ConfigError(f"{app.name} was not found on this computer.")
    if there := connected_as(app, file):
        name, old = there
        label = f"{app.name} already has Parlens" + (f" (as `{name}`)" if name != NAME else "")
        if _same_program(old.get("command"), entry["command"]):
            if app.id == "codex" and "tool_timeout_sec" not in old:
                _backup(file)
                _codex_options(name, {"tool_timeout_sec": CODEX_TOOL_TIMEOUT_S})
            print(f"{label}. Nothing to do.")
            return True
        print(f"{label}, but from another installation:\n  now: {old.get('command')}\n  new: {entry['command']}")
        if not sure and not ask("Use the new one? The other settings of the entry stay.", default=False):
            print("Left as it is.")
            return True
        # Only the program changes: PARLENS_CONFIG and whatever else was set there stays.
        entry = {"command": entry["command"], "args": ["-m", "parlens"], **({"env": old["env"]} if old.get("env") else {})}
        _add(app, file, name, entry, old)
    else:
        if NAME in _servers(app, file):
            raise ConfigError(f"{app.name} has an entry named `{NAME}` that doesn't start Parlens. Rename or remove it first: {file}")
        if not sure:
            print(f"{app.name}: adds `{NAME}` to {file}\n  it starts: {entry['command']} -m parlens")
            if commands:
                print(f"  and the commands {COMMAND_NAMES} to {commands_folder()}")
            if not ask("Go on?"):
                print("Left as it is.")
                return False
        _add(app, file, NAME, _entry_for(app, entry))
    print(f"{app.name}: Parlens is added. {app.restart}")
    if app.id == "claude-desktop":
        print(f"  Changed: {file}")
        print("  If Parlens doesn't appear there, Settings > Developer > Edit Config shows the file the app uses; add it with --file.")
    return True


def disconnect(app: App, sure: bool = False, file: Path | None = None) -> None:
    file = file or app.file()
    there = connected_as(app, file) if file else None
    if not (file and there):
        print(f"{app.name} doesn't have Parlens.")
        return
    name = there[0]
    if not sure and not ask(f"Remove `{name}` from {app.name}?"):
        print("Left as it is.")
        return
    _remove(app, file, name)
    print(f"{app.name}: Parlens is removed. {app.restart}")


def _sync_commands(sure: bool) -> bool:
    """Give Claude the ready commands or renew them; False if that failed."""
    state = commands_state()
    if state == "current" or (state == "none" and not sure and not ask(f"Add the commands {COMMAND_NAMES} to Claude?")):
        return True
    try:
        write_commands()
    except OSError as e:
        print(f"The ready commands could not be written to {commands_folder()}: {e}")
        return False
    print(f"The commands {COMMAND_NAMES} are {'added' if state == 'none' else 'up to date again'}. Start a new Claude session to see them.")
    return True


def _drop_commands(files: dict[str, Path | None]) -> bool:
    """Take the ready commands away once no Claude app has Parlens; False if that failed."""
    if commands_state() == "none":
        return True
    try:
        for app_id in CLAUDE_APPS:
            if connected_as(APPS[app_id], files.get(app_id)):
                print(f"The commands {COMMAND_NAMES} stay, {APPS[app_id].name} uses them.")
                return True
    except ConfigError as e:
        print(f"The commands {COMMAND_NAMES} stay, because it isn't clear whether {APPS[app_id].name} still uses them: {e}")
        return True
    try:
        remove_commands()
    except OSError as e:
        print(f"The ready commands could not be removed from {commands_folder()}: {e}")
        return False
    print(f"The commands {COMMAND_NAMES} are removed.")
    return True


def _state(app: App) -> str:
    try:
        there = connected_as(app)
    except ConfigError as e:
        return str(e)
    return "not connected" if not there else "connected" + (f" as `{there[0]}`" if there[0] != NAME else "")


def _named(ids: list[str]) -> list[App]:
    ids = [OLD_IDS.get(i, i) for i in ids]
    if unknown := [i for i in ids if i not in APPS]:
        raise ConfigError(f"Not known: {', '.join(unknown)}. Choose from: {', '.join(APPS)}.")
    return [APPS[i] for i in dict.fromkeys(ids)]


def _choose(remove: bool, commands: bool) -> list[App] | None:
    """The apps to change; None if the user wants none."""
    found = [app for app in APPS.values() if app.found()]
    if not found:
        print(f"None of these apps was found: {', '.join(a.name for a in APPS.values())}.")
        return []
    states = {app.id: _state(app) for app in found}
    for app in found:
        print(f"  {app.id:<15} {app.name}: {states[app.id]}")
    open_ = [a.id for a in found if states[a.id].startswith("connected" if remove else "not connected")]
    if not open_:
        print("Nothing to do.")
        return []
    if commands and not remove and not {*CLAUDE_APPS}.isdisjoint(open_):
        print(f"Claude also gets the commands {COMMAND_NAMES}.")
    try:
        answer = input(f"{'Remove Parlens from' if remove else 'Add Parlens to'} which ones? [{' '.join(open_)}]: ")
    except EOFError:
        print()
        return None
    chosen = re.split(r"[\s,]+", answer.strip().lower()) if answer.strip() else open_
    if chosen in (["n"], ["no"], ["none"]):
        return None
    return _named(chosen)


def connect_command(
    ids: list[str], remove: bool = False, sure: bool = False, file: str | None = None, commands: bool = True
) -> int:
    named = _named(ids)
    path = Path(file).expanduser() if file else None
    if path and (len(named) != 1 or named[0].program):
        raise ConfigError("--file goes with one app: claude-desktop or grok-build.")
    config = find_config_file()
    if not remove and config is None:
        from .terminal import own_command

        print(f"Parlens isn't set up yet. Run this first: {own_command('init')}")
        return 1
    apps = named or _choose(remove, commands)
    if apps is None:
        return 0
    failed = False
    had = {app.id for app in APPS.values() if app.id in CLAUDE_APPS and _has_parlens(app, path if app in named else None)}
    for app in apps:
        try:
            if remove:
                disconnect(app, sure or not ids, path)
            else:
                connect(app, new_entry(config), sure or not ids, path, commands and app.id in CLAUDE_APPS)
        except (ConfigError, OSError) as e:
            print(f"{app.name}: {e}" if app.name not in str(e) else str(e))
            failed = True
    claude = [app for app in (apps if remove else named or APPS.values()) if app.id in CLAUDE_APPS]
    if remove and claude:
        failed |= not _drop_commands({app.id: path for app in named})
    elif commands and (having := {app.id for app in claude if _has_parlens(app, path)}):
        # Whoever just added Parlens has seen the commands in that question.
        failed |= not _sync_commands(sure or bool(having - had))
    return int(failed)


def offer(config: Path) -> bool:
    """At the end of `parlens init`: whether Parlens was added to all apps that were found."""
    apps, done = [], True
    for app in APPS.values():
        try:
            if app.found() and not connected_as(app):
                apps.append(app)
        except ConfigError as e:  # the others can still be added
            print(f"{app.name}: {e}")
            done = False
    if not apps:
        return False
    names = [a.name for a in apps]
    listed = " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))
    claude = [app for app in apps if app.id in CLAUDE_APPS]
    if not ask(f"Add Parlens to {listed}?" + (f" Claude also gets the commands {COMMAND_NAMES}." if claude else "")):
        return False
    for app in apps:
        try:
            connect(app, new_entry(config), sure=True)
        except (ConfigError, OSError) as e:
            print(f"{app.name}: {e}")
            done = False
    if any(_has_parlens(app) for app in claude):
        _sync_commands(sure=True)
    return done
