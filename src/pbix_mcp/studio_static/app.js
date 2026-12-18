/* pbix Studio — vanilla JS, no dependencies, nothing loaded from the network. */
"use strict";

const DEFAULT_PALETTE = ["#118DFF", "#12239E", "#E66C37", "#6B007B", "#E044A7", "#744EC2", "#D9B300", "#D64550"];
let PALETTE = [...DEFAULT_PALETTE];
const GRID = 10;

const CHARTS = {
  new_card: { label: "Card (new)", vt: "cardVisual", wells: ["values", "references"] },
  card: { label: "Card (classic)", vt: "card", wells: ["values"] },
  multi_row_card: { label: "Multi-row card", vt: "multiRowCard", wells: ["values"] },
  bar: { label: "Clustered bar chart", vt: "clusteredBarChart", wells: ["category", "values", "legend"] },
  stacked_bar: { label: "Stacked bar chart", vt: "barChart", wells: ["category", "values", "legend"] },
  column: { label: "Clustered column chart", vt: "clusteredColumnChart", wells: ["category", "values", "legend"] },
  stacked_column: { label: "Stacked column chart", vt: "columnChart", wells: ["category", "values", "legend"] },
  line: { label: "Line chart", vt: "lineChart", wells: ["category", "values", "legend"] },
  area: { label: "Area chart", vt: "areaChart", wells: ["category", "values", "legend"] },
  stacked_area: { label: "Stacked area chart", vt: "stackedAreaChart", wells: ["category", "values", "legend"] },
  pie: { label: "Pie chart", vt: "pieChart", wells: ["category", "values"] },
  donut: { label: "Donut chart", vt: "donutChart", wells: ["category", "values"] },
  table: { label: "Table", vt: "tableEx", wells: ["values"] },
  matrix: { label: "Matrix", vt: "pivotTable", wells: ["category", "legend", "values"] },
  slicer: { label: "Slicer", vt: "slicer", wells: ["category"] },
};
const VT_TO_CHART = { ...Object.fromEntries(Object.entries(CHARTS).map(([k, c]) => [c.vt, k])), table: "table", matrix: "matrix" };
const WELL_LABELS = {
  default: { category: "Axis", values: "Values", legend: "Legend" },
  matrix: { category: "Rows", legend: "Columns", values: "Values" },
  slicer: { category: "Field" },
  table: { values: "Columns" },
  new_card: { values: "Value", references: "Reference labels (e.g. PYTD)" },
  pie: { category: "Legend", values: "Values" },
  donut: { category: "Legend", values: "Values" },
};
const ICONS = {
  new_card: '<rect x="3" y="4" width="18" height="16" rx="3.5" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M7 10h7" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"/><path d="M7 15h10" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>',
  card: '<rect x="3" y="6" width="18" height="12" rx="2" fill="none" stroke="currentColor"/><text x="12" y="15" font-size="7" text-anchor="middle" fill="currentColor">123</text>',
  multi_row_card: '<rect x="3" y="4" width="18" height="16" fill="none" stroke="currentColor"/><path d="M6 9h12M6 13h12M6 17h8" stroke="currentColor"/>',
  bar: '<path d="M4 5h12M4 10h16M4 15h9M4 20h6" stroke="currentColor" stroke-width="3"/>',
  stacked_bar: '<path d="M4 6h8M4 12h10M4 18h6" stroke="currentColor" stroke-width="3"/><path d="M12 6h6M14 12h5M10 18h7" stroke="#999" stroke-width="3"/>',
  column: '<path d="M5 20V9M10 20V4M15 20V12M20 20V7" stroke="currentColor" stroke-width="3"/>',
  stacked_column: '<path d="M6 20V12M12 20V9M18 20V14" stroke="currentColor" stroke-width="3"/><path d="M6 12V6M12 9V4M18 14V9" stroke="#999" stroke-width="3"/>',
  line: '<path d="M3 18l5-6 4 3 4-8 5 4" fill="none" stroke="currentColor" stroke-width="2"/>',
  area: '<path d="M3 20V15l5-6 5 4 8-8v15z" fill="currentColor" opacity=".5"/>',
  stacked_area: '<path d="M3 20v-4l6-4 6 3 6-5v10z" fill="currentColor" opacity=".7"/><path d="M3 16l6-7 6 3 6-7v5l-6 5-6-3-6 4z" fill="#999"/>',
  pie: '<circle cx="12" cy="12" r="8" fill="none" stroke="currentColor" stroke-width="2"/><path d="M12 12V4a8 8 0 0 1 7 11z" fill="currentColor"/>',
  donut: '<circle cx="12" cy="12" r="7" fill="none" stroke="currentColor" stroke-width="4" stroke-dasharray="30 14"/>',
  table: '<rect x="3" y="4" width="18" height="16" fill="none" stroke="currentColor"/><path d="M3 9h18M3 14h18M10 4v16" stroke="currentColor"/>',
  matrix: '<rect x="3" y="4" width="18" height="16" fill="none" stroke="currentColor"/><path d="M3 9h18M8 4v16M14 4v16" stroke="currentColor"/>',
  slicer: '<path d="M4 6h16l-6 7v6l-4-2v-4z" fill="none" stroke="currentColor" stroke-width="1.5"/>',
};

const S = {
  alias: null, state: null, page: 0, fields: null, selected: null, live: true,
  build: { chart: "bar", category: [], values: [], legend: [], references: [] }, editing: null,
  data: {}, queue: [], busy: false, dragging: false, scale: 1, loadingNote: false, painter: null, desktop: false, showHidden: false,
};
const $ = (sel) => document.querySelector(sel);
const el = (tag, attrs = {}, ...kids) => {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v;
    else if (k === "html") n.innerHTML = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) n.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid !== null && kid !== undefined) n.append(kid);
  return n;
};
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const res = await fetch(path, opts);
  let json;
  try { json = await res.json(); } catch { json = { error: res.statusText }; }
  if (!res.ok) throw new Error(json.error || res.statusText);
  return json;
}

function toast(msg, ms = 3500) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (t.hidden = true), ms);
}

/* ---------------- formatting ---------------- */

function decimalsOf(fmt) {
  const m = /\.(0+)/.exec(fmt || "");
  return m ? m[1].length : 0;
}
function fmtValue(v, fmt, compact) {
  if (v === null || v === undefined) return "";
  if (typeof v === "boolean") return v ? "True" : "False";
  if (typeof v !== "number") {
    const s = String(v);
    return /^\d{4}-\d{2}-\d{2}T00:00:00/.test(s) ? s.slice(0, 10) : s;
  }
  if (fmt && fmt.includes("%")) {
    const d = decimalsOf(fmt);
    return (v * 100).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d }) + "%";
  }
  if (compact) {
    const a = Math.abs(v);
    for (const [n, s] of [[1e12, "T"], [1e9, "bn"], [1e6, "M"], [1e3, "K"]]) {
      if (a >= n) {
        const x = v / n;
        return x.toLocaleString(undefined, { maximumFractionDigits: Math.abs(x) < 10 ? 2 : Math.abs(x) < 100 ? 1 : 0 }) + s;
      }
    }
  }
  const d = fmt ? decimalsOf(fmt) : (Number.isInteger(v) ? 0 : 2);
  return v.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
}
const fmtCat = (v) => {
  if (v === null || v === undefined) return "(Blank)";
  if (typeof v === "number" && Number.isInteger(v)) return String(v); // years, codes: no grouping
  return fmtValue(v);
};

/* ---------------- files and state ---------------- */

async function loadFiles() {
  const { files, open, desktop } = await api("/api/files");
  S.desktop = !!desktop;
  const sel = $("#file-select");
  sel.innerHTML = "";
  if (desktop) {
    sel.append(el("option", { value: "" }, "Recent reports…"));
    sel.append(el("option", { value: "__open__" }, "Open a .pbix file…"));
  } else {
    sel.append(el("option", { value: "" }, files.length ? "Open a report…" : "No .pbix files in the workspace"));
  }
  for (const f of files) {
    const parts = f.split(/[\\/]/);
    const label = desktop ? `${parts.pop()} (${parts.join("\\") || "\\"})` : f;
    sel.append(el("option", { value: f, title: f }, label + (open[f] ? "  (open)" : "")));
  }
  if (S.state && S.state.file) sel.value = S.state.file;
  const want = new URLSearchParams(location.hash.slice(1)).get("file");
  if (want && !S.alias && (files.includes(want) || desktop)) { sel.value = files.includes(want) ? want : ""; await openFile(want); }
}

async function pickFile(kind) {
  const api_ = window.pywebview && window.pywebview.api;
  if (api_) {
    try { return (await (kind === "excel" ? api_.open_excel() : api_.open_pbix())) || ""; }
    catch (e) { toast("The file dialog failed: " + (e.message || e) + ". Type the path instead.", 7000); }
  }
  return prompt(kind === "excel" ? "Full path of the Excel workbook" : "Full path of the .pbix file") || "";
}

async function openFile(file) {
  if (file === "__open__") { file = await pickFile("pbix"); $("#file-select").value = ""; }
  if (!file) return;
  setBanner("Opening " + file + "…");
  try {
    const { alias } = await api("/api/open", { file });
    S.alias = alias; S.data = {}; S.selected = null; S.editing = null; S.page = 0;
    setNoFile(false);
    location.hash = "file=" + encodeURIComponent(file);
    await loadTheme();
    await Promise.all([refreshState(), refreshFields()]);
    setBanner("");
  } catch (e) { setBanner(e.message, true); }
}

async function loadTheme() {
  try {
    const t = await api("/api/theme?alias=" + encodeURIComponent(S.alias));
    PALETTE = (t.dataColors && t.dataColors.length) ? t.dataColors : [...DEFAULT_PALETTE];
  } catch { PALETTE = [...DEFAULT_PALETTE]; }
}

async function refreshState() {
  if (!S.alias) return;
  const st = await api("/api/state?alias=" + encodeURIComponent(S.alias));
  S.state = st;
  if (S.page >= st.pages.length) S.page = 0;
  $("#file-state").textContent = st.modified ? "Unsaved changes" : "";
  $("#file-state").className = st.modified ? "dirty" : "muted";
  renderTabs();
  renderPage();
  renderSelection();
}

async function refreshFields() {
  if (!S.alias) return;
  S.fields = await api("/api/fields?alias=" + encodeURIComponent(S.alias));
  renderFields();
}

function setBanner(text, isError) {
  const b = $("#banner");
  b.hidden = !text;
  b.textContent = text || "";
  b.style.background = isError ? "#fde7e9" : "";
}

/* ---------------- pages ---------------- */

function renderTabs() {
  const nav = $("#page-tabs");
  nav.innerHTML = "";
  S.state.pages.forEach((p, i) => {
    nav.append(el("button", {
      class: (i === S.page ? "active " : "") + (p.hidden ? "hidden-page" : ""),
      title: p.hidden ? "Hidden page" : "",
      onclick: () => { S.page = i; S.selected = null; S.editing = null; renderTabs(); renderPage(); select(null); },
    }, p.name));
  });
  nav.append(el("button", { class: "add", title: "Add a page", "aria-label": "Add a page", onclick: addPage }, "+"));
}

async function addPage() {
  const name = prompt("Page name", "New page");
  if (!name) return;
  try {
    await api("/api/page/add", { alias: S.alias, name });
    await refreshState();
    S.page = S.state.pages.length - 1;
    renderTabs(); renderPage();
  } catch (e) { toast(e.message); }
}

function currentPage() { return S.state && S.state.pages[S.page]; }

