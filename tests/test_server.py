"""Protect the OpenAI-compatible HTTP surface using the offline echo backend."""

import asyncio
import json
import socket
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ghuumi.agent.tools import ApprovalRequest
from ghuumi.core.config import (
    AgentConfig,
    BackendConfig,
    GhuumiConfig,
    McpServerConfig,
    ServerConfig,
    ThinkingModeConfig,
    WorkspaceConfig,
)
from ghuumi.core.errors import AuthError, ConfigError
from ghuumi.server import app as server_app
from ghuumi.server.app import ApprovalBroker, AppState, create_app
from ghuumi.server.routes_chat import require_auth
from ghuumi.server.schemas import ChatCompletionRequest

ECHO_THOUGHT = (
    "The user asked: hello. Echo cannot reason; this text only exercises the reasoning channel."
)


def chat_payload(stream: bool = False) -> dict:
    return {"model": "echo", "messages": [{"role": "user", "content": "hello"}], "stream": stream}


def sse_payloads(client: TestClient, payload: dict) -> list[dict]:
    """POST a streaming request; return every JSON event before `[DONE]`."""
    with client.stream("POST", "/v1/chat/completions", json=payload) as response:
        assert response.status_code == 200
        text = response.read().decode("utf-8")
    frames = [line.removeprefix("data: ") for line in text.splitlines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]"
    return [json.loads(frame) for frame in frames[:-1]]


