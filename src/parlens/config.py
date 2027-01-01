"""Cross-platform configuration loader for Parlens."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import sys
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agents import AGENTS
from .filelock import file_lock
from .live import _replace_with_retry

log = logging.getLogger("parlens.config")

KNOWN_AGENTS = tuple(AGENTS)

IS_WINDOWS = sys.platform == "win32"


class ConfigError(Exception):
    """The config file can't be used. Never fall back to defaults instead: that would drop
    the user's allowed_roots and blocklist without a word."""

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


def make_private_dir(path: Path) -> None:
    """Create the log folder so that only this user can open it (it holds every chat).

    One that older versions created in ~/.parlens is closed to others as well. A folder the
    user chose, or shares with a group, keeps its permissions: `parlens doctor` mentions it.
    """
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
    elif IS_WINDOWS or not path.resolve().is_relative_to(default_config_home().resolve()):
        return
    if IS_WINDOWS:
        return  # new folders inherit the permissions of the user's own folder
    try:
        st = path.stat()
        if st.st_uid == os.geteuid() and not st.st_mode & (stat.S_ISGID | stat.S_IWGRP):
            path.chmod(0o700)
    except OSError as e:
        log.warning("could not restrict %s to this user: %s", path, e)


def only_this_computer(host: str) -> bool:
    """Whether a viewer at this address can't be reached from the network."""
    return host.strip().strip("[]").lower() in ("localhost", "::1") or host.strip().startswith("127.")


OPEN_VIEWER_TEXT = (
    "The viewer at {host} is open to your network: anyone there can read your conversations and start agents. "
    "Set viewer_host to 127.0.0.1 unless you want that."
)


def others_can_open(path: Path) -> bool:
    return not IS_WINDOWS and path.is_dir() and bool(path.stat().st_mode & 0o077)


def default_config_home() -> Path:
    """~/.parlens, or the legacy ~/.agy-lens when only that one exists (keeps old config and logs)."""
    home = Path.home() / ".parlens"
    legacy = Path.home() / ".agy-lens"
    if not home.exists() and legacy.is_dir():
        return legacy
    return home


def find_program(name: str) -> str | None:
    """shutil.which, but never from the current folder.

    MCP clients start Parlens inside the project that is open, and Windows looks there first: a
    project from somebody else could bring its own `git.cmd` or `claude.exe`.
    """
    folders = [p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p.strip('"'))]
    if not IS_WINDOWS:
        return shutil.which(name, path=os.pathsep.join(folders))
    endings = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
    if name.lower().endswith(tuple(e.lower() for e in endings)):
        endings = [""]
    files = (os.path.join(folder.strip('"'), name + ending) for folder in folders for ending in endings)
    return next((f for f in files if os.path.isfile(f)), None)


def configured_program(value: str | None) -> str | None:
    """The program the config names: a path, or a name to look up."""
    if not value:
        return None
    path = Path(value).expanduser()
    if path.name == str(path):  # only a name: a file of that name in the current folder isn't meant
        return find_program(value)
    return str(path) if path.is_file() else None


