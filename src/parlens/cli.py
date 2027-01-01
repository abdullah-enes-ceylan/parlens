"""Command-line interface for parlens (serve, service, viewer, shortcut, autostart, init, allow, doctor)."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import __version__
from .config import (
    KNOWN_AGENTS,
    OPEN_VIEWER_TEXT,
    BridgeConfig,
    ConfigError,
    default_config_home,
    env,
    find_config_file,
    find_program,
    is_port,
    load_config,
    only_this_computer,
    others_can_open,
    read_config_file,
    write_config_file,
)
from .filelock import file_lock
from .terminal import own_command

DEFAULT_PORT = BridgeConfig.viewer_port


def _note_if_home(folder: Path) -> None:
    if Path.home().resolve().is_relative_to(folder):
        print(f"Note: {folder} contains your whole home folder, including private files.")


def _linux_desktop() -> Path | None:
    """The desktop folder under its own name (~/Masaüstü on a Turkish Ubuntu), if the system says it."""
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    try:
        text = (config / "user-dirs.dirs").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    found = re.search(r'^XDG_DESKTOP_DIR="(\$HOME)?/(.*)"\s*$', text, re.M)
    return (Path.home() if found[1] else Path("/")) / found[2] if found else None


def _proposed_roots() -> list[str]:
    """Folders `parlens init` offers: never the home folder or one above it."""
    desktop = _linux_desktop() if sys.platform.startswith("linux") else None
    usual = [Path.home() / "Projects", Path.home() / "Desktop", *([desktop] if desktop else [])]
    home = Path.home().resolve()

    def usable(folders: list[Path]) -> list[str]:
        found = [f.resolve() for f in folders if f.is_dir()]
        return [str(f) for f in dict.fromkeys(found) if not home.is_relative_to(f)]

    return usable(usual) or usable([Path.cwd()])


def _change_folders(args: argparse.Namespace, key: str, refuse: Callable[[Path], str | None]) -> tuple[Path, list[str], bool] | None:
    """Add folders to a list in the config or remove them. (the config, the list, whether it changed);
    None if that isn't possible. Deliberately only a command, never an MCP tool: an agent must not
    be able to widen its own access."""
    if args.config:
        path = Path(args.config).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"Config file not found: {path}")
    else:
        path = find_config_file() or (default_config_home() / "config.json")
    if not args.folders:
        data = read_config_file(path) if path.is_file() else {}
        return path, [str(r) for r in data.get(key) or []], False
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_name(f"{path.name}.lock")):  # another such command may run right now
        return _change_list(args, path, key, refuse)


def _change_list(
    args: argparse.Namespace, path: Path, key: str, refuse: Callable[[Path], str | None],
) -> tuple[Path, list[str], bool] | None:
    data = read_config_file(path) if path.is_file() else {}
    roots = [str(r) for r in data.get(key) or []]

    changed = False
    for raw in args.folders:
        folder = Path(raw).expanduser().resolve()
        same = [r for r in roots if Path(r).expanduser().resolve() == folder]
        if args.remove:
            if not same:
                print(f"Not in the list: {folder}")
                return None
            roots = [r for r in roots if r not in same]
        elif not folder.is_dir():
            print(f"Folder not found: {folder}")
            return None
        elif same:
            continue
        elif problem := refuse(folder):
            print(problem)
            return None
        else:
            roots.append(str(folder))
        changed = True
    if changed:
        data[key] = roots
        write_config_file(path, data)
    return path, roots, changed


def _cmd_trust(args: argparse.Namespace) -> int:
    """Projects whose own hooks, MCP servers and settings the agents may use."""
    from .project_trust import too_broad

    done = _change_folders(args, "trusted_projects", lambda folder: (
        f"{folder} is or contains your home folder. Trust single projects instead." if too_broad(folder) else None
    ))
    if done is None:
        return 2
    path, folders, changed = done
    print(f"Trusted projects in {path}:")
    for folder in folders:
        print(f"  {folder}")
    if not folders:
        print("  (none)")
    print("The agents may start the programs these projects bring along: hooks and MCP servers. Projects you trust in "
          "Antigravity or Claude Code count for that agent too.")
    if changed:
        print("Running Parlens servers use the new list from their next call.")
    return 0


def _cmd_allow(args: argparse.Namespace) -> int:
    """List, add or remove allowed folders."""
    done = _change_folders(args, "allowed_roots", lambda folder: _note_if_home(folder))
    if done is None:
        return 2
    path, roots, changed = done
    print(f"Allowed folders in {path}:")
    for r in roots:
        print(f"  {r}" + ("" if Path(r).expanduser().is_dir() else "   (not found)"))
    if not roots:
        print("  (none: only the folder Parlens is started in, never the whole home folder)")
    if changed:
        print("Running Parlens servers use the new list from their next call.")
    if env("ALLOWED_ROOTS"):
        print("Note: PARLENS_ALLOWED_ROOTS is set here and overrides this list.")
    return 0


def _wants_shortcut() -> bool:
    from .shortcut import menu_to_offer

    menu = menu_to_offer()
    if menu is None:
        return False
    try:
        return input(f"Add Parlens to your {menu}? [Y/n]: ").strip().lower() not in {"n", "no"}
    except EOFError:  # a script that answers only the questions of older versions
        print()
        return False


def _port_for(wanted: Any) -> int:
    """For the viewer: the port from before or the usual one, or the next free one if another program has it."""
    from .service import ServiceClient, free_port

    port = wanted if is_port(wanted) else DEFAULT_PORT
    free = free_port("127.0.0.1", port)
    if free in (port, None) or ServiceClient(BridgeConfig(), host="127.0.0.1", port=port).health() is not None:  # Parlens itself
        return port
    print(f"Port {port} is in use by another program, so Parlens uses {free}.")
    return free


def _cmd_init(args: argparse.Namespace) -> int:
    if args.port is not None and not 1 <= args.port <= 65535:
        raise ConfigError(f"--port must be between 1 and 65535, not {args.port}.")
    target = Path(args.output).expanduser() if args.output else (default_config_home() / "config.json")
    is_default = target.resolve() == (default_config_home() / "config.json").resolve()
    target = target.resolve()

    print(f"parlens v{__version__} setup")
    print("-" * 40)

    existing_defaults = _proposed_roots()
    try:
        before = read_config_file(target) if target.is_file() else {}
    except ConfigError:
        before = {}

    if args.non_interactive:
        roots = [r.strip() for r in args.roots if r.strip()] if args.roots is not None else existing_defaults
        add_shortcut = False
    else:
        print("In which folders may the agents work? Write one or more, with commas between them, or press Enter for")
        print("the folders below." if existing_defaults else "none: Parlens asks you as soon as an agent wants to work in one.")
        prompt = f"Folders [{', '.join(existing_defaults)}]: " if existing_defaults else "Folders: "
        raw_roots = input(prompt).strip()
        roots = [r.strip() for r in raw_roots.split(",") if r.strip()] if raw_roots else existing_defaults
        add_shortcut = _wants_shortcut()
    port = args.port if args.port is not None else _port_for(before.get("viewer_port"))
    enable_npm = not args.no_npm and str(before.get("enable_npm_tools")).lower() not in ("false", "0", "no", "off")

    # Absolute: a relative folder would mean another place wherever Parlens is started.
    resolved_roots: list[str] = []
    for raw in roots:
        folder = Path(raw).expanduser().resolve()
        if str(folder) in resolved_roots:
            continue
        resolved_roots.append(str(folder))
        _note_if_home(folder)
        if not folder.is_dir():
            print(f"Warning: {folder} does not exist (saved anyway).")
    roots = resolved_roots

    cfg = {
        "agy_path": None,
        "allowed_roots": roots,
        "default_mode": "plan",
        "default_model": None,
        "default_effort": None,
        "caller_model": None,
        "fallback_models": [],
        "blocked_model_patterns": ["argon", "orchestrator-g1-pro"],
        "quota_cooldown_s": 300,
        "default_timeout_s": 0,
        "watchdog_idle_s": 1200,
        "max_output_chars": 50000,
        "enable_npm_tools": enable_npm,
        "viewer_enabled": True,
        "viewer_host": "127.0.0.1",
        "viewer_port": port,
        "allow_agy_slash_commands": False,
        "log_dir": None,
    }
    if target.is_file():
        backup = target.with_name(target.name + ".bak")
        shutil.copyfile(target, backup)
        print(f"\nThe previous config was kept as: {backup}")
    write_config_file(target, cfg)
    print(f"\nSaved config to: {target}")
    if not roots:
        print("No folder is allowed yet; add one with `parlens allow <folder>`.")
    if add_shortcut:
        from .shortcut import shortcut_command

        os.environ["PARLENS_CONFIG"] = str(target)  # the shortcut keeps the config made here
        print()
        shortcut_command()  # says itself what went wrong; the config is saved either way

    # Parlens only finds the default path by itself
    setups = client_setup(sys.executable, None if is_default else str(target), path_for_apps())
    if args.non_interactive or not _offer_apps(target):
        print(f"\nNow add Parlens to the app you use: run `{own_command('connect')}`, or do it yourself and restart that app:")
    else:
        print("\nFor another app, add this to its MCP settings:")
        setups = [(title.rsplit(" and ", 1)[-1].capitalize(), text) for title, text in setups[-1:]]
    for title, text in setups:
        print(f"\n{title}\n\n{text}")
    print(f"\nCheck the result with: {own_command('doctor')}")
    print(f"Open the viewer with:  {own_command('service', 'start', '--open')}")
    if not shutil.which("parlens"):
        print(f"`parlens` alone is not found in this terminal; write `{own_command()}` instead of it.")
    return 0


def _offer_apps(config: Path) -> bool:
    from .connect import offer

    print()
    return offer(config)


# What an app started from the menu searches on macOS and Linux.
APP_PATH = ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


def _apps_miss(program: str) -> bool:
    """Whether a program found through this terminal's PATH may not run for a Parlens that a desktop
    app starts. Such an app doesn't read .bashrc or .zshrc, where nvm and others extend the PATH."""
    folder = Path(program).parent
    if sys.platform == "win32" or folder.as_posix() in APP_PATH:
        return False
    if folder not in (Path.home() / ".local" / "bin", Path("/opt/homebrew/bin")):  # Parlens looks there itself
        return True
    try:
        with open(program, "rb") as f:
            return f.read(2) == b"#!"  # a script needs its interpreter (node) on the PATH as well
    except OSError:
        return True


