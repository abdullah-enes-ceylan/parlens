"""The agent CLIs Parlens can run: how to call each one and how to read what it says.

Everything around a run (jobs, live state, watchdog, stopping, logging, folder permission) is
the same for every agent and lives in runner.py. A Backend only knows its own CLI.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import IS_WINDOWS
from .processes import agent_env

# Agent id -> the name people see. Logged events carry the id as `agent`; older ones have none
# and are all agy's.
AGENT_NAMES = {"agy": "Antigravity", "claude": "Claude"}
# Modes that let an agent change files or run commands.
WRITE_MODES = ("accept-edits", "auto")


def agent_name(event: dict[str, Any]) -> str:
    """The name of the agent that a logged event was sent to or came from."""
    agent = str(event.get("agent") or "agy")
    return AGENT_NAMES.get(agent, agent)


QUOTA_ERROR_RE = re.compile(
    r"(quota|rate[\s_-]*limit|resource[\s_-]*exhausted|too many requests|\b429\b|capacity|overloaded)",
    re.I,
)


class BridgeError(Exception):
    """Domain error mapped to MCP ToolError by the server layer."""


class FolderNotAllowed(BridgeError):
    """A folder outside allowed_roots that the user hasn't allowed for this session either."""

    def __init__(self, path: Path, message: str) -> None:
        super().__init__(message)
        self.path = path


class QuotaError(BridgeError):
    """agy failed because of a quota / rate-limit condition (eligible for model fallback).

    Classified from agy's own output only, never from the prompt, so a prompt that merely
    mentions "rate limit" or "429" cannot trigger a spurious fallback + cooldown.
    """


class WatchdogError(BridgeError):
    """agy produced no output (no "life signal") for watchdog_idle_s and was stopped."""


def truncate(text: str, limit: int, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    return ("...[truncated]\n" + text[-limit:]) if tail else (text[:limit] + "\n...[truncated]")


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


@dataclass(frozen=True)
class AgentCommand:
    cmd: list[str]
    stdin: str | None
    env: dict[str, str]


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


class Backend:
    """One agent CLI. Streams need feed(line), partial_text, steps and result."""

    id: str
    cli: str  # the program's name in messages
    model_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    effort_levels: tuple[str, ...] = ()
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


class AgyStream:
    """Incremental parser for `agy --output-format stream-json` (one JSON event per line)."""

    def __init__(self) -> None:
        self.result: dict[str, Any] | None = None
        self.steps = 0
        self.step_types: set[str] = set()
        self.last_error: str | None = None  # error text of the most recent failed step
        self._text: list[str] = []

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
            if isinstance(step.get("error"), str) and step["error"].strip():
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


def discover_claude_path(configured: str | None = None) -> str | None:
    """Locate Claude Code CLI (`claude`) if installed."""
    if configured:
        p = Path(configured).expanduser()
        if p.is_file():
            return str(p)
        found = shutil.which(configured)
        if found:
            return found

    found = shutil.which("claude")
    if found:
        return found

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
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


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
    (tool results), result (result, is_error, subtype, session_id, modelUsage) and other
    system notices. Keeps the live step for the viewer and the text written so far, so a
    turn stopped by the watchdog or the user still leaves its partial reply.
    """

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.model: str | None = None
        self.texts: list[str] = []
        self.steps = 0
        self.current = "starting claude"
        self.result: dict[str, Any] | None = None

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
            if msg.get("model"):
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
                elif btype == "text" and block.get("text"):
                    self.texts.append(str(block["text"]))
                    self.current = "writing the reply"
        elif kind == "user":
            self.current = "reading the tool result"
        elif kind == "result":
            self.result = ev
            self.session_id = ev.get("session_id") or self.session_id
        return self.current, self.steps > steps

    @property
    def partial_text(self) -> str:
        return "\n\n".join(t.strip() for t in self.texts if t.strip())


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
        return sum(int(v.get(k) or 0) for k in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"))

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
    session: str | None = None, strict_mcp: bool = True,
) -> list[str]:
    """`claude -p`, reading the prompt from stdin.

    Through stdin because a command line is limited to ~32 KB on Windows (8 KB through a
    .cmd shim, which also expands % & | ^). The mode is always passed: read-only holds for
    resumed sessions too, whatever mode they were started in. An unknown mode is read-only.
    """
    cmd = [path, "-p", "--output-format", "stream-json", "--verbose"]
    writes = CLAUDE_WRITE_PERMISSION.get(mode)
    cmd += ["--permission-mode", writes] if writes else CLAUDE_READ_ONLY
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

    def __init__(self, path: str) -> None:
        self.path = path

    def command(self, req: AgentRequest) -> AgentCommand:
        cmd = claude_command(self.path, req.mode, req.model, req.effort, req.session)
        return AgentCommand(cmd, req.prompt, claude_turn_env())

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
        usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
        counts = [usage.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "output_tokens")]
        model = stream.model or main_model_from_usage(res.get("modelUsage"))
        return AgentOutcome(
            status="SUCCESS" if ok else str(res.get("subtype") if res.get("subtype") != "success" else "ERROR"),
            text=text or stream.partial_text,
            session=stream.session_id,
            tokens=sum(int(c or 0) for c in counts) if any(c is not None for c in counts) else None,
            cache_tokens=usage.get("cache_read_input_tokens"),
            error="" if ok else text,
            model=model,
            note=claude_model_mismatch(req.model, model) or "",
        )