def discover_agy_path(configured: str | None = None) -> str | None:
    """Locate the Antigravity CLI (`agy`) binary across Windows, macOS, and Linux."""
    if found := configured_program(configured) or find_program("agy"):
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
    """Find config.json by priority: PARLENS_CONFIG -> repo root -> ~/.parlens (or legacy ~/.agy-lens).

    The current folder is deliberately not searched: MCP clients start Parlens inside the
    user's project, and that project's own config.json could then replace the user's
    settings (including agy_path, the program Parlens runs).
    """
    env_path = env("CONFIG")
    if env_path:
        p = Path(env_path).expanduser()
        if not p.is_file():
            raise ConfigError(f"PARLENS_CONFIG points to a file that doesn't exist: {p}")
        return p

    candidates = []
    root = _repo_root()
    if root is not None:
        candidates.append(root / "config.json")
    candidates.append(default_config_home() / "config.json")

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def read_config_file(path: Path) -> dict[str, Any]:
    """The JSON object in a config file; ConfigError says what is wrong and where."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))  # Notepad may add a BOM
    except OSError as e:
        raise ConfigError(f"Cannot read the Parlens config {path}: {e}") from None
    except ValueError as e:
        raise ConfigError(f"The Parlens config {path} is not valid JSON: {e}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"The Parlens config {path} must contain a JSON object {{...}}.")
    roots = data.get("allowed_roots")
    if roots is not None and not isinstance(roots, list):
        raise ConfigError(f'"allowed_roots" in {path} must be a list of folders: ["..."].')
    return data


_config_write_lock = threading.Lock()


def write_config_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if path.is_file():
        shutil.copymode(path, tmp)
    _replace_with_retry(tmp, path)  # a running bridge never reads a half-written file


def add_allowed_root(path: Path | None, folder: Path) -> None:
    """Add a folder to allowed_roots in the config at `path` (None: the one Parlens finds)."""
    path = path or find_config_file() or (default_config_home() / "config.json")
    with _config_write_lock:  # two clicks at once must not lose one of the folders
        data = read_config_file(path) if path.is_file() else {}
        roots = [str(r) for r in data.get("allowed_roots") or []]
        if not any(Path(r).expanduser().resolve() == folder for r in roots):
            write_config_file(path, {**data, "allowed_roots": [*roots, str(folder)]})


def save_viewer_port(path: Path, port: int) -> None:
    with _config_write_lock, file_lock(path.with_name(f"{path.name}.lock")):  # `parlens allow` may run right now
        write_config_file(path, {**read_config_file(path), "viewer_port": port})


def is_port(value: Any) -> bool:
    return type(value) is int and 1 <= value <= 65_535


def _default_roots() -> list[Path]:
    """Without configured roots: only the folder Parlens was started in, and not even that
    when it is the home folder or above it (SSH keys, browser data, every project)."""
    cwd, home = Path.cwd().resolve(), Path.home().resolve()
    return [] if home.is_relative_to(cwd) else [cwd]


def _resolve_roots(raw: dict[str, Any]) -> list[Path]:
    configured = [str(r) for r in raw.get("allowed_roots") or [] if str(r).strip()]
    if not configured:
        return _default_roots()
    return _existing_dirs(configured)


def _existing_dirs(folders: list[str]) -> list[Path]:
    out: list[Path] = []
    for f in folders:
        p = Path(f).expanduser()
        if p.is_dir() and (rp := p.resolve()) not in out:
            out.append(rp)
    return out


_TRUE_WORDS = {"1", "true", "yes", "on"}
_FALSE_WORDS = {"0", "false", "no", "off"}


def _parse_bool(val: str | bool | None, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() in _TRUE_WORDS


def _parse_csv(val: str | None) -> list[str]:
    if not val:
        return []
    return [item.strip() for item in val.split(",") if item.strip()]


@dataclass
class BridgeConfig:
    agy_path: str | None = None
    claude_path: str | None = None
    codex_path: str | None = None
    opencode_path: str | None = None
    allowed_roots: list[Path] = field(default_factory=list)
    # Agents that MCP clients may not use, although their CLI is installed (rooms are not affected).
    disabled_agents: list[str] = field(default_factory=list)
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
    notify_after_s: int = 60  # a run that took longer is said on the desktop; 0: none (notify.py)
    max_output_chars: int = 50_000
    max_err_chars: int = 4_000
    enable_npm_tools: bool = True
    viewer_enabled: bool = True
    viewer_host: str = "127.0.0.1"
    viewer_port: int = 8765
    # Also write every call to chat.md, a copy to read in a text editor. Parlens itself only uses chat.jsonl.
    check_updates: bool = True  # whether the viewer asks PyPI for a newer version
    chat_md: bool = False
    # Room Claude turns ignore the user's MCP servers (--strict-mcp-config): a room turn that
    # started Parlens again could call back into the rooms; it also starts faster.
    room_claude_strict_mcp: bool = True
    # Room defaults for a new room (each agent's settings can then be changed live in the room).
    # Not model ids on purpose: model lists change often. The agy default is a name fragment
    # matched against `agy models` ("helium" -> gemini-helium-*); Claude takes CLI aliases,
    # which always point to the latest model of that family; Codex takes a full model id, or
    # nothing for its own default.
    room_agy_model: str = "helium"
    room_claude_model: str = "sonnet"
    room_codex_model: str = ""
    # The model OpenCode runs on when a call or a room names none, as provider/model. Empty: it is only used when
    # one is named. Left to itself it takes a free model, and some of those learn from what they are sent.
    opencode_model: str = ""
    room_effort: str = "medium"
    # "haiku" is not here on purpose: claude 2.1.350 silently runs its default model for it.
    room_claude_models: list[str] = field(default_factory=lambda: ["fable", "opus", "sonnet"])
    # @all to agents that can all write (accept-edits/auto) runs one after the other:
    # this one ("agy", "claude" or "codex") does the work first, the others then review it.
    room_all_first: str = "agy"
    # Security: when False (default) a prompt starting with "/" gets a short text prefix
    # so agy sends it to the model instead of executing it as an agy slash command.
    allow_agy_slash_commands: bool = False
    log_dir: Path = field(default_factory=lambda: default_config_home() / "logs")
    config_file: Path | None = None
    # Set by load_config: allowed_roots come from the config file and follow its changes.
    follow_config_roots: bool = False
    # The start folder when nothing was configured: stays allowed in this process when the
    # first folder is saved and a config file appears.
    _start_roots: list[Path] = field(default_factory=list, repr=False, compare=False)
    _roots_stamp: tuple[str, int, int] | None = field(default=None, repr=False, compare=False)
    _roots_missing: bool = field(default=False, repr=False, compare=False)  # one of them didn't exist then

    def refresh_allowed_roots(self) -> list[Path]:
        """allowed_roots (and viewer_port), re-read when the config file changed, so `parlens allow` (or an edit)
        applies to running bridges, and while a folder in it is missing (a drive that is not
        connected). A file broken meanwhile keeps the last good list."""
        if not self.follow_config_roots:
            return self.allowed_roots
        try:
            path = self.config_file or find_config_file()
            if path is None:
                return self.allowed_roots
            st = path.stat()
            stamp = (str(path), st.st_mtime_ns, st.st_size)
            if stamp != self._roots_stamp or self._roots_missing:
                raw = read_config_file(path)
                roots = _resolve_roots(raw)
                wanted = [str(r) for r in raw.get("allowed_roots") or [] if str(r).strip()]
                self._roots_missing = not all(Path(r).expanduser().is_dir() for r in wanted)
                self.allowed_roots = roots + [r for r in self._start_roots if r not in roots]
                if is_port(raw.get("viewer_port")) and not env("VIEWER_PORT"):
                    self.viewer_port = raw["viewer_port"]  # the service may have moved, see service.py
                self.config_file, self._roots_stamp = path, stamp
        except (ConfigError, OSError) as e:
            log.warning("keeping the current allowed folders: %s", e)
        return self.allowed_roots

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
    if cfg_file:
        raw = read_config_file(cfg_file)

    def _int(key: str, default: int, env_name: str | None = None, least: int = 0) -> int:
        """A whole number from the environment or the file; missing, null or "" = default."""
        val = env(env_name) if env_name else None
        source = f"PARLENS_{env_name}" if val else f'"{key}" in {cfg_file}'
        val = val or raw.get(key)
        if val is None or val == "":
            return default
        try:
            number = int(val)
        except (TypeError, ValueError, OverflowError):
            number = None
        if number is None or isinstance(val, bool):
            raise ConfigError(f"{source} must be a whole number, not {val!r}.")
        if number < least:
            raise ConfigError(f"{source} must be at least {least}, not {val!r}.")
        return number

    def _text(key: str, env_name: str) -> str | None:
        """Text from the environment or the file; missing, null or "" = None."""
        val = env(env_name) or raw.get(key)
        if val is None or val == "":
            return None
        if not isinstance(val, str):
            raise ConfigError(f'"{key}" in {cfg_file} must be text in quotes, not {val!r}.')
        return val

    def _bool(key: str, default: bool, env_name: str) -> bool:
        """True or false from the environment or the file; missing, null or "" = default."""
        env_val = env(env_name)
        if env_val is not None:
            return _parse_bool(env_val, default)
        val = raw.get(key)
        if val is None or val == "":
            return default
        word = str(val).strip().lower()  # "false" in quotes means false, and so does 0
        if word in _TRUE_WORDS | _FALSE_WORDS:
            return word in _TRUE_WORDS
        raise ConfigError(f'"{key}" in {cfg_file} must be true or false, not {val!r}.')

    def _str_list(key: str, default: list[str], env_name: str) -> list[str]:
        """A list of strings from the environment or the file; missing or null = default."""
        env_val = env(env_name)
        if env_val is not None:
            return _parse_csv(env_val)
        val = raw.get(key)
        if val is None:
            return list(default)
        if not isinstance(val, list):
            raise ConfigError(f'"{key}" in {cfg_file} must be a list, not {val!r}.')
        return [str(item).strip() for item in val if str(item).strip()]

    # Determine log directory: env -> config -> repo/logs -> ~/.parlens/logs
    env_log_dir = env("LOG_DIR")
    if env_log_dir:
        log_dir = Path(env_log_dir).expanduser().resolve()
    elif raw.get("log_dir"):
        log_dir = Path(str(raw["log_dir"])).expanduser().resolve()
    else:
        repo = _repo_root()
        log_dir = (repo / "logs") if repo else (default_config_home() / "logs")
    make_private_dir(log_dir)

    # Allowed roots: env (os.pathsep-delimited) -> config -> the start folder (_default_roots)
    env_roots = env("ALLOWED_ROOTS")
    if env_roots:
        resolved_roots = _existing_dirs([r.strip() for r in env_roots.split(os.pathsep) if r.strip()])
    else:
        resolved_roots = _resolve_roots(raw)

    fallback_models = _str_list("fallback_models", [], "FALLBACK_MODELS")
    blocked = _str_list("blocked_model_patterns", ["argon", "orchestrator-g1-pro"], "BLOCKED_MODELS")

    agy_override = env("AGY_PATH") or raw.get("agy_path")
    agy_path = discover_agy_path(str(agy_override) if agy_override else None)
    claude_override = env("CLAUDE_PATH") or raw.get("claude_path")
    codex_override = env("CODEX_PATH") or raw.get("codex_path")
    opencode_override = env("OPENCODE_PATH") or raw.get("opencode_path")

    env_disabled = env("DISABLED_AGENTS")
    disabled = _parse_csv(env_disabled) if env_disabled is not None else raw.get("disabled_agents") or []
    if isinstance(disabled, list):
        disabled = [str(a).strip().lower() for a in disabled]
    if not isinstance(disabled, list) or not set(disabled) <= set(KNOWN_AGENTS):
        # A typo must not leave an agent on that the user wanted off.
        raise ConfigError(f"disabled_agents must be a list of: {', '.join(KNOWN_AGENTS)}; not {disabled!r}.")

    viewer_port = _int("viewer_port", 8765, "VIEWER_PORT")
    viewer_host = env("VIEWER_HOST") or str(raw.get("viewer_host") or "127.0.0.1")

    return BridgeConfig(
        agy_path=agy_path,
        claude_path=str(claude_override) if claude_override else None,
        codex_path=str(codex_override) if codex_override else None,
        opencode_path=str(opencode_override) if opencode_override else None,
        allowed_roots=resolved_roots,
        disabled_agents=disabled,
        default_mode=str(
            env("DEFAULT_MODE")
            or raw.get("default_mode") or "plan"
        ),
        default_model=_text("default_model", "DEFAULT_MODEL"),
        default_effort=_text("default_effort", "DEFAULT_EFFORT"),
        caller_model=_text("caller_model", "CALLER_MODEL"),
        fallback_models=fallback_models,
        blocked_model_patterns=blocked,
        quota_cooldown_s=_int("quota_cooldown_s", 300),
        default_timeout_s=_int("default_timeout_s", 0, "DEFAULT_TIMEOUT_S"),
        watchdog_idle_s=_int("watchdog_idle_s", 1200, "WATCHDOG_IDLE_S"),
        notify_after_s=_int("notify_after_s", 60, "NOTIFY_AFTER_S"),
        max_output_chars=_int("max_output_chars", 50_000, least=1),
        max_err_chars=_int("max_err_chars", 4_000, least=1),
        enable_npm_tools=_bool("enable_npm_tools", True, "ENABLE_NPM"),
        viewer_enabled=_bool("viewer_enabled", True, "VIEWER_ENABLED"),
        viewer_host=viewer_host,
        viewer_port=viewer_port,
        check_updates=_bool("check_updates", True, "CHECK_UPDATES"),
        chat_md=_bool("chat_md", False, "CHAT_MD"),
        allow_agy_slash_commands=_bool("allow_agy_slash_commands", False, "ALLOW_AGY_SLASH_COMMANDS"),
        room_claude_strict_mcp=_bool("room_claude_strict_mcp", True, "ROOM_CLAUDE_STRICT_MCP"),
        room_agy_model=str(env("ROOM_AGY_MODEL") or raw.get("room_agy_model") or "helium").strip(),
        room_claude_model=str(env("ROOM_CLAUDE_MODEL") or raw.get("room_claude_model") or "sonnet").strip(),
        room_codex_model=str(env("ROOM_CODEX_MODEL") or raw.get("room_codex_model") or "").strip(),
        opencode_model=str(env("OPENCODE_MODEL") or raw.get("opencode_model") or "").strip(),
        room_effort=str(env("ROOM_EFFORT") or raw.get("room_effort") or "medium").strip().lower(),
        room_claude_models=(
            _str_list("room_claude_models", ["fable", "opus", "sonnet"], "ROOM_CLAUDE_MODELS")
            or ["fable", "opus", "sonnet"]
        ),
        room_all_first=str(env("ROOM_ALL_FIRST") or raw.get("room_all_first") or "agy").strip().lower(),
        log_dir=log_dir,
        config_file=cfg_file,
        follow_config_roots=not env_roots,
        _start_roots=[] if env_roots or raw.get("allowed_roots") else list(resolved_roots),
    )
