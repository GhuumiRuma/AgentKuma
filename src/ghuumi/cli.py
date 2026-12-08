"""Command-line entry point: `ghuumi <command>`.

One binary, eight commands::

    ghuumi serve     # API + web UI
    ghuumi chat      # terminal REPL, no server needed
    ghuumi info      # what is installed, what hardware is visible
    ghuumi config    # print the fully resolved configuration
    ghuumi train     # fine-tune or pretrain
    ghuumi eval      # quick check: speed and a few known answers
    ghuumi bench     # public benchmarks with confidence intervals; compare runs
    ghuumi distill   # turn a teacher model's graded answers into training data
    ghuumi learn     # build a reference pack, or index a documentation folder

Two rules keep the CLI fast and debuggable:

* **Heavy imports happen inside command bodies**, never at module scope. `ghuumi
  --help` must not import torch; if it did, every invocation would cost several
  seconds.
* **Every command that loads a model accepts `--config`** plus flags for the
  settings you change most, for one-off experiments without editing YAML.
  Backend flags are written into the config; `chat`'s generation flags travel
  with each message, as the UI's settings do, so they beat the profile's presets.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Literal, cast

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from ghuumi import __version__
from ghuumi.academic.cli import app as academic_app
from ghuumi.core.errors import GhuumiError

app = typer.Typer(
    name="ghuumi",
    help="Local-first, scalable LLM agent.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()

app.add_typer(academic_app, name="academic")

CONTEXT_HELP = (
    "Context window in tokens. With llama-server it sizes the KV cache, the main "
    "VRAM cost after the weights: lower it (e.g. 65536) to free GPU memory."
)


def _build_overrides(**kwargs: Any) -> dict[str, Any]:
    """Turn flat CLI flags into the nested dict shape `load_config` expects."""
    mapping = {
        "backend": ("backend", "name"),
        "model": ("backend", "model"),
        "device": ("backend", "device"),
        "dtype": ("backend", "dtype"),
        "adapter": ("backend", "adapter_path"),
        "base_url": ("backend", "base_url"),
        "load_in_4bit": ("backend", "load_in_4bit"),
        "context": ("backend", "max_context_length"),
        "host": ("server", "host"),
        "port": ("server", "port"),
        "temperature": ("generation", "temperature"),
        "max_tokens": ("generation", "max_tokens"),
        "thinking": ("generation", "thinking"),
        "thinking_budget": ("generation", "thinking_budget"),
        "log_level": ("telemetry", "log_level"),
    }
    out: dict[str, Any] = {}
    for key, value in kwargs.items():
        if value is None or key not in mapping:
            continue
        section, field = mapping[key]
        out.setdefault(section, {})[field] = value
    return out


def _load(config: str | None, *, gaming: bool = False, **flags: Any):
    from ghuumi.core.config import deep_merge, load_config

    overrides = _build_overrides(**flags)
    cfg = load_config(config, overrides=overrides)
    if gaming:
        cfg.with_gaming()  # refuses a profile without gaming settings
        # Over the profile and the environment, under the command's own flags.
        cfg = load_config(config, overrides=deep_merge({"backend": cfg.gaming.backend}, overrides))
    from ghuumi.autonomy.store import apply_promoted

    return apply_promoted(cfg)


def _configure_agent_access(
    cfg: Any,
    *,
    workspace: str | None,
    mcp_file: list[str],
    shells: list[str],
    require_workspace: bool,
) -> None:
    """Apply the same opt-in tool controls to chat, serve and app."""
    if mcp_file:
        if require_workspace and not workspace and not cfg.agent.workspace.root:
            raise typer.BadParameter(
                "--mcp-file needs an explicitly configured project folder for this interface; "
                "add --workspace DIR."
            )
        from ghuumi.agent.mcp import load_mcp_file

        for path in mcp_file:
            cfg.agent.mcp_servers.extend(load_mcp_file(path))
    if shells and not workspace and not cfg.agent.workspace.root:
        raise typer.BadParameter("--shell needs an explicitly configured --workspace DIR.")
    if workspace:
        from ghuumi.agent.tools import WORKSPACE_TOOLS

        cfg.agent.workspace.root = workspace
        cfg.agent.enabled_tools = list(dict.fromkeys([*cfg.agent.enabled_tools, *WORKSPACE_TOOLS]))
    if shells:
        from ghuumi.core.config import WorkspaceConfig

        combined = list(dict.fromkeys([*cfg.agent.workspace.allowed_shells, *shells]))
        try:
            cfg.agent.workspace = WorkspaceConfig(
                **{**cfg.agent.workspace.model_dump(), "allowed_shells": combined}
            )
        except ValueError as exc:
            raise typer.BadParameter(f"invalid --shell: {exc}") from exc
        cfg.agent.enabled_tools = list(dict.fromkeys([*cfg.agent.enabled_tools, "run_shell"]))


def _shortcut_access_args(
    workspace: str | None, mcp_file: list[str], shells: list[str]
) -> list[str]:
    args: list[str] = []
    if workspace:
        args.extend(["--workspace", str(Path(workspace).resolve())])
    for path in mcp_file:
        args.extend(["--mcp-file", str(Path(path).resolve())])
    for shell in shells:
        args.extend(["--shell", shell])
    return args


# ---------------------------------------------------------------------------


@app.command()
def serve(
    config: str = typer.Option(None, "--config", "-c", help="YAML file or profile name."),
    backend: str = typer.Option(None, "--backend", "-b", help="echo | llamacpp_server | transformers | llamacpp | openai_compat"),
    model: str = typer.Option(None, "--model", "-m", help="Model id or path."),
    device: str = typer.Option(None, "--device", help="auto | cuda | cpu | mps"),
    adapter: str = typer.Option(None, "--adapter", help="Path to a trained LoRA adapter."),
    context: int = typer.Option(None, "--context", min=512, help=CONTEXT_HELP),
    host: str = typer.Option(None, "--host"),
    port: int = typer.Option(None, "--port", "-p"),
    log_level: str = typer.Option(None, "--log-level"),
    gaming: bool = typer.Option(False, "--gaming", help="Use the profile's gaming settings, leaving room for a game."),
    workspace: str = typer.Option(
        None, "--workspace", "-w", help="Project folder to expose behind the web approval flow."
    ),
    mcp_file: list[str] = typer.Option(
        None, "--mcp-file",
        help="MCP server JSON file; repeatable. Calls use the web approval flow.",
    ),
    shell: list[str] = typer.Option(
        None, "--shell",
        help="Opt in to a shell for run_shell: powershell, pwsh or cmd; repeatable.",
    ),
) -> None:
    """Start the HTTP API and the web UI."""
    cfg = _load(
        config, gaming=gaming, backend=backend, model=model, device=device, adapter=adapter,
        context=context, host=host, port=port, log_level=log_level,
    )
    _configure_agent_access(
        cfg, workspace=workspace, mcp_file=mcp_file, shells=shell, require_workspace=True
    )

    console.print(
        Panel.fit(
            f"[bold cyan]Ghuumi[/] v{__version__}\n\n"
            f"[dim]backend[/]  {cfg.backend.name}\n"
            f"[dim]model[/]    {cfg.backend.model}\n"
            f"[dim]device[/]   {cfg.backend.device}\n\n"
            f"[bold]UI[/]   http://{cfg.server.host}:{cfg.server.port}\n"
            f"[bold]API[/]  http://{cfg.server.host}:{cfg.server.port}/v1\n"
            f"[bold]Docs[/] http://{cfg.server.host}:{cfg.server.port}/docs",
            border_style="cyan",
        )
    )
    console.print("[dim]Model loads in the background; the UI shows progress.[/]\n")

    from ghuumi.server.app import run

    run(cfg)


@app.command("app")
def desktop_app(
    config: str = typer.Option(None, "--config", "-c", help="YAML file or profile name."),
    gaming: bool = typer.Option(False, "--gaming", help="Use the profile's gaming settings, leaving room for a game started afterwards."),
    install: bool = typer.Option(False, "--install", help="Put Ghuumi shortcuts on the desktop and in the Start menu (Windows)."),
    workspace: str = typer.Option(
        None, "--workspace", "-w", help="Project folder to expose behind the app approval flow."
    ),
    mcp_file: list[str] = typer.Option(
        None, "--mcp-file",
        help="MCP server JSON file; repeatable. Calls use the app approval flow.",
    ),
    shell: list[str] = typer.Option(
        None, "--shell",
        help="Opt in to a shell for run_shell: powershell, pwsh or cmd; repeatable.",
    ),
) -> None:
    """Open Ghuumi in its own window; closing it stops the server it started."""
    from ghuumi import desktop
    from ghuumi.core.errors import ConfigError

    log = desktop.log_if_windowless()
    try:
        cfg = _load(config)
        _configure_agent_access(
            cfg, workspace=workspace, mcp_file=mcp_file, shells=shell, require_workspace=True
        )
        if install:
            if not config:
                raise ConfigError("Name the profile the shortcuts start.", hint="ghuumi app -c qwen36 --install")
            for path in desktop.install_shortcuts(
                desktop.profile_argument(config),
                gaming=bool(cfg.gaming.backend),
                extra_args=_shortcut_access_args(workspace, mcp_file, shell),
            ):
                console.print(f"[green]shortcut:[/] {escape(path)}")
            return
        free = desktop.free_graphics_gb() if cfg.gaming.below_free_gb and not gaming else None
        cfg, gamed = desktop.settings_for(cfg, gaming=gaming, free_gb=free)
        if gamed:
            why = "asked for" if gaming else f"{free:.1f} GiB of graphics memory free, under {cfg.gaming.below_free_gb:g}"
            console.print(f"[yellow]gaming settings[/] ({why}): leaving room on the graphics card")
        desktop.run_app(cfg)
    except Exception as exc:
        if log is not None:  # no console: say what went wrong in a message box
            text = f"{exc.message}\n\n{exc.hint or ''}" if isinstance(exc, GhuumiError) else f"Ghuumi stopped: {exc}"
            desktop.notify(f"{text.strip()}\n\nDetails: {log}", error=True)
        raise


@app.command()
def chat(
    config: str = typer.Option(None, "--config", "-c"),
    backend: str = typer.Option(None, "--backend", "-b"),
    model: str = typer.Option(None, "--model", "-m"),
    device: str = typer.Option(None, "--device"),
    adapter: str = typer.Option(None, "--adapter"),
    context: int = typer.Option(None, "--context", min=512, help=CONTEXT_HELP),
    temperature: float = typer.Option(None, "--temperature", "-t", min=0.0, max=2.0),
    max_tokens: int = typer.Option(None, "--max-tokens", min=1, max=131072),
    think: bool = typer.Option(None, "--think/--no-think", help="Force reasoning on or off (default: profile)."),
    thinking_budget: int = typer.Option(None, "--thinking-budget", min=0, help="Max thinking tokens before answering."),
    prompt: str = typer.Option(None, "--prompt", "-q", help="Answer one question and exit."),
    workspace: str = typer.Option(
        None, "--workspace", "-w",
        help="Project folder the agent may work in: list, read, create and edit files there, "
        "and run allowed programs (agent.workspace.allowed_commands). It shows you each change "
        "and command first, and does it only if you answer y.",
    ),
    mcp_file: list[str] = typer.Option(
        None, "--mcp-file",
        help="JSON file of MCP servers ({\"mcpServers\": {...}}); repeatable. Their tools join the "
        "agent's, and every call asks you first unless the server lists it in autoApprove.",
    ),
    shell: list[str] = typer.Option(
        None, "--shell",
        help="Opt in to a shell for run_shell: powershell, pwsh or cmd; repeatable. "
        "Requires --workspace.",
    ),
    dev: bool = typer.Option(
        False, "--dev",
        help="Developer mode: the project folder is Ghuumi's own source, so the agent can change "
        "and test itself. Starts a ghuumi-dev/<time> git branch; changes stay uncommitted.",
    ),
) -> None:
    """Chat in the terminal, with no server in between."""
    import asyncio

    cfg = _load(config, backend=backend, model=model, device=device, adapter=adapter, context=context)
    if dev:
        if workspace:
            raise typer.BadParameter("--dev and --workspace both set the project folder; use one.")
        workspace = _enter_developer_mode(cfg)
    _configure_agent_access(
        cfg, workspace=workspace, mcp_file=mcp_file, shells=shell, require_workspace=False
    )
    # Sent with every message, as the UI sends its settings, so a flag beats both
    # of the profile's presets: `generation` and, while thinking, `thinking_mode`.
    overrides = {"temperature": temperature, "max_tokens": max_tokens,
                 "thinking": think, "thinking_budget": thinking_budget}
    with _exit_cleanly_on_signals():
        asyncio.run(_chat_loop(cfg, prompt, overrides))


def _enter_developer_mode(cfg: Any) -> str:
    """Point the agent at Ghuumi's own source and put its edits on a fresh branch."""
    import subprocess
    from datetime import datetime

    from ghuumi.core.config import REPO_ROOT

    root = REPO_ROOT
    if not (root / "pyproject.toml").is_file() or not (root / "src" / "ghuumi").is_dir():
        raise typer.BadParameter(
            "--dev needs Ghuumi installed from a source checkout (pip install -e .); "
            f"no source tree found at {root}."
        )
    cfg.agent.developer_mode = True
    cfg.agent.max_tool_iterations = max(cfg.agent.max_tool_iterations, 30)
    branch = datetime.now().strftime("ghuumi-dev/%Y%m%d-%H%M%S")
    try:
        done = subprocess.run(  # noqa: S603, S607 - fixed argv, no shell
            ["git", "-C", str(root), "checkout", "-b", branch],
            capture_output=True, text=True, timeout=30,
        )
        ok = done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if ok:
        console.print(f"[yellow]developer mode:[/] self-edits go on git branch [bold]{branch}[/] "
                      "(uncommitted; review with git diff)")
    else:
        console.print("[yellow]developer mode:[/] could not start a git branch, so edits cannot be "
                      "rolled back with git. Back up the folder first.")
    return str(root)


