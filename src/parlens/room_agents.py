"""The agents of a room: which there are, whom a message is for, and their model, effort and mode.

Works on the settings it is given and stores nothing; that is what room.py does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .agents import AGENTS
from .agy_backend import EFFORT_LEVELS, EFFORT_SUFFIX_RE
from .backends import AGENT_NAMES, Backend, BridgeError
from .config import BridgeConfig
from .runner import ALLOWED_MODES, BACKENDS, AgyRunner

_APOSTROPHES = "'\u2019"


def _mention_re(names: str) -> re.Pattern[str]:
    # Skip addresses, longer words (@claude.ai, @claude-code, x@all) and possessives (@claude's, @claude'un).
    return re.compile(rf"(?<!\w)@({names})(?![\w{_APOSTROPHES}]|[.-]\w)", re.I)


MENTION_ALL_RE = _mention_re("all|herkes|both|ikisi")


@dataclass(frozen=True)
class RoomAgent:
    """What rooms need to know about an agent, besides how to run it (its Backend)."""

    backend: type[Backend]
    sender: str  # its name in the room file
    mention: re.Pattern[str]
    session_fields: tuple[str, str]  # where a room keeps its conversation and the last message it read


# Every agent a room can have, in the order in which they are listed and take turns.
ROOM_AGENTS: dict[str, RoomAgent] = {
    a.id: RoomAgent(BACKENDS[a.id], a.sender, _mention_re("|".join(a.mentions)), a.session_fields) for a in AGENTS.values()
}
DEFAULT_MEMBERS = ("agy", "claude")  # also of rooms from before they had a list of members
MODE_ORDER = ("plan", "accept-edits", "auto")


def room_members(meta: dict[str, Any]) -> list[str]:
    """The agents of a room, in the order of ROOM_AGENTS; one that this version doesn't know is left out."""
    members = meta.get("members")
    if not isinstance(members, list):
        members = DEFAULT_MEMBERS
    return [a for a in ROOM_AGENTS if a in members]


def resolve_targets(
    text: str, explicit_target: str | None = None, members: Iterable[str] = DEFAULT_MEMBERS
) -> set[str]:
    """The agents a message is for: all members, or the ones it names (members or not)."""
    if explicit_target == "none":
        return set()
    if explicit_target in ("all", "both"):
        return set(members)
    if explicit_target in ROOM_AGENTS:
        return {explicit_target}
    if MENTION_ALL_RE.search(text):
        return set(members)
    return {a for a, info in ROOM_AGENTS.items() if info.mention.search(text)}


