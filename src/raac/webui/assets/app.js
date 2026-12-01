"use strict";
// RAAC Studio: pre_executor -> Requirement Analyzer -> MAS. Không thư viện ngoài; mọi chuỗi từ server đi qua
// textContent hoặc esc() trước khi vào DOM.

const STEPS = [
  { key: "clarify", flow: "clarify", name: "Yêu cầu & làm rõ", role: "Clarifier" },
  { key: "business_analyst", flow: "business_analyst", name: "Đặc tả nghiệp vụ", role: "Business Analyst" },
  { key: "solution_architect", flow: "solution_architect", name: "Kiến trúc giải pháp", role: "Solution Architect" },
  { key: "project_manager", flow: "project_manager", name: "Kế hoạch task", role: "Project Manager" },
  { key: "tasks", flow: null, name: "Task → RA → MAS", role: "Requirement Analyzer + MAS" },
];
const STATE_LABEL = { missing: "chưa có", draft: "bản nháp", approved: "đã duyệt", stale: "sửa sau khi duyệt" };
const STATUS_LABEL = { clear: "rõ", partial: "một phần", missing: "thiếu", not_applicable: "không áp dụng",
  deferred: "để sau", resolved: "đã giải quyết", outstanding: "còn thiếu" };
const AXIS_LABEL = { complexity: "Complexity (C)", testability: "Testability (T)", security: "Security (S)",
  architecture_impact: "Architecture impact (A)" };

const app = { graphRun: null, graphSnap: null, resumeNote: "", overview: null, step: "clarify", job: null, jobLines: 0, jobHidden: false, selectedTask: null,
  taskTab: "requirement", runOptions: { approve: "ask", force: false, gate: true, topology: "chain" } };

// ---------------------------------------------------------------- tiện ích
function h(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "html") node.innerHTML = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}
const esc = (text) => String(text ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n) => (n || 0).toLocaleString("vi-VN");
const tokens = (u) => (u && (u.prompt_tokens || u.completion_tokens)) ? `${fmt(u.prompt_tokens)} vào / ${fmt(u.completion_tokens)} ra` : "0";

function toast(text, ms = 3500) {
  const el = document.getElementById("toast");
  el.textContent = text; el.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => { el.hidden = true; }, ms);
}

async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const data = await response.json().catch(() => ({ error: `HTTP ${response.status}` }));
  if (!response.ok || (data && data.error)) throw new Error((data && data.error) || `HTTP ${response.status}`);
  return data;
}
async function act(fn) {
  try { return await fn(); } catch (error) { toast(error.message, 6000); return null; }
}

// Markdown tối giản cho ba_spec.md / solution_architecture.md / tasks.md / requirement.md.
function inline(text) {
  return esc(text).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>");
}
function markdown(source) {
  const lines = String(source || "").replace(/\r/g, "").split("\n");
  const out = []; let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (/^```/.test(line)) {
      const block = []; i++;
      while (i < lines.length && !/^```/.test(lines[i])) block.push(lines[i++]);
      out.push(`<pre><code>${esc(block.join("\n"))}</code></pre>`); i++; continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) { out.push(`<h${heading[1].length}>${inline(heading[2])}</h${heading[1].length}>`); i++; continue; }
    if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
      const cells = (row) => row.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const head = cells(line); i += 2; const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(cells(lines[i++]));
      out.push(`<table><thead><tr>${head.map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>${
        rows.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table>`);
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        const depth = lines[i].match(/^\s*/)[0].length;
        items.push(`<li${depth >= 2 ? ' style="margin-left:18px"' : ""}>${inline(lines[i].replace(/^\s*[-*]\s+/, ""))}</li>`); i++;
      }
      out.push(`<ul>${items.join("")}</ul>`); continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) items.push(`<li>${inline(lines[i++].replace(/^\s*\d+\.\s+/, ""))}</li>`);
      out.push(`<ol>${items.join("")}</ol>`); continue;
    }
    if (/^<!--/.test(line.trim())) { while (i < lines.length && !/-->/.test(lines[i])) i++; i++; continue; }
    if (!line.trim()) { i++; continue; }
    const para = [];
    while (i < lines.length && lines[i].trim() && !/^(#{1,6}\s|```|\s*[-*]\s|\s*\d+\.\s|\s*\|)/.test(lines[i])) para.push(lines[i++]);
    out.push(`<p>${inline(para.join(" "))}</p>`);
  }
  return out.join("\n");
}
const badge = (text, kind = "") => h("span", { class: `badge ${kind}` }, text);
const stateBadge = (state) => badge(STATE_LABEL[state] || state, state);

// ---------------------------------------------------------------- khung: workspace, token, các bước
async function refreshOverview() {
  const data = await act(() => api("/api/overview"));
  if (!data) return;
  app.overview = data;
  const input = document.getElementById("workspace-input");
  if (document.activeElement !== input && data.workspace) input.value = data.workspace;
  const t = document.getElementById("tokens");
  t.replaceChildren();
  if (data.workspace) {
    const macro = { ...data.usage_total };
    t.append(h("span", {}, "Tầng Macro + RA: ", h("b", {}, tokens(macro))),
             h("span", {}, "MAS: ", h("b", {}, tokens(data.micro_usage))));
  }
  updateModelsButton(data.models);
  renderSteps();
  if (data.job && (!app.job || app.job.id !== data.job.id)) {
    app.job = data.job; app.jobLines = 0;
    // Việc đang chạy (vd. mở lại trang giữa chừng) thì hiện panel và theo dõi; việc đã xong thì để ẩn.
    if (data.job.status === "running") { app.jobHidden = false; pollJob(); } else { app.jobHidden = true; }
  }
}

function stepState(key) {
  const o = app.overview;
  if (!o || !o.workspace) return { state: "missing", sub: "" };
  if (key === "tasks") {
    const sub = o.task_count ? `${o.task_count} task · ${o.profiles_count} đã chấm · ${o.micro_passed} passed` : "chờ kế hoạch";
    return { state: o.task_count && o.micro_passed === o.task_count ? "approved" : (o.micro_passed ? "draft" : "missing"), sub };
  }
  const f = o.flows[key];
  const extra = f.usage ? ` · ${fmt(f.usage.prompt_tokens + f.usage.completion_tokens)} token` : "";
  return { state: f.state, sub: (STATE_LABEL[f.state] || f.state) + (f.feedback ? ` · ${f.feedback} góp ý` : "") + extra };
}

function renderSteps() {
  const nav = document.getElementById("steps");
  nav.replaceChildren(...STEPS.map((step, index) => {
    const { state, sub } = stepState(step.key);
    const cls = { approved: "done", draft: "draft", stale: "stale" }[state] || "";
    return h("button", { class: `step ${cls} ${app.step === step.key ? "active" : ""}`, type: "button",
      onclick: () => { app.step = step.key; renderSteps(); renderView(); } },
      h("span", { class: "dot" }, state === "approved" ? "✓" : String(index + 1)),
      h("span", {}, h("div", { class: "name" }, step.name), h("div", { class: "sub" }, sub || step.role)));
  }));
}

async function renderView() {
  const view = document.getElementById("view");
  if (!app.overview || !app.overview.workspace) {
    view.replaceChildren(h("div", { class: "empty" }, h("h1", {}, "Chọn workspace"),
      h("p", {}, "Nhập đường dẫn repo dự án ở thanh trên rồi bấm Mở. Một workspace là một dự án: yêu cầu, đặc tả, kiến trúc, task và kết quả MAS đều nằm trong .raac/ của nó.")));
    return;
  }
  const renderers = { clarify: renderClarify, tasks: renderTasks };
  await (renderers[app.step] || renderDocument)(view, STEPS.find((s) => s.key === app.step));
}