function renderPage() {
  const pg = currentPage();
  const page = $("#page");
  page.innerHTML = "";
  if (!pg) return;
  const wrap = $("#canvas-scroll");
  S.scale = Math.min(1, (wrap.clientWidth - 56) / pg.width);
  page.style.width = pg.width + "px";
  page.style.height = pg.height + "px";
  page.style.transform = `scale(${S.scale})`;
  const ps = pg.style || {};
  page.style.background = ps.transparency >= 100 ? "#FFFFFF" : rgba(ps.background || "#FFFFFF", ps.transparency || 0);
  const label = S.state.theme && S.state.theme.textClasses && S.state.theme.textClasses.label;
  page.style.fontFamily = label ? cssFont(label.fontFace) : "";
  // the frame takes the page's on-screen size, so no full-size layout box is left behind
  const frame = $("#page-frame");
  frame.style.width = `${pg.width * S.scale}px`;
  frame.style.height = `${pg.height * S.scale}px`;
  // Like Power BI: visuals the report hides (bookmark targets) are not drawn
  // unless asked for, and members of a group draw just above their group.
  const shown = pg.visuals.filter((v) => S.showHidden || !v.hidden);
  const ordered = [...shown].sort((a, b) => (a.order ?? a.z) - (b.order ?? b.z));
  ordered.forEach((v, order) => page.append(visualElement(v, order)));
  for (const v of shown) requestData(v);
  updateBadge();
}

function prettyType(vt) {
  if (VT_TO_CHART[vt]) return CHARTS[VT_TO_CHART[vt]].label;
  const known = { kpi: "KPI", gauge: "Gauge", textbox: "Text box", image: "Image", shape: "Shape",
    actionButton: "Button", group: "Group", lineClusteredColumnComboChart: "Combo chart" };
  if (known[vt]) return known[vt];
  if (/^PBI_CV_/.test(vt)) return "Custom visual";
  if (/[0-9A-F]{32}$/i.test(vt)) return vt.replace(/[0-9A-F]{32}$/i, "") + " (custom visual)";
  return vt;
}

function visualElement(v, order) {
  const node = el("div", {
    class: "visual" + (S.selected === v.index ? " selected" : "") + (v.hidden ? " is-hidden" : "")
      + (v.type === "group" ? " is-group" : ""), "data-index": v.index,
    style: `left:${v.x}px;top:${v.y}px;width:${v.width}px;height:${v.height}px;z-index:${order + 1}`,
  });
  applyContainer(node, v);
  const title = titleElement(v);
  if (title) node.append(title);
  const body = el("div", { class: "vbody" });
  node.append(body, ...["n", "s", "e", "w", "ne", "nw", "se", "sw"].map((dir) => el("div", { class: `handle h-${dir}`, "data-dir": dir })));
  fillBody(body, v);
  node.addEventListener("pointerdown", (e) => startDrag(e, v, node));
  return node;
}

/* ---------------- report styling (theme + the visual's own formatting) ---------------- */

const PT = 4 / 3; // Power BI font sizes are points; the canvas is CSS pixels
function rgba(hex, transparency) {
  const m = /^#?([0-9a-f]{6})/i.exec(hex || "");
  if (!m) return hex || "transparent";
  const n = parseInt(m[1], 16), a = 1 - Math.min(100, Math.max(0, transparency || 0)) / 100;
  return `rgba(${n >> 16},${(n >> 8) & 255},${n & 255},${a})`;
}
function cssFont(face) {
  const f = String(face || "Segoe UI");
  return f.includes(",") ? f : `'${f}', 'Segoe UI', sans-serif`;
}
function applyContainer(node, v) {
  const st = v.style;
  if (!st) return;
  const bg = st.background, b = st.border;
  node.style.background = bg.show ? rgba(bg.color, bg.transparency) : "transparent";
  node.style.borderRadius = b.radius ? `${b.radius}px` : "";
  if (b.show) node.style.setProperty("--vborder", `${Math.max(1, b.width)}px solid ${b.color}`);
  if (st.shadow) node.classList.add("shadow");
  node.style.fontFamily = st.label.fontFamily;
}
function autoTitle(v) {
  // Power BI names fields without their table: "Revenue and Quantity by Region"
  const name = (f) => { const m = /\[([^\]]*)\]$/.exec(f.label); return m ? m[1] : f.label; };
  const isValue = (f) => f.kind === "measure" || /^(Values|Y|Indicator|Data)$/.test(f.role);
  const vals = v.fields.filter(isValue).map(name);
  const cats = v.fields.filter((f) => !isValue(f) && f.role !== "Tooltips").map(name);
  const join = (a) => (a.length > 1 ? a.slice(0, -1).join(", ") + " and " + a[a.length - 1] : a[0] || "");
  return vals.length ? join(vals) + (cats.length ? " by " + join(cats) : "") : join(cats);
}
function titleElement(v) {
  const t = v.style ? v.style.title : null;
  const text = t ? (t.text ?? v.title ?? "") || (t.show ? autoTitle(v) : "") : v.title;
  if (!text || (t && !t.show)) return null;
  const node = el("div", { class: "vtitle" }, text);
  if (t) {
    Object.assign(node.style, {
      fontSize: `${t.fontSize * PT}px`, fontFamily: t.fontFamily, color: t.color,
      fontWeight: t.bold ? "700" : "", fontStyle: t.italic ? "italic" : "",
      textAlign: t.alignment === "center" ? "center" : t.alignment === "right" ? "right" : "left",
      background: t.background || "", whiteSpace: t.wrap ? "normal" : "nowrap",
    });
  }
  return node;
}

function textboxElement(v) {
  // Paragraphs and runs with their own styles, as the report stores them (sizes in points).
  if (!v.paragraphs || !v.paragraphs.length) return el("div", { class: "textbox" }, v.text || "");
  const box = el("div", { class: "textbox rich" });
  for (const p of v.paragraphs) {
    const para = el("div", { style: `text-align:${p.align || "left"}` });
    if (!p.runs.length || p.runs.every((r) => !r.text)) para.append(el("br"));
    for (const r of p.runs) {
      const st = r.style || {}, size = parseFloat(st.fontSize);
      const css = [
        isFinite(size) ? `font-size:${(/px$/.test(st.fontSize) ? size : size * PT)}px` : "",
        st.fontWeight ? `font-weight:${st.fontWeight}` : "", st.fontStyle ? `font-style:${st.fontStyle}` : "",
        st.color ? `color:${st.color}` : "", st.fontFamily ? `font-family:${cssFont(st.fontFamily)}` : "",
        st.textDecoration ? `text-decoration:${st.textDecoration}` : "",
      ].filter(Boolean).join(";");
      para.append(el(r.url ? "a" : "span", { style: css, ...(r.url ? { href: r.url, target: "_blank" } : {}) }, r.text));
    }
    box.append(para);
  }
  return box;
}

function wireframe(v) {
  const box = el("div", { class: "placeholder" });
  const lines = [v.display_type || prettyType(v.type), ...v.fields.map((f) => f.label)];
  box.innerHTML = lines.map((l, i) => (i ? `<div>${esc(l)}</div>` : `<b>${esc(l)}</b>`)).join("");
  return box;
}

function fillBody(body, v) {
  body.innerHTML = "";
  if (v.type === "textbox") { body.append(textboxElement(v)); return; }
  if (!v.renderable || !S.live) { body.append(wireframe(v)); return; }
  const cached = S.data[dataKey(v)];
  if (cached) { drawData(body, v, cached); return; }
  body.append(el("div", { class: "loading" }, "Loading…"));
}

/* ---------------- data ---------------- */

// what a visual's numbers depend on: its binding, its sort, the report filters and the model.
// Moving, resizing or formatting a visual keeps its data; it is redrawn, not re-queried.
const dataKey = (v) => `${S.alias}|${S.page}|${v.index}|${v.type}|${JSON.stringify(v.fields)}|${JSON.stringify(v.sort || [])}|`
  + `${JSON.stringify(S.state.report_filters || [])}|${S.state.model_version || S.state.version}`;

function requestData(v) {
  if (!S.live || !v.renderable || v.type === "textbox" || S.data[dataKey(v)]) return;
  S.queue.push({ key: dataKey(v), page: S.page, index: v.index });
  pumpQueue();
}

async function pumpQueue() {
  if (S.busy) return;
  const job = S.queue.shift();
  if (!job) { if (S.loadingNote) { S.loadingNote = false; setBanner(""); } return; }
  if (S.data[job.key] || !job.key.startsWith(`${S.alias}|${S.page}|`)) { pumpQueue(); return; }
  S.busy = true;
  const slow = setTimeout(() => {
    S.loadingNote = true;
    setBanner("Loading the model into the DAX engine (once per file; under a minute for a 300 MB report).");
  }, 2500);
  try {
    S.data[job.key] = await api(`/api/data?alias=${encodeURIComponent(S.alias)}&page=${job.page}&index=${job.index}`);
  } catch (e) {
    S.data[job.key] = { kind: "message", text: e.message };
  } finally {
    clearTimeout(slow);
    S.busy = false;
  }
  if (job.page === S.page) {
    const v = currentPage().visuals.find((x) => x.index === job.index);
    const node = $(`#page .visual[data-index="${job.index}"] .vbody`);
    if (v && node) drawData(node, v, S.data[job.key]);
  }
  pumpQueue();
}

function drawData(body, v, d) {
  body.innerHTML = "";
  // the body is laid out below a title of any size; the page's own scale does not change client sizes
  const w = Math.max(40, (body.clientWidth || v.width) - 16), h = Math.max(30, (body.clientHeight || v.height) - 8);
  switch (d.kind) {
    case "card": return drawCard(body, v, d);
    case "chart": return drawChart(body, d, w, h);
    case "table": return drawTable(body, d);
    case "slicer": return drawSlicer(body, v, d);
    case "kpi": return drawKpi(body, v, d, w, h);
    case "placeholder": return body.append(wireframe(v));
    case "textbox": return;
    default: body.append(el("div", { class: "msg" }, d.text || "No data."));
  }
}

function drawCard(body, v, d) {
  if (v.type === "multiRowCard" || d.items.length > 1) {
    const box = el("div", { style: "overflow:auto;height:100%" });
    for (const it of d.items) {
      box.append(el("div", { class: "mrc-item" }, el("div", { class: "v" }, fmtValue(it.value, it.format, true) || "(Blank)"),
        el("div", { class: "muted" }, it.label)));
    }
    return body.append(box);
  }
  const it = d.items[0];
  if (d.references && d.references.length) return drawNewCardWithReferences(body, v, d, it);
  const th = (S.state && S.state.theme) || {};
  const callout = ((th.textClasses && th.textClasses.callout && th.textClasses.callout.fontSize) || 27) * PT;
  const size = Math.max(14, Math.min(callout, v.height / 2.8, v.width / 6.5));
  body.append(el("div", { class: "card-wrap" },
    el("div", { class: "card-value", style: `font-size:${size}px` }, fmtValue(it.value, it.format, true) || "(Blank)"),
    el("div", { class: "card-label" }, it.label)));
}

function drawNewCardWithReferences(body, v, d, it) {
  // New card with reference labels: the value and its label, then a row of
  // reference labels (title over value), as the new card lays them out.
  const th = (S.state && S.state.theme) || {};
  const callout = ((th.textClasses && th.textClasses.callout && th.textClasses.callout.fontSize) || 27) * PT;
  const refs = d.references;
  const room = body.clientHeight || v.height;  // below the title
  const size = Math.max(12, Math.min(callout, (room - 70) / 1.4, v.width / 7));
  const row = el("div", { class: "ref-row" });
  for (const r of refs) {
    row.append(el("div", { class: "ref" }, el("div", { class: "ref-title" }, r.label),
      el("div", { class: "ref-value" }, fmtValue(r.value, r.format || it.format, true) || "(Blank)")));
  }
  body.append(el("div", { class: "card-wrap newcard" },
    el("div", { class: "card-value", style: `font-size:${size}px` }, fmtValue(it.value, it.format, true) || "(Blank)"),
    el("div", { class: "card-label" }, it.label), row));
}

