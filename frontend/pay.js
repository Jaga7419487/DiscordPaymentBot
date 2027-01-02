import {
  MAX_BATCH_ENTRIES,
  applyScopeChangeToEntries,
  computeBatchSummary,
  evaluateAmountExpression,
  parsePriceInput,
  roundAmount,
} from "./math.js";

const POLL_INTERVAL_MS = 2500;
const FALLBACK_CURRENCY = "HKD";
const MIN_ZOOM = 1;
const MAX_ZOOM = 5;
const ZOOM_STEP = 1.35;

const DOUBLE_TAP_DELAY_MS = 280;
const DOUBLE_TAP_MAX_DIST_PX = 28;
const TAP_MOVE_THRESHOLD_PX = 10;

const MAX_IMAGE_EDGE_PX = 2048;
const MAX_UNCOMPRESSED_BYTES = 3 * 1024 * 1024;
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;
const JPEG_QUALITY = 0.85;

const dom = {
  statusScreen: document.getElementById("status-screen"),
  statusIcon: document.getElementById("status-icon"),
  statusTitle: document.getElementById("status-title"),
  statusMessage: document.getElementById("status-message"),
  statusRetryBtn: document.getElementById("status-retry-btn"),

  workspace: document.getElementById("workspace"),
  receiptStage: document.getElementById("receipt-stage"),
  receiptCanvas: document.getElementById("receipt-canvas"),
  receiptImg: document.getElementById("receipt-img"),
  receiptEmpty: document.getElementById("receipt-empty"),
  receiptPhotoLabel: document.getElementById("receipt-photo-label"),
  zoomOutBtn: document.getElementById("zoom-out"),
  zoomInBtn: document.getElementById("zoom-in"),
  zoomResetBtn: document.getElementById("zoom-reset"),
  zoomLevel: document.getElementById("zoom-level"),
  presetButtons: Array.from(document.querySelectorAll("[data-preset-btn]")),

  submittedPanel: document.getElementById("submitted-panel"),
  submittedTitle: document.getElementById("submitted-title"),
  submittedWarningBanner: document.getElementById("submitted-warning-banner"),
  submittedWarningText: document.getElementById("submitted-warning-text"),
  submittedMeta: document.getElementById("submitted-meta"),
  submittedEntries: document.getElementById("submitted-entries"),

  editorForm: document.getElementById("editor-form"),
  payScopeBadge: document.getElementById("pay-scope-badge"),
  submitErrorBanner: document.getElementById("submit-error-banner"),
  submitErrorText: document.getElementById("submit-error-text"),
  dismissSubmitErrorBtn: document.getElementById("dismiss-submit-error"),

  scopeCard: document.getElementById("scope-card"),
  scopeSelect: document.getElementById("scope-select"),
  entriesList: document.getElementById("entries-list"),
  addEntryBtn: document.getElementById("add-entry-btn"),
  validationBanner: document.getElementById("validation-banner"),

  desktopBreakdownMeta: document.getElementById("desktop-breakdown-meta"),
  desktopBreakdownList: document.getElementById("desktop-breakdown-list"),

  footerRegion: document.getElementById("footer-region"),
  breakdownDrawer: document.getElementById("breakdown-drawer"),
  drawerCurrencyNote: document.getElementById("drawer-currency-note"),
  drawerBreakdownList: document.getElementById("drawer-breakdown-list"),
  summaryToggleBtn: document.getElementById("summary-toggle-btn"),
  summaryPrimary: document.getElementById("summary-primary"),
  summarySecondary: document.getElementById("summary-secondary"),
  submitBtn: document.getElementById("submit-btn"),
  submitSpinner: document.getElementById("submit-spinner"),
  submitBtnLabel: document.getElementById("submit-btn-label"),
};

let nextEntryUid = 1;
let nextItemUid = 1;

const activeObjectUrls = new Set();

const state = {
  sessionId: null,
  session: null,
  scopes: [],
  ledgerId: "main",
  activeScopeName: "Server",
  unifiedCurrency: FALLBACK_CURRENCY,
  users: [],
  defaultPayer: "",
  supportedCurrencies: [FALLBACK_CURRENCY],
  entries: [],
  entryRefs: new Map(),
  activePhotoEntryUid: null,
  currentImageUrl: "",
  submitting: false,
  drawerOpen: false,
  preset: "split",
  pollTimer: null,
};

const viewer = {
  scale: 1,
  tx: 0,
  ty: 0,
  pointers: new Map(),
  dragStartX: 0,
  dragStartY: 0,
  dragOrigTx: 0,
  dragOrigTy: 0,
  pinchStartDist: 0,
  pinchStartScale: 1,
  pinchStartTx: 0,
  pinchStartTy: 0,
  pinchStartMidX: 0,
  pinchStartMidY: 0,
  lastTapTime: 0,
  lastTapX: 0,
  lastTapY: 0,
  tapCandidate: null,
};

/* ---------- Utilities ---------- */

function formatMoney(amount) {
  const rounded = roundAmount(amount, 3);
  const hasThirdDecimal =
    Math.abs(rounded * 100 - Math.round(rounded * 100)) > 1e-6;
  return hasThirdDecimal ? rounded.toFixed(3) : rounded.toFixed(2);
}

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

function hasExpressionOperator(raw) {
  if (typeof raw !== "string") {
    return false;
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return false;
  }
  const rest =
    trimmed.startsWith("+") || trimmed.startsWith("-")
      ? trimmed.slice(1).trimStart()
      : trimmed;
  return /[+\-*/()（）]/.test(rest);
}

function createTrackedObjectUrl(blob) {
  const url = URL.createObjectURL(blob);
  activeObjectUrls.add(url);
  return url;
}

function revokeTrackedObjectUrl(url) {
  if (!url) {
    return;
  }
  if (activeObjectUrls.has(url)) {
    activeObjectUrls.delete(url);
  }
  try {
    URL.revokeObjectURL(url);
  } catch {
    // Ignore revoke errors
  }
}

function revokeAllObjectUrls() {
  for (const url of Array.from(activeObjectUrls)) {
    revokeTrackedObjectUrl(url);
  }
}

function resolveImageMimeType(file) {
  const raw = typeof file?.type === "string" ? file.type.trim().toLowerCase() : "";
  if (raw.startsWith("image/")) {
    return raw;
  }
  const name = typeof file?.name === "string" ? file.name.toLowerCase() : "";
  if (name.endsWith(".png")) {
    return "image/png";
  }
  if (name.endsWith(".webp")) {
    return "image/webp";
  }
  if (name.endsWith(".gif")) {
    return "image/gif";
  }
  if (name.endsWith(".heic")) {
    return "image/heic";
  }
  if (name.endsWith(".heif")) {
    return "image/heif";
  }
  return "image/jpeg";
}

function sanitizeAsciiFilename(rawName) {
  if (typeof rawName !== "string" || !rawName.trim()) {
    return "receipt.jpg";
  }
  const base = rawName.replaceAll("\\", "/").split("/").pop() || "";
  const dotIdx = base.lastIndexOf(".");
  const stemRaw = dotIdx > 0 ? base.slice(0, dotIdx) : base;
  const extRaw = dotIdx > 0 ? base.slice(dotIdx + 1) : "";
  const cleanStem = stemRaw.replace(/[^A-Za-z0-9_-]+/g, "_").replace(/^[._-]+|[._-]+$/g, "");
  const cleanExt = extRaw.replace(/[^A-Za-z0-9]+/g, "").toLowerCase();
  const suffix = cleanExt && cleanExt.length <= 10 ? `.${cleanExt}` : ".jpg";
  const finalStem = (cleanStem || "receipt").slice(0, Math.max(1, 80 - suffix.length));
  return `${finalStem}${suffix}`;
}

function replaceExtensionWithJpg(rawName) {
  const clean = sanitizeAsciiFilename(rawName);
  const dotIdx = clean.lastIndexOf(".");
  const stem = dotIdx > 0 ? clean.slice(0, dotIdx) : clean;
  return `${stem || "receipt"}.jpg`;
}

function createItemRow({
  name = "",
  price = null,
  owners = [],
  touched = false,
} = {}) {
  let sign = 1;
  let priceText = "";
  if (typeof price === "number" && Number.isFinite(price) && price !== 0) {
    sign = price < 0 ? -1 : 1;
    priceText = String(Math.abs(price));
  }
  return {
    uid: `item_${nextItemUid++}`,
    name: typeof name === "string" ? name : "",
    sign,
    priceText,
    owners: Array.isArray(owners) ? [...owners] : [],
    touched: Boolean(touched),
  };
}

function isBlankItemRow(row) {
  return (
    !row.name.trim() &&
    !row.priceText.trim() &&
    row.owners.length === 0 &&
    row.sign === 1
  );
}

function getOrderedUsers() {
  if (state.defaultPayer && state.users.includes(state.defaultPayer)) {
    return [
      state.defaultPayer,
      ...state.users.filter((u) => u !== state.defaultPayer),
    ];
  }
  return [...state.users];
}

function createPaymentEntry() {
  const currency = state.supportedCurrencies.includes(state.unifiedCurrency)
    ? state.unifiedCurrency
    : state.supportedCurrencies[0] || FALLBACK_CURRENCY;
  return {
    uid: `entry_${nextEntryUid++}`,
    type: "direct", // "direct" (!pm-style Owe / Pay back) | "owe" (itemized receipt split)
    operation: "owe", // "owe" | "payback" (for direct entries)
    currency,
    currencyTouched: false,
    serviceCharge: false,
    serviceChargeTouched: false,
    // Direct (!pm-style) fields
    payers: [],
    payee: "",
    amountText: "",
    reason: "",
    paybackTouched: false,
    // Receipt-split (itemized) fields
    payer: state.defaultPayer,
    title: "",
    items: [createItemRow()],
    // Receipt upload fields
    uploadId: null,
    photoObjectUrl: null,
    photoFilename: "",
    scanState: "idle", // "idle" | "scanning" | "warn"
    scanError: "",
    scanAbortController: null,
    scanRequestSeq: 0,
  };
}

function isRowNegative(row) {
  const parsed = parsePriceInput(row.priceText, row.sign);
  if (parsed !== null && parsed < 0) {
    return true;
  }
  return row.sign < 0;
}

/* ---------- Full-Screen Status & Polling (only for SUBMITTING) ---------- */

