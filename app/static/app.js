"use strict";

const $ = (id) => document.getElementById(id);
let state = null;
const picks = [];          // {page_id, x, y}
const canvases = {};       // page_id -> {canvas, ctx, img, scale}
// Decoded page bitmaps are immutable per uploaded page id; cache them so a
// re-render after a constraint edit does not re-download / re-decode every
// (possibly very large) sheet and briefly replace interactive canvases.
const pageImageCache = new Map();
// Page-id set currently represented by #pageGrid; cards are rebuilt only when
// the set changes (upload / reset), not on every pair/pin mutation.
let builtPageKey = null;

// Monotonic render generation: overlapping renders (e.g. error-path +
// success-path) must never append duplicate cards or overwrite canvases.
let renderToken = 0;
// Number of mutations currently in flight (drives the busy hint).
let pendingMutations = 0;

function banner(text, ok) {
  const b = $("banner");
  b.textContent = text;
  b.className = ok ? "ok" : "err";
  if (ok) {
    clearTimeout(banner._timer);
    banner._timer = setTimeout(() => { b.className = ""; }, 5000);
  }
}

function setBusy(delta) {
  pendingMutations = Math.max(0, pendingMutations + delta);
  $("busyHint").classList.toggle("on", pendingMutations > 0);
}

// ---------------------------------------------------------------- API
async function api(path, options = {}) {
  const resp = await fetch(path, options);
  let data = {};
  try {
    data = await resp.json();
  } catch (_) {
    data = {};
  }
  if (!resp.ok) {
    const err = new Error((data && data.error) || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.data = data || {};
    throw err;
  }
  return data;
}

/**
 * Apply a server state snapshot.  A response carrying an older revision
 * than the state currently shown (a slow late result from an earlier edit)
 * must never overwrite a newer successful change.
 */
function applyState(next, { force = false } = {}) {
  if (!next) return false;
  if (!force && state && typeof next.revision === "number"
      && typeof state.revision === "number"
      && next.revision < state.revision) {
    console.warn(`丢弃过期状态 r${next.revision}（当前 r${state.revision}）`);
    return false;
  }
  state = next;
  renderRevisionTags();
  return true;
}

function baseRevision() {
  return state && typeof state.revision === "number" ? state.revision : null;
}

/**
 * Run a mutation through the common error/state handling.
 * Returns the response data on success, null on failure (banner shown).
 */
async function runMutation(path, options, { button = null, successText = "", onSuccess = null } = {}) {
  if (button) button.disabled = true;
  setBusy(1);
  try {
    const data = await api(path, options);
    applyState(data.state);
    await render();
    if (onSuccess) onSuccess(data);
    if (successText) banner(successText, true);
    return data;
  } catch (e) {
    // 409 bodies carry the authoritative committed state (rolled-back or
    // revision-conflict).  Apply it so the UI never shows a phantom edit.
    if (e.data && e.data.state) applyState(e.data.state);
    await render();
    if (e.data && e.data.code === "revision_conflict") {
      banner(`并发编辑冲突：${e.message} 已载入最新状态，请重试刚才的操作。`, false);
    } else {
      banner(`${e.message}；已保留上次拼稿、固定位置与下载稿`, false);
    }
    return null;
  } finally {
    setBusy(-1);
    if (button) button.disabled = false;
    updatePickingHint();
  }
}

function jsonOptions(body) {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...body, base_revision: baseRevision() }),
  };
}

// ---------------------------------------------------------------- upload
$("uploadBtn").addEventListener("click", async () => {
  const files = $("fileInput").files;
  if (!files.length) return banner("请先选择 PNG 文件", false);
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  const btn = $("uploadBtn");
  btn.disabled = true;
  setBusy(1);
  try {
    const data = await api("/api/pages", { method: "POST", body: fd });
    applyState(data.state, { force: true });
    $("fileInput").value = "";
    picks.length = 0;
    await render();
    if (data.warning) {
      banner(`已上传 ${data.added.length} 张页，但${data.warning}`, false);
    } else {
      banner(`已上传 ${data.added.length} 张页（状态 r${state.revision}）`, true);
    }
  } catch (e) {
    banner(e.message, false);
  } finally {
    btn.disabled = false;
    setBusy(-1);
  }
});

$("refreshBtn").addEventListener("click", async () => {
  try {
    const data = await api("/api/state");
    applyState(data, { force: true });
    picks.length = 0;
    await render();
    banner(`已刷新到最新状态 r${state.revision}`, true);
  } catch (e) {
    banner(`刷新失败：${e.message}`, false);
  }
});