class RoomSettings:
    """What each agent of a room can be set to, and what it starts with."""

    def __init__(self, config: BridgeConfig, runner: AgyRunner) -> None:
        self.config = config
        self.runner = runner

    def capabilities(self) -> dict[str, Any]:
        return {
            "agy_cli": bool(self.config.agy_path and Path(self.config.agy_path).is_file()),
            "claude_cli": self.can_run("claude"),
            "claude_mode": "cli" if self.can_run("claude") else "mcp",
            "agents": [{"id": a, "name": AGENT_NAMES[a], "installed": self.installed(a)} for a in ROOM_AGENTS],
            "allowed_roots": [str(r) for r in self.config.refresh_allowed_roots()],
        }

    def installed(self, agent: str) -> bool:
        if agent == "agy":
            return bool(self.config.agy_path and Path(self.config.agy_path).is_file())
        return agent in self.runner.backends

    def can_run(self, agent: str) -> bool:
        """Whether rooms can run this agent themselves (its CLI is installed)."""
        return agent in self.runner.backends

    def check_member(self, agent: Any) -> None:
        """Refuse an agent that could not answer in a room."""
        if not isinstance(agent, str) or agent not in ROOM_AGENTS:
            raise BridgeError(
                f"Unknown agent: {agent!r}. Allowed: {', '.join(ROOM_AGENTS)}",
                code="agent_unknown", agent=str(agent),
            )
        if not self.installed(agent) and agent != "claude":  # Claude can also answer through Claude Desktop
            raise BridgeError(
                f"{AGENT_NAMES[agent]} CLI not found. Install it, or set {agent}_path in config.json, and restart Parlens.",
                code="agent_missing", agent=agent,
            )

    def agy_model_families(self, refresh: bool = False) -> list[dict[str, Any]]:
        """`agy models` grouped into families: gemini-helium-{low,medium,...} -> one entry."""
        families: dict[str, dict[str, Any]] = {}
        for e in self.runner.agy.list_model_entries(refresh=refresh):
            m = EFFORT_SUFFIX_RE.match(e["id"])
            base = m["base"] if m else e["id"]
            label = re.sub(r"\s*\([^)]*\)\s*$", "", e["label"]) if m else e["label"]
            fam = families.setdefault(base, {"base": base, "label": label or base, "levels": [], "blocked": True})
            if m and m["level"] not in fam["levels"]:
                fam["levels"].append(m["level"])
            fam["blocked"] = fam["blocked"] and bool(e["blocked"])
        for fam in families.values():
            fam["levels"].sort(key=EFFORT_LEVELS.index)
        return list(families.values())

    @staticmethod
    def _pick_level(levels: list[str], wanted: str | None) -> str | None:
        if not levels:
            return None
        if wanted in levels:
            return wanted
        if "medium" in levels:
            return "medium"
        return levels[len(levels) // 2]

    def _default_mode(self) -> str:
        mode = str(self.config.default_mode or "plan")
        return mode if mode in ALLOWED_MODES else "plan"

    def default_agy_settings(self) -> tuple[dict[str, Any], str | None]:
        """Resolve config.room_agy_model (a name fragment) against `agy models`.

        Returns (settings, note); note says why another model was picked.
        """
        wanted = str(getattr(self.config, "room_agy_model", "") or "").strip()
        effort = str(getattr(self.config, "room_effort", "") or "").strip().lower() or None
        settings: dict[str, Any] = {"model": self.config.default_model, "effort": effort, "mode": self._default_mode()}
        try:
            usable = [f for f in self.agy_model_families() if not f["blocked"]]
        except (BridgeError, OSError):
            return settings, None  # agy unavailable: keep agy's own default model
        if not usable:
            return settings, None
        w = wanted.lower()
        pick = None
        if w:
            pick = next((f for f in usable if w == f["base"].lower()), None) or next(
                (f for f in usable if w in f["base"].lower() or w in f["label"].lower()), None
            )
        note = None
        if pick is None:
            pick = usable[0]
            if w:
                note = f"Antigravity default model '{wanted}' was not found; using {pick['label']}."
        level = self._pick_level(pick["levels"], effort)
        settings["model"] = f"{pick['base']}-{level}" if level else pick["base"]
        settings["effort"] = level
        return settings, note

    def default_settings(self, agent: str) -> dict[str, Any]:
        """The settings of an agent other than agy in a new room."""
        effort = str(self.config.room_effort or "").strip().lower()
        levels = ROOM_AGENTS[agent].backend.effort_levels
        return {
            "model": getattr(self.config, f"room_{agent}_model", None) or getattr(self.config, f"{agent}_model", None) or None,
            "effort": effort if effort in levels else "medium" if "medium" in levels else None,
            "mode": self._default_mode(),
        }

    def agents_from_meta(self, meta: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Each member's settings; rooms created before per-agent settings are read from
        their old single `mode` / `agy_model` / `claude_model` fields."""
        saved = meta.get("agents")
        if not isinstance(saved, dict):
            saved = {}
        result: dict[str, dict[str, Any]] = {}
        for agent in room_members(meta):
            if isinstance(saved.get(agent), dict):
                result[agent] = dict(saved[agent])
                continue
            model = meta.get(f"{agent}_model") or None
            if agent == "agy":
                m = EFFORT_SUFFIX_RE.match(model) if model else None
                result[agent] = {"model": model, "effort": m["level"] if m else None}
            else:
                default = self.default_settings(agent)
                result[agent] = {"model": model or default["model"], "effort": default["effort"]}
            result[agent]["mode"] = str(meta.get("mode") or "plan")
        return result

    def room_options(self, refresh: bool = False) -> dict[str, Any]:
        """Choices for the room settings bar."""
        agy: dict[str, Any] = {"available": False, "families": [], "error": None}
        try:
            agy["families"] = self.agy_model_families(refresh=refresh)
            agy["available"] = True
        except (BridgeError, OSError) as e:
            agy["error"] = str(e)
        return {
            "modes": [m for m in MODE_ORDER if m in ALLOWED_MODES],
            "agy": agy,
            "claude": {
                "available": self.can_run("claude"),
                "models": list(getattr(self.config, "room_claude_models", []) or []),
                "efforts": list(ROOM_AGENTS["claude"].backend.effort_levels),
            },
            **{
                a: {
                    "available": self.can_run(a),
                    "models": self.runner.list_cli_models(a, refresh=refresh),
                    "efforts": list(info.backend.effort_levels),
                    "needs_model": self.can_run(a) and not self.runner.backends[a].ready(),
                }
                for a, info in ROOM_AGENTS.items() if a not in ("agy", "claude")
            },
        }

    def check_model(self, agent: str, model: str, ids: set[str] | None) -> None:
        """Refuse a model that is malformed (it becomes a command-line argument), blocked or unknown."""
        if not ROOM_AGENTS[agent].backend.model_re.fullmatch(model):
            raise BridgeError(f"Invalid {AGENT_NAMES[agent]} model: {model!r}", code="model_invalid", model=model)
        if self.runner.is_model_blocked(model):
            raise BridgeError(f"Model is blocked by bridge policy: {model}", code="model_blocked", model=model)
        if ids is not None and model not in ids:
            raise BridgeError(f"Unknown Antigravity model: {model} (see agy models).", code="model_unknown", model=model)

    @staticmethod
    def changed(
        agent: str, cur: dict[str, Any], model: str | None, effort: str | None, mode: str | None, ids: set[str] | None
    ) -> dict[str, Any]:
        """An agent's settings after a change; None leaves a setting as it is. `ids`: agy's models, if known."""
        new = dict(cur)
        if model:
            new["model"] = model
        elif model == "" and agent not in ("agy", "claude"):
            new["model"] = None  # back to the CLI's own default
        if effort is not None:
            new["effort"] = effort
        elif model and agent == "agy":
            new["effort"] = None  # set from the new id's level below, if it has one
        if agent == "agy" and new.get("model"):
            # The level is part of agy model ids (gemini-helium-medium): keep them in step.
            m = EFFORT_SUFFIX_RE.match(str(new["model"]))
            if m and effort and effort != m["level"]:  # an explicit effort wins over the id's level
                target = f"{m['base']}-{effort}"
                if ids is not None and target not in ids:
                    raise BridgeError(f"{m['base']} has no '{effort}' effort level.", code="effort_invalid", effort=effort)
                new["model"], m = target, EFFORT_SUFFIX_RE.match(target)
            if m:
                new["effort"] = m["level"]
        if mode is not None:
            new["mode"] = mode
        return new