function stopPolling() {
  if (state.pollTimer !== null) {
    window.clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

function showStatusScreen({
  title,
  message,
  kind = "error",
  showRetry = false,
}) {
  dom.workspace.hidden = true;
  dom.statusScreen.hidden = false;

  dom.statusTitle.textContent = title;
  dom.statusMessage.textContent = message;
  dom.statusRetryBtn.hidden = !showRetry;

  dom.statusIcon.className = "status-icon";
  dom.statusIcon.replaceChildren();

  if (kind === "loading") {
    const spinner = document.createElement("div");
    spinner.className = "spinner";
    dom.statusIcon.appendChild(spinner);
  } else if (kind === "expired") {
    dom.statusIcon.classList.add("is-warn");
    dom.statusIcon.textContent = "⏱";
  } else {
    dom.statusIcon.classList.add("is-error");
    dom.statusIcon.textContent = "!";
  }
}

function showWorkspace() {
  dom.statusScreen.hidden = true;
  dom.workspace.hidden = false;
}

async function pollSessionOnce() {
  if (!state.sessionId) {
    return;
  }
  try {
    const resp = await fetch(
      `/api/sessions/${encodeURIComponent(state.sessionId)}`,
      {
        headers: { Accept: "application/json" },
        cache: "no-store",
      }
    );

    if (resp.status === 404) {
      stopPolling();
      showStatusScreen({
        title: "Session not found",
        message: "This payment link is invalid or has already been removed.",
        kind: "error",
      });
      return;
    }

    if (resp.status === 410) {
      stopPolling();
      let detail =
        "This payment link has expired. Mention the bot in Discord again to open a new form.";
      try {
        const body = await resp.json();
        if (typeof body?.detail === "string" && body.detail.trim()) {
          detail = body.detail.trim();
        }
      } catch {
        // Use fallback message
      }
      showStatusScreen({
        title: "This session has expired",
        message: detail,
        kind: "expired",
      });
      return;
    }

    if (!resp.ok) {
      return;
    }

    const session = await resp.json();
    state.session = session;
    if (session.status === "SUBMITTED") {
      stopPolling();
      state.submitting = false;
      renderSubmittedView(session);
    } else if (session.status === "SUBMITTING") {
      if (state.entries.length > 0 && !dom.editorForm.hidden) {
        recomputeAndRenderSummary();
      }
      startSubmittingPoll();
    } else if (session.status === "READY") {
      stopPolling();
      state.submitting = false;
      if (state.entries.length === 0) {
        hydrateEditorFromSession(session);
      } else {
        showWorkspace();
        dom.submittedPanel.hidden = true;
        dom.editorForm.hidden = false;
        dom.footerRegion.hidden = false;
        recomputeAndRenderSummary();
      }
    }
  } catch {
    // Keep polling until retry or unload
  }
}

function startSubmittingPoll() {
  if (state.pollTimer !== null) {
    return;
  }
  state.pollTimer = window.setInterval(() => {
    pollSessionOnce();
  }, POLL_INTERVAL_MS);
}

/* ---------- Receipt Photo Pane & Zoom/Pan Viewer ---------- */

function clampViewerTranslation() {
  if (viewer.scale <= 1.001) {
    viewer.scale = 1;
    viewer.tx = 0;
    viewer.ty = 0;
    return;
  }
  const rect = dom.receiptCanvas.getBoundingClientRect();
  const maxX = Math.max(
    80,
    (rect.width * (viewer.scale - 1)) / 2 + rect.width * 0.25
  );
  const maxY = Math.max(
    80,
    (rect.height * (viewer.scale - 1)) / 2 + rect.height * 0.25
  );
  viewer.tx = clamp(viewer.tx, -maxX, maxX);
  viewer.ty = clamp(viewer.ty, -maxY, maxY);
}

function applyViewerTransform() {
  clampViewerTranslation();
  dom.receiptImg.style.transform = `translate3d(${viewer.tx}px, ${viewer.ty}px, 0) scale(${viewer.scale})`;
  dom.zoomLevel.textContent = `${Math.round(viewer.scale * 100)}%`;
  dom.zoomOutBtn.disabled = viewer.scale <= MIN_ZOOM + 0.01;
  dom.zoomInBtn.disabled = viewer.scale >= MAX_ZOOM - 0.01;
}

function resetViewer() {
  viewer.scale = 1;
  viewer.tx = 0;
  viewer.ty = 0;
  applyViewerTransform();
}

function zoomByFactor(factor, anchorClientX = null, anchorClientY = null) {
  const prevScale = viewer.scale;
  const nextScale = clamp(prevScale * factor, MIN_ZOOM, MAX_ZOOM);
  if (Math.abs(nextScale - prevScale) < 0.001) {
    return;
  }

  if (anchorClientX !== null && anchorClientY !== null) {
    const rect = dom.receiptCanvas.getBoundingClientRect();
    const cx = anchorClientX - (rect.left + rect.width / 2);
    const cy = anchorClientY - (rect.top + rect.height / 2);
    const ratio = nextScale / prevScale;
    viewer.tx = cx - (cx - viewer.tx) * ratio;
    viewer.ty = cy - (cy - viewer.ty) * ratio;
  } else {
    const ratio = nextScale / prevScale;
    viewer.tx *= ratio;
    viewer.ty *= ratio;
  }

  viewer.scale = nextScale;
  applyViewerTransform();
}

function getTwoPointerMetrics() {
  const pts = Array.from(viewer.pointers.values());
  const [p1, p2] = pts;
  const dx = p2.x - p1.x;
  const dy = p2.y - p1.y;
  return {
    dist: Math.hypot(dx, dy),
    midX: (p1.x + p2.x) / 2,
    midY: (p1.y + p2.y) / 2,
  };
}

function setReceiptPreset(preset) {
  state.preset = preset;
  dom.workspace.dataset.preset = preset;
  if (preset === "full" && state.drawerOpen) {
    setDrawerOpen(false);
  }
  for (const btn of dom.presetButtons) {
    const active = btn.dataset.presetBtn === preset;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-pressed", String(active));
  }
  applyViewerTransform();
}

function initViewerControls() {
  dom.receiptImg.addEventListener("error", () => {
    dom.receiptImg.hidden = true;
    dom.receiptEmpty.hidden = false;
  });

  dom.receiptImg.addEventListener("load", () => {
    dom.receiptImg.hidden = false;
    dom.receiptEmpty.hidden = true;
  });

  dom.zoomInBtn.addEventListener("click", () => zoomByFactor(ZOOM_STEP));
  dom.zoomOutBtn.addEventListener("click", () => zoomByFactor(1 / ZOOM_STEP));
  dom.zoomResetBtn.addEventListener("click", () => resetViewer());

  dom.receiptCanvas.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 && event.pointerType === "mouse") {
      return;
    }
    dom.receiptCanvas.setPointerCapture(event.pointerId);
    viewer.pointers.set(event.pointerId, {
      x: event.clientX,
      y: event.clientY,
    });

    if (viewer.pointers.size === 1) {
      viewer.tapCandidate = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        moved: false,
      };
      viewer.dragStartX = event.clientX;
      viewer.dragStartY = event.clientY;
      viewer.dragOrigTx = viewer.tx;
      viewer.dragOrigTy = viewer.ty;
      if (viewer.scale > 1) {
        dom.receiptCanvas.classList.add("is-dragging");
      }
    } else if (viewer.pointers.size === 2) {
      viewer.tapCandidate = null;
      viewer.lastTapTime = 0;
      dom.receiptCanvas.classList.remove("is-dragging");
      const { dist, midX, midY } = getTwoPointerMetrics();
      viewer.pinchStartDist = Math.max(dist, 1);
      viewer.pinchStartScale = viewer.scale;
      viewer.pinchStartTx = viewer.tx;
      viewer.pinchStartTy = viewer.ty;
      viewer.pinchStartMidX = midX;
      viewer.pinchStartMidY = midY;
    } else {
      viewer.tapCandidate = null;
      viewer.lastTapTime = 0;
    }
  });

  dom.receiptCanvas.addEventListener("pointermove", (event) => {
    if (!viewer.pointers.has(event.pointerId)) {
      return;
    }
    viewer.pointers.set(event.pointerId, {
      x: event.clientX,
      y: event.clientY,
    });

    if (
      viewer.tapCandidate &&
      viewer.tapCandidate.pointerId === event.pointerId &&
      !viewer.tapCandidate.moved
    ) {
      const movedDist = Math.hypot(
        event.clientX - viewer.tapCandidate.startX,
        event.clientY - viewer.tapCandidate.startY
      );
      if (movedDist > TAP_MOVE_THRESHOLD_PX) {
        viewer.tapCandidate.moved = true;
      }
    }

    if (viewer.pointers.size === 1 && viewer.scale > 1) {
      viewer.tx = viewer.dragOrigTx + (event.clientX - viewer.dragStartX);
      viewer.ty = viewer.dragOrigTy + (event.clientY - viewer.dragStartY);
      applyViewerTransform();
    } else if (viewer.pointers.size === 2) {
      const { dist, midX, midY } = getTwoPointerMetrics();
      const nextScale = clamp(
        viewer.pinchStartScale * (dist / viewer.pinchStartDist),
        MIN_ZOOM,
        MAX_ZOOM
      );
      const rect = dom.receiptCanvas.getBoundingClientRect();
      const startCx = viewer.pinchStartMidX - (rect.left + rect.width / 2);
      const startCy = viewer.pinchStartMidY - (rect.top + rect.height / 2);
      const ratio = nextScale / viewer.pinchStartScale;
      const panDx = midX - viewer.pinchStartMidX;
      const panDy = midY - viewer.pinchStartMidY;

      viewer.scale = nextScale;
      viewer.tx = startCx - (startCx - viewer.pinchStartTx) * ratio + panDx;
      viewer.ty = startCy - (startCy - viewer.pinchStartTy) * ratio + panDy;
      applyViewerTransform();
    }
  });

  const handlePointerEnd = (event) => {
    const isCancel = event.type === "pointercancel";
    const candidate = viewer.tapCandidate;

    viewer.pointers.delete(event.pointerId);
    dom.receiptCanvas.classList.remove("is-dragging");

    if (viewer.pointers.size === 1) {
      const remaining = Array.from(viewer.pointers.values())[0];
      viewer.dragStartX = remaining.x;
      viewer.dragStartY = remaining.y;
      viewer.dragOrigTx = viewer.tx;
      viewer.dragOrigTy = viewer.ty;
      viewer.tapCandidate = null;
      return;
    }

    if (viewer.pointers.size === 0) {
      viewer.tapCandidate = null;
      if (isCancel || !candidate || candidate.pointerId !== event.pointerId) {
        viewer.lastTapTime = 0;
        return;
      }

      if (candidate.moved) {
        viewer.lastTapTime = 0;
        return;
      }

      const now = Date.now();
      const tapDist = Math.hypot(
        event.clientX - viewer.lastTapX,
        event.clientY - viewer.lastTapY
      );
      if (
        viewer.lastTapTime > 0 &&
        now - viewer.lastTapTime < DOUBLE_TAP_DELAY_MS &&
        tapDist <= DOUBLE_TAP_MAX_DIST_PX
      ) {
        viewer.lastTapTime = 0;
        if (viewer.scale > 1.2) {
          resetViewer();
        } else {
          zoomByFactor(2.25, event.clientX, event.clientY);
        }
      } else {
        viewer.lastTapTime = now;
        viewer.lastTapX = event.clientX;
        viewer.lastTapY = event.clientY;
      }
    }
  };

  dom.receiptCanvas.addEventListener("pointerup", handlePointerEnd);
  dom.receiptCanvas.addEventListener("pointercancel", handlePointerEnd);

  dom.receiptCanvas.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      const factor = event.deltaY < 0 ? 1.15 : 1 / 1.15;
      zoomByFactor(factor, event.clientX, event.clientY);
    },
    { passive: false }
  );

  for (const btn of dom.presetButtons) {
    btn.addEventListener("click", () => {
      const preset = btn.dataset.presetBtn;
      if (!preset) {
        return;
      }
      setReceiptPreset(preset);
    });
  }
}

function syncReceiptPhotoPane({ revealIfHidden = false } = {}) {
  let targetEntry = state.entries.find(
    (entry) =>
      entry.uid === state.activePhotoEntryUid &&
      entry.type === "owe" &&
      Boolean(entry.photoObjectUrl)
  );
  if (!targetEntry) {
    targetEntry =
      state.entries.find(
        (entry) => entry.type === "owe" && Boolean(entry.photoObjectUrl)
      ) || null;
  }

  state.activePhotoEntryUid = targetEntry ? targetEntry.uid : null;

  if (!targetEntry) {
    dom.workspace.dataset.hasPhoto = "false";
    state.currentImageUrl = "";
    dom.receiptImg.hidden = true;
    dom.receiptImg.removeAttribute("src");
    dom.receiptEmpty.hidden = true;
    dom.receiptPhotoLabel.hidden = true;
    syncAllPhotoButtons();
    return;
  }

  dom.workspace.dataset.hasPhoto = "true";
  if (revealIfHidden && state.preset === "hide") {
    setReceiptPreset("split");
  }

  const entryIndex = state.entries.indexOf(targetEntry);
  dom.receiptPhotoLabel.textContent = `Payment #${entryIndex + 1} receipt`;
  dom.receiptPhotoLabel.hidden = false;

  if (state.currentImageUrl !== targetEntry.photoObjectUrl) {
    state.currentImageUrl = targetEntry.photoObjectUrl;
    dom.receiptEmpty.hidden = true;
    dom.receiptImg.hidden = false;
    dom.receiptImg.src = targetEntry.photoObjectUrl;
    resetViewer();
  }

  syncAllPhotoButtons();
}

function syncAllPhotoButtons() {
  for (const entry of state.entries) {
    const ref = state.entryRefs.get(entry.uid);
    if (!ref) {
      continue;
    }
    const isViewing =
      entry.type === "owe" &&
      Boolean(entry.photoObjectUrl) &&
      state.activePhotoEntryUid === entry.uid;
    ref.receiptViewBtn.classList.toggle("is-viewing", isViewing);
    ref.receiptViewBtn.setAttribute("aria-pressed", String(isViewing));
  }
}

/* ---------- Client-Side Image Downscaler (<canvas>) ---------- */

async function decodeImageDimensions(file) {
  if (typeof createImageBitmap === "function") {
    const bitmap = await createImageBitmap(file);
    return {
      source: bitmap,
      width: bitmap.width,
      height: bitmap.height,
      cleanup: () => {
        if (typeof bitmap.close === "function") {
          bitmap.close();
        }
      },
    };
  }

  const tempUrl = URL.createObjectURL(file);
  try {
    const img = await new Promise((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("Image decode failed"));
      el.src = tempUrl;
    });
    return {
      source: img,
      width: img.naturalWidth || img.width,
      height: img.naturalHeight || img.height,
      cleanup: () => URL.revokeObjectURL(tempUrl),
    };
  } catch (err) {
    URL.revokeObjectURL(tempUrl);
    throw err;
  }
}

async function prepareImageForUpload(file) {
  const originalMime = resolveImageMimeType(file);
  const originalFilename = sanitizeAsciiFilename(file.name);

  try {
    const decoded = await decodeImageDimensions(file);
    try {
      const { source, width, height } = decoded;
      const longestEdge = Math.max(width, height);
      const needsResize = longestEdge > MAX_IMAGE_EDGE_PX;
      const needsCompression = file.size > MAX_UNCOMPRESSED_BYTES;

      if (!needsResize && !needsCompression) {
        return {
          blob: file,
          mimeType: originalMime,
          filename: originalFilename,
        };
      }

      const scale = needsResize ? MAX_IMAGE_EDGE_PX / longestEdge : 1;
      const targetWidth = Math.max(1, Math.round(width * scale));
      const targetHeight = Math.max(1, Math.round(height * scale));

      const canvas = document.createElement("canvas");
      canvas.width = targetWidth;
      canvas.height = targetHeight;
      const ctx = canvas.getContext("2d");
      if (!ctx) {
        return {
          blob: file,
          mimeType: originalMime,
          filename: originalFilename,
        };
      }

      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, targetWidth, targetHeight);
      ctx.drawImage(source, 0, 0, targetWidth, targetHeight);

      const jpegBlob = await new Promise((resolve) => {
        canvas.toBlob((blob) => resolve(blob), "image/jpeg", JPEG_QUALITY);
      });

      if (
        jpegBlob &&
        jpegBlob.size > 0 &&
        (needsResize || jpegBlob.size < file.size)
      ) {
        return {
          blob: jpegBlob,
          mimeType: "image/jpeg",
          filename: replaceExtensionWithJpg(originalFilename),
        };
      }

      return {
        blob: file,
        mimeType: originalMime,
        filename: originalFilename,
      };
    } finally {
      decoded.cleanup();
    }
  } catch {
    // Fallback to original file if browser cannot decode into canvas (e.g. HEIC)
    return {
      blob: file,
      mimeType: originalMime,
      filename: originalFilename,
    };
  }
}

