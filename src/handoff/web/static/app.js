/* Native DOM, fetch and WebCrypto supply rendering, transport and hashing.
 * All project text is inserted through textContent, never interpreted as HTML.
 * This page renders responses from one local HandOff checkout; the application
 * API owns task, guidance, trust and verification rules. */
"use strict";
const $ = (selector) => document.querySelector(selector);
// The fragment bootstraps this page only. Remove it from browser history and
// keep the credential in memory rather than persistent browser storage.
let credential = new URLSearchParams(location.hash.slice(1)).get("token") || "";
if (credential) {
  history.replaceState(null, "", location.pathname + location.search);
}
// Polling observes current inputs without retaining captures or performing actions.
let library = [],
  localProposals = [],
  activeTask = null,
  currentBriefs = [],
  diagnostic = null;
const retryKeys = new Map();
let workspace = null,
  selectedTaskId = "",
  refreshPromise = null,
  refreshQueued = false,
  actionsInProgress = 0,
  refreshTimer = null;
const logCache = new Map();
const renderKeys = new Map();

/** Build a detached element from a tag, CSS class and optional plain text. */
function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}
/** Return the loaded active task's ID; callers must establish activeTask first. */
function taskId() {
  return activeTask.task_id;
}
/** Show feedback on the page and proposal modal; empty text hides both regions. */
function message(text, kind = "") {
  for (const target of [$("#notice"), $("#proposal-notice")]) {
    target.textContent = text;
    target.className = `notice ${kind}`;
    target.hidden = !text;
  }
}
/** Return an action promise, displaying failures and restoring the disabled button. */
function pending(button, work, refresh = true) {
  actionsInProgress += 1;
  button.disabled = true;
  return Promise.resolve()
    .then(work)
    .catch((error) => message(error.message, "error"))
    .finally(() => {
      button.disabled = false;
      actionsInProgress -= 1;
      if (refresh) loadWorkspace();
    });
}
const viewNames = {
  decisions: "Decisions",
  task: "Current task",
  review: "Change review",
  history: "History & checks",
  settings: "Settings",
};

function currentView() {
  const view = location.hash.slice(1);
  return Object.hasOwn(viewNames, view) ? view : "decisions";
}

function showView(focus = true) {
  const view = currentView();
  for (const panel of document.querySelectorAll(".panel")) {
    panel.hidden = !credential || panel.id !== `panel-${view}`;
  }
  for (const button of document.querySelectorAll("[data-tab]")) {
    const active = button.dataset.tab === view;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  document.title = `${viewNames[view]} · HandOff`;
  if (focus) {
    for (const dialog of document.querySelectorAll("dialog[open]")) {
      dialog.close();
    }
    message("");
    const target = credential ? $(`#panel-${view} h1`) : $("#session-token");
    if (credential) target.tabIndex = -1;
    target.focus();
    window.scrollTo({ top: 0, behavior: "instant" });
  }
}

function switchTab(view) {
  if (!Object.hasOwn(viewNames, view)) return;
  if (view !== currentView()) history.pushState(null, "", `#${view}`);
  showView();
}
/** Resolve JSON from a /api/v1-relative route, or throw a displayable Error.
 * Options carry the method, optional payload and repeat-safe mutation identity. */
async function api(route, { method = "GET", body, repeatSafe = false } = {}) {
  // The same route and body reuse one request ID after a lost/error response.
  // Changing the input creates a different key; successful requests clear theirs.
  const key = `${method}:${route}:${JSON.stringify(body || {})}`;
  let payload = body;
  if (repeatSafe) {
    // Keep the mutation identity until success, even if a response was lost.
    // The server, not this map, enforces repeat-safe resource creation.
    if (!retryKeys.has(key)) retryKeys.set(key, crypto.randomUUID());
    payload = { ...body, request_id: retryKeys.get(key) };
  }
  let response;
  try {
    response = await fetch(`/api/v1${route}`, {
      method,
      headers: {
        Authorization: `Bearer ${credential}`,
        "Content-Type": "application/json",
      },
      // An absent payload means no request body, not a JSON placeholder.
      ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
    });
  } catch (_) {
    throw new Error(
      "The local server could not be reached. Restart handoff ui if needed; retrying an action keeps its request identity.",
    );
  }
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401) {
      credential = "";
      $("#auth-panel").hidden = false;
      showView(false);
      $("#connection").classList.add("error");
    }
    const error = data.error;
    const details = data.detail;
    throw new Error(
      error?.message ||
        (Array.isArray(details)
          ? details
              .map((item) => `${item.loc.join(".")}: ${item.msg}`)
              .join("\n")
          : details) ||
        `Local request failed (${response.status}).`,
    );
  }
  if (repeatSafe) retryKeys.delete(key);
  return data;
}
/** Convert a recorded status string into a labeled span; do not infer a status. */
function badge(value) {
  return node(
    "span",
    `badge ${String(value || "").replaceAll("_", "-")}`,
    String(value || "unknown").replaceAll("_", " "),
  );
}
function empty(title, description) {
  const result = node("div", "empty-state");
  result.append(node("h3", "", title), node("p", "", description));
  return result;
}

