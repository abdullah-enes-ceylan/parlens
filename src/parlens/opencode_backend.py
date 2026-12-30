"""OpenCode's CLI: a coding agent for the models of many providers, with the keys the user gave it.

OpenCode has no mode that only reads: its own plan agent may run any command. So Parlens brings
agents of its own, one for each mode, whose rules OpenCode enforces. A setting that OpenCode
doesn't know it leaves out without a word, and the agent may then do everything. So nothing that
has limits starts before OpenCode itself has said that exactly these rules are in force.

How far its file tools reach is not only up to the rules: OpenCode lets them into the whole work tree
that git names, and the .git/config of a stranger's project can name any folder. So where there
are limits, OpenCode finds no git at all, and the folder is the limit. The history it reads through
a tool of Parlens (opencode_git.py).

Seen with opencode 2.7.0 on Windows.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .backends import AgentCommand, AgentOutcome, AgentRequest, Backend, BridgeError, _find_cli, token_sum, truncate
from .config import IS_WINDOWS, find_program
from .opencode_git import FOLDER_ENV, SERVER, TOOL_ID, server
from .processes import agent_env

if TYPE_CHECKING:
    from .runner import AgyRunner

Rule = dict[str, str]

# As far as their names say it; the page has the same (FREE_MODEL_RE in web/rooms.js).
FREE_MODEL_RE = re.compile(r"(?:^|[-_:/ ])free(?:$|[#:])|/big-pickle\b", re.I)


def _allow(action: str, resource: str = "*") -> Rule:
    return {"action": action, "resource": resource, "effect": "allow"}


def _deny(action: str, resource: str = "*") -> Rule:
    return {"action": action, "resource": resource, "effect": "deny"}


# Of several rules that fit, the last one counts. `*` also stands for `/`.
_READS = [
    _deny("*"),
    _allow("read"), _deny("read", "*.env"), _deny("read", "*.env.*"), _allow("read", "*.env.example"),
    _allow("glob"), _allow("grep"), _allow(TOOL_ID),
]
# A hook or a setting in .git starts programs. The folder has more names than one: in capitals, which
# macOS doesn't mind and OpenCode does; and on Windows GIT~1 and .git::$INDEX_ALLOCATION.
_GIT = [f".{g}{i}{t}" for g in "gG" for i in "iI" for t in "tT"]
_NOT_IN_GIT = [
    _deny("edit", p) for p in (
        *(p for git in _GIT for p in (git, f"{git}/*", f"*/{git}", f"*/{git}/*")), "*~?", "*~?/*", *(["??*:*"] if IS_WINDOWS else []),  # not the one in C:/
    )
]
RULES: dict[str, list[Rule]] = {
    "plan": [*_READS, _deny("external_directory")],
    "accept-edits": [*_READS, _allow("edit"), *_NOT_IN_GIT, _deny("external_directory")],
    "auto": [_allow("*"), _deny("question")],  # nobody could answer
}
# The tools that these rules let through, for a look at what really ran.
TOOLS = {"plan": {"read", "glob", "grep", TOOL_ID}}
TOOLS["accept-edits"] = TOOLS["plan"] | {"write", "edit", "patch"}
AGENTS = {
    f"parlens-{mode}": {"mode": "primary", "description": f"Parlens, {mode}", "permissions": rules}
    for mode, rules in RULES.items()
}

SESSION_LIMIT = 10_000  # conversations of a project to look through
_MISSING = "OpenCode has no conversation"
_ENDINGS = (".exe", ".cmd", ".bat", ".com")


def discover_opencode_path(configured: str | None = None) -> str | None:
    """Locate the OpenCode CLI (`opencode`) if installed."""
    ending = ".exe" if IS_WINDOWS else ""
    candidates = [Path.home() / ".opencode" / "bin" / f"opencode{ending}"]
    if IS_WINDOWS:
        candidates.insert(0, Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "npm" / "opencode.cmd")
    else:
        candidates += [Path("/usr/local/bin/opencode"), Path("/opt/homebrew/bin/opencode")]
    found = _find_cli("opencode", configured, candidates)
    if found and Path(found).suffix.lower() == ".cmd":
        # npm's script stays the same when OpenCode is updated; the program behind it doesn't.
        program = Path(found).parent / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
        if program.is_file():
            return str(program)
    return found


def _in_force(rules: list[Rule], known: Any) -> bool:
    """Whether an agent with the rules `known` keeps to `rules`: all of them are there, in their
    order, and after them come only more bans (OpenCode adds one for its browser)."""
    if not isinstance(known, list):
        return False
    ends = [i for i in range(len(rules), len(known) + 1) if known[i - len(rules): i] == rules]
    return bool(ends) and all(isinstance(r, dict) and r.get("effect") == "deny" for r in known[ends[-1]:])


def _planted_programs(folder: Path) -> list[str]:
    """Files that OpenCode would start instead of git and ripgrep: on Windows it looks in the folder first."""
    if not IS_WINDOWS:
        return []
    endings = {*_ENDINGS, *os.environ.get("PATHEXT", "").lower().split(";")} - {""}
    try:
        names = os.listdir(folder)
    except OSError as e:
        raise BridgeError(f"The folder can't be read: {e}") from None
    return sorted(n for n in names if Path(n).stem.lower() in ("git", "rg") and Path(n).suffix.lower() in endings)


def _instructions(folder: Path) -> list[str]:
    """The project's notes for agents. OpenCode leaves them out along with the project's settings."""
    if re.search(r"[*?\[\]{}!]", folder.as_posix()):
        return []  # OpenCode takes these signs for a pattern, or for something to fill in
    for name in ("AGENTS.md", "CLAUDE.md"):
        path = folder / name
        if path.is_symlink() or path.exists():
            # A link could bring a file from anywhere into the prompt.
            inside = not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(folder)
            return [path.as_posix()] if inside else []
    return []


class OpenCodeStream:
    """Incremental parser for `opencode run --format json` (one JSON event per line).

    Each step of the model begins with step_start and ends with step_finish (part.reason: "stop",
    or "tool-calls" when it goes on; part.tokens). In between: text, and tool_use once a tool is
    done (part.tool, part.state.status: "completed" or "error"). An `error` event has error.message.
    """

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.messages: list[tuple[str, str]] = []  # (id of the model's message, text)
        self.steps = 0
        self.tools: list[str] = []  # the ones that ran, not those that were refused
        self.usage: dict[str, int] = {}
        self.completed = False
        self.error: dict[str, Any] | None = None

    def feed(self, line: str) -> tuple[str | None, bool]:
        """Consume one line; return (label for the live view or None, whether a step finished)."""
        try:
            ev = json.loads(line)
        except ValueError:
            return None, False
        if not isinstance(ev, dict):
            return None, False
        self.session_id = str(ev.get("sessionID") or "") or self.session_id
        kind, part = ev.get("type"), ev.get("part") if isinstance(ev.get("part"), dict) else {}
        if kind == "step_start":
            self.completed = False
            return "thinking", False
        if kind == "text":
            if text := str(part.get("text") or "").strip():
                self.messages.append((str(part.get("messageID") or ""), text))
            return "writing response", False
        if kind == "tool_use":
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            tool = str(part.get("tool") or "tool")
            if state.get("status") != "error":
                self.tools.append(tool)
            self.steps += 1
            return _describe_tool(tool, state.get("input")), True
        if kind == "step_finish":
            self._count(part.get("tokens"))
            self.completed = part.get("reason") != "tool-calls"
            return "finishing" if self.completed else "thinking", False
        if kind == "error":
            error = ev.get("error")
            self.error = error if isinstance(error, dict) else {"message": str(error or "unknown error")}
            return "finishing", False
        return None, False

    def _count(self, tokens: Any) -> None:
        if not isinstance(tokens, dict):
            return
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        for name, values in (
            ("new", (tokens.get("input"), tokens.get("output"), tokens.get("reasoning"), cache.get("write"))),
            ("cached", (cache.get("read"),)),
        ):
            self.usage[name] = self.usage.get(name, 0) + (token_sum(*values) or 0)

    @property
    def ended(self) -> bool:
        return self.completed or self.error is not None

    @property
    def partial_text(self) -> str:
        return "\n\n".join(text for _, text in self.messages)

    @property
    def answer(self) -> str:
        """The last message, without the remarks made on the way to it."""
        return "\n\n".join(text for i, text in self.messages if i == self.messages[-1][0])


def _describe_tool(tool: str, given: Any) -> str:
    if isinstance(given, dict):
        if tool == TOOL_ID and given.get("command"):
            return truncate(" ".join(str(given["command"]).split()), 80)
        for key in ("path", "pattern", "command", "url", "query", "description"):
            if given.get(key):
                return f"{tool}: {truncate(' '.join(str(given[key]).split()), 80)}"
    return tool


class OpenCodeBackend(Backend):
    id = "opencode"
    cli = "opencode"
    # provider/model, where the model's name can have more of these, and maybe #variant
    model_re = re.compile(r"^(?=.{3,200}$)[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9@][A-Za-z0-9._:@+-]*)+(?:#[A-Za-z0-9._-]+)?$")
    session_re = re.compile(r"^ses_[A-Za-z0-9]{8,64}$")
    session_form = "ses_..."

    def __init__(self, path: str, runner: AgyRunner) -> None:
        self.path = path
        self.runner = runner
        self._checked: tuple[str, int, int] | None = None  # the program whose rules were seen to hold
        self._check_lock = threading.Lock()

    # --- What it may run on ---------------------------------------------------------------

    def default_model(self) -> str | None:
        return self.runner.config.opencode_model or None

    def ready(self) -> bool:
        return bool(self.runner.config.opencode_model)

    def can_look(self) -> bool:
        """Its own commands are off, because some that look harmless write files (git diff > x)."""
        return bool(find_program("git"))

    def check_run(self, folder: Path, mode: str, model: str | None) -> None:
        if model is None:
            # Without one OpenCode takes a free model, and some of those learn from what they are sent.
            model = self.default_model()
            if model is None:
                raise BridgeError(
                    "No model is chosen for OpenCode. In a room the user chooses one in OpenCode's settings there. For a call "
                    "ask the user which one to use (`opencode models` in a terminal lists them) and pass it as `model` "
                    "(provider/model), or the user sets opencode_model in the Parlens config."
                )
            if not self.model_re.fullmatch(model) or self.runner.is_model_blocked(model):
                raise BridgeError(f"opencode_model in the Parlens config can't be used: {model!r}. It has to be provider/model.")
        if planted := _planted_programs(folder):
            raise BridgeError(
                f"OpenCode was not started: it would run {', '.join(planted)} from {folder} instead of the real program. "
                "Use another agent for this folder."
            )

    # --- Starting it ----------------------------------------------------------------------

    def _env(self, folder: Path | None = None, *, git: bool = False) -> dict[str, str]:
        config: dict[str, Any] = {"agents": AGENTS, "snapshots": False}
        if folder is not None and (files := _instructions(folder)):
            config["instructions"] = files
        env = agent_env()
        if folder is not None and not git and self.can_look():
            config["mcp"] = {"servers": {SERVER: server()}}
            env[FOLDER_ENV] = str(folder)
        if not git:
            env.pop("GIT_WORK_TREE", None)
            env["GIT_DIR"] = str(self.runner.config.log_dir.absolute() / "no-git-here")  # there is none
        return {
            **env,
            "OPENCODE_CONFIG_CONTENT": json.dumps(config),
            # The project's settings could start programs and change the rules. (The first name wins if both are set.)
            "OPENCODE_CONFIG_PROJECT_DISABLE": "1", "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
        }

    def command(self, req: AgentRequest) -> AgentCommand:
        folder = req.folder
        assert folder is not None
        if req.mode != "auto":
            self.check_rules(req.job)
        # --standalone: else it leaves a server running that has other settings.
        cmd = [self.path, "run", "--standalone", "--format", "json", "--agent", f"parlens-{req.mode}"]
        model = req.model or self.default_model()
        if model is None:
            raise BridgeError("No model is chosen for OpenCode.")
        cmd += ["--model", model]
        if req.session:
            self._check_session(req.session, folder, req)
            cmd += ["--session", req.session]
        else:
            cmd += ["--title", "Parlens"]  # otherwise the model is asked a second time, for a title
        return AgentCommand(cmd, req.prompt, self._env(folder, git=req.mode == "auto"))

    def _ask(self, args: list[str], folder: Path, job: Any = None, *, git: bool = False) -> Any:
        """What an OpenCode command that prints JSON says; BridgeError if it doesn't."""
        rc, out, err = self.runner._exec_process([self.path, *args], folder, 30, job=job, env=self._env(git=git), label=self.cli)
        try:
            if rc != 0:
                raise ValueError(err.strip() or f"exit code {rc}")
            return json.loads(out)
        except ValueError as e:
            raise BridgeError(f"`opencode {' '.join(args[:2])}` failed: {truncate(str(e), 300)}") from None

    def check_rules(self, job: Any = None) -> None:
        """Refuse to go on unless OpenCode says that our agents have our rules."""
        try:
            stat = Path(self.path).stat()
        except OSError as e:
            raise BridgeError(f"OpenCode can't be started: {e}") from None
        program = (self.path, stat.st_size, stat.st_mtime_ns)
        with self._check_lock:
            if self._checked == program:
                return
            # In our own folder: here a project has no programs lying around.
            self.runner.check_log_dir()
            said = self._ask(["debug", "agents", "--standalone"], self.runner.config.log_dir, job)
            agents = {a.get("id"): a.get("permissions") for a in said if isinstance(a, dict)} if isinstance(said, list) else {}
            for mode in TOOLS:
                if not _in_force(RULES[mode], agents.get(f"parlens-{mode}")):
                    raise BridgeError(
                        "OpenCode was not started: this version of OpenCode doesn't keep to the limits Parlens sets, so it "
                        f"could change files in `{mode}` mode. Use another agent, and look for an update of Parlens."
                    )
            self._checked = program

    def _check_session(self, session: str, folder: Path, req: AgentRequest) -> None:
        """OpenCode would begin an empty conversation for an id it doesn't know, and go on with one
        from another folder over there; both without a word."""
        # With and without git a folder counts to another project, each with its own list.
        for git in (req.mode == "auto", req.mode != "auto"):
            known = self._ask(
                ["session", "list", "--standalone", "--format", "json", "--max-count", str(SESSION_LIMIT)], folder, req.job, git=git
            )
            if not isinstance(known, list):
                raise BridgeError("`opencode session list` gave no list.")
            found = next((s for s in known if isinstance(s, dict) and s.get("id") == session), None)
            if found is not None:
                place = str(found.get("directory") or "")
                if not place or os.path.normcase(Path(place).resolve()) != os.path.normcase(folder):
                    raise BridgeError(
                        f"This OpenCode conversation belongs to another folder: {place or 'unknown'}. Omit conversation_id here."
                    )
                return
            if len(known) >= SESSION_LIMIT:
                raise BridgeError(f"OpenCode has too many conversations here to look for {session}.")
        raise BridgeError(f"{_MISSING} {session} in this folder. Omit conversation_id to start a new one.")

    # --- What came of it ------------------------------------------------------------------

    def new_stream(self) -> OpenCodeStream:
        return OpenCodeStream()

    def outcome(self, stream: OpenCodeStream, returncode: int, stdout: str, req: AgentRequest) -> AgentOutcome | None:
        usage: dict[str, Any] = {
            "session": stream.session_id, "tokens": stream.usage.get("new"), "cache_tokens": stream.usage.get("cached"),
        }
        if req.mode in TOOLS and (broken := sorted(set(stream.tools) - TOOLS[req.mode])):
            self._checked = None
            said = (
                f"OpenCode used {', '.join(f'`{t}`' for t in broken)}, which `{req.mode}` mode does not allow. "
                "Look at what it changed, and don't use this version of OpenCode through Parlens."
            )
            return AgentOutcome(status="ERROR", text=said, error=said, **usage)
        problem = ""
        if stream.error is not None:
            problem = str(stream.error.get("message") or stream.error.get("type") or "unknown error")
            if stream.error.get("type") == "provider.no-route":
                problem += " (`opencode models` lists the ones that can be used)"
        if stream.completed:
            note = f"OpenCode reported a problem after its answer: {problem}" if problem else ""
            return AgentOutcome(status="SUCCESS", text=stream.answer if stream.messages else "", note=note, **usage)
        if not problem:
            return None
        said = stream.partial_text
        return AgentOutcome(status="ERROR", text=f"{said}\n\n{problem}" if said else problem, error=problem, **usage)

    def session_missing(self, error: str) -> bool:
        return _MISSING in (error or "")

    def models_command(self) -> list[str]:
        return [self.path, "models", "--standalone"]

    def parse_models(self, out: str) -> list[str]:
        return [line.strip() for line in out.splitlines() if self.model_re.fullmatch(line.strip())]
