"""FastAPI application factory and shared runtime state.

Two decisions here shape how the server *feels* and how it scales.

**Non-blocking startup.** Loading a 7B model takes 30-60 seconds. If that
happened inside a synchronous startup hook, the port would not open until it
finished and every client would see connection-refused. Instead the model loads
in a background task, `/healthz` reports `loading`, and the UI shows a progress
state. Requests arriving early simply await readiness.

**Explicit concurrency limiting.** A semaphore caps in-flight generations. This
is not a nicety: on a single GPU, admitting unlimited concurrent requests makes
every one of them slower and eventually triggers a CUDA OOM that kills the
process. Bounded admission converts a hard crash into graceful queueing — the
difference between a service that degrades and one that dies.
"""

from __future__ import annotations

import asyncio
import contextlib
import mimetypes
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ghuumi import __version__
from ghuumi.agent.chat import ChatAgent
from ghuumi.agent.tools import WORKSPACE_TOOLS, ApprovalRequest, Approver
from ghuumi.agent.workspace import Workspace, WorkspaceRegistry
from ghuumi.backends.base import Backend
from ghuumi.core.config import (
    REPO_ROOT,
    GhuumiConfig,
    canonical_http_origin,
    load_config,
)
from ghuumi.core.errors import BackendError, ConfigError, GhuumiError
from ghuumi.core.logging import get_logger, setup_logging
from ghuumi.core.registry import BACKENDS

logger = get_logger(__name__)
UI_DIR = REPO_ROOT / "ui"

# Python takes MIME types from the Windows registry, where some installers map
# .js or .css to text/plain, and browsers refuse a stylesheet or ES module served
# that way. Pin the types the UI depends on so it loads the same on every machine.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")


async def _deny_web_action(_: ApprovalRequest) -> bool:
    """The shared tool agent can only be cloned with a request's real approver."""
    return False


@dataclass
class PendingApproval:
    """One immutable approval, owned by one stream and browser tab."""

    approval_id: str
    request_id: str
    client_id: str
    request: ApprovalRequest
    future: asyncio.Future[bool]
    events: asyncio.Queue[dict[str, Any]]
    expires_at: float
    expires_monotonic: float


class ApprovalBroker:
    """Bind single-use web approvals to a request-scoped agent."""

    def __init__(self, timeout_s: float) -> None:
        self.timeout_s = timeout_s
        self._pending: dict[str, PendingApproval] = {}
        self._lock = asyncio.Lock()

    def approver(
        self,
        *,
        client_id: str,
        request_id: str,
        events: asyncio.Queue[dict[str, Any]],
    ) -> Approver:
        async def approve(request: ApprovalRequest) -> bool:
            approval_id = secrets.token_urlsafe(24)
            expires_monotonic = time.monotonic() + self.timeout_s
            expires_at = time.time() + self.timeout_s
            future = asyncio.get_running_loop().create_future()
            pending = PendingApproval(
                approval_id=approval_id,
                request_id=request_id,
                client_id=client_id,
                request=request,
                future=future,
                events=events,
                expires_at=expires_at,
                expires_monotonic=expires_monotonic,
            )
            async with self._lock:
                self._pending[approval_id] = pending
            await events.put(
                {
                    "event": "approval_required",
                    "approval": {
                        "id": approval_id,
                        "request_id": request_id,
                        "call_id": request.call_id or "",
                        "tool": request.tool,
                        "arguments": request.arguments,
                        "summary": request.summary,
                        "expires_at": expires_at,
                    },
                }
            )
            try:
                remaining = max(0.0, expires_monotonic - time.monotonic())
                approved = await asyncio.wait_for(
                    asyncio.shield(future), timeout=remaining
                )
            except (TimeoutError, asyncio.TimeoutError):
                if future.done() and not future.cancelled():
                    return future.result()
                await self._finish_expired(pending)
                return False
            except asyncio.CancelledError:
                await self._remove(pending, cancel=True)
                raise
            finally:
                async with self._lock:
                    if self._pending.get(approval_id) is pending:
                        del self._pending[approval_id]
            return approved

        return approve

    async def resolve(self, approval_id: str, client_id: str, approved: bool) -> str:
        """Resolve once, or report not-found/cross-client/stale without leaking details."""
        async with self._lock:
            pending = self._pending.get(approval_id)
            if pending is None:
                return "not_found"
            if pending.client_id != client_id:
                return "foreign"
            if pending.expires_monotonic <= time.monotonic():
                del self._pending[approval_id]
                outcome = "expired"
            else:
                del self._pending[approval_id]
                outcome = "approved" if approved else "denied"
            future = pending.future
            request = pending.request
        if not future.done():
            future.set_result(outcome == "approved")
        await pending.events.put(
            {
                "event": "approval_status",
                "approval_id": approval_id,
                "call_id": request.call_id or "",
                "status": outcome,
            }
        )
        return outcome

    async def cancel_request(self, request_id: str) -> int:
        """Fail every pending action for a disconnected or cancelled request."""
        async with self._lock:
            found = [
                pending
                for pending in self._pending.values()
                if pending.request_id == request_id
            ]
            for pending in found:
                del self._pending[pending.approval_id]
        for pending in found:
            if not pending.future.done():
                pending.future.set_result(False)
        return len(found)

    async def close(self) -> None:
        async with self._lock:
            found = list(self._pending.values())
            self._pending.clear()
        for pending in found:
            if not pending.future.done():
                pending.future.set_result(False)

    async def pending_for(self, request_id: str) -> int:
        async with self._lock:
            return sum(1 for item in self._pending.values() if item.request_id == request_id)

    async def _remove(self, pending: PendingApproval, *, cancel: bool) -> None:
        async with self._lock:
            if self._pending.get(pending.approval_id) is pending:
                del self._pending[pending.approval_id]
        if cancel and not pending.future.done():
            pending.future.cancel()

    async def _finish_expired(self, pending: PendingApproval) -> None:
        async with self._lock:
            if self._pending.get(pending.approval_id) is not pending:
                return
            del self._pending[pending.approval_id]
        await pending.events.put(
            {
                "event": "approval_status",
                "approval_id": pending.approval_id,
                "call_id": pending.request.call_id or "",
                "status": "expired",
            }
        )


