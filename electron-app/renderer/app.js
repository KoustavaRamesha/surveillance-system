"use strict";

const API = new URLSearchParams(window.location.search).get("api") || "http://127.0.0.1:8765";
const POLL_STATUS_MS = 2000;
const POLL_INCIDENTS_MS = 4000;
const POLL_EVENTS_MS = 1000;
const SOCKET_STALE_MS = 8000;
const TILE_STALL_MS = 6000;

const LAYOUT_CAPACITY = { "1x1": 1, "2x2": 4, "3x3": 9, "4x4": 16 };
const TRASH_SVG =
  '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16"/><path d="M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/><path d="M6 7l1 12a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1l1-12"/></svg>';
const ZONE_SVG =
  '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 9V5a1 1 0 0 1 1-1h4"/><path d="M15 4h4a1 1 0 0 1 1 1v4"/><path d="M20 15v4a1 1 0 0 1-1 1h-4"/><path d="M9 20H5a1 1 0 0 1-1-1v-4"/><rect x="8" y="8" width="8" height="8" rx="1" stroke-dasharray="2 2"/></svg>';

const state = {
  status: null,
  cameras: [],
  incidents: [],
  counts: { open: 0, acknowledged: 0, resolved: 0 },
  source: "live",
  search: "",
  layout: "2x2",
  selectedCamera: null,
  pinnedCamera: null,
  eventsAfter: 0,
  eventsPrimed: false,
  backendOk: true,
  incidentsKey: "",
  rows: new Map(),
  tiles: new Map(),
  alerts: new Map(),
  cameraRefreshTimer: null,
  zoneCameraId: null,
  zoneObjectUrl: null,
  evidenceObjectUrl: null,
  detecting: false,
  notifications: [],
  unreadNotifications: 0,
};

const $ = (id) => document.getElementById(id);

const ui = {
  app: $("app"),
  sidebar: $("sidebar"),
  sidebarToggle: $("sidebar-toggle"),
  sidebarAdd: $("sidebar-add-button"),
  cameraList: $("camera-list"),
  cameraSummary: $("camera-summary"),
  sidebarEmpty: $("sidebar-empty"),
  modeLabel: $("mode-label"),
  grid: $("camera-grid"),
  cameraEmpty: $("camera-empty"),
  hiddenNote: $("hidden-cameras-note"),
  metricFps: $("metric-fps"),
  metricAge: $("metric-age"),
  metricLatency: $("metric-latency"),
  metricDropped: $("metric-dropped"),
  capabilityCallout: $("capability-callout"),
  capabilityText: $("capability-text"),
  replayBanner: $("replay-banner"),
  replayBannerText: $("replay-banner-text"),
  backendBanner: $("backend-banner"),
  alertList: $("alert-list"),
  alertEmpty: $("alert-empty"),
  alertCounts: $("alert-counts"),
  alertSearch: $("alert-search"),
  refreshAlerts: $("refresh-alerts-button"),
  toastRegion: $("toast-region"),
  addDialog: $("add-camera-dialog"),
  addForm: $("add-camera-form"),
  cameraName: $("camera-name"),
  cameraSource: $("camera-source"),
  cameraLocation: $("camera-location"),
  addError: $("add-camera-error"),
  addCancel: $("add-camera-cancel"),
  addSubmit: $("add-camera-submit"),
  detectButton: $("detect-cameras"),
  detectedStatus: $("detected-status"),
  detectedList: $("detected-list"),
  zoneDialog: $("zone-dialog"),
  zoneTitle: $("zone-title"),
  zoneCanvas: $("zone-canvas"),
  zoneImage: $("zone-image"),
  zoneImageEmpty: $("zone-image-empty"),
  zoneBox: $("zone-box"),
  zoneName: $("zone-name"),
  zoneX1: $("zone-x1"),
  zoneY1: $("zone-y1"),
  zoneX2: $("zone-x2"),
  zoneY2: $("zone-y2"),
  zoneError: $("zone-error"),
  zoneClear: $("zone-clear"),
  zoneCancel: $("zone-cancel"),
  zoneSave: $("zone-save"),
  evidenceDialog: $("evidence-dialog"),
  evidenceImage: $("evidence-image"),
  evidenceMeta: $("evidence-meta"),
  evidenceClose: $("evidence-close"),
  evidenceTitle: $("evidence-title"),
  notificationsButton: $("notifications-button"),
  notificationsBadge: $("notifications-badge"),
  notificationsDialog: $("notifications-dialog"),
  notificationsTitle: $("notifications-title"),
  notificationsList: $("notifications-list"),
  notificationsEmpty: $("notifications-empty"),
  notificationsClear: $("notifications-clear"),
  notificationsClose: $("notifications-close"),
  settingsDialog: $("settings-dialog"),
  settingsClose: $("settings-close"),
  settingsOpenEvidence: $("settings-open-evidence"),
  settingsPrimary: $("settings-primary-value"),
  settingsFire: $("settings-fire-value"),
  settingsCapabilities: $("settings-capabilities"),
  settingsMode: $("settings-mode"),
  settingsSms: $("settings-sms"),
  settingsBackend: $("settings-backend"),
  connectAll: $("connect-all-button"),
  disconnectAll: $("disconnect-all-button"),
  addButton: $("add-camera-button"),
  emptyAdd: $("empty-add-button"),
};