/* ---------- Receipt Upload, Parsing, Cancel & Merge ---------- */

function cancelEntryReceiptScan(entry) {
  entry.scanRequestSeq += 1;
  if (entry.scanAbortController) {
    entry.scanAbortController.abort();
    entry.scanAbortController = null;
  }
  if (entry.scanState === "scanning") {
    entry.scanState = "idle";
    entry.scanError = "";
  }
}

function removeEntryReceiptPhoto(entry) {
  cancelEntryReceiptScan(entry);
  revokeTrackedObjectUrl(entry.photoObjectUrl);
  entry.photoObjectUrl = null;
  entry.photoFilename = "";
  entry.uploadId = null;
  entry.scanState = "idle";
  entry.scanError = "";

  const allBlank =
    entry.items.length === 0 || entry.items.every((row) => isBlankItemRow(row));
  if (entry.type === "owe" && allBlank && !entry.title.trim()) {
    entry.type = "direct";
    syncEntryModeVisuals(entry);
  }

  syncEntryPhotoControls(entry);
  syncEntryScanBanner(entry);
  syncReceiptPhotoPane();
  recomputeAndRenderSummary();
}

function mergeParsedReceiptIntoEntry(entry, data) {
  // Fill title only if currently empty
  const parsedTitle =
    typeof data.title === "string" ? data.title.trim() : "";
  if (!entry.title.trim() && parsedTitle) {
    entry.title = parsedTitle;
    const ref = state.entryRefs.get(entry.uid);
    if (ref) {
      ref.oweTitleInput.value = entry.title;
    }
  }

  // Set currency only if user hasn't manually changed it on this entry
  const parsedCurrency =
    typeof data.currency === "string"
      ? data.currency.trim().toUpperCase()
      : "";
  if (
    !entry.currencyTouched &&
    parsedCurrency &&
    state.supportedCurrencies.includes(parsedCurrency)
  ) {
    entry.currency = parsedCurrency;
    const ref = state.entryRefs.get(entry.uid);
    if (ref) {
      ref.oweCurrencySelect.value = entry.currency;
      ref.paybackCurrencySelect.value = entry.currency;
    }
  }

  // Set serviceCharge only if user hasn't manually changed it on this entry
  if (
    !entry.serviceChargeTouched &&
    typeof data.serviceChargeDetected === "boolean"
  ) {
    entry.serviceCharge = data.serviceChargeDetected;
  }

  // Merge items: replace untouched blank rows, otherwise append
  const rawItems = Array.isArray(data.items) ? data.items : [];
  const parsedRows = rawItems.map((item) =>
    createItemRow({
      name: item?.name ?? "",
      price: typeof item?.price === "number" ? item.price : null,
      owners: [],
      touched: true,
    })
  );

  if (parsedRows.length > 0) {
    const allBlank =
      entry.items.length > 0 && entry.items.every((row) => isBlankItemRow(row));
    if (allBlank || entry.items.length === 0) {
      entry.items = parsedRows;
    } else {
      entry.items.push(...parsedRows);
    }
    renderEntryItems(entry);
  } else {
    entry.scanState = "warn";
    entry.scanError =
      "No line items were detected on this receipt — you can enter items manually.";
  }

  syncEntryServiceCharge(entry);
  syncEntryFxNotes(entry);
}

async function handleReceiptFileSelected(entry, file) {
  if (!file || state.submitting) {
    return;
  }

  // Selecting a receipt photo switches the card into itemized receipt-split mode
  if (entry.type !== "owe") {
    entry.type = "owe";
    if (!entry.payer && state.defaultPayer && state.users.includes(state.defaultPayer)) {
      entry.payer = state.defaultPayer;
      syncOwePayerPillSelection(entry);
    }
    syncEntryModeVisuals(entry);
  }

  cancelEntryReceiptScan(entry);
  const reqSeq = ++entry.scanRequestSeq;

  revokeTrackedObjectUrl(entry.photoObjectUrl);
  const objectUrl = createTrackedObjectUrl(file);
  entry.photoObjectUrl = objectUrl;
  entry.photoFilename = file.name || "receipt.jpg";
  entry.uploadId = null;
  entry.scanState = "scanning";
  entry.scanError = "";

  state.activePhotoEntryUid = entry.uid;
  syncEntryPhotoControls(entry);
  syncEntryScanBanner(entry);
  syncReceiptPhotoPane({ revealIfHidden: true });
  recomputeAndRenderSummary();

  const prepared = await prepareImageForUpload(file);
  if (
    reqSeq !== entry.scanRequestSeq ||
    !state.entries.includes(entry) ||
    entry.type !== "owe"
  ) {
    return;
  }

  if (prepared.blob.size > MAX_UPLOAD_BYTES) {
    entry.scanState = "warn";
    entry.scanError =
      "This photo exceeds the 10 MiB upload limit — you can enter items manually.";
    syncEntryScanBanner(entry);
    recomputeAndRenderSummary();
    return;
  }

  const controller = new AbortController();
  entry.scanAbortController = controller;

  try {
    const resp = await fetch(
      `/api/sessions/${encodeURIComponent(state.sessionId)}/parse-receipt`,
      {
        method: "POST",
        headers: {
          "Content-Type": prepared.mimeType,
          "X-Filename": prepared.filename,
          Accept: "application/json",
        },
        body: prepared.blob,
        signal: controller.signal,
      }
    );

    if (
      reqSeq !== entry.scanRequestSeq ||
      !state.entries.includes(entry) ||
      entry.type !== "owe"
    ) {
      return;
    }

    let data = {};
    try {
      data = await resp.json();
    } catch {
      data = {};
    }

    if (
      reqSeq !== entry.scanRequestSeq ||
      !state.entries.includes(entry) ||
      entry.type !== "owe"
    ) {
      return;
    }

    entry.scanAbortController = null;

    if (resp.status === 404) {
      showStatusScreen({
        title: "Session not found",
        message:
          (typeof data.detail === "string" && data.detail.trim()) ||
          "This payment link is invalid or has already been removed.",
        kind: "error",
      });
      return;
    }

    if (resp.status === 410) {
      showStatusScreen({
        title: "This session has expired",
        message:
          (typeof data.detail === "string" && data.detail.trim()) ||
          "This payment link has expired. Mention the bot in Discord again to open a new form.",
        kind: "expired",
      });
      return;
    }

    if (resp.status === 409) {
      entry.scanState = "warn";
      entry.scanError =
        (typeof data.detail === "string" && data.detail.trim()) ||
        "This session has already been submitted.";
      syncEntryScanBanner(entry);
      recomputeAndRenderSummary();
      pollSessionOnce();
      return;
    }

    if (!resp.ok) {
      entry.scanState = "warn";
      entry.scanError =
        (typeof data.detail === "string" && data.detail.trim()) ||
        `Receipt scan failed (HTTP ${resp.status}) — you can enter items manually.`;
      syncEntryScanBanner(entry);
      recomputeAndRenderSummary();
      return;
    }

    entry.uploadId =
      typeof data.uploadId === "string" && data.uploadId.trim()
        ? data.uploadId.trim()
        : null;

    if (data.parsed === true) {
      entry.scanState = "idle";
      entry.scanError = "";
      mergeParsedReceiptIntoEntry(entry, data);
    } else {
      entry.scanState = "warn";
      entry.scanError =
        (typeof data.error === "string" && data.error.trim()) ||
        "Could not parse receipt automatically — you can enter items manually.";
    }

    syncEntryScanBanner(entry);
    recomputeAndRenderSummary();
  } catch (err) {
    if (reqSeq !== entry.scanRequestSeq || !state.entries.includes(entry)) {
      return;
    }
    entry.scanAbortController = null;
    if (err && err.name === "AbortError") {
      entry.scanState = "idle";
      entry.scanError = "";
    } else {
      entry.scanState = "warn";
      entry.scanError =
        "Network error while scanning receipt — you can still enter items manually.";
    }
    syncEntryScanBanner(entry);
    recomputeAndRenderSummary();
  }
}

/* ---------- Scope & Initial Hydration ---------- */

function getScopeDisplayName(scope) {
  if (!scope || typeof scope !== "object") {
    return "Server";
  }
  return scope.isMain ? "Server" : scope.name || scope.ledgerId || "Group";
}

function hydrateEditorFromSession(session) {
  const rawScopes = Array.isArray(session.scopes)
    ? session.scopes.filter(
        (scope) =>
          scope && typeof scope === "object" && typeof scope.ledgerId === "string"
      )
    : [];
  state.scopes = rawScopes;

  let resolvedDefaultPayer = session.defaultPayer;
  if (state.scopes.length > 0) {
    const activeScope =
      state.scopes.find((scope) => scope.ledgerId === session.defaultLedgerId) ||
      state.scopes[0];
    state.ledgerId = activeScope.ledgerId;
    state.activeScopeName = getScopeDisplayName(activeScope);
    state.users = Array.isArray(activeScope.users)
      ? [...activeScope.users]
      : Array.isArray(session.users)
        ? [...session.users]
        : [];
    const scopeCur =
      typeof activeScope.baseCurrency === "string"
        ? activeScope.baseCurrency.trim().toUpperCase()
        : "";
    state.unifiedCurrency = scopeCur || FALLBACK_CURRENCY;
    resolvedDefaultPayer = activeScope.defaultPayer ?? session.defaultPayer;
  } else {
    state.ledgerId =
      typeof session.defaultLedgerId === "string" &&
      session.defaultLedgerId.trim()
        ? session.defaultLedgerId.trim()
        : "main";
    state.activeScopeName = "Server";
    state.users = Array.isArray(session.users) ? [...session.users] : [];
    state.unifiedCurrency = FALLBACK_CURRENCY;
  }

  state.defaultPayer =
    typeof resolvedDefaultPayer === "string" &&
    state.users.includes(resolvedDefaultPayer)
      ? resolvedDefaultPayer
      : "";

  const currencies =
    Array.isArray(session.supportedCurrencies) &&
    session.supportedCurrencies.length > 0
      ? session.supportedCurrencies
          .filter((c) => typeof c === "string" && c.trim())
          .map((c) => c.trim().toUpperCase())
      : [state.unifiedCurrency];
  if (!currencies.includes(state.unifiedCurrency)) {
    currencies.unshift(state.unifiedCurrency);
  }
  state.supportedCurrencies = Array.from(new Set(currencies));

  state.entries = [createPaymentEntry()];

  showWorkspace();
  dom.submittedPanel.hidden = true;
  dom.editorForm.hidden = false;
  dom.footerRegion.hidden = false;

  renderScopeControls();
  renderAllEntries();
  syncReceiptPhotoPane();
  recomputeAndRenderSummary();
}

function renderScopeControls() {
  dom.scopeSelect.replaceChildren();
  if (state.scopes.length <= 1) {
    dom.scopeCard.hidden = true;
    dom.payScopeBadge.textContent = `${state.activeScopeName} · ${state.unifiedCurrency}`;
    dom.payScopeBadge.hidden = false;
    return;
  }

  for (const scope of state.scopes) {
    const opt = document.createElement("option");
    opt.value = scope.ledgerId;
    const labelName = getScopeDisplayName(scope);
    const baseCur = (
      typeof scope.baseCurrency === "string" && scope.baseCurrency.trim()
        ? scope.baseCurrency.trim()
        : FALLBACK_CURRENCY
    ).toUpperCase();
    opt.textContent = `${labelName} (${baseCur})`;
    dom.scopeSelect.appendChild(opt);
  }
  dom.scopeSelect.value = state.ledgerId;
  dom.scopeCard.hidden = false;
  dom.payScopeBadge.textContent = state.unifiedCurrency;
  dom.payScopeBadge.hidden = false;
}

