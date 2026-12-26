// ── Utilities ────────────────────────────────────────────────────────────────
const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const attr = (x) => x.attributes || {};
function qs(params) { return new URLSearchParams(params).toString(); }
async function fetchJson(url) { const r = await fetch(url); if (!r.ok) throw new Error(await r.text()); return r.json(); }

// ── Canvas & State ────────────────────────────────────────────────────────────
const canvas = $("graph");
const ctx = canvas.getContext("2d");
const state = {
  lod: "symbol", view: "overview", edge: "all", depth: 1, graph: null,
  nodes: [], edges: [], byKey: new Map(), adjacent: new Map(), files: [], fileTotal: 0,
  selected: null, activeFile: null, hover: null, dragging: false, dragNode: null,
  scale: 1, ox: 0, oy: 0, lastX: 0, lastY: 0, alpha: 0,
  request: 0, inspection: 0,
};

// ── Node / Edge color palettes ────────────────────────────────────────────────
const colors = {
  package:"#38bdf8", file:"#10b981", markdown:"#f5a524", class:"#9b7cff",
  interface:"#b9a2ff", method:"#9b96ff", function:"#57c7fa", symbol:"#c4b5fd",
};
const edgeColors = {
  calls:"#57c7fa", imports:"#55d6ae", extends:"#9b7cff",
  implements:"#b9a2ff", doc_links:"#f5a524", contains:"#64748b",
};

// ── Data loading ──────────────────────────────────────────────────────────────
// 同一次操作只接受最后发起的查找或视图请求。
function beginRequest() {
  $("searchHits").hidden = true;
  $("traceError").textContent = "";
  state.inspection++;
  return ++state.request;
}
async function loadOverview() {
  const request = beginRequest();
  const graph = await fetchJson(`/api/graph?${qs({lod:state.lod, focus:$("command").value, max_nodes:1200, max_edges:3600})}`);
  if (request === state.request) setGraph(graph, "overview");
}
async function loadLocal(id) {
  if (!id) return;
  const request = beginRequest();
  const graph = await fetchJson(`/api/neighborhood?${qs({id, depth:state.depth, edge_kind:state.edge, max_nodes:650, max_edges:1800})}`);
  if (request !== state.request) return;
  setGraph(graph, "local");
  applyLocalLayout(id);
  fit(); heat(); draw();
  if (state.byKey.has(id)) inspect(id);
}
async function searchCommand() {
  const q = $("command").value.trim();
  if (!q) return loadOverview();
  if (state.byKey.has(q)) return loadLocal(q);
  const request = beginRequest();
  const list = $("searchHits");
  list.replaceChildren();
  try {
    const exact = await fetchJson(`/api/definitions?${qs({q})}`);
    if (request !== state.request) return;
    const result = exact.matches.length ? exact : await fetchJson(`/api/search?${qs({q, limit:50})}`);
    if (request !== state.request) return;
    const choose = n => exact.matches.length ? loadTrace(n.id) : loadLocal(n.id);
    if (result.matches.length === 1) return choose(result.matches[0]);
    if (!result.matches.length) list.textContent = "No matches. Try a different name.";
    if (result.truncated || result.matches.length === 50) list.textContent = "Showing the first 50 matches.";
    for (const n of result.matches) {
      const button = document.createElement("button");
      button.textContent = `${n.label} · ${n.kind}\n${n.file_path || n.id}${n.metadata?.line ? ":" + n.metadata.line : ""}`;
      button.onclick = () => choose(n);
      list.append(button);
    }
  } catch {
    if (request !== state.request) return;
    list.textContent = "Search unavailable. Check the local index.";
  }
  list.hidden = false;
}
async function loadExplorer() {
  const result = await fetchJson(`/api/files?${qs({q:$("fileFilter").value, limit:5000})}`);
  state.files = (result.files || []).map(node => ({key:node.id, attributes:node}));
  state.fileTotal = result.total_matches || state.files.length;
  $("explorerCount").textContent = `${result.returned || state.files.length} / ${state.fileTotal}`;
  renderFolderTree();
  renderLegend();
}

// ── Graph state management ────────────────────────────────────────────────────
function clearSelection() {
  state.inspection++;
  state.selected = null;
  $("selectionTitle").textContent = "No selection";
  $("details").textContent = "Choose a node or search for a function.";
  $("nodeDetails").style.display = "none";
  syncSelectionActions();
}
function setGraph(graph, view) {
  state.view = view;
  state.hover = null;
  $("hoverPill").textContent = "hover none";
  $("traceSites").replaceChildren();
  $("traceStatus").textContent = "";
  syncViewButtons();
  clearSelection();
  state.graph = graph; state.nodes = graph.nodes || []; state.edges = graph.edges || [];
  state.byKey = new Map(state.nodes.map(n => [n.key, n]));
  state.adjacent = new Map();
  for (const e of state.edges) {
    if (!state.adjacent.has(e.source)) state.adjacent.set(e.source, new Set());
    if (!state.adjacent.has(e.target)) state.adjacent.set(e.target, new Set());
    state.adjacent.get(e.source).add(e.target); state.adjacent.get(e.target).add(e.source);
  }
  layout(); renderFolderTree(); renderMetrics(); renderLegend(); resize(); fit(); heat();
}