// ---------------------------------------------------------------- bước 1: yêu cầu và làm rõ
async function renderClarify(view) {
  const o = app.overview;
  if (!o.request) {
    const area = h("textarea", { placeholder: "Mô tả phần mềm cần làm (yêu cầu thô hoặc dán cả một bản spec)…", rows: 10 });
    view.replaceChildren(h("h1", {}, "Yêu cầu"),
      h("p", { class: "lead" }, "Bước đầu tiên: nhập yêu cầu. Clarifier sẽ hỏi lại theo 10 nhóm độ phủ cho tới khi đủ rõ."),
      h("div", { class: "card" }, area, h("div", { class: "row", style: "margin-top:10px" },
        h("button", { onclick: () => act(async () => {
          await api("/api/request", { text: area.value }); await refreshOverview();
          await startJob("/api/flow/run", { flow: "clarify" });
        }) }, "Lưu yêu cầu và bắt đầu làm rõ"))));
    return;
  }
  const data = await act(() => api("/api/clarify"));
  if (!data) return;
  const parts = [h("h1", {}, "Yêu cầu & làm rõ"),
    h("p", { class: "lead" }, "Clarifier hỏi theo vòng; trả lời xong thì agent hỏi tiếp hoặc tự chốt khi đủ."),
    h("div", { class: "card" }, h("h2", {}, "Yêu cầu"), h("div", { class: "md", html: markdown(o.request) }))];
  const running = isRunning();
  if (!data.rounds.length) {
    parts.push(h("div", { class: "card row" }, h("span", { class: "muted" }, "Chưa có vòng hỏi nào."), h("span", { class: "spacer" }),
      h("button", { disabled: running, onclick: () => startJob("/api/flow/run", { flow: "clarify" }) }, "Bắt đầu làm rõ")));
  } else if (data.state !== "approved") {
    parts.push(clarifyRound(data, data.rounds[data.rounds.length - 1], data.rounds.length, running));
  } else {
    parts.push(h("div", { class: "card" }, h("div", { class: "row" }, h("h2", { style: "margin:0" }, "Đã chốt làm rõ"), stateBadge("approved"),
      h("span", { class: "spacer" }), h("button", { onclick: () => go("business_analyst") }, "Tiếp: Business Analyst →")),
      coverageChips(data.coverage || [], data.categories)));
  }
  parts.push(answeredHistory(data));
  view.replaceChildren(...parts.filter(Boolean));
}

function coverageChips(coverage, categories) {
  return h("div", { class: "coverage", style: "margin-top:10px" }, coverage.map((item) => {
    const kind = { clear: "approved", resolved: "approved", partial: "draft", missing: "stale", outstanding: "stale" }[item.status] || "";
    return h("span", { class: `badge ${kind}`, title: item.note || "" }, `${categories[item.category] || item.category}: ${STATUS_LABEL[item.status] || item.status}`);
  }));
}

function clarifyRound(data, round, number, running) {
  const form = h("form", { onsubmit: (event) => event.preventDefault() });
  const readers = [];
  for (const q of round.questions) {
    const current = data.answers[q.id] ?? q.default_answer ?? "";
    const block = h("div", { class: "question" }, h("div", { class: "q" }, `${q.id}. ${q.text}`),
      q.why ? h("div", { class: "why" }, q.why) : null);
    if (q.options && q.options.length) {
      const name = `q-${q.id}`;
      const other = h("input", { type: "text", placeholder: "Câu trả lời khác…", style: "width:100%;margin-top:4px" });
      const known = q.options.includes(current);
      if (!known && current) other.value = current;
      q.options.forEach((option) => {
        block.append(h("label", { class: "option" }, h("input", { type: "radio", name, value: option, checked: known ? option === current : option === q.default_answer && !current }),
          h("span", {}, option, option === q.default_answer ? h("span", { class: "rec" }, "khuyến nghị") : null)));
      });
      block.append(h("label", { class: "option" }, h("input", { type: "radio", name, value: "__other", checked: !known && !!current }), other));
      readers.push(() => { const picked = form.querySelector(`input[name="${name}"]:checked`);
        return [q.id, picked && picked.value === "__other" ? other.value : (picked ? picked.value : "")]; });
    } else {
      const input = h("textarea", { rows: 2 }); input.value = current;
      block.append(input); readers.push(() => [q.id, input.value]);
    }
    form.append(block);
  }
  const collect = () => Object.fromEntries(readers.map((read) => read()));
  return h("div", { class: "card" },
    h("div", { class: "row" }, h("h2", { style: "margin:0" }, `Vòng ${number}`), badge(`${round.questions.length} câu hỏi`, "accent")),
    round.summary ? h("p", { class: "muted" }, round.summary) : null,
    coverageChips((round.coverage || []).filter((c) => ["partial", "missing"].includes(c.status)), data.categories),
    form,
    h("div", { class: "row", style: "margin-top:12px" },
      h("button", { disabled: running, onclick: () => act(async () => {
        await api("/api/clarify/answers", { answers: collect() });
        await startJob("/api/flow/run", { flow: "clarify" });
      }) }, "Gửi câu trả lời và hỏi tiếp"),
      h("button", { class: "ghost", disabled: running, onclick: () => act(async () => {
        await api("/api/clarify/answers", { answers: collect() }); toast("Đã lưu câu trả lời");
      }) }, "Lưu nháp"),
      h("span", { class: "spacer" }),
      h("button", { class: "ghost", disabled: running, title: "Câu chưa trả lời dùng phương án khuyến nghị, rồi chốt",
        onclick: () => startJob("/api/flow/run", { flow: "clarify", auto_assume: true }) }, "Dùng khuyến nghị và chốt")));
}

function answeredHistory(data) {
  const all = data.rounds.flatMap((round, index) => round.questions.map((q) => ({ ...q, round: index + 1 })));
  if (!all.length) return null;
  return h("details", { class: "card" }, h("summary", {}, `Toàn bộ câu hỏi và trả lời (${all.length})`),
    h("div", { class: "md" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Vòng"), h("th", {}, "Câu hỏi"), h("th", {}, "Trả lời"))),
      h("tbody", {}, all.map((q) => h("tr", {}, h("td", {}, q.round), h("td", {}, `${q.id}. ${q.text}`), h("td", {}, data.answers[q.id] ?? q.default_answer ?? "")))))));
}

// ---------------------------------------------------------------- bước 2-4: bản nháp, góp ý, duyệt
async function renderDocument(view, step) {
  const data = await act(() => api(`/api/doc?flow=${step.flow}`));
  if (!data) return;
  const running = isRunning();
  const index = STEPS.indexOf(step);
  const next = STEPS[index + 1];
  const head = h("div", { class: "row" }, h("h1", { style: "margin:0" }, step.name), stateBadge(data.state), h("span", { class: "spacer" }));
  const parts = [head, h("p", { class: "lead" }, `${step.role} viết bản nháp; bạn góp ý để agent sửa, vừa ý thì Approve.`)];
  if (data.state === "missing") {
    parts.push(h("div", { class: "card row" },
      h("span", { class: data.runnable ? "" : "muted" }, data.runnable ? "Chưa có bản nháp." : "Cần duyệt các bước trước."),
      h("span", { class: "spacer" }),
      h("button", { disabled: running || !data.runnable, onclick: () => startJob("/api/flow/run", { flow: step.flow }) }, `Chạy ${step.role}`)));
    view.replaceChildren(...parts.filter(Boolean)); return;
  }
  if (data.state === "approved") {
    head.append(h("button", { onclick: () => go(next.key) }, `Tiếp: ${next.name} →`));
  } else {
    head.append(h("button", { class: "ok", disabled: running, onclick: () => act(async () => {
      await api("/api/flow/approve", { flow: step.flow }); toast("Đã duyệt"); await refreshOverview(); renderView();
    }) }, "Approve"));
  }
  const note = h("textarea", { placeholder: "Góp ý cho agent (ví dụ: bỏ thanh toán COD, dùng Spring Boot cho backend)…", rows: 3 });
  parts.push(h("div", { class: "card" }, h("h2", {}, data.state === "approved" ? "Góp ý (sẽ mở lại bản nháp, phải duyệt lại)" : "Góp ý"), note,
    h("div", { class: "row", style: "margin-top:8px" },
      h("button", { disabled: running, onclick: () => startJob("/api/flow/run", { flow: step.flow, note: note.value }) }, "Gửi góp ý"),
      data.feedback.length ? h("span", { class: "muted" }, `${data.feedback.length} góp ý trước`) : null)));
  if (data.feedback.length) {
    parts.push(h("details", { class: "card" }, h("summary", {}, "Các góp ý đã gửi"),
      h("ol", {}, data.feedback.map((item) => h("li", {}, item)))));
  }
  parts.push(h("div", { class: "card md", html: markdown(data.markdown) }));
  view.replaceChildren(...parts.filter(Boolean));
}

// ---------------------------------------------------------------- bước 5: task, Requirement Analyzer, MAS
const scoreCell = (value) => value ? h("span", { class: `score s${value}` }, value) : h("span", { class: "muted" }, "·");

