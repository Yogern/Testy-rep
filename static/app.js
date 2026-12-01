/* VoxGlass v2 Frontend — Custom Glass Dropdown (No Autofocus), One-Link Static Builder, Per-Tab URLs, Live SSE */
(() => {
  "use strict";

  const STORAGE_KEY = "voxglass_state_v2";
  const VALID_VIEWS = new Set(["studio", "api", "admin", "account"]);
  const VALID_ADMIN_TABS = new Set(["overview", "engines", "routes", "keys", "settings", "users", "security"]);

  const DEFAULT_STATE = {
    view: "studio",
    adminTab: "overview",
    islandExpanded: false,
    workspaceCollapsed: false,
    advancedOpen: false,
    scrollByView: { studio: 0, api: 0, admin: 0, account: 0 },
    text: "",
    engine: "edge",
    voice: "ru-RU-SvetlanaNeural",
    langFilter: "all",
    voiceSearch: "",
    speed: 1.0,
    pitch: 0.0,
    volume: 1.0,
    format: "mp3",
    sampleRate: "",
    speakerId: 0,
    noiseScale: 0.667,
    noiseWScale: 0.8,
    ssml: false,
    builderRoute: "__standard__",
    builderApiKey: "",
    builderApiPass: "",
    builderDownload: false,
    history: [],
  };

  let state = loadState();
  let authInfo = null;
  let csrfToken = "";
  let enginesData = [];
  let voicesData = [];
  let routesData = [];
  let currentAudioUrl = null;
  let audioCtx = null;
  let analyser = null;
  let waveRaf = null;
  let scrollSaveTimer = null;
  let sseSource = null;
  let countdownTimer = null;

  const $ = (id) => document.getElementById(id);
  const qsa = (sel) => Array.from(document.querySelectorAll(sel));

  function loadState() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY) || localStorage.getItem("voxglass_state_v1");
      if (!raw) return structuredClone(DEFAULT_STATE);
      const parsed = JSON.parse(raw);
      return {
        ...structuredClone(DEFAULT_STATE),
        ...parsed,
        scrollByView: { ...DEFAULT_STATE.scrollByView, ...(parsed.scrollByView || {}) },
        history: Array.isArray(parsed.history) ? parsed.history.slice(0, 20) : [],
      };
    } catch {
      return structuredClone(DEFAULT_STATE);
    }
  }

  function saveState() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch {}
  }

  function toast(msg, type = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    $("toast-container").appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      setTimeout(() => el.remove(), 260);
    }, 3600);
  }

  /* Reliable 1-click Copy (works on both HTTPS and plain HTTP IP on Wispbyte!) */
  async function copyText(text, label = "Скопировано") {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        toast(label);
        return true;
      }
    } catch {}
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      ta.style.pointerEvents = "none";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast(label);
      return true;
    } catch {
      toast("Не удалось скопировать", "err");
      return false;
    }
  }

  function getCookie(name) {
    const m = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
    return m ? decodeURIComponent(m[1]) : "";
  }

  async function apiFetch(url, opts = {}) {
    const headers = { ...(opts.headers || {}) };
    const method = (opts.method || "GET").toUpperCase();
    if (method !== "GET" && method !== "HEAD") {
      headers["X-CSRF-Token"] = csrfToken || getCookie("voxglass_csrf");
    }
    if (opts.json !== undefined) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.json);
      delete opts.json;
    }
    const res = await fetch(url, { credentials: "same-origin", ...opts, headers });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        detail = j.detail || detail;
      } catch {}
      throw new Error(detail);
    }
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) return res.json();
    return res;
  }

  function setIslandStatus(label, mode = "ok") {
    $("island-label").textContent = label;
    const dot = $("island-status-dot");
    dot.className = "island-dot" + (mode === "busy" ? " busy" : mode === "error" ? " error" : "");
  }

  /* ========================================================================
     Per-Tab Direct URL Routing (History API)
     ======================================================================== */
  function parseUrlRoute() {
    const p = location.pathname.replace(/\/+$/, "") || "/";
    if (p === "/" || p === "/studio") return { view: "studio", adminTab: state.adminTab };
    if (p === "/api") return { view: "api", adminTab: state.adminTab };
    if (p === "/account") return { view: "account", adminTab: state.adminTab };
    if (p === "/admin") return { view: "admin", adminTab: state.adminTab || "overview" };
    if (p.startsWith("/admin/")) {
      const sub = p.slice(7);
      return { view: "admin", adminTab: VALID_ADMIN_TABS.has(sub) ? sub : "overview" };
    }
    return null;
  }

  function pushUrlFor(view, adminTab) {
    const target = view === "admin" ? `/admin/${adminTab || "overview"}` : `/${view}`;
    if (location.pathname !== target) {
      try {
        history.pushState({ view, adminTab }, "", target);
      } catch {}
    }
  }

  /* ========================================================================
     Real-Time SSE Live Updates (Zero-Polling, ~0% CPU!)
     ======================================================================== */
  function connectLiveEvents() {
    if (sseSource) {
      try { sseSource.close(); } catch {}
    }
    try {
      sseSource = new EventSource("/events/stream");
      const refreshIfAdmin = (tabMatch) => {
        if (state.view === "admin" && (!tabMatch || state.adminTab === tabMatch)) {
          loadAdminTab(state.adminTab, true);
        }
      };
      sseSource.addEventListener("settings_updated", async () => {
        await refreshAuthStatus();
        refreshIfAdmin("settings");
        if (state.view === "api") renderApiBuilder();
      });
      sseSource.addEventListener("engines_updated", async () => {
        await loadStudioData();
        refreshIfAdmin("engines");
        refreshIfAdmin("overview");
      });
      sseSource.addEventListener("routes_updated", async () => {
        await loadRoutesForBuilder();
        refreshIfAdmin("routes");
        if (state.view === "api") renderApiBuilder();
      });
      sseSource.addEventListener("keys_updated", () => refreshIfAdmin("keys"));
      sseSource.addEventListener("users_updated", () => refreshIfAdmin("users"));
      sseSource.addEventListener("security_updated", () => refreshIfAdmin("security"));
      sseSource.addEventListener("stats_updated", () => refreshIfAdmin("overview"));
    } catch {}
  }

  /* ========================================================================
     Dynamic Island & Specular Pointer Tracking
     ======================================================================== */
  function syncIslandUI() {
    $("dynamic-island").dataset.expanded = state.islandExpanded ? "true" : "false";
    document.body.classList.toggle("workspace-collapsed", !!state.workspaceCollapsed);
    $("collapse-workspace-btn").textContent = state.workspaceCollapsed ? "Развернуть интерфейс" : "Свернуть в остров";
    $("island-engine-badge").textContent = (state.engine || "edge").toUpperCase();
  }

  function setupPointerSpecular() {
    let rafPending = false;
    document.addEventListener("pointermove", (e) => {
      if (rafPending) return;
      rafPending = true;
      requestAnimationFrame(() => {
        rafPending = false;
        const card = e.target.closest?.(".glass-card");
        if (!card) return;
        const r = card.getBoundingClientRect();
        card.style.setProperty("--mx", `${e.clientX - r.left}px`);
        card.style.setProperty("--my", `${e.clientY - r.top}px`);
      });
    }, { passive: true });
  }

  /* ========================================================================
     View Switching & Exact-Pixel Scroll Persistence
     ======================================================================== */
  function saveCurrentScroll() {
    state.scrollByView[state.view] = Math.round(window.scrollY || 0);
    saveState();
  }

  function restoreScrollFor(viewName) {
    const y = Number(state.scrollByView?.[viewName] || 0);
    requestAnimationFrame(() => {
      window.scrollTo({ top: y, left: 0, behavior: "auto" });
    });
  }

  function switchView(viewName, { skipSaveOld = false, pushHistory = true } = {}) {
    if (!VALID_VIEWS.has(viewName)) viewName = "studio";
    if (!skipSaveOld) saveCurrentScroll();
    if (viewName === "admin" && !authInfo?.authenticated) {
      viewName = "account";
    }
    state.view = viewName;
    if (state.workspaceCollapsed) {
      state.workspaceCollapsed = false;
      syncIslandUI();
    }
    saveState();
    if (pushHistory) pushUrlFor(viewName, state.adminTab);

    const gateActive = !authInfo || (authInfo.web_access_mode !== "public" && !authInfo.authenticated);
    $("auth-gate").hidden = !gateActive;
    $("dynamic-island").hidden = gateActive;
    $("mobile-dock").hidden = gateActive;

    qsa(".view-section").forEach((sec) => {
      sec.hidden = gateActive || sec.dataset.view !== viewName;
    });
    qsa(".island-nav-btn, .dock-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === viewName);
    });

    if (!gateActive) {
      if (viewName === "api") {
        loadRoutesForBuilder().then(renderApiBuilder);
      }
      if (viewName === "admin") loadAdminTab(state.adminTab, false);
      if (viewName === "account") renderAccountView();
      restoreScrollFor(viewName);
    }
  }

  /* ========================================================================
     Custom Liquid Glass Searchable Voice Dropdown (STRICTLY NO AUTOFOCUS!)
     ======================================================================== */
  function setDropdownOpen(isOpen) {
    const dd = $("voice-dropdown");
    dd.dataset.open = isOpen ? "true" : "false";
    $("voice-dropdown-trigger").setAttribute("aria-expanded", isOpen ? "true" : "false");
    // IMPORTANT: Never call $("voice-search").focus() here! Keeps mobile UX clean.
  }

  function renderVoiceDropdown() {
    const list = $("voice-dropdown-list");
    const q = (state.voiceSearch || "").toLowerCase();
    const lang = state.langFilter || "all";
    const filtered = voicesData.filter((v) => {
      if (lang !== "all" && !(v.language || "").toLowerCase().startsWith(lang)) return false;
      if (q && !`${v.id} ${v.name} ${v.language} ${v.gender}`.toLowerCase().includes(q)) return false;
      return true;
    });

    $("voice-count").textContent = String(filtered.length);
    if (!filtered.some((v) => v.id === state.voice) && filtered.length) {
      state.voice = filtered[0].id;
      saveState();
    }

    const activeVoice = voicesData.find((v) => v.id === state.voice) || filtered[0];
    if (activeVoice) {
      $("voice-selected-name").textContent = activeVoice.name;
      $("voice-selected-meta").textContent = `${(activeVoice.engine || state.engine).toUpperCase()} · ${activeVoice.language} · ${activeVoice.gender}${activeVoice.installed ? "" : " · требуется загрузка"}`;
    } else {
      $("voice-selected-name").textContent = "Нет подходящих голосов";
      $("voice-selected-meta").textContent = "Измените фильтр поиска";
    }

    list.innerHTML = "";
    const frag = document.createDocumentFragment();
    const capped = filtered.slice(0, 120);
    capped.forEach((v) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "vdd-item" + (v.id === state.voice ? " active" : "");
      btn.innerHTML = `
        <div class="vdd-item-left">
          <span class="vdd-item-name"></span>
          <span class="vdd-item-id"></span>
        </div>
        <div class="vdd-badges">
          <span class="vdd-badge">${v.language}</span>
          ${v.installed ? "" : `<span class="vdd-badge dl">⬇ Скачать</span>`}
        </div>
      `;
      btn.querySelector(".vdd-item-name").textContent = v.name;
      btn.querySelector(".vdd-item-id").textContent = v.id;
      btn.onclick = () => {
        state.voice = v.id;
        saveState();
        renderVoiceDropdown();
        setDropdownOpen(false);
        if (state.view === "api") renderApiBuilder();
      };
      frag.appendChild(btn);
    });
    if (filtered.length > 120) {
      const more = document.createElement("div");
      more.className = "muted";
      more.style.padding = "8px 10px";
      more.textContent = `Показано 120 из ${filtered.length} голосов — уточните поиск.`;
      frag.appendChild(more);
    }
    list.appendChild(frag);
  }

  /* ========================================================================
     Studio Controls Hydration
     ======================================================================== */
  function hydrateStudioControls() {
    $("tts-text").value = state.text || "";
    $("char-counter").textContent = `${(state.text || "").length} символов`;
    $("voice-search").value = state.voiceSearch || "";
    $("speed-num").value = Number(state.speed).toFixed(2);
    $("speed-range").value = Math.min(4, Math.max(0.01, Number(state.speed)));
    $("pitch-num").value = state.pitch;
    $("pitch-range").value = state.pitch;
    $("volume-num").value = Number(state.volume).toFixed(2);
    $("volume-range").value = state.volume;
    $("sample-rate-select").value = state.sampleRate || "";
    $("speaker-id-num").value = state.speakerId || 0;
    $("noise-scale-num").value = state.noiseScale;
    $("noise-w-num").value = state.noiseWScale;
    $("ssml-check").checked = !!state.ssml;
    $("advanced-details").open = !!state.advancedOpen;
    $("builder-api-key").value = state.builderApiKey || "";
    $("builder-api-pass").value = state.builderApiPass || "";
    $("builder-download-flag").checked = !!state.builderDownload;

    qsa("#format-pills button").forEach((b) => b.classList.toggle("active", b.dataset.fmt === state.format));
    qsa("#lang-chips button").forEach((b) => b.classList.toggle("active", b.dataset.lang === state.langFilter));
    renderHistory();
    syncIslandUI();
  }

  function renderEnginePills() {
    const wrap = $("studio-engine-pills");
    wrap.innerHTML = "";
    const list = enginesData.length
      ? enginesData
      : [
          { id: "edge", name: "Edge TTS", installed: true },
          { id: "piper", name: "Piper1-GPL", installed: false },
          { id: "silero", name: "Silero ONNX", installed: false },
          { id: "sherpa", name: "Sherpa-ONNX", installed: false },
        ];
    list.forEach((eng) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "engine-pill" + (eng.id === state.engine ? " active" : "");
      btn.innerHTML = `<span class="dot ${eng.installed ? "" : "off"}"></span>${eng.id.toUpperCase()}`;
      btn.title = eng.name;
      btn.onclick = async () => {
        state.engine = eng.id;
        saveState();
        renderEnginePills();
        syncIslandUI();
        await loadVoicesForEngine(eng.id);
      };
      wrap.appendChild(btn);
    });
  }

  async function loadStudioData() {
    try {
      const res = await apiFetch("/internal/engines");
      enginesData = res.engines || [];
      if (!enginesData.some((e) => e.id === state.engine)) {
        state.engine = res.default_engine || "edge";
      }
      renderEnginePills();
      await loadVoicesForEngine(state.engine);
    } catch {
      renderEnginePills();
    }
  }

  async function loadVoicesForEngine(engineId) {
    try {
      const res = await apiFetch(`/internal/voices?engine=${encodeURIComponent(engineId)}`);
      voicesData = res.voices || [];
      renderVoiceDropdown();
    } catch {
      voicesData = [];
      renderVoiceDropdown();
    }
  }

  async function synthesizeNow() {
    const text = $("tts-text").value.trim();
    if (!text) return toast("Введите текст для озвучки", "err");

    const btn = $("btn-synthesize");
    btn.disabled = true;
    $("synth-spinner").hidden = false;
    $("btn-synth-text").textContent = "Синтез...";
    setIslandStatus("Синтез речи...", "busy");
    $("island-wave").classList.add("active");

    try {
      const payload = {
        text,
        engine: state.engine,
        voice: state.voice,
        speed: Math.min(10, Math.max(0.01, Number(state.speed) || 1.0)),
        pitch: Math.min(24, Math.max(-24, Number(state.pitch) || 0)),
        volume: Math.min(3, Math.max(0, Number(state.volume) || 1)),
        format: state.format || "mp3",
        sample_rate: state.sampleRate ? Number(state.sampleRate) : null,
        noise_scale: Number(state.noiseScale) || 0.667,
        noise_w_scale: Number(state.noiseWScale) || 0.8,
        ssml: !!state.ssml,
        speaker_id: Number(state.speakerId) || 0,
      };
      const res = await apiFetch("/internal/synthesize", { method: "POST", json: payload });
      const blob = await res.blob();
      const ms = res.headers.get("X-VoxGlass-Time-Ms") || "—";
      const cacheTag = res.headers.get("X-VoxGlass-Cache") === "HIT" ? " · КЭШ ⚡" : "";

      if (currentAudioUrl) URL.revokeObjectURL(currentAudioUrl);
      currentAudioUrl = URL.createObjectURL(blob);

      const audio = $("audio-el");
      audio.src = currentAudioUrl;
      $("player-card").hidden = false;
      $("island-play-btn").hidden = false;
      $("player-meta-title").textContent = `${payload.engine.toUpperCase()} · ${payload.voice} · ${payload.speed}x · ${ms} мс${cacheTag}`;
      const dl = $("player-download");
      dl.href = currentAudioUrl;
      dl.download = `voxglass_${payload.engine}.${payload.format}`;

      state.history.unshift({
        text: text.slice(0, 140),
        engine: payload.engine,
        voice: payload.voice,
        speed: payload.speed,
        pitch: payload.pitch,
        format: payload.format,
        ts: Date.now(),
      });
      state.history = state.history.slice(0, 16);
      saveState();
      renderHistory();

      await audio.play().catch(() => {});
      setIslandStatus(`Готово (${ms} мс)${cacheTag}`, "ok");
    } catch (err) {
      toast(err.message, "err");
      setIslandStatus("Ошибка синтеза", "error");
      $("island-wave").classList.remove("active");
    } finally {
      btn.disabled = false;
      $("synth-spinner").hidden = true;
      $("btn-synth-text").textContent = "Синтезировать речь";
    }
  }

  function renderHistory() {
    const list = $("history-list");
    if (!state.history.length) {
      list.innerHTML = `<div class="muted">История пуста — синтезированные тексты сохраняются локально.</div>`;
      return;
    }
    list.innerHTML = "";
    state.history.forEach((h) => {
      const item = document.createElement("div");
      item.className = "history-item";
      item.innerHTML = `
        <div class="history-item-text"></div>
        <div class="history-item-meta">${h.engine.toUpperCase()} · ${h.voice} · ${h.speed}x · ${h.format.toUpperCase()}</div>
      `;
      item.querySelector(".history-item-text").textContent = h.text;
      item.onclick = () => {
        state.text = h.text;
        state.engine = h.engine;
        state.voice = h.voice;
        state.speed = h.speed;
        state.pitch = h.pitch || 0;
        state.format = h.format || "mp3";
        saveState();
        hydrateStudioControls();
        renderEnginePills();
        loadVoicesForEngine(state.engine);
        toast("Параметры восстановлены из истории");
      };
      list.appendChild(item);
    });
  }

  /* ========================================================================
     One-Link Static-Site Builder & Discovery API Catalog
     ======================================================================== */
  async function loadRoutesForBuilder() {
    if (!authInfo?.authenticated) {
      routesData = [];
      return;
    }
    try {
      const res = await apiFetch("/admin/api/routes");
      routesData = res.routes || [];
    } catch {
      routesData = [];
    }
  }

  function buildOneLinkUrl() {
    const prefix = authInfo?.api_prefix || "/api/v1";
    const selPath = state.builderRoute === "__standard__" ? `${prefix}/tts` : state.builderRoute;
    const qs = new URLSearchParams();
    qs.set("text", (state.text || "Привет из VoxGlass!").slice(0, 200));
    qs.set("engine", state.engine || "edge");
    qs.set("voice", state.voice || "ru-RU-SvetlanaNeural");
    if (Number(state.speed) !== 1) qs.set("speed", String(state.speed));
    if (Number(state.pitch) !== 0) qs.set("pitch", String(state.pitch));
    if (Number(state.volume) !== 1) qs.set("volume", String(state.volume));
    qs.set("format", state.format || "mp3");
    if (state.builderDownload) qs.set("download", "1");
    if (state.builderApiKey.trim()) {
      const k = state.builderApiPass ? `${state.builderApiKey.trim()}:${state.builderApiPass}` : state.builderApiKey.trim();
      qs.set("key", k);
    } else if (state.builderApiPass) {
      qs.set("password", state.builderApiPass);
    }
    return `${location.origin}${selPath}?${qs.toString()}`;
  }

  function renderApiBuilder() {
    const prefix = authInfo?.api_prefix || "/api/v1";
    $("api-prefix-badge").textContent = prefix;

    const sel = $("builder-route-select");
    sel.innerHTML = "";
    const stdOpt = document.createElement("option");
    stdOpt.value = "__standard__";
    stdOpt.textContent = `Стандартный API (${prefix}/tts)`;
    sel.appendChild(stdOpt);
    routesData.forEach((r) => {
      const opt = document.createElement("option");
      opt.value = r.path;
      opt.textContent = `${r.name} (${r.path} · защита: ${r.auth_mode})`;
      sel.appendChild(opt);
    });
    if (Array.from(sel.options).some((o) => o.value === state.builderRoute)) {
      sel.value = state.builderRoute;
    } else {
      state.builderRoute = "__standard__";
      sel.value = "__standard__";
    }

    const oneUrl = buildOneLinkUrl();
    $("api-onelink-preview").textContent = oneUrl;

    const staticCode = `<!-- 1. Вставьте аудиоплеер прямо на статический сайт -->\n<audio controls src="${oneUrl}"></audio>\n\n<!-- 2. Или озвучка по клику кнопки из JavaScript -->\n<button onclick="new Audio('${oneUrl.replace(/'/g, "\\'")}').play()">Озвучить</button>`;
    $("api-static-preview").textContent = staticCode;

    const authHdr = state.builderApiKey.trim()
      ? ` \\\n  -H "Authorization: Bearer ${state.builderApiKey.trim()}${state.builderApiPass ? ":" + state.builderApiPass : ""}"`
      : "";
    $("api-curl-preview").textContent = `curl -L "${oneUrl}"${authHdr} --output speech.${state.format}`;

    $("api-py-preview").textContent = `import httpx\n\nr = httpx.get("${oneUrl}")\nopen("speech.${state.format}", "wb").write(r.content)`;

    // Render Discovery API endpoints
    const discList = $("discovery-endpoints-list");
    const endpoints = [
      ["Полная информация о TTS и лимитах", `${location.origin}${prefix}/info`],
      ["Все голоса (фильтры: ?engine=, ?lang=ru, ?search=)", `${location.origin}${prefix}/voices`],
      ["Только русские голоса", `${location.origin}${prefix}/voices?lang=ru`],
      ["Список всех языков и число голосов", `${location.origin}${prefix}/languages`],
      ["Статус 4 TTS-движков и моделей", `${location.origin}${prefix}/engines`],
    ];
    discList.innerHTML = "";
    endpoints.forEach(([title, url]) => {
      const row = document.createElement("div");
      row.className = "list-row";
      row.innerHTML = `
        <div class="list-row-main">
          <div class="list-row-title">${title}</div>
          <div class="list-row-sub"><code>${url}</code></div>
        </div>
        <div class="list-row-actions">
          <a class="mini-pill" href="${url}" target="_blank" rel="noopener">Открыть</a>
          <button type="button" class="mini-pill">Копировать</button>
        </div>
      `;
      row.querySelector("button").onclick = () => copyText(url, "Ссылка API скопирована");
      discList.appendChild(row);
    });
  }

  /* ========================================================================
     Audio Player & Visualizer
     ======================================================================== */
  function setupAudioVisualizer() {
    const audio = $("audio-el");
    const canvas = $("waveform-canvas");
    const ctx = canvas.getContext("2d");

    function drawIdle() {
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      const mid = canvas.height / 2;
      ctx.strokeStyle = "rgba(110, 231, 255, 0.35)";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(0, mid);
      ctx.lineTo(canvas.width, mid);
      ctx.stroke();
    }
    drawIdle();

    function ensureAnalyser() {
      if (audioCtx) return;
      try {
        const AC = window.AudioContext || window.webkitAudioContext;
        audioCtx = new AC();
        const src = audioCtx.createMediaElementSource(audio);
        analyser = audioCtx.createAnalyser();
        analyser.fftSize = 128;
        src.connect(analyser);
        analyser.connect(audioCtx.destination);
      } catch {}
    }

    function renderFrame() {
      if (audio.paused) { cancelAnimationFrame(waveRaf); return; }
      waveRaf = requestAnimationFrame(renderFrame);
      if (!analyser) return;
      const data = new Uint8Array(analyser.frequencyBinCount);
      analyser.getByteFrequencyData(data);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      const barW = canvas.width / data.length;
      for (let i = 0; i < data.length; i++) {
        const h = Math.max(4, (data[i] / 255) * (canvas.height - 8));
        ctx.fillStyle = `rgba(110, 231, 255, ${0.35 + (data[i] / 255) * 0.6})`;
        ctx.fillRect(i * barW + 1, (canvas.height - h) / 2, Math.max(2, barW - 3), h);
      }
    }

    const syncPlay = () => {
      const playing = !audio.paused;
      $("player-play-btn").textContent = playing ? "❚❚" : "▶";
      $("island-play-btn").textContent = playing ? "❚❚" : "▶";
      $("island-wave").classList.toggle("active", playing);
      if (playing) {
        ensureAnalyser();
        if (audioCtx?.state === "suspended") audioCtx.resume();
        renderFrame();
      }
    };

    audio.addEventListener("play", syncPlay);
    audio.addEventListener("pause", syncPlay);
    audio.addEventListener("ended", syncPlay);
    audio.addEventListener("timeupdate", () => {
      if (audio.duration) {
        $("player-seek").value = String((audio.currentTime / audio.duration) * 100);
        const s = Math.floor(audio.currentTime);
        $("player-time").textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
      }
    });

    const togglePlay = () => (audio.paused ? audio.play().catch(() => {}) : audio.pause());
    $("player-play-btn").onclick = togglePlay;
    $("island-play-btn").onclick = (e) => { e.stopPropagation(); togglePlay(); };
    $("player-seek").oninput = (e) => {
      if (audio.duration) audio.currentTime = (Number(e.target.value) / 100) * audio.duration;
    };
  }

  /* ========================================================================
     Auth & Live Countdown Ticker
     ======================================================================== */
  function updateIslandTimersDisplay() {
    if (!authInfo) return;
    const timers = [];
    if (authInfo.web_remaining_sec != null && authInfo.web_remaining_sec > 0) timers.push(`Web: ${Math.ceil(authInfo.web_remaining_sec)}с`);
    if (authInfo.api_remaining_sec != null && authInfo.api_remaining_sec > 0) timers.push(`API: ${Math.ceil(authInfo.api_remaining_sec)}с`);
    if (!authInfo.api_enabled) timers.push("API OFF");
    $("island-timers").textContent = timers.join(" · ") || `Доступ: ${authInfo.web_access_mode === "public" ? "Публичный" : "По логину"}`;
  }

  async function refreshAuthStatus() {
    authInfo = await apiFetch("/auth/status");
    csrfToken = authInfo.user?.csrf_token || getCookie("voxglass_csrf") || "";
    const title = authInfo.site_title || "VoxGlass TTS";
    document.title = title;
    $("gate-site-title").textContent = title;
    $("studio-site-title").textContent = title;
    $("no-superadmin-alert").hidden = !!authInfo.has_superadmin;

    const isAuthed = !!authInfo.authenticated;
    $("island-admin-nav").hidden = !isAuthed;
    $("dock-admin-btn").hidden = !isAuthed;
    $("island-account-nav").textContent = isAuthed ? authInfo.user.username : "Вход";
    updateIslandTimersDisplay();

    clearInterval(countdownTimer);
    if (authInfo.web_remaining_sec != null || authInfo.api_remaining_sec != null) {
      countdownTimer = setInterval(() => {
        if (authInfo.web_remaining_sec != null) authInfo.web_remaining_sec = Math.max(0, authInfo.web_remaining_sec - 1);
        if (authInfo.api_remaining_sec != null) authInfo.api_remaining_sec = Math.max(0, authInfo.api_remaining_sec - 1);
        updateIslandTimersDisplay();
      }, 1000);
    }
  }

  async function handleLoginSubmit(userVal, passVal, totpVal, totpWrapEl) {
    try {
      const res = await apiFetch("/auth/login", {
        method: "POST",
        json: { username: userVal, password: passVal, totp_code: totpVal },
      });
      if (res.status === "2fa_required") {
        totpWrapEl.hidden = false;
        toast(res.message);
        return;
      }
      toast("Вход выполнен");
      await refreshAuthStatus();
      await loadStudioData();
      connectLiveEvents();
      switchView(state.view || "studio", { skipSaveOld: true });
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function renderAccountView() {
    const authed = !!authInfo?.authenticated;
    $("account-logged-out").hidden = authed;
    $("account-logged-in").hidden = !authed;
    if (!authed) return;

    $("acc-username").textContent = authInfo.user.username;
    $("acc-role-info").textContent = `Роль: ${authInfo.user.role.toUpperCase()} · Права: ${
      authInfo.user.role === "superadmin" ? "ВСЕ" : (authInfo.user.permissions || []).join(", ") || "нет"
    }`;
    $("tfa-status-text").textContent = authInfo.user.totp_enabled ? "Включена (Google Authenticator)" : "Выключена";
    $("btn-setup-2fa").hidden = !!authInfo.user.totp_enabled;
    $("btn-disable-2fa").hidden = !authInfo.user.totp_enabled;

    try {
      const sres = await apiFetch("/auth/sessions");
      const wrap = $("sessions-list");
      wrap.innerHTML = "";
      (sres.sessions || []).forEach((s) => {
        const div = document.createElement("div");
        div.className = "list-row";
        div.innerHTML = `
          <div class="list-row-main">
            <div class="list-row-title">${s.ip_address} ${s.is_current ? "(текущая)" : ""}</div>
            <div class="list-row-sub">${s.user_agent || "Unknown UA"}</div>
          </div>
        `;
        wrap.appendChild(div);
      });
    } catch {}
  }

  /* ========================================================================
     Admin Panel Loaders (All 7 Tabs + Direct URLs /admin/<tab>)
     ======================================================================== */
  async function loadAdminTab(tabName, silent = false) {
    if (!VALID_ADMIN_TABS.has(tabName)) tabName = "overview";
    state.adminTab = tabName;
    saveState();
    if (!silent && state.view === "admin") pushUrlFor("admin", tabName);

    qsa(".admin-tab").forEach((b) => b.classList.toggle("active", b.dataset.atab === tabName));
    qsa(".admin-pane").forEach((p) => (p.hidden = p.dataset.apane !== tabName));

    try {
      if (tabName === "overview") await loadAdminOverview();
      else if (tabName === "engines") await loadAdminEngines();
      else if (tabName === "routes") await loadAdminRoutes();
      else if (tabName === "keys") await loadAdminKeys();
      else if (tabName === "settings") await loadAdminSettings();
      else if (tabName === "users") await loadAdminUsers();
      else if (tabName === "security") await loadAdminSecurity();
    } catch (err) {
      if (!silent) toast(err.message, "err");
    }
  }

  async function loadAdminOverview() {
    const st = await apiFetch("/admin/api/stats");
    const ac = st.audio_cache || {};
    const cpuColor = st.cpu_percent > 12 ? "color:var(--danger)" : "color:var(--success)";
    const tiles = [
      ["CPU (лимит Wispbyte 15%)", `<span style="${cpuColor}">${st.cpu_percent}%</span>`],
      ["RAM процесса", `${st.ram_rss_mb} МБ`],
      ["Кэш аудио (Hit Rate)", `${ac.hit_rate_pct || 0}% (${ac.disk_mb || 0} МБ)`],
      ["Свободно на диске", `${st.disk_free_mb} МБ`],
      ["API статус", st.api_enabled ? (st.api_remaining_sec ? `ON (${Math.ceil(st.api_remaining_sec)}с)` : "ON") : "OFF"],
      ["Ключи / Ссылки", `${st.api_keys_count} / ${st.custom_routes_count}`],
    ];
    $("admin-stats-grid").innerHTML = tiles
      .map(([l, v]) => `<div class="stat-tile"><div class="stat-label">${l}</div><div class="stat-val">${v}</div></div>`)
      .join("");
    $("ram-models-list").textContent = st.loaded_ram_models?.length
      ? `В ОЗУ загружены модели: ${st.loaded_ram_models.join(", ")}`
      : "В ОЗУ сейчас нет загруженных ONNX-моделей (0 МБ).";
  }

  async function loadAdminEngines() {
    const res = await apiFetch("/admin/api/engines");
    const wrap = $("engines-admin-list");
    wrap.innerHTML = "";
    (res.engines || []).forEach((e) => {
      const card = document.createElement("div");
      card.className = "engine-card";
      card.innerHTML = `
        <div class="card-head" style="margin-bottom:0">
          <div>
            <strong>${e.name}</strong>
            <div class="list-row-sub">${e.description}</div>
          </div>
          <span class="badge-pill">${e.installed ? "Установлен" : "Не установлен"}</span>
        </div>
        <div class="list-row-sub">Диск: ${e.disk_mb} МБ (оценка: ${e.approx_disk_mb}) · <a href="${e.repo_url}" target="_blank" style="color:var(--accent)">GitHub</a></div>
        <div class="row-gap">
          <button type="button" class="mini-pill eng-install">${e.installed ? "Переустановить" : "Установить пакет"}</button>
          ${e.installed ? `<button type="button" class="mini-pill eng-uninstall">Удалить полностью</button>` : ""}
        </div>
        <div class="models-box"></div>
      `;
      card.querySelector(".eng-install").onclick = async () => {
        const isReinstall = !!e.installed;
        toast(`${isReinstall ? "Переустановка" : "Установка"} ${e.id}...`);
        try {
          const r = await apiFetch(`/admin/api/engines/${e.id}/install?reinstall=${isReinstall ? "true" : "false"}`, { method: "POST" });
          toast(r.message || "Готово");
          await loadAdminEngines();
          await loadStudioData();
        } catch (err) {
          toast(err.message, "err");
        }
      };
      const unBtn = card.querySelector(".eng-uninstall");
      if (unBtn) {
        unBtn.onclick = async () => {
          if (!confirm(`Полностью удалить пакет и все модели ${e.name}?`)) return;
          try {
            const r = await apiFetch(`/admin/api/engines/${e.id}/uninstall`, { method: "POST" });
            toast(r.message);
            await loadAdminEngines();
            await loadStudioData();
          } catch (err) {
            toast(err.message, "err");
          }
        };
      }
      const mbox = card.querySelector(".models-box");
      (e.models || []).forEach((m) => {
        const mr = document.createElement("div");
        mr.className = "model-row";
        mr.innerHTML = `<span>${m.name} (${m.size_mb} МБ)</span>`;
        const act = document.createElement("button");
        act.type = "button";
        act.className = "mini-pill";
        act.textContent = m.installed ? "Удалить" : "Скачать";
        act.onclick = async () => {
          toast(m.installed ? `Удаление ${m.id}...` : `Загрузка модели ${m.id}...`);
          try {
            const ep = m.installed ? "remove" : "download";
            const r = await apiFetch(`/admin/api/engines/${e.id}/models/${ep}`, {
              method: "POST",
              json: { model_id: m.id },
            });
            toast(r.message);
            await loadAdminEngines();
            await loadStudioData();
          } catch (err) {
            toast(err.message, "err");
          }
        };
        mr.appendChild(act);
        mbox.appendChild(mr);
      });
      wrap.appendChild(card);
    });
  }

  async function loadAdminRoutes() {
    const res = await apiFetch("/admin/api/routes");
    routesData = res.routes || [];
    const wrap = $("routes-list");
    wrap.innerHTML = "";
    routesData.forEach((r) => {
      const row = document.createElement("div");
      row.className = "list-row";
      const fullUrl = `${location.origin}${r.path}?text=${encodeURIComponent("Привет из VoxGlass!")}`;
      row.innerHTML = `
        <div class="list-row-main">
          <div class="list-row-title">${r.name} — <code>${r.path}</code> ${r.enabled ? "" : "(OFF)"}</div>
          <div class="list-row-sub">Защита: ${r.auth_mode} · ${r.default_engine}:${r.default_voice} · ${r.default_speed}x · ${r.default_format} · Хитов: ${r.total_requests}</div>
        </div>
        <div class="list-row-actions">
          <button type="button" class="mini-pill r-copy">Копировать URL</button>
          <button type="button" class="mini-pill r-edit">Редактировать</button>
          <button type="button" class="mini-pill r-del">Удалить</button>
        </div>
      `;
      row.querySelector(".r-copy").onclick = () => copyText(fullUrl, "Ссылка маршрута скопирована");
      row.querySelector(".r-edit").onclick = () => {
        $("route-edit-id").value = r.id;
        $("route-name").value = r.name;
        $("route-path").value = r.path;
        $("route-auth-mode").value = r.auth_mode;
        $("route-password").value = "";
        $("route-engine").value = r.default_engine;
        $("route-voice").value = r.default_voice;
        $("route-speed").value = r.default_speed;
        $("route-pitch").value = r.default_pitch;
        $("route-format").value = r.default_format;
        $("route-rpm").value = r.rate_limit_rpm;
        $("route-overrides").checked = !!r.allow_overrides;
        $("route-enabled").checked = !!r.enabled;
        $("route-submit-btn").textContent = "Сохранить изменения";
        $("route-cancel-btn").hidden = false;
      };
      row.querySelector(".r-del").onclick = async () => {
        if (!confirm(`Удалить ссылку ${r.path}?`)) return;
        await apiFetch(`/admin/api/routes/${r.id}`, { method: "DELETE" });
        toast("Маршрут удалён");
        loadAdminRoutes();
      };
      wrap.appendChild(row);
    });
  }

  async function loadAdminKeys() {
    const res = await apiFetch("/admin/api/keys");
    const wrap = $("keys-list");
    wrap.innerHTML = "";
    (res.keys || []).forEach((k) => {
      const row = document.createElement("div");
      row.className = "list-row";
      row.innerHTML = `
        <div class="list-row-main">
          <div class="list-row-title">${k.name} — <code>${k.key_prefix}</code> ${k.is_active ? "" : "(OFF)"}</div>
          <div class="list-row-sub">Пароль: ${k.has_password ? "ДА" : "нет"} · RPM: ${k.rate_limit_rpm} · Движки: ${(k.allowed_engines || []).join(",")} · Запросов: ${k.total_requests}</div>
        </div>
        <div class="list-row-actions">
          <button type="button" class="mini-pill k-toggle">${k.is_active ? "Выключить" : "Включить"}</button>
          <button type="button" class="mini-pill k-del">Удалить</button>
        </div>
      `;
      row.querySelector(".k-toggle").onclick = async () => {
        await apiFetch(`/admin/api/keys/${k.id}`, { method: "PUT", json: { is_active: !k.is_active } });
        loadAdminKeys();
      };
      row.querySelector(".k-del").onclick = async () => {
        if (!confirm(`Удалить API ключ ${k.name}?`)) return;
        await apiFetch(`/admin/api/keys/${k.id}`, { method: "DELETE" });
        toast("API ключ удалён");
        loadAdminKeys();
      };
      wrap.appendChild(row);
    });
  }

  async function loadAdminSettings() {
    const res = await apiFetch("/admin/api/settings");
    const form = $("settings-form");
    Object.entries(res.settings || {}).forEach(([k, v]) => {
      const el = form.elements.namedItem(k);
      if (el) el.value = v;
    });
  }

  async function loadAdminUsers() {
    const [st, ures] = await Promise.all([apiFetch("/admin/api/stats"), apiFetch("/admin/api/users")]);
    const pbox = $("new-admin-perms");
    if (!pbox.children.length) {
      (st.all_permissions || []).forEach((p) => {
        const lbl = document.createElement("label");
        lbl.className = "check-row";
        lbl.innerHTML = `<input type="checkbox" value="${p}" ${p === "tts.use" ? "checked" : ""}/><span>${p}</span>`;
        pbox.appendChild(lbl);
      });
    }
    const wrap = $("users-list");
    wrap.innerHTML = "";
    (ures.users || []).forEach((u) => {
      const row = document.createElement("div");
      row.className = "list-row";
      row.innerHTML = `
        <div class="list-row-main">
          <div class="list-row-title">${u.username} <span class="badge-pill">${u.role}</span> ${u.is_active ? "" : "(OFF)"}</div>
          <div class="list-row-sub">2FA: ${u.totp_enabled ? "ON" : "OFF"} · Права: ${u.role === "superadmin" ? "ALL (Console Only)" : (u.permissions || []).join(", ") || "нет"}</div>
        </div>
        <div class="list-row-actions">
          ${u.role !== "superadmin" ? `<button type="button" class="mini-pill u-toggle">${u.is_active ? "Отключить" : "Включить"}</button><button type="button" class="mini-pill u-del">Удалить</button>` : ""}
        </div>
      `;
      if (u.role !== "superadmin") {
        row.querySelector(".u-toggle").onclick = async () => {
          await apiFetch(`/admin/api/users/${u.id}`, { method: "PUT", json: { is_active: !u.is_active } });
          loadAdminUsers();
        };
        row.querySelector(".u-del").onclick = async () => {
          if (!confirm(`Удалить админа ${u.username}?`)) return;
          await apiFetch(`/admin/api/users/${u.id}`, { method: "DELETE" });
          toast("Админ удалён");
          loadAdminUsers();
        };
      }
      wrap.appendChild(row);
    });
  }

  async function loadAdminSecurity() {
    const [bansRes, auditRes] = await Promise.all([apiFetch("/admin/api/bans"), apiFetch("/admin/api/audit?limit=50")]);
    const bwrap = $("bans-list");
    bwrap.innerHTML = (bansRes.bans || []).length ? "" : `<div class="muted">Заблокированных IP нет.</div>`;
    (bansRes.bans || []).forEach((b) => {
      const row = document.createElement("div");
      row.className = "list-row";
      row.innerHTML = `
        <div class="list-row-main"><div class="list-row-title">${b.ip}</div><div class="list-row-sub">${b.reason || "—"} · by ${b.banned_by}</div></div>
        <button type="button" class="mini-pill">Разбанить</button>
      `;
      row.querySelector("button").onclick = async () => {
        await apiFetch(`/admin/api/bans/${encodeURIComponent(b.ip)}`, { method: "DELETE" });
        toast("IP разблокирован");
        loadAdminSecurity();
      };
      bwrap.appendChild(row);
    });

    const awrap = $("audit-list");
    awrap.innerHTML = "";
    (auditRes.logs || []).forEach((l) => {
      const row = document.createElement("div");
      row.className = "list-row";
      const dt = new Date(l.ts * 1000).toLocaleString("ru-RU");
      row.innerHTML = `
        <div class="list-row-main">
          <div class="list-row-title">${l.actor} → ${l.action} ${l.target ? `(${l.target})` : ""}</div>
          <div class="list-row-sub">${dt} · IP: ${l.ip_address || "console"} · Статус: ${l.status}</div>
        </div>
      `;
      awrap.appendChild(row);
    });
  }

  /* ========================================================================
     Event Wiring
     ======================================================================== */
  function bindEvents() {
    $("island-toggle-area").onclick = () => {
      state.islandExpanded = !state.islandExpanded;
      saveState();
      syncIslandUI();
    };
    $("collapse-workspace-btn").onclick = () => {
      state.workspaceCollapsed = !state.workspaceCollapsed;
      if (state.workspaceCollapsed) state.islandExpanded = false;
      saveState();
      syncIslandUI();
    };

    qsa(".island-nav-btn, .dock-btn").forEach((b) => {
      b.onclick = () => {
        state.islandExpanded = false;
        syncIslandUI();
        switchView(b.dataset.view);
      };
    });

    window.addEventListener("popstate", () => {
      const parsed = parseUrlRoute();
      if (parsed) {
        state.adminTab = parsed.adminTab;
        switchView(parsed.view, { pushHistory: false });
      }
    });

    window.addEventListener("scroll", () => {
      clearTimeout(scrollSaveTimer);
      scrollSaveTimer = setTimeout(saveCurrentScroll, 120);
    }, { passive: true });
    window.addEventListener("pagehide", saveCurrentScroll);
    window.addEventListener("beforeunload", saveCurrentScroll);

    // Custom Voice Dropdown open/close (NO autofocus!)
    $("voice-dropdown-trigger").onclick = (e) => {
      e.stopPropagation();
      const isOpen = $("voice-dropdown").dataset.open === "true";
      setDropdownOpen(!isOpen);
    };
    document.addEventListener("click", (e) => {
      if (!e.target.closest?.("#voice-dropdown")) setDropdownOpen(false);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") setDropdownOpen(false);
    });

    // Studio Inputs
    $("tts-text").oninput = (e) => {
      state.text = e.target.value;
      $("char-counter").textContent = `${state.text.length} символов`;
      saveState();
    };
    $("btn-sample-ru").onclick = () => {
      state.text = "Привет! Это VoxGlass — нейронная студия с живым жидким стеклом и мгновенным синтезом речи.";
      hydrateStudioControls();
      saveState();
    };
    $("btn-sample-en").onclick = () => {
      state.text = "Welcome to VoxGlass. Ultra-fast neural text-to-speech with liquid glass refraction and full acoustic control.";
      hydrateStudioControls();
      saveState();
    };
    $("btn-copy-quick-link").onclick = () => copyText(buildOneLinkUrl(), "Готовая TTS ссылка скопирована!");
    $("btn-clear-text").onclick = () => { state.text = ""; hydrateStudioControls(); saveState(); };

    $("voice-search").oninput = (e) => {
      state.voiceSearch = e.target.value;
      saveState();
      renderVoiceDropdown();
    };
    qsa("#lang-chips button").forEach((b) => {
      b.onclick = () => {
        state.langFilter = b.dataset.lang;
        saveState();
        qsa("#lang-chips button").forEach((x) => x.classList.toggle("active", x === b));
        renderVoiceDropdown();
      };
    });

    const setSpeed = (val) => {
      const v = Math.min(10, Math.max(0.01, parseFloat(val) || 1.0));
      state.speed = Number(v.toFixed(2));
      $("speed-num").value = state.speed.toFixed(2);
      $("speed-range").value = Math.min(4, state.speed);
      saveState();
    };
    $("speed-range").oninput = (e) => setSpeed(e.target.value);
    $("speed-num").onchange = (e) => setSpeed(e.target.value);
    qsa("#speed-presets button").forEach((b) => (b.onclick = () => setSpeed(b.dataset.speed)));

    const setPitch = (val) => {
      const v = Math.min(24, Math.max(-24, parseFloat(val) || 0));
      state.pitch = v;
      $("pitch-num").value = v;
      $("pitch-range").value = v;
      saveState();
    };
    $("pitch-range").oninput = (e) => setPitch(e.target.value);
    $("pitch-num").onchange = (e) => setPitch(e.target.value);

    const setVol = (val) => {
      const v = Math.min(3, Math.max(0, parseFloat(val) || 1));
      state.volume = Number(v.toFixed(2));
      $("volume-num").value = state.volume.toFixed(2);
      $("volume-range").value = state.volume;
      saveState();
    };
    $("volume-range").oninput = (e) => setVol(e.target.value);
    $("volume-num").onchange = (e) => setVol(e.target.value);

    qsa("#format-pills button").forEach((b) => {
      b.onclick = () => {
        state.format = b.dataset.fmt;
        saveState();
        qsa("#format-pills button").forEach((x) => x.classList.toggle("active", x === b));
      };
    });

    $("sample-rate-select").onchange = (e) => { state.sampleRate = e.target.value; saveState(); };
    $("speaker-id-num").onchange = (e) => { state.speakerId = Number(e.target.value) || 0; saveState(); };
    $("noise-scale-num").onchange = (e) => { state.noiseScale = Number(e.target.value) || 0.667; saveState(); };
    $("noise-w-num").onchange = (e) => { state.noiseWScale = Number(e.target.value) || 0.8; saveState(); };
    $("ssml-check").onchange = (e) => { state.ssml = e.target.checked; saveState(); };
    $("advanced-details").ontoggle = (e) => { state.advancedOpen = e.target.open; saveState(); };

    $("btn-reset-params").onclick = () => {
      state.speed = 1.0; state.pitch = 0; state.volume = 1.0; state.format = "mp3";
      state.sampleRate = ""; state.speakerId = 0; state.noiseScale = 0.667; state.noiseWScale = 0.8; state.ssml = false;
      saveState();
      hydrateStudioControls();
      toast("Параметры голоса сброшены");
    };
    $("btn-clear-history").onclick = () => { state.history = []; saveState(); renderHistory(); };
    $("btn-synthesize").onclick = synthesizeNow;

    // One-Link Builder Events
    $("builder-route-select").onchange = (e) => { state.builderRoute = e.target.value; saveState(); renderApiBuilder(); };
    $("builder-api-key").oninput = (e) => { state.builderApiKey = e.target.value; saveState(); renderApiBuilder(); };
    $("builder-api-pass").oninput = (e) => { state.builderApiPass = e.target.value; saveState(); renderApiBuilder(); };
    $("builder-download-flag").onchange = (e) => { state.builderDownload = e.target.checked; saveState(); renderApiBuilder(); };
    $("btn-copy-onelink").onclick = () => copyText($("api-onelink-preview").textContent, "Готовая ссылка скопирована!");
    $("btn-open-onelink").onclick = () => window.open($("api-onelink-preview").textContent, "_blank", "noopener");
    $("btn-copy-static").onclick = () => copyText($("api-static-preview").textContent, "HTML/JS для статического сайта скопирован");
    $("btn-copy-curl").onclick = () => copyText($("api-curl-preview").textContent, "cURL скопирован");
    $("btn-copy-py").onclick = () => copyText($("api-py-preview").textContent, "Python код скопирован");

    // Auth Forms
    $("login-form").onsubmit = (e) => {
      e.preventDefault();
      handleLoginSubmit($("login-username").value, $("login-password").value, $("login-totp").value, $("login-totp-wrap"));
    };
    $("account-login-form").onsubmit = (e) => {
      e.preventDefault();
      handleLoginSubmit($("acc-login-user").value, $("acc-login-pass").value, $("acc-login-totp").value, $("acc-totp-wrap"));
    };
    $("btn-logout").onclick = async () => {
      await apiFetch("/auth/logout", { method: "POST" });
      if (sseSource) { try { sseSource.close(); } catch {} sseSource = null; }
      toast("Вы вышли из системы");
      await refreshAuthStatus();
      switchView("studio", { skipSaveOld: true });
    };

    // 2FA & Sessions
    $("btn-setup-2fa").onclick = async () => {
      const r = await apiFetch("/auth/2fa/setup", { method: "POST" });
      $("tfa-secret-code").textContent = r.secret;
      $("tfa-recovery-codes").textContent = (r.recovery_codes || []).join("\n");
      $("tfa-setup-box").hidden = false;
    };
    $("btn-confirm-2fa").onclick = async () => {
      try {
        await apiFetch("/auth/2fa/enable", { method: "POST", json: { code: $("tfa-confirm-code").value } });
        $("tfa-setup-box").hidden = true;
        toast("2FA успешно включена!");
        await refreshAuthStatus();
        renderAccountView();
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btn-disable-2fa").onclick = async () => {
      const password = prompt("Введите текущий пароль:");
      const code = prompt("Введите 6-значный код 2FA:");
      if (!password || !code) return;
      try {
        await apiFetch("/auth/2fa/disable", { method: "POST", json: { password, code } });
        toast("2FA отключена");
        await refreshAuthStatus();
        renderAccountView();
      } catch (err) {
        toast(err.message, "err");
      }
    };
    $("btn-revoke-others").onclick = async () => {
      const r = await apiFetch("/auth/sessions/revoke-others", { method: "POST" });
      toast(`Завершено сессий: ${r.revoked}`);
      renderAccountView();
    };

    // Admin Tabs & Buttons
    qsa(".admin-tab").forEach((b) => (b.onclick = () => loadAdminTab(b.dataset.atab)));
    $("btn-unload-ram").onclick = async () => {
      const r = await apiFetch("/admin/api/engines/unload-ram", { method: "POST" });
      toast(`Выгружено моделей из ОЗУ: ${r.evicted}`);
      loadAdminOverview();
    };
    $("btn-clear-audio-cache").onclick = async () => {
      const r = await apiFetch("/admin/api/cache/clear", { method: "POST" });
      toast(`Очищено записей кэша аудио: ${r.removed}`);
      loadAdminOverview();
    };
    $("btn-refresh-engines").onclick = loadAdminEngines;
    $("btn-refresh-audit").onclick = loadAdminSecurity;

    // Route CRUD Form
    $("route-cancel-btn").onclick = () => {
      $("route-form").reset();
      $("route-edit-id").value = "";
      $("route-submit-btn").textContent = "Создать ссылку";
      $("route-cancel-btn").hidden = true;
    };
    $("route-form").onsubmit = async (e) => {
      e.preventDefault();
      const editId = $("route-edit-id").value;
      const payload = {
        name: $("route-name").value,
        path: $("route-path").value,
        auth_mode: $("route-auth-mode").value,
        password: $("route-password").value || null,
        default_engine: $("route-engine").value,
        default_voice: $("route-voice").value,
        default_speed: Number($("route-speed").value) || 1.0,
        default_pitch: Number($("route-pitch").value) || 0.0,
        default_format: $("route-format").value,
        rate_limit_rpm: Number($("route-rpm").value) || 60,
        allow_overrides: $("route-overrides").checked,
        enabled: $("route-enabled").checked,
      };
      try {
        if (editId) {
          await apiFetch(`/admin/api/routes/${editId}`, { method: "PUT", json: payload });
          toast("Ссылка обновлена");
        } else {
          await apiFetch("/admin/api/routes", { method: "POST", json: payload });
          toast("Кастомная ссылка создана");
        }
        $("route-cancel-btn").click();
        loadAdminRoutes();
      } catch (err) {
        toast(err.message, "err");
      }
    };

    // API Key Create Form (auto-offers 1-click copy & inserts into One-Link Builder!)
    $("key-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const res = await apiFetch("/admin/api/keys", {
          method: "POST",
          json: {
            name: $("key-name").value,
            password: $("key-password").value || null,
            rate_limit_rpm: Number($("key-rpm").value) || 0,
            daily_char_limit: Number($("key-daily").value) || 0,
            allowed_engines: $("key-engines").value.split(",").map((s) => s.trim()).filter(Boolean),
            ip_allowlist: $("key-ips").value.split(",").map((s) => s.trim()).filter(Boolean),
          },
        });
        const box = $("new-key-reveal");
        box.hidden = false;
        box.innerHTML = `<strong>Новый API ключ (сохраните сейчас!):</strong><br><code>${res.plaintext_key}</code> <button type="button" class="mini-pill" id="btn-copy-new-key" style="margin-top:8px">Скопировать и подставить в конструктор</button>`;
        $("btn-copy-new-key").onclick = () => {
          state.builderApiKey = res.plaintext_key;
          saveState();
          $("builder-api-key").value = res.plaintext_key;
          copyText(res.plaintext_key, "API ключ скопирован и подставлен в конструктор!");
        };
        $("key-form").reset();
        $("key-engines").value = "*";
        loadAdminKeys();
      } catch (err) {
        toast(err.message, "err");
      }
    };

    $("settings-form").onsubmit = async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const settings = {};
      fd.forEach((v, k) => (settings[k] = v));
      try {
        await apiFetch("/admin/api/settings", { method: "PUT", json: { settings } });
        toast("Настройки сохранены");
        await refreshAuthStatus();
      } catch (err) {
        toast(err.message, "err");
      }
    };

    $("admin-user-form").onsubmit = async (e) => {
      e.preventDefault();
      const perms = qsa("#new-admin-perms input:checked").map((i) => i.value);
      try {
        await apiFetch("/admin/api/users", {
          method: "POST",
          json: { username: $("new-admin-user").value, password: $("new-admin-pass").value, permissions: perms },
        });
        toast("Администратор создан");
        $("admin-user-form").reset();
        loadAdminUsers();
      } catch (err) {
        toast(err.message, "err");
      }
    };

    $("ban-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        await apiFetch("/admin/api/bans", {
          method: "POST",
          json: {
            ip: $("ban-ip").value,
            reason: $("ban-reason").value,
            duration_minutes: $("ban-minutes").value ? Number($("ban-minutes").value) : null,
          },
        });
        toast("IP заблокирован");
        $("ban-form").reset();
        loadAdminSecurity();
      } catch (err) {
        toast(err.message, "err");
      }
    };
  }

  /* ========================================================================
     Bootstrap
     ======================================================================== */
  async function init() {
    bindEvents();
    setupPointerSpecular();
    setupAudioVisualizer();
    hydrateStudioControls();

    const urlRoute = parseUrlRoute();
    if (urlRoute && location.pathname !== "/") {
      state.view = urlRoute.view;
      state.adminTab = urlRoute.adminTab;
    }

    try {
      await refreshAuthStatus();
      if (authInfo.authenticated || authInfo.web_access_mode === "public") {
        await loadStudioData();
        connectLiveEvents();
      }
      switchView(state.view || "studio", { skipSaveOld: true, pushHistory: false });
      setIslandStatus("Live · Готов", "ok");
    } catch (err) {
      $("auth-gate").hidden = false;
      setIslandStatus("Нет связи", "error");
      toast(err.message, "err");
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