/* ------------------------------------------------------------- helpers */

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function titleCase(value) {
  return String(value || "")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

function secondsText(value) {
  if (typeof value !== "number" || Number.isNaN(value)) return "–";
  return `${value.toFixed(1)}s`;
}

function stateDot(connectionState) {
  switch (connectionState) {
    case "online":
      return "online";
    case "connecting":
    case "retrying":
      return "warn";
    case "failed":
      return "alert";
    default:
      return "offline";
  }
}

function aiDot(aiState) {
  switch (aiState) {
    case "active":
      return "online";
    case "loading":
    case "warming_up":
    case "degraded":
      return "warn";
    case "stale":
    case "unavailable":
      return "alert";
    default:
      return "offline";
  }
}

async function api(path, options = {}, timeoutMs = 5000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(`${API}${path}`, {
      ...options,
      signal: controller.signal,
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch (_error) {
      payload = null;
    }
    if (!response.ok) {
      const message = (payload && payload.error) || `Request failed (${response.status})`;
      throw new Error(message);
    }
    return payload;
  } finally {
    clearTimeout(timer);
  }
}

function showToast(title, body, tone = "info", detail = "") {
  const toast = make("div", "toast");
  toast.dataset.tone = tone;
  const dot = make("span", "dot");
  if (tone === "alert") dot.className = "dot alert";
  else if (tone === "online") dot.className = "dot online";
  else if (tone === "warn") dot.className = "dot warn";
  const content = make("div", "toast-body");
  content.append(make("p", "toast-title", title));
  if (body) content.append(make("p", "caption secondary", body));
  if (detail) content.append(make("p", "caption", detail));
  const close = make("button", "icon-button small");
  close.type = "button";
  close.setAttribute("aria-label", "Dismiss notification");
  close.title = "Dismiss";
  close.innerHTML = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>';
  close.addEventListener("click", () => toast.remove());
  toast.append(dot, content, close);
  ui.toastRegion.prepend(toast);
  while (ui.toastRegion.children.length > 4) {
    ui.toastRegion.lastElementChild.remove();
  }
  setTimeout(() => toast.remove(), tone === "alert" ? 15000 : 7000);
}

function updateNotificationBadge() {
  const count = state.unreadNotifications;
  if (count > 0) {
    ui.notificationsBadge.hidden = false;
    ui.notificationsBadge.textContent = count > 99 ? "99+" : String(count);
  } else {
    ui.notificationsBadge.hidden = true;
    ui.notificationsBadge.textContent = "0";
  }
}

function renderNotifications() {
  const list = ui.notificationsList;
  list.replaceChildren();
  if (state.notifications.length === 0) {
    ui.notificationsEmpty.hidden = false;
    list.hidden = true;
    return;
  }
  ui.notificationsEmpty.hidden = true;
  list.hidden = false;
  for (const item of state.notifications) {
    const card = make("div", "notification-item");
    card.dataset.tone = item.tone;
    card.append(make("p", "toast-title", item.title));
    card.append(make("p", "caption secondary", item.body));
    if (item.detail) card.append(make("p", "caption", item.detail));
    card.append(make("p", "caption secondary notification-time", item.time));
    list.append(card);
  }
}

/* ------------------------------------------------------------- preview socket */

const preview = {
  socket: null,
  open: false,
  retryMs: 1000,
  retryTimer: null,
  lastMessageAt: 0,
  subscribed: [],
  desired: [],
  decoder: new TextDecoder(),

  url() {
    return `${API.replace(/^http/i, "ws")}/api/ws`;
  },

  start() {
    this.connect();
    setInterval(() => this.checkHealth(), 2000);
  },

  connect() {
    clearTimeout(this.retryTimer);
    this.retryTimer = null;
    let socket;
    try {
      socket = new WebSocket(this.url());
    } catch (_error) {
      this.scheduleReconnect();
      return;
    }
    socket.binaryType = "arraybuffer";
    this.socket = socket;
    socket.onopen = () => {
      if (this.socket !== socket) return;
      this.open = true;
      this.retryMs = 1000;
      this.lastMessageAt = performance.now();
      this.subscribed = this.desired.slice();
      this.sendSubscriptions();
    };
    socket.onmessage = (event) => {
      if (this.socket !== socket) return;
      this.lastMessageAt = performance.now();
      if (typeof event.data === "string") return; // heartbeat
      this.handlePacket(event.data);
    };
    socket.onclose = () => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.open = false;
      this.markStreamsDown();
      this.scheduleReconnect();
    };
    socket.onerror = () => {
      try {
        socket.close();
      } catch (_error) {
        /* ignore */
      }
    };
  },

  scheduleReconnect() {
    if (this.retryTimer) return;
    const delay = this.retryMs;
    this.retryMs = Math.min(5000, this.retryMs * 2);
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      this.connect();
    }, delay);
  },

  sendSubscriptions() {
    if (!this.open || !this.socket || this.socket.readyState !== WebSocket.OPEN) return;
    try {
      this.socket.send(JSON.stringify({ cameras: this.subscribed }));
    } catch (_error) {
      /* socket closing */
    }
  },

  setCameras(ids) {
    const key = ids.join("\u0000");
    if (key === this.desired.join("\u0000")) return;
    this.desired = ids.slice();
    if (this.open) {
      this.subscribed = ids.slice();
      this.sendSubscriptions();
    }
  },

  handlePacket(buffer) {
    try {
      if (!(buffer instanceof ArrayBuffer) || buffer.byteLength < 3) return;
      const view = new DataView(buffer);
      const nameLength = view.getUint16(0);
      if (2 + nameLength >= buffer.byteLength) return;
      const cameraId = this.decoder.decode(new Uint8Array(buffer, 2, nameLength));
      const refs = state.tiles.get(cameraId);
      if (!refs) return;
      // Skip a frame while the previous one is still decoding (bounded buffer).
      if (refs.pendingBlobUrl) return;
      const bytes = new Uint8Array(buffer, 2 + nameLength);
      refs.pendingBlobUrl = URL.createObjectURL(new Blob([bytes], { type: "image/jpeg" }));
      refs.img.onload = () => {
        const url = refs.pendingBlobUrl;
        refs.pendingBlobUrl = null;
        if (!url) return;
        if (refs.currentBlobUrl) URL.revokeObjectURL(refs.currentBlobUrl);
        refs.currentBlobUrl = url;
        refs.lastFrameAt = performance.now();
        if (!refs.firstFrameAt) refs.firstFrameAt = refs.lastFrameAt;
        refs.previewFailed = false;
        refs.previewStalled = false;
        updateTileStreamState(refs);
      };
      refs.img.onerror = () => {
        if (refs.pendingBlobUrl) {
          URL.revokeObjectURL(refs.pendingBlobUrl);
          refs.pendingBlobUrl = null;
        }
        refs.previewFailed = true;
        updateTileStreamState(refs);
      };
      refs.img.src = refs.pendingBlobUrl;
    } catch (_error) {
      /* ignore a malformed packet */
    }
  },

  markStreamsDown() {
    for (const refs of state.tiles.values()) {
      refs.previewFailed = true;
      updateTileStreamState(refs);
    }
  },

  checkHealth() {
    if (this.open && performance.now() - this.lastMessageAt > SOCKET_STALE_MS) {
      // The socket went quiet (for example the backend restarted). Reconnect.
      try {
        this.socket.close();
      } catch (_error) {
        /* ignore */
      }
      return;
    }
    const now = performance.now();
    let stalled = false;
    for (const refs of state.tiles.values()) {
      const camera = refs.camera;
      if (!camera || camera.state !== "online") continue;
      if (refs.lastFrameAt && now - refs.lastFrameAt > TILE_STALL_MS) {
        refs.previewStalled = true;
        refs.lastFrameAt = 0; // wait for a fresh frame after resubscribing
        stalled = true;
        updateTileStreamState(refs);
      }
    }
    if (stalled && this.open) {
      this.subscribed = this.desired.slice();
      this.sendSubscriptions();
    }
  },
};

/* ------------------------------------------------------------- header/metrics */

function renderHeader() {
  const status = state.status;
  ui.modeLabel.textContent = status && status.mode_label ? status.mode_label : "STANDBY";
}

function renderMetrics() {
  const status = state.status;
  if (!status) return;
  const metrics = status.metrics || {};
  // Only active camera sessions count; a disconnected camera shows a dash.
  const ages = state.cameras
    .filter((camera) => camera.connected && typeof camera.frame_age_s === "number")
    .map((camera) => camera.frame_age_s);
  ui.metricFps.textContent = Number(metrics.inference_fps || 0).toFixed(1);
  ui.metricAge.textContent = ages.length ? Math.max(...ages).toFixed(1) : "–";
  ui.metricLatency.textContent = metrics.alert_latency_samples
    ? Number(metrics.alert_latency_p95_s || 0).toFixed(2)
    : "–";
  ui.metricDropped.textContent = String(metrics.dropped_total || 0);
}