function drawTable(body, d) {
  // Power BI leaves blank cells empty and prints row-header numbers (years, codes) without grouping.
  const groups = d.groups ?? 0;
  const numeric = d.columns.map((_, i) => d.rows.some((r) => typeof r[i] === "number"));
  const cell = (c, i) => (c === null || c === undefined ? "" : i < groups ? fmtCat(c) : numeric[i] ? fmtValue(c, d.formats[i]) : fmtCat(c));
  const head = el("tr", {}, d.columns.map((c, i) => el("th", { class: numeric[i] && i >= groups ? "num" : "" }, c)));
  const rows = d.rows.map((r) => el("tr", {}, r.map((c, i) => el("td", { class: numeric[i] ? "num" : "" }, cell(c, i)))));
  const box = el("div", { class: "table-scroll" }, el("table", { class: "vtable" }, el("thead", {}, head), el("tbody", {}, rows)));
  if (d.truncated || d.note) box.append(el("div", { class: "msg" }, [d.truncated ? "First rows only. " : "", d.note || ""].join("")));
  body.append(box);
}

function drawKpi(body, v, d, w, h) {
  // The built-in KPI: indicator at the latest trend point, colored against the goal,
  // "Goal: X (±n%)" under it, and the trend as an area behind.
  const th = (S.state && S.state.theme) || {};
  const has = d.value !== null && d.value !== undefined && d.goal !== null && d.goal !== undefined;
  const good = has && d.value >= d.goal;
  const color = !has ? "#252423" : good ? (th.good || "#1AAB40") : (th.bad || "#D64554");
  const box = el("div", { class: "kpi" });
  if (d.trend && d.trend.length > 1) {
    const lo = Math.min(...d.trend), hi = Math.max(...d.trend), span = hi - lo || 1;
    const pts = d.trend.map((y, i) => `${(i / (d.trend.length - 1)) * w},${h - ((y - lo) / span) * h * 0.55}`);
    box.innerHTML = svg(w, h, `<polygon points="0,${h} ${pts.join(" ")} ${w},${h}" fill="${color}" fill-opacity="0.18"/>`
      + `<polyline points="${pts.join(" ")}" fill="none" stroke="${color}" stroke-opacity="0.45" stroke-width="1.5"/>`);
  }
  const size = Math.max(14, Math.min(((th.textClasses && th.textClasses.callout && th.textClasses.callout.fontSize) || 24) * PT, h / 2.6, w / 6));
  const text = el("div", { class: "kpi-text" },
    el("div", { class: "kpi-value", style: `font-size:${size}px;color:${color}` }, (has && !good ? "! " : "") + (fmtValue(d.value, d.format, true) || "(Blank)")));
  if (d.goal !== null && d.goal !== undefined) {
    const dist = d.goal ? ((d.value - d.goal) / Math.abs(d.goal)) * 100 : null;
    text.append(el("div", { class: "kpi-goal" }, `Goal: ${fmtValue(d.goal, d.format, true)}`
      + (dist === null || !isFinite(dist) ? "" : ` (${dist >= 0 ? "+" : ""}${dist.toFixed(2)}%)`)));
  }
  box.append(text);
  body.append(box);
}

function slicerRange(d) {
  // A Between slicer's default is {"all": [{op, value}, ...]} or one {op, value}.
  const preds = d.selected && !Array.isArray(d.selected) ? (d.selected.all || [d.selected]) : [];
  let lo = d.min, hi = d.max;
  for (const p of preds) {
    if (p.op === ">=" || p.op === ">") lo = p.value;
    if (p.op === "<=" || p.op === "<") hi = p.value;
  }
  return [lo, hi];
}

function drawSlicer(body, v, d) {
  // Drawn like Power BI's slicer for its mode (data.mode in the report): header, then a
  // dropdown box, a range (Between / Before / After) or a list / tiles (Basic).
  const st = v.slicer || { mode: d.range ? "Between" : "Basic", header: { show: true, fontSize: 12 }, items: { fontSize: 10 } };
  const hs = st.header, is = st.items;
  const wrap = el("div", { class: "slicer", style: `font-size:${is.fontSize * PT}px;font-family:${is.fontFamily || "inherit"};color:${is.color || "#252423"}` });
  if (hs.show) {
    wrap.append(el("div", { class: "slicer-head", style:
      `font-size:${hs.fontSize * PT}px;font-family:${hs.fontFamily || "inherit"};color:${hs.color || "#252423"}` }, hs.text || d.field || ""));
  }
  const mode = String(st.mode || "Basic");
  const sel = Array.isArray(d.selected) ? d.selected : [];
  if (d.range || /^(Between|Before|After)$/i.test(mode)) {
    const [lo, hi] = d.range ? slicerRange(d) : [sel[0], sel[sel.length - 1]];
    const box = (val) => el("div", { class: "slicer-box" }, el("span", {}, fmtCat(val)), el("span", { class: "slicer-icon" }, d.range ? "📅" : ""));
    const row = el("div", { class: "slicer-range" });
    if (!/^After$/i.test(mode)) row.append(box(lo));
    if (!/^Before$/i.test(mode)) row.append(box(hi));
    if (/^Between$/i.test(mode) && row.children.length === 1) row.prepend(box(lo));
    wrap.append(row);
    if (st.slider !== false && /^Between$/i.test(mode)) {
      const t = (x) => { const a = Date.parse(d.min), b = Date.parse(d.max), c = Date.parse(x);
        return isFinite(a) && isFinite(b) && isFinite(c) && b > a ? Math.min(100, Math.max(0, (c - a) / (b - a) * 100)) : null; };
      const p0 = t(lo) ?? 0, p1 = t(hi) ?? 100;
      wrap.append(el("div", { class: "slicer-slider" },
        el("div", { class: "track" }), el("div", { class: "fill", style: `left:${p0}%;width:${Math.max(0, p1 - p0)}%` }),
        el("div", { class: "knob", style: `left:${p0}%` }), el("div", { class: "knob", style: `left:${p1}%` })));
    }
    return body.append(wrap);
  }
  if (/^Dropdown$/i.test(mode)) {
    const shown = !sel.length ? "All" : sel.length === 1 ? fmtCat(sel[0]) : "Multiple selections";
    wrap.append(el("div", { class: "slicer-box dropdown" }, el("span", {}, shown), el("span", { class: "slicer-icon" }, "⌄")));
    return body.append(wrap);
  }
  const chosen = new Set(sel.map(String));
  if (st.orientation === "horizontal") {
    const tiles = el("div", { class: "slicer-tiles" });
    for (const val of d.values) tiles.append(el("div", { class: "tile" + (chosen.has(String(val)) ? " on" : "") }, fmtCat(val)));
    wrap.append(tiles);
    return body.append(wrap);
  }
  const list = el("div", { class: "slicer-list" });
  if (st.selectAll && !st.single) list.append(el("div", { class: "item" }, el("span", { class: "check" + (chosen.size ? "" : " on") }), "Select all"));
  for (const val of d.values) {
    list.append(el("div", { class: "item" }, el("span", { class: (st.single ? "radio" : "check") + (chosen.has(String(val)) ? " on" : "") }), fmtCat(val)));
  }
  wrap.append(list);
  body.append(wrap);
}

/* charts */

const svg = (w, h, inner) => `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">${inner}</svg>`;

function drawChart(body, d, w, h) {
  if (!d.categories.length) { body.append(el("div", { class: "msg" }, "No data for the current filters.")); return; }
  const t = d.type;
  let html;
  if (t === "pieChart" || t === "donutChart") html = pieSvg(d, w, h, t === "donutChart");
  else if (/barChart$/i.test(t) && !/column/i.test(t)) html = barSvg(d, w, h);
  else if (/line|area/i.test(t) && !/Column/.test(t)) html = lineSvg(d, w, h, /area/i.test(t), /stacked/i.test(t));
  else html = columnSvg(d, w, h);
  body.innerHTML = html;
  if (d.truncated) body.append(el("div", { class: "msg trunc", title: "Studio previews the first 60 categories" }, "First 60 shown"));
}

/* Axis and legend helpers shared by the column, bar and line charts. */

const _measure = document.createElement("canvas").getContext("2d");
function textW(text, size = 11) {
  _measure.font = `${size}px "Segoe UI", sans-serif`;
  return _measure.measureText(String(text)).width;
}
function clip(text, px, size = 11) {
  // shorten a label to fit px, with an ellipsis
  let t = String(text);
  if (textW(t, size) <= px) return t;
  while (t.length > 1 && textW(t + "…", size) > px) t = t.slice(0, -1);
  return t + "…";
}
function niceStep(raw) {
  const p = Math.pow(10, Math.floor(Math.log10(raw)));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= raw) return m * p;
  return 10 * p;
}
function niceDomain(lo, hi, ticks = 4) {
  // a range that includes 0 and ends on round numbers, with its tick values
  lo = Math.min(0, lo); hi = Math.max(0, hi);
  if (hi === lo) hi = lo + 1;
  const step = niceStep((hi - lo) / ticks);
  const a = Math.floor(lo / step + 1e-9) * step, b = Math.ceil(hi / step - 1e-9) * step;
  const out = [];
  for (let v = a; v <= b + step / 2; v += step) out.push(Math.abs(v) < step / 1e6 ? 0 : v);
  return { lo: a, hi: b, ticks: out };
}
function legendSvg(series, w, force) {
  // one swatch per series, wrapped onto as many lines as the width needs
  if (series.length < 2 && !force) return ["", 0];
  let x = 4, y = 2, out = "";
  series.forEach((s) => {
    const tw = Math.min(textW(s.name), w * 0.6);
    if (x > 4 && x + 14 + tw > w) { x = 4; y += 14; }
    const swatch = s.axis === "y2"
      ? `<line x1="${x}" x2="${x + 10}" y1="${y + 5}" y2="${y + 5}" stroke="${s.color}" stroke-width="2.5"/>`
      : `<rect x="${x}" y="${y}" width="9" height="9" fill="${s.color}"/>`;
    out += `${swatch}<text x="${x + 13}" y="${y + 9}">${esc(clip(s.name, w * 0.6))}</text>`;
    x += 13 + tw + 12;
  });
  return [out, y + 16];
}
function categoryLabels(cats, X, band, y, maxPx) {
  // horizontal labels, every nth when they would collide
  const widest = Math.max(...cats.map((c) => textW(fmtCat(c))), 1);
  const every = Math.max(1, Math.ceil((Math.min(widest, maxPx) + 8) / Math.max(band, 1)));
  let out = "";
  cats.forEach((c, i) => {
    if (i % every === 0) out += `<text x="${X(i)}" y="${y}" text-anchor="middle">${esc(clip(fmtCat(c), Math.max(band * every - 6, 24)))}</text>`;
  });
  return out;
}
const colorOf = (i) => PALETTE[i % PALETTE.length];

