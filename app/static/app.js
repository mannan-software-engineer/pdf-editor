/* SuperPDF client.
 *
 * All edits are kept here as a JSON list that refers to the ORIGINAL document
 * (page index + span id). The server re-applies the list to a fresh copy for
 * every preview and for the download, so what you see is exactly what you get.
 */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const S = {
  doc: null,            // document meta (+ fonts)
  page: 0,
  zoom: 1.25,
  tool: "select",
  edits: [],
  past: [],
  future: [],
  spans: {},            // page -> [span]
  spanIndex: {},        // span id -> span
  paras: {},            // page -> [paragraph]
  paraIndex: {},        // paragraph id -> paragraph
  rotation: {},         // page -> rotation of the original page
  scan: {},             // page -> { scanned, ocr }
  ocrStatus: null,
  selected: null,       // { kind: "span"|"edit", id }
  boxes: {},            // edit id -> bbox (from last render)
  style: { font: "b14:helv", size: 12, color: "#000000", bold: false, italic: false },
  renderSeq: 0,
  lastCoalesce: null,
};

const fontByKey = () => Object.fromEntries((S.doc?.fonts || []).map(f => [f.key, f]));
const uid = () => Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
const r2 = v => Math.round(v * 100) / 100;

// ---------------------------------------------------------------- API
async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  if (!res.ok) {
    let msg = res.statusText;
    try { msg = (await res.json()).detail || msg; } catch { /* not json */ }
    throw new Error(msg);
  }
  return res;
}
const postJSON = (path, body) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
});

// ---------------------------------------------------------------- toast/status
let toastTimer;
function toast(msg, error = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (error ? " error" : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), error ? 5000 : 2600);
}
const status = msg => ($("#statusLeft").textContent = msg);

// ---------------------------------------------------------------- documents
async function uploadFile(file) {
  if (!file) return;
  if (!/\.pdf$/i.test(file.name) && file.type !== "application/pdf") return toast("Please choose a PDF file", true);
  status("Uploading " + file.name + " …");
  $("#busy").hidden = false;
  try {
    const fd = new FormData();
    fd.append("file", file);
    const meta = await (await api("/api/documents", { method: "POST", body: fd })).json();
    S.edits = []; S.past = []; S.future = [];
    await openDoc(meta);
    status(`${meta.name} · ${meta.pages.length} page(s) · ${meta.fonts.filter(f => f.usable).length} reusable embedded font(s)`);
    toast("Opened " + meta.name);
  } catch (e) {
    toast(e.message, true);
    status("Upload failed");
  } finally {
    $("#busy").hidden = true;
  }
}

async function openDoc(meta) {
  S.doc = meta;
  S.spans = {}; S.spanIndex = {}; S.paras = {}; S.paraIndex = {}; S.rotation = {}; S.selected = null; S.boxes = {};
  localStorage.setItem("superpdf:last", meta.id);
  const saved = localStorage.getItem("superpdf:edits:" + meta.id);
  if (saved && !S.edits.length) {
    try { S.edits = JSON.parse(saved) || []; } catch { S.edits = []; }
  }
  $("#fileName").textContent = meta.name;
  $("#dropzone").hidden = true;
  $("#pageWrap").hidden = false;
  ["#btnDownload", "#btnFind"].forEach(s => ($(s).disabled = false));
  const firstFont = meta.fonts.find(f => f.usable);
  if (firstFont) S.style.font = firstFont.key;
  buildThumbs();
  fitWidth(true);
  await gotoPage(0);
  updateHistoryButtons();
}

async function restoreLast() {
  const id = localStorage.getItem("superpdf:last");
  if (!id) return;
  try {
    const meta = await (await api("/api/documents/" + id)).json();
    await openDoc(meta);
    if (S.edits.length) status(`Restored ${S.edits.length} unsaved edit(s) from your last session`);
  } catch {
    localStorage.removeItem("superpdf:last");
  }
}

function persist() {
  if (S.doc) localStorage.setItem("superpdf:edits:" + S.doc.id, JSON.stringify(S.edits));
}

// ---------------------------------------------------------------- history
function snapshot() { return JSON.stringify(S.edits); }

/** Apply a change to S.edits with undo support. Calls with the same
 *  coalesce key within 800 ms merge into one undo step (typing). */
function mutate(fn, coalesce = null) {
  const now = Date.now();
  const merge = coalesce && S.lastCoalesce && S.lastCoalesce.key === coalesce && now - S.lastCoalesce.t < 800;
  if (!merge) { S.past.push(snapshot()); if (S.past.length > 300) S.past.shift(); }
  S.lastCoalesce = coalesce ? { key: coalesce, t: now } : null;
  S.future = [];
  fn();
  persist();
  updateHistoryButtons();
  refreshThumbState();
  scheduleRender();
}

function undo() {
  if (!S.past.length) return;
  S.future.push(snapshot());
  S.edits = JSON.parse(S.past.pop());
  S.lastCoalesce = null;
  afterHistory();
}
function redo() {
  if (!S.future.length) return;
  S.past.push(snapshot());
  S.edits = JSON.parse(S.future.pop());
  S.lastCoalesce = null;
  afterHistory();
}
function afterHistory() {
  finishInline();
  if (S.selected?.kind === "edit" && !S.edits.find(e => e.id === S.selected.id)) S.selected = null;
  persist(); updateHistoryButtons(); refreshThumbState(); renderPanel(); scheduleRender(0);
}
function updateHistoryButtons() {
  $("#btnUndo").disabled = !S.past.length;
  $("#btnRedo").disabled = !S.future.length;
}

// ---------------------------------------------------------------- pages
function buildThumbs() {
  const box = $("#thumbs");
  box.innerHTML = "";
  S.doc.pages.forEach((p, i) => {
    const el = document.createElement("div");
    el.className = "thumb";
    el.dataset.page = i;
    el.innerHTML = `
      <img class="timg" loading="lazy" src="/api/documents/${S.doc.id}/pages/${i}/thumb" alt="Page ${i + 1}">
      <span class="tnum">${i + 1}</span>
      <span class="tbadge" hidden></span>
      <div class="tactions">
        <button data-act="rotate" title="Rotate 90°">⟳</button>
        <button data-act="delete" title="Delete page">🗑</button>
      </div>`;
    el.addEventListener("click", ev => {
      const act = ev.target.closest("button")?.dataset.act;
      if (act === "rotate") return rotatePage(i);
      if (act === "delete") return togglePageDelete(i);
      gotoPage(i);
    });
    box.appendChild(el);
  });
  refreshThumbState();
}

function refreshThumbState() {
  if (!S.doc) return;
  $$(".thumb").forEach(el => {
    const i = +el.dataset.page;
    el.classList.toggle("active", i === S.page);
    el.classList.toggle("deleted", S.edits.some(e => e.type === "page_delete" && e.page === i));
    const rot = S.edits.filter(e => e.type === "page_rotate" && e.page === i).reduce((a, e) => a + (e.angle || 90), 0) % 360;
    $(".timg", el).style.transform = rot ? `rotate(${rot}deg)` : "";
    const n = S.edits.filter(e => e.page === i && !["page_rotate", "page_delete"].includes(e.type)).length;
    const badge = $(".tbadge", el);
    badge.hidden = !n;
    badge.textContent = n;
  });
  $("#deletedBanner").hidden = !S.edits.some(e => e.type === "page_delete" && e.page === S.page);
}

function rotatePage(i) {
  mutate(() => S.edits.push({ id: uid(), type: "page_rotate", page: i, angle: 90 }));
  toast("Page rotation is applied to the downloaded file");
}
function togglePageDelete(i) {
  const idx = S.edits.findIndex(e => e.type === "page_delete" && e.page === i);
  const alive = S.doc.pages.length - S.edits.filter(e => e.type === "page_delete").length;
  if (idx < 0 && alive <= 1) return toast("A PDF needs at least one page", true);
  mutate(() => idx >= 0 ? S.edits.splice(idx, 1) : S.edits.push({ id: uid(), type: "page_delete", page: i }));
}