function decisionRow(title, description, path, state, open) {
  const row = node("button", "decision-card");
  row.type = "button";
  const icon = node("span", "record-icon");
  const arrow = node("span", "record-open", "→");
  icon.setAttribute("aria-hidden", "true");
  arrow.setAttribute("aria-hidden", "true");
  const body = node("span", "record-body");
  body.append(
    node("strong", "record-title", title),
    node("span", "record-excerpt", description),
    node("code", "card-path", path),
  );
  row.append(icon, body, badge(state), arrow);
  row.addEventListener("click", open);
  return row;
}

function renderDecisions() {
  const query = $("#decision-search").value.trim().toLowerCase();
  const state = $("#decision-filter").value;
  const items = library.filter((record) => {
    if (state && record.effective_state !== state) return false;
    return [record.title, record.id, record.path, record.raw_text, ...record.applies_to]
      .some((text) => text?.toLowerCase().includes(query));
  });
  const target = $("#decisions-list");
  target.replaceChildren();
  for (const record of items) {
    const [firstPath, ...otherPaths] = record.applies_to;
    const scope = otherPaths.length ? `${firstPath} · ${otherPaths.length} more` : firstPath;
    const row = decisionRow(
      record.title,
      record.protected_text,
      scope || record.path,
      record.effective_state,
      () => showDecision(record),
    );
    target.append(row);
  }
  if (!items.length) {
    const title = query || state ? "No matching decisions" : "No shared decisions yet";
    const help = query || state
      ? "Change the status filter or search for another title, rule, or path."
      : "Import a proposal to draft your first decision, or pull one from a teammate.";
    target.append(empty(title, help));
  }

  const accepted = library.filter(
    (record) => record.effective_state === "accepted",
  );
  $("#library-count").textContent = items.length;
  $("#accepted-count").textContent = accepted.length;
  $("#global-count").textContent = accepted.filter((record) =>
    record.applies_to.includes("**"),
  ).length;
  $("#check-count").textContent = new Set(
    accepted.flatMap((record) => record.checks),
  ).size;

  const drafts = localProposals.filter((proposal) => proposal.status === "draft");
  $("#local-proposals").hidden = !drafts.length;
  $("#proposal-count").textContent = drafts.length;
  const proposals = $("#proposals-list");
  proposals.replaceChildren();
  for (const draft of drafts) {
    const row = decisionRow(
      draft.decision_id || "Local proposal",
      "Review this draft before publishing it to your checkout.",
      draft.proposal_id,
      "proposed",
      () => {
        showProposal(draft);
        $("#proposal-dialog").showModal();
      },
    );
    proposals.append(row);
  }
}
function showDecision(record) {
  const heading = node("div", "detail-heading");
  heading.append(node("h2", "", record.title), badge(record.effective_state));

  const rule = node("section", "detail-section");
  rule.append(
    node("h3", "", "Decision"),
    node("div", "detail-protected", record.protected_text),
  );

  const metadata = node("dl", "decision-metadata");
  for (const [label, values] of [
    ["Applies to", record.applies_to],
    ["Linked checks", record.checks],
  ]) {
    if (!values.length) continue;
    const field = node("div");
    field.append(node("dt", "", label));
    for (const value of values) {
      const entry = node("dd");
      entry.append(node("code", "", value));
      field.append(entry);
    }
    metadata.append(field);
  }

  const source = node("details", "receipt-toggle");
  source.append(
    node("summary", "", "Source and version"),
    node("p", "source-label", record.path),
    node("p", "source-label", `SHA-256: ${record.document_sha256}`),
  );
  if (record.raw_text) source.append(node("pre", "", record.raw_text));

  $("#decision-detail").replaceChildren(heading, rule, metadata, source);
  $("#decision-dialog").showModal();
}
/** Rebuild task controls from activeTask/currentBriefs, or show the start form. */
function renderTask() {
  $("#context-task-title").textContent = activeTask?.description || "No task in progress";
  const scope = activeTask?.paths.length;
  $("#context-task-summary").textContent = activeTask
    ? (scope ? `${scope} ${scope === 1 ? "path" : "paths"} in scope` : "Open file scope")
    : "Bring these decisions into a brief for your next change.";
  $("#context-task-action").textContent = activeTask ? "Open task" : "Start a task";
  $("#start-task-card").hidden = Boolean(activeTask);
  $("#active-task-card").hidden = !activeTask;
  $("#task-dot").classList.toggle("on", Boolean(activeTask));
  const target = $("#active-task-card");
  target.replaceChildren();
  if (!activeTask) {
    $("#brief-area").replaceChildren();
    return;
  }
  const card = node("article", "surface");
  const heading = node("div", "task-title");
  heading.append(
    node("h2", "", activeTask.description || "Active task"),
    badge("active"),
  );
  const metadata = node("div", "metadata");
  metadata.append(
    node("span", "", `Task ${taskId().slice(0, 12)}`),
    node(
      "span",
      "",
      `Baseline ${activeTask.baseline_snapshot_id.slice(0, 12)}`,
    ),
  );
  const paths = activeTask.paths;
  const actions = node("div", "actions");
  const prepare = node(
    "button",
    "button primary",
    "Prepare brief",
  );
  prepare.addEventListener("click", () =>
    pending(prepare, async () => {
      const brief = await api(`/tasks/${taskId()}/prepare`, {
        method: "POST",
        body: {},
      });
      renderBrief(brief);
      message("Brief ready to copy or download.", "success");
    }),
  );
  const close = node("button", "button secondary", "Close task");
  close.addEventListener("click", () =>
    pending(close, async () => {
      await api(`/tasks/${taskId()}/close`, { method: "POST" });
      activeTask = null;
      currentBriefs = [];
      renderTask();
      message("Task closed. Find its final review in History & checks.", "success");
    }),
  );
  actions.append(prepare, close);
  card.append(
    heading,
    node(
      "p",
      "",
      paths.length
        ? `Initial scope: ${paths.join(", ")}`
        : "Initial scope is unknown. Project-wide guidance applies; inspect scope as work expands.",
    ),
    metadata,
    actions,
  );
  target.append(card);
  if (currentBriefs.length)
    // Show the latest brief here; server-side review still considers earlier briefs.
    renderBrief(currentBriefs[currentBriefs.length - 1]);
  else
    $("#brief-area").replaceChildren(
      empty(
        "No brief prepared",
        "Choose Prepare brief to collect the decisions for this task.",
      ),
    );
}
function copyBriefButton(brief, textElement) {
  const button = node("button", "button secondary", "Copy brief");
  button.type = "button";
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(brief.text);
      button.textContent = "Copied";
      message("Brief copied. Paste it into your agent.", "success");
    } catch {
      if (!(textElement instanceof HTMLTextAreaElement)) {
        const editor = node("textarea", "mono");
        editor.setAttribute("aria-label", "Brief text to copy");
        editor.readOnly = true;
        editor.rows = 6;
        editor.value = brief.text;
        textElement.replaceWith(editor);
        textElement = editor;
      }
      textElement.focus();
      textElement.select();
      button.textContent = "Brief selected";
      message("Brief selected. Use your browser’s Copy command.");
    }
    setTimeout(() => {
      button.textContent = "Copy brief";
    }, 2000);
  });
  return button;
}