function renderBanners() {
  const status = state.status;
  if (!status) return;
  const models = status.models || {};

  const replayCameras = state.cameras.filter((camera) => camera.connected && camera.mode === "replay");
  if (replayCameras.length > 0) {
    ui.replayBanner.hidden = false;
    ui.replayBannerText.textContent = `${replayCameras.length} recorded video${replayCameras.length === 1 ? "" : "s"} playing in replay mode. Replay footage is analyzed for review, not live alerts. WhatsApp notifications are off for these cameras.`;
  } else {
    ui.replayBanner.hidden = true;
  }

  const summary = models.summary || "Models loading...";
  // The detection-limit callout is only useful while models are still loading or
  // failed to load. Missing optional features (such as helmet or vest checks) are
  // already listed in Settings, so the banner is hidden once models are ready.
  if (models.state === "ready" && !models.fire_smoke_loading) {
    ui.capabilityCallout.hidden = true;
  } else {
    ui.capabilityCallout.hidden = false;
    let text = summary;
    if (models.state === "loading") {
      text = "Models are loading. AI is not analyzing frames yet.";
    } else if (models.fire_smoke_loading) {
      text = `${summary} Fire and smoke model is still loading.`;
    }
    ui.capabilityText.textContent = text;
  }

  if (ui.settingsDialog.open) fillSettings(models, status);
}

/* ------------------------------------------------------------- sidebar */

function renderSidebar() {
  const cameras = state.cameras;
  const online = cameras.filter((camera) => camera.connected).length;
  ui.cameraSummary.textContent = cameras.length
    ? `${online} online of ${cameras.length}`
    : "No cameras registered";
  ui.sidebarEmpty.hidden = cameras.length > 0;

  const seen = new Set();
  for (const camera of cameras) {
    seen.add(camera.camera_id);
    let entry = state.rows.get(camera.camera_id);
    if (!entry) {
      const row = make("button", "sidebar-row");
      row.type = "button";
      const dot = make("span", "dot offline");
      const text = make("span", "row-text");
      const name = make("span", "row-name");
      const meta = make("span", "row-meta caption secondary");
      text.append(name, meta);
      row.append(dot, text);
      row.addEventListener("click", () => selectCamera(camera.camera_id));
      entry = { row, dot, name, meta };
      state.rows.set(camera.camera_id, entry);
    }
    entry.dot.className = `dot ${stateDot(camera.state)}`;
    entry.name.textContent = camera.name;
    const parts = [camera.source_display || camera.source_type || "Camera"];
    if (camera.mode === "replay") parts.push("Replay");
    parts.push(camera.state_label || "Offline");
    entry.meta.textContent = parts.join(" · ");
    entry.row.setAttribute("aria-current", camera.camera_id === state.selectedCamera ? "true" : "false");
    entry.row.setAttribute("aria-label", `${camera.name}, ${camera.state_label || camera.state || "offline"}`);
  }

  for (const [cameraId, entry] of Array.from(state.rows.entries())) {
    if (!seen.has(cameraId)) {
      entry.row.remove();
      state.rows.delete(cameraId);
    }
  }
  cameras.forEach((camera, index) => {
    const node = state.rows.get(camera.camera_id).row;
    const existing = ui.cameraList.children[index];
    if (existing !== node) ui.cameraList.insertBefore(node, existing || null);
  });
}

function selectCamera(cameraId) {
  if (!state.cameras.some((camera) => camera.camera_id === cameraId)) return;
  // Pin the selected camera into the visible grid, replacing the last tile.
  state.selectedCamera = cameraId;
  state.pinnedCamera = cameraId;
  renderSidebar();
  renderGrid();
}

/* ------------------------------------------------------------- camera grid */

function visibleCameras() {
  const cameras = state.cameras;
  const capacity = LAYOUT_CAPACITY[state.layout] || 4;
  const pinnedId = state.pinnedCamera;
  const pinnedCamera = pinnedId
    ? cameras.find((camera) => camera.camera_id === pinnedId)
    : null;
  if (!pinnedCamera) {
    return cameras.slice(0, capacity);
  }
  const others = cameras
    .filter((camera) => camera.camera_id !== pinnedCamera.camera_id)
    .slice(0, Math.max(0, capacity - 1));
  return [pinnedCamera, ...others];
}

function createTile(camera) {
  const tile = make("article", "camera-tile");
  tile.dataset.cameraId = camera.camera_id;

  const head = make("header", "tile-head");
  const title = make("div", "tile-title");
  const name = make("span", "tile-name", camera.name);
  const location = make("span", "tile-location caption secondary", camera.location || camera.camera_id);
  const zoneText = make("span", "tile-zone caption");
  zoneText.hidden = true;
  title.append(name, location, zoneText);

  const pills = make("div", "tile-pills");
  const modePill = make("span", "pill mode", "Replay");
  modePill.hidden = true;
  const connPill = make("span", "pill");
  const connDot = make("span", "dot offline");
  const connText = make("span", "", "Offline");
  connPill.append(connDot, connText);
  const aiPill = make("span", "pill");
  const aiDotEl = make("span", "dot offline");
  const aiText = make("span", "", "AI idle");
  aiPill.append(aiDotEl, aiText);
  pills.append(modePill, connPill, aiPill);
  head.append(title, pills);

  const view = make("div", "tile-view");
  const img = make("img", "tile-stream");
  img.alt = `Live feed from ${camera.name}`;
  img.decoding = "async";
  const placeholder = make("div", "tile-placeholder", "Not connected");
  const overlay = make("div", "tile-overlay", "");
  overlay.hidden = true;
  const labels = make("div", "tile-labels");
  view.append(placeholder, img, overlay, labels);

  const foot = make("footer", "tile-foot");
  const freshness = make("span", "tile-freshness caption mono", "No frames yet");
  const actions = make("span", "tile-actions");
  const primaryBtn = make("button", "button tinted small", "Connect");
  primaryBtn.type = "button";
  primaryBtn.addEventListener("click", () => {
    const cameraNow = refs.camera;
    const disconnect = cameraNow.state === "online" || cameraNow.state === "connecting";
    toggleConnection(cameraNow.camera_id, !disconnect);
  });
  const stopBtn = make("button", "button tinted small", "Stop retrying");
  stopBtn.type = "button";
  stopBtn.hidden = true;
  stopBtn.addEventListener("click", () => toggleConnection(refs.camera.camera_id, false));
  const zoneBtn = make("button", "icon-button small");
  zoneBtn.type = "button";
  zoneBtn.title = "Restricted zone";
  zoneBtn.setAttribute("aria-label", `Restricted zone for ${camera.name}`);
  zoneBtn.innerHTML = ZONE_SVG;
  zoneBtn.addEventListener("click", () => openZoneDialog(refs.camera));
  const removeBtn = make("button", "icon-button small");
  removeBtn.type = "button";
  removeBtn.title = "Remove camera";
  removeBtn.setAttribute("aria-label", `Remove camera ${camera.name}`);
  removeBtn.innerHTML = TRASH_SVG;
  removeBtn.addEventListener("click", () => removeCamera(refs.camera));
  actions.append(primaryBtn, stopBtn, zoneBtn, removeBtn);
  foot.append(freshness, actions);
  tile.append(head, view, foot);

  const refs = {
    tile,
    camera,
    name,
    location,
    zoneText,
    zoneBtn,
    modePill,
    connDot,
    connText,
    aiDotEl,
    aiText,
    img,
    placeholder,
    overlay,
    labels,
    freshness,
    primaryBtn,
    stopBtn,
    removeBtn,
    currentBlobUrl: null,
    pendingBlobUrl: null,
    lastFrameAt: 0,
    firstFrameAt: 0,
    previewFailed: false,
    previewStalled: false,
    isOffline: null,
  };
  return refs;
}

