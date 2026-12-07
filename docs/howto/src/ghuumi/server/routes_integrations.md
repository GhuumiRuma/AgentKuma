# `src\ghuumi\server\routes_integrations.py`

> Same-origin HTTP routes for workspace selection, GitHub context, attached
> references, inline completion and user-reviewed code application.

**Read this when:** you add an interactive coding feature, debug a workspace
picker or browser-origin failure, or change code-application approval.

## Routes

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/v1/workspaces` | Rediscover the configured root plus nested Git repositories and return selected-workspace Git status. |
| `POST` | `/v1/workspaces/select` | Bind one browser-client token to a discovered workspace ID. |
| `GET` | `/v1/workspaces/files` | Search safe relative file paths in the selected workspace. |
| `GET` | `/v1/workspaces/file` | Read a bounded, line-numbered preview. |
| `POST` | `/v1/workspaces/apply` | Show a whole-file diff, then apply through the existing approval broker. |
| `GET` | `/v1/github/status` | Resolve the selected remote through `gh repo view`. |
| `GET` | `/v1/github/issues` | List open/closed/all issues. |
| `GET` | `/v1/github/pulls` | List open/closed/merged/all pull requests. |
| `POST` | `/v1/completions` | Generate a short inline code continuation without tool access. |

All routes require the configured bearer key when one is set. A random
`X-Ghuumi-Client` token binds mutable operations and per-tab workspace state.
`require_integration_client()` accepts an exact trusted `Origin`, or for
same-origin browser GETs a same-origin `Referer`; `Origin` is mandatory for writes,
selection and completion. The host must match the request `Host`, preserving the
DNS-rebinding protection from the tool routes.

## Workspace confinement

The server cannot accept an arbitrary absolute path. `/v1/workspaces/select`
only looks up opaque IDs emitted by `WorkspaceRegistry`; the registry includes
the configured `--workspace` root and nested Git repositories discovered without
following links or generated directories. Once selected, ordinary file and
repository tools are rebuilt for a request-local `Workspace` rooted there.
Changing tabs or browser-client IDs does not mutate another tab's selection.

`/v1/workspaces/files` omits `.git`, hidden tool-state folders and generated
folders. `/v1/workspaces/file` still uses `Workspace.resolve()` and therefore
inherits all `.git`, link, device-name and path-confinement checks.

## Apply stream

`POST /v1/workspaces/apply` creates a `Workspace.plan_write()` action before it
opens the stream. The action summary is the real unified diff and carries the
same stale-file fingerprint as `write_file`.

The stream reuses `/v1/approvals/<id>` events:

```text
ghuumi.event = approval_required
ghuumi.event = approval_status
ghuumi.event = tool_result
data: [DONE]
```

Approval is single-use and same-tab. The action lock serializes the final apply
with model tool calls, and `plan_write` re-resolves and rechecks the file after
approval. Disconnecting or closing the stream cancels every unresolved approval
for that request.

## Completion

`InlineCompletionIn` accepts a prefix, suffix, optional attached file path,
language and 16–512-token ceiling. The route calls the normal agent with no
tools, a low temperature and explicit "return only the continuation"
instructions. A referenced file is neutralized and labeled as untrusted
workspace data. The route never writes completion text; the UI separately sends
accepted/generated code through the apply review above.

## Reference and UI integration

`routes_chat.py` accepts `references` on `ChatCompletionRequest`, resolves the
selected workspace, and calls `build_reference_context()` before generation.
References are appended to the latest user turn, not the privileged system
prompt. A reference request still needs the same-origin client token even when
`enable_tools` is false, because reading a workspace is a capability boundary.

## Failure modes

- No workspace: `400` with a `--workspace DIR` hint.
- Invalid/foreign client token, origin or host: `400` or `403`.
- Unknown workspace ID or unsafe file: `400`; nothing is selected or read.
- `gh` missing/not logged in/not a GitHub remote: `/v1/github/status` returns
  `available: false` and an error for the UI; list endpoints return `400`.
- Apply denied/expired/cancelled: `tool_result` reports `denied`; no write runs.
- File changed after the diff: apply reports `failed`; the old diff is never
  written over newer content.

