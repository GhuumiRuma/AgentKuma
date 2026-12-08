# `src\ghuumi\agent\repository.py`

> Bounded Git inspection, GitHub CLI integration and approval-gated GitHub
> mutations for one explicitly selected workspace.

**Read this when:** you add a repository action, debug `git_*` or `github_*`
tools, or need to verify what `gh` can send on a user's behalf.

## What it does

The module has three layers:

1. `run_program()` starts `git` or `gh` as an argv vector, with no shell.
   Output is streamed into bounded buffers, timeouts stop the process, ANSI and
   interactive prompts are disabled, and credential-looking fields in errors
   are redacted.
2. `GitRepository` and `GithubRepository` provide typed repository operations.
   Git reads disable optional locks, fsmonitor and external/textconv diff
   drivers. GitHub operations run `gh` in the selected workspace so its remote
   and the existing CLI login determine the repository.
3. Ten lazy tools expose that functionality to the agent:

| Tool | Changes remote/local state? |
|---|---|
| `git_status`, `git_diff`, `git_log` | No |
| `github_repository`, `github_issues`, `github_pull_requests` | No |
| `github_issue_create`, `github_issue_comment` | Yes, after approval |
| `github_pull_request_create`, `github_pull_request_comment` | Yes, after approval |

`--workspace DIR` enables these through `WORKSPACE_TOOLS`. The tools still need
an approver, so plain OpenAI-compatible requests, evals and benchmarks cannot
see workspace or GitHub data.

## Authentication boundary

Ghuumi does not accept, store or print a GitHub token. It uses the already
authenticated `gh` CLI:

```powershell
gh auth login
gh auth status
ghuumi serve -c qwen36 --workspace C:\projects\my-app
```

The subprocess inherits the user's environment because `gh` may authenticate
with `GH_TOKEN`; Ghuumi never copies that value into its config, API responses,
approval summaries or logs. `GH_PROMPT_DISABLED=1` prevents a tool call from
starting an interactive login. A missing `gh` binary or login becomes an
actionable `ToolError`.

## Approval contract

Read tools call `run()` directly. The four GitHub write tools:

1. validate and limit every argument;
2. read the selected repository through `gh`;
3. return an `Action` whose summary contains the repository, exact title/body,
   labels, issue/PR number, branch, base and draft state as applicable;
4. re-read repository identity immediately before applying;
5. for pull-request creation, also re-check that the branch did not change.

`ToolBelt` runs the action only after the terminal, web or desktop approver says
yes. If the remote or branch changes while the approval is visible, the action
fails without sending anything.

Single-line fields such as titles, labels and refs reject control characters.
Issue and comment bodies may contain multiple lines but are capped at 100,000
characters. List requests are capped at 100 items. Git output obeys
`agent.workspace.max_output_chars`; GitHub JSON is retained up to 256 KB so it
can be parsed completely before the normal model tool-result cap truncates it.

## Attached context

`build_reference_context()` resolves explicit file, issue and pull-request
references for the web client. File and GitHub text is:

- bounded;
- labeled as untrusted evidence;
- neutralized with `neutralize_control_tokens()`;
- appended to the latest user message, never the system prompt.

Duplicate references are omitted. An attachment set over the combined
character budget fails explicitly so the UI cannot silently send only part of a
file or issue.

## Public API

| Name | Purpose |
|---|---|
| `run_program()` | Bounded `argv` process runner for `git` and `gh`. |
| `GitRepository.status()` | Structured branch, upstream, clean/dirty and changed-file summary. |
| `GitRepository.diff()` | Optional staged or base-ref tracked-file diff without external drivers. |
| `GitRepository.log()` | Recent commit metadata. |
| `GithubRepository.repository/issues/pull_requests()` | Read repository data with `gh --json`. |
| `GithubRepository.create_issue/...` | Mutation primitives used only inside approved actions. |
| `build_reference_context()` | Neutralized user-role attachment context. |

## Failure modes

- **Not a repository:** `git`/`gh` returns an error; the direct UI status route
  renders that as unavailable instead of inventing a repository.
- **Not authenticated:** run `gh auth status` and sign in. Ghuumi does not store a
  second credential.
- **Workspace changed:** approval revalidation refuses a different repository or
  branch.
- **Large or invalid JSON/output:** the process cap and JSON parser fail
  explicitly rather than handing a partial record to the model.
- **Cancellation:** `run_program()` kills the selected child process and waits
  for it before returning a cancellation.