/** Display the retained brief. Copy is a local gesture; only downloads record an export. */
function renderBrief(brief) {
  const card = node("article", "surface");
  const receipt = brief.receipt;
  const bytes = receipt.counters.utf8_bytes;
  const limit = receipt.counters.limit_utf8_bytes;
  const count = receipt.decision_versions.length;
  const decisionCount = count === 1 ? "1 decision" : `${count} decisions`;
  const caption = node(
    "p",
    "brief-caption",
    `${decisionCount} · ${bytes.toLocaleString()} of ${limit.toLocaleString()} bytes`,
  );
  const text = node("pre", "", brief.text);
  const actions = node("div", "actions");
  const exportButton = node("button", "button secondary", "Download Markdown");
  exportButton.addEventListener("click", () =>
    pending(exportButton, async () => {
      const anchor = node("a");
      // A Blob URL downloads the retained text locally; the export API receives its hash.
      const url = URL.createObjectURL(
        new Blob([brief.text], { type: "text/markdown;charset=utf-8" }),
      );
      anchor.href = url;
      anchor.download = `handoff-${brief.brief_id}.md`;
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      // Requesting a browser download and recording an export are separate steps.
      // Neither confirms that the user saved the file or an agent read its contents.
      const rawHash = await crypto.subtle.digest(
        "SHA-256",
        new TextEncoder().encode(brief.text),
      );
      // WebCrypto returns bytes; two hex digits per byte match the server's SHA-256 format.
      const textHash = Array.from(new Uint8Array(rawHash), (value) =>
        value.toString(16).padStart(2, "0"),
      ).join("");
      await api(`/briefs/${brief.brief_id}/export`, {
        method: "POST",
        body: { text_hash: textHash },
      });
      message("Markdown download requested and export recorded.", "success");
    }),
  );
  actions.append(copyBriefButton(brief, text), exportButton);
  card.append(node("h2", "", "Prepared task brief"), caption, actions, text);
  const details = node("details", "receipt-toggle");
  details.append(
    node("summary", "", "Receipt and delivery events"),
    node(
      "pre",
      "",
      JSON.stringify(
        { receipt, delivery_events: brief.deliveries || [] },
        null,
        2,
      ),
    ),
  );
  card.append(details);
  $("#brief-area").replaceChildren(card);
}
// These labels explain recorded findings. Coverage and verification stay on the server.
const reviewGroups = {
  missing_initial_guidance: [
    "Missing initial guidance",
    "These decisions applied at task start and were absent from the initial guidance.",
  ],
  current_guidance_missing: [
    "Missing from current briefs",
    "These decisions apply to changed files and are missing from briefs for this task context.",
  ],
  policy_changed: ["Policy changes"],
  delivery_unconfirmed: [
    "Unconfirmed delivery",
    "HandOff has no agent receipt for these briefs. They may have been shared manually.",
  ],
  verification_unavailable: ["Checks without a current pass"],
  check_failed: ["Failed check runs"],
};