function disposeTile(refs) {
  refs.img.onload = null;
  refs.img.onerror = null;
  refs.img.removeAttribute("src");
  if (refs.pendingBlobUrl) {
    URL.revokeObjectURL(refs.pendingBlobUrl);
    refs.pendingBlobUrl = null;
  }
  if (refs.currentBlobUrl) {
    URL.revokeObjectURL(refs.currentBlobUrl);
    refs.currentBlobUrl = null;
  }
  refs.lastFrameAt = 0;
}

function updateTileStreamState(refs) {
  const camera = refs.camera;
  const online = camera.state === "online";
  const hasPicture = online && refs.lastFrameAt > 0 && !refs.previewFailed && !refs.previewStalled;

  refs.placeholder.hidden = hasPicture || !online;
  if (online && !hasPicture) {
    refs.placeholder.textContent = refs.previewFailed || refs.previewStalled ? "Reconnecting preview…" : "Waiting for frames…";
  }

  if (!online) {
    refs.overlay.hidden = false;
    refs.overlay.textContent = offlineOverlayText(camera);
  } else if (refs.previewFailed || refs.previewStalled) {
    refs.overlay.hidden = false;
    refs.overlay.textContent = refs.previewFailed ? "Preview connection lost — reconnecting…" : "Preview stalled — retrying…";
  } else {
    refs.overlay.hidden = true;
  }
}

function offlineOverlayText(camera) {
  switch (camera.state) {
    case "connecting":
      return "Connecting…";
    case "retrying":
      return `Retrying — ${camera.state_detail || "waiting for the camera"}`;
    case "failed":
      return `Camera failed — ${camera.state_detail || "cannot open the source"}`;
    case "finished":
      return "Replay finished — press Replay to watch it again";
    default:
      return "Camera offline — waiting for connection";
  }
}

function updateTile(refs, camera) {
  refs.camera = camera;

  refs.name.textContent = camera.name;
  refs.location.textContent = camera.location || camera.camera_id;
  refs.zoneText.hidden = !camera.zone;
  refs.zoneText.textContent = camera.zone ? `Zone: ${camera.zone.name}` : "";
  refs.zoneBtn.setAttribute(
    "aria-label",
    camera.zone
      ? `Edit restricted zone for ${camera.name}: ${camera.zone.name}`
      : `Add restricted zone for ${camera.name}`
  );
  refs.zoneBtn.title = camera.zone ? `Restricted zone: ${camera.zone.name}` : "Add restricted zone";
  refs.zoneBtn.style.color = camera.zone ? "var(--accent-text)" : "";
  refs.tile.classList.toggle("is-offline", camera.state !== "online");
  refs.tile.classList.toggle("is-selected", camera.camera_id === state.selectedCamera);

  refs.modePill.hidden = camera.mode !== "replay";

  const stateLabel = camera.state_label || "Offline";
  refs.connText.textContent = stateLabel;
  refs.connDot.className = `dot ${stateDot(camera.state)}`;
  refs.connText.parentElement.title = camera.state_detail || stateLabel;

  refs.aiText.textContent = camera.ai_label || "AI idle";
  refs.aiDotEl.className = `dot ${aiDot(camera.ai_state)}`;
  refs.aiText.parentElement.title = camera.ai_detail || camera.ai_label || "";

  let freshnessText;
  if (camera.state === "online") {
    freshnessText = `Capture ${secondsText(camera.capture_age_s)} · AI ${secondsText(camera.frame_age_s)}`;
  } else {
    freshnessText = camera.state_detail || stateLabel;
  }
  if (refs.freshness.textContent !== freshnessText) refs.freshness.textContent = freshnessText;

  const labelKey = (camera.labels || []).slice(0, 4).join("|");
  if (refs.labels.dataset.key !== labelKey) {
    refs.labels.dataset.key = labelKey;
    refs.labels.replaceChildren();
    for (const label of (camera.labels || []).slice(0, 4)) {
      refs.labels.append(make("span", "label-chip", titleCase(label)));
    }
  }

  let primaryLabel = "Connect";
  if (camera.state === "online" || camera.state === "connecting") primaryLabel = "Disconnect";
  else if (camera.state === "retrying") primaryLabel = "Retry now";
  else if (camera.state === "failed") primaryLabel = "Retry";
  else if (camera.state === "finished") primaryLabel = "Replay";
  else if (camera.mode === "replay") primaryLabel = "Play";
  if (refs.primaryBtn.textContent !== primaryLabel) refs.primaryBtn.textContent = primaryLabel;
  refs.primaryBtn.setAttribute("aria-label", `${primaryLabel}: ${camera.name}`);

  const retrying = camera.state === "retrying";
  if (refs.stopBtn.hidden === retrying) refs.stopBtn.hidden = !retrying;
  refs.stopBtn.setAttribute("aria-label", `Stop retrying: ${camera.name}`);
  refs.removeBtn.setAttribute("aria-label", `Remove camera ${camera.name}`);

  updateTileStreamState(refs);
}

function renderGrid() {
  const cameras = state.cameras;
  const visible = visibleCameras();
  const visibleIds = new Set(visible.map((camera) => camera.camera_id));

  for (const [cameraId, refs] of Array.from(state.tiles.entries())) {
    if (!visibleIds.has(cameraId)) {
      disposeTile(refs);
      refs.tile.remove();
      state.tiles.delete(cameraId);
    }
  }

  for (const camera of visible) {
    let refs = state.tiles.get(camera.camera_id);
    if (!refs) {
      refs = createTile(camera);
      state.tiles.set(camera.camera_id, refs);
      ui.grid.append(refs.tile);
    }
    refs.tile.setAttribute("aria-label", `Feed for ${camera.name}`);
    updateTile(refs, camera);
  }

  // Reorder only when needed. Unchanged nodes are never moved, so the browser
  // does not reload their images and keyboard focus stays in place.
  const desiredNodes = visible.map((camera) => state.tiles.get(camera.camera_id).tile);
  const currentNodes = Array.from(ui.grid.children);
  const sameOrder =
    desiredNodes.length === currentNodes.length &&
    desiredNodes.every((node, index) => node === currentNodes[index]);
  if (!sameOrder) {
    desiredNodes.forEach((node, index) => {
      const existing = ui.grid.children[index];
      if (existing !== node) ui.grid.insertBefore(node, existing || null);
    });
  }

  ui.cameraEmpty.hidden = cameras.length > 0;
  ui.grid.hidden = cameras.length === 0;

  preview.setCameras(visible.map((camera) => camera.camera_id));

  const hiddenConnected = cameras.filter(
    (camera) => !visibleIds.has(camera.camera_id) && camera.connected
  ).length;
  if (hiddenConnected > 0) {
    ui.hiddenNote.textContent = `${hiddenConnected} connected camera${hiddenConnected === 1 ? "" : "s"} continue monitoring in the background. Select one in the list to show it here.`;
    ui.hiddenNote.hidden = false;
  } else {
    ui.hiddenNote.hidden = true;
  }
}

async function toggleConnection(cameraId, connect) {
  try {
    await api(
      `/api/cameras/${encodeURIComponent(cameraId)}/${connect ? "connect" : "disconnect"}`,
      { method: "POST", body: "{}" }
    );
  } catch (error) {
    showToast("Camera action failed", error.message, "alert");
  }
  await pollStatusAndCameras();
}

