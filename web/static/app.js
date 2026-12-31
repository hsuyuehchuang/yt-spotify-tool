"use strict";

(() => {
  const SAFE_SPOTIFY_URL_RE = /^https:\/\/(open|play)\.spotify\.com\//i;
  const TERMINAL_STATUSES = new Set(["completed", "partial", "failed", "cancelled"]);
  const STORAGE_ACTIVE_JOB = "yt_tool_active_job_id";

  const PLATFORM_LABELS = {
    youtube: "YouTube",
    spotify: "Spotify",
    bandcamp: "Bandcamp",
    soundcloud: "SoundCloud",
    instagram: "Instagram",
  };

  const ACTION_META = {
    download: {
      title: "下載 MP3",
      desc: "直接將歌曲或播放清單下載為 MP3 至本機資料夾",
    },
    scrape_download: {
      title: "爬音樂卡片下載 MP3",
      desc: "解析 YouTube 音樂區塊並逐首下載對應音訊",
    },
    cards: {
      title: "爬音樂卡片 → Spotify",
      desc: "擷取 YouTube 影片自帶音樂卡片並比對 Spotify",
    },
    shazam: {
      title: "聲紋辨識 → Spotify",
      desc: "以 Shazam / ACRCloud 掃描長影片或 DJ Mix",
    },
  };

  const JOB_STATUS_META = {
    queued: { label: "排隊中", cls: "status-muted" },
    running: { label: "執行中", cls: "status-running" },
    completed: { label: "已完成", cls: "status-ok" },
    partial: { label: "部分完成", cls: "status-warn" },
    failed: { label: "已失敗", cls: "status-err" },
    cancelled: { label: "已取消", cls: "status-warn" },
  };

  const SONG_STATUS_META = {
    spotify: { label: "已加入", cls: "status-ok" },
    spotify_direct: { label: "已加入 (ACRCloud)", cls: "status-ok" },
    spotify_via_ytmusic: { label: "已加入 (YT Music)", cls: "status-ok" },
    spotify_via_soundcloud: { label: "已加入 (SoundCloud)", cls: "status-ok" },
    already_in_playlist: { label: "已在清單", cls: "status-ok" },
    already_exists: { label: "已在清單", cls: "status-ok" },
    recognized: { label: "僅辨識", cls: "status-running" },
    not_found: { label: "Spotify 無此曲", cls: "status-warn" },
    spotify_error: { label: "寫入失敗", cls: "status-err" },
  };

  const state = {
    auth: null,
    resolved: { url: "", platform: null, actions: [] },
    selectedAction: null,
    activeJobId: null,
    activeJobStatus: null,
    songs: [],
    logsCount: 0,
    logsCollapsed: true,
    folder: null,
    downloading: false,
    eventSource: null,
    lastEventId: 0,
    reconnectTimer: null,
    reconnectAttempts: 0,
  };

  const el = {
    authBadge: document.getElementById("authBadge"),
    authBadgeText: document.getElementById("authBadgeText"),
    loginBtn: document.getElementById("loginBtn"),
    logoutBtn: document.getElementById("logoutBtn"),
    toast: document.getElementById("toast"),

    resolveForm: document.getElementById("resolveForm"),
    urlInput: document.getElementById("urlInput"),
    resolveBtn: document.getElementById("resolveBtn"),
    clearUrlBtn: document.getElementById("clearUrlBtn"),
    platformBadge: document.getElementById("platformBadge"),
    resolveHint: document.getElementById("resolveHint"),

    actionSection: document.getElementById("actionSection"),
    actionGrid: document.getElementById("actionGrid"),
    serviceOptions: document.getElementById("serviceOptions"),
    playlistNameInput: document.getElementById("playlistNameInput"),
    optSpotify: document.getElementById("optSpotify"),
    optSpotifyDesc: document.getElementById("optSpotifyDesc"),
    optFine: document.getElementById("optFine"),
    optRefresh: document.getElementById("optRefresh"),
    optAcrcloud: document.getElementById("optAcrcloud"),
    optAcrcloudDesc: document.getElementById("optAcrcloudDesc"),
    startJobBtn: document.getElementById("startJobBtn"),
    startHint: document.getElementById("startHint"),

    jobSection: document.getElementById("jobSection"),
    jobStatusBadge: document.getElementById("jobStatusBadge"),
    sseStatusBadge: document.getElementById("sseStatusBadge"),
    cancelJobBtn: document.getElementById("cancelJobBtn"),
    jobMeta: document.getElementById("jobMeta"),
    progressBarWrap: document.getElementById("progressBarWrap"),
    progressFill: document.getElementById("progressFill"),
    metricPct: document.getElementById("metricPct"),
    metricHits: document.getElementById("metricHits"),
    metricEta: document.getElementById("metricEta"),
    jobErrorBox: document.getElementById("jobErrorBox"),
    playlistBanner: document.getElementById("playlistBanner"),
    playlistLink: document.getElementById("playlistLink"),

    songsSection: document.getElementById("songsSection"),
    songsCountBadge: document.getElementById("songsCountBadge"),
    exportTxtBtn: document.getElementById("exportTxtBtn"),
    exportCsvBtn: document.getElementById("exportCsvBtn"),
    songsBody: document.getElementById("songsBody"),
    songsEmpty: document.getElementById("songsEmpty"),

    logsSection: document.getElementById("logsSection"),
    logsCountBadge: document.getElementById("logsCountBadge"),
    autoScrollCheck: document.getElementById("autoScrollCheck"),
    toggleLogsBtn: document.getElementById("toggleLogsBtn"),
    logConsole: document.getElementById("logConsole"),

    historySection: document.getElementById("historySection"),
    refreshHistoryBtn: document.getElementById("refreshHistoryBtn"),
    historyList: document.getElementById("historyList"),
  };

  let toastTimer = null;

  function showToast(message, isError = false) {
    el.toast.textContent = message;
    el.toast.classList.toggle("toast-error", isError);
    el.toast.classList.remove("hidden");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.toast.classList.add("hidden");
    }, 5000);
  }

  function isSafeSpotifyUrl(url) {
    return typeof url === "string" && SAFE_SPOTIFY_URL_RE.test(url.trim());
  }

  function formatMmss(value) {
    if (typeof value === "number" && Number.isFinite(value) && value >= 0) {
      const total = Math.floor(value);
      const m = Math.floor(total / 60);
      const s = total % 60;
      return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
    }
    if (typeof value === "string" && value.trim()) {
      return value.trim();
    }
    return "--:--";
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
      ...options,
    });
    let data = null;
    try {
      data = await resp.json();
    } catch {
      data = null;
    }
    if (!resp.ok) {
      const detail = (data && data.detail) || `請求失敗 (${resp.status})`;
      const err = new Error(detail);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  async function refreshAuthStatus() {
    try {
      const data = await apiJson("/api/auth/status", { method: "GET" });
      state.auth = data;
      renderAuthStatus();
    } catch {
      state.auth = null;
      el.authBadge.className = "status-pill status-err";
      el.authBadgeText.textContent = "無法取得授權狀態";
    }
    if (state.resolved.platform === "spotify") renderPlatformAndActions();
  }

  function renderAuthStatus() {
    const { authenticated, configured, acrcloud_configured } = state.auth;
    if (authenticated) {
      el.authBadge.className = "status-pill status-ok";
      el.authBadgeText.textContent = "Spotify 已授權";
      el.loginBtn.classList.add("hidden");
      el.logoutBtn.classList.remove("hidden");
      el.optSpotify.disabled = false;
      el.optSpotify.checked = true;
      el.optSpotifyDesc.textContent = "自動比對曲目並加入播放清單";
    } else if (!configured) {
      el.authBadge.className = "status-pill status-warn";
      el.authBadgeText.textContent = "Spotify 未設定金鑰";
      el.loginBtn.classList.add("hidden");
      el.logoutBtn.classList.add("hidden");
      el.optSpotify.checked = false;
      el.optSpotify.disabled = true;
      el.optSpotifyDesc.textContent = "尚未設定 Spotify 用戶端金鑰，僅支援辨識匯出";
    } else {
      el.authBadge.className = "status-pill status-muted";
      el.authBadgeText.textContent = "Spotify 未登入";
      el.loginBtn.classList.remove("hidden");
      el.logoutBtn.classList.add("hidden");
      el.optSpotify.checked = false;
      el.optSpotify.disabled = true;
      el.optSpotifyDesc.textContent = "請先點擊右上角「登入 Spotify」授權，或關閉此項僅辨識";
    }

    if (acrcloud_configured) {
      el.optAcrcloudDesc.textContent = "已偵測到 ACRCloud 環境金鑰，Shazam 未命中時補辨識";
    } else {
      el.optAcrcloudDesc.textContent = "尚未設定 ACRCloud 環境變數（開啟後僅在有金鑰時生效）";
    }
  }

  function setResolveHint(text, isError = false) {
    el.resolveHint.textContent = text;
    el.resolveHint.classList.toggle("is-error", isError);
  }

  function renderPlatformAndActions() {
    const { platform, actions } = state.resolved;
    if (!platform || !Array.isArray(actions) || actions.length === 0) {
      el.platformBadge.classList.add("hidden");
      el.actionSection.classList.add("hidden");
      state.selectedAction = null;
      return;
    }

    const label = PLATFORM_LABELS[platform] || platform;
    el.platformBadge.textContent = label;
    el.platformBadge.className = `platform-pill platform-${platform}`;
    el.platformBadge.classList.remove("hidden");

    if (platform === "spotify" && !state.auth?.authenticated) {
      state.selectedAction = null;
      el.actionSection.classList.add("hidden");
      if (!state.auth) {
        setResolveHint("尚未確認 Spotify 授權狀態，請稍後重新整理。", true);
      } else if (!state.auth.configured) {
        setResolveHint("讀取 Spotify 播放清單前，請先在執行服務的專案 .env 設定 SPOTIFY_CLIENT_ID 和 SPOTIFY_CLIENT_SECRET，重啟服務後點「登入 Spotify」。", true);
      } else {
        setResolveHint("請先點右上角「登入 Spotify」授權讀取播放清單，回到網頁後再貼上網址。", true);
      }
      return;
    }
    setResolveHint(`已偵測平台：${label}，請選擇下方動作並開始執行。`);

    if (!state.selectedAction || !actions.includes(state.selectedAction)) {
      state.selectedAction = actions[0];
    }

    clearNode(el.actionGrid);
    actions.forEach((action) => {
      const meta = ACTION_META[action] || { title: action, desc: "" };
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "action-card";
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-checked", String(state.selectedAction === action));
      if (state.selectedAction === action) {
        btn.classList.add("selected");
      }

      const titleSpan = document.createElement("span");
      titleSpan.className = "action-card-title";
      titleSpan.textContent = meta.title;

      const descSpan = document.createElement("span");
      descSpan.className = "action-card-desc";
      descSpan.textContent = meta.desc;

      btn.appendChild(titleSpan);
      btn.appendChild(descSpan);
      btn.addEventListener("click", () => {
        state.selectedAction = action;
        renderPlatformAndActions();
      });
      el.actionGrid.appendChild(btn);
    });

    const isService = state.selectedAction === "cards" || state.selectedAction === "shazam";
    const isShazam = state.selectedAction === "shazam";

    document.getElementById("folderOptions").classList.toggle("hidden", isService);
    el.serviceOptions.classList.toggle("hidden", !isService);
    document.querySelectorAll(".shazam-only").forEach((node) => {
      node.classList.toggle("hidden", !isShazam);
    });

    el.startHint.textContent = isService
      ? el.optSpotify.checked
        ? "完成後會自動寫入 Spotify 播放清單並可匯出歌單"
        : "僅執行辨識與歌單匯出（不寫入 Spotify）"
      : "選擇的位置會套用到本頁後續下載";

    el.actionSection.classList.remove("hidden");
  }

  let resolution = 0;
  async function resolveCurrentUrl() {
    const request = ++resolution;
    const rawUrl = el.urlInput.value.trim();
    if (!rawUrl) {
      state.resolved = { url: "", platform: null, actions: [] };
      renderPlatformAndActions();
      setResolveHint("請貼上欲處理的音樂或影片網址。");
      return;
    }

    el.resolveBtn.disabled = true;
    try {
      const data = await apiJson("/api/resolve", {
        method: "POST",
        body: JSON.stringify({ url: rawUrl }),
      });
      if (request !== resolution) return;
      state.resolved = {
        url: data.url || rawUrl,
        platform: data.platform,
        actions: Array.isArray(data.actions) ? data.actions : [],
      };
      if (!data.platform) {
        setResolveHint("無法辨識此網址平台（支援 YouTube / Spotify / Bandcamp / SoundCloud / Instagram）。", true);
      }
      renderPlatformAndActions();
    } catch (err) {
      if (request !== resolution) return;
      state.resolved = { url: "", platform: null, actions: [] };
      renderPlatformAndActions();
      setResolveHint(err.message || "網址驗證失敗", true);
    } finally {
      if (request === resolution) el.resolveBtn.disabled = false;
    }
  }

  function updateJobStatusBadge(status) {
    state.activeJobStatus = status;
    const meta = JOB_STATUS_META[status] || { label: status || "未知", cls: "status-muted" };
    el.jobStatusBadge.textContent = meta.label;
    el.jobStatusBadge.className = `status-pill ${meta.cls}`;
    const canCancel = status === "queued" || status === "running";
    el.cancelJobBtn.classList.toggle("hidden", !canCancel);
    el.cancelJobBtn.disabled = false;
  }

  function updateSseBadge(label, cls) {
    el.sseStatusBadge.textContent = label;
    el.sseStatusBadge.className = `sse-pill ${cls}`;
  }

  function updateProgress(progress) {
    const pct = Math.max(0, Math.min(100, Number(progress && progress.pct) || 0));
    const hits = Math.max(0, Number(progress && progress.hits) || 0);
    const eta = progress ? progress.eta : null;

    el.progressFill.style.width = `${pct}%`;
    el.progressBarWrap.setAttribute("aria-valuenow", String(pct));
    el.metricPct.textContent = `${pct}%`;
    el.metricHits.textContent = state.downloading
      ? (progress.total ? `${progress.current} / ${progress.total}` : "—") : String(hits);
    const line = document.getElementById("transferStatus");
    line.classList.toggle("hidden", !state.downloading || TERMINAL_STATUSES.has(state.activeJobStatus));
    if (state.downloading) {
      const phase = progress.converting ? "轉換 MP3 中" : progress.current ? "下載中" : "準備下載";
      line.textContent = progress.title ? `${phase} · ${progress.title}` : phase;
    }
    el.metricEta.textContent = eta === null || eta === undefined ? "--:--" : formatMmss(eta);
  }

  function renderPlaylistBanner(playlistUrl) {
    if (isSafeSpotifyUrl(playlistUrl)) {
      el.playlistLink.href = playlistUrl.trim();
      el.playlistBanner.classList.remove("hidden");
    } else {
      el.playlistLink.removeAttribute("href");
      el.playlistBanner.classList.add("hidden");
    }
  }

  function createSongRow(song, index) {
    const tr = document.createElement("tr");

    const tdNum = document.createElement("td");
    tdNum.className = "col-num";
    tdNum.textContent = String(index + 1);

    const tdPos = document.createElement("td");
    tdPos.className = "col-pos";
    tdPos.textContent = song.pos !== null && song.pos !== undefined ? formatMmss(song.pos) : "-";

    const tdSong = document.createElement("td");
    tdSong.textContent = song.song || "（未知曲目）";

    const tdArtist = document.createElement("td");
    tdArtist.textContent = song.artist || "-";

    const tdStatus = document.createElement("td");
    const sMeta = SONG_STATUS_META[song.status] || { label: song.status || "-", cls: "status-muted" };
    const pill = document.createElement("span");
    pill.className = `status-pill ${sMeta.cls}`;
    pill.textContent = sMeta.label;
    tdStatus.appendChild(pill);

    const tdLink = document.createElement("td");
    tdLink.className = "col-link";
    if (isSafeSpotifyUrl(song.spotify_url)) {
      const a = document.createElement("a");
      a.className = "safe-link";
      a.href = song.spotify_url.trim();
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.textContent = "Spotify ↗";
      tdLink.appendChild(a);
    } else {
      tdLink.textContent = "-";
    }

    tr.append(tdNum, tdPos, tdSong, tdArtist, tdStatus, tdLink);
    return tr;
  }

  function renderSongsTable(songs) {
    state.songs = Array.isArray(songs) ? songs.slice() : [];
    clearNode(el.songsBody);
    state.songs.forEach((song, idx) => {
      el.songsBody.appendChild(createSongRow(song, idx));
    });
    el.songsCountBadge.textContent = `${state.songs.length} 首`;
    const counts = new Map();
    for (const song of state.songs) {
      const label = song.status === "already_exists" || song.status === "already_in_playlist"
        ? "已存在" : song.status === "spotify_error" ? "寫入失敗"
        : song.status === "not_found" ? "未匹配"
        : song.status?.startsWith("spotify") ? "已加入" : "僅辨識";
      counts.set(label, (counts.get(label) || 0) + 1);
    }
    document.getElementById("songSummary").textContent =
      Array.from(counts, ([label, count]) => label + " " + count).join("　");
    el.songsEmpty.classList.toggle("hidden", state.songs.length > 0);
  }

  function appendSong(song) {
    state.songs.push(song);
    el.songsBody.appendChild(createSongRow(song, state.songs.length - 1));
    el.songsCountBadge.textContent = `${state.songs.length} 首`;
    el.songsEmpty.classList.add("hidden");
  }

  function resetLogs() {
    state.logsCount = 0;
    clearNode(el.logConsole);
    el.logsCountBadge.textContent = "0 行";
  }

  function appendLogLine(message) {
    if (!message) return;
    const div = document.createElement("div");
    div.className = "log-line";
    div.textContent = message;
    el.logConsole.appendChild(div);
    state.logsCount += 1;
    el.logsCountBadge.textContent = `${state.logsCount} 行`;
    if (el.autoScrollCheck.checked) {
      el.logConsole.scrollTop = el.logConsole.scrollHeight;
    }
  }

  function closeEventStream() {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
  }

  function applyJobSnapshot(job) {
    el.jobSection.classList.remove("hidden");
    el.logsSection.classList.remove("hidden");

    const showSongs = job.action === "cards" || job.action === "shazam" || (job.songs && job.songs.length > 0);
    el.songsSection.classList.toggle("hidden", !showSongs);

    const platLabel = PLATFORM_LABELS[job.platform] || job.platform;
    const actLabel = (ACTION_META[job.action] && ACTION_META[job.action].title) || job.action;
    const namePart = job.playlist_name ? `・清單：${job.playlist_name}` : "";
    state.downloading = !showSongs;
    document.getElementById("hitLabel").textContent = showSongs ? "已命中" : "目前項目";
    document.getElementById("etaLabel").textContent = showSongs ? "預估剩餘時間" : "本首預估剩餘";
    const destination = showSongs ? "" : " → " + (job.output_dir || "~/Music/日期/");
    el.jobMeta.textContent = `${platLabel}・${actLabel}${namePart}${destination}`;

    el.exportTxtBtn.href = `/api/jobs/${encodeURIComponent(job.job_id)}/tracklist?format=txt`;
    el.exportCsvBtn.href = `/api/jobs/${encodeURIComponent(job.job_id)}/tracklist?format=csv`;

    updateJobStatusBadge(job.status);
    updateProgress(job.progress || { pct: 0, hits: 0, eta: null });
    renderPlaylistBanner(job.playlist_url);

    if (job.error) {
      el.jobErrorBox.textContent = job.error;
      el.jobErrorBox.classList.remove("hidden");
    } else {
      el.jobErrorBox.textContent = "";
      el.jobErrorBox.classList.add("hidden");
    }

    renderSongsTable(job.songs || []);
    resetLogs();
    (job.logs || []).forEach((line) => appendLogLine(line));
    const snapEventId = Number(job.last_event_id);
    if (Number.isFinite(snapEventId) && snapEventId > state.lastEventId) {
      state.lastEventId = snapEventId;
    }
  }

  function connectEventStream(jobId, lastEventId = 0) {
    closeEventStream();
    if (!jobId) return;

    const query = lastEventId > 0 ? `?last_event_id=${encodeURIComponent(String(lastEventId))}` : "";
    const url = `/api/jobs/${encodeURIComponent(jobId)}/events${query}`;
    updateSseBadge("即時連線中", "status-running");

    const es = new EventSource(url);
    state.eventSource = es;

    const trackId = (evt) => {
      const parsed = Number(evt.lastEventId);
      if (Number.isFinite(parsed) && parsed > state.lastEventId) {
        state.lastEventId = parsed;
      }
    };

    es.onopen = () => {
      state.reconnectAttempts = 0;
      updateSseBadge("即時連線中", "status-ok");
    };

    es.addEventListener("status", (evt) => {
      trackId(evt);
      try {
        const data = JSON.parse(evt.data);
        if (data.status) updateJobStatusBadge(data.status);
      } catch {}
    });

    es.addEventListener("progress", (evt) => {
      trackId(evt);
      try {
        const data = JSON.parse(evt.data);
        updateProgress(data);
      } catch {}
    });

    es.addEventListener("song", (evt) => {
      trackId(evt);
      try {
        const data = JSON.parse(evt.data);
        el.songsSection.classList.remove("hidden");
        appendSong(data);
      } catch {}
    });

    es.addEventListener("log", (evt) => {
      trackId(evt);
      try {
        const data = JSON.parse(evt.data);
        appendLogLine(data.message);
      } catch {}
    });

    es.addEventListener("done", async (evt) => {
      trackId(evt);
      closeEventStream();
      updateSseBadge("已完成同步", "status-muted");
      try {
        const latest = await apiJson(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "GET" });
        if (jobId !== state.activeJobId) return;
        applyJobSnapshot(latest);
      } catch {}
      refreshHistory();
    });

    es.onerror = async () => {
      if (state.eventSource !== es) return;
      es.close();
      state.eventSource = null;

      if (TERMINAL_STATUSES.has(state.activeJobStatus)) {
        updateSseBadge("已結束", "status-muted");
        return;
      }

      updateSseBadge("斷線重連中…", "status-warn");
      state.reconnectAttempts += 1;
      const delay = Math.min(8000, 1000 * state.reconnectAttempts);
      state.reconnectTimer = setTimeout(async () => {
        if (state.activeJobId !== jobId) return;
        try {
          const latest = await apiJson(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "GET" });
          if (jobId !== state.activeJobId) return;
          applyJobSnapshot(latest);
          if (!TERMINAL_STATUSES.has(latest.status)) {
            connectEventStream(jobId, state.lastEventId);
          } else {
            updateSseBadge("已結束", "status-muted");
          }
        } catch {
          updateSseBadge("連線失敗", "status-err");
        }
      }, delay);
    };
  }

  async function selectJob(jobId) {
    closeEventStream();
    state.activeJobId = jobId;
    state.lastEventId = 0;
    try {
      sessionStorage.setItem(STORAGE_ACTIVE_JOB, jobId);
    } catch {}

    try {
      const job = await apiJson(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "GET" });
      if (jobId !== state.activeJobId) return;
      applyJobSnapshot(job);
      if (TERMINAL_STATUSES.has(job.status)) {
        updateSseBadge("已結束", "status-muted");
      } else {
        connectEventStream(jobId, state.lastEventId);
      }
      refreshHistory();
    } catch (err) {
      showToast(err.message || "載入工作失敗", true);
    }
  }

  async function startJob() {
    if (!state.resolved.url || !state.selectedAction) {
      showToast("請先解析有效的網址並選擇動作", true);
      return;
    }

    const isService = state.selectedAction === "cards" || state.selectedAction === "shazam";
    const isShazam = state.selectedAction === "shazam";

    const payload = {
      url: state.resolved.url,
      action: state.selectedAction,
      folder_id: isService ? null : state.folder?.id || null,
      playlist_name: isService ? el.playlistNameInput.value.trim() || null : null,
      fine: isShazam ? Boolean(el.optFine.checked) : false,
      refresh: isShazam ? Boolean(el.optRefresh.checked) : false,
      acrcloud: isShazam ? Boolean(el.optAcrcloud.checked) : false,
      spotify: isService ? Boolean(el.optSpotify.checked) : false,
    };

    el.startJobBtn.disabled = true;
    try {
      const created = await apiJson("/api/jobs", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      state.activeJobId = created.job_id;
      state.lastEventId = 0;
      try {
        sessionStorage.setItem(STORAGE_ACTIVE_JOB, created.job_id);
      } catch {}
      showToast(`已啟動工作（${created.job_id}）`);
      const job = await apiJson(`/api/jobs/${encodeURIComponent(created.job_id)}`, { method: "GET" });
      applyJobSnapshot(job);
      if (!TERMINAL_STATUSES.has(job.status)) {
        connectEventStream(created.job_id, state.lastEventId);
      } else {
        updateSseBadge("已結束", "status-muted");
      }
      refreshHistory();
    } catch (err) {
      showToast(err.message || "建立工作失敗", true);
    } finally {
      el.startJobBtn.disabled = false;
    }
  }

  async function cancelActiveJob() {
    if (!state.activeJobId) return;
    el.cancelJobBtn.disabled = true;
    try {
      const res = await apiJson(`/api/jobs/${encodeURIComponent(state.activeJobId)}/cancel`, {
        method: "POST",
      });
      updateJobStatusBadge(res.status || "cancelled");
      showToast("已送出取消工作指令");
      refreshHistory();
    } catch (err) {
      showToast(err.message || "取消失敗", true);
      el.cancelJobBtn.disabled = false;
    }
  }

  async function refreshHistory() {
    try {
      const data = await apiJson("/api/jobs", { method: "GET" });
      const jobs = Array.isArray(data.jobs) ? data.jobs : [];
      el.historySection.classList.toggle("hidden", jobs.length === 0);
      clearNode(el.historyList);

      jobs.slice(0, 10).forEach((job) => {
        const li = document.createElement("li");
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "history-item";
        if (job.job_id === state.activeJobId) {
          btn.classList.add("active");
        }

        const main = document.createElement("div");
        main.className = "history-main";

        const title = document.createElement("span");
        title.className = "history-title";
        const platLabel = PLATFORM_LABELS[job.platform] || job.platform;
        const actLabel = (ACTION_META[job.action] && ACTION_META[job.action].title) || job.action;
        title.textContent = `${platLabel}・${actLabel}${job.playlist_name ? `（${job.playlist_name}）` : ""}`;

        const sub = document.createElement("span");
        sub.className = "history-sub";
        sub.textContent = `${job.job_id}・${job.url}`;

        main.append(title, sub);

        const meta = JOB_STATUS_META[job.status] || { label: job.status, cls: "status-muted" };
        const badge = document.createElement("span");
        badge.className = `status-pill ${meta.cls}`;
        badge.textContent = `${meta.label}${job.songs_count ? ` (${job.songs_count}首)` : ""}`;

        btn.append(main, badge);
        btn.addEventListener("click", () => selectJob(job.job_id));
        li.appendChild(btn);
        el.historyList.appendChild(li);
      });
    } catch {}
  }

  function initEvents() {
    el.resolveForm.addEventListener("submit", (evt) => {
      evt.preventDefault();
      resolveCurrentUrl();
    });

    el.urlInput.addEventListener("input", () => {
      ++resolution;
      el.resolveBtn.disabled = false;
      state.resolved = { url: "", platform: null, actions: [] };
      state.selectedAction = null;
      renderPlatformAndActions();
      setResolveHint("貼上網址會自動解析，手動修改後請按「解析網址」。");
    });

    el.urlInput.addEventListener("paste", () => {
      setTimeout(() => resolveCurrentUrl(), 40);
    });

    el.clearUrlBtn.addEventListener("click", () => {
      el.urlInput.value = "";
      el.urlInput.dispatchEvent(new Event("input"));
      state.resolved = { url: "", platform: null, actions: [] };
      renderPlatformAndActions();
      setResolveHint("支援 YouTube、Spotify、Bandcamp、SoundCloud、Instagram。貼上網址後會自動判斷可用動作。");
      el.urlInput.focus();
    });

    el.optSpotify.addEventListener("change", () => {
      renderPlatformAndActions();
    });

    const pick = document.getElementById("pickFolder");
    const reset = document.getElementById("resetFolder");
    function showFolder(folder) {
      state.folder = folder;
      document.getElementById("folderPath").textContent = folder?.path || "~/Music/日期/";
      reset.classList.toggle("hidden", !folder);
    }
    reset.addEventListener("click", () => showFolder(null));
    pick.addEventListener("click", async () => {
      pick.disabled = reset.disabled = el.startJobBtn.disabled = true;
      pick.textContent = "請在系統視窗選擇…";
      try {
        const folder = await apiJson("/api/folders/pick", {
          method: "POST", headers: { "X-YT-Folder": "pick" },
        });
        if (folder) showFolder(folder);
      } catch (err) {
        showToast(err.message, true);
      } finally {
        pick.disabled = reset.disabled = el.startJobBtn.disabled = false;
        pick.textContent = "選擇資料夾";
      }
    });
    el.startJobBtn.addEventListener("click", startJob);
    el.cancelJobBtn.addEventListener("click", cancelActiveJob);
    el.refreshHistoryBtn.addEventListener("click", refreshHistory);

    el.logoutBtn.addEventListener("click", async () => {
      try {
        await apiJson("/api/auth/logout", { method: "POST" });
        await refreshAuthStatus();
        showToast("已登出 Spotify");
      } catch (err) {
        showToast(err.message || "登出失敗", true);
      }
    });

    el.toggleLogsBtn.addEventListener("click", () => {
      state.logsCollapsed = !state.logsCollapsed;
      el.logConsole.classList.toggle("hidden", state.logsCollapsed);
      el.toggleLogsBtn.setAttribute("aria-expanded", String(!state.logsCollapsed));
      document.getElementById("scrollOption").classList.toggle("hidden", state.logsCollapsed);
      if (!state.logsCollapsed && el.autoScrollCheck.checked) el.logConsole.scrollTop = el.logConsole.scrollHeight;
      el.toggleLogsBtn.textContent = state.logsCollapsed ? "展開" : "收合";
    });

    window.addEventListener("beforeunload", () => {
      closeEventStream();
    });
  }

  async function init() {
    initEvents();

    const params = new URLSearchParams(window.location.search);
    if (params.get("auth") === "success") {
      showToast("Spotify 授權成功，現在可以直接建立或更新播放清單！");
      window.history.replaceState({}, document.title, "/");
    }

    await refreshAuthStatus();
    await refreshHistory();

    try {
      const savedJobId = sessionStorage.getItem(STORAGE_ACTIVE_JOB);
      if (savedJobId) {
        await selectJob(savedJobId);
      }
    } catch {}
  }

  init();
})();
