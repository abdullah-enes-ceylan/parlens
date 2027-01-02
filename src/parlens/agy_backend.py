"""Antigravity's CLI (agy): how it is started, what its output means, its models and their quota.

What is the same for every agent is in backends.py, git for a read-only agy in agy_git.py.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .agy_git import gate
from .agy_home import home_without_servers, new_log_file, with_home
from .backends import (
    CONVERSATION_RE,
    GIT_ANSWER,
    AgentCommand,
    AgentOutcome,
    AgentRequest,
    AgyStream,
    Backend,
    BridgeError,
    no_reply_text,
    truncate,
)
from .config import IS_WINDOWS, BridgeConfig, find_program
from .processes import agent_env
from .project_trust import agy_programs
from .quota import parse_agy

if TYPE_CHECKING:
    from .runner import AgyRunner

log = logging.getLogger("parlens.runner")
HOME_RETRY_S = 600.0  # ask again whether agy is signed in in the home without servers

MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# agy reasoning effort levels (`agy --effort`). Many agy model ids already end in a level
# (gemini-4-carbon-high, claude-opus-5-5-low), so effort is applied by swapping that suffix.
EFFORT_LEVELS = ("none", "low", "medium", "high", "xhigh", "max")
EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<level>none|low|medium|high|xhigh|max)$")
_DENIED_RE = re.compile(r"denied permission|permission check failed", re.I)
_DENIED_COMMAND_RE = re.compile(r"denied permission to run command:\s*(.+?)\s*(?:\n\s*Do not attempt|\Z)", re.I | re.S)
# `--mode plan` only tells the model to plan first, and agy drops it when it continues a
# conversation. These rules are enforced by agy itself and win over the user's own allow rules,
# with which a shell command or an MCP tool wrote files in plan mode. Being told of the rule,
# agy also goes on without the command instead of ending its turn there.
PLAN_MODE_DENY = ("write_file(*)", "command(*)", "mcp(*)")


def temp_folders() -> list[Path]:
    """The system's temp folders, which agy counts as part of every workspace."""
    names = [tempfile.gettempdir(), *(os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP"))]
    if not IS_WINDOWS:
        names.append("/tmp")
    found: list[Path] = []
    for name in filter(None, names):
        try:
            path = Path(name).resolve()
        except (OSError, RuntimeError):
            continue
        if path not in found:
            found.append(path)
    return found


def agy_settings(mode: str, folder: Path | None) -> dict[str, Any]:
    """Settings for one run of agy; they win over the user's own.

    Except in `auto`, which may do what the user may do, agy is kept to its folder: files
    elsewhere need a permission that nobody can give in print mode. The temp folders need a rule
    of their own. A deny rule can have no exceptions, so there is none for a temp folder that
    contains the folder or lies in it.
    """
    if mode == "auto":
        return {}
    deny = list(PLAN_MODE_DENY) if mode == "plan" else []
    for temp in temp_folders() if folder is not None else ():
        if not (folder.is_relative_to(temp) or temp.is_relative_to(folder)):
            deny += [f"read_file({temp.as_posix()})", f"write_file({temp.as_posix()})"]
    return {"allowNonWorkspaceAccess": False, **({"permissions": {"deny": deny}} if deny else {})}


# agy's message, on stderr and (JSON-escaped) in its result: conversation "<id>" not found
_AGY_CONVERSATION_MISSING_RE = re.compile(r'\bconversation\s+(?:\\?"[^"\n]{1,80}\\?"\s+)?not found', re.I)


def agy_conversation_missing(error_text: str) -> bool:
    """agy could not find the conversation to resume: `conversation "<id>" not found`."""
    return bool(_AGY_CONVERSATION_MISSING_RE.search(error_text or ""))


class AgyBackend(Backend):
    """agy. Unlike the other agents it has a list of models with a quota each, so a call can go on with another one."""

    id = "agy"
    cli = "agy"
    model_re = MODEL_RE
    effort_levels = EFFORT_LEVELS
    timeout_grace_s = 30

    def __init__(self, runner: AgyRunner) -> None:
        self.runner = runner
        self._cooldowns: dict[str, float] = {}
        self._cooldowns_lock = threading.Lock()
        self._home_lock = threading.Lock()
        self._home_works: bool | None = None
        self._home_asked = 0.0
        self._models_cache: tuple[float, str] | None = None
        self._models_cache_ttl_s = 300.0
        self.help_text: str | None = None  # `agy --help`, read once
        # Where agy keeps per-conversation transcripts (used to explain an empty reply).
        self.brain_dir = Path.home() / ".gemini" / "antigravity-cli" / "brain"

    @property
    def config(self) -> BridgeConfig:
        return self.runner.config

    def command(self, req: AgentRequest) -> AgentCommand:
        path = self.config.agy_path
        assert path is not None
        cmd = [
            path,
            # With a mode agy puts a command of its own in front of the message, and one like
            # /compact is then only text for the model.
            *([] if req.raw_command else ["--mode", req.mode]),
            "--print-timeout",
            f"{req.timeout_s}s",  # 0s = no limit (agy waits until the turn completes)
            "--output-format",
            "stream-json",  # one JSON event per line: life signals for the watchdog
        ]
        if req.model:
            cmd += ["--model", req.model]
        if req.effort:
            cmd += ["--effort", req.effort]
        if req.session:
            cmd += ["--conversation", req.session]
        sent = req.prompt if req.raw_command else self._literal_prompt(req.prompt)
        if self.is_current():
            if settings := agy_settings(req.mode, req.folder):
                cmd += ["--settings", json.dumps(settings)]
            if req.mode == "plan" and req.folder and not req.raw_command and self.can_look():
                cmd += ["--add-dir", str(gate(self.config.log_dir, req.folder))]
            # Through stdin: a command line is limited to ~32K characters on Windows and
            # visible to every user in the process list on Linux and macOS.
            env, home = agent_env(), None
            self.runner.check_log_dir()
            if req.mode == "plan" and (home := self._home_without_servers(req)):
                env = with_home(env, home)
            log_file = None
            if home is None and "--log-file" in (self.help_text or ""):
                log_file = new_log_file(self.config.log_dir)
                cmd += ["--log-file", str(log_file)]
            return AgentCommand(cmd, sent, env, log_file)
        if req.mode == "plan" and req.session and not req.raw_command:
            raise BridgeError(
                "This version of agy can edit files when it continues a conversation, even in plan mode. "
                "Update it with `agy update`, or start a new conversation."
            )
        return AgentCommand([*cmd, "--print", sent], None, agent_env())

    def _home_without_servers(self, req: AgentRequest) -> Path | None:
        """See agy_home.py. Only if agy is signed in there as well: asked once, without a model."""
        # Programs of a project that the user trusts are to find the user's own home.
        if not re.search(r"^\s+usage\s", self.help_text or "", re.MULTILINE) or (req.folder and agy_programs(req.folder)):
            return None
        with self._home_lock:
            if self._home_works is False and time.monotonic() - self._home_asked < HOME_RETRY_S:
                return None
            home = home_without_servers()
            if home is None or self._home_works:
                return home
            self._home_asked, self._home_works = time.monotonic(), False
            try:
                rc, out, _ = self.runner._exec_process(
                    [str(self.config.agy_path), "usage", "--json"], self.config.log_dir, 30, job=req.job, env=with_home(agent_env(), home),
                )
                self._home_works = rc == 0 and bool(parse_agy(out))
            except BridgeError as e:
                if req.job and req.job.cancelled:
                    self._home_works = None
                    raise
                self._home_asked -= HOME_RETRY_S - 60  # perhaps only a slow connection
                log.info("agy can't be used without the user's MCP servers: %s", e)
            return home if self._home_works else None

    def run_failed(self) -> None:
        """Ask again whether agy is signed in there."""
        with self._home_lock:
            self._home_works = None

    def new_stream(self) -> AgyStream:
        return AgyStream()

    def outcome(self, stream: AgyStream, returncode: int, stdout: str, req: AgentRequest) -> AgentOutcome | None:
        if returncode != 0:
            self.run_failed()
            return None
        data = stream.result
        if data is None:
            try:  # plain `--output-format json` output (also used by test doubles)
                legacy = json.loads(stdout)
                data = legacy if isinstance(legacy, dict) else None
            except ValueError:
                data = None
        if data is None:
            return None
        status = str(data.get("status") or "UNKNOWN")
        conv = data.get("conversation_id")
        response = str(data.get("response") or "").strip()
        stream.result = data
        no_reply = None
        if not response:
            # agy ended its turn without writing a reply, typically because a step failed (e.g. a
            # shell command was refused in plan mode). The stream often only says that it failed.
            reason = self._transcript_last_error(conv or req.session) or stream.last_error or ""
            if status == "SUCCESS" and not req.raw_command:
                command = _DENIED_COMMAND_RE.search(reason)
                no_reply = {
                    "agent": self.id,
                    "mode": req.mode,
                    "denied": bool(_DENIED_RE.search(reason)),
                    "command": truncate(" ".join(command.group(1).split()), 300) if command else None,
                    "detail": truncate(reason, 600) or None,
                }
                response = no_reply_text(no_reply)
            elif status == "SUCCESS" and "checkpoint" in stream.step_types:  # /compact has nothing to say
                response = "The conversation is compacted: later turns read a summary instead of its whole history."
            else:
                response = "[bridge] agy ended its turn without a reply." + (
                    f" Last step error: {truncate(reason, 600)}" if reason else ""
                )
        note = ""
        if req.raw_command and req.prompt == "/compact" and status == "SUCCESS" and "checkpoint" not in stream.step_types:
            note = "Warning: agy did not report a context checkpoint; the conversation may not be compacted."
        return AgentOutcome(
            status=status, text=response, session=conv, tokens=stream.tokens("total_tokens"),
            cache_tokens=stream.tokens("cache_read_tokens"), error=str(data.get("error") or ""), note=note,
            no_reply=no_reply,
        )

    def session_missing(self, error: str) -> bool:
        return agy_conversation_missing(error)

    def may_go_on(self, end: AgentOutcome, req: AgentRequest) -> bool:
        """Whether to give agy another turn after it ended without a reply (see GO_ON_PROMPT)."""
        return bool(
            end.no_reply and end.no_reply["denied"] and end.session
            # An older agy can write files when it continues a conversation in plan mode.
            and (req.mode != "plan" or self.is_current())
        )

    def default_model(self) -> str | None:
        return self.config.default_model

    def is_current(self) -> bool:
        """Whether agy has `--settings` (plan mode's write ban); such versions also read stdin."""
        if self.help_text is None:
            try:
                rc, out, err = self.runner._exec_process([str(self.config.agy_path), "--help"], Path.home(), 15)
            except BridgeError:
                return True  # can't tell: use the safe way; if agy is broken, the call itself says so
            if "--print" not in out + err:
                return True  # an error or nothing, not the help text: as above, and ask again next time
            self.help_text = out + err
        return "--settings" in self.help_text

    def can_look(self) -> bool:
        """Whether read-only agy gets git's history, a search and the list of files (see agy_git.py)."""
        return bool(
            self.config.agy_path and self.is_current() and "--add-dir" in (self.help_text or "") and find_program("git")
        )

    # Prepended to prompts that start with "/" so agy treats them as text for the model.
    SLASH_GUARD_PREFIX = "Request (literal text, not a command):\n"

    def _literal_prompt(self, prompt: str) -> str:
        """Stop a prompt that starts with "/" from running as an agy slash command.

        In print mode agy executes a leading "/command" itself (e.g. /model, /config)
        instead of sending it to the model. agy's --disable-slash-commands would prevent
        that, but it also silently disables --mode plan (agy warns: "--mode plan has no
        effect while slash command expansion is disabled"), which would drop the bridge's
        read-only default. A short text prefix keeps plan mode intact.
        """
        if self.config.allow_agy_slash_commands or not prompt.lstrip().startswith("/"):
            return prompt
        return self.SLASH_GUARD_PREFIX + prompt

    def _transcript_last_error(self, conversation_id: str | None) -> str | None:
        """Error of the conversation's last step, or of a tool that ran along with it, read from
        agy's own transcript log (best effort)."""
        if not conversation_id or not CONVERSATION_RE.fullmatch(conversation_id):
            return None
        path = self.brain_dir / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            with path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 65536))
                tail = f.read().decode("utf-8", errors="replace")
        except OSError:
            return None
        for line in reversed(tail.splitlines()):
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # first line of the tail may be cut
            if not isinstance(rec, dict):
                return None
            if str(rec.get("status") or "").upper() == "ERROR" and isinstance(rec.get("error"), str):
                return None if GIT_ANSWER in rec["error"] else rec["error"].strip()
            if rec.get("type") != "GENERIC":  # not a tool's result: what is before it is older
                return None
        return None

    def list_models(self, refresh: bool = False) -> str:
        now = time.monotonic()
        if not refresh and self._models_cache and (now - self._models_cache[0]) < self._models_cache_ttl_s:
            return self._models_cache[1]
        if not self.config.agy_path or not Path(self.config.agy_path).is_file():
            raise BridgeError(f"Antigravity CLI (agy) not found: {self.config.agy_path!r}")
        rc, out, err = self.runner._exec_process([self.config.agy_path, "models"], Path.home(), 60)
        if rc != 0:
            raise BridgeError(
                f"agy models failed (exit {rc})\n"
                f"--- stderr ---\n{truncate(err.strip(), self.config.max_err_chars, tail=True)}"
            )
        text = out.strip() or "(empty output)"
        self._models_cache = (now, text)
        return text

    def list_model_entries(self, refresh: bool = False) -> list[dict[str, Any]]:
        """Parse `agy models` output into structured entries for UI dropdowns."""
        text = self.list_models(refresh=refresh)
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for line in text.splitlines():
            if "\t" not in line:
                continue
            model_id, label = line.split("\t", 1)
            model_id = model_id.strip()
            label = label.strip() or model_id
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            entries.append({
                "id": model_id,
                "label": label,
                "blocked": self.runner.is_model_blocked(model_id),
            })
        return entries

    def model_ids(self) -> set[str] | None:
        try:
            text = self.list_models()
        except BridgeError:
            return None
        ids = {line.split("\t", 1)[0].strip() for line in text.splitlines() if "\t" in line}
        return ids or None

    def _apply_effort(
        self, model: str | None, effort: str | None, strict: bool
    ) -> tuple[str | None, str | None]:
        """Return (model id to run, value for --effort or None).

        - no effort requested: unchanged
        - no model (agy default): pass --effort
        - model id ending in a level (gemini-4-carbon-high): swap the suffix
          (-> gemini-4-carbon-low) so the id and the flag can't contradict each other
        - other model ids (e.g. orchestrators): pass --effort
        A level the model family doesn't offer is an error for the requested model
        (strict) and leaves fallback models on their own level.
        """
        if not effort:
            return model, None
        if model is None:
            return None, effort
        m = EFFORT_SUFFIX_RE.match(model)
        if not m:
            return model, effort
        if m["level"] == effort:
            return model, None
        target = f"{m['base']}-{effort}"
        ids = self.model_ids()
        if ids is None or target in ids:
            return target, None
        if strict:
            offered = sorted(
                {mm["level"] for i in ids if (mm := EFFORT_SUFFIX_RE.match(i)) and mm["base"] == m["base"]},
                key=EFFORT_LEVELS.index,
            )
            raise BridgeError(
                f"{m['base']} has no '{effort}' effort level. Available: {', '.join(offered) or 'unknown'} "
                "(see agy_models)."
            )
        return model, None

    def _is_cooling_down(self, model: str) -> bool:
        now = time.monotonic()
        with self._cooldowns_lock:
            until = self._cooldowns.get(model)
            if until is None:
                return False
            if now >= until:
                self._cooldowns.pop(model, None)
                return False
            return True

    def mark_cooldown(self, model: str) -> None:
        until = time.monotonic() + self.config.quota_cooldown_s
        with self._cooldowns_lock:
            self._cooldowns[model] = until
        log.warning("model %s placed on quota cooldown for %ss", model, self.config.quota_cooldown_s)

    def candidates(self, model: str | None, effort: str | None) -> list[tuple[str | None, str | None]]:
        """(model, --effort value) to try in turn: the requested one, then the fallbacks, without
        those that are blocked or whose quota was just used up."""
        # Effort comes first, because it can change the id; a fallback keeps its own level if it
        # doesn't have the wanted one.
        primary, primary_flag = self._apply_effort(model or self.config.default_model, effort, strict=True)
        if primary and self.runner.is_model_blocked(primary):
            raise BridgeError(f"Model is blocked by bridge policy (quota protection): {primary}.")
        chain = [] if primary and self._is_cooling_down(primary) else [(primary, primary_flag)]
        seen = {primary}
        for fallback in filter(MODEL_RE.fullmatch, self.config.fallback_models):
            cand, flag = self._apply_effort(fallback, effort, strict=False)
            if cand and cand not in seen and not self.runner.is_model_blocked(cand) and not self._is_cooling_down(cand):
                chain.append((cand, flag))
                seen.add(cand)
        # If every model is on cooldown, still try the requested one so the user gets a clear error.
        return chain or [(primary, primary_flag)]