const policyChanges = {
  document_added: "Decision added",
  document_removed: "Decision removed",
  document_changed: "Decision edited or moved",
  capture_policy_changed: "Capture policy changed",
  configuration_changed: "Project configuration changed",
  branch_changed_at_explicit_close: "Task closed on a different branch",
};

function renderFinding(finding, decisions, briefs) {
  const row = node("li", "finding-row");
  const decision = decisions.get(finding.document_sha256);
  // A historical finding can point to an older version of a decision with the same ID.
  if (decision && decision.id === finding.decision_id) {
    const read = node("button", "finding-decision", decision.title);
    read.type = "button";
    read.addEventListener("click", () => showDecision(decision));
    row.append(read);
  } else {
    const title =
      policyChanges[finding.change] ||
      finding.decision_id ||
      finding.check_id ||
      briefs.get(finding.brief_id) ||
      finding.brief_id ||
      finding.message ||
      finding.change ||
      "Recorded finding";
    row.append(node("strong", "", title));
  }
  const path = finding.path || finding.source;
  if (path) row.append(node("code", "finding-path", path));
  if (finding.reason) row.append(node("p", "", finding.reason));
  if (finding.state) row.append(badge(finding.state));
  if (finding.freshness) row.append(badge(finding.freshness));
  return row;
}

