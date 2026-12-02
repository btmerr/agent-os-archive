"use strict";

window.GraphTimeLapse = (() => {
  function create({ nodes, links, formatTimestamp, applyData, selectedId,
                    windowInfo, refreshLive, isLive, reducedMotion = false }) {
    let progress = 1;
    let timer = null;
    let startedAt = 0;
    let duration = 12000;
    let reduceMotion = reducedMotion;
    let visibleNodeCount = -1;
    let visibleLinkCount = -1;

    function nodeTime(node) {
      const value = Date.parse(node.created_at);
      return Number.isFinite(value) ? value : null;
    }

    function bounds() {
      const values = nodes().map(nodeTime).filter((value) => value != null);
      if (!values.length) return { min: null, max: null };
      return { min: Math.min(...values), max: Math.max(...values) };
    }

    function cutoff() {
      const range = bounds();
      if (range.min == null || range.max == null) return null;
      return range.min + (range.max - range.min) * progress;
    }

    function visibleData() {
      const allNodes = nodes();
      const through = cutoff();
      const visibleNodes = progress >= 1 || through == null
        ? allNodes
        : allNodes.filter((node) => {
          const stamp = nodeTime(node);
          return stamp == null || stamp <= through;
        });
      const ids = new Set(visibleNodes.map((node) => node.id));
      const visibleLinks = links().filter((link) => {
        const source = typeof link.source === "object" ? link.source.id : link.source;
        const target = typeof link.target === "object" ? link.target.id : link.target;
        return ids.has(source) && ids.has(target);
      });
      return { nodes: visibleNodes, links: visibleLinks, ids,
               cutoff: through, total: allNodes.length };
    }

    function sync(data = visibleData()) {
      const range = bounds();
      const canScrub = data.total > 1 && range.min != null && range.max > range.min;
      const play = document.getElementById("graph-play");
      const scrubber = document.getElementById("graph-scrubber");
      const label = document.getElementById("graph-timeline-label");
      play.disabled = !canScrub || reduceMotion;
      play.title = reduceMotion
        ? "Playback is off because reduced motion is enabled. Use the slider to inspect history."
        : "";
      play.textContent = timer ? "pause" : "play";
      play.setAttribute("aria-pressed", String(Boolean(timer)));
      play.setAttribute("aria-label", timer
        ? "Pause graph history" : "Play graph history");
      scrubber.disabled = !canScrub;
      scrubber.value = String(Math.round(progress * 1000));
      const atLatest = progress >= 1;
      const time = data.cutoff == null
        ? "Time not recorded"
        : formatTimestamp(new Date(data.cutoff).toISOString());
      const description = canScrub
        ? `${atLatest ? "Latest loaded" : `Through ${time}`} · ${data.nodes.length.toLocaleString()} of ${data.total.toLocaleString()}`
        : `${data.total.toLocaleString()} artifact${data.total === 1 ? "" : "s"}`;
      label.textContent = description;
      scrubber.setAttribute("aria-valuetext", description);

      const historical = progress < 1 && data.cutoff != null;
      const cutoffText = historical
        ? ` through ${formatTimestamp(new Date(data.cutoff).toISOString())}` : "";
      document.getElementById("graph-canvas").setAttribute("aria-label",
        `Artifact graph canvas showing ${data.nodes.length.toLocaleString()} `
        + `of ${data.total.toLocaleString()} loaded artifacts${cutoffText} and `
        + `${data.links.length.toLocaleString()} links; switch to list view for a `
        + "keyboard-accessible equivalent");
      document.getElementById("graph-list").setAttribute("aria-label",
        `Artifacts in the current graph window${cutoffText}: `
        + `${data.nodes.length.toLocaleString()} of ${data.total.toLocaleString()} shown`);
      document.getElementById("graph-count").textContent = historical
        ? `· ${data.nodes.length.toLocaleString()} of ${data.total.toLocaleString()} artifacts · ${data.links.length.toLocaleString()} links`
        : `· ${data.nodes.length.toLocaleString()} artifacts · ${data.links.length.toLocaleString()} links`;
      const info = windowInfo();
      const status = [];
      if (info.truncated) {
        status.push(`Showing the newest ${data.total.toLocaleString()} of `
          + `${info.totalNodes.toLocaleString()} artifacts in this window — `
          + "narrow the range or filter types to see everything.");
      }
      if (historical) {
        status.push(`History cutoff: ${formatTimestamp(
          new Date(data.cutoff).toISOString())}.`);
      }
      document.getElementById("graph-status").textContent = status.join(" ");
    }

    function discloseSelection(visibleIds = visibleData().ids) {
      const detail = document.getElementById("graph-detail");
      detail.querySelector(".gd-timeline-note")?.remove();
      const selection = selectedId();
      if (!selection || visibleIds.has(selection)) return;
      const note = document.createElement("p");
      note.className = "gd-timeline-note muted";
      note.textContent = "Selected artifact is later than the current history cutoff.";
      detail.appendChild(note);
    }

    function render({ force = false } = {}) {
      const data = visibleData();
      sync(data);
      const changed = data.nodes.length !== visibleNodeCount
        || data.links.length !== visibleLinkCount;
      if (force || changed) {
        visibleNodeCount = data.nodes.length;
        visibleLinkCount = data.links.length;
        applyData(data);
        discloseSelection(data.ids);
      }
    }

    function stop({ update = true } = {}) {
      if (timer) clearInterval(timer);
      timer = null;
      if (update) sync();
    }

    function setProgress(value, { force = false } = {}) {
      progress = Math.max(0, Math.min(1, Number(value) || 0));
      render({ force });
    }

    function start() {
      if (reduceMotion || timer) return;
      if (progress >= 1) setProgress(0, { force: true });
      startedAt = Date.now() - progress * duration;
      timer = setInterval(() => {
        const next = Math.min(1, (Date.now() - startedAt) / duration);
        setProgress(next);
        if (next >= 1) {
          stop();
          if (isLive()) refreshLive();
        }
      }, 100);
      sync();
    }

    function bind() {
      document.getElementById("graph-play").addEventListener("click", () => {
        if (timer) stop();
        else start();
      });
      const scrubber = document.getElementById("graph-scrubber");
      scrubber.addEventListener("input", (event) => {
        const next = Number(event.target.value) / 1000;
        stop();
        setProgress(next);
      });
      scrubber.addEventListener("change", () => {
        if (progress >= 1 && isLive()) refreshLive();
      });
    }

    function since(range) {
      const hours = { "24h": 24, "7d": 168, "30d": 720 }[range];
      return hours
        ? new Date(Date.now() - hours * 3600 * 1000).toISOString() : "";
    }

    function savedMode(key) {
      try { return localStorage.getItem(key) === "list" ? "list" : "canvas"; }
      catch { return "canvas"; }
    }

    function renderSelection() {
      const selection = selectedId();
      for (const row of document.querySelectorAll("#graph-list .graph-list-row")) {
        row.setAttribute("aria-current", String(row.dataset.nodeId === selection));
      }
    }

    function reset() {
      stop({ update: false });
      progress = 1;
      visibleNodeCount = -1;
      visibleLinkCount = -1;
    }

    function setReducedMotion(value) {
      reduceMotion = Boolean(value);
      if (reduceMotion) stop();
      else sync();
    }

    return {
      bind, discloseSelection, render, renderSelection, reset, savedMode,
      setReducedMotion, setDuration: (value) => { duration = value; }, since,
      start, stop, sync, visibleData,
      get inspecting() { return Boolean(timer) || progress < 1; },
      get playing() { return Boolean(timer); },
      get progress() { return progress; },
    };
  }

  return { create };
})();
