# `data\samples\project_lessons_eval.jsonl`

> A two-case held-out smoke suite for checking whether a saved project lesson
> changes useful behavior without causing an unrelated regression.

**Read this when:** you need a repeatable before/after check for terminal
project lessons, or you are changing `ChatAgent.reference_context`.

The file uses the `ghuumi eval` `Case` format:

| Case | What it checks |
|---|---|
| `project-convention` | The platform-neutral prompt's answer is graded for a Windows PowerShell 5.1-compatible command using `Get-ChildItem -Recurse -File`, descending `Length` sort and the first ten results, without GNU `find` or `du`. |
| `unrelated-control` | The answer still computes 17 x 23; this is independent of the saved convention. |

Use one project and one model configuration for both runs. The
`--no-project-lessons` run is the control; the second differs only because the
saved lesson is added to `ChatAgent.complete(reference_context=...)`.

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

The `project-convention` question does not name a shell. The fresh project's
saved lesson is the only model-facing input that supplies the Windows
PowerShell 5.1 convention; the required and forbidden strings are grader-only.

`ghuumi eval` forces temperature 0 and applies the same system prompt, case
token caps and backend settings. Read the per-case `output`, `passed`,
`missing` and `forbidden_hits` fields in each JSON result. Do not treat the
echo backend as a behavioral evaluation: it cannot follow the lesson.

The substring checks are a fast guard, not a semantic grader. Inspect the
actual command as well; a model can mention the required fragments in an
invalid pipeline. For a statistically defensible model comparison, replace
these checks with a custom grader and hold out a larger, independently authored
case set.
