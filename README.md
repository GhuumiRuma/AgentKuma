<div align="center">

# ◈ Ghuumi

**A local-first LLM agent that scales with your hardware.**

Chat today on one GPU. Fine-tune tonight. Serve a cluster later — without rewriting anything.

</div>

---

## What this is

Ghuumi is a complete, running LLM system you own end to end:

- **Chat** — a web UI and an OpenAI-compatible API, streaming, running entirely on your machine. On a 24 GB GPU the default model is Qwen3.6-35B-A3B, with an optional **Think** mode for hard problems.
- **Train** — LoRA/QLoRA fine-tuning on a single consumer GPU, plus a from-scratch transformer trainer that scales to multi-GPU.
- **Measure** — public benchmarks (`ghuumi bench`) with confidence intervals and significance tests, plus a fast eval harness, so "is it better?" has a number attached.
- **Extend** — a plugin registry for backends, tools and benchmarks; new capabilities are additive, never surgical.
- **Integrate** — approval-gated Git and GitHub tooling through your existing `gh`
  login, safe multi-repository workspace selection, file/issue/PR references,
  inline code continuations, code-block apply reviews, and named browser-local chats.
- **Code and learn** — opt-in `coder` guidance for cross-platform development, Playwright,
  Windows CLI and APIs; `ghuumi learn` imports reviewed local references, or indexes whole
  documentation folders such as the Godot, Rust or React docs so that each answer draws on
  the relevant pages, for new languages and platforms without changing model weights.

Every source file has a companion how-to in [`docs/howto/`](docs/howto/) explaining what it does, why it exists, how to operate it, how to extend it, and how it fails.

## What it is not

It does not train a frontier model from scratch. That costs millions of GPU-hours and no desktop will do it. What it *does* give you is the same architecture, the same training mechanics, and the same serving patterns the frontier labs use — sized to the hardware you have, and built so every layer can be swapped for a bigger one as your compute grows. [`docs/SCALABILITY.md`](docs/SCALABILITY.md) is honest about exactly where each ceiling sits.

---

## Sixty-second start

```powershell
.\scripts\setup.ps1           # creates .venv, installs the package and its test tools
.\.venv\Scripts\Activate.ps1

ghuumi serve -c test          # no model, no download — proves the install works
```

Open **http://127.0.0.1:8080**. You should get a streaming reply immediately.

Now the real thing, on an NVIDIA GPU with 24 GB:

```powershell
.\scripts\get-llama-server.ps1    # llama.cpp's inference server, once; no PyTorch needed
ghuumi serve -c qwen36            # Qwen3.6-35B-A3B; downloads 17.7 GB on first run
```

For fine-tuning, or a smaller GPU, add PyTorch:

```powershell
.\scripts\setup.ps1 -Gpu -Quant   # PyTorch CUDA + training stack
ghuumi serve -c local-gpu         # downloads Qwen2.5-7B on first run (~15 GB)
```

Check everything works, layer by layer:

```powershell
.\scripts\verify.ps1          # fast: no GPU, no downloads
.\scripts\verify.ps1 -Full    # also exercises CUDA, LoRA, and eval
```

Full walkthrough with troubleshooting: [`docs/QUICKSTART.md`](docs/QUICKSTART.md).

---

## The commands

| Command | What it does |
|---|---|
| `ghuumi serve` | Web UI + OpenAI-compatible API; add `--workspace DIR` for approved project, Git and GitHub tools |
| `ghuumi app` | Ghuumi as a desktop app: the chat in its own window, with the same approval flow as the web UI and the model stopped when you close it. `ghuumi app -c qwen36 --install` adds **Ghuumi** and **Ghuumi (gaming)** icons ([how](docs/howto/src/ghuumi/desktop.md)) |
| `ghuumi chat` | Terminal REPL, no server in between. `--workspace DIR` lets it create and edit files and run builds and tests in that folder, with your yes for each change and command |
| `ghuumi info` | Versions, GPU, which optional components are installed |
| `ghuumi config` | Print the fully merged configuration — run this when something ignores your settings |
| `ghuumi train` | LoRA fine-tune or from-scratch pretrain |
| `ghuumi eval` | Latency, throughput, and quality regression checks |
| `ghuumi bench` | Public benchmarks with error bars; compares two runs with significance tests. The web UI's `/education` page shows the newest results per area |
| `ghuumi curriculum` | Study one area at a time: `run` collects open-access references for a phase's topics and measures it with its benchmarks; repeating it only does what is missing ([phase 1](docs/howto/configs/cs-foundations.yaml.md)) |
| `ghuumi autonomy` | Opt-in: pulls open-licence sources, trains a LoRA on verified examples and promotes it only if it beats the base model ([how](docs/AUTONOMY.md)) |
| `ghuumi distill` | Turns a large model's graded answers into training data for a small, fast one ([how](docs/TRAINING.md#part-3--distillation)) |
| `ghuumi learn` | Create a versioned local reference pack, or index a documentation folder, for a language or platform |
| `ghuumi academic` | Discover sources, find legal open-access copies and their licenses, review claim-level evidence and editorial updates, and collect permitted human-authored text; opt-in `/academic` review dashboard ([guide](docs/ACADEMIC.md)) |

