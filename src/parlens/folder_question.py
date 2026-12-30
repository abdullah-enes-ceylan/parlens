"""The question whether an agent may work in a folder that isn't allowed yet, before a tool does its work.

A tool asks it by having a parameter `access: FolderAccess`. The app that calls the tool never sees
this parameter; the MCP package fills it in, and with that the question is asked (see permissions.py
for who is asked, and how).

FolderAccess has to be imported where the tool is written, at the top of the file and not only for type
checkers: the MCP package looks the name up there.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from mcp.server.elicitation import AcceptedElicitation, DeclinedElicitation, ElicitationResult
from mcp.server.mcpserver import Context  # needed at runtime for injection
from mcp.server.mcpserver.resolve import Elicit, Resolve
from pydantic import BaseModel, Field

from .caller import UNKNOWN_NAME, caller_from_context
from .permissions import can_ask
from .runner import BridgeError, FolderNotAllowed


class FolderAnswer(BaseModel):
    """The form an MCP client shows. No default: the user has to pick."""

    decision: Literal["Allow for this session", "Do not allow"] = Field(title="Access to this folder")


def _blocked_folder(folder: str, ctx: Context) -> Path | None:
    """The folder if the user should be asked about it now; None if it is allowed, invalid,
    just refused, or not one to allow with a click."""
    if ctx.mcp_server.runner.nested():
        return None  # the call is refused anyway, or stays in the allowed folders
    try:
        ctx.mcp_server.runner.check_folder(folder)
    except FolderNotAllowed as e:
        denied = ctx.mcp_server.runner.permissions.is_denied(e.path)
        return e.path if can_ask(e.path) and not denied else None
    except BridgeError:
        pass
    return None


# Resolved once per call, so the folder in the question is exactly the one an answer applies to,
# even if the path is redirected (a link) while the dialog is open.
BlockedFolder = Annotated[Path | None, Resolve(_blocked_folder)]


def ask_in_client(ctx: Context, path: BlockedFolder) -> Elicit[FolderAnswer] | None:
    """Step 1: the client's own dialog, if it has one."""
    caps = ctx.client_capabilities
    dialog = caps.elicitation if caps else None
    if dialog is None or (dialog.form is None and dialog.url is not None):
        return None
    if path is None:
        return None
    who = (caller_from_context(ctx) or {}).get("name") or UNKNOWN_NAME
    return Elicit(
        f"{who} wants to work in a folder you have not allowed yet, through Parlens:\n{path}\n"
        "This includes everything inside it, and changing files or running commands there if a "
        "tool does that.",
        FolderAnswer,
    )


def folder_access(
    ctx: Context, path: BlockedFolder, answer: Annotated[ElicitationResult[FolderAnswer], Resolve(ask_in_client)]
) -> bool:
    """Applies the dialog's answer, or asks in the viewer. The tool itself still goes through
    check_folder, which is what actually lets it in or explains why not."""
    if path is None:
        return True
    app = ctx.mcp_server
    config = app.runner.config
    if isinstance(answer, AcceptedElicitation) and isinstance(answer.data, FolderAnswer):
        if answer.data.decision == "Allow for this session":
            app.runner.permissions.allow(path)
            return True
        app.runner.permissions.deny(path)
    elif isinstance(answer, DeclinedElicitation):
        app.runner.permissions.deny(path)
    elif app.service.viewer_can_ask():  # no dialog, or it was dismissed without an answer
        app.runner.permissions.request_in_viewer(
            path, caller_from_context(ctx), app.service.base,
            config_file=config.config_file, can_save=config.follow_config_roots,
        )
    else:
        app.runner.permissions.withdraw(path)  # the viewer is gone: don't point the user at it
    return False


FolderAccess = Annotated[bool, Resolve(folder_access)]