function columnSvg(d, w, h) {
  // clustered / stacked / 100% columns; negatives below a zero line; combo lines on a right axis
  const series = d.series.map((s, i) => ({ ...s, color: colorOf(i) }));
  const cols = series.filter((s) => s.axis !== "y2"), lines = series.filter((s) => s.axis === "y2");
  const combo = lines.length > 0;
  const stacked = /^(columnChart|hundredPercent|lineStackedColumn)/.test(d.type);
  const percent = /hundredPercent/.test(d.type);
  const n = d.categories.length;
  const pos = Array(n).fill(0), neg = Array(n).fill(0);
  let lo = 0, hi = 0;
  for (let i = 0; i < n; i++) {
    let p = 0, q = 0;
    for (const s of cols) { const v = s.values[i] || 0; if (v >= 0) p += v; else q += v; }
    if (percent) { lo = Math.min(lo, q ? -1 : 0); hi = 1; }
    else if (stacked) { hi = Math.max(hi, p); lo = Math.min(lo, q); }
    else for (const s of cols) { const v = s.values[i] || 0; hi = Math.max(hi, v); lo = Math.min(lo, v); }
    pos[i] = p; neg[i] = q;
  }
  const D = niceDomain(lo, hi);
  const fmtTick = (v) => fmtValue(v, percent ? "0%" : d.format, true);
  const [leg, lh] = legendSvg(series, w, combo);
  const left = Math.max(30, ...D.ticks.map((v) => textW(fmtTick(v)))) + 8;
  let D2 = null, right = 6;
  if (combo) {
    const all = lines.flatMap((s) => s.values.filter((v) => typeof v === "number"));
    D2 = niceDomain(Math.min(...all, 0), Math.max(...all, 0));
    right = Math.max(...D2.ticks.map((v) => textW(fmtValue(v, d.format2 || d.format, true)))) + 10;
  }
  const top = 6 + lh, bottom = 20, ph = Math.max(10, h - top - bottom), pw = Math.max(10, w - left - right);
  const Y = (v) => top + ph - (ph * (v - D.lo)) / (D.hi - D.lo);
  const band = pw / n, k = stacked ? 1 : Math.max(1, cols.length);
  const bw = Math.max(1, (band * 0.72) / k);
  const X = (i) => left + band * i + band / 2;
  let out = leg;
  for (const v of D.ticks) {
    out += `<line x1="${left}" x2="${left + pw}" y1="${Y(v)}" y2="${Y(v)}" stroke="${v === 0 ? "#c8c6c4" : "#eee"}"/>`
      + `<text x="${left - 5}" y="${Y(v) + 4}" text-anchor="end">${fmtTick(v)}</text>`;
  }
  for (let i = 0; i < n; i++) {
    let up = 0, down = 0;
    cols.forEach((s, j) => {
      let v = s.values[i];
      if (typeof v !== "number") return;
      if (percent) v = v / ((v >= 0 ? pos[i] : -neg[i]) || 1);
      const base = stacked ? (v >= 0 ? up : down) : 0;
      if (stacked) { if (v >= 0) up += v; else down += v; }
      const y0 = Y(base), y1 = Y(base + v);
      const x = left + band * i + band * 0.14 + (stacked ? 0 : bw * j);
      out += `<rect x="${x}" y="${Math.min(y0, y1)}" width="${bw}" height="${Math.max(0.5, Math.abs(y1 - y0))}" fill="${s.color}">`
        + `<title>${esc(fmtCat(d.categories[i]))} · ${esc(s.name)}: ${esc(fmtValue(s.values[i], d.format))}</title></rect>`;
    });
  }
  if (combo) {
    const Y2 = (v) => top + ph - (ph * (v - D2.lo)) / (D2.hi - D2.lo);
    for (const v of D2.ticks) out += `<text x="${left + pw + 5}" y="${Y2(v) + 4}">${fmtValue(v, d.format2 || d.format, true)}</text>`;
    for (const s of lines) {
      const pts = s.values.map((v, i) => (typeof v === "number" ? `${X(i)},${Y2(v)}` : null)).filter(Boolean);
      out += `<polyline points="${pts.join(" ")}" fill="none" stroke="${s.color}" stroke-width="2"/>`;
      s.values.forEach((v, i) => { if (typeof v === "number") out += `<circle cx="${X(i)}" cy="${Y2(v)}" r="2.2" fill="${s.color}"><title>${esc(fmtCat(d.categories[i]))} · ${esc(s.name)}: ${esc(fmtValue(v, d.format2 || d.format))}</title></circle>`; });
    }
  }
  out += categoryLabels(d.categories, X, band, top + ph + 14, 120);
  return svg(w, h, out);
}

function barSvg(d, w, h) {
  // horizontal bars: clustered / stacked / 100%, negatives to the left of zero
  const series = d.series.map((s, i) => ({ ...s, color: colorOf(i) }));
  const stacked = /^(barChart|hundredPercent)/.test(d.type);
  const percent = /hundredPercent/.test(d.type);
  const n = d.categories.length;
  const pos = Array(n).fill(0), neg = Array(n).fill(0);
  let lo = 0, hi = 0;
  for (let i = 0; i < n; i++) {
    for (const s of series) { const v = s.values[i] || 0; if (v >= 0) pos[i] += v; else neg[i] += v; if (!stacked) { hi = Math.max(hi, v); lo = Math.min(lo, v); } }
    if (stacked) { hi = Math.max(hi, percent ? 1 : pos[i]); lo = Math.min(lo, percent ? (neg[i] ? -1 : 0) : neg[i]); }
  }
  const D = niceDomain(lo, hi);
  const [leg, lh] = legendSvg(series, w);
  const left = Math.min(w * 0.38, Math.max(40, ...d.categories.map((c) => textW(fmtCat(c)))) + 10);
  const top = 4 + lh, bottom = 18, pw = Math.max(10, w - left - 12), ph = Math.max(10, h - top - bottom);
  const X = (v) => left + (pw * (v - D.lo)) / (D.hi - D.lo);
  const band = ph / n, k = stacked ? 1 : series.length;
  const bh = Math.max(1, (band * 0.72) / k);
  let out = leg;
  for (const v of D.ticks) {
    out += `<line x1="${X(v)}" x2="${X(v)}" y1="${top}" y2="${top + ph}" stroke="${v === 0 ? "#c8c6c4" : "#eee"}"/>`
      + `<text x="${X(v)}" y="${h - 4}" text-anchor="middle">${fmtValue(v, percent ? "0%" : d.format, true)}</text>`;
  }
  for (let i = 0; i < n; i++) {
    let right = 0, leftAcc = 0;
    series.forEach((s, j) => {
      let v = s.values[i];
      if (typeof v !== "number") return;
      if (percent) v = v / ((v >= 0 ? pos[i] : -neg[i]) || 1);
      const base = stacked ? (v >= 0 ? right : leftAcc) : 0;
      if (stacked) { if (v >= 0) right += v; else leftAcc += v; }
      const x0 = X(base), x1 = X(base + v);
      const y = top + band * i + band * 0.14 + (stacked ? 0 : bh * j);
      out += `<rect x="${Math.min(x0, x1)}" y="${y}" width="${Math.max(0.5, Math.abs(x1 - x0))}" height="${bh}" fill="${s.color}">`
        + `<title>${esc(fmtCat(d.categories[i]))} · ${esc(s.name)}: ${esc(fmtValue(s.values[i], d.format))}</title></rect>`;
    });
    if (band >= 9) out += `<text x="${left - 6}" y="${top + band * i + band / 2 + 4}" text-anchor="end">${esc(clip(fmtCat(d.categories[i]), left - 10))}</text>`;
  }
  return svg(w, h, out);
}

function lineSvg(d, w, h, area, stacked) {
  const series = d.series.map((s, i) => ({ ...s, color: colorOf(i) }));
  const n = d.categories.length;
  const sums = Array(n).fill(0);
  const vals = series.map((s) => s.values.map((v, i) => (stacked ? (sums[i] += v || 0) : v)));
  const all = vals.flat().filter((v) => typeof v === "number");
  const D = niceDomain(Math.min(...all, 0), Math.max(...all, 0));
  const [leg, lh] = legendSvg(series, w);
  const left = Math.max(30, ...D.ticks.map((v) => textW(fmtValue(v, d.format, true)))) + 8;
  const top = 6 + lh, bottom = 20, ph = Math.max(10, h - top - bottom), pw = Math.max(10, w - left - 10);
  const X = (i) => left + (n === 1 ? pw / 2 : (pw * i) / (n - 1));
  const Y = (v) => top + ph - (ph * (v - D.lo)) / (D.hi - D.lo);
  let out = leg;
  for (const v of D.ticks) {
    out += `<line x1="${left}" x2="${left + pw}" y1="${Y(v)}" y2="${Y(v)}" stroke="${v === 0 ? "#c8c6c4" : "#eee"}"/>`
      + `<text x="${left - 5}" y="${Y(v) + 4}" text-anchor="end">${fmtValue(v, d.format, true)}</text>`;
  }
  vals.forEach((vs, j) => {
    const pts = vs.map((v, i) => (typeof v === "number" ? `${X(i)},${Y(v)}` : null)).filter(Boolean);
    if (!pts.length) return;
    if (area) out += `<polygon points="${X(0)},${Y(0)} ${pts.join(" ")} ${X(n - 1)},${Y(0)}" fill="${series[j].color}" opacity=".3"/>`;
    out += `<polyline points="${pts.join(" ")}" fill="none" stroke="${series[j].color}" stroke-width="2"/>`;
  });
  out += categoryLabels(d.categories, X, n > 1 ? pw / (n - 1) : pw, top + ph + 14, 110);
  return svg(w, h, out);
}

function pieSvg(d, w, h, donut) {
  const vals = d.series[0].values.map((v) => Math.max(0, v || 0));
  const total = vals.reduce((a, b) => a + b, 0) || 1;
  const legendW = Math.min(160, w * 0.38);
  const r = Math.max(10, Math.min((w - legendW) / 2, h / 2) - 6), cx = r + 6, cy = h / 2;
  let a0 = -Math.PI / 2, out = "";
  vals.forEach((v, i) => {
    const a1 = a0 + (2 * Math.PI * v) / total;
    const large = a1 - a0 > Math.PI ? 1 : 0;
    const p = (a) => `${cx + r * Math.cos(a)},${cy + r * Math.sin(a)}`;
    const path = vals.length === 1 ? `M${cx - r},${cy}a${r},${r} 0 1,0 ${2 * r},0a${r},${r} 0 1,0 ${-2 * r},0`
      : `M${cx},${cy}L${p(a0)}A${r},${r} 0 ${large} 1 ${p(a1)}Z`;
    out += `<path d="${path}" fill="${PALETTE[i % PALETTE.length]}" stroke="#fff"><title>${esc(fmtCat(d.categories[i]))}: ${esc(fmtValue(v, d.format))} (${((100 * v) / total).toFixed(1)}%)</title></path>`;
    a0 = a1;
  });
  if (donut) out += `<circle cx="${cx}" cy="${cy}" r="${r * 0.55}" fill="#fff"/>`;
  const lx = 2 * r + 20;
  d.categories.slice(0, Math.floor(h / 15)).forEach((c, i) => {
    out += `<rect x="${lx}" y="${6 + i * 15}" width="9" height="9" fill="${PALETTE[i % PALETTE.length]}"/><text x="${lx + 13}" y="${14 + i * 15}">${esc(fmtCat(c).slice(0, 20))}</text>`;
  });
  return svg(w, h, out);
}

/* ---------------- selection, drag, resize, delete ---------------- */

function updateBadge(v) {
  // position and size of the selected visual, outside the scaled page so it stays legible
  const badge = $("#sel-badge");
  const pg = currentPage();
  v = v || (pg && S.selected !== null ? pg.visuals.find((x) => x.index === S.selected) : null);
  if (!v || !S.alias) { badge.hidden = true; return; }
  badge.hidden = false;
  badge.textContent = `${Math.round(v.width)} × ${Math.round(v.height)}   at ${Math.round(v.x)}, ${Math.round(v.y)}`;
  badge.style.left = `${v.x * S.scale - 2}px`;
  badge.style.top = `${v.y * S.scale}px`;
}

function select(index) {
  S.selected = index;
  document.querySelectorAll("#page .visual").forEach((n) => n.classList.toggle("selected", +n.dataset.index === index));
  const v = index === null ? null : currentPage().visuals.find((x) => x.index === index);
  const chart = v && VT_TO_CHART[v.type];
  if (v && chart) {
    S.editing = v.index;
    S.build = { chart, category: [], values: [], legend: [], references: [] };
    for (const f of v.fields) {
      const ref = fieldRef(f.kind === "measure" ? "measure" : "column", f.table, f.name);
      const item = { ref, kind: f.kind === "measure" ? "measure" : "column", label: f.label };
      if (f.kind === "level") continue;
      if (["Category", "Rows"].includes(f.role) || (chart === "slicer")) S.build.category.push(item);
      else if (["Series", "Columns"].includes(f.role)) S.build.legend.push(item);
      else S.build.values.push(item);
    }
    for (const r of v.references || []) S.build.references.push({ ref: fieldRef("measure", r.table, r.name), kind: "measure", label: r.label });
    $("#viz-title").value = v.title || "";
  } else {
    S.editing = null;
  }
  renderBuilder();
  renderSelection();
}