async function renderTasks(view) {
  const data = await act(() => api("/api/tasks"));
  if (!data) return;
  if (!data.tasks.length) {
    view.replaceChildren(h("h1", {}, "Task → RA → MAS"), h("div", { class: "card empty" }, "Chưa có tasks.json: chạy và duyệt bước Kế hoạch task trước."));
    return;
  }
  const running = isRunning();
  const opts = app.runOptions;
  const allLevel = h("select", { class: "small", title: "Level cho cả chuỗi" }, data.levels.map((l) => h("option", { value: l, selected: l === "auto" }, l)));
  const optionBar = h("div", { class: "options" },
    h("label", {}, h("input", { type: "checkbox", checked: opts.approve === "all", onchange: (e) => { opts.approve = e.target.checked ? "all" : "ask"; } }), " Tự duyệt mọi lệnh của agent"),
    h("label", {}, h("input", { type: "checkbox", checked: opts.gate, onchange: (e) => { opts.gate = e.target.checked; } }), " Task Gate (chạy ", h("code", {}, data.test_command || "test_command"), ")"),
    h("label", {}, h("input", { type: "checkbox", checked: opts.force, onchange: (e) => { opts.force = e.target.checked; } }), " Cho chạy khi task phụ thuộc chưa passed"),
    h("label", { title: "Harness cắt bớt kết quả tool cũ và nội dung file đã đọc để giảm token mỗi lượt gọi. Tắt: model giữ đủ ngữ cảnh, không phải đọc lại file (mặc định theo configs/harness.yaml)." },
      h("input", { type: "checkbox", checked: opts.context ?? data.context_compaction,
        onchange: (e) => { opts.context = e.target.checked; } }), " Cắt bớt context (compaction)"),
    h("label", { title: "Topology khi task chạy L3 (chọn tay hoặc Controller chọn L3)" }, "Topology L3 ",
      h("select", { class: "small", onchange: (e) => { opts.topology = e.target.value; } },
        [["chain", "chain"], ["chain_review_loop", "chain_review_loop"], ["star", "star (Hub LLM)"]].map(([v, label]) =>
          h("option", { value: v, selected: opts.topology === v }, label)))),
    h("span", { class: "spacer" }),
    allLevel,
    h("button", { disabled: running, title: "Chạy lần lượt mọi task chưa passed theo thứ tự ở level đã chọn, dừng ở task đầu tiên fail",
      onclick: () => startJob("/api/micro/run", { level: allLevel.value, ...opts }) }, "Chạy cả chuỗi"));
  const rows = data.tasks.map((task) => {
    const micro = task.micro || {};
    const level = h("select", { class: "small", onclick: (e) => e.stopPropagation() },
      data.levels.map((l) => h("option", { value: l, selected: (micro.level || "auto") === l }, l)));
    return h("tr", { class: app.selectedTask === task.id ? "sel" : "", onclick: () => { app.selectedTask = task.id; app.scrollToDetail = true; renderView(); } },
      h("td", {}, h("b", {}, task.id)),
      h("td", {}, task.title, h("div", { class: "muted", style: "font-size:12px" }, [task.kind, task.depends_on.length ? `sau ${task.depends_on.join(", ")}` : ""].filter(Boolean).join(" · "))),
      ...[0, 1, 2, 3].map((i) => h("td", {}, scoreCell(task.profile && task.profile[i]))),
      h("td", {}, task.stale ? badge("cũ", "stale") : null),
      h("td", { title: micro.error || "" }, micro.status && micro.status !== "pending" ? badge(`${micro.status} · ${micro.level}`, micro.status) : badge("chưa chạy")),
      h("td", { onclick: (e) => e.stopPropagation() }, h("div", { class: "row", style: "flex-wrap:nowrap" },
        h("button", { class: "ghost small", disabled: running, onclick: () => startJob("/api/ra/analyze", { task: task.id }) }, task.profile ? "Chấm lại" : "Chấm"),
        micro.gate_retry ? h("button", { class: "ghost small", disabled: running, title: "MAS đã PASS, chỉ Task Gate fail: chạy lại riêng Task Gate",
          onclick: () => startJob("/api/orch/gate", { task: task.id, approve: opts.approve }) }, "Chạy lại Gate") : null,
        level,
        h("button", { class: "small", disabled: running, onclick: () => startJob("/api/micro/run", { task: task.id, level: level.value, ...opts }) }, "Chạy MAS"))));
  });
  const detail = app.selectedTask ? await taskDetail(app.selectedTask) : null;
  const snap = app.graphRun ? await api(`/api/mas_live?run_id=${encodeURIComponent(app.graphRun)}`).catch(() => null) : null;
  const toolchain = await api("/api/toolchain").catch(() => null);
  const envStatus = await api("/api/env").catch(() => null);
  const parts = [h("h1", {}, "Task → Requirement Analyzer → MAS"),
    h("p", { class: "lead" }, data.summary),
    h("div", { class: "card" }, optionBar),
    envStatus && Object.keys(envStatus.required).length ? envCard(envStatus) : null,
    toolchain ? toolchainCard(toolchain) : null,
    snap ? graphCard(snap, { live: isRunning() }) : null,
    detail,
    h("div", { class: "card", style: "overflow-x:auto" }, h("table", { class: "tasks" },
      h("thead", {}, h("tr", {}, h("th", {}, "ID"), h("th", {}, "Task"), h("th", { title: "Complexity" }, "C"), h("th", { title: "Testability (cao = khó kiểm)" }, "T"),
        h("th", { title: "Security" }, "S"), h("th", { title: "Architecture impact" }, "A"), h("th", {}, ""), h("th", {}, "MAS"), h("th", {}, ""))),
      h("tbody", {}, rows)))];
  view.replaceChildren(...parts.filter(Boolean));
  if (snap && app.handoffAgent && snap.nodes.some((n) => n.agent === app.handoffAgent)) openHandoff(snap.run_id, app.handoffAgent, app.handoffRole);
  if (detail && app.scrollToDetail) { detail.scrollIntoView({ block: "start" }); app.scrollToDetail = false; }
}

async function taskDetail(taskId) {
  const data = await act(() => api(`/api/task?id=${encodeURIComponent(taskId)}`));
  if (!data) return null;
  const tabs = [["requirement", "Requirement gửi MAS"], ["profile", "Requirement Profile"], ["runs", `Lần chạy (${data.progress ? data.progress.attempts.length : 0})`]];
  const body = { requirement: () => h("div", {},
      h("p", { class: "muted" }, data.requirement_sent ? "Bản đã gửi ở lần chạy gần nhất." : "Bản xem trước (chưa chạy): dựng từ task + context_slice, chưa có bàn giao của task trước."),
      h("div", { class: "md", html: markdown(data.requirement) })),
    profile: () => profileView(data), runs: () => runsView(data) }[app.taskTab]();
  return h("div", { class: "card" },
    h("div", { class: "row" }, h("h2", { style: "margin:0" }, `${data.task.id}: ${data.task.title}`), badge(data.task.kind, "accent"),
      h("span", { class: "spacer" }), h("button", { class: "ghost small", onclick: () => { app.selectedTask = null; renderView(); } }, "Đóng")),
    h("div", { class: "md", html: markdown(data.task.goal) }),
    h("div", { class: "tabs" }, tabs.map(([key, label]) => h("button", { class: `tab ${app.taskTab === key ? "active" : ""}`, onclick: () => { app.taskTab = key; renderView(); } }, label))),
    body);
}

function profileView(data) {
  const p = data.profile;
  if (!p) return h("div", { class: "empty" }, "Chưa chấm. Bấm “Chấm” ở bảng task để Requirement Analyzer chấm C/T/S/A.");
  return h("div", {},
    h("p", {}, p.summary),
    data.axes.map((axis) => h("div", { class: "attempt" },
      h("div", { class: "row" }, scoreCell(p[axis].score), h("b", {}, AXIS_LABEL[axis] || axis),
        h("span", { class: "muted" }, `tin cậy ${p[axis].confidence}`), h("span", { class: "spacer" }),
        h("span", { class: "coverage" }, p[axis].factors.map((f) => badge(f)))),
      h("div", { class: "md", html: markdown(p[axis].evidence) }))),
    h("p", { class: "muted" }, `Đã đọc trong kiến trúc: ${(p.architecture_sections_read || []).join(" · ") || "(không)"}`),
    p.checks && p.checks.length ? h("p", {}, badge("cần xem lại", "draft"), " ", p.checks.join("; ")) : null,
    h("p", { class: "muted" }, `Rubric ${p.rubric_version} · ${p.analyzed_at} · run ${p.run_id}`));
}

