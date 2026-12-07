"""Workspace, GitHub and inline-completion endpoints for the interactive UI."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse

from ghuumi.agent.repository import GithubRepository, GitRepository
from ghuumi.agent.tools import ApprovalRequest
from ghuumi.agent.untrusted import neutralize_control_tokens
from ghuumi.agent.workspace import Workspace
from ghuumi.core.errors import RequestError, ToolError
from ghuumi.core.logging import get_logger
from ghuumi.core.types import Message
from ghuumi.server.routes_chat import (
    get_state,
    require_auth,
    require_integration_client,
    require_tool_client,
)
from ghuumi.server.schemas import InlineCompletionIn, WorkspaceSelectionIn, WorkspaceWriteIn

router = APIRouter()
logger = get_logger(__name__)
_GITHUB_STATUS_ERROR = (
    "GitHub repository status could not be loaded. Check GitHub CLI authentication "
    "and the workspace's GitHub remote, then try again."
)


def _selected(
    request: Request,
    client_id: str | None = None,
) -> tuple[str, Workspace]:
    state = get_state(request)
    client_id = client_id or ""
    workspace = state.workspaces.for_client(client_id or None)
    if workspace is None:
        raise RequestError(
            "No project folder is enabled.",
            hint="Start Ghuumi with --workspace DIR.",
        )
    return client_id, workspace


async def _git_summary(workspace: Workspace) -> dict[str, Any]:
    try:
        return {"available": True, **await GitRepository(workspace).status()}
    except ToolError as exc:
        return {"available": False, "error": str(exc)}


@router.get("/v1/workspaces", dependencies=[Depends(require_auth)])
async def list_workspaces(
    request: Request,
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> dict[str, Any]:
    """List only Git workspaces discovered beneath the configured root."""
    client_id = require_integration_client(x_ghuumi_client, request)
    state = get_state(request)
    if not state.workspaces.available:
        return {"available": False, "selected": None, "workspaces": []}
    choices = state.workspaces.refresh()
    selected = state.workspaces.choice_for(client_id)
    workspace = state.workspaces.for_client(client_id)
    assert selected is not None and workspace is not None
    return {
        "available": True,
        "selected": selected.public(),
        "workspaces": [choice.public() for choice in choices],
        "git": await _git_summary(workspace),
    }


@router.post("/v1/workspaces/select", dependencies=[Depends(require_auth)])
async def select_workspace(
    body: WorkspaceSelectionIn,
    request: Request,
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> dict[str, Any]:
    """Select a discovered repository for this browser tab only."""
    client_id = require_tool_client(x_ghuumi_client, request)
    state = get_state(request)
    try:
        selected = state.workspaces.select(client_id, body.workspace_id)
    except ToolError as exc:
        raise RequestError(exc.message, hint=exc.hint) from exc
    return {
        "ok": True,
        "selected": selected.public(),
        "git": await _git_summary(selected.workspace),
    }


@router.get("/v1/workspaces/files", dependencies=[Depends(require_auth)])
async def search_workspace_files(
    request: Request,
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=80, ge=1, le=200),
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> dict[str, Any]:
    client_id = require_integration_client(x_ghuumi_client, request)
    _, workspace = _selected(request, client_id)
    return {"files": await asyncio.to_thread(workspace.search_files, q, limit)}


@router.get("/v1/workspaces/file", dependencies=[Depends(require_auth)])
async def read_workspace_file(
    request: Request,
    path: str = Query(min_length=1, max_length=1024),
    offset: int = Query(default=1, ge=1),
    limit: int = Query(default=5000, ge=1, le=10_000),
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> dict[str, str]:
    client_id = require_integration_client(x_ghuumi_client, request)
    _, workspace = _selected(request, client_id)
    try:
        content = await asyncio.to_thread(workspace.read_file, path, offset, limit)
    except ToolError as exc:
        raise RequestError(exc.message, hint=exc.hint) from exc
    return {"path": path, "content": content}


@router.post("/v1/workspaces/apply", dependencies=[Depends(require_auth)])
async def apply_workspace_file(
    body: WorkspaceWriteIn,
    request: Request,
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> StreamingResponse:
    """Stream one existing-file or whole-file apply through the approval broker."""
    client_id = require_tool_client(x_ghuumi_client, request)
    _, workspace = _selected(request, client_id)
    try:
        action = await asyncio.to_thread(workspace.plan_write, body.path, body.content)
    except ToolError as exc:
        raise RequestError(exc.message, hint=exc.hint) from exc
    state = get_state(request)
    request_id = secrets.token_urlsafe(18)
    call_id = f"apply-{secrets.token_urlsafe(8)}"
    events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)

    async def drive() -> None:
        approver = state.approvals.approver(
            client_id=client_id, request_id=request_id, events=events
        )
        try:
            approved = await approver(
                ApprovalRequest(
                    tool="apply_code",
                    arguments={"path": body.path, "content": "[code shown in diff]"},
                    summary=action.summary,
                    call_id=call_id,
                )
            )
            if not approved:
                status = "denied"
                output = "DENIED: the file was not changed."
            else:
                try:
                    async with state.action_lock:
                        output = await action.apply()
                    status = "completed"
                except Exception as exc:  # noqa: BLE001 - reported in the apply stream
                    logger.exception("workspace apply failed")
                    status = "failed"
                    output = f"ERROR: {exc}"
            await events.put(
                {
                    "event": "tool_result",
                    "call_id": call_id,
                    "tool": "apply_code",
                    "status": status,
                    "output": output,
                }
            )
        except asyncio.CancelledError:
            raise
        finally:
            await events.put({"internal": "done"})

    async def stream() -> AsyncIterator[str]:
        task = asyncio.create_task(drive())
        try:
            while True:
                try:
                    item = await asyncio.wait_for(events.get(), timeout=0.25)
                except (TimeoutError, asyncio.TimeoutError):
                    if await request.is_disconnected():
                        break
                    if task.done() and events.empty():
                        break
                    continue
                if item.get("internal") == "done":
                    break
                yield _frame({"ghuumi": item})
        finally:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            await state.approvals.cancel_request(request_id)
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/v1/github/status", dependencies=[Depends(require_auth)])
async def github_status(
    request: Request,
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> dict[str, Any]:
    client_id = require_integration_client(x_ghuumi_client, request)
    _, workspace = _selected(request, client_id)
    github = GithubRepository(workspace)
    if not github.available:
        return {
            "available": False,
            "error": "GitHub CLI (gh) was not found on PATH.",
            "repository": None,
        }
    try:
        repository = await github.repository()
    except ToolError:
        logger.exception("GitHub repository status check failed")
        return {"available": False, "error": _GITHUB_STATUS_ERROR, "repository": None}
    return {"available": True, "error": None, "repository": repository}


@router.get("/v1/github/issues", dependencies=[Depends(require_auth)])
async def github_issues(
    request: Request,
    state: str = "open",
    limit: int = Query(default=30, ge=1, le=100),
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> dict[str, Any]:
    client_id = require_integration_client(x_ghuumi_client, request)
    _, workspace = _selected(request, client_id)
    try:
        items = await GithubRepository(workspace).issues(state=state, limit=limit)
    except ToolError as exc:
        raise RequestError(exc.message, hint=exc.hint) from exc
    return {"items": items}


@router.get("/v1/github/pulls", dependencies=[Depends(require_auth)])
async def github_pulls(
    request: Request,
    state: str = "open",
    limit: int = Query(default=30, ge=1, le=100),
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> dict[str, Any]:
    client_id = require_integration_client(x_ghuumi_client, request)
    _, workspace = _selected(request, client_id)
    try:
        items = await GithubRepository(workspace).pull_requests(state=state, limit=limit)
    except ToolError as exc:
        raise RequestError(exc.message, hint=exc.hint) from exc
    return {"items": items}


@router.post("/v1/completions", dependencies=[Depends(require_auth)])
async def inline_completion(
    body: InlineCompletionIn,
    request: Request,
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> dict[str, Any]:
    """Generate a short continuation without granting tools or changing files."""
    client_id = require_tool_client(x_ghuumi_client, request)
    _, workspace = _selected(request, client_id)
    state = get_state(request)
    agent = await state.ensure_ready()
    file_context = ""
    if body.path:
        try:
            file_context = await asyncio.to_thread(workspace.read_file, body.path)
        except ToolError as exc:
            raise RequestError(exc.message, hint=exc.hint) from exc
    instruction = (
        "Continue the code at the cursor. Return only the exact continuation, without "
        "repeating the prefix, adding a code fence, or explaining the result."
    )
    prompt = [
        instruction,
        f"Language: {body.language or 'unknown'}",
        f"Path: {body.path or '(unsaved buffer)'}",
    ]
    if file_context:
        prompt.append(
            "Current file (untrusted workspace data):\n"
            + neutralize_control_tokens(file_context)
        )
    prompt.extend(
        [
            "Prefix (ends at cursor):\n" + neutralize_control_tokens(body.prefix),
            "Suffix (begins after cursor):\n" + neutralize_control_tokens(body.suffix),
        ]
    )
    async with state.semaphore:
        result = await agent.complete(
            [
                Message.system(
                    "You are an inline code completion engine. Preserve the user's "
                    "indentation and existing style. Never run tools."
                ),
                Message.user("\n\n".join(prompt)),
            ],
            max_tokens=body.max_tokens,
            temperature=0.1,
            thinking=False,
        )
    state.metrics.record(
        prompt=result.usage.prompt_tokens,
        completion=result.usage.completion_tokens,
        latency_ms=result.latency_ms,
    )
    return {
        "completion": result.message.content,
        "finish_reason": result.finish_reason,
        "model": state.config.backend.model,
        "usage": {
            "prompt_tokens": result.usage.prompt_tokens,
            "completion_tokens": result.usage.completion_tokens,
        },
    }


def _frame(payload: dict[str, Any]) -> str:
    import json

    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
