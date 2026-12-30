"""Files of a project that start programs, and whether the user trusts the project.

agy runs the hooks and MCP servers that a project brings along as soon as it opens the folder:
in plan mode too, and in print mode also in a folder the user never trusted (seen with agy
1.6.4). Nothing turns that off, so agy isn't started there. `claude -p` runs a project's hooks
without asking as well, but can leave the project's settings out. Codex runs neither. What the
project's git settings can start is in git_programs.py.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Iterator

from .config import BridgeConfig, ConfigError, find_config_file, read_config_file
from .git_programs import git_programs

log = logging.getLogger("parlens.trust")

# Where agy looks, in the folder and above it up to the root of the repository.
AGY_FOLDERS = (".agents", ".agent", "_agents", "_agent")
AGY_FILES = ("hooks.json", "mcp_config.json", "plugins.json", "plugins")
REPOSITORY_SIGNS = (".git", ".hg", ".jj", ".svn")


def _up_to_root(folder: Path) -> list[Path]:
    """The folder and those above it in the same repository; only itself if there is none."""
    chain = [folder, *folder.parents]
    for i, place in enumerate(chain):
        if any((place / sign).exists() for sign in REPOSITORY_SIGNS):
            chain = chain[: i + 1]
            break
    else:
        chain = [folder]
    return [place for place in chain if place != Path.home()]  # what lies there is the user's own


def agy_programs(folder: Path) -> list[Path]:
    """Files with which agy would start programs of the project."""
    found = [place / name / file for place in _up_to_root(folder) for name in AGY_FOLDERS for file in AGY_FILES]
    return [path for path in found if path.exists()]


def claude_settings(folder: Path) -> list[Path]:
    """Folders with settings, hooks, skills or agents for Claude Code."""
    return [place / ".claude" for place in _up_to_root(folder) if (place / ".claude").is_dir()]


def too_broad(folder: Path) -> bool:
    """The home folder or one above it: trusting that says nothing about a single project."""
    return Path.home().resolve().is_relative_to(folder)


def _trusts(trusted: Iterator[Any], paths: list[Path]) -> bool:
    folders = []
    for value in trusted:
        if isinstance(value, str) and value.strip():
            try:
                folder = Path(value).expanduser().resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if not too_broad(folder):
                folders.append(folder)
    return all(any(path.is_relative_to(folder) for folder in folders) for path in paths)


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _by_parlens(config: BridgeConfig) -> Iterator[Any]:
    """`parlens trust`; read each time, so that it applies at once."""
    try:
        path = config.config_file or find_config_file()
        listed = read_config_file(path).get("trusted_projects") if path else None
    except (ConfigError, OSError) as e:
        log.warning("trusted projects could not be read: %s", e)
        listed = None
    yield from listed if isinstance(listed, list) else []


def _by_agy() -> Iterator[Any]:
    listed = _json(Path.home() / ".gemini" / "antigravity-cli" / "settings.json").get("trustedWorkspaces")
    yield from listed if isinstance(listed, list) else []


def _by_claude() -> Iterator[Any]:
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home())
    projects = _json(base / ".claude.json").get("projects")
    for folder, data in projects.items() if isinstance(projects, dict) else ():
        if isinstance(data, dict) and data.get("hasTrustDialogAccepted") is True:
            yield folder


def unknown_agy_programs(folder: Path, config: BridgeConfig) -> list[Path]:
    """The files that keep agy from being started here."""
    found = agy_programs(folder)
    return [] if not found or _trusts(_by_parlens(config), found) or _trusts(_by_agy(), found) else found


def unknown_git_programs(folder: Path, config: BridgeConfig, agent: str) -> tuple[Path, list[str]]:
    """Where the project begins, and what in its git settings keeps `agent` from being started here."""
    root, found = git_programs(folder)
    trusted = found and (_trusts(_by_parlens(config), [root]) or (agent == "claude" and _trusts(_by_claude(), [root])))
    return root, [] if trusted else found


def unknown_claude_settings(folder: Path, config: BridgeConfig) -> list[Path]:
    """The project's settings that Claude has to leave out."""
    found = claude_settings(folder)
    return [] if not found or _trusts(_by_parlens(config), found) or _trusts(_by_claude(), found) else found