function runsView(data) {
  const attempts = data.progress ? [...data.progress.attempts].reverse() : [];
  if (!attempts.length) return h("div", { class: "empty" }, "Chưa chạy qua MAS.");
  return h("div", {}, attempts.map((a) => {
    const gate = a.gate || {};
    const passed = a.verdict === "PASS" && (gate.skipped || gate.passed);
    return h("div", { class: "attempt" },
      h("div", { class: "row" }, badge(passed ? "passed" : "failed", passed ? "passed" : "failed"), h("b", {}, a.level),
        h("span", { class: "muted" }, `verdict ${a.verdict ?? "-"} · ${a.status ?? ""}${a.stop_reason ? " · " + a.stop_reason : ""} · ${tokens(a.usage)}`),
        h("span", { class: "spacer" }),
        a.run_id ? h("button", { class: "ghost small", onclick: () => { app.graphRun = a.run_id; renderView(); window.scrollTo(0, 0); } }, "Xem graph") : null,
        a.run_id ? h("button", { class: "ghost small", onclick: () => openTrace(a.run_id) }, "Xem trace MAS") : null),
      h("div", { class: "muted", style: "font-size:12.5px;margin-top:4px" }, `${a.started_at} → ${a.finished_at} · ${a.files_changed.length} file đã đổi`),
      a.files_changed.length ? h("details", {}, h("summary", {}, "File đã đổi"), h("ul", {}, a.files_changed.map((f) => h("li", {}, h("code", {}, f))))) : null,
      h("div", { style: "margin-top:6px" }, "Task Gate: ", gate.skipped ? h("span", { class: "muted" }, `bỏ qua (${gate.skipped})`)
        : h("span", {}, h("code", {}, gate.command), ` → mã ${gate.exit_code}`)),
      gate.output_tail ? h("details", {}, h("summary", {}, "Output test"), h("div", { class: "output" }, gate.output_tail)) : null);
  }));
}