function handleScopeChange() {
  if (state.submitting) {
    dom.scopeSelect.value = state.ledgerId;
    return;
  }
  const nextScope = state.scopes.find(
    (scope) => scope.ledgerId === dom.scopeSelect.value
  );
  if (!nextScope) {
    return;
  }

  const prevBase = state.unifiedCurrency;
  const updated = applyScopeChangeToEntries({
    scope: nextScope,
    prevBaseCurrency: prevBase,
    entries: state.entries,
  });

  state.ledgerId = updated.ledgerId;
  state.activeScopeName = getScopeDisplayName(nextScope);
  state.users = updated.users;
  state.unifiedCurrency = updated.unifiedCurrency;
  if (!state.supportedCurrencies.includes(state.unifiedCurrency)) {
    state.supportedCurrencies.unshift(state.unifiedCurrency);
  }

  const userSet = new Set(state.users);
  state.defaultPayer =
    typeof nextScope.defaultPayer === "string" &&
    userSet.has(nextScope.defaultPayer)
      ? nextScope.defaultPayer
      : "";

  // Update each existing entry in-place to preserve DOM nodes and text inputs
  state.entries.forEach((entry, index) => {
    const nextEntry = updated.entries[index];
    if (!nextEntry) {
      return;
    }
    entry.currency = nextEntry.currency;
    if (entry.type === "payback" || entry.type === "direct") {
      entry.payers = nextEntry.payers;
      entry.payee = nextEntry.payee;
      // Also prune inactive receipt-split fields cleanly
      entry.payer = userSet.has(entry.payer) ? entry.payer : state.defaultPayer;
      entry.items.forEach((row) => {
        row.owners = row.owners.filter((u) => userSet.has(u));
      });
    } else {
      entry.payer = nextEntry.payer;
      entry.items.forEach((row, itemIdx) => {
        const nextItem = nextEntry.items[itemIdx];
        row.owners = nextItem
          ? nextItem.owners
          : row.owners.filter((u) => userSet.has(u));
      });
      // Also prune inactive direct fields cleanly
      entry.payers = entry.payers.filter((u) => userSet.has(u));
      entry.payee = userSet.has(entry.payee) ? entry.payee : "";
    }

    const ref = state.entryRefs.get(entry.uid);
    if (ref) {
      populateCurrencyOptions(ref.oweCurrencySelect, entry.currency);
      populateCurrencyOptions(ref.paybackCurrencySelect, entry.currency);
      renderOwePayerPills(entry);
      renderPaybackUserPills(entry);
      renderEntryItems(entry);
      syncEntryFxNotes(entry);
      syncDirectPreview(entry);
    }
  });

  dom.payScopeBadge.textContent = state.unifiedCurrency;
  recomputeAndRenderSummary();
}

/* ---------- Entry Card Rendering & Incremental Updates ---------- */

function populateCurrencyOptions(selectEl, selectedCode) {
  selectEl.replaceChildren();
  for (const code of state.supportedCurrencies) {
    const opt = document.createElement("option");
    opt.value = code;
    opt.textContent = code;
    selectEl.appendChild(opt);
  }
  selectEl.value = state.supportedCurrencies.includes(selectedCode)
    ? selectedCode
    : state.supportedCurrencies[0];
}

function renderAllEntries() {
  dom.entriesList.replaceChildren();
  state.entryRefs.clear();

  state.entries.forEach((entry) => {
    const card = buildEntryCard(entry);
    dom.entriesList.appendChild(card);
  });

  syncEntryHeadersAndAddButton();
}

function syncEntryHeadersAndAddButton() {
  const showRemove = state.entries.length > 1;
  state.entries.forEach((entry, index) => {
    const ref = state.entryRefs.get(entry.uid);
    if (!ref) {
      return;
    }
    const label = `Payment #${index + 1}`;
    ref.headerTitle.textContent = label;
    ref.removeEntryBtn.hidden = !showRemove;
    ref.removeEntryBtn.setAttribute("aria-label", `Remove ${label}`);
    ref.receiptUploadBtn.setAttribute(
      "aria-label",
      `Upload receipt photo for ${label}`
    );
    ref.receiptViewBtn.setAttribute(
      "aria-label",
      `View receipt photo for ${label}`
    );
    ref.receiptReplaceBtn.setAttribute(
      "aria-label",
      `Replace receipt photo for ${label}`
    );
    ref.receiptRemovePhotoBtn.setAttribute(
      "aria-label",
      `Remove receipt photo for ${label}`
    );
  });

  const atMax = state.entries.length >= MAX_BATCH_ENTRIES;
  const isBusy = state.submitting || state.session?.status === "SUBMITTING";
  dom.addEntryBtn.disabled = isBusy || atMax;
  dom.addEntryBtn.textContent = atMax
    ? `Maximum ${MAX_BATCH_ENTRIES} payments reached`
    : "+ Add payment";

  if (state.activePhotoEntryUid) {
    const activeIdx = state.entries.findIndex(
      (e) => e.uid === state.activePhotoEntryUid
    );
    if (activeIdx !== -1) {
      dom.receiptPhotoLabel.textContent = `Payment #${activeIdx + 1} receipt`;
    }
  }
}