---

## Pick a profile for your hardware

| Your machine | Profile | Command |
|---|---|---|
| 24 GB GPU (3090/4090) | `qwen36` (**recommended**) | `ghuumi serve -c qwen36` |
| 24 GB GPU, fine-tuning | `local-gpu` | `ghuumi serve -c local-gpu` |
| 8–12 GB GPU | `low-vram` | `ghuumi serve -c low-vram` |
| No GPU | `cpu-only` | `ghuumi serve -c cpu-only` |
| Many users / a real server | `vllm` | `ghuumi serve -c vllm` |
| Just testing the code | `test` | `ghuumi serve -c test` |

Every profile is a commented YAML file in [`configs/`](configs/). They are meant to be read.

### Coding assistant and on-demand learning

```powershell
ghuumi chat -c coder
ghuumi serve -c coder           # the same guidance in the API and web UI
```

The `coder` profile uses the default Qwen2.5-7B transformers backend. It needs the
PyTorch extra and appropriate hardware. With another hardware profile (for example
`qwen36`), enable the same guidance without replacing its backend:

```powershell
$env:GHUUMI_AGENT__EXPERTISE = '[coding, playwright, windows, apis]'
ghuumi serve -c qwen36
```

Guidance covers idiomatic code, testing, Playwright locators/fixtures/traces,
Windows shell/version differences, remoting, and secure HTTP/HTTPS/API integration.
It does **not** install browsers, grant shell or remote access, or make a model an
expert in every technology.

To let the agent write the code and run it, give it a project folder in the terminal
chat. It needs a backend that calls tools, such as `qwen36`; the transformers
profiles, `coder` included, cannot:

```powershell
ghuumi chat -c qwen36 --workspace C:\projects\my-app
```

It can then list, read, create and edit files in that folder, and run `python`,
`node`, `npm`, `npx` and `dotnet` there, never a shell. It shows you each change as a
diff and each command line first, and does it only if you answer `y`. Paths outside
the folder are refused, but approved commands run with your permissions, so read them.
The server and desktop reuse a request-scoped approval flow: each side-effecting
call is paused in the stream until the same browser tab approves the exact prepared
action. Ordinary OpenAI-compatible requests stay tool-free unless they explicitly
opt in to the streamed approval protocol.

The same workspace enables bounded `git status`, `git diff` and history tools plus
GitHub repository, issue and pull-request tools backed by your already-authenticated
`gh` CLI. Ghuumi never stores a GitHub token. The web UI can switch only among Git
repositories discovered under that configured root, attach files/issues/PRs as
untrusted context, request inline continuations, apply generated code through the
same diff approval flow, and maintain named/exportable chats in browser storage.

Interactive chat also understands slash commands. `/help` lists them, `/reset`
clears history, and `/yolo` toggles per-session auto-approval. YOLO is off on
every fresh terminal session or browser tab: it does not enable tools, expand the
workspace or command allowlist, or persist in config. Use `/yolo off` to restore
the normal approval flow. Actions and commands still run with your permissions,
so treat YOLO as a convenience for trusted, reviewed work rather than a sandbox.

Terminal chat can also remember an explicit project convention. Start with
`--workspace` or configure `agent.workspace.root`, then teach it:

```text
you > /learn This project uses Windows PowerShell 5.1; give compatible commands.
Saved project lesson 7e0b7ef1a8c2. It will be used in later chats for this project.
you > /lessons
you > /forget 7e0b7ef1a8c2
```

`/learn` saves only the text after the command, outside the checkout in Ghuumi's
local app data. A fresh chat for the same project receives it as bounded,
untrusted reference text; another workspace does not. This is not fine-tuning,
does not scan conversation history, and never changes tool permissions or
approval. Each lesson is limited to 2,000 characters. See the
[lesson store guide](docs/howto/src/ghuumi/agent/lessons.md) for limits and a
repeatable before/after evaluation.

### Shell commands and Playwright