def _visible(text: str) -> str:
    """`text` with control and invisible formatting characters spelled out.

    What the model sends is untrusted: an escape sequence or a right-to-left
    override in a file's content could hide or disguise lines of the approval
    prompt itself. Tabs and ``\\n`` stay as they are; every other line break
    (``\\r``, ``\\x85``, U+2028, U+2029, ...) is spelled out, so the only lines
    the prompt shows are the ones the summary was built with.
    """
    import unicodedata

    return "".join(
        ch if ch in "\t\n" or unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp")
        else f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}"
        for ch in text
    )


def _printable(text: str) -> str:
    """Streamed model text with the control characters that steer a terminal spelled out.

    The model can repeat what a file or a command's output told it to, and an
    escape sequence printed raw could clear the screen, hide the text after it
    or redraw what came before, including the next approval prompt. A carriage
    return, which would let a line overwrite itself, is dropped. Unlike
    `_visible`, this keeps formatting characters such as the joiners inside
    emoji, since a reply is read rather than approved.
    """
    import unicodedata

    return "".join(
        "" if ch == "\r"
        else ch if ch in "\t\n" or unicodedata.category(ch) != "Cc"
        else f"\\x{ord(ch):02x}"
        for ch in text
    )


@contextmanager
def _exit_cleanly_on_signals() -> Iterator[None]:
    """On POSIX, turn a hangup or a `kill` into an exit that runs the cleanups.

    The programs `run_command` starts run in a session of their own, out of
    reach of the terminal, and are stopped by the cleanup that ends the turn.
    By default these signals end Python on the spot, skipping that cleanup, so
    closing the terminal would leave a dev server running. Windows needs none
    of this: a Job Object ends them however Ghuumi exits. A signal someone
    chose to ignore (``nohup``) or handle stays as it was.
    """
    if sys.platform == "win32":
        yield
        return
    import signal

    def leave(signum: int, frame: Any) -> None:
        raise SystemExit(128 + signum)

    previous = {}
    for signum in (signal.SIGHUP, signal.SIGTERM):
        if signal.getsignal(signum) == signal.SIG_DFL:
            previous[signum] = signal.signal(signum, leave)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


