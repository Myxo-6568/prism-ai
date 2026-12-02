"use strict";

(() => {
  const canvas = document.getElementById("graph");
  const context = canvas.getContext("2d");
  const tree = document.getElementById("tree");
  const filterInput = document.getElementById("filter");
  const weightInput = document.getElementById("weight");
  const entityCount = document.getElementById("entity-count");
  const loading = document.getElementById("loading");
  const empty = document.getElementById("empty");
  const error = document.getElementById("error");
  const detail = document.getElementById("detail");
  const cacheStatus = document.getElementById("cache-status");
  let graph = null;
  let nodes = [];
  let nodeById = new Map();
  let edges = [];
  let selectedId = "me";
  let hoveredId = null;
  let focusMode = false;
  let filterTerm = "";
  let minimumWeight = 1;
  let scale = 1;
  let offsetX = 0;
  let offsetY = 0;
  let dragNode = null;
  let pointerDown = null;
  let panPointer = null;
  let width = 0;
  let height = 0;
  let ratio = 1;
  let bridge = null;

  const safeText = (element, value) => { element.textContent = String(value || ""); };

  function resize() {
    const bounds = canvas.getBoundingClientRect();
    ratio = Math.max(1, window.devicePixelRatio || 1);
    width = bounds.width;
    height = bounds.height;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    arrangeNodes();
  }

  function arrangeNodes() {
    if (!graph) return;
    const centerX = width / 2;
    const centerY = height / 2;
    const root = nodeById.get("me");
    if (root) { root.x = centerX; root.y = centerY; root.anchorX = centerX; root.anchorY = centerY; }
    const points = nodes.filter((node) => node.type === "entity");
    let index = 0;
    let ring = 0;
    let radius = 52;
    while (index < points.length) {
      const pointsInRing = Math.max(8, Math.floor((Math.PI * 2 * radius) / 22));
      for (let point = 0; point < pointsInRing && index < points.length; point += 1) {
        const node = points[index];
        const angle = (Math.PI * 2 * point / pointsInRing) + ring * 0.17;
        node.anchorX = centerX + Math.cos(angle) * radius;
        node.anchorY = centerY + Math.sin(angle) * radius;
        node.x = node.anchorX;
        node.y = node.anchorY;
        index += 1;
      }
      ring += 1;
      radius += 22;
    }
  }

  function nodeMatches(node) {
    if (node.type === "entity" && node.weight < minimumWeight) return false;
    if (!filterTerm) return true;
    const text = [node.name, node.category, node.summary, node.last_visited, ...(node.urls || [])].join(" ").toLowerCase();
    if (text.includes(filterTerm)) return true;
    if (node.type === "category") {
      const category = graph.categories.find((item) => item.id === node.id);
      return category?.entities.some((entity) =>
        [entity.name, entity.summary, ...entity.urls].join(" ").toLowerCase().includes(filterTerm)
        && entity.weight >= minimumWeight
      ) || false;
    }
    return false;
  }

  function visibleNodeIds() {
    const visible = new Set(["me"]);
    for (const category of graph.categories) {
      const children = category.entities.filter((entity) => {
        const node = nodeById.get(entity.id);
        return node && nodeMatches(node);
      });
      if (children.length) {
        visible.add(category.id);
        children.forEach((entity) => visible.add(entity.id));
      }
    }
    return visible;
  }

  function renderTree() {
    tree.replaceChildren();
    if (!graph) return;
    const visible = visibleNodeIds();
    const total = graph.history_count;
    const shown = nodes.filter((node) => node.type === "entity" && visible.has(node.id)).length;
    entityCount.textContent = `PAGES ${shown}/${total}`;
    const rootButton = document.createElement("button");
    rootButton.className = `tree-root${selectedId === "me" ? " selected" : ""}`;
    rootButton.type = "button";
    rootButton.textContent = `✦ Me (${graph.history_count || 0} pages)`;
    rootButton.addEventListener("click", () => selectNode("me"));
    tree.append(rootButton);
    for (const category of graph.categories) {
      const children = category.entities.filter((entity) => visible.has(entity.id));
      if (!children.length) continue;
      const details = document.createElement("details");
      details.open = Boolean(filterTerm) || selectedId === category.id
        || category.entities.some((entity) => entity.id === selectedId);
      const summary = document.createElement("summary");
      summary.classList.toggle("selected", selectedId === category.id);
      summary.textContent = category.name;
      const count = document.createElement("span");
      count.className = "count";
      count.textContent = String(children.length);
      summary.append(count);
      summary.addEventListener("click", (event) => {
        event.preventDefault();
        details.open = !details.open;
      });
      details.append(summary);
      const list = document.createElement("div");
      list.className = "entity-list";
      for (const entity of children) {
        const button = document.createElement("button");
        button.className = `entity-row${selectedId === entity.id ? " selected" : ""}`;
        button.type = "button";
        button.textContent = entity.name;
        const weight = document.createElement("span");
        weight.className = "count";
        weight.textContent = String(entity.visits);
        button.append(weight);
        button.addEventListener("click", () => selectNode(entity.id));
        list.append(button);
      }
      details.append(list);
      tree.append(details);
    }
  }

  function visibleEdges(visible) {
    return edges.filter((edge) => visible.has(edge.source) && visible.has(edge.target));
  }

  function neighbors(id) {
    const adjacent = new Set([id]);
    for (const edge of edges) {
      if (edge.source === id) adjacent.add(edge.target);
      if (edge.target === id) adjacent.add(edge.source);
    }
    return adjacent;
  }

  function draw() {
    context.clearRect(0, 0, width, height);
    if (!graph) { requestAnimationFrame(draw); return; }
    const visible = visibleNodeIds();
    const allowed = focusMode ? neighbors(selectedId) : null;
    const connected = hoveredId ? neighbors(hoveredId) : null;
    const drawEdges = visibleEdges(visible);
    context.save();
    context.translate(offsetX, offsetY);
    context.scale(scale, scale);
    for (const edge of drawEdges) {
      const source = nodeById.get(edge.source);
      const target = nodeById.get(edge.target);
      if (!source || !target) continue;
      const active = (!connected || connected.has(source.id) || connected.has(target.id))
        && (!allowed || (allowed.has(source.id) && allowed.has(target.id)));
      context.globalAlpha = active ? 0.8 : 0.09;
      context.strokeStyle = edge.style === "dashed" ? "#52525b" : (source.type === "root" ? "#3f3f46" : "#3f3f46");
      context.lineWidth = edge.style === "dashed" ? 0.8 : 0.65;
      context.setLineDash(edge.style === "dashed" ? [4, 5] : []);
      context.beginPath();
      context.moveTo(source.x, source.y);
      context.lineTo(target.x, target.y);
      context.stroke();
    }
    context.setLineDash([]);
    for (const node of nodes) {
      if (!visible.has(node.id)) continue;
      const active = (!connected || connected.has(node.id)) && (!allowed || allowed.has(node.id));
      const highlighted = selectedId === node.id || hoveredId === node.id;
      context.globalAlpha = active ? 1 : 0.16;
      const radius = node.type === "root" ? 8 : node.type === "category" ? 5.5 : 2.7 + node.weight * 0.22;
      if (highlighted || node.type === "root") {
        const glow = context.createRadialGradient(node.x, node.y, 0, node.x, node.y, radius * (node.type === "root" ? 4.5 : 3.2));
        glow.addColorStop(0, node.type === "root" ? "rgba(255,255,255,.28)" : "rgba(212,212,216,.2)");
        glow.addColorStop(1, "rgba(212,212,216,0)");
        context.fillStyle = glow;
        context.beginPath();
        context.arc(node.x, node.y, radius * 4.5, 0, Math.PI * 2);
        context.fill();
      }
      context.beginPath();
      context.arc(node.x, node.y, radius, 0, Math.PI * 2);
      context.fillStyle = node.type === "root" ? "#fff" : "#b4b4bc";
      context.fill();
      if (node.type !== "root") {
        context.strokeStyle = node.type === "category" ? "#e4e4e7" : "#71717a";
        context.lineWidth = node.type === "category" ? 1.2 : 0.7;
        context.stroke();
      }
      if (node.type === "entity" && !highlighted) continue;
      context.font = `${node.type === "category" ? "11px" : "10px"} -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
      context.textAlign = "center";
      context.textBaseline = "top";
      context.fillStyle = node.type === "category" || highlighted ? "#e4e4e7" : "#88888f";
      context.fillText(node.name, node.x, node.y + radius + 5);
    }
    context.restore();
    requestAnimationFrame(draw);
  }

  function pointerPosition(event) {
    const bounds = canvas.getBoundingClientRect();
    return { x: (event.clientX - bounds.left - offsetX) / scale, y: (event.clientY - bounds.top - offsetY) / scale };
  }

  function findNodeAt(position) {
    const visible = visibleNodeIds();
    for (let index = nodes.length - 1; index >= 0; index -= 1) {
      const node = nodes[index];
      if (!visible.has(node.id)) continue;
      const radius = node.type === "root" ? 12 : node.type === "category" ? 10 : 9;
      if (Math.hypot(position.x - node.x, position.y - node.y) < radius) return node;
    }
    return null;
  }

  function selectNode(id, updateTree = true) {
    selectedId = id;
    focusMode = false;
    const node = nodes.find((item) => item.id === id);
    if (node) {
      const bounds = canvas.getBoundingClientRect();
      offsetX = bounds.width / 2 - node.x * scale;
      offsetY = bounds.height / 2 - node.y * scale;
      showDetails(node);
    }
    if (updateTree) renderTree();
    else {
      tree.querySelectorAll(".selected").forEach((item) => item.classList.remove("selected"));
      tree.querySelectorAll("button, summary").forEach((item) => {
        if (item.textContent.trim().startsWith(node?.name || "\0")) item.classList.add("selected");
      });
    }
  }

  function showDetails(node) {
    safeText(document.getElementById("detail-title"), node.name);
    safeText(document.getElementById("detail-category"), node.type === "entity" ? node.category : node.type === "category" ? "Domain" : "Your browsing history");
    safeText(document.getElementById("detail-summary"), node.type === "entity" ? (node.title || node.url || node.category) : node.type === "category" ? `${node.entities.length} history entries from this domain.` : `${graph.history_count || 0} entries from your History list.`);
    const meta = document.getElementById("detail-meta");
    meta.textContent = node.type === "entity"
      ? `${node.visits} visits · Last visited ${node.last_visited}`
      : "";
    const urls = document.getElementById("detail-urls");
    urls.replaceChildren();
    for (const url of node.urls || []) {
      const link = document.createElement("a");
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = url;
      urls.append(link);
    }
    detail.hidden = false;
  }

  function setGraph(data, fromCache) {
    graph = data;
    nodes = [{ ...data.root, type: "root", x: NaN, y: NaN, vx: 0, vy: 0 }];
    nodeById = new Map(nodes.map((node) => [node.id, node]));
    edges = Array.isArray(data.edges) ? data.edges : [];
    for (const category of data.categories || []) {
      for (const entity of category.entities || []) {
        const entityNode = { ...entity, type: "entity", x: NaN, y: NaN, vx: 0, vy: 0 };
        nodes.push(entityNode);
        nodeById.set(entityNode.id, entityNode);
      }
    }
    arrangeNodes();
    const allEntities = data.history_count;
    cacheStatus.textContent = fromCache ? "History up to date" : `Refreshed ${new Date(data.generated_at * 1000).toLocaleString()}`;
    loading.hidden = true;
    error.hidden = true;
    empty.hidden = Boolean(allEntities);
    renderTree();
    detail.hidden = true;
  }

  function showLoading(message) {
    safeText(loading.querySelector("p"), message || "Loading your recent browsing history…");
    loading.hidden = false;
    empty.hidden = true;
    error.hidden = true;
  }

  function showError(message) {
    safeText(error, message || "Memory Nebula could not analyze browsing history.");
    loading.hidden = true;
    error.hidden = false;
  }

  window.nebulaSetGraph = setGraph;
  window.nebulaShowLoading = showLoading;
  window.nebulaShowError = showError;

  filterInput.addEventListener("input", () => {
    filterTerm = filterInput.value.trim().toLowerCase();
    renderTree();
  });
  weightInput.addEventListener("input", () => {
    minimumWeight = Number(weightInput.value);
    if (!graph) return;
    renderTree();
  });
  document.getElementById("focus").addEventListener("click", () => {
    focusMode = !focusMode;
    const selected = nodes.find((node) => node.id === selectedId);
    if (selected) {
      offsetX = width / 2 - selected.x * scale;
      offsetY = height / 2 - selected.y * scale;
    }
    document.getElementById("focus").classList.toggle("active", focusMode);
  });
  document.getElementById("refresh").addEventListener("click", () => {
    if (bridge) bridge.refresh_history();
  });
  document.getElementById("close-detail").addEventListener("click", () => { detail.hidden = true; });
  canvas.addEventListener("pointerdown", (event) => {
    const position = pointerPosition(event);
    pointerDown = { x: event.clientX, y: event.clientY };
    const hit = findNodeAt(position);
    if (hit) {
      dragNode = hit;
      selectedId = hit.id;
      showDetails(hit);
      renderTree();
    } else {
      panPointer = { x: event.clientX, y: event.clientY, offsetX, offsetY };
      canvas.classList.add("dragging");
    }
    canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener("pointermove", (event) => {
    if (dragNode && pointerDown) {
      const point = pointerPosition(event);
      dragNode.x = point.x;
      dragNode.y = point.y;
      return;
    }
    if (panPointer && pointerDown) {
      offsetX = panPointer.offsetX + event.clientX - panPointer.x;
      offsetY = panPointer.offsetY + event.clientY - panPointer.y;
      return;
    }
    const hit = findNodeAt(pointerPosition(event));
    hoveredId = hit ? hit.id : null;
    canvas.style.cursor = hit ? "pointer" : "grab";
  });
  canvas.addEventListener("pointerup", (event) => {
    if (dragNode && pointerDown && Math.hypot(event.clientX - pointerDown.x, event.clientY - pointerDown.y) < 4) {
      selectNode(dragNode.id);
    }
    dragNode = null;
    panPointer = null;
    pointerDown = null;
    canvas.classList.remove("dragging");
  });
  canvas.addEventListener("pointercancel", () => { dragNode = null; panPointer = null; pointerDown = null; });
  canvas.addEventListener("wheel", (event) => {
    event.preventDefault();
    const bounds = canvas.getBoundingClientRect();
    const mouseX = event.clientX - bounds.left;
    const mouseY = event.clientY - bounds.top;
    const nextScale = Math.min(3, Math.max(0.35, scale * (event.deltaY < 0 ? 1.1 : 0.9)));
    offsetX = mouseX - (mouseX - offsetX) * (nextScale / scale);
    offsetY = mouseY - (mouseY - offsetY) * (nextScale / scale);
    scale = nextScale;
  }, { passive: false });

  if (window.QWebChannel && window.qt) {
    new QWebChannel(qt.webChannelTransport, (channel) => { bridge = channel.objects.nebula; });
  }
  new ResizeObserver(resize).observe(canvas);
  resize();
  showLoading();
  requestAnimationFrame(draw);
})();