// ── Folder Tree ───────────────────────────────────────────────────────────────
function buildFolderTree() {
  const q = $("fileFilter").value.trim().toLowerCase();
  const files = state.files.filter(n => {
    const a = attr(n), p = String(a.file_path || a.label || n.key);
    return !q || p.toLowerCase().includes(q);
  });
  const groups = new Map();
  for (const n of files) {
    const p = String(attr(n).file_path || attr(n).label || n.key);
    const dir = p.includes("/") ? p.split("/")[0] : "root";
    if (!groups.has(dir)) groups.set(dir, []);
    groups.get(dir).push({key:n.key, path:p});
  }
  $("explorerCount").textContent = q ? `${files.length} / ${state.files.length}` : `${files.length} / ${state.fileTotal || state.files.length}`;
  return [...groups.entries()].sort((a,b)=>b[1].length-a[1].length||a[0].localeCompare(b[0]));
}
function renderFolderTree() {
  const sortedGroups = buildFolderTree();
  let visibleGroups = sortedGroups.slice(0, 20);
  const activeKey = state.activeFile || state.selected;
  if (activeKey) {
    const ag = sortedGroups.find(([,items]) => items.some(i => i.key === activeKey));
    if (ag && !visibleGroups.includes(ag)) visibleGroups = [ag, ...visibleGroups.slice(0,19)];
  }
  $("folder-tree").innerHTML = visibleGroups.map(([dir, items], i) => {
    const sorted = items.sort((a,b)=>a.path.localeCompare(b.path));
    let visible = sorted.slice(0,90);
    if (activeKey) {
      const ai = sorted.find(x => x.key === activeKey);
      if (ai && !visible.includes(ai)) visible = [ai, ...visible.slice(0,89)];
    }
    return `<details ${i<3?"open":""}><summary>${esc(dir)} <small>${items.length}</small></summary>${visible.map(item => {
      const label = item.path.split("/").slice(1).join("/") || item.path.split("/").pop();
      const active = item.key === activeKey ? " activeFile" : "";
      return `<button class="${active}" data-node="${esc(item.key)}" data-file="${esc(item.path)}">${esc(label)}</button>`;
    }).join("")}</details>`;
  }).join("") || "<p style='color:var(--muted);font-size:12px;margin:0'>No files match this filter.</p>";
}
function expandAll() {
  $("folder-tree").querySelectorAll("details").forEach(d => d.open = true);
}
function collapseAll() {
  $("folder-tree").querySelectorAll("details").forEach(d => d.open = false);
}
function onFolderClick(e) {
  const b = e.target.closest("button[data-node]");
  if (!b) return;
  state.activeFile = b.dataset.node;
  $("command").value = b.dataset.file;
  renderFolderTree();
  loadLocal(b.dataset.node);
}

// ── Legend ────────────────────────────────────────────────────────────────────
function renderLegend() {
  const usedNodeKinds = new Set(state.nodes.map(n => attr(n).kind).filter(Boolean));
  const usedEdgeKinds = new Set(state.edges.map(e => attr(e).kind).filter(Boolean));
  const nodeLegend = $("node-legend");
  const edgeLegend = $("edge-legend");
  if (!nodeLegend || !edgeLegend) return;
  if (!usedNodeKinds.size && !usedEdgeKinds.size) return;
  nodeLegend.innerHTML = [...usedNodeKinds].map(kind =>
    `<div class="legend-item"><div class="legend-dot" style="background:${colors[kind]||'#94a3b8'}"></div>${esc(kind)}</div>`
  ).join("");
  edgeLegend.innerHTML = [...usedEdgeKinds].map(kind =>
    `<div class="legend-item"><div class="legend-line" style="background:${edgeColors[kind]||'#64748b'}"></div>${esc(kind)}</div>`
  ).join("");
}

// ── Metrics / HUD ─────────────────────────────────────────────────────────────
function renderMetrics() {
  const s = state.graph?.stats || {}, a = state.graph?.attributes || {};
  $("backend").textContent = a.backend || s.backend || "sqlite";
  $("viewCount").textContent = `${state.nodes.length} / ${state.edges.length}`;
  $("modePill").textContent = state.view === "trace"
    ? `${s.direction} · ${s.depth} hop${s.depth === 1 ? "" : "s"}`
    : `${state.view} · ${state.lod}`;
  $("metrics").innerHTML = metric("nodes", state.nodes.length) + metric("edges", state.edges.length) + (state.view === "trace" ? "" : metric("total nodes", s.node_count ?? "n/a") + metric("total edges", s.edge_count ?? "n/a"));
}
function metric(k, v) { return `<div class="metric"><span>${esc(k)}</span><b>${esc(v)}</b></div>`; }
function syncViewButtons() {
  document.querySelectorAll("[data-view]").forEach(x => x.classList.toggle("active", x.dataset.view === state.view));
}
function syncSelectionActions() {
  $("openLocal").disabled = !state.selected;
  $("copyId").disabled = !state.selected;
  $("blastHighlight").disabled = !["function","method"].includes(attr(state.byKey.get(state.selected) || {}).kind);
  $("blastClear").disabled = state.view !== "trace";
}

