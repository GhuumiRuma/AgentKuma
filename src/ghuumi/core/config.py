"""Configuration: one typed object assembled from four ordered sources.

Precedence (later wins)
-----------------------
1. **Field defaults** in this file — always valid, so Ghuumi runs with zero setup.
2. **YAML file** (``configs/*.yaml``) — the reproducible, commit-to-git layer.
3. **Environment variables** (``GHUUMI_BACKEND__MODEL=...``) — the deployment
   layer; how you change a container's behaviour without rebuilding it.
4. **Explicit overrides** (CLI flags) — the "just this once" layer.

Why implement the merge by hand instead of leaning on a settings framework:
precedence bugs in configuration are miserable to debug, and the rule above is
about forty lines of obvious code. Being able to *read* the rule is worth more
than the abstraction.

Everything is validated by Pydantic, so a typo in a YAML key fails loudly at
startup rather than silently doing the wrong thing 40 minutes into a run.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ghuumi.core.errors import ConfigError
from ghuumi.core.types import GenerationParams

ENV_PREFIX = "GHUUMI_"
ENV_NESTED_DELIMITER = "__"
REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = REPO_ROOT / "configs"


class _Base(BaseModel):
    # `extra="forbid"` converts a silent typo into a startup error. This single
    # setting removes an entire category of "why is my config being ignored" bugs.
    model_config = ConfigDict(extra="forbid")


def default_models_dir() -> str:
    """Where downloaded GGUF weights live unless `backend.models_dir` says otherwise."""
    return str(Path.home() / ".cache" / "ghuumi" / "models")


class LlamaServerOptions(_Base):
    """Knobs for the managed `llama-server` process (backend `llamacpp_server`).

    Ghuumi starts llama.cpp's own HTTP server as a child process and talks to it
    over the OpenAI protocol. llama.cpp ships new model architectures and kernels
    weeks before Python bindings do, so this is how Ghuumi stays current: update
    one binary, not your code.
    """

    # Path to llama-server(.exe). None = tools/llama.cpp/ (installed by
    # scripts/get-llama-server.ps1), then whatever is on PATH.
    binary: str | None = None
    host: str = "127.0.0.1"
    port: int | None = None  # None = pick a free port at startup
    # Concurrent sequences ("slots"). Continuous batching interleaves them in
    # one forward pass, so 4 parallel requests cost far less than 4x the time.
    parallel: int = Field(default=4, ge=1, le=64)
    # One shared KV-cache pool for all slots (instead of ctx/parallel each), so a
    # single long conversation can still use the whole context window.
    kv_unified: bool = True
    flash_attn: Literal["on", "off", "auto"] = "on"
    # KV-cache precision: f16 (default) | q8_0 | q4_0. q8_0 halves KV memory at a
    # small quality cost; useful for very long contexts on small GPUs.
    cache_type_k: str | None = None
    cache_type_v: str | None = None
    # Mixture-of-Experts offload: keep the expert weights of the first N layers
    # in system RAM. The lever that fits a 35B MoE on a 12-16 GB GPU.
    n_cpu_moe: int | None = Field(default=None, ge=0)
    batch_size: int | None = Field(default=None, ge=1)  # -b, logical batch for prompts
    ubatch_size: int | None = Field(default=None, ge=1)  # -ub, physical batch
    # Text injected when a thinking budget runs out, nudging the model to answer.
    reasoning_budget_message: str = (
        "\n\nI have used my thinking budget, so I will now give my best final answer.\n"
    )
    startup_timeout_s: float = Field(default=900.0, gt=0)
    log_file: str | None = None  # None = runs/logs/llama-server-<port>.log
    extra_args: list[str] = Field(default_factory=list)  # appended verbatim

    @field_validator("flash_attn", mode="before")
    @classmethod
    def _flash_attn_from_bool(cls, value: Any) -> Any:
        # YAML 1.1, which also parses env overrides, reads a bare on/off as a bool.
        if isinstance(value, bool):
            return "on" if value else "off"
        return value


class BackendConfig(_Base):
    """Which inference engine to load, and how."""

    name: str = "transformers"
    model: str = "Qwen/Qwen2.5-7B-Instruct"

    # -- local hardware placement (transformers / llamacpp) ------------------
    device: str = "auto"  # auto | cuda | cuda:0 | cpu | mps
    dtype: str = "auto"  # auto | bfloat16 | float16 | float32
    load_in_4bit: bool = False  # QLoRA-style NF4 quantization; needs [quant]
    load_in_8bit: bool = False
    attn_implementation: str | None = None  # e.g. "flash_attention_2" when available
    max_context_length: int = 8192
    trust_remote_code: bool = False
    # transformers only. Greedy (temperature 0) requests that arrive together
    # are decoded as one batch of up to this many; 1 turns batching off. A
    # decoding step reads every weight once for the whole batch, so a batch of
    # 32 runs nearly as fast as one request: what makes a full benchmark of a
    # small model take minutes, not hours. Sampled requests never batch.
    max_batch_size: int = Field(default=1, ge=1, le=512)

    # LoRA adapters produced by `ghuumi train`. Loading an adapter is how you
    # deploy a fine-tune without touching the multi-gigabyte base weights.
    adapter_path: str | None = None

    # -- remote backends (openai_compat: vLLM, Ollama, TGI, hosted APIs) -----
    base_url: str | None = None
    api_key: str | None = None
    timeout_s: float = 300.0

    # -- GGUF / llama.cpp ----------------------------------------------------
    model_path: str | None = None
    n_gpu_layers: int = -1  # -1 = all (llamacpp_server: as many as fit); see default.yaml
    n_threads: int | None = None
    # Download/cache directory for GGUF weights resolved from "org/repo:QUANT"
    # specs. Point it at your biggest, fastest disk (GHUUMI_BACKEND__MODELS_DIR).
    models_dir: str = Field(default_factory=default_models_dir)
    llama_server: LlamaServerOptions = Field(default_factory=LlamaServerOptions)

    extra: dict[str, Any] = Field(default_factory=dict)


class ThinkingModeConfig(_Base):
    """Sampling preset applied *only* when thinking is on.

    Reasoning models are tuned with different decoding settings for their two
    modes (Qwen3.6: temperature 1.0 when thinking, 0.7 when not). Precedence:
    ``generation`` < ``thinking_mode`` (if thinking) < per-request overrides.
    Every field is optional; unset fields fall through to ``generation``.
    """

    max_tokens: int | None = Field(default=None, ge=1, le=131_072)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    top_k: int | None = Field(default=None, ge=0)
    min_p: float | None = Field(default=None, ge=0.0, le=1.0)
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    repetition_penalty: float | None = Field(default=None, ge=0.5, le=2.0)
    thinking_budget: int | None = Field(default=None, ge=0)


# Programs that would turn one approved argv into arbitrary commands: shells,
# script hosts and launchers. `run_command` exists to avoid shell strings. This
# list is best-effort: an allowed program can still run others (`python -c`,
# npm scripts), so approval, not this list, is what decides what runs.
_SHELLS = frozenset({
    "at", "bash", "busybox", "chroot", "cmd", "command", "conhost", "crontab", "csh",
    "cscript", "dash", "doas", "elvish", "env", "explorer", "fish", "forfiles", "ionice",
    "ksh", "mshta", "nice", "nohup", "nu", "pkexec", "powershell", "powershell_ise",
    "pwsh", "regsvr32", "rundll32", "runas", "runuser", "schtasks", "setsid", "sh",
    "start", "stdbuf", "su", "sudo", "taskset", "tcsh", "timeout", "wmic", "wscript",
    "wsl", "wt", "xargs", "xonsh", "zsh",
})  # fmt: skip
_PROGRAM_NAME = re.compile(r"[a-z0-9][a-z0-9._+-]*")
_PROGRAM_SUFFIXES = (".exe", ".com", ".cmd", ".bat")


def program_name(raw: str) -> str:
    """Normalize a program name for allowlist checks: ``"Python.EXE"`` -> ``"python"``."""
    name = raw.strip().lower()
    for suffix in _PROGRAM_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def canonical_http_origin(raw: str) -> str:
    """Normalize a complete HTTP(S) origin, rejecting paths and credentials."""
    try:
        parsed = urlsplit(raw.strip())
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{raw!r} is not a valid HTTP origin") from exc
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.hostname in {"*", "0.0.0.0", "::"}
    ):
        raise ValueError(
            f"{raw!r} is not a complete HTTP(S) origin without path, query or credentials"
        )
    host = parsed.hostname.lower()
    shown_host = f"[{host}]" if ":" in host else host
    scheme = parsed.scheme.lower()
    default_port = 80 if scheme == "http" else 443
    shown_port = f":{port}" if port and port != default_port else ""
    return f"{scheme}://{shown_host}{shown_port}"


class WorkspaceConfig(_Base):
    """The project folder the agent may work in, and what it may run there.

    A configured root is required before an interface can offer project-folder
    tools. Every changing action still needs an approver: the terminal prompt or
    the server's request-scoped approval flow. See src/ghuumi/agent/workspace.py
    and src/ghuumi/agent/commands.py.
    """

    # The folder. None = no workspace, so the file and command tools are off.
    root: str | None = None
    # Programs `run_command` may start, by bare name. Shells and launchers are
    # refused here, because one approved argv could then run anything.
    allowed_commands: list[str] = Field(
        default_factory=lambda: ["python", "node", "npm", "npx", "dotnet"]
    )
    # Shells are separate from run_command. They are offered only when named
    # explicitly, so an existing config cannot become a shell allowlist by
    # accident.
    allowed_shells: list[str] = Field(default_factory=list)
    command_timeout_s: int = Field(default=300, ge=1, le=3600)
    # Caps on what one tool call can pour into the context window.
    max_output_chars: int = Field(default=16_000, ge=1_000, le=200_000)
    max_file_bytes: int = Field(default=262_144, ge=1_024, le=8_388_608)
    max_list_entries: int = Field(default=500, ge=10, le=10_000)
    # The web client may switch among the configured root and Git repositories
    # found beneath it. Discovery never leaves this explicitly trusted folder.
    discovery_depth: int = Field(default=4, ge=1, le=8)
    max_discovered_workspaces: int = Field(default=100, ge=1, le=1_000)

    @field_validator("allowed_commands")
    @classmethod
    def _bare_program_names(cls, value: list[str]) -> list[str]:
        names: list[str] = []
        for raw in value:
            name = program_name(raw)
            if not _PROGRAM_NAME.fullmatch(name):
                raise ValueError(f"{raw!r} is not a bare program name (no paths or spaces)")
            if name in _SHELLS:
                raise ValueError(f"{raw!r} is a shell or launcher, which could run any command")
            names.append(name)
        return list(dict.fromkeys(names))

    @field_validator("allowed_shells")
    @classmethod
    def _known_shells(cls, value: list[str]) -> list[str]:
        names: list[str] = []
        for raw in value:
            name = program_name(raw)
            if name not in {"powershell", "pwsh", "cmd"}:
                raise ValueError(f"{raw!r} is not a supported shell (powershell, pwsh, cmd)")
            names.append(name)
        return list(dict.fromkeys(names))


class McpServerConfig(_Base):
    """One MCP (Model Context Protocol) server whose tools the agent may call.

    Give either ``command`` (a local server started over stdio) or ``url`` (a
    remote streamable-HTTP server). Every call asks by default; ``auto_approve``
    is an explicit terminal opt-out unless ``force_approval`` is true. Web and
    desktop force every MCP call. See src/ghuumi/agent/mcp.py.
    """

    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,24}$")
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = Field(default=None, pattern=r"^https?://")
    headers: dict[str, str] = Field(default_factory=dict)
    # Offer only these server tools (empty = all of them).
    include: list[str] = Field(default_factory=list)
    # Server tools that run without asking. Only for tools that cannot change anything.
    auto_approve: list[str] = Field(default_factory=list)
    # Override auto_approve for an entire server, for example a browser server
    # whose seemingly read-only actions still interact with live user state.
    force_approval: bool = False
    timeout_s: int = Field(default=60, ge=1, le=3600)

    @model_validator(mode="after")
    def _one_transport(self) -> McpServerConfig:
        if bool(self.command) == bool(self.url):
            raise ValueError(f"MCP server '{self.name}' needs exactly one of command or url")
        return self


class AgentConfig(_Base):
    """How the conversation itself is managed."""

    system_prompt: str = (
        "You are Ghuumi, a precise and helpful assistant. "
        "Answer directly and concisely. Lead with the answer, then justify it. "
        "If you are uncertain, say so plainly and state what would resolve the "
        "uncertainty. Never invent citations, APIs, file paths, or numbers."
    )
    # Budget for conversation history, in tokens. When exceeded, the memory
    # policy decides what to drop or compress.
    max_history_tokens: int = 6144
    memory_policy: str = "sliding_window"  # sliding_window | drop_oldest | none
    # Tools the model may call; empty means "pure chat". chat/serve/app
    # --workspace adds the project-folder tools. See src/ghuumi/agent/tools.py.
    enabled_tools: list[str] = Field(default_factory=list)
    # Rounds of tool calls per message; then the agent stops and asks to continue.
    max_tool_iterations: int = Field(default=10, ge=1, le=100)
    workspace: WorkspaceConfig = Field(default_factory=WorkspaceConfig)
    # MCP servers to connect to at start-up; chat/serve/app --mcp-file adds more.
    mcp_servers: list[McpServerConfig] = Field(default_factory=list)
    # Set by `ghuumi chat --dev`: the workspace is Ghuumi's own source tree.
    developer_mode: bool = False
    expertise: list[Literal["coding", "playwright", "windows", "apis"]] = Field(default_factory=list)
    knowledge_files: list[str] = Field(default_factory=list)
    max_knowledge_chars: int = Field(default=6000, ge=0, le=24000)
    # Documentation indexes built by `ghuumi learn TOPIC --source FOLDER`. The
    # passages matching each question are added to it, within this budget.
    knowledge_indexes: list[str] = Field(default_factory=list)
    max_retrieved_chars: int = Field(default=6000, ge=0, le=24000)


class ServerConfig(_Base):
    """HTTP surface."""

    host: str = "127.0.0.1"
    port: int = 8080
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    # Guards against one huge request starving every other caller.
    max_concurrent_requests: int = 8
    request_timeout_s: float = 600.0
    approval_timeout_s: float = Field(default=120.0, ge=1.0, le=3600.0)
    # Exact origins allowed to start and resolve tool actions. Empty keeps the
    # conservative loopback-only defaults derived by AppState.
    tool_origins: list[str] = Field(default_factory=list)
    serve_ui: bool = True
    api_key: str | None = None  # when set, requests must send a matching bearer token

    @field_validator("api_key")
    @classmethod
    def _usable_api_key(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or value != value.strip()):
            raise ValueError("api_key must be a non-empty key without leading/trailing spaces")
        return value

    @field_validator("tool_origins")
    @classmethod
    def _canonical_tool_origins(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(canonical_http_origin(origin) for origin in value))


class TelemetryConfig(_Base):
    """Observability. Off-box telemetry is opt-in and off by default."""

    # The levels that both Python logging and uvicorn understand.
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: str = "console"  # console | json
    metrics_enabled: bool = True  # in-process counters exposed at /metrics
    trace_file: str | None = None  # JSONL of every request, for offline analysis

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> Any:
        # Accept "warn", " Info " and similar; reject typos at load time rather
        # than as a KeyError deep inside uvicorn when the server starts.
        if isinstance(value, str):
            level = value.strip().upper()
            return {"WARN": "WARNING", "FATAL": "CRITICAL"}.get(level, level)
        return value


class AcademicConfig(_Base):
    """Opt-in server catalogue; the standalone academic CLI needs no model."""

    enabled: bool = False
    database: str = Field(
        default_factory=lambda: str(Path.home() / ".local" / "share" / "ghuumi" / "academic.sqlite")
    )
    brave_api_key: str | None = None
    # Optional: raises OpenAlex's free daily budget tenfold. Sent as a bearer header.
    openalex_api_key: str | None = None
    # Your own address, required by Unpaywall's API. Never stored with sources.
    contact_email: str | None = Field(default=None, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    monitor_interval_s: int = Field(default=0, ge=0, le=604800)
    monitor_batch_size: int = Field(default=10, ge=1, le=20)


class AutonomyConfig(_Base):
    """Opt-in self-improvement loop: pull open sources, train, promote only on a pass.

    Nothing runs unless `enabled` is true and you start `ghuumi autonomy run`.
    """

    enabled: bool = False
    home: str = Field(
        default_factory=lambda: str(Path.home() / ".local" / "share" / "ghuumi" / "autonomy")
    )
    # Search phrases; each becomes an OpenAlex open-access query.
    topics: list[str] = Field(default_factory=list)
    # Only works whose copy carries one of these licences are collected.
    licenses: list[str] = Field(default_factory=lambda: ["cc0", "cc-by", "cc-by-sa", "public-domain"])
    works_per_topic: int = Field(default=5, ge=1, le=20)
    max_documents_per_cycle: int = Field(default=20, ge=1, le=200)
    max_chars_per_document: int = Field(default=60_000, ge=1000, le=500_000)
    # Training starts once this many new, verified examples have accumulated.
    examples_per_passage: int = Field(default=2, ge=1, le=5)
    min_new_examples: int = Field(default=200, ge=1)
    max_examples_per_cycle: int = Field(default=2000, ge=1)
    eval_fraction: float = Field(default=0.1, gt=0.0, lt=0.5)
    # A YAML in the `ghuumi train` format; the cycle fills in data and output paths.
    train_template: str | None = None
    # A new adapter is promoted only if it scores at least the base model's
    # pass rate on this eval suite minus `max_regression` (0 = no worse).
    gate_suite: str = "smoke"
    max_regression: float = Field(default=0.0, ge=0.0, le=1.0)
    # Seconds between cycles for `ghuumi autonomy run --loop`.
    interval_s: int = Field(default=86_400, ge=60)
    # Serve the promoted adapter and documentation index in chat/serve/app.
    use_promoted: bool = True


class EducationConfig(_Base):
    """Where the Education page (/education) finds `ghuumi bench` results."""

    # Folders of `ghuumi bench` runs, or single runs. Relative paths start at the
    # Ghuumi folder, like the runner's default output, runs/bench.
    runs_dirs: list[str] = Field(default_factory=lambda: [str(REPO_ROOT / "runs" / "bench")])


class GamingConfig(_Base):
    """Settings that leave room for a game on the graphics card.

    Used by `ghuumi serve --gaming` and `ghuumi app --gaming`, and by `ghuumi app`
    on its own when less than `below_free_gb` of graphics memory is free as it
    starts. A model that overfills the card does not fail: Windows moves memory
    to system RAM and both the model and the game slow to a crawl.
    """

    below_free_gb: float | None = Field(default=None, gt=0)  # None: only when asked
    # Merged over `backend` in gaming mode, e.g. a smaller context and n_cpu_moe.
    backend: dict[str, Any] = Field(default_factory=dict)


class GhuumiConfig(_Base):
    """The single object every subsystem reads from."""

    backend: BackendConfig = Field(default_factory=BackendConfig)
    generation: GenerationParams = Field(default_factory=GenerationParams)
    thinking_mode: ThinkingModeConfig = Field(default_factory=ThinkingModeConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    academic: AcademicConfig = Field(default_factory=AcademicConfig)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    education: EducationConfig = Field(default_factory=EducationConfig)
    gaming: GamingConfig = Field(default_factory=GamingConfig)

    @model_validator(mode="after")
    def _gaming_backend_is_valid(self) -> GhuumiConfig:
        if self.gaming.backend:
            self.with_gaming()  # a typo there fails at load, not when a game is running
        return self

    def with_gaming(self) -> GhuumiConfig:
        """This config with `gaming.backend` merged over `backend`."""
        if not self.gaming.backend:
            raise ConfigError(
                "This profile has no gaming settings.",
                hint="Add a `gaming:` section, as configs/qwen36.yaml has.",
            )
        merged = deep_merge(self.backend.model_dump(), self.gaming.backend)
        return self.model_copy(update={"backend": BackendConfig.model_validate(merged)})

    def dump_yaml(self) -> str:
        """Serialize the *fully resolved* config.

        Print this when reporting a bug or recording an experiment: it captures
        every layer already merged, which makes a run reproducible.
        """
        return yaml.safe_dump(self.model_dump(mode="json"), sort_keys=False, width=100)


# ---------------------------------------------------------------------------
# Source merging
# ---------------------------------------------------------------------------


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge `overlay` into `base`, returning a new dict.

    Nested dicts merge key-by-key; every other type (including lists) is
    replaced wholesale. Replacing lists is deliberate — "append or replace?" is
    ambiguous, and silent appending produces duplicated stop-sequences and
    duplicated CORS origins that take an hour to track down.
    """
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _coerce(raw: str) -> Any:
    """Parse an env var string into a Python scalar.

    YAML's scalar rules give us ``true``/``false``, ints, floats, and quoted
    strings for free, and fall back to the raw string when parsing fails.
    """
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw
    return raw if parsed is None and raw != "null" else parsed


