"""Chat endpoints: OpenAI-compatible completion, streaming, health, and control.

Endpoints
---------
``POST /v1/chat/completions``  generation, streaming or not
``POST /v1/approvals/{id}``     one client-bound, single-use tool decision
``GET  /v1/models``            what is loaded
``GET  /v1/info``              full effective configuration (UI status panel)
``POST /v1/backend``           hot-swap model/backend at runtime
``GET  /healthz``              liveness + readiness
``GET  /metrics``              in-process counters

On the streaming format
-----------------------
Server-Sent Events, framed exactly as OpenAI frames them: one `data: {json}`
line per chunk, terminated by `data: [DONE]`. SSE is chosen over WebSockets
because generation is strictly one-directional, and SSE survives proxies, works
with plain `fetch`, and reconnects on its own. WebSockets would add a stateful
connection for no gain.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import time
from collections.abc import AsyncIterator
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ghuumi import __version__
from ghuumi.agent.repository import build_reference_context
from ghuumi.agent.slash import slash_command_specs
from ghuumi.agent.tools import ApprovalRequest, Approver
from ghuumi.core.config import canonical_http_origin
from ghuumi.core.errors import (
    AuthError,
    ForbiddenError,
    GhuumiError,
    RequestError,
    ToolError,
)
from ghuumi.core.logging import get_logger
from ghuumi.core.registry import BACKENDS, TOOLS
from ghuumi.core.types import Role
from ghuumi.server.app import AppState
from ghuumi.server.schemas import (
    ApprovalDecision,
    ChatCompletionRequest,
    ChatCompletionResponse,
    HealthResponse,
    ModelCard,
    ModelList,
    new_completion_id,
    sse_chunk,
)

logger = get_logger(__name__)
router = APIRouter()
_CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def get_state(request: Request) -> AppState:
    return request.app.state.ghuumi


async def require_auth(
    request: Request, authorization: str | None = Header(default=None)
) -> None:
    """Optional bearer-token gate.

    Disabled unless `server.api_key` is set, because the default deployment is
    localhost-only. The moment you bind to 0.0.0.0, set it — an open inference
    endpoint is an open compute account.
    """
    expected = request.app.state.ghuumi.config.server.api_key
    if not expected:
        return
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    if not secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise AuthError("Invalid or missing API key.", hint="Send 'Authorization: Bearer <key>'.")


def require_tool_client(client_id: str | None, request: Request) -> str:
    """Validate the random tab token and exact trusted browser origin."""
    return _require_browser_client(client_id, request, allow_referer=False)


def require_integration_client(client_id: str | None, request: Request) -> str:
    """Validate integration reads, accepting a same-origin browser referrer."""
    return _require_browser_client(client_id, request, allow_referer=True)


def _require_browser_client(
    client_id: str | None, request: Request, *, allow_referer: bool
) -> str:
    if client_id is None or _CLIENT_ID.fullmatch(client_id) is None:
        raise RequestError(
            "Tool-enabled chat needs a valid X-Ghuumi-Client header.",
            hint="Generate a cryptographically random token for this browser tab.",
        )
    raw_origin = request.headers.get("origin")
    if not raw_origin and allow_referer:
        referer = request.headers.get("referer")
        if referer:
            parsed = urlsplit(referer)
            if parsed.scheme and parsed.netloc:
                raw_origin = f"{parsed.scheme}://{parsed.netloc}"
    if not raw_origin:
        raise ForbiddenError(
            "Tool actions require a browser Origin header from a trusted Ghuumi UI."
        )
    try:
        origin = canonical_http_origin(raw_origin)
    except ValueError as exc:
        raise ForbiddenError("Cross-origin tool approval is not allowed.") from exc
    state = get_state(request)
    origin_host = urlsplit(origin).netloc.lower()
    request_host = request.headers.get("host", "").lower()
    if (
        origin not in state.trusted_tool_origins()
        or origin_host != request_host
    ):
        raise ForbiddenError("This browser origin is not trusted for tool actions.")
    return client_id


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


@router.post("/v1/chat/completions", dependencies=[Depends(require_auth)])
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
):
    state = get_state(request)
    agent = await state.ensure_ready()

    if not body.messages:
        raise RequestError("`messages` must contain at least one message.")

    overrides = body.generation_overrides()
    messages = body.to_domain()
    client_id = None
    workspace = None
    if body.enable_tools and not body.stream:
        raise RequestError(
            "Tool-enabled chat requires streaming so approval events can be displayed.",
            hint='Send "stream": true and handle ghuumi approval events.',
        )
    if body.enable_tools or body.references:
        client_id = require_tool_client(x_ghuumi_client, request)
        workspace = state.workspaces.for_client(client_id)
    if body.enable_tools and not state.tool_access()["available"]:
        raise RequestError(
            "This server has no approved workspace tools.",
            hint=(
                "Restart with --workspace DIR, and add --mcp-file or --shell when needed."
            ),
        )
    if body.references:
        if workspace is None:
            raise RequestError(
                "Workspace references need an approved project folder.",
                hint="Restart with --workspace DIR and attach a file from that UI.",
            )
        try:
            attached = await build_reference_context(workspace, body.references)
        except ToolError as exc:
            raise RequestError(exc.message, hint=exc.hint) from exc
        for index in range(len(messages) - 1, -1, -1):
            if messages[index].role == Role.USER:
                messages[index] = messages[index].model_copy(
                    update={"content": f"{messages[index].content}\n\n{attached}"}
                )
                break
        else:
            raise RequestError("Workspace references need a user message.")

    if body.stream:
        return StreamingResponse(
            _stream_sse(
                state,
                messages,
                overrides,
                request,
                enable_tools=body.enable_tools,
                client_id=client_id,
                workspace=workspace,
                auto_approve_tools=body.auto_approve_tools,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                # Without this, nginx buffers the whole response and streaming
                # silently degrades to a single delayed blob.
                "X-Accel-Buffering": "no",
            },
        )

    # The semaphore bounds concurrent GPU work; see AppState for why.
    async with state.semaphore:
        result = await agent.complete(messages, **overrides)

    state.metrics.record(
        prompt=result.usage.prompt_tokens,
        completion=result.usage.completion_tokens,
        latency_ms=result.latency_ms,
    )
    return ChatCompletionResponse.from_result(result)


async def _stream_sse(
    state: AppState,
    messages: list,
    overrides: dict,
    request: Request,
    *,
    enable_tools: bool,
    client_id: str | None,
    workspace: Any,
    auto_approve_tools: bool,
) -> AsyncIterator[str]:
    """Render model chunks and request-scoped approval events as SSE."""
    completion_id = new_completion_id()
    model = state.config.backend.model
    started = time.perf_counter()
    ttft_ms: float | None = None
    # When thinking is on, the first token is a thought; "time to answer" and
    # "time spent thinking" are reported separately so the UI can show both.
    reasoning_started: float | None = None
    answer_started: float | None = None
    usage = None
    request_id = secrets.token_urlsafe(18)
    events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
    drive_task: asyncio.Task | None = None

    def frame(payload: dict) -> str:
        return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"

    try:
        agent: Any
        if enable_tools:
            assert client_id is not None
            approver: Approver
            if auto_approve_tools:
                async def approver(action_request: ApprovalRequest) -> bool:
                    """Auto-run one already-prepared action and leave a visible audit event."""
                    logger.warning(
                        "YOLO auto-approved %s for client %s",
                        action_request.tool,
                        client_id[:8],
                    )
                    await events.put(
                        {
                            "event": "approval_auto_approved",
                            "approval": {
                                "request_id": request_id,
                                "call_id": action_request.call_id or "",
                                "tool": action_request.tool,
                                "arguments": action_request.arguments,
                                "summary": action_request.summary,
                            },
                        }
                    )
                    return True
            else:
                approver = state.approvals.approver(
                    client_id=client_id, request_id=request_id, events=events
                )
            agent = state.request_agent(approver, workspace=workspace)
        else:
            agent = state.agent
            if agent is None:
                raise RuntimeError("The model agent is not ready.")

        async with state.semaphore:
            # An initial role-only chunk, as OpenAI does: it lets clients render
            # the assistant bubble immediately, before any text exists.
            yield frame(sse_chunk(completion_id=completion_id, model=model, role="assistant"))

            async def drive() -> None:
                try:
                    async for chunk in agent.stream(messages, **overrides):
                        await events.put({"internal": "chunk", "chunk": chunk})
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - rendered as an SSE error below
                    await events.put({"internal": "error", "error": exc})
                finally:
                    with contextlib.suppress(asyncio.QueueFull):
                        events.put_nowait({"internal": "done"})

            drive_task = asyncio.create_task(drive())
            while True:
                try:
                    item = await asyncio.wait_for(events.get(), timeout=0.25)
                except (TimeoutError, asyncio.TimeoutError):
                    if await request.is_disconnected():
                        logger.info("client disconnected; aborting generation")
                        break
                    if drive_task.done() and events.empty():
                        break
                    continue

                internal = item.get("internal")
                if await request.is_disconnected():
                    logger.info("client disconnected; aborting generation")
                    break
                if internal == "done":
                    break
                if internal == "error":
                    raise item["error"]
                if internal != "chunk":
                    yield frame({"ghuumi": item})
                    continue

                chunk = item["chunk"]
                if chunk.delta or chunk.reasoning:
                    now = time.perf_counter()
                    if ttft_ms is None:
                        ttft_ms = (now - started) * 1000
                    if chunk.reasoning and reasoning_started is None:
                        reasoning_started = now
                    if chunk.delta and answer_started is None:
                        answer_started = now
                    yield frame(
                        sse_chunk(
                            completion_id=completion_id,
                            model=model,
                            delta=chunk.delta or None,
                            reasoning=chunk.reasoning or None,
                        )
                    )
                if chunk.tool_calls and enable_tools:
                    yield frame(
                        {
                            "ghuumi": {
                                "event": "tool_calls",
                                "calls": chunk.tool_calls,
                            }
                        }
                    )
                if chunk.tool_result and enable_tools:
                    result = chunk.tool_result
                    content = result.content
                    status = (
                        "failed"
                        if content.startswith("ERROR:")
                        else "denied"
                        if content.startswith(("DENIED:", "NOT RUN:"))
                        else "completed"
                    )
                    yield frame(
                        {
                            "ghuumi": {
                                "event": "tool_result",
                                "call_id": result.tool_call_id or "",
                                "tool": result.name or "",
                                "status": status,
                                "output": content,
                            }
                        }
                    )
                if chunk.usage:
                    usage = chunk.usage
                if chunk.finish_reason:
                    finished = time.perf_counter()
                    elapsed_ms = (finished - started) * 1000
                    completion_tokens = usage.completion_tokens if usage else 0
                    thinking_ms = (
                        ((answer_started or finished) - reasoning_started) * 1000
                        if reasoning_started is not None
                        else None
                    )
                    yield frame(
                        sse_chunk(
                            completion_id=completion_id,
                            model=model,
                            finish_reason=chunk.finish_reason,
                            extra={
                                "latency_ms": round(elapsed_ms, 1),
                                "time_to_first_token_ms": (
                                    round(ttft_ms, 1) if ttft_ms else None
                                ),
                                "thinking_ms": (
                                    round(thinking_ms, 1) if thinking_ms is not None else None
                                ),
                                "prompt_tokens": usage.prompt_tokens if usage else 0,
                                "completion_tokens": completion_tokens,
                                "tokens_per_second": round(
                                    completion_tokens / max(0.001, elapsed_ms / 1000), 2
                                ),
                            },
                        )
                    )
                    state.metrics.record(
                        prompt=usage.prompt_tokens if usage else 0,
                        completion=completion_tokens,
                        latency_ms=elapsed_ms,
                    )
    except asyncio.CancelledError:
        raise
    except GhuumiError as exc:
        state.metrics.errors += 1
        yield frame({"error": {"message": exc.message, "type": type(exc).__name__, "hint": exc.hint}})
    except Exception as exc:  # noqa: BLE001
        state.metrics.errors += 1
        logger.exception("stream failed")
        yield frame({"error": {"message": str(exc), "type": type(exc).__name__}})
    finally:
        if drive_task is not None and not drive_task.done():
            drive_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await drive_task
        await state.approvals.cancel_request(request_id)

    yield "data: [DONE]\n\n"


@router.post(
    "/v1/approvals/{approval_id}", dependencies=[Depends(require_auth)]
)
async def resolve_approval(
    approval_id: str,
    body: ApprovalDecision,
    request: Request,
    x_ghuumi_client: str | None = Header(default=None, alias="X-Ghuumi-Client"),
) -> dict[str, str]:
    """Approve or deny exactly one pending action from the tab that received it."""
    state = get_state(request)
    client_id = require_tool_client(x_ghuumi_client, request)
    outcome = await state.approvals.resolve(approval_id, client_id, body.approved)
    if outcome in {"not_found", "foreign"}:
        raise ForbiddenError("This approval is no longer available to this client.")
    if outcome == "expired":
        raise ForbiddenError("This approval has expired; request the action again.")
    return {"status": outcome}


# ---------------------------------------------------------------------------
# Introspection and control
# ---------------------------------------------------------------------------


@router.get("/v1/models", response_model=ModelList)
async def list_models(request: Request) -> ModelList:
    state = get_state(request)
    return ModelList(data=[ModelCard(id=state.config.backend.model)])


@router.get("/v1/info")
async def info(request: Request) -> dict:
    """Everything the UI's status panel needs, in one round trip."""
    state = get_state(request)
    agent_config = state.config.agent.model_dump()
    agent_config["mcp_servers"] = [
        {
            "name": server.name,
            "transport": "http" if server.url else "stdio",
            "timeout_s": server.timeout_s,
            "include": list(server.include),
            "approval_required": True,
        }
        for server in state.config.agent.mcp_servers
    ]
    payload: dict[str, Any] = {
        "version": __version__,
        "academic_enabled": state.config.academic.enabled,
        "auth_required": bool(state.config.server.api_key),
        "ready": state.ready,
        "loading": not state.ready and state.load_error is None,
        "error": state.load_error,
        "available_backends": BACKENDS.names(),
        "available_tools": TOOLS.names(),
        "config": {
            "backend": state.config.backend.model_dump(exclude={"api_key"}),
            "generation": state.config.generation.model_dump(),
            "thinking_mode": state.config.thinking_mode.model_dump(),
            "agent": agent_config,
        },
        "tool_access": state.tool_access(),
        "slash_commands": slash_command_specs(),
        "metrics": state.metrics.snapshot(),
    }
    if state.agent is not None:
        payload["agent"] = state.agent.describe()
    return payload