async function loadSpans(p) {
  if (S.spans[p]) return S.spans[p];
  const data = await (await api(`/api/documents/${S.doc.id}/pages/${p}/spans`)).json();
  S.spans[p] = data.spans;
  data.spans.forEach(s => (S.spanIndex[s.id] = { ...s, page: p }));
  S.paras[p] = data.paragraphs || [];
  S.paras[p].forEach(q => (S.paraIndex[q.id] = { ...q, page: p }));
  S.rotation[p] = data.rotation || 0;
  S.scan[p] = { scanned: !!data.scanned, ocr: !!data.ocr };
  return data.spans;
}

async function gotoPage(p) {
  if (!S.doc || p < 0 || p >= S.doc.pages.length) return;
  S.page = p;
  S.selected = null;
  S.boxes = {};
  const pg = S.doc.pages[p];
  sizePage();
  $("#pageImg").src = `/api/documents/${S.doc.id}/pages/${p}/thumb`;
  $("#statusPage").textContent = `Page ${p + 1} / ${S.doc.pages.length} · ${r2(pg.w)} × ${r2(pg.h)} pt`;
  refreshThumbState();
  $(`.thumb[data-page="${p}"]`)?.scrollIntoView({ block: "nearest" });
  renderPanel();
  await loadSpans(p);
  drawOverlay();
  scheduleRender(0);
  updateScanBanner();
}

async function updateScanBanner() {
  const b = $("#scanBanner");
  const info = S.scan[S.page];
  if (!info?.scanned || info.ocr) { b.hidden = true; return; }
  if (!S.ocrStatus) {
    try { S.ocrStatus = await (await api("/api/ocr")).json(); } catch { S.ocrStatus = { available: false, languages: [] }; }
  }
  const st = S.ocrStatus;
  b.hidden = false;
  if (!st.available) {
    b.innerHTML = `<b>This page is a scanned image</b>, so it has no editable text yet. To recognise it, install OCR and reload:
      <code>${esc(st.install)}</code>`;
    return;
  }
  const langs = st.languages.map(l => `<option ${l === "eng" ? "selected" : ""}>${esc(l)}</option>`).join("");
  b.innerHTML = `<b>This page is a scanned image.</b> Recognise its text to edit it.
    <select id="ocrLang" title="Language">${langs}</select>
    <button class="btn sm primary" id="btnOcr">Recognise text</button>`;
  $("#btnOcr").addEventListener("click", runOcr);
}

async function runOcr() {
  const page = S.page;
  const btn = $("#btnOcr");
  btn.disabled = true;
  btn.textContent = "Recognising…";
  status("Running OCR on page " + (page + 1) + " …");
  try {
    const data = await (await postJSON(`/api/documents/${S.doc.id}/pages/${page}/ocr`, { language: $("#ocrLang").value })).json();
    delete S.spans[page];
    Object.keys(S.spanIndex).forEach(k => { if (S.spanIndex[k].page === page) delete S.spanIndex[k]; });
    await loadSpans(page);
    drawOverlay();
    updateScanBanner();
    toast(`Recognised ${data.spans.length} line(s). Edits cover the old words with the paper colour.`);
    status("Ready");
  } catch (e) {
    toast(e.message, true);
    btn.disabled = false;
    btn.textContent = "Recognise text";
  }
}

function sizePage() {
  const pg = S.doc.pages[S.page];
  const el = $("#page");
  el.style.width = pg.w * S.zoom + "px";
  el.style.height = pg.h * S.zoom + "px";
  $("#zoomLabel").textContent = Math.round(S.zoom * 100) + "%";
}

function setZoom(z) {
  S.zoom = Math.min(5, Math.max(0.3, z));
  if (!S.doc) return;
  sizePage(); drawOverlay(); scheduleRender(120);
}
function fitWidth(silent) {
  if (!S.doc) return;
  const cs = getComputedStyle($("#pageWrap"));
  const pad = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0) + 8;
  const avail = $("#stage").clientWidth - pad;
  setZoom(Math.min(2.2, avail / S.doc.pages[S.page].w));
  S.fit = true;
  if (!silent) scheduleRender(0);
}

// ---------------------------------------------------------------- rendering
let renderTimer;
function scheduleRender(delay = 140) {
  clearTimeout(renderTimer);
  renderTimer = setTimeout(renderPage, delay);
}

async function renderPage() {
  if (!S.doc) return;
  const seq = ++S.renderSeq;
  const page = S.page;
  const edits = S.edits.filter(e => e.page === page && e.type !== "page_rotate" && e.type !== "page_delete");
  const scale = Math.min(4, S.zoom * (window.devicePixelRatio || 1));
  $("#busy").hidden = false;
  try {
    const data = await (await postJSON(`/api/documents/${S.doc.id}/render`, { page, edits, scale })).json();
    if (seq !== S.renderSeq || page !== S.page) return;
    await new Promise(resolve => {
      const img = new Image();
      img.onload = img.onerror = resolve;
      img.src = data.image;
    });
    if (seq !== S.renderSeq) return;
    $("#pageImg").src = data.image;
    S.boxes = data.boxes || {};
    if (data.errors?.length) toast("Some edits could not be applied: " + data.errors[0], true);
    drawOverlay();
  } catch (e) {
    if (seq === S.renderSeq) toast("Preview failed: " + e.message, true);
  } finally {
    if (seq === S.renderSeq) $("#busy").hidden = true;
  }
}

// ---------------------------------------------------------------- overlay
const editForSpan = id => S.edits.find(e => e.type === "text_edit" && e.span === id);
const editForPara = id => id && S.edits.find(e => e.type === "para_edit" && e.para === id);

const unionBox = (a, b) => [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[2], b[2]), Math.max(a[3], b[3])];

function rectStyle(el, [x0, y0, x1, y1], pad = 0) {
  const z = S.zoom;
  el.style.left = (Math.min(x0, x1) - pad) * z + "px";
  el.style.top = (Math.min(y0, y1) - pad) * z + "px";
  el.style.width = (Math.abs(x1 - x0) + 2 * pad) * z + "px";
  el.style.height = (Math.abs(y1 - y0) + 2 * pad) * z + "px";
}

function drawOverlay() {
  const ov = $("#overlay");
  ov.className = "overlay tool-" + S.tool;
  ov.innerHTML = "";
  if (!S.doc) return;
  const selPara = S.selected?.kind === "para" ? S.selected.id : null;
  for (const sp of S.spans[S.page] || []) {
    if (editForPara(sp.para) || (selPara && sp.para === selPara)) continue; // shown as a paragraph box
    const e = editForSpan(sp.id);
    const el = document.createElement("div");
    el.className = "sbox";
    el.dataset.span = sp.id;
    let box = sp.bbox;
    if (e) {
      const deleted = !(e.text ?? sp.text).trim();
      el.classList.add(deleted ? "deleted" : "edited");
      if (!deleted && S.boxes[e.id]) box = S.boxes[e.id];
      else if (!deleted && (e.dx || e.dy)) box = [box[0] + (e.dx || 0), box[1] + (e.dy || 0), box[2] + (e.dx || 0), box[3] + (e.dy || 0)];
    }
    if (S.selected?.kind === "span" && S.selected.id === sp.id) el.classList.add("selected");
    el.title = `${sp.font} · ${r2(sp.size)} pt · ${sp.color}`;
    rectStyle(el, box, 0.5);
    ov.appendChild(el);
  }
  for (const q of S.paras[S.page] || []) {
    const e = editForPara(q.id);
    if (!e && selPara !== q.id) continue;
    const el = document.createElement("div");
    el.className = "pbox" + (e ? (e.text?.trim() ? " edited" : " deleted") : "");
    el.dataset.para = q.id;
    if (selPara === q.id) el.classList.add("selected");
    const box = (e && S.boxes[e.id]) ? unionBox(q.bbox, S.boxes[e.id]) : q.bbox;
    rectStyle(el, box, 1);
    ov.appendChild(el);
  }
  for (const e of S.edits) {
    if (e.page !== S.page) continue;
    let box = null;
    if (e.type === "add_text") box = S.boxes[e.id] || [e.x, e.y - (e.size || 12) * 0.9, e.x + Math.max(20, (e.text || "").length * (e.size || 12) * 0.5), e.y + (e.size || 12) * 0.25];
    else if (["rect", "whiteout", "erase", "highlight", "image"].includes(e.type)) box = e.rect;
    else if (e.type === "note") box = [e.x, e.y, e.x + 20, e.y + 20];
    if (!box) continue;
    const el = document.createElement("div");
    el.className = `ebox kind-${e.kind || e.type}`;
    el.dataset.edit = e.id;
    if (S.selected?.kind === "edit" && S.selected.id === e.id) el.classList.add("selected");
    rectStyle(el, box, e.type === "add_text" ? 1 : 0);
    if (["rect", "whiteout", "erase", "highlight", "image"].includes(e.type)) {
      const h = document.createElement("div");
      h.className = "handle";
      el.appendChild(h);
    }
    ov.appendChild(el);
  }
}

