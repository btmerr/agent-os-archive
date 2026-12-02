// Agent OS · UI Atlas interaction layer.
(function () {
  "use strict";

  const data = window.AGENT_OS_ATLAS;
  const renderers = window.AtlasRenderers;
  if (!data || !renderers) {
    document.body.innerHTML = "<p style='padding:2rem;font-family:system-ui'>The atlas catalog could not be loaded.</p>";
    return;
  }

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const esc = renderers.escapeHTML;
  const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
  const intersects = (left = [], right) => !right.size || left.some(value => right.has(value));

  const elements = {
    search: $("#atlas-search"),
    viewport: $("#canvas-viewport"),
    world: $("#canvas-world"),
    nodeLayer: $("#node-layer"),
    edgeLayer: $("#edge-layer"),
    bandLayer: $("#band-layer"),
    canvasView: $("#canvas-view"),
    listView: $("#list-view"),
    libraryView: $("#library-view"),
    listContent: $("#list-content"),
    libraryContent: $("#library-content"),
    libraryIndex: $("#library-index"),
    shell: $(".atlas-shell"),
    detailPanel: $("#detail-panel"),
    detailContent: $("#detail-content"),
    detailSheet: $("#detail-sheet"),
    sheetContent: $("#sheet-content"),
    filterDialog: $("#filter-dialog"),
    helpDialog: $("#help-dialog"),
    resultCount: $("#result-count"),
    filterStatus: $("#filter-status"),
    canvasEmpty: $("#canvas-empty"),
    zoomValue: $("#zoom-value"),
    minimap: $("#minimap"),
    toast: $("#toast"),
  };

  const state = {
    mode: "canvas",
    detailMode: "docked",
    query: "",
    filters: { kind: new Set(), surface: new Set(), state: new Set() },
    selected: null,
    relations: true,
    transform: { x: 0, y: 0, zoom: .5 },
    stage: { width: 1800, height: 6000 },
    layout: new Map(),
    visible: new Set(data.items.map(item => item.id)),
    pointers: new Map(),
    pinch: null,
    dragged: false,
    suppressClick: false,
  };

  const filterDefinitions = [
    { key: "kind", title: "Artifact", options: [["foundation", "Foundation"], ["component", "Component"], ["system", "System state"], ["view", "Composed view"], ["flow", "Flow"]] },
    { key: "surface", title: "Surface", options: [["shared", "Shared"], ["web", "Wide web"], ["mobile-web", "Mobile web"], ["ios", "iPhone"], ["ipados", "iPad"], ["macos", "Mac"], ["push", "Push"]] },
    { key: "state", title: "State", options: [["neutral", "Neutral"], ["ready", "Ready"], ["running", "Running"], ["recovery", "Recovery"], ["settled", "Settled"], ["loading", "Loading"], ["empty", "Empty"], ["offline", "Offline"], ["not-found", "Not found"], ["permission", "Permission"]] },
  ];

  function filterMarkup() {
    return filterDefinitions.map(group => `<section class="filter-group" data-filter-group="${group.key}">
      <h2>${esc(group.title)}</h2>
      <div class="filter-options">${group.options.map(([value, label]) => `<button class="filter-chip" type="button" data-filter-key="${group.key}" data-filter-value="${value}" aria-pressed="false">${esc(label)}</button>`).join("")}</div>
    </section>`).join("");
  }

  $("#filter-groups").innerHTML = filterMarkup();
  $("#mobile-filter-groups").innerHTML = filterMarkup();

  function computeLayout() {
    const left = 212;
    const gapX = 26;
    const gapY = 24;
    let y = 86;
    let maxRight = 0;

    data.bands.forEach(band => {
      const bandItems = data.items.filter(item => item.band === band.id);
      const rows = Math.max(1, Math.ceil(bandItems.length / band.columns));
      const bandTop = y;
      bandItems.forEach((item, index) => {
        const column = index % band.columns;
        const row = Math.floor(index / band.columns);
        const x = left + column * (band.width + gapX);
        const itemY = bandTop + row * (band.height + gapY);
        state.layout.set(item.id, { x, y: itemY, width: band.width, height: band.height, band: band.id });
        maxRight = Math.max(maxRight, x + band.width);
      });
      band.layoutY = bandTop;
      band.layoutHeight = rows * band.height + (rows - 1) * gapY;
      y += band.layoutHeight + 126;
    });

    state.stage.width = Math.max(1760, maxRight + 90);
    state.stage.height = y + 30;
    elements.world.style.width = `${state.stage.width}px`;
    elements.world.style.height = `${state.stage.height}px`;
  }

  function cardMarkup(item) {
    const pos = state.layout.get(item.id);
    const variantLabel = item.variants?.length === 1 ? item.variants[0] : `${item.variants?.length || 0} variants`;
    return `<article class="artifact-card" id="artifact-${item.id}" data-artifact-id="${item.id}" data-kind="${item.kind}" tabindex="0" role="button" aria-labelledby="title-${item.id}" style="--card-w:${pos.width}px;--card-h:${pos.height}px;transform:translate(${pos.x}px,${pos.y}px)">
      <header class="card-head"><div class="card-head-copy"><span class="card-kicker"><i></i>${esc(item.kind)} · ${esc(item.surfaces?.[0] || "shared")}</span><h2 class="card-title" id="title-${item.id}">${esc(item.name)}</h2></div><a class="figma-link" href="${esc(item.figmaUrl)}" target="_blank" rel="noreferrer" aria-label="Open ${esc(item.name)} in Figma" title="Open in Figma">↗</a></header>
      <div class="component-preview">${renderers.preview(item)}</div>
      <footer class="card-foot"><span>${esc(variantLabel)}</span><span>${esc(item.figmaNode || "atlas")}</span></footer>
    </article>`;
  }

  function renderBands() {
    elements.bandLayer.innerHTML = data.bands.map(band => `<div class="band-marker" style="transform:translate(34px,${band.layoutY}px)"><strong>${esc(band.name)}</strong><span>${esc(band.description)}</span><small>${data.items.filter(item => item.band === band.id).length} artifacts</small></div>`).join("");
  }

  function renderNodes() {
    elements.nodeLayer.innerHTML = data.items.map(cardMarkup).join("");
  }

  function edgePath(from, to) {
    const fromPos = state.layout.get(from);
    const toPos = state.layout.get(to);
    if (!fromPos || !toPos) return "";
    const fromCenterX = fromPos.x + fromPos.width / 2;
    const toCenterX = toPos.x + toPos.width / 2;
    const deltaY = toPos.y - fromPos.y;
    if (Math.abs(deltaY) > 80) {
      const sy = deltaY > 0 ? fromPos.y + fromPos.height : fromPos.y;
      const ty = deltaY > 0 ? toPos.y : toPos.y + toPos.height;
      const bend = Math.max(55, Math.abs(ty - sy) * .42) * Math.sign(ty - sy);
      return `M ${fromCenterX} ${sy} C ${fromCenterX} ${sy + bend}, ${toCenterX} ${ty - bend}, ${toCenterX} ${ty}`;
    }
    const forward = toPos.x >= fromPos.x;
    const sx = forward ? fromPos.x + fromPos.width : fromPos.x;
    const tx = forward ? toPos.x : toPos.x + toPos.width;
    const sy = fromPos.y + fromPos.height / 2;
    const ty = toPos.y + toPos.height / 2;
    const bend = Math.max(45, Math.abs(tx - sx) * .45) * (forward ? 1 : -1);
    return `M ${sx} ${sy} C ${sx + bend} ${sy}, ${tx - bend} ${ty}, ${tx} ${ty}`;
  }

  function renderEdges() {
    elements.edgeLayer.setAttribute("viewBox", `0 0 ${state.stage.width} ${state.stage.height}`);
    elements.edgeLayer.innerHTML = `<defs><marker id="edge-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0 L8 4 L0 8 z" fill="#b9c0ca"></path></marker></defs>${data.edges.map((edge, index) => `<path class="edge-path" data-edge-index="${index}" data-from="${edge.from}" data-to="${edge.to}" d="${edgePath(edge.from, edge.to)}" marker-end="url(#edge-arrow)"></path>`).join("")}`;
  }

  function renderMinimap() {
    elements.minimap.setAttribute("viewBox", `0 0 ${state.stage.width} ${state.stage.height}`);
    elements.minimap.innerHTML = `${data.bands.map(band => `<rect x="0" y="${band.layoutY - 22}" width="${state.stage.width}" height="${band.layoutHeight + 45}" fill="${data.bands.indexOf(band) % 2 ? "#eef0f3" : "#f8f9fb"}"></rect>`).join("")}${data.items.map(item => {
      const pos = state.layout.get(item.id);
      return `<rect class="mini-node" data-mini-id="${item.id}" data-kind="${item.kind}" x="${pos.x}" y="${pos.y}" width="${pos.width}" height="${pos.height}" rx="18"></rect>`;
    }).join("")}<rect class="mini-window" id="mini-window" x="0" y="0" width="100" height="100" rx="12"></rect>`;
  }

  function itemSearchText(item) {
    return [
      item.name,
      item.description,
      item.kind,
      ...(item.variants || []),
      ...(item.surfaces || []),
      ...(item.states || []),
      item.mission?.id,
      item.mission?.title,
      item.brainBoundary,
      item.implementationPath,
      item.runtimeStatus,
      ...(item.figmaNodes || []).flatMap(node => [node.label, node.node]),
      ...(item.steps || []).flatMap(step => [step.label, step.note]),
    ].filter(Boolean).join(" ").toLowerCase();
  }

  function isVisible(item) {
    if (state.query && !itemSearchText(item).includes(state.query)) return false;
    if (!intersects([item.kind], state.filters.kind)) return false;
    if (!intersects(item.surfaces, state.filters.surface)) return false;
    if (!intersects(item.states, state.filters.state)) return false;
    return true;
  }

  function applyFilters() {
    state.visible.clear();
    data.items.forEach(item => {
      const visible = isVisible(item);
      if (visible) state.visible.add(item.id);
      $(`#artifact-${item.id}`)?.classList.toggle("is-filtered", !visible);
      $(`[data-mini-id="${item.id}"]`)?.classList.toggle("is-hidden", !visible);
    });
    if (state.selected && !state.visible.has(state.selected)) selectArtifact(null, { updateHash: true, openSheet: false });
    updateRelations();
    renderList();
    renderLibrary();
    const count = state.visible.size;
    elements.canvasEmpty.hidden = count > 0;
    elements.resultCount.textContent = `${count} of ${data.items.length} artifacts`;
    elements.filterStatus.textContent = `${count} artifacts match the current filters.`;
  }

  function syncFilterButtons() {
    $$('[data-filter-key]').forEach(button => {
      const active = state.filters[button.dataset.filterKey].has(button.dataset.filterValue);
      button.setAttribute("aria-pressed", String(active));
    });
  }

  function clearFilters() {
    Object.values(state.filters).forEach(set => set.clear());
    state.query = "";
    elements.search.value = "";
    syncFilterButtons();
    applyFilters();
  }

  function renderList() {
    elements.listContent.innerHTML = data.bands.map(band => {
      const bandItems = data.items.filter(item => item.band === band.id && state.visible.has(item.id));
      if (!bandItems.length) return "";
      return `<section class="list-band"><header class="list-band-head"><h3>${esc(band.name)}</h3><p>${bandItems.length} of ${data.items.filter(item => item.band === band.id).length}</p></header><div class="list-grid">${bandItems.map(item => `<article class="list-item" data-list-id="${item.id}" tabindex="0" role="button" aria-label="Inspect ${esc(item.name)}"><div class="list-thumb"><div class="component-preview">${renderers.preview(item)}</div></div><div class="list-copy"><small>${esc(item.kind)} · ${esc(item.surfaces[0])}</small><strong>${esc(item.name)}</strong><span>${esc(item.description)}</span></div><span aria-hidden="true">›</span></article>`).join("")}</div></section>`;
    }).join("") || `<div class="canvas-empty" style="position:static;transform:none;margin:80px auto;width:max-content"><strong>No artifacts match</strong><span>Clear a filter or try a broader search.</span></div>`;
  }

  function renderLibrary() {
    const visibleBands = data.bands.map((band, bandIndex) => ({
      band,
      bandIndex,
      items: data.items.filter(item => item.band === band.id && state.visible.has(item.id)),
    })).filter(entry => entry.items.length);

    elements.libraryIndex.innerHTML = visibleBands.map(({ band }) => `<a href="#library-${esc(band.id)}">${esc(band.name)}</a>`).join("");
    elements.libraryContent.innerHTML = visibleBands.map(({ band, bandIndex, items }) => `<section class="library-band" id="library-${esc(band.id)}">
      <header class="library-band-head">
        <span>${String(bandIndex + 1).padStart(2, "0")}</span>
        <div><h3>${esc(band.name)}</h3><p>${esc(band.description)}</p></div>
        <small>${items.length} specimen${items.length === 1 ? "" : "s"}</small>
      </header>
      <div class="library-specimens">${items.map(item => `<article class="library-specimen" data-library-id="${item.id}" tabindex="0" role="button" aria-label="Inspect ${esc(item.name)}">
        <div class="library-specimen-copy"><small>${esc(item.kind)} · ${esc(item.surfaces?.join(" / ") || "shared")}</small><h4>${esc(item.name)}</h4><p>${esc(item.description)}</p><span>${esc(item.variants?.length === 1 ? item.variants[0] : `${item.variants?.length || 0} variants`)}</span></div>
        <div class="library-specimen-stage"><div class="component-preview">${renderers.preview(item)}</div></div>
        <span class="library-open" aria-hidden="true">Inspect&nbsp; ›</span>
      </article>`).join("")}</div>
    </section>`).join("") || `<div class="library-empty"><strong>No specimens match</strong><span>Clear a filter or try a broader search.</span></div>`;
  }

  function relatedIds(item) {
    const ids = new Set(item.related || []);
    data.edges.forEach(edge => {
      if (edge.from === item.id) ids.add(edge.to);
      if (edge.to === item.id) ids.add(edge.from);
    });
    return [...ids].filter(id => data.items.some(candidate => candidate.id === id));
  }

  function emptyDetailMarkup() {
    const counts = Object.fromEntries(["component", "view", "system", "flow"].map(kind => [kind, data.items.filter(item => item.kind === kind).length]));
    return `<div class="detail-empty"><span class="detail-symbol" aria-hidden="true">↗</span><h2>Explore the whole system</h2><p>Select any artifact to inspect variants, surface coverage, source, relationships, and its direct Figma authority.</p><dl><div><dt>Reusable components</dt><dd>${counts.component}</dd></div><div><dt>Composed views</dt><dd>${counts.view}</dd></div><div><dt>System states</dt><dd>${counts.system}</dd></div><div><dt>Critical flows</dt><dd>${counts.flow}</dd></div></dl></div>`;
  }

  function detailMarkup(item, mobile = false) {
    const related = relatedIds(item).map(id => data.items.find(candidate => candidate.id === id)).filter(Boolean).slice(0, 8);
    const titleId = mobile ? "sheet-title" : `detail-title-${item.id}`;
    const figmaNodes = item.figmaNodes?.length
      ? `<section class="detail-section"><h3>Editable Figma authority</h3><div class="related-list">${item.figmaNodes.map(node => `<a class="related-link" href="${esc(node.url)}" target="_blank" rel="noreferrer">${esc(node.label)}<span>${esc(node.node)} ↗</span></a>`).join("")}</div></section>`
      : "";
    const authorityRows = [
      ["Source", item.source],
      item.dimensions ? ["Frame", item.dimensions] : null,
      item.mission ? ["Mission", `${item.mission.id} · ${item.mission.state}`] : null,
      item.implementationPath ? ["Implementation", item.implementationPath] : null,
      item.brainBoundary ? ["Brain boundary", item.brainBoundary] : null,
      item.runtimeStatus ? ["Runtime", item.runtimeStatus] : null,
      ["Figma node", item.figmaNode || "—"],
    ].filter(Boolean);
    const liveAction = item.liveProofUrl
      ? `<a href="${esc(item.liveProofUrl)}" target="_blank" rel="noreferrer">Open live proof ↗</a>`
      : `<span class="detail-unavailable">Live proof not recorded</span>`;
    return `<article class="detail-view" data-kind="${esc(item.kind)}">
      <div class="detail-overline"><span>${esc(item.kind)} · ${esc(item.band)}</span><span>${esc(item.figmaNode || "Atlas")}</span></div>
      <h2 id="${titleId}">${esc(item.name)}</h2>
      <p>${esc(item.description)}</p>
      <div class="detail-preview"><div class="component-preview">${renderers.preview(item)}</div></div>
      <section class="detail-section"><h3>Variants / states</h3><div class="tag-list">${(item.variants || []).map(variant => `<span class="detail-tag">${esc(variant)}</span>`).join("")}</div></section>
      <section class="detail-section"><h3>Coverage</h3><div class="tag-list">${[...(item.surfaces || []), ...(item.states || [])].map(value => `<span class="detail-tag">${esc(value)}</span>`).join("")}</div></section>
      <section class="detail-section"><h3>Authority</h3><dl class="detail-grid">${authorityRows.map(([label, value]) => `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl></section>
      ${figmaNodes}
      ${related.length ? `<section class="detail-section"><h3>Composes with</h3><div class="related-list">${related.map(other => `<button class="related-link" type="button" data-focus-id="${other.id}">${esc(other.name)}<span>›</span></button>`).join("")}</div></section>` : ""}
      <div class="detail-actions"><a href="${esc(item.figmaUrl)}" target="_blank" rel="noreferrer">Open primary Figma ↗</a>${liveAction}<button type="button" data-copy-link="${item.id}">Copy canvas link</button></div>
    </article>`;
  }

  function updateRelations() {
    const selected = state.selected;
    const neighbors = new Set();
    if (selected) {
      data.edges.forEach(edge => {
        if (edge.from === selected) neighbors.add(edge.to);
        if (edge.to === selected) neighbors.add(edge.from);
      });
    }
    $$(".artifact-card").forEach(card => {
      card.classList.toggle("is-selected", card.dataset.artifactId === selected);
      card.classList.toggle("is-related", neighbors.has(card.dataset.artifactId));
    });
    $$(".edge-path").forEach(path => {
      const endpointsVisible = state.visible.has(path.dataset.from) && state.visible.has(path.dataset.to);
      path.style.display = state.relations && endpointsVisible ? "" : "none";
      const active = selected && (path.dataset.from === selected || path.dataset.to === selected);
      path.classList.toggle("is-active", Boolean(active));
      path.classList.toggle("is-dim", Boolean(selected && !active));
    });
  }

  function selectArtifact(id, options = {}) {
    const item = id ? data.items.find(candidate => candidate.id === id) : null;
    state.selected = item?.id || null;
    elements.detailContent.innerHTML = item ? detailMarkup(item) : emptyDetailMarkup();
    elements.sheetContent.innerHTML = item ? detailMarkup(item, true) : "";
    updateRelations();
    if (item && options.reveal !== false && state.detailMode === "collapsed" && !window.matchMedia("(max-width: 820px)").matches) setDetailMode("docked");

    if (options.updateHash !== false) {
      const url = new URL(window.location.href);
      if (item) url.hash = `item=${encodeURIComponent(item.id)}`;
      else url.hash = "";
      history.replaceState(null, "", url);
    }
    if (item && options.openSheet !== false && window.matchMedia("(max-width: 820px)").matches && !elements.detailSheet.open) {
      elements.detailSheet.showModal();
    }
  }

  function setMode(mode) {
    state.mode = ["canvas", "list", "library"].includes(mode) ? mode : "canvas";
    elements.canvasView.classList.toggle("is-active", state.mode === "canvas");
    elements.listView.hidden = state.mode !== "list";
    elements.libraryView.hidden = state.mode !== "library";
    $$('[data-view]').forEach(button => {
      const active = button.dataset.view === state.mode;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    const mobileToggle = $("#mobile-view-button");
    if (mobileToggle) {
      const nextMode = { canvas: "List", list: "Library", library: "Canvas" }[state.mode];
      mobileToggle.textContent = nextMode;
      mobileToggle.setAttribute("aria-label", `Switch to ${nextMode.toLowerCase()} view`);
    }
    if (state.mode === "library" && !state.selected && state.detailMode === "docked") setDetailMode("collapsed");
  }

  function setDetailMode(mode, options = {}) {
    state.detailMode = ["collapsed", "docked", "expanded"].includes(mode) ? mode : "docked";
    elements.shell.dataset.detailMode = state.detailMode;
    elements.shell.classList.toggle("detail-collapsed", state.detailMode === "collapsed");
    elements.shell.classList.toggle("detail-expanded", state.detailMode === "expanded");

    const collapse = $("#detail-collapse");
    const expand = $("#detail-expand");
    const collapsed = state.detailMode === "collapsed";
    const expanded = state.detailMode === "expanded";
    collapse.setAttribute("aria-expanded", String(!collapsed));
    collapse.title = collapsed ? "Show inspector" : "Hide inspector";
    $(".detail-control-icon", collapse).textContent = collapsed ? "‹" : "›";
    $(".detail-control-label", collapse).textContent = collapsed ? "Show" : "Hide";
    expand.setAttribute("aria-pressed", String(expanded));
    expand.title = expanded ? "Dock inspector on the right" : "Expand inspector across the workspace";
    $(".detail-control-icon", expand).textContent = expanded ? "⇥" : "⤢";
    $(".detail-control-label", expand).textContent = expanded ? "Dock" : "Expand";
    elements.detailPanel.setAttribute("aria-label", expanded ? "Expanded artifact details" : "Artifact details");
    if (options.focus) (expanded ? expand : collapse).focus();
    requestAnimationFrame(updateMiniWindow);
  }

  function updateTransform() {
    const { x, y, zoom } = state.transform;
    elements.world.style.transform = `translate(${x}px, ${y}px) scale(${zoom})`;
    elements.zoomValue.value = `${Math.round(zoom * 100)}%`;
    elements.zoomValue.textContent = `${Math.round(zoom * 100)}%`;
    updateMiniWindow();
  }

  function zoomAt(nextZoom, clientX, clientY) {
    const rect = elements.viewport.getBoundingClientRect();
    const pointX = clientX ?? rect.left + rect.width / 2;
    const pointY = clientY ?? rect.top + rect.height / 2;
    const worldX = (pointX - rect.left - state.transform.x) / state.transform.zoom;
    const worldY = (pointY - rect.top - state.transform.y) / state.transform.zoom;
    const zoom = clamp(nextZoom, .12, 1.8);
    state.transform.x = pointX - rect.left - worldX * zoom;
    state.transform.y = pointY - rect.top - worldY * zoom;
    state.transform.zoom = zoom;
    updateTransform();
  }

  function visibleBounds() {
    const positions = data.items.filter(item => state.visible.has(item.id)).map(item => state.layout.get(item.id));
    if (!positions.length) return null;
    const minX = Math.min(...positions.map(pos => pos.x));
    const minY = Math.min(...positions.map(pos => pos.y));
    const maxX = Math.max(...positions.map(pos => pos.x + pos.width));
    const maxY = Math.max(...positions.map(pos => pos.y + pos.height));
    return { x: minX, y: minY, width: maxX - minX, height: maxY - minY };
  }

  function fitVisible() {
    const bounds = visibleBounds();
    if (!bounds) return;
    const rect = elements.viewport.getBoundingClientRect();
    const padding = window.matchMedia("(max-width: 820px)").matches ? 32 : 70;
    const zoom = clamp(Math.min((rect.width - padding * 2) / bounds.width, (rect.height - padding * 2) / bounds.height), .12, 1.05);
    state.transform.zoom = zoom;
    state.transform.x = (rect.width - bounds.width * zoom) / 2 - bounds.x * zoom;
    state.transform.y = (rect.height - bounds.height * zoom) / 2 - bounds.y * zoom;
    updateTransform();
  }

  function resetCanvas() {
    state.transform.zoom = 1;
    state.transform.x = 28;
    state.transform.y = 28;
    updateTransform();
  }

  function centerArtifact(id) {
    const pos = state.layout.get(id);
    if (!pos) return;
    setMode("canvas");
    const rect = elements.viewport.getBoundingClientRect();
    const zoom = clamp(Math.max(state.transform.zoom, .72), .12, 1.15);
    state.transform.zoom = zoom;
    state.transform.x = rect.width / 2 - (pos.x + pos.width / 2) * zoom;
    state.transform.y = rect.height / 2 - (pos.y + pos.height / 2) * zoom;
    updateTransform();
    selectArtifact(id, { updateHash: true });
    requestAnimationFrame(() => $(`#artifact-${id}`)?.focus({ preventScroll: true }));
  }

  function updateMiniWindow() {
    const miniWindow = $("#mini-window");
    if (!miniWindow) return;
    const rect = elements.viewport.getBoundingClientRect();
    const x = -state.transform.x / state.transform.zoom;
    const y = -state.transform.y / state.transform.zoom;
    miniWindow.setAttribute("x", String(x));
    miniWindow.setAttribute("y", String(y));
    miniWindow.setAttribute("width", String(rect.width / state.transform.zoom));
    miniWindow.setAttribute("height", String(rect.height / state.transform.zoom));
  }

  function showToast(message) {
    elements.toast.textContent = message;
    elements.toast.classList.add("is-visible");
    clearTimeout(showToast.timer);
    showToast.timer = setTimeout(() => elements.toast.classList.remove("is-visible"), 1900);
  }

  function downloadJSON(filename, payload) {
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`${filename} exported`);
  }

  async function copyCanvasLink(id) {
    const url = new URL(window.location.href);
    url.hash = `item=${encodeURIComponent(id)}`;
    try {
      await navigator.clipboard.writeText(url.href);
    } catch (_) {
      const input = document.createElement("textarea");
      input.value = url.href;
      input.style.position = "fixed";
      input.style.opacity = "0";
      document.body.append(input);
      input.select();
      document.execCommand("copy");
      input.remove();
    }
    showToast("Canvas link copied");
  }

  function handleFilterClick(event) {
    const button = event.target.closest("[data-filter-key]");
    if (!button) return;
    const set = state.filters[button.dataset.filterKey];
    const value = button.dataset.filterValue;
    if (set.has(value)) set.delete(value); else set.add(value);
    syncFilterButtons();
    applyFilters();
  }

  document.addEventListener("click", event => {
    const card = event.target.closest(".artifact-card");
    if (card && !event.target.closest("a") && !state.suppressClick) selectArtifact(card.dataset.artifactId);

    const listItem = event.target.closest("[data-list-id]");
    if (listItem) selectArtifact(listItem.dataset.listId);

    const libraryItem = event.target.closest("[data-library-id]");
    if (libraryItem) selectArtifact(libraryItem.dataset.libraryId);

    const focusButton = event.target.closest("[data-focus-id]");
    if (focusButton) {
      if (elements.detailSheet.open) elements.detailSheet.close();
      centerArtifact(focusButton.dataset.focusId);
    }

    const copyButton = event.target.closest("[data-copy-link]");
    if (copyButton) copyCanvasLink(copyButton.dataset.copyLink);

    const mobileAction = event.target.closest("[data-mobile-action]");
    if (mobileAction) {
      const action = mobileAction.dataset.mobileAction;
      if (action === "export-json") downloadJSON("agent-os-mission-atelier-catalog.json", data);
      if (action === "export-figma") downloadJSON("agent-os-figma-port-manifest.json", data.figmaPort);
      if (action === "help") {
        elements.filterDialog.close();
        elements.helpDialog.showModal();
      }
    }

    if (event.target.closest("[data-close-dialog]")) event.target.closest("dialog")?.close();
  });

  document.addEventListener("keydown", event => {
    const card = event.target.closest?.(".artifact-card");
    const listItem = event.target.closest?.("[data-list-id]");
    const libraryItem = event.target.closest?.("[data-library-id]");
    if ((card || listItem || libraryItem) && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      const target = card || listItem || libraryItem;
      selectArtifact(target.dataset.artifactId || target.dataset.listId || target.dataset.libraryId);
      return;
    }
    if (["INPUT", "TEXTAREA", "SELECT"].includes(event.target.tagName) || event.target.isContentEditable) return;
    if (event.key === "Escape") {
      const openDialog = $("dialog[open]");
      if (openDialog) openDialog.close();
      else if (state.detailMode === "expanded") setDetailMode("docked", { focus: true });
      else selectArtifact(null);
      return;
    }
    if (event.key === "/") { event.preventDefault(); elements.search.focus(); return; }
    if (event.key === "?" ) { event.preventDefault(); elements.helpDialog.showModal(); return; }
    if (event.key.toLowerCase() === "f") { event.preventDefault(); fitVisible(); return; }
    if (event.key === "0") { event.preventDefault(); resetCanvas(); return; }
    if (event.key === "+" || event.key === "=") { event.preventDefault(); zoomAt(state.transform.zoom * 1.18); return; }
    if (event.key === "-" || event.key === "_") { event.preventDefault(); zoomAt(state.transform.zoom / 1.18); return; }
    if (event.key.toLowerCase() === "c") { setMode("canvas"); return; }
    if (event.key.toLowerCase() === "l") { setMode("list"); return; }
    if (event.key.toLowerCase() === "g") { setMode("library"); return; }
    if (event.key.toLowerCase() === "r") { $("#relations-toggle").click(); return; }
    if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(event.key) && state.mode === "canvas") {
      event.preventDefault();
      const amount = event.shiftKey ? 180 : 72;
      if (event.key === "ArrowUp") state.transform.y += amount;
      if (event.key === "ArrowDown") state.transform.y -= amount;
      if (event.key === "ArrowLeft") state.transform.x += amount;
      if (event.key === "ArrowRight") state.transform.x -= amount;
      updateTransform();
    }
  });

  $("#filter-groups").addEventListener("click", handleFilterClick);
  $("#mobile-filter-groups").addEventListener("click", handleFilterClick);
  $("#clear-filters").addEventListener("click", clearFilters);
  $("#mobile-clear-filters").addEventListener("click", clearFilters);
  $("#mobile-apply-filters").addEventListener("click", () => elements.filterDialog.close());
  elements.search.addEventListener("input", event => { state.query = event.target.value.trim().toLowerCase(); applyFilters(); });
  $$('[data-view]').forEach(button => button.addEventListener("click", () => setMode(button.dataset.view)));
  $("#mobile-filter-button").addEventListener("click", () => elements.filterDialog.showModal());
  $("#mobile-view-button")?.addEventListener("click", () => setMode({ canvas: "list", list: "library", library: "canvas" }[state.mode]));
  $("#detail-collapse").addEventListener("click", () => setDetailMode(state.detailMode === "collapsed" ? "docked" : "collapsed", { focus: true }));
  $("#detail-expand").addEventListener("click", () => setDetailMode(state.detailMode === "expanded" ? "docked" : "expanded", { focus: true }));
  $("#help-button").addEventListener("click", () => elements.helpDialog.showModal());
  $("#zoom-in").addEventListener("click", () => zoomAt(state.transform.zoom * 1.18));
  $("#zoom-out").addEventListener("click", () => zoomAt(state.transform.zoom / 1.18));
  $("#fit-canvas").addEventListener("click", fitVisible);
  $("#reset-canvas").addEventListener("click", resetCanvas);
  $("#relations-toggle").addEventListener("click", event => {
    state.relations = !state.relations;
    event.currentTarget.setAttribute("aria-pressed", String(state.relations));
    updateRelations();
  });
  $("#export-json").addEventListener("click", () => downloadJSON("agent-os-mission-atelier-catalog.json", data));
  $("#export-figma").addEventListener("click", () => downloadJSON("agent-os-figma-port-manifest.json", data.figmaPort));
  $("#print-atlas").addEventListener("click", () => window.print());

  elements.viewport.addEventListener("wheel", event => {
    event.preventDefault();
    if (event.ctrlKey || event.metaKey || event.altKey) {
      zoomAt(state.transform.zoom * Math.exp(-event.deltaY * .004), event.clientX, event.clientY);
    } else {
      state.transform.x -= event.shiftKey ? event.deltaY : event.deltaX;
      state.transform.y -= event.shiftKey ? 0 : event.deltaY;
      updateTransform();
    }
  }, { passive: false });

  elements.viewport.addEventListener("pointerdown", event => {
    if (event.button !== 0 || event.target.closest("a,button,input,summary")) return;
    elements.viewport.setPointerCapture(event.pointerId);
    state.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    state.dragged = false;
    elements.viewport.classList.add("is-dragging");
    if (state.pointers.size === 2) {
      const [a, b] = [...state.pointers.values()];
      const midpoint = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      const rect = elements.viewport.getBoundingClientRect();
      state.pinch = {
        distance: Math.hypot(a.x - b.x, a.y - b.y), zoom: state.transform.zoom,
        worldX: (midpoint.x - rect.left - state.transform.x) / state.transform.zoom,
        worldY: (midpoint.y - rect.top - state.transform.y) / state.transform.zoom,
      };
    }
  });

  elements.viewport.addEventListener("pointermove", event => {
    const previous = state.pointers.get(event.pointerId);
    if (!previous) return;
    state.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (state.pointers.size >= 2 && state.pinch) {
      const [a, b] = [...state.pointers.values()];
      const distance = Math.hypot(a.x - b.x, a.y - b.y);
      const midpoint = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      const rect = elements.viewport.getBoundingClientRect();
      const zoom = clamp(state.pinch.zoom * (distance / state.pinch.distance), .12, 1.8);
      state.transform.zoom = zoom;
      state.transform.x = midpoint.x - rect.left - state.pinch.worldX * zoom;
      state.transform.y = midpoint.y - rect.top - state.pinch.worldY * zoom;
      state.dragged = true;
    } else {
      const dx = event.clientX - previous.x;
      const dy = event.clientY - previous.y;
      if (Math.abs(dx) + Math.abs(dy) > 1) state.dragged = true;
      state.transform.x += dx;
      state.transform.y += dy;
    }
    updateTransform();
  });

  function endPointer(event) {
    if (!state.pointers.has(event.pointerId)) return;
    state.pointers.delete(event.pointerId);
    state.pinch = null;
    if (state.pointers.size === 1) {
      const [remainingId] = state.pointers.keys();
      const point = state.pointers.get(remainingId);
      state.pointers.set(remainingId, { x: point.x, y: point.y });
    }
    if (!state.pointers.size) elements.viewport.classList.remove("is-dragging");
    if (state.dragged) {
      state.suppressClick = true;
      setTimeout(() => { state.suppressClick = false; }, 80);
    }
  }
  elements.viewport.addEventListener("pointerup", endPointer);
  elements.viewport.addEventListener("pointercancel", endPointer);

  elements.minimap.addEventListener("click", event => {
    const rect = elements.minimap.getBoundingClientRect();
    const worldX = (event.clientX - rect.left) / rect.width * state.stage.width;
    const worldY = (event.clientY - rect.top) / rect.height * state.stage.height;
    const viewportRect = elements.viewport.getBoundingClientRect();
    state.transform.x = viewportRect.width / 2 - worldX * state.transform.zoom;
    state.transform.y = viewportRect.height / 2 - worldY * state.transform.zoom;
    updateTransform();
  });

  window.addEventListener("resize", updateMiniWindow);
  function artifactFromHash() {
    if (!window.location.hash.startsWith("#item=")) return null;
    const id = decodeURIComponent(window.location.hash.replace(/^#item=/, ""));
    return data.items.find(item => item.id === id) || null;
  }
  window.addEventListener("hashchange", () => {
    const item = artifactFromHash();
    if (item && state.selected !== item.id) centerArtifact(item.id);
  });

  computeLayout();
  renderBands();
  renderNodes();
  renderEdges();
  renderMinimap();
  renderList();
  renderLibrary();
  applyFilters();
  selectArtifact(null, { updateHash: false, openSheet: false });
  setDetailMode("docked");

  const hashItem = artifactFromHash();
  requestAnimationFrame(() => {
    if (window.matchMedia("(max-width: 820px)").matches) {
      fitVisible();
    } else {
      state.transform.zoom = .55;
      state.transform.x = 18;
      state.transform.y = 18;
      updateTransform();
    }
    if (hashItem) setTimeout(() => centerArtifact(hashItem.id), 60);
  });
})();
