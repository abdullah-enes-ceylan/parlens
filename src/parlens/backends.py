"""The agent CLIs Parlens can run: how to call each one and how to read what it says.

Everything around a run (jobs, live state, watchdog, stopping, logging, folder permission) is
the same for every agent and lives in runner.py. A Backend only knows its own CLI.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agents import AGENTS
from .config import IS_WINDOWS, configured_program, find_program
from .processes import agent_env
from .quota import parse_claude

# Agent id -> the name people see. Logged events carry the id as `agent`; older ones have none
# and are all agy's.
AGENT_NAMES = {a.id: a.name for a in AGENTS.values()}
# Modes that let an agent change files or run commands.
WRITE_MODES = ("accept-edits", "auto")


def agent_name(event: dict[str, Any]) -> str:
    """The name of the agent that a logged event was sent to or came from."""
    agent = str(event.get("agent") or "agy")
    return AGENT_NAMES.get(agent, agent)


QUOTA_ERROR_RE = re.compile(
    r"(quota|rate[\s_-]*limit|free usage limit|resource[\s_-]*exhausted|too many requests|\b429\b|capacity|overloaded)",
    re.I,
)


class BridgeError(Exception):
    """Domain error mapped to MCP ToolError by the server layer."""

    # Set when an agent's run failed:
    reason: str | None = None  # what went wrong, without the output and ids in the full message
    partial: str = ""  # what the agent had written until then
    model: str | None = None  # the model that ran, if known
    files: dict[str, Any] | None = None  # files that changed until then (see changes.py)
    code: str | None = None  # names the error for the viewer, which has its text in two languages

    def __init__(self, *args: Any, code: str | None = None, **values: Any) -> None:
        super().__init__(*args)
        self.code = code
        self.values: dict[str, Any] = values


class FolderNotAllowed(BridgeError):
    """A folder outside allowed_roots that the user hasn't allowed for this session either."""

    def __init__(self, path: Path, message: str) -> None:
        super().__init__(message, code="folder_not_allowed", folder=str(path))
        self.path = path


class QuotaError(BridgeError):
    """agy failed because of a quota / rate-limit condition (eligible for model fallback).

    Classified from agy's own output only, never from the prompt, so a prompt that merely
    mentions "rate limit" or "429" cannot trigger a spurious fallback + cooldown.
    """


class NoReplyError(BridgeError):
    """The agent ended its turn without writing a reply. `info` says why, for the viewer:
    agent, mode, denied (it wanted something its mode does not allow), command, detail."""

    def __init__(self, message: str, info: dict[str, Any]) -> None:
        super().__init__(message)
        self.info = info


class WatchdogError(BridgeError):
    """agy produced no output (no "life signal") for watchdog_idle_s and was stopped."""