def path_for_apps() -> str | None:
    """The PATH to pass on to desktop apps, if they would miss an agent without it."""
    found = [p for name in KNOWN_AGENTS if (p := shutil.which(name))]
    return os.environ.get("PATH") if any(_apps_miss(p) for p in found) else None


def client_setup(python_exe: str, config: str | None, app_path: str | None = None) -> list[tuple[str, str]]:
    """(where it goes, what to paste) for each MCP client. `app_path`: see path_for_apps."""
    entry: dict[str, Any] = {"command": python_exe, "args": ["-m", "parlens"]}
    if config:
        entry["env"] = {"PARLENS_CONFIG": config}
    app_entry = {**entry, "env": {**entry.get("env", {}), "PATH": app_path}} if app_path else entry

    def toml(value: Any) -> str:  # JSON strings and lists of strings are valid TOML
        return json.dumps(value, ensure_ascii=False)

    codex = [
        "[mcp_servers.parlens]",
        f"command = {toml(python_exe)}",
        f"args = {toml(entry['args'])}",
        "tool_timeout_sec = 3600  # Codex stops a tool after 60 seconds by default",
    ]
    if config:
        codex.append(f"env = {{ PARLENS_CONFIG = {toml(config)} }}")
    from .terminal import terminal_line

    start = ["parlens", "--", python_exe, "-m", "parlens"]
    names = [f"PARLENS_CONFIG={config}"] if config else []
    return [
        ("Claude Code (run this in a terminal):", terminal_line(
            ["claude", "mcp", "add", "-s", "user", *start[:1], *(a for n in names for a in ("-e", n)), *start[1:]])),
        ("Codex (add to ~/.codex/config.toml):", "\n".join(codex)),
        (
            "Antigravity CLI (run this in a terminal; it lets agy hand work to the other agents):",
            terminal_line(["agy", "mcp", "add", *(a for n in names for a in ("--env", n)), *start]),
        ),
        (
            "Claude Desktop (claude_desktop_config.json), Grok Build (~/.cursor/mcp.json) and most other MCP clients:",
            json.dumps({"mcpServers": {"parlens": app_entry}}, indent=2, ensure_ascii=False),
        ),
    ]