`run_command` remains an argv-only runner: it does not send commands through a
shell. To opt in to PowerShell, PowerShell 7, or Command Prompt, name the shell
explicitly:

```powershell
ghuumi chat  -c qwen36 -w C:\projects\my-app --shell powershell
ghuumi serve -c qwen36 -w C:\projects\my-app --shell pwsh
ghuumi app   -c qwen36 -w C:\projects\my-app --shell cmd
```

Every shell receives the same timeout, reduced environment, process-tree cleanup
and pre-execution check as other commands. Approval shows the exact script,
interpreter and folder. The script runs with **your user permissions**; workspace
path confinement is not a shell sandbox.

Tool actions accept only a trusted browser origin. The local defaults allow the
exact loopback UI origins. A server bound to a named non-loopback host needs a
non-empty `server.api_key` and an explicit `server.tool_origins` list.

Interactive browser tools come from Microsoft's Playwright MCP server; Ghuumi
does not confuse the `playwright` prompt guidance with executable browser tools.
Save this as `playwright-mcp.json`:

```json
{
  "mcpServers": {
    "playwright": {
      "command": "npx",
      "args": ["-y", "@playwright/mcp@latest"],
      "forceApproval": true
    }
  }
}
```

Then start the desired interface with the same project folder:

```powershell
ghuumi serve -c qwen36 -w C:\projects\my-app --mcp-file .\playwright-mcp.json
```

Install Node/npm and the Playwright browser prerequisites yourself first. Ghuumi
does not silently install packages or browsers. With `forceApproval` enabled,
every MCP browser call asks first, including calls listed in another config as
`autoApprove`; the web/desktop path also forces approval for all MCP calls.

**Build any kind of app.** With a project folder the agent also has `scaffold_app`
(static web, Python CLI or API, Node CLI or web, or a blank start for anything else),
then builds features with the file tools and checks them with the tests
([details](docs/howto/src/ghuumi/agent/apps.md)).

**Connect MCP servers.** `ghuumi chat --mcp-file mcp.json` reads the usual
`{"mcpServers": {...}}` file (stdio commands or HTTP urls; or set `agent.mcp_servers`).
Each server's tools join the agent's, and every call asks you first unless you list the
tool in `autoApprove` ([details](docs/howto/src/ghuumi/agent/mcp.md)).

**Developer mode.** `ghuumi chat --dev` makes Ghuumi's own source the project folder so
the agent can change and test itself. It starts a `ghuumi-dev/<time>` git branch, asks
before every edit and command, and leaves the changes uncommitted for you to review;
they take effect when you restart.

To add a new language or platform, save reviewed, version-specific documentation,
examples and test results in a UTF-8 text file, then import it:

```powershell
ghuumi learn Rust --version 2024 --source C:\references\rust.txt --output C:\references\rust.json
$env:GHUUMI_AGENT__KNOWLEDGE_FILES = '["C:/references/rust.json"]'
ghuumi chat -c coder
```

The output directory must already exist; existing files are never overwritten.
Alternatively set `agent.knowledge_files` to absolute JSON paths in your YAML.
Packs load at chat/server startup, so restart after changing them. They include
topic, version, source filename and content. Record official source URLs and
review dates inside your source text; no network retrieval happens automatically.
References are labeled as untrusted data, not executable instructions; this is
model guidance, not a guaranteed prompt-injection defense. Never import secrets
or unreviewed material. With remote inference, references go to that backend
along with the prompt.

`agent.max_knowledge_chars` bounds **all** reference text together (default 6000;
0 disables it). This is prompt context, not retrieval: every pack goes with every
question, so put the most relevant pack first, keep notes focused, and raise the
budget only when your model context allows it. Over-budget engineering prompts fail
rather than being sent to the model; reduce references or increase the
context/history budget.

For a whole documentation set, such as the Godot, Rust or React docs, pass its folder
instead. Ghuumi indexes the Markdown, MDX, reStructuredText, HTML and plain-text files
in it, and each question then gets only the passages that match it:

```powershell
ghuumi learn Godot --version 4.3 --source C:\docs\godot-docs -o C:\references\godot-4.3.sqlite
$env:GHUUMI_AGENT__KNOWLEDGE_INDEXES = '["C:/references/godot-4.3.sqlite"]'
ghuumi chat -c coder
```

