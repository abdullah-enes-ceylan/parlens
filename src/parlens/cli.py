"""Command-line interface for parlens (serve, service, viewer, init, doctor)."""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import (
    ConfigError,
    default_config_home,
    env,
    find_config_file,
    load_config,
    others_can_open,
    read_config_file,
    write_config_file,
)


def _cmd_allow(args: argparse.Namespace) -> int:
    """List, add or remove allowed folders. Deliberately only a command, never an MCP tool:
    an agent must not be able to widen its own access."""
    if args.config:
        path = Path(args.config).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"Config file not found: {path}")
    else:
        path = find_config_file() or (default_config_home() / "config.json")
    data = read_config_file(path) if path.is_file() else {}
    roots = [str(r) for r in data.get("allowed_roots") or []]

    changed = False
    for raw in args.folders:
        folder = Path(raw).expanduser().resolve()
        same = [r for r in roots if Path(r).expanduser().resolve() == folder]
        if args.remove:
            if not same:
                print(f"Not in the list: {folder}")
                return 2
            roots = [r for r in roots if r not in same]
        elif not folder.is_dir():
            print(f"Folder not found: {folder}")
            return 2
        elif same:
            continue
        else:
            roots.append(str(folder))
            if Path.home().resolve().is_relative_to(folder):
                print(f"Note: {folder} contains your whole home folder, including private files.")
        changed = True
    if changed:
        data["allowed_roots"] = roots
        write_config_file(path, data)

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


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.output).expanduser() if args.output else (default_config_home() / "config.json")
    is_default = target.resolve() == (default_config_home() / "config.json").resolve()
    target = target.resolve()

    print(f"parlens v{__version__} setup")
    print("-" * 40)

    default_roots = [str(Path.home() / "Projects"), str(Path.home() / "Desktop")]
    existing_defaults = [r for r in default_roots if Path(r).is_dir()] or [str(Path.cwd())]

    if args.non_interactive:
        roots = args.roots or existing_defaults
        enable_npm = not args.no_npm
        port = args.port
    else:
        raw_roots = input(f"Allowed root folders (comma-separated) [{', '.join(existing_defaults)}]: ").strip()
        roots = [r.strip() for r in raw_roots.split(",") if r.strip()] if raw_roots else existing_defaults
        npm_ans = input("Enable optional npm tools (install/build/test/dev/preview)? [Y/n]: ").strip().lower()
        enable_npm = npm_ans not in {"n", "no"}
        port_raw = input(f"Live viewer port [{args.port}]: ").strip()
        port = int(port_raw) if port_raw.isdigit() else args.port

    # Absolute: a relative folder would mean another place wherever Parlens is started.
    roots = [str(Path(r).expanduser().resolve()) for r in roots]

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

    python_exe = sys.executable
    entry: dict[str, Any] = {"command": python_exe, "args": ["-m", "parlens"]}
    if not is_default:  # Parlens only finds the default path by itself
        entry["env"] = {"PARLENS_CONFIG": str(target)}
    snippet = {"mcpServers": {"parlens": entry}}
    print("\nClaude Desktop / MCP client config snippet:")
    print(json.dumps(snippet, indent=2))
    print("\nClaude Code quick add:")
    env_arg = "" if is_default else f'-e PARLENS_CONFIG="{target}" '
    print(f'  claude mcp add -s user parlens {env_arg}-- "{python_exe}" -m parlens')
    return 0


def _cmd_doctor(_args: argparse.Namespace) -> int:
    cfg = load_config()
    ok = True
    print(f"parlens v{__version__} doctor")
    print("-" * 40)
    print(f"Python        : {sys.version.split()[0]} ({sys.executable})")
    print(f"Config file   : {cfg.config_file or '(defaults / env)'}")
    print(f"Log directory : {cfg.log_dir}")
    if others_can_open(cfg.log_dir):
        print(f"                Other users of this computer can open it. To prevent that: chmod 700 {shlex.quote(str(cfg.log_dir))}")

    if cfg.agy_path and Path(cfg.agy_path).is_file():
        print(f"agy CLI       : OK ({cfg.agy_path})")
    else:
        print("agy CLI       : MISSING (install Antigravity CLI or set agy_path in config.json)")
        ok = False

    if cfg.allowed_roots:
        print(f"Allowed roots : OK ({len(cfg.allowed_roots)} directories)")
        for r in cfg.allowed_roots:
            print(f"                - {r}")
    else:
        print("Allowed roots : MISSING (no existing directories configured)")
        ok = False

    npm_path = shutil.which("npm")
    npm_status = f"OK ({npm_path})" if npm_path else "not found"
    print(f"npm tools     : {'enabled' if cfg.enable_npm_tools else 'disabled'} ({npm_status})")

    from .service import ServiceClient

    client = ServiceClient(cfg)
    health = client.health()
    if health and health.get("service"):
        print(f"Parlens service: RUNNING at {client.base} (rooms + live viewer)")
    elif health:
        print(f"Parlens service: not running; a bridge's fallback viewer answers at {client.base} (no rooms)")
    else:
        print(f"Parlens service: not running (configured for {client.base}); start it with `parlens service start --open` (or Parlens-Service.bat on Windows)")

    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="parlens",
        description="Transparent, cross-platform MCP bridge for Google Antigravity CLI (agy) with live web viewer.",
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

    p_viewer = sub.add_parser("viewer", help="Run the Parlens service in this console (same as `service run`).")
    p_viewer.add_argument("--open", action="store_true", help="Open the viewer in the default browser.")
    p_viewer.add_argument("--host", default=None, help="Bind host (default from config: 127.0.0.1).")
    p_viewer.add_argument("--port", type=int, default=None, help="Bind port (default from config: 8765).")

    p_init = sub.add_parser("init", help="Create config.json and print MCP client setup snippets.")
    p_init.add_argument("-o", "--output", default=None, help="Target path for config.json.")
    p_init.add_argument("--roots", nargs="*", help="Allowed root directories (for --non-interactive).")
    p_init.add_argument("--port", type=int, default=8765, help="Viewer port.")
    p_init.add_argument("--no-npm", action="store_true", help="Disable optional npm tools.")
    p_init.add_argument("--non-interactive", action="store_true", help="Write config without prompting.")

    p_allow = sub.add_parser("allow", help="Allow Parlens to work in a folder (without a folder: show the list).")
    p_allow.add_argument("folders", nargs="*", metavar="folder", help="Folder to allow, with everything in it.")
    p_allow.add_argument("--remove", action="store_true", help="Remove the folder from the list instead.")
    p_allow.add_argument("--config", default=None, help="Config file to change (default: the one Parlens finds).")

    sub.add_parser("doctor", help="Check environment, agy CLI, allowed roots, and viewer status.")

    args = parser.parse_args(argv)
    try:
        return _run(args, parser)
    except ConfigError as e:
        # stderr: stdout belongs to the MCP protocol when a client started us.
        print(e, file=sys.stderr)
        return 2


def _run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.command in (None, "serve"):
        from .server import run_mcp_server
        run_mcp_server()
        return 0

    if args.command == "service":
        from .service import service_command
        return service_command(args.action, open_browser=args.open, quiet=args.quiet)

    if args.command == "viewer":
        from .viewer import run_standalone_viewer
        run_standalone_viewer(open_browser=args.open, host=args.host, port=args.port)
        return 0

    if args.command == "init":
        return _cmd_init(args)

    if args.command == "allow":
        return _cmd_allow(args)

    if args.command == "doctor":
        return _cmd_doctor(args)

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
