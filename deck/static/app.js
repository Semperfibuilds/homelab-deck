(() => {
  "use strict";

  const POLL_MS = 10000;
  const THEME_STORAGE_KEY = "homelab-deck-theme";
  const THEMES = {
    sunset: { label: "Sunset", color: "#3b255e" },
    frost: { label: "Frost (Light)", color: "#e8eef7" },
    synthwave: { label: "Synthwave", color: "#140928" },
    terminal: { label: "Terminal", color: "#06110a" },
    ocean: { label: "Ocean", color: "#071829" },
    forest: { label: "Forest", color: "#0c1d16" },
    "high-contrast": { label: "High Contrast", color: "#000000" }
  };

  function getSavedTheme() {
    try {
      const t = localStorage.getItem(THEME_STORAGE_KEY);
      if (t && THEMES[t]) return t;
    } catch {}
    return "sunset";
  }

  function applyTheme(themeId, persist = true) {
    const id = THEMES[themeId] ? themeId : "sunset";
    state.theme = id;
    if (id === "sunset") document.documentElement.removeAttribute("data-theme");
    else document.documentElement.setAttribute("data-theme", id);
    const meta = $("#meta-theme-color");
    if (meta) meta.setAttribute("content", THEMES[id].color);
    const sel = $("#theme-select");
    if (sel && sel.value !== id) sel.value = id;
    if (persist) {
      try { localStorage.setItem(THEME_STORAGE_KEY, id); } catch {}
    }
    if (state.mapLoaded) {
      const frame = $("#network-map-frame");
      if (frame) frame.src = "/network-map?theme=" + encodeURIComponent(id);
    }
  }

  const BOTMAP_POLL_MS = 60000;

  const state = {
    auth: { is_owner: false, user_login: "", owner_login: "", via_tailscale: false, dry_run: false },
    deck: null,
    history: { devices: {}, peers: {} },
    activity: [],
    botmap: null,
    activeTab: "devices",
    theme: "sunset",
    deviceFilter: "",
    groupFilter: "all",
    showHidden: false,
    expandedIds: new Set(),
    controlsId: null,
    botmapSearch: "",
    botmapDiv: "all",
    botmapView: "roster",
    botmapStatus: "all",
    botmapSort: "default",
    botmapHandoffFilter: "all",
    selectedBotSlug: null,
    botmapOpenEditors: new Set(),
    botmapDrafts: {},
    botmapPromptExpanded: new Set(),
    mapLoaded: false,
    selectedOllamaModel: "",
    lastBotmapFetch: 0,
    pollTimer: null,
    botmapTimer: null,
    modalResolve: null,
    inlineLatency: {}
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function esc(val) {
    if (val === null || val === undefined) return "";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtBytes(bytes) {
    if (bytes === null || bytes === undefined || Number.isNaN(Number(bytes))) return "";
    let n = Number(bytes);
    if (n === 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB", "PB"];
    let i = 0;
    while (Math.abs(n) >= 1024 && i < units.length - 1) {
      n /= 1024;
      i++;
    }
    return `${n >= 100 ? n.toFixed(0) : n >= 10 ? n.toFixed(1) : n.toFixed(2)} ${units[i]}`;
  }

  function fmtRate(bps) {
    if (bps === null || bps === undefined || Number.isNaN(Number(bps))) return "";
    const n = Number(bps);
    if (n <= 0) return "0 B/s";
    return `${fmtBytes(n)}/s`;
  }

  function fmtUptime(sec) {
    if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "";
    const s = Math.max(0, Math.floor(Number(sec)));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m`;
  }

  function fmtTime(ts) {
    if (!ts) return "";
    try {
      const d = typeof ts === "number" ? new Date(ts > 1e12 ? ts : ts * 1000) : new Date(ts);
      if (Number.isNaN(d.getTime())) return String(ts);
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    } catch {
      return String(ts);
    }
  }

  function fmtDateTime(ts) {
    if (!ts) return "";
    try {
      const d = typeof ts === "number" ? new Date(ts > 1e12 ? ts : ts * 1000) : new Date(ts);
      if (Number.isNaN(d.getTime())) return String(ts);
      return d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
    } catch {
      return String(ts);
    }
  }

  function fmtLatency(ms) {
    if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return "";
    const n = Number(ms);
    return `${n < 10 ? n.toFixed(1) : Math.round(n)} ms`;
  }

  function toast(msg, kind = "info", duration = 3200) {
    const container = $("#toast-container");
    if (!container) return;
    const el = document.createElement("div");
    el.className = `toast toast-${kind}`;
    el.textContent = msg;
    container.appendChild(el);
    requestAnimationFrame(() => el.classList.add("show"));
    setTimeout(() => {
      el.classList.remove("show");
      setTimeout(() => el.remove(), 250);
    }, duration);
  }

  async function copyText(text, label = "Text") {
    if (!text) return;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      toast(`Copied ${label}: ${text}`, "success");
    } catch {
      toast(`Failed to copy ${label}`, "error");
    }
  }

  async function apiGet(url) {
    const res = await fetch(url, { cache: "no-store" });
    if (!res.ok) throw new Error(`${url} (${res.status})`);
    return res.json();
  }

  async function apiPost(url, payload) {
    const res = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Deck-Action": "1"
      },
      body: JSON.stringify(payload || {})
    });
    let data = {};
    try {
      data = await res.json();
    } catch {
      data = {};
    }
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || data.message || `Request failed (${res.status})`);
    }
    return data;
  }

  function openConfirmModal({ title, body, okText = "Confirm", danger = false, extraHtml = "", onOpen = null }) {
    return new Promise((resolve) => {
      const modal = $("#confirm-modal");
      const titleEl = $("#confirm-title");
      const bodyEl = $("#confirm-body");
      const extraEl = $("#confirm-extra");
      const okBtn = $("#confirm-ok");
      const cancelBtn = $("#confirm-cancel");
      if (!modal || !titleEl || !bodyEl || !extraEl || !okBtn || !cancelBtn) {
        resolve({ confirmed: false });
        return;
      }

      titleEl.textContent = title || "Confirm Action";
      bodyEl.textContent = body || "";
      extraEl.innerHTML = extraHtml || "";
      okBtn.textContent = okText;
      okBtn.classList.toggle("btn-danger", !!danger);
      okBtn.classList.toggle("btn-primary", !danger);
      modal.classList.remove("hidden");

      if (typeof onOpen === "function") onOpen(extraEl);

      const cleanup = (result) => {
        modal.classList.add("hidden");
        okBtn.removeEventListener("click", onOk);
        cancelBtn.removeEventListener("click", onCancel);
        modal.removeEventListener("click", onBackdrop);
        document.removeEventListener("keydown", onKey);
        state.modalResolve = null;
        resolve(result);
      };

      const onOk = () => cleanup({ confirmed: true, extraEl });
      const onCancel = () => cleanup({ confirmed: false });
      const onBackdrop = (e) => {
        if (e.target === modal) cleanup({ confirmed: false });
      };
      const onKey = (e) => {
        if (e.key === "Escape") cleanup({ confirmed: false });
        if (e.key === "Enter" && e.target.tagName === "INPUT") cleanup({ confirmed: true, extraEl });
      };

      state.modalResolve = cleanup;
      if (typeof onOpen !== "function") cancelBtn.focus({ preventScroll: true });
      okBtn.addEventListener("click", onOk);
      cancelBtn.addEventListener("click", onCancel);
      modal.addEventListener("click", onBackdrop);
      document.addEventListener("keydown", onKey);
    });
  }

  function pretty(val) {
    const t = String(val || "").replace(/[_-]+/g, " ").trim();
    return t ? t.charAt(0).toUpperCase() + t.slice(1) : "";
  }

  function platformName(val) {
    const names = { windows: "Windows", linux: "Linux", macos: "macOS", mac: "macOS", darwin: "macOS", ios: "iOS", android: "Android", tvos: "tvOS", network: "Network", firmware: "Firmware" };
    return names[String(val || "").toLowerCase()] || pretty(val);
  }

  function divisionName(d) {
    return d.label || d.name || pretty(d.id);
  }

  function firstValue(...vals) {
    for (const v of vals) if (v !== null && v !== undefined && v !== "") return v;
    return null;
  }

  function deviceArt(kind) {
    if (kind === 'laptop' || kind === 'mac') {
      return '<svg viewBox="0 0 120 80" fill="none"><rect x="18" y="10" width="84" height="52" rx="6" fill="#181229" stroke="rgba(255,255,255,0.28)" stroke-width="2"/><rect x="23" y="15" width="74" height="42" rx="3" fill="url(#scr)"/><path d="M8 65h104l-6 6H14l-6-6Z" fill="#3a334d" stroke="rgba(255,255,255,0.22)"/></svg>';
    }
    if (kind === 'desktop' || kind === 'server') {
      return '<svg viewBox="0 0 90 88" fill="none"><path d="M22 14l28-8 20 8v60l-20 8-28-8V14Z" fill="#231c35" stroke="rgba(255,255,255,0.25)" stroke-width="1.8"/><path d="M50 6l20 8v60l-20 8V6Z" fill="#181226" stroke="rgba(255,255,255,0.16)"/><circle cx="34" cy="26" r="2.5" fill="#5eead4"/><rect x="28" y="36" width="16" height="3" rx="1.5" fill="rgba(255,255,255,0.22)"/><rect x="28" y="43" width="16" height="3" rx="1.5" fill="rgba(255,255,255,0.15)"/><rect x="28" y="50" width="16" height="3" rx="1.5" fill="rgba(255,255,255,0.12)"/></svg>';
    }
    if (kind === 'phone') {
      return '<svg viewBox="0 0 80 86" fill="none"><rect x="21" y="7" width="38" height="72" rx="9" fill="#191329" stroke="rgba(255,255,255,0.32)" stroke-width="2"/><rect x="25" y="13" width="30" height="60" rx="5" fill="url(#phg)"/><rect x="34" y="10" width="12" height="2.2" rx="1.1" fill="rgba(255,255,255,0.35)"/></svg>';
    }
    if (kind === 'tablet') {
      return '<svg viewBox="0 0 110 82" fill="none"><rect x="12" y="10" width="86" height="62" rx="8" fill="#191329" stroke="rgba(255,255,255,0.3)" stroke-width="2"/><rect x="17" y="15" width="76" height="52" rx="4" fill="url(#tbg)"/></svg>';
    }
    if (kind === 'router' || kind === 'gateway') {
      return '<svg viewBox="0 0 100 84" fill="none"><ellipse cx="50" cy="22" rx="22" ry="8" fill="#3a3154" stroke="rgba(255,255,255,0.28)" stroke-width="1.6"/><path d="M28 22v38c0 5 10 9 22 9s22-4 22-9V22" fill="#251d3a" stroke="rgba(255,255,255,0.24)" stroke-width="1.6"/><circle cx="50" cy="57" r="3" fill="#5eead4"/></svg>';
    }
    return '<svg viewBox="0 0 80 80" fill="none"><circle cx="40" cy="40" r="24" fill="#251d3a" stroke="rgba(255,255,255,0.26)" stroke-width="2"/></svg>';
  }

  function renderSparkline(values, color = "var(--accent, #38bdf8)", height = 32, width = 140) {
    if (!Array.isArray(values) || values.length < 2) return "";
    const nums = values.map((v) => Number(v)).filter((v) => !Number.isNaN(v));
    if (nums.length < 2) return "";
    const min = Math.min(...nums);
    const max = Math.max(...nums);
    const span = max - min || 1;
    const pad = 2;
    const pts = nums.map((v, i) => {
      const x = pad + (i / (nums.length - 1)) * (width - pad * 2);
      const y = height - pad - ((v - min) / span) * (height - pad * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    return `<svg class="sparkline" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" aria-hidden="true">
      <polyline fill="none" stroke="${esc(color)}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="${pts.join(" ")}"/>
    </svg>`;
  }

  function barColorClass(pct) {
    const n = Number(pct);
    if (n >= 85) return "bar-crit";
    if (n >= 65) return "bar-warn";
    return "bar-ok";
  }

  function renderCompactBar(label, pct, titleExtra = "") {
    if (pct === null || pct === undefined || Number.isNaN(Number(pct))) return "";
    const clamped = Math.max(0, Math.min(100, Number(pct)));
    return `<div class="metric-bar-row" title="${esc(label)} ${clamped.toFixed(0)}%${titleExtra ? " · " + esc(titleExtra) : ""}">
      <span class="metric-bar-label">${esc(label)}</span>
      <div class="metric-bar-track"><div class="metric-bar-fill ${barColorClass(clamped)}" style="width:${clamped.toFixed(1)}%"></div></div>
      <span class="metric-bar-val">${Math.round(clamped)}%</span>
    </div>`;
  }

  function deviceDisplayName(d) {
    return d.custom_name || d.display_name || d.name || d.id || "Unknown";
  }

  function deviceGroup(d) {
    const g = (d.group || d.category || "").toLowerCase();
    if (g === "computers" || g === "computer" || g === "server" || g === "servers" || g === "desktop") return "computers";
    if (g === "mobile" || g === "phone" || g === "tablet") return "mobile";
    if (g === "network" || g === "router" || g === "infra") return "network";
    const os = (d.os || d.platform || "").toLowerCase();
    if (os.includes("ios") || os.includes("android") || os.includes("iphone") || os.includes("ipad")) return "mobile";
    if (os.includes("mac") || os.includes("linux") || os.includes("win")) return "computers";
    return "network";
  }

  function groupOrder(g) {
    if (g === "computers") return 0;
    if (g === "mobile") return 1;
    return 2;
  }

  function sortDevices(devices) {
    return [...devices].sort((a, b) => {
      if (!!a.is_self !== !!b.is_self) return a.is_self ? -1 : 1;
      if (!!a.favorite !== !!b.favorite) return a.favorite ? -1 : 1;
      if (!!a.online !== !!b.online) return a.online ? -1 : 1;
      const ga = groupOrder(deviceGroup(a));
      const gb = groupOrder(deviceGroup(b));
      if (ga !== gb) return ga - gb;
      return deviceDisplayName(a).localeCompare(deviceDisplayName(b));
    });
  }

  function renderTopbar() {
    const auth = state.auth || {};
    const deck = state.deck || {};
    const hostEl = $("#topbar-host");
    const liveEl = $("#pill-live");
    const tsEl = $("#pill-ts");
    const ownerEl = $("#pill-owner");
    const bannerEl = $("#owner-banner");

    if (hostEl) {
      const hostName = (deck.host && (deck.host.hostname || deck.host.name)) || deck.hostname || "Homelab";
      hostEl.textContent = hostName;
    }
    if (liveEl) {
      liveEl.textContent = deck.generated_at ? `Live · ${fmtTime(deck.generated_at)}` : "Live";
      liveEl.classList.toggle("pill-ok", !!deck.generated_at);
    }
    if (tsEl) {
      const peers = Array.isArray(deck.tailscale_peers) ? deck.tailscale_peers : [];
      const online = peers.filter((p) => p.online).length;
      tsEl.textContent = peers.length ? `Tailscale ${online}/${peers.length}` : (auth.via_tailscale ? "Tailscale" : "Local");
      tsEl.classList.toggle("pill-ok", online > 0 || !!auth.via_tailscale);
    }
    if (ownerEl) {
      if (auth.is_owner && auth.dry_run) {
        ownerEl.textContent = "Test mode";
        ownerEl.className = "pill pill-owner";
      } else if (auth.is_owner) {
        ownerEl.textContent = "";
        ownerEl.className = "pill pill-owner hidden";
      } else {
        ownerEl.textContent = "Read-only";
        ownerEl.className = "pill pill-readonly";
      }
    }
    if (bannerEl) {
      bannerEl.classList.toggle("hidden", !!auth.is_owner);
    }
  }

  function renderDrawer(d) {
    const parts = [];
    const ts = d.tailscale || {};
    const net = d.network || {};

    // 1. Network & Tailscale KV grid (only real fields present)
    const kv = [];
    const dns = d.dns_name || d.dns || ts.dns_name;
    const tsIps = d.tailscale_ips || ts.ips || (d.tailscale_ip ? [d.tailscale_ip] : null);
    const lanIp = d.lan_ip || net.lan_ip || (!tsIps && d.ip ? d.ip : null);
    const curAddr = d.cur_addr || ts.cur_addr || d.endpoint;
    const relay = d.relay || ts.relay;
    const tsVer = d.ts_version || ts.version || d.tailscale_version;
    const lastSeen = d.last_seen || ts.last_seen;
    const exitNode = d.exit_node || ts.exit_node;
    const tags = Array.isArray(d.tags) ? d.tags : Array.isArray(ts.tags) ? ts.tags : [];

    if (dns) kv.push(["DNS", dns]);
    if (Array.isArray(tsIps) && tsIps.length) kv.push(["Tailscale IPs", tsIps.join(", ")]);
    if (lanIp) kv.push(["LAN IP", lanIp]);
    if (curAddr) kv.push(["Endpoint", curAddr]);
    if (relay) kv.push(["Relay", relay]);
    if (tsVer) kv.push(["TS Version", tsVer]);
    if (lastSeen) kv.push(["Last Seen", fmtDateTime(lastSeen)]);
    if (exitNode || tags.length) {
      const items = [];
      if (exitNode) items.push("Exit Node");
      if (tags.length) items.push(...tags);
      kv.push(["Exit Node / Tags", items.join(", ")]);
    }

    if (kv.length) {
      parts.push(`<div class="drawer-section">
        <div class="drawer-heading">Network &amp; Tailscale</div>
        <div class="kv-grid">${kv
          .map(([k, v]) => `<div class="kv-item"><span class="kv-k">${esc(k)}</span><span class="kv-v">${esc(v)}</span></div>`)
          .join("")}</div>
      </div>`);
    }

    // 2. Traffic & Trends
    const txTotal = d.tx_bytes ?? ts.tx_bytes;
    const rxTotal = d.rx_bytes ?? ts.rx_bytes;
    const txRate = d.tx_rate ?? d.tx_rate_bps ?? ts.tx_rate;
    const rxRate = d.rx_rate ?? d.rx_rate_bps ?? ts.rx_rate;
    const peerHist = (state.history.peers && state.history.peers[d.id]) || null;
    const devHist = (state.history.devices && state.history.devices[d.id]) || null;

    const hasTraffic = txTotal != null || rxTotal != null || txRate != null || rxRate != null;
    const hasPeerSpark = Array.isArray(peerHist) && peerHist.length >= 2;
    const hasDevSpark = Array.isArray(devHist) && devHist.length >= 2;

    if (hasTraffic || hasPeerSpark || hasDevSpark) {
      const trendBits = [];
      if (txTotal != null || rxTotal != null) {
        trendBits.push(`<div class="kv-item"><span class="kv-k">Sent / received</span><span class="kv-v">${esc(fmtBytes(txTotal || 0))} / ${esc(fmtBytes(rxTotal || 0))}</span></div>`);
      }
      if (txRate != null || rxRate != null) {
        trendBits.push(`<div class="kv-item"><span class="kv-k">Current upload / download</span><span class="kv-v">${esc(fmtRate(txRate || 0))} / ${esc(fmtRate(rxRate || 0))}</span></div>`);
      }

      const sparks = [];
      if (hasDevSpark) {
        const cpuVals = devHist.map((p) => p.cpu).filter((v) => v != null);
        const ramVals = devHist.map((p) => p.ram ?? p.mem).filter((v) => v != null);
        if (cpuVals.length >= 2) {
          sparks.push(`<div class="spark-box"><span class="spark-label">CPU</span>${renderSparkline(cpuVals, "#38bdf8")}</div>`);
        }
        if (ramVals.length >= 2) {
          sparks.push(`<div class="spark-box"><span class="spark-label">RAM</span>${renderSparkline(ramVals, "#a78bfa")}</div>`);
        }
      } else if (hasPeerSpark) {
        const txVals = peerHist.map((p) => p.tx_rate ?? p.tx ?? 0);
        const rxVals = peerHist.map((p) => p.rx_rate ?? p.rx ?? 0);
        if (txVals.length >= 2) {
          sparks.push(`<div class="spark-box"><span class="spark-label">Tx</span>${renderSparkline(txVals, "#34d399")}</div>`);
        }
        if (rxVals.length >= 2) {
          sparks.push(`<div class="spark-box"><span class="spark-label">Rx</span>${renderSparkline(rxVals, "#60a5fa")}</div>`);
        }
      }

      parts.push(`<div class="drawer-section">
        <div class="drawer-heading">Traffic &amp; Trends</div>
        ${trendBits.length ? `<div class="kv-grid">${trendBits.join("")}</div>` : ""}
        ${sparks.length ? `<div class="spark-row">${sparks.join("")}</div>` : ""}
      </div>`);
    }

    // 3. Host Details
    const det = d.metrics && d.metrics.details;
    if (det) {
      const hostKv = [];
      if (det.cpu_cores != null || det.cpu_cores_logical != null || det.cpu_freq_mhz != null) {
        const cpuStr = [
          det.cpu_cores != null ? det.cpu_cores + " cores" : det.cpu_cores_logical != null ? det.cpu_cores_logical + " threads" : "",
          det.cpu_freq_mhz != null ? `${Math.round(det.cpu_freq_mhz)} MHz` : ""
        ].filter(Boolean).join(" · ");
        if (cpuStr) hostKv.push(["CPU", cpuStr]);
      }
      const bootTime = det.boot_time || det.boot_time_iso;
      if (bootTime) hostKv.push(["Boot time", fmtDateTime(bootTime)]);
      if (det.load_avg) hostKv.push(["Load Avg", Array.isArray(det.load_avg) ? det.load_avg.join(", ") : String(det.load_avg)]);

      let disksHtml = "";
      if (Array.isArray(det.disks) && det.disks.length) {
        disksHtml = `<div class="sub-block"><div class="sub-heading">Mounted Disks</div>${det.disks
          .map((dk) => {
            const label = dk.mount || dk.mountpoint || dk.device || "Disk";
            const pct = dk.percent ?? dk.used_pct ?? dk.pct;
            const extra = dk.used_gb != null && dk.total_gb != null ? `${dk.used_gb}/${dk.total_gb} GB` : "";
            return renderCompactBar(label, pct, extra);
          })
          .join("")}</div>`;
      }

      let ifacesHtml = "";
      if (Array.isArray(det.interfaces) && det.interfaces.length) {
        ifacesHtml = `<div class="sub-block"><div class="sub-heading">Network Interfaces</div><div class="iface-list">${det.interfaces.filter((ifc) => ifc.isup !== false)
          .map((ifc) => {
            const name = ifc.name || ifc.iface || "";
            const addr = ifc.ip || ifc.ipv4 || ifc.addr || (Array.isArray(ifc.addrs) ? ifc.addrs.join(", ") : "");
            return `<span class="iface-pill">${esc(name)}${addr ? `: ${esc(addr)}` : ""}</span>`;
          })
          .join("")}</div></div>`;
      }

      let procsHtml = "";
      if (Array.isArray(det.top_processes) && det.top_processes.length) {
        procsHtml = `<div class="sub-block"><div class="sub-heading">Top Processes</div>
          <table class="proc-table"><thead><tr><th>Process</th><th>CPU</th><th>RAM</th></tr></thead><tbody>
          ${det.top_processes.slice(0, 5).map((p) => `<tr>
            <td>${esc(p.name || p.cmd || p.pid)}</td>
            <td>${(p.cpu ?? p.cpu_pct) != null ? `${Number(p.cpu ?? p.cpu_pct).toFixed(1)}%` : "—"}</td>
            <td>${(p.mem ?? p.mem_pct) != null ? `${Number(p.mem ?? p.mem_pct).toFixed(1)}%` : p.ram != null ? `${Number(p.ram).toFixed(1)}%` : "—"}</td>
          </tr>`).join("")}
          </tbody></table></div>`;
      }

      if (hostKv.length || disksHtml || ifacesHtml || procsHtml) {
        parts.push(`<div class="drawer-section">
          <div class="drawer-heading">Host Details</div>
          ${hostKv.length ? `<div class="kv-grid">${hostKv.map(([k, v]) => `<div class="kv-item"><span class="kv-k">${esc(k)}</span><span class="kv-v">${esc(v)}</span></div>`).join("")}</div>` : ""}
          ${disksHtml}${ifacesHtml}${procsHtml}
        </div>`);
      }
    }

    const m = d.metrics || {};
    if (m.ram_used_gb != null || m.disk_free_gb != null) {
      const usage = [];
      if (m.ram_used_gb != null && m.ram_total_gb != null) usage.push(`<div class="kv-item"><span class="kv-k">Memory</span><span class="kv-v">${esc(m.ram_used_gb)} / ${esc(m.ram_total_gb)} GB</span></div>`);
      if (m.disk_free_gb != null) usage.push(`<div class="kv-item"><span class="kv-k">Storage</span><span class="kv-v">${esc(Math.round(m.disk_free_gb))} GB free</span></div>`);
      parts.unshift(`<div class="drawer-section"><div class="kv-grid">${usage.join("")}</div></div>`);
    }

    return `<div class="card-drawer" id="details-${esc(d.id)}">${parts.join("") || '<div class="muted-note">No additional details yet.</div>'}</div>`;
  }

  function renderControls(d) {
    const controls = new Set(Array.isArray(d.controls) ? d.controls : []);
    const isOwner = !!(state.auth && state.auth.is_owner);
    const button = (c, label, danger = false, ownerOnly = false) => {
      const disabled = ownerOnly && !isOwner;
      return `<button type="button" class="btn btn-sm ${danger ? "btn-danger" : ""}" data-action="${esc(c)}" data-device-id="${esc(d.id)}" ${disabled ? 'disabled title="Only the owner can use this control"' : ""}>${esc(label)}</button>`;
    };
    const basic = [button("ping", "Ping"), button("copy_ip", "Copy IP")];
    if (controls.has("copy_dns")) basic.push(button("copy_dns", "Copy DNS"));
    const prefs = [
      button("favorite", d.favorite ? "Unfavorite" : "Favorite", false, true),
      button("rename", "Rename", false, true),
      button("hide", d.hidden ? "Unhide" : "Hide", false, true)
    ];
    const power = [];
    if (d.is_self) {
      for (const c of ["lock", "sleep", "restart"]) {
        if (controls.has(c)) power.push(button(c, pretty(c), true, true));
      }
    }
    if (controls.has("ollama_speedtest")) power.push(button("ollama_speedtest", "Speed test", false, true));
    if (controls.has("ollama_unload")) power.push(button("ollama_unload", "Unload model", false, true));
    for (const ui of (Array.isArray(d.web_uis) ? d.web_uis : [])) {
      if (ui && /^https?:[/][/]/i.test(String(ui.url || ""))) {
        basic.push(`<a class="btn btn-sm btn-link" href="${esc(ui.url)}" target="_blank" rel="noopener">${esc(ui.label || ui.name || "Open UI")} ↗</a>`);
      }
    }
    const group = (items) => items.length ? '<div class="controls-group">' + items.join("") + '</div>' : "";
    return '<div class="controls-bar"><div class="drawer-heading">Controls</div>' + group(basic) + group(prefs) + group(power) + '</div>';
  }

  function renderDeviceCard(d) {
    const isExpanded = state.expandedIds.has(d.id);
    const controlsOpen = state.controlsId === d.id;
    const name = deviceDisplayName(d);
    const platform = d.platform || d.os || "";
    const conn = d.is_self ? "This host" : (d.connection || (d.via_tailscale ? "Tailscale" : d.online ? "LAN" : "Offline"));
    const ip = d.ip || d.lan_ip || (Array.isArray(d.tailscale_ips) ? d.tailscale_ips[0] : "") || "";
    const lat = state.inlineLatency[d.id] ?? d.latency_ms;
    const m = d.metrics || {};
    const uptime = d.uptime_sec ?? m.uptime_sec;
    const ram = m.ram ?? m.ram_pct;
    const disk = m.disk ?? m.disk_pct;

    const metaParts = [];
    if (ip) metaParts.push(ip);
    if (d.is_self) {
      if (uptime != null) metaParts.push("Up " + fmtUptime(uptime));
    } else if (lat != null && d.online) metaParts.push(fmtLatency(lat));

    let summaryHtml = "";
    if (m.cpu != null || ram != null || disk != null) {
      summaryHtml = '<div class="card-metrics">' +
        renderCompactBar("CPU", m.cpu) +
        renderCompactBar("RAM", ram, m.ram_used_gb != null ? m.ram_used_gb + "/" + m.ram_total_gb + " GB" : "") +
        renderCompactBar("Storage", disk, m.disk_free_gb != null ? m.disk_free_gb + " GB free" : "") + '</div>';
    } else if (d.tx_bytes != null || d.rx_bytes != null || (d.tailscale && (d.tailscale.tx_bytes != null || d.tailscale.rx_bytes != null))) {
      const tx = d.tx_bytes ?? d.tailscale.tx_bytes ?? 0;
      const rx = d.rx_bytes ?? d.tailscale.rx_bytes ?? 0;
      summaryHtml = '<div class="card-traffic"><span title="Sent">↑ ' + esc(fmtBytes(tx)) + '</span><span title="Received">↓ ' + esc(fmtBytes(rx)) + '</span></div>';
    }

    const connectionHtml = '<span class="pill pill-conn"><span class="status-dot ' + (d.online ? "dot-online" : "dot-offline") + '"></span>' + esc(conn) + '</span>';
    const platformHtml = platform ? '<span class="badge badge-platform">' + esc(platformName(platform)) + '</span>' : "";
    const subtitleHtml = d.subtitle ? '<div class="card-subtitle" title="' + esc(d.subtitle) + '">' + esc(d.subtitle) + '</div>' : "";
    const favHtml = d.favorite ? '<span class="fav-star" title="Favorite">★</span>' : "";
    const chevron = (open) => '<span class="chevron" aria-hidden="true">' + (open ? "▴" : "▾") + '</span>';
    return `<article class="device-card ${d.online ? "is-online" : "is-offline"} ${d.hidden ? "is-hidden-device" : ""} ${isExpanded ? "expanded" : ""} ${d.is_self ? "is-host" : ""}" data-device-id="${esc(d.id)}">
      <div class="card-head">
        <div class="card-status-row">${connectionHtml}${platformHtml}</div>
        <div class="card-main">
          <div class="device-art" aria-hidden="true">${deviceArt(d.kind)}</div>
          <div class="card-identity">
            <div class="card-title-row"><h3 class="card-name" title="${esc(name)}">${esc(name)}</h3>${favHtml}</div>
            ${subtitleHtml}
            <div class="card-meta">${esc(metaParts.join(" · "))}</div>
          </div>
        </div>
        ${summaryHtml}
        <div class="card-actions">
          <button type="button" class="btn btn-sm btn-details" data-action="toggle-details" data-device-id="${esc(d.id)}" aria-expanded="${isExpanded}">${isExpanded ? "Hide details" : "Details"} ${chevron(isExpanded)}</button>
          <button type="button" class="btn btn-sm btn-controls" data-action="toggle-controls" data-device-id="${esc(d.id)}" aria-expanded="${controlsOpen}">Controls ${chevron(controlsOpen)}</button>
        </div>
      </div>
      ${controlsOpen ? renderControls(d) : ""}
      ${isExpanded ? renderDrawer(d) : ""}
    </article>`;
  }

  function renderDevices() {
    const container = $("#device-sections");
    const hiddenBtn = $("#btn-show-hidden");
    if (!container) return;

    const allDevices = (state.deck && Array.isArray(state.deck.devices)) ? state.deck.devices : [];
    const hiddenCount = allDevices.filter((d) => d.hidden === true).length;

    if (hiddenBtn) {
      hiddenBtn.classList.toggle("hidden", hiddenCount === 0);
      hiddenBtn.textContent = state.showHidden ? `Hide hidden (${hiddenCount})` : `Show hidden (${hiddenCount})`;
      hiddenBtn.classList.toggle("active", state.showHidden);
    }

    const q = state.deviceFilter.trim().toLowerCase();
    const filtered = sortDevices(allDevices).filter((d) => {
      if (d.hidden === true && !state.showHidden) return false;
      if (state.groupFilter !== "all" && deviceGroup(d) !== state.groupFilter) return false;
      if (q) {
        const hay = [
          deviceDisplayName(d),
          d.name,
          d.ip,
          d.lan_ip,
          d.dns_name,
          d.platform,
          d.os,
          ...(Array.isArray(d.tailscale_ips) ? d.tailscale_ips : [])
        ].filter(Boolean).join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (!filtered.length) {
      container.innerHTML = `<div class="empty-state">No devices match the current filter.</div>`;
      return;
    }

    const groups = [
      { key: "computers", label: "Computers & Servers" },
      { key: "mobile", label: "Mobile" },
      { key: "network", label: "Network & Other" }
    ];

    const host = filtered.find((d) => d.is_self);
    if (host) groups.sort((a, b) => Number(b.key === deviceGroup(host)) - Number(a.key === deviceGroup(host)));

    const html = groups
      .map((g) => {
        const items = filtered.filter((d) => deviceGroup(d) === g.key);
        if (!items.length) return "";
        return `<section class="device-group">
          <div class="group-header">
            <h2 class="group-title">${esc(g.label)}</h2>
            <span class="group-count">${items.filter((d) => d.online).length} of ${items.length} online</span>
          </div>
          <div class="device-grid">${items.map(renderDeviceCard).join("")}</div>
        </section>`;
      })
      .join("");

    container.innerHTML = html;
  }

  function renderSidebar() {
    const deck = state.deck || {};
    const peers = Array.isArray(deck.tailscale_peers) ? deck.tailscale_peers : [];
    const tsCountEl = $("#ts-online-count");
    const tsListEl = $("#ts-peers-list");

    if (tsCountEl) {
      const online = peers.filter((p) => p.online).length;
      tsCountEl.textContent = `${online}/${peers.length} online`;
    }
    if (tsListEl) {
      if (!peers.length) {
        tsListEl.innerHTML = `<div class="muted-note">No Tailscale peers reported.</div>`;
      } else {
        const sorted = [...peers].sort((a, b) => (!!a.online === !!b.online ? (a.name || "").localeCompare(b.name || "") : a.online ? -1 : 1));
        tsListEl.innerHTML = sorted.map((p) => {
          const ip = p.ip || (Array.isArray(p.ips) ? p.ips[0] : "") || "";
          return `<div class="ts-peer-row">
            <span class="status-dot ${p.online ? "dot-online" : "dot-offline"}"></span>
            <span class="ts-peer-name" title="${esc((p.name || p.hostname || p.id) + (ip ? " · " + ip : ""))}">${esc(p.name || p.hostname || p.id)}</span>
            <span class="ts-peer-meta">${esc(ip || platformName(p.os || p.platform || ""))}</span>
          </div>`;
        }).join("");
      }
    }

    // Ollama panel
    const ol = deck.ollama || {};
    const titleEl = $("#ollama-title");
    const subEl = $("#ollama-sub");
    const statusEl = $("#ollama-status");
    const selectEl = $("#ollama-model-select");
    const loadedEl = $("#ollama-loaded-state");
    const unloadBtn = $("#btn-ollama-unload");
    const speedBtn = $("#btn-speedtest");

    const models = Array.isArray(ol.models) ? ol.models : [];
    const loaded = Array.isArray(ol.loaded_models) ? ol.loaded_models : [];
    const isOwner = !!(state.auth && state.auth.is_owner);

    if (titleEl) titleEl.textContent = "Local models";
    subEl.textContent = (ol.host ? ol.host + " · " : "") + (ol.online ? models.length + " model" + (models.length === 1 ? "" : "s") + " available" : "Offline");
    if (statusEl) {
      statusEl.textContent = ol.online ? "Online" : "Offline";
      statusEl.className = `pill ${ol.online ? "pill-ok" : "pill-offline"}`;
    }
    if (selectEl) {
      const modelNames = models.map((m) => (typeof m === "string" ? m : m.name || m.model)).filter(Boolean);
      const current = state.selectedOllamaModel && modelNames.includes(state.selectedOllamaModel)
        ? state.selectedOllamaModel
        : (modelNames[0] || "");
      state.selectedOllamaModel = current;
      selectEl.innerHTML = modelNames.length
        ? modelNames.map((n) => `<option value="${esc(n)}" ${n === current ? "selected" : ""}>${esc(n)}</option>`).join("")
        : `<option value="">No models</option>`;
      selectEl.disabled = !modelNames.length;
    }
    if (loadedEl) {
      if (loaded.length) {
        const names = loaded.map((m) => (typeof m === "string" ? m : m.name || m.model)).filter(Boolean);
        loadedEl.textContent = `Loaded: ${names.join(", ")}`;
      } else {
        loadedEl.textContent = "No model loaded in VRAM";
      }
    }
    if (unloadBtn) {
      const showUnload = loaded.length > 0 && isOwner;
      unloadBtn.classList.toggle("hidden", !showUnload);
    }
    if (speedBtn) {
      speedBtn.disabled = !ol.online || !state.selectedOllamaModel;
    }
  }

  function shortBotName(name) {
    const full = String(name);
    const parts = full.split(" · ");
    if (parts.length > 1 && parts[1].toLowerCase().startsWith(parts[0].toLowerCase())) return parts[0];
    return full;
  }

  function makeActionId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID();
    return "act-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }

  function isActiveBotStatus(st) {
    const s = String(st || "idle").toLowerCase();
    return s === "working" || s === "active" || s === "running" || s === "online" || s === "communicating";
  }

  function botStatusDotClass(st) {
    const s = String(st || "idle").toLowerCase();
    if (s === "working" || s === "active" || s === "running" || s === "online") return "dot-online";
    if (s === "communicating") return "dot-comm";
    if (s === "waiting_on_owner") return "dot-warn";
    if (s === "paused" || s === "error" || s === "blocked") return "dot-error";
    return "dot-offline";
  }

  function botStatusBadgeClass(st) {
    const dot = botStatusDotClass(st);
    if (dot === "dot-online") return "status-working";
    if (dot === "dot-comm") return "status-comm";
    if (dot === "dot-warn") return "status-waiting";
    if (dot === "dot-error") return "status-paused";
    return "status-idle";
  }

  function botStatusLabel(st) {
    const s = String(st || "idle").toLowerCase();
    return s === "waiting_on_owner" ? "Needs you" : pretty(s);
  }

  function getAllBotsWithDiv() {
    const bm = state.botmap;
    if (!bm || !Array.isArray(bm.divisions)) return [];
    const out = [];
    for (const d of bm.divisions) {
      const divLabel = divisionName(d);
      const divId = d.id || d.name || "other";
      for (const b of (Array.isArray(d.bots) ? d.bots : [])) {
        out.push({ ...b, _divId: divId, _divLabel: divLabel });
      }
    }
    return out;
  }

  function findBotBySlug(slug) {
    if (!slug) return null;
    return getAllBotsWithDiv().find((b) => (b.slug || b.id) === slug) || null;
  }

  function defaultNeedPrompt(botName, title, summary, sourcePath) {
    const parts = [
      "Bot: " + botName,
      "Item: " + title,
      summary ? "Details: " + summary : "",
      sourcePath ? "Source: " + sourcePath : "",
      "Please review this item and reply with the next concrete action."
    ].filter(Boolean);
    return parts.join("\n");
  }

  function defaultTaskPrompt(botName, title, status, source) {
    const meta = [status || "open", source ? "source: " + source : ""].filter(Boolean).join(", ");
    return "Bot: " + botName + "\nRegarding task \"" + title + "\" (" + meta + "): Please give me the current status and next concrete step to complete this.";
  }

  async function executeBotControl(opts) {
    const { action, botSlug, targetKind, targetLabel, promptText, vaultPath } = opts;
    const isOwner = !!(state.auth && state.auth.is_owner);
    if (!isOwner) {
      toast("Owner Tailscale login required for bot controls", "error");
      return;
    }
    try {
      const res = await apiPost("/api/bot-action", {
        action,
        bot_slug: botSlug,
        target_kind: targetKind || "bot",
        target_label: String(targetLabel || "").slice(0, 120),
        action_id: makeActionId()
      });
      if (action === "copy_prompt") {
        await copyText(promptText || "", "Prompt copied");
      } else if (action === "copy_link") {
        await copyText(vaultPath || "", "Link copied");
      } else if (action === "open_bot") {
        if (promptText) {
          try { await navigator.clipboard.writeText(promptText); } catch {}
        }
        if (res && res.open_url) {
          if (/^https?:\/\//i.test(res.open_url)) window.open(res.open_url, "_blank", "noopener,noreferrer");
          else window.location.href = res.open_url;
          toast(promptText ? ("Prompt copied & opening " + res.bot_name + "") : ("Opening " + res.bot_name + ""), "success");
        } else {
          toast("Configure bot_open_url_template in config.json to enable opening agents", "error");
        }
      }
      pollCore();
    } catch (err) {
      toast("Bot action failed: " + err.message, "error");
    }
  }

  function renderPromptActions(opts) {
    const { editorKey, botSlug, botName, agentId, targetKind, targetLabel, defaultText, isOwner, compact } = opts;
    const isOpen = state.botmapOpenEditors.has(editorKey);
    const draft = state.botmapDrafts[editorKey] !== undefined ? state.botmapDrafts[editorKey] : defaultText;
    const openConfigured = Boolean(state.botmap && state.botmap.open_url_configured);
    const hasUuid = Boolean(openConfigured && agentId && /^[A-Za-z0-9._:-]{2,80}$/.test(agentId));
    const dis = !isOwner ? 'disabled title="Owner Tailscale login required"' : "";
    const openDis = (!isOwner || !hasUuid) ? ('disabled title="' + (!isOwner ? "Owner Tailscale login required" : "Configure bot_open_url_template to enable") + '"') : "";
    return '<div class="prompt-actions ' + (compact ? "prompt-actions-compact" : "") + '">' +
      '<div class="prompt-btn-row">' +
      '<button type="button" class="btn btn-sm" data-bm-act="copy_prompt" data-editor-key="' + esc(editorKey) + '" data-bot-slug="' + esc(botSlug) + '" data-target-kind="' + esc(targetKind) + '" data-target-label="' + esc(targetLabel) + '" ' + dis + '>Copy prompt</button>' +
      '<button type="button" class="btn btn-sm btn-primary" data-bm-act="open_bot" data-editor-key="' + esc(editorKey) + '" data-bot-slug="' + esc(botSlug) + '" data-target-kind="' + esc(targetKind) + '" data-target-label="' + esc(targetLabel) + '" ' + openDis + '>Open Agent ↗</button>' +
      '<button type="button" class="btn btn-sm btn-ghost" data-bm-toggle-editor="' + esc(editorKey) + '" ' + dis + '>' + (isOpen ? "Hide prompt" : "Edit prompt") + '</button>' +
      '</div>' +
      (isOpen ? '<textarea class="prompt-textarea" rows="3" data-bm-draft="' + esc(editorKey) + '" aria-label="Edit prompt for ' + esc(botName) + '">' + esc(draft) + '</textarea>' : "") +
      '</div>';
  }

  function renderBotInspector(bot, isOwner) {
    const slug = bot.slug || bot.id;
    const name = shortBotName(bot.name || slug);
    const st = (bot.status || "idle").toLowerCase();
    const dotCls = botStatusDotClass(st);
    const openConfigured = Boolean(state.botmap && state.botmap.open_url_configured);
    const hasUuid = Boolean(openConfigured && bot.agent_id && /^[A-Za-z0-9._:-]{2,80}$/.test(bot.agent_id));
    const pct = Number.isFinite(Number(bot.completion_pct)) ? Math.max(0, Math.min(100, Number(bot.completion_pct))) : 0;
    const alerts = Array.isArray(bot.alerts) ? bot.alerts : [];
    const tasks = Array.isArray(bot.tasks) ? bot.tasks : [];
    const links = Array.isArray(bot.links) ? bot.links : [];
    const directReports = Array.isArray(bot.direct_reports) ? bot.direct_reports : [];
    const promptExpanded = state.botmapPromptExpanded.has(slug);
    const managerBot = bot.reports_to ? findBotBySlug(bot.reports_to) : null;
    const openDis = (!isOwner || !hasUuid) ? ('disabled title="' + (!isOwner ? "Owner Tailscale login required" : "Configure bot_open_url_template to enable") + '"') : "";

    const alertsHtml = alerts.length ? ('<div class="inspector-section"><div class="drawer-heading">Needs You (' + alerts.length + ')</div><div class="inspector-card-list">' +
      alerts.map((a, idx) => {
        const eKey = "alert:" + slug + ":" + (a.id || idx);
        const defText = defaultNeedPrompt(name, a.title, a.summary, a.source_path);
        if (state.botmapDrafts[eKey] === undefined) state.botmapDrafts[eKey] = defText;
        return '<div class="need-card"><div class="need-card-head"><strong class="need-title">' + esc(a.title) + '</strong><span class="badge ' + (a.priority === "high" ? "badge-warn" : "") + '">' + esc(pretty(a.priority || "medium")) + '</span></div>' +
          (a.summary ? '<p class="need-summary">' + esc(a.summary) + '</p>' : "") +
          renderPromptActions({ editorKey: eKey, botSlug: slug, botName: name, agentId: bot.agent_id, targetKind: "need", targetLabel: a.title, defaultText: defText, isOwner, compact: false }) +
          '</div>';
      }).join("") + '</div></div>') : "";

    const tasksHtml = '<div class="inspector-section"><div class="drawer-heading">Tasks (' + esc(bot.open_tasks ?? 0) + ' open · ' + esc(bot.done_tasks ?? 0) + ' done)</div>' +
      (bot.details_redacted_reason ? '<div class="privacy-note">' + esc(bot.details_redacted_reason) + '</div>' : "") +
      (tasks.length ? ('<div class="inspector-card-list">' + tasks.map((t, idx) => {
        const eKey = "task:" + slug + ":" + (t.id || idx);
        const defText = defaultTaskPrompt(name, t.title, t.status, t.source);
        if (state.botmapDrafts[eKey] === undefined) state.botmapDrafts[eKey] = defText;
        const tPct = Number.isFinite(Number(t.completion_pct)) ? Math.max(0, Math.min(100, Number(t.completion_pct))) : (t.status === "done" ? 100 : 0);
        return '<div class="task-card"><div class="task-card-head"><button type="button" class="task-title-btn" data-bm-toggle-editor="' + esc(eKey) + '" ' + (!isOwner ? "disabled" : "") + '>' + esc(t.title) + '</button><span class="badge">' + esc(pretty(t.status || "open")) + '</span></div>' +
          '<div class="task-progress-row"><div class="metric-bar-track"><div class="metric-bar-fill" style="width:' + tPct + '%"></div></div><span class="muted-text">' + tPct + '%</span></div>' +
          renderPromptActions({ editorKey: eKey, botSlug: slug, botName: name, agentId: bot.agent_id, targetKind: "task", targetLabel: t.title, defaultText: defText, isOwner, compact: true }) +
          '</div>';
      }).join("") + '</div>') : (!bot.details_redacted_reason ? '<div class="muted-text">No tracked tasks synced for this bot.</div>' : "")) + '</div>';

    const orgHtml = '<div class="inspector-section"><div class="drawer-heading">Org Structure</div><div class="org-row"><span class="badge">' + esc(bot._divLabel || pretty(bot._divId || "")) + '</span>' +
      (bot.reports_to ? '<button type="button" class="pill-btn" data-bm-select="' + esc(bot.reports_to) + '">Reports to: ' + esc(managerBot ? shortBotName(managerBot.name) : pretty(bot.reports_to)) + '</button>' : "") +
      '</div>' +
      (directReports.length ? ('<div class="org-reports"><span class="muted-text">Direct reports:</span>' + directReports.map((dr) => {
        const child = findBotBySlug(dr);
        return '<button type="button" class="pill-btn" data-bm-select="' + esc(dr) + '">' + esc(child ? shortBotName(child.name) : pretty(dr)) + '</button>';
      }).join("") + '</div>') : "") + '</div>';

    const promptHtml = bot.prompt_text ? ('<div class="inspector-section"><div class="inspector-row-head"><div class="drawer-heading">Prompts &amp; Instructions</div><div class="prompt-btn-row">' +
      '<button type="button" class="btn btn-sm btn-ghost" data-bm-toggle-prompt="' + esc(slug) + '" ' + (!isOwner ? "disabled" : "") + '>' + (promptExpanded ? "Hide prompt" : "Show full prompt") + '</button>' +
      '<button type="button" class="btn btn-sm" data-bm-copy-system="' + esc(slug) + '" ' + (!isOwner ? "disabled" : "") + '>Copy</button></div></div>' +
      (promptExpanded ? '<pre class="bot-prompt-pre">' + esc(bot.prompt_text) + '</pre>' : "") + '</div>') : "";

    const linksHtml = links.length ? ('<div class="inspector-section"><div class="drawer-heading">Links</div><div class="links-row">' + links.map((lk) => {
      const u = String(lk.url || "");
      if (u.startsWith("https://") || u.startsWith("http://")) {
        return '<a class="btn btn-sm btn-link" href="' + esc(u) + '" target="_blank" rel="noopener noreferrer">' + esc(lk.label) + ' ↗</a>';
      }
      if (u.startsWith("vault:") || u.startsWith("docs:")) {
        return '<button type="button" class="btn btn-sm" data-bm-copy-vault="' + esc(u) + '" data-bot-slug="' + esc(slug) + '" data-target-label="' + esc(lk.label) + '" ' + (!isOwner ? 'disabled title="Owner Tailscale login required"' : "") + '>Copy ' + esc(lk.label) + '</button>';
      }
      return "";
    }).join("") + '</div></div>') : "";

    return '<div class="inspector-head"><div class="inspector-identity"><div class="inspector-title-row">' +
      `<span class="status-dot ${dotCls}"></span><h3 class="inspector-name">` + esc(name) + '</h3>' +
      '<span class="bot-status ' + botStatusBadgeClass(st) + '">' + esc(botStatusLabel(st)) + '</span>' +
      (bot.last_active_local ? '<span class="muted-text">Active ' + esc(bot.last_active_local) + '</span>' : "") +
      '</div>' + (bot.title ? '<div class="inspector-subtitle">' + esc(bot.title) + '</div>' : "") + '</div>' +
      '<div class="inspector-actions"><button type="button" class="btn btn-sm btn-primary" data-bm-open-direct="' + esc(slug) + '" ' + openDis + '>Open Agent ↗</button>' +
      '<button type="button" class="btn btn-sm btn-ghost" data-bm-close-inspector="1">Close</button></div></div>' +
      (!isOwner ? '<div class="privacy-note">Read-only mode — open via Tailscale as owner to use bot controls.</div>' : "") +
      '<div class="inspector-completion"><div class="inspector-row-head"><span class="muted-text">' + esc(bot.completion_basis || "Tracked task completion") + '</span><strong>' + pct + '%</strong></div>' +
      '<div class="metric-bar-track"><div class="metric-bar-fill" style="width:' + pct + '%"></div></div></div>' +
      (bot.purpose ? '<p class="inspector-purpose">' + esc(bot.purpose) + '</p>' : "") +
      '<div class="inspector-grid"><div class="inspector-col">' + alertsHtml + tasksHtml + '</div><div class="inspector-col">' + orgHtml + linksHtml + promptHtml + '</div></div>';
  }

  function renderBotRowHtml(b, isSelected) {
    const slug = b.slug || b.id;
    const st = (b.status || "idle").toLowerCase();
    const dotCls = botStatusDotClass(st);
    const pct = Number.isFinite(Number(b.completion_pct)) ? b.completion_pct : null;
    return '<div class="bot-row bot-row-clickable ' + (isSelected ? "is-selected" : "") + '" data-bm-select="' + esc(slug) + '" role="button" tabindex="0">' +
      `<span class="status-dot ${dotCls}"></span>` +
      '<span class="bot-name" title="' + esc(b.name || slug) + '">' + esc(shortBotName(b.name || slug)) + '</span>' +
      '<span class="bot-status ' + botStatusBadgeClass(st) + '">' + esc(botStatusLabel(st)) + '</span>' +
      '<span class="bot-tasks"><span class="bot-open">' + esc(b.open_tasks ?? 0) + ' open</span><span class="bot-done">' + esc(b.done_tasks ?? 0) + ' done</span></span>' +
      (pct !== null ? '<span class="badge">' + esc(pct) + '%</span>' : "") +
      (b.open_handoffs ? '<span class="badge">' + esc(b.open_handoffs) + ' handoffs</span>' : "") +
      (b.needs_you && st !== "waiting_on_owner" ? '<span class="badge badge-warn">Needs You</span>' : "") +
      '<button type="button" class="btn btn-sm btn-ghost bot-inspect-btn" data-bm-select="' + esc(slug) + '">Controls</button>' +
      '</div>';
  }

  function renderBotMap() {
    const bm = state.botmap;
    const freshEl = $("#botmap-freshness");
    const linkEl = $("#botmap-open-link");
    const noteEl = $("#botmap-note");
    const summaryEl = $("#botmap-summary");
    const filtersEl = $("#botmap-div-filters");
    const rosterCtrlEl = $("#botmap-roster-controls");
    const inspectorEl = $("#botmap-inspector");
    const divsEl = $("#botmap-divisions");
    const needsEl = $("#botmap-needs-view");
    const handoffsEl = $("#botmap-handoffs-view");
    const needsCountEl = $("#botmap-needs-count");
    const handoffsCountEl = $("#botmap-handoffs-count");

    const tabBtn = $("#tab-btn-botmap");
    if (!bm || bm.enabled !== true) {
      if (tabBtn) tabBtn.classList.add("hidden");
      if (state.activeTab === "botmap") setActiveTab("devices");
      return;
    }
    if (tabBtn) tabBtn.classList.remove("hidden");

    const isOwner = !!(state.auth && state.auth.is_owner);
    const generated = bm.generated_at ? new Date(bm.generated_at) : null;
    const validTime = generated && !Number.isNaN(generated.getTime());
    const age = validTime ? Date.now() - generated.getTime() : Infinity;
    const isLive = (bm.mode === "live" || bm.mode === "synced" || bm.source === "live" || bm.live === true) && age < 5 * 60 * 1000;
    let ts = bm.generated_at_local || "";
    if (validTime) {
      const parts = {};
      for (const part of new Intl.DateTimeFormat("en-US", {
        month: "short", day: "numeric", hour: "numeric", minute: "2-digit"
      }).formatToParts(generated)) parts[part.type] = part.value;
      ts = parts.month + " " + parts.day + ", " + parts.hour + ":" + parts.minute + " " + parts.dayPeriod;
    }
    if (freshEl) {
      freshEl.textContent = isLive ? "Up to date" : "Snapshot";
      freshEl.className = "pill " + (isLive ? "pill-ok" : "pill-warn");
    }
    if (linkEl) {
      if (bm.dashboard_url) { linkEl.href = bm.dashboard_url; linkEl.classList.remove("hidden"); }
      else { linkEl.classList.add("hidden"); }
    }
    if (noteEl) {
      noteEl.textContent = isLive
        ? "Updated " + ts + ". Click any bot for controls, task prompts,."
        : (ts ? "Snapshot from " + ts + ". " : "") + "Click any bot for controls, or configure bot_map_file or /api/bot-map/ingest.";
      noteEl.classList.remove("hidden");
    }

    const allBots = getAllBotsWithDiv();
    const activeCount = allBots.filter((b) => isActiveBotStatus(b.status)).length;
    const needsList = Array.isArray(bm.needs_you) ? bm.needs_you : [];
    const handoffsList = Array.isArray(bm.handoffs) ? bm.handoffs : [];
    const kpis = bm.summary || {};

    if (needsCountEl) needsCountEl.textContent = String(needsList.length || kpis.needs_you || 0);
    if (handoffsCountEl) handoffsCountEl.textContent = String(handoffsList.length || kpis.open_handoffs || 0);

    $$("#botmap-subtabs [data-bm-view]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.bmView === state.botmapView);
    });

    if (summaryEl) {
      const pills = [
        { k: "Bots", v: kpis.total_bots ?? allBots.length, act: "all" },
        { k: "Active", v: activeCount, act: "active" },
        { k: "Completion", v: (kpis.completion_pct ?? 0) + "%", act: "completion" },
        { k: "Open Tasks", v: kpis.open_tasks ?? 0, act: "open_tasks" },
        { k: "Needs You", v: needsList.length || kpis.needs_you || 0, act: "needs" },
        { k: "Handoffs", v: handoffsList.length || kpis.open_handoffs || 0, act: "handoffs" }
      ];
      summaryEl.innerHTML = pills.map((p) => '<button type="button" class="kpi-pill kpi-pill-btn" data-bm-kpi="' + esc(p.act) + '"><span class="kpi-k">' + esc(p.k) + '</span><span class="kpi-v">' + esc(p.v) + '</span></button>').join("");
    }

    if (inspectorEl) {
      const selBot = findBotBySlug(state.selectedBotSlug);
      if (selBot) { inspectorEl.innerHTML = renderBotInspector(selBot, isOwner); inspectorEl.classList.remove("hidden"); }
      else { inspectorEl.innerHTML = ""; inspectorEl.classList.add("hidden"); }
    }

    if (rosterCtrlEl) rosterCtrlEl.classList.toggle("hidden", state.botmapView !== "roster");
    if (divsEl) divsEl.classList.toggle("hidden", state.botmapView !== "roster");
    if (needsEl) needsEl.classList.toggle("hidden", state.botmapView !== "needs");
    if (handoffsEl) handoffsEl.classList.toggle("hidden", state.botmapView !== "handoffs");

    const divisions = Array.isArray(bm.divisions) ? bm.divisions : [];
    if (filtersEl) {
      const divNames = divisions.map((d) => d.name || d.id).filter(Boolean);
      filtersEl.innerHTML = ['<button type="button" class="pill-btn ' + (state.botmapDiv === "all" ? "active" : "") + '" data-bm-div="all">All</button>']
        .concat(divNames.map((n) => `<button type="button" class="pill-btn ${state.botmapDiv === n ? "active" : ""}" data-bm-div="${esc(n)}">${esc(pretty(n))}</button>`)).join("");
    }

    const statusSel = $("#botmap-status-filter");
    if (statusSel) statusSel.value = state.botmapStatus;
    const sortSel = $("#botmap-sort");
    if (sortSel) sortSel.value = state.botmapSort;

    if (divsEl && state.botmapView === "roster") {
      const q = state.botmapSearch.trim().toLowerCase();
      const matchesBot = (b, divLabel) => {
        const st = (b.status || "idle").toLowerCase();
        if (state.botmapStatus === "active" && !isActiveBotStatus(st)) return false;
        if (state.botmapStatus === "waiting_on_owner" && st !== "waiting_on_owner" && !b.needs_you) return false;
        if (state.botmapStatus === "idle" && st !== "idle") return false;
        if (state.botmapStatus === "paused" && st !== "paused") return false;
        if (!q) return true;
        const taskTitles = Array.isArray(b.tasks) ? b.tasks.map((t) => t.title || "").join(" ") : "";
        return (String(b.name || "") + " " + String(b.title || "") + " " + String(b.purpose || "") + " " + String(b.status || "") + " " + String(divLabel || "") + " " + taskTitles).toLowerCase().includes(q);
      };

      if (state.botmapSort !== "default") {
        const flat = allBots.filter((b) => (state.botmapDiv === "all" || b._divId === state.botmapDiv) && matchesBot(b, b._divLabel));
        if (state.botmapSort === "completion") flat.sort((a, b) => (b.completion_pct ?? 0) - (a.completion_pct ?? 0));
        else if (state.botmapSort === "open_tasks") flat.sort((a, b) => (b.open_tasks ?? 0) - (a.open_tasks ?? 0));
        else if (state.botmapSort === "name") flat.sort((a, b) => shortBotName(a.name).localeCompare(shortBotName(b.name)));
        divsEl.innerHTML = flat.length
          ? '<div class="division-card division-card-wide"><div class="division-head"><h3>Sorted Bots</h3><span class="group-count">' + flat.length + '</span></div><div class="bot-list">' + flat.map((b) => renderBotRowHtml(b, (b.slug || b.id) === state.selectedBotSlug)).join("") + '</div></div>'
          : '<div class="empty-state">No bots match your filter.</div>';
      } else {
        const cards = divisions
          .filter((d) => state.botmapDiv === "all" || (d.name || d.id) === state.botmapDiv)
          .map((d) => {
            const bots = (Array.isArray(d.bots) ? d.bots : []).filter((b) => matchesBot(b, divisionName(d)));
            if (!bots.length && (q || state.botmapStatus !== "all")) return "";
            return '<div class="division-card"><div class="division-head"><h3>' + esc(divisionName(d)) + '</h3><span class="group-count">' + bots.length + '</span></div><div class="bot-list">' + bots.map((b) => renderBotRowHtml(b, (b.slug || b.id) === state.selectedBotSlug)).join("") + '</div></div>';
          }).filter(Boolean).join("");
        divsEl.innerHTML = cards || '<div class="empty-state">No bots match your filter.</div>';
      }
    }

    if (needsEl && state.botmapView === "needs") {
      if (!isOwner) {
        needsEl.innerHTML = '<div class="glass-panel"><div class="privacy-note">Sign in as owner via Tailscale to view and act on Needs You items.</div></div>';
      } else if (!needsList.length) {
        needsEl.innerHTML = '<div class="empty-state">Nothing is waiting on you right now.</div>';
      } else {
        needsEl.innerHTML = needsList.map((item, idx) => {
          const eKey = "need:" + (item.id || idx);
          const defText = defaultNeedPrompt(item.bot_name, item.title, item.summary, item.source_path);
          if (state.botmapDrafts[eKey] === undefined) state.botmapDrafts[eKey] = defText;
          return '<div class="glass-panel need-card"><div class="need-card-head"><div class="need-badges"><button type="button" class="pill-btn" data-bm-select="' + esc(item.bot_slug) + '">' + esc(shortBotName(item.bot_name)) + '</button>' +
            (item.division ? '<span class="badge">' + esc(pretty(item.division)) + '</span>' : "") +
            '<span class="badge ' + (item.priority === "high" ? "badge-warn" : "") + '">' + esc(pretty(item.priority || "medium")) + '</span></div></div>' +
            '<h3 class="need-title">' + esc(item.title) + '</h3>' +
            (item.summary ? '<p class="need-summary">' + esc(item.summary) + '</p>' : "") +
            renderPromptActions({ editorKey: eKey, botSlug: item.bot_slug, botName: item.bot_name, agentId: item.agent_id, targetKind: "need", targetLabel: item.title, defaultText: defText, isOwner, compact: false }) +
            '</div>';
        }).join("");
      }
    }

    if (handoffsEl && state.botmapView === "handoffs") {
      if (!isOwner) {
        handoffsEl.innerHTML = '<div class="glass-panel"><div class="privacy-note">Sign in as owner via Tailscale to view open handoffs.</div></div>';
      } else {
        const filteredH = handoffsList.filter((h) => state.botmapHandoffFilter !== "stale" || h.stale_open);
        const filterBar = '<div class="handoff-filter-bar"><button type="button" class="pill-btn ' + (state.botmapHandoffFilter === "all" ? "active" : "") + '" data-bm-hfilter="all">All open (' + handoffsList.length + ')</button><button type="button" class="pill-btn ' + (state.botmapHandoffFilter === "stale" ? "active" : "") + '" data-bm-hfilter="stale">Stale (' + handoffsList.filter((h) => h.stale_open).length + ')</button></div>';
        const cards = filteredH.length ? filteredH.map((h) => {
          const fromBot = findBotBySlug(h.from_bot);
          const toBot = findBotBySlug(h.to_bot);
          return '<div class="glass-panel handoff-card"><div class="handoff-head"><div class="handoff-route"><button type="button" class="pill-btn" data-bm-select="' + esc(h.from_bot) + '">' + esc(fromBot ? shortBotName(fromBot.name) : pretty(h.from_bot)) + '</button><span class="muted-text">→</span><button type="button" class="pill-btn" data-bm-select="' + esc(h.to_bot) + '">' + esc(toBot ? shortBotName(toBot.name) : pretty(h.to_bot)) + '</button>' +
            (h.stale_open ? '<span class="badge badge-warn">Stale</span>' : "") + '</div><div class="handoff-meta">' +
            (h.sha16 ? '<span class="badge">' + esc(h.sha16) + '</span>' : "") +
            (h.timestamp_local ? '<span class="muted-text">' + esc(h.timestamp_local) + '</span>' : "") + '</div></div>' +
            (h.subject ? '<div class="handoff-subject">' + esc(h.subject) + '</div>' : "") +
            (h.preview ? '<p class="need-summary">' + esc(h.preview) + '</p>' : "") + '</div>';
        }).join("") : '<div class="empty-state">No open handoffs match this filter.</div>';
        handoffsEl.innerHTML = filterBar + cards;
      }
    }
  }
  function shortHint(d) {
    if (deviceGroup(d) !== "computers") return "Shows connection status.";
    return "Install a monitoring agent (such as Beszel) to see system stats.";
  }

  function renderAgents() {
    const listEl = $("#agents-coverage-list");
    if (!listEl) return;
    const devices = (state.deck && Array.isArray(state.deck.devices)) ? state.deck.devices : [];
    if (!devices.length) {
      listEl.innerHTML = `<div class="empty-state">No devices discovered yet.</div>`;
      return;
    }
    listEl.innerHTML = sortDevices(devices).map((d) => {
      const hasMetrics = !!(d.metrics && d.metrics.cpu != null);
      const hasDetails = !!(d.metrics && d.metrics.details);
      const level = hasDetails ? "Full stats" : hasMetrics ? "Basic stats" : (d.via_tailscale || d.stats_source === "tailscale") ? "Online status only" : "Ping only";
      const badgeCls = hasDetails ? "pill-ok" : hasMetrics ? "pill-conn" : "pill-conn";
      return `<div class="agent-row">
        <div class="agent-main">
          <span class="status-dot ${d.online ? "dot-online" : "dot-offline"}"></span>
          <strong>${esc(deviceDisplayName(d))}</strong>
          <span class="badge badge-platform">${esc(platformName(d.platform || d.os || "unknown"))}</span>
          <span class="pill ${badgeCls}">${esc(level)}</span>
        </div>
        ${d.setup_hint && !hasMetrics ? `<div class="setup-hint">${esc(shortHint(d))}</div>` : ""}
      </div>`;
    }).join("");
  }

  function renderActivity() {
    const countEl = $("#activity-count");
    const listEl = $("#activity-list");
    const items = Array.isArray(state.activity) ? state.activity : [];
    if (countEl) countEl.textContent = String(items.length);
    if (!listEl) return;
    if (!items.length) {
      listEl.innerHTML = `<div class="empty-state">No recent activity.</div>`;
      return;
    }
    listEl.innerHTML = items.map((ev) => `<div class="activity-row">
      <div class="activity-top">
        <span class="badge badge-kind">${esc(pretty(ev.kind || "event"))}</span>
        <strong class="activity-title">${esc(ev.title || "")}</strong>
        <span class="activity-time">${esc(fmtDateTime(ev.ts))}</span>
      </div>
      <div class="activity-meta">
        <span>${esc([ev.device || "", ev.actor ? (String(ev.actor).includes("@") ? "Owner" : ev.actor) : ""].filter(Boolean).join(" · "))}</span>
      </div>
      ${ev.detail ? `<div class="activity-detail">${esc(String(ev.detail).startsWith("Would run: ") ? "Test only; no action was taken." : ev.detail)}</div>` : ""}
    </div>`).join("");
  }

  function renderAll() {
    renderTopbar();
    renderDevices();
    renderSidebar();
    renderAgents();
    renderActivity();
    if (state.activeTab === "botmap") renderBotMap();
  }

  function findDevice(id) {
    const devices = (state.deck && Array.isArray(state.deck.devices)) ? state.deck.devices : [];
    return devices.find((d) => d.id === id);
  }

  async function handleDeviceAction(deviceId, action) {
    const d = findDevice(deviceId);
    if (!d) return;

    if (action === "toggle-details") {
      if (state.expandedIds.has(deviceId)) state.expandedIds.delete(deviceId);
      else state.expandedIds.add(deviceId);
      renderDevices();
      return;
    }

    if (action === "toggle-controls") {
      state.controlsId = state.controlsId === deviceId ? null : deviceId;
      renderDevices();
      return;
    }

    if (action === "ollama_speedtest") {
      state.controlsId = null;
      renderDevices();
      const speedBtn = $("#btn-speedtest");
      if (speedBtn) speedBtn.click();
      return;
    }

    if (action === "copy_ip") {
      const ip = d.ip || d.lan_ip || (Array.isArray(d.tailscale_ips) ? d.tailscale_ips[0] : "");
      if (ip) copyText(ip, "IP");
      else toast("No IP available", "error");
      return;
    }

    if (action === "copy_dns") {
      const dns = d.dns_name || d.dns || (d.tailscale && d.tailscale.dns_name) || "";
      if (dns) copyText(dns, "DNS");
      else toast("No DNS name available", "error");
      return;
    }

    if (action === "ping") {
      try {
        const res = await apiPost("/api/device-action", { device_id: deviceId, action: "ping" });
        if (res.latency_ms != null) {
          state.inlineLatency[deviceId] = res.latency_ms;
          renderDevices();
          toast(`Ping ${deviceDisplayName(d)}: ${fmtLatency(res.latency_ms)}`, "success");
        } else {
          toast(res.message || `Pinged ${deviceDisplayName(d)}`, "success");
        }
      } catch (err) {
        toast(`Ping failed: ${err.message}`, "error");
      }
      return;
    }

    if (action === "favorite") {
      try {
        await apiPost("/api/device-prefs", { device_id: deviceId, favorite: !d.favorite });
        d.favorite = !d.favorite;
        renderDevices();
        toast(d.favorite ? "Added to favorites" : "Removed from favorites", "success");
      } catch (err) {
        toast(`Failed to update favorite: ${err.message}`, "error");
      }
      return;
    }

    if (action === "hide") {
      try {
        await apiPost("/api/device-prefs", { device_id: deviceId, hidden: !d.hidden });
        d.hidden = !d.hidden;
        renderDevices();
        toast(d.hidden ? "Device hidden" : "Device unhidden", "success");
      } catch (err) {
        toast(`Failed to update visibility: ${err.message}`, "error");
      }
      return;
    }

    if (action === "rename") {
      const { confirmed, extraEl } = await openConfirmModal({
        title: `Rename ${deviceDisplayName(d)}`,
        body: "Leave blank to use the original name.",
        okText: "Save",
        extraHtml: `<input type="text" id="rename-input" class="modal-input" value="${esc(d.custom_name || "")}" placeholder="${esc(d.name || "")}" />`,
        onOpen: (el) => {
          const inp = $("#rename-input", el);
          if (inp) {
            inp.focus();
            inp.select();
          }
        }
      });
      if (!confirmed) return;
      const customName = ($("#rename-input", extraEl)?.value || "").trim();
      try {
        await apiPost("/api/device-prefs", { device_id: deviceId, custom_name: customName });
        d.custom_name = customName;
        renderDevices();
        toast("Device renamed", "success");
      } catch (err) {
        toast(`Rename failed: ${err.message}`, "error");
      }
      return;
    }

    if (action === "ollama_unload") {
      const loaded = (state.deck && state.deck.ollama && Array.isArray(state.deck.ollama.loaded_models))
        ? state.deck.ollama.loaded_models.map((m) => (typeof m === "string" ? m : m.name || m.model)).filter(Boolean)
        : [];
      const extraHtml = loaded.length
        ? `<select id="unload-model-select" class="modal-input">${loaded.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join("")}</select>`
        : `<input type="text" id="unload-model-select" class="modal-input" placeholder="Model name" />`;
      const { confirmed, extraEl } = await openConfirmModal({
        title: "Unload Ollama Model",
        body: `Unload model from VRAM on ${deviceDisplayName(d)}?`,
        okText: "Unload",
        extraHtml
      });
      if (!confirmed) return;
      const model = ($("#unload-model-select", extraEl)?.value || "").trim();
      if (!model) {
        toast("Choose a model to unload", "error");
        return;
      }
      try {
        await apiPost("/api/device-action", {
          device_id: deviceId,
          action: "ollama_unload",
          model,
          confirmed: true,
          confirm_action: "ollama_unload"
        });
        toast("Model unloaded", "success");
        pollCore();
      } catch (err) {
        toast(`Unload failed: ${err.message}`, "error");
      }
      return;
    }

    if (action === "lock" || action === "sleep" || action === "restart") {
      if (!state.auth.is_owner) {
        toast("Only the owner can use this control.", "error");
        return;
      }
      const label = action.charAt(0).toUpperCase() + action.slice(1);
      const { confirmed } = await openConfirmModal({
        title: `${label} ${deviceDisplayName(d)}?`,
        body: {
          lock: "Lock " + deviceDisplayName(d) + " now? You will need to sign in again.",
          sleep: "Put " + deviceDisplayName(d) + " to sleep? This dashboard will be unavailable until it wakes.",
          restart: "Restart " + deviceDisplayName(d) + " in 15 seconds? Save any open work first."
        }[action],
        okText: label,
        danger: true
      });
      if (!confirmed) return;
      try {
        const res = await apiPost("/api/device-action", {
          device_id: deviceId,
          action,
          confirmed: true,
          confirm_action: action
        });
        toast(res.message || `${label} command sent`, "success");
        pollCore();
      } catch (err) {
        toast(`${label} failed: ${err.message}`, "error");
      }
    }
  }

  async function pollCore() {
    try {
      const [auth, deck, history, activity] = await Promise.all([
        apiGet("/api/auth").catch(() => state.auth),
        apiGet("/api/state"),
        apiGet("/api/history").catch(() => state.history),
        apiGet("/api/activity").catch(() => state.activity)
      ]);
      state.auth = auth || state.auth;
      state.deck = deck;
      state.history = history || { devices: {}, peers: {} };
      state.activity = Array.isArray(activity) ? activity : [];
      renderAll();
    } catch (err) {
      toast(`Refresh error: ${err.message}`, "error");
    }
  }

  async function fetchBotMap(force = false) {
    const now = Date.now();
    if (!force && state.botmap && now - state.lastBotmapFetch < BOTMAP_POLL_MS - 1000) return;
    try {
      state.botmap = await apiGet("/api/bot-map");
      state.lastBotmapFetch = Date.now();
      renderBotMap();
    } catch (err) {
      if (state.activeTab === "botmap") toast(`Bot Map error: ${err.message}`, "error");
    }
  }

  function switchTab(tab) {
    state.activeTab = tab;
    state.controlsId = null;
    $$(".tab-btn").forEach((btn) => btn.classList.toggle("active", btn.dataset.tab === tab));
    $$(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.id === `tab-${tab}`));

    if (tab === "botmap") {
      renderBotMap();
      fetchBotMap(true);
    } else if (tab === "map" && !state.mapLoaded) {
      const frame = $("#network-map-frame");
      if (frame) {
        frame.src = "/network-map?theme=" + encodeURIComponent(state.theme || "sunset");
        state.mapLoaded = true;
      }
    }
  }

  function bindEvents() {
    $$(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    const filterInput = $("#device-filter");
    if (filterInput) {
      filterInput.addEventListener("input", (e) => {
        state.deviceFilter = e.target.value;
        renderDevices();
      });
    }

    const groupFilters = $("#group-filters");
    if (groupFilters) {
      groupFilters.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-group]");
        if (!btn) return;
        state.groupFilter = btn.dataset.group;
        $$("[data-group]", groupFilters).forEach((b) => b.classList.toggle("active", b === btn));
        renderDevices();
      });
    }

    const hiddenBtn = $("#btn-show-hidden");
    if (hiddenBtn) {
      hiddenBtn.addEventListener("click", () => {
        state.showHidden = !state.showHidden;
        renderDevices();
      });
    }

    const refreshBtn = $("#btn-refresh");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", () => {
        pollCore();
        if (state.activeTab === "botmap") fetchBotMap(true);
      });
    }

    const deviceSections = $("#device-sections");
    if (deviceSections) {
      deviceSections.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-action][data-device-id]");
        if (!btn || btn.disabled) return;
        handleDeviceAction(btn.dataset.deviceId, btn.dataset.action);
      });
    }

    const modelSelect = $("#ollama-model-select");
    if (modelSelect) {
      modelSelect.addEventListener("change", (e) => {
        state.selectedOllamaModel = e.target.value;
      });
    }

    const sidebarUnload = $("#btn-ollama-unload");
    if (sidebarUnload) {
      sidebarUnload.addEventListener("click", async () => {
        const ol = (state.deck && state.deck.ollama) || {};
        const loaded = Array.isArray(ol.loaded_models)
          ? ol.loaded_models.map((m) => (typeof m === "string" ? m : m.name || m.model)).filter(Boolean)
          : [];
        const model = loaded[0] || state.selectedOllamaModel || "";
        const { confirmed } = await openConfirmModal({
          title: "Unload Ollama Model",
          body: `Unload ${model || "loaded model"} from VRAM?`,
          okText: "Unload"
        });
        if (!confirmed) return;
        try {
          await apiPost("/api/device-action", {
            device_id: ol.device_id || (findDevice(String(ol.host || "").toLowerCase()) || {}).id || "ollama",
            action: "ollama_unload",
            model,
            confirmed: true,
            confirm_action: "ollama_unload"
          });
          toast("Model unloaded", "success");
          pollCore();
        } catch (err) {
          toast(`Unload failed: ${err.message}`, "error");
        }
      });
    }

    const speedBtn = $("#btn-speedtest");
    if (speedBtn) {
      speedBtn.addEventListener("click", async () => {
        const model = state.selectedOllamaModel;
        if (!model) return;
        const { confirmed } = await openConfirmModal({
          title: "Run Ollama Speed Test",
          body: `Run a generation speed test using "${model}"? This will load the model into memory.`,
          okText: "Run Test"
        });
        if (!confirmed) return;
        const resEl = $("#speedtest-result");
        if (resEl) resEl.textContent = "Running speed test...";
        speedBtn.disabled = true;
        try {
          const res = await apiPost("/api/speedtest", { model, confirmed: true });
          const tps = res.tokens_per_sec != null ? Number(res.tokens_per_sec).toFixed(1) + " tok/s" : res.decode_tps != null ? Number(res.decode_tps).toFixed(1) + " tok/s" : (res.summary || "Done");
          if (resEl) resEl.textContent = `${model}: ${tps}`;
          toast(`Speed test: ${tps}`, "success");
        } catch (err) {
          if (resEl) resEl.textContent = `Error: ${err.message}`;
          toast(`Speed test failed: ${err.message}`, "error");
        } finally {
          speedBtn.disabled = false;
        }
      });
    }

    const themeSel = $("#theme-select");
    if (themeSel) {
      themeSel.addEventListener("change", (e) => applyTheme(e.target.value, true));
    }

    const bmSearch = $("#botmap-search");
    if (bmSearch) {
      bmSearch.addEventListener("input", (e) => {
        state.botmapSearch = e.target.value;
        renderBotMap();
      });
    }

    const bmFilters = $("#botmap-div-filters");
    if (bmFilters) {
      bmFilters.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-bm-div]");
        if (!btn) return;
        state.botmapDiv = btn.dataset.bmDiv;
        renderBotMap();
      });
    }

    const bmStatus = $("#botmap-status-filter");
    if (bmStatus) {
      bmStatus.addEventListener("change", (e) => {
        state.botmapStatus = e.target.value;
        renderBotMap();
      });
    }

    const bmSort = $("#botmap-sort");
    if (bmSort) {
      bmSort.addEventListener("change", (e) => {
        state.botmapSort = e.target.value;
        renderBotMap();
      });
    }

    const bmTab = $("#tab-botmap");
    if (bmTab) {
      bmTab.addEventListener("input", (e) => {
        const ta = e.target.closest("[data-bm-draft]");
        if (!ta) return;
        state.botmapDrafts[ta.dataset.bmDraft] = ta.value;
      });

      bmTab.addEventListener("click", (e) => {
        const viewBtn = e.target.closest("[data-bm-view]");
        if (viewBtn) { state.botmapView = viewBtn.dataset.bmView; renderBotMap(); return; }
        const kpiBtn = e.target.closest("[data-bm-kpi]");
        if (kpiBtn) {
          const act = kpiBtn.dataset.bmKpi;
          if (act === "needs") state.botmapView = "needs";
          else if (act === "handoffs") state.botmapView = "handoffs";
          else {
            state.botmapView = "roster";
            if (act === "all") { state.botmapStatus = "all"; state.botmapSort = "default"; state.botmapDiv = "all"; }
            else if (act === "active") state.botmapStatus = "active";
            else if (act === "completion") state.botmapSort = "completion";
            else if (act === "open_tasks") state.botmapSort = "open_tasks";
          }
          renderBotMap();
          return;
        }
        const hFilterBtn = e.target.closest("[data-bm-hfilter]");
        if (hFilterBtn) { state.botmapHandoffFilter = hFilterBtn.dataset.bmHfilter; renderBotMap(); return; }
        if (e.target.closest("[data-bm-close-inspector]")) { state.selectedBotSlug = null; renderBotMap(); return; }
        const toggleEd = e.target.closest("[data-bm-toggle-editor]");
        if (toggleEd) {
          const key = toggleEd.dataset.bmToggleEditor;
          if (state.botmapOpenEditors.has(key)) state.botmapOpenEditors.delete(key); else state.botmapOpenEditors.add(key);
          renderBotMap();
          return;
        }
        const togglePrompt = e.target.closest("[data-bm-toggle-prompt]");
        if (togglePrompt) {
          const slug = togglePrompt.dataset.bmTogglePrompt;
          if (state.botmapPromptExpanded.has(slug)) state.botmapPromptExpanded.delete(slug); else state.botmapPromptExpanded.add(slug);
          renderBotMap();
          return;
        }
        const copySys = e.target.closest("[data-bm-copy-system]");
        if (copySys) {
          const bot = findBotBySlug(copySys.dataset.bmCopySystem);
          if (bot && bot.prompt_text) executeBotControl({ action: "copy_prompt", botSlug: bot.slug, targetKind: "prompt", targetLabel: "Full system prompt", promptText: bot.prompt_text });
          return;
        }
        const copyVault = e.target.closest("[data-bm-copy-vault]");
        if (copyVault) {
          executeBotControl({ action: "copy_link", botSlug: copyVault.dataset.botSlug, targetKind: "link", targetLabel: copyVault.dataset.targetLabel || "Link", vaultPath: copyVault.dataset.bmCopyVault });
          return;
        }
        const openDirect = e.target.closest("[data-bm-open-direct]");
        if (openDirect) {
          executeBotControl({ action: "open_bot", botSlug: openDirect.dataset.bmOpenDirect, targetKind: "bot", targetLabel: "Direct open" });
          return;
        }
        const actBtn = e.target.closest("[data-bm-act]");
        if (actBtn) {
          const eKey = actBtn.dataset.editorKey;
          executeBotControl({ action: actBtn.dataset.bmAct, botSlug: actBtn.dataset.botSlug, targetKind: actBtn.dataset.targetKind, targetLabel: actBtn.dataset.targetLabel, promptText: state.botmapDrafts[eKey] || "" });
          return;
        }
        const selEl = e.target.closest("[data-bm-select]");
        if (selEl) {
          const slug = selEl.dataset.bmSelect;
          state.selectedBotSlug = (state.selectedBotSlug === slug && selEl.classList.contains("bot-row-clickable") && !e.target.closest(".bot-inspect-btn")) ? null : slug;
          renderBotMap();
          const insp = $("#botmap-inspector");
          if (insp && !insp.classList.contains("hidden")) insp.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
      });

      bmTab.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          const row = e.target.closest(".bot-row-clickable");
          if (row && e.target === row) { e.preventDefault(); state.selectedBotSlug = row.dataset.bmSelect; renderBotMap(); }
        }
      });
    }

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && state.controlsId && $("#confirm-modal").classList.contains("hidden")) {
        state.controlsId = null;
        renderDevices();
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        pollCore();
        if (state.activeTab === "botmap") fetchBotMap(false);
      }
    });
  }

  function startPolling() {
    state.pollTimer = setInterval(() => {
      if (!document.hidden) pollCore();
    }, POLL_MS);

    state.botmapTimer = setInterval(() => {
      if (!document.hidden) fetchBotMap(true);
    }, BOTMAP_POLL_MS);
  }

  function init() {
    applyTheme(getSavedTheme(), false);
    bindEvents();
    pollCore();
    fetchBotMap(true);
    startPolling();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