function renderReview(review) {
  const target = $("#review-area");
  target.replaceChildren();
  const decisions = new Map(
    workspace.decisions.map((record) => [record.document_sha256, record]),
  );
  const briefs = new Map(
    workspace.briefs.map((brief) => [brief.brief_id, `Brief ${brief.receipt.sequence}`]),
  );
  for (const [category, findings] of Object.entries(review.findings)) {
    if (!findings.length) continue;
    const [title, description] = reviewGroups[category] || [category.replaceAll("_", " ")];
    const group = node("section", "finding-group");
    group.append(node("h2", "", `${title} · ${findings.length}`));
    if (description) group.append(node("p", "", description));
    const list = node("ul", "path-list");
    for (const finding of findings) list.append(renderFinding(finding, decisions, briefs));
    group.append(list);
    target.append(group);
  }

  const paths = review.changed_paths;
  if (!target.childElementCount) {
    const status = paths.length
      ? "No findings for the observed changes."
      : "No captured files have changed since this task started.";
    target.append(empty("No review findings", status));
  }
  if (paths.length) {
    const changed = node("details", "surface diagnostics");
    changed.dataset.evidenceKey = `paths:${review.task_id}`;
    changed.append(node("summary", "", `Changed files · ${paths.length}`));
    const list = node("ul", "path-list");
    for (const path of paths) {
      const item = node("li");
      item.append(node("code", "", path));
      list.append(item);
    }
    changed.append(list);
    target.append(changed);
  }
  target.append(
    detail("Full review record", JSON.stringify(review, null, 2), `record:${review.task_id}`),
  );
}
/** Ignore observation timestamps when deciding whether visible content changed. */
function signature(value) {
  return JSON.stringify(value, (key, item) =>
    ["observed_at", "captured_at"].includes(key) ? undefined : item,
  );
}
/** Keep open evidence panels and reading position across live updates. */
function updateView(key, value, targets, render) {
  const next = signature(value);
  if (renderKeys.get(key) === next) return;
  const opened = new Set();
  for (const target of targets) {
    target.querySelectorAll("details[open]").forEach((detail, i) => {
      opened.add(detail.dataset.evidenceKey || `${target.id}:${i}`);
    });
  }
  const scroll = window.scrollY;
  render();
  for (const target of targets) {
    target.querySelectorAll("details").forEach((detail, i) => {
      if (opened.has(detail.dataset.evidenceKey || `${target.id}:${i}`))
        detail.open = true;
    });
  }
  window.scrollTo({ top: scroll, behavior: "instant" });
  renderKeys.set(key, next);
}
function detail(title, value, key) {
  const result = node("details", "receipt-toggle");
  result.dataset.evidenceKey = key;
  result.append(node("summary", "", title), node("pre", "", value));
  return result;
}
function timeLabel(value) {
  return value ? new Date(value).toLocaleString() : "Not recorded";
}
/** Display a retained run from either CLI or browser, with current freshness. */
function runCard(run) {
  const card = node("article", "surface run-card");
  card.dataset.verdict = run.verdict || run.lifecycle;
  card.dataset.runId = run.run_id;
  const heading = node("div", "run-heading");
  const states = node("div", "brief-states");
  states.append(badge(run.lifecycle), badge(run.verdict || "pending"), badge(run.freshness));
  heading.append(node("h3", "", run.check_id), states);
  card.append(heading);
  card.append(node("p", "run-meta", `${run.run_id} · ${timeLabel(run.finished_at || run.created_at)}`));
  const counts = run.counts;
  if (counts) card.append(node("p", "run-outcomes",
    `${counts.tests_run} tests · ${counts.succeeded} passed · ${counts.failures} failed · ${counts.errors} errors · ${counts.skipped} skipped`));
  if (run.reason) card.append(node("p", "", run.reason));
  if (run.freshness === "historical") card.append(node("p", "stale-indicator",
    "Recorded inputs differ from the current project. The original verdict is unchanged."));
  if (run.freshness === "unknown") card.append(node("p", "stale-indicator",
    "Current applicability could not be established. This is not a current verification pass."));
  if (run.outcomes?.length) {
    const outcomes = node("ul", "path-list");
    for (const outcome of run.outcomes) {
      const item = node("li");
      item.append(badge(outcome.outcome), node("code", "", outcome.test_id));
      outcomes.append(item);
    }
    card.append(outcomes);
  }
  const logs = node("details", "run-log");
  logs.dataset.evidenceKey = `log:${run.run_id}`;
  logs.append(node("summary", "", "Test output and failure details"));
  const output = node("pre", "", logCache.get(run.run_id) || "Load the retained output for this run. No test will be executed.");
  const load = node("button", "button secondary", "Load / refresh output");
  load.type = "button";
  load.addEventListener("click", () => pending(load, async () => {
    const log = await api(`/check-runs/${encodeURIComponent(run.run_id)}/log`);
    const text = log.available
      ? log.text + (log.truncated ? "\n[Output truncated to the display limit.]" : "")
      : "No retained output file is available. The recorded result remains inspectable below.";
    logCache.set(run.run_id, text);
    output.textContent = text;
  }));
  logs.append(load, output);
  card.append(logs, detail("Inspect recorded inputs and full result", JSON.stringify(run, null, 2), `run:${run.run_id}`));
  return card;
}
function renderRunList() {
  const target = $("#run-list");
  const filter = $("#run-status-filter").value;
  const runs = (workspace?.check_runs || []).filter(run => filter === "all" || run.verdict === filter);
  target.replaceChildren();
  if (!runs.length) target.append(empty("No check runs to show", filter === "all"
    ? "Explicitly run a configured check from the CLI or browser. Its result will appear here automatically."
    : "No recorded runs match this result filter."));
  for (const run of runs) target.append(runCard(run));
}
function renderHistory() {
  const tasks = workspace.tasks;
  $("#history-empty").hidden = tasks.length > 0;
  $("#history-records").hidden = tasks.length === 0;
  const select = $("#history-task-select");
  const choices = signature(tasks);
  if (select.dataset.choices !== choices) {
    select.replaceChildren(node("option", "", tasks.length ? "Follow active / latest task" : "No tasks recorded yet"));
    select.firstChild.value = "";
    for (const task of tasks) {
      const option = node("option", "", `${task.state} · ${task.description} · ${task.task_id.slice(-8)}`);
      option.value = task.task_id;
      select.append(option);
    }
    select.dataset.choices = choices;
  }
  if (selectedTaskId && !Array.from(select.options).some(option => option.value === selectedTaskId) && workspace.selected_task) {
    const task = workspace.selected_task;
    const option = node("option", "", `${task.state} · ${task.description}`);
    option.value = task.task_id;
    select.append(option);
  }
  select.value = selectedTaskId;
  const summary = $("#history-summary");
  summary.replaceChildren();
  const runs = workspace.check_runs;
  for (const [label, count] of [
    ["Tasks retained", workspace.history_total ?? tasks.length],
    ["Passed runs", runs.filter(run => run.verdict === "passed").length],
    ["Failed runs", runs.filter(run => run.verdict === "failed").length],
    ["Historical runs", runs.filter(run => run.freshness === "historical").length],
  ]) {
    const metric = node("div", "summary-metric");
    metric.append(node("strong", "", String(count)), node("span", "", label));
    summary.append(metric);
  }
  const target = $("#history-task-detail");
  target.replaceChildren();
  const task = workspace.selected_task;
  if (task) {
    const card = node("article", "surface task-history-summary");
    const heading = node("div", "run-heading");
    heading.append(node("h2", "", task.description), badge(task.state));
    card.append(heading, node("p", "run-meta", task.task_id),
      node("p", "", `Scope: ${task.paths.join(", ") || "Unknown"}`),
      node("p", "", `Started: ${timeLabel(task.created_at)}${task.closed_at ? ` · Closed: ${timeLabel(task.closed_at)}` : ""}`),
      node("p", "run-meta", `Baseline: ${task.baseline_snapshot_id}${task.final_snapshot_id ? ` · Final: ${task.final_snapshot_id}` : ""}`));
    if (workspace.history_total > tasks.length) card.append(node("p", "observation-note", `Showing the most recent ${tasks.length} tasks of ${workspace.history_total}.`));
    if (task.state === "closed") card.append(node("p", "observation-note", "This task is closed. Its final review below is frozen at closure; run cards assess freshness against the current project."));
    if (workspace.review) card.append(detail(task.state === "closed" ? "Inspect saved final review" : "Inspect current task assessment", JSON.stringify(workspace.review, null, 2), `review:${task.task_id}`));
    target.append(card);
  }
  const briefs = $("#history-briefs");
  briefs.replaceChildren(node("h2", "", `Retained guidance · ${workspace.briefs.length}`));
  for (const brief of workspace.briefs) {
    const item = detail(`Brief ${brief.receipt.sequence} · ${brief.receipt.decision_versions.length} selected decisions · ${brief.delivery_state}`,
      brief.text, `brief:${brief.brief_id}`);
    const evidence = { receipt: brief.receipt, delivery_events: brief.deliveries || [] };
    item.append(
      copyBriefButton(brief, item.querySelector("pre")),
      detail("Receipt and delivery events", JSON.stringify(evidence, null, 2), `receipt:${brief.brief_id}`),
    );
    briefs.append(item);
  }
  renderRunList();
}
function renderLiveReview() {
  const selected = workspace.selected_task;
  $("#review-observation").textContent = selected
    ? `${selected.description} · ${selected.state === "closed" ? "Saved final review at closure" : "Live assessment; not a saved review"}`
    : "Start a task to compare changes with its baseline.";
  if (workspace.review) {
    renderReview(workspace.review);
    $(".review-intro").hidden = true;
  } else {
    $("#review-area").replaceChildren();
    $(".review-intro").hidden = false;
  }
  const reviewingActiveTask = Boolean(selected && selected.task_id === activeTask?.task_id);
  $("#refresh-review").hidden = !reviewingActiveTask;
  $("#check-controls").hidden = !reviewingActiveTask;
  const target = $("#check-result");
  target.replaceChildren();
  if (workspace.check_runs.length) {
    target.append(node("h3", "", "Latest recorded check · current freshness"), runCard(workspace.check_runs[0]));
    const history = node("button", "button secondary", "View all runs in History & checks");
    history.addEventListener("click", () => switchTab("history"));
    target.append(history);
  }
}
function renderCheckChoices() {
  const select = $("#check-id");
  const selected = select.value;
  const ids = Object.keys(workspace.configuration?.checks || {}).sort();
  select.replaceChildren(...ids.map((id) => new Option(id, id)));
  if (!ids.length) {
    const label = workspace.configuration ? "No checks configured" : "Configuration unavailable";
    select.add(new Option(label, ""));
  }
  if (ids.includes(selected)) select.value = selected;
  select.disabled = !ids.length;
  $("#check-form button").hidden = !ids.length;
  $("#check-help").hidden = !ids.length;
}