// ---------------------------------------------------------------- pointer interaction
function toPt(ev) {
  const r = $("#page").getBoundingClientRect();
  return [(ev.clientX - r.left) / S.zoom, (ev.clientY - r.top) / S.zoom];
}

let drag = null;

let lastPointer = "mouse";
$("#overlay").addEventListener("pointerdown", ev => onPointerDown(ev, false));

function onPointerDown(ev, tap) {
  if (!S.doc || ev.button !== 0) return;
  if (!tap) {
    if (!ev.isPrimary) return;
    lastPointer = ev.pointerType || "mouse";
  }
  const [x, y] = toPt(ev);
  const sbox = ev.target.closest(".sbox");
  const ebox = ev.target.closest(".ebox");
  const pbox = ev.target.closest(".pbox");
  const handle = ev.target.classList.contains("handle");
  // touch: a finger that lands on the page may be starting a scroll, so
  // selecting and placing text wait for the tap; only the selected item drags
  if (!tap && lastPointer === "touch" && ["select", "text", "note"].includes(S.tool)) {
    const hit = handle || ((sbox || ebox || pbox)?.classList.contains("selected"));
    if (!hit) return;
  }

  if (["select", "text"].includes(S.tool) && (sbox || ebox || pbox)) {
    if (pbox) { if (S.selected?.kind !== "para" || S.selected.id !== pbox.dataset.para) select({ kind: "para", id: pbox.dataset.para }); }
    else if (sbox) { if (S.selected?.kind !== "span" || S.selected.id !== sbox.dataset.span) select({ kind: "span", id: sbox.dataset.span }); }
    else if (S.selected?.kind !== "edit" || S.selected.id !== ebox.dataset.edit) select({ kind: "edit", id: ebox.dataset.edit });
    drag = { mode: handle ? "resize" : "move", start: [x, y], snapshot: snapshot(), moved: false };
    try { ev.target.setPointerCapture(ev.pointerId); } catch { /* not capturable */ }
    ev.preventDefault();
    return;
  }
  if (S.tool === "select") { select(null); return; }
  if (S.tool === "text") {
    const st = S.style;
    const e = { id: uid(), type: "add_text", page: S.page, x: r2(x), y: r2(y + st.size * 0.8), text: "", font: st.font, size: st.size, color: st.color, bold: st.bold, italic: st.italic };
    mutate(() => S.edits.push(e));
    select({ kind: "edit", id: e.id });
    ev.preventDefault();
    setTimeout(() => startInline({ kind: "edit", id: e.id }), 0);
    return;
  }
  if (S.tool === "note") {
    const e = { id: uid(), type: "note", page: S.page, x: r2(x), y: r2(y), text: "", color: "#ffd43b" };
    mutate(() => S.edits.push(e));
    select({ kind: "edit", id: e.id }, true);
    return;
  }
  if (tap) return;
  // rectangle tools
  const ghost = document.createElement("div");
  ghost.className = "ghost-rect";
  $("#overlay").appendChild(ghost);
  drag = { mode: "create", start: [x, y], ghost };
  try { ev.target.setPointerCapture(ev.pointerId); } catch { /* not capturable */ }
}

// touch taps (see onPointerDown)
$("#overlay").addEventListener("click", ev => {
  if (lastPointer !== "touch" || drag) return;
  onPointerDown(ev, true);
  if (drag && drag.mode !== "create") drag = null;
});

$("#overlay").addEventListener("pointermove", ev => {
  if (!S.doc) return;
  const [x, y] = toPt(ev);
  $("#statusPos").textContent = `x ${r2(x)} pt · y ${r2(y)} pt`;
  if (!drag) return;
  if (drag.mode === "create") {
    rectStyle(drag.ghost, [drag.start[0], drag.start[1], x, y]);
    return;
  }
  const ddx = x - drag.start[0], ddy = y - drag.start[1];
  if (!drag.moved && Math.hypot(ddx, ddy) * S.zoom < 3) return;
  drag.moved = true;
  const el = S.selected?.kind === "span" ? $(`.sbox[data-span="${S.selected.id}"]`)
    : S.selected?.kind === "para" ? $(`.pbox[data-para="${S.selected.id}"]`) : $(`.ebox[data-edit="${S.selected?.id}"]`);
  if (!el) return;
  if (drag.mode === "move") el.style.transform = `translate(${ddx * S.zoom}px, ${ddy * S.zoom}px)`;
  else {
    el.style.width = Math.max(4, el.offsetWidth + 0) + "px";
    const e = S.edits.find(v => v.id === S.selected.id);
    if (e?.rect) rectStyle(el, [e.rect[0], e.rect[1], Math.max(e.rect[0] + 2, e.rect[2] + ddx), Math.max(e.rect[1] + 2, e.rect[3] + ddy)]);
  }
});

function cancelDrag() {
  if (!drag) return;
  drag.ghost?.remove();
  drag = null;
  drawOverlay();
}
// the browser took the gesture over (scroll / pinch): drop the half-made drag
$("#overlay").addEventListener("pointercancel", cancelDrag);

$("#overlay").addEventListener("pointerup", async ev => {
  if (!drag) return;
  const d = drag;
  drag = null;
  const [x, y] = toPt(ev);
  if (d.mode === "create") {
    d.ghost.remove();
    const rect = [Math.min(d.start[0], x), Math.min(d.start[1], y), Math.max(d.start[0], x), Math.max(d.start[1], y)].map(r2);
    if (rect[2] - rect[0] < 2 || rect[3] - rect[1] < 2) return;
    return createRectEdit(rect);
  }
  if (!d.moved) return;
  const ddx = r2(x - d.start[0]), ddy = r2(y - d.start[1]);
  if (S.selected.kind === "span" || S.selected.kind === "para") {
    mutate(() => {
      const e = S.selected.kind === "span" ? ensureSpanEdit(S.selected.id) : ensureParaEdit(S.selected.id);
      e.dx = r2((e.dx || 0) + ddx);
      e.dy = r2((e.dy || 0) + ddy);
    });
  } else {
    const e = S.edits.find(v => v.id === S.selected.id);
    if (!e) return;
    mutate(() => {
      if (d.mode === "resize" && e.rect) {
        e.rect = [e.rect[0], e.rect[1], r2(Math.max(e.rect[0] + 2, e.rect[2] + ddx)), r2(Math.max(e.rect[1] + 2, e.rect[3] + ddy))];
      } else if (e.rect) {
        e.rect = [e.rect[0] + ddx, e.rect[1] + ddy, e.rect[2] + ddx, e.rect[3] + ddy].map(r2);
      } else {
        e.x = r2(e.x + ddx); e.y = r2(e.y + ddy);
      }
    });
  }
  renderPanel();
  drawOverlay();
});

$("#overlay").addEventListener("dblclick", ev => {
  if (!["select", "text"].includes(S.tool)) return;
  const sel = S.selected;
  if (sel && ["span", "para"].includes(sel.kind)) startInline(sel, ev);
  else if (sel?.kind === "edit" && S.edits.find(e => e.id === sel.id)?.type === "add_text") startInline(sel, ev);
});

