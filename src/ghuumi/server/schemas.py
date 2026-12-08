"""Wire schemas for the HTTP API.

These are separate from `ghuumi.core.types` on purpose. Core types are the
*internal* vocabulary and may be refactored freely; these are the *published
contract* that external clients depend on and must stay stable. Collapsing the
two saves a few lines today and makes every internal rename a breaking API
change forever.

The shapes mirror OpenAI's chat-completions API so existing clients work
unmodified.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ghuumi.core.types import ChatResult, Message, Role


class ChatMessageIn(BaseModel):
    """One inbound message. Tolerant of what clients actually send."""

    model_config = ConfigDict(extra="ignore")

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = ""
    name: str | None = None
    tool_call_id: str | None = None

    def to_domain(self) -> Message:
        return Message(
            role=Role(self.role),
            content=self.content or "",
            name=self.name,
            tool_call_id=self.tool_call_id,
        )


class ChatReferenceIn(BaseModel):
    """One explicitly attached workspace or GitHub context item."""

    kind: Literal["file", "issue", "pull"]
    path: str | None = Field(default=None, max_length=1024)
    number: int | None = Field(default=None, ge=1, le=2_000_000_000)

    @model_validator(mode="after")
    def _one_target(self) -> ChatReferenceIn:
        if self.kind == "file" and self.path is not None and self.number is None:
            return self
        if self.kind != "file" and self.path is None and self.number is not None:
            return self
        raise ValueError(
            "file references need path; issue and pull references need number"
        )


class ChatCompletionRequest(BaseModel):
    """Inbound `/v1/chat/completions` body.

    Every generation field is `None` by default so that "absent" is
    distinguishable from "explicitly zero". Only fields the client actually set
    override the server config — otherwise a client library that helpfully sends
    `temperature=1.0` would silently stomp your tuned defaults.
    """

    model_config = ConfigDict(extra="ignore")

    model: str | None = None
    messages: list[ChatMessageIn]
    stream: bool = False
    # Ghuumi-only. The normal OpenAI-compatible path stays tool-free unless the
    # same-origin web client explicitly opts in and can prove its client identity.
    enable_tools: bool = False
    # Ghuumi-only, same-origin context attached by the workspace UI. References
    # are resolved by the server and appended to a user message, never to the
    # privileged system prompt.
    references: list[ChatReferenceIn] = Field(default_factory=list, max_length=12)
    # Session opt-in used by the UI's /yolo command. It has an effect only when
    # enable_tools is true, and never adds tools to an otherwise tool-free chat.
    auto_approve_tools: bool = False

    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)  # newer OpenAI alias
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    top_k: int | None = Field(default=None, ge=0)
    min_p: float | None = Field(default=None, ge=0.0, le=1.0)
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    repetition_penalty: float | None = Field(default=None, ge=0.5, le=2.0)
    stop: list[str] | str | None = None
    seed: int | None = None

    # Reasoning ("thinking") controls. Three spellings are accepted because
    # clients differ: Ghuumi's own `thinking`; vLLM/SGLang's
    # `chat_template_kwargs.enable_thinking`; OpenAI's `reasoning_effort`
    # ("none" turns thinking off, any other value turns it on).
    thinking: bool | None = None
    thinking_budget: int | None = Field(default=None, ge=0)
    chat_template_kwargs: dict[str, Any] | None = None
    reasoning_effort: str | None = None

    def resolved_thinking(self) -> bool | None:
        """The client's thinking choice, or None to use the server default."""
        if self.thinking is not None:
            return self.thinking
        enabled = (self.chat_template_kwargs or {}).get("enable_thinking")
        if isinstance(enabled, str):  # some clients send "false", and bool("false") is True
            return enabled.strip().lower() in {"true", "1", "yes", "on"}
        if enabled is not None:
            return bool(enabled)
        effort = (self.reasoning_effort or "").strip().lower()
        if effort:
            return effort != "none"
        return None

    def generation_overrides(self) -> dict[str, Any]:
        stop = [self.stop] if isinstance(self.stop, str) else self.stop
        return {
            "max_tokens": self.max_tokens or self.max_completion_tokens,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "top_k": self.top_k,
            "min_p": self.min_p,
            "presence_penalty": self.presence_penalty,
            "repetition_penalty": self.repetition_penalty,
            "stop": stop,
            "seed": self.seed,
            "thinking": self.resolved_thinking(),
            "thinking_budget": self.thinking_budget,
        }

    def to_domain(self) -> list[Message]:
        return [m.to_domain() for m in self.messages]


