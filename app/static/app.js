"use strict";

const $ = (id) => document.getElementById(id);
let state = null;
const picks = [];          // {page_id, x, y}
const canvases = {};       // page_id -> {canvas, ctx, img, scale}

function banner(text, ok) {
  const b = $("banner");
  b.textContent = text;
  b.className = ok ? "ok" : "err";
  if (ok) setTimeout(() => { b.className = ""; }, 4000);
}

async function api(path, options = {}) {
  const resp = await fetch(path, options);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    if (data.state) { state = data.state; render(); }
    throw new Error(data.error || `HTTP ${resp.status}`);
  }
  return data;
}

// ---------------------------------------------------------------- upload
$("uploadBtn").addEventListener("click", async () => {
  const files = $("fileInput").files;
  if (!files.length) return banner("请先选择 PNG 文件", false);
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  try {
    const data = await api("/api/pages", { method: "POST", body: fd });
    state = data.state;
    $("fileInput").value = "";
    render();
    banner(`已上传 ${data.added.length} 张页`, true);
  } catch (e) { banner(e.message, false); }
});

$("resetBtn").addEventListener("click", async () => {
  if (!confirm("确认清空全部页、点对、固定位置和拼稿？")) return;
  const data = await api("/api/reset", { method: "POST" });
  state = data.state;
  picks.length = 0;
  Object.keys(canvases).forEach((k) => delete canvases[k]);
  render();
});

// ---------------------------------------------------------------- picking
function updatePickingHint() {
  const el = $("picking");
  if (!picks.length) {
    el.textContent = "尚未选点";
    el.className = "marker-hint muted";
  } else if (picks.length === 1) {
    const p = picks[0];
    el.innerHTML = `已选 A：页 <code>${short(p.page_id)}</code> 上的点 (${p.x}, ${p.y})，请在另一张页上点对应点`;
    el.className = "marker-hint";
  }
  $("addPairBtn").disabled = picks.length !== 2;
  $("clearPickBtn").disabled = picks.length === 0;
}

function short(id) {
  const page = state?.pages.find((p) => p.id === id);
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
  const body = {
    page_a: a.page_id, ax: a.x, ay: a.y,
    page_b: b.page_id, bx: b.x, by: b.y,
    tolerance: parseInt($("tolerance").value, 10),
  };
  try {
    const data = await api("/api/pairs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    state = data.state;
    picks.length = 0;
    render();
    banner("点对已接受，已重新拼合", true);
  } catch (e) {
    render();
    banner(`点对被拒绝并退回：${e.message}；保留上次拼稿与固定位置`, false);
  }
});

async function loadPageImage(pageId) {
  const resp = await fetch(`/api/pages/${pageId}/image`);
  const blob = await resp.blob();
  return await createImageBitmap(blob);
}

async function buildPageCards() {
  const grid = $("pageGrid");
  grid.innerHTML = "";
  for (const page of state.pages) {
    const card = document.createElement("div");
    card.className = "page-card";
    card.id = `card-${page.id}`;
    const tags = [];
    if (page.id === state.first_page) tags.push('<span class="tag first">基准首图</span>');
    if (state.pins[page.id]) tags.push('<span class="tag pinned">已固定</span>');
    if (state.solution && state.solution.pending.includes(page.id))
      tags.push('<span class="tag pending">待拼</span>');
    card.innerHTML = `
      <h3>${page.filename}${tags.join("")}</h3>
      <div class="page-meta">${page.width} × ${page.height} px · id ${page.id}</div>
      <canvas></canvas>`;
    grid.appendChild(card);

    const canvas = card.querySelector("canvas");
    const ctx = canvas.getContext("2d");
    const img = await loadPageImage(page.id);
    const maxW = 340;
    const scale = Math.min(1, maxW / img.width);
    canvas.width = img.width;
    canvas.height = img.height;
    canvas.style.width = `${img.width * scale}px`;
    canvas.style.height = `${img.height * scale}px`;
    ctx.drawImage(img, 0, 0);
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
      // replace earlier pick on the same page
      const existing = picks.findIndex((p) => p.page_id === page.id);
      if (existing >= 0) picks.splice(existing, 1);
      picks.push({ page_id: page.id, x, y });
      redrawMarkers();
      updatePickingHint();
    });
  }
}