// ── Accordion controls ────────────────────────────────────────────────────────
document.querySelectorAll(".accordion-toggle").forEach(btn => {
  btn.addEventListener("click", () => {
    const body = $(btn.dataset.target);
    if (!body) return;
    const collapsed = body.classList.toggle("collapsed");
    btn.querySelector(".accordion-arrow").textContent = collapsed ? "▸" : "▾";
  });
});

// ── Layout / Physics ──────────────────────────────────────────────────────────
function groupKey(n) {
  const a = attr(n), p = String(a.file_path || a.label || n.key);
  if (state.lod === "package") return "package";
  if (state.lod === "file" || a.kind === "file" || a.kind === "markdown") return p.includes("/") ? p.split("/")[0] : "root";
  return p.includes("/") ? p.split("/").slice(0,2).join("/") : (a.kind || "root");
}
function hashFloat(value) {
  let h = 2166136261;
  for (let i = 0; i < value.length; i++) h = Math.imul(h ^ value.charCodeAt(i), 16777619);
  return (h >>> 0) / 4294967295;
}
// 同一对符号的多处调用共用箭头，原始边全部留给证据面板。
function layoutTrace() {
  const pairs = new Map();
  for (const edge of state.edges) pairs.set(JSON.stringify([edge.source, edge.target]), edge);
  state.traceLinks = [...pairs.values()];
  const root = state.byKey.get(state.graph.attributes.focus);
  if (!root) return;
  // 仅用首次发现的父节点分配扇区，绘制时仍保留环、自调用和跨层边。
  const children = new Map(state.nodes.map(n => [n.key, []]));
  for (const n of state.nodes) {
    const parent = [...state.adjacent.get(n.key) || []].find(id =>
      state.byKey.has(id) && attr(state.byKey.get(id)).distance === attr(n).distance - 1);
    if (n !== root) children.get(parent ?? root.key).push(n);
  }
  const weights = new Map();
  function weight(n) {
    const total = children.get(n.key).reduce((sum, child) => sum + weight(child), 0);
    weights.set(n.key, Math.max(1,total));
    return weights.get(n.key);
  }
  weight(root);
  function place(n, angle, span) {
    const a = attr(n), distance = n === root ? 0 : a.distance;
    const x = distance ? 134 * distance * Math.cos(angle) : 0;
    const y = distance ? 134 * distance * Math.sin(angle) : 0;
    Object.assign(a, {x, y, pinned:true, r:distance ? 6 : 10});
    const branch = children.get(n.key);
    let start = angle - span/2;
    for (const child of branch) {
      // 叶子多的分支需要更多空间，同时保留同层相邻节点间的最小夹角。
      const step = span * (.4/branch.length + .6*weights.get(child.key)/weights.get(n.key));
      place(child, start + step/2, Math.min(step, 2.5));
      start += step;
    }
  }
  place(root, -.46, 2*Math.PI);
}
function layout() {
  if (state.view === "trace") return layoutTrace();
  const groups = new Map();
  for (const n of state.nodes) { const k = groupKey(n); if (!groups.has(k)) groups.set(k, []); groups.get(k).push(n); }
  const ordered = [...groups.values()].sort((a,b)=>b.length-a.length);
  const golden = Math.PI * (3 - Math.sqrt(5));
  const spread = Math.max(180, Math.min(720, 36 * Math.sqrt(state.nodes.length)));
  ordered.forEach((items, gi) => {
    const theta = gi * golden, rr = ordered.length === 1 ? 0 : spread * Math.sqrt((gi + .5) / ordered.length);
    const cx = Math.cos(theta) * rr * 1.28, cy = Math.sin(theta) * rr;
    const localStep = 10 + Math.min(9, Math.sqrt(items.length));
    items.sort((a,b)=>String(attr(a).label||a.key).localeCompare(String(attr(b).label||b.key)));
    items.forEach((n, i) => {
      const a = attr(n), noise = hashFloat(n.key), angle = (i + 1) * golden + noise * .9;
      const radius = Math.sqrt(i + 1) * localStep;
      a.x = cx + Math.cos(angle) * radius + (noise - .5) * 18;
      a.y = cy + Math.sin(angle) * radius + (hashFloat(n.key + ":y") - .5) * 18;
      a.gx = a.x; a.gy = a.y; a.vx = 0; a.vy = 0; a.pinned = false;
      a.r = Math.max(4, Number(a.size || 4) + (state.adjacent.get(n.key)?.size ? 2 : 0));
    });
  });
  state.alpha = .85;
}
function applyLocalLayout(centerId) {
  const center = state.byKey.get(centerId);
  if (!center || state.view !== "local") return;
  const direct = new Map();
  for (const e of state.edges) {
    if (e.source === centerId) direct.set(e.target, {edge:e, direction:"out"});
    else if (e.target === centerId) direct.set(e.source, {edge:e, direction:"in"});
  }
  const centerAttr = attr(center);
  Object.assign(centerAttr, {x:0, y:0, gx:0, gy:0, vx:0, vy:0, pinned:true, r:Math.max(9, centerAttr.r || 7)});
  const golden = Math.PI * (3 - Math.sqrt(5));
  const directNodes = [...direct.keys()].map(key => state.byKey.get(key)).filter(Boolean).sort((a,b) => {
    const da = direct.get(a.key), db = direct.get(b.key);
    return String(attr(da.edge).kind).localeCompare(String(attr(db.edge).kind)) || da.direction.localeCompare(db.direction) || String(attr(a).label || a.key).localeCompare(String(attr(b).label || b.key));
  });
  directNodes.forEach((node, i) => {
    const a = attr(node), relation = direct.get(node.key);
    const ring = Math.floor(i / 18);
    const angle = i * golden + (relation.direction === "in" ? Math.PI : 0);
    const radius = 145 + ring * 78 + (relation.direction === "in" ? 24 : 0);
    a.x = Math.cos(angle) * radius; a.y = Math.sin(angle) * radius;
    a.gx = a.x; a.gy = a.y; a.vx = 0; a.vy = 0; a.pinned = false;
  });
  const outerNodes = state.nodes.filter(node => node.key !== centerId && !direct.has(node.key)).sort((a,b) => String(attr(a).label || a.key).localeCompare(String(attr(b).label || b.key)));
  outerNodes.forEach((node, i) => {
    const a = attr(node), angle = i * golden + .6, radius = 370 + Math.floor(i / 24) * 92;
    a.x = Math.cos(angle) * radius; a.y = Math.sin(angle) * radius;
    a.gx = a.x; a.gy = a.y; a.vx = 0; a.vy = 0; a.pinned = false;
  });
}
function tick() {
  if (state.alpha < .01 || !state.nodes.length) return;
  const nodes = state.nodes.slice(0, 900), links = state.edges.slice(0, 2200);
  for (const e of links) {
    const s = state.byKey.get(e.source), t = state.byKey.get(e.target); if (!s || !t) continue;
    const a = attr(s), b = attr(t), dx = b.x - a.x, dy = b.y - a.y, d = Math.hypot(dx,dy) || 1;
    const f = (d - 82) * .0025 * state.alpha, fx = dx / d * f, fy = dy / d * f;
    if (!a.pinned) { a.vx += fx; a.vy += fy; } if (!b.pinned) { b.vx -= fx; b.vy -= fy; }
  }
  const spatial = nodes.slice().sort((a,b)=>attr(a).x-attr(b).x);
  for (let i=0;i<spatial.length;i++) for (let j=i+1;j<spatial.length;j++) {
    if (attr(spatial[j]).x - attr(spatial[i]).x > 34) break;
    const a = attr(spatial[i]), b = attr(spatial[j]), dx = b.x-a.x, dy = b.y-a.y, d = Math.hypot(dx,dy)||.01, min = (a.r||6)+(b.r||6)+6;
    if (d < min) { const f = (min-d)/d*.34*state.alpha; if(!a.pinned){a.vx-=dx*f;a.vy-=dy*f;} if(!b.pinned){b.vx+=dx*f;b.vy+=dy*f;} }
  }
  for (let i=0;i<nodes.length;i+=3) for (let j=i+1;j<Math.min(nodes.length,i+45);j+=3) {
    const a = attr(nodes[i]), b = attr(nodes[j]), dx = b.x-a.x, dy = b.y-a.y, d = Math.hypot(dx,dy)||.01, min = (a.r||6)+(b.r||6)+5;
    if (d < min) { const f = (min-d)/d*.18*state.alpha; if(!a.pinned){a.vx-=dx*f;a.vy-=dy*f;} if(!b.pinned){b.vx+=dx*f;b.vy+=dy*f;} }
  }
  for (const n of nodes) { const a = attr(n); if (!a.pinned) { a.vx += ((a.gx||0)-a.x)*.0018*state.alpha; a.vy += ((a.gy||0)-a.y)*.0018*state.alpha; } }
  for (const n of nodes) { const a = attr(n); if (!a.pinned) { a.x += (a.vx||0); a.y += (a.vy||0); } a.vx = (a.vx||0)*.72; a.vy = (a.vy||0)*.72; }
  state.alpha *= .95;
}
let animationFrame = 0;
function heat() {
  cancelAnimationFrame(animationFrame);
  const trace = state.view === "trace";
  const animate = !state.dragging && state.nodes.length && state.nodes.length < 500 &&
    !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const start = performance.now();
  if (!animate) { state.alpha=0; draw(); return; }
  state.alpha = 1;
  function frame() {
    if (trace) state.alpha = Math.max(0, 1 - (performance.now() - start) / 850);
    else tick();
    draw();
    if (state.alpha >= .01) animationFrame = requestAnimationFrame(frame);
  }
  frame();
}