// ---------------------------------------------------------------- graph MAS trực tiếp
const NODE_STATUS = { idle: "chờ", running: "đang chạy", done: "xong", skipped: "bỏ qua", failed: "lỗi" };
const RUN_STATUS = { running: "đang chạy", completed: "xong", failed: "lỗi", cancelled: "đã dừng", aborted: "dừng giữa chừng" };
const SVG = "http://www.w3.org/2000/svg";
function s(tag, attrs = {}, text) {
  const node = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  if (text !== undefined) node.textContent = text;
  return node;
}
const kTokens = (n) => n >= 1e6 ? `${(n / 1e6).toFixed(2)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(n || 0);

function graphSvg(snap) {
  const W = 124, H = 90, GAP = 22, TOP = 64, PAD = 10;
  const index = Object.fromEntries(snap.nodes.map((n, i) => [n.id, i]));
  const x = (i) => PAD + i * (W + GAP);
  const width = PAD * 2 + snap.nodes.length * W + (snap.nodes.length - 1) * GAP;
  const height = TOP + H + 64;
  const svg = s("svg", { viewBox: `0 0 ${width} ${height}`, style: `width:100%;max-width:${width}px;min-width:${Math.round(width * 0.7)}px;height:auto`, class: "graph", role: "img",
    "aria-label": `Graph MAS ${snap.topology}` });
  const defs = s("defs");
  const marker = s("marker", { id: "arrow", viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto-start-reverse" });
  marker.append(s("path", { d: "M0,0 L10,5 L0,10 z", class: "edge-head" }));
  defs.append(marker); svg.append(defs);
  let above = 0, below = 0;
  for (const [from, to] of snap.edges) {
    const a = index[from], b = index[to];
    if (a === undefined || b === undefined) continue;
    const y = TOP + H / 2;
    if (b === a + 1) {
      svg.append(s("line", { x1: x(a) + W, y1: y, x2: x(b) - 2, y2: y, class: "edge", "marker-end": "url(#arrow)" }));
      continue;
    }
    const back = b < a;  // cạnh quay lại vẽ phía dưới, cạnh nhảy cóc vẽ phía trên
    const lift = 18 + 10 * (back ? below++ : above++);
    const x1 = x(a) + W / 2, x2 = x(b) + W / 2;
    const yEdge = back ? TOP + H : TOP;
    const yCtrl = back ? yEdge + lift * 2 : yEdge - lift * 2;
    svg.append(s("path", { d: `M${x1},${yEdge} Q${(x1 + x2) / 2},${yCtrl} ${x2},${yEdge}`, class: `edge ${back ? "back" : ""}`,
      fill: "none", "marker-end": "url(#arrow)" }));
  }
  snap.nodes.forEach((node, i) => {
    const g = s("g", { class: `node ${node.status}${app.handoffAgent === node.agent ? " selected" : ""}`,
      transform: `translate(${x(i)},${TOP})`, tabindex: 0, role: "button" });
    const open = () => {
      if (app.handoffAgent !== node.agent) {
        app.contextTurn = null;
        if (!app.roleTab || node.status === "running") app.roleTab = "context";
      }
      openHandoff(snap.run_id, node.agent, node.role);
    };
    g.addEventListener("click", open);
    g.addEventListener("keydown", (e) => { if (e.key === "Enter") open(); });
    const ctx = node.context;
    const ctxTip = ctx ? `, context lượt ${ctx.turn ?? "?"}: ${fmt(ctx.chars)} ký tự (~${fmt(ctx.estimated_tokens)} token)` : "";
    g.append(s("title", {}, `${node.role}: ${NODE_STATUS[node.status] || node.status}, ${node.calls} lần gọi model, ${fmt(node.prompt_tokens)} token vào / ${fmt(node.completion_tokens)} ra${ctxTip}${node.last ? `, gần nhất: ${node.last}` : ""}`));
    g.append(s("rect", { width: W, height: H, rx: 10 }));
    g.append(s("text", { x: 10, y: 20, class: "n-role" }, node.role));
    g.append(s("text", { x: 10, y: 40, class: "n-tokens" }, node.calls ? `${kTokens(node.prompt_tokens)} vào · ${kTokens(node.completion_tokens)} ra` : "–"));
    g.append(s("text", { x: 10, y: 58, class: "n-last" }, [NODE_STATUS[node.status] || node.status,
      node.calls ? `${node.calls} lượt` : "", node.status === "running" && node.last ? node.last : ""].filter(Boolean).join(" · ").slice(0, 22)));
    if (ctx && ctx.chars) {
      g.append(s("text", { x: 10, y: 76, class: "n-ctx" }, `ctx ${kTokens(ctx.chars)}c · ~${kTokens(ctx.estimated_tokens)}t`));
    }
    svg.append(g);
  });
  return svg;
}

const L3_ROLES = ["analyst", "planner", "coder", "tester", "reviewer"];
const ROLE_LABEL = { analyst: "Analyst", planner: "Planner", coder: "Coder", tester: "Tester", reviewer: "Reviewer" };

async function startResumeRole(taskId, runId, role, note = "") {
  app.resumeNote = "";
  const body = { task: taskId, run_id: runId, role, note: (note || "").trim(), ...app.runOptions };
  await startJob("/api/orch/resume_role", body);
}

function graphCard(snap, { live }) {
  app.graphSnap = snap;
  const t = snap.totals || {};
  const canContinue = !live && !isRunning() && snap.task_id && snap.recommended_resume;
  const stopPending = !!(app.job && app.job.cancel_requested);
  const resumedNote = snap.resumed_from && snap.resumed_from.entry_node
    ? `Chạy tiếp từ ${ROLE_LABEL[snap.resumed_from.entry_node] || snap.resumed_from.entry_node}`
      + (snap.resumed_from.source_run_id ? ` (dùng lại dữ liệu từ ${snap.resumed_from.source_run_id})` : "")
    : null;
  return h("div", { class: "card", id: "mas-graph" },
    h("div", { class: "row" }, h("h2", { style: "margin:0" }, `MAS ${snap.level || ""} · ${snap.topology}`),
      badge(RUN_STATUS[snap.status] || snap.status, { running: "running", completed: "passed", failed: "failed", cancelled: "failed" }[snap.status] || ""),
      h("span", { class: "muted" }, `${fmt(t.prompt_tokens)} token vào / ${fmt(t.completion_tokens)} ra · ${t.calls || 0} lượt gọi`),
      h("span", { class: "spacer" }),
      live ? h("button", { class: "bad small", disabled: stopPending, onclick: stopJob }, stopPending ? "Đang dừng…" : "⏹ Dừng") : null,
      canContinue ? h("button", { class: "small",
        title: `Chạy tiếp task ${snap.task_id} từ ${ROLE_LABEL[snap.recommended_resume] || snap.recommended_resume}, dùng lại kết quả các role trước`,
        onclick: () => startResumeRole(snap.task_id, snap.run_id, snap.recommended_resume) },
        `▶ Chạy tiếp từ ${ROLE_LABEL[snap.recommended_resume] || snap.recommended_resume}`) : null,
      h("button", { class: "ghost small", onclick: () => openTrace(snap.run_id) }, "Trace đầy đủ"),
      live ? null : h("button", { class: "ghost small", onclick: () => { app.graphRun = null; app.graphSnap = null; renderView(); } }, "Ẩn")),
    h("div", { class: "graph-wrap" }, graphSvg(snap)),
    h("div", { class: "muted", style: "font-size:12.5px" }, "Bấm vào một role để theo dõi context từng lượt, đầu vào, bản bàn giao hoặc chạy lại từ role đó."),
    resumedNote ? h("div", { class: "muted", style: "font-size:12.5px" }, resumedNote) : null,
    snap.sequence && snap.sequence.length ? h("div", { class: "muted", style: "font-size:12.5px" },
      "Thứ tự chạy: ", snap.sequence.join(" → ")) : null,
    snap.stop_reason ? h("div", { class: "muted", style: "font-size:12.5px" }, `Lý do dừng: ${snap.stop_reason}`) : null);
}

function envCard(data) {
  const names = Object.keys(data.required);
  const inputs = {};
  const rows = names.map((name) => {
    const has = data.provided[name];
    const input = h("input", { type: data.secret[name] ? "password" : "text", autocomplete: "off",
      placeholder: has ? `đã có (${has === "env" ? "biến môi trường" : ".env"}), để trống thì giữ nguyên` : "nhập giá trị" });
    inputs[name] = input;
    return h("tr", {}, h("td", {}, h("code", {}, name), " ", has ? badge("đã có", "approved") : badge("thiếu", "stale")),
      h("td", { class: "muted", style: "font-size:12px" }, data.required[name].join(", ")), h("td", {}, input));
  });
  const missing = data.missing.length;
  return h("div", { class: "card", id: "env-card" },
    h("div", { class: "row" }, h("h2", { style: "margin:0" }, "Biến môi trường bắt buộc"),
      missing ? badge(`thiếu ${missing}`, "stale") : badge("đủ", "approved"),
      h("span", { class: "muted" }, "· placeholder không có giá trị mặc định trong cấu hình của dự án")),
    missing ? h("p", {}, "Phải điền đủ trước khi chạy MAS. Giá trị lưu vào ", h("code", {}, data.dotenv),
      " (đã thêm vào .gitignore), không đưa vào requirement hay log.") : null,
    h("div", { class: "md" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Biến"), h("th", {}, "Dùng ở"), h("th", {}, "Giá trị"))),
      h("tbody", {}, rows))),
    h("div", { class: "row" }, h("button", { onclick: () => act(async () => {
      const values = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value]).filter(([, v]) => v !== ""));
      if (!Object.keys(values).length) { toast("Chưa nhập giá trị nào"); return; }
      const saved = await api("/api/env", { values });
      toast(saved.missing.length ? `Còn thiếu: ${saved.missing.join(", ")}` : "Đã lưu, đủ biến môi trường");
      renderView();
    }) }, "Lưu vào .env")));
}

function toolchainCard(data) {
  const sel = Object.entries(data.selected || {});
  const warn = (data.missing || []).length + (data.mismatched || []).length;
  return h("details", { class: "card" },
    h("summary", {}, h("b", {}, "Môi trường trên máy"), " ",
      warn ? badge(`${warn} cần xem`, "draft") : badge("đủ", "approved"),
      h("span", { class: "muted" }, ` · dò lúc ${data.detected_at || "?"} · gửi kèm requirement để MAS không phải dò lại`)),
    h("div", { class: "md" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Tool"), h("th", {}, "Bản dùng"), h("th", {}, "Hợp đồng"), h("th", {}, "Đường dẫn"))),
      h("tbody", {}, sel.map(([tool, item]) => h("tr", {}, h("td", {}, tool),
        h("td", {}, item.version || "?", " ", item.matches === false ? badge("lệch", "stale") : item.matches ? badge("khớp", "approved") : null),
        h("td", {}, item.required || "–"), h("td", {}, h("code", {}, item.home || item.bin), h("div", { class: "muted", style: "font-size:12px" }, item.source))))))),
    (data.missing || []).length ? h("p", {}, badge("thiếu", "stale"), " ", data.missing.map((m) => `${m.tool} ${m.required || ""}`).join(", ")) : null,
    data.commands && data.commands.test_command ? h("p", { class: "muted" }, "Lệnh test: ", h("code", {}, data.commands.test_command)) : null);
}

// ---------------------------------------------------------------- bản bàn giao của role
const isDiff = (text) => /^(--- |\+\+\+ |diff --git |@@ )/m.test(text);

function valueView(value, depth = 0) {
  if (value === null || value === undefined || value === "") return h("span", { class: "muted" }, "—");
  if (typeof value === "string") {
    if (isDiff(value)) return h("pre", { class: "output" }, value);
    return value.length > 120 || value.includes("\n") ? h("div", { class: "md", html: markdown(value) }) : h("span", {}, value);
  }
  if (typeof value !== "object") return h("span", {}, String(value));
  if (Array.isArray(value)) {
    if (!value.length) return h("span", { class: "muted" }, "(trống)");
    if (value.every((item) => item === null || typeof item !== "object")) return h("ul", {}, value.map((item) => h("li", {}, String(item))));
    return h("div", { class: "hand-list" }, value.map((item, index) => h("div", { class: "hand-item" },
      depth >= 3 ? h("pre", { class: "output" }, JSON.stringify(item, null, 2)) : objectView(item, depth + 1, index + 1))));
  }
  return depth >= 3 ? h("pre", { class: "output" }, JSON.stringify(value, null, 2)) : objectView(value, depth + 1);
}

function objectView(obj, depth, index) {
  if (obj === null || typeof obj !== "object") return valueView(obj, depth);
  const title = obj.id || obj.name || obj.title || obj.path || (index ? `#${index}` : null);
  return h("div", {}, title && depth > 1 ? h("div", { class: "hand-title" }, String(title)) : null,
    h("dl", { class: "hand-dl" }, Object.entries(obj).filter(([k]) => !(depth > 1 && k === "id")).flatMap(([key, val]) =>
      [h("dt", {}, key), h("dd", {}, valueView(val, depth))])));
}

function handoffView(item, index, total) {
  const head = h("div", { class: "row" }, badge(item.status === "done" ? "đã bàn giao" : "lỗi", item.status === "done" ? "passed" : "failed"),
    h("b", {}, `Lần ${index + 1}/${total}`), h("span", { class: "muted" }, `${item.at || ""}${item.round !== undefined && item.round !== null ? ` · vòng ${item.round}` : ""}`));
  if (item.status !== "done") return h("div", { class: "attempt" }, head, h("pre", { class: "output" }, JSON.stringify(item.error, null, 2)));
  const output = item.output;
  const sections = output && typeof output === "object" && !Array.isArray(output)
    ? Object.entries(output).map(([key, value], i) => h("details", { class: "hand-section", open: i < 3 },
        h("summary", {}, key, h("span", { class: "muted" }, sizeNote(value))), valueView(value, 1)))
    : [valueView(output, 1)];
  return h("div", { class: "attempt" }, head, ...sections,
    h("details", {}, h("summary", { class: "muted" }, "JSON gốc"), h("pre", { class: "output" }, JSON.stringify(output, null, 2))));
}

function sizeNote(value) {
  if (Array.isArray(value)) return ` · ${value.length} mục`;
  if (typeof value === "string" && value.length > 300) return ` · ${value.length} ký tự`;
  return "";
}