$("resetBtn").addEventListener("click", async () => {
  if (!confirm("确认清空全部页、点对、固定位置和拼稿？")) return;
  const btn = $("resetBtn");
  btn.disabled = true;
  try {
    const data = await api("/api/reset", { method: "POST" });
    applyState(data.state, { force: true });
    picks.length = 0;
    pageImageCache.clear();
    builtPageKey = null;
    await render();
    banner("已清空全部项目", true);
  } catch (e) {
    banner(e.message, false);
  } finally {
    btn.disabled = false;
  }
});

// ---------------------------------------------------------------- picking
function updatePickingHint() {
  const el = $("picking");
  if (!picks.length) {
    el.textContent = "尚未选点";
    el.className = "marker-hint muted";
  } else if (picks.length === 1) {
    const p = picks[0];
    el.innerHTML = `已选 A：页 <code>${escapeHtml(short(p.page_id))}</code> 上的点 (${p.x}, ${p.y})，请在另一张页上点对应点`;
    el.className = "marker-hint";
  } else {
    const [a, b] = picks;
    el.innerHTML = `已选 A：<code>${escapeHtml(short(a.page_id))}</code> (${a.x}, ${a.y}) 与 B：<code>${escapeHtml(short(b.page_id))}</code> (${b.x}, ${b.y})，可提交或清除重选`;
    el.className = "marker-hint";
  }
  const submit = $("addPairBtn");
  if (!pendingMutations || !submit.dataset.inflight) {
    submit.disabled = picks.length !== 2;
  }
  $("clearPickBtn").disabled = picks.length === 0;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (ch) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}

function short(id) {
  const page = state && state.pages.find((p) => p.id === id);
  return page ? page.filename : id;
}

$("clearPickBtn").addEventListener("click", () => {
  picks.length = 0;
  redrawMarkers();
  updatePickingHint();
});

$("addPairBtn").addEventListener("click", async () => {
  if (picks.length !== 2) return;
  const [a, b] = picks;
  if (a.page_id === b.page_id) {
    banner("两点必须分别落在两张不同的页上", false);
    return;
  }
  const tolerance = parseInt($("tolerance").value, 10);
  if (!Number.isFinite(tolerance) || tolerance < 0) {
    banner("容差必须是不小于 0 的整数", false);
    return;
  }
  const btn = $("addPairBtn");
  btn.dataset.inflight = "1";
  btn.disabled = true;
  const body = {
    page_a: a.page_id, ax: a.x, ay: a.y,
    page_b: b.page_id, bx: b.x, by: b.y,
    tolerance,
  };
  const data = await runMutation("/api/pairs", jsonOptions(body), {
    button: btn,
    successText: "点对已接受，已重新拼合",
    onSuccess: () => { picks.length = 0; },
  });
  delete btn.dataset.inflight;
  if (data) picks.length = 0;
  redrawMarkers();
  updatePickingHint();
});

async function loadPageImage(pageId) {
  if (pageImageCache.has(pageId)) return pageImageCache.get(pageId);
  const resp = await fetch(`/api/pages/${pageId}/image`);
  if (!resp.ok) throw new Error(`页图加载失败 HTTP ${resp.status}`);
  const blob = await resp.blob();
  const bmp = await createImageBitmap(blob);
  pageImageCache.set(pageId, bmp);
  return bmp;
}

function cardTagsHtml(page) {
  const tags = [];
  if (page.id === state.first_page) tags.push('<span class="tag first">基准首图</span>');
  if (state.pins[page.id]) tags.push('<span class="tag pinned">已固定</span>');
  if (state.solution && state.solution.pending.includes(page.id))
    tags.push('<span class="tag pending">待拼</span>');
  return tags.join("");
}

// Refresh only the status tags on existing cards (pair/pin edits change
// 待拼/已固定 badges without touching the canvases or their listeners).
function updateCardTags() {
  for (const page of state.pages) {
    const box = document.querySelector(`#card-${page.id} .card-tags`);
    if (box) box.innerHTML = cardTagsHtml(page);
  }
}