function resize() {
  const r = canvas.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.floor(r.width*dpr)); canvas.height = Math.max(1, Math.floor(r.height*dpr)); ctx.setTransform(dpr,0,0,dpr,0,0); draw();
}
function fit() {
  if (!state.nodes.length) return;
  const xs = state.nodes.map(n=>attr(n).x), ys = state.nodes.map(n=>attr(n).y);
  const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
  const trace = state.view === "trace";
  const width = trace ? 2*Math.max(-minX,maxX) : maxX-minX;
  const height = trace ? 2*Math.max(-minY,maxY) : maxY-minY;
  state.scale = Math.min(1.85, canvas.clientWidth/Math.max(1,width)*.78, canvas.clientHeight/Math.max(1,height)*.78);
  state.ox = trace ? 0 : -((minX+maxX)/2)*state.scale;
  state.oy = trace ? 0 : -((minY+maxY)/2)*state.scale;
}
function screen(x,y){ return [x*state.scale+state.ox+canvas.clientWidth/2, y*state.scale+state.oy+canvas.clientHeight/2]; }
function world(x,y){ return [(x-state.ox-canvas.clientWidth/2)/state.scale, (y-state.oy-canvas.clientHeight/2)/state.scale]; }

function circle(x,y,r) {
  ctx.beginPath(); ctx.arc(x,y,r,0,Math.PI*2);
}
function traceArrow(a,b,dense) {
  const dx=b.x-a.x, dy=b.y-a.y, length=Math.hypot(dx,dy);
  ctx.save();
  ctx.translate(a.x,a.y);
  ctx.beginPath();
  if (a===b) {
    ctx.arc(0,-a.r-9,10,Math.PI*.75, Math.PI*2.25);
    ctx.stroke();
    ctx.translate(7,-a.r-2); ctx.rotate(.75*Math.PI);
  } else {
    ctx.rotate(Math.atan2(dy,dx));
    const end = Math.max(length*.5, length-b.r-3);
    ctx.moveTo(0,0); ctx.lineTo(end,0); ctx.stroke();
    ctx.translate(end*.68,0);
    if (dense) ctx.scale(.72,.72);
  }
  ctx.fillStyle=ctx.strokeStyle;
  ctx.beginPath(); ctx.moveTo(0,0); ctx.lineTo(-7,-3.5); ctx.lineTo(-7,3.5); ctx.closePath(); ctx.fill();
  ctx.restore();
}

