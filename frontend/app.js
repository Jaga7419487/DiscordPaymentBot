import {
  applyScopeChange,
  computeClientSplit,
  parsePriceInput,
  roundAmount,
} from "./math.js";

const POLL_INTERVAL_MS = 2500;
const FALLBACK_CURRENCY = "HKD";
const MIN_ZOOM = 1;
const MAX_ZOOM = 5;
const ZOOM_STEP = 1.35;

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
  zoomOutBtn: document.getElementById("zoom-out"),
  zoomInBtn: document.getElementById("zoom-in"),
  zoomResetBtn: document.getElementById("zoom-reset"),
  zoomLevel: document.getElementById("zoom-level"),
  presetButtons: Array.from(document.querySelectorAll("[data-preset-btn]")),

  processingPanel: document.getElementById("processing-panel"),
  processingTitle: document.getElementById("processing-title"),
  processingDesc: document.getElementById("processing-desc"),
  processingTransport: document.getElementById("processing-transport"),

  submittedPanel: document.getElementById("submitted-panel"),
  submittedWarningBanner: document.getElementById("submitted-warning-banner"),
  submittedWarningText: document.getElementById("submitted-warning-text"),
  submittedMeta: document.getElementById("submitted-meta"),
  submittedFxNote: document.getElementById("submitted-fx-note"),
  submittedRecordsTitle: document.getElementById("submitted-records-title"),
  submittedTotal: document.getElementById("submitted-total"),
  submittedRecords: document.getElementById("submitted-records"),

  editorForm: document.getElementById("editor-form"),
  parseErrorBanner: document.getElementById("parse-error-banner"),
  parseErrorText: document.getElementById("parse-error-text"),
  dismissParseErrorBtn: document.getElementById("dismiss-parse-error"),
  submitErrorBanner: document.getElementById("submit-error-banner"),
  submitErrorText: document.getElementById("submit-error-text"),
  dismissSubmitErrorBtn: document.getElementById("dismiss-submit-error"),

  scopeField: document.getElementById("scope-field"),
  scopeSelect: document.getElementById("scope-select"),
  payerPills: document.getElementById("payer-pills"),
  titleInput: document.getElementById("title-input"),
  currencySelect: document.getElementById("currency-select"),
  scToggle: document.getElementById("sc-toggle"),
  fxNote: document.getElementById("fx-note"),
  fxCurrencyCode: document.getElementById("fx-currency-code"),
  fxTargetCurrency: document.getElementById("fx-target-currency"),

  itemsCount: document.getElementById("items-count"),
  itemsList: document.getElementById("items-list"),
  addItemBtn: document.getElementById("add-item-btn"),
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

let nextItemUid = 1;

const state = {
  sessionId: null,
  session: null,
  scopes: [],
  ledgerId: "main",
  unifiedCurrency: FALLBACK_CURRENCY,
  users: [],
  supportedCurrencies: [FALLBACK_CURRENCY],
  payer: "",
  title: "",
  currency: FALLBACK_CURRENCY,
  serviceCharge: false,
  items: [],
  editorHydrated: false,
  parseErrorDismissed: false,
  submitting: false,
  drawerOpen: false,
  preset: "split",
  eventSource: null,
  pollTimer: null,
  currentImageUrl: "",
  rowRefs: new Map(),
};

const DOUBLE_TAP_DELAY_MS = 280;
const DOUBLE_TAP_MAX_DIST_PX = 28;
const TAP_MOVE_THRESHOLD_PX = 10;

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

function createItemRow({ name = "", price = null, owners = [] } = {}) {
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
  };
}