function renderSelection() {
  const box = $("#selected-info");
  box.innerHTML = "";
  const pg = currentPage();
  const v = pg && S.selected !== null ? pg.visuals.find((x) => x.index === S.selected) : null;
  updateBadge();
  if (!v) return;
  box.append(el("div", { class: "section-head" }, el("b", {}, v.display_type || prettyType(v.type)),
    el("span", { class: "readout" }, `${Math.round(v.width)} × ${Math.round(v.height)} at ${Math.round(v.x)}, ${Math.round(v.y)}`)));
  if (!VT_TO_CHART[v.type]) {
    for (const f of v.fields) box.append(el("div", { class: "fld" }, f.label));
    box.append(el("div", { class: "fld" }, "This type can be moved, resized, formatted or deleted here; its fields are edited in Power BI Desktop."));
  }
  box.append(formatSection(v));
  box.append(el("div", { class: "row" },
    el("button", { onclick: () => startPainter(v.index), title: "Then click the visuals to format. Esc to finish." }, "Copy format to…"),
    el("span", { class: "spacer" }),
    el("button", { class: "danger", onclick: () => deleteVisual(v.index) }, "Delete")));
}

function snap(n) { return Math.round(n / GRID) * GRID; }

function startDrag(e, v, node) {
  if (e.button !== 0) return;
  if (S.painter !== undefined && S.painter !== null) { e.preventDefault(); paintOnto(v.index); return; }
  e.preventDefault();
  if (S.selected !== v.index) select(v.index);
  const dir = e.target.dataset && e.target.dataset.dir;  // a resize handle: n, s, e, w or a corner
  const start = { x: e.clientX, y: e.clientY, l: v.x, t: v.y, w: v.width, h: v.height };
  const pg = currentPage();
  let moved = false, frame = 0;
  S.dragging = true;
  node.setPointerCapture(e.pointerId);
  const body = node.querySelector(".vbody");
  const redraw = () => {
    // redraw from the data already fetched, at the new size (charts would stretch otherwise)
    frame = 0;
    const d = S.data[dataKey(v)];
    if (d && body && S.live) drawData(body, v, d);
  };
  const onMove = (ev) => {
    const dx = (ev.clientX - start.x) / S.scale, dy = (ev.clientY - start.y) / S.scale;
    if (Math.abs(dx) + Math.abs(dy) > 2) moved = true;
    if (!moved) return;
    const g = ev.altKey ? (n) => Math.round(n) : snap;  // Alt: no grid
    if (dir) {
      let { l, t, w, h } = start;
      if (dir.includes("e")) w = Math.max(40, g(start.l + start.w + dx) - start.l);
      if (dir.includes("s")) h = Math.max(30, g(start.t + start.h + dy) - start.t);
      if (dir.includes("w")) { l = Math.min(g(start.l + dx), start.l + start.w - 40); w = start.l + start.w - l; }
      if (dir.includes("n")) { t = Math.min(g(start.t + dy), start.t + start.h - 30); h = start.t + start.h - t; }
      l = Math.max(0, l); t = Math.max(0, t);
      w = Math.min(w, pg.width - l);
      Object.assign(v, { x: l, y: t, width: w, height: h });
      if (!frame) frame = requestAnimationFrame(redraw);
    } else {
      v.x = Math.max(0, Math.min(pg.width - v.width, g(start.l + dx)));
      v.y = Math.max(0, g(start.t + dy));
    }
    Object.assign(node.style, { left: v.x + "px", top: v.y + "px", width: v.width + "px", height: v.height + "px" });
    updateBadge(v);
  };
  const onUp = async () => {
    node.removeEventListener("pointermove", onMove);
    node.removeEventListener("pointerup", onUp);
    S.dragging = false;
    if (!moved) return;
    await saveBox(v);
  };
  node.addEventListener("pointermove", onMove);
  node.addEventListener("pointerup", onUp);
}

async function saveBox(v) {
  try {
    await api("/api/visual/move", { alias: S.alias, page: S.page, index: v.index,
      box: { x: v.x, y: v.y, width: v.width, height: v.height } });
    await refreshState();
  } catch (err) { toast(err.message); await refreshState(); }
}

// Arrow keys nudge the selected visual (Shift: 10 px); with Alt they resize it.
let nudgeTimer = null;
function nudge(e) {
  const pg = currentPage();
  const v = pg && pg.visuals.find((x) => x.index === S.selected);
  if (!v) return false;
  const step = e.shiftKey ? 10 : 1;
  const d = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[e.key];
  if (!d) return false;
  if (e.altKey) { v.width = Math.max(40, Math.min(pg.width - v.x, v.width + d[0])); v.height = Math.max(30, v.height + d[1]); }
  else { v.x = Math.max(0, Math.min(pg.width - v.width, v.x + d[0])); v.y = Math.max(0, v.y + d[1]); }
  const node = $(`#page .visual[data-index="${v.index}"]`);
  if (node) {
    Object.assign(node.style, { left: v.x + "px", top: v.y + "px", width: v.width + "px", height: v.height + "px" });
    if (e.altKey) { const data = S.data[dataKey(v)]; const body = node.querySelector(".vbody"); if (data && body && S.live) drawData(body, v, data); }
  }
  updateBadge(v);
  clearTimeout(nudgeTimer);
  nudgeTimer = setTimeout(() => saveBox(v), 400);  // one save after the keys stop
  return true;
}

async function deleteVisual(index) {
  const v = currentPage().visuals.find((x) => x.index === index);
  if (!v || !confirm(`Delete this ${prettyType(v.type)}?`)) return;
  try {
    await api("/api/visual/delete", { alias: S.alias, page: S.page, index });
    S.selected = null; S.editing = null; S.data = {};
    await refreshState();
    renderBuilder();
  } catch (e) { toast(e.message); }
}

document.addEventListener("keydown", (e) => {
  const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName) || !$("#modal").hidden;
  if (typing) return;
  if ((e.key === "Delete" || e.key === "Backspace") && S.selected !== null) { e.preventDefault(); deleteVisual(S.selected); }
  if (e.key.startsWith("Arrow") && S.selected !== null && nudge(e)) e.preventDefault();
  if (e.key === "Escape") { if (S.painter !== null && S.painter !== undefined) stopPainter(); else select(null); }
});
$("#canvas-scroll").addEventListener("pointerdown", (e) => {
  if (e.target.id === "canvas-scroll" || e.target.id === "page") select(null);
});

/* ---------------- fields pane ---------------- */

function fieldRef(kind, table, name) {
  const col = name.replace(/]/g, "]]");
  return kind === "measure" ? `[${col}]` : `'${table.replace(/'/g, "''")}'[${col}]`;
}

function renderFields() {
  const tree = $("#field-tree");
  tree.innerHTML = "";
  if (!S.fields) return;
  const q = $("#field-search").value.trim().toLowerCase();
  for (const t of S.fields.tables) {
    const cols = t.columns.filter((c) => !q || c.name.toLowerCase().includes(q) || t.name.toLowerCase().includes(q));
    const meas = t.measures.filter((m) => !q || m.toLowerCase().includes(q) || t.name.toLowerCase().includes(q));
    if (!cols.length && !meas.length) continue;
    const det = el("details", { class: "tbl", open: q ? true : undefined },
      el("summary", {}, el("span", { class: "name", title: t.name }, t.name), el("button", {
        class: "add-measure", title: `New measure in ${t.name}`,
        onclick: (e) => { e.preventDefault(); openMeasureEditor(null, t.name); },
      }, "+ measure")));
    for (const m of meas) det.append(fieldItem("measure", t.name, m));
    for (const c of cols) det.append(fieldItem("column", t.name, c.name, c.hidden, c.type));
    tree.append(det);
  }
}

function fieldItem(kind, table, name, hidden, type) {
  const item = el("div", {
    class: `fitem ${kind}${hidden ? " hidden-col" : ""}`, draggable: "true",
    title: kind === "measure" ? `[${name}] — click to edit` : `${table}[${name}] (${type})${hidden ? " — hidden" : ""}`,
  }, name);
  item.addEventListener("dragstart", (e) => {
    e.dataTransfer.setData("application/x-pbix-field", JSON.stringify({ kind, table, name }));
    e.dataTransfer.effectAllowed = "copy";
  });
  if (kind === "measure") item.addEventListener("click", () => openMeasureEditor(name));
  else item.addEventListener("click", () => openColumnEditor(table, name));
  return item;
}
$("#field-search").addEventListener("input", renderFields);

/* ---------------- visual builder ---------------- */

function renderBuilder() {
  const types = $("#viz-types");
  types.innerHTML = "";
  for (const [key, c] of Object.entries(CHARTS)) {
    types.append(el("button", {
      class: S.build.chart === key ? "active" : "", title: c.label, role: "radio",
      "aria-label": c.label, "aria-checked": S.build.chart === key ? "true" : "false",
      onclick: () => { S.build.chart = key; renderBuilder(); },
      html: `<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true">${ICONS[key]}</svg>`,
    }));
  }
  $("#viz-name").textContent = CHARTS[S.build.chart].label;
  const chart = CHARTS[S.build.chart];
  const labels = { ...WELL_LABELS.default, ...(WELL_LABELS[S.build.chart] || {}) };
  const wells = $("#wells");
  wells.innerHTML = "";
  for (const w of ["category", "legend", "values", "references"]) {
    if (!chart.wells.includes(w)) { S.build[w] = []; continue; }
    const box = el("div", { class: "well" }, el("div", { class: "well-title" }, labels[w]));
    for (const [i, item] of S.build[w].entries()) {
      box.append(el("span", { class: "chip", title: item.label }, el("span", {}, item.label),
        el("button", { title: `Remove ${item.label}`, "aria-label": `Remove ${item.label}`,
          onclick: () => { S.build[w].splice(i, 1); renderBuilder(); } }, "×")));
    }
    if (!S.build[w].length) {
      const wants = w === "category" || w === "legend" ? "a column"
        : ["table", "multi_row_card"].includes(S.build.chart) && w === "values" ? "columns or measures" : "a measure";
      box.append(el("div", { class: "hint" }, `Drop ${wants} from Data`));
    }
    box.addEventListener("dragover", (e) => { e.preventDefault(); box.classList.add("over"); });
    box.addEventListener("dragleave", () => box.classList.remove("over"));
    box.addEventListener("drop", (e) => { e.preventDefault(); box.classList.remove("over"); dropOnWell(e, w); });
    wells.append(box);
  }
  const mode = $("#viz-mode");
  mode.innerHTML = S.editing !== null ? "Editing the selected visual. <b>Esc</b> starts a new one." : "";
  mode.className = "muted";
  $("#btn-apply").textContent = S.editing !== null ? "Apply to visual" : "Add to page";
  $("#viz-error").hidden = true;
}

function dropOnWell(e, well) {
  const raw = e.dataTransfer.getData("application/x-pbix-field");
  if (!raw) return;
  const f = JSON.parse(raw);
  const chart = S.build.chart;
  if ((well === "category" || well === "legend") && f.kind === "measure") return toast("Axis, legend, rows and columns need a column.");
  if (well === "references" && f.kind !== "measure") return toast("A reference label shows a measure, e.g. last year's value.");
  if (well === "values" && f.kind === "column" && !["table", "multi_row_card"].includes(chart)) {
    return toast("Values need a measure here. Create one with + measure (e.g. SUM of the column).");
  }
  const single = (well === "category" && chart !== "matrix") || well === "legend"
    || (well === "values" && (chart === "card" || chart === "new_card"));
  const item = { ref: fieldRef(f.kind, f.table, f.name), kind: f.kind,
    label: f.kind === "measure" ? f.name : `${f.table}[${f.name}]` };
  if (single) S.build[well] = [item];
  else if (!S.build[well].some((x) => x.ref === item.ref)) S.build[well].push(item);
  renderBuilder();
}