function draw() {
  const width = canvas.clientWidth, height = canvas.clientHeight;
  ctx.clearRect(0,0,width,height);
  const trace = state.view === "trace", focus = state.hover || state.selected;
  const root = trace && state.graph?.attributes.focus;
  const dense = state.nodes.length > 90 && state.scale < 1.6;
  if (trace && state.byKey.has(root)) {
    const [cx,cy] = screen(0,0);
    ctx.strokeStyle = "#8ebcee26"; ctx.lineWidth = 1;
    ctx.setLineDash([2,6]);
    for (const d of new Set(state.nodes.map(n => attr(n).distance))) {
      if (d > 0) { circle(cx,cy,d*134*state.scale); ctx.stroke(); }
    }
    ctx.setLineDash([]);
  }
  const peers = state.adjacent.get(focus);
  const points = new Map();
  const labels = [];
  for (const n of state.nodes) {
    const a = attr(n), [x,y] = screen(a.x,a.y);
    const baseRadius = dense && n.key !== root ? 2.4 : (a.r || 5);
    const r = Math.min(15, Math.max(1.9,baseRadius*Math.sqrt(state.scale)));
    const selected = n.key === state.selected, hover = n.key === state.hover;
    const priority = hover ? 4 : selected ? 3 : n.key === root ? 2 : peers?.has(n.key) ? 1 : 0;
    const point = {x,y,r,priority,selected,color:n.key === root ? "#ffc576" : (colors[a.kind] || "#94a3b8")};
    points.set(n.key,point);
    if (priority || trace || (!focus && state.nodes.length < 180 && state.scale > .38)) {
      labels.push({...point,text:String(a.label || n.key)});
    }
  }
  for (const e of trace ? state.traceLinks || [] : state.edges) {
    const a = points.get(e.source), b = points.get(e.target);
    if (!a || !b) continue;
    const active = e.source === focus || e.target === focus;
    ctx.strokeStyle = edgeColors[attr(e).kind] || "#64748b";
    ctx.lineWidth = dense ? .88 : active ? 1.65 : 1;
    if (trace) {
      ctx.globalAlpha = active ? .94 : (state.hover ? .20 : dense ? .38 : .61);
      traceArrow(a,b,dense);
    } else {
      ctx.globalAlpha = focus ? (active ? .74 : .06) : (state.edges.length > 1600 ? .12 : .34);
      ctx.beginPath(); ctx.moveTo(a.x,a.y); ctx.lineTo(b.x,b.y); ctx.stroke();
    }
  }
  for (const [key,p] of points) {
    const {x,y,r,priority,selected,color} = p;
    if (x<-50 || y<-50 || x>width+50 || y>height+50) continue;
    const dim = !priority && (trace ? state.hover : focus);
    if (priority || trace || state.nodes.length < 180) {
      const glow = ctx.createRadialGradient(x,y,0,x,y,4*r);
      glow.addColorStop(0,color); glow.addColorStop(1,color+"00");
      ctx.globalAlpha = dim ? .09 : priority >= 2 ? .66 : .32;
      ctx.fillStyle=glow; ctx.fillRect(x-4*r,y-4*r,8*r,8*r);
    }
    ctx.globalAlpha = dim ? .33 : 1;
    ctx.fillStyle=color; circle(x,y,r); ctx.fill();
    if (priority || trace) {
      ctx.fillStyle="#eafaff"; circle(x,y,r*.46); ctx.fill();
    }
    if (selected || key === state.hover || key === root) {
      ctx.lineWidth=1.5; ctx.strokeStyle="#cbf1ff"; circle(x,y,r+4); ctx.stroke();
    }
    if (trace && state.alpha && !state.dragging) {
      const t=(1-state.alpha)*7-attr(state.byKey.get(key)).distance;
      if (t>0 && t<1) {
        ctx.globalAlpha = 1-t; ctx.strokeStyle=color; ctx.lineWidth=2;
        circle(x,y,r+6+t*22); ctx.stroke();
      }
    }
  }
  ctx.globalAlpha=1;
  drawLabels(labels,width,height,points);
}