function inputView(item, index, total) {
  const head = h("div", { class: "row" }, badge("đầu vào", "accent"), h("b", {}, `Lần ${index + 1}/${total}`),
    h("span", { class: "muted" }, `${item.at || ""}${item.round !== undefined && item.round !== null ? ` · vòng ${item.round}` : ""}`
      + ` · ${fmt(item.input_chars || 0)} ký tự nội dung · system prompt ${fmt((item.system || "").length)} ký tự`));
  const value = item.input;
  const size = (val) => JSON.stringify(val ?? "").length;
  const entries = value && typeof value === "object" && !Array.isArray(value) ? Object.entries(value) : [];
  const small = entries.filter(([, val]) => size(val) <= 120);
  const big = entries.filter(([, val]) => size(val) > 120).sort((a, b) => size(b[1]) - size(a[1]));
  const sections = entries.length
    ? [...big.map(([key, val]) => h("details", { class: "hand-section", open: ["requirement", "incoming_message"].includes(key) },
        h("summary", {}, key, h("span", { class: "muted" }, ` · ${fmt(JSON.stringify(val ?? "").length)} ký tự`)),
        key === "artifacts" && val && typeof val === "object"
          ? h("div", {}, Object.entries(val).map(([name, part]) => h("details", { class: "hand-section" },
              h("summary", {}, name, h("span", { class: "muted" }, ` · ${fmt(JSON.stringify(part ?? "").length)} ký tự`)), valueView(part, 1))))
          : valueView(val, 1))),
       small.length ? h("details", { class: "hand-section" }, h("summary", {}, "Thông tin chạy",
         h("span", { class: "muted" }, ` · ${small.length} trường nhỏ`)), objectView(Object.fromEntries(small), 1)) : null]
    : [valueView(value, 1)];
  return h("div", { class: "attempt" }, head, ...sections,
    h("details", { class: "hand-section" }, h("summary", {}, "system prompt"), h("pre", { class: "output" }, item.system || "")),
    h("details", {}, h("summary", { class: "muted" }, "JSON gốc"), h("pre", { class: "output" }, JSON.stringify(value, null, 2))));
}

const CTX_GROUPS = [
  ["system", "System prompt"],
  ["task_handoff", "Đầu vào task"],
  ["assistant_history", "Assistant / patch"],
  ["tool_results", "Kết quả tool"],
  ["tool_schemas", "Schema tool"],
  ["synthesized_context", "Khác"],
];

function contextView(ctxData, runId, agent, role) {
  const turns = ctxData.turns || [];
  if (!turns.length) return h("div", { class: "empty" }, `${role} chưa gửi lượt nào có context trong run này.`);
  const selIdx = ctxData.selected_index ?? (turns.length - 1);
  const current = turns[selIdx] || turns[turns.length - 1];
  const groups = current.groups || {};
  const totalChars = Object.values(groups).reduce((sum, n) => sum + (n || 0), 0) || current.after_chars || 1;
  const savedPct = current.before_chars && current.saved_chars
    ? Math.round((current.saved_chars / current.before_chars) * 100) : 0;

  const summaryRow = h("div", { class: "row", style: "margin-bottom:6px" },
    badge(`Lượt ${current.turn ?? (selIdx + 1)}` + (current.round !== null && current.round !== undefined ? ` · vòng ${current.round}` : ""), "accent"),
    current.model ? badge(current.model) : null,
    current.status === "streaming"
      ? badge("đang gọi model…", "running")
      : current.error
        ? badge(`lỗi: ${current.error}`, "failed")
        : badge(`vào ${fmt(current.prompt_tokens)} / ra ${fmt(current.completion_tokens)} token`, "passed"),
    current.compaction_enabled !== null && current.compaction_enabled !== undefined
      ? badge(current.compaction_enabled
          ? (current.saved_chars > 0 ? `compaction: -${fmt(current.saved_chars)}c (-${savedPct}%)` : "compaction: bật")
          : "compaction: tắt", current.saved_chars > 0 ? "approved" : "")
      : null,
    h("span", { class: "spacer" }),
    app.contextTurn !== null && app.contextTurn !== undefined
      ? h("button", { class: "ghost small", onclick: () => { app.contextTurn = null; openHandoff(runId, agent, role, { silent: true }); } }, "Theo dõi lượt mới nhất")
      : (isRunning() ? badge("tự cập nhật", "running") : null));

  const bar = h("div", { class: "ctx-bar" }, CTX_GROUPS.map(([key, label]) => {
    const val = groups[key] || 0;
    if (!val) return null;
    const pct = (val / totalChars) * 100;
    return h("div", { class: `ctx-seg ctx-c-${key}`, style: `width:${pct.toFixed(2)}%`,
      title: `${label}: ${fmt(val)} ký tự (${pct.toFixed(1)}%)` });
  }));

  const legend = h("div", { class: "ctx-legend" },
    h("b", { style: "color:var(--text)" }, `${fmt(current.after_chars || totalChars)} ký tự (~${fmt(current.estimated_tokens || Math.ceil(totalChars / 4))} token)`),
    ...CTX_GROUPS.map(([key, label]) => {
      const val = groups[key] || 0;
      if (!val) return null;
      const pct = Math.round((val / totalChars) * 100);
      return h("span", { class: "ctx-legend-item" },
        h("span", { class: `ctx-swatch ctx-c-${key}` }),
        `${label}: ${fmt(val)}c (${pct}%)`);
    }));

  const turnTable = h("div", { class: "ctx-turns" }, h("table", {},
    h("thead", {}, h("tr", {},
      h("th", {}, "Lượt"), h("th", {}, "Context"), h("th", {}, "+/-"), h("th", {}, "Nén"),
      h("th", {}, "Token vào / ra"), h("th", {}, "Gần nhất"))),
    h("tbody", {}, [...turns].reverse().map((t) => {
      const delta = t.delta_chars;
      const deltaEl = delta === null || delta === undefined ? h("span", { class: "muted" }, "–")
        : h("span", { class: delta >= 20000 ? "ctx-delta-up" : delta < 0 ? "ctx-delta-down" : "muted" },
            `${delta > 0 ? "+" : ""}${kTokens(Math.abs(delta))}c`);
      const tokText = t.status === "streaming" ? "đang chạy…"
        : (t.prompt_tokens !== null && t.prompt_tokens !== undefined ? `${fmt(t.prompt_tokens)} / ${fmt(t.completion_tokens)}` : (t.error || "–"));
      return h("tr", { class: t.index === selIdx ? "sel" : "",
        onclick: () => { app.contextTurn = t.index === turns.length - 1 ? null : t.index; openHandoff(runId, agent, role, { silent: true }); } },
        h("td", {}, `#${t.turn ?? (t.index + 1)}`, t.activation > 1 ? h("span", { class: "muted" }, ` (lần ${t.activation})`) : null),
        h("td", {}, `${fmt(t.after_chars || 0)}c`),
        h("td", {}, deltaEl),
        h("td", {}, t.saved_chars > 0 ? h("span", { class: "ctx-delta-down" }, `-${kTokens(t.saved_chars)}c`) : h("span", { class: "muted" }, "0")),
        h("td", {}, tokText),
        h("td", { class: "muted", style: "max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap", title: t.last_action || "" }, t.last_action || ""));
    }))));

  const messages = ctxData.messages || [];
  const sortMode = app.contextSort || "order";
  const ordered = sortMode === "size" ? [...messages].sort((a, b) => b.chars - a.chars) : messages;
  const maxMsg = Math.max(1, ...messages.map((m) => m.chars || 0));

  const msgHeader = h("div", { class: "row", style: "margin-bottom:8px" },
    h("b", {}, `Chi tiết ${messages.length} tin nhắn gửi model ở lượt #${current.turn ?? (selIdx + 1)}`),
    (ctxData.tools || []).length ? h("span", { class: "muted", style: "font-size:12px" }, `· ${ctxData.tools.length} tool (${ctxData.tools.join(", ")})`) : null,
    h("span", { class: "spacer" }),
    h("button", { class: `ghost small${sortMode === "order" ? " models-active" : ""}`,
      onclick: () => { app.contextSort = "order"; openHandoff(runId, agent, role, { silent: true }); } }, "Theo thứ tự"),
    h("button", { class: `ghost small${sortMode === "size" ? " models-active" : ""}`,
      onclick: () => { app.contextSort = "size"; openHandoff(runId, agent, role, { silent: true }); } }, "Lớn nhất trước"));

  const msgList = h("div", {}, ordered.map((m) => {
    const pct = Math.max(2, Math.round(((m.chars || 0) / maxMsg) * 100));
    const roleKind = { system: "accent", user: "approved", assistant: "draft", tool: "stale" }[m.role] || "";
    return h("details", { class: "ctx-msg" },
      h("summary", {},
        h("span", { class: "muted", style: "font-family:var(--mono);font-size:11.5px" }, `[${m.index}]`),
        badge(m.role, roleKind),
        h("span", { style: "font-weight:500" }, m.label),
        h("span", { class: "spacer" }),
        h("span", { class: "ctx-msg-meter", title: `${fmt(m.chars)} ký tự` },
          h("span", { class: `ctx-c-${m.group}`, style: `width:${pct}%` })),
        h("span", { class: "muted", style: "font-family:var(--mono);font-size:12px" }, `${fmt(m.chars)}c (~${fmt(m.estimated_tokens)}t)`),
        m.preview ? h("span", { class: "ctx-msg-preview" }, m.preview) : null),
      h("div", { class: "ctx-msg-body" }, h("pre", { class: "output", style: "max-height:360px" }, m.content || "")));
  }));

  return h("div", {}, summaryRow, bar, legend, turnTable, msgHeader, msgList);
}