async function applyBuilder() {
  const b = S.build;
  const body = {
    alias: S.alias, page: S.page, chart: b.chart, title: $("#viz-title").value.trim(),
    category: b.category.map((x) => x.ref)[0] || "", legend: b.legend.map((x) => x.ref)[0] || "",
    values: b.values.map((x) => x.ref), references: (b.references || []).map((x) => x.ref),
  };
  const err = $("#viz-error");
  err.hidden = true;
  const old = S.editing !== null ? currentPage().visuals.find((x) => x.index === S.editing) : null;
  if (old) Object.assign(body, { x: Math.round(old.x), y: Math.round(old.y), width: Math.round(old.width), height: Math.round(old.height) });
  try {
    const res = await api("/api/visual/add", body);
    if (old) await api("/api/visual/delete", { alias: S.alias, page: S.page, index: old.index });
    S.data = {};
    await refreshState();
    const newIndex = old ? currentPage().visuals.length - 1 : currentPage().visuals.length - 1;
    select(newIndex);
    toast(res.message.split("\n")[0]);
  } catch (e) { err.textContent = e.message; err.hidden = false; }
}
$("#btn-apply").addEventListener("click", applyBuilder);
$("#btn-clear").addEventListener("click", () => {
  S.build = { chart: S.build.chart, category: [], values: [], legend: [], references: [] };
  $("#viz-title").value = "";
  select(null);
});

/* drop a field straight onto the page: measure -> new card, column -> table */
const pageEl = $("#page");
pageEl.addEventListener("dragover", (e) => { e.preventDefault(); pageEl.classList.add("drop-target"); });
pageEl.addEventListener("dragleave", () => pageEl.classList.remove("drop-target"));
pageEl.addEventListener("drop", async (e) => {
  e.preventDefault();
  pageEl.classList.remove("drop-target");
  const raw = e.dataTransfer.getData("application/x-pbix-field");
  if (!raw || !S.alias) return;
  const f = JSON.parse(raw);
  const rect = pageEl.getBoundingClientRect();
  const x = snap((e.clientX - rect.left) / S.scale), y = snap((e.clientY - rect.top) / S.scale);
  const ref = fieldRef(f.kind, f.table, f.name);
  const body = f.kind === "measure"
    ? { alias: S.alias, page: S.page, chart: "new_card", values: [ref], x, y }
    : { alias: S.alias, page: S.page, chart: "table", values: [ref], x, y };
  try {
    await api("/api/visual/add", body);
    await refreshState();
    select(currentPage().visuals.length - 1);
  } catch (err) { toast(err.message); }
});

/* ---------------- measure editor ---------------- */

function modal(title, body, actions) {
  $("#modal-title").textContent = title;
  const b = $("#modal-body");
  b.innerHTML = "";
  b.append(body);
  const a = $("#modal-actions");
  a.innerHTML = "";
  a.append(...actions);
  $("#modal").hidden = false;
}
const closeModal = () => { $("#modal").hidden = true; };

async function openMeasureEditor(name, table) {
  let m = { name: "", table: table || "", expression: "", format: "" };
  if (name) {
    try { m = await api(`/api/measure?alias=${encodeURIComponent(S.alias)}&name=${encodeURIComponent(name)}`); }
    catch (e) { return toast(e.message); }
  }
  const tables = S.fields.tables.map((t) => t.name);
  if (!m.table) m.table = tables.find((t) => /measure/i.test(t)) || tables[0];
  const nameIn = el("input", { type: "text", value: m.name, disabled: !!name, placeholder: "Measure name" });
  const tableIn = el("select", { disabled: !!name }, tables.map((t) => el("option", { value: t, selected: t === m.table }, t)));
  const fmtIn = el("input", { type: "text", value: m.format, placeholder: "#,0  |  #,0.00  |  0.0%" });
  const dax = el("textarea", { spellcheck: "false" });
  dax.value = m.expression;
  const msg = el("div", {});
  const check = async () => {
    const r = await api("/api/validate", { alias: S.alias, expression: dax.value });
    msg.innerHTML = r.errors.length ? `<div class="error">${esc(r.errors.join("\n"))}</div>`
      : `<div class="ok">DAX check passed.</div>`;
    if (r.warnings.length) msg.innerHTML += `<div class="warn">${esc(r.warnings.join("\n"))}</div>`;
    return !r.errors.length;
  };
  const save = async () => {
    try {
      const res = await api("/api/measure", {
        alias: S.alias, mode: name ? "update" : "add", name: name || nameIn.value.trim(),
        table: tableIn.value, expression: dax.value, format: fmtIn.value.trim(),
      });
      closeModal();
      toast(res.message.split("\n")[0]);
      S.data = {};
      await Promise.all([refreshFields(), refreshState()]);
    } catch (e) { msg.innerHTML = `<div class="error">${esc(e.message)}</div>`; }
  };
  dax.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) save(); });
  const body = el("div", {},
    el("div", { class: "grid2" },
      el("label", { class: "field-label" }, "Name", nameIn),
      el("label", { class: "field-label" }, "Home table", tableIn)),
    el("label", { class: "field-label" }, "DAX (Ctrl+Enter saves)", dax),
    el("label", { class: "field-label" }, "Format string", fmtIn), msg);
  modal(name ? `Edit [${name}]` : "New measure", body, [
    el("button", { class: "ghost", onclick: closeModal }, "Cancel"),
    el("button", { onclick: check }, "Check DAX"),
    el("button", { class: "primary", onclick: save }, name ? "Save" : "Add measure"),
  ]);
  (name ? dax : nameIn).focus();
}
$("#btn-new-measure").addEventListener("click", () => S.alias && S.fields && openMeasureEditor(null));

/* ---------------- save ---------------- */

$("#btn-save").addEventListener("click", async () => {
  if (!S.alias) return;
  if (S.desktop && window.pywebview && window.pywebview.api) {
    let target = "";
    try { target = await window.pywebview.api.save_pbix(S.state.file.replace(/\.pbix$/i, " - edited.pbix")); }
    catch (e) { target = prompt("The save dialog failed. Full path of the new .pbix file:", S.state.file.replace(/\.pbix$/i, " - edited.pbix")) || ""; }
    if (!target) return;
    try {
      const res = await api("/api/save", { alias: S.alias, file: target, overwrite: true });
      toast(res.message.split("\n")[0], 6000); await refreshState(); loadFiles();
    } catch (e) { toast(e.message, 8000); }
    return;
  }
  const stem = S.state.file.replace(/\.pbix$/i, "");
  const nameIn = el("input", { type: "text", value: `${stem} - edited.pbix`, style: "width:100%" });
  const where = S.desktop ? "Full path of the new file" : "File name in the workspace";
  const over = el("input", { type: "checkbox" });
  const msg = el("div", {});
  modal("Save as", el("div", {},
    el("label", { class: "field-label" }, where, nameIn),
    el("label", { class: "row" }, over, "Overwrite if it exists (a backup is kept)"),
    el("p", { class: "muted" }, "Open the saved file in Power BI Desktop (Report Server) to review it before publishing."), msg), [
    el("button", { class: "ghost", onclick: closeModal }, "Cancel"),
    el("button", { class: "primary", onclick: async () => {
      try {
        const res = await api("/api/save", { alias: S.alias, file: nameIn.value.trim(), overwrite: over.checked });
        closeModal(); toast(res.message.split("\n")[0], 6000); await refreshState(); loadFiles();
      } catch (e) { msg.innerHTML = `<div class="error">${esc(e.message)}</div>`; }
    } }, "Save"),
  ]);
});

/* ---------------- boot ---------------- */

$("#file-select").addEventListener("change", (e) => openFile(e.target.value));
$("#live-data").addEventListener("change", (e) => { S.live = e.target.checked; renderPage(); });
$("#show-hidden").addEventListener("change", (e) => {
  S.showHidden = e.target.checked;
  const sel = currentPage() && currentPage().visuals.find((v) => v.index === S.selected);
  if (sel && sel.hidden && !S.showHidden) select(null);
  renderPage();
});
window.addEventListener("resize", () => { placeGrips(); if (S.state) renderPage(); });

// ---- Resizable right-hand panes: drag the left edge of Build/Assistant or Data -----------------
const PANE_MIN = { viz: 220, data: 180 };
const CANVAS_MIN = 320;
const paneEl = (k) => $(k === "viz" ? "#viz-pane" : "#data-pane");

function placeGrips() {
  const ws = $("#workspace");
  document.querySelectorAll(".col-grip").forEach((g) => {
    g.style.left = (paneEl(g.dataset.pane).getBoundingClientRect().left - ws.getBoundingClientRect().left) + "px";
  });
}

function setPaneWidth(k, px) {
  const ws = $("#workspace");
  const other = paneEl(k === "viz" ? "data" : "viz").getBoundingClientRect().width;
  const max = Math.max(PANE_MIN[k], ws.getBoundingClientRect().width - other - CANVAS_MIN);
  const w = Math.round(Math.max(PANE_MIN[k], Math.min(max, px)));
  ws.style.setProperty(k === "viz" ? "--viz-w" : "--data-w", w + "px");
  return w;
}

let paneRender = 0;
function afterPaneResize() {
  placeGrips();
  cancelAnimationFrame(paneRender);
  paneRender = requestAnimationFrame(() => { if (S.state) renderPage(); });
}

function savePaneWidths() {
  const widths = {};
  for (const k of ["viz", "data"]) {
    const v = $("#workspace").style.getPropertyValue(k === "viz" ? "--viz-w" : "--data-w");
    if (v) widths[k] = parseInt(v, 10);
  }
  api("/api/settings", { pane_widths: widths }).catch(() => {});
}

document.querySelectorAll(".col-grip").forEach((grip) => {
  const k = grip.dataset.pane;
  grip.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    grip.setPointerCapture(e.pointerId);
    grip.classList.add("dragging");
    document.body.classList.add("col-resizing");
    const right = paneEl(k).getBoundingClientRect().right;
    const move = (ev) => { setPaneWidth(k, right - ev.clientX); afterPaneResize(); };
    const up = () => {
      grip.removeEventListener("pointermove", move);
      grip.removeEventListener("pointerup", up);
      grip.removeEventListener("pointercancel", up);
      grip.classList.remove("dragging");
      document.body.classList.remove("col-resizing");
      savePaneWidths();
    };
    grip.addEventListener("pointermove", move);
    grip.addEventListener("pointerup", up);
    grip.addEventListener("pointercancel", up);
  });
  grip.addEventListener("dblclick", () => {
    $("#workspace").style.removeProperty(k === "viz" ? "--viz-w" : "--data-w");
    afterPaneResize();
    savePaneWidths();
  });
  grip.addEventListener("keydown", (e) => {  // arrows resize from the keyboard, Shift for bigger steps
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    const step = (e.shiftKey ? 40 : 10) * (e.key === "ArrowLeft" ? 1 : -1);
    setPaneWidth(k, paneEl(k).getBoundingClientRect().width + step);
    afterPaneResize();
    savePaneWidths();
  });
});

api("/api/settings").then((st) => {
  const w = st.pane_widths || {};
  for (const k of ["viz", "data"]) if (w[k]) setPaneWidth(k, w[k]);
  afterPaneResize();
}).catch(() => placeGrips());
placeGrips();