async def _approve(request: Any) -> bool:
    """Show exactly what a tool call will do, and ask. Anything but yes is no."""
    _show_approval(request)
    _discard_type_ahead()
    try:
        # Blocking on purpose: nothing else may run while you decide.
        answer = console.input(escape("Allow this? [y/N] "))
    except (EOFError, KeyboardInterrupt):  # no one to answer: the safe answer is no
        console.print()
        return False
    return answer.strip().lower() in ("y", "yes")


def _show_approval(request: Any, *, title: str | None = None) -> None:
    """Render one prepared action without making it run."""
    from rich.text import Text

    body = Text()
    for line in _visible(request.summary).splitlines():
        style = ""
        if line.startswith("+") and not line.startswith("+++"):
            style = "green"
        elif line.startswith("-") and not line.startswith("---"):
            style = "red"
        elif line.startswith("@@"):
            style = "cyan"
        elif line.startswith("$ "):
            style = "bold"  # so a long command that wraps cannot pass for the lines below it
        body.append(line + "\n", style=style)
    body.rstrip()
    console.print(Panel(body, title=f"[bold]{escape(title or request.tool)}[/]", title_align="left",
                        border_style="yellow"))


def _discard_type_ahead() -> None:
    """Drop the keys typed before the approval prompt appeared.

    While the model streams you may answer its prose ("Shall I go ahead?"), and
    that "y" and Enter, read by the prompt, would approve a change before you
    had seen it. Only an interactive terminal is flushed: piped answers, as in
    tests and scripts, are meant for the prompts, in order.
    """
    stdin = sys.stdin
    try:
        if stdin is None or not stdin.isatty():
            return
    except (AttributeError, OSError, ValueError):  # replaced or closed
        return
    if sys.platform == "win32":
        import msvcrt

        for _ in range(65_536):  # bounded, in case a console keeps reporting a key
            if not msvcrt.kbhit():
                break
            msvcrt.getwch()
    else:
        import termios

        with suppress(termios.error, OSError, ValueError):
            termios.tcflush(stdin.fileno(), termios.TCIFLUSH)