def _check_agy(cfg: BridgeConfig) -> bool:
    if not (cfg.agy_path and Path(cfg.agy_path).is_file()):
        from .backends import discover_claude_path, discover_codex_path
        from .opencode_backend import discover_opencode_path

        if discover_claude_path(cfg.claude_path) or discover_codex_path(cfg.codex_path) or discover_opencode_path(cfg.opencode_path):
            print("agy CLI       : not found (optional when another agent is there; ask_agy and its models need it)")
            return True
        print("agy CLI       : MISSING (install Antigravity CLI or set agy_path in config.json)")
        return False
    from .runner import AgyRunner, BridgeError

    runner = AgyRunner(cfg)
    try:
        # Needs a working, signed-in agy, but uses no quota.
        if not runner.agy.list_model_entries(refresh=True):
            raise BridgeError(f"no models: {runner.agy.list_models()}")
        current = runner.agy.is_current()
    except BridgeError as e:
        print(f"agy CLI       : FOUND, BUT NOT WORKING ({cfg.agy_path})")
        print("                Run `agy` in a terminal and check that you are signed in. It said:")
        for line in str(e).strip().splitlines()[-3:]:
            print(f"                {line}")
        return False
    finally:
        runner.cleanup_all()
    print(f"agy CLI       : OK ({cfg.agy_path})")
    if not current:
        print("                This version is old; update it with `agy update`.")
    return True