class UsageOut(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChoiceOut(BaseModel):
    index: int = 0
    message: dict[str, Any]
    finish_reason: str = "stop"


class ChatCompletionResponse(BaseModel):
    """Non-streaming response body."""

    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[ChoiceOut]
    usage: UsageOut
    # Non-standard, additive: clients that do not know about it ignore it, and
    # the UI uses it to show real tok/s instead of a guess.
    ghuumi: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_result(cls, result: ChatResult) -> ChatCompletionResponse:
        message: dict[str, Any] = {"role": "assistant", "content": result.message.content}
        if result.message.reasoning:
            message["reasoning_content"] = result.message.reasoning
        return cls(
            id=result.id,
            created=result.created,
            model=result.model,
            choices=[ChoiceOut(message=message, finish_reason=result.finish_reason)],
            usage=UsageOut(
                prompt_tokens=result.usage.prompt_tokens,
                completion_tokens=result.usage.completion_tokens,
                total_tokens=result.usage.total_tokens,
            ),
            ghuumi={
                "latency_ms": round(result.latency_ms, 1),
                "time_to_first_token_ms": (
                    round(result.time_to_first_token_ms, 1)
                    if result.time_to_first_token_ms
                    else None
                ),
                "tokens_per_second": round(result.tokens_per_second, 2),
            },
        )


def sse_chunk(
    *,
    completion_id: str,
    model: str,
    delta: str | None = None,
    reasoning: str | None = None,
    role: str | None = None,
    finish_reason: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one `chat.completion.chunk` event body.

    Thinking text travels in `delta.reasoning_content`, the field vLLM,
    llama.cpp and DeepSeek use; clients that do not know it ignore it.
    """
    if role:
        body: dict[str, Any] = {"role": role}
    else:
        body = {}
        if reasoning:
            body["reasoning_content"] = reasoning
        if delta is not None:
            body["content"] = delta
    payload: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": body, "finish_reason": finish_reason}],
    }
    if extra:
        payload["ghuumi"] = extra
    return payload


def new_completion_id() -> str:
    return f"chatcmpl-{uuid.uuid4().hex[:24]}"


class ModelCard(BaseModel):
    id: str
    object: str = "model"
    created: int = Field(default_factory=lambda: int(time.time()))
    owned_by: str = "ghuumi"


class ModelList(BaseModel):
    object: str = "list"
    data: list[ModelCard]


class HealthResponse(BaseModel):
    status: Literal["ok", "loading", "error"]
    version: str
    backend: str
    model: str
    loaded: bool
    detail: str | None = None


class ApprovalDecision(BaseModel):
    approved: bool


class WorkspaceSelectionIn(BaseModel):
    workspace_id: str = Field(pattern=r"^[a-f0-9]{20}$")


class WorkspaceWriteIn(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    content: str = Field(max_length=8_388_608)


class InlineCompletionIn(BaseModel):
    prefix: str = Field(default="", max_length=32_000)
    suffix: str = Field(default="", max_length=16_000)
    path: str | None = Field(default=None, max_length=1024)
    language: str | None = Field(default=None, max_length=80)
    max_tokens: int = Field(default=128, ge=16, le=512)

    @model_validator(mode="after")
    def _has_context(self) -> InlineCompletionIn:
        if not self.prefix and not self.path:
            raise ValueError("prefix or path is required")
        return self


class ErrorBody(BaseModel):
    message: str
    type: str
    hint: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody
