/* Ghuumi chat UI.
 *
 * Three things worth understanding before you edit this file:
 *
 * 1. THE CLIENT OWNS THE CONVERSATION. Every request carries the full message
 *    history, exactly like the OpenAI API. The server stores nothing, which is
 *    why you can run many server replicas behind a load balancer with no
 *    session affinity. Persistence lives in localStorage, here.
 *
 * 2. STREAMING USES fetch + ReadableStream, NOT EventSource. EventSource only
 *    does GET, and we need to POST a conversation. So we read the response body
 *    as a stream and parse the SSE frames by hand — about 20 lines, below.
 *
 * 3. MARKDOWN IS RENDERED ESCAPE-FIRST. All HTML is escaped before any markup
 *    is generated, so model output can never inject script tags. A model is an
 *    untrusted input source; treat its output exactly like user input.
 *
 * 4. THOUGHTS ARE SHOWN, NEVER SENT BACK. Reasoning models stream their
 *    thinking in `delta.reasoning_content` and the answer in `delta.content`.
 *    Thoughts are displayed and saved locally, but the history sent to the
 *    server carries answers only: models are trained on conversations whose
 *    earlier turns contain answers, not thoughts (Qwen3-style chat templates
 *    discard old thoughts anyway), and resending them would burn context.
 */

const $ = (id) => document.getElementById(id);

// Slider stops. Token counts span 2 orders of magnitude, so the sliders move
// through hand-picked, roughly logarithmic stops instead of a linear range.
const MAX_TOKEN_STEPS = [256, 512, 1024, 2048, 4096, 8192, 16384, 32768];
// null = unlimited. Kept below the 32k reply cap so an answer still fits after
// the thinking budget is spent.
const BUDGET_STEPS = [256, 512, 1024, 2048, 4096, 8192, 16384, 24576, null];
const FALLBACK_COMMANDS = [
  { name: "/help", usage: "/help", description: "List available slash commands." },
  { name: "/reset", usage: "/reset", description: "Clear conversation history without changing the tool policy." },
  { name: "/yolo", usage: "/yolo [on|off|status]", description: "Toggle approval prompts for this chat session." },
];
const INTEGRATION_COMMANDS = [
  { name: "/new", usage: "/new [name]", description: "Start a named chat." },
  { name: "/rename", usage: "/rename [name]", description: "Rename the current chat." },
  { name: "/repo", usage: "/repo", description: "Refresh workspace and GitHub context." },
  { name: "/files", usage: "/files", description: "Attach a workspace file." },
  { name: "/tools", usage: "/tools [on|off]", description: "Toggle workspace tools for this chat." },
];

function newClientId() {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function safeJson(value, fallback) {
  try { return JSON.parse(value); } catch { return fallback; }
}

function newSession(title = "New chat") {
  const now = Date.now();
  return {
    id: typeof crypto.randomUUID === "function" ? crypto.randomUUID() : newClientId(),
    title,
    messages: [],
    references: [],
    workspaceId: null,
    createdAt: now,
    updatedAt: now,
  };
}

function sessionTitle(messages) {
  const first = messages.find((message) => message.role === "user" && message.content);
  if (!first) return "New chat";
  const oneLine = first.content.replace(/\s+/g, " ").trim();
  return oneLine.length > 42 ? `${oneLine.slice(0, 39)}…` : oneLine;
}

function loadSessionStore() {
  const saved = safeJson(localStorage.getItem("ghuumi.sessions"), null);
  if (saved && Array.isArray(saved.sessions) && saved.sessions.length) {
    const sessions = saved.sessions.filter((session) =>
      session && typeof session.id === "string" && Array.isArray(session.messages)
    );
    if (sessions.length) {
      const activeId = sessions.some((session) => session.id === saved.activeId)
        ? saved.activeId
        : sessions[0].id;
      return {
        activeId,
        sessions: sessions.map((session) => ({
          ...newSession(session.title || "New chat"),
          ...session,
          references: Array.isArray(session.references) ? session.references : [],
        })),
      };
    }
  }
  const legacy = safeJson(localStorage.getItem("ghuumi.messages"), []);
  const messages = Array.isArray(legacy) ? legacy : [];
  const migrated = {
    ...newSession(messages.length ? sessionTitle(messages) : "New chat"),
    messages,
  };
  return { activeId: migrated.id, sessions: [migrated] };
}

// Reloading abandons pending streams, so every page gets a fresh identity.
const clientId = newClientId();
const sessionStore = loadSessionStore();
const firstSession = sessionStore.sessions.find((session) => session.id === sessionStore.activeId)
  || sessionStore.sessions[0];

const state = {
  messages: firstSession.messages,
  references: firstSession.references,
  workspaceId: firstSession.workspaceId,
  streaming: false,
  controller: null,
  info: null,
  think: false,          // the Think toggle; starts at the server profile's default
  thinkTouched: false,   // once the user clicks it, the server default stops applying
  controlsReady: false,
  clientId,
  apiKey: "",
  approval: null,
  sessions: sessionStore.sessions,
  sessionId: firstSession.id,
  githubTab: "issues",
  githubItems: [],
  completion: "",
  completionController: null,
  completionTimer: null,
  applyContent: "",
  yolo: false,
  commandIndex: -1,
};

function requestHeaders(includeContentType = false) {
  const headers = { "X-Ghuumi-Client": state.clientId };
  if (includeContentType) headers["Content-Type"] = "application/json";
  if (state.apiKey) headers.Authorization = `Bearer ${state.apiKey}`;
  return headers;
}

function isNarrowLayout() {
  return window.matchMedia("(max-width: 860px)").matches;
}

function setSidebarOpen(open, focus = true) {
  const show = open && isNarrowLayout();
  $("sidebar").classList.toggle("is-open", show);
  $("sidebar-backdrop").classList.toggle("is-open", show);
  $("sidebar-toggle").setAttribute("aria-expanded", String(show));
  $("main").inert = show;
  $("sidebar").inert = isNarrowLayout() && !show;
  document.body.classList.toggle("sidebar-open", show);
  if (!focus) return;
  if (show) {
    $("sidebar-close").focus();
  } else if (isNarrowLayout()) {
    $("sidebar-toggle").focus();
  }
}

function showAuthPrompt(message) {
  $("auth-panel").classList.remove("hidden");
  $("auth-message").textContent = message;
  if (isNarrowLayout()) setSidebarOpen(true, false);
  $("api-key").focus();
}

function visibleApprovalText(value) {
  return Array.from(String(value ?? "")).map((character) => {
    if (character === "\n" || character === "\t") return character;
    if (!/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u.test(character)) return character;
    return `\\u${character.codePointAt(0).toString(16).padStart(4, "0")}`;
  }).join("");
}

/* ─────────────────────────── markdown ─────────────────────────── */

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );
}