setInterval(async () => {
  if (!S.alias || S.dragging || !$("#modal").hidden || document.hidden) return;
  try {
    const { version } = await api("/api/version?alias=" + encodeURIComponent(S.alias));
    if (S.state && version !== S.state.version) { await refreshState(); await refreshFields(); }
  } catch { /* server restarting */ }
}, 3000);

function setNoFile(on) {
  // before a report is open, say so on the canvas and leave the panes inert
  document.body.classList.toggle("no-file", on);
  $("#empty").hidden = !on;
}
$("#empty-open").addEventListener("click", () => {
  if (S.desktop) return openFile("__open__");
  const sel = $("#file-select");
  sel.focus();
  if (sel.showPicker) { try { sel.showPicker(); } catch { /* not allowed here */ } }
});

setNoFile(true);
renderBuilder();
loadFiles().catch((e) => setBanner(e.message, true));

/* ---------------- jobs ---------------- */

async function runJob(path, body, label) {
  setBanner(label + "…");
  try {
    const { job } = await api(path, body);
    for (;;) {
      await new Promise((r) => setTimeout(r, 700));
      const st = await api("/api/job?id=" + job);
      if (st.status === "done") { setBanner(""); return st.result; }
      if (st.status === "error") throw new Error(st.message);
    }
  } catch (e) { setBanner(""); throw e; }
}

/* ---------------- model dialog ---------------- */

function daxBox(value = "") {
  const t = el("textarea", { spellcheck: "false" });
  t.value = value;
  return t;
}

async function checkDax(text, out) {
  const r = await api("/api/validate", { alias: S.alias, expression: text });
  out.innerHTML = r.errors.length ? `<div class="error">${esc(r.errors.join("\n"))}</div>` : `<div class="ok">DAX check passed.</div>`;
  return !r.errors.length;
}

async function openModel(tab = "relationships") {
  if (!S.alias) return;
  let model;
  try { model = await api("/api/model?alias=" + encodeURIComponent(S.alias)); } catch (e) { return toast(e.message); }
  const tables = model.tables.map((t) => t.name);
  const tabs = el("div", { class: "tabs" });
  const body = el("div", {});
  const msg = el("div", {});
  const show = (name) => {
    tabs.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    body.innerHTML = ""; msg.innerHTML = "";
    body.append(views[name]());
  };
  const colOptions = () => model.tables.flatMap((t) => t.columns.map((c) => `'${t.name.replace(/'/g, "''")}'[${c.name}]`));
  const run = async (path, payload, label, after) => {
    msg.innerHTML = "";
    try {
      const r = await runJob(path, { alias: S.alias, ...payload }, label);
      closeModal(); toast(r.message, 7000);
      S.data = {}; await Promise.all([refreshFields(), refreshState()]);
      if (after) after();
    } catch (e) { msg.innerHTML = `<div class="error">${esc(e.message)}</div>`; }
  };
  const views = {
    relationships: () => {
      const list = el("table", { class: "vtable" }, el("thead", {}, el("tr", {}, el("th", {}, "From (many)"), el("th", {}, "To (one)"), el("th", {}, "Active"), el("th", {}, "Direction"))),
        el("tbody", {}, model.relationships.map((r) => el("tr", {}, el("td", {}, r.from), el("td", {}, r.to), el("td", {}, r.active ? "yes" : "no"), el("td", {}, r.both ? "both" : "single")))));
      const fromIn = el("input", { list: "cols-dl", placeholder: "'Fact'[key]", style: "width:100%" });
      const toIn = el("input", { list: "cols-dl", placeholder: "'Dim'[key]", style: "width:100%" });
      const both = el("input", { type: "checkbox" });
      const dl = el("datalist", { id: "cols-dl" }, colOptions().map((c) => el("option", { value: c })));
      return el("div", {}, el("div", { style: "max-height:220px;overflow:auto" }, list),
        el("h4", {}, "New relationship"), dl,
        el("div", { class: "grid2" }, el("label", { class: "field-label" }, "From column (many side)", fromIn),
          el("label", { class: "field-label" }, "To column (one side, unique)", toIn)),
        el("label", { class: "row" }, both, "Cross-filter in both directions"),
        el("p", { class: "muted" }, "Created inactive if an active path already connects the two tables."),
        el("div", { class: "row end" }, el("button", { class: "primary", onclick: () =>
          run("/api/model/relationship", { from: fromIn.value.trim(), to: toIn.value.trim(), both: both.checked }, "Adding relationship") }, "Add relationship")));
    },
    column: () => {
      const tableIn = el("select", {}, tables.map((t) => el("option", { value: t }, t)));
      const nameIn = el("input", { type: "text", placeholder: "Column name" });
      const dax = daxBox();
      const check = el("div", {});
      return el("div", {}, el("div", { class: "grid2" }, el("label", { class: "field-label" }, "Table", tableIn),
        el("label", { class: "field-label" }, "Name", nameIn)),
        el("label", { class: "field-label" }, "DAX, evaluated for each row (e.g. Sales[Qty] * Sales[Price])", dax), check,
        el("p", { class: "muted" }, "Computed in place. Tables over 1,048,576 rows: add the column in Power BI Desktop."),
        el("div", { class: "row end" }, el("button", { onclick: () => checkDax(dax.value, check) }, "Check DAX"),
          el("button", { class: "primary", onclick: () => run("/api/model/calc-column",
            { table: tableIn.value, name: nameIn.value.trim(), expression: dax.value }, "Computing the column") }, "Add column")));
    },
    table: () => {
      const nameIn = el("input", { type: "text", placeholder: "Table name" });
      const dax = daxBox();
      const check = el("div", {});
      return el("div", {}, el("label", { class: "field-label" }, "Name", nameIn),
        el("label", { class: "field-label" }, "DAX table expression (e.g. SUMMARIZECOLUMNS(...), CALENDAR(...))", dax), check,
        el("div", { class: "row end" }, el("button", { onclick: () => checkDax(dax.value, check) }, "Check DAX"),
          el("button", { class: "primary", onclick: () => run("/api/model/calc-table",
            { name: nameIn.value.trim(), expression: dax.value }, "Computing the table") }, "Add table")));
    },
  };
  for (const [key, label] of [["relationships", "Relationships"], ["column", "New calculated column"], ["table", "New calculated table"]]) {
    tabs.append(el("button", { "data-tab": key, onclick: () => show(key) }, label));
  }
  modal("Model", el("div", {}, tabs, body, msg), [el("button", { class: "ghost", onclick: closeModal }, "Close")]);
  show(tab);
}

/* ---------------- column properties ---------------- */

async function openColumnEditor(table, column) {
  let model;
  try { model = await api("/api/model?alias=" + encodeURIComponent(S.alias)); } catch (e) { return toast(e.message); }
  const t = model.tables.find((x) => x.name === table);
  const c = t && t.columns.find((x) => x.name === column);
  if (!c) return toast("Column not found.");
  const fmt = el("input", { type: "text", value: c.format, placeholder: "#,0 | 0.0% | dd.MM.yyyy" });
  const hidden = el("input", { type: "checkbox", checked: c.hidden });
  const summarize = el("select", {}, [[1, "Default"], [2, "Don't summarize"], [3, "Sum"], [5, "Min"], [6, "Max"], [7, "Count"], [8, "Average"], [9, "Count distinct"]]
    .map(([v, l]) => el("option", { value: v, selected: Number(c.summarize_by) === v }, l)));
  const sortBy = el("select", {}, [el("option", { value: "" }, "(none)"), ...t.columns.filter((x) => x.name !== column)
    .map((x) => el("option", { value: x.name, selected: x.name === c.sort_by }, x.name))]);
  const msg = el("div", {});
  const body = el("div", {},
    el("p", { class: "muted" }, `${c.type}${c.calculated ? " · calculated: " + c.expression : ""}`),
    el("div", { class: "grid2" }, el("label", { class: "field-label" }, "Format string", fmt),
      el("label", { class: "field-label" }, "Summarize by", summarize)),
    el("div", { class: "grid2" }, el("label", { class: "field-label" }, "Sort by column", sortBy),
      el("label", { class: "row" }, hidden, "Hidden")), msg);
  modal(`${table}[${column}]`, body, [
    el("button", { class: "ghost", onclick: closeModal }, "Cancel"),
    el("button", { class: "primary", onclick: async () => {
      const changes = { alias: S.alias, table, column };
      if (fmt.value !== c.format) changes.format = fmt.value;
      if (hidden.checked !== c.hidden) changes.hidden = hidden.checked;
      if (Number(summarize.value) !== Number(c.summarize_by)) changes.summarize_by = Number(summarize.value);
      if (sortBy.value !== c.sort_by) changes.sort_by = sortBy.value;
      try { const r = await api("/api/model/column", changes); closeModal(); toast(r.message); S.data = {}; await Promise.all([refreshFields(), refreshState()]); }
      catch (e) { msg.innerHTML = `<div class="error">${esc(e.message)}</div>`; }
    } }, "Save"),
  ]);
}

/* ---------------- visual formatting ---------------- */

function formatSection(v) {
  const title = el("input", { type: "text", value: v.title || "", placeholder: "Title" });
  const size = el("input", { type: "number", min: 8, max: 40, value: 14, style: "width:60px" });
  const titleColor = el("input", { type: "color", value: "#252423" });
  const bg = el("input", { type: "color", value: "#ffffff" });
  const labels = el("select", {}, [["", "Data labels: keep"], ["on", "Data labels: on"], ["off", "Data labels: off"]].map(([v_, l]) => el("option", { value: v_ }, l)));
  const legend = el("select", {}, [["", "Legend: keep"], ["top", "Legend: top"], ["right", "Legend: right"], ["off", "Legend: off"]].map(([v_, l]) => el("option", { value: v_ }, l)));
  const apply = async () => {
    const f = { title: { text: title.value, show: !!title.value, fontSize: Number(size.value), fontColor: titleColor.value }, background: { color: bg.value } };
    if (labels.value) f.dataLabels = { show: labels.value === "on" };
    if (legend.value) f.legend = legend.value === "off" ? { show: false } : { show: true, position: legend.value };
    try { const r = await api("/api/visual/format", { alias: S.alias, page: S.page, index: v.index, format: f }); toast(r.message.split("\n")[0]); await refreshState(); }
    catch (e) { toast(e.message, 6000); }
  };
  return el("details", { class: "fmt" }, el("summary", {}, "Format"),
    el("label", { class: "field-label" }, "Title", title),
    el("div", { class: "row" }, el("span", { class: "muted" }, "Size"), size, el("span", { class: "muted" }, "Colour"), titleColor),
    el("div", { class: "row" }, el("span", { class: "muted" }, "Background"), bg),
    el("div", { class: "row" }, labels), el("div", { class: "row" }, legend),
    el("div", { class: "row" }, el("button", { class: "primary", onclick: apply }, "Apply format")));
}

function startPainter(source) {
  S.painter = source;
  setBanner("Format painter: click the visuals to format, then press Esc.");
  document.body.classList.add("painting");
}

async function paintOnto(target) {
  if (target === S.painter) return;
  try { const r = await api("/api/visual/copy-format", { alias: S.alias, page: S.page, source: S.painter, targets: [target] }); toast(r.message); await refreshState(); }
  catch (e) { toast(e.message, 6000); }
}

function stopPainter() {
  S.painter = null;
  setBanner("");
  document.body.classList.remove("painting");
}

$("#btn-model").addEventListener("click", () => openModel());

/* ---------------- AI assistant (Open WebUI) ---------------- */

const AI = { polling: null, seen: 0 };

document.querySelectorAll(".pane-tabs button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".pane-tabs button").forEach((x) => x.classList.toggle("active", x === b));
  $("#ai-panel").hidden = b.dataset.pane !== "ai";
  $("#build-panel").hidden = b.dataset.pane === "ai";
  if (b.dataset.pane === "ai") loadModels();
}));