async function createRectEdit(rect) {
  const t = S.tool;
  let e;
  if (t === "whiteout") e = { type: "rect", kind: "whiteout", fill: sampleBackground(rect), rect };
  else if (t === "rect") e = { type: "rect", kind: "rect", fill: "", stroke: "#d92d20", width: 1.5, rect };
  else if (t === "erase") e = { type: "erase", rect };
  else if (t === "highlight") e = { type: "highlight", color: "#fde047", rect };
  else if (t === "image") {
    const file = await pickImage();
    if (!file) return;
    try {
      const info = await uploadImage(file);
      // keep the image's aspect ratio inside the drawn box
      const w = rect[2] - rect[0], h = rect[3] - rect[1];
      const k = Math.min(w / info.w, h / info.h);
      rect = [rect[0], rect[1], rect[0] + info.w * k, rect[1] + info.h * k].map(r2);
      e = { type: "image", image: info.image, rect, keepRatio: true };
    } catch (err) { return toast(err.message, true); }
  }
  e = { id: uid(), page: S.page, ...e };
  mutate(() => S.edits.push(e));
  select({ kind: "edit", id: e.id });
}

/** Most common colour on the border of a rect in the current render — a
 *  whiteout then matches tinted page backgrounds, not just white. */
function sampleBackground(rect) {
  try {
    const img = $("#pageImg");
    const pg = S.doc.pages[S.page];
    const sx = img.naturalWidth / pg.w, sy = img.naturalHeight / pg.h;
    const c = document.createElement("canvas");
    const x0 = Math.max(0, Math.floor(rect[0] * sx) - 2), y0 = Math.max(0, Math.floor(rect[1] * sy) - 2);
    const w = Math.min(img.naturalWidth - x0, Math.ceil((rect[2] - rect[0]) * sx) + 4);
    const h = Math.min(img.naturalHeight - y0, Math.ceil((rect[3] - rect[1]) * sy) + 4);
    c.width = w; c.height = h;
    const g = c.getContext("2d");
    g.drawImage(img, x0, y0, w, h, 0, 0, w, h);
    const d = g.getImageData(0, 0, w, h).data;
    const counts = new Map();
    const add = (x, y) => {
      const i = (y * w + x) * 4;
      const k = (d[i] << 16) | (d[i + 1] << 8) | d[i + 2];
      counts.set(k, (counts.get(k) || 0) + 1);
    };
    for (let x = 0; x < w; x++) { add(x, 0); add(x, h - 1); }
    for (let y = 0; y < h; y++) { add(0, y); add(w - 1, y); }
    const best = [...counts.entries()].sort((a, b) => b[1] - a[1])[0][0];
    return "#" + best.toString(16).padStart(6, "0");
  } catch { return "#ffffff"; }
}

function pickImage() {
  return new Promise(resolve => {
    const inp = $("#imageInput");
    inp.value = "";
    inp.onchange = () => resolve(inp.files[0] || null);
    window.addEventListener("focus", () => setTimeout(() => resolve(inp.files[0] || null), 400), { once: true });
    inp.click();
  });
}
async function uploadImage(file) {
  const fd = new FormData();
  fd.append("file", file);
  return (await api(`/api/documents/${S.doc.id}/images`, { method: "POST", body: fd })).json();
}

// ---------------------------------------------------------------- selection & panel
function select(sel, focusText = false) {
  S.selected = sel;
  if (sel?.kind === "span") {
    const sp = S.spanIndex[sel.id];
    const e = editForSpan(sel.id);
    // remember style so "Add text" matches the text you last touched
    S.style = {
      font: e?.font || sp.fontKey || S.style.font,
      size: e?.size ?? sp.size,
      color: e?.color || sp.color,
      bold: e?.bold ?? sp.bold,
      italic: e?.italic ?? sp.italic,
    };
  }
  if (sel?.kind === "para") {
    const q = S.paraIndex[sel.id];
    const sp = S.spanIndex[q.mainSpan];
    const e = editForPara(sel.id);
    S.style = { font: e?.font || sp.fontKey || S.style.font, size: e?.size ?? sp.size, color: e?.color || sp.color, bold: e?.bold ?? sp.bold, italic: e?.italic ?? sp.italic };
  }
  drawOverlay();
  renderPanel();
  if (focusText) setTimeout(() => $("#pText")?.focus(), 0);
}

/** Current text of a paragraph, including line edits already made inside it. */
function paraCurrentText(q) {
  let text = q.text;
  for (const sid of q.spans) {
    const e = editForSpan(sid);
    if (e && e.text !== undefined) text = text.replace(S.spanIndex[sid].text.trim(), e.text.trim());
  }
  return text.replace(/\s+/g, " ").trim();
}

function ensureParaEdit(pid) {
  let e = editForPara(pid);
  if (!e) {
    const q = S.paraIndex[pid];
    e = { id: uid(), type: "para_edit", page: q.page, para: pid, text: paraCurrentText(q) };
    // line edits inside the paragraph are folded into the paragraph text
    S.edits = S.edits.filter(x => !(x.type === "text_edit" && q.spans.includes(x.span)));
    S.edits.push(e);
  }
  return e;
}

function ensureSpanEdit(spanId) {
  let e = editForSpan(spanId);
  if (!e) {
    const sp = S.spanIndex[spanId];
    e = { id: uid(), type: "text_edit", page: sp.page, span: spanId, text: sp.text };
    S.edits.push(e);
  }
  return e;
}

function fontOptions(current, includeOriginal) {
  const fonts = S.doc.fonts;
  const docF = fonts.filter(f => f.key.startsWith("doc:") && f.usable);
  const sysF = fonts.filter(f => !f.key.startsWith("doc:"));
  const opt = f => `<option value="${f.key}" ${f.key === current ? "selected" : ""}>${esc(f.name)}</option>`;
  return (includeOriginal ? `<option value="" ${!current ? "selected" : ""}>Original font</option>` : "") +
    (docF.length ? `<optgroup label="Fonts in this PDF">${docF.map(opt).join("")}</optgroup>` : "") +
    `<optgroup label="Installed fonts">${sysF.map(opt).join("")}</optgroup>`;
}

const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

function coverageNotice(text, fontKey) {
  const f = fontByKey()[fontKey];
  if (!f || !f.key.startsWith("doc:")) return "";
  const missing = [...new Set([...text].filter(c => c.trim() && !f.chars.includes(c)))];
  if (!missing.length) return `<div class="notice ok">All characters are drawn with the PDF's own embedded font.</div>`;
  return `<div class="notice"><b>${missing.map(esc).join(" ")}</b> ${missing.length === 1 ? "is" : "are"} not in the embedded font subset; ${missing.length === 1 ? "it is" : "they are"} drawn with the closest matching installed font (same family where available).</div>`;
}

function renderPanel() {
  const body = $("#panelBody");
  const sel = S.selected;
  $("#panelEmpty").hidden = !!sel;
  body.hidden = !sel;
  document.body.classList.toggle("has-sel", !!sel);
  if (!sel) { body.innerHTML = ""; return; }
  if (sel.kind === "span") return spanPanel(body, S.spanIndex[sel.id]);
  if (sel.kind === "para") return paraPanel(body, S.paraIndex[sel.id]);
  const e = S.edits.find(v => v.id === sel.id);
  if (!e) { S.selected = null; return renderPanel(); }
  if (e.type === "add_text") return addTextPanel(body, e);
  if (e.type === "note") return notePanel(body, e);
  return shapePanel(body, e);
}

function textStyleFields(v, includeOriginal) {
  return `
    <div class="field"><label>Font</label><select id="pFont">${fontOptions(v.font, includeOriginal)}</select></div>
    <div class="row">
      <div class="field"><label>Size</label><div class="unit" data-unit="pt"><input type="number" id="pSize" step="0.1" min="1" value="${r2(v.size)}"></div></div>
      <div class="field"><label>Colour</label><div class="color-row"><input type="color" id="pColorPick" value="${v.color}"><input type="text" id="pColor" value="${v.color}" maxlength="7"></div></div>
    </div>
    <div class="row">
      <div class="field"><label>Style</label>
        <div class="seg"><button id="pBold" class="${v.bold ? "on" : ""}" title="Bold"><b>B</b></button><button id="pItalic" class="${v.italic ? "on" : ""}" title="Italic"><i>I</i></button></div>
      </div>
      ${v.align !== undefined ? `<div class="field"><label>Anchor</label>
        <div class="seg" id="pAlign">${["left", "center", "right"].map(a => `<button data-a="${a}" class="${v.align === a ? "on" : ""}" title="Keep the ${a} edge in place">${{ left: "⇤", center: "↔", right: "⇥" }[a]}</button>`).join("")}</div></div>` : ""}
    </div>`;
}