async function openHandoff(runId, agent, role, { silent = false } = {}) {
  if (app.handoffAgent !== agent) app.resumeNote = "";
  app.handoffAgent = agent; app.handoffRole = role;
  let panel = document.getElementById("handoff-panel");
  const graph = document.getElementById("mas-graph");
  if (!panel && graph) { panel = h("div", { class: "card", id: "handoff-panel" }); graph.after(panel); }
  if (!panel) return;
  if (!silent) {
    panel.replaceChildren(h("div", { class: "muted" }, `Đang tải context, đầu vào và bàn giao của ${role}…`));
  }
  const turnQuery = app.contextTurn !== null && app.contextTurn !== undefined ? `&turn=${encodeURIComponent(app.contextTurn)}` : "";
  const [data, ctxData] = await Promise.all([
    act(() => api(`/api/mas_handoffs?run_id=${encodeURIComponent(runId)}&agent=${encodeURIComponent(agent)}`)),
    act(() => api(`/api/mas_context?run_id=${encodeURIComponent(runId)}&agent=${encodeURIComponent(agent)}${turnQuery}`)),
  ]);
  if (!data || !ctxData) return;
  const list = data.handoffs;
  const ins = data.inputs || [];
  const turnCount = ctxData.turn_count || 0;
  const tab = app.roleTab || "context";
  const tabs = h("div", { class: "tabs" },
    [["context", `Context (${turnCount} lượt)`], ["input", `Đầu vào (${ins.length})`], ["handoff", `Bàn giao (${list.length})`]].map(([key, label]) =>
      h("button", { class: `tab ${tab === key ? "active" : ""}`, onclick: () => { app.roleTab = key; openHandoff(runId, agent, role, { silent: true }); } }, label)));
  const body = tab === "context"
    ? contextView(ctxData, runId, agent, role)
    : tab === "input"
      ? (ins.length ? h("div", {}, [...ins].map((item, i) => inputView(item, i, ins.length)).reverse())
        : h("div", { class: "empty" }, `${role} chưa gửi request nào trong run này.`))
      : (list.length ? h("div", {}, [...list].map((item, i) => handoffView(item, i, list.length)).reverse())
        : h("div", { class: "empty" }, `${role} chưa bàn giao lần nào trong run này.`));
  const snap = app.graphSnap && app.graphSnap.run_id === runId ? app.graphSnap : null;
  let resumeBar = null;
  if (!isRunning() && snap && snap.task_id && L3_ROLES.includes(agent)) {
    const canResume = (snap.resumable_roles || []).includes(agent);
    const noteInput = h("input", {
      type: "text",
      class: "role-resume-input",
      placeholder: `Ghi chú bổ sung cho ${role} (tuỳ chọn)…`,
      disabled: !canResume,
      oninput: (e) => { app.resumeNote = e.target.value; },
    });
    noteInput.value = app.resumeNote || "";
    const runBtn = h("button", {
      class: "small",
      disabled: !canResume,
      title: canResume
        ? `Chạy lại task ${snap.task_id} bắt đầu từ ${role}, tái sử dụng đầu ra các role trước trong ${runId}`
        : `Chưa đủ đầu ra các role trước trong ${runId} để bắt đầu từ ${role}`,
      onclick: () => startResumeRole(snap.task_id, runId, agent, noteInput.value),
    }, `↻ Chạy lại từ ${role}`);
    resumeBar = h("div", { class: "role-resume-bar" }, noteInput, runBtn);
  }
  panel.replaceChildren(
    h("div", { class: "row" }, h("h2", { style: "margin:0" }, role), badge(`${turnCount} lượt gọi`, "accent"),
      h("span", { class: "spacer" }),
      h("button", { class: "ghost small", onclick: () => openHandoff(runId, agent, role, { silent: true }) }, "Tải lại"),
      h("button", { class: "ghost small", onclick: () => { app.handoffAgent = null; app.contextTurn = null; app.lastContextSig = null; app.resumeNote = ""; panel.remove(); } }, "Đóng")),
    resumeBar, tabs, body);
  if (!silent) panel.scrollIntoView({ block: "nearest" });
}

async function refreshGraph() {
  const runId = app.graphRun;
  if (!runId || app.step !== "tasks") return;
  const snap = await api(`/api/mas_live?run_id=${encodeURIComponent(runId)}`).catch(() => null);
  const current = document.getElementById("mas-graph");
  if (snap && current) current.replaceWith(graphCard(snap, { live: isRunning() }));
  if (snap && app.handoffAgent && (app.roleTab || "context") === "context" && app.contextTurn === null) {
    const node = (snap.nodes || []).find((n) => n.agent === app.handoffAgent);
    const ctx = node && node.context;
    const sig = node ? `${node.status}|${node.calls}|${ctx ? `${ctx.turn}|${ctx.chars}|${ctx.prompt_tokens}` : ""}` : "";
    if (sig && sig !== app.lastContextSig) {
      app.lastContextSig = sig;
      openHandoff(snap.run_id, app.handoffAgent, app.handoffRole || (node && node.role) || app.handoffAgent, { silent: true });
    }
  }
  return snap;
}

async function openTrace(runId) {
  const data = await act(() => api(`/api/trace?run_id=${encodeURIComponent(runId)}`));
  if (data) window.open(data.url, "_blank", "noopener");
}

// ---------------------------------------------------------------- việc nền: log trực tiếp, duyệt lệnh
const isRunning = () => !!(app.job && app.job.status === "running");

async function startJob(path, body) {
  const job = await act(() => api(path, body));
  if (!job) return;
  app.job = job; app.jobLines = 0; app.jobHidden = false;
  document.getElementById("job-log").textContent = "";
  renderView(); pollJob();
}

async function stopJob() {
  const data = await act(() => api("/api/job/stop", {}));
  if (!data) return;
  app.job = data;
  renderJob(data);
  if (app.graphSnap && app.step === "tasks") {
    const current = document.getElementById("mas-graph");
    if (current) current.replaceWith(graphCard(app.graphSnap, { live: isRunning() }));
  }
  toast("Đã gửi yêu cầu dừng tác vụ…");
}

