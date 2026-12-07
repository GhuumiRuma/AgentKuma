# `src\ghuumi\agent\mcp.py`

> MCP client: tools from any Model Context Protocol server, including Playwright, offered through the terminal, web or desktop approval flow.

**Read this when:** you connect a server, add auto-approved tools, or debug a server that did not appear.

---

## What it does
Connects each server in `agent.mcp_servers` (or `ghuumi chat --mcp-file FILE`), lists its tools and wraps each as a `Tool` named `mcp_<server>_<tool>`. Two transports, no extra dependency: a local program over stdio (`command`, `args`, `env`) and a remote streamable-HTTP endpoint (`url`, `headers`; JSON or event-stream replies).

## Why it exists
MCP is the common way to plug in files, databases, browsers, SaaS APIs and more. One client gives the agent all of them.

## Mental model
- `ToolBelt` calls `connect_servers()` when there is an approver. A server that fails to start or list is reported in `ToolBelt.mcp_errors` (printed by `ghuumi chat`) and skipped; the chat still starts.
- **Every call asks you first by default.** The summary shows the server, the exact tool and its arguments, but never its command-line, URL, environment or headers. Tools named in `auto_approve` run unasked unless `force_approval` is true. A server's own "read-only" hints are ignored because the server is untrusted. The web/desktop request clone additionally forces every MCP tool through approval, even an auto-approved one.
- Results are untrusted text, escaped and size-capped like any tool result.
- Calls run in a worker thread. Cancellation remains attached until the
  blocking JSON-RPC call settles, preserving the server's shared action lock.
  MCP initialization is likewise constructed off the ASGI event loop.
- A plain HTTP/OpenAI request has no approver and no MCP tools. A same-origin web
  request that sets `enable_tools`, carries a random tab token and has a
  configured workspace receives a request-local approver. Terminal chat uses its
  Rich prompt. Evals and benchmarks still withhold MCP tools.
- If an agent fails after a server connection is acquired (for example because
  the selected backend cannot call tools), the partially built belt closes all
  MCP connections before the error is reported.
- `include` limits which of a server's tools are offered; many tools cost context.

## Config
```yaml
agent:
  mcp_servers:
    - name: files
      command: npx
      args: ["-y", "@modelcontextprotocol/server-filesystem", "C:/projects"]
      auto_approve: [read_file]
      force_approval: false
    - name: docs
      url: https://example.com/mcp
      headers: {Authorization: "Bearer ..."}
```
`--mcp-file` takes the common JSON form: `{"mcpServers": {"files": {"command": "npx", "args": [...], "autoApprove": [...]}}}`.

### Playwright

Use Microsoft's `@playwright/mcp` server and opt out of auto-approval for the
browser:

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

```powershell
ghuumi chat  -c qwen36 -w C:\projects\my-app --mcp-file .\playwright-mcp.json
ghuumi serve -c qwen36 -w C:\projects\my-app --mcp-file .\playwright-mcp.json
ghuumi app   -c qwen36 -w C:\projects\my-app --mcp-file .\playwright-mcp.json
```

Install Node/npm and the Playwright browser prerequisites yourself. Ghuumi does
not download either package silently. `forceApproval` overrides
`autoApprove`, so snapshots, navigation, clicks, typing and other browser calls
all produce their own approval. `agent.expertise: [playwright]` only adds model
guidance; it does not register executable MCP tools.

## How it fails
| Symptom | Cause |
|---|---|
| `MCP server 'x' unavailable: cannot start ...` | The command is not installed or not on `PATH`. |
| `did not answer in Ns` | Server stuck; raise `timeout_s`. |
| Tools missing | `include` excludes them, or the backend cannot call tools (use `qwen36`). |
| Secrets | `env` and `headers` are sent to the server you chose; the child inherits your environment. `/v1/info` reports only the server name/transport and omits URLs, commands, args, env and headers. Only connect servers you trust. |

## Extending
Add a transport by implementing `request`/`notify` for it in `McpConnection`.