function drawLabels(labels,width,height,points) {
  const boxes = [];
  ctx.font = "12px ui-monospace, monospace";
  ctx.textAlign = "center";
  for (const {x,y,r,text,priority} of labels.sort((a,b)=>b.priority-a.priority)) {
    if (x<0 || x>width || y<0 || y>height) continue;
    const label = text.length > 30 ? text.slice(0,27)+"…" : text;
    const w = Math.min(width,ctx.measureText(label).width+12);
    const cx = Math.max(w/2,Math.min(width-w/2,x));
    const cy = [y+r+18,y-r-18].find(row=>{
      if (row<12 || row>height-12) return false;
      if (boxes.some(b=>Math.abs(b.x-cx)<(b.w+w)/2+3 && Math.abs(b.y-row)<22)) return false;
      if (priority>=2) return true;
      for (const p of points.values()) {
        if (Math.abs(p.x-cx)<w/2+p.r && Math.abs(p.y-row)<12+p.r) return false;
      }
      return true;
    });
    if (cy===undefined) continue;
    ctx.fillStyle = priority >= 2 ? "#17374e" : "#081525dd";
    ctx.fillRect(cx-w/2,cy-10,w,20);
    ctx.fillStyle = priority >= 2 ? "#ffffff" : "#c8dce8";
    ctx.fillText(label,Math.round(cx),Math.round(cy)+4,Math.max(1,w-12));
    boxes.push({x:cx,y:cy,w});
    if (boxes.length===48) break;
  }
  ctx.textAlign = "start";
}
function pick(cx, cy) {
  const [wx,wy]=world(cx,cy); let best=null, bd=Infinity;
  for (const n of state.nodes) { const a=attr(n), d=Math.hypot(a.x-wx,a.y-wy); if (d<bd && d<18/Math.max(state.scale,.22)) { best=n; bd=d; } }
  return best;
}
function pointer(e) {
  const r = canvas.getBoundingClientRect();
  return [e.clientX - r.left, e.clientY - r.top];
}
function centerOn(id) {
  const node = state.byKey.get(id); if (!node) return;
  const a = attr(node); state.ox = -a.x * state.scale; state.oy = -a.y * state.scale;
}

// ── Node inspect & details panel ──────────────────────────────────────────────
async function inspect(id) {
  if (state.view === "trace") return selectTraceNode(id);
  const request = ++state.inspection;
  const data = await fetchJson(`/api/node?${qs({id, limit:80})}`); if (!data.found || request !== state.inspection) return;
  state.selected = id;
  const a = data.node;
  $("selectionTitle").textContent = a.label || id;
  syncSelectionActions();
  const selectedNode = state.byKey.get(id);
  if (selectedNode) attr(selectedNode).pinned = true;
  centerOn(id);

  // Basic kv details
  const kv = `<div class="kv"><span>kind</span><span>${esc(a.kind)}</span><span>path</span><span>${esc(a.file_path)}</span><span>in</span><span>${data.incoming_count}</span><span>out</span><span>${data.outgoing_count}</span></div>`;
  const edges = [...data.incoming.map(e=>edgeHtml("in",e)), ...data.outgoing.map(e=>edgeHtml("out",e))].join("");
  $("details").innerHTML = kv + `<div class="edgeList">${edges || "<p>No relationships.</p>"}</div>`;

  // Extended node details panel
  const ndPanel = $("nodeDetails");
  if (ndPanel) {
    ndPanel.style.display = "";
    $("nodeDetailsContent").innerHTML = `<span>kind</span><span>${esc(a.kind)}</span><span>file</span><span>${esc(a.file_path)}</span><span>label</span><span>${esc(a.label || id)}</span>`;
    // vscode:// link
    const vsLink = $("vscodeLink");
    const vsAnchor = $("vscodeLinkAnchor");
    if (a.file_path && vsLink && vsAnchor) {
      const line = (a.metadata && a.metadata.line) ? `:${a.metadata.line}` : "";
      vsAnchor.href = `vscode://file/${a.file_path}${line}`;
      vsLink.style.display = "";
    } else if (vsLink) {
      vsLink.style.display = "none";
    }
  }
  draw();
}
function edgeHtml(dir,e){ return `<div class="edge"><b>${esc(dir)} ${esc(e.kind)}</b><br>${esc(e.peer?.label||e.peer?.id||"")}<br><small>${esc(e.peer?.file_path||"")}</small></div>`; }