async function ensurePageCards(token) {
  const key = state.pages.map((p) => p.id).join("|");
  if (key === builtPageKey) {
    updateCardTags();
    return;
  }

  const grid = $("pageGrid");
  // Load all images first so a superseded render cannot leave duplicate
  // cards / stale canvases behind.
  const entries = await Promise.all(state.pages.map(async (page) => {
    try {
      return { page, img: await loadPageImage(page.id) };
    } catch (e) {
      return { page, img: null };
    }
  }));
  if (token !== renderToken) return;

  grid.innerHTML = "";
  for (const k of Object.keys(canvases)) delete canvases[k];

  for (const { page, img } of entries) {
    const card = document.createElement("div");
    card.className = "page-card";
    card.id = `card-${page.id}`;
    card.innerHTML = `
      <h3><span class="card-filename">${escapeHtml(page.filename)}</span><span class="card-tags">${cardTagsHtml(page)}</span></h3>
      <div class="page-meta">${page.width} × ${page.height} px · id ${page.id}</div>
      <canvas></canvas>`;
    grid.appendChild(card);

    const canvas = card.querySelector("canvas");
    const ctx = canvas.getContext("2d");
    const maxW = 340;
    const scale = img ? Math.min(1, maxW / img.width) : 1;
    canvas.width = page.width;
    canvas.height = page.height;
    canvas.style.width = `${Math.round(page.width * scale)}px`;
    canvas.style.height = `${Math.round(page.height * scale)}px`;
    if (img) ctx.drawImage(img, 0, 0);
    canvases[page.id] = { canvas, ctx, img, scale };

    canvas.addEventListener("click", (ev) => {
      const rect = canvas.getBoundingClientRect();
      const x = Math.round((ev.clientX - rect.left) * (canvas.width / rect.width));
      const y = Math.round((ev.clientY - rect.top) * (canvas.height / rect.height));
      if (picks.length === 1 && picks[0].page_id === page.id) {
        banner("请在另一张页上点 B 点（同一张页上的两个点不能配对）", false);
        return;
      }
      if (picks.length >= 2) picks.length = 0;
      // replace an earlier pick on the same page
      const existing = picks.findIndex((p) => p.page_id === page.id);
      if (existing >= 0) picks.splice(existing, 1);
      picks.push({ page_id: page.id, x, y });
      redrawMarkers();
      updatePickingHint();
    });
  }
  builtPageKey = key;
}

function redrawMarkers() {
  for (const [pid, c] of Object.entries(canvases)) {
    c.ctx.clearRect(0, 0, c.canvas.width, c.canvas.height);
    if (c.img) c.ctx.drawImage(c.img, 0, 0);
    const pick = picks.find((p) => p.page_id === pid);
    if (!pick) continue;
    const label = picks.indexOf(pick) === 0 ? "A" : "B";
    c.ctx.fillStyle = label === "A" ? "#1565c0" : "#c62828";
    c.ctx.beginPath();
    c.ctx.arc(pick.x, pick.y, 8, 0, Math.PI * 2);
    c.ctx.fill();
    c.ctx.fillStyle = "#fff";
    c.ctx.font = "bold 12px sans-serif";
    c.ctx.textAlign = "center";
    c.ctx.textBaseline = "middle";
    c.ctx.fillText(label, pick.x, pick.y + 0.5);
  }
}

// ---------------------------------------------------------------- pairs table
function renderPairRows() {
  const tb = $("pairRows");
  if (!state.pairs.length) {
    tb.innerHTML = '<tr><td colspan="7" class="muted">暂无点对</td></tr>';
    return;
  }
  tb.innerHTML = state.pairs.map((p, i) => `
    <tr>
      <td>${i + 1}</td>
      <td>${escapeHtml(short(p.page_a))}</td><td>(${p.ax}, ${p.ay})</td>
      <td>${escapeHtml(short(p.page_b))}</td><td>(${p.bx}, ${p.by})</td>
      <td>±${p.tolerance}</td>
      <td><button class="danger" data-pair="${p.id}">删除</button></td>
    </tr>`).join("");
  tb.querySelectorAll("button[data-pair]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.dataset.pair;
      runMutation(`/api/pairs/${encodeURIComponent(id)}`, {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ base_revision: baseRevision() }),
      }, { button: btn, successText: "点对已删除，已重新拼合" });
    });
  });
}