function extractSessionId(pathname = window.location.pathname) {
  const match = pathname.match(/^\/session\/([^/?#]+)\/?$/);
  if (!match) {
    return null;
  }
  try {
    const decoded = decodeURIComponent(match[1]).trim();
    return decoded || null;
  } catch {
    return null;
  }
}

function formatMoney(amount) {
  const rounded = roundAmount(amount, 3);
  const hasThirdDecimal =
    Math.abs(rounded * 100 - Math.round(rounded * 100)) > 1e-6;
  return hasThirdDecimal ? rounded.toFixed(3) : rounded.toFixed(2);
}

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

/* ---------- Full-Screen Status Views ---------- */

function showStatusScreen({
  title,
  message,
  kind = "loading",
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

/* ---------- Receipt Photo & Zoom/Pan Viewer ---------- */

function updateReceiptImage(imageUrl) {
  const cleanUrl = typeof imageUrl === "string" ? imageUrl.trim() : "";
  if (cleanUrl === state.currentImageUrl && cleanUrl !== "") {
    return;
  }
  state.currentImageUrl = cleanUrl;

  if (!cleanUrl) {
    dom.receiptImg.hidden = true;
    dom.receiptImg.removeAttribute("src");
    dom.receiptEmpty.hidden = false;
    return;
  }

  dom.receiptEmpty.hidden = true;
  dom.receiptImg.hidden = false;
  dom.receiptImg.src = cleanUrl;
  resetViewer();
}

function clampViewerTranslation() {
  if (viewer.scale <= 1.001) {
    viewer.scale = 1;
    viewer.tx = 0;
    viewer.ty = 0;
    return;
  }
  const rect = dom.receiptCanvas.getBoundingClientRect();
  const maxX = Math.max(80, (rect.width * (viewer.scale - 1)) / 2 + rect.width * 0.25);
  const maxY = Math.max(80, (rect.height * (viewer.scale - 1)) / 2 + rect.height * 0.25);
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
    viewer.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });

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
    viewer.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });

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

/* ---------- Transport: EventSource SSE + 2.5s Polling Fallback ---------- */

function stopLiveUpdates() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  if (state.pollTimer !== null) {
    window.clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

function startPollingFallback() {
  if (state.pollTimer !== null) {
    return;
  }
  dom.processingTransport.textContent = "Checking for updates every 2.5s…";
  state.pollTimer = window.setInterval(() => {
    fetchSessionOnce({ fromPoll: true });
  }, POLL_INTERVAL_MS);
}

async function fetchSessionOnce({ fromPoll = false } = {}) {
  const url = `/api/sessions/${encodeURIComponent(state.sessionId)}`;
  try {
    const resp = await fetch(url, {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });

    if (resp.status === 404) {
      stopLiveUpdates();
      showStatusScreen({
        title: "Session not found",
        message:
          "This receipt split link is invalid or has already been removed.",
        kind: "error",
      });
      return;
    }

    if (resp.status === 410) {
      stopLiveUpdates();
      let detail = "This session has expired. Send the receipt image in Discord again to start a new split.";
      try {
        const body = await resp.json();
        if (body?.detail) {
          detail = body.detail;
        }
      } catch {
        // Use fallback copy
      }
      showStatusScreen({
        title: "This session has expired",
        message: detail,
        kind: "expired",
      });
      return;
    }

    if (!resp.ok) {
      if (state.session?.status === "PROCESSING") {
        startPollingFallback();
      } else if (!fromPoll && !state.session) {
        showStatusScreen({
          title: "Unable to load session",
          message: `The server returned HTTP ${resp.status}. Please try again.`,
          kind: "error",
          showRetry: true,
        });
      }
      return;
    }

    const data = await resp.json();
    applySessionSnapshot(data);

    if (data.status === "PROCESSING" || (data.status === "SUBMITTING" && !state.submitting)) {
      startPollingFallback();
    } else {
      stopLiveUpdates();
    }
  } catch {
    if (state.session?.status === "PROCESSING") {
      startPollingFallback();
    } else if (!fromPoll && !state.session) {
      showStatusScreen({
        title: "Connection problem",
        message: "Could not reach the server. Check your connection and retry.",
        kind: "error",
        showRetry: true,
      });
    }
  }
}

function connectSessionStream() {
  stopLiveUpdates();

  if (typeof EventSource === "undefined") {
    fetchSessionOnce();
    return;
  }

  const sseUrl = `/api/sessions/${encodeURIComponent(state.sessionId)}/events`;
  const source = new EventSource(sseUrl);
  state.eventSource = source;

  source.addEventListener("open", () => {
    dom.processingTransport.textContent = "Live updates connected";
  });

  source.addEventListener("session", (event) => {
    try {
      const data = JSON.parse(event.data);
      applySessionSnapshot(data);
      if (data.status !== "PROCESSING") {
        stopLiveUpdates();
        if (data.status === "SUBMITTING" && !state.submitting) {
          startPollingFallback();
        }
      }
    } catch {
      // Ignore malformed frame and fall back to GET
      stopLiveUpdates();
      fetchSessionOnce();
    }
  });

  source.addEventListener("error", () => {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    fetchSessionOnce();
  });
}

/* ---------- Session State Hydration & View Switching ---------- */

function applySessionSnapshot(session) {
  state.session = session;
  showWorkspace();
  updateReceiptImage(session.imageUrl);

  const status = session.status;

  if (status === "PROCESSING") {
    dom.processingTitle.textContent = "Reading receipt items…";
    dom.processingDesc.textContent =
      "Extracting dish names, prices, and service charge from your receipt. You can inspect the photo while you wait.";
    dom.processingPanel.hidden = false;
    dom.editorForm.hidden = true;
    dom.submittedPanel.hidden = true;
    dom.footerRegion.hidden = true;
    return;
  }

  if (status === "SUBMITTED") {
    state.submitting = false;
    renderSubmittedView(session);
    return;
  }

  if (status === "SUBMITTING" && !state.editorHydrated) {
    dom.processingTitle.textContent = "Submitting split…";
    dom.processingDesc.textContent =
      "This session is currently being submitted. Waiting for confirmation.";
    dom.processingPanel.hidden = false;
    dom.editorForm.hidden = true;
    dom.submittedPanel.hidden = true;
    dom.footerRegion.hidden = true;
    return;
  }

  // READY, ERROR, or local SUBMITTING
  dom.processingPanel.hidden = true;
  dom.submittedPanel.hidden = true;
  dom.editorForm.hidden = false;
  dom.footerRegion.hidden = false;

  if (!state.editorHydrated) {
    hydrateEditorFromSession(session);
    state.editorHydrated = true;
  }

  if (status === "ERROR" && !state.parseErrorDismissed) {
    dom.parseErrorText.textContent =
      session.error ||
      "Could not parse receipt automatically — you can enter items manually.";
    dom.parseErrorBanner.hidden = false;
  } else if (status === "READY") {
    dom.parseErrorBanner.hidden = true;
  }

  recomputeAndRenderSummary();
}

function hydrateEditorFromSession(session) {
  const rawScopes = Array.isArray(session.scopes)
    ? session.scopes.filter(
        (scope) =>
          scope && typeof scope === "object" && typeof scope.ledgerId === "string"
      )
    : [];
  state.scopes = rawScopes;

  let defaultPayer = session.defaultPayer;
  if (state.scopes.length > 0) {
    const activeScope =
      state.scopes.find((scope) => scope.ledgerId === session.defaultLedgerId) ||
      state.scopes[0];
    state.ledgerId = activeScope.ledgerId;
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
    defaultPayer = activeScope.defaultPayer ?? session.defaultPayer;
  } else {
    state.ledgerId =
      typeof session.defaultLedgerId === "string" && session.defaultLedgerId.trim()
        ? session.defaultLedgerId.trim()
        : "main";
    state.users = Array.isArray(session.users) ? [...session.users] : [];
    state.unifiedCurrency = FALLBACK_CURRENCY;
  }

  state.supportedCurrencies =
    Array.isArray(session.supportedCurrencies) &&
    session.supportedCurrencies.length > 0
      ? [...session.supportedCurrencies]
      : [state.unifiedCurrency];

  state.payer =
    typeof defaultPayer === "string" && state.users.includes(defaultPayer)
      ? defaultPayer
      : "";

  const payload = session.payload && typeof session.payload === "object"
    ? session.payload
    : null;

  state.title =
    (payload?.title && String(payload.title).trim()) ||
    (session.titleHint && String(session.titleHint).trim()) ||
    "";

  const payloadCurrency =
    typeof payload?.currency === "string"
      ? payload.currency.trim().toUpperCase()
      : "";
  state.currency = state.supportedCurrencies.includes(payloadCurrency)
    ? payloadCurrency
    : state.supportedCurrencies.includes(state.unifiedCurrency)
      ? state.unifiedCurrency
      : state.supportedCurrencies[0];

  state.serviceCharge = Boolean(payload?.serviceChargeDetected);

  if (
    session.status === "READY" &&
    Array.isArray(payload?.items) &&
    payload.items.length > 0
  ) {
    state.items = payload.items.map((item) =>
      createItemRow({
        name: item?.name ?? "",
        price: typeof item?.price === "number" ? item.price : null,
        owners: Array.isArray(item?.owners) ? item.owners : [],
      })
    );
  } else {
    state.items = [createItemRow()];
  }

  renderScopeSelect();
  renderPayerPills();
  renderCurrencySelect();
  dom.titleInput.value = state.title;
  updateServiceChargeButton();
  updateFxNote();
  renderAllItems();
}

/* ---------- Metadata Rendering ---------- */

function renderScopeSelect() {
  dom.scopeSelect.replaceChildren();
  if (state.scopes.length <= 1) {
    dom.scopeField.hidden = true;
    return;
  }
  for (const scope of state.scopes) {
    const opt = document.createElement("option");
    opt.value = scope.ledgerId;
    const labelName = scope.isMain ? "Server" : scope.name || scope.ledgerId;
    const baseCur = (
      typeof scope.baseCurrency === "string" && scope.baseCurrency.trim()
        ? scope.baseCurrency.trim()
        : FALLBACK_CURRENCY
    ).toUpperCase();
    opt.textContent = `${labelName} (${baseCur})`;
    dom.scopeSelect.appendChild(opt);
  }
  dom.scopeSelect.value = state.ledgerId;
  dom.scopeField.hidden = false;
}

function renderPayerPills() {
  dom.payerPills.replaceChildren();
  for (const user of state.users) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "pill-btn";
    btn.setAttribute("role", "radio");
    btn.dataset.payer = user;
    btn.textContent = user;

    const selected = state.payer === user;
    btn.classList.toggle("is-selected", selected);
    btn.setAttribute("aria-checked", String(selected));

    btn.addEventListener("click", () => {
      if (state.submitting) {
        return;
      }
      state.payer = user;
      updatePayerPillSelection();
      recomputeAndRenderSummary();
    });

    dom.payerPills.appendChild(btn);
  }
}

function updatePayerPillSelection() {
  const buttons = dom.payerPills.querySelectorAll("[data-payer]");
  for (const btn of buttons) {
    const selected = btn.dataset.payer === state.payer;
    btn.classList.toggle("is-selected", selected);
    btn.setAttribute("aria-checked", String(selected));
  }
}

function renderCurrencySelect() {
  dom.currencySelect.replaceChildren();
  for (const code of state.supportedCurrencies) {
    const opt = document.createElement("option");
    opt.value = code;
    opt.textContent = code;
    dom.currencySelect.appendChild(opt);
  }
  dom.currencySelect.value = state.currency;
}

function updateServiceChargeButton() {
  dom.scToggle.classList.toggle("is-active", state.serviceCharge);
  dom.scToggle.setAttribute("aria-pressed", String(state.serviceCharge));
}

function updateFxNote() {
  const isForeign = state.currency !== state.unifiedCurrency;
  dom.fxNote.hidden = !isForeign;
  if (isForeign) {
    dom.fxCurrencyCode.textContent = state.currency;
    dom.fxTargetCurrency.textContent = state.unifiedCurrency;
  }
}

/* ---------- Item Rows Rendering & Incremental Updates ---------- */

function isRowNegative(row) {
  const parsed = parsePriceInput(row.priceText, row.sign);
  if (parsed !== null && parsed < 0) {
    return true;
  }
  return row.sign < 0;
}

function renderAllItems() {
  dom.itemsList.replaceChildren();
  state.rowRefs.clear();

  state.items.forEach((row) => {
    const card = buildItemCard(row);
    dom.itemsList.appendChild(card);
  });

  updateItemsCount();
  recomputeAndRenderSummary();
}

function updateItemsCount() {
  const count = state.items.length;
  dom.itemsCount.textContent = count === 1 ? "1 item" : `${count} items`;
}

function buildItemCard(row) {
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
  nameInput.value = row.name;
  nameInput.addEventListener("input", () => {
    row.name = nameInput.value;
  });

  const signBtn = document.createElement("button");
  signBtn.type = "button";
  signBtn.className = "sign-toggle-btn";
  signBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    const trimmed = row.priceText.trim();
    if (trimmed.startsWith("-")) {
      row.priceText = trimmed.slice(1).trimStart();
      priceInput.value = row.priceText;
      row.sign = 1;
    } else {
      row.sign = row.sign < 0 ? 1 : -1;
    }
    syncItemRowVisuals(row);
    recomputeAndRenderSummary();
  });

  const priceInput = document.createElement("input");
  priceInput.type = "text";
  priceInput.inputMode = "decimal";
  priceInput.autocomplete = "off";
  priceInput.className = "item-price-input";
  priceInput.placeholder = "0.00";
  priceInput.setAttribute("aria-label", "Item price");
  priceInput.value = row.priceText;
  priceInput.addEventListener("input", () => {
    row.priceText = priceInput.value;
    syncItemRowVisuals(row);
    recomputeAndRenderSummary();
  });

  const removeBtn = document.createElement("button");
  removeBtn.type = "button";
  removeBtn.className = "remove-item-btn";
  removeBtn.setAttribute("aria-label", "Remove item");
  removeBtn.textContent = "×";
  removeBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    const idx = state.items.findIndex((item) => item.uid === row.uid);
    if (idx !== -1) {
      state.items.splice(idx, 1);
      renderAllItems();
    }
  });

  topRow.append(nameInput, signBtn, priceInput, removeBtn);

  const ownersRow = document.createElement("div");
  ownersRow.className = "item-owners-row";
  ownersRow.setAttribute("role", "group");
  ownersRow.setAttribute("aria-label", "Item owners");

  const ownerButtons = new Map();
  for (const user of state.users) {
    const ownerBtn = document.createElement("button");
    ownerBtn.type = "button";
    ownerBtn.className = "pill-btn";
    ownerBtn.textContent = user;
    ownerBtn.dataset.owner = user;
    ownerBtn.addEventListener("click", () => {
      if (state.submitting) {
        return;
      }
      const existingIdx = row.owners.indexOf(user);
      if (existingIdx === -1) {
        row.owners.push(user);
      } else {
        row.owners.splice(existingIdx, 1);
      }
      syncItemRowVisuals(row);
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
    const allSelected =
      state.users.length > 0 &&
      state.users.every((u) => row.owners.includes(u));
    row.owners = allSelected ? [] : [...state.users];
    syncItemRowVisuals(row);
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

  state.rowRefs.set(row.uid, {
    card,
    nameInput,
    signBtn,
    priceInput,
    removeBtn,
    ownerButtons,
    allBtn,
    footerMeta,
    discountTag,
    errorMsg,
  });

  syncItemRowVisuals(row);
  return card;
}

function syncItemRowVisuals(row, errorText = null) {
  const ref = state.rowRefs.get(row.uid);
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

/* ---------- Live Split Math & Breakdown Rendering ---------- */

function buildSplitInputs() {
  return state.items.map((row) => ({
    name: row.name,
    price: parsePriceInput(row.priceText, row.sign),
    owners: row.owners,
  }));
}

function renderBreakdownList(container, split) {
  container.replaceChildren();

  if (split.negativeDebtors.length > 0) {
    for (const neg of split.negativeDebtors) {
      const rowEl = document.createElement("div");
      rowEl.className = "breakdown-row is-negative";

      const left = document.createElement("span");
      left.className = "breakdown-debtor";
      left.textContent = neg.debtor;

      const sub = document.createElement("span");
      sub.className = "breakdown-subtext";
      sub.textContent = "net discount exceeds items";
      left.appendChild(sub);

      const amt = document.createElement("span");
      amt.className = "breakdown-amount";
      amt.textContent = `${state.currency} ${formatMoney(neg.amount)}`;

      rowEl.append(left, amt);
      container.appendChild(rowEl);
    }
  }

  if (split.debtors.length === 0 && split.negativeDebtors.length === 0) {
    const empty = document.createElement("p");
    empty.className = "breakdown-empty";
    empty.textContent = state.payer
      ? "Assign prices and people to see who owes what."
      : "Select who paid, then assign items to people.";
    container.appendChild(empty);
    return;
  }

  for (const entry of split.debtors) {
    const rowEl = document.createElement("div");
    rowEl.className = "breakdown-row";

    const left = document.createElement("span");
    left.className = "breakdown-debtor";
    left.textContent = entry.debtor;

    if (state.payer) {
      const sub = document.createElement("span");
      sub.className = "breakdown-subtext";
      sub.textContent = `owes ${state.payer}`;
      left.appendChild(sub);
    }

    const amt = document.createElement("span");
    amt.className = "breakdown-amount";
    amt.textContent = `${state.currency} ${formatMoney(entry.amount)}`;

    rowEl.append(left, amt);
    container.appendChild(rowEl);
  }
}

function recomputeAndRenderSummary() {
  const split = computeClientSplit({
    payer: state.payer,
    serviceCharge: state.serviceCharge,
    items: buildSplitInputs(),
    validUsers: state.users.length > 0 ? state.users : null,
  });

  // Update per-row validation visuals without touching input focus
  state.items.forEach((row, index) => {
    const errText = split.itemErrors.get(index) || "";
    syncItemRowVisuals(row, errText);
  });

  // High-level validation banner (payer, negative debtors, zero-owe, empty items)
  const bannerMessages = split.errors.filter(
    (msg) => !msg.includes("needs a valid price") && !msg.includes("need a valid price")
  );

  if (bannerMessages.length > 0) {
    dom.validationBanner.replaceChildren();
    if (bannerMessages.length === 1) {
      dom.validationBanner.textContent = bannerMessages[0];
    } else {
      const list = document.createElement("ul");
      for (const msg of bannerMessages) {
        const li = document.createElement("li");
        li.textContent = msg;
        list.appendChild(li);
      }
      dom.validationBanner.appendChild(list);
    }
    dom.validationBanner.hidden = false;
  } else {
    dom.validationBanner.hidden = true;
  }

  // Render desktop & mobile breakdown lists
  renderBreakdownList(dom.desktopBreakdownList, split);
  renderBreakdownList(dom.drawerBreakdownList, split);

  const fxHint =
    state.currency !== state.unifiedCurrency
      ? `${state.currency} → ${state.unifiedCurrency} on submit`
      : state.serviceCharge
        ? "Includes +10% service charge"
        : state.unifiedCurrency;

  dom.desktopBreakdownMeta.textContent =
    split.debtors.length > 0 && state.payer
      ? `${split.debtors.length} owe ${state.payer} · ${state.currency} ${formatMoney(split.totalOwed)}`
      : fxHint;

  dom.drawerCurrencyNote.textContent = fxHint;

  // Sticky footer primary & secondary summary lines
  if (split.debtors.length > 0 && state.payer) {
    dom.summaryPrimary.textContent = `${split.debtors.length} owe ${state.payer} · ${state.currency} ${formatMoney(split.totalOwed)}`;
  } else if (!state.payer) {
    dom.summaryPrimary.textContent = "Select who paid";
  } else {
    dom.summaryPrimary.textContent = "No amounts owed yet";
  }

  dom.summarySecondary.classList.remove("is-error");
  if (split.negativeDebtors.length > 0) {
    dom.summarySecondary.textContent = `${split.negativeDebtors[0].debtor} net total is negative`;
    dom.summarySecondary.classList.add("is-error");
  } else if (split.itemErrors.size > 0) {
    dom.summarySecondary.textContent =
      split.itemErrors.size === 1
        ? "1 item needs price or owner"
        : `${split.itemErrors.size} items need price or owner`;
  } else if (state.currency !== state.unifiedCurrency) {
    dom.summarySecondary.textContent = `Converts ${state.currency} → ${state.unifiedCurrency} on submit`;
  } else if (state.serviceCharge) {
    dom.summarySecondary.textContent = "Includes +10% service charge · Tap for details";
  } else {
    dom.summarySecondary.textContent = "Tap for per-person breakdown";
  }

  // Submit button & scope control state
  const isBusy = state.submitting || state.session?.status === "SUBMITTING";
  dom.scopeSelect.disabled = isBusy;
  dom.submitBtn.disabled = isBusy || !split.ok;
  dom.submitSpinner.hidden = !isBusy;
  dom.submitBtnLabel.textContent = isBusy ? "Submitting…" : "Submit";

  return split;
}

function setDrawerOpen(open) {
  state.drawerOpen = open;
  dom.breakdownDrawer.hidden = !open;
  dom.summaryToggleBtn.setAttribute("aria-expanded", String(open));
}

/* ---------- Submitted Confirmation View ---------- */

function renderSubmittedView(session) {
  dom.processingPanel.hidden = true;
  dom.editorForm.hidden = true;
  dom.footerRegion.hidden = true;
  dom.submittedPanel.hidden = false;

  const result = session.submittedResult || {};
  const records = Array.isArray(result.records) ? result.records : [];
  const payer = result.payer || "payer";
  const title = result.title || "Receipt split";
  const baseCurrency =
    (typeof result.baseCurrency === "string" &&
      result.baseCurrency.trim().toUpperCase()) ||
    state.unifiedCurrency ||
    FALLBACK_CURRENCY;
  const currency = result.currency || baseCurrency;
  const exchangeRate = result.exchangeRate;
  const serviceCharge = Boolean(result.serviceCharge);
  const ledgerId =
    typeof result.ledgerId === "string" && result.ledgerId.trim()
      ? result.ledgerId.trim()
      : "main";
  const ledgerName =
    typeof result.ledgerName === "string" ? result.ledgerName.trim() : "";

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
  chips.push(`Title: ${title}`, `Paid by: ${payer}`, `Currency: ${currency}`);
  if (serviceCharge) {
    chips.push("+10% Service Charge");
  }
  for (const label of chips) {
    const chip = document.createElement("span");
    chip.className = "meta-chip";
    chip.textContent = label;
    dom.submittedMeta.appendChild(chip);
  }

  if (currency !== baseCurrency && typeof exchangeRate === "number") {
    dom.submittedFxNote.textContent = `Converted from ${currency} to ${baseCurrency} (1 ${currency} = ${exchangeRate} ${baseCurrency}).`;
    dom.submittedFxNote.hidden = false;
  } else {
    dom.submittedFxNote.hidden = true;
  }

  dom.submittedRecordsTitle.textContent = `Recorded amounts (${baseCurrency})`;

  const totalBase = roundAmount(
    records.reduce((sum, rec) => sum + (Number(rec.amount) || 0), 0),
    3
  );
  dom.submittedTotal.textContent = `Total ${baseCurrency} ${formatMoney(totalBase)}`;

  dom.submittedRecords.replaceChildren();
  if (records.length === 0) {
    const empty = document.createElement("p");
    empty.className = "breakdown-empty";
    empty.textContent = "No balance records recorded.";
    dom.submittedRecords.appendChild(empty);
  } else {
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
      dom.submittedRecords.appendChild(rowEl);
    }
  }
}

/* ---------- Submit Handler ---------- */

function showSubmitError(message) {
  dom.submitErrorText.textContent = message;
  dom.submitErrorBanner.hidden = false;
  dom.submitErrorBanner.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

async function handleSubmit() {
  if (state.submitting) {
    return;
  }

  const split = recomputeAndRenderSummary();
  if (!split.ok) {
    return;
  }

  dom.submitErrorBanner.hidden = true;
  state.submitting = true;
  recomputeAndRenderSummary();

  const requestBody = {
    sessionId: state.sessionId,
    ledgerId: state.ledgerId,
    payer: state.payer,
    title: state.title.trim(),
    currency: state.currency,
    serviceCharge: state.serviceCharge,
    items: state.items.map((row) => ({
      name: row.name.trim() || "Item",
      price: parsePriceInput(row.priceText, row.sign),
      owners: [...row.owners],
    })),
  };

  try {
    const resp = await fetch("/api/submit", {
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
      stopLiveUpdates();
      const updatedSession = {
        ...(state.session || {}),
        status: data.status || "SUBMITTED",
        submittedResult: data.submittedResult || null,
        warning: data.warning ?? null,
      };
      applySessionSnapshot(updatedSession);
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
      await fetchSessionOnce();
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

/* ---------- Event Wiring & Boot ---------- */

function initFormControls() {
  dom.scopeSelect.addEventListener("change", () => {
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
    const updated = applyScopeChange({
      scope: nextScope,
      currentPayer: state.payer,
      items: state.items,
    });
    state.ledgerId = updated.ledgerId;
    state.users = updated.users;
    state.unifiedCurrency = updated.unifiedCurrency;
    state.payer = updated.payer;
    state.items = updated.items;

    renderPayerPills();
    renderAllItems();
    updateFxNote();
    recomputeAndRenderSummary();
  });

  dom.titleInput.addEventListener("input", () => {
    state.title = dom.titleInput.value;
  });

  dom.currencySelect.addEventListener("change", () => {
    state.currency = dom.currencySelect.value;
    updateFxNote();
    recomputeAndRenderSummary();
  });

  dom.scToggle.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    state.serviceCharge = !state.serviceCharge;
    updateServiceChargeButton();
    recomputeAndRenderSummary();
  });

  dom.addItemBtn.addEventListener("click", () => {
    if (state.submitting) {
      return;
    }
    const newRow = createItemRow();
    state.items.push(newRow);
    renderAllItems();
    const ref = state.rowRefs.get(newRow.uid);
    if (ref) {
      ref.nameInput.focus();
      ref.card.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  });

  dom.dismissParseErrorBtn.addEventListener("click", () => {
    state.parseErrorDismissed = true;
    dom.parseErrorBanner.hidden = true;
  });

  dom.dismissSubmitErrorBtn.addEventListener("click", () => {
    dom.submitErrorBanner.hidden = true;
  });

  dom.summaryToggleBtn.addEventListener("click", () => {
    if (window.matchMedia("(min-width: 900px)").matches) {
      return;
    }
    const nextOpen = !state.drawerOpen;
    if (nextOpen && state.preset === "full") {
      setReceiptPreset("split");
    }
    setDrawerOpen(nextOpen);
  });

  dom.submitBtn.addEventListener("click", handleSubmit);

  dom.statusRetryBtn.addEventListener("click", () => {
    showStatusScreen({
      title: "Loading session…",
      message: "Reconnecting to your receipt splitting session.",
      kind: "loading",
    });
    connectSessionStream();
  });

  window.addEventListener("beforeunload", stopLiveUpdates);
}

function boot() {
  initViewerControls();
  initFormControls();

  const sessionId = extractSessionId();
  if (!sessionId) {
    showStatusScreen({
      title: "Session not found",
      message: "No receipt session ID was provided in the URL.",
      kind: "error",
    });
    return;
  }

  state.sessionId = sessionId;
  connectSessionStream();
}

boot();