def _check_claude(cfg: BridgeConfig) -> None:
    """Optional, so it never makes doctor fail."""
    from .backends import claude_turn_env, discover_claude_path

    path = discover_claude_path(cfg.claude_path)
    if not path:
        print("Claude CLI    : not found (optional: lets other agents hand work to Claude, and Claude answer in rooms)")
        return
    signed_in = True
    try:  # uses no quota; a version without this command just can't tell us
        done = subprocess.run(
            [path, "auth", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, stdin=subprocess.DEVNULL, env=claude_turn_env(),
        )
        status = json.loads(done.stdout)
        signed_in = not isinstance(status, dict) or status.get("loggedIn") is not False
    except ValueError:
        pass
    except (OSError, subprocess.SubprocessError) as e:
        print(f"Claude CLI    : FOUND, BUT NOT WORKING ({path}): {e}")
        return
    if signed_in:
        print(f"Claude CLI    : OK ({path})")
    else:
        print(f"Claude CLI    : FOUND, BUT NOT SIGNED IN ({path}); run `claude` in a terminal and sign in")
    if os.environ.get("ANTHROPIC_API_KEY"):
        print("                ANTHROPIC_API_KEY is set: Claude may bill that API account instead of your subscription.")
    if "claude" in cfg.disabled_agents:
        print("                Turned off for MCP clients (disabled_agents).")


def _check_codex(cfg: BridgeConfig) -> None:
    """Optional, so it never makes doctor fail."""
    from .backends import discover_codex_path

    path = discover_codex_path(cfg.codex_path)
    if not path:
        print("Codex CLI     : not found (optional: lets other agents hand work to Codex)")
        return
    try:  # uses no quota; a version without this command just can't tell us
        done = subprocess.run(
            [path, "login", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as e:
        print(f"Codex CLI     : FOUND, BUT NOT WORKING ({path}): {e}")
        return
    if "not logged in" in f"{done.stdout}\n{done.stderr}".lower() and not os.environ.get("CODEX_API_KEY"):
        print(f"Codex CLI     : FOUND, BUT NOT SIGNED IN ({path}); run `codex login` in a terminal")
    else:
        print(f"Codex CLI     : OK ({path})")
    if os.environ.get("CODEX_API_KEY"):  # OPENAI_API_KEY doesn't replace the ChatGPT sign-in
        print("                CODEX_API_KEY is set: Codex bills that API account instead of your ChatGPT plan.")
    if "codex" in cfg.disabled_agents:
        print("                Turned off for MCP clients (disabled_agents).")


def _check_opencode(cfg: BridgeConfig) -> None:
    """Optional, so it never makes doctor fail."""
    from .opencode_backend import FREE_MODEL_RE, OpenCodeBackend
    from .runner import AgyRunner, BridgeError

    runner = AgyRunner(cfg)
    try:
        backend = runner.backends.get("opencode")
        if not isinstance(backend, OpenCodeBackend):
            print("OpenCode CLI  : not found (optional: lets other agents hand work to the models of other providers)")
            return
        try:  # uses no quota
            backend.check_rules()
        except BridgeError as e:
            print(f"OpenCode CLI  : FOUND, BUT CAN'T BE USED ({backend.path})")
            print(f"                {e}")
            return
        print(f"OpenCode CLI  : OK ({backend.path})")
        if model := cfg.opencode_model:
            known = runner.list_cli_models("opencode")
            print(f"                It runs on {model}, unless another model is chosen.")
            if known and model.split("#")[0] not in known:
                print("                That is not among its models: see `opencode models`, or connect the provider in OpenCode (/connect).")
            if FREE_MODEL_RE.search(model):
                print("                It is a free model: its provider may learn from what it is sent. Better not for private code.")
        else:
            print("                No model is set (opencode_model), so it is only used when a request or a room chooses one.")
        if "opencode" in cfg.disabled_agents:
            print("                Turned off for MCP clients (disabled_agents).")
    finally:
        runner.cleanup_all()


def _check_service(cfg: BridgeConfig) -> None:
    from .service import ServiceClient

    if not only_this_computer(cfg.viewer_host):
        print(f"Viewer        : WARNING. {OPEN_VIEWER_TEXT.format(host=cfg.viewer_host)}")
    client = ServiceClient(cfg)
    health = client.health()
    if not health:
        print("Parlens service: not running (only needed for rooms); start it with `parlens service start --open`")
        return
    if not health.get("service"):
        print(f"Parlens service: not running; a bridge's fallback viewer answers at {client.base} (no rooms)")
        return
    print(f"Parlens service: RUNNING at {client.base} (rooms + live viewer)")
    if health.get("version") != __version__:
        print(f"                It still runs version {health.get('version')}; to update it: parlens service restart")
    if health.get("log_dir") and Path(health["log_dir"]).resolve() != cfg.log_dir.resolve():
        print(f"                It uses another log folder ({health['log_dir']}), so it doesn't show your calls.")
        print("                Start it with the same PARLENS_CONFIG as your MCP client.")


def _cmd_doctor(_args: argparse.Namespace) -> int:
    cfg = load_config()
    print(f"parlens v{__version__} doctor")
    print("-" * 40)
    print(f"Python        : {sys.version.split()[0]} ({sys.executable})")
    print(f"Config file   : {cfg.config_file or '(defaults / env)'}")
    print(f"Log directory : {cfg.log_dir}")
    if others_can_open(cfg.log_dir):
        print(f"                Other users of this computer can open it. To prevent that: chmod 700 {shlex.quote(str(cfg.log_dir))}")

    ok = _check_agy(cfg)
    _check_claude(cfg)
    _check_codex(cfg)
    _check_opencode(cfg)

    if path_for_apps():
        print("                Apps started from the menu, like Claude Desktop, may not find all of these: they don't")
        print("                have this terminal's PATH. Add it to \"env\" of their Parlens entry (see the README).")

    if cfg.allowed_roots:
        print(f"Allowed roots : OK ({len(cfg.allowed_roots)} directories)")
        for r in cfg.allowed_roots:
            print(f"                - {r}")
    else:
        print("Allowed roots : MISSING (no existing directories configured)")
        ok = False

    npm_path = find_program("npm")
    npm_status = f"OK ({npm_path})" if npm_path else "not found"
    print(f"npm tools     : {'enabled' if cfg.enable_npm_tools else 'disabled'} ({npm_status})")

    _check_service(cfg)
    from .autostart import is_on
    print(f"Autostart     : {'on (parlens autostart --remove turns it off)' if is_on() else 'off (parlens autostart turns it on)'}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="parlens",
        description="Lets Claude, Codex, Antigravity and OpenCode hand work to each other, and shows every step in a live viewer.",
    )
    parser.add_argument("--version", action="version", version=f"parlens {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="Run the MCP stdio server (default when no subcommand is given).")

    p_service = sub.add_parser(
        "service",
        help="The Parlens service (live viewer + shared rooms), independent of your MCP client.",
    )
    p_service.add_argument(
        "action", choices=["start", "stop", "restart", "status", "run"],
        help="start/stop/restart it in the background, show its status, or run it in this console.",
    )
    p_service.add_argument("--open", action="store_true", help="Open the viewer in the browser.")
    p_service.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    p_service.add_argument("--notify", action="store_true", help=argparse.SUPPRESS)  # show a failure on the desktop
    p_service.add_argument("--config", default=None, help=argparse.SUPPRESS)  # as PARLENS_CONFIG

    p_viewer = sub.add_parser("viewer", help="Run the Parlens service in this console (same as `service run`).")
    p_viewer.add_argument("--open", action="store_true", help="Open the viewer in the default browser.")
    p_viewer.add_argument("--host", default=None, help="Bind host (default from config: 127.0.0.1).")
    p_viewer.add_argument("--port", type=int, default=None, help="Bind port (default from config: 8765).")

    p_shortcut = sub.add_parser("shortcut", help="Add Parlens to the Start menu (Windows), Applications (macOS) or application menu (Linux).")
    p_shortcut.add_argument("--remove", action="store_true", help="Remove it from the menu instead.")

    from .connect import APPS

    p_connect = sub.add_parser("connect", help="Add Parlens to an app: Claude Code, Claude Desktop, Codex, Grok Build or Antigravity CLI.")
    p_connect.add_argument("apps", nargs="*", metavar="app", help=f"{', '.join(APPS)} (default: ask).")
    p_connect.add_argument("--remove", action="store_true", help="Remove Parlens from the app instead.")
    p_connect.add_argument("-y", "--yes", action="store_true", help="Don't ask.")
    p_connect.add_argument("--no-commands", action="store_true", help="Don't add the ready commands (/parlens:review-plan ...) to Claude.")
    p_connect.add_argument("--file", default=None, help="Config file to change (claude-desktop and grok-build).")

    p_autostart = sub.add_parser("autostart", help="Start the Parlens service when you log in.")
    p_autostart.add_argument("--remove", action="store_true", help="Turn it off again.")

    p_init = sub.add_parser("init", help="Create config.json and print MCP client setup snippets.")
    p_init.add_argument("-o", "--output", default=None, help="Target path for config.json.")
    p_init.add_argument("--roots", nargs="*", help="Allowed root directories (for --non-interactive).")
    p_init.add_argument("--port", type=int, default=None, help=f"Viewer port (default: {DEFAULT_PORT}, or the next free one).")
    p_init.add_argument("--no-npm", action="store_true", help="Disable optional npm tools.")
    p_init.add_argument("--non-interactive", action="store_true", help="Write config without prompting.")

    p_allow = sub.add_parser("allow", help="Allow Parlens to work in a folder (without a folder: show the list).")
    p_allow.add_argument("folders", nargs="*", metavar="folder", help="Folder to allow, with everything in it.")
    p_allow.add_argument("--remove", action="store_true", help="Remove the folder from the list instead.")
    p_allow.add_argument("--config", default=None, help="Config file to change (default: the one Parlens finds).")

    p_trust = sub.add_parser("trust", help="Trust a project whose own files start programs, such as hooks (without a folder: show the list).")
    p_trust.add_argument("folders", nargs="*", metavar="folder", help="The project's folder.")
    p_trust.add_argument("--remove", action="store_true", help="Remove the project from the list instead.")
    p_trust.add_argument("--config", default=None, help="Config file to change (default: the one Parlens finds).")

    p_update = sub.add_parser("update", help="Install the newest version of Parlens and restart its service.")
    p_update.add_argument("--now", action="store_true", help="Also while agents are working: those of the Parlens service are stopped.")
    p_update.add_argument("--for-page", action="store_true", help=argparse.SUPPRESS)  # started by the viewer

    sub.add_parser("doctor", help="Check environment, agy CLI, allowed roots, and viewer status.")

    args = parser.parse_args(argv)
    try:
        return _run(args, parser)
    except ConfigError as e:
        # stderr: stdout belongs to the MCP protocol when a client started us.
        print(e, file=sys.stderr)
        return 2


def _with_notice(command: Callable[[], int]) -> int:
    """Runs a command nobody watches in a terminal; if it fails, what it says appears on the desktop."""
    from .notice import show_notice

    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = command()
        text = out.getvalue().strip()
    except ConfigError as e:
        rc, text = 2, str(e)
    except Exception as e:
        rc, text = 1, f"{type(e).__name__}: {e}"
    print(text)
    if rc:
        show_notice("Parlens could not start", text)
    return rc


def _run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.command in (None, "serve"):
        from .server import run_mcp_server
        run_mcp_server()
        return 0

    if args.command == "service":
        from .service import service_command
        if args.config:
            os.environ["PARLENS_CONFIG"] = args.config
        if args.notify:
            return _with_notice(lambda: service_command(args.action, open_browser=args.open, quiet=args.quiet))
        return service_command(args.action, open_browser=args.open, quiet=args.quiet)

    if args.command == "viewer":
        from .viewer import run_standalone_viewer
        run_standalone_viewer(open_browser=args.open, host=args.host, port=args.port)
        return 0

    if args.command == "shortcut":
        from .shortcut import shortcut_command
        return shortcut_command(remove=args.remove)

    if args.command == "connect":
        from .connect import connect_command
        return connect_command(args.apps, remove=args.remove, sure=args.yes, file=args.file, commands=not args.no_commands)

    if args.command == "autostart":
        from .autostart import autostart_command
        return autostart_command(remove=args.remove)

    if args.command == "init":
        return _cmd_init(args)

    if args.command == "allow":
        return _cmd_allow(args)

    if args.command == "trust":
        return _cmd_trust(args)

    if args.command == "update":
        from .updates import update_command
        return update_command(now=args.now, for_page=args.for_page)

    if args.command == "doctor":
        return _cmd_doctor(args)

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