// ── UML panel ─────────────────────────────────────────────────────────────────
async function loadUml(nodeId, diagramType) {
  const content = $("umlContent");
  if (!content) return;
  content.innerHTML = "<span style='color:var(--muted)'>Loading…</span>";
  try {
    const result = await fetchJson(`/api/uml?${qs({node_id: nodeId, diagram_type: diagramType})}`);
    if (result.error) {
      content.innerHTML = `<span style='color:var(--accent-red)'>${esc(result.error)}</span>`;
      return;
    }
    const mermaidSrc = result.diagram || "";
    content.innerHTML = `<pre>${esc(mermaidSrc)}</pre>`;
    try {
      const rendered = await mermaid.render("mermaid-inline-" + Date.now(), mermaidSrc);
      content.innerHTML = rendered.svg;
    } catch (_) {
      // Keep the pre fallback
    }
  } catch (err) {
    content.innerHTML = `<span style='color:var(--accent-red)'>${esc(String(err))}</span>`;
  }
}
async function showUmlPopup(nodeId, diagramType) {
  const modal = $("uml-modal");
  const diagramDiv = $("umlModalDiagram");
  $("umlModalTitle").textContent = `UML: ${nodeId || ""}`;
  diagramDiv.innerHTML = "<span style='color:var(--muted)'>Loading…</span>";
  modal.style.display = "flex";
  try {
    const result = await fetchJson(`/api/uml?${qs({node_id: nodeId, diagram_type: diagramType})}`);
    if (result.error) {
      diagramDiv.innerHTML = `<span style='color:var(--accent-red)'>${esc(result.error)}</span>`;
      return;
    }
    const mermaidSrc = result.diagram || "";
    diagramDiv.innerHTML = `<pre>${esc(mermaidSrc)}</pre>`;
    try {
      const rendered = await mermaid.render("mermaid-popup-" + Date.now(), mermaidSrc);
      diagramDiv.innerHTML = rendered.svg;
    } catch (_) {
      // Keep the pre fallback
    }
  } catch (err) {
    diagramDiv.innerHTML = `<span style='color:var(--accent-red)'>${esc(String(err))}</span>`;
  }
}

// 追踪从服务端重新读取，不能依赖当前画布中碰巧已加载的边。
async function loadTrace(id) {
  if (!id) return;
  const request = beginRequest();
  const direction = $("blastMode").value, depth = $("blastDepth").value;
  try {
    const graph = await fetchJson(`/api/trace?${qs({id, direction, depth})}`);
    if (request !== state.request) return;
    setGraph(graph, "trace");
    const s = graph.stats;
    const warnings = ["Indexed bindings only · completeness and freshness unverified."];
    if (s.truncated) warnings.unshift("Truncated · reduce depth or choose a closer node.");
    if (s.unbound_sites) warnings.push(`${s.unbound_sites} scanned site(s) omitted.`);
    if (!state.edges.length) warnings.unshift("No bound calls in this view.");
    $("traceStatus").textContent = warnings.join("\n");
    const sites = $("traceSites");
    const title = document.createElement("h2");
    title.textContent = `Call sites · ${state.edges.length}`;
    sites.append(title);
    for (const e of state.edges) {
      const a = attr(e), caller = attr(state.byKey.get(e.source)), target = attr(state.byKey.get(e.target));
      const button = document.createElement("button");
      button.className = "trace-site";
      button.textContent = `${caller.label} → ${target.label}\n${caller.file_path}:${a.line}${a.callee_column != null ? ":" + a.callee_column : ""}`;
      button.onclick = () => { beginRequest(); selectTraceNode(e.source, e); };
      sites.append(button);
    }
    selectTraceNode(graph.attributes.focus);
    document.querySelector(".inspector").scrollTop = 0;
  } catch {
    if (request !== state.request) return;
    $("traceError").textContent = "Trace unavailable. Previous view retained. Search for an indexed definition.";
  }
}
function selectTraceNode(id, edge) {
  const a = attr(state.byKey.get(id));
  state.selected = id;
  $("selectionTitle").textContent = a.label;
  const line = edge ? attr(edge).line : a.line;
  const info = edge ? `Call · ${attr(edge).provenance} · ${attr(edge).confidence_tier}` : "Definition";
  const column = edge ? attr(edge).callee_column : null;
  const location = `${a.file_path}:${line}${column != null ? ":" + column : ""}`;
  $("details").textContent = `${info} · ${location}`;
  const copy = document.createElement("button");
  copy.className = "small-btn";
  copy.textContent = "Copy location";
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(location);
      copy.textContent = "Copied";
    } catch {
      copy.textContent = "Clipboard unavailable";
    }
  };
  $("details").append(document.createElement("br"), copy);
  syncSelectionActions();
  if (edge) {
    centerOn(id);
    document.querySelector(".inspector").scrollTop = 0;
  }
  draw();
}

// ── Polling ───────────────────────────────────────────────────────────────────
let _lastMtime = null;
async function pollStatus() {
  try {
    const result = await fetchJson("/api/status");
    const stats = result.stats || {};
    const mtime = stats.mtime_ns || null;
    if (mtime !== null) {
      const el = $("mtimeDisplay");
      const val = $("mtimeValue");
      if (el) el.style.display = "";
      if (val) val.textContent = new Date(Math.floor(mtime / 1e6)).toLocaleTimeString();
      if (_lastMtime !== null && mtime !== _lastMtime) {
        loadOverview();
      }
      _lastMtime = mtime;
    }
  } catch (_) {}
}
setInterval(pollStatus, 2000);

