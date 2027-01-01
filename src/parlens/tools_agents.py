"""The tools that hand work to agents, and those for the tasks that run in the background."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated, Literal

import anyio
from mcp.server.mcpserver import Context  # needed at runtime for injection
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .agents import AGENTS
from .backends import AGENT_NAMES
from .caller import caller_from_context
from .folder_question import FolderAccess  # needed at runtime, too
from .tool_kit import CONSULTS, LOOKS, LOOKS_ONLINE, STOPS, WORKS, ToolKit


def add(kit: ToolKit) -> None:
    runner, agents, cfg = kit.runner, kit.agents, kit.runner.config

    @kit.agy_tool("Ask Antigravity", WORKS)
    async def ask_agy(
        prompt: str,
        folder: str,
        access: FolderAccess,
        model: str | None = None,
        mode: str = cfg.default_mode,
        timeout_s: int = cfg.default_timeout_s,
        conversation_id: str | None = None,
        caller_model: str | None = None,
        effort: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """Send a task to Antigravity CLI (agy) and wait for the response.

        For long tasks (>45s) on clients with short MCP timeouts, use ask_agy_start + ask_agy_result.

        Args:
            prompt: Task or question for Antigravity.
            folder: Project directory inside allowed_roots.
            model: Optional target Antigravity model name (see agy_models).
            mode: 'plan' (read-only, default), 'accept-edits' (can edit files), or 'auto'.
            timeout_s: Optional hard time limit in seconds. Omit it: by default there is no total limit and
                agy is only stopped after watchdog_idle_s (20 min) without any progress.
            conversation_id: Optional UUID from a previous response to continue the same session.
                Antigravity already remembers that session, so send only the new request; do not repeat earlier context.
                Continue a conversation only for the same topic: every turn re-reads its whole history, so for a
                new topic omit conversation_id. For a long conversation you will keep using, run agy_compact first.
            caller_model: Optional exact id of the model you are (e.g. 'claude-opus-5-6'), shown in the live viewer.
            effort: Optional reasoning effort: none|low|medium|high|xhigh|max. Use low for simple lookups and
                summaries, high/xhigh for deep reviews and design work. Omit to use the model's default.
        """
        return await kit.ask(
            ctx,
            prompt=prompt,
            folder=folder,
            model=model,
            mode=mode,
            timeout_s=timeout_s,
            conversation_id=conversation_id,
            caller_model=caller_model,
            tool_name="ask_agy",
            effort=effort,
        )

    @kit.agy_tool("Ask Antigravity in the background", WORKS)
    def ask_agy_start(
        prompt: str,
        folder: str,
        access: FolderAccess,
        model: str | None = None,
        mode: str = cfg.default_mode,
        timeout_s: int = cfg.default_timeout_s,
        conversation_id: str | None = None,
        caller_model: str | None = None,
        effort: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """Start an Antigravity task in the background and immediately return a job_id.

        Poll with ask_agy_result(job_id) or cancel with ask_agy_cancel(job_id).
        When passing conversation_id, send only the new request; Antigravity already has the earlier context.
        Continue a conversation only for the same topic; for a new topic omit conversation_id.
        effort: optional none|low|medium|high|xhigh|max (low for simple tasks, high/xhigh for deep work).
        """
        job_id = kit.start(
            runner.start_job,
            prompt=prompt,
            folder=folder,
            model=model,
            mode=mode,
            timeout_s=timeout_s,
            conversation_id=conversation_id,
            caller_model=caller_model,
            caller=caller_from_context(ctx),
            tool_name="ask_agy_start",
            effort=effort,
        )
        return f"job_id={job_id} | status=RUNNING | poll with ask_agy_result or cancel with ask_agy_cancel"

    if any(a != "agy" for a in agents):

        @kit.agent_tool("Ask another agent", WORKS)
        async def ask_agent(
            agent: str,
            prompt: str,
            folder: str,
            access: FolderAccess,
            model: str | None = None,
            mode: str = "plan",
            timeout_s: int | None = None,
            conversation_id: str | None = None,
            caller_model: str | None = None,
            effort: str | None = None,
            ctx: Context | None = None,
        ) -> str:
            """Send a task to another AI agent on this computer and wait for its response.

            For tasks over ~45s, or to use several agents at once, use ask_agent_start.

            Args:
                agent: 'agy' (Google Antigravity), 'claude' (Claude Code), 'codex' (OpenAI Codex) or 'opencode' (OpenCode,
                    for models of other providers), as far as installed.
                prompt: The task. The agent sees the folder but not your conversation, so say all it needs.
                folder: Project directory inside allowed_roots.
                model: Optional. agy: see agy_models. claude: an alias (opus, sonnet) or a full model id.
                    codex: a full model id. opencode: provider/model. Omit it unless the user named one.
                mode: 'plan' (read-only, default), 'accept-edits' (can edit files), or 'auto'. Only one agent
                    at a time can change files in a folder.
                timeout_s: Optional hard time limit in seconds. Omit it: a stuck agent is stopped anyway.
                conversation_id: Optional id from an earlier response of the same agent, to continue on the same
                    topic. Send only the new request then.
                caller_model: Optional exact id of the model you are, shown in the live viewer.
                effort: Optional reasoning effort: low|medium|high|xhigh|max.
            """
            return await kit.ask(
                ctx, prompt=prompt, folder=folder, model=model, mode=mode, timeout_s=timeout_s,
                conversation_id=conversation_id, caller_model=caller_model,
                tool_name="ask_agent", effort=effort, agent=agent,
            )

        @kit.agent_tool("Ask another agent in the background", WORKS)
        def ask_agent_start(
            agent: str,
            prompt: str,
            folder: str,
            access: FolderAccess,
            model: str | None = None,
            mode: str = "plan",
            timeout_s: int | None = None,
            conversation_id: str | None = None,
            caller_model: str | None = None,
            effort: str | None = None,
            ctx: Context | None = None,
        ) -> str:
            """Like ask_agent (same arguments), but in the background: returns a job_id at once.

            Get the result with ask_agy_result(job_id), stop it with ask_agy_cancel(job_id).
            """
            job_id = kit.start(
                runner.start_job, prompt=prompt, folder=folder, model=model, mode=mode, timeout_s=timeout_s,
                conversation_id=conversation_id, caller_model=caller_model, caller=caller_from_context(ctx),
                tool_name="ask_agent_start", effort=effort, agent=agent,
            )
            return f"job_id={job_id} | status=RUNNING | poll with ask_agy_result or cancel with ask_agy_cancel"

    if len(agents) > 1:

        async def ask_agents(
            prompt: str,
            folder: str,
            access: FolderAccess,
            agents: list[str] | None = None,
            timeout_s: int | None = None,
            caller_model: str | None = None,
            effort: str | None = None,
            ctx: Context | None = None,
        ) -> str:
            """Put the same question to several AI agents on this computer at once and get all their answers.

            For second opinions and comparisons. They work at the same time, don't see each other's answers and
            can't change files. If one of them fails, the others' answers still come. It takes as long as the
            slowest one: if your client stops waiting after a minute, use ask_agent_start for each agent instead.

            Args:
                prompt: The question. The agents see the folder but not your conversation, so say all they need.
                folder: Project directory inside allowed_roots.
                agents: Which ones. Omit it to ask all that are installed, except yourself.
                    ('opencode' only if the user has set opencode_model.)
                timeout_s: Optional hard time limit in seconds. Omit it: a stuck agent is stopped anyway.
                caller_model: Optional exact id of the model you are, shown in the live viewer.
                effort: Optional reasoning effort: low|medium|high|xhigh|max.
            """
            chosen = list(dict.fromkeys(agents or _others(ctx)))
            if not chosen:
                raise ToolError("There is no other agent to ask without naming it in `agents`.")
            started, calls = time.monotonic(), {agent: runner.new_call() for agent in chosen}
            answers: dict[str, str] = {}
            failed: dict[str, str] = {}

            async def one(agent: str) -> None:
                try:
                    answers[agent] = await kit.ask(
                        ctx, calls[agent], prompt=prompt, folder=folder, mode="plan", timeout_s=timeout_s,
                        caller_model=caller_model, tool_name="ask_agents", effort=effort, agent=agent,
                    )
                except ToolError as e:
                    failed[agent] = str(e)

            async with anyio.create_task_group() as group:
                for agent in chosen:
                    group.start_soon(one, agent)
            if heard := [agent for agent in chosen if not calls[agent].cancelled]:  # who pressed Stop knows it
                runner.tell_done(heard, Path(folder).expanduser().resolve(), time.monotonic() - started, failed=not answers)
            if not answers:
                reasons = list(dict.fromkeys(failed.values()))  # e.g. a folder that isn't allowed: once is enough
                raise ToolError(reasons[0] if len(reasons) == 1 else "\n\n".join(f"{AGENT_NAMES[a]}: {failed[a]}" for a in chosen))
            parts = [f"{len(answers)} of {len(chosen)} agents answered."]
            for agent in chosen:
                parts.append(f"## {AGENT_NAMES[agent]}\n" + (answers[agent] if agent in answers else f"No answer: {failed[agent]}"))
            return "\n\n".join(parts)

        def _others(ctx: Context | None) -> list[str]:
            kind = (caller_from_context(ctx) or {}).get("kind")
            return [a for a in runner.available_agents() if AGENTS[a].sender != kind and runner.backends[a].ready()]

        ask_agents.__annotations__["agents"] = Annotated[list[Literal[tuple(agents)]], Field(min_length=1)] | None
        kit.tool("Ask several agents", CONSULTS)(ask_agents)

    @kit.tool("Get the result of a background task", LOOKS)
    async def ask_agy_result(job_id: str, wait_s: int = 40) -> str:
        """Fetch the result of a background job started with ask_agy_start or ask_agent_start.

        Waits up to wait_s (1-45s). Returns status=RUNNING if still working, or the full response when DONE.
        """
        state, output = await kit.result_of(job_id, wait_s)
        if state == "RUNNING":
            return output
        return f"job_id={job_id} | status=DONE\n{output}"

    @kit.tool("Stop a background task", STOPS)
    def ask_agy_cancel(job_id: str) -> str:
        """Cancel a running background job and terminate its subprocess tree."""
        with kit.tasks.waiting(job_id):  # another tool may answer meanwhile: the app knows of this end
            if not runner.cancel_job(job_id):
                return f"job_id={job_id} | not running or unknown."
            kit.tasks.closed(job_id)
        return f"job_id={job_id} | status=CANCELLED"

    @kit.tool("List background tasks", LOOKS)
    def ask_agy_list() -> str:
        """List active and recent background jobs of every agent."""
        jobs = runner.list_jobs()
        if not jobs:
            return "No active or recent jobs."
        lines = [
            f"{j['job_id']} | {j['agent']} | {j['status']} | {j['elapsed_s']}s | {j['mode']} | {j['model']} | {j['folder']} | {j['preview']}"
            for j in jobs
        ]
        return "\n".join(lines)

    @kit.agy_tool("List Antigravity models", LOOKS_ONLINE)
    def agy_models(refresh: bool = False) -> str:
        """List available Antigravity models (cached; pass refresh=True to re-query)."""
        return kit.wrap(runner.agy.list_models, refresh=refresh)

    @kit.agy_tool("Compact an Antigravity conversation", WORKS)
    async def agy_compact(
        conversation_id: str, folder: str, access: FolderAccess,
        caller_model: str | None = None, ctx: Context | None = None,
    ) -> str:
        """Compact a long Antigravity conversation before continuing it (agy's own /compact).

        Every turn that passes conversation_id re-reads the whole history; compaction replaces it
        with a summary checkpoint, so later turns use far fewer input tokens. Worth it for long
        conversations you will keep using; not needed for short ones or before switching topics
        (start a new conversation instead). Costs one summarization call; the id stays the same.
        Waits up to 40s; if still running, returns a job_id for ask_agy_result.

        Args:
            conversation_id: UUID of the conversation to compact.
            folder: Project directory inside allowed_roots (the conversation's folder).
        """
        job_id = kit.start(runner.start_compact, conversation_id, folder, caller_model, caller_from_context(ctx))
        state, output = await kit.result_of(job_id, 40)
        if state == "RUNNING":
            return f"job_id={job_id} | status=RUNNING | compaction still running; poll with ask_agy_result"
        return f"job_id={job_id} | status=DONE\n{output}"