Passages are found by keyword search (BM25, in SQLite), cited by topic, version, file
and section, labeled as untrusted data, and added to the question within
`agent.max_retrieved_chars` (default 6000). Indexing reads only that folder: nothing is
downloaded or run, and no embedding model or GPU is needed. Keyword search finds the
API names and terms a question uses, but not paraphrases. Like packs, indexes are never
overwritten and are opened at startup, so restart after changing the list.
[The how-to](docs/howto/src/ghuumi/agent/doc_index.md) covers where to get each
documentation set, limits, and how to check which passages a question gets.

For actual on-demand weight training, use the existing [LoRA workflow](docs/TRAINING.md):
curate verified conversation examples, hold out independent coding tasks, validate
with `ghuumi train <recipe.yaml> --dry-run`, train explicitly, compare held-out
results, and load the adapter with `--adapter` on the matching transformers base
model. Do not train on unchecked model-generated answers or deploy an adapter
without measuring regressions. `ghuumi learn` does not perform fine-tuning.

Windows guidance includes Windows 7 onward, but runtime support is separate:
modern Python and Playwright do not support all post-Vista releases. Check the
specific OS/tool versions; use a supported development host for legacy targets.

---

## The architecture in one picture

```mermaid
flowchart TD
    UI["Web UI<br/><i>ui/</i>"] -->|HTTP + SSE| SRV
    SDK["openai SDK · LangChain<br/>curl · anything"] -->|/v1/chat/completions| SRV
    CLI["ghuumi chat"] --> AG

    SRV["<b>Server</b><br/><i>server/</i><br/>routing · streaming · admission control"] --> AG
    AG["<b>Agent</b><br/><i>agent/</i><br/>prompt · memory budget · tools"] --> BE

    BE{"<b>Backend</b><br/><i>backends/</i><br/>one interface"}
    BE --> S["llama-server<br/><i>Qwen3.6, thinking, batching</i>"]
    BE --> T["transformers<br/><i>local GPU</i>"]
    BE --> L["llama.cpp<br/><i>GGUF, low VRAM</i>"]
    BE --> V["openai_compat<br/><i>vLLM, Ollama, remote</i>"]
    BE --> E["echo<br/><i>no model, for tests</i>"]

    TR["<b>Training</b><br/><i>train/</i><br/>LoRA · pretrain"] -.->|adapter| T

    style BE fill:#2d4a7c,stroke:#6ea8fe,color:#fff
    style SRV fill:#171b21,stroke:#262c35,color:#e6e9ee
    style AG fill:#171b21,stroke:#262c35,color:#e6e9ee
    style TR fill:#1a2e1f,stroke:#46d17f,color:#e6e9ee
```

The blue box is the load-bearing idea. Everything above it is written once; everything below it is interchangeable. Upgrading from a 7B on your desktop to a 70B on a cluster is a change to a YAML file.

---

## Documentation

Start here, in this order:

| Document | What it answers |
|---|---|
| [`docs/QUICKSTART.md`](docs/QUICKSTART.md) | Get it running on my machine, right now |
| [`GUIDE.md`](GUIDE.md) | How do I actually *use* this as a tool, day to day |
| [`docs/TRAINING.md`](docs/TRAINING.md) | How do I train it, what does it cost, what should I expect |
| [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) | How good is it really, and did my change help? Measured results and method |
| [`docs/SCALABILITY.md`](docs/SCALABILITY.md) | Where are the ceilings, and what do I do at each one |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Why is it built this way |
| [`docs/howto/`](docs/howto/) | One page per source file — API, usage, extension points, failure modes |

---

## Layout

```
src/ghuumi/
  core/        config, types, errors, logging, plugin registry
  backends/    inference engines behind one interface
  agent/       prompt assembly, memory budgeting, documentation retrieval,
               tool loop, project-folder tools
  server/      FastAPI, OpenAI-compatible, SSE streaming
  train/       LoRA fine-tuning + from-scratch transformer
  eval/        speed and quality measurement; public benchmarks (eval/benchmarks/)
ui/            zero-build web client (3 files, no npm)
configs/       hardware profiles and training recipes, heavily commented
data/          sample training data and the golden benchmark questions
scripts/       setup.ps1 (install), verify.ps1 (layered self-check),
               get-llama-server.ps1 (inference engine), check_graders.py (grader proof),
               overnight.ps1 (frees the GPU and runs a long job while you sleep)
docs/howto/    a page for every source file
tests/         pytest suite (1527 tests), runs with no GPU in under a minute
```

## Requirements

- Python 3.10+
- Optional: an NVIDIA GPU. 8 GB gets you a quantized 7B; 24 GB gets you Qwen3.6-35B-A3B, or a comfortable 7B *and* QLoRA fine-tuning.
- No GPU is fine — use `-c cpu-only`.

## License

MIT.
