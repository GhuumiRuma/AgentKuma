# `src\ghuumi\agent\lessons.py`

> Explicit, project-scoped reference memory for terminal chat. It persists only
> text a user enters with `/learn`; it does not train or rewrite the model.

**Read this when:** you change `/learn`, `/lessons` or `/forget`, debug why a
project convention was absent, or need to pass local reference data into a
model prompt.

---

## What it does

`LessonStore` owns the persistence boundary. The active terminal client creates
one only when `agent.workspace.root` is configured, then gives that store to
`SlashSession` for local commands. `ChatAgent` never opens, reads or writes the
store.

Each terminal chat therefore follows this flow:

```text
configured workspace root
  -> LessonStore.list()
  -> bounded, escaped reference block
  -> ChatAgent.prepare(reference_context=...)
  -> latest user message
```

The lesson block is not a system message. The model sees it beside the current
question, labeled as untrusted reference data. Chat control tokens are escaped.
Changing a lesson does not enable a tool, alter the workspace, change the
command allowlist or bypass approval.

No conversation text is saved automatically. A correction becomes durable only
when the user submits it after `/learn`.

## Terminal workflow

Start terminal chat with an explicit project folder:

```powershell
ghuumi chat -c coder -w C:\projects\my-app
you > /learn This project uses Windows PowerShell 5.1; give compatible commands.
Saved project lesson 7e0b7ef1a8c2. It will be used in later chats for this project.
you > /lessons
Project lessons
  7e0b7ef1a8c2  This project uses Windows PowerShell 5.1; give compatible commands.
you > /exit
```

In a new chat for the same workspace, the lesson is available immediately for
an unrelated question such as “How do I list the ten largest files?” To remove
it:

```text
you > /forget 7e0b7ef1a8c2
Forgot project lesson 7e0b7ef1a8c2.
```

The three lesson commands are terminal-only. They are intentionally omitted
from `/v1/info` and the browser command list; adding a web implementation would
need its own workspace-selection and persistence policy.

## Scope and on-disk identity

The configured workspace, not the process current directory, selects the
store. If chat starts without `--workspace` and the profile has no
`agent.workspace.root`, the commands explain how to select one. They never fall
back to a global lesson set.

Files live outside the checkout:

```text
~\.local\share\ghuumi\lessons\<sha256-of-canonical-workspace>.json
```

The canonical, resolved workspace path is normalized with `os.path.normcase`
before hashing. The JSON also records that identity and refuses to load if the
identity does not match its filename. A different workspace gets a different
file and cannot see the first project's lessons.

The store schema is:

```json
{
  "version": 1,
  "workspace": "C:\\projects\\my-app",
  "lessons": [
    {
      "id": "7e0b7ef1a8c2",
      "text": "This project uses Windows PowerShell 5.1.",
      "created_at": "2026-12-07T19:30:00Z"
    }
  ]
}
```

The 12-character hexadecimal id is generated once and persists. `/forget`
matches it case-insensitively. Writes use a same-directory temporary file,
flush it, `fsync` it and replace the previous JSON atomically. A failed replace
cleans up the temporary file and leaves the previous store intact.

Before either `/learn` or `/forget` reads the current state, it takes a
per-workspace OS file lock and holds it through validation and replacement.
The sibling `<digest>.lock` file remains in place so waiting processes cannot
lock a replaced file identity; the operating system releases the lock when the
file closes, including when a process exits unexpectedly.

## Limits and validation

| Bound | Value | Failure behavior |
|---|---:|---|
| One lesson | 2,000 characters | `/learn` is rejected; no truncation. |
| Rendered prompt references | 6,000 characters | The new lesson is rejected; use `/forget` first. |
| Stored JSON read | 32,768 bytes | The store is refused instead of read without a bound. |

The reference block is built as JSON rows containing only `id` and `text`, with
no conversation history or timestamps. Encoding the rows keeps a lesson's line
breaks and delimiters visibly inside one data value. The block is then passed
through `neutralize_control_tokens()`. `ChatAgent.prepare()` does the same
before placing it in the latest user message, so other callers get the
same control-token boundary.

Empty lessons, unknown ids, corrupt JSON, an unreadable directory and a failed
write are errors with an action in the message. They are not reported as
successful saves or removals. If the rendered block and recent messages no
longer fit the model's prompt budget, `ChatAgent` raises
`ContextLengthExceededError` rather than silently removing a saved lesson.

## Behavioral check

The plumbing tests prove that an exact lesson survives, is isolated, is
escaped, reaches a prepared user message and disappears after `/forget`.
They do not prove that a particular model changes its answer. Use the held-out
evaluation sample for that separate question:

```powershell
$project = New-Item -ItemType Directory -Force "$env:TEMP\ghuumi-lesson-eval-$([Guid]::NewGuid())"

ghuumi eval -c qwen36 -w $project `
  -s data\samples\project_lessons_eval.jsonl `
  --no-project-lessons -o runs\lesson-before.json

ghuumi chat -c qwen36 -w $project `
  -q '/learn This project uses Windows PowerShell 5.1. Give compatible commands, not Bash or GNU tools.'

ghuumi eval -c qwen36 -w $project `
  -s data\samples\project_lessons_eval.jsonl `
  --project-lessons -o runs\lesson-after.json
```

The two evaluations use the same model, profile, project, temperature and
held-out questions; the only input difference is whether the saved lesson is
included. The first case requires a concrete `Get-ChildItem`/`Sort-Object`/
`Select-Object` command. The second is unrelated arithmetic and checks for
regression. Inspect the `cases` and `n_passed` values rather than assuming the
reference improved behavior.

## Public API

| Name | What it is for |
|---|---|
| `MAX_LESSON_CHARS` | Per-lesson save limit. |
| `MAX_REFERENCE_CHARS` | Bound on the complete rendered prompt block. |
| `Lesson` | Frozen validated record with `id`, `text` and `created_at`. |
| `LessonStore(workspace, *, home=None)` | Resolve one project and bind its app-data file. |
| `store.add(text) -> Lesson` | Validate and atomically persist one explicit lesson. |
| `store.list() -> list[Lesson]` | Reload the latest validated records. |
| `store.forget(id) -> Lesson` | Remove one id atomically, raising if unknown. |
| `store.reference_context() -> str` | Return the escaped, bounded block, or `""` when empty. |

## Related files

- `src\ghuumi\agent\slash.py`: parses and applies terminal lesson commands.
- `src\ghuumi\cli.py`: owns the store and adds it to each terminal turn.
- `src\ghuumi\agent\chat.py`: places caller-provided references in a user turn.
- `src\ghuumi\eval\harness.py`: optional project-lesson A/B evaluation path.
- `tests\test_agent.py`: prompt, persistence, isolation, validation and failed
  write coverage.
- `tests\test_tool_loop.py`: terminal command behavior across fresh processes.