def env_overrides(environ: dict[str, str] | None = None) -> dict[str, Any]:
    """Build a nested dict from ``GHUUMI_SECTION__FIELD`` variables.

    ``GHUUMI_BACKEND__MODEL=Qwen/Qwen2.5-1.5B-Instruct``
        -> ``{"backend": {"model": "Qwen/Qwen2.5-1.5B-Instruct"}}``
    """
    source = os.environ if environ is None else environ
    known_sections = set(GhuumiConfig.model_fields)
    out: dict[str, Any] = {}

    for key, raw in source.items():
        if not key.startswith(ENV_PREFIX):
            continue
        path = key[len(ENV_PREFIX) :].lower().split(ENV_NESTED_DELIMITER)
        # Skip bare knobs like GHUUMI_LOG_LEVEL that are not section paths.
        if len(path) < 2 or path[0] not in known_sections:
            continue
        cursor = out
        for part in path[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[path[-1]] = _coerce(raw)
    return out


def load_config(
    path: str | Path | None = None,
    *,
    overrides: dict[str, Any] | None = None,
    use_env: bool = True,
) -> GhuumiConfig:
    """Assemble the final config from all four sources.

    Parameters
    ----------
    path:
        A bare profile name, always resolved against ``configs/``
        (``load_config("local-gpu")`` -> ``configs/local-gpu.yaml``), or a YAML
        file: a path with a folder in it or a ``.yaml``/``.yml`` suffix. See
        `config_file`.
    overrides:
        Highest-precedence nested dict, normally built from CLI flags.
    use_env:
        Set ``False`` in tests so the ambient environment cannot leak in.
    """
    data: dict[str, Any] = {}

    if path is not None:
        resolved = config_file(path)
        if not resolved.is_file():
            raise ConfigError(
                f"Config file not found: {path}",
                hint=f"Available profiles: {', '.join(list_profiles()) or '(none)'}. A file "
                "outside configs/ needs a folder or a .yaml suffix, e.g. ./my-profile.yaml",
            )
        loaded = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"Config file {resolved} must contain a YAML mapping at the top level")
        data = deep_merge(data, loaded)

    if use_env:
        data = deep_merge(data, env_overrides())

    if overrides:
        data = deep_merge(data, overrides)

    try:
        return GhuumiConfig(**data)
    except Exception as exc:
        raise ConfigError(f"Invalid configuration: {exc}") from exc


def config_file(path: str | Path) -> Path:
    """The file `load_config` reads for `path`.

    A bare name (no folder, no ``.yaml``/``.yml`` suffix) is always a profile in
    ``configs/``, never a file in the current folder: ``ghuumi chat --workspace``
    makes running Ghuumi inside a cloned project normal, and a file named
    ``qwen36`` there could otherwise point ``base_url`` at another server or set
    the ``llama_server.binary`` that starts before anything asks you. To read a
    file in the current folder, write ``./qwen36`` or ``qwen36.yaml``.
    """
    raw = str(path)
    candidate = Path(raw)
    if candidate.name == raw and candidate.suffix.lower() not in (".yaml", ".yml"):
        return CONFIG_DIR / f"{raw}.yaml"
    return candidate


def list_profiles() -> list[str]:
    """Names of the YAML profiles shipped in ``configs/``."""
    if not CONFIG_DIR.exists():
        return []
    return sorted(p.stem for p in CONFIG_DIR.glob("*.yaml"))
