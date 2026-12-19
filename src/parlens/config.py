"""Cross-platform configuration loader for Parlens."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"

# Environment variable prefixes, newest first. The project was renamed
# agy-bridge -> agy-lens -> Parlens; the old prefixes keep working.
ENV_PREFIXES = ("PARLENS_", "AGY_LENS_", "AGY_BRIDGE_")


def env(name: str) -> str | None:
    """Return the first set value of PARLENS_<name>, AGY_LENS_<name>, AGY_BRIDGE_<name>."""
    for prefix in ENV_PREFIXES:
        val = os.environ.get(prefix + name)
        if val is not None:
            return val
    return None


def _repo_root() -> Path | None:
    """Return the repository root when running from a source checkout."""
    here = Path(__file__).resolve()
    # src/parlens/config.py -> parents[2] is repo root
    candidate = here.parents[2]
    if (candidate / "pyproject.toml").is_file():
        return candidate
    return None


def default_config_home() -> Path:
    """~/.parlens, or the legacy ~/.agy-lens when only that one exists (keeps old config and logs)."""
    home = Path.home() / ".parlens"
    legacy = Path.home() / ".agy-lens"
    if not home.exists() and legacy.is_dir():
        return legacy
    return home


def discover_agy_path(configured: str | None = None) -> str | None:
    """Locate the Antigravity CLI (`agy`) binary across Windows, macOS, and Linux."""
    if configured:
        expanded = Path(configured).expanduser()
        if expanded.is_file():
            return str(expanded)
        found = shutil.which(configured)
        if found:
            return found

    found = shutil.which("agy")
    if found:
        return found

    candidates: list[Path] = []
    if IS_WINDOWS:
        local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        candidates.extend([
            local_app / "agy" / "bin" / "agy.exe",
            Path.home() / ".agy" / "bin" / "agy.exe",
        ])
    else:
        candidates.extend([
            Path.home() / ".local" / "bin" / "agy",
            Path.home() / ".agy" / "bin" / "agy",
            Path("/usr/local/bin/agy"),
            Path("/opt/homebrew/bin/agy"),
        ])

    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def find_config_file() -> Path | None:
    """Find config.json by priority: env var -> cwd -> repo root -> ~/.parlens (or legacy ~/.agy-lens)."""
    env_path = env("CONFIG")
    if env_path:
        p = Path(env_path).expanduser()
        if p.is_file():
            return p

    candidates = [Path.cwd() / "config.json"]
    root = _repo_root()
    if root is not None:
        candidates.append(root / "config.json")
    candidates.append(default_config_home() / "config.json")

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _parse_bool(val: str | bool | None, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv(val: str | None) -> list[str]:
    if not val:
        return []
    return [item.strip() for item in val.split(",") if item.strip()]


@dataclass
class BridgeConfig:
    agy_path: str | None = None
    claude_path: str | None = None
    allowed_roots: list[Path] = field(default_factory=list)
    default_mode: str = "plan"
    default_model: str | None = None
    # Default agy reasoning effort (none|low|medium|high|xhigh|max); None = agy's own default.
    default_effort: str | None = None
    caller_model: str | None = None
    fallback_models: list[str] = field(default_factory=list)
    blocked_model_patterns: list[str] = field(
        default_factory=lambda: ["argon", "orchestrator-g1-pro"]
    )
    quota_cooldown_s: int = 300
    # 0 = no total time limit; the inactivity watchdog below decides when agy is stuck.
    default_timeout_s: int = 0
    min_timeout_s: int = 10
    max_timeout_s: int = 86_400
    # Stop agy only after this many seconds without any output (life signal). 0 disables.
    watchdog_idle_s: int = 1200
    max_output_chars: int = 50_000
    max_err_chars: int = 4_000
    enable_npm_tools: bool = True
    viewer_enabled: bool = True
    viewer_host: str = "127.0.0.1"
    viewer_port: int = 8765
    # Room Claude turns ignore the user's MCP servers (--strict-mcp-config): a room turn that
    # started Parlens again could call back into the rooms; it also starts faster.
    room_claude_strict_mcp: bool = True
    # Room defaults for a new room (each agent's settings can then be changed live in the room).
    # Not model ids on purpose: model lists change often. The agy default is a name fragment
    # matched against `agy models` ("helium" -> gemini-helium-*); Claude takes CLI aliases,
    # which always point to the latest model of that family.
    room_agy_model: str = "helium"
    room_claude_model: str = "sonnet"
    room_effort: str = "medium"
    # "haiku" is not here on purpose: claude 2.1.350 silently runs its default model for it.
    room_claude_models: list[str] = field(default_factory=lambda: ["fable", "opus", "sonnet"])
    # @all to two agents that can both write (accept-edits/auto) runs one after the other:
    # this one does the work first ("agy" or "claude"), the other then reviews it.
    room_all_first: str = "agy"
    # Security: when False (default) a prompt starting with "/" gets a short text prefix
    # so agy sends it to the model instead of executing it as an agy slash command.
    allow_agy_slash_commands: bool = False
    log_dir: Path = field(default_factory=lambda: default_config_home() / "logs")
    config_file: Path | None = None

    def compiled_blocked_patterns(self) -> list[re.Pattern[str]]:
        patterns: list[re.Pattern[str]] = []
        for raw in self.blocked_model_patterns:
            try:
                patterns.append(re.compile(raw, re.I))
            except re.error:
                patterns.append(re.compile(re.escape(raw), re.I))
        return patterns


def load_config(config_path: Path | None = None) -> BridgeConfig:
    """Load configuration from config.json and environment variables."""
    cfg_file = config_path or find_config_file()
    raw: dict[str, Any] = {}
    if cfg_file and cfg_file.is_file():
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = data
        except (OSError, json.JSONDecodeError):
            raw = {}

    # Determine log directory: env -> config -> repo/logs -> ~/.parlens/logs
    env_log_dir = env("LOG_DIR")
    if env_log_dir:
        log_dir = Path(env_log_dir).expanduser().resolve()
    elif raw.get("log_dir"):
        log_dir = Path(str(raw["log_dir"])).expanduser().resolve()
    else:
        repo = _repo_root()
        log_dir = (repo / "logs") if repo else (default_config_home() / "logs")
    log_dir.mkdir(parents=True, exist_ok=True)

    # Allowed roots: env (os.pathsep-delimited) -> config -> [cwd, home]
    env_roots = env("ALLOWED_ROOTS")
    raw_roots: list[str]
    if env_roots:
        raw_roots = [r.strip() for r in env_roots.split(os.pathsep) if r.strip()]
    elif isinstance(raw.get("allowed_roots"), list) and raw["allowed_roots"]:
        raw_roots = [str(r) for r in raw["allowed_roots"] if str(r).strip()]
    else:
        raw_roots = [str(Path.cwd()), str(Path.home())]

    resolved_roots: list[Path] = []
    for r in raw_roots:
        p = Path(r).expanduser()
        if p.is_dir():
            rp = p.resolve()
            if rp not in resolved_roots:
                resolved_roots.append(rp)

    # Fallback models
    env_fallbacks = env("FALLBACK_MODELS")
    fallback_models = (
        _parse_csv(env_fallbacks)
        if env_fallbacks is not None
        else [str(m).strip() for m in raw.get("fallback_models", []) if str(m).strip()]
    )

    # Blocked model patterns
    env_blocked = env("BLOCKED_MODELS")
    if env_blocked is not None:
        blocked = _parse_csv(env_blocked)
    elif "blocked_model_patterns" in raw and isinstance(raw["blocked_model_patterns"], list):
        blocked = [str(p).strip() for p in raw["blocked_model_patterns"] if str(p).strip()]
    else:
        blocked = ["argon", "orchestrator-g1-pro"]

    agy_override = env("AGY_PATH") or raw.get("agy_path")
    agy_path = discover_agy_path(str(agy_override) if agy_override else None)
    claude_override = env("CLAUDE_PATH") or raw.get("claude_path")

    viewer_port = int(
        env("VIEWER_PORT")
        or str(raw.get("viewer_port", 8765))
    )
    viewer_host = (
        env("VIEWER_HOST")
        or str(raw.get("viewer_host", "127.0.0.1"))
    )

    return BridgeConfig(
        agy_path=agy_path,
        claude_path=str(claude_override) if claude_override else None,
        allowed_roots=resolved_roots,
        default_mode=str(
            env("DEFAULT_MODE")
            or raw.get("default_mode", "plan")
        ),
        default_model=env("DEFAULT_MODEL") or raw.get("default_model"),
        default_effort=env("DEFAULT_EFFORT") or raw.get("default_effort"),
        caller_model=env("CALLER_MODEL") or raw.get("caller_model"),
        fallback_models=fallback_models,
        blocked_model_patterns=blocked,
        quota_cooldown_s=int(raw.get("quota_cooldown_s", 300)),
        default_timeout_s=int(env("DEFAULT_TIMEOUT_S") or raw.get("default_timeout_s", 0)),
        watchdog_idle_s=int(env("WATCHDOG_IDLE_S") or raw.get("watchdog_idle_s", 1200)),
        max_output_chars=int(raw.get("max_output_chars", 50_000)),
        max_err_chars=int(raw.get("max_err_chars", 4_000)),
        enable_npm_tools=_parse_bool(
            env("ENABLE_NPM"),
            bool(raw.get("enable_npm_tools", True)),
        ),
        viewer_enabled=_parse_bool(
            env("VIEWER_ENABLED"),
            bool(raw.get("viewer_enabled", True)),
        ),
        viewer_host=viewer_host,
        viewer_port=viewer_port,
        allow_agy_slash_commands=_parse_bool(
            env("ALLOW_AGY_SLASH_COMMANDS"),
            bool(raw.get("allow_agy_slash_commands", False)),
        ),
        room_claude_strict_mcp=_parse_bool(
            env("ROOM_CLAUDE_STRICT_MCP"),
            bool(raw.get("room_claude_strict_mcp", True)),
        ),
        room_agy_model=str(env("ROOM_AGY_MODEL") or raw.get("room_agy_model") or "helium").strip(),
        room_claude_model=str(env("ROOM_CLAUDE_MODEL") or raw.get("room_claude_model") or "sonnet").strip(),
        room_effort=str(env("ROOM_EFFORT") or raw.get("room_effort") or "medium").strip().lower(),
        room_claude_models=(
            _parse_csv(env("ROOM_CLAUDE_MODELS"))
            if env("ROOM_CLAUDE_MODELS") is not None
            else [str(m).strip() for m in raw.get("room_claude_models") or [] if str(m).strip()]
        ) or ["fable", "opus", "sonnet"],
        room_all_first=str(env("ROOM_ALL_FIRST") or raw.get("room_all_first") or "agy").strip().lower(),
        log_dir=log_dir,
        config_file=cfg_file,
    )
