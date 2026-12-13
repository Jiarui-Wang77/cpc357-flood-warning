/* FloodWatch dashboard - polls the REST API and renders cards, charts and tables. */
(() => {
  "use strict";

  const RISK_LABEL = { normal: "NORMAL", watch: "WATCH", warning: "WARNING", danger: "DANGER", unknown: "NO DATA" };
  const BANNER = {
    normal:  ["All clear", "Water levels are normal at every monitoring point."],
    watch:   ["Watch", "Rain or rising water detected. Conditions are developing, stay alert."],
    warning: ["Flood warning", "Water is approaching the danger level. Move vehicles and valuables to higher ground."],
    danger:  ["DANGER: flooding", "Water has reached the danger level. Avoid the area and follow official instructions."],
    unknown: ["No live data", "No monitoring point is online right now."],
  };
  const COLORS = { upstream: "#2563eb", downstream: "#0d9488" };
  const PALETTE = ["#2563eb", "#0d9488", "#7c3aed", "#db2777", "#ea580c"];

  let rangeMinutes = 15;
  let lastNodes = [];
  let levelChart = null;
  let rainChart = null;

  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const num = (v, d = 1) => (v === null || v === undefined || Number.isNaN(v) ? "–" : Number(v).toFixed(d));
  const colorFor = (node, i) => COLORS[node] || PALETTE[i % PALETTE.length];
  const pad = (n) => String(n).padStart(2, "0");
  const hhmm = (ms) => { const d = new Date(ms); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const hhmmss = (ms) => { const d = new Date(ms); return `${hhmm(ms)}:${pad(d.getSeconds())}`; };

  async function getJSON(url) {
    const res = await fetch(url, { cache: "no-store" });
    if (!res.ok) throw new Error(`${url} -> HTTP ${res.status}`);
    return res.json();
  }

  function ago(seconds) {
    if (seconds === null || seconds === undefined) return "never";
    if (seconds < 60) return `${seconds}s ago`;
    if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
    return `${Math.round(seconds / 3600)} h ago`;
  }

  function toast(text, isError = false) {
    const el = $("#toast");
    el.textContent = text;
    el.className = `toast show${isError ? " error" : ""}`;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { el.className = "toast"; }, 2600);
  }

  // ------------------------------------------------------------------ banner
  function renderBanner(data) {
    const online = data.nodes.filter((n) => n.online);
    const risk = online.length ? data.overall_risk : "unknown";
    const [title, text] = BANNER[risk] || BANNER.unknown;
    $("#banner").className = `banner risk-${risk}`;
    $("#banner-title").textContent = title;
    $("#banner-text").textContent = text;
    $("#banner-meta").textContent = `${online.length} of ${data.nodes.length} monitoring points online`;
  }

  // ------------------------------------------------------------- node cards
  function gaugeHtml(n) {
    const cfg = n.cfg || { height_cm: 30, warn_cm: 10, danger_cm: 18 };
    const h = cfg.height_cm || 30;
    const pct = (v) => Math.max(0, Math.min(100, (v / h) * 100));
    const fill = n.level_cm === null || n.level_cm === undefined ? 0 : pct(n.level_cm);
    return `<div class="gauge" title="Channel depth ${num(h, 0)} cm">
      <div class="fill" style="height:${fill}%"></div>
      <div class="mark warn" style="bottom:${pct(cfg.warn_cm)}%"><span>warn</span></div>
      <div class="mark danger" style="bottom:${pct(cfg.danger_cm)}%"><span>danger</span></div>
    </div>`;
  }

  function trendHtml(rate) {
    if (rate === null || rate === undefined) return '<span class="muted">collecting…</span>';
    if (Math.abs(rate) < 0.05) return "→ steady";
    return rate > 0 ? `<span class="up">↑ ${num(rate, 2)} cm/min</span>` : `<span class="down">↓ ${num(-rate, 2)} cm/min</span>`;
  }

  function etaHtml(n) {
    if (n.level_cm !== null && n.cfg && n.level_cm >= n.cfg.danger_cm) return '<span class="up">reached</span>';
    if (n.eta_danger_min === null || n.eta_danger_min === undefined) return '<span class="muted">not rising</span>';
    if (n.eta_danger_min < 1) return '<span class="up">&lt; 1 min</span>';
    return `<span class="up">≈ ${num(n.eta_danger_min, 0)} min</span>`;
  }

  function nodeCard(n) {
    const risk = n.online ? (n.risk || "unknown") : "unknown";
    const gateMode = n.gate_mode || "auto";
    const segBtn = (value, label) =>
      `<button data-cmd="gate" data-value="${value}" data-node="${esc(n.node)}" class="${(gateMode === value || (value === "close" && gateMode === "closed")) ? "active" : ""}">${label}</button>`;
    const reasons = (n.reasons && n.reasons.length && n.online)
      ? `<ul class="reasons">${n.reasons.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>` : "";
    const rain = n.raining ? `Raining · ${num(n.rain_pct, 0)}%` : `Dry · ${num(n.rain_pct, 0)}%`;
    const gate = n.gate ? `${n.gate === "closed" ? "Closed" : "Open"} (${esc(gateMode)})` : "–";
    return `<article class="node risk-${risk}${n.online ? "" : " offline"}">
      <div class="node-head">
        <div><h3>${esc(n.name)}${String(n.fw || "").startsWith("twin") ? ' <span class="tag-virtual" title="Simulated in the cloud from the upstream readings">Virtual</span>' : ""}</h3><div class="node-id">${esc(n.node)}${n.ip ? " · " + esc(n.ip) : ""}${n.upstream ? " · fed by " + esc(n.upstream) : ""}</div></div>
        <span class="badge risk-${risk}">${n.online ? RISK_LABEL[risk] || risk.toUpperCase() : "OFFLINE"}</span>
      </div>
      <div class="node-body">
        ${gaugeHtml(n)}
        <div>
          <div class="level"><span class="big">${num(n.level_cm)}</span><span class="unit">cm</span></div>
          <div class="level-sub">${num(n.level_pct, 0)}% of channel depth · node state ${esc(n.state || "–")}</div>
          <dl class="metrics">
            <div><dt>Trend</dt><dd>${trendHtml(n.rise_rate_cm_min)}</dd></div>
            <div><dt>Danger in</dt><dd>${etaHtml(n)}</dd></div>
            <div><dt>Rain</dt><dd>${rain}</dd></div>
            <div><dt>Air</dt><dd>${num(n.temp_c)} °C · ${num(n.hum_pct, 0)}%</dd></div>
            <div><dt>Gate</dt><dd>${gate}</dd></div>
            <div><dt>Buzzer</dt><dd>${n.muted ? "Muted" : "Armed"}</dd></div>
          </dl>
        </div>
      </div>
      ${reasons}
      <div class="node-foot">
        <div class="controls">
          <span class="ctl-label">Gate</span>
          <div class="seg">${segBtn("auto", "Auto")}${segBtn("open", "Open")}${segBtn("close", "Close")}</div>
          ${n.muted
            ? `<button class="btn" data-cmd="unmute" data-node="${esc(n.node)}">Unmute</button>`
            : `<button class="btn" data-cmd="mute" data-node="${esc(n.node)}">Mute 10 min</button>`}
          <button class="btn" data-cmd="test" data-node="${esc(n.node)}">Test buzzer</button>
        </div>
        <div class="status-line"><span class="dot${n.online ? " on" : ""}"></span>${n.online ? "Online" : "Offline"} · last reading ${ago(n.age_s)}</div>
      </div>
    </article>`;
  }

  async function refreshNodes() {
    try {
      const data = await getJSON("/api/nodes");
      lastNodes = data.nodes;
      renderBanner(data);
      $("#nodes").innerHTML = data.nodes.length
        ? data.nodes.map(nodeCard).join("")
        : '<div class="empty">Waiting for the first reading from a node…</div>';
    } catch (err) {
      $("#banner").className = "banner risk-unknown";
      $("#banner-title").textContent = "Cloud not reachable";
      $("#banner-text").textContent = "Retrying…";
      console.error(err);
    }
  }

  // ------------------------------------------------------------------ charts
  function baseOptions(yTitle, yMax) {
    return {
      animation: false,
      maintainAspectRatio: false,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      scales: {
        x: { type: "linear", ticks: { callback: (v) => hhmm(v), maxTicksLimit: 8 }, grid: { color: "#eef1f5" } },
        y: { beginAtZero: true, suggestedMax: yMax, title: { display: true, text: yTitle }, grid: { color: "#eef1f5" } },
      },
      plugins: {
        legend: { labels: { usePointStyle: true, boxWidth: 8 } },
        tooltip: { callbacks: { title: (items) => (items.length ? hhmmss(items[0].parsed.x) : "") } },
      },
    };
  }

  function ensureCharts() {
    if (levelChart || typeof Chart === "undefined") return;
    levelChart = new Chart($("#levelChart"), { type: "line", data: { datasets: [] }, options: baseOptions("Water level (cm)", 20) });
    rainChart = new Chart($("#rainChart"), { type: "line", data: { datasets: [] }, options: baseOptions("Rain intensity (%)", 100) });
  }

  function lineDataset(label, color, points, extra = {}) {
    return { label, data: points, borderColor: color, backgroundColor: color + "22", borderWidth: 2,
             pointRadius: 0, tension: 0.25, spanGaps: true, ...extra };
  }

  async function refreshCharts() {
    ensureCharts();
    if (!levelChart) return;
    try {
      const data = await getJSON(`/api/readings?minutes=${rangeMinutes}&max_points=500`);
      const now = Date.now();
      const xMin = now - rangeMinutes * 60000;
      const names = Object.keys(data.series).sort((a, b) => (a === "upstream" ? -1 : b === "upstream" ? 1 : a.localeCompare(b)));
      const label = (node) => (lastNodes.find((n) => n.node === node) || {}).name || node;

      const levelSets = names.map((node, i) => lineDataset(label(node), colorFor(node, i),
        data.series[node].map((p) => ({ x: p.t, y: p.level_cm }))));
      const cfg = (lastNodes.find((n) => n.cfg) || {}).cfg;
      if (cfg) {
        levelSets.push(lineDataset(`Warning (${cfg.warn_cm} cm)`, "#c98200", [{ x: xMin, y: cfg.warn_cm }, { x: now, y: cfg.warn_cm }], { borderDash: [6, 5], borderWidth: 1.5, tension: 0 }));
        levelSets.push(lineDataset(`Danger (${cfg.danger_cm} cm)`, "#cf3434", [{ x: xMin, y: cfg.danger_cm }, { x: now, y: cfg.danger_cm }], { borderDash: [6, 5], borderWidth: 1.5, tension: 0 }));
      }
      levelChart.data.datasets = levelSets;
      levelChart.options.scales.x.min = xMin;
      levelChart.options.scales.x.max = now;
      levelChart.options.scales.y.suggestedMax = cfg ? Math.max(cfg.danger_cm + 4, 10) : 20;
      levelChart.update("none");

      rainChart.data.datasets = names.map((node, i) => lineDataset(label(node), colorFor(node, i),
        data.series[node].map((p) => ({ x: p.t, y: p.rain_pct })), { fill: true }));
      rainChart.options.scales.x.min = xMin;
      rainChart.options.scales.x.max = now;
      rainChart.update("none");
    } catch (err) {
      console.error(err);
    }
  }

  // ------------------------------------------------------------------ tables
  function chip(value) {
    const v = value || "unknown";
    return `<span class="chip risk-${esc(v)}">${esc(String(v).toUpperCase())}</span>`;
  }

  async function refreshTables() {
    try {
      const [alerts, stats] = await Promise.all([getJSON("/api/alerts?limit=30"), getJSON("/api/stats?hours=24")]);
      $("#alerts").innerHTML = alerts.alerts.length
        ? `<thead><tr><th>Time</th><th>Node</th><th>Change</th><th>Why</th></tr></thead><tbody>${alerts.alerts.map((a) => `
            <tr><td>${hhmmss(Date.parse(a.ts))}</td><td>${esc(a.name || a.node)}</td>
            <td>${chip(a.from)} → ${chip(a.to)}</td><td>${esc((a.reasons || []).join("; ") || "–")}</td></tr>`).join("")}</tbody>`
        : '<tbody><tr><td class="muted">No alerts yet</td></tr></tbody>';

      $("#stats").innerHTML = stats.nodes.length
        ? `<thead><tr><th>Node</th><th>Readings</th><th>Max level</th><th>Avg level</th><th>Rain</th><th>Time at warning+</th><th>Warnings issued</th></tr></thead><tbody>${stats.nodes.map((s) => `
            <tr><td>${esc(s.name)}</td><td>${s.readings}</td><td>${num(s.max_level_cm)} cm</td><td>${num(s.avg_level_cm)} cm</td>
            <td>${num(s.rain_minutes)} min</td><td>${num((s.minutes_by_risk.warning || 0) + (s.minutes_by_risk.danger || 0))} min</td>
            <td>${s.warning_alerts}</td></tr>`).join("")}</tbody>`
        : '<tbody><tr><td class="muted">No data yet</td></tr></tbody>';
    } catch (err) {
      console.error(err);
    }
  }

  // --------------------------------------------------------------- commands
  async function sendCommand(node, body) {
    try {
      const res = await fetch(`/api/nodes/${encodeURIComponent(node)}/command`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      toast(`Sent to ${node}: ${body.cmd}${body.value ? " " + body.value : ""}`);
      setTimeout(refreshNodes, 900);
    } catch (err) {
      toast(`Command failed: ${err.message}`, true);
    }
  }

  document.addEventListener("click", (e) => {
    const cmdBtn = e.target.closest("button[data-cmd]");
    if (cmdBtn) {
      const body = { cmd: cmdBtn.dataset.cmd };
      if (body.cmd === "gate") body.value = cmdBtn.dataset.value;
      if (body.cmd === "mute") body.minutes = 10;
      sendCommand(cmdBtn.dataset.node, body);
      return;
    }
    const rangeBtn = e.target.closest("#range button");
    if (rangeBtn) {
      rangeMinutes = Number(rangeBtn.dataset.min);
      document.querySelectorAll("#range button").forEach((b) => b.classList.toggle("active", b === rangeBtn));
      refreshCharts();
    }
  });

  function tickClock() { $("#clock").textContent = hhmmss(Date.now()); }

  tickClock();
  refreshNodes().then(refreshCharts);
  refreshTables();
  setInterval(tickClock, 1000);
  setInterval(refreshNodes, 2000);
  setInterval(refreshCharts, 5000);
  setInterval(refreshTables, 10000);
})();