async function removeCamera(camera) {
  const confirmed = window.confirm(
    `Remove “${camera.name}”?\n\nThe camera is disconnected and deleted from the camera list. Incident history is kept.`
  );
  if (!confirmed) return;
  try {
    await api(`/api/cameras/${encodeURIComponent(camera.camera_id)}`, { method: "DELETE" });
    if (state.selectedCamera === camera.camera_id) state.selectedCamera = null;
    if (state.pinnedCamera === camera.camera_id) state.pinnedCamera = null;
    showToast("Camera removed", camera.name, "online");
  } catch (error) {
    showToast("Unable to remove camera", error.message, "alert");
  }
  await pollStatusAndCameras();
}

/* ------------------------------------------------------------- alerts */

function severityOf(alert) {
  return String(alert.severity || "low").toLowerCase();
}

function createAlertCard() {
  const card = make("article", "alert-card");
  card.setAttribute("role", "listitem");
  card.tabIndex = -1;

  const bar = make("div", "alert-bar");
  const body = make("div", "alert-body");
  const top = make("div", "alert-top");
  const badge = make("span", "severity-badge");
  const title = make("span", "alert-title");
  const time = make("span", "alert-time mono");
  top.append(badge, title, time);
  const meta = make("div", "alert-meta");
  const recommendation = make("p", "alert-recommendation");
  const actions = make("div", "alert-actions");
  const statusEl = make("span", "alert-status");
  actions.append(statusEl);
  body.append(top, meta, recommendation, actions);
  card.append(bar, body);

  return {
    card,
    badge,
    title,
    time,
    meta,
    recommendation,
    actions,
    statusEl,
    actionKey: "",
    incidentId: null,
    metaKey: "",
  };
}

function updateAlertCard(refs, incident) {
  const severity = severityOf(incident);
  const status = String(incident.status || "Open");
  const incidentId = String(incident.id);
  refs.incidentId = incidentId;
  refs.card.dataset.incidentId = incidentId;
  refs.card.dataset.severity = severity;
  refs.card.classList.toggle("is-resolved", status === "Resolved");

  refs.badge.textContent = severity;
  refs.title.textContent = titleCase(incident.event_type);
  refs.time.textContent = incident.timestamp || "";
  refs.statusEl.textContent = status;

  const cameraName = incident.camera_name || incident.camera_id || "System";
  const confidence = Number(incident.confidence || 0);
  const metaParts = [cameraName];
  if (incident.zone) metaParts.push(incident.zone);
  if (confidence > 0) metaParts.push(`${Math.round(confidence * 100)}% confidence`);
  if (incident.source_type && incident.source_type !== "live") metaParts.push(titleCase(incident.source_type));
  const metaKey = metaParts.join("|");
  if (refs.metaKey !== metaKey) {
    refs.metaKey = metaKey;
    refs.meta.replaceChildren(...metaParts.map((part) => make("span", "", part)));
  }

  const recText = incident.recommendation || "";
  refs.recommendation.textContent = recText;
  refs.recommendation.hidden = !recText;

  const hasEvidence = Boolean(incident.evidence_image_path);
  const actionKey = `${status}|${hasEvidence ? 1 : 0}`;
  if (refs.actionKey !== actionKey) {
    refs.actionKey = actionKey;
    refs.actions.replaceChildren(refs.statusEl);
    if (status === "Open") {
      const ack = make("button", "button tinted small", "Acknowledge");
      ack.type = "button";
      ack.addEventListener("click", () => setIncidentStatus(incident.id, "Acknowledged", ack));
      refs.actions.append(ack);
    }
    if (status !== "Resolved") {
      const resolve = make("button", "button tinted small", "Resolve");
      resolve.type = "button";
      resolve.addEventListener("click", () => setIncidentStatus(incident.id, "Resolved", resolve));
      refs.actions.append(resolve);
    }
    if (hasEvidence) {
      const evidence = make("button", "button plain small", "Evidence");
      evidence.type = "button";
      evidence.addEventListener("click", () => openEvidence(incident));
      refs.actions.append(evidence);
    }
  }
}

function renderAlerts() {
  const query = state.search.trim().toLowerCase();
  const incidents = state.incidents.filter((incident) => {
    if (!query) return true;
    return [
      incident.event_type,
      incident.camera_name,
      incident.camera_id,
      incident.zone,
      incident.status,
      incident.recommendation,
    ]
      .filter(Boolean)
      .some((value) => String(value).toLowerCase().includes(query));
  });

  ui.alertEmpty.hidden = incidents.length > 0;
  ui.alertList.hidden = incidents.length === 0;

  const seen = new Set();
  for (const incident of incidents) {
    const id = String(incident.id);
    seen.add(id);
    let refs = state.alerts.get(id);
    if (!refs) {
      refs = createAlertCard();
      state.alerts.set(id, refs);
    }
    updateAlertCard(refs, incident);
  }
  for (const [id, refs] of Array.from(state.alerts.entries())) {
    if (!seen.has(id)) {
      refs.card.remove();
      state.alerts.delete(id);
    }
  }
  incidents.forEach((incident, index) => {
    const node = state.alerts.get(String(incident.id)).card;
    const existing = ui.alertList.children[index];
    if (existing !== node) ui.alertList.insertBefore(node, existing || null);
  });
  updateAlertCounts();
}

function updateAlertCounts() {
  const counts = state.counts || {};
  const parts = [
    `${counts.open || 0} open`,
    `${counts.acknowledged || 0} acknowledged`,
  ];
  if (state.source !== "live") parts.push(`source: ${state.source}`);
  const text = parts.join(" · ");
  if (ui.alertCounts.textContent !== text) ui.alertCounts.textContent = text;
}

async function setIncidentStatus(incidentId, status, button) {
  if (button) button.disabled = true;
  try {
    await api(`/api/incidents/${incidentId}/status`, {
      method: "POST",
      body: JSON.stringify({ status }),
    });
    showToast("Incident updated", `Marked as ${status}.`, "online");
  } catch (error) {
    showToast("Unable to update incident", error.message, "alert");
  }
  await pollIncidents();
  // Restore keyboard focus when the clicked button disappeared.
  const active = document.activeElement;
  if (!active || active === document.body) {
    const refs = state.alerts.get(String(incidentId));
    if (refs) {
      const target = refs.actions.querySelector("button") || refs.card;
      target.focus({ preventScroll: true });
    }
  }
}

async function openEvidence(incident) {
  ui.evidenceTitle.textContent = `${titleCase(incident.event_type)} evidence`;
  ui.evidenceImage.alt = `Evidence snapshot for ${titleCase(incident.event_type)} on ${incident.camera_name || incident.camera_id || "camera"}`;
  ui.evidenceMeta.textContent = "Loading evidence...";
  ui.evidenceImage.removeAttribute("src");
  if (state.evidenceObjectUrl) {
    URL.revokeObjectURL(state.evidenceObjectUrl);
    state.evidenceObjectUrl = null;
  }
  ui.evidenceDialog.showModal();
  try {
    const response = await fetch(`${API}/api/incidents/${incident.id}/evidence?t=${Date.now()}`);
    if (!response.ok) throw new Error("missing");
    const blob = await response.blob();
    if (!ui.evidenceDialog.open) return;
    state.evidenceObjectUrl = URL.createObjectURL(blob);
    ui.evidenceImage.onload = () => {
      ui.evidenceMeta.textContent = `${incident.camera_name || incident.camera_id || "System"} · ${incident.zone || "Global"} · ${incident.timestamp || ""}`;
    };
    ui.evidenceImage.onerror = () => {
      ui.evidenceMeta.textContent = "The evidence image file is missing or cannot be read.";
      ui.evidenceImage.removeAttribute("src");
    };
    ui.evidenceImage.src = state.evidenceObjectUrl;
  } catch (_error) {
    if (!ui.evidenceDialog.open) return;
    ui.evidenceMeta.textContent = "The evidence image file is missing or cannot be read.";
    ui.evidenceImage.removeAttribute("src");
  }
}