function renderWorkspace(data) {
  workspace = data;
  activeTask = data.active_task;
  if (activeTask?.task_id === data.selected_task?.task_id) currentBriefs = data.briefs;
  const error = $("#live-workspace-error");
  error.hidden = !data.observation_error;
  error.textContent = data.observation_error
    ? `Current inputs could not be fully observed: ${data.observation_error.message || JSON.stringify(data.observation_error)}. Decision cards may show the last successful observation. Retained evidence remains available; current freshness may be unknown.`
    : "";
  localProposals = data.proposals;
  if (!data.observation_error) {
    library = data.decisions;
  }
  updateView("decisions", [library, localProposals], [$("#decisions-list"), $("#proposals-list")], renderDecisions);
  updateView("check-choices", data.configuration?.checks ?? null, [], renderCheckChoices);
  $("#project-name").textContent = data.root.split("/").filter(Boolean).at(-1);
  updateView("task", [activeTask, currentBriefs], [$("#active-task-card"), $("#brief-area")], renderTask);
  const taskSummary = $("#task-run-summary");
  updateView("task-navigation", activeTask, [taskSummary], () => {
    taskSummary.replaceChildren();
    if (activeTask) {
      const evidence = node("button", "button secondary", "Inspect task history and check runs");
      evidence.addEventListener("click", () => {
        selectedTaskId = activeTask.task_id;
        switchTab("history");
        loadWorkspace();
      });
      taskSummary.append(evidence);
    }
  });
  updateView("history", [data.tasks, data.selected_task, data.briefs, data.check_runs, data.review, $("#run-status-filter").value],
    [$("#history-task-detail"), $("#run-list"), $("#history-briefs")], renderHistory);
  // Closed reviews stay fixed, but their links open decisions in the current checkout.
  const decisionVersions = data.decisions.map((record) => [record.path, record.document_sha256]);
  updateView(
    "review",
    [data.selected_task, data.review, data.check_runs, decisionVersions],
    [$("#review-area"), $("#check-result")],
    renderLiveReview,
  );
  if (!$("#auth-panel").hidden) {
    $("#auth-panel").hidden = true;
    showView(false);
  }
  $("#connection").replaceChildren(
    node("span", "small-dot"),
    document.createTextNode("Connected locally"),
  );
  $("#connection").classList.remove("error");
}
/** One read-only request at a time. Background updates never overwrite form drafts. */
async function loadWorkspace() {
  if (!credential) {
    $("#auth-panel").hidden = false;
    $("#connection").textContent = "Local session required";
    return;
  }
  if (refreshPromise) {
    refreshQueued = true;
    return refreshPromise;
  }
  const selection = selectedTaskId;
  refreshPromise = (async () => {
    try {
      const query = selection ? `?task_id=${encodeURIComponent(selection)}` : "";
      const data = await api(`/workspace${query}`);
      if (selection !== selectedTaskId) { refreshQueued = true; return; }
      // Keep the current-task brief visible even while viewing a different closed task.
      if (data.active_task && data.active_task.task_id !== data.selected_task?.task_id) {
        currentBriefs = await api(`/tasks/${data.active_task.task_id}/briefs`);
      }
      if (!data.active_task) currentBriefs = [];
      renderWorkspace(data);
      $("#sync-status").textContent = `${$("#auto-refresh").checked ? "Live" : "Paused"} · updated ${new Date().toLocaleTimeString()}`;
      if (!diagnostic) {
        diagnostic = await api("/doctor");
        $("#doctor-output").textContent = JSON.stringify(diagnostic, null, 2);
      }
    } catch (error) {
      $("#sync-status").textContent = "Updates unavailable · showing last loaded evidence";
      $("#connection").classList.add("error");
      $("#live-workspace-error").hidden = false;
      $("#live-workspace-error").textContent = error.message;
      // A deleted selected task must not permanently block access to other history.
      if (selection && error.message.includes("Unknown task")) selectedTaskId = "";
    }
  })();
  try { await refreshPromise; }
  finally {
    refreshPromise = null;
    if (refreshQueued) { refreshQueued = false; loadWorkspace(); }
    scheduleRefresh();
  }
}
function scheduleRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => {
    // Focused editors/selects and dialogs retain typed data and interaction state.
    if (!document.hidden && $("#auto-refresh").checked && !actionsInProgress &&
        !document.querySelector("dialog[open]") &&
        !(document.hasFocus() && document.activeElement?.matches("textarea, input:not([type=checkbox]):not([type=radio])"))) loadWorkspace();
    else scheduleRefresh();
  }, 3000);
}
// User gestures invoke mutations explicitly. Tab navigation never starts a
// verifier or takes an authoritative project review capture.
// IDs and data-tab values below are the wiring points declared in index.html.
for (const button of document.querySelectorAll("[data-tab], [data-go]")) {
  button.addEventListener("click", () => {
    switchTab(button.dataset.tab || button.dataset.go);
  });
}
$(".skip-link").addEventListener("click", (event) => {
  event.preventDefault();
  $("#main").focus();
});
window.addEventListener("popstate", () => showView());
showView(false);
$("#home-button").addEventListener("click", () => switchTab("decisions"));
document
  .querySelectorAll(".close-dialog")
  .forEach((button) =>
    button.addEventListener("click", () => button.closest("dialog").close()),
  );