async def _chat_loop(cfg: Any, single_prompt: str | None, overrides: dict[str, Any]) -> None:
    from rich.text import Text

    from ghuumi.agent.chat import ChatAgent
    from ghuumi.agent.lessons import LessonStore, LessonStoreError
    from ghuumi.agent.slash import SlashCommandError, SlashSession, parse_slash_command
    from ghuumi.core.registry import BACKENDS
    from ghuumi.core.types import Message

    lesson_store: LessonStore | None = None
    commands = SlashSession()

    async def approve(request: Any) -> bool:
        if not commands.auto_approve:
            return await _approve(request)
        _show_approval(request, title=f"{request.tool} - YOLO auto-approved")
        return True

    with console.status(f"[cyan]loading {cfg.backend.model}…", spinner="dots"):
        backend = BACKENDS.create(cfg.backend.name, cfg.backend)
        # Before load: a bad knowledge pack, tool name or project folder fails
        # with nothing to release. The terminal can ask, so it is the approver.
        agent = ChatAgent(backend, cfg, approver=approve)
        if cfg.agent.workspace.root is not None:
            lesson_store = LessonStore(cfg.agent.workspace.root)
            commands.lesson_store = lesson_store
        await backend.load()

    info = backend.info()
    console.print(f"[dim]{info.model_id} on {info.device} ({info.dtype}), "
                  f"{info.context_length:,} token context[/]")
    if agent.tools:
        console.print(f"[dim]tools: {escape(', '.join(agent.tools.tools))}[/]")
    for problem in agent.tools.mcp_errors:
        console.print(f"[yellow]{escape(problem)}[/]")
    if agent.tools.workspace is not None:
        console.print(f"[dim]project folder:[/] {escape(str(agent.tools.workspace.root))} "
                      "[dim](every change and command asks you first)[/]")

    history: list[Message] = []

    async def ask(question: str) -> None:
        try:
            reference_context = (
                lesson_store.reference_context() if lesson_store is not None else None
            )
        except LessonStoreError as exc:
            console.print(f"[red]{escape(str(exc))}[/]")
            return
        history.append(Message.user(question))
        console.print()
        turn: list[Message] = []
        stats = None
        thinking = False
        mid_line = False
        # Print tokens as they arrive: the point of streaming is that you start
        # reading before generation finishes. Thoughts print dimmed; they are
        # never added to the history sent back to the model. Both are untrusted
        # text, so control characters are spelled out.
        async for chunk in agent.stream(
            history,
            reference_context=reference_context,
            transcript=turn,
            **overrides,
        ):
            if chunk.reasoning:
                if not thinking:
                    console.print("[dim italic]thinking…[/]")
                    thinking = True
                console.print(_printable(chunk.reasoning), end="", style="dim", markup=False, highlight=False)
            if chunk.delta:
                if thinking:
                    console.print("\n")
                    thinking = False
                printed = _printable(chunk.delta)
                if printed:
                    console.print(printed, end="", markup=False, highlight=False)
                    mid_line = not printed.endswith("\n")
            if chunk.tool_calls:
                if thinking or mid_line:
                    console.print()
                    thinking = mid_line = False
                for call in chunk.tool_calls:
                    shown = call["function"]["arguments"]
                    shown = shown if len(shown) <= 120 else shown[:120] + "…"
                    console.print(Text(_visible(f"» {call['function']['name']}({shown})"), style="cyan"))
            if chunk.tool_result:
                lines = chunk.tool_result.content.strip().splitlines()
                first = lines[0] if lines else "(empty)"
                style = ("red" if first.startswith("ERROR")
                         else "yellow" if first.startswith(("DENIED", "NOT RUN")) else "dim")
                console.print(Text(_visible(f"« {first[:200]}"), style=style))
            if chunk.usage:
                stats = chunk.usage
        console.print("\n")
        if stats:
            console.print(f"[dim]{stats.prompt_tokens} prompt + {stats.completion_tokens} completion tokens[/]")
        # The calls, their results and the answer, so the next turn knows what was done.
        history.extend(turn)

    try:
        if single_prompt:
            try:
                invocation = parse_slash_command(single_prompt, passthrough=("/tool",))
            except SlashCommandError as exc:
                console.print(f"[red]{escape(str(exc))}[/]")
                return
            if invocation is not None:
                try:
                    result = commands.run(invocation)
                except SlashCommandError as exc:
                    console.print(f"[red]{escape(str(exc))}[/]")
                    return
                if result.message:
                    console.print(
                        Text(
                            _visible(result.message),
                            style="yellow" if commands.auto_approve else "dim",
                        )
                    )
                return
            await ask(single_prompt)
            return

        console.print(
            "[dim]Type your message. /help lists commands, /learn saves a project "
            "convention, /reset clears history, /exit quits.[/]\n"
        )
        while True:
            try:
                question = console.input("[bold cyan]you ›[/] ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not question:
                continue
            try:
                invocation = parse_slash_command(question, passthrough=("/tool",))
            except SlashCommandError as exc:
                console.print(f"[red]{escape(str(exc))}[/]")
                continue
            if invocation is not None:
                try:
                    result = commands.run(invocation)
                except SlashCommandError as exc:
                    console.print(f"[red]{escape(str(exc))}[/]")
                    continue
                if result.action == "exit":
                    break
                if result.action == "reset":
                    history.clear()
                if result.message:
                    style = "yellow" if result.action == "yolo" and result.auto_approve else "dim"
                    console.print(Text(_visible(result.message), style=style))
                continue
            await ask(question)
    finally:
        agent.tools.close()
        await backend.aclose()


@app.command()
def info() -> None:
    """Show versions, hardware, and which optional components are installed."""
    import ghuumi.agent.tools  # noqa: F401 - registers the built-in tools
    from ghuumi.core.config import list_profiles
    from ghuumi.core.registry import BACKENDS, BENCHMARK_SUITES, BENCHMARKS, TOOLS

    table = Table(title=f"Ghuumi v{__version__}", show_header=False, border_style="dim")
    table.add_column(style="cyan", no_wrap=True)
    table.add_column()

    table.add_row("python", sys.version.split()[0])
    table.add_row("backends", ", ".join(BACKENDS.names()))
    table.add_row("tools", ", ".join(TOOLS.names()) or "(none)")
    table.add_row("benchmarks", ", ".join(BENCHMARKS.names()))
    table.add_row("benchmark suites", ", ".join(BENCHMARK_SUITES))
    table.add_row("profiles", ", ".join(list_profiles()) or "(none)")

    def probe(module: str) -> str:
        try:
            mod = __import__(module)
            return getattr(mod, "__version__", "installed")
        except ImportError:
            return "[dim]not installed[/]"

    for mod in ("torch", "transformers", "peft", "trl", "datasets", "bitsandbytes", "llama_cpp",
                "langdetect", "nltk"):
        table.add_row(mod, probe(mod))

    try:
        import torch

        if torch.cuda.is_available():
            for i in range(torch.cuda.device_count()):
                props = torch.cuda.get_device_properties(i)
                table.add_row(
                    f"cuda:{i}",
                    f"{props.name} · {props.total_memory / 1024**3:.1f} GB · "
                    f"sm_{props.major}{props.minor} · bf16={'yes' if torch.cuda.is_bf16_supported() else 'no'}",
                )
        else:
            table.add_row("cuda", "[dim]unavailable (CPU only)[/]")
    except ImportError:
        table.add_row("cuda", "[dim]torch not installed[/]")

    console.print(table)


@app.command("config")
def show_config(
    config: str = typer.Option(None, "--config", "-c"),
    backend: str = typer.Option(None, "--backend", "-b"),
    model: str = typer.Option(None, "--model", "-m"),
) -> None:
    """Print the fully merged configuration and exit.

    Run this whenever Ghuumi is not doing what you expect. It shows the result
    of all four config layers, so 'which setting actually won' stops being a
    guess.
    """
    cfg = _load(config, backend=backend, model=model)
    # Escaped: system prompts and stop sequences can hold brackets, such as "[/INST]".
    console.print(Panel(escape(cfg.dump_yaml()), title="resolved configuration", border_style="cyan"))


@app.command()
def learn(
    topic: str = typer.Argument(..., help="Language, framework or platform to learn."),
    source: Path = typer.Option(
        ...,
        "--source",
        help="Reviewed UTF-8 reference file, or a documentation folder to index "
        "(Markdown, MDX, reStructuredText, HTML or plain text).",
    ),
    version: str = typer.Option(..., "--version", help="Language/platform version."),
    output: Path = typer.Option(
        ...,
        "--output",
        "-o",
        help="New knowledge pack JSON file; for a folder, a new index file such as godot.sqlite.",
    ),
) -> None:
    """Learn from local references without downloads, execution, or fine-tuning.

    A file becomes a knowledge pack, added whole to every prompt. A folder
    becomes a documentation index: each question gets only its best passages.
    """
    if source.expanduser().is_dir():
        _learn_folder(topic, source, version, output)
        return

    from pydantic import ValidationError

    from ghuumi.agent.knowledge import KnowledgePack, describe_errors, read_local_text, save_pack
    from ghuumi.core.errors import ConfigError

    try:
        pack = KnowledgePack(
            topic=topic, version=version, source=source.name, content=read_local_text(source)
        )
    except ValidationError as exc:
        raise ConfigError(
            f"Cannot create knowledge pack {output}: {describe_errors(exc)}",
            hint="Topic, version and the --source text must be nonempty and within "
            "their length limits.",
        ) from exc
    save_pack(pack, output)
    console.print(f"Saved reference pack: {output}", markup=False)
    console.print("Add its absolute path to agent.knowledge_files and restart chat/server.")


def _learn_folder(topic: str, folder: Path, version: str, output: Path) -> None:
    """`ghuumi learn` for a folder: index it and report what was left out."""
    from collections import Counter

    from ghuumi.agent.doc_index import build_index, format_types

    with console.status("Indexing documentation...") as status:

        def progress(done: int, total: int) -> None:
            status.update(f"Indexing {done:,}/{total:,} files...")

        report = build_index(folder, output, topic=topic, version=version, progress=progress)
    console.print(f"Saved documentation index: {report.output}", markup=False)
    size = f"{report.bytes / 1e6:.1f} MB" if report.bytes >= 100_000 else f"{report.bytes / 1e3:.0f} kB"
    console.print(f"{report.files:,} files, {report.chunks:,} passages, {size}.")
    if report.empty:
        console.print(f"{report.empty:,} files had no new text (empty, redirect or duplicate pages).")
    reasons = Counter(skipped.reason for skipped in report.skipped)
    for reason, count in reasons.most_common():
        examples = [skipped.path for skipped in report.skipped if skipped.reason == reason]
        more = f" and {count - 3:,} more" if count > 3 else ""
        console.print(f"Skipped {count:,} ({reason}): {', '.join(examples[:3])}{more}", markup=False)
    if report.other_types:
        console.print(f"Ignored file types: {format_types(report.other_types)}", markup=False)
    console.print("Add its absolute path to agent.knowledge_indexes and restart chat/server.")


@app.command()
def train(
    config: str = typer.Argument(..., help="Training config YAML (see configs/train/)."),
    resume: str = typer.Option(None, "--resume", help="Checkpoint directory to resume from."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate config and data, then stop."),
) -> None:
    """Fine-tune (LoRA) or pretrain a model. See docs/TRAINING.md."""
    from ghuumi.train.runner import run_training

    run_training(Path(config), resume=resume, dry_run=dry_run)


@app.command("eval")
def evaluate(
    config: str = typer.Option(None, "--config", "-c"),
    backend: str = typer.Option(None, "--backend", "-b"),
    model: str = typer.Option(None, "--model", "-m"),
    adapter: str = typer.Option(None, "--adapter"),
    suite: str = typer.Option("smoke", "--suite", "-s", help="smoke | speed | jsonl file path"),
    output: str = typer.Option(None, "--output", "-o", help="Write results to this JSON file."),
    workspace: str = typer.Option(
        None,
        "--workspace",
        "-w",
        help="Project whose saved terminal lessons are added as reference data.",
    ),
    project_lessons: bool = typer.Option(
        True,
        "--project-lessons/--no-project-lessons",
        help="Include saved terminal lessons for the configured project.",
    ),
) -> None:
    """Measure latency, throughput, and answer quality."""
    import asyncio

    from ghuumi.eval.harness import run_eval

    cfg = _load(config, backend=backend, model=model, adapter=adapter)
    if workspace is not None:
        cfg.agent.workspace.root = str(Path(workspace).expanduser().resolve())
    asyncio.run(
        run_eval(
            cfg,
            suite=suite,
            output=output,
            use_project_lessons=project_lessons,
        )
    )


# ---------------------------------------------------------------------------
# ghuumi bench ...
# ---------------------------------------------------------------------------

bench_app = typer.Typer(
    help="Score models on public benchmarks; compare runs with significance tests.",
    no_args_is_help=True,
)
app.add_typer(bench_app, name="bench")


@bench_app.command("list")
def bench_list() -> None:
    """Show the available benchmarks."""
    from ghuumi.eval.benchmarks.runner import list_benchmarks

    table = Table(border_style="dim")
    table.add_column("name", style="cyan", no_wrap=True)
    table.add_column("what it measures")
    table.add_column("source", style="dim")
    table.add_column("runs code", justify="center")
    for row in list_benchmarks():
        table.add_row(row["name"], row["description"], row["source"],
                      "[yellow]yes[/]" if row["code_exec"] else "")
    console.print(table)
    console.print("[dim]Any .jsonl file in the golden-set format also works as a benchmark "
                  "(see data/bench/golden.jsonl).[/]")


@bench_app.command("run")
def bench_run(
    benchmarks: list[str] = typer.Argument(..., help="Names from `ghuumi bench list`, or golden-set .jsonl paths."),
    config: str = typer.Option(None, "--config", "-c", help="YAML file or profile name."),
    backend: str = typer.Option(None, "--backend", "-b"),
    model: str = typer.Option(None, "--model", "-m"),
    adapter: str = typer.Option(None, "--adapter"),
    context: int = typer.Option(None, "--context", min=512, help=CONTEXT_HELP),
    limit: int = typer.Option(100, "--limit", "-n", min=1, help="Questions per benchmark (a fixed, stratified sample)."),
    full: bool = typer.Option(False, "--full", help="Every question; overrides --limit."),
    seed: int = typer.Option(1234, "--seed", help="Picks the questions and each question's sampling seed."),
    think: bool = typer.Option(None, "--think/--no-think", help="Force reasoning on or off (default: profile)."),
    thinking_budget: int = typer.Option(None, "--thinking-budget", min=0, help="Max thinking tokens per question."),
    max_tokens: int = typer.Option(None, "--max-tokens", min=1, max=131072, help="Output cap per question (default: 8192; thinking adds --thinking-budget, or uses the profile's max_tokens without one)."),
    temperature: float = typer.Option(None, "--temperature", "-t", min=0.0, max=2.0, help="0 = greedy (default: the profile's preset)."),
    concurrency: int = typer.Option(None, "--concurrency", "-j", min=1, help="Questions in flight (default: what the backend can batch)."),
    label: str = typer.Option(None, "--label", help="Run name (default: <profile or model>-<thinking mode>, e.g. qwen36-think4096)."),
    out: str = typer.Option(None, "--out", "-o", help="This run's own folder (default runs/bench/<timestamp>-<label>). Point at an earlier run to resume it."),
    allow_code_exec: bool = typer.Option(False, "--allow-code-exec", help="Allow benchmarks that execute model-written code (humaneval, multipl_e)."),
    sandbox: str = typer.Option("none", "--sandbox", help="Where code benchmarks run model-written programs: none (this machine: a temp folder, time and memory limits) or docker (a throwaway container with no network; build its image first, see docs/BENCHMARKS.md)."),
    use_agent_prompt: bool = typer.Option(False, "--use-agent-prompt", help="Prepend Ghuumi's system prompt, as chat does."),
) -> None:
    """Run benchmarks; every answer is saved under runs/bench/."""
    import asyncio

    from ghuumi.core.errors import ConfigError
    from ghuumi.eval.benchmarks.codeexec import SANDBOXES
    from ghuumi.eval.benchmarks.runner import BenchRunner, BenchSettings, render_summaries

    if sandbox not in SANDBOXES:
        raise ConfigError(f"Unknown sandbox '{sandbox}'.", hint=f"Use one of: {', '.join(SANDBOXES)}.")
    cfg = _load(config, backend=backend, model=model, adapter=adapter, context=context)
    settings = BenchSettings(
        limit=None if full else limit,
        seed=seed,
        concurrency=concurrency,
        thinking=think,
        thinking_budget=thinking_budget,
        max_tokens=max_tokens,
        temperature=temperature,
        use_agent_prompt=use_agent_prompt,
        allow_code_exec=allow_code_exec,
        sandbox=cast(Literal["none", "docker"], sandbox),  # one of SANDBOXES, checked above
        label=label,
        out_dir=Path(out) if out else None,
    )
    runner = BenchRunner(cfg, settings, profile=config, console=console)
    summaries = asyncio.run(runner.run(benchmarks))
    out_dir = runner.out_dir
    console.print()
    render_summaries(console, summaries)
    for name, why in runner.skipped.items():
        console.print(f"[yellow]not run:[/] {escape(name)}: [dim]{escape(why)}[/]")
    console.print(f"\n[dim]saved to[/] {out_dir}")
    console.print(f"[dim]details:[/] ghuumi bench report {out_dir}")
    console.print(f"[dim]compare:[/] ghuumi bench compare <baseline-run> {out_dir}")


@bench_app.command("compare")
def bench_compare(
    baseline: str = typer.Argument(..., help="Results directory of the baseline run (A)."),
    candidate: str = typer.Argument(..., help="Results directory of the candidate run (B)."),
    examples: int = typer.Option(0, "--examples", "-e", min=0, help="Also show up to N questions per benchmark that the runs answered differently."),
) -> None:
    """Did B really beat A? Paired differences with confidence intervals and p-values."""
    from ghuumi.eval.benchmarks.runner import compare_runs, render_comparisons, render_flips

    render_comparisons(console, compare_runs(Path(baseline), Path(candidate)))
    if examples:
        render_flips(console, Path(baseline), Path(candidate), examples)


@bench_app.command("report")
def bench_report(
    run: str = typer.Argument(..., help="Results directory from `ghuumi bench run`."),
) -> None:
    """Show a saved run in detail: per-group accuracy, answer extraction, extra metrics."""
    from ghuumi.eval.benchmarks.runner import load_summaries, render_summaries

    render_summaries(console, load_summaries(Path(run)), details=True)


# ---------------------------------------------------------------------------
# ghuumi curriculum ...
# ---------------------------------------------------------------------------

curriculum_app = typer.Typer(
    help="Study one area at a time: collect references for it and measure it, repeatably.",
    no_args_is_help=True,
)
app.add_typer(curriculum_app, name="curriculum")


@curriculum_app.command("run")
def curriculum_run(
    phase_file: Path = typer.Argument(..., help="A phase file, e.g. configs/curriculum/cs-foundations.yaml."),
    config: str = typer.Option(None, "--config", "-c", help="YAML file or profile name."),
    collect: bool = typer.Option(True, "--collect/--no-collect", help="Search OpenAlex for open-access works per topic."),
    measure: bool = typer.Option(True, "--measure/--no-measure", help="Run the phase's benchmarks."),
    refresh: bool = typer.Option(False, "--refresh", help="Repeat the searches already done."),
    out_root: str = typer.Option(None, "--out-root", help="Folder for the phase's run (default: the first education.runs_dirs)."),
) -> None:
    """Run one phase; repeating it only does what is missing."""
    import asyncio
    from functools import partial

    from ghuumi.academic.catalog import Catalog
    from ghuumi.academic.discovery import discover
    from ghuumi.core.types import GenerationParams
    from ghuumi.eval.benchmarks.runner import (
        DEFAULT_OUT,
        BenchRunner,
        BenchSettings,
        default_label,
        render_summaries,
    )
    from ghuumi.server.education import resolve_dirs
    from ghuumi.train.curriculum import collect as collect_phase
    from ghuumi.train.curriculum import load_phase

    phase = load_phase(phase_file)
    cfg = _load(config)
    console.print(f"[bold]{escape(phase.title)}[/] [dim]({phase.id})[/]")
    if collect and phase.collect:
        search = partial(
            discover, provider="openalex", open_access_only=True, limit=20,
            openalex_api_key=cfg.academic.openalex_api_key,
        )
        result = collect_phase(phase, Catalog(cfg.academic.database), search, refresh=refresh)
        for row in result["searched"]:
            console.print(f"  {row['topic']} [dim]{escape(row['query'])}[/]: {row['found']} works")
        console.print(f"[dim]{result['skipped']} searches done before were skipped (--refresh repeats them)[/]")
        if result["error"]:
            console.print(f"[yellow]collection stopped:[/] {escape(result['error'])}. Run again later to continue.")
        console.print("[dim]review the finds on the Academic page before Ghuumi relies on them[/]")
    if measure and phase.measure:
        plan = phase.measure
        root = Path(out_root) if out_root else (resolve_dirs(cfg.education.runs_dirs) or [DEFAULT_OUT])[0]
        label = default_label(cfg.backend.model, config, GenerationParams(thinking=plan.think))
        settings = BenchSettings(limit=plan.limit, thinking=plan.think, out_dir=root / f"{phase.id}-{label}")
        runner = BenchRunner(cfg, settings, profile=config, console=console)
        summaries = asyncio.run(runner.run(plan.benchmarks))
        console.print()
        render_summaries(console, summaries)
        console.print(f"\n[dim]saved to[/] {runner.out_dir}")


# ---------------------------------------------------------------------------
# ghuumi autonomy ...
# ---------------------------------------------------------------------------

autonomy_app = typer.Typer(
    help="Let Ghuumi pull licensed open sources and train itself, behind an evaluation gate.",
    no_args_is_help=True,
)
app.add_typer(autonomy_app, name="autonomy")


def _autonomy_cfg(config: str | None):
    cfg = _load(config)
    if not cfg.autonomy.enabled:
        raise GhuumiError("Autonomy is switched off. Set `autonomy.enabled: true` in your config.")
    return cfg


@autonomy_app.command("pull")
def autonomy_pull(
    config: str = typer.Option(None, "--config", "-c", help="YAML file or profile name."),
) -> None:
    """Collect open-licensed works for `autonomy.topics` and refresh the documentation index."""
    import asyncio

    from ghuumi.autonomy.cycle import run_cycle

    report = asyncio.run(run_cycle(_autonomy_cfg(config), build=False, train=False))
    _print_cycle(report)


def _print_cycle(report: Any) -> None:
    console.print(f"{report.documents_added} documents added.", markup=False)
    for reason, count in report.pull_skipped.items():
        console.print(f"  skipped {count}: {reason}", markup=False)
    if report.pull_error:
        console.print(f"Collection stopped: {report.pull_error}", markup=False)
    if report.index:
        console.print(f"Documentation index: {report.index}", markup=False)
    console.print(
        f"{report.new_train_examples} train / {report.new_eval_examples} eval examples built.",
        markup=False,
    )
    if report.trained:
        console.print(
            f"Trained {report.adapter}: base {report.base_score:.0%}, adapter "
            f"{report.adapter_score:.0%} -> {'PROMOTED' if report.promoted else 'not promoted'}",
            markup=False,
        )
    if report.note:
        console.print(report.note.strip(), markup=False)


@autonomy_app.command("run")
def autonomy_run(
    config: str = typer.Option(None, "--config", "-c", help="YAML file or profile name."),
    loop: bool = typer.Option(False, "--loop", help="Repeat every autonomy.interval_s seconds."),
    train: bool = typer.Option(True, "--train/--no-train", help="Train when enough examples exist."),
) -> None:
    """Run the whole cycle: pull, index, build examples, train, gate, promote."""
    import asyncio

    from ghuumi.autonomy.cycle import run_cycle, run_loop

    cfg = _autonomy_cfg(config)
    if loop:
        with _exit_cleanly_on_signals():
            asyncio.run(run_loop(cfg, train=train))
        return
    _print_cycle(asyncio.run(run_cycle(cfg, train=train)))


@autonomy_app.command("status")
def autonomy_status(
    config: str = typer.Option(None, "--config", "-c", help="YAML file or profile name."),
) -> None:
    """Show what has been collected, trained and promoted."""
    from ghuumi.autonomy.store import Store

    cfg = _load(config)
    store = Store(cfg.autonomy.home)
    state = store.state()
    examples = store.read_examples()
    console.print(f"Home: {store.home}", markup=False)
    console.print(f"Enabled: {cfg.autonomy.enabled}; topics: {len(cfg.autonomy.topics)}", markup=False)
    console.print(
        f"{len(state.seen_hashes)} documents; {len(examples)} examples "
        f"({state.trained_examples} trained on); {len(state.cycles)} cycles.",
        markup=False,
    )
    promoted = store.promoted()
    console.print(f"Promoted: {promoted or 'nothing yet'}", markup=False)


# ---------------------------------------------------------------------------
# ghuumi distill ...
# ---------------------------------------------------------------------------

distill_app = typer.Typer(
    help="Build training data from a teacher model's graded answers (knowledge distillation).",
    no_args_is_help=True,
)
app.add_typer(distill_app, name="distill")

DISTILL_OUT_HELP = "New folder for train.jsonl, val.jsonl and manifest.json."
VAL_FRACTION_HELP = "Share of questions held out for validation loss."
SPLIT_SEED_HELP = "Picks the held-out questions; keep it equal across datasets you compare."
ARITHMETIC_HELP = 'Drop answers with a wrong step such as "3 x 4 = 13".'
EVAL_SET_HELP = "A benchmark the student will be scored on (repeat for several); its questions never become training data."
DECONTAMINATE_HELP = "Accept only training-split sources (e.g. gsm8k_train) and drop near-copies of evaluation questions. Turn off only for smoke tests."
FORCE_HELP = "Replace a dataset already in --out."


@distill_app.command("build")
def distill_build(
    runs: list[str] = typer.Argument(..., help="Teacher runs from `ghuumi bench run` (a run folder or one benchmark's folder)."),
    out: str = typer.Option(..., "--out", "-o", help=DISTILL_OUT_HELP),
    max_tokens: int = typer.Option(1024, "--max-tokens", min=1, help="Drop answers longer than this many tokens; keep it below the training max_seq_length."),
    per_question: int = typer.Option(4, "--per-question", min=1, help="Distinct answers kept per question."),
    val_fraction: float = typer.Option(0.05, "--val-fraction", min=0.0, max=0.5, help=VAL_FRACTION_HELP),
    seed: int = typer.Option(42, "--seed", help=SPLIT_SEED_HELP),
    check_arithmetic: bool = typer.Option(True, "--check-arithmetic/--no-check-arithmetic", help=ARITHMETIC_HELP),
    eval_set: list[str] = typer.Option(["gsm8k"], "--eval-set", help=EVAL_SET_HELP),
    decontaminate: bool = typer.Option(True, "--decontaminate/--no-decontaminate", help=DECONTAMINATE_HELP),
    allow_thinking: bool = typer.Option(False, "--allow-thinking", help="Accept thinking runs; the student sees the answers, not the reasoning."),
    force: bool = typer.Option(False, "--force", help=FORCE_HELP),
) -> None:
    """Teacher answers -> SFT data, keeping only correct, complete, clean answers."""
    from ghuumi.train.distill import DistillSettings, build_from_runs, render

    settings = DistillSettings(
        max_tokens=max_tokens,
        per_question=per_question,
        val_fraction=val_fraction,
        seed=seed,
        check_arithmetic=check_arithmetic,
        eval_sets=eval_set,
        decontaminate=decontaminate,
        allow_thinking=allow_thinking,
    )
    render(console, build_from_runs(runs, out, settings, force=force), Path(out))


@distill_app.command("gold")
def distill_gold(
    out: str = typer.Option(..., "--out", "-o", help=DISTILL_OUT_HELP),
    match: str = typer.Option(None, "--match", help="A teacher dataset folder: keep only its questions, each on the same side of the split (then --val-fraction and --seed are unused)."),
    val_fraction: float = typer.Option(0.05, "--val-fraction", min=0.0, max=0.5, help=VAL_FRACTION_HELP),
    seed: int = typer.Option(42, "--seed", help=SPLIT_SEED_HELP),
    check_arithmetic: bool = typer.Option(True, "--check-arithmetic/--no-check-arithmetic", help=ARITHMETIC_HELP),
    eval_set: list[str] = typer.Option(["gsm8k"], "--eval-set", help=EVAL_SET_HELP),
    decontaminate: bool = typer.Option(True, "--decontaminate/--no-decontaminate", help=DECONTAMINATE_HELP),
    force: bool = typer.Option(False, "--force", help=FORCE_HELP),
) -> None:
    """The control arm: GSM8K's human-written solutions, in the teacher's format."""
    from ghuumi.train.distill import DistillSettings, build_gold, render

    settings = DistillSettings(
        val_fraction=val_fraction,
        seed=seed,
        check_arithmetic=check_arithmetic,
        eval_sets=eval_set,
        decontaminate=decontaminate,
    )
    render(console, build_gold(out, settings, match=match, force=force), Path(out))


def main() -> None:
    """Console-script entry point with uniform error handling."""
    from ghuumi.core.logging import ensure_utf8_streams

    ensure_utf8_streams()
    try:
        app()
    except GhuumiError as exc:
        # Messages carry literal brackets, such as pip extras (".[gguf]") and
        # pydantic details ("[type=missing]"); rich would read them as markup.
        console.print(f"[red]error:[/] {escape(exc.message)}")
        if exc.hint:
            console.print(f"[yellow]hint:[/] {escape(exc.hint)}")
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        console.print("\n[dim]interrupted[/]")
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