function bindStyleFields(get, apply) {
  const on = (id, evName, fn) => $(id)?.addEventListener(evName, fn);
  on("#pFont", "change", ev => apply({ font: ev.target.value || undefined }));
  on("#pSize", "input", ev => { const v = parseFloat(ev.target.value); if (v > 0) apply({ size: v }, "size"); });
  on("#pColorPick", "input", ev => { $("#pColor").value = ev.target.value; apply({ color: ev.target.value }, "color"); });
  on("#pColor", "change", ev => {
    const v = ev.target.value.trim();
    if (/^#?[0-9a-f]{6}$/i.test(v)) { const c = v.startsWith("#") ? v : "#" + v; $("#pColorPick").value = c; apply({ color: c }); }
  });
  on("#pBold", "click", () => apply({ bold: !get().bold }, null, true));
  on("#pItalic", "click", () => apply({ italic: !get().italic }, null, true));
  $$("#pAlign button").forEach(b => b.addEventListener("click", () => apply({ align: b.dataset.a }, null, true)));
}

function spanPanel(body, sp) {
  const e = editForSpan(sp.id);
  const v = {
    text: e?.text ?? sp.text,
    font: e?.font ?? "",
    size: e?.size ?? sp.size,
    color: e?.color ?? sp.color,
    bold: e?.bold ?? sp.bold,
    italic: e?.italic ?? sp.italic,
    align: e?.align ?? "left",
  };
  const effFont = v.font || sp.fontKey;
  body.innerHTML = `
    <h3>Edit text</h3>
    <div class="meta-box">
      <div>Font <b>${esc(sp.font)}</b></div>
      <div>Size <b>${r2(sp.size)} pt</b> · Colour <b>${sp.color}</b>${sp.hscale !== 1 ? ` · Scale <b>${Math.round(sp.hscale * 100)}%</b>` : ""}</div>
      <div>Position <b>x ${r2(sp.origin[0] + (e?.dx || 0))}, y ${r2(sp.origin[1] + (e?.dy || 0))} pt</b></div>
    </div>
    <div class="field"><label>Text</label><textarea id="pText" spellcheck="false">${esc(v.text)}</textarea></div>
    <div id="pCoverage">${coverageNotice(v.text, effFont)}</div>
    ${textStyleFields(v, true)}
    <div class="row">
      <div class="field"><label>Move X</label><div class="unit" data-unit="pt"><input type="number" id="pDx" step="0.1" value="${r2(e?.dx || 0)}"></div></div>
      <div class="field"><label>Move Y</label><div class="unit" data-unit="pt"><input type="number" id="pDy" step="0.1" value="${r2(e?.dy || 0)}"></div></div>
    </div>
    <label class="check"><input type="checkbox" id="pReflow" ${e?.reflow === false ? "" : "checked"}> Reflow the rest of the line</label>
    ${sp.para ? `<button class="btn wide" id="pPara">¶ Edit whole paragraph (${S.paraIndex[sp.para].lineCount} lines)</button>` : ""}
    <div class="actions">
      <button class="btn" id="pInline" title="Or double-click the text">Type on page</button>
      <button class="btn" id="pReset" ${e ? "" : "disabled"}>Revert to original</button>
      <button class="btn danger" id="pDelete">Delete text</button>
    </div>`;
  const apply = (patch, coalesce = null, rerender = false) => {
    mutate(() => Object.assign(ensureSpanEdit(sp.id), patch), coalesce ? sp.id + coalesce : null);
    if ("font" in patch || "bold" in patch || "italic" in patch) {
      S.style = { ...S.style, ...Object.fromEntries(Object.entries(patch).filter(([, x]) => x !== undefined)) };
    }
    if (rerender) renderPanel();
    else $("#pCoverage").innerHTML = coverageNotice($("#pText").value, ($("#pFont").value || sp.fontKey));
  };
  $("#pText").addEventListener("input", ev => apply({ text: ev.target.value }, "text"));
  bindStyleFields(() => ({ bold: editForSpan(sp.id)?.bold ?? sp.bold, italic: editForSpan(sp.id)?.italic ?? sp.italic }), apply);
  $("#pDx").addEventListener("input", ev => apply({ dx: parseFloat(ev.target.value) || 0 }, "dx"));
  $("#pDy").addEventListener("input", ev => apply({ dy: parseFloat(ev.target.value) || 0 }, "dy"));
  $("#pReflow").addEventListener("change", ev => apply({ reflow: ev.target.checked }));
  $("#pReset").addEventListener("click", () => {
    mutate(() => (S.edits = S.edits.filter(x => !(x.type === "text_edit" && x.span === sp.id))));
    renderPanel(); drawOverlay();
  });
  $("#pDelete").addEventListener("click", () => { apply({ text: "" }, null, true); drawOverlay(); });
  $("#pInline").addEventListener("click", () => startInline(S.selected));
  $("#pPara")?.addEventListener("click", () => select({ kind: "para", id: sp.para }, true));
}

function paraPanel(body, q) {
  const e = editForPara(q.id);
  const main = S.spanIndex[q.mainSpan];
  const v = {
    text: e?.text ?? paraCurrentText(q),
    font: e?.font ?? "",
    size: e?.size ?? main.size,
    color: e?.color ?? main.color,
    bold: e?.bold ?? main.bold,
    italic: e?.italic ?? main.italic,
  };
  const align = e?.align || q.align;
  const box = e && S.boxes[e.id];
  const overflow = box && box[3] > q.bbox[3] + 1;
  body.innerHTML = `
    <h3>Edit paragraph</h3>
    <div class="meta-box">
      <div>${q.lineCount} lines · <b>${esc(main.font)}</b> ${r2(main.size)} pt · ${main.color}</div>
      <div>Column <b>${r2(q.width)} pt</b> wide · line spacing <b>${r2(q.lineGap)} pt</b> · ${q.align}</div>
    </div>
    <div class="field"><label>Text</label><textarea id="pText" spellcheck="false" rows="7">${esc(v.text)}</textarea></div>
    <div id="pCoverage">${coverageNotice(v.text, v.font || main.fontKey)}</div>
    ${q.mixed ? `<div class="notice">This paragraph mixes styles. Lines you don't change stay exactly as they are; changed lines use the paragraph's main style.</div>` : ""}
    ${overflow ? `<div class="notice">The text is now taller than the original paragraph and may run into what follows. Shorten it, reduce the size, or move it.</div>` : ""}
    ${textStyleFields(v, true)}
    <div class="field"><label>Alignment</label>
      <div class="seg" id="pPAlign">${["left", "center", "right", "justify"].map(a => `<button data-a="${a}" class="${align === a ? "on" : ""}">${{ left: "Left", center: "Centre", right: "Right", justify: "Justify" }[a]}</button>`).join("")}</div>
    </div>
    <div class="row">
      <div class="field"><label>Line spacing</label><input type="number" id="pLS" step="0.05" min="0.5" value="${e?.lineHeight ?? 1}"></div>
      <div class="field"><label>Column width</label><div class="unit" data-unit="pt"><input type="number" id="pW" step="1" min="10" value="${r2(e?.width ?? q.width)}"></div></div>
    </div>
    <div class="row">
      <div class="field"><label>Move X</label><div class="unit" data-unit="pt"><input type="number" id="pDx" step="0.1" value="${r2(e?.dx || 0)}"></div></div>
      <div class="field"><label>Move Y</label><div class="unit" data-unit="pt"><input type="number" id="pDy" step="0.1" value="${r2(e?.dy || 0)}"></div></div>
    </div>
    <div class="actions">
      <button class="btn" id="pInline" title="Or double-click the paragraph">Type on page</button>
      <button class="btn" id="pReset" ${e ? "" : "disabled"}>Revert to original</button>
      <button class="btn danger" id="pDelete">Delete paragraph</button>
    </div>`;
  const apply = (patch, coalesce = null, rerender = false) => {
    mutate(() => Object.assign(ensureParaEdit(q.id), patch), coalesce ? q.id + coalesce : null);
    if (rerender) renderPanel();
    else $("#pCoverage").innerHTML = coverageNotice($("#pText").value, $("#pFont").value || main.fontKey);
  };
  $("#pText").addEventListener("input", ev => apply({ text: ev.target.value }, "text"));
  bindStyleFields(() => ({ bold: editForPara(q.id)?.bold ?? main.bold, italic: editForPara(q.id)?.italic ?? main.italic }), apply);
  $$("#pPAlign button").forEach(b => b.addEventListener("click", () => apply({ align: b.dataset.a }, null, true)));
  $("#pLS").addEventListener("input", ev => apply({ lineHeight: parseFloat(ev.target.value) || 1 }, "ls"));
  $("#pW").addEventListener("input", ev => apply({ width: parseFloat(ev.target.value) || q.width }, "w"));
  $("#pDx").addEventListener("input", ev => apply({ dx: parseFloat(ev.target.value) || 0 }, "dx"));
  $("#pDy").addEventListener("input", ev => apply({ dy: parseFloat(ev.target.value) || 0 }, "dy"));
  $("#pInline").addEventListener("click", () => startInline(S.selected));
  $("#pReset").addEventListener("click", () => {
    mutate(() => (S.edits = S.edits.filter(x => !(x.type === "para_edit" && x.para === q.id))));
    renderPanel(); drawOverlay();
  });
  $("#pDelete").addEventListener("click", () => { apply({ text: "" }, null, true); drawOverlay(); });
}

// ---------------------------------------------------------------- typing on the page
let inline = null;

/** Put an editable field exactly over the text, in the matching installed
 *  font and the page's background colour. The real result (original embedded
 *  font) is rendered underneath and shown as soon as you finish typing. */
function startInline(sel, ev = null) {
  finishInline();
  if (!sel) return;
  const z = S.zoom;
  let geo, text, apply;
  if (sel.kind === "span") {
    const sp = S.spanIndex[sel.id];
    if (sp.dir[1] !== 0 || S.rotation[S.page]) return $("#pText")?.focus();  // rotated text: use the panel
    const e = editForSpan(sp.id);
    const size = e?.size ?? sp.size;
    const box = (e && S.boxes[e.id]) || sp.bbox;
    geo = { left: box[0], top: (sp.origin[1] + (e?.dy || 0)) - sp.ascender * size, minW: box[2] - box[0], size, lh: (sp.ascender - sp.descender) * size, multi: false };
    text = e?.text ?? sp.text;
    Object.assign(geo, { font: sp.css, bold: e?.bold ?? sp.bold, italic: e?.italic ?? sp.italic, color: e?.color ?? sp.color });
    apply = t => mutate(() => (ensureSpanEdit(sp.id).text = t), sp.id + "text");
  } else if (sel.kind === "para") {
    const q = S.paraIndex[sel.id];
    if (S.rotation[S.page]) return $("#pText")?.focus();
    const main = S.spanIndex[q.mainSpan];
    const e = editForPara(q.id);
    const size = e?.size ?? main.size;
    const gap = q.lineGap * (size / main.size) * (e?.lineHeight ?? 1);
    geo = { left: q.x + (e?.dx || 0), top: q.firstBaseline + (e?.dy || 0) - main.ascender * size - (gap - (main.ascender - main.descender) * size) / 2,
            width: e?.width ?? q.width, size, lh: gap, multi: true, align: e?.align || q.align,
            font: main.css, bold: e?.bold ?? main.bold, italic: e?.italic ?? main.italic, color: e?.color ?? main.color };
    text = e?.text ?? paraCurrentText(q);
    apply = t => mutate(() => (ensureParaEdit(q.id).text = t), q.id + "text");
  } else {
    const e = S.edits.find(x => x.id === sel.id);
    if (!e || e.type !== "add_text") return;
    const size = e.size || 12;
    geo = { left: e.x, top: e.y - 0.9 * size, minW: 40, size, lh: (e.lineHeight || 1.2) * size, multi: true,
            font: fontByKey()[e.font]?.css || "sans-serif", bold: e.bold, italic: e.italic, color: e.color };
    text = e.text;
    apply = t => mutate(() => (e.text = t), e.id + "text");
  }
  const bg = sampleBackground([geo.left - 2, geo.top, geo.left + (geo.width || geo.minW) + 2, geo.top + geo.lh]);
  const el = document.createElement("div");
  el.className = "inline-editor";
  el.contentEditable = "plaintext-only";
  el.spellcheck = false;
  el.textContent = text;
  Object.assign(el.style, {
    left: geo.left * z + "px", top: geo.top * z + "px",
    fontSize: geo.size * z + "px", lineHeight: geo.lh * z + "px",
    fontFamily: geo.font || "sans-serif", fontWeight: geo.bold ? "700" : "400", fontStyle: geo.italic ? "italic" : "normal",
    color: geo.color, background: bg,
    whiteSpace: geo.multi ? "pre-wrap" : "pre",
    textAlign: geo.align === "justify" ? "justify" : (geo.align || "left"),
  });
  if (geo.width) el.style.width = geo.width * z + "px";
  else el.style.minWidth = geo.minW * z + "px";
  $("#page").appendChild(el);
  el.focus();
  // caret where the user double-clicked, else at the end. For an unchanged
  // line the original glyph positions give the exact character.
  const selObj = window.getSelection();
  const setCaret = idx => {
    const node = el.firstChild;
    const r = document.createRange();
    if (node && node.nodeType === 3) r.setStart(node, Math.min(idx, node.length));
    else { r.selectNodeContents(el); r.collapse(false); }
    r.collapse(true);
    selObj.removeAllRanges(); selObj.addRange(r);
  };
  const sp0 = sel.kind === "span" ? S.spanIndex[sel.id] : null;
  if (ev && sp0 && text === sp0.text && sp0.charX) {
    const [px] = toPt(ev);
    const local = px - sp0.origin[0];
    let best = 0;
    sp0.charX.forEach((cx, i) => { if (Math.abs(cx - local) < Math.abs(sp0.charX[best] - local)) best = i; });
    setCaret(best);
  } else {
    const range = ev && document.caretRangeFromPoint ? document.caretRangeFromPoint(ev.clientX, ev.clientY) : null;
    if (range && el.contains(range.startContainer)) { selObj.removeAllRanges(); selObj.addRange(range); }
    else setCaret(text.length);
  }
  const original = text;
  inline = { el, sel };
  el.addEventListener("input", () => {
    const t = el.innerText.replace(/\n$/, "");
    apply(t);
    const ta = $("#pText");
    if (ta && document.activeElement !== ta) ta.value = t;
  });
  el.addEventListener("keydown", kev => {
    kev.stopPropagation();
    if (kev.key === "Escape") { apply(original); finishInline(); renderPanel(); }
    else if (kev.key === "Enter" && !(geo.multi && kev.shiftKey)) { kev.preventDefault(); finishInline(); }
  });
  el.addEventListener("blur", () => setTimeout(() => { if (inline?.el === el) finishInline(); }, 0));
  status(geo.multi ? "Typing on the page · Enter to finish · Shift+Enter new line · Esc cancels" : "Typing on the page · Enter to finish · Esc cancels");
}

function finishInline() {
  if (!inline) return;
  const { el } = inline;
  inline = null;
  el.remove();
  status("Ready");
  renderPanel();
  drawOverlay();
  scheduleRender(0);
}

function addTextPanel(body, e) {
  body.innerHTML = `
    <h3>Added text</h3>
    <div class="field"><label>Text</label><textarea id="pText" spellcheck="false" placeholder="Type here…">${esc(e.text)}</textarea></div>
    <div id="pCoverage">${coverageNotice(e.text, e.font)}</div>
    ${textStyleFields(e, false)}
    <div class="row">
      <div class="field"><label>X (left)</label><div class="unit" data-unit="pt"><input type="number" id="pX" step="0.1" value="${r2(e.x)}"></div></div>
      <div class="field"><label>Y (baseline)</label><div class="unit" data-unit="pt"><input type="number" id="pY" step="0.1" value="${r2(e.y)}"></div></div>
    </div>
    <div class="field"><label>Line height</label><input type="number" id="pLH" step="0.05" min="0.5" value="${e.lineHeight || 1.2}"></div>
    <div class="actions">
      <button class="btn" id="pPick" title="Then click any text on the page">Copy style from text…</button>
      <button class="btn danger" id="pDelete">Delete</button>
    </div>`;
  const apply = (patch, coalesce = null, rerender = false) => {
    mutate(() => Object.assign(e, patch), coalesce ? e.id + coalesce : null);
    S.style = { font: e.font, size: e.size, color: e.color, bold: e.bold, italic: e.italic };
    if (rerender) renderPanel();
    else $("#pCoverage").innerHTML = coverageNotice(e.text, e.font);
  };
  $("#pText").addEventListener("input", ev => apply({ text: ev.target.value }, "text"));
  bindStyleFields(() => e, apply);
  $("#pX").addEventListener("input", ev => apply({ x: parseFloat(ev.target.value) || 0 }, "x"));
  $("#pY").addEventListener("input", ev => apply({ y: parseFloat(ev.target.value) || 0 }, "y"));
  $("#pLH").addEventListener("input", ev => apply({ lineHeight: parseFloat(ev.target.value) || 1.2 }, "lh"));
  $("#pDelete").addEventListener("click", () => deleteSelected());
  $("#pPick").addEventListener("click", () => {
    status("Click any text on the page to copy its font, size and colour");
    pickStyleFor = e.id;
  });
}

let pickStyleFor = null;
$("#overlay").addEventListener("click", ev => {
  if (!pickStyleFor) return;
  ev.stopImmediatePropagation();
  const sbox = ev.target.closest(".sbox");
  const target = S.edits.find(v => v.id === pickStyleFor);
  pickStyleFor = null;
  if (!sbox || !target) return status("Style pick cancelled");
  const sp = S.spanIndex[sbox.dataset.span];
  mutate(() => Object.assign(target, { font: sp.fontKey || target.font, size: sp.size, color: sp.color, bold: sp.bold, italic: sp.italic }));
  select({ kind: "edit", id: target.id });
  status(`Copied style: ${sp.font} ${r2(sp.size)} pt ${sp.color}`);
}, true);

function notePanel(body, e) {
  body.innerHTML = `
    <h3>Sticky note</h3>
    <div class="field"><label>Comment</label><textarea id="pText" placeholder="Write a comment…">${esc(e.text)}</textarea></div>
    <div class="field"><label>Colour</label><div class="color-row"><input type="color" id="pColorPick" value="${e.color}"></div></div>
    <div class="actions"><button class="btn danger" id="pDelete">Delete</button></div>`;
  $("#pText").addEventListener("input", ev => mutate(() => (e.text = ev.target.value), e.id + "text"));
  $("#pColorPick").addEventListener("input", ev => mutate(() => (e.color = ev.target.value), e.id + "color"));
  $("#pDelete").addEventListener("click", () => deleteSelected());
}

function shapePanel(body, e) {
  const title = { whiteout: "Whiteout", rect: "Shape", erase: "Erase area", highlight: "Highlight", image: "Image" }[e.kind || e.type] || "Item";
  const [x0, y0, x1, y1] = e.rect;
  let extra = "";
  if (e.type === "rect") {
    extra = `
      <div class="row">
        <div class="field"><label>Fill</label><div class="color-row"><input type="color" id="pFill" value="${e.fill || "#ffffff"}"><label class="check"><input type="checkbox" id="pFillOn" ${e.fill ? "checked" : ""}> on</label></div></div>
        <div class="field"><label>Border</label><div class="color-row"><input type="color" id="pStroke" value="${e.stroke || "#000000"}"><label class="check"><input type="checkbox" id="pStrokeOn" ${e.stroke ? "checked" : ""}> on</label></div></div>
      </div>
      <div class="row">
        <div class="field"><label>Border width</label><div class="unit" data-unit="pt"><input type="number" id="pWidth" step="0.25" min="0" value="${e.width ?? 1}"></div></div>
        <div class="field"><label>Opacity</label><input type="number" id="pOpacity" step="0.05" min="0" max="1" value="${e.opacity ?? 1}"></div>
      </div>`;
  } else if (e.type === "highlight") {
    extra = `<div class="field"><label>Colour</label><div class="color-row"><input type="color" id="pHl" value="${e.color}"></div></div>`;
  } else if (e.type === "erase") {
    extra = `<div class="notice">Text inside this area is removed from the PDF itself (not just covered). Lines and images stay.</div>`;
  }
  body.innerHTML = `
    <h3>${title}</h3>
    ${extra}
    <div class="row">
      <div class="field"><label>X</label><div class="unit" data-unit="pt"><input type="number" id="pRx" step="0.1" value="${r2(x0)}"></div></div>
      <div class="field"><label>Y</label><div class="unit" data-unit="pt"><input type="number" id="pRy" step="0.1" value="${r2(y0)}"></div></div>
    </div>
    <div class="row">
      <div class="field"><label>Width</label><div class="unit" data-unit="pt"><input type="number" id="pRw" step="0.1" min="1" value="${r2(x1 - x0)}"></div></div>
      <div class="field"><label>Height</label><div class="unit" data-unit="pt"><input type="number" id="pRh" step="0.1" min="1" value="${r2(y1 - y0)}"></div></div>
    </div>
    <div class="actions"><button class="btn danger" id="pDelete">Delete</button></div>`;
  const setRect = () => {
    const x = parseFloat($("#pRx").value) || 0, y = parseFloat($("#pRy").value) || 0;
    const w = Math.max(1, parseFloat($("#pRw").value) || 1), h = Math.max(1, parseFloat($("#pRh").value) || 1);
    mutate(() => (e.rect = [x, y, x + w, y + h].map(r2)), e.id + "rect");
    drawOverlay();
  };
  ["#pRx", "#pRy", "#pRw", "#pRh"].forEach(id => $(id).addEventListener("input", setRect));
  const bind = (id, fn) => $(id)?.addEventListener("input", ev => mutate(() => fn(ev.target), e.id + id));
  bind("#pFill", t => { if ($("#pFillOn").checked) e.fill = t.value; });
  bind("#pStroke", t => { if ($("#pStrokeOn").checked) e.stroke = t.value; });
  $("#pFillOn")?.addEventListener("change", ev => mutate(() => (e.fill = ev.target.checked ? $("#pFill").value : "")));
  $("#pStrokeOn")?.addEventListener("change", ev => mutate(() => (e.stroke = ev.target.checked ? $("#pStroke").value : "")));
  bind("#pWidth", t => (e.width = parseFloat(t.value) || 0));
  bind("#pOpacity", t => (e.opacity = Math.min(1, Math.max(0, parseFloat(t.value) || 0))));
  bind("#pHl", t => (e.color = t.value));
  $("#pDelete").addEventListener("click", () => deleteSelected());
}

function deleteSelected() {
  const sel = S.selected;
  if (!sel) return;
  if (sel.kind === "span") {
    mutate(() => (ensureSpanEdit(sel.id).text = ""));
  } else if (sel.kind === "para") {
    mutate(() => (ensureParaEdit(sel.id).text = ""));
  } else {
    mutate(() => (S.edits = S.edits.filter(e => e.id !== sel.id)));
    S.selected = null;
  }
  renderPanel(); drawOverlay();
}

function nudge(dx, dy) {
  const sel = S.selected;
  if (!sel) return;
  if (sel.kind === "span" || sel.kind === "para") {
    mutate(() => { const e = sel.kind === "span" ? ensureSpanEdit(sel.id) : ensureParaEdit(sel.id); e.dx = r2((e.dx || 0) + dx); e.dy = r2((e.dy || 0) + dy); }, sel.id + "nudge");
  } else {
    const e = S.edits.find(v => v.id === sel.id);
    if (!e) return;
    mutate(() => {
      if (e.rect) e.rect = [e.rect[0] + dx, e.rect[1] + dy, e.rect[2] + dx, e.rect[3] + dy].map(r2);
      else { e.x = r2(e.x + dx); e.y = r2(e.y + dy); }
    }, sel.id + "nudge");
  }
  renderPanel(); drawOverlay();
}

// ---------------------------------------------------------------- find & replace
async function allSpans() {
  for (let p = 0; p < S.doc.pages.length; p++) await loadSpans(p);
  return Object.values(S.spanIndex);
}

function findMatches(spans, needle, matchCase) {
  if (!needle) return [];
  const n = matchCase ? needle : needle.toLowerCase();
  return spans.filter(sp => {
    const cur = editForSpan(sp.id)?.text ?? sp.text;
    return (matchCase ? cur : cur.toLowerCase()).includes(n);
  });
}

async function runFind() {
  const needle = $("#findText").value;
  const res = $("#findResults");
  res.innerHTML = "";
  if (!needle) return;
  const matches = findMatches(await allSpans(), needle, $("#findCase").checked);
  if (!matches.length) { res.innerHTML = `<div class="fr">No matches. (Search works within one line of a single style.)</div>`; return; }
  const re = new RegExp(needle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), $("#findCase").checked ? "g" : "gi");
  res.innerHTML = matches.map(sp => {
    const cur = editForSpan(sp.id)?.text ?? sp.text;
    return `<div class="fr" data-span="${sp.id}"><small>p.${sp.page + 1}</small>${esc(cur).replace(re, m => `<mark>${m}</mark>`)}</div>`;
  }).join("");
  $$(".fr[data-span]", res).forEach(el => el.addEventListener("click", async () => {
    const sp = S.spanIndex[el.dataset.span];
    $("#findModal").hidden = true;
    if (sp.page !== S.page) await gotoPage(sp.page);
    select({ kind: "span", id: sp.id });
    $(`.sbox[data-span="${sp.id}"]`)?.scrollIntoView({ block: "center", inline: "center" });
  }));
}