class Metrics:
    """In-process counters. Deliberately trivial.

    Enough to answer "is it working, and how fast?" with zero dependencies.
    When you outgrow it, swap in `prometheus_client` — the call sites do not
    change.
    """

    def __init__(self) -> None:
        self.requests = 0
        self.errors = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_latency_ms = 0.0
        self.started_at = time.time()

    def record(self, *, prompt: int, completion: int, latency_ms: float) -> None:
        self.requests += 1
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.total_latency_ms += latency_ms

    def snapshot(self) -> dict[str, Any]:
        uptime = time.time() - self.started_at
        return {
            "uptime_s": round(uptime, 1),
            "requests": self.requests,
            "errors": self.errors,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "avg_latency_ms": round(self.total_latency_ms / max(1, self.requests), 1),
            "avg_tokens_per_second": round(
                self.completion_tokens / max(0.001, self.total_latency_ms / 1000), 2
            ),
        }


class AppState:
    """Everything the request handlers need, created once per process."""

    def __init__(self, config: GhuumiConfig) -> None:
        self.config = config
        self.backend: Backend | None = None
        self.agent: ChatAgent | None = None
        self.tool_agent: ChatAgent | None = None
        self.metrics = Metrics()
        self.semaphore = asyncio.Semaphore(config.server.max_concurrent_requests)
        self.action_lock = asyncio.Lock()
        self.approvals = ApprovalBroker(config.server.approval_timeout_s)
        self.workspaces = WorkspaceRegistry(config.agent.workspace)
        self.load_error: str | None = None
        self._load_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        return self.agent is not None and self.load_error is None

    def start_loading(self) -> None:
        """Kick off model loading without blocking the event loop."""
        if self._load_task is None:
            self._load_task = asyncio.create_task(self._load())

    async def _load(self) -> None:
        async with self._lock:
            if self.ready:
                return
            backend: Backend | None = None
            tool_agent: ChatAgent | None = None
            try:
                cfg = self.config.backend
                logger.info("initializing backend '%s' -> %s", cfg.name, cfg.model)
                backend = BACKENDS.create(cfg.name, cfg)
                # Before load: a bad knowledge pack must not leave a model holding memory.
                agent = ChatAgent(backend, self.config)
                if self._web_tools_configured():
                    tool_worker = asyncio.create_task(
                        asyncio.to_thread(
                            ChatAgent,
                            backend,
                            self.config,
                            approver=_deny_web_action,
                        )
                    )
                    try:
                        tool_agent = await asyncio.shield(tool_worker)
                    except asyncio.CancelledError:
                        with contextlib.suppress(
                            asyncio.CancelledError, Exception
                        ):
                            abandoned = await tool_worker
                            abandoned.tools.close()
                        raise
                await backend.load()
                self.backend = backend
                self.agent = agent
                self.tool_agent = tool_agent
                self.load_error = None
                logger.info("server ready at http://%s:%d", self.config.server.host, self.config.server.port)
            except asyncio.CancelledError:
                if tool_agent is not None:
                    tool_agent.tools.close()
                if backend is not None:
                    with contextlib.suppress(Exception):
                        await backend.aclose()
                raise
            except Exception as exc:  # noqa: BLE001 - reported via /healthz
                if tool_agent is not None:
                    tool_agent.tools.close()
                if backend is not None:
                    with contextlib.suppress(Exception):
                        await backend.aclose()
                self.load_error = str(exc)
                logger.error("backend failed to load: %s", exc)

    def _web_tools_configured(self) -> bool:
        names = set(self.config.agent.enabled_tools)
        return bool(self.config.agent.workspace.root) and bool(
            names.intersection({*WORKSPACE_TOOLS, "run_shell"})
            or self.config.agent.mcp_servers
        )

    def request_agent(
        self, approver: Approver, *, workspace: Workspace | None = None
    ) -> ChatAgent:
        """Return an isolated agent whose approver belongs to one HTTP request."""
        if self.tool_agent is None:
            raise ConfigError(
                "This server has no approved workspace tools.",
                hint=(
                    "Start it with --workspace DIR (and --mcp-file or --shell when needed), "
                    "then enable tools in the UI."
                ),
            )
        mcp_tools = [
            name for name in self.tool_agent.tools.tools if name.startswith("mcp_")
        ]
        return self.tool_agent.with_approver(
            approver,
            action_lock=self.action_lock,
            force_approval_names=mcp_tools,
            workspace=workspace,
        )

    def tool_access(self) -> dict[str, Any]:
        """Safe tool metadata for the UI, without MCP env, args, headers or secrets."""
        agent = self.tool_agent
        if agent is None:
            return {
                "available": False,
                "workspace": None,
                "tools": [],
                "mcp_servers": [],
                "errors": [],
            }
        return {
            "available": bool(agent.tools),
            "workspace": str(self.config.agent.workspace.root),
            "tools": list(agent.tools.tools),
            "mcp_servers": [server.name for server in self.config.agent.mcp_servers],
            "errors": list(agent.tools.mcp_errors),
        }

    def trusted_tool_origins(self) -> frozenset[str]:
        """Exact browser origins allowed to start and resolve tool actions."""
        configured = self.config.server.tool_origins
        if configured:
            return frozenset(configured)
        host = self.config.server.host.strip("[]").lower()
        if host in {"", "0.0.0.0", "::", "localhost", "127.0.0.1", "::1"}:
            port = self.config.server.port
            return frozenset(
                canonical_http_origin(origin)
                for origin in (
                    f"http://localhost:{port}",
                    f"http://127.0.0.1:{port}",
                    f"http://[::1]:{port}",
                )
            )
        return frozenset()

    async def ensure_ready(self, timeout_s: float = 600.0) -> ChatAgent:
        """Await model readiness, raising a useful error if it failed."""
        self.start_loading()
        if self._load_task is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(self._load_task), timeout=timeout_s)

        if self.load_error:
            raise BackendError(
                f"Backend failed to load: {self.load_error}",
                hint="Check the server logs, or try `--backend echo` to verify the rest of the stack.",
            )
        if self.agent is None:
            raise BackendError("Backend is still loading.", hint="Retry in a few seconds.")
        return self.agent

    async def swap_backend(self, **overrides: Any) -> None:
        """Hot-swap the model without restarting the process.

        Powers the UI's model switcher. The old backend is closed first so its
        VRAM is released before the new one allocates — doing it the other way
        round reliably OOMs on a single GPU.
        """
        await self.approvals.close()
        async with self.action_lock, self._lock:
            if self.tool_agent is not None:
                self.tool_agent.tools.close()
            if self.backend is not None:
                await self.backend.aclose()
            self.backend = None
            self.agent = None
            self.tool_agent = None
            self.load_error = None
            self._load_task = None

            updated = self.config.backend.model_copy(update=overrides)
            self.config = self.config.model_copy(update={"backend": updated})

        await self._load()
        if self.load_error:
            raise BackendError(f"Failed to load new backend: {self.load_error}")

    async def shutdown(self) -> None:
        await self.approvals.close()
        if self._load_task is not None:
            self._load_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._load_task
        async with self.action_lock:
            if self.tool_agent is not None:
                self.tool_agent.tools.close()
                self.tool_agent = None
            if self.backend is not None:
                await self.backend.aclose()