function buildEntryCard(entry) {
  const card = document.createElement("section");
  card.className = "card entry-card";
  card.dataset.entryUid = entry.uid;

  /* --- Entry Header --- */
  const header = document.createElement("div");
  header.className = "entry-header";

  const headerLeft = document.createElement("div");
  headerLeft.className = "entry-header-left";

  const headerTitle = document.createElement("h2");
  headerTitle.className = "entry-title-label";
  headerTitle.textContent = "Payment #1";

  const modeSeg = document.createElement("div");
  modeSeg.className = "mode-segmented";
  modeSeg.setAttribute("role", "group");
  modeSeg.setAttribute("aria-label", "Payment type");

  const oweModeBtn = document.createElement("button");
  oweModeBtn.type = "button";
  oweModeBtn.className = "mode-seg-btn";
  oweModeBtn.textContent = "Owe";
  oweModeBtn.addEventListener("click", () =>
    switchEntryMode(entry, "direct", "owe")
  );

  const paybackModeBtn = document.createElement("button");
  paybackModeBtn.type = "button";
  paybackModeBtn.className = "mode-seg-btn";
  paybackModeBtn.textContent = "Pay back";
  paybackModeBtn.addEventListener("click", () =>
    switchEntryMode(entry, "direct", "payback")
  );

  modeSeg.append(oweModeBtn, paybackModeBtn);
  headerLeft.append(headerTitle, modeSeg);

  const headerActions = document.createElement("div");
  headerActions.className = "entry-header-actions";

  // Hidden file input per entry (triggered by receiptUploadBtn / receiptReplaceBtn)
  const fileInput = document.createElement("input");
  fileInput.type = "file";
  fileInput.accept = "image/*";
  fileInput.hidden = true;
  fileInput.tabIndex = -1;
  fileInput.setAttribute("aria-hidden", "true");
  fileInput.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    fileInput.value = "";
    if (file) {
      handleReceiptFileSelected(entry, file);
    }
  });

  // Upload button (when no photo attached)
  const receiptUploadBtn = document.createElement("button");
  receiptUploadBtn.type = "button";
  receiptUploadBtn.className = "receipt-upload-btn";
  receiptUploadBtn.textContent = "📷 Receipt";
  receiptUploadBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    fileInput.click();
  });

  // Attached photo controls (when photo IS attached)
  const receiptPhotoControls = document.createElement("div");
  receiptPhotoControls.className = "receipt-photo-controls";
  receiptPhotoControls.hidden = true;

  const receiptViewBtn = document.createElement("button");
  receiptViewBtn.type = "button";
  receiptViewBtn.className = "receipt-thumb-btn";
  receiptViewBtn.setAttribute("aria-pressed", "false");
  receiptViewBtn.addEventListener("click", () => {
    state.activePhotoEntryUid = entry.uid;
    syncReceiptPhotoPane({ revealIfHidden: true });
  });

  const receiptThumbImg = document.createElement("img");
  receiptThumbImg.className = "receipt-thumb-img";
  receiptThumbImg.alt = "";
  receiptThumbImg.setAttribute("aria-hidden", "true");

  const receiptViewText = document.createElement("span");
  receiptViewText.textContent = "Photo";
  receiptViewBtn.append(receiptThumbImg, receiptViewText);

  const receiptReplaceBtn = document.createElement("button");
  receiptReplaceBtn.type = "button";
  receiptReplaceBtn.className = "receipt-action-btn";
  receiptReplaceBtn.textContent = "Replace";
  receiptReplaceBtn.setAttribute("aria-label", "Replace receipt photo");
  receiptReplaceBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    fileInput.click();
  });

  const receiptRemovePhotoBtn = document.createElement("button");
  receiptRemovePhotoBtn.type = "button";
  receiptRemovePhotoBtn.className = "receipt-action-btn is-danger";
  receiptRemovePhotoBtn.textContent = "×";
  receiptRemovePhotoBtn.setAttribute("aria-label", "Remove receipt photo");
  receiptRemovePhotoBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    removeEntryReceiptPhoto(entry);
  });

  receiptPhotoControls.append(
    receiptViewBtn,
    receiptReplaceBtn,
    receiptRemovePhotoBtn
  );

  const removeEntryBtn = document.createElement("button");
  removeEntryBtn.type = "button";
  removeEntryBtn.className = "remove-entry-btn";
  removeEntryBtn.textContent = "×";
  removeEntryBtn.hidden = true;
  removeEntryBtn.addEventListener("click", () => {
    if (state.submitting || state.entries.length <= 1) {
      return;
    }
    removePaymentEntry(entry);
  });

  headerActions.append(
    fileInput,
    receiptUploadBtn,
    receiptPhotoControls,
    removeEntryBtn
  );
  header.append(headerLeft, headerActions);

  /* --- Owe Body --- */
  const oweBody = document.createElement("div");
  oweBody.className = "entry-body entry-body-owe";

  // Receipt scan inline banner
  const scanBanner = document.createElement("div");
  scanBanner.className = "receipt-scan-banner";
  scanBanner.setAttribute("role", "status");
  scanBanner.setAttribute("aria-live", "polite");
  scanBanner.hidden = true;

  const scanSpinner = document.createElement("div");
  scanSpinner.className = "spinner scan-spinner";
  scanSpinner.setAttribute("aria-hidden", "true");

  const scanText = document.createElement("span");
  scanText.className = "receipt-scan-text";

  const scanCancelBtn = document.createElement("button");
  scanCancelBtn.type = "button";
  scanCancelBtn.className = "scan-action-btn";
  scanCancelBtn.textContent = "Cancel scan";
  scanCancelBtn.addEventListener("click", () => {
    cancelEntryReceiptScan(entry);
    syncEntryScanBanner(entry);
    recomputeAndRenderSummary();
  });

  const scanDismissBtn = document.createElement("button");
  scanDismissBtn.type = "button";
  scanDismissBtn.className = "banner-dismiss";
  scanDismissBtn.textContent = "×";
  scanDismissBtn.setAttribute("aria-label", "Dismiss receipt notice");
  scanDismissBtn.addEventListener("click", () => {
    entry.scanState = "idle";
    entry.scanError = "";
    syncEntryScanBanner(entry);
  });

  scanBanner.append(scanSpinner, scanText, scanCancelBtn, scanDismissBtn);

  // Paid by pills
  const payerField = document.createElement("div");
  payerField.className = "field-group";

  const payerLabel = document.createElement("span");
  payerLabel.className = "field-label";
  payerLabel.textContent = "Paid by";

  const owePayerPills = document.createElement("div");
  owePayerPills.className = "pill-row";
  owePayerPills.setAttribute("role", "radiogroup");
  owePayerPills.setAttribute("aria-label", "Select who paid");

  payerField.append(payerLabel, owePayerPills);

  // Title, Currency, +10% Service
  const oweMetaGrid = document.createElement("div");
  oweMetaGrid.className = "meta-grid";

  const oweTitleId = `${entry.uid}-title`;
  const oweTitleField = document.createElement("label");
  oweTitleField.className = "field-group field-title";
  oweTitleField.htmlFor = oweTitleId;
  const oweTitleLabel = document.createElement("span");
  oweTitleLabel.className = "field-label";
  oweTitleLabel.textContent = "Title";
  const oweTitleInput = document.createElement("input");
  oweTitleInput.id = oweTitleId;
  oweTitleInput.type = "text";
  oweTitleInput.className = "text-input";
  oweTitleInput.maxLength = 120;
  oweTitleInput.placeholder = "Restaurant or reason (optional)";
  oweTitleInput.autocomplete = "off";
  oweTitleInput.enterKeyHint = "next";
  oweTitleInput.value = entry.title;
  oweTitleInput.addEventListener("input", () => {
    entry.title = oweTitleInput.value;
  });
  oweTitleField.append(oweTitleLabel, oweTitleInput);

  const oweCurId = `${entry.uid}-owe-currency`;
  const oweCurField = document.createElement("label");
  oweCurField.className = "field-group field-currency";
  oweCurField.htmlFor = oweCurId;
  const oweCurLabel = document.createElement("span");
  oweCurLabel.className = "field-label";
  oweCurLabel.textContent = "Currency";
  const oweCurrencySelect = document.createElement("select");
  oweCurrencySelect.id = oweCurId;
  oweCurrencySelect.className = "select-input";
  populateCurrencyOptions(oweCurrencySelect, entry.currency);
  oweCurrencySelect.addEventListener("change", () => {
    entry.currency = oweCurrencySelect.value;
    entry.currencyTouched = true;
    paybackCurrencySelect.value = entry.currency;
    syncEntryFxNotes(entry);
    recomputeAndRenderSummary();
  });
  oweCurField.append(oweCurLabel, oweCurrencySelect);

  const oweScField = document.createElement("div");
  oweScField.className = "field-group field-sc";
  const oweScLabel = document.createElement("span");
  oweScLabel.className = "field-label";
  oweScLabel.textContent = "Service";
  const oweScToggle = document.createElement("button");
  oweScToggle.type = "button";
  oweScToggle.className = "sc-toggle";
  oweScToggle.setAttribute("aria-pressed", String(entry.serviceCharge));
  const oweScCheck = document.createElement("span");
  oweScCheck.className = "sc-check";
  oweScCheck.setAttribute("aria-hidden", "true");
  const oweScText = document.createElement("span");
  oweScText.textContent = "+10%";
  oweScToggle.append(oweScCheck, oweScText);
  oweScToggle.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    entry.serviceCharge = !entry.serviceCharge;
    entry.serviceChargeTouched = true;
    syncEntryServiceCharge(entry);
    recomputeAndRenderSummary();
  });
  oweScField.append(oweScLabel, oweScToggle);

  oweMetaGrid.append(oweTitleField, oweCurField, oweScField);

  const oweFxNote = document.createElement("p");
  oweFxNote.className = "fx-note";
  oweFxNote.hidden = true;

  // Items section
  const itemsSection = document.createElement("div");
  itemsSection.className = "items-section";

  const itemsHeader = document.createElement("div");
  itemsHeader.className = "section-header";
  const itemsTitle = document.createElement("h3");
  itemsTitle.className = "section-title";
  itemsTitle.textContent = "Items";
  const itemsCount = document.createElement("span");
  itemsCount.className = "section-count";
  itemsHeader.append(itemsTitle, itemsCount);

  const itemsList = document.createElement("div");
  itemsList.className = "items-list";

  const addItemBtn = document.createElement("button");
  addItemBtn.type = "button";
  addItemBtn.className = "add-item-btn";
  addItemBtn.textContent = "+ Add item";
  addItemBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    const newRow = createItemRow();
    entry.items.push(newRow);
    const entryRef = state.entryRefs.get(entry.uid);
    if (entryRef) {
      const itemCard = buildItemCard(entry, newRow);
      entryRef.itemsList.appendChild(itemCard);
      syncEntryItemsCount(entry);
      recomputeAndRenderSummary();
      const rowRef = entryRef.itemRefs.get(newRow.uid);
      if (rowRef) {
        rowRef.nameInput.focus();
        rowRef.card.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    }
  });

  itemsSection.append(itemsHeader, itemsList, addItemBtn);

  const oweValidationNote = document.createElement("div");
  oweValidationNote.className = "entry-validation-note";
  oweValidationNote.hidden = true;

  oweBody.append(
    scanBanner,
    payerField,
    oweMetaGrid,
    oweFxNote,
    itemsSection,
    oweValidationNote
  );

  /* --- Pay Back Body --- */
  const paybackBody = document.createElement("div");
  paybackBody.className = "entry-body entry-body-payback";
  paybackBody.hidden = true;

  // Live !pm-style sentence preview (e.g. "1 owe 2 $1 (gg)")
  const directPreviewBar = document.createElement("div");
  directPreviewBar.className = "direct-preview-bar";
  directPreviewBar.setAttribute("aria-live", "polite");

  const directPreviewText = document.createElement("span");
  directPreviewText.className = "direct-preview-text";
  directPreviewText.textContent = "??? owe ??? $0";
  directPreviewBar.appendChild(directPreviewText);

  const pbPayersField = document.createElement("div");
  pbPayersField.className = "field-group";
  const pbPayersLabel = document.createElement("span");
  pbPayersLabel.className = "field-label";
  pbPayersLabel.textContent = "Who needs to pay?";
  const paybackPayersPills = document.createElement("div");
  paybackPayersPills.className = "pill-row";
  paybackPayersPills.setAttribute("role", "group");
  paybackPayersPills.setAttribute("aria-label", "Select who needs to pay");
  pbPayersField.append(pbPayersLabel, paybackPayersPills);

  const pbPayeeField = document.createElement("div");
  pbPayeeField.className = "field-group";
  const pbPayeeLabel = document.createElement("span");
  pbPayeeLabel.className = "field-label";
  pbPayeeLabel.textContent = "Who will get paid?";
  const paybackPayeePills = document.createElement("div");
  paybackPayeePills.className = "pill-row";
  paybackPayeePills.setAttribute("role", "radiogroup");
  paybackPayeePills.setAttribute("aria-label", "Select who will get paid");
  pbPayeeField.append(pbPayeeLabel, paybackPayeePills);

  const pbAmountGrid = document.createElement("div");
  pbAmountGrid.className = "meta-grid payback-amount-grid";

  const pbAmountId = `${entry.uid}-pb-amount`;
  const pbAmountField = document.createElement("div");
  pbAmountField.className = "field-group field-title";
  const pbAmountLabel = document.createElement("label");
  pbAmountLabel.className = "field-label";
  pbAmountLabel.htmlFor = pbAmountId;
  pbAmountLabel.textContent = "Amount";
  const pbAmountWrap = document.createElement("div");
  pbAmountWrap.className = "payback-amount-wrap";

  const paybackAmountInput = document.createElement("input");
  paybackAmountInput.id = pbAmountId;
  paybackAmountInput.type = "text";
  paybackAmountInput.className = "text-input payback-amount-input";
  paybackAmountInput.placeholder = "e.g. 50, 100/2, or 100*0.85";
  paybackAmountInput.autocomplete = "off";
  paybackAmountInput.setAttribute("autocorrect", "off");
  paybackAmountInput.setAttribute("autocapitalize", "none");
  paybackAmountInput.spellcheck = false;
  paybackAmountInput.enterKeyHint = "next";
  paybackAmountInput.value = entry.amountText;

  const paybackExprPreview = document.createElement("span");
  paybackExprPreview.className = "expr-preview";
  paybackExprPreview.hidden = true;

  paybackAmountInput.addEventListener("input", () => {
    entry.amountText = paybackAmountInput.value;
    entry.paybackTouched = true;
    syncPaybackAmountPreview(entry);
    syncDirectPreview(entry);
    recomputeAndRenderSummary();
  });
  paybackAmountInput.addEventListener("blur", () => {
    if (entry.amountText.trim()) {
      entry.paybackTouched = true;
      recomputeAndRenderSummary();
    }
  });

  pbAmountWrap.append(paybackAmountInput, paybackExprPreview);
  pbAmountField.append(pbAmountLabel, pbAmountWrap);

  const pbCurId = `${entry.uid}-pb-currency`;
  const pbCurField = document.createElement("label");
  pbCurField.className = "field-group field-currency";
  pbCurField.htmlFor = pbCurId;
  const pbCurLabel = document.createElement("span");
  pbCurLabel.className = "field-label";
  pbCurLabel.textContent = "Currency";
  const paybackCurrencySelect = document.createElement("select");
  paybackCurrencySelect.id = pbCurId;
  paybackCurrencySelect.className = "select-input";
  populateCurrencyOptions(paybackCurrencySelect, entry.currency);
  paybackCurrencySelect.addEventListener("change", () => {
    entry.currency = paybackCurrencySelect.value;
    entry.currencyTouched = true;
    oweCurrencySelect.value = entry.currency;
    syncEntryFxNotes(entry);
    syncDirectPreview(entry);
    recomputeAndRenderSummary();
  });
  pbCurField.append(pbCurLabel, paybackCurrencySelect);

  const pbScField = document.createElement("div");
  pbScField.className = "field-group field-sc";
  const pbScLabel = document.createElement("span");
  pbScLabel.className = "field-label";
  pbScLabel.textContent = "Service";
  const paybackScToggle = document.createElement("button");
  paybackScToggle.type = "button";
  paybackScToggle.className = "sc-toggle";
  paybackScToggle.setAttribute("aria-pressed", String(entry.serviceCharge));
  const pbScCheck = document.createElement("span");
  pbScCheck.className = "sc-check";
  pbScCheck.setAttribute("aria-hidden", "true");
  const pbScText = document.createElement("span");
  pbScText.textContent = "+10%";
  paybackScToggle.append(pbScCheck, pbScText);
  paybackScToggle.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    entry.serviceCharge = !entry.serviceCharge;
    entry.serviceChargeTouched = true;
    syncEntryServiceCharge(entry);
    syncDirectPreview(entry);
    recomputeAndRenderSummary();
  });
  pbScField.append(pbScLabel, paybackScToggle);

  pbAmountGrid.append(pbAmountField, pbCurField, pbScField);

  const paybackFxNote = document.createElement("p");
  paybackFxNote.className = "fx-note";
  paybackFxNote.hidden = true;

  const pbReasonId = `${entry.uid}-pb-reason`;
  const pbReasonField = document.createElement("label");
  pbReasonField.className = "field-group";
  pbReasonField.htmlFor = pbReasonId;
  const pbReasonLabel = document.createElement("span");
  pbReasonLabel.className = "field-label";
  pbReasonLabel.textContent = "Reason";
  const paybackReasonInput = document.createElement("input");
  paybackReasonInput.id = pbReasonId;
  paybackReasonInput.type = "text";
  paybackReasonInput.className = "text-input";
  paybackReasonInput.maxLength = 120;
  paybackReasonInput.placeholder = "Lunch, taxi, dinner… (optional)";
  paybackReasonInput.autocomplete = "off";
  paybackReasonInput.enterKeyHint = "done";
  paybackReasonInput.value = entry.reason;
  paybackReasonInput.addEventListener("input", () => {
    entry.reason = paybackReasonInput.value;
    syncDirectPreview(entry);
  });
  pbReasonField.append(pbReasonLabel, paybackReasonInput);

  const paybackValidationNote = document.createElement("div");
  paybackValidationNote.className = "entry-validation-note";
  paybackValidationNote.hidden = true;

  paybackBody.append(
    directPreviewBar,
    pbPayersField,
    pbPayeeField,
    pbAmountGrid,
    paybackFxNote,
    pbReasonField,
    paybackValidationNote
  );

  card.append(header, paybackBody, oweBody);

  state.entryRefs.set(entry.uid, {
    card,
    headerTitle,
    oweModeBtn,
    paybackModeBtn,
    fileInput,
    receiptUploadBtn,
    receiptPhotoControls,
    receiptViewBtn,
    receiptThumbImg,
    receiptReplaceBtn,
    receiptRemovePhotoBtn,
    removeEntryBtn,
    oweBody,
    scanBanner,
    scanSpinner,
    scanText,
    scanCancelBtn,
    scanDismissBtn,
    owePayerPills,
    oweTitleInput,
    oweCurrencySelect,
    oweScToggle,
    oweFxNote,
    itemsCount,
    itemsList,
    addItemBtn,
    oweValidationNote,
    paybackBody,
    directPreviewBar,
    directPreviewText,
    pbPayersLabel,
    pbPayeeLabel,
    pbAmountLabel,
    paybackPayersPills,
    paybackPayeePills,
    paybackAmountInput,
    paybackExprPreview,
    paybackCurrencySelect,
    paybackScToggle,
    paybackFxNote,
    paybackReasonInput,
    paybackValidationNote,
    itemRefs: new Map(),
  });

  renderOwePayerPills(entry);
  renderPaybackUserPills(entry);
  renderEntryItems(entry);
  syncEntryModeVisuals(entry);
  syncEntryServiceCharge(entry);
  syncEntryFxNotes(entry);
  syncEntryPhotoControls(entry);
  syncEntryScanBanner(entry);
  syncPaybackAmountPreview(entry);
  syncDirectPreview(entry);

  return card;
}

function switchEntryMode(entry, nextType, nextOperation = null) {
  if (state.submitting) {
    return;
  }
  const targetOp = nextOperation || entry.operation || "owe";
  if (entry.type === nextType && (nextType !== "direct" || entry.operation === targetOp)) {
    return;
  }
  if (nextType !== "owe" && entry.scanState === "scanning") {
    cancelEntryReceiptScan(entry);
  }
  entry.type = nextType;
  if (nextType === "direct") {
    entry.operation = targetOp;
  }
  syncEntryModeVisuals(entry);
  syncEntryPhotoControls(entry);
  syncEntryScanBanner(entry);
  syncDirectPreview(entry);
  syncReceiptPhotoPane();
  recomputeAndRenderSummary();
}

function removePaymentEntry(entry) {
  const idx = state.entries.indexOf(entry);
  if (idx === -1 || state.entries.length <= 1) {
    return;
  }
  cancelEntryReceiptScan(entry);
  revokeTrackedObjectUrl(entry.photoObjectUrl);
  entry.photoObjectUrl = null;

  state.entries.splice(idx, 1);
  const ref = state.entryRefs.get(entry.uid);
  if (ref) {
    ref.card.remove();
    state.entryRefs.delete(entry.uid);
  }

  syncEntryHeadersAndAddButton();
  syncReceiptPhotoPane();
  recomputeAndRenderSummary();
}

function syncEntryModeVisuals(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  const isReceipt = entry.type === "owe";
  const isDirectOwe = entry.type === "direct" && entry.operation === "owe";
  const isDirectPayback = entry.type === "direct" && entry.operation === "payback";

  ref.oweModeBtn.classList.toggle("is-active", isDirectOwe);
  ref.oweModeBtn.setAttribute("aria-pressed", String(isDirectOwe));
  ref.paybackModeBtn.classList.toggle("is-active", isDirectPayback);
  ref.paybackModeBtn.setAttribute("aria-pressed", String(isDirectPayback));

  ref.paybackBody.hidden = isReceipt;
  ref.oweBody.hidden = !isReceipt;

  if (!isReceipt) {
    if (isDirectPayback) {
      ref.pbPayersLabel.textContent = "Who paid back?";
      ref.paybackPayersPills.setAttribute("aria-label", "Select who paid back");
      ref.pbPayeeLabel.textContent = "Who received it?";
      ref.paybackPayeePills.setAttribute("aria-label", "Select who received it");
      ref.paybackReasonInput.placeholder = "Cash, FPS, PayMe… (optional)";
    } else {
      ref.pbPayersLabel.textContent = "Who needs to pay?";
      ref.paybackPayersPills.setAttribute("aria-label", "Select who needs to pay");
      ref.pbPayeeLabel.textContent = "Who will get paid?";
      ref.paybackPayeePills.setAttribute("aria-label", "Select who will get paid");
      ref.paybackReasonInput.placeholder = "Lunch, taxi, dinner… (optional)";
    }
    ref.pbAmountLabel.textContent =
      entry.payers.length > 1 ? "Amount (each)" : "Amount";
  }
}