async function replaceAll() {
  const needle = $("#findText").value;
  if (!needle) return;
  const repl = $("#replaceText").value;
  const matchCase = $("#findCase").checked;
  const matches = findMatches(await allSpans(), needle, matchCase);
  if (!matches.length) return toast("Nothing to replace");
  const re = new RegExp(needle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), matchCase ? "g" : "gi");
  mutate(() => {
    for (const sp of matches) {
      const e = ensureSpanEdit(sp.id);
      e.text = (e.text ?? sp.text).replace(re, () => repl);
    }
  });
  toast(`Replaced in ${matches.length} place(s)`);
  runFind();
  drawOverlay();
}

// ---------------------------------------------------------------- download
async function download() {
  if (!S.doc) return;
  $("#btnDownload").disabled = true;
  status("Building PDF …");
  try {
    const res = await postJSON(`/api/documents/${S.doc.id}/export`, { edits: S.edits });
    const blob = await res.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = S.doc.name || "document.pdf";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    status(`Downloaded ${a.download} (${(blob.size / 1024).toFixed(0)} KB)`);
  } catch (e) {
    toast("Export failed: " + e.message, true);
  } finally {
    $("#btnDownload").disabled = false;
  }
}

// ---------------------------------------------------------------- wiring
function setTool(t) {
  S.tool = t;
  $$(".tool").forEach(b => b.classList.toggle("active", b.dataset.tool === t));
  $("#overlay").className = "overlay tool-" + t;
  pickStyleFor = null;
}