// ── Canvas event handlers ─────────────────────────────────────────────────────
canvas.addEventListener("mousedown", e => { const [x,y]=pointer(e), n=pick(x,y); state.dragging=true; state.dragNode=n; state.lastX=x; state.lastY=y; if(n) attr(n).pinned=true; });
window.addEventListener("mouseup", () => { state.dragging=false; state.dragNode=null; });
canvas.addEventListener("mousemove", e => {
  const [x,y]=pointer(e);
  if (state.dragging) {
    if (state.dragNode) { const [wx,wy]=world(x,y); Object.assign(attr(state.dragNode), {x:wx,y:wy,vx:0,vy:0}); heat(); }
    else { state.ox += x-state.lastX; state.oy += y-state.lastY; }
    state.lastX=x; state.lastY=y; return draw();
  }
  const n=pick(x,y); state.hover=n?.key||null; $("hoverPill").textContent = n ? "hover " + String(attr(n).label||n.key).slice(0,28) : "hover none"; canvas.style.cursor = n ? "pointer" : "grab"; draw();
});
canvas.addEventListener("click", e => {
  const [x,y]=pointer(e), n=pick(x,y);
  beginRequest();
  if (n) {
    inspect(n.key);
    // Show UML panel for clicked node
    const umlType = $("umlType");
    if (umlType && state.view !== "trace") loadUml(n.key, umlType.value);
  } else {
    clearSelection();
    draw();
  }
});
canvas.addEventListener("dblclick", e => { const [x,y]=pointer(e), n=pick(x,y); if(n) loadLocal(n.key); });
canvas.addEventListener("wheel", e => { e.preventDefault(); const [x,y]=pointer(e), [wx,wy]=world(x,y); state.scale=Math.min(8,Math.max(.05,state.scale*(e.deltaY<0?1.12:.89))); state.ox=x-canvas.clientWidth/2-wx*state.scale; state.oy=y-canvas.clientHeight/2-wy*state.scale; draw(); }, {passive:false});

// ── Sidebar button handlers ───────────────────────────────────────────────────
$("loadGraph").onclick = loadOverview;
$("fitGraph").onclick = () => { fit(); draw(); };
$("openLocal").onclick = () => state.selected && loadLocal(state.selected);
$("copyId").onclick = () => state.selected && navigator.clipboard?.writeText(state.selected);
$("command").addEventListener("keydown", e => { if(e.key==="Enter") searchCommand(); });
$("command").addEventListener("input", beginRequest);
document.addEventListener("keydown", e => { if (e.key === "Escape") beginRequest(); });
document.addEventListener("click", e => {
  if (!e.target.closest("#searchHits, #command")) $("searchHits").hidden = true;
});
$("edgeKind").onchange = e => { state.edge = e.target.value; if(state.view==="local" && state.selected) loadLocal(state.selected); };
$("depth").oninput = e => { state.depth = Number(e.target.value); };
$("fileFilter").addEventListener("input", renderFolderTree);
$("folder-tree").onclick = onFolderClick;
$("expandAll").onclick = expandAll;
$("collapseAll").onclick = collapseAll;

$("viewMode").onclick = e => {
  const b=e.target.closest("button[data-view]"); if(!b) return;
  b.dataset.view==="overview" ? loadOverview() : (state.selected && loadLocal(state.selected));
};
$("lodMode").onclick = e => {
  const b=e.target.closest("button[data-lod]"); if(!b) return;
  state.lod=b.dataset.lod; document.querySelectorAll("[data-lod]").forEach(x=>x.classList.toggle("active",x===b));
  loadOverview();
};

// ── UML handlers ──────────────────────────────────────────────────────────────
const showUmlBtn = $("showUml");
if (showUmlBtn) showUmlBtn.onclick = () => {
  if (!state.selected) return;
  const t = $("umlType");
  loadUml(state.selected, t ? t.value : "class");
};
const umlPopupBtn = $("umlPopup");
if (umlPopupBtn) umlPopupBtn.onclick = () => {
  if (!state.selected) return;
  const t = $("umlType");
  showUmlPopup(state.selected, t ? t.value : "class");
};
const umlModalClose = $("umlModalClose");
if (umlModalClose) umlModalClose.onclick = () => { $("uml-modal").style.display = "none"; };
$("uml-modal").addEventListener("click", e => { if (e.target === $("uml-modal")) $("uml-modal").style.display = "none"; });

$("blastDepth").oninput = e => { $("blastDepthDisplay").textContent = e.target.value; };
$("blastHighlight").onclick = () => loadTrace(state.selected);
$("blastClear").onclick = () => loadLocal(state.graph.attributes.focus);

// ── Window resize & animation loop ───────────────────────────────────────────
window.addEventListener("resize", resize);

// ── Boot ──────────────────────────────────────────────────────────────────────
loadExplorer(); loadOverview();
syncSelectionActions();