function redrawMarkers() {
  for (const [pid, c] of Object.entries(canvases)) {
    c.ctx.clearRect(0, 0, c.canvas.width, c.canvas.height);
    c.ctx.drawImage(c.img, 0, 0);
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

// ---------------------------------------------------------------- pairs
function renderPairRows() {
  const tb = $("pairRows");
  if (!state.pairs.length) {
    tb.innerHTML = '<tr><td colspan="7" class="muted">暂无点对</td></tr>';
    return;
  }
  tb.innerHTML = state.pairs.map((p, i) => `
    <tr>
      <td>${i + 1}</td>
      <td>${short(p.page_a)}</td><td>(${p.ax}, ${p.ay})</td>
      <td>${short(p.page_b)}</td><td>(${p.bx}, ${p.by})</td>
      <td>±${p.tolerance}</td>
      <td><button class="danger" data-pair="${p.id}">删除</button></td>
    </tr>`).join("");
  tb.querySelectorAll("button[data-pair]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const data = await api(`/api/pairs/${btn.dataset.pair}`, { method: "DELETE" });
        state = data.state;
        render();
        banner("点对已删除", true);
      } catch (e) { banner(e.message, false); }
    });
  });
}

// ---------------------------------------------------------------- pins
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
      <td>${page.filename}</td>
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
    btn.addEventListener("click", async () => {
      const pid = btn.dataset.pin;
      const x = parseInt($(`px-${pid}`).value, 10);
      const y = parseInt($(`py-${pid}`).value, 10);
      try {
        const data = await api("/api/pins", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ page_id: pid, x, y }),
        });
        state = data.state;
        render();
        banner(`页 ${short(pid)} 已固定在 (${x}, ${y})，其余固定页保持原位`, true);
      } catch (e) {
        render();
        banner(`固定失败并退回：${e.message}；固定位置与上次拼稿不变`, false);
      }
    });
  });
  tb.querySelectorAll("button[data-unpin]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const data = await api(`/api/pins/${btn.dataset.unpin}`, { method: "DELETE" });
        state = data.state;
        render();
        banner("已取消固定", true);
      } catch (e) { banner(e.message, false); }
    });
  });
}

// ---------------------------------------------------------------- solution
function renderSolution() {
  const info = $("solutionInfo");
  const link = $("downloadLink");
  const noM = $("noMontage");
  const box = $("montageBox");
  const sol = state.solution;

  if (!sol) {
    info.textContent = "尚未求解";
  } else if (sol.pending.length) {
    info.innerHTML = `以下页无法通过点对连到首图，列为<b>待拼</b>：` +
      sol.pending.map((id) => `<code>${short(id)}</code>`).join("、");
  } else {
    info.innerHTML = "所有页均已连到首图。";
  }

  if (state.has_montage) {
    link.style.display = "inline-block";
    link.href = `/api/montage?t=${Date.now()}`;
    noM.style.display = "none";
    box.innerHTML = `<img alt="montage" src="/api/montage?t=${Date.now()}">`;
    if (state.montage_bounds) {
      const [x0, y0, w, h] = state.montage_bounds;
      info.innerHTML += ` 画布范围原点偏移 (${x0}, ${y0})，尺寸 ${w} × ${h} px。`;
    }
  } else {
    link.style.display = "none";
    noM.style.display = "inline";
    box.innerHTML = "";
  }
}

async function render() {
  if (!state) return;
  await buildPageCards();
  redrawMarkers();
  renderPairRows();
  renderPinRows();
  renderSolution();
  updatePickingHint();
}

(async function init() {
  try {
    const resp = await fetch("/api/state");
    state = await resp.json();
    render();
  } catch (e) {
    banner("初始化失败：" + e.message, false);
  }
})();