function syncDirectPreview(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref || entry.type !== "direct") {
    return;
  }
  const payersLabel = entry.payers.length > 0 ? entry.payers.join(", ") : "???";
  const payeeLabel = entry.payee || "???";
  const opLabel = entry.operation === "payback" ? "pay back" : "owe";

  const evaluated = evaluateAmountExpression(entry.amountText);
  let amtLabel = "$0";
  if (evaluated !== null && evaluated > 0) {
    const rounded = roundAmount(evaluated, 3);
    const hasDecimals = Math.abs(rounded - Math.round(rounded)) > 1e-6;
    amtLabel = `$${hasDecimals ? formatMoney(rounded) : String(Math.round(rounded))}`;
  }

  const cleanReason = entry.reason.trim();
  const reasonPart = cleanReason ? ` (${cleanReason})` : "";
  const curPart =
    entry.currency && entry.currency !== state.unifiedCurrency
      ? ` [${entry.currency}]`
      : "";
  const scPart = entry.serviceCharge ? " [+10%]" : "";

  ref.directPreviewText.textContent = `${payersLabel} ${opLabel} ${payeeLabel} ${amtLabel}${reasonPart}${curPart}${scPart}`;
  ref.pbAmountLabel.textContent =
    entry.payers.length > 1 ? "Amount (each)" : "Amount";

  const isReady =
    entry.payers.length > 0 &&
    Boolean(entry.payee) &&
    !entry.payers.includes(entry.payee) &&
    evaluated !== null &&
    evaluated > 0;
  ref.directPreviewBar.classList.toggle("is-ready", isReady);
}

function syncEntryPhotoControls(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  ref.fileInput.disabled = false;
  const hasPhoto = entry.type === "owe" && Boolean(entry.photoObjectUrl);
  ref.receiptUploadBtn.hidden = hasPhoto;
  ref.receiptPhotoControls.hidden = !hasPhoto;
  if (hasPhoto) {
    ref.receiptThumbImg.src = entry.photoObjectUrl;
  } else {
    ref.receiptThumbImg.removeAttribute("src");
  }
}

function syncEntryScanBanner(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  if (entry.type !== "owe" || entry.scanState === "idle") {
    ref.scanBanner.hidden = true;
    ref.scanBanner.classList.remove("is-scanning", "is-warn");
    return;
  }
  ref.scanBanner.hidden = false;
  if (entry.scanState === "scanning") {
    ref.scanBanner.classList.add("is-scanning");
    ref.scanBanner.classList.remove("is-warn");
    ref.scanSpinner.hidden = false;
    ref.scanText.textContent = "Reading receipt…";
    ref.scanCancelBtn.hidden = false;
    ref.scanDismissBtn.hidden = true;
  } else {
    ref.scanBanner.classList.remove("is-scanning");
    ref.scanBanner.classList.add("is-warn");
    ref.scanSpinner.hidden = true;
    ref.scanText.textContent =
      entry.scanError ||
      "Could not parse receipt automatically — you can enter items manually.";
    ref.scanCancelBtn.hidden = true;
    ref.scanDismissBtn.hidden = false;
  }
}

function syncEntryServiceCharge(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  for (const btn of [ref.oweScToggle, ref.paybackScToggle]) {
    btn.classList.toggle("is-active", entry.serviceCharge);
    btn.setAttribute("aria-pressed", String(entry.serviceCharge));
  }
}

function syncEntryFxNotes(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  const isForeign = entry.currency !== state.unifiedCurrency;
  for (const note of [ref.oweFxNote, ref.paybackFxNote]) {
    note.hidden = !isForeign;
    if (isForeign) {
      note.replaceChildren();
      note.append("Preview shown in ");
      const curStrong = document.createElement("strong");
      curStrong.textContent = entry.currency;
      note.append(curStrong, " — converted to ");
      const baseStrong = document.createElement("strong");
      baseStrong.textContent = state.unifiedCurrency;
      note.append(baseStrong, " using live rates on submit.");
    }
  }
}

function renderOwePayerPills(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  ref.owePayerPills.replaceChildren();
  for (const user of getOrderedUsers()) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "pill-btn";
    btn.setAttribute("role", "radio");
    btn.dataset.payer = user;
    btn.textContent = user;

    const selected = entry.payer === user;
    btn.classList.toggle("is-selected", selected);
    btn.setAttribute("aria-checked", String(selected));

    btn.addEventListener("click", () => {
      if (state.submitting) {
        return;
      }
      entry.payer = user;
      syncOwePayerPillSelection(entry);
      recomputeAndRenderSummary();
    });

    ref.owePayerPills.appendChild(btn);
  }
}

function syncOwePayerPillSelection(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  const buttons = ref.owePayerPills.querySelectorAll("[data-payer]");
  for (const btn of buttons) {
    const selected = btn.dataset.payer === entry.payer;
    btn.classList.toggle("is-selected", selected);
    btn.setAttribute("aria-checked", String(selected));
  }
}

function renderPaybackUserPills(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  ref.paybackPayersPills.replaceChildren();
  ref.paybackPayeePills.replaceChildren();

  for (const user of getOrderedUsers()) {
    const payerBtn = document.createElement("button");
    payerBtn.type = "button";
    payerBtn.className = "pill-btn";
    payerBtn.dataset.pbPayer = user;
    payerBtn.textContent = user;
    payerBtn.addEventListener("click", () => {
      if (state.submitting) {
        return;
      }
      entry.paybackTouched = true;
      const idx = entry.payers.indexOf(user);
      if (idx === -1) {
        entry.payers.push(user);
        if (entry.payee === user) {
          entry.payee = "";
        }
      } else {
        entry.payers.splice(idx, 1);
      }
      syncPaybackUserPillSelection(entry);
      syncDirectPreview(entry);
      recomputeAndRenderSummary();
    });
    ref.paybackPayersPills.appendChild(payerBtn);

    const payeeBtn = document.createElement("button");
    payeeBtn.type = "button";
    payeeBtn.className = "pill-btn";
    payeeBtn.setAttribute("role", "radio");
    payeeBtn.dataset.pbPayee = user;
    payeeBtn.textContent = user;
    payeeBtn.addEventListener("click", () => {
      if (state.submitting) {
        return;
      }
      entry.paybackTouched = true;
      entry.payee = user;
      const existingIdx = entry.payers.indexOf(user);
      if (existingIdx !== -1) {
        entry.payers.splice(existingIdx, 1);
      }
      syncPaybackUserPillSelection(entry);
      syncDirectPreview(entry);
      recomputeAndRenderSummary();
    });
    ref.paybackPayeePills.appendChild(payeeBtn);
  }

  syncPaybackUserPillSelection(entry);
}

function syncPaybackUserPillSelection(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  for (const btn of ref.paybackPayersPills.querySelectorAll("[data-pb-payer]")) {
    const selected = entry.payers.includes(btn.dataset.pbPayer);
    btn.classList.toggle("is-selected", selected);
    btn.setAttribute("aria-pressed", String(selected));
  }
  for (const btn of ref.paybackPayeePills.querySelectorAll("[data-pb-payee]")) {
    const selected = btn.dataset.pbPayee === entry.payee;
    btn.classList.toggle("is-selected", selected);
    btn.setAttribute("aria-checked", String(selected));
  }
}

function syncPaybackAmountPreview(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  const raw = entry.amountText;
  const trimmed = raw.trim();
  const evaluated = evaluateAmountExpression(raw);
  const showExpr = hasExpressionOperator(raw);

  if (trimmed && (evaluated === null || evaluated <= 0)) {
    ref.paybackAmountInput.setAttribute("aria-invalid", "true");
  } else {
    ref.paybackAmountInput.removeAttribute("aria-invalid");
  }

  if (!showExpr) {
    ref.paybackExprPreview.hidden = true;
    ref.paybackExprPreview.classList.remove("is-invalid");
    return;
  }

  ref.paybackExprPreview.hidden = false;
  if (evaluated !== null && evaluated > 0) {
    ref.paybackExprPreview.textContent = `= ${formatMoney(evaluated)}`;
    ref.paybackExprPreview.classList.remove("is-invalid");
  } else {
    ref.paybackExprPreview.textContent =
      evaluated === null ? "Invalid expr" : "Must be > 0";
    ref.paybackExprPreview.classList.add("is-invalid");
  }
}

/* ---------- Item Rows Inside Each Owe Entry ---------- */

function renderEntryItems(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  ref.itemsList.replaceChildren();
  ref.itemRefs.clear();

  for (const row of entry.items) {
    ref.itemsList.appendChild(buildItemCard(entry, row));
  }
  syncEntryItemsCount(entry);
}

function syncEntryItemsCount(entry) {
  const ref = state.entryRefs.get(entry.uid);
  if (!ref) {
    return;
  }
  const count = entry.items.length;
  ref.itemsCount.textContent = count === 1 ? "1 item" : `${count} items`;
}

function buildItemCard(entry, row) {
  const entryRef = state.entryRefs.get(entry.uid);

  const card = document.createElement("article");
  card.className = "item-card";
  card.dataset.uid = row.uid;

  const topRow = document.createElement("div");
  topRow.className = "item-top-row";

  const nameInput = document.createElement("input");
  nameInput.type = "text";
  nameInput.className = "item-name-input";
  nameInput.placeholder = "Item name";
  nameInput.setAttribute("aria-label", "Item name");
  nameInput.enterKeyHint = "next";
  nameInput.value = row.name;
  nameInput.addEventListener("input", () => {
    row.name = nameInput.value;
    if (row.name.trim()) {
      row.touched = true;
    }
  });

  const signBtn = document.createElement("button");
  signBtn.type = "button";
  signBtn.className = "sign-toggle-btn";
  signBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    row.touched = true;
    const trimmed = row.priceText.trim();
    if (trimmed.startsWith("-")) {
      row.priceText = trimmed.slice(1).trimStart();
      priceInput.value = row.priceText;
      row.sign = 1;
    } else {
      row.sign = row.sign < 0 ? 1 : -1;
    }
    syncItemRowVisuals(entry, row);
    recomputeAndRenderSummary();
  });

  const priceCell = document.createElement("div");
  priceCell.className = "item-price-cell";

  const priceInput = document.createElement("input");
  priceInput.type = "text";
  priceInput.autocomplete = "off";
  priceInput.setAttribute("autocorrect", "off");
  priceInput.setAttribute("autocapitalize", "none");
  priceInput.spellcheck = false;
  priceInput.enterKeyHint = "next";
  priceInput.className = "item-price-input";
  priceInput.placeholder = "0.00";
  priceInput.setAttribute("aria-label", "Item price or expression");
  priceInput.value = row.priceText;
  priceInput.addEventListener("input", () => {
    row.priceText = priceInput.value;
    row.touched = true;
    syncItemRowVisuals(entry, row);
    recomputeAndRenderSummary();
  });
  priceInput.addEventListener("blur", () => {
    if (row.priceText.trim()) {
      row.touched = true;
      recomputeAndRenderSummary();
    }
  });

  const exprPreview = document.createElement("span");
  exprPreview.className = "expr-preview item-expr-preview";
  exprPreview.hidden = true;

  priceCell.append(priceInput, exprPreview);

  const removeBtn = document.createElement("button");
  removeBtn.type = "button";
  removeBtn.className = "remove-item-btn";
  removeBtn.setAttribute("aria-label", "Remove item");
  removeBtn.textContent = "×";
  removeBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    const idx = entry.items.findIndex((item) => item.uid === row.uid);
    if (idx !== -1) {
      entry.items.splice(idx, 1);
      card.remove();
      entryRef?.itemRefs.delete(row.uid);
      syncEntryItemsCount(entry);
      recomputeAndRenderSummary();
    }
  });

  topRow.append(nameInput, signBtn, priceCell, removeBtn);

  const ownersRow = document.createElement("div");
  ownersRow.className = "item-owners-row";
  ownersRow.setAttribute("role", "group");
  ownersRow.setAttribute("aria-label", "Item owners");

  const ownerButtons = new Map();
  for (const user of getOrderedUsers()) {
    const ownerBtn = document.createElement("button");
    ownerBtn.type = "button";
    ownerBtn.className = "pill-btn";
    ownerBtn.textContent = user;
    ownerBtn.dataset.owner = user;
    ownerBtn.addEventListener("click", () => {
      if (state.submitting) {
        return;
      }
      row.touched = true;
      const existingIdx = row.owners.indexOf(user);
      if (existingIdx === -1) {
        row.owners.push(user);
      } else {
        row.owners.splice(existingIdx, 1);
      }
      syncItemRowVisuals(entry, row);
      recomputeAndRenderSummary();
    });
    ownerButtons.set(user, ownerBtn);
    ownersRow.appendChild(ownerBtn);
  }

  const allBtn = document.createElement("button");
  allBtn.type = "button";
  allBtn.className = "pill-btn pill-all";
  allBtn.textContent = "All";
  allBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    row.touched = true;
    const allSelected =
      state.users.length > 0 &&
      state.users.every((u) => row.owners.includes(u));
    row.owners = allSelected ? [] : [...state.users];
    syncItemRowVisuals(entry, row);
    recomputeAndRenderSummary();
  });
  ownersRow.appendChild(allBtn);

  const footerMeta = document.createElement("div");
  footerMeta.className = "item-footer-meta";
  footerMeta.hidden = true;

  const discountTag = document.createElement("span");
  discountTag.className = "discount-tag";
  discountTag.textContent = "Discount";
  discountTag.hidden = true;

  const errorMsg = document.createElement("span");
  errorMsg.className = "item-error-msg";
  errorMsg.hidden = true;

  footerMeta.append(discountTag, errorMsg);
  card.append(topRow, ownersRow, footerMeta);

  if (entryRef) {
    entryRef.itemRefs.set(row.uid, {
      card,
      nameInput,
      signBtn,
      priceInput,
      exprPreview,
      removeBtn,
      ownerButtons,
      allBtn,
      footerMeta,
      discountTag,
      errorMsg,
    });
  }

  syncItemRowVisuals(entry, row);
  return card;
}

