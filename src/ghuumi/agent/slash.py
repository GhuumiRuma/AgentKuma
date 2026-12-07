"""Copilot-style commands for interactive Ghuumi sessions.

Slash commands are handled by the client before a message reaches the model.
They control only the current chat session; none of them changes the persisted
configuration. In particular, ``/yolo`` replaces the approval prompt with an
explicit auto-approval policy for already-enabled tools. It does not add tools,
broaden their paths or command allowlist, or survive a restart.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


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
    """A parsed command and its whitespace-separated arguments."""

    command: SlashCommand
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class SlashResult:
    """The client-side effect requested by one command."""

    action: Literal["help", "reset", "yolo", "exit"]
    message: str
    auto_approve: bool


@dataclass
class SlashSession:
    """Mutable policy state owned by one interactive chat session."""

    auto_approve: bool = False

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
    pieces = stripped.split()
    name = pieces[0][1:].casefold()
    command = _BY_NAME.get(name)
    if command is None:
        shown = pieces[0] if pieces else "/"
        raise SlashCommandError(f"Unknown command {shown!r}. Use /help to list commands.")
    return SlashInvocation(command, tuple(pieces[1:]))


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