$("#decision-search").addEventListener("input", renderDecisions);
$("#decision-filter").addEventListener("change", renderDecisions);
$("#refresh-workspace").addEventListener("click", (event) =>
  pending(event.currentTarget, loadWorkspace, false),
);
$("#auto-refresh").addEventListener("change", () => {
  $("#sync-status").textContent = $("#auto-refresh").checked ? "Live updates enabled" : "Live updates paused";
  if ($("#auto-refresh").checked) loadWorkspace();
});
$("#history-task-select").addEventListener("change", (event) => {
  selectedTaskId = event.target.value;
  loadWorkspace();
});
$("#run-status-filter").addEventListener("change", renderRunList);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && $("#auto-refresh").checked && !actionsInProgress) loadWorkspace();
});
window.addEventListener("focus", () => {
  if ($("#auto-refresh").checked && !actionsInProgress) loadWorkspace();
});
$("#auth-form").addEventListener("submit", (event) => {
  event.preventDefault();
  credential = $("#session-token").value.trim();
  $("#session-token").value = "";
  pending(event.submitter, loadWorkspace, false);
});
const proposalContent = $("#proposal-content");
const proposalTemplate = $("#proposal-template");
proposalTemplate.addEventListener("click", () => {
  if (proposalContent.value) return;
  proposalContent.value = proposalContent.placeholder + "\n";
  proposalTemplate.disabled = true;
  proposalContent.focus();
  proposalContent.setSelectionRange(0, 0);
});
proposalContent.addEventListener("input", () => {
  proposalTemplate.disabled = Boolean(proposalContent.value);
});