function syncItemRowVisuals(entry, row, errorText = null) {
  const entryRef = state.entryRefs.get(entry.uid);
  const ref = entryRef?.itemRefs.get(row.uid);
  if (!ref) {
    return;
  }

  const negative = isRowNegative(row);
  ref.card.classList.toggle("is-discount", negative);
  ref.signBtn.classList.toggle("is-negative", negative);
  ref.signBtn.textContent = negative ? "−" : "+";
  ref.signBtn.setAttribute("aria-pressed", String(negative));
  ref.signBtn.setAttribute(
    "aria-label",
    negative
      ? "Discount (negative price). Tap to switch to positive."
      : "Positive price. Tap to switch to negative discount."
  );

  // Expression preview badge
  const parsed = parsePriceInput(row.priceText, row.sign);
  const trimmedPrice = row.priceText.trim();
  if (trimmedPrice && (parsed === null || parsed === 0)) {
    ref.priceInput.setAttribute("aria-invalid", "true");
  } else {
    ref.priceInput.removeAttribute("aria-invalid");
  }

  if (hasExpressionOperator(row.priceText)) {
    ref.exprPreview.hidden = false;
    if (parsed !== null && parsed !== 0) {
      ref.exprPreview.textContent =
        parsed < 0
          ? `= −${formatMoney(Math.abs(parsed))}`
          : `= ${formatMoney(parsed)}`;
      ref.exprPreview.classList.remove("is-invalid");
    } else {
      ref.exprPreview.textContent =
        parsed === 0 ? "= 0.00" : "Invalid expr";
      ref.exprPreview.classList.add("is-invalid");
    }
  } else {
    ref.exprPreview.hidden = true;
    ref.exprPreview.classList.remove("is-invalid");
  }

  for (const [user, btn] of ref.ownerButtons.entries()) {
    const selected = row.owners.includes(user);
    btn.classList.toggle("is-selected", selected);
    btn.setAttribute("aria-pressed", String(selected));
  }

  const allSelected =
    state.users.length > 0 && state.users.every((u) => row.owners.includes(u));
  ref.allBtn.classList.toggle("is-selected", allSelected);
  ref.allBtn.setAttribute("aria-pressed", String(allSelected));

  if (errorText !== null) {
    const hasErr = Boolean(errorText);
    ref.card.classList.toggle("has-error", hasErr);
    ref.errorMsg.textContent = errorText || "";
    ref.errorMsg.hidden = !hasErr;
    ref.discountTag.hidden = !negative;
    ref.footerMeta.hidden = !hasErr && !negative;
  } else {
    ref.discountTag.hidden = !negative;
    ref.footerMeta.hidden = ref.errorMsg.hidden && !negative;
  }
}

/* ---------- Live Batch Math, Validation & Breakdown ---------- */

function buildBatchSummaryInput() {
  return state.entries.map((entry) => {
    if (entry.type === "direct") {
      return {
        type: "direct",
        operation: entry.operation,
        payers: entry.payers,
        payee: entry.payee,
        amount: entry.amountText,
        currency: entry.currency,
        serviceCharge: entry.serviceCharge,
      };
    }
    if (entry.type === "payback") {
      return {
        type: "payback",
        payers: entry.payers,
        payee: entry.payee,
        amount: entry.amountText,
        currency: entry.currency,
        serviceCharge: entry.serviceCharge,
      };
    }
    return {
      type: "owe",
      payer: entry.payer,
      currency: entry.currency,
      serviceCharge: entry.serviceCharge,
      items: entry.items.map((row) => ({
        name: row.name,
        price: row.priceText,
        sign: row.sign,
        owners: row.owners,
      })),
    };
  });
}

function renderBreakdownList(container, summary) {
  container.replaceChildren();
  const multiEntry = state.entries.length > 1;

  // Negative debtors from any Owe entry
  const negativeRows = [];
  for (const res of summary.entryResults) {
    if (res.type === "owe" && Array.isArray(res.negativeDebtors)) {
      for (const neg of res.negativeDebtors) {
        negativeRows.push({
          entryIndex: res.index,
          currency: res.currency || state.unifiedCurrency,
          debtor: neg.debtor,
          amount: neg.amount,
        });
      }
    }
  }

  for (const neg of negativeRows) {
    const rowEl = document.createElement("div");
    rowEl.className = "breakdown-row is-negative";

    const left = document.createElement("span");
    left.className = "breakdown-debtor";
    left.textContent = neg.debtor;

    const sub = document.createElement("span");
    sub.className = "breakdown-subtext";
    sub.textContent = multiEntry
      ? `Payment #${neg.entryIndex + 1} · net discount exceeds items`
      : "net discount exceeds items";
    left.appendChild(sub);

    const amt = document.createElement("span");
    amt.className = "breakdown-amount";
    amt.textContent = `${neg.currency} ${formatMoney(neg.amount)}`;

    rowEl.append(left, amt);
    container.appendChild(rowEl);
  }

  if (summary.transfers.length === 0 && negativeRows.length === 0) {
    const empty = document.createElement("p");
    empty.className = "breakdown-empty";
    empty.textContent =
      "Enter amounts and select people to preview who owes or pays back what.";
    container.appendChild(empty);
    return;
  }

  for (const transfer of summary.transfers) {
    const rowEl = document.createElement("div");
    rowEl.className = "breakdown-row";

    const left = document.createElement("div");
    left.className = "breakdown-left";

    const mainLine = document.createElement("span");
    mainLine.className = "breakdown-debtor";
    mainLine.textContent = transfer.from;

    const sub = document.createElement("span");
    sub.className = "breakdown-subtext";
    const verb = transfer.type === "payback" ? "pays back" : "owes";
    sub.textContent = `${verb} ${transfer.to}`;
    mainLine.appendChild(sub);

    if (multiEntry) {
      const badge = document.createElement("span");
      badge.className = "breakdown-badge";
      badge.textContent = `#${transfer.entryIndex + 1}`;
      mainLine.appendChild(badge);
    }

    left.appendChild(mainLine);

    if (transfer.currency && transfer.currency !== state.unifiedCurrency) {
      const fxTag = document.createElement("span");
      fxTag.className = "breakdown-fx-tag";
      fxTag.textContent = `Converts ${transfer.currency} → ${state.unifiedCurrency} on submit`;
      left.appendChild(fxTag);
    }

    const amt = document.createElement("span");
    amt.className = "breakdown-amount";
    amt.textContent = `${transfer.currency} ${formatMoney(transfer.amount)}`;

    rowEl.append(left, amt);
    container.appendChild(rowEl);
  }
}

function recomputeAndRenderSummary() {
  const summary = computeBatchSummary({
    entries: buildBatchSummaryInput(),
    validUsers: state.users.length > 0 ? state.users : null,
  });

  const hasActiveScan = state.entries.some(
    (entry) => entry.type === "owe" && entry.scanState === "scanning"
  );

  // Per-entry inline feedback (without touching input focus)
  let firstNegativeDebtor = null;
  const globalBannerErrors = [];

  summary.entryResults.forEach((res, idx) => {
    const entry = state.entries[idx];
    const ref = entry ? state.entryRefs.get(entry.uid) : null;
    if (!entry || !ref) {
      return;
    }

    if (entry.type === "owe") {
      entry.items.forEach((row, itemIdx) => {
        const rawErr = res.itemErrors?.get(itemIdx) || "";
        const showErr =
          rawErr && (row.touched || !isBlankItemRow(row) || entry.items.length > 1)
            ? rawErr
            : "";
        syncItemRowVisuals(entry, row, showErr);
      });

      if (res.negativeDebtors?.length > 0 && !firstNegativeDebtor) {
        firstNegativeDebtor = res.negativeDebtors[0];
      }

      const entryLevelErrors = (res.errors || []).filter(
        (msg) =>
          !msg.includes("needs a valid price") &&
          !msg.includes("need a valid price")
      );
      if (entryLevelErrors.length > 0) {
        ref.oweValidationNote.textContent = entryLevelErrors.join(" ");
        ref.oweValidationNote.hidden = false;
      } else {
        ref.oweValidationNote.hidden = true;
      }
      ref.paybackValidationNote.hidden = true;
    } else {
      syncPaybackAmountPreview(entry);
      const showPaybackNote =
        !res.ok &&
        res.errors?.length > 0 &&
        (entry.paybackTouched ||
          entry.payers.length > 0 ||
          Boolean(entry.payee) ||
          Boolean(entry.amountText.trim()));
      if (showPaybackNote) {
        ref.paybackValidationNote.textContent = res.errors.join(" ");
        ref.paybackValidationNote.hidden = false;
      } else {
        ref.paybackValidationNote.hidden = true;
      }
      ref.oweValidationNote.hidden = true;
    }
  });

  // High-level validation banner only for batch-level errors (e.g. > max entries)
  if (state.entries.length > MAX_BATCH_ENTRIES) {
    globalBannerErrors.push(
      `A maximum of ${MAX_BATCH_ENTRIES} payment entries is allowed per batch.`
    );
  }

  if (globalBannerErrors.length > 0) {
    dom.validationBanner.replaceChildren();
    if (globalBannerErrors.length === 1) {
      dom.validationBanner.textContent = globalBannerErrors[0];
    } else {
      const ul = document.createElement("ul");
      for (const msg of globalBannerErrors) {
        const li = document.createElement("li");
        li.textContent = msg;
        ul.appendChild(li);
      }
      dom.validationBanner.appendChild(ul);
    }
    dom.validationBanner.hidden = false;
  } else {
    dom.validationBanner.hidden = true;
  }

  // Render breakdown lists
  renderBreakdownList(dom.desktopBreakdownList, summary);
  renderBreakdownList(dom.drawerBreakdownList, summary);

  // Currency summary metadata
  const foreignCurrencies = Array.from(
    new Set(
      state.entries
        .map((e) => e.currency)
        .filter((cur) => cur && cur !== state.unifiedCurrency)
    )
  );
  const fxNoteText =
    foreignCurrencies.length > 0
      ? `Converts ${foreignCurrencies.join(", ")} → ${state.unifiedCurrency} on submit`
      : state.unifiedCurrency;

  dom.drawerCurrencyNote.textContent = fxNoteText;

  // Transfer totals grouped by currency
  const totalsByCurrency = new Map();
  for (const t of summary.transfers) {
    const cur = t.currency || state.unifiedCurrency;
    totalsByCurrency.set(
      cur,
      roundAmount((totalsByCurrency.get(cur) || 0) + t.amount, 3)
    );
  }
  const totalsSummaryText = Array.from(totalsByCurrency.entries())
    .map(([cur, amt]) => `${cur} ${formatMoney(amt)}`)
    .join(" + ");

  if (summary.transfers.length > 0) {
    const transferWord =
      summary.transfers.length === 1 ? "1 transfer" : `${summary.transfers.length} transfers`;
    dom.desktopBreakdownMeta.textContent = `${transferWord} · ${totalsSummaryText}`;
  } else {
    dom.desktopBreakdownMeta.textContent = fxNoteText;
  }

  // Sticky footer primary & secondary summary lines
  if (hasActiveScan) {
    dom.summaryPrimary.textContent = "Scanning receipt…";
  } else if (summary.transfers.length === 1) {
    const t = summary.transfers[0];
    const verb = t.type === "payback" ? "pays back" : "owes";
    dom.summaryPrimary.textContent = `${t.from} ${verb} ${t.to} · ${t.currency} ${formatMoney(t.amount)}`;
  } else if (summary.transfers.length > 1) {
    dom.summaryPrimary.textContent = `${summary.transfers.length} transfers · ${totalsSummaryText}`;
  } else {
    dom.summaryPrimary.textContent = "Add payment details";
  }

  dom.summarySecondary.classList.remove("is-error");
  if (hasActiveScan) {
    dom.summarySecondary.textContent =
      "Waiting for receipt scan… (or tap Cancel scan)";
  } else if (firstNegativeDebtor) {
    dom.summarySecondary.textContent = `${firstNegativeDebtor.debtor} net total is negative`;
    dom.summarySecondary.classList.add("is-error");
  } else if (!summary.ok && summary.errors.length > 0) {
    dom.summarySecondary.textContent = summary.errors[0];
  } else if (foreignCurrencies.length > 0) {
    dom.summarySecondary.textContent = fxNoteText;
  } else {
    dom.summarySecondary.textContent = "Tap for payment breakdown";
  }

  // Submit button & global controls
  const isBusy = state.submitting || state.session?.status === "SUBMITTING";
  dom.scopeSelect.disabled = isBusy;
  dom.addEntryBtn.disabled =
    isBusy || state.entries.length >= MAX_BATCH_ENTRIES;
  dom.submitBtn.disabled = isBusy || hasActiveScan || !summary.ok;
  dom.submitSpinner.hidden = !isBusy;
  dom.submitBtnLabel.textContent = isBusy
    ? "Submitting…"
    : state.entries.length > 1
      ? `Submit (${state.entries.length})`
      : "Submit";

  return { summary, hasActiveScan };
}