@router.post("/v1/backend", dependencies=[Depends(require_auth)])
async def swap_backend(payload: dict, request: Request) -> dict:
    """Switch model or backend at runtime, without restarting."""
    state = get_state(request)
    allowed = {"name", "model", "device", "dtype", "load_in_4bit", "adapter_path", "base_url", "model_path"}
    overrides = {k: v for k, v in payload.items() if k in allowed and v is not None}
    if not overrides:
        raise RequestError("No valid fields supplied.", hint=f"Allowed: {sorted(allowed)}")

    logger.info("swapping backend: %s", overrides)
    await state.swap_backend(**overrides)
    return {"ok": True, "backend": state.config.backend.model_dump(exclude={"api_key"})}


@router.get("/healthz", response_model=HealthResponse)
async def healthz(request: Request) -> JSONResponse:
    """Liveness and readiness in one probe.

    Returns 200 while loading so orchestrators do not kill a process that is
    merely slow to warm up; `status` distinguishes the states.
    """
    state = get_state(request)
    status: Literal["error", "ok", "loading"] = (
        "error" if state.load_error else ("ok" if state.ready else "loading")
    )
    body = HealthResponse(
        status=status,
        version=__version__,
        backend=state.config.backend.name,
        model=state.config.backend.model,
        loaded=state.ready,
        detail=state.load_error,
    )
    return JSONResponse(status_code=503 if status == "error" else 200, content=body.model_dump())


@router.get("/metrics")
async def metrics(request: Request) -> dict:
    return get_state(request).metrics.snapshot()