@contextmanager
def live_server(cfg: GhuumiConfig) -> Generator[str, None, None]:
    """Serve on a real socket so a streaming approval and its POST can overlap."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    cfg = cfg.model_copy(
        update={"server": cfg.server.model_copy(update={"host": "127.0.0.1", "port": port})}
    )
    server = uvicorn.Server(
        uvicorn.Config(create_app(cfg), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10
    with httpx.Client(base_url=base, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                if client.get("/healthz").status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.02)
        else:
            raise AssertionError("test server did not start")
        try:
            yield base
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


def test_get_healthz(test_client: TestClient) -> None:
    response = test_client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["backend"] == "echo"
    assert body["loaded"] is True


def test_get_models(test_client: TestClient) -> None:
    response = test_client.get("/v1/models")
    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "echo"


def test_get_info(test_client: TestClient) -> None:
    response = test_client.get("/v1/info")
    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["config"]["backend"]["name"] == "echo"
    assert body["auth_required"] is False
    assert body["tool_access"]["available"] is False


def test_info_redacts_mcp_connection_secrets(test_client: TestClient) -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(name="echo", model="echo", extra={"delay_s": 0}),
        agent=AgentConfig(
            mcp_servers=[
                McpServerConfig(
                    name="browser",
                    url="https://mcp.example.test/tools",
                    headers={"Authorization": "Bearer top-secret"},
                    timeout_s=5,
                )
            ]
        ),
    )
    with TestClient(create_app(cfg)) as client:
        response = client.get("/v1/info")
    assert response.status_code == 200
    assert "top-secret" not in response.text
    assert "https://mcp.example.test/tools" not in response.text
    assert response.json()["config"]["agent"]["mcp_servers"] == [
        {
            "name": "browser",
            "transport": "http",
            "timeout_s": 5,
            "include": [],
            "approval_required": True,
        }
    ]


def test_non_loopback_workspace_tools_require_an_api_key() -> None:
    cfg = GhuumiConfig(
        agent=AgentConfig(
            enabled_tools=["write_file"],
            workspace=WorkspaceConfig(root="."),
        ),
        server=ServerConfig(host="0.0.0.0"),
    )
    with pytest.raises(ConfigError, match="non-loopback server require server.api_key"):
        create_app(cfg)
    with pytest.raises(ValidationError, match="api_key must be"):
        ServerConfig(api_key="")


def test_named_host_workspace_tools_require_an_explicit_origin(tmp_path: Path) -> None:
    base = GhuumiConfig(
        agent=AgentConfig(
            enabled_tools=["write_file"],
            workspace=WorkspaceConfig(root=str(tmp_path)),
        ),
        server=ServerConfig(host="ghuumi.example", api_key="secret"),
    )
    with pytest.raises(ConfigError, match="require server.tool_origins"):
        create_app(base)
    allowed = base.model_copy(
        update={
            "server": ServerConfig(
                host="ghuumi.example",
                api_key="secret",
                tool_origins=["https://ghuumi.example/"],
            )
        }
    )
    assert allowed.server.tool_origins == ["https://ghuumi.example"]
    create_app(allowed)


def test_default_loopback_origins_match_browser_default_port_serialization() -> None:
    state = AppState(GhuumiConfig(server=ServerConfig(port=80)))
    assert state.trusted_tool_origins() == frozenset(
        {"http://localhost", "http://127.0.0.1", "http://[::1]"}
    )


def test_get_metrics(test_client: TestClient) -> None:
    response = test_client.get("/metrics")
    assert response.status_code == 200
    assert "requests" in response.json()


def test_chat_completion_non_streaming_returns_openai_shape(test_client: TestClient) -> None:
    response = test_client.post("/v1/chat/completions", json=chat_payload())
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert "You said: hello" in body["choices"][0]["message"]["content"]
    assert body["usage"]["total_tokens"] == body["usage"]["prompt_tokens"] + body["usage"]["completion_tokens"]


def test_chat_completion_streaming_returns_sse_frames(test_client: TestClient) -> None:
    with test_client.stream("POST", "/v1/chat/completions", json=chat_payload(stream=True)) as response:
        assert response.status_code == 200
        text = response.read().decode("utf-8")
    frames = [line.removeprefix("data: ") for line in text.splitlines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]"
    payloads = [json.loads(frame) for frame in frames[:-1]]
    assert payloads[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert any("content" in payload["choices"][0]["delta"] for payload in payloads)
    assert payloads[-1]["choices"][0]["finish_reason"] == "stop"


def test_empty_messages_returns_400(test_client: TestClient) -> None:
    response = test_client.post("/v1/chat/completions", json={"model": "echo", "messages": []})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "RequestError"


def test_every_client_system_message_reaches_the_model(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert test_client.post("/v1/chat/completions", json=chat_payload()).status_code == 200  # loaded
    backend = test_client.app.state.ghuumi.backend
    prompts: list[list] = []
    stream = backend.stream

    def spy(messages, params):
        prompts.append(list(messages))
        return stream(messages, params)

    monkeypatch.setattr(backend, "stream", spy)
    messages = [
        {"role": "system", "content": "Be terse."},
        {"role": "user", "content": "hello"},
        {"role": "system", "content": "Use metric units."},
    ]
    response = test_client.post("/v1/chat/completions", json={**chat_payload(), "messages": messages})
    assert response.status_code == 200
    [prompt] = prompts
    assert [m.role.value for m in prompt] == ["system", "user"]
    assert prompt[0].content.endswith("\n\nBe terse.\n\nUse metric units.")  # after Ghuumi's own


def test_api_key_required_for_chat_completion() -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(name="echo", model="echo", extra={"delay_s": 0}),
        server=ServerConfig(api_key="secret"),
    )
    with TestClient(create_app(cfg)) as client:
        missing = client.post("/v1/chat/completions", json=chat_payload())
        assert missing.status_code == 401
        assert missing.json()["error"]["type"] == "AuthError"
        ok = client.post(
            "/v1/chat/completions",
            json=chat_payload(),
            headers={"Authorization": "Bearer secret"},
        )
        assert ok.status_code == 200


async def test_api_key_comparison_accepts_non_ascii_without_raising() -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(name="echo", model="echo", extra={"delay_s": 0}),
        server=ServerConfig(api_key="päss"),
    )
    request = Request({"type": "http", "app": create_app(cfg)})
    await require_auth(request, "Bearer päss")
    with pytest.raises(AuthError):
        await require_auth(request, "Bearer pàss")


def test_tool_access_requires_streaming_and_a_tab_token(tmp_path) -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(name="echo", model="echo", extra={"delay_s": 0}),
        agent=AgentConfig(
            enabled_tools=["write_file"],
            workspace=WorkspaceConfig(root=str(tmp_path)),
        ),
    )
    payload = {
        **chat_payload(stream=True),
        "messages": [
            {
                "role": "user",
                "content": '/tool write_file {"path":"blocked.txt","content":"x"}',
            }
        ],
        "enable_tools": True,
        "auto_approve_tools": True,
    }
    with TestClient(create_app(cfg)) as client:
        missing = client.post("/v1/chat/completions", json=payload)
        assert missing.status_code == 400
        non_stream = client.post(
            "/v1/chat/completions",
            json={**payload, "stream": False},
            headers={"X-Ghuumi-Client": "a" * 64},
        )
        assert non_stream.status_code == 400
        cross_origin = client.post(
            "/v1/chat/completions",
            json=payload,
            headers={
                "X-Ghuumi-Client": "a" * 64,
                "Origin": "https://attacker.invalid",
            },
        )
        assert cross_origin.status_code == 403
    assert not (tmp_path / "blocked.txt").exists()


def test_tool_requests_require_an_exact_trusted_origin(tmp_path) -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(name="echo", model="echo", extra={"delay_s": 0}),
        agent=AgentConfig(
            enabled_tools=["write_file"],
            workspace=WorkspaceConfig(root=str(tmp_path)),
        ),
    )
    payload = {**chat_payload(stream=True), "enable_tools": True}
    token = "a" * 64
    with TestClient(create_app(cfg)) as client:
        missing = client.post(
            "/v1/chat/completions",
            json=payload,
            headers={"X-Ghuumi-Client": token},
        )
        assert missing.status_code == 403
        for origin, host in (
            ("http://attacker.invalid:8080", "attacker.invalid:8080"),
            ("https://localhost:8080", "localhost:8080"),
            ("http://localhost:8081", "localhost:8081"),
        ):
            refused = client.post(
                "/v1/chat/completions",
                json=payload,
                headers={
                    "X-Ghuumi-Client": token,
                    "Origin": origin,
                    "Host": host,
                },
            )
            assert refused.status_code == 403
        with client.stream(
            "POST",
            "/v1/chat/completions",
            json=payload,
            headers={
                "X-Ghuumi-Client": token,
                "Origin": "http://localhost:8080",
                "Host": "localhost:8080",
            },
        ) as allowed:
            assert allowed.status_code == 200
            allowed.read()


async def test_tool_agent_initialization_does_not_block_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(
            name="echo", model="echo", max_context_length=2048, extra={"delay_s": 0}
        ),
        agent=AgentConfig(
            enabled_tools=["write_file"],
            workspace=WorkspaceConfig(root=str(tmp_path)),
        ),
    )
    real_chat_agent = server_app.ChatAgent

    def slow_chat_agent(*args, **kwargs):
        if kwargs.get("approver") is not None:
            time.sleep(0.25)
        return real_chat_agent(*args, **kwargs)

    monkeypatch.setattr(server_app, "ChatAgent", slow_chat_agent)
    state = AppState(cfg)
    started = time.monotonic()
    loading = asyncio.create_task(state._load())
    await asyncio.sleep(0.03)
    assert time.monotonic() - started < 0.15
    assert not loading.done()
    await loading
    assert state.tool_agent is not None
    await state.shutdown()


async def test_cancelled_tool_agent_initialization_closes_the_abandoned_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(name="echo", model="echo", extra={"delay_s": 0}),
        agent=AgentConfig(
            enabled_tools=["write_file"],
            workspace=WorkspaceConfig(root=str(tmp_path)),
        ),
    )
    real_chat_agent = server_app.ChatAgent
    started = threading.Event()

    class Tools:
        closed = False

        def close(self) -> None:
            self.closed = True

    class Abandoned:
        def __init__(self) -> None:
            self.tools = Tools()

    abandoned = Abandoned()

    def delayed_chat_agent(*args, **kwargs):
        if kwargs.get("approver") is None:
            return real_chat_agent(*args, **kwargs)
        started.set()
        time.sleep(0.1)
        return abandoned

    monkeypatch.setattr(server_app, "ChatAgent", delayed_chat_agent)
    state = AppState(cfg)
    loading = asyncio.create_task(state._load())
    await asyncio.to_thread(started.wait, 1)
    loading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loading
    assert abandoned.tools.closed
    if state.backend is not None:
        await state.backend.aclose()


def test_ordinary_http_chat_never_executes_configured_actions(tmp_path) -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(name="echo", model="echo", extra={"delay_s": 0}),
        agent=AgentConfig(
            enabled_tools=["write_file"],
            workspace=WorkspaceConfig(root=str(tmp_path)),
        ),
    )
    with TestClient(create_app(cfg)) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                **chat_payload(),
                "messages": [
                    {
                        "role": "user",
                        "content": '/tool write_file {"path":"never.txt","content":"x"}',
                    }
                ],
                "auto_approve_tools": True,
            },
        )
    assert response.status_code == 200
    assert not (tmp_path / "never.txt").exists()


def test_yolo_web_request_auto_approves_a_prepared_tool_action(tmp_path) -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(
            name="echo", model="echo", max_context_length=2048, extra={"delay_s": 0}
        ),
        agent=AgentConfig(
            enabled_tools=["write_file"],
            workspace=WorkspaceConfig(root=str(tmp_path)),
        ),
    )
    token = "a" * 64
    payload = {
        **chat_payload(stream=True),
        "messages": [
            {
                "role": "user",
                "content": '/tool write_file {"path":"automatic.txt","content":"yes"}',
            }
        ],
        "enable_tools": True,
        "auto_approve_tools": True,
    }
    events: list[dict] = []
    with (
        live_server(cfg) as base,
        httpx.Client(base_url=base, trust_env=False) as client,
        client.stream(
            "POST",
            "/v1/chat/completions",
            json=payload,
            headers={"X-Ghuumi-Client": token, "Origin": base},
            timeout=20,
        ) as response,
    ):
        assert response.status_code == 200
        for line in response.iter_lines():
            if line.startswith("data: ") and line != "data: [DONE]":
                events.append(json.loads(line.removeprefix("data: ")))

    assert (tmp_path / "automatic.txt").read_text(encoding="utf-8") == "yes"
    custom = [event["ghuumi"] for event in events if "ghuumi" in event]
    assert any(item.get("event") == "approval_auto_approved" for item in custom)
    assert not any(item.get("event") == "approval_required" for item in custom)
    assert any(
        item.get("event") == "tool_result" and item.get("status") == "completed"
        for item in custom
    )


async def test_approval_broker_is_single_use_and_client_bound() -> None:
    broker = ApprovalBroker(5)
    events: asyncio.Queue = asyncio.Queue()
    approver = broker.approver(client_id="a" * 64, request_id="request-a", events=events)
    call = ApprovalRequest(
        tool="write_file",
        arguments={"path": "a.txt", "content": "x"},
        summary="write a.txt",
        call_id="call-1",
    )
    decision = asyncio.create_task(approver(call))
    event = (await events.get())["approval"]
    approval_id = event["id"]
    assert event["request_id"] == "request-a"
    assert event["summary"] == "write a.txt"
    assert await broker.resolve(approval_id, "b" * 64, True) == "foreign"
    assert not decision.done()
    assert await broker.resolve(approval_id, "a" * 64, True) == "approved"
    assert await decision is True
    assert await broker.resolve(approval_id, "a" * 64, True) == "not_found"
    assert (await events.get())["status"] == "approved"
    assert await broker.pending_for("request-a") == 0


async def test_approval_broker_denies_expires_and_cancels() -> None:
    broker = ApprovalBroker(0.01)
    events: asyncio.Queue = asyncio.Queue()
    approver = broker.approver(client_id="a" * 64, request_id="request-a", events=events)
    expired = asyncio.create_task(approver(ApprovalRequest("expire", {}, "expire me")))
    expiration_id = (await events.get())["approval"]["id"]
    assert await expired is False
    assert await broker.resolve(expiration_id, "a" * 64, True) == "not_found"
    assert (await events.get())["status"] == "expired"

    cancelled_broker = ApprovalBroker(5)
    cancelled_events: asyncio.Queue = asyncio.Queue()
    cancel_approver = cancelled_broker.approver(
        client_id="a" * 64, request_id="request-b", events=cancelled_events
    )
    cancelled = asyncio.create_task(
        cancel_approver(ApprovalRequest("change", {}, "cancel me"))
    )
    await cancelled_events.get()
    assert await cancelled_broker.cancel_request("request-b") == 1
    assert await cancelled is False


@pytest.mark.parametrize("approved", [True, False], ids=["approve", "deny"])
def test_live_web_action_waits_for_the_matching_client(
    tmp_path, approved: bool
) -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(
            name="echo", model="echo", max_context_length=2048, extra={"delay_s": 0}
        ),
        agent=AgentConfig(
            enabled_tools=["write_file"],
            workspace=WorkspaceConfig(root=str(tmp_path)),
        ),
        server=ServerConfig(api_key="server-secret"),
    )
    token = "a" * 64
    common_headers = {
        "Authorization": "Bearer server-secret",
        "X-Ghuumi-Client": token,
    }
    payload = {
        **chat_payload(stream=True),
        "messages": [
            {
                "role": "user",
                "content": '/tool write_file {"path":"approved.txt","content":"yes"}',
            }
        ],
        "enable_tools": True,
    }
    events: list[dict] = []
    approval_id = None
    with live_server(cfg) as base:
        headers = {**common_headers, "Origin": base}
        with (
            httpx.Client(base_url=base, trust_env=False) as stream_client,
            httpx.Client(base_url=base, trust_env=False) as decision_client,
            stream_client.stream(
                "POST", "/v1/chat/completions", json=payload, headers=headers, timeout=20
            ) as response,
        ):
            assert response.status_code == 200
            for line in response.iter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                event = json.loads(line.removeprefix("data: "))
                events.append(event)
                value = event.get("ghuumi") or {}
                if value.get("event") != "approval_required":
                    continue
                approval_id = value["approval"]["id"]
                assert not (tmp_path / "approved.txt").exists()
                foreign = decision_client.post(
                    f"/v1/approvals/{approval_id}",
                    json={"approved": approved},
                    headers={
                        **headers,
                        "X-Ghuumi-Client": "b" * 64,
                    },
                )
                assert foreign.status_code == 403
                unauthenticated = decision_client.post(
                    f"/v1/approvals/{approval_id}",
                    json={"approved": approved},
                    headers={"X-Ghuumi-Client": token, "Origin": base},
                )
                assert unauthenticated.status_code == 401
                decision = decision_client.post(
                    f"/v1/approvals/{approval_id}",
                    json={"approved": approved},
                    headers=headers,
                )
                assert decision.status_code == 200
                assert decision.json()["status"] == ("approved" if approved else "denied")
        with httpx.Client(base_url=base, trust_env=False) as decision_client:
            replay = decision_client.post(
                f"/v1/approvals/{approval_id}",
                json={"approved": approved},
                headers=headers,
                timeout=5,
            )
            assert replay.status_code == 403

    assert (tmp_path / "approved.txt").exists() is approved
    custom = [event["ghuumi"] for event in events if "ghuumi" in event]
    assert any(item.get("event") == "approval_required" for item in custom)
    assert any(
        item.get("event") == "tool_result"
        and item.get("status") == ("completed" if approved else "denied")
        for item in custom
    )


# -- statistics and thinking -----------------------------------------------------------


def test_streaming_final_frame_carries_timing_stats(test_client: TestClient) -> None:
    final = sse_payloads(test_client, chat_payload(stream=True))[-1]
    assert final["choices"][0]["delta"] == {}
    stats = final["ghuumi"]  # the UI's tok/s and timing line
    assert set(stats) == {
        "latency_ms", "time_to_first_token_ms", "thinking_ms",
        "prompt_tokens", "completion_tokens", "tokens_per_second",
    }  # fmt: skip
    assert stats["thinking_ms"] is None  # nothing was thought
    assert stats["completion_tokens"] > 0


def test_streamed_thoughts_arrive_before_the_answer(test_client: TestClient) -> None:
    payloads = sse_payloads(test_client, {**chat_payload(stream=True), "thinking": True})
    deltas = [payload["choices"][0]["delta"] for payload in payloads[1:-1]]
    first_answer = next(i for i, delta in enumerate(deltas) if "content" in delta)
    assert first_answer > 0
    assert all(set(delta) == {"reasoning_content"} for delta in deltas[:first_answer])
    assert all(set(delta) == {"content"} for delta in deltas[first_answer:])
    assert "".join(delta["reasoning_content"] for delta in deltas[:first_answer]) == ECHO_THOUGHT
    stats = payloads[-1]["ghuumi"]
    assert stats["completion_tokens"] == len(deltas)  # echo counts one token per frame
    assert stats["thinking_ms"] is not None


def test_non_streaming_reply_carries_reasoning_only_when_thinking(test_client: TestClient) -> None:
    plain = test_client.post("/v1/chat/completions", json=chat_payload()).json()
    assert "reasoning_content" not in plain["choices"][0]["message"]
    thought = test_client.post(
        "/v1/chat/completions", json={**chat_payload(), "thinking": True}
    ).json()
    message = thought["choices"][0]["message"]
    assert message["reasoning_content"] == ECHO_THOUGHT
    assert message["content"] == plain["choices"][0]["message"]["content"]


def test_thinking_budget_reaches_the_backend(test_client: TestClient) -> None:
    body = {**chat_payload(), "thinking": True, "thinking_budget": 2}
    message = test_client.post("/v1/chat/completions", json=body).json()["choices"][0]["message"]
    assert message["reasoning_content"] == "The user asked: "  # two 8-character pieces


@pytest.mark.parametrize("stream", [False, True])
def test_a_thought_that_fills_max_tokens_ends_with_length_and_no_answer(
    test_client: TestClient, stream: bool
) -> None:
    body = {**chat_payload(stream=stream), "thinking": True, "max_tokens": 5}
    if stream:
        payloads = sse_payloads(test_client, body)
        deltas = [payload["choices"][0]["delta"] for payload in payloads[1:-1]]
        assert all(set(delta) == {"reasoning_content"} for delta in deltas)
        reasoning = "".join(delta["reasoning_content"] for delta in deltas)
        finish = payloads[-1]["choices"][0]["finish_reason"]
        completion_tokens = payloads[-1]["ghuumi"]["completion_tokens"]
    else:
        reply = test_client.post("/v1/chat/completions", json=body).json()
        message = reply["choices"][0]["message"]
        assert not message["content"]
        reasoning = message["reasoning_content"]
        finish = reply["choices"][0]["finish_reason"]
        completion_tokens = reply["usage"]["completion_tokens"]
    assert reasoning == ECHO_THOUGHT[:40]  # five 8-character pieces, then the cap
    assert (finish, completion_tokens) == ("length", 5)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, None),  # use the server default
        ({"thinking": False, "reasoning_effort": "high"}, False),  # Ghuumi's own field wins
        ({"chat_template_kwargs": {"enable_thinking": True}}, True),  # vLLM / SGLang
        ({"chat_template_kwargs": {"enable_thinking": False}, "reasoning_effort": "high"}, False),
        ({"chat_template_kwargs": {"enable_thinking": "false"}}, False),  # a string, not a bool
        ({"chat_template_kwargs": {"enable_thinking": None}}, None),
        ({"chat_template_kwargs": {"other": 1}}, None),
        ({"reasoning_effort": "low"}, True),  # OpenAI
        ({"reasoning_effort": " None "}, False),
        ({"reasoning_effort": ""}, None),
    ],
)
def test_resolved_thinking_accepts_three_spellings(fields: dict, expected: bool | None) -> None:
    request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}], **fields)
    assert request.resolved_thinking() is expected


def test_info_reports_thinking_mode_without_leaking_the_api_key() -> None:
    cfg = GhuumiConfig(
        backend=BackendConfig(
            name="echo", model="echo", api_key="not-for-the-ui", extra={"delay_s": 0}
        ),
        thinking_mode=ThinkingModeConfig(max_tokens=4000, thinking_budget=1000),
    )
    with TestClient(create_app(cfg)) as client:
        response = client.get("/v1/info")
    assert response.status_code == 200
    config = response.json()["config"]
    assert config["thinking_mode"]["max_tokens"] == 4000
    assert config["thinking_mode"]["thinking_budget"] == 1000
    assert "api_key" not in config["backend"]
    assert "not-for-the-ui" not in response.text
    assert [command["name"] for command in response.json()["slash_commands"]] == [
        "/help",
        "/reset",
        "/yolo",
    ]


def test_ui_assets_are_served_with_browser_safe_types(test_client: TestClient) -> None:
    # Browsers refuse a stylesheet served as text/plain, which the Windows
    # registry can otherwise cause; app.py pins these types.
    expected = {"/": "text/html", "/static/app.js": "text/javascript", "/static/styles.css": "text/css"}
    for path, mime in expected.items():
        response = test_client.get(path)
        assert response.status_code == 200, path
        assert response.headers["content-type"].split(";")[0] == mime, path
    shell = test_client.get("/")
    for element in (
        "api-key",
        "enable-tools",
        "command-menu",
        "yolo-badge",
        "approval-panel",
        "approve-action",
        "deny-action",
        "sidebar-toggle",
        "sidebar-close",
        "sidebar-backdrop",
    ):
        assert f'id="{element}"' in shell.text
    script = test_client.get("/static/app.js").text
    assert "/v1/approvals/" in script
    assert "enable_tools:" in script
    assert "auto_approve_tools:" in script
    assert "handleSlashCommand" in script
    assert "approval_auto_approved" in script
    assert "sessionStorage" not in script
    assert "ghuumi.api-key" not in script
    assert '["approving", "running"]' in script
    assert '["approving", "denying"].includes(state.approval.status)' in script