function setDrawerOpen(open) {
  state.drawerOpen = open;
  dom.breakdownDrawer.hidden = !open;
  dom.summaryToggleBtn.setAttribute("aria-expanded", String(open));
}

/* ---------- Submitted Multi-Entry Confirmation View ---------- */

function renderSubmittedView(session) {
  showWorkspace();
  dom.workspace.dataset.hasPhoto = "false";
  revokeAllObjectUrls();

  dom.editorForm.hidden = true;
  dom.footerRegion.hidden = true;
  dom.submittedPanel.hidden = false;

  const result = session.submittedResult || {};
  const entries = Array.isArray(result.entries) ? result.entries : [];
  const baseCurrency =
    (typeof result.baseCurrency === "string" &&
      result.baseCurrency.trim().toUpperCase()) ||
    state.unifiedCurrency ||
    FALLBACK_CURRENCY;
  const ledgerId =
    typeof result.ledgerId === "string" && result.ledgerId.trim()
      ? result.ledgerId.trim()
      : "main";
  const ledgerName =
    typeof result.ledgerName === "string" ? result.ledgerName.trim() : "";

  dom.submittedTitle.textContent =
    entries.length <= 1
      ? "Payment submitted"
      : `${entries.length} payments submitted`;

  if (session.warning) {
    dom.submittedWarningText.textContent = session.warning;
    dom.submittedWarningBanner.hidden = false;
  } else {
    dom.submittedWarningBanner.hidden = true;
  }

  dom.submittedMeta.replaceChildren();
  const chips = [];
  if (ledgerId !== "main" && ledgerName) {
    chips.push(`Group: ${ledgerName}`);
  }
  chips.push(`Currency: ${baseCurrency}`);
  chips.push(
    entries.length === 1 ? "1 payment entry" : `${entries.length} payment entries`
  );
  for (const label of chips) {
    const chip = document.createElement("span");
    chip.className = "meta-chip";
    chip.textContent = label;
    dom.submittedMeta.appendChild(chip);
  }

  dom.submittedEntries.replaceChildren();
  if (entries.length === 0) {
    const empty = document.createElement("p");
    empty.className = "breakdown-empty";
    empty.textContent = "No balance records recorded.";
    dom.submittedEntries.appendChild(empty);
    return;
  }

  entries.forEach((entry, index) => {
    const block = document.createElement("article");
    block.className = "submitted-entry-block";

    const header = document.createElement("div");
    header.className = "submitted-entry-header";

    const leftTitle = document.createElement("div");
    leftTitle.className = "submitted-entry-heading";

    const badge = document.createElement("span");
    const isDirect = entry.type === "direct";
    const isPayback =
      entry.type === "payback" || (isDirect && entry.operation === "payback");
    badge.className = isPayback
      ? "entry-type-badge is-payback"
      : "entry-type-badge";
    badge.textContent = isPayback ? "Pay back" : "Owe";

    const headingText = document.createElement("h2");
    headingText.className = "section-title";
    const entryLabel =
      isDirect || entry.type === "payback"
        ? (entry.reason || "").trim()
        : (entry.title || "").trim();
    headingText.textContent = entryLabel
      ? `Payment #${index + 1} · ${entryLabel}`
      : `Payment #${index + 1}`;

    leftTitle.append(badge, headingText);

    const rightMeta = document.createElement("span");
    rightMeta.className = "section-count";
    const cur =
      (typeof entry.currency === "string" && entry.currency.trim().toUpperCase()) ||
      baseCurrency;
    rightMeta.textContent = entry.serviceCharge ? `${cur} · +10%` : cur;

    header.append(leftTitle, rightMeta);
    block.appendChild(header);

    if (cur !== baseCurrency && typeof entry.exchangeRate === "number") {
      const fxNote = document.createElement("p");
      fxNote.className = "fx-note";
      fxNote.textContent = `Converted from ${cur} to ${baseCurrency} (1 ${cur} = ${entry.exchangeRate} ${baseCurrency}).`;
      block.appendChild(fxNote);
    }

    const list = document.createElement("div");
    list.className = "breakdown-list";

    if (isDirect || entry.type === "payback") {
      const payers = Array.isArray(entry.payers) ? entry.payers : [];
      const payee = entry.payee || "payee";
      const amount = Number(entry.amount) || 0;
      const verb = isPayback ? "pays back" : "owes";
      for (const payer of payers) {
        const rowEl = document.createElement("div");
        rowEl.className = "breakdown-row";

        const left = document.createElement("span");
        left.className = "breakdown-debtor";
        left.textContent = payer;

        const sub = document.createElement("span");
        sub.className = "breakdown-subtext";
        sub.textContent = `${verb} ${payee}`;
        left.appendChild(sub);

        const amt = document.createElement("span");
        amt.className = "breakdown-amount";
        amt.textContent = `${baseCurrency} ${formatMoney(amount)}`;

        rowEl.append(left, amt);
        list.appendChild(rowEl);
      }
    } else {
      const records = Array.isArray(entry.records) ? entry.records : [];
      const payer = entry.payer || "payer";
      for (const rec of records) {
        const rowEl = document.createElement("div");
        rowEl.className = "breakdown-row";

        const left = document.createElement("span");
        left.className = "breakdown-debtor";
        left.textContent = rec.debtor;

        const sub = document.createElement("span");
        sub.className = "breakdown-subtext";
        sub.textContent = `owes ${payer}`;
        left.appendChild(sub);

        const amt = document.createElement("span");
        amt.className = "breakdown-amount";
        amt.textContent = `${baseCurrency} ${formatMoney(Number(rec.amount) || 0)}`;

        rowEl.append(left, amt);
        list.appendChild(rowEl);
      }
    }

    block.appendChild(list);
    dom.submittedEntries.appendChild(block);
  });
}

/* ---------- Batch Submit Handler ---------- */

function showSubmitError(message) {
  dom.submitErrorText.textContent = message;
  dom.submitErrorBanner.hidden = false;
  dom.submitErrorBanner.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

async function handleSubmitBatch() {
  if (state.submitting || state.session?.status === "SUBMITTING") {
    return;
  }

  const { summary, hasActiveScan } = recomputeAndRenderSummary();
  if (!summary.ok || hasActiveScan) {
    return;
  }

  dom.submitErrorBanner.hidden = true;
  state.submitting = true;
  recomputeAndRenderSummary();

  const requestBody = {
    sessionId: state.sessionId,
    ledgerId: state.ledgerId,
    entries: state.entries.map((entry) => {
      if (entry.type === "direct") {
        return {
          type: "direct",
          operation: entry.operation,
          payers: [...entry.payers],
          payee: entry.payee,
          amount: evaluateAmountExpression(entry.amountText),
          currency: entry.currency,
          serviceCharge: entry.serviceCharge,
          reason: entry.reason.trim(),
        };
      }
      if (entry.type === "payback") {
        return {
          type: "payback",
          payers: [...entry.payers],
          payee: entry.payee,
          amount: evaluateAmountExpression(entry.amountText),
          currency: entry.currency,
          serviceCharge: entry.serviceCharge,
          reason: entry.reason.trim(),
        };
      }
      const owePayload = {
        type: "owe",
        payer: entry.payer,
        title: entry.title.trim(),
        currency: entry.currency,
        serviceCharge: entry.serviceCharge,
        items: entry.items.map((row) => ({
          name: row.name.trim() || "Item",
          price: parsePriceInput(row.priceText, row.sign),
          owners: [...row.owners],
        })),
      };
      if (entry.uploadId) {
        owePayload.uploadId = entry.uploadId;
      }
      return owePayload;
    }),
  };

  try {
    const resp = await fetch("/api/submit-batch", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify(requestBody),
    });

    let data = {};
    try {
      data = await resp.json();
    } catch {
      data = {};
    }

    if (resp.ok) {
      state.submitting = false;
      stopPolling();
      const updatedSession = {
        ...(state.session || {}),
        status: data.status || "SUBMITTED",
        submittedResult: data.submittedResult || null,
        warning: data.warning ?? null,
      };
      state.session = updatedSession;
      renderSubmittedView(updatedSession);
      return;
    }

    const detail =
      typeof data.detail === "string" && data.detail.trim()
        ? data.detail.trim()
        : `Server returned HTTP ${resp.status}.`;

    state.submitting = false;
    recomputeAndRenderSummary();

    if (resp.status === 404) {
      showStatusScreen({
        title: "Session not found",
        message: detail,
        kind: "error",
      });
      return;
    }

    if (resp.status === 409 || resp.status === 410) {
      showSubmitError(detail);
      await pollSessionOnce();
      return;
    }

    showSubmitError(detail);
  } catch {
    state.submitting = false;
    recomputeAndRenderSummary();
    showSubmitError(
      "Network error while submitting. Check your connection and try again."
    );
  }
}

/* ---------- Cleanup & Event Wiring ---------- */

function cleanupResources() {
  stopPolling();
  for (const entry of state.entries) {
    if (entry.scanAbortController) {
      entry.scanAbortController.abort();
      entry.scanAbortController = null;
    }
  }
  revokeAllObjectUrls();
}

function initGlobalControls() {
  dom.scopeSelect.addEventListener("change", handleScopeChange);

  dom.addEntryBtn.addEventListener("click", () => {
    if (state.submitting || state.entries.length >= MAX_BATCH_ENTRIES) {
      return;
    }
    const newEntry = createPaymentEntry();
    state.entries.push(newEntry);
    const card = buildEntryCard(newEntry);
    dom.entriesList.appendChild(card);
    syncEntryHeadersAndAddButton();
    recomputeAndRenderSummary();
    card.scrollIntoView({ behavior: "smooth", block: "nearest" });
  });

  dom.dismissSubmitErrorBtn.addEventListener("click", () => {
    dom.submitErrorBanner.hidden = true;
  });

  dom.summaryToggleBtn.addEventListener("click", () => {
    if (window.matchMedia("(min-width: 900px)").matches) {
      return;
    }
    const nextOpen = !state.drawerOpen;
    if (
      nextOpen &&
      dom.workspace.dataset.hasPhoto === "true" &&
      state.preset === "full"
    ) {
      setReceiptPreset("split");
    }
    setDrawerOpen(nextOpen);
  });

  dom.submitBtn.addEventListener("click", handleSubmitBatch);

  dom.statusRetryBtn.addEventListener("click", () => {
    pollSessionOnce();
  });

  window.addEventListener("beforeunload", cleanupResources);
}

/* ---------- Synchronous Zero-Loading Boot ---------- */

function readInitialBootstrap() {
  const scriptEl = document.getElementById("initial-session");
  if (!scriptEl) {
    return null;
  }
  try {
    return JSON.parse(scriptEl.textContent || "");
  } catch {
    return null;
  }
}

function boot() {
  initViewerControls();
  initGlobalControls();

  const bootPayload = readInitialBootstrap();
  if (!bootPayload || typeof bootPayload !== "object") {
    showStatusScreen({
      title: "Unable to load session",
      message: "Session bootstrap data was missing or malformed.",
      kind: "error",
    });
    return;
  }

  if (!bootPayload.ok) {
    const status = bootPayload.status;
    showStatusScreen({
      title:
        typeof bootPayload.title === "string" && bootPayload.title.trim()
          ? bootPayload.title.trim()
          : status === 410
            ? "This session has expired"
            : "Session not found",
      message:
        typeof bootPayload.message === "string" && bootPayload.message.trim()
          ? bootPayload.message.trim()
          : "This payment link is invalid or unavailable.",
      kind: status === 410 ? "expired" : "error",
      showRetry: false,
    });
    return;
  }

  const session = bootPayload.session;
  if (!session || typeof session !== "object" || !session.sessionId) {
    showStatusScreen({
      title: "Session not found",
      message: "This payment link is invalid or has already been removed.",
      kind: "error",
    });
    return;
  }

  state.session = session;
  state.sessionId = session.sessionId;

  if (session.status === "SUBMITTED") {
    renderSubmittedView(session);
    return;
  }

  if (session.status === "SUBMITTING") {
    showStatusScreen({
      title: "Submitting payments…",
      message:
        "This session is currently being submitted. Waiting for confirmation.",
      kind: "loading",
      showRetry: true,
    });
    startSubmittingPoll();
    return;
  }

  // READY: hydrate immediately on first paint with zero fetch() and zero EventSource
  hydrateEditorFromSession(session);
}

boot();
