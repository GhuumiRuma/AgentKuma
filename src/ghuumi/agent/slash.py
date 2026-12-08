"""Copilot-style commands for interactive Ghuumi sessions.

Slash commands are handled by the client before a message reaches the model.
They control client-owned session state. The exception is the terminal-only
project lesson command family, which persists only text the user explicitly
submits with ``/learn``. In particular, ``/yolo`` replaces the approval prompt
with an explicit auto-approval policy for already-enabled tools. It does not
add tools, broaden their paths or command allowlist, or survive a restart.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from ghuumi.agent.lessons import LessonStore


class SlashCommandError(ValueError):
    """A slash command was unknown or had invalid arguments."""


@dataclass(frozen=True)
class SlashCommand:
    """One command offered by an interactive client."""

    name: str
    usage: str
    description: str
    aliases: tuple[str, ...] = ()
    terminal_only: bool = False

    def spec(self) -> dict[str, str]:
        """A browser-safe description for ``/v1/info``."""
        return {
            "name": f"/{self.name}",
            "usage": self.usage,
            "description": self.description,
        }


SLASH_COMMANDS = (
    SlashCommand("help", "/help", "List available slash commands.", ("?",)),
    SlashCommand(
        "reset",
        "/reset",
        "Clear conversation history without changing the tool policy.",
        ("clear",),
    ),
    SlashCommand(
        "yolo",
        "/yolo [on|off|status]",
        "Toggle approval prompts for this chat session.",
    ),
    SlashCommand(
        "learn",
        "/learn <lesson>",
        "Save a project convention for later chats.",
        terminal_only=True,
    ),
    SlashCommand(
        "lessons",
        "/lessons",
        "List saved conventions for this project.",
        terminal_only=True,
    ),
    SlashCommand(
        "forget",
        "/forget <id>",
        "Remove one saved project convention.",
        terminal_only=True,
    ),
    SlashCommand(
        "exit",
        "/exit",
        "Leave terminal chat.",
        ("quit",),
        terminal_only=True,
    ),
)

_BY_NAME = {
    spelling: command
    for command in SLASH_COMMANDS
    for spelling in (command.name, *command.aliases)
}


@dataclass(frozen=True)
class SlashInvocation:
    """A parsed command, its whitespace-separated args and their original text."""

    command: SlashCommand
    arguments: tuple[str, ...]
    argument_text: str = ""


@dataclass(frozen=True)
class SlashResult:
    """The client-side effect requested by one command."""

    action: Literal["help", "reset", "yolo", "learn", "lessons", "forget", "exit"]
    message: str
    auto_approve: bool


@dataclass
class SlashSession:
    """Mutable policy state owned by one interactive chat session."""

    auto_approve: bool = False
    lesson_store: LessonStore | None = None

    def run(self, invocation: SlashInvocation) -> SlashResult:
        """Apply a parsed command and return the visible client action."""
        command = invocation.command.name
        arguments = invocation.arguments
        if command == "help":
            _no_arguments(command, arguments)
            return SlashResult("help", slash_help(), self.auto_approve)
        if command == "reset":
            _no_arguments(command, arguments)
            return SlashResult("reset", "Conversation history cleared.", self.auto_approve)
        if command == "exit":
            _no_arguments(command, arguments)
            return SlashResult("exit", "", self.auto_approve)
        if command == "yolo":
            return self._yolo(arguments)
        if command == "learn":
            return self._learn(invocation.argument_text)
        if command == "lessons":
            _no_arguments(command, arguments)
            return self._lessons()
        if command == "forget":
            if len(arguments) != 1:
                raise SlashCommandError("Usage: /forget <id>")
            return self._forget(arguments[0])
        raise SlashCommandError(f"Unsupported slash command '/{command}'.")

    def _yolo(self, arguments: tuple[str, ...]) -> SlashResult:
        if len(arguments) > 1:
            raise SlashCommandError("Usage: /yolo [on|off|status]")
        choice = arguments[0].lower() if arguments else "toggle"
        if choice == "on":
            self.auto_approve = True
        elif choice == "off":
            self.auto_approve = False
        elif choice == "toggle":
            self.auto_approve = not self.auto_approve
        elif choice != "status":
            raise SlashCommandError("Usage: /yolo [on|off|status]")

        if self.auto_approve:
            message = (
                "YOLO is on for this chat. Future changing tool calls will run "
                "without another prompt, using your permissions. It does not "
                "enable tools or broaden their allowlist. Use /yolo off to "
                "restore approval prompts."
            )
        else:
            message = (
                "YOLO is off for this chat. Tool calls return to the configured "
                "approval policy."
            )
        return SlashResult("yolo", message, self.auto_approve)

    def _learn(self, text: str) -> SlashResult:
        if not text:
            raise SlashCommandError("Usage: /learn <lesson>")
        store = self._lessons_store()
        from ghuumi.agent.lessons import LessonStoreError

        try:
            lesson = store.add(text)
        except LessonStoreError as exc:
            raise SlashCommandError(str(exc)) from exc
        return SlashResult(
            "learn",
            f"Saved project lesson {lesson.id}. It will be used in later chats for this project.",
            self.auto_approve,
        )

    def _lessons(self) -> SlashResult:
        store = self._lessons_store()
        from ghuumi.agent.lessons import LessonStoreError

        try:
            lessons = store.list()
        except LessonStoreError as exc:
            raise SlashCommandError(str(exc)) from exc
        if not lessons:
            message = "No project lessons saved. Use /learn <lesson> to add one."
        else:
            message = "Project lessons\n" + "\n".join(
                f"  {lesson.id}  {lesson.text}" for lesson in lessons
            )
        return SlashResult("lessons", message, self.auto_approve)

    def _forget(self, lesson_id: str) -> SlashResult:
        store = self._lessons_store()
        from ghuumi.agent.lessons import LessonStoreError

        try:
            store.forget(lesson_id)
        except LessonStoreError as exc:
            raise SlashCommandError(str(exc)) from exc
        return SlashResult(
            "forget",
            f"Forgot project lesson {lesson_id}.",
            self.auto_approve,
        )

    def _lessons_store(self) -> LessonStore:
        if self.lesson_store is None:
            raise SlashCommandError(
                "Project lessons need an explicitly configured project folder. "
                "Start chat with `ghuumi chat --workspace DIR`."
            )
        return self.lesson_store


def parse_slash_command(
    text: str, *, passthrough: tuple[str, ...] = ()
) -> SlashInvocation | None:
    """Parse a known slash command; return ``None`` for ordinary messages.

    ``passthrough`` names prefixes that belong to another protocol. For example,
    Ghuumi's offline echo backend uses ``/tool`` lines in prompts.
    """
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    folded = stripped.casefold()
    for prefix in passthrough:
        if folded == prefix.casefold() or folded.startswith(f"{prefix.casefold()} "):
            return None
    pieces = stripped.split(maxsplit=1)
    name = pieces[0][1:].casefold()
    command = _BY_NAME.get(name)
    if command is None:
        shown = pieces[0] if pieces else "/"
        raise SlashCommandError(f"Unknown command {shown!r}. Use /help to list commands.")
    argument_text = pieces[1] if len(pieces) == 2 else ""
    return SlashInvocation(command, tuple(argument_text.split()), argument_text)


def slash_help(*, terminal: bool = True) -> str:
    """Plain-text command list for the terminal or browser."""
    commands = (
        command
        for command in SLASH_COMMANDS
        if terminal or not command.terminal_only
    )
    return "Commands\n" + "\n".join(
        f"  {command.usage:<24} {command.description}" for command in commands
    )


def slash_command_specs(*, terminal: bool = False) -> list[dict[str, str]]:
    """Serializable command descriptions for interactive clients."""
    return [
        command.spec()
        for command in SLASH_COMMANDS
        if terminal or not command.terminal_only
    ]


def _no_arguments(command: str, arguments: tuple[str, ...]) -> None:
    if arguments:
        raise SlashCommandError(f"Usage: /{command}")