$("#new-proposal").addEventListener("click", () => {
  $("#proposal-notice").hidden = true;
  $("#proposal-form").hidden = false;
  $("#proposal-result").replaceChildren();
  $("#proposal-dialog").showModal();
});
$("#start-task-form").addEventListener("submit", (event) => {
  event.preventDefault();
  pending(event.submitter, async () => {
    selectedTaskId = "";
    const paths = $("#task-paths")
      .value.split("\n")
      .map((value) => value.trim())
      .filter(Boolean);
    activeTask = await api("/tasks", {
      method: "POST",
      repeatSafe: true,
      body: { description: $("#task-description").value.trim(), paths },
    });
    currentBriefs = [];
    $("#start-task-form").reset();
    renderTask();
    message("Task started. Prepare a brief for your agent.", "success");
  });
});
$("#refresh-review").addEventListener("click", (event) =>
  pending(event.currentTarget, async () => {
    if (!activeTask || activeTask.task_id !== workspace?.selected_task?.task_id)
      throw new Error("Select the active task to capture a change review.");
    renderReview(await api(`/tasks/${taskId()}/review`, { method: "POST" }));
    $(".review-intro").hidden = true;
    message("");
  }),
);
$("#refresh-doctor").addEventListener("click", (event) =>
  pending(event.currentTarget, async () => {
    diagnostic = await api("/doctor");
    $("#doctor-output").textContent = JSON.stringify(diagnostic, null, 2);
    message("Local diagnostics refreshed.", "success");
  }),
);
$("#proposal-form").addEventListener("submit", (event) => {
  event.preventDefault();
  pending(event.submitter, async () => {
    const candidate = proposalContent.value;
    const proposal = await api("/proposals", {
      method: "POST",
      body: { candidate, source_refs: [] },
    });
    if (proposalContent.value === candidate) {
      proposalContent.value = "";
      proposalTemplate.disabled = false;
    }
    message("");
    showProposal(proposal);
  });
});
/** Show a saved local draft; only its explicit Publish action writes the repository. */
function showProposal(proposal) {
  $("#proposal-notice").hidden = true;
  $("#proposal-form").hidden = true;
  const target = $("#proposal-result"),
    card = node("div", "proposal-actions");
  card.append(
    node("h2", "", "Local proposal saved"),
    node(
      "p",
      "",
      "Publishing writes this proposed document into your checkout. Normal repository review determines acceptance.",
    ),
    node("pre", "", proposal.candidate),
  );
  const publish = node("button", "button primary", "Publish proposed document");
  publish.addEventListener("click", () =>
    pending(publish, async () => {
      const result = await api(`/proposals/${proposal.proposal_id}/publish`, {
        method: "POST",
        body: { expected_hash: null },
        repeatSafe: true,
      });
      message("");
      card.replaceChildren(
        node("h2", "", "Published into your working tree"),
        node("pre", "", JSON.stringify(result, null, 2)),
      );
    }),
  );
  card.append(publish);
  target.replaceChildren(card);
}
$("#check-form").addEventListener("submit", (event) => {
  event.preventDefault();
  pending(event.submitter, async () => {
    if (!activeTask || activeTask.task_id !== workspace?.selected_task?.task_id)
      throw new Error("Select the active task to run a captured check.");
    // The server creates a queued run and starts background execution. Preserve
    // request identity across retries rather than reserving another run accidentally.
    let run = await api(`/tasks/${taskId()}/checks`, {
      method: "POST",
      repeatSafe: true,
      body: { check_id: $("#check-id").value.trim() },
    });
    const target = $("#check-result");
    function show() {
      target.replaceChildren(runCard(run));
    }
    show();
    // Follow this execution to completion. Workspace observations subsequently
    // reassess freshness without rerunning the check.
    while (["queued", "running"].includes(run.lifecycle)) {
      // Poll at a modest fixed interval while pending, not after every filesystem edit.
      await new Promise((resolve) => setTimeout(resolve, 1500));
      run = await api(`/check-runs/${run.run_id}`);
      show();
    }
    message(
      "Check complete. Its outcome and current input freshness are shown separately.",
      "success",
    );
  });
});
// Initial loading and live observations never start work or retain evidence.
loadWorkspace();