def create_app(config: GhuumiConfig | None = None) -> FastAPI:
    """Build the ASGI application.

    A factory (not a module-level `app`) so tests can construct isolated
    instances with different configs in the same process.
    """
    config = config or load_config()
    setup_logging(config.telemetry.log_level, fmt=config.telemetry.log_format)
    if (
        config.agent.workspace.root
        and (
            config.agent.mcp_servers
            or set(config.agent.enabled_tools).intersection({*WORKSPACE_TOOLS, "run_shell"})
        )
        and config.server.host not in {"127.0.0.1", "localhost", "::1"}
        and not config.server.api_key
    ):
        raise ConfigError(
            "Workspace tools on a non-loopback server require server.api_key.",
            hint="Bind to 127.0.0.1, or set server.api_key before enabling workspace tools.",
        )
    if (
        config.agent.workspace.root
        and (
            config.agent.mcp_servers
            or set(config.agent.enabled_tools).intersection({*WORKSPACE_TOOLS, "run_shell"})
        )
        and config.server.host.strip("[]").lower()
        not in {"", "0.0.0.0", "::", "localhost", "127.0.0.1", "::1"}
        and not config.server.tool_origins
    ):
        raise ConfigError(
            "Workspace tools on a named host require server.tool_origins.",
            hint="List the exact browser origin, for example https://ghuumi.example.",
        )

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        state: AppState = app.state.ghuumi
        state.start_loading()  # background: does not delay the port opening
        monitor = getattr(app.state, "academic_monitor", None)
        if monitor is not None:
            monitor.start()
        try:
            yield
        finally:
            if monitor is not None:
                await monitor.close()
            await state.shutdown()

    app = FastAPI(
        title="Ghuumi",
        version=__version__,
        description="Local-first, scalable LLM agent with an OpenAI-compatible API.",
        lifespan=lifespan,
    )
    app.state.ghuumi = AppState(config)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.server.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(GhuumiError)
    async def ghuumi_error_handler(request: Request, exc: GhuumiError) -> JSONResponse:
        """Map domain errors onto HTTP without leaking stack traces."""
        request.app.state.ghuumi.metrics.errors += 1
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "error": {
                    "message": exc.message,
                    "type": type(exc).__name__,
                    "hint": exc.hint,
                }
            },
        )

    from ghuumi.server.routes_chat import router as chat_router
    from ghuumi.server.routes_education import router as education_router
    from ghuumi.server.routes_integrations import router as integrations_router

    app.include_router(chat_router)
    app.include_router(education_router)
    app.include_router(integrations_router)

    if config.academic.enabled:
        from threading import BoundedSemaphore

        from ghuumi.academic.catalog import Catalog
        from ghuumi.server.routes_academic import router as academic_router

        app.state.academic = Catalog(config.academic.database)
        app.state.academic_network = BoundedSemaphore(2)
        app.include_router(academic_router)
        if config.academic.monitor_interval_s:
            from ghuumi.academic.monitor import UpdateMonitor

            app.state.academic_monitor = UpdateMonitor(
                app.state.academic, app.state.academic_network,
                config.academic.monitor_interval_s, config.academic.monitor_batch_size,
            )

    if config.server.serve_ui and UI_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(UI_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            return FileResponse(str(UI_DIR / "index.html"))

        @app.get("/education", include_in_schema=False)
        async def education_page() -> FileResponse:
            return FileResponse(str(UI_DIR / "education.html"))

        if config.academic.enabled:
            @app.get("/academic", include_in_schema=False)
            async def academic_dashboard() -> FileResponse:
                return FileResponse(str(UI_DIR / "academic.html"))

    return app


def run(config: GhuumiConfig | None = None) -> None:
    """Start uvicorn. Used by `ghuumi serve`."""
    import uvicorn

    config = config or load_config()
    uvicorn.run(
        create_app(config),
        host=config.server.host,
        port=config.server.port,
        log_level=config.telemetry.log_level.lower(),
        access_log=False,  # Ghuumi logs its own, more useful, request lines
    )