/* ------------------------------------------------------------- polling */

function setBackendStatus(ok) {
  state.backendOk = ok;
  ui.backendBanner.hidden = ok;
}

function scheduleCameraRefresh() {
  if (state.cameraRefreshTimer) return;
  state.cameraRefreshTimer = setTimeout(() => {
    state.cameraRefreshTimer = null;
    pollStatusAndCameras();
  }, 250);
}

async function pollStatusAndCameras() {
  try {
    const [status, camerasResponse] = await Promise.all([
      api("/api/status"),
      api("/api/cameras"),
    ]);
    setBackendStatus(true);
    state.status = status;
    state.cameras = camerasResponse.cameras || [];
    if (
      state.selectedCamera &&
      !state.cameras.some((camera) => camera.camera_id === state.selectedCamera)
    ) {
      state.selectedCamera = null;
    }
    if (
      state.pinnedCamera &&
      !state.cameras.some((camera) => camera.camera_id === state.pinnedCamera)
    ) {
      state.pinnedCamera = null;
    }
    renderHeader();
    renderMetrics();
    renderBanners();
    renderSidebar();
    renderGrid();
  } catch (_error) {
    setBackendStatus(false);
  }
}

async function pollIncidents() {
  try {
    const response = await api(`/api/incidents?source=${encodeURIComponent(state.source)}&limit=100`);
    const incidents = response.incidents || [];
    const counts = response.counts || state.counts;
    const key = JSON.stringify([state.source, incidents, counts]);
    state.counts = counts;
    if (key !== state.incidentsKey) {
      state.incidentsKey = key;
      state.incidents = incidents;
      renderAlerts();
    } else {
      updateAlertCounts();
    }
  } catch (_error) {
    ui.alertCounts.textContent = "Alerts unavailable while the backend is offline";
  }
}

async function pollEvents() {
  try {
    const response = await api(`/api/events?after=${state.eventsAfter}`, {}, 3000);
    const events = response.events || [];
    state.eventsAfter = Number(response.last || state.eventsAfter);
    if (!state.eventsPrimed) {
      state.eventsPrimed = true;
      return;
    }
    let refreshIncidents = false;
    let refreshCameras = false;
    for (const event of events) {
      if (event.kind === "alert") {
        const data = event.data || {};
        const severity = String(data.severity || "").toLowerCase();
        const isHigh = severity === "critical" || severity === "high";
        const title = `${titleCase(data.event_type)} detected`;
        const body = `${data.camera_name || data.camera_id || "Camera"}${data.zone ? ` · ${data.zone}` : ""}${data.source_type === "replay" ? " · replay (no WhatsApp)" : ""}`;
        const detail = isHigh ? String(data.recommendation || "") : "";
        showToast(title, body, isHigh ? "alert" : "online", detail);
        state.notifications.unshift({
          id: `${data.db_id || data.id || Date.now()}-${Date.now()}`,
          title,
          body,
          detail,
          tone: isHigh ? "alert" : "online",
          time: data.timestamp || new Date().toLocaleString(),
        });
        if (state.notifications.length > 50) state.notifications.length = 50;
        state.unreadNotifications += 1;
        updateNotificationBadge();
        if (ui.notificationsDialog.open) renderNotifications();
        refreshIncidents = true;
      } else if (event.kind === "error") {
        showToast("Alert processing error", event.data.message || "Unknown error", "alert");
        refreshIncidents = true;
      } else if (event.kind === "camera") {
        refreshCameras = true;
      }
    }
    if (refreshIncidents) pollIncidents();
    if (refreshCameras) scheduleCameraRefresh();
  } catch (_error) {
    /* next poll retries */
  }
}

/* ------------------------------------------------------------- dialogs */

function openAddCamera() {
  ui.addError.hidden = true;
  ui.addForm.reset();
  ui.detectedStatus.hidden = true;
  ui.detectedList.hidden = true;
  ui.detectedList.replaceChildren();
  ui.addDialog.showModal();
  ui.cameraName.focus();
  detectUsbCameras();
}

async function detectUsbCameras() {
  if (state.detecting) return;
  state.detecting = true;
  ui.detectButton.disabled = true;
  ui.detectButton.textContent = "Scanning…";
  try {
    const response = await api("/api/devices", {}, 40000);
    const devices = response.devices || [];
    const free = devices.filter((device) => device.detected === true);
    ui.detectedList.replaceChildren();
    for (const device of devices) {
      const item = make("li", "detected-item");
      const text = make("span", "detected-text");
      if (device.detected === true) {
        text.textContent = `USB camera ${device.index} — found on this computer`;
        const use = make("button", "button tinted small", "Use");
        use.type = "button";
        use.setAttribute("aria-label", `Use USB camera ${device.index}`);
        use.addEventListener("click", () => {
          ui.cameraSource.value = String(device.index);
          if (!ui.cameraName.value.trim()) ui.cameraName.value = `USB camera ${device.index}`;
          ui.cameraName.focus();
        });
        item.append(text, use);
      } else {
        text.textContent = `USB ${device.index} — added as ${device.camera_name}`;
        item.append(text);
      }
      ui.detectedList.append(item);
    }
    ui.detectedList.hidden = devices.length === 0;
    ui.detectedStatus.textContent =
      free.length > 0
        ? `${free.length} new USB camera${free.length === 1 ? "" : "s"} found. New USB cameras are added and connected automatically. Press Use to add one with a name you choose.`
        : "No new USB cameras found.";
    ui.detectedStatus.hidden = false;
  } catch (error) {
    ui.detectedStatus.textContent = `Camera scan failed: ${error.message}`;
    ui.detectedStatus.hidden = false;
  } finally {
    state.detecting = false;
    ui.detectButton.disabled = false;
    ui.detectButton.textContent = "Scan USB cameras";
  }
}

async function submitAddCamera(event) {
  event.preventDefault();
  const name = ui.cameraName.value.trim();
  const source = ui.cameraSource.value.trim();
  const location = ui.cameraLocation.value.trim();
  if (!name || !source) {
    ui.addError.textContent = name ? "Enter a camera source." : "Enter a camera name.";
    ui.addError.hidden = false;
    return;
  }
  ui.addError.hidden = true;
  ui.addSubmit.disabled = true;
  try {
    const response = await api(
      "/api/cameras",
      { method: "POST", body: JSON.stringify({ name, source, location, connect: true }) },
      12000
    );
    ui.addDialog.close();
    const cameraName = response.camera ? response.camera.name : name;
    if (response.connect_error) {
      showToast("Camera added, but connect failed", `${cameraName}: ${response.connect_error}`, "warn");
    } else {
      showToast("Camera added", `${cameraName} is connecting.`, "online");
    }
    await pollStatusAndCameras();
  } catch (error) {
    ui.addError.textContent = error.message;
    ui.addError.hidden = false;
  } finally {
    ui.addSubmit.disabled = false;
  }
}

