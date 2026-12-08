# `tests/`

> The offline regression suite. 1528 tests, no GPU, no downloads, under a minute.

**Read this when:** you have changed something and want to know whether you broke it, or you are adding a feature and need to know where its test belongs.

---

## What it does

Exercises every layer that does not require a model: config resolution, the registry, core types, the backend contract, agent policies, the tool loop and its project folder, the HTTP API including SSE streaming, the training data pipeline and distillation data, and academic source discovery and review.

## Why it exists — and why it has no GPU tests

Most bugs are not in the model. They are in configuration precedence, prompt assembly, context trimming, JSON schemas, and stream framing. **All of those are testable as pure functions in milliseconds.**

If the suite required a GPU and 15 GB of weights, it would take minutes to run and nobody would run it. Instead the `echo` backend stands in for the model, and a stub tokenizer stands in for a real one, so the suite runs on any machine, in CI, on every save. Speed is what makes a test suite get used.

The parts that genuinely need a GPU are covered by `scripts\verify.ps1 -Full`, which is a separate, slower, manual check.

## Running it

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q          # everything
.\.venv\Scripts\python.exe -m pytest tests -v          # per-test names
.\.venv\Scripts\python.exe -m pytest tests\test_agent.py -v
.\.venv\Scripts\python.exe -m pytest tests -k memory   # by name substring
.\.venv\Scripts\python.exe -m pytest tests -x --lf     # stop at first failure, rerun last failures
```

`pyproject.toml` sets `testpaths = ["tests"]` and `asyncio_mode = "auto"`, so `async def` tests need no decorator.

A few MultiPL-E tests compile and run real programs. Python, JavaScript and TypeScript run whenever they are installed. The 12 for C#, Java, C++, Go and Rust take seconds each, so they are skipped unless you ask for them, and a language whose toolchain is missing is skipped either way:

```powershell
$env:GHUUMI_TEST_TOOLCHAINS = '1'; .\.venv\Scripts\python.exe -m pytest tests\test_bench_multipl_e.py -q
```

## What each file protects

| File | Protects against |
|---|---|
| `conftest.py` | — shared fixtures (see below) |
| `test_config.py` | Config precedence silently changing; profiles failing to parse; typos being ignored; env var coercion breaking; **a bare `-c` name reading a file in the current folder** instead of the profile in `configs/` |
| `test_registry.py` | Plugin resolution breaking; aliases leaking into user-facing lists; duplicate registration passing silently |
| `test_types.py` | The wire vocabulary changing shape; `merged()` mutating shared state; division-by-zero in throughput maths |
| `test_backends.py` | `generate()` drifting from `stream()`; **stop sequences split across chunk boundaries being missed**; echo ignoring `max_tokens` or misreporting `length`; a batched greedy reply differing from the one the model gives alone, a batch spanning more than the context window, or a batch too big for the GPU failing instead of retrying in halves; a request or load slipping past `aclose()`; a server's `tool_calls` finish reason being reported as `stop` |
| `test_agent.py` | Prompt assembly losing the system message or dropping client system messages; memory policies overflowing the budget or dropping the system prompt; project lessons leaking across workspaces, reaching the system prompt, being truncated, losing persistence/removal, being overwritten by a concurrent add/forget or silently surviving a failed save |
| `test_tools.py` | A hung tool stalling the agent; a failing or unknown tool raising instead of returning `ERROR: ...` text; **a change being made without a yes**, a request-local approver mutating the shared belt, or cancellation releasing the shared action lock before cleanup |
| `test_tool_loop.py` | The tool loop running a declined call, or one from a reply that was cut off, failed or was cancelled, going past `agent.max_tool_iterations` or 16 calls in one reply, or losing earlier rounds' results; arguments that `json.loads` cannot handle (a huge number, deep nesting) ending the chat; **a chat control token in a result reaching the model unescaped**, or the read→edit loop failing on a file that holds such tokens; trimming dropping the request, or a round whose results alone outgrow the budget; tools leaking into the system prompt instead of the request; a backend that cannot call tools ignoring them; openai_compat reassembling streamed calls wrongly, or turning an `error` or `cancelled` finish into `tool_calls`; `ghuumi chat --workspace` changing anything without `y`, or `/yolo` changing a fresh session or bypassing tools after it is switched off; terminal `/learn`, `/lessons` and `/forget` losing text or persistence, running without a workspace or changing approval; keys typed ahead answering its prompt, its prompt or streamed text letting control characters or line breaks steer the terminal, or a hangup or `kill` skipping the cleanups; the server offering a tool that changes anything |
| `test_mcp_apps.py` | **An MCP tool call running without a yes**, `force_approval` being ignored for Playwright, a threaded cancelled call releasing the action lock early, a partially built agent leaking MCP connections, or a failed server taking chat down; scaffold and developer-mode regressions |
| `test_workspace.py` | **A path leaving the project folder**: `..`, absolute, other-drive and UNC paths, symlinks, junctions (also one swapped in after the diff was shown), alternate data streams, device names, trailing dots and spaces; a file changed, created or deleted after its diff was shown being overwritten; an edit rewriting the line endings of lines it left alone; an edit copied with escaped control tokens missing the real ones, or text found as sent being read another way; listings and reads ignoring their limits |
| `test_commands.py` | **A regular command reaching a shell**; shell opt-in or pre-approval execution; malformed summaries; `cmd.exe` losing quotes around project paths; line-break prompt injection; secrets; swapped folders/programs; timeout/cancel cleanup; output and PATH confinement |
| `test_untrusted.py` | **A chat control token in a file or in a program's output reaching the model as a real token**: a template family's markers left unescaped, escaping that changes other text or changes again when repeated, restoring that does not give back what was escaped, or the module importing Ghuumi and creating an import cycle |
| `test_knowledge.py` | Coding guidance missing from the CLI, API or UI path, or duplicated; learned references losing their whitespace, overwriting a file or running code; invalid packs failing without the reason, or only after the model has loaded; references overflowing the context, being cut anywhere but at an exact prefix, or all being read whatever the budget; chat control tokens in a reference reaching the prompt unescaped, even where the budget cuts one |
| `test_doc_chunks.py` | A documentation format losing its sections, code or link text, or keeping navigation and markup; code fences being split mid-line or closed early; indented code losing its markup; a `<!--` in a code span hiding the rest of the page; broken HTML losing the text before the break; **a crafted or deeply nested file taking quadratic or exponential time**, which would stall `ghuumi learn` |
| `test_doc_index.py` | Indexing following a link out of the folder, even one swapped in after the folder was listed, overwriting a file, leaving a partial index or stopping at one bad page; oversized folders being read instead of refused, or a huge one being listed whole first; the same text under another heading being dropped as a duplicate; searches changing the index or ranking differently from run to run; question text acting as search syntax, or pasted code in any fence crowding out the question; **a crafted index running queries of its own, re-ranking passages or hanging startup**; excerpts overflowing their budget or the prompt's, even when shortened, losing their citation or keeping only it, being closed by a document, switching chat roles through control tokens, or reaching anything but the latest question; a tool round sent without the question's excerpts, or with passages found from a tool result; a missing index failing only after the model has loaded |
| `test_server.py` | API/SSE compatibility; empty or non-ASCII key handling; trusted-origin/DNS-rebinding bypasses; replay/client isolation; `/yolo` auto-approval requiring an existing tool-enabled, trusted browser stream; expiry/disconnect/cancellation; MCP initialization blocking the event loop or leaking partial connections; stale UI state contracts |
| `test_integrations.py` | Safe nested workspace discovery/selection, read-only Git/GitHub context, repository and branch revalidation before approved writes, neutralized file/GitHub references, offline completions, same-tab code-apply approval, and the integration UI contract |
| `test_cli.py` | Flag handling, `--workspace`/`--mcp-file`/`--shell` differing between chat/serve/app, one-shot chat, `config` and the `bench` commands breaking; evaluation including project lessons when it should not, or changing any other input for the before/after flag; every command runs in-process on the echo backend |
| `test_education.py` | The Education page's numbers drifting from the bench runner's: its Wilson interval differing from `stats.py`'s; an unfinished run not showing live from `items.jsonl`, counting answers outside its sample or a torn last line; an older run hiding a newer one of the same setup; a run with references looking like one without; a missing folder or unreadable run breaking the page; `/v1/education`, `/education` or the sidebar link disappearing |
| `test_curriculum.py` | A shipped phase file naming an unknown benchmark, a topic tree the catalogue refuses, or an id unlike its file name; **a repeated phase paying again**: searching what it already searched (unless the topic has no sources) or re-asking answered questions instead of resuming its fixed run folder; a failed search losing the searches done before it |
| `test_desktop.py` | **The desktop app leaving the model running after its window closes**, waiting on Edge's handoff process, stopping a server it did not start, losing workspace/MCP/shell options from installed shortcuts, gaming settings switching wrongly, or malformed icons/PowerShell quoting |
| `test_overnight.py` | **`scripts\overnight.ps1` closing a program it didn't list**, such as a game started by a launcher it closes; closing a helper of a program it must leave alone (VS Code's graphics process while the script runs in VS Code's terminal); a close request reaching a program that was given the process id of a listed one that exited. Windows only; nothing is closed |
| `test_llamacpp_server.py` | llama-server model resolution, command line, request payload and failure handling regressing; no process is started and nothing is downloaded |
| `test_bench_codeexec.py` | A model-written program passing without printing the marker after its last test, outliving its time limit, leaving processes or its temporary folder behind, starting more than 512 processes, or seeing environment variables it wasn't given; the Windows memory cap or the worker limit not holding; a program started though its Windows job object couldn't be made or joined; a memory cap other than the default left out of a run's fingerprint, or the default put in it; a missing compiler being scored instead of reported; a toolchain or Docker found in the current folder or a relative `PATH` entry; the Docker path losing `--network none`, its read-only root or a limit, or taking a Docker Desktop that its Resource Saver paused for one without the image (Docker itself is faked) |
| `test_bench_codeparse.py` | Braces in strings or comments read as code, or an answer cut in the wrong place (a JavaScript or Go statement at a line break, the `{}` of Go's `interface{}`, an `import { … } from` list, a call, lookup or array type after a JavaScript or TypeScript `}`), which turns a right answer into a compile error; a JavaScript or TypeScript function body that names a local variable after its function taken for the whole function, which leaves the function out; a long, repetitive reply (`@@@@…`, `/[/[…`, deep `${` holes) taking quadratic time or a `RecursionError` |
| `test_bench_extract.py` | Answer extraction misreading a reply, which silently corrupts every benchmark score; a long reply of backquotes, fences or blank lines taking quadratic time |
| `test_bench_graders.py` | Question sampling or a grader deciding right vs wrong incorrectly, including a shipped golden format row accepting a reply its prompt rules out; SuperGPQA's slices picking the wrong questions or areas (STEM repeating a CS question), or its prompt losing an option |
| `test_bench_ifeval.py` | IFEval's instruction checks, strict/loose readings or its four metrics drifting |
| `test_bench_multipl_e.py` | The wrong code block taken from a chat answer; a whole answer or a bare function body not becoming one program whose hidden tests run last, in any of the eight languages (stray imports, a second `main`, the model's own tests, a C++ `NDEBUG`, a JavaScript or TypeScript declaration cut at its `}`, a Go answer's own name for a package the tests import too); the languages asking different problems; a toolchain that fails its canary being used; the grader self-check excusing a difference from MultiPL-E it doesn't document (C++'s 32-bit `long` only natively on Windows), or grading on other tests than MultiPL-E did; a long, repetitive reply taking more than moments to grade in any language; C#'s fix of its List and Dictionary tests (nuprl/MultiPL-E#71) failing a right answer, touching any other test, or changing other problems than the 43 it expects |
| `test_bench_runner.py` | The files a run leaves behind, exact resume, refusing to mix settings or documentation indexes (another compiler version counts), surviving bad requests and graders, recording a program Ghuumi can't contain as an error rather than a wrong answer, a language without its toolchain skipped and listed instead of scored, and the paired comparison of two runs |
| `test_bench_stats.py` | Wilson intervals, McNemar's test, the paired bootstrap or Holm's correction drifting from hand-checked values |
| `test_train_data.py` | **Loss masking regressing** — the highest-consequence silent bug in the project; collator padding labels with a real token id; corpus packing changing the `tokens.bin` format, holding the whole corpus in RAM, or leaving a partial file behind |
| `test_train_runner.py` | Training preflight missing a data file the task will read (LoRA `train_file` and `eval_file`; pretraining `text_file` or its `train_file` fallback), or accepting a directory as one, so a bad path fails at minute 0 instead of after the tokenizer and model load |
| `test_distill.py` | **Test questions leaking into training data**, including ones that open like other questions or are copied into several training prompts; wrong, cut-off or wrongly-stepped answers being kept; the two arms covering different questions or splits; the manifest's counts not adding up; the report's training advice failing when nothing was held out; the three distillation recipes differing in more than the factor each tests, or the pilot changing the batch size it may only split differently |
| `test_finetune_lora.py` | A recipe setting silently dropped on its way to transformers, as `warmup_ratio` was once (transformers 5.2 removed it, so runs trained without warmup); `peak_gpu_memory_gb` misreporting |
| `test_autonomy.py` | Generated training examples whose quote is not in the source passage; a source without an allowed open licence, behind a gate or on another host being pulled; examples rebuilt twice or split inside a document; training running below the threshold or on a non-transformers backend; **an adapter that regresses against the base model being promoted** |
| `test_academic.py` | A source's identity changing with URL case or fragment, or credential and custom-port URLs being accepted; topic trees taking cycles or misplaced levels; rediscovery overwriting reviews; text collected or exported without reviewed human provenance, rights and topic coverage; scores fabricated for unknown sources or containers, credited across topics, or inflated by length or duplicate corroboration; **a fetch reaching a private address, re-resolving DNS after the check, or following an HTTPS redirect over plain HTTP**; gates, robots or AI disclosures being bypassed; the API working without `academic.enabled` or auth |
| `test_academic_reliability.py` | A claim inheriting its source's proof; containers, pending reviews or confirmed flaws counting as corroboration; claim findings escaping their topic or audit trail; **a retraction or correction leaving trusted text or claim support in place**; pending notices hidden by pagination; monitor exception details reaching batch, persisted, or scheduler-status API responses; a schema upgrade losing sources or reviews |
| `test_academic_gui_api.py` | The dashboard's overview, library and detail endpoints miscounting (a multi-tagged source counted twice), putting text or evidence in summaries, filtering, sorting or paging wrongly, or skipping auth; access notes bypassing review history; **a network outage relabelling a source's access** instead of failing with 503; malformed Crossref records aborting discovery; ES modules served without a JavaScript content type |
| `test_academic_robots.py` | robots.txt read first-match instead of RFC 9309's longest match (blocking pages a publisher allows), `*`/`$` patterns or percent-encoding ignored, the wrong user-agent group applied, or crawl delays shortened; **a crafted robots.txt rule taking more than linear time**; Cloudflare or AWS WAF challenges failing as errors or treated as outages instead of recorded as `inaccessible` |
| `test_academic_site.py` | **A site crawl fetching before review**, leaving the reviewed folder, origin or scheme, following query strings, binary links or `javascript:`; `noindex`, redirects out of scope or duplicate pages being saved; **a `--focus` crawl spending its page limit on unrelated pages**, or a near-duplicate long page being saved; the page limit ignored or an existing folder written into; an outage leaving no partial manifest; URL paths becoming `..`, device names or overlong file names; the folder not being learnable by `ghuumi learn` |
| `test_academic_assist.py` | Review ranking not putting the query match first, hiding why, guessing unknown citations or years, or listing reviewed sources by default; query suggestions repeating the topic's own name or preferring words common everywhere; the link scorer not preferring focus words or not demoting changelogs and search pages; SimHash missing a lightly edited copy or merging different text |
| `test_academic_open_access.py` | A license or free copy being treated as an approval; **a free copy carrying the work's DOI and being merged into it**, or a re-check overwriting a reviewed copy or the status of a copy that is also a work; one arXiv preprint catalogued three times; a publisher's own copy catalogued as a second source; **the OpenAlex key, Unpaywall email, or provider exception details reaching stored/API-visible data**; Unpaywall called without your address; malformed writes; a batch outage not stopping safely; `Retry-After` being mishandled |

## Fixtures

| Fixture | Gives you |
|---|---|
| `echo_config` | A `GhuumiConfig` on the `echo` backend with zero stream delay |
| `loaded_echo_backend` | An already-loaded `EchoBackend`, closed on teardown |
| `chat_agent` | A `ChatAgent` wired to the echo backend |
| `test_client` | A FastAPI `TestClient` with lifespan run, so the backend is loaded |
| `scratch_dir` | A temp directory under `tests/.scratch`, emptied before and after |

## The two tests that matter most

**Split stop sequences** (`test_backends.py`). A stop sequence can straddle two streamed chunks — `"</"` then `"s>"`. Naive per-chunk matching misses it, and the model's output leaks past where it should have stopped. This bug is invisible in short generations and appears intermittently in long ones, which makes it miserable to find in production.

**Loss masking** (`test_train_data.py`). If `labels` are not `-100` on non-assistant tokens, the model spends its gradient budget learning to predict questions. Training still converges, the loss curve looks perfect, and the resulting model is worse than the one you started with. There is no runtime symptom — only a test can catch it.

## Adding a test

Put it in the file matching the layer you changed. Name it after the behaviour asserted, not the function called:

```python
# good — states what must remain true
def test_sliding_window_keeps_system_message(): ...

# bad — restates the implementation
def test_apply(): ...
```

For anything touching a model, use the echo backend or a stub. If you find yourself wanting to download weights in a test, that test belongs in `scripts\verify.ps1` instead.

## Failure modes

| Symptom | Likely cause | Fix |
|---|---|---|
| `ModuleNotFoundError: ghuumi` | Package not installed, or wrong interpreter | `pip install -e ".[dev]"`; use `.\.venv\Scripts\python.exe` |
| Async tests fail with `async def functions are not natively supported` | pytest-asyncio missing (pytest 8.4+ fails such tests instead of skipping them) | `pip install -e ".[dev]"` |
| Config tests fail only on your machine | A `GHUUMI_*` env var is set and leaking in | Unset it, or pass `use_env=False` |
| Server tests hang | Lifespan not run | Use `TestClient` as a context manager |
| `test_train_data` fails after a transformers upgrade | `apply_chat_template` return type changed again | Check `_template_ids()` in `train/data.py` |

## Related files

- `scripts/verify.ps1` — the layered self-check that runs this suite as stage 3
- `configs/test.yaml` — the echo profile these tests mirror
- `src/ghuumi/backends/echo.py` — the stand-in model
- `pyproject.toml` — pytest configuration and the `dev` extra