$$(".tool").forEach(b => b.addEventListener("click", () => setTool(b.dataset.tool)));
$("#btnUndo").addEventListener("click", undo);
$("#btnRedo").addEventListener("click", redo);
$("#btnDownload").addEventListener("click", download);
$("#zoomIn").addEventListener("click", () => { S.fit = false; setZoom(S.zoom * 1.2); });
$("#zoomOut").addEventListener("click", () => { S.fit = false; setZoom(S.zoom / 1.2); });
$("#btnSheetDone").addEventListener("click", () => { finishInline(); select(null); });
$("#zoomFit").addEventListener("click", () => fitWidth());
$("#btnRestorePage").addEventListener("click", () => togglePageDelete(S.page));
$("#fileInput").addEventListener("change", ev => uploadFile(ev.target.files[0]));
$("#fileInput2").addEventListener("change", ev => uploadFile(ev.target.files[0]));
$("#btnFind").addEventListener("click", () => { $("#findModal").hidden = false; $("#findText").focus(); });
$("#btnFindRun").addEventListener("click", runFind);
$("#btnReplaceAll").addEventListener("click", replaceAll);
$("#findText").addEventListener("keydown", ev => { if (ev.key === "Enter") runFind(); });
$$("[data-close]").forEach(b => b.addEventListener("click", () => (b.closest(".modal").hidden = true)));