function fillSettings(models, status) {
  ui.settingsPrimary.textContent =
    models.loaded_primary ||
    (models.state === "unavailable" ? "Failed to load" : "Loading…");
  ui.settingsFire.textContent =
    models.loaded_fire_smoke ||
    (models.fire_smoke_failed
      ? "Failed to load"
      : models.fire_smoke_loading
        ? "Loading…"
        : "Not configured");
  const capabilities = (status && status.models && status.models.capabilities) || models.capabilities || {};
  const available = Object.entries(capabilities)
    .filter(([, ok]) => ok)
    .map(([name]) => titleCase(name));
  const missing = Object.entries(capabilities)
    .filter(([, ok]) => !ok)
    .map(([name]) => titleCase(name));
  ui.settingsCapabilities.textContent = Object.keys(capabilities).length
    ? `Available: ${available.join(", ") || "none"}. Unavailable: ${missing.join(", ") || "none"}.`
    : models.state === "unavailable"
      ? "Detection models failed to load."
      : "Model capabilities are still loading.";
  ui.settingsMode.textContent = status && status.mode_label ? status.mode_label : "Standby";
  if (status && status.sms_enabled) {
    ui.settingsSms.textContent = status.replay_cameras > 0
      ? "Live cameras only (replay and demo never notify)"
      : "Enabled for live incidents";
  } else {
    ui.settingsSms.textContent = "Disabled";
  }
  ui.settingsBackend.textContent = API;
}

function openSettings() {
  if (state.status) fillSettings(state.status.models || {}, state.status);
  ui.settingsDialog.showModal();
}

/* ------------------------------------------------------------- restricted zone */

function zoneNumber(value) {
  if (value === "" || value === null || value === undefined) return null;
  const number = Number(value);
  return Number.isFinite(number) ? Math.min(100, Math.max(0, number)) : null;
}

function zoneInputs() {
  return {
    x1: zoneNumber(ui.zoneX1.value),
    y1: zoneNumber(ui.zoneY1.value),
    x2: zoneNumber(ui.zoneX2.value),
    y2: zoneNumber(ui.zoneY2.value),
  };
}

function syncZoneBox() {
  const values = zoneInputs();
  if (values.x1 === null || values.y1 === null || values.x2 === null || values.y2 === null) {
    ui.zoneBox.hidden = true;
    return;
  }
  const left = Math.min(values.x1, values.x2);
  const right = Math.max(values.x1, values.x2);
  const top = Math.min(values.y1, values.y2);
  const bottom = Math.max(values.y1, values.y2);
  ui.zoneBox.hidden = false;
  ui.zoneBox.style.left = `${left}%`;
  ui.zoneBox.style.top = `${top}%`;
  ui.zoneBox.style.width = `${Math.max(0, right - left)}%`;
  ui.zoneBox.style.height = `${Math.max(0, bottom - top)}%`;
}

function setZoneInputs(zone) {
  if (!zone) {
    ui.zoneX1.value = "";
    ui.zoneY1.value = "";
    ui.zoneX2.value = "";
    ui.zoneY2.value = "";
  } else {
    ui.zoneX1.value = String(zone.x1);
    ui.zoneY1.value = String(zone.y1);
    ui.zoneX2.value = String(zone.x2);
    ui.zoneY2.value = String(zone.y2);
  }
  syncZoneBox();
}

function applyZoneValues(x1, y1, x2, y2) {
  const round = (value) => Math.round(value * 10) / 10;
  ui.zoneX1.value = String(round(Math.min(x1, x2)));
  ui.zoneY1.value = String(round(Math.min(y1, y2)));
  ui.zoneX2.value = String(round(Math.max(x1, x2)));
  ui.zoneY2.value = String(round(Math.max(y1, y2)));
  syncZoneBox();
}

function releaseZoneImage() {
  if (state.zoneObjectUrl) {
    URL.revokeObjectURL(state.zoneObjectUrl);
    state.zoneObjectUrl = null;
  }
  ui.zoneImage.removeAttribute("src");
}

async function loadZoneSnapshot(cameraId) {
  try {
    const response = await fetch(`${API}/api/cameras/${encodeURIComponent(cameraId)}/snapshot?t=${Date.now()}`);
    if (!response.ok) throw new Error("No frame yet");
    const blob = await response.blob();
    if (state.zoneCameraId !== cameraId || !ui.zoneDialog.open) return;
    releaseZoneImage();
    state.zoneObjectUrl = URL.createObjectURL(blob);
    ui.zoneImage.onload = () => {
      ui.zoneImageEmpty.hidden = true;
    };
    ui.zoneImage.src = state.zoneObjectUrl;
    ui.zoneImage.hidden = false;
    ui.zoneImageEmpty.hidden = true;
  } catch (_error) {
    if (state.zoneCameraId !== cameraId) return;
    ui.zoneImage.hidden = true;
    ui.zoneImageEmpty.hidden = false;
  }
}

function openZoneDialog(camera) {
  state.zoneCameraId = camera.camera_id;
  ui.zoneTitle.textContent = `Restricted zone — ${camera.name}`;
  ui.zoneError.hidden = true;
  ui.zoneName.value = camera.zone ? camera.zone.name : "";
  setZoneInputs(camera.zone || null);
  ui.zoneClear.disabled = !camera.zone;
  ui.zoneImage.hidden = true;
  ui.zoneImageEmpty.hidden = true;
  releaseZoneImage();
  ui.zoneDialog.showModal();
  loadZoneSnapshot(camera.camera_id);
  (camera.zone ? ui.zoneName : ui.zoneX1).focus();
}

function showZoneError(message) {
  ui.zoneError.textContent = message;
  ui.zoneError.hidden = false;
}

async function saveZone() {
  const cameraId = state.zoneCameraId;
  if (!cameraId) return;
  const values = zoneInputs();
  if (values.x1 === null || values.y1 === null || values.x2 === null || values.y2 === null) {
    showZoneError("Enter all four box edges, or draw a box on the camera picture.");
    return;
  }
  const zone = {
    name: ui.zoneName.value.trim() || "Restricted Zone",
    x1: Math.min(values.x1, values.x2),
    y1: Math.min(values.y1, values.y2),
    x2: Math.max(values.x1, values.x2),
    y2: Math.max(values.y1, values.y2),
  };
  if (zone.x2 - zone.x1 < 2 || zone.y2 - zone.y1 < 2) {
    showZoneError("The zone must be at least 2% wide and 2% tall.");
    return;
  }
  ui.zoneError.hidden = true;
  ui.zoneSave.disabled = true;
  try {
    await api(`/api/cameras/${encodeURIComponent(cameraId)}/zone`, {
      method: "POST",
      body: JSON.stringify(zone),
    });
    ui.zoneDialog.close();
    showToast("Restricted zone saved", `${zone.name} · box ${zone.x1}%–${zone.x2}% wide, ${zone.y1}%–${zone.y2}% tall.`, "online");
    await pollStatusAndCameras();
  } catch (error) {
    showZoneError(error.message);
  } finally {
    ui.zoneSave.disabled = false;
  }
}

async function clearZone() {
  const cameraId = state.zoneCameraId;
  if (!cameraId) return;
  ui.zoneClear.disabled = true;
  try {
    await api(`/api/cameras/${encodeURIComponent(cameraId)}/zone`, {
      method: "POST",
      body: JSON.stringify({ clear: true }),
    });
    ui.zoneDialog.close();
    showToast("Restricted zone removed", "", "online");
    await pollStatusAndCameras();
  } catch (error) {
    showZoneError(error.message);
  } finally {
    ui.zoneClear.disabled = false;
  }
}

