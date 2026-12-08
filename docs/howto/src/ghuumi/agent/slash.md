# `src\ghuumi\agent\slash.py`

> A shared registry, parser and session policy for Copilot-style slash commands.

**Read this when:** you add an interactive command, change `/yolo`, or need to
understand why a slash command did not reach the model.

---

## What it does

Interactive clients handle slash commands locally before building a model
request. The shared Python module owns:

- the command registry (`SLASH_COMMANDS`);
- aliases (`/?`, `/clear`, `/quit`);
- parsing and argument errors;
- per-session `/yolo` state;
- terminal-only project lesson commands backed by a caller-owned `LessonStore`;
- browser command metadata returned by `GET /v1/info`.

The terminal reads these objects directly. The web client reads the metadata and
keeps the same command semantics in `ui\app.js`, because command effects such as
clearing browser history must happen in the client that owns that history.

| Command | Effect |
|---|---|
| `/help` (`/?`) | Show the available commands. |
| `/reset` (`/clear`) | Clear only the conversation history. |
| `/yolo` | Toggle approval prompts for the current session. |
| `/yolo on` | Enable auto-approval explicitly. |
| `/yolo off` | Restore the configured approval policy. |
| `/yolo status` | Report the current policy without changing it. |
| `/learn <lesson>` | Persist one explicitly supplied convention for this workspace. Terminal only. |
| `/lessons` | List ids and saved conventions for this workspace. Terminal only. |
| `/forget <id>` | Remove one saved convention. Terminal only. |
| `/exit` (`/quit`) | Leave terminal chat. It is omitted from the web command list. |

`/yolo` is off in every new `SlashSession` and every browser tab. It is never
written to config or `localStorage`.

Lesson commands need an explicitly configured workspace. Their persistence is
not session state: `/learn` writes local app data outside the checkout, and a
fresh terminal chat for the same configured folder reloads it. No command saves
surrounding conversation text. A lesson cannot change `auto_approve`.

## The permission boundary

YOLO changes only who answers an approval request. It does **not**:

- enable a tool or load a workspace;
- add a program to `agent.workspace.allowed_commands`;
- add an opt-in shell;
- weaken path checks, timeouts, output caps or MCP restrictions;
- move an action outside the configured project folder;
- turn a normal OpenAI-compatible request into a tool-enabled request.

The terminal still renders the exact prepared diff or command before it runs,
but no `y` prompt appears. The web client emits the same prepared action in an
assertive audit card and labels it **Action auto-approved by YOLO**.

An approved command remains a program with the user's operating-system
permissions. A shell or arbitrary Python/Node script can use the network or
access files outside the project folder. YOLO does not make that scope smaller;
it removes a human pause.

## Mental model

```text
input
  |
  +-- ordinary text ---------------------------> model
  |
  `-- known slash command -> SlashSession
                                +-> local UI/session effect
                                |       `-- auto_approve: True/False
                                |             `-- approval callback
                                `-> terminal lesson store
                                        `-- project reference on later turns
```

`parse_slash_command()` is case-insensitive for command names. It keeps both a
whitespace-separated argument tuple and `argument_text`, the original tail,
because `/learn` must preserve internal spacing and punctuation in the text the
user explicitly submitted. Unknown slash commands raise `SlashCommandError`
instead of becoming model text. This catches typos such as `/yloo`.

The `passthrough` argument reserves prefixes owned by another protocol. The
terminal passes `("/tool",)` so the echo backend's scripted tool lines still
reach the model. This is a test and diagnostic path, not a general slash command.

## Public API

| Name | Signature | What it's for |
|---|---|---|
| `SlashCommand` | `SlashCommand(name, usage, description, aliases=(), terminal_only=False)` | One registry entry. `spec()` returns browser-safe name/usage/description fields. |
| `SLASH_COMMANDS` | `tuple[SlashCommand, ...]` | The ordered command registry. |
| `SlashInvocation` | `SlashInvocation(command, arguments, argument_text="")` | Parsed command, whitespace-separated arguments and the original argument tail. |
| `SlashResult` | `SlashResult(action, message, auto_approve)` | A client-side effect and the resulting policy. |
| `SlashSession` | `SlashSession(auto_approve=False, lesson_store=None)` | Mutable command state for one interactive session plus optional project lesson persistence owned by its caller. `run()` validates and applies an invocation. |
| `parse_slash_command` | `parse_slash_command(text, *, passthrough=()) -> SlashInvocation \| None` | Parse a slash command, pass ordinary text through as `None`, and raise for unknown slash commands. |
| `slash_help` | `slash_help(*, terminal=True) -> str` | Plain-text list used by terminal `/help`; excludes terminal-only commands in the web. |
| `slash_command_specs` | `slash_command_specs(*, terminal=False) -> list[dict[str, str]]` | Safe metadata exposed at `/v1/info`. |

## How to extend it

1. Add one `SlashCommand` to `SLASH_COMMANDS`.
2. Add its argument validation and effect in `SlashSession.run()`.
3. For a browser-visible command, add the same client effect in `ui\app.js`.
   Terminal-only commands should leave the browser metadata omitted.
4. Add focused parser/session tests and an integration test if the command can
   change tool execution.

Keep command state client-local. Persistent data belongs in an explicit
caller-owned store; do not put it in `ChatAgent`. A command that expands
privileges should
require a visible warning and a request-scoped server field; do not mutate the
shared `AppState` or shared `ChatAgent`.

## Failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `/yolo` starts another model reply | The client has an older UI or a caller did not parse slash commands. | Upgrade/reload the client and use its slash handler. |
| YOLO remains on in a later tab | Not a supported state transition: each tab starts at `False`. | Inspect for external code calling the API with `auto_approve_tools`; reload to restore the UI default. |
| YOLO does nothing | Changing tools are disabled or no tool-enabled stream was requested. | Start with `--workspace`, enable **Allow tools for this chat**, and use a backend that supports tool calls. |
| A command is auto-approved outside the project folder | The action is a command process, not a path-only workspace write. | Review the exact script; run untrusted code in a VM/container and keep YOLO off. |
| `/learn` says a workspace is needed | No `agent.workspace.root` was configured for terminal chat. | Start with `ghuumi chat --workspace DIR`; there is no global lesson scope. |
| A lesson is not visible in another folder | Scope is the canonical configured workspace path. | Re-run `/learn` in that folder, or open the original workspace. |

## Related files

- `src\ghuumi\cli.py` — terminal command loop and auto-approval callback.
- `src\ghuumi\server\routes_chat.py` — request-scoped web auto-approver and
  `approval_auto_approved` SSE event.
- `src\ghuumi\server\schemas.py` — additive `auto_approve_tools` request field.
- `src\ghuumi\agent\lessons.py` — project-scoped storage and reference rendering.
- `ui\app.js` — browser command menu, local command execution and YOLO audit card.
- `tests\test_tool_loop.py` / `tests\test_server.py` — terminal and HTTP invariants.