async function loadModels() {
  const sel = $("#ai-model");
  try {
    const [{ models }, settings] = await Promise.all([api("/api/ai/models"), api("/api/settings")]);
    sel.innerHTML = "";
    for (const m of models) {
      const label = m.preset_of ? `★ ${m.name}` + (m.knowledge ? ` · ${m.knowledge} knowledge base${m.knowledge > 1 ? "s" : ""}` : "") : m.name;
      sel.append(el("option", { value: m.id, title: m.preset_of ? `Preset on ${m.preset_of}` : "Base model" }, label));
    }
    if (settings.owui_model && models.some((m) => m.id === settings.owui_model)) sel.value = settings.owui_model;
    aiNote("");
    $("#ai-panel").classList.remove("disconnected");
    $("#ai-input").disabled = false; $("#ai-send").disabled = false;
  } catch (e) {
    sel.innerHTML = "";
    sel.append(el("option", { value: "" }, "Not connected"));
    $("#ai-panel").classList.add("disconnected");
    $("#ai-input").disabled = true; $("#ai-send").disabled = true;
    aiNote(/URL and API key/.test(e.message)
      ? "Connect to your Open WebUI server to ask for measures, model changes and visuals in plain language. Answers use the knowledge bases of the preset you pick."
      : e.message);
  }
}

function aiNote(text) {
  // not connected: say why and offer the one action that fixes it
  let n = $("#ai-log .ai-setup");
  if (!text) { if (n) n.remove(); return; }
  if (!n) {
    n = el("div", { class: "ai-connect ai-setup" }, el("p", {}),
      el("button", { class: "primary", onclick: () => $("#ai-settings").click() }, "Connect to Open WebUI…"));
    $("#ai-log").prepend(n);
  }
  n.querySelector("p").textContent = text;
}

/* Markdown for assistant replies: a small, safe subset. Everything is escaped
   first; only the formatting below is turned into elements, and links must be
   http(s). Covers what models write: headings, lists, tables, quotes, code. */

function mdInline(text) {
  let t = esc(text);
  const codes = [];
  t = t.replace(/`([^`]+)`/g, (_, c) => `\u0000${codes.push(c) - 1}\u0000`);
  t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>").replace(/__([^_]+)__/g, "<strong>$1</strong>");
  t = t.replace(/(^|[^*\w])\*([^*\s][^*]*?)\*(?!\w)/g, "$1<em>$2</em>").replace(/(^|[^_\w])_([^_\s][^_]*?)_(?!\w)/g, "$1<em>$2</em>");
  t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)"]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  return t.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[+i]}</code>`);
}

function mdElement(src) {
  const root = el("div", { class: "md" });
  const lines = String(src || "").replace(/\r\n?/g, "\n").split("\n");
  let i = 0;
  const isTableSep = (l) => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(l);
  const cells = (l) => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
  while (i < lines.length) {
    const line = lines[i];
    const fence = /^\s*```\s*([\w+-]*)\s*$/.exec(line);
    if (fence) {
      const code = [];
      i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) code.push(lines[i++]);
      i++;
      const text = code.join("\n");
      const copy = el("button", { class: "copy", title: "Copy", onclick: async () => {
        try { await navigator.clipboard.writeText(text); copy.textContent = "Copied"; } catch { copy.textContent = "Select and copy"; }
        setTimeout(() => (copy.textContent = "Copy"), 1500);
      } }, "Copy");
      root.append(el("div", { class: "code" }, el("div", { class: "code-head" }, el("span", {}, fence[1] || "code"), copy),
        el("pre", {}, el("code", {}, text))));
      continue;
    }
    if (!line.trim()) { i++; continue; }
    const h = /^(#{1,4})\s+(.*)$/.exec(line);
    if (h) { root.append(el(`h${Math.min(6, h[1].length + 3)}`, { html: mdInline(h[2]) })); i++; continue; }
    if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      const head = cells(line);
      i += 2;
      const body = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) body.push(cells(lines[i++]));
      const num = head.map((_, c) => body.length > 0 && body.every((r) => /^[-+]?[\d\s.,%]+$/.test(r[c] || "")));
      root.append(el("div", { class: "table-wrap" }, el("table", {},
        el("thead", {}, el("tr", {}, head.map((c, k) => el("th", { class: num[k] ? "n" : "", html: mdInline(c) })))),
        el("tbody", {}, body.map((r) => el("tr", {}, head.map((_, k) => el("td", { class: num[k] ? "n" : "", html: mdInline(r[k] || "") }))))))));
      continue;
    }
    if (/^\s*>/.test(line)) {
      const q = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) q.push(lines[i++].replace(/^\s*>\s?/, ""));
      root.append(el("blockquote", {}, mdElement(q.join("\n"))));
      continue;
    }
    const li = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/.exec(line);
    if (li) {
      const ordered = /\d/.test(li[2]);
      const list = el(ordered ? "ol" : "ul");
      while (i < lines.length) {
        const m = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/.exec(lines[i]);
        if (!m || /\d/.test(m[2]) !== ordered) break;
        const item = el("li", { html: mdInline(m[3]) });
        i++;
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !/^\s*([-*+]|\d+[.)])\s/.test(lines[i])) {
          item.innerHTML += " " + mdInline(lines[i++].trim());
        }
        list.append(item);
      }
      root.append(list);
      continue;
    }
    const para = [];
    while (i < lines.length && lines[i].trim() && !/^\s*(```|#{1,4}\s|>|([-*+]|\d+[.)])\s)/.test(lines[i])
           && !(lines[i].includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]))) para.push(lines[i++]);
    root.append(el("p", { html: para.map(mdInline).join("<br>") }));
  }
  return root;
}

const AI_STEP = {
  search_knowledge: "Searched the knowledge bases", pbix_list_fields: "Read the model's fields",
  pbix_validate_dax: "Checked DAX", pbix_add_measure: "Added a measure", pbix_update_measure: "Changed a measure",
  pbix_add_calculated_table: "Added a calculated table", pbix_add_calculated_column: "Added a calculated column",
  pbix_add_relationship: "Added a relationship", pbix_get_pages: "Read the pages", pbix_add_page: "Added a page",
  pbix_get_page_visuals: "Read the page's visuals", pbix_add_chart: "Added a visual", pbix_move_visual: "Moved a visual",
  pbix_remove_visual: "Removed a visual", pbix_format_visual: "Formatted a visual",
};

function renderAiLog(state) {
  const log = $("#ai-log");
  const keep = log.querySelector(".ai-setup");
  log.innerHTML = "";
  if (keep) log.append(keep);
  for (const e of state.log) {
    if (e.role === "user") log.append(el("div", { class: "ai-msg ai-user" }, e.text));
    else if (e.role === "assistant") log.append(el("div", { class: "ai-msg ai-assistant" }, mdElement(e.text)));
    else if (e.role === "knowledge") log.append(el("div", { class: "ai-knowledge" }, "Knowledge: " + e.text));
    else if (e.role === "note") log.append(el("div", { class: "ai-note" }, e.text));
    else if (e.role === "tool") {
      // one plain line per step: what it did and its result; the arguments are in the tooltip
      const first = (e.text || "").split("\n")[0].replace(/^#+\s*/, "").replace(/:\s*$/, "");
      const what = AI_STEP[e.name] || e.name.replace(/^pbix_/, "").replace(/_/g, " ");
      log.append(el("div", { class: "ai-tool" + (e.ok ? "" : " fail"), title: e.args || "" },
        el("b", {}, e.ok ? what : `${what} failed`), first && e.name !== "pbix_list_fields" ? `: ${first}` : ""));
    }
  }
  if (state.status === "running") log.append(el("div", { class: "ai-note" }, "Working…"));
  if (state.status === "error") log.append(el("div", { class: "error" }, state.error));
  log.scrollTop = log.scrollHeight;
  $("#ai-send").disabled = state.status === "running";
  $("#ai-stop").hidden = state.status !== "running";
  $("#ai-continue").hidden = !(state.paused && state.status !== "running");
}

async function pollAi() {
  if (!S.alias) return;
  const st = await api("/api/ai/state?alias=" + encodeURIComponent(S.alias));
  const tools = st.log.filter((e) => e.role === "tool" && e.ok && e.name !== "search_knowledge").length;
  renderAiLog(st);
  if (tools !== AI.seen) { AI.seen = tools; S.data = {}; await Promise.all([refreshState(), refreshFields()]); }
  if (st.status !== "running") { clearInterval(AI.polling); AI.polling = null; }
}

$("#ai-send").addEventListener("click", async () => {
  const text = $("#ai-input").value.trim();
  if (!text || !S.alias) return toast(S.alias ? "Type a message." : "Open a report first.");
  const model = $("#ai-model").value;
  try {
    await api("/api/ai/send", { alias: S.alias, model, message: text });
    api("/api/settings", { owui_model: model }).catch(() => {});
    $("#ai-input").value = "";
    if (!AI.polling) AI.polling = setInterval(() => pollAi().catch(() => {}), 1000);
    pollAi();
  } catch (e) { toast(e.message, 7000); }
});
$("#ai-input").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) $("#ai-send").click(); });
$("#ai-stop").addEventListener("click", () => api("/api/ai/stop", { alias: S.alias }));
$("#ai-continue").addEventListener("click", async () => {
  try {
    await api("/api/ai/continue", { alias: S.alias, model: $("#ai-model").value });
    if (!AI.polling) AI.polling = setInterval(() => pollAi().catch(() => {}), 1000);
    pollAi();
  } catch (e) { toast(e.message, 7000); }
});
$("#ai-clear").addEventListener("click", async () => { await api("/api/ai/reset", { alias: S.alias }); AI.seen = 0; renderAiLog({ status: "idle", log: [] }); });

$("#ai-settings").addEventListener("click", async () => {
  const st = await api("/api/settings");
  const url = el("input", { type: "text", value: st.owui_url || "", placeholder: "https://openwebui.example.internal", style: "width:100%" });
  const key = el("input", { type: "password", placeholder: st.has_owui_api_key ? "•••••• saved — type to replace" : "sk-…", style: "width:100%" });
  const ca = el("input", { type: "text", value: st.owui_ca_bundle || "", placeholder: "Optional: path to your CA certificate (.pem)", style: "width:100%" });
  const label = el("input", { type: "text", value: st.owui_name || "Open WebUI", style: "width:100%" });
  const steps = el("input", { type: "number", min: "1", max: "200", value: st.assistant_max_steps || 30, style: "width:90px" });
  const msg = el("div", {});
  modal(`${st.owui_name || "Open WebUI"} connection`, el("div", {},
    el("label", { class: "field-label" }, "Display name", label),
    el("label", { class: "field-label" }, "Open WebUI URL", url),
    el("label", { class: "field-label" }, "API key (Settings → Account → API Keys in Open WebUI)", key),
    el("label", { class: "field-label" }, "CA certificate", ca),
    el("label", { class: "field-label" }, "Steps per message before the assistant pauses (1-200)", steps),
    el("p", { class: "muted" }, `The key is stored in ${st.secret_store}, never in a settings file.`), msg), [
    el("button", { class: "ghost", onclick: closeModal }, "Cancel"),
    el("button", { class: "primary", onclick: async () => {
      const body = { owui_url: url.value.trim(), owui_ca_bundle: ca.value.trim(), owui_name: label.value.trim() || "Open WebUI",
        assistant_max_steps: Math.max(1, Math.min(200, parseInt(steps.value, 10) || 30)) };
      if (key.value.trim()) body.owui_api_key = key.value.trim();
      await api("/api/settings", body);
      try { const { models } = await api("/api/ai/models"); closeModal(); toast(`Connected: ${models.length} model(s).`); loadModels(); }
      catch (e) { msg.innerHTML = `<div class="error">${esc(e.message)}</div>`; }
    } }, "Save and test"),
  ]);
});