$("#stage").addEventListener("wheel", ev => {
  if (!ev.ctrlKey || !S.doc) return;
  ev.preventDefault();
  S.fit = false;
  setZoom(S.zoom * (ev.deltaY < 0 ? 1.1 : 1 / 1.1));
}, { passive: false });

// pinch to zoom (touch screens), keeping the point between the fingers in place
let pinch = null;
const touchDist = t => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);
$("#stage").addEventListener("touchstart", ev => {
  if (ev.touches.length !== 2 || !S.doc) return;
  cancelDrag();
  const st = $("#stage").getBoundingClientRect();
  const mx = (ev.touches[0].clientX + ev.touches[1].clientX) / 2 - st.left;
  const my = (ev.touches[0].clientY + ev.touches[1].clientY) / 2 - st.top;
  pinch = { d: touchDist(ev.touches), z: S.zoom, mx, my, sx: $("#stage").scrollLeft, sy: $("#stage").scrollTop, raf: 0 };
}, { passive: true });
$("#stage").addEventListener("touchmove", ev => {
  if (!pinch || ev.touches.length !== 2) return;
  ev.preventDefault();
  const ratio = touchDist(ev.touches) / pinch.d;
  cancelAnimationFrame(pinch.raf);
  pinch.raf = requestAnimationFrame(() => {
    if (!pinch) return;
    const z0 = S.zoom;
    S.fit = false;
    setZoom(pinch.z * ratio);
    const k = S.zoom / pinch.z, stg = $("#stage");
    stg.scrollLeft = (pinch.sx + pinch.mx) * k - pinch.mx;
    stg.scrollTop = (pinch.sy + pinch.my) * k - pinch.my;
  });
}, { passive: false });
$("#stage").addEventListener("touchend", ev => { if (ev.touches.length < 2) pinch = null; }, { passive: true });

const stage = $("#stage");
stage.addEventListener("dragover", ev => { ev.preventDefault(); $("#dropzone").classList.add("drag"); });
stage.addEventListener("dragleave", () => $("#dropzone").classList.remove("drag"));
stage.addEventListener("drop", ev => {
  ev.preventDefault();
  $("#dropzone").classList.remove("drag");
  const f = ev.dataTransfer.files[0];
  if (f) uploadFile(f);
});

document.addEventListener("keydown", ev => {
  const typing = ev.target.matches("input, textarea, select");
  const mod = ev.ctrlKey || ev.metaKey;
  if (mod && ev.key.toLowerCase() === "z" && !typing) { ev.preventDefault(); ev.shiftKey ? redo() : undo(); return; }
  if (mod && ev.key.toLowerCase() === "y" && !typing) { ev.preventDefault(); redo(); return; }
  if (mod && ev.key.toLowerCase() === "f" && S.doc) { ev.preventDefault(); $("#btnFind").click(); return; }
  if (mod && ev.key.toLowerCase() === "s" && S.doc) { ev.preventDefault(); download(); return; }
  if (ev.key === "Escape") { $("#findModal").hidden = true; if (!typing) { select(null); setTool("select"); } return; }
  if (typing || !S.doc) return;
  if (ev.key === "Delete" || ev.key === "Backspace") { ev.preventDefault(); deleteSelected(); return; }
  if (ev.key === "Enter" && S.selected) { ev.preventDefault(); startInline(S.selected); return; }
  const step = ev.shiftKey ? 5 : 0.5;
  const arrows = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] };
  if (arrows[ev.key] && S.selected) { ev.preventDefault(); nudge(...arrows[ev.key]); return; }
  if (ev.key === "PageDown") { gotoPage(S.page + 1); return; }
  if (ev.key === "PageUp") { gotoPage(S.page - 1); return; }
  const keys = { v: "select", t: "text", w: "whiteout", e: "erase", h: "highlight", r: "rect", i: "image", n: "note" };
  if (!mod && keys[ev.key.toLowerCase()]) setTool(keys[ev.key.toLowerCase()]);
});

let resizeTimer;
window.addEventListener("resize", () => {
  if (!S.doc) return;
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => (S.fit ? fitWidth() : drawOverlay()), 150);
});
restoreLast();