// ---------------------------------------------------------------- pins table
function renderPinRows() {
  const tb = $("pinRows");
  if (!state.pages.length) {
    tb.innerHTML = '<tr><td colspan="6" class="muted">暂无页</td></tr>';
    return;
  }
  const sol = state.solution;
  tb.innerHTML = state.pages.map((page) => {
    const r = sol && sol.ranges[page.id];
    const pin = state.pins[page.id];
    const isFirst = page.id === state.first_page;
    const dxText = r ? `[${r.dx_min}, ${r.dx_max}]` : '<span class="tag pending">待拼</span>';
    const dyText = r ? `[${r.dy_min}, ${r.dy_max}]` : "—";
    const status = isFirst ? "基准（0,0）" : pin ? "已固定" : "未固定";
    const pv = pin || { x: r ? r.dx_min : 0, y: r ? r.dy_min : 0 };
    return `
    <tr>
      <td>${escapeHtml(page.filename)}</td>
      <td>${status}</td>
      <td>${dxText}</td>
      <td>${dyText}</td>
      <td>
        <input type="number" id="px-${page.id}" value="${pv.x}" style="width:80px"
               ${isFirst ? "disabled" : ""}>
        <input type="number" id="py-${page.id}" value="${pv.y}" style="width:80px"
               ${isFirst ? "disabled" : ""}>
      </td>
      <td>
        ${isFirst ? "" : `
          <button data-pin="${page.id}" class="pinbtn">固定并重拼</button>
          ${pin ? `<button class="danger" data-unpin="${page.id}">取消固定</button>` : ""}`}
      </td>
    </tr>`;
  }).join("");

  tb.querySelectorAll("button[data-pin]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const pid = btn.dataset.pin;
      const x = parseInt($(`px-${pid}`).value, 10);
      const y = parseInt($(`py-${pid}`).value, 10);
      if (!Number.isFinite(x) || !Number.isFinite(y)) {
        banner("固定坐标必须是整数", false);
        return;
      }
      runMutation("/api/pins", jsonOptions({ page_id: pid, x, y }), {
        button: btn,
        successText: `页 ${short(pid)} 已固定在 (${x}, ${y})，其余固定页保持原位`,
      });
    });
  });
  tb.querySelectorAll("button[data-unpin]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const pid = btn.dataset.unpin;
      runMutation(`/api/pins/${encodeURIComponent(pid)}`, {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ base_revision: baseRevision() }),
      }, { button: btn, successText: `页 ${short(pid)} 已取消固定` });
    });
  });
}

// ---------------------------------------------------------------- solution
function renderRevisionTags() {
  const rev = state && typeof state.revision === "number" ? `r${state.revision}` : "";
  const a = $("revInfo");
  const b = $("montageRev");
  if (a) a.textContent = rev ? `状态版本 ${rev}` : "";
  if (b) b.textContent = rev ? `（${rev}）` : "";
}

function renderSolution() {
  const info = $("solutionInfo");
  const link = $("downloadLink");
  const noM = $("noMontage");
  const box = $("montageBox");
  const sol = state.solution;

  if (!sol) {
    info.textContent = "尚未求解";
  } else {
    const included = state.pages.filter((p) => sol.ranges[p.id]);
    let html = `参与合成 <b>${included.length}</b> 页：` +
      included.map((p) => `<code>${escapeHtml(short(p.id))}</code>`).join("、");
    if (sol.pending.length) {
      html += `；以下 <b style="color:var(--bad)">${sol.pending.length}</b> 页无法通过点对链连到首图/固定页，列为<b>待拼</b>，不进入合成：` +
        sol.pending.map((id) => `<code>${escapeHtml(short(id))}</code>`).join("、");
    } else {
      html += "；所有页均已连到首图或固定页。";
    }
    info.innerHTML = html;
  }

  if (state.has_montage) {
    const rev = typeof state.revision === "number" ? state.revision : "0";
    link.style.display = "inline-block";
    link.href = `/api/montage?rev=${rev}`;
    noM.style.display = "none";
    box.innerHTML = `<img alt="montage" src="/api/montage?rev=${rev}">`;
    const img = box.querySelector("img");
    if (img) {
      img.addEventListener("error", () => {
        box.innerHTML = '<span class="muted">拼稿图片暂时无法加载，请点“刷新状态”重试</span>';
      }, { once: true });
    }
    if (state.montage_bounds) {
      const [x0, y0, w, h] = state.montage_bounds;
      info.innerHTML += ` 画布范围原点偏移 (${x0}, ${y0})，尺寸 ${w} × ${h} px。`;
    }
  } else {
    link.style.display = "none";
    noM.style.display = "inline";
    box.innerHTML = "";
  }
  renderRevisionTags();
}

async function render() {
  if (!state) return;
  const token = ++renderToken;
  await ensurePageCards(token);
  if (token !== renderToken) return; // a newer render superseded this one
  redrawMarkers();
  renderPairRows();
  renderPinRows();
  renderSolution();
  updatePickingHint();
}

// ---------------------------------------------------------------- init
(async function init() {
  try {
    const data = await api("/api/state");
    applyState(data, { force: true });
    await render();
  } catch (e) {
    banner("初始化失败：" + e.message, false);
  }
})();