def truncate(text: str, limit: int, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    return ("...[truncated]\n" + text[-limit:]) if tail else (text[:limit] + "\n...[truncated]")


def token_sum(*counts: Any) -> int | None:
    """The sum of token counts as a CLI gave them, None if none is a number: a count is only for show and
    must not cost the user the answer."""
    numbers = [int(c) for c in counts if isinstance(c, (int, float)) and not isinstance(c, bool) and math.isfinite(c)]
    return sum(numbers) if numbers else None


def no_reply_text(info: dict[str, Any]) -> str:
    """What happened and what to do, for people and agents (the viewer has it in its language)."""
    parts = [f"{AGENT_NAMES[info['agent']]} stopped without writing a reply."]
    mode, again = info["mode"], "Send the message again."
    if info["denied"]:
        what = "run a terminal command" if info["command"] else "do something"
        parts.append(f"It wanted to {what}, which `{mode}` mode does not allow.")
        if mode != "auto":
            again = "Send the message again, or use `auto` mode to allow commands (it can then also change files)."
    parts.append(again)
    if info["command"]:
        parts.append(f"Command: {info['command']}")
    elif info["detail"]:
        parts.append(f"Last error: {info['detail']}")
    return " ".join(parts)


CONVERSATION_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def is_quota_error(text: str) -> bool:
    return bool(QUOTA_ERROR_RE.search(text or ""))


@dataclass(frozen=True)
class AgentRequest:
    """One turn, already validated."""

    prompt: str
    mode: str = "plan"  # plan (read-only) | accept-edits | auto
    model: str | None = None
    effort: str | None = None
    session: str | None = None  # continue this conversation
    timeout_s: int = 0  # 0 = no limit
    raw_command: bool = False  # an own command of the CLI, such as "/compact"
    room: bool = False  # a turn in a room
    folder: Path | None = None  # where it runs
    # The project brings settings for Claude, and the user hasn't said that they trust it. They
    # can start programs (hooks) and allow commands.
    foreign_settings: bool = False
    job: Any = None  # the runner's job, so that Stop also reaches what a backend runs before the agent


@dataclass(frozen=True)
class AgentCommand:
    cmd: list[str]
    stdin: str | None
    env: dict[str, str]
    log_file: Path | None = None  # of agy, for this run only: see agy_home.waiting_for()


@dataclass
class AgentOutcome:
    """The end of a turn, in the same terms for every agent. `status` is SUCCESS or the CLI's own."""

    status: str
    text: str
    session: str | None = None
    tokens: int | None = None  # without the ones read from the cache
    cache_tokens: int | None = None
    error: str = ""  # what the CLI reported besides its text
    model: str | None = None  # the model that really ran, if the CLI says so
    note: str = ""  # added below the reply
    no_reply: dict[str, Any] | None = None  # why there is no reply (see NoReplyError)
    files: dict[str, Any] | None = None  # files that changed meanwhile (see changes.py)


class Backend:
    """One agent CLI. Streams need feed(line), partial_text, steps and ended (the CLI said how the turn ended)."""

    id: str
    cli: str  # the program's name in messages
    model_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    session_re = CONVERSATION_RE
    session_form = "UUID"  # what its conversation ids look like, for messages
    effort_levels: tuple[str, ...] = ()  # none: it can't be told how much to think
    timeout_grace_s = 0  # how much longer to wait than a CLI that has a time limit of its own

    @property
    def name(self) -> str:
        return AGENT_NAMES[self.id]

    def command(self, req: AgentRequest) -> AgentCommand:
        raise NotImplementedError

    def new_stream(self) -> Any:
        raise NotImplementedError

    def outcome(self, stream: Any, returncode: int, stdout: str, req: AgentRequest) -> AgentOutcome | None:
        """None: it ended without a usable result; the caller reports the exit code and output."""
        raise NotImplementedError

    def hint(self, stderr: str) -> str:
        """What to do about an error the CLI only wrote to stderr, if we know."""
        return ""

    def session_missing(self, error: str) -> bool:
        """Whether a run failed because the conversation it should continue no longer exists."""
        return False

    def may_go_on(self, end: AgentOutcome, req: AgentRequest) -> bool:
        """Whether an agent that ended without a reply gets one more turn to write it."""
        return False

    def default_model(self) -> str | None:
        """The model for a call that names none, from Parlens's settings; None = the CLI's own."""
        return None

    def ready(self) -> bool:
        """Whether it may be asked along with others by a call that doesn't name it."""
        return True

    def check_run(self, folder: Path, mode: str, model: str | None) -> None:
        """Raise BridgeError for a run that can't work or isn't safe, before anything starts."""

    def can_look(self) -> bool:
        """Whether a read-only run of it can use git: the history, a diff, a search."""
        return True

    def check_effort(self, level: str) -> None:
        if not self.effort_levels:
            raise BridgeError(f"{self.name} has no effort levels; leave `effort` out.")
        if level not in self.effort_levels:
            raise BridgeError(f"Invalid effort: {level!r}. Allowed: {', '.join(self.effort_levels)}")

    def models_command(self) -> list[str] | None:
        """What prints the models that the signed-in user can choose from, without using quota."""
        return None

    def parse_models(self, out: str) -> list[str]:
        """The model ids in that output, best first; any error means that it said nothing useful."""
        raise NotImplementedError


# --- agy ---------------------------------------------------------------------------------

def _short(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_step(step: dict[str, Any]) -> str:
    """Human-readable one-liner for an agy step_update (used by the live viewer)."""
    stype = str(step.get("step_type") or "step")
    if stype == "tool":
        info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
        name = step.get("tool_name") or info.get("name") or "tool"
        params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        target = next(
            (params[k] for k in ("Path", "path", "AbsolutePath", "CommandLine", "command", "Query", "query", "Url", "url")
             if params.get(k)),
            None,
        )
        if isinstance(target, str) and ("\\" in target or "/" in target) and len(target) > 60:
            target = re.split(r"[\\/]", target.rstrip("\\/"))[-1] or target  # file paths: show just the file name
        return f"{name}: {_short(target, 80)}" if target else str(name)
    if stype == "agent_response":
        return "writing response"
    if stype == "user_input":
        return "reading request"
    if stype == "checkpoint":
        return "compacting context"
    return stype


# How the output of a git command begins that Parlens ran for read-only agy (see agy_git.py). It
# comes as an error of the step, and may contain any text.
GIT_ANSWER = "Parlens ran this command for you"


class AgyStream:
    """Incremental parser for `agy --output-format stream-json` (one JSON event per line)."""

    def __init__(self) -> None:
        self.result: dict[str, Any] | None = None
        self.steps = 0
        self.step_types: set[str] = set()
        self.last_error: str | None = None  # error text of the most recent failed step
        self._text: list[str] = []
        self._usage: dict[Any, dict[str, Any]] = {}  # step -> its token counts

    def feed(self, raw: str) -> tuple[str | None, bool]:
        """Consume one line; return (label for the live view or None, whether a step finished)."""
        line = raw.strip()
        if not line:
            return None, False
        try:
            obj = json.loads(line)
        except ValueError:
            return None, False
        if not isinstance(obj, dict):
            return None, False
        kind = obj.get("event")
        if kind == "result" and isinstance(obj.get("result"), dict):
            self.result = obj["result"]
            return "finishing", False
        if kind is None and "status" in obj:  # plain json mode: the whole result on one line
            self.result = obj
            return "finishing", False
        if kind == "step_update" and isinstance(obj.get("step_update"), dict):
            step = obj["step_update"]
            self.step_types.add(str(step.get("step_type") or ""))
            if isinstance(step.get("usage"), dict):
                self._usage[step.get("step_index")] = step["usage"]
            if isinstance(step.get("error"), str) and step["error"].strip():
                if GIT_ANSWER in step["error"]:
                    self.steps += 1
                    return describe_step(step), True
                self.last_error = step["error"].strip()
            elif str(step.get("state") or "").upper() in ("ERROR", "FAILED"):
                self.last_error = f"{describe_step(step)} failed"
            if step.get("step_type") == "agent_response" and isinstance(step.get("text_delta"), str):
                self._text.append(step["text_delta"])
            done = step.get("state") == "DONE"
            if done:
                self.steps += 1
            return describe_step(step), done
        if kind == "init":
            return "agy started", False
        return None, False

    def tokens(self, key: str) -> int | None:
        """A token count of this turn. The result has the sum of all turns of the conversation,
        so it is only used for an agy that doesn't give the counts per step."""
        if self._usage:
            return token_sum(*(u.get(key) for u in self._usage.values()))
        usage = (self.result or {}).get("usage")
        return token_sum(usage.get(key)) if isinstance(usage, dict) else None

    @property
    def ended(self) -> bool:
        return self.result is not None

    @property
    def partial_text(self) -> str:
        return "".join(self._text).strip()


# --- Claude Code -------------------------------------------------------------------------

# Levels `claude --effort` accepts.
CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# Claude CLI model: an alias (sonnet) or a full id, optionally with a suffix like [1m].
CLAUDE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-\[\]]{0,79}$")
# Mode -> `claude --permission-mode`, for the modes that may change files.
CLAUDE_WRITE_PERMISSION = {"accept-edits": "acceptEdits", "auto": "auto"}
# Read-only. Claude's own plan mode stops its file tools but runs shell commands that write
# (`echo x > file`; seen with claude 2.1.350). With dontAsk Claude Code itself refuses all that
# is not known to only read, so `git log` works and `git branch x` doesn't. The settings files
# stay out because an allow rule in them (e.g. for Bash) would let writes through again.
CLAUDE_SAYS_USAGE = (2, 1, 350)
# No hooks, MCP servers or tools, and no conversation that is left behind.
CLAUDE_USAGE_OPTIONS = (
    "--output-format", "stream-json", "--verbose", "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config",
    "--tools", "",
)
CLAUDE_READ_ONLY = (
    "--permission-mode", "dontAsk",
    "--setting-sources", "",
    "--tools", "Read,Grep,Glob,Bash,Task,WebSearch" + (",PowerShell" if IS_WINDOWS else ""),
    "--allowedTools", "WebSearch",
    "--append-system-prompt",
    "This is a read-only run: you can read files, search, and use commands that only read, such as "
    "git log. Anything that changes files is refused, so do not try; describe the changes in your "
    "reply instead. If the folder has a CLAUDE.md and the task is about the project, read it first.",
)


# Without the project's settings Claude Code doesn't read its CLAUDE.md either.
CLAUDE_WITHOUT_PROJECT = (
    "--setting-sources", "user",
    "--append-system-prompt",
    "This project's own Claude Code settings are not loaded. If the folder has a CLAUDE.md, read it first.",
)
FOREIGN_SETTINGS_NOTE = (
    "Claude ran without this project's own settings (.claude: hooks, permissions, skills), because they can start "
    "programs and the user has not said that they trust the project. If they know it, they can trust it in Claude "
    "Code or with `parlens trust <folder>`."
)


def _find_cli(name: str, configured: str | None, candidates: list[Path]) -> str | None:
    """The configured program, else the one on PATH, else the first usual place that has it."""
    if found := configured_program(configured) or find_program(name):
        return found
    return next((str(c) for c in candidates if c.is_file()), None)


def discover_claude_path(configured: str | None = None) -> str | None:
    """Locate Claude Code CLI (`claude`) if installed."""
    candidates: list[Path] = []
    if IS_WINDOWS:
        appdata = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        localapp = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        candidates.extend([
            appdata / "npm" / "claude.cmd",
            localapp / "Programs" / "claude" / "claude.exe",
            Path.home() / ".claude" / "local" / "claude.exe",
            Path.home() / ".local" / "bin" / "claude.exe",
        ])
    else:
        candidates.extend([
            Path.home() / ".local" / "bin" / "claude",
            Path.home() / ".claude" / "local" / "claude",
            Path("/usr/local/bin/claude"),
            Path("/opt/homebrew/bin/claude"),
        ])
    return _find_cli("claude", configured, candidates)


def claude_turn_env() -> dict[str, str]:
    """Environment for a `claude -p` room turn.

    CLAUDECODE is set inside Claude Code sessions; if the bridge was started from one,
    a child `claude` would refuse to run ("cannot be launched inside another session").
    """
    env = agent_env()
    env.pop("CLAUDECODE", None)
    return env


def describe_claude_tool(name: str, args: Any) -> str:
    """Short live-step text for a Claude tool call: "Read: src/app.py"."""
    if isinstance(args, dict):
        for key in ("file_path", "path", "pattern", "command", "url", "query", "description", "prompt"):
            val = args.get(key)
            if val:
                return f"{name}: {truncate(' '.join(str(val).split()), 80)}"
    return str(name or "tool")


class ClaudeStream:
    """Incremental parser for `claude -p --output-format stream-json --verbose`.

    Events (one JSON object per line, field `type`): system/init (session_id, model),
    assistant (message.model, message.content[]: thinking / tool_use / text), user
    (tool results), rate_limit_event (see quota.py), result (result, is_error, subtype,
    session_id, usage, modelUsage) and other system notices. There is a result each time Claude
    waits for helpers in the background; the last one has the answer. Keeps the live step for the
    viewer and the text written so far, so a turn stopped by the watchdog or the user still leaves
    its partial reply.
    """

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.model: str | None = None
        self.texts: list[str] = []
        self.steps = 0
        self.current = "starting claude"
        self.result: dict[str, Any] | None = None
        self._own: list[dict[str, Any]] = []  # `usage` of each result: without the helpers
        self._all: list[dict[str, Any]] = []  # by model, with the helpers
        self.quota: tuple[list[dict[str, Any]], float] | None = None  # what is left, and when Claude said so

    def feed(self, line: str) -> tuple[str | None, bool]:
        """Consume one line; return (label for the live view or None, whether a step finished)."""
        steps = self.steps
        try:
            ev = json.loads(line)
        except ValueError:
            return None, False
        if not isinstance(ev, dict):
            return None, False
        kind = ev.get("type")
        if kind == "system" and ev.get("subtype") == "init":
            self.session_id = ev.get("session_id") or self.session_id
            self.current = "thinking"
        elif kind == "assistant":
            msg = ev.get("message") or {}
            helper = bool(ev.get("parent_tool_use_id"))  # a subagent of Claude's, maybe on another model
            if msg.get("model") and not helper:
                self.model = str(msg["model"])  # the model that actually wrote this
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    self.current = "thinking"
                elif btype == "tool_use":
                    self.steps += 1
                    self.current = describe_claude_tool(str(block.get("name") or "tool"), block.get("input"))
                elif btype == "text" and block.get("text") and not helper:
                    self.texts.append(str(block["text"]))
                    self.current = "writing the reply"
        elif kind == "user":
            self.current = "reading the tool result"
        elif kind == "rate_limit_event":
            if limits := parse_claude(ev.get("rate_limit_info")):
                self.quota = (limits, time.time())
        elif kind == "result":
            self.result = ev
            self.session_id = ev.get("session_id") or self.session_id
            if isinstance(ev.get("usage"), dict):
                self._own.append(ev["usage"])
            if isinstance(models := ev.get("model_usage_since_last_result"), dict):
                self._all += [u for u in models.values() if isinstance(u, dict)]
        return self.current, self.steps > steps

    @property
    def ended(self) -> bool:
        return self.result is not None

    @property
    def partial_text(self) -> str:
        return "\n\n".join(t.strip() for t in self.texts if t.strip())

    def tokens(self) -> tuple[int | None, int | None]:
        """(new, read from the cache) of this turn, with Claude's helpers.

        Not from `modelUsage`: in a continued conversation it also has the earlier turns. An older
        Claude only tells its own work, without the helpers.
        """
        new = token_sum(*(u.get(k) for u in self._all for k in ("inputTokens", "cacheCreationInputTokens", "outputTokens")))
        if new is not None:
            return new, token_sum(*(u.get("cacheReadInputTokens") for u in self._all))
        return (
            token_sum(*(u.get(k) for u in self._own for k in ("input_tokens", "cache_creation_input_tokens", "output_tokens"))),
            token_sum(*(u.get("cache_read_input_tokens") for u in self._own)),
        )


def claude_session_missing(error_text: str) -> bool:
    """The resumed session does not exist (any more): only then start a fresh one."""
    return "no conversation found" in (error_text or "").lower()


def main_model_from_usage(usage: Any) -> str | None:
    """The model that ran the turn, from `claude -p` JSON `modelUsage`.

    Several models can appear (Claude Code makes small helper calls with a cheaper
    model). The main model is the one that read the whole system prompt and room
    context, so it has by far the most input tokens (including cache reads/writes);
    output tokens are no guide, a helper call can write more than a short reply.
    """
    if not isinstance(usage, dict):
        return None

    def total_in(v: Any) -> int:
        if not isinstance(v, dict):
            return 0
        return token_sum(*(v.get(k) for k in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"))) or 0

    entries = [(k, v) for k, v in usage.items() if k]
    if not entries:
        return None
    key, val = max(entries, key=lambda kv: total_in(kv[1]))
    return str((val or {}).get("canonicalModel") or key) if isinstance(val, dict) else str(key)


def claude_model_mismatch(requested: str | None, used: str | None) -> str | None:
    """A note when the CLI ran another model than the room asked for.

    The CLI does not fail on an alias it can't resolve: it falls back to its default
    model without a word (seen with "haiku" in claude 2.1.350).
    """
    if not requested or not used:
        return None
    req = requested.strip().lower()
    req_base = re.sub(r"\[.*\]$", "", req)  # claude-x[1m] -> claude-x
    got = used.strip().lower()
    if req_base.startswith("claude-"):
        if got == req_base or got.startswith(req_base):
            return None
    elif req_base in got:
        return None
    return (
        f"Claude was asked to use '{requested}' but the Claude CLI ran {used}. "
        "The CLI may not know that name; pick a full model id (e.g. claude-haiku-5-5) or another model."
    )


def claude_command(
    path: str, mode: str, model: str | None = None, effort: str | None = None,
    session: str | None = None, strict_mcp: bool = True, foreign_settings: bool = False,
) -> list[str]:
    """`claude -p`, reading the prompt from stdin.

    Through stdin because a command line is limited to ~32 KB on Windows (8 KB through a
    .cmd shim, which also expands % & | ^). The mode is always passed: read-only holds for
    resumed sessions too, whatever mode they were started in. An unknown mode is read-only.
    """
    cmd = [path, "-p", "--output-format", "stream-json", "--verbose"]
    writes = CLAUDE_WRITE_PERMISSION.get(mode)
    cmd += ["--permission-mode", writes] if writes else CLAUDE_READ_ONLY
    if writes and foreign_settings:  # read-only leaves out all settings anyway
        cmd += CLAUDE_WITHOUT_PROJECT
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if session:
        cmd += ["--resume", session]
    if strict_mcp:
        # Skip the user's MCP servers: faster, fewer tokens, and no Parlens inside.
        cmd += ["--strict-mcp-config"]
    return cmd


class ClaudeBackend(Backend):
    id = "claude"
    cli = "claude"
    model_re = CLAUDE_MODEL_RE
    effort_levels = CLAUDE_EFFORT_LEVELS

    def __init__(self, path: str, room_strict_mcp: bool = True) -> None:
        self.path = path
        self.room_strict_mcp = room_strict_mcp  # config.room_claude_strict_mcp

    def command(self, req: AgentRequest) -> AgentCommand:
        strict_mcp = self.room_strict_mcp or not req.room
        cmd = claude_command(self.path, req.mode, req.model, req.effort, req.session, strict_mcp, req.foreign_settings)
        return AgentCommand(cmd, req.prompt, claude_turn_env())

    def session_missing(self, error: str) -> bool:
        return claude_session_missing(error)

    def new_stream(self) -> ClaudeStream:
        return ClaudeStream()

    def outcome(
        self, stream: ClaudeStream, returncode: int, stdout: str, req: AgentRequest
    ) -> AgentOutcome | None:
        # The result event decides, not the exit code: it says what went wrong.
        res = stream.result
        if res is None:
            return None
        ok = not res.get("is_error") and res.get("subtype") == "success"
        text = str(res.get("result") or "").strip()
        if not ok and not text and isinstance(res.get("errors"), list):
            text = "\n".join(str(e) for e in res["errors"])  # e.g. an unknown conversation
        tokens, cache_tokens = stream.tokens()
        model = stream.model or main_model_from_usage(res.get("modelUsage"))
        return AgentOutcome(
            status="SUCCESS" if ok else str(res.get("subtype") if res.get("subtype") != "success" else "ERROR"),
            text=text or stream.partial_text,
            session=stream.session_id,
            tokens=tokens,
            cache_tokens=cache_tokens,
            error="" if ok else text,
            model=model,
            note="\n".join(filter(None, (
                claude_model_mismatch(req.model, model),
                FOREIGN_SETTINGS_NOTE if req.foreign_settings and req.mode in CLAUDE_WRITE_PERMISSION else "",
            ))),
        )


# --- Codex -------------------------------------------------------------------------------

# Levels `codex exec --effort` accepts for its current models.
CODEX_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# Flags of every run (each one tried with codex 0.180.0). No value is quoted: npm installs
# Codex as a .cmd file on Windows, and cmd.exe would garble the quotes.
CODEX_FLAGS = (
    "--json",
    "--skip-git-repo-check",
    # An allow rule in a .rules file runs its command outside the sandbox: a read-only run
    # changed files that way.
    "--ignore-rules",
    # No MCP servers of the user: they run outside the sandbox. AGENTS.md is still read.
    "--ignore-user-config",
    # On first use Codex fetches its plugin list with a background git, which keeps the
    # output open, so the run would seem to go on long after Codex has ended.
    "--disable", "plugins",
    # Nobody can answer a question here.
    "-c", "approval_policy=never",
)
# The shell Codex puts around a command, e.g. `"C:\\...\\powershell.exe" -Command 'git log'`.
# The sandbox decides what is possible; this only tells Codex. Without it, Codex often took
# "read-only" to mean that it can't look at files either and answered without opening one (6 of
# 6 tries, none with the note). It stays in the conversation, so a run with write access has to
# take it back, or Codex refuses to write there.
CODEX_READ_ONLY_NOTE = (
    "This is a read-only run. You can read files, search, and run commands that only read, such as "
    "git log; use them to look at the folder before you answer. Anything that changes files is "
    "refused, so do not try; describe the changes in your reply instead."
)
CODEX_WRITE_NOTE = (
    "This run may change files in the folder. If an earlier turn of this conversation was "
    "read-only, that no longer applies."
)
_SHELL = r"(?:powershell|pwsh|bash|zsh|sh|cmd)(?:\.exe)?"
CODEX_SHELL_RE = re.compile(rf'(?:"[^"]*{_SHELL}"|\S*{_SHELL})\s+(?:-Command|-lc|-c|/c)\s+(.+)', re.S | re.I)


def discover_codex_path(configured: str | None = None) -> str | None:
    """Locate Codex CLI (`codex`) if installed."""
    if IS_WINDOWS:
        appdata = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        localapp = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        candidates = [
            localapp / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe",
            appdata / "npm" / "codex.cmd",
        ]
    else:
        candidates = [
            Path.home() / ".local" / "bin" / "codex",
            Path("/usr/local/bin/codex"),
            Path("/opt/homebrew/bin/codex"),
        ]
    return _find_cli("codex", configured, candidates)


def codex_windows_sandbox() -> str:
    """The kind of sandbox Codex uses on Windows.

    It must be passed: --ignore-user-config drops the user's choice, and without one Codex
    refuses every command. "unelevated" needs no setup, so it is used if there is no choice.
    """
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        chosen = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))["windows"]["sandbox"]
    except (OSError, ValueError, KeyError, TypeError):
        chosen = None
    return chosen if chosen in ("elevated", "unelevated") else "unelevated"


def describe_codex_item(item: dict[str, Any]) -> str | None:
    """Short live-step text for something Codex does; None if there is nothing new to say."""
    kind = item.get("type")
    if kind == "command_execution":
        command = str(item.get("command") or "")
        if inner := CODEX_SHELL_RE.fullmatch(command):
            command = inner[1].strip()
            if len(command) > 1 and command[0] == command[-1] and command[0] in "'\"":
                command = command[1:-1]
        return f"command: {_short(command, 80)}"
    if kind == "file_change":
        changes = [c for c in item.get("changes") or [] if isinstance(c, dict)]
        names = [re.split(r"[\\/]", str(c.get("path") or ""))[-1] for c in changes]
        return f"editing: {_short(', '.join(names), 80)}"
    if kind == "web_search":
        return f"web search: {_short(item.get('query'), 80)}"
    if kind == "agent_message":
        return "writing the reply"
    return "thinking" if kind == "reasoning" else None


def _codex_error(message: Any) -> str:
    """The text of an error; the server's own ones arrive as JSON inside a string."""
    text = str(message or "").strip()
    try:
        inner = json.loads(text)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return text
    return str(inner or text)


class CodexStream:
    """Incremental parser for `codex exec --json` (one JSON event per line).

    thread.started (thread_id), turn.started, item.started / item.completed (item.type:
    agent_message, command_execution, file_change, reasoning, ...), then turn.completed
    (usage) or turn.failed (error). An `error` event or item alone is not the end: Codex
    reports warnings and reconnects that way and goes on.
    """

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.messages: list[tuple[str, str]] = []  # (phase, text)
        self.steps = 0
        self.usage: dict[str, Any] = {}
        self.completed = False
        self.failure: str | None = None  # why the turn failed

    def feed(self, line: str) -> tuple[str | None, bool]:
        """Consume one line; return (label for the live view or None, whether a step finished)."""
        try:
            ev = json.loads(line)
        except ValueError:
            return None, False
        if not isinstance(ev, dict):
            return None, False
        kind = ev.get("type")
        if kind == "thread.started":
            self.session_id = str(ev.get("thread_id") or "") or None
            return "thinking", False
        if kind == "turn.completed":
            self.completed = True
            self.usage = ev["usage"] if isinstance(ev.get("usage"), dict) else {}
            return "finishing", False
        if kind == "turn.failed":
            error = ev.get("error")
            self.failure = _codex_error(error.get("message") if isinstance(error, dict) else error) or "unknown error"
            return "finishing", False
        if kind == "error":
            return _short(ev.get("message")), False
        item = ev.get("item")
        if not isinstance(item, dict):
            return None, False
        label = describe_codex_item(item)
        if kind != "item.completed":
            return label, False
        if item.get("type") == "agent_message":
            if text := str(item.get("text") or "").strip():
                self.messages.append((str(item.get("phase") or ""), text))
            return label, False
        done = item.get("type") in ("command_execution", "file_change", "web_search", "mcp_tool_call")
        self.steps += done
        return label, done

    @property
    def ended(self) -> bool:
        return self.completed or self.failure is not None

    @property
    def partial_text(self) -> str:
        return "\n\n".join(text for _, text in self.messages)

    @property
    def answer(self) -> str:
        """The final answer without the remarks made on the way to it."""
        final = [text for phase, text in self.messages if phase == "final_answer"]
        return "\n\n".join(final) if final else (self.messages[-1][1] if self.messages else "")


class CodexBackend(Backend):
    id = "codex"
    cli = "codex"
    effort_levels = CODEX_EFFORT_LEVELS

    def __init__(self, path: str) -> None:
        self.path = path

    def command(self, req: AgentRequest) -> AgentCommand:
        cmd = [self.path, "exec", *CODEX_FLAGS]
        # Always passed, so read-only also holds for a conversation that started with write
        # access. "auto" gets no more than the workspace either.
        writes = req.mode in WRITE_MODES
        cmd += ["--sandbox", "workspace-write" if writes else "read-only"]
        cmd += ["-c", f"developer_instructions={CODEX_WRITE_NOTE if writes else CODEX_READ_ONLY_NOTE}"]
        if IS_WINDOWS:
            cmd += ["-c", f"windows.sandbox={codex_windows_sandbox()}"]
        if req.model:
            cmd += ["--model", req.model]
        if req.effort:
            cmd += ["--effort", req.effort]
        if req.session:
            cmd += ["resume", req.session]
        return AgentCommand([*cmd, "-"], req.prompt, agent_env())  # "-": the prompt comes on stdin

    def new_stream(self) -> CodexStream:
        return CodexStream()

    def outcome(self, stream: CodexStream, returncode: int, stdout: str, req: AgentRequest) -> AgentOutcome | None:
        if stream.failure is not None:
            said = stream.partial_text
            return AgentOutcome(
                status="ERROR", text=f"{said}\n\n{stream.failure}" if said else stream.failure,
                session=stream.session_id, error=stream.failure,
            )
        if not stream.completed:
            return None
        used, cached, written = (
            token_sum(stream.usage.get(k)) for k in ("input_tokens", "cached_input_tokens", "output_tokens")
        )
        return AgentOutcome(
            status="SUCCESS", text=stream.answer, session=stream.session_id,
            # Codex counts the cached tokens as input too.
            tokens=None if used is None else max(0, used - (cached or 0)) + (written or 0),
            cache_tokens=cached,
        )

    def session_missing(self, error: str) -> bool:
        return "no rollout found" in (error or "").lower()

    def models_command(self) -> list[str]:
        return [self.path, "debug", "models"]  # a debugging command: it may change any time

    def parse_models(self, out: str) -> list[str]:
        listed = [m for m in json.loads(out)["models"] if m.get("visibility") == "list"]
        listed.sort(key=lambda m: m.get("priority") or 0)
        return [str(m["slug"]) for m in listed]

    def hint(self, stderr: str) -> str:
        text = (stderr or "").lower()
        if "active writer" in text:
            return "Codex is still working in this conversation. Wait until it is done, or omit conversation_id to start a new one."
        if "no rollout found" in text:
            return "Codex doesn't know this conversation (any more); omit conversation_id to start a new one."
        if "not logged in" in text:
            return "Codex is not signed in. The user has to run `codex login` in a terminal."
        return ""