async function pollJob() {
  if (!app.job || pollJob.active) return;
  pollJob.active = true;
  try {
    while (app.job) {
      const data = await api(`/api/job?since=${app.jobLines}`).catch(() => null);
      if (!data) break;
      renderJob(data);
      if (data.status !== "running") {
        app.job = data;
        const msg = data.status === "done" ? `Xong: ${data.label}`
          : data.status === "cancelled" ? `Đã dừng: ${data.label}`
            : `Lỗi: ${data.error}`;
        toast(msg, 6000);
        await refreshOverview(); renderView(); break;
      }
      app.job = data;
      const run = data.meta && data.meta.run;
      if (run && run.run_id) {
        if (app.graphRun !== run.run_id) { app.graphRun = run.run_id; if (app.step === "tasks") renderView(); }
        else refreshGraph();
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  } finally { pollJob.active = false; }
}

function renderJob(data) {
  const panel = document.getElementById("job");
  panel.hidden = app.jobHidden;
  document.getElementById("job-label").textContent = data.label;
  const status = { running: "đang chạy", done: "xong", failed: "lỗi", cancelled: "đã dừng" }[data.status] || data.status;
  document.getElementById("job-status").textContent = `${status} · ${Math.round(data.elapsed)} giây`;
  const stopBtn = document.getElementById("job-stop");
  if (stopBtn) {
    stopBtn.hidden = data.status !== "running";
    stopBtn.disabled = !!data.cancel_requested;
    stopBtn.textContent = data.cancel_requested ? "Đang dừng…" : "Dừng";
  }
  const log = document.getElementById("job-log");
  if (data.lines.length) {
    const stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
    log.textContent += (log.textContent ? "\n" : "") + data.lines.join("\n");
    app.jobLines = data.line_count;
    if (stick) log.scrollTop = log.scrollHeight;
  }
  if (data.approvals.length) { app.jobHidden = false; panel.hidden = false; }
  const box = document.getElementById("approvals");
  const ids = data.approvals.map((item) => item.id).join(",");
  if (box.dataset.ids === ids) return;  // chỉ vẽ lại khi có yêu cầu mới, để nút không bị thay giữa lúc bấm
  box.dataset.ids = ids;
  box.replaceChildren(...data.approvals.map((item) => h("div", { class: "approval" },
    h("b", {}, `${item.request.role || "Agent"} muốn chạy ${item.request.tool || "lệnh"}`),
    h("pre", {}, JSON.stringify(item.request.arguments ?? item.request, null, 2)),
    h("div", { class: "row" },
      h("button", { class: "ok small", onclick: () => answer(item.id, true) }, "Cho phép"),
      h("button", { class: "bad small", onclick: () => answer(item.id, false) }, "Từ chối")))));
}

async function answer(id, approve) {
  await act(() => api("/api/approval", { id, approve }));
  const box = document.getElementById("approvals");
  box.replaceChildren(); box.dataset.ids = "";
}

function go(key) { app.step = key; renderSteps(); renderView(); window.scrollTo(0, 0); }

// ---------------------------------------------------------------- cấu hình model từng thành phần
function updateModelsButton(info) {
  const btn = document.getElementById("models-btn");
  if (!btn || !info) return;
  const count = info.custom_count || 0;
  btn.textContent = count ? `Model (${count} tuỳ chỉnh)` : "Model";
  btn.classList.toggle("models-active", count > 0);
  btn.title = `Cấu hình model từng thành phần · mặc định: ${info.default || "(chưa đặt)"}`;
}

function closeModelsModal() {
  const modal = document.getElementById("models-modal");
  if (modal) { modal.hidden = true; modal.replaceChildren(); }
}

async function openModelsModal() {
  const data = await act(() => api("/api/models"));
  if (!data) return;
  renderModelsModal(data);
}

function renderModelsModal(data) {
  const modal = document.getElementById("models-modal");
  if (!modal) return;
  const datalist = h("datalist", { id: "model-suggestions" },
    (data.suggestions || []).map((m) => h("option", { value: m })));
  const inputs = {};
  const effLabels = {};
  const clearBtns = {};

  function refreshEffective() {
    const defVal = (inputs.default ? inputs.default.value.trim() : "") || data.defaults.default || "";
    for (const group of data.groups) {
      for (const item of group.items) {
        const key = item.id;
        const own = inputs[key].value.trim();
        const cfgDefault = data.defaults[key] || "";
        const eff = key === "default" ? defVal : (own || cfgDefault || defVal);
        const label = effLabels[key];
        if (own) {
          label.textContent = `tuỳ chỉnh → ${eff}`;
          label.className = "model-row-eff custom";
        } else if (key !== "default" && cfgDefault) {
          label.textContent = `theo YAML → ${eff}`;
          label.className = "model-row-eff";
        } else {
          label.textContent = eff ? `mặc định → ${eff}` : "chưa đặt model";
          label.className = "model-row-eff";
        }
        inputs[key].placeholder = key === "default"
          ? (data.defaults.default || "vd. cc/claude-opus-5-5")
          : (cfgDefault || defVal || "theo mặc định");
        if (clearBtns[key]) clearBtns[key].hidden = !own;
      }
    }
  }

  const fetchBtn = h("button", {
    type: "button", class: "ghost small",
    onclick: () => act(async () => {
      fetchBtn.disabled = true; fetchBtn.textContent = "Đang tải…";
      try {
        const res = await api("/api/models/available");
        if (res.error) toast(res.error, 6000);
        else toast(`Đã nạp ${res.models.length} model từ ${res.base_url}`);
        const fresh = await api("/api/models");
        // Giữ nguyên các giá trị người dùng đang gõ dở trong form
        const draft = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value]));
        fresh.overrides = draft;
        renderModelsModal(fresh);
      } finally { fetchBtn.disabled = false; }
    }),
  }, data.available_loaded ? "Tải lại từ 9router" : "Tải danh sách từ 9router");

  const body = h("div", { class: "modal-body" }, datalist, data.groups.map((group) =>
    h("div", { class: "model-group" },
      h("h3", {}, group.title),
      h("p", { class: "desc" }, group.description),
      h("div", { class: "model-grid" }, group.items.map((item) => {
        const key = item.id;
        const input = h("input", {
          type: "text", list: "model-suggestions", autocomplete: "off",
          value: (data.overrides && data.overrides[key]) || "",
          oninput: refreshEffective,
        });
        const clr = h("button", {
          type: "button", class: "ghost small", title: "Xoá để dùng mặc định",
          onclick: () => { input.value = ""; refreshEffective(); },
        }, "×");
        const eff = h("div", { class: "model-row-eff" });
        inputs[key] = input; effLabels[key] = eff; clearBtns[key] = clr;
        return h("div", { class: "model-row" },
          h("div", { class: "model-row-head" }, h("b", {}, item.label), h("span", { class: "role" }, item.role)),
          h("div", { class: "model-row-input" }, input, clr),
          eff);
      })))));

  const running = isRunning();
  const panel = h("div", { class: "modal-panel", onclick: (e) => e.stopPropagation() },
    h("div", { class: "modal-head" },
      h("h2", {}, "Cấu hình model từng thành phần"),
      badge(data.base_url || "9router"),
      h("span", { class: "spacer" }),
      fetchBtn,
      h("button", { type: "button", class: "ghost small", onclick: closeModelsModal }, "Đóng")),
    body,
    h("div", { class: "modal-foot" },
      h("span", { class: "muted", style: "font-size:12px" },
        data.persisted_path
          ? `Lưu theo workspace tại ${data.persisted_path} (không sửa file configs/*.yaml).`
          : "Chưa mở workspace: cấu hình chỉ giữ trong phiên web hiện tại."),
      h("span", { class: "spacer" }),
      h("button", {
        type: "button", class: "ghost", disabled: running,
        onclick: () => act(async () => {
          const updated = await api("/api/models", { reset: true });
          updateModelsButton({ default: updated.effective.default, custom_count: updated.custom_count });
          toast("Đã đặt lại toàn bộ model về mặc định");
          renderModelsModal(updated);
        }),
      }, "Đặt lại mặc định"),
      h("button", {
        type: "button", disabled: running,
        onclick: () => act(async () => {
          const overrides = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value.trim()]));
          const updated = await api("/api/models", { overrides });
          updateModelsButton({ default: updated.effective.default, custom_count: updated.custom_count });
          toast(updated.custom_count ? `Đã lưu ${updated.custom_count} cấu hình model` : "Đã lưu (dùng mặc định)");
          closeModelsModal();
        }),
      }, "Lưu cấu hình")));

  modal.onclick = closeModelsModal;
  modal.replaceChildren(panel);
  refreshEffective();
  modal.hidden = false;
}

// ---------------------------------------------------------------- khởi động
document.getElementById("workspace-form").addEventListener("submit", (event) => {
  event.preventDefault();
  act(async () => {
    await api("/api/workspace", { path: document.getElementById("workspace-input").value.trim() });
    app.selectedTask = null; await refreshOverview(); renderView();
  });
});
document.getElementById("models-btn").addEventListener("click", openModelsModal);
document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeModelsModal(); });
document.getElementById("job-stop").addEventListener("click", stopJob);
document.getElementById("job-close").addEventListener("click", () => { app.jobHidden = true; document.getElementById("job").hidden = true; });

(async () => {
  await refreshOverview();
  const o = app.overview;
  if (o && o.workspace) {  // mở đúng bước đang dở
    const firstOpen = STEPS.find((s) => s.flow && o.flows[s.flow].state !== "approved");
    app.step = firstOpen ? firstOpen.key : "tasks";
    renderSteps();
  }
  renderView();
  setInterval(() => { if (!isRunning()) refreshOverview(); }, 5000);
})();