function renderMarkdown(src) {
  // Escape everything up front. Nothing below can reintroduce raw HTML.
  let text = escapeHtml(src);

  // Pull fenced code blocks out first so inline rules never rewrite code.
  const blocks = [];
  text = text.replace(/```(\w*)\n?([\s\S]*?)```/g, (_, lang, body) => {
    blocks.push(
      `<pre><div class="code-actions"><button data-explain type="button">explain</button>` +
      `<button data-apply type="button">apply</button><button data-copy type="button">copy</button></div>` +
      `<code class="lang-${lang}">${body.replace(/\n$/, "")}</code></pre>`
    );
    return `\u0000BLOCK${blocks.length - 1}\u0000`;
  });

  text = text
    .replace(/^### (.+)$/gm, "<h3>$1</h3>")
    .replace(/^## (.+)$/gm, "<h2>$1</h2>")
    .replace(/^# (.+)$/gm, "<h1>$1</h1>")
    .replace(/^&gt; (.+)$/gm, "<blockquote>$1</blockquote>")
    .replace(/`([^`\n]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[\s(])\*([^*\n]+)\*/g, "$1<em>$2</em>")
    .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');

  // Group consecutive list items into a single <ul>/<ol>.
  text = text.replace(/(?:^[-*] .+(?:\n|$))+/gm, (m) => {
    const items = m.trim().split("\n").map((l) => `<li>${l.replace(/^[-*] /, "")}</li>`).join("");
    return `<ul>${items}</ul>\n`;
  });
  text = text.replace(/(?:^\d+\. .+(?:\n|$))+/gm, (m) => {
    const items = m.trim().split("\n").map((l) => `<li>${l.replace(/^\d+\. /, "")}</li>`).join("");
    return `<ol>${items}</ol>\n`;
  });

  // Paragraphs: split on blank lines, leave block-level markup alone.
  text = text
    .split(/\n{2,}/)
    .map((p) => {
      const t = p.trim();
      if (!t) return "";
      if (/^<(h[1-3]|ul|ol|pre|blockquote|table)/.test(t) || t.startsWith("\u0000BLOCK")) return t;
      return `<p>${t.replace(/\n/g, "<br>")}</p>`;
    })
    .join("\n");

  return text.replace(/\u0000BLOCK(\d+)\u0000/g, (_, i) => blocks[+i]);
}

/* ─────────────────────────── rendering ─────────────────────────── */

function formatSeconds(ms) {
  const s = ms / 1000;
  if (s < 10) return `${s.toFixed(1)}s`;
  if (s < 60) return `${Math.round(s)}s`;
  return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`;
}

// Escaped, never parsed: thoughts are plain text shown with `white-space: pre-wrap`.
function thinkingHtml(text, label) {
  return `<details class="thinking"><summary><span class="think-label">${escapeHtml(label)}</span></summary>` +
    `<div class="thinking-body">${escapeHtml(text)}</div></details>`;
}

function assistantHtml(m) {
  let html = "";
  if (m.reasoning) {
    html += thinkingHtml(m.reasoning, m.thinkingMs != null ? `Thought for ${formatSeconds(m.thinkingMs)}` : "Thoughts");
  }
  // An answer can be empty: stopped mid-thought, or cut off by max tokens.
  html += m.content ? renderMarkdown(m.content) : `<p class="note">${escapeHtml(m.note || "(empty response)")}</p>`;
  return html;
}

function messageEl(role, html, meta) {
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;
  const label = role === "user" ? "You" : role === "error" ? "!" : role === "command" ? "/" : "◈";
  wrap.innerHTML =
    `<div class="avatar">${label}</div>` +
    `<div class="bubble">${html}${meta ? `<div class="msg-meta">${meta}</div>` : ""}</div>`;
  return wrap;
}

function referencesHtml(references) {
  if (!references?.length) return "";
  return `<div class="message-references">${references.map((reference) => {
    const label = reference.kind === "file"
      ? `@${reference.path}`
      : `#${reference.number}`;
    return `<span class="message-reference">${escapeHtml(label)}</span>`;
  }).join("")}</div>`;
}

function renderAll() {
  const box = $("messages");
  box.innerHTML = "";
  if (!state.messages.length) {
    box.innerHTML = `<div class="empty-state">
      <h2>Ask, inspect, and build</h2>
      <p>Local inference with explicit control over every workspace or GitHub action.</p>
      <div class="suggestions">
        <button class="chip">Explain what a KV cache is and why it matters</button>
        <button class="chip">Write a Python function to parse an ISO 8601 duration</button>
        <button class="chip">What's the difference between LoRA and full fine-tuning?</button>
      </div></div>`;
    wireChips();
    renderSessionList();
    updateContextStrip();
    return;
  }
  for (const m of state.messages) {
    const html = m.role === "user"
      ? `${referencesHtml(m.references)}<p>${escapeHtml(m.content).replace(/\n/g, "<br>")}</p>`
      : m.role === "assistant" ? assistantHtml(m) : renderMarkdown(m.content);
    box.appendChild(messageEl(m.role, html, m.meta));
  }
  wireMessageActions();
  renderSessionList();
  updateContextStrip();
  scrollToBottom();
}

function scrollToBottom() {
  const box = $("messages");
  // "instant": a smooth scroll restarted 60 times a second never catches up,
  // and it would make isNearBottom() lie mid-animation.
  box.scrollTo({ top: box.scrollHeight, behavior: "instant" });
}

// Follow the stream only if the reader is already at the bottom; someone who
// scrolled up to reread something should not be yanked back down.
function isNearBottom(el = $("messages"), slack = 120) {
  return el.scrollHeight - el.scrollTop - el.clientHeight < slack;
}

function persist() {
  let current = state.sessions.find((session) => session.id === state.sessionId);
  if (!current) {
    current = newSession();
    current.id = state.sessionId;
    state.sessions.push(current);
  }
  const recent = state.messages
    .filter((message) => message.role !== "command")
    .slice(-100);
  current.messages = recent;
  current.references = [...state.references];
  current.workspaceId = state.workspaceId;
  current.updatedAt = Date.now();
  if (!current.title || current.title === "New chat") current.title = sessionTitle(state.messages);
  try {
    localStorage.setItem("ghuumi.sessions", JSON.stringify({
      activeId: state.sessionId,
      sessions: state.sessions,
    }));
    localStorage.removeItem("ghuumi.messages");
  } catch {
    // Long thoughts can exceed the ~5 MB localStorage quota. Answers matter
    // more than thoughts, so drop the thoughts and try once more.
    try {
      const compact = state.sessions.map((session) => ({
        ...session,
        messages: session.messages
          .filter((message) => message.role !== "command")
          .map(({ reasoning, ...message }) => message),
      }));
      localStorage.setItem("ghuumi.sessions", JSON.stringify({
        activeId: state.sessionId,
        sessions: compact,
      }));
    } catch {
      // Storage full or disabled: chat still works, it just won't survive a reload.
    }
  }
}

function currentSession() {
  return state.sessions.find((session) => session.id === state.sessionId);
}

function startNewChat(title = "New chat") {
  if (state.streaming) return;
  persist();
  const session = newSession(title);
  session.workspaceId = state.workspaceId;
  state.sessions.unshift(session);
  switchChat(session.id);
}

async function switchChat(sessionId) {
  if (state.streaming || sessionId === state.sessionId) return;
  persist();
  const session = state.sessions.find((item) => item.id === sessionId);
  if (!session) return;
  clearCompletion();
  state.sessionId = session.id;
  state.messages = session.messages;
  state.references = Array.isArray(session.references) ? session.references : [];
  state.workspaceId = session.workspaceId || null;
  $("input").value = "";
  renderReferences();
  persist();
  renderAll();
  if (state.workspaceId) await selectWorkspace(state.workspaceId, false);
}

function renameChat() {
  const session = currentSession();
  if (!session) return;
  const name = window.prompt("Name this chat", session.title || "New chat");
  if (name == null) return;
  const title = name.trim();
  if (!title) return;
  session.title = title.slice(0, 80);
  persist();
  renderSessionList();
  updateContextStrip();
}

function exportChat() {
  const session = currentSession();
  if (!session) return;
  const title = session.title || "Ghuumi chat";
  const lines = [`# ${title}`, ""];
  for (const message of session.messages) {
    if (message.role === "user") {
      lines.push("## You", "", message.content, "");
    } else if (message.role === "assistant") {
      lines.push("## Ghuumi", "", message.content || message.note || "(empty response)", "");
    } else if (message.role === "error") {
      lines.push("## Error", "", message.content, "");
    }
  }
  const blob = new Blob([lines.join("\n")], { type: "text/markdown;charset=utf-8" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = `${title.replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^-|-$/g, "") || "ghuumi-chat"}.md`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 0);
}

function clearChat() {
  if (state.streaming) return;
  state.messages = [];
  state.references = [];
  const session = currentSession();
  if (session) session.title = "New chat";
  persist();
  renderAll();
  renderReferences();
}

function renderSessionList() {
  const list = $("chat-list");
  if (!list) return;
  list.innerHTML = "";
  const sessions = [...state.sessions].sort((a, b) => b.updatedAt - a.updatedAt);
  for (const session of sessions) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `chat-row${session.id === state.sessionId ? " is-active" : ""}`;
    button.setAttribute("aria-current", session.id === state.sessionId ? "page" : "false");
    const title = document.createElement("span");
    title.className = "chat-row-title";
    title.textContent = session.title || "New chat";
    const count = document.createElement("span");
    count.className = "chat-row-meta";
    count.textContent = `${session.messages?.length || 0}`;
    button.append(title, count);
    button.addEventListener("click", () => switchChat(session.id));
    list.appendChild(button);
  }
}

function updateContextStrip() {
  $("active-chat-title").textContent = currentSession()?.title || "New chat";
  const selected = $("workspace-select")?.selectedOptions?.[0];
  $("active-workspace-name").textContent = selected?.textContent || "No workspace";
  const count = state.references.length;
  $("context-count").textContent = count
    ? `${count} context item${count === 1 ? "" : "s"} attached`
    : "No context attached";
}

function wireChips() {
  document.querySelectorAll(".chip").forEach((c) =>
    c.addEventListener("click", () => {
      $("input").value = c.textContent;
      send();
    })
  );
}

function wireCopy() {
  document.querySelectorAll("[data-copy]").forEach((btn) =>
    btn.addEventListener("click", () => {
      navigator.clipboard.writeText(btn.parentElement.querySelector("code").textContent);
      btn.textContent = "copied";
      setTimeout(() => (btn.textContent = "copy"), 1200);
    })
  );
}

function wireMessageActions() {
  wireCopy();
  document.querySelectorAll("[data-apply]").forEach((button) => {
    button.addEventListener("click", () => {
      openApplyDialog(button.closest("pre").querySelector("code").textContent);
    });
  });
  document.querySelectorAll("[data-explain]").forEach((button) => {
    button.addEventListener("click", () => {
      const code = button.closest("pre").querySelector("code").textContent;
      $("input").value = `Explain this code, call out risks, and suggest a focused improvement:\\n\\n\`\`\`\\n${code}\\n\`\`\``;
      $("input").dispatchEvent(new Event("input"));
      $("input").focus();
    });
  });
}

function slashCommands() {
  const server = state.info?.slash_commands;
  const base = Array.isArray(server) && server.length ? server : FALLBACK_COMMANDS;
  const commands = [...base];
  for (const command of INTEGRATION_COMMANDS) {
    if (!commands.some((item) => item.name === command.name)) commands.push(command);
  }
  return commands;
}

function addCommandMessage(content) {
  state.messages.push({ role: "command", content });
  persist();
  renderAll();
}

function clearConversation() {
  clearChat();
}

function hideCommandMenu() {
  $("command-menu").classList.add("hidden");
  $("input").setAttribute("aria-expanded", "false");
  $("input").removeAttribute("aria-activedescendant");
  state.commandIndex = -1;
}

function chooseSlashCommand(index) {
  const commands = matchingSlashCommands();
  const command = commands[index];
  if (!command) return;
  const input = $("input");
  input.value = command.name;
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 200) + "px";
  hideCommandMenu();
  input.focus();
}

function matchingSlashCommands() {
  const value = $("input").value.trimStart();
  if (!value.startsWith("/") || /\s/.test(value)) return [];
  const query = value.toLowerCase();
  return slashCommands().filter((command) => command.name.startsWith(query));
}

function syncCommandMenu() {
  const menu = $("command-menu");
  const commands = matchingSlashCommands();
  if (!commands.length) {
    hideCommandMenu();
    return;
  }
  if (state.commandIndex < 0) state.commandIndex = 0;
  state.commandIndex = Math.min(state.commandIndex, commands.length - 1);
  menu.replaceChildren();
  commands.forEach((command, index) => {
    const option = document.createElement("button");
    option.type = "button";
    option.className = "command-option";
    option.id = `slash-command-${index}`;
    option.setAttribute("role", "option");
    option.setAttribute("aria-selected", String(index === state.commandIndex));
    const name = document.createElement("code");
    name.textContent = command.usage;
    const description = document.createElement("span");
    description.textContent = command.description;
    option.append(name, description);
    option.addEventListener("click", () => chooseSlashCommand(index));
    menu.appendChild(option);
  });
  menu.classList.remove("hidden");
  $("input").setAttribute("aria-expanded", "true");
  $("input").setAttribute("aria-activedescendant", `slash-command-${state.commandIndex}`);
}

function clearApproval() {
  state.approval = null;
  $("approval-panel").classList.add("hidden");
  $("approval-output").classList.add("hidden");
  $("approval-output").textContent = "";
  delete $("approval-panel").dataset.status;
}

function showApproval(approval) {
  state.approval = {
    id: approval.id,
    callId: approval.call_id || "",
    status: "pending",
    expiresAt: approval.expires_at,
  };
  $("approval-panel").classList.remove("hidden");
  $("approval-panel").dataset.status = "pending";
  $("approval-title").textContent = "Review this action";
  $("approval-state").textContent = "Approval required";
  $("approval-tool").textContent = visibleApprovalText(approval.tool);
  $("approval-summary").textContent = visibleApprovalText(approval.summary);
  $("approval-output").textContent = "";
  $("approval-output").classList.add("hidden");
  $("approval-warning").textContent =
    "Approval gives this action your permissions. It may access other folders or the network.";
  $("approve-action").disabled = false;
  $("deny-action").disabled = false;
  $("approve-action").classList.remove("hidden");
  $("deny-action").classList.remove("hidden");
  $("deny-action").focus();
  scrollToBottom();
}

function showAutoApproval(approval) {
  state.approval = {
    id: "",
    callId: approval.call_id || "",
    status: "running",
    expiresAt: null,
  };
  $("approval-panel").classList.remove("hidden");
  $("approval-panel").dataset.status = "running";
  $("approval-title").textContent = "Action auto-approved by YOLO";
  $("approval-state").textContent = "Running without a prompt";
  $("approval-tool").textContent = visibleApprovalText(approval.tool);
  $("approval-summary").textContent = visibleApprovalText(approval.summary);
  $("approval-warning").textContent =
    "YOLO is on for this tab. Use /yolo off to restore approval prompts for later actions.";
  $("approval-output").textContent = "";
  $("approval-output").classList.add("hidden");
  $("approve-action").classList.add("hidden");
  $("deny-action").classList.add("hidden");
  scrollToBottom();
}

function updateApproval(status, approvalId, callId, output) {
  const active = state.approval;
  if (!active) return;
  if (approvalId && approvalId !== active.id) return;
  if (!approvalId && callId && callId !== active.callId) return;

  const labels = {
    pending: "Approval required",
    approving: "Approval in progress",
    denying: "Denial in progress",
    approved: "Approved · running",
    running: "Running",
    denied: "Denied · nothing ran",
    expired: "Expired · nothing ran",
    completed: "Completed",
    failed: "Failed",
    cancelled: "Cancelled · nothing ran",
    interrupted: "Stopped · action outcome unknown",
  };
  const titles = {
    pending: "Review this action",
    approving: "Approving action",
    denying: "Denying action",
    approved: "Action running",
    running: "Action running",
    denied: "Action denied",
    expired: "Approval expired",
    completed: "Action completed",
    failed: "Action failed",
    cancelled: "Action cancelled",
    interrupted: "Action may still have run",
  };
  active.status = status === "approved" ? "running" : status;
  $("approval-panel").dataset.status = active.status;
  $("approval-state").textContent = labels[status] || status;
  $("approval-title").textContent = titles[status] || "Action status";
  const deciding = active.status === "pending";
  $("approve-action").classList.toggle("hidden", !deciding);
  $("deny-action").classList.toggle("hidden", !deciding);
  $("approve-action").disabled = !deciding;
  $("deny-action").disabled = !deciding;
  if (output != null) {
    $("approval-output").textContent = visibleApprovalText(output);
    $("approval-output").classList.remove("hidden");
  }
}

async function resolveApproval(approved) {
  const active = state.approval;
  if (!active || active.status !== "pending") return;
  active.status = approved ? "approving" : "denying";
  $("approve-action").disabled = true;
  $("deny-action").disabled = true;
  $("approval-state").textContent = approved ? "Approving…" : "Denying…";
  try {
    const res = await fetch(`/v1/approvals/${encodeURIComponent(active.id)}`, {
      method: "POST",
      headers: requestHeaders(true),
      body: JSON.stringify({ approved }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      if (res.status === 401) showAuthPrompt("Enter the server's current API key.");
      throw new Error(err?.error?.message || `HTTP ${res.status}`);
    }
    const body = await res.json();
    if (
      state.approval?.id === active.id
      && ["approving", "denying"].includes(state.approval.status)
    ) {
      updateApproval(body.status, active.id, active.callId);
    }
  } catch (error) {
    if (
      state.approval?.id === active.id
      && ["approving", "denying"].includes(state.approval.status)
    ) {
      updateApproval("failed", active.id, active.callId, error.message);
    }
  }
}

/* ─────────────────────────── streaming ─────────────────────────── */

async function handleSlashCommand(content) {
  if (!content.startsWith("/")) return false;
  const [enteredRaw, ...rest] = content.trim().split(/\s+/);
  const entered = enteredRaw.toLowerCase();
  if (entered === "/tool") return false;
  const aliases = {
    "/?": "/help",
    "/clear": "/reset",
    "/workspace": "/repo",
    "/attach": "/files",
  };
  const command = aliases[entered] || entered;
  const argument = rest.join(" ").trim();
  const args = rest.map((part) => part.toLowerCase());
  const input = $("input");
  input.value = "";
  input.style.height = "auto";
  hideCommandMenu();

  const known = slashCommands().some((item) => item.name === command);
  if (!known) {
    addCommandMessage(
      `**Unknown command:** \`${entered}\`.\n\nType \`/help\` to list commands.`
    );
    return true;
  }

  if (command === "/help") {
    if (args.length) {
      addCommandMessage("**Usage:** `/help`");
      return true;
    }
    const rows = slashCommands().map(
      (item) => `- \`${item.usage}\` - ${item.description}`
    );
    addCommandMessage(`**Commands**\n\n${rows.join("\n")}`);
    return true;
  }
  if (command === "/new") {
    startNewChat(argument || "New chat");
    return true;
  }
  if (command === "/rename") {
    if (argument && currentSession()) {
      currentSession().title = argument.slice(0, 80);
      persist();
      renderSessionList();
      updateContextStrip();
    } else {
      renameChat();
    }
    return true;
  }
  if (command === "/reset") {
    if (args.length) {
      addCommandMessage("**Usage:** `/reset`");
      return true;
    }
    clearChat();
    return true;
  }
  if (command === "/repo") {
    if (args.length) {
      addCommandMessage("**Usage:** `/repo`");
      return true;
    }
    await refreshWorkspaces();
    await refreshGithub();
    return true;
  }
  if (command === "/files") {
    if (args.length) {
      addCommandMessage("**Usage:** `/files`");
      return true;
    }
    showReferencePicker(true);
    return true;
  }
  if (command === "/tools") {
    if (args.length > 1 || (args[0] && !["on", "off"].includes(args[0]))) {
      addCommandMessage("**Usage:** `/tools [on|off]`");
      return true;
    }
    if ($("enable-tools").disabled) {
      addCommandMessage("Tools need a configured workspace. Restart with `--workspace DIR`.");
    } else {
      const desired = args[0] ? args[0] === "on" : !$("enable-tools").checked;
      $("enable-tools").checked = desired;
      syncControls();
      addCommandMessage(`Workspace tools are now **${desired ? "on" : "off"}** for this chat.`);
    }
    return true;
  }
  if (command === "/yolo") {
    if (args.length > 1 || (args[0] && !["on", "off", "status"].includes(args[0]))) {
      addCommandMessage("**Usage:** `/yolo [on|off|status]`");
      return true;
    }
    const choice = args[0] || "toggle";
    if (choice === "on") state.yolo = true;
    if (choice === "off") state.yolo = false;
    if (choice === "toggle") state.yolo = !state.yolo;
    syncControls();
    const lead = state.yolo
      ? "**YOLO is on for this tab.**"
      : "**YOLO is off for this tab.**";
    const detail = state.yolo
      ? "Changing tool calls run without another prompt and use your permissions. " +
        "This does not enable tools or broaden their allowlist. Use `/yolo off` to restore prompts."
      : "Every changing tool call will ask for approval.";
    const toolsOff = state.yolo && !$("enable-tools").checked
      ? "\n\nTools are still disabled; turn on **Allow tools for this chat** to use them."
      : "";
    addCommandMessage(`${lead} ${detail}${toolsOff}`);
    return true;
  }
  return false;
}

function addLocalAssistant(content) {
  state.messages.push({ role: "assistant", content, meta: "local command" });
  persist();
  renderAll();
}

async function send() {
  const input = $("input");
  const content = input.value.trim();
  if (!content || state.streaming) return;
  if (await handleSlashCommand(content)) {
    input.value = "";
    input.style.height = "auto";
    return;
  }

  clearApproval();
  clearCompletion();
  input.value = "";
  input.style.height = "auto";
  state.messages.push({
    role: "user",
    content,
    references: state.references.map((reference) => ({ ...reference })),
  });
  renderAll();
  persist();

  // Outbound payload: the server is stateless, so send everything — answers
  // only. Thoughts, notes, and empty (stopped) replies never go back.
  const payload = [];
  const sys = $("system-prompt").value.trim();
  if (sys) payload.push({ role: "system", content: sys });
  for (const m of state.messages) {
    if ((m.role === "user" || m.role === "assistant") && m.content) {
      payload.push({ role: m.role, content: m.content });
    }
  }

  setStreaming(true);
  state.controller = new AbortController();

  // Built once and then updated in place: rebuilding it every frame would
  // reset the thinking block whenever the user opens or closes it.
  const node = messageEl("assistant", "");
  const bubble = node.querySelector(".bubble");
  bubble.innerHTML =
    '<details class="thinking live hidden" open>' +
    '<summary><span class="think-label">Thinking…</span></summary>' +
    '<div class="thinking-body"></div></details>' +
    '<div class="answer"><span class="cursor"></span></div>';
  const details = bubble.querySelector(".thinking");
  const thinkLabel = bubble.querySelector(".think-label");
  const thinkBody = bubble.querySelector(".thinking-body");
  const thinkText = thinkBody.appendChild(document.createTextNode(""));
  const answer = bubble.querySelector(".answer");
  $("messages").appendChild(node);
  scrollToBottom();

  let acc = "";            // the answer
  let reasoning = "";      // the thoughts
  let painted = 0;         // how much of `reasoning` is already on screen
  let thinkStart = null;   // client-side clock; the server's figure replaces it at the end
  let thinkEnd = null;
  let thinkingMs = null;
  let finish = null;
  let meta = "";
  let pending = false;

  // Re-render at most once per animation frame. Without this, a fast GPU
  // triggers hundreds of layout passes per second and the UI stutters even
  // though the model is keeping up.
  const paint = () => {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => {
      pending = false;
      const follow = isNearBottom();
      if (reasoning.length > painted) {
        // Append only the new text: constant work per frame however long the
        // thought grows, and a text node never parses HTML.
        const followThought = isNearBottom(thinkBody, 40);
        thinkText.appendData(reasoning.slice(painted));
        painted = reasoning.length;
        details.classList.remove("hidden");
        if (followThought) thinkBody.scrollTop = thinkBody.scrollHeight;
      }
      if (thinkStart !== null) {
        thinkLabel.textContent = thinkEnd === null
          ? `Thinking… ${Math.floor((performance.now() - thinkStart) / 1000)}s`
          : `Thought for ${formatSeconds(thinkEnd - thinkStart)}`;
      }
      answer.innerHTML = acc
        ? renderMarkdown(acc) + '<span class="cursor"></span>'
        : reasoning ? "" : '<span class="cursor"></span>';
      if (follow) scrollToBottom();
    });
  };

  try {
    const res = await fetch("/v1/chat/completions", {
      method: "POST",
      headers: requestHeaders(true),
      body: JSON.stringify({
        messages: payload,
        stream: true,
        enable_tools: $("enable-tools").checked,
        references: state.references,
        auto_approve_tools: state.yolo,
        ...requestSettings(),
      }),
      signal: state.controller.signal,
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      if (res.status === 401) showAuthPrompt("Enter the server's current API key.");
      throw new Error(err?.error?.message || `HTTP ${res.status}`);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      // SSE frames are separated by a blank line; the last fragment may be
      // partial, so keep it in the buffer for the next read.
      const frames = buffer.split("\n\n");
      buffer = frames.pop();

      for (const frame of frames) {
        const line = frame.split("\n").find((l) => l.startsWith("data:"));
        if (!line) continue;
        const data = line.slice(5).trim();
        if (data === "[DONE]") continue;

        let evt;
        try { evt = JSON.parse(data); } catch { continue; }
        if (evt.error) throw new Error(evt.error.message);

        const choice = evt.choices?.[0];
        const thought = choice?.delta?.reasoning_content;
        if (thought) {
          if (thinkStart === null) thinkStart = performance.now();
          reasoning += thought;
          paint();
        }
        const text = choice?.delta?.content;
        if (text) {
          if (thinkStart !== null && thinkEnd === null) {
            // The answer has started: fold the thoughts away.
            thinkEnd = performance.now();
            details.open = false;
            details.classList.remove("live");
          }
          acc += text;
          paint();
        }
        if (choice?.finish_reason) finish = choice.finish_reason;

        if (evt.ghuumi) {
          const k = evt.ghuumi;
          if (k.event === "approval_required") {
            showApproval(k.approval);
            continue;
          }
          if (k.event === "approval_auto_approved") {
            showAutoApproval(k.approval);
            continue;
          }
          if (k.event === "approval_status") {
            updateApproval(k.status, k.approval_id, k.call_id);
            continue;
          }
          if (k.event === "tool_result") {
            updateApproval(k.status, null, k.call_id, k.output);
            if (k.status === "completed") {
              refreshWorkspaces();
              refreshGithub();
            }
            continue;
          }
          updateStats(k);
          if (k.thinking_ms != null) thinkingMs = k.thinking_ms;
          meta = `${k.tokens_per_second ?? "?"} tok/s · first token ${Math.round(k.time_to_first_token_ms ?? 0)}ms · ${k.completion_tokens ?? 0} tokens`;
          if (k.thinking_ms != null) meta += ` · thought ${formatSeconds(k.thinking_ms)}`;
        }
      }
    }

    let note;
    if (finish === "length") {
      meta += " · cut off at max tokens";
      if (!acc) {
        note = reasoning
          ? "No answer: the max-tokens cap ran out while the model was still thinking. Raise max tokens or set a thinking budget."
          : "No answer: the max-tokens cap ran out.";
      }
    }
    state.messages.push(finished(acc, reasoning, thinkingMs, thinkStart, thinkEnd, meta, note));
  } catch (e) {
    if (e.name === "AbortError") {
      if (["pending", "denying"].includes(state.approval?.status)) {
        updateApproval("cancelled", state.approval.id, state.approval.callId);
      } else if (["approving", "running"].includes(state.approval?.status)) {
        updateApproval(
          "interrupted",
          state.approval.id,
          state.approval.callId,
          "The stream stopped after approval; the action may have run. Check its effects before retrying.",
        );
      }
      if (acc || reasoning) {
        state.messages.push(
          finished(acc, reasoning, thinkingMs, thinkStart, thinkEnd, "stopped", "Stopped before answering.")
        );
      }
    } else {
      if (["pending", "denying"].includes(state.approval?.status)) {
        updateApproval("failed", state.approval.id, state.approval.callId, e.message);
      } else if (["approving", "running"].includes(state.approval?.status)) {
        updateApproval(
          "interrupted",
          state.approval.id,
          state.approval.callId,
          `${e.message} The action was already approved; its outcome is unknown.`,
        );
      }
      state.messages.push({ role: "error", content: `**Request failed:** ${e.message}` });
    }
  } finally {
    setStreaming(false);
    state.controller = null;
    persist();
    renderAll();
  }
}

// The stored form of a finished reply. Thinking time prefers the server's
// measurement (no network jitter) and falls back to the client's clock.
function finished(content, reasoning, serverMs, start, end, meta, note) {
  const m = { role: "assistant", content, meta };
  if (reasoning) {
    m.reasoning = reasoning;
    m.thinkingMs = serverMs ?? ((end ?? performance.now()) - start);
  }
  if (note && !content) m.note = note;
  return m;
}

// What this request asks for beyond the messages. With "tuned settings" on,
// sampling fields are omitted so the server's profile decides; that profile
// has separate presets for thinking and non-thinking replies.
function requestSettings() {
  const s = { thinking: state.think };
  if (state.think) {
    const budget = BUDGET_STEPS[+$("thinking-budget").value];
    if (budget != null) s.thinking_budget = budget;
  }
  if (!$("auto-sampling").checked) {
    s.temperature = parseFloat($("temperature").value);
    s.top_p = parseFloat($("top-p").value);
    s.max_tokens = MAX_TOKEN_STEPS[+$("max-tokens").value];
  }
  return s;
}

function setStreaming(on) {
  state.streaming = on;
  $("send-btn").classList.toggle("hidden", on);
  $("stop-btn").classList.toggle("hidden", !on);
  $("input").disabled = on;
}

function updateStats(k) {
  if (k.time_to_first_token_ms != null) $("stat-ttft").textContent = `${Math.round(k.time_to_first_token_ms)} ms`;
  $("stat-think").textContent = k.thinking_ms != null ? formatSeconds(k.thinking_ms) : "off";
  if (k.tokens_per_second != null) $("stat-tps").textContent = `${k.tokens_per_second} tok/s`;
  if (k.completion_tokens != null) $("stat-tokens").textContent = `${k.prompt_tokens ?? 0} → ${k.completion_tokens}`;
}

/* ───────────────────── workspace and GitHub context ─────────────────── */

async function requestJson(url, options = {}) {
  const body = options.body;
  const response = await fetch(url, {
    ...options,
    headers: {
      ...requestHeaders(body != null),
      ...(options.headers || {}),
    },
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    if (response.status === 401) showAuthPrompt("Enter the server's current API key.");
    throw new Error(error?.error?.message || `HTTP ${response.status}`);
  }
  return response.json();
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function referenceKey(reference) {
  return reference.kind === "file"
    ? `file:${reference.path}`
    : `${reference.kind}:${reference.number}`;
}

function referenceLabel(reference) {
  if (reference.kind === "file") return reference.path;
  const kind = reference.kind === "pull" ? "PR" : "Issue";
  return `${kind} #${reference.number}${reference.title ? ` · ${reference.title}` : ""}`;
}

function addReference(reference) {
  if (state.references.length >= 12) {
    alert("A chat can attach at most 12 context items.");
    return;
  }
  if (state.references.some((item) => referenceKey(item) === referenceKey(reference))) {
    showReferencePicker(false);
    return;
  }
  state.references.push(reference);
  persist();
  renderReferences();
  showReferencePicker(false);
}

function removeReference(key) {
  state.references = state.references.filter((reference) => referenceKey(reference) !== key);
  persist();
  renderReferences();
}

function renderReferences() {
  const host = $("reference-chips");
  if (!host) return;
  host.innerHTML = "";
  host.classList.toggle("hidden", !state.references.length);
  for (const reference of state.references) {
    const chip = document.createElement("span");
    chip.className = "reference-chip";
    const label = document.createElement("span");
    label.textContent = reference.kind === "file"
      ? `@${reference.path}`
      : `${reference.kind === "pull" ? "PR" : "Issue"} #${reference.number}`;
    label.title = referenceLabel(reference);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "×";
    remove.setAttribute("aria-label", `Remove ${referenceLabel(reference)}`);
    remove.addEventListener("click", () => removeReference(referenceKey(reference)));
    chip.append(label, remove);
    host.appendChild(chip);
  }
  updateContextStrip();
}

function showReferencePicker(show) {
  const popover = $("reference-popover");
  if (!popover) return;
  popover.classList.toggle("hidden", !show);
  $("reference-btn").setAttribute("aria-expanded", String(show));
  if (show) {
    $("reference-search").focus();
    searchReferenceFiles();
  }
}

let referenceSearchTimer = null;
async function searchReferenceFiles() {
  const host = $("reference-results");
  if (!state.workspaceId && !$("workspace-select").value) {
    host.innerHTML = '<div class="reference-empty">Configure --workspace to attach files.</div>';
    return;
  }
  host.innerHTML = '<div class="reference-empty">Searching workspace…</div>';
  try {
    const query = encodeURIComponent($("reference-search").value.trim());
    const body = await requestJson(`/v1/workspaces/files?q=${query}&limit=80`);
    host.innerHTML = "";
    if (!body.files?.length) {
      host.innerHTML = '<div class="reference-empty">No matching files.</div>';
      return;
    }
    for (const file of body.files) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "reference-result";
      const path = document.createElement("span");
      path.textContent = file.path;
      const size = document.createElement("small");
      size.textContent = formatBytes(file.size);
      button.append(path, size);
      button.addEventListener("click", () => addReference({
        kind: "file",
        path: file.path,
      }));
      host.appendChild(button);
    }
  } catch (error) {
    host.innerHTML = "";
    const message = document.createElement("div");
    message.className = "reference-empty";
    message.textContent = error.message;
    host.appendChild(message);
  }
}

function updateWorkspaceSummary(git, selected) {
  const workspaceSelect = $("workspace-select");
  if (selected) {
    workspaceSelect.value = selected.id;
    $("tool-workspace").hidden = false;
    $("tool-workspace").textContent = selected.path;
    $("tool-workspace").title = selected.path;
  }
  if (git?.available) {
    $("workspace-branch").textContent = git.branch || "detached";
    const count = git.changes?.length || 0;
    $("workspace-changes").textContent = git.clean ? "clean" : `${count} change${count === 1 ? "" : "s"}`;
    $("workspace-changes").classList.toggle("is-clean", Boolean(git.clean));
  } else {
    $("workspace-branch").textContent = "Not a Git repository";
    $("workspace-changes").textContent = "No Git status";
    $("workspace-changes").classList.remove("is-clean");
  }
  updateContextStrip();
}

async function selectWorkspace(workspaceId, clearContext = true) {
  if (!workspaceId) return;
  try {
    const body = await requestJson("/v1/workspaces/select", {
      method: "POST",
      body: JSON.stringify({ workspace_id: workspaceId }),
    });
    if (clearContext && state.workspaceId !== workspaceId) {
      state.references = [];
      renderReferences();
    }
    state.workspaceId = workspaceId;
    updateWorkspaceSummary(body.git, body.selected);
    persist();
    await refreshGithub();
  } catch (error) {
    $("workspace-changes").textContent = error.message;
    $("workspace-changes").classList.remove("is-clean");
  }
}

async function refreshWorkspaces() {
  try {
    const data = await requestJson("/v1/workspaces");
    const select = $("workspace-select");
    select.innerHTML = "";
    select.disabled = !data.available;
    if (!data.available) {
      $("tool-availability").textContent = "Start Ghuumi with --workspace DIR to enable project context.";
      $("tool-workspace").hidden = true;
      updateWorkspaceSummary(null, null);
      return;
    }
    for (const workspace of data.workspaces) {
      const option = document.createElement("option");
      option.value = workspace.id;
      option.textContent = workspace.relative === "."
        ? `${workspace.name} (root)`
        : workspace.relative;
      select.appendChild(option);
    }
    const previous = state.workspaceId;
    const foundPrevious = data.workspaces.some((workspace) => workspace.id === previous);
    const saved = foundPrevious
      ? state.workspaceId
      : data.selected?.id;
    if (previous && !foundPrevious) {
      state.references = [];
      renderReferences();
    }
    select.value = saved || "";
    state.workspaceId = saved || null;
    if (saved && data.selected?.id !== saved) {
      await selectWorkspace(saved, false);
    } else {
      updateWorkspaceSummary(data.git, data.selected);
    }
    persist();
  } catch (error) {
    $("tool-availability").textContent = `Workspace context unavailable: ${error.message}`;
  }
}

function setGithubTab(tab) {
  state.githubTab = tab;
  $("github-issues-tab").classList.toggle("is-active", tab === "issues");
  $("github-pulls-tab").classList.toggle("is-active", tab === "pulls");
  $("github-issues-tab").setAttribute("aria-selected", String(tab === "issues"));
  $("github-pulls-tab").setAttribute("aria-selected", String(tab === "pulls"));
}

function renderGithubItems() {
  const host = $("github-items");
  host.innerHTML = "";
  if (!state.githubItems.length) {
    host.innerHTML = '<div class="github-empty">No open items.</div>';
    return;
  }
  for (const item of state.githubItems) {
    const row = document.createElement("div");
    row.className = "github-item";
    const link = document.createElement("a");
    link.className = "github-item-link";
    link.target = "_blank";
    link.rel = "noopener";
    link.href = /^https?:\/\//i.test(item.url || "") ? item.url : "#";
    const number = document.createElement("span");
    number.className = "github-item-number";
    number.textContent = `#${item.number} `;
    link.append(number, document.createTextNode(item.title || "Untitled"));
    const attach = document.createElement("button");
    attach.type = "button";
    attach.className = "github-attach";
    attach.textContent = "@";
    attach.title = "Attach this item to chat";
    attach.setAttribute("aria-label", `Attach #${item.number} to chat`);
    attach.addEventListener("click", () => addReference({
      kind: state.githubTab === "pulls" ? "pull" : "issue",
      number: item.number,
      title: item.title,
      url: item.url,
    }));
    row.append(link, attach);
    host.appendChild(row);
  }
}

async function refreshGithub(tab = state.githubTab) {
  setGithubTab(tab);
  $("github-status").textContent = "Loading GitHub context…";
  $("github-refresh-btn").disabled = true;
  try {
    const status = await requestJson("/v1/github/status");
    if (!status.available) {
      $("github-status").textContent = status.error || "GitHub is unavailable for this workspace.";
      $("github-repository").classList.add("hidden");
      state.githubItems = [];
      renderGithubItems();
      return;
    }
    const repository = status.repository;
    $("github-repository").textContent = repository.nameWithOwner;
    $("github-repository").href = repository.url;
    $("github-repository").classList.remove("hidden");
    const visibility = String(repository.visibility || "unknown").toLowerCase();
    const permission = String(repository.viewerPermission || "read").toLowerCase();
    $("github-status").textContent = `${visibility} · ${permission} access`;
    const endpoint = tab === "pulls" ? "/v1/github/pulls" : "/v1/github/issues";
    state.githubItems = (await requestJson(`${endpoint}?state=open&limit=30`)).items || [];
    renderGithubItems();
  } catch (error) {
    $("github-status").textContent = error.message;
    state.githubItems = [];
    renderGithubItems();
  } finally {
    $("github-refresh-btn").disabled = false;
  }
}

function clearCompletion() {
  if (state.completionTimer) clearTimeout(state.completionTimer);
  state.completionTimer = null;
  state.completionController?.abort();
  state.completionController = null;
  state.completion = "";
  $("completion-panel").classList.add("hidden");
  $("completion-text").textContent = "";
}

async function requestInlineCompletion() {
  const input = $("input");
  if (state.streaming || !input.value.trim()) return;
  if (!state.workspaceId) {
    addLocalAssistant("Inline completion needs a configured workspace. Start with `--workspace DIR`.");
    return;
  }
  clearCompletion();
  const snapshot = input.value;
  const cursor = input.selectionStart ?? snapshot.length;
  const controller = new AbortController();
  state.completionController = controller;
  $("completion-btn").disabled = true;
  $("completion-btn").textContent = "Thinking…";
  const file = state.references.find((reference) => reference.kind === "file");
  const suffix = snapshot.slice(cursor);
  try {
    const body = await requestJson("/v1/completions", {
      method: "POST",
      body: JSON.stringify({
        prefix: snapshot.slice(0, cursor),
        suffix,
        path: file?.path || null,
        language: file?.path?.split(".").pop() || "text",
        max_tokens: 128,
      }),
      signal: controller.signal,
    });
    if (
      state.completionController !== controller
      || $("input").value !== snapshot
    ) return;
    state.completion = String(body.completion || "");
    state.completionStart = cursor;
    state.completionSnapshot = snapshot;
    if (!state.completion.trim()) return;
    $("completion-text").textContent = state.completion;
    $("completion-panel").classList.remove("hidden");
  } catch (error) {
    if (
      state.completionController === controller
      && error.name !== "AbortError"
    ) {
      addLocalAssistant(`Completion failed: ${error.message}`);
    }
  } finally {
    if (state.completionController === controller) {
      state.completionController = null;
      $("completion-btn").disabled = false;
      $("completion-btn").textContent = "Complete";
    }
  }
}

function acceptCompletion() {
  if (!state.completion || $("input").value !== state.completionSnapshot) {
    clearCompletion();
    return;
  }
  const input = $("input");
  const at = state.completionStart;
  input.value = `${input.value.slice(0, at)}${state.completion}${input.value.slice(at)}`;
  const cursor = at + state.completion.length;
  input.focus();
  input.setSelectionRange(cursor, cursor);
  clearCompletion();
  input.dispatchEvent(new Event("input"));
}

function openApplyDialog(code) {
  state.applyContent = code;
  const file = state.references.find((reference) => reference.kind === "file");
  $("apply-path").value = file?.path || "";
  $("apply-preview").textContent = code;
  $("apply-dialog").showModal();
  setTimeout(() => $("apply-path").focus(), 0);
}

function closeApplyDialog() {
  if ($("apply-dialog").open) $("apply-dialog").close();
  state.applyContent = "";
}

async function reviewApply() {
  if (state.streaming) {
    alert("Wait for the current response before applying code.");
    return;
  }
  const path = $("apply-path").value.trim();
  if (!path || !state.applyContent) return;
  const content = state.applyContent;
  closeApplyDialog();
  try {
    const response = await fetch("/v1/workspaces/apply", {
      method: "POST",
      headers: requestHeaders(true),
      body: JSON.stringify({ path, content }),
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error?.error?.message || `HTTP ${response.status}`);
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const frames = buffer.split("\n\n");
      buffer = frames.pop();
      for (const frame of frames) {
        const line = frame.split("\n").find((item) => item.startsWith("data:"));
        const data = line?.slice(5).trim();
        if (!data || data === "[DONE]") continue;
        const event = safeJson(data, {});
        const detail = event.ghuumi;
        if (detail?.event === "approval_required") showApproval(detail.approval);
        if (detail?.event === "approval_status") {
          updateApproval(detail.status, detail.approval_id, detail.call_id);
        }
        if (detail?.event === "tool_result") {
          updateApproval(detail.status, null, detail.call_id, detail.output);
          if (detail.status === "completed") {
            refreshWorkspaces();
            refreshGithub();
          }
        }
      }
    }
  } catch (error) {
    addLocalAssistant(`Could not apply code: ${error.message}`);
  }
}

/* ─────────────────────────── controls ─────────────────────────── */

function nearestIndex(steps, value) {
  let best = 0;
  steps.forEach((s, i) => {
    if (s != null && Math.abs(Math.log(s / value)) < Math.abs(Math.log(steps[best] / value))) best = i;
  });
  return best;
}

// The values the server will use when the request leaves sampling unset:
// `generation`, overlaid with `thinking_mode` when thinking is on (the same
// precedence the server applies in ChatAgent.resolve_params).
function profileDefaults() {
  const cfg = state.info?.config;
  if (!cfg) return null;
  const eff = { ...cfg.generation };
  if (state.think) {
    for (const [k, v] of Object.entries(cfg.thinking_mode || {})) if (v != null) eff[k] = v;
  }
  return eff;
}

// One function brings every control and label in line with the current state;
// every event handler just calls it.
function syncControls() {
  $("yolo-badge").classList.toggle("hidden", !state.yolo);
  $("tool-command-status").classList.toggle("hidden", !state.yolo);
  $("tool-command-status").textContent = state.yolo
    ? "YOLO is on for this tab. /yolo off restores approval prompts."
    : "";
  $("tool-approval-note").textContent = state.yolo
    ? "YOLO will run loaded changing tools without another prompt."
    : "Every command, file change and browser action waits for approval.";

  const auto = $("auto-sampling").checked;
  for (const id of ["temperature", "top-p", "max-tokens"]) {
    $(id).disabled = auto;
    $(id).closest(".slider").classList.toggle("is-disabled", auto);
  }

  const eff = auto ? profileDefaults() : null;
  if (eff) {
    // Park the inert sliders on the profile's values, so unchecking "tuned
    // settings" starts from them rather than jumping somewhere else.
    $("temperature").value = eff.temperature;
    $("top-p").value = eff.top_p;
    $("max-tokens").value = nearestIndex(MAX_TOKEN_STEPS, eff.max_tokens);
  }
  const temp = eff ? eff.temperature : parseFloat($("temperature").value);
  const topP = eff ? eff.top_p : parseFloat($("top-p").value);
  const maxTok = eff ? eff.max_tokens : MAX_TOKEN_STEPS[+$("max-tokens").value];
  $("val-temp").textContent = temp.toFixed(2);
  $("val-topp").textContent = topP.toFixed(2);
  $("val-max").textContent = maxTok.toLocaleString();

  const budget = BUDGET_STEPS[+$("thinking-budget").value];
  $("val-budget").textContent = budget == null ? "unlimited" : budget.toLocaleString();
  $("thinking-budget").disabled = !state.think;
  $("budget-row").classList.toggle("is-disabled", !state.think);

  $("think-btn").setAttribute("aria-pressed", String(state.think));
}

/* ─────────────────────────── status ─────────────────────────── */

async function refreshInfo() {
  try {
    const res = await fetch("/v1/info");
    const info = await res.json();
    state.info = info;
    $("academic-link").hidden = !info.academic_enabled;
    if (info.auth_required && !state.apiKey) {
      $("auth-panel").classList.remove("hidden");
    } else if (!$("auth-message").textContent.includes("current API key")) {
      $("auth-panel").classList.add("hidden");
    }

    const access = info.tool_access || {};
    $("enable-tools").disabled = !access.available;
    if (!access.available) $("enable-tools").checked = false;
    $("tool-availability").textContent = access.available
      ? "Project tools are available to this chat."
      : "Start the server or app with --workspace DIR to enable tools.";
    if (!$("workspace-select").value) {
      $("tool-workspace").hidden = !access.workspace;
      $("tool-workspace").textContent = access.workspace || "";
      $("tool-workspace").title = access.workspace || "";
    }
    $("tool-list").textContent = access.tools?.length
      ? `Tools: ${access.tools.join(", ")}`
      : "";
    $("tool-errors").textContent = access.errors?.join("\n") || "";
    $("tool-errors").classList.toggle("hidden", !(access.errors?.length));

    const dot = $("status-dot");
    const txt = $("status-text");
    if (info.error) {
      dot.className = "dot err";
      txt.textContent = "load failed";
      $("hint").textContent = info.error;
    } else if (info.ready) {
      dot.className = "dot ok";
      txt.textContent = "ready";
      $("hint").textContent = "Local model · workspace and GitHub access stay explicit";
    } else {
      dot.className = "dot loading";
      txt.textContent = "loading model…";
      $("hint").textContent = "First run downloads weights — this can take several minutes.";
    }

    const b = info.agent?.backend ?? {};
    const c = info.config?.backend ?? {};
    $("fact-model").textContent = b.model_id || c.model || "—";
    $("fact-model").title = b.model_id || c.model || "";
    $("fact-backend").textContent = b.name || c.name || "—";
    $("fact-device").textContent = b.device || c.device || "—";
    $("fact-dtype").textContent = b.dtype || c.dtype || "—";
    $("fact-context").textContent = b.context_length ? `${b.context_length.toLocaleString()}` : "—";
    $("version").textContent = `v${info.version}`;

    const sel = $("swap-backend");
    if (sel.options.length === 0 && info.available_backends) {
      for (const name of info.available_backends) {
        const opt = document.createElement("option");
        opt.value = opt.textContent = name;
        if (name === (c.name || "")) opt.selected = true;
        sel.appendChild(opt);
      }
      $("swap-model").value = c.model || "";
    }

    // The Think toggle starts where the profile says (`generation.thinking`),
    // unless the user has already chosen.
    if (!state.controlsReady && info.config) {
      state.controlsReady = true;
      if (!state.thinkTouched) state.think = info.config.generation?.thinking === true;
    }
    syncControls();
  } catch {
    $("status-dot").className = "dot err";
    $("status-text").textContent = "server unreachable";
  }
}

/* ─────────────────────────── wiring ─────────────────────────── */

function init() {
  const input = $("input");

  input.addEventListener("input", () => {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 200) + "px";
    syncCommandMenu();
    if (
      !$("inline-completion-enabled").checked
      || state.streaming
      || input.value.trimStart().startsWith("/")
    ) return;
    if (state.completionTimer) clearTimeout(state.completionTimer);
    state.completionTimer = setTimeout(requestInlineCompletion, 900);
  });

  input.addEventListener("keydown", (e) => {
    const menu = $("command-menu");
    const commands = matchingSlashCommands();
    if ((e.ctrlKey || e.metaKey) && e.code === "Space") {
      e.preventDefault();
      requestInlineCompletion();
      return;
    }
    if (
      !menu.classList.contains("hidden")
      && (e.key === "ArrowDown" || e.key === "ArrowUp")
    ) {
      e.preventDefault();
      const step = e.key === "ArrowDown" ? 1 : -1;
      state.commandIndex = (state.commandIndex + step + commands.length) % commands.length;
      syncCommandMenu();
      return;
    }
    if (!menu.classList.contains("hidden") && e.key === "Tab") {
      e.preventDefault();
      chooseSlashCommand(state.commandIndex);
      return;
    }
    if (
      e.key === "Tab"
      && state.completion
      && !$("completion-panel").classList.contains("hidden")
    ) {
      e.preventDefault();
      acceptCompletion();
      return;
    }
    if (e.key === "Escape") {
      clearCompletion();
      showReferencePicker(false);
      hideCommandMenu();
      return;
    }
    if (e.key === "Enter" && !e.shiftKey) {
      const selected = commands[state.commandIndex];
      if (!menu.classList.contains("hidden") && selected?.name !== input.value.trim()) {
        e.preventDefault();
        chooseSlashCommand(state.commandIndex);
        return;
      }
      e.preventDefault();
      send();
    }
  });

  $("send-btn").addEventListener("click", send);
  $("stop-btn").addEventListener("click", () => state.controller?.abort());
  $("approve-action").addEventListener("click", () => resolveApproval(true));
  $("deny-action").addEventListener("click", () => resolveApproval(false));
  $("sidebar-toggle").addEventListener("click", () => setSidebarOpen(true));
  $("sidebar-close").addEventListener("click", () => setSidebarOpen(false));
  $("sidebar-backdrop").addEventListener("click", () => setSidebarOpen(false));
  $("new-chat-btn").addEventListener("click", () => startNewChat());
  $("rename-chat-btn").addEventListener("click", renameChat);
  $("export-chat-btn").addEventListener("click", exportChat);
  $("workspace-select").addEventListener("change", (event) => selectWorkspace(event.target.value));
  $("refresh-workspace-btn").addEventListener("click", refreshWorkspaces);
  $("reference-btn").addEventListener("click", () => {
    showReferencePicker($("reference-popover").classList.contains("hidden"));
  });
  $("reference-search").addEventListener("input", () => {
    if (referenceSearchTimer) clearTimeout(referenceSearchTimer);
    referenceSearchTimer = setTimeout(searchReferenceFiles, 180);
  });
  $("github-refresh-btn").addEventListener("click", () => refreshGithub());
  $("github-issues-tab").addEventListener("click", () => refreshGithub("issues"));
  $("github-pulls-tab").addEventListener("click", () => refreshGithub("pulls"));
  $("github-draft-issue-btn").addEventListener("click", () => {
    $("enable-tools").checked = !$("enable-tools").disabled;
    $("input").value = "Draft and create a GitHub issue for this repository. Ask for missing details before posting.";
    $("input").dispatchEvent(new Event("input"));
    $("input").focus();
  });
  $("github-draft-pr-btn").addEventListener("click", () => {
    $("enable-tools").checked = !$("enable-tools").disabled;
    $("input").value = "Review the current branch and changes, then draft and create a pull request. Ask for missing details before posting.";
    $("input").dispatchEvent(new Event("input"));
    $("input").focus();
  });
  $("completion-btn").addEventListener("click", requestInlineCompletion);
  $("accept-completion-btn").addEventListener("click", acceptCompletion);
  $("discard-completion-btn").addEventListener("click", clearCompletion);
  $("inline-completion-enabled").addEventListener("change", () => {
    if (!$("inline-completion-enabled").checked) clearCompletion();
  });
  $("close-apply-dialog").addEventListener("click", closeApplyDialog);
  $("cancel-apply-btn").addEventListener("click", closeApplyDialog);
  $("review-apply-btn").addEventListener("click", reviewApply);
  $("apply-dialog").addEventListener("cancel", () => { state.applyContent = ""; });
  document.addEventListener("click", (event) => {
    if (
      !$("reference-popover").classList.contains("hidden")
      && !event.target.closest("#reference-popover")
      && !event.target.closest("#reference-btn")
    ) {
      showReferencePicker(false);
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && $("sidebar").classList.contains("is-open")) {
      setSidebarOpen(false);
    }
  });
  window.addEventListener("resize", () => {
    if (!isNarrowLayout()) setSidebarOpen(false, false);
  });
  $("save-api-key").addEventListener("click", () => {
    state.apiKey = $("api-key").value.trim();
    $("api-key").value = "";
    $("auth-message").textContent = state.apiKey
      ? "Key kept in memory until this page reloads or closes."
      : "No key set.";
    if (state.apiKey) $("auth-panel").classList.add("hidden");
    refreshInfo();
    refreshWorkspaces().then(refreshGithub);
  });
  $("api-key").addEventListener("keydown", (event) => {
    if (event.key === "Enter") $("save-api-key").click();
  });

  $("clear-btn").addEventListener("click", clearChat);

  for (const id of ["temperature", "max-tokens", "top-p", "thinking-budget", "auto-sampling", "enable-tools"]) {
    $(id).addEventListener("input", syncControls);
  }
  $("think-btn").addEventListener("click", () => {
    state.think = !state.think;
    state.thinkTouched = true;
    syncControls();
  });
  syncControls();
  setSidebarOpen(false, false);

  $("swap-btn").addEventListener("click", async () => {
    const btn = $("swap-btn");
    btn.disabled = true;
    btn.textContent = "loading…";
    try {
      const res = await fetch("/v1/backend", {
        method: "POST",
        headers: requestHeaders(true),
        body: JSON.stringify({ name: $("swap-backend").value, model: $("swap-model").value.trim() }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        if (res.status === 401) showAuthPrompt("Enter the server's current API key.");
        throw new Error(err?.error?.message || `HTTP ${res.status}`);
      }
    } catch (e) {
      alert(`Could not load model: ${e.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "Load model";
      refreshInfo();
    }
  });

  renderAll();
  renderReferences();
  refreshInfo();
  refreshWorkspaces().then(refreshGithub);
  setInterval(refreshInfo, 4000);
  setInterval(refreshWorkspaces, 30000);
  input.focus();
}

document.addEventListener("DOMContentLoaded", init);