function bindZoneCanvas() {
  const canvas = ui.zoneCanvas;
  let dragStart = null;
  const point = (event) => {
    const rect = ui.zoneImage.getBoundingClientRect();
    const x = ((event.clientX - rect.left) / rect.width) * 100;
    const y = ((event.clientY - rect.top) / rect.height) * 100;
    return [Math.min(100, Math.max(0, x)), Math.min(100, Math.max(0, y))];
  };
  canvas.addEventListener("pointerdown", (event) => {
    if (ui.zoneImage.hidden || !ui.zoneImage.naturalWidth) return;
    dragStart = point(event);
    try {
      canvas.setPointerCapture(event.pointerId);
    } catch (_error) {
      /* ignore */
    }
    event.preventDefault();
    applyZoneValues(dragStart[0], dragStart[1], dragStart[0], dragStart[1]);
  });
  canvas.addEventListener("pointermove", (event) => {
    if (!dragStart) return;
    const [x, y] = point(event);
    applyZoneValues(dragStart[0], dragStart[1], x, y);
  });
  const finish = (event) => {
    if (!dragStart) return;
    dragStart = null;
    try {
      canvas.releasePointerCapture(event.pointerId);
    } catch (_error) {
      /* ignore */
    }
  };
  canvas.addEventListener("pointerup", finish);
  canvas.addEventListener("pointercancel", finish);
  for (const input of [ui.zoneX1, ui.zoneY1, ui.zoneX2, ui.zoneY2]) {
    input.addEventListener("input", syncZoneBox);
  }
}

/* ------------------------------------------------------------- controls */

function setSidebarVisible(visible) {
  ui.app.classList.toggle("sidebar-hidden", !visible);
  ui.sidebarToggle.setAttribute("aria-pressed", visible ? "true" : "false");
  ui.sidebarToggle.setAttribute("aria-label", visible ? "Hide cameras panel" : "Show cameras panel");
}

function toggleSidebar() {
  setSidebarVisible(ui.app.classList.contains("sidebar-hidden"));
}

function toggleInspector() {
  ui.app.classList.toggle("inspector-hidden");
}

function setLayout(layout) {
  if (!LAYOUT_CAPACITY[layout]) return;
  state.layout = layout;
  ui.grid.dataset.layout = layout;
  for (const button of document.querySelectorAll(".layout-control .segment")) {
    button.setAttribute("aria-checked", button.dataset.layout === layout ? "true" : "false");
  }
  renderGrid();
}

function setSource(source) {
  state.source = source;
  state.incidentsKey = "";
  for (const button of document.querySelectorAll(".inspector-filters .segment")) {
    button.setAttribute("aria-checked", button.dataset.source === source ? "true" : "false");
  }
  updateAlertCounts();
  pollIncidents();
}

async function connectAll() {
  try {
    const response = await api("/api/cameras/connect-all", { method: "POST", body: "{}" }, 20000);
    const errors = (response && response.errors) || [];
    if (errors.length > 0) {
      showToast(
        `${errors.length} camera${errors.length === 1 ? "" : "s"} failed to start`,
        errors.map((item) => `${item.camera_id}: ${item.error}`).join("; "),
        "warn"
      );
    }
  } catch (error) {
    showToast("Unable to connect cameras", error.message, "alert");
  }
  await pollStatusAndCameras();
}

async function disconnectAll() {
  try {
    await api("/api/cameras/disconnect-all", { method: "POST", body: "{}" }, 20000);
  } catch (error) {
    showToast("Unable to disconnect cameras", error.message, "alert");
  }
  await pollStatusAndCameras();
}

function handleMenuAction(action) {
  switch (action) {
    case "add-camera":
      openAddCamera();
      break;
    case "connect-all":
      connectAll();
      break;
    case "disconnect-all":
      disconnectAll();
      break;
    case "toggle-sidebar":
      toggleSidebar();
      break;
    case "toggle-inspector":
      toggleInspector();
      break;
    case "open-settings":
      openSettings();
      break;
    case "open-evidence-folder":
      if (window.desktop && window.desktop.openEvidenceFolder) window.desktop.openEvidenceFolder();
      break;
    default:
      break;
  }
}

function bindEvents() {
  ui.sidebarToggle.addEventListener("click", toggleSidebar);
  ui.sidebarAdd.addEventListener("click", openAddCamera);
  ui.addButton.addEventListener("click", openAddCamera);
  ui.emptyAdd.addEventListener("click", openAddCamera);
  ui.connectAll.addEventListener("click", connectAll);
  ui.disconnectAll.addEventListener("click", disconnectAll);
  ui.refreshAlerts.addEventListener("click", pollIncidents);

  for (const button of document.querySelectorAll(".layout-control .segment")) {
    button.addEventListener("click", () => setLayout(button.dataset.layout));
  }
  for (const button of document.querySelectorAll(".inspector-filters .segment")) {
    button.addEventListener("click", () => setSource(button.dataset.source));
  }

  ui.alertSearch.addEventListener("input", () => {
    state.search = ui.alertSearch.value;
    renderAlerts();
  });

  ui.addForm.addEventListener("submit", submitAddCamera);
  ui.addCancel.addEventListener("click", () => ui.addDialog.close());
  ui.detectButton.addEventListener("click", detectUsbCameras);
  ui.zoneSave.addEventListener("click", saveZone);
  ui.zoneClear.addEventListener("click", clearZone);
  ui.zoneCancel.addEventListener("click", () => ui.zoneDialog.close());
  ui.zoneDialog.addEventListener("close", () => {
    state.zoneCameraId = null;
    releaseZoneImage();
  });
  bindZoneCanvas();
  ui.evidenceClose.addEventListener("click", () => ui.evidenceDialog.close());
  ui.evidenceDialog.addEventListener("close", () => {
    ui.evidenceImage.removeAttribute("src");
    if (state.evidenceObjectUrl) {
      URL.revokeObjectURL(state.evidenceObjectUrl);
      state.evidenceObjectUrl = null;
    }
  });
  ui.notificationsButton.addEventListener("click", () => {
    state.unreadNotifications = 0;
    updateNotificationBadge();
    renderNotifications();
    ui.notificationsDialog.showModal();
  });
  ui.notificationsClose.addEventListener("click", () => ui.notificationsDialog.close());
  ui.notificationsClear.addEventListener("click", () => {
    state.notifications = [];
    state.unreadNotifications = 0;
    updateNotificationBadge();
    renderNotifications();
  });
  ui.settingsClose.addEventListener("click", () => ui.settingsDialog.close());
  ui.settingsOpenEvidence.addEventListener("click", () => {
    if (window.desktop && window.desktop.openEvidenceFolder) window.desktop.openEvidenceFolder();
  });

  if (window.desktop && window.desktop.onMenuAction) {
    window.desktop.onMenuAction(handleMenuAction);
  }
}

function startPolling() {
  pollStatusAndCameras();
  pollIncidents();
  pollEvents();
  setInterval(pollStatusAndCameras, POLL_STATUS_MS);
  setInterval(pollIncidents, POLL_INCIDENTS_MS);
  setInterval(pollEvents, POLL_EVENTS_MS);
}

bindEvents();
setLayout(state.layout);
preview.start();
startPolling();
