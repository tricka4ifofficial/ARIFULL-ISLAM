(() => {
  "use strict";

  const APP_NAME = "TRICK A4IF COPYRIGHT REMOVER";
  const TRIAL_STORAGE_KEY = "ta4if_apk_trial_state_v1";
  const LICENSE_STORAGE_KEY = "ta4if_apk_license_state_v1";
  const TIER_STORAGE_KEY = "ta4if_apk_perf_tier_v1";
  const AI_CONFIG_KEY = "ta4if_apk_ai_bridge_cfg_v1";
  const AI_CATALOG_CACHE_KEY = "ta4if_apk_ai_catalog_cache_v1";
  const DEFAULT_TRIAL_DAYS = 7;
  const DEFAULT_TRIAL_MAX_EXPORTS = 15;

  const PERFORMANCE_PROFILES = {
    low: {
      label: "Low",
      preset: "ultrafast",
      crf: 26,
      maxRes: "720p",
      threads: 2,
      chunkSec: 180,
      maxZoom: 1.12,
      note: "Low (ultrafast, CRF 26, max 720p, safe memory cap)",
    },
    medium: {
      label: "Medium",
      preset: "veryfast",
      crf: 22,
      maxRes: "1080p",
      threads: 4,
      chunkSec: 600,
      maxZoom: 1.25,
      note: "Medium (veryfast, CRF 22, max 1080p)",
    },
    high: {
      label: "High",
      preset: "medium",
      crf: 18,
      maxRes: "4K",
      threads: 0,
      chunkSec: 0,
      maxZoom: 1.25,
      note: "High (medium preset, CRF 18, up to 4K)",
    },
  };

  function defaultProviders() {
    return {
      gemini_free: {
        providerId: "gemini_free",
        displayName: "Gemini API (Free Tier REST)",
        providerType: "gemini_rest",
        baseUrl: "https://generativelanguage.googleapis.com/v1beta",
        defaultModel: "gemini-2.5-flash",
        models: ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"],
        rpmLimit: 15,
        rpdLimit: 1000,
        requiresApiKey: true,
        notes: "Uses your own free-tier Gemini API key.",
      },
      groq_free: {
        providerId: "groq_free",
        displayName: "Groq Cloud (Free Tier)",
        providerType: "openai_compatible",
        baseUrl: "https://api.groq.com/openai/v1",
        defaultModel: "llama-3.1-8b-instant",
        models: ["llama-3.1-8b-instant", "llama-3.3-70b-versatile", "gemma2-9b-it"],
        rpmLimit: 30,
        rpdLimit: 14400,
        requiresApiKey: true,
        notes: "OpenAI-compatible fast inference with free-tier rate caps.",
      },
      openrouter_free: {
        providerId: "openrouter_free",
        displayName: "OpenRouter (:free Models)",
        providerType: "openai_compatible",
        baseUrl: "https://openrouter.ai/api/v1",
        defaultModel: "meta-llama/llama-3.2-3b-instruct:free",
        models: [
          "meta-llama/llama-3.2-3b-instruct:free",
          "google/gemma-2-9b-it:free",
          "mistralai/mistral-7b-instruct:free",
        ],
        rpmLimit: 20,
        rpdLimit: 200,
        requiresApiKey: true,
        notes: "Filters live /models to :free models.",
      },
      huggingface_free: {
        providerId: "huggingface_free",
        displayName: "Hugging Face Inference API",
        providerType: "huggingface_inference",
        baseUrl: "https://api-inference.huggingface.co",
        defaultModel: "Qwen/Qwen2.5-7B-Instruct",
        models: ["Qwen/Qwen2.5-7B-Instruct", "mistralai/Mistral-7B-Instruct-v0.3"],
        rpmLimit: 15,
        rpdLimit: null,
        requiresApiKey: true,
        notes: "Free serverless inference may return HTTP 503 while cold-loading.",
      },
      custom_openai: {
        providerId: "custom_openai",
        displayName: "Custom OpenAI-Compatible / Local",
        providerType: "openai_compatible",
        baseUrl: "http://127.0.0.1:11434/v1",
        defaultModel: "llama3.2",
        models: ["llama3.2", "qwen2.5:7b"],
        rpmLimit: null,
        rpdLimit: null,
        requiresApiKey: false,
        notes: "Works with user-supplied OpenAI-compatible HTTPS or localhost endpoints.",
      },
    };
  }

  const state = {
    activeTab: "videoMaker",
    tier: "medium",
    activeJobId: null,
    tabFiles: {
      videoMaker: { main: null, personal: null, blocker: null, objectUrl: null, meta: null },
      shorts: { input: null, bgm: null, objectUrl: null, meta: null },
      movieCut: { input: null, personal: null, objectUrl: null, meta: null, trimStart: null, trimEnd: null },
    },
    aiProviders: defaultProviders(),
    aiConfig: {
      activeProviderId: "gemini_free",
      activeModel: "gemini-2.5-flash",
      customEndpointUrl: "",
      remoteCatalogUrl: "",
      apiKeys: {},
      quotaState: {},
      lastSyncIso: null,
      lastSyncSource: "builtin_defaults",
      lastSyncError: "",
    },
  };

  const $ = (id) => document.getElementById(id);

  function formatTimecode(sec) {
    const safe = Math.max(0, Number(sec) || 0);
    const totalTenths = Math.round(safe * 10);
    const tenths = totalTenths % 10;
    const whole = Math.floor(totalTenths / 10);
    const hrs = Math.floor(whole / 3600);
    const mins = Math.floor((whole % 3600) / 60);
    const secs = whole % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return hrs > 0
      ? `${pad(hrs)}:${pad(mins)}:${pad(secs)}.${tenths}`
      : `${pad(mins)}:${pad(secs)}.${tenths}`;
  }

  function appendLog(line) {
    const logEl = $("diagnosticsLog");
    if (!logEl) return;
    const ts = new Date().toLocaleTimeString();
    logEl.textContent += `[${ts}] ${line}\n`;
    logEl.scrollTop = logEl.scrollHeight;
  }

  function maskSecret(key) {
    const cleaned = String(key || "").trim();
    if (!cleaned) return "(not set)";
    if (cleaned.length <= 8) return "*".repeat(cleaned.length);
    return `${cleaned.slice(0, 4)}...${cleaned.slice(-4)}`;
  }

  function clampNum(val, low, high, fallback) {
    const num = Number(val);
    if (!Number.isFinite(num)) return fallback;
    return Math.max(low, Math.min(high, num));
  }

  // -------------------------------------------------------------------
  // Honest Native Android FFmpeg, Capabilities & License Bridge Detection
  // -------------------------------------------------------------------

  function readAndroidNativeCapabilities() {
    if (
      window.AndroidNativeCapabilities &&
      typeof window.AndroidNativeCapabilities.getCapabilitiesJson === "function"
    ) {
      try {
        return JSON.parse(window.AndroidNativeCapabilities.getCapabilitiesJson());
      } catch (_) {
        return null;
      }
    }
    return null;
  }

  function detectNativeFFmpegBridge() {
    const cap = window.Capacitor;
    const plugins = cap && cap.Plugins ? cap.Plugins : {};
    const candidates = ["FFmpegBridge", "FFmpegKit", "MediaProcessor"];
    for (const name of candidates) {
      if (plugins[name] && typeof plugins[name].executeJob === "function") {
        return { available: true, kind: "capacitor", pluginName: name, plugin: plugins[name] };
      }
    }
    const caps = readAndroidNativeCapabilities();
    if (
      window.AndroidFFmpegBridge &&
      typeof window.AndroidFFmpegBridge.executeJob === "function" &&
      caps &&
      caps.nativeFFmpegLinked === true
    ) {
      return {
        available: true,
        kind: "webview",
        pluginName: `AndroidFFmpegBridge (${caps.engineKind || "native"})`,
        plugin: window.AndroidFFmpegBridge,
      };
    }
    return { available: false, kind: null, pluginName: null, plugin: null };
  }

  function detectNativeLicenseBridge() {
    const plugins = window.Capacitor && window.Capacitor.Plugins ? window.Capacitor.Plugins : {};
    if (plugins.TrialLicenseBridge && typeof plugins.TrialLicenseBridge.verifyKey === "function") {
      return { kind: "capacitor", api: plugins.TrialLicenseBridge };
    }
    if (window.AndroidTrialLicenseBridge && typeof window.AndroidTrialLicenseBridge.verifyKey === "function") {
      return { kind: "webview", api: window.AndroidTrialLicenseBridge };
    }
    return null;
  }

  function refreshBridgeBanner() {
    const bridge = detectNativeFFmpegBridge();
    const caps = readAndroidNativeCapabilities();
    const badge = $("bridgeBadge");
    const box = $("bridgeStatusBox");

    if (bridge.available) {
      badge.className = "pill-btn pill-ok";
      badge.textContent = `Native FFmpeg: ${bridge.pluginName}`;
      box.className = "bridge-box bridge-ready";
      const capDetail = caps && caps.engineTarget ? ` Engine: ${caps.engineTarget}.` : "";
      box.textContent =
        `Native Android media bridge '${bridge.pluginName}' ready.${capDetail} Exports run on-device via real FFmpeg.`;
    } else {
      badge.className = "pill-btn pill-warn";
      badge.textContent = "Native FFmpeg: Not Bound";
      box.className = "bridge-box bridge-missing";
      const capDetail = caps
        ? ` Device RAM ~${caps.totalRamMb || "?"} MB (recommended tier: ${caps.recommendedTier || "medium"}). ${caps.message || ""}`
        : "";
      box.textContent =
        "Native Android FFmpeg execution binary/plugin (FFmpegKit AAR or libffmpeg.so) is not bundled into this APK yet." +
        capDetail +
        " Local preview, parameter validation, HMAC license checks, and AI Bridges work normally without faking renders.";
    }
  }

  // -------------------------------------------------------------------
  // Trial & Owner-Issued License Status (Real HMAC Verification Path)
  // -------------------------------------------------------------------

  function loadTrialState() {
    const now = Date.now();
    try {
      const raw = localStorage.getItem(TRIAL_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed.startedAtMs === "number") {
          return parsed;
        }
      }
    } catch (_) {
      // ignore
    }
    const fresh = {
      startedAtMs: now,
      lastSeenMs: now,
      exportsUsed: 0,
    };
    localStorage.setItem(TRIAL_STORAGE_KEY, JSON.stringify(fresh));
    return fresh;
  }

  function loadStoredLicense() {
    try {
      const raw = localStorage.getItem(LICENSE_STORAGE_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch (_) {
      return null;
    }
  }

  function decodeBase64UrlJson(b64url) {
    const normalized = b64url.replace(/-/g, "+").replace(/_/g, "/");
    const padded = normalized + "=".repeat((4 - (normalized.length % 4)) % 4);
    return JSON.parse(atob(padded));
  }

  function inspectLicenseKeyFormat(key) {
    const cleaned = String(key || "").replace(/\s+/g, "");
    const parts = cleaned.split(".");
    if (parts.length !== 3 || parts[0] !== "TA4IF1" || !parts[1] || !parts[2]) {
      return { validFormat: false, reason: "Expected signed key format: TA4IF1.<payload>.<signature>." };
    }
    try {
      const payload = decodeBase64UrlJson(parts[1]);
      if (!payload || payload.v !== 1 || !payload.lid || !payload.plan) {
        return { validFormat: false, reason: "Malformed license payload fields." };
      }
      return { validFormat: true, key: cleaned, payload };
    } catch (err) {
      return { validFormat: false, reason: `Cannot decode license payload: ${err.message}` };
    }
  }

  function evaluateAccessStatus() {
    const nowSec = Math.floor(Date.now() / 1000);
    const storedLic = loadStoredLicense();

    if (storedLic && storedLic.verifiedByNative && storedLic.payload) {
      const p = storedLic.payload;
      const isLifetime = p.exp === null || p.exp === undefined;
      if (!isLifetime && nowSec >= Number(p.exp)) {
        return {
          allowed: false,
          mode: "EXPIRED",
          plan: p.plan,
          summary: `License '${p.plan}' expired on ${new Date(p.exp * 1000).toISOString()}.`,
        };
      }
      const remDays = isLifetime ? null : Math.max(0, (Number(p.exp) - nowSec) / 86400);
      return {
        allowed: true,
        mode: isLifetime ? "LIFETIME" : "SUBSCRIPTION",
        plan: p.plan,
        summary: isLifetime
          ? `${p.plan} Lifetime License verified.`
          : `${p.plan} Subscription active (${remDays.toFixed(1)} days remaining).`,
      };
    }

    const trial = loadTrialState();
    const nowMs = Date.now();
    if (nowMs + 300000 < Number(trial.lastSeenMs || 0)) {
      return {
        allowed: false,
        mode: "TAMPERED",
        plan: "FREE TRIAL",
        summary: "Trial locked: device clock moved backwards relative to last recorded session.",
      };
    }
    if (nowMs > Number(trial.lastSeenMs || 0)) {
      trial.lastSeenMs = nowMs;
      localStorage.setItem(TRIAL_STORAGE_KEY, JSON.stringify(trial));
    }

    const expiresMs = Number(trial.startedAtMs) + DEFAULT_TRIAL_DAYS * 86400 * 1000;
    const remDays = Math.max(0, (expiresMs - nowMs) / (86400 * 1000));
    const used = Number(trial.exportsUsed || 0);
    const remExports = Math.max(0, DEFAULT_TRIAL_MAX_EXPORTS - used);

    if (nowMs >= expiresMs) {
      return {
        allowed: false,
        mode: "EXPIRED",
        plan: "FREE TRIAL",
        summary: "Free Trial time expired. Activate a verified License Key to continue.",
      };
    }
    if (remExports <= 0) {
      return {
        allowed: false,
        mode: "QUOTA_EXCEEDED",
        plan: "FREE TRIAL",
        summary: `Free Trial export quota reached (${used}/${DEFAULT_TRIAL_MAX_EXPORTS}).`,
      };
    }

    return {
      allowed: true,
      mode: "TRIAL",
      plan: "FREE TRIAL",
      summary: `Free Trial active: ${remDays.toFixed(1)} days left, ${remExports}/${DEFAULT_TRIAL_MAX_EXPORTS} exports remaining.`,
    };
  }

  function refreshLicenseUI() {
    const status = evaluateAccessStatus();
    const badge = $("licenseBadge");
    badge.textContent = status.allowed
      ? `${status.plan} (${status.mode})`
      : `${status.mode} — Activate`;
    badge.className = status.allowed ? "pill-btn pill-primary" : "pill-btn pill-warn";

    const box = $("licenseSummaryBox");
    if (box) {
      box.innerHTML = `
        <div><strong>Mode:</strong> ${status.mode}</div>
        <div><strong>Plan:</strong> ${status.plan}</div>
        <div><strong>Details:</strong> ${status.summary}</div>
      `;
    }
  }

  async function handleActivateLicense() {
    const feedback = $("licenseFeedback");
    const rawKey = $("licenseKeyInput").value;
    const inspected = inspectLicenseKeyFormat(rawKey);
    if (!inspected.validFormat) {
      feedback.textContent = inspected.reason;
      return;
    }

    const nativeLic = detectNativeLicenseBridge();
    if (!nativeLic) {
      feedback.textContent =
        "Key format is valid (" +
        inspected.payload.plan +
        "), but cryptographic HMAC verification requires the native Android TrialLicenseBridge.";
      appendLog("[LICENSE] Verification deferred: native TrialLicenseBridge not available.");
      return;
    }

    try {
      let res;
      if (nativeLic.kind === "webview") {
        res = JSON.parse(nativeLic.api.verifyKey(inspected.key));
      } else {
        res = await nativeLic.api.verifyKey({ licenseKey: inspected.key });
      }
      if (res && res.allowed) {
        localStorage.setItem(
          LICENSE_STORAGE_KEY,
          JSON.stringify({
            verifiedByNative: true,
            payload: res.payload || inspected.payload,
            activatedAtMs: Date.now(),
          })
        );
        feedback.textContent = res.reason || "License verified and activated.";
        $("licenseKeyInput").value = "";
        refreshLicenseUI();
        appendLog(`[LICENSE] ${res.reason || "Activated"}`);
      } else {
        feedback.textContent = (res && res.reason) || "Native license verification failed.";
      }
    } catch (err) {
      feedback.textContent = `License verification error: ${err.message || err}`;
    }
  }

  // -------------------------------------------------------------------
  // Bridge #1 (AI Model & Catalog Connector) + Bridge #2 (Workflow Assistant)
  // -------------------------------------------------------------------

  function loadAIConnectorState() {
    try {
      const cached = localStorage.getItem(AI_CATALOG_CACHE_KEY);
      if (cached) {
        const parsed = JSON.parse(cached);
        if (parsed && typeof parsed === "object") {
          Object.keys(parsed).forEach((pid) => {
            if (parsed[pid] && parsed[pid].providerId) {
              state.aiProviders[pid] = parsed[pid];
            }
          });
        }
      }
    } catch (_) {
      // ignore malformed cache
    }

    try {
      const raw = localStorage.getItem(AI_CONFIG_KEY);
      if (raw) {
        const cfg = JSON.parse(raw);
        if (cfg && typeof cfg === "object") {
          state.aiConfig = {
            ...state.aiConfig,
            ...cfg,
            apiKeys: { ...(cfg.apiKeys || {}) },
            quotaState: { ...(cfg.quotaState || {}) },
          };
        }
      }
    } catch (_) {
      // ignore malformed config
    }
  }

  function saveAIConnectorState() {
    localStorage.setItem(AI_CONFIG_KEY, JSON.stringify(state.aiConfig));
    localStorage.setItem(AI_CATALOG_CACHE_KEY, JSON.stringify(state.aiProviders));
  }

  function validateHttpUrl(rawUrl) {
    const cleaned = String(rawUrl || "").trim();
    if (!cleaned) return "";
    let parsed;
    try {
      parsed = new URL(cleaned);
    } catch (_) {
      throw new Error("Invalid URL format.");
    }
    const host = parsed.hostname.toLowerCase();
    if (!host) {
      throw new Error("URL must include a valid hostname.");
    }
    if (parsed.protocol === "https:") {
      return cleaned.replace(/\/+$/, "");
    }
    if (parsed.protocol === "http:" && (host === "127.0.0.1" || host === "localhost" || host === "::1")) {
      return cleaned.replace(/\/+$/, "");
    }
    throw new Error("Only HTTPS URLs (or localhost/127.0.0.1 for local endpoints) are permitted.");
  }

  function parsePositiveInt(val) {
    if (val === null || val === undefined || typeof val === "boolean") return null;
    const n = Number(val);
    return Number.isInteger(n) && n > 0 ? n : null;
  }

  function parseRetryAfterSec(headerVal) {
    if (!headerVal) return null;
    const cleaned = String(headerVal).trim();
    if (!cleaned) return null;
    const num = Number(cleaned);
    if (Number.isFinite(num)) {
      return Math.max(15, Math.min(600, num));
    }
    const parsedMs = Date.parse(cleaned);
    if (Number.isFinite(parsedMs)) {
      const deltaSec = (parsedMs - Date.now()) / 1000;
      return Math.max(15, Math.min(600, deltaSec));
    }
    return null;
  }

  function validateCatalogPayload(data) {
    const rawList = Array.isArray(data)
      ? data
      : data && typeof data === "object" && Array.isArray(data.providers)
      ? data.providers
      : null;
    if (!rawList || !rawList.length) {
      throw new Error("Catalog JSON must be a non-empty array or { providers: [...] }.");
    }
    const idRe = /^[a-zA-Z0-9_-]{2,64}$/;
    const valid = [];
    const warnings = [];
    rawList.forEach((raw, idx) => {
      if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
        warnings.push(`Skipped non-object provider entry at index ${idx}.`);
        return;
      }
      const pid = String(raw.provider_id || "").trim();
      if (!idRe.test(pid)) {
        warnings.push(`Skipped invalid provider_id at index ${idx}.`);
        return;
      }
      if ("api_key" in raw || "apiKey" in raw || "secret" in raw || "token" in raw) {
        warnings.push(`Ignored unexpected key field in catalog entry '${pid}'.`);
      }
      let safeBaseUrl = "";
      try {
        safeBaseUrl = validateHttpUrl(String(raw.base_url || ""));
        if (!safeBaseUrl) throw new Error("base_url cannot be empty.");
      } catch (err) {
        warnings.push(`Skipped '${pid}' (${err.message}).`);
        return;
      }
      const rawModels = Array.isArray(raw.models) ? raw.models : [];
      const models = Array.from(
        new Set(rawModels.map((m) => String(m || "").trim()).filter(Boolean))
      ).slice(0, 80);
      const defModel = String(raw.default_model || "").trim() || models[0] || "";
      if (defModel && !models.includes(defModel)) {
        models.unshift(defModel);
      }
      if (!models.length) {
        warnings.push(`Skipped '${pid}' (no models defined).`);
        return;
      }
      valid.push({
        providerId: pid,
        displayName: String(raw.display_name || pid).trim() || pid,
        providerType: ["gemini_rest", "openai_compatible", "huggingface_inference"].includes(
          String(raw.provider_type || "").toLowerCase()
        )
          ? String(raw.provider_type).toLowerCase()
          : "openai_compatible",
        baseUrl: safeBaseUrl,
        defaultModel: defModel,
        models,
        rpmLimit: parsePositiveInt(raw.free_tier_rpm_limit),
        rpdLimit: parsePositiveInt(raw.free_tier_rpd_limit),
        requiresApiKey: raw.requires_api_key !== false,
        notes: String(raw.notes || "Synced from remote JSON catalog.").trim(),
      });
    });
    if (!valid.length) {
      throw new Error("Catalog JSON contained zero valid provider entries.");
    }
    return { valid, warnings };
  }

  function getActiveProvider() {
    const pid = state.aiConfig.activeProviderId;
    return state.aiProviders[pid] || Object.values(state.aiProviders)[0];
  }

  function resolveProviderEndpoint(prof) {
    if (prof.providerId === "custom_openai" && state.aiConfig.customEndpointUrl) {
      return state.aiConfig.customEndpointUrl.replace(/\/+$/, "");
    }
    return prof.baseUrl.replace(/\/+$/, "");
  }

  function getQuotaSnapshot(providerId) {
    const raw = state.aiConfig.quotaState[providerId] || {};
    const now = Date.now();
    const dayKey = new Date().toISOString().slice(0, 10);
    const inMinWindow = now - (Number(raw.minWindowStartMs) || 0) < 60000;
    return {
      minWindowStartMs: inMinWindow ? Number(raw.minWindowStartMs) : now,
      requestsInMin: inMinWindow ? Number(raw.requestsInMin) || 0 : 0,
      dayKey,
      requestsToday: raw.dayKey === dayKey ? Number(raw.requestsToday) || 0 : 0,
      cooldownUntilMs: Number(raw.cooldownUntilMs) || 0,
      lastHttpStatus: raw.lastHttpStatus || null,
    };
  }

  function canSendAIRequest(prof) {
    const snap = getQuotaSnapshot(prof.providerId);
    const now = Date.now();
    if (snap.cooldownUntilMs > now) {
      const waitS = Math.max(1, Math.ceil((snap.cooldownUntilMs - now) / 1000));
      return { ok: false, message: `${prof.displayName} in 429 cooldown (${waitS}s remaining).` };
    }
    if (prof.rpmLimit && snap.requestsInMin >= prof.rpmLimit) {
      return { ok: false, message: `Local free-tier RPM cap reached (${snap.requestsInMin}/${prof.rpmLimit}/min).` };
    }
    if (prof.rpdLimit && snap.requestsToday >= prof.rpdLimit) {
      return { ok: false, message: `Local free-tier RPD cap reached (${snap.requestsToday}/${prof.rpdLimit}/day).` };
    }
    return { ok: true, message: "Quota available." };
  }

  function recordAIOutcome(providerId, httpStatus, retryAfterHeader) {
    const now = Date.now();
    const snap = getQuotaSnapshot(providerId);
    if (now - snap.minWindowStartMs >= 60000) {
      snap.minWindowStartMs = now;
      snap.requestsInMin = 0;
    }
    snap.requestsInMin += 1;
    snap.requestsToday += 1;
    snap.lastHttpStatus = httpStatus;
    if (httpStatus === 429) {
      const waitSec = parseRetryAfterSec(retryAfterHeader) || 30;
      snap.cooldownUntilMs = now + waitSec * 1000;
    }
    state.aiConfig.quotaState[providerId] = snap;
    saveAIConnectorState();
  }

  async function fetchWithTimeout(url, options, timeoutMs = 15000) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      return await fetch(url, { ...options, signal: ctrl.signal });
    } finally {
      clearTimeout(timer);
    }
  }

  function getAIBridgeStatusSummary() {
    const prof = getActiveProvider();
    const activeModel = state.aiConfig.activeModel || prof.defaultModel;
    const storedKey = (state.aiConfig.apiKeys || {})[prof.providerId] || "";
    const snap = getQuotaSnapshot(prof.providerId);
    const now = Date.now();
    const cooldownSec = snap.cooldownUntilMs > now ? Math.max(1, Math.ceil((snap.cooldownUntilMs - now) / 1000)) : 0;
    const isOffline = typeof navigator !== "undefined" && navigator.onLine === false;
    const reasons = [];
    if (isOffline) reasons.push("device offline");
    if (prof.requiresApiKey && !storedKey) reasons.push("API key missing");
    if (cooldownSec > 0) reasons.push(`429 cooldown (${cooldownSec}s)`);
    if (state.aiConfig.lastSyncError) reasons.push("catalog sync fallback active");
    return {
      providerId: prof.providerId,
      providerName: prof.displayName,
      activeModel,
      hasApiKey: Boolean(storedKey),
      cooldownSec,
      isOffline,
      syncSource: state.aiConfig.lastSyncSource || "builtin_defaults",
      lastSyncIso: state.aiConfig.lastSyncIso || "never",
      lastSyncError: state.aiConfig.lastSyncError || "",
      remoteCatalogUrl: state.aiConfig.remoteCatalogUrl || "",
      fallbackActive: reasons.length > 0,
      fallbackReason: reasons.join("; "),
    };
  }

  function refreshAIBridgeBadge() {
    const badge = $("aiBridgeBadge");
    if (!badge) return;
    const s = getAIBridgeStatusSummary();
    const shortModel = s.activeModel.length <= 16 ? s.activeModel : `${s.activeModel.slice(0, 13)}...`;
    let tag = "Ready";
    let cls = "pill-btn pill-info";
    if (s.cooldownSec > 0) {
      tag = `Cooldown ${s.cooldownSec}s`;
      cls = "pill-btn pill-warn";
    } else if (s.isOffline) {
      tag = "Offline Fallback";
      cls = "pill-btn pill-warn";
    } else if (s.lastSyncError) {
      tag = "Catalog Fallback";
      cls = "pill-btn pill-warn";
    } else if (!s.hasApiKey) {
      tag = "Local Fallback";
      cls = "pill-btn pill-warn";
    } else if (s.syncSource === "remote_url") {
      tag = "Synced";
      cls = "pill-btn pill-ok";
    }
    badge.className = cls;
    badge.textContent = `AI: ${shortModel} (${tag})`;
    badge.title =
      `Provider: ${s.providerName}\nModel: ${s.activeModel}\n` +
      `Catalog Source: ${s.syncSource}\nRemote URL: ${s.remoteCatalogUrl || "(none)"}\n` +
      `Mode: ${s.fallbackReason || "Live HTTPS AI ready"}`;
  }

  function refreshAIModalUI(preferredModel = null) {
    const provSel = $("aiProviderSelect");
    const modSel = $("aiModelSelect");
    if (!provSel || !modSel) {
      refreshAIBridgeBadge();
      return;
    }

    provSel.innerHTML = "";
    Object.values(state.aiProviders).forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.providerId;
      opt.textContent = p.displayName;
      provSel.appendChild(opt);
    });
    provSel.value = getActiveProvider().providerId;

    const prof = getActiveProvider();
    modSel.innerHTML = "";
    (prof.models || []).forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m;
      opt.textContent = m;
      modSel.appendChild(opt);
    });
    const activeMod = preferredModel || state.aiConfig.activeModel || prof.defaultModel;
    if (activeMod && !Array.from(modSel.options).some((o) => o.value === activeMod)) {
      const opt = document.createElement("option");
      opt.value = activeMod;
      opt.textContent = activeMod;
      modSel.appendChild(opt);
    }
    modSel.value = activeMod;
    $("aiCustomModelInput").value = activeMod || "";
    $("aiCustomEndpointInput").value = state.aiConfig.customEndpointUrl || "";
    $("aiRemoteCatalogInput").value = state.aiConfig.remoteCatalogUrl || "";

    const storedKey = (state.aiConfig.apiKeys || {})[prof.providerId] || "";
    $("aiKeyMaskStatus").textContent = `Key: ${maskSecret(storedKey)} | ${prof.notes}`;

    const snap = getQuotaSnapshot(prof.providerId);
    const summary = getAIBridgeStatusSummary();
    const modeDesc = summary.fallbackActive
      ? `Local deterministic fallback (${summary.fallbackReason})`
      : "Ready for live HTTPS AI requests";
    $("aiQuotaBox").innerHTML = `
      <div><strong>Active Provider &amp; Model:</strong> ${prof.displayName} — <code>${summary.activeModel}</code></div>
      <div><strong>Catalog Sync:</strong> ${summary.syncSource} | URL: ${summary.remoteCatalogUrl || "(local defaults/cache)"} | Last sync: ${summary.lastSyncIso}</div>
      <div><strong>Workflow Mode:</strong> ${modeDesc}${summary.lastSyncError ? ` | Sync error: ${summary.lastSyncError}` : ""}</div>
      <div><strong>Client Usage:</strong> RPM ${snap.requestsInMin}/${prof.rpmLimit || "unlim"} | RPD ${snap.requestsToday}/${prof.rpdLimit || "unlim"} | Last HTTP: ${snap.lastHttpStatus || "none"}</div>
    `;
    refreshAIBridgeBadge();
  }

  function saveAIFromModal() {
    const pid = $("aiProviderSelect").value;
    const typedModel = $("aiCustomModelInput").value.trim() || $("aiModelSelect").value;
    const newKey = $("aiApiKeyInput").value.trim();
    const customEp = validateHttpUrl($("aiCustomEndpointInput").value);
    const catalogUrl = validateHttpUrl($("aiRemoteCatalogInput").value);

    state.aiConfig.activeProviderId = pid;
    const prof = getActiveProvider();
    state.aiConfig.activeModel = typedModel || prof.defaultModel;
    if (state.aiConfig.activeModel && !prof.models.includes(state.aiConfig.activeModel)) {
      prof.models.unshift(state.aiConfig.activeModel);
    }
    if (newKey) {
      state.aiConfig.apiKeys[pid] = newKey;
      $("aiApiKeyInput").value = "";
    }
    state.aiConfig.customEndpointUrl = customEp;
    state.aiConfig.remoteCatalogUrl = catalogUrl;
    saveAIConnectorState();
    refreshAIModalUI(state.aiConfig.activeModel);
  }

  async function syncRemoteCatalogFromModal() {
    const fb = $("aiBridgeFeedback");
    try {
      saveAIFromModal();
      const url = state.aiConfig.remoteCatalogUrl;
      if (!url) {
        fb.textContent = "Enter an HTTPS JSON catalog URL first, or use Fetch Live Models.";
        return;
      }
      const safeUrl = validateHttpUrl(url);
      fb.textContent = "Syncing remote JSON model catalog over HTTPS...";
      const resp = await fetchWithTimeout(safeUrl, { headers: { Accept: "application/json" } });
      if (!resp.ok) {
        const retryWait = resp.status === 429 ? parseRetryAfterSec(resp.headers.get("retry-after")) : null;
        throw new Error(`HTTP ${resp.status}${retryWait ? ` (retry after ${Math.ceil(retryWait)}s)` : ""}`);
      }
      const rawText = await resp.text();
      if (rawText.length > 1024 * 1024) {
        throw new Error("Remote catalog exceeded 1 MiB safety cap.");
      }
      const data = JSON.parse(rawText);
      const { valid, warnings } = validateCatalogPayload(data);

      let modelCount = 0;
      valid.forEach((prof) => {
        state.aiProviders[prof.providerId] = prof;
        modelCount += prof.models.length;
      });
      const activeProf = getActiveProvider();
      if (!activeProf.models.includes(state.aiConfig.activeModel)) {
        state.aiConfig.activeModel = activeProf.defaultModel;
      }
      state.aiConfig.lastSyncIso = new Date().toISOString();
      state.aiConfig.lastSyncSource = "remote_url";
      state.aiConfig.lastSyncError = "";
      saveAIConnectorState();
      refreshAIModalUI(state.aiConfig.activeModel);
      const warnSuffix = warnings.length ? ` (${warnings.length} entry warnings)` : "";
      fb.textContent = `Synced ${valid.length} providers (${modelCount} models) over HTTPS${warnSuffix}.`;
      appendLog(`[AI BRIDGE] Synced remote catalog (${valid.length} providers, ${modelCount} models).`);
    } catch (err) {
      state.aiConfig.lastSyncError = err.message || String(err);
      saveAIConnectorState();
      refreshAIModalUI();
      fb.textContent = `Catalog sync failed (${state.aiConfig.lastSyncError}). Keeping cached profiles.`;
      appendLog(`[AI BRIDGE] Catalog sync fallback: ${state.aiConfig.lastSyncError}`);
    }
  }

  async function fetchLiveModelsForActiveProvider(silentSuccessMessage = false) {
    const fb = $("aiBridgeFeedback");
    saveAIFromModal();
    const prof = getActiveProvider();
    const key = (state.aiConfig.apiKeys || {})[prof.providerId] || "";
    const endpoint = validateHttpUrl(resolveProviderEndpoint(prof));

    if (prof.requiresApiKey && !key && prof.providerId !== "openrouter_free") {
      throw new Error(`API key required to query live models for ${prof.displayName}.`);
    }

    const quota = canSendAIRequest(prof);
    if (!quota.ok) {
      throw new Error(quota.message);
    }

    let discovered = [];
    let status = 200;
    if (prof.providerType === "gemini_rest") {
      const resp = await fetchWithTimeout(
        `${endpoint}/models?key=${encodeURIComponent(key)}`,
        { headers: { Accept: "application/json" } }
      );
      status = resp.status;
      recordAIOutcome(prof.providerId, status, resp.headers.get("retry-after"));
      if (!resp.ok) throw new Error(`HTTP ${status}`);
      const json = await resp.json();
      discovered = (json.models || [])
        .filter((m) => Array.isArray(m.supportedGenerationMethods) && m.supportedGenerationMethods.includes("generateContent"))
        .map((m) => String(m.name || "").replace(/^models\//, ""))
        .filter(Boolean);
    } else if (prof.providerType === "openai_compatible") {
      const hdrs = { Accept: "application/json" };
      if (key) hdrs.Authorization = `Bearer ${key}`;
      const resp = await fetchWithTimeout(`${endpoint}/models`, { headers: hdrs });
      status = resp.status;
      recordAIOutcome(prof.providerId, status, resp.headers.get("retry-after"));
      if (!resp.ok) throw new Error(`HTTP ${status}`);
      const json = await resp.json();
      discovered = (json.data || [])
        .map((m) => String(m.id || "").trim())
        .filter((id) => id && (prof.providerId !== "openrouter_free" || id.includes(":free")));
    } else {
      const hdrs = { Accept: "application/json" };
      if (key) hdrs.Authorization = `Bearer ${key}`;
      const resp = await fetchWithTimeout(
        "https://huggingface.co/api/models?pipeline_tag=text-generation&sort=downloads&limit=15",
        { headers: hdrs }
      );
      status = resp.status;
      recordAIOutcome(prof.providerId, status, resp.headers.get("retry-after"));
      if (!resp.ok) throw new Error(`HTTP ${status}`);
      const list = await resp.json();
      if (Array.isArray(list)) {
        discovered = list.map((m) => String(m.id || "").trim()).filter(Boolean);
      }
    }

    if (!discovered.length) {
      throw new Error(`No compatible free-tier models returned by ${prof.displayName}.`);
    }
    prof.models = Array.from(new Set(discovered)).slice(0, 40);
    if (!prof.models.includes(state.aiConfig.activeModel)) {
      state.aiConfig.activeModel = prof.models[0];
    }
    state.aiConfig.lastSyncIso = new Date().toISOString();
    state.aiConfig.lastSyncSource = "provider_live_models";
    state.aiConfig.lastSyncError = "";
    saveAIConnectorState();
    refreshAIModalUI(state.aiConfig.activeModel);
    if (!silentSuccessMessage && fb) {
      fb.textContent = `Fetched ${prof.models.length} live models from ${prof.displayName}.`;
    }
    return prof.models.length;
  }

  function extractJsonFromText(text) {
    let cleaned = String(text || "").trim();
    cleaned = cleaned.replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "");
    const match = cleaned.match(/\{[\s\S]*\}/);
    const candidate = match ? match[0] : cleaned;
    const parsed = JSON.parse(candidate);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("Response JSON was not an object.");
    }
    return parsed;
  }

  async function invokeActiveAIJson(systemPrompt, userPrompt) {
    const prof = getActiveProvider();
    const model = state.aiConfig.activeModel || prof.defaultModel;
    const key = (state.aiConfig.apiKeys || {})[prof.providerId] || "";
    let endpoint;
    try {
      endpoint = validateHttpUrl(resolveProviderEndpoint(prof));
    } catch (err) {
      return {
        data: null,
        source: "local_deterministic",
        notice: `Invalid endpoint URL for ${prof.displayName} (${err.message}). Applied deterministic local rules.`,
      };
    }

    if (typeof navigator !== "undefined" && navigator.onLine === false) {
      return {
        data: null,
        source: "local_deterministic",
        notice: `Device is offline; applied deterministic local fallback.`,
      };
    }
    if (prof.requiresApiKey && !key) {
      return {
        data: null,
        source: "local_deterministic",
        notice: `No API key configured for ${prof.displayName}. Applied deterministic local rules.`,
      };
    }
    const quota = canSendAIRequest(prof);
    if (!quota.ok) {
      return {
        data: null,
        source: "local_deterministic",
        notice: `${quota.message} Applied local fallback.`,
      };
    }

    try {
      let textOut = "";
      if (prof.providerType === "gemini_rest") {
        const resp = await fetchWithTimeout(
          `${endpoint}/models/${encodeURIComponent(model)}:generateContent?key=${encodeURIComponent(key)}`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              systemInstruction: { parts: [{ text: systemPrompt }] },
              contents: [{ role: "user", parts: [{ text: userPrompt }] }],
              generationConfig: { temperature: 0.4, maxOutputTokens: 450, responseMimeType: "application/json" },
            }),
          }
        );
        recordAIOutcome(prof.providerId, resp.status, resp.headers.get("retry-after"));
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const json = await resp.json();
        const parts = (((json.candidates || [])[0] || {}).content || {}).parts || [];
        textOut = parts.map((p) => p.text || "").join("");
      } else if (prof.providerType === "openai_compatible") {
        const hdrs = { "Content-Type": "application/json" };
        if (key) hdrs.Authorization = `Bearer ${key}`;
        const resp = await fetchWithTimeout(`${endpoint}/chat/completions`, {
          method: "POST",
          headers: hdrs,
          body: JSON.stringify({
            model,
            temperature: 0.4,
            max_tokens: 450,
            messages: [
              { role: "system", content: systemPrompt },
              { role: "user", content: userPrompt },
            ],
          }),
        });
        recordAIOutcome(prof.providerId, resp.status, resp.headers.get("retry-after"));
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const json = await resp.json();
        textOut = String((((json.choices || [])[0] || {}).message || {}).content || "");
      } else {
        const resp = await fetchWithTimeout(
          `${endpoint}/models/${model}`,
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Authorization: `Bearer ${key}`,
            },
            body: JSON.stringify({
              inputs: `${systemPrompt}\n\nUser: ${userPrompt}\nJSON:`,
              parameters: { max_new_tokens: 350, temperature: 0.4, return_full_text: false },
            }),
          }
        );
        recordAIOutcome(prof.providerId, resp.status, resp.headers.get("retry-after"));
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const json = await resp.json();
        textOut = Array.isArray(json)
          ? String((json[0] || {}).generated_text || "")
          : String((json && json.generated_text) || "");
      }

      const parsed = extractJsonFromText(textOut);
      return {
        data: parsed,
        source: `ai:${prof.providerId}/${model}`,
        notice: `Generated via ${prof.displayName} (${model}).`,
      };
    } catch (err) {
      return {
        data: null,
        source: "local_deterministic",
        notice: `AI request fallback (${err.message || err}); applied deterministic local preset.`,
      };
    }
  }

  async function runShortsAISuggest() {
    const btn = $("shAiSuggestBtn");
    const note = $("shAiNote");
    const f = state.tabFiles.shorts;
    const topic = (f.input && f.input.name ? f.input.name.replace(/\.[^.]+$/, "") : "Highlight Clip").replace(/[_-]+/g, " ");
    const dur = (f.meta && f.meta.duration) || 30;

    btn.disabled = true;
    note.classList.remove("hidden");
    note.textContent = "Requesting SHORTS caption & audio pacing suggestion...";

    try {
      const res = await invokeActiveAIJson(
        "Return ONLY valid JSON: {hook_caption (<=42 chars), silence_threshold_db (-55..-20), min_silence_sec (0.3..1.5), bgm_gain_db (-24..-6)}.",
        `Clip: '${topic}', duration: ${dur.toFixed(1)}s. Suggest vertical SHORTS caption and audio balance.`
      );
      const r = res.data;
      const hook = r && r.hook_caption ? String(r.hook_caption).trim().slice(0, 52) : `Watch This: ${topic.slice(0, 28)}`;
      const silDb = clampNum(r && r.silence_threshold_db, -55, -15, dur <= 60 ? -34 : -36);
      const minSil = clampNum(r && r.min_silence_sec, 0.25, 2.0, dur <= 45 ? 0.5 : 0.65);
      const bgmGain = clampNum(r && r.bgm_gain_db, -28, -4, -14);

      $("shCaption").value = hook;
      $("shSilThresh").value = silDb.toFixed(1);
      $("shSilMin").value = minSil.toFixed(2);
      $("shBgmGain").value = bgmGain.toFixed(1);
      if (Number($("shVoiceClean").value) === 0) {
        $("shVoiceClean").value = "45";
        $("shVoiceCleanVal").textContent = "45";
      }
      $("shLoudnorm").checked = true;

      note.textContent = `[${res.source}] ${res.notice} | Hook: "${hook}"`;
      appendLog(`[AI SHORTS (${res.source})] ${res.notice}`);
      refreshAIBridgeBadge();
    } finally {
      btn.disabled = false;
    }
  }

  async function runMovieCutAIRecommend() {
    const btn = $("mcAiRecommendBtn");
    const note = $("mcAiNote");
    const f = state.tabFiles.movieCut;
    const dur = (f.meta && f.meta.duration) || 30;
    const resStr = f.meta ? `${f.meta.width}x${f.meta.height}` : "unknown";
    const maxZoom = PERFORMANCE_PROFILES[state.tier].maxZoom;

    btn.disabled = true;
    note.classList.remove("hidden");
    note.textContent = "Requesting Audio DSP & Visual Variation plan...";

    try {
      const res = await invokeActiveAIJson(
        "Return ONLY valid JSON: {ai_voice_cut (bool), background_music_remover (bool), voice_clear_strength (0..1), noise_reduction_mode ('off'|'gentle'|'balanced'|'aggressive'), loudness_normalize (bool), mirror (bool), flip_every_sec (0..30), play_for_sec (2..20), freeze_for_sec (0..2.5), subtle_zoom (1..1.18), brightness (-0.15..0.15), contrast (0.9..1.25), saturation (0.9..1.3), temperature (-0.25..0.25), explanation (<=120 chars)}.",
        `Workflow: movie_cut, tier=${state.tier}, resolution=${resStr}, duration=${dur.toFixed(1)}s. Keep low tier lightweight.`
      );
      const r = res.data;
      const aiVoiceCut = r ? Boolean(r.ai_voice_cut) : false;
      const bgmRemover = r ? Boolean(r.background_music_remover) : true;
      const voiceStrength = clampNum(r && r.voice_clear_strength, 0, 1, 0.55);
      const nrMode =
        r && ["off", "gentle", "balanced", "aggressive"].includes(String(r.noise_reduction_mode).toLowerCase())
          ? String(r.noise_reduction_mode).toLowerCase()
          : "balanced";
      const loudnorm = r ? r.loudness_normalize !== false : true;
      const mirror = r ? Boolean(r.mirror) : false;
      const flipEvery = clampNum(r && r.flip_every_sec, 0, 30, state.tier === "low" || dur < 16 ? 0 : 8);
      const playFor = clampNum(r && r.play_for_sec, 2, 20, 6);
      const freezeFor = clampNum(r && r.freeze_for_sec, 0, 2.5, state.tier === "low" || dur < 10 ? 0 : 0.8);
      const zoom = clampNum(r && r.subtle_zoom, 1.0, maxZoom, state.tier === "low" ? 1.03 : 1.06);
      const b = clampNum(r && r.brightness, -0.15, 0.15, 0.02);
      const c = clampNum(r && r.contrast, 0.9, 1.25, state.tier === "low" ? 1.04 : 1.06);
      const s = clampNum(r && r.saturation, 0.9, 1.3, state.tier === "low" ? 1.05 : 1.08);
      const t = clampNum(r && r.temperature, -0.25, 0.25, state.tier === "low" ? 0.02 : 0.04);
      const exp =
        r && r.explanation
          ? String(r.explanation).slice(0, 140)
          : "Balanced FFmpeg speech bandpass + afftdn + -16 LUFS loudnorm and subtle zoom.";

      $("mcAiVoiceCut").checked = aiVoiceCut;
      $("mcBgmRemover").checked = bgmRemover;
      $("mcVoiceStrength").value = String(Math.round(voiceStrength * 100));
      $("mcVoiceStrengthVal").textContent = String(Math.round(voiceStrength * 100));
      $("mcNoiseMode").value = nrMode;
      $("mcLoudnorm").checked = loudnorm;
      $("mcMirror").checked = mirror;
      $("mcFlipEvery").value = flipEvery.toFixed(1);
      $("mcPlayFor").value = playFor.toFixed(1);
      $("mcFreezeFor").value = freezeFor.toFixed(1);
      $("mcSubtleZoom").value = zoom.toFixed(2);
      $("cgBrightness").value = b.toFixed(2);
      $("cgContrast").value = c.toFixed(2);
      $("cgSaturation").value = s.toFixed(2);
      $("cgTemp").value = t.toFixed(2);
      applyLivePreviewStyles();

      note.textContent = `[${res.source}] ${exp} (${res.notice})`;
      appendLog(`[AI MOVIE CUT (${res.source})] ${exp} | ${res.notice}`);
      refreshAIBridgeBadge();
    } finally {
      btn.disabled = false;
    }
  }

  // -------------------------------------------------------------------
  // Real Media Preview, Visual Mirror/Zoom/Grading & Manual Crop Box
  // -------------------------------------------------------------------

  function applyLivePreviewStyles() {
    const video = $("previewVideo");
    const stage = $("videoStage");
    if (!video || !stage) return;

    const isMovieCut = state.activeTab === "movieCut";
    const fitMode = isMovieCut ? $("mcFitMode").value : "Fit - no stretch";
    stage.classList.toggle("fit-stretch", fitMode === "Fit");

    if (isMovieCut) {
      const mirror = $("mcMirror").checked;
      const maxZoom = PERFORMANCE_PROFILES[state.tier].maxZoom;
      const zoom = clampNum($("mcSubtleZoom").value, 1.0, maxZoom, 1.0);
      const b = Number($("cgBrightness").value) || 0;
      const c = Number($("cgContrast").value) || 1;
      const s = Number($("cgSaturation").value) || 1;
      const h = Number($("cgHue").value) || 0;
      const temp = Number($("cgTemp").value) || 0;

      const cssBrightness = Math.max(0.1, 1 + b);
      const sepiaAmt = temp > 0 ? Math.min(0.4, temp * 0.35) : 0;
      const sx = (mirror ? -1 : 1) * zoom;
      const sy = zoom;
      video.style.transform = `scale(${sx.toFixed(2)}, ${sy.toFixed(2)})`;
      video.style.filter =
        `brightness(${cssBrightness.toFixed(2)}) contrast(${c.toFixed(2)}) ` +
        `saturate(${s.toFixed(2)}) hue-rotate(${h.toFixed(0)}deg) sepia(${sepiaAmt.toFixed(2)})`;
    } else {
      video.style.transform = "none";
      video.style.filter = "none";
    }

    updateManualCropBox();
  }

  function updateManualCropBox() {
    const box = $("manualCropBox");
    const hasVideo = $("videoStage").classList.contains("has-video");
    const show = hasVideo && state.activeTab === "movieCut" && $("mcCropMode").value === "MANUAL";
    box.classList.toggle("hidden", !show);
    if (!show) return;

    const x = Math.max(0, Math.min(70, Number($("mcCropX").value) || 0));
    const y = Math.max(0, Math.min(70, Number($("mcCropY").value) || 0));
    const w = Math.max(20, Math.min(100 - x, Number($("mcCropW").value) || 100));
    const h = Math.max(20, Math.min(100 - y, Number($("mcCropH").value) || 100));

    $("mcCropXVal").textContent = String(x);
    $("mcCropYVal").textContent = String(y);
    $("mcCropWVal").textContent = String(w);
    $("mcCropHVal").textContent = String(h);

    box.style.left = `${x}%`;
    box.style.top = `${y}%`;
    box.style.width = `${w}%`;
    box.style.height = `${h}%`;
  }

  function loadVideoIntoPreview(tabKey, file) {
    const store = state.tabFiles[tabKey];
    if (store.objectUrl) {
      URL.revokeObjectURL(store.objectUrl);
      store.objectUrl = null;
    }
    store.meta = null;

    if (!file) {
      if (state.activeTab === tabKey) syncPreviewForActiveTab();
      return;
    }

    const objUrl = URL.createObjectURL(file);
    store.objectUrl = objUrl;
    if (state.activeTab === tabKey) {
      syncPreviewForActiveTab();
    }
  }

  function syncPreviewForActiveTab() {
    const store = state.tabFiles[state.activeTab];
    const stage = $("videoStage");
    const video = $("previewVideo");
    const metaBadge = $("previewMetaBadge");
    const timeLabel = $("previewTimeLabel");

    if (!store || !store.objectUrl) {
      stage.classList.remove("has-video");
      video.removeAttribute("src");
      video.load();
      metaBadge.textContent = "No video selected";
      timeLabel.textContent = "00:00.0 / 00:00.0";
      applyLivePreviewStyles();
      return;
    }

    stage.classList.add("has-video");
    if (video.src !== store.objectUrl) {
      video.src = store.objectUrl;
    }
    if (store.meta) {
      metaBadge.textContent = `${store.meta.width}x${store.meta.height} | ${formatTimecode(store.meta.duration)}`;
      timeLabel.textContent = `${formatTimecode(video.currentTime)} / ${formatTimecode(store.meta.duration)}`;
    } else {
      metaBadge.textContent = "Loading metadata...";
    }
    applyLivePreviewStyles();
  }

  // -------------------------------------------------------------------
  // Performance Tier Handling
  // -------------------------------------------------------------------

  function applyPerformanceTier(tierKey) {
    const key = PERFORMANCE_PROFILES[tierKey] ? tierKey : "medium";
    state.tier = key;
    localStorage.setItem(TIER_STORAGE_KEY, key);
    const prof = PERFORMANCE_PROFILES[key];
    $("previewProfileLabel").textContent = `Profile: ${prof.note}`;

    const banner = $("tierWarningBanner");
    const memGb = navigator.deviceMemory || null;
    if (memGb !== null && memGb <= 4 && key !== "low") {
      banner.textContent =
        `Device reports ~${memGb} GB RAM. 'Low' tier is recommended for smoother mobile rendering.`;
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
    applyLivePreviewStyles();
  }

  // -------------------------------------------------------------------
  // Workflow Job Dispatch (Real Bridge Only — Zero Fake Renders)
  // -------------------------------------------------------------------

  function describeFile(file) {
    if (!file) return null;
    return {
      name: file.name,
      sizeBytes: file.size,
      type: file.type || "unknown",
    };
  }

  function buildJobPayload(workflow) {
    const profile = PERFORMANCE_PROFILES[state.tier];
    if (workflow === "videoMaker") {
      const f = state.tabFiles.videoMaker;
      if (!f.main) throw new Error("Select a Main Video first.");
      return {
        workflow: "video_maker",
        performanceTier: state.tier,
        profile,
        mainVideo: describeFile(f.main),
        template: $("vmTemplate").value,
        outputFilename: $("vmOutputName").value.trim() || null,
        personalVideo: describeFile(f.personal),
        personalPosition: $("vmPersonalPos").value,
        personalScale: Number($("vmPersonalScale").value) || 0.28,
        personalStartSec: Math.max(0, Number($("vmPersonalStart").value) || 0),
        personalAudioMix: $("vmPersonalAudio").checked,
        blockerVideo: describeFile(f.blocker),
        blockerPlacement: $("vmBlockerPlacement").value,
        blockerAudioMode: $("vmBlockerAudioMode").value,
        frameText: $("vmFrameText").value,
        frameTextPosition: $("vmFrameTextPos").value,
      };
    }

    if (workflow === "shorts") {
      const f = state.tabFiles.shorts;
      if (!f.input) throw new Error("Select a Source Video for SHORTS first.");
      const [w, h] = $("shResolution").value.split("x").map(Number);
      return {
        workflow: "shorts",
        performanceTier: state.tier,
        profile,
        inputVideo: describeFile(f.input),
        outputFilename: $("shOutputName").value.trim() || null,
        targetWidth: w || 720,
        targetHeight: h || 1280,
        cropMode: $("shCropMode").value,
        framingStyle: $("shFramingStyle").value,
        xOffsetRatio: Number($("shOffsetX").value) || 0.5,
        yOffsetRatio: Number($("shOffsetY").value) || 0.5,
        removeSilence: $("shRemoveSilence").checked,
        silenceThresholdDb: Number($("shSilThresh").value) || -35,
        minSilenceSec: Number($("shSilMin").value) || 0.6,
        bgmAudio: describeFile(f.bgm),
        voiceGainDb: Number($("shVoiceGain").value) || 0,
        bgmGainDb: Number($("shBgmGain").value) || -12,
        bgmDucking: $("shBgmDuck").checked,
        voiceCleanStrength: clampNum($("shVoiceClean").value, 0, 100, 0) / 100,
        loudnessNormalize: $("shLoudnorm").checked,
        captionText: $("shCaption").value,
        captionPosition: $("shCaptionPos").value,
      };
    }

    const f = state.tabFiles.movieCut;
    if (!f.input) throw new Error("Select a Movie / Clip Input first.");
    const duration = (f.meta && f.meta.duration) || 0;
    let startSec = Math.max(0, Number($("mcTrimStart").value) || 0);
    let endSec = Number($("mcTrimEnd").value) || duration;
    if (duration > 0) {
      startSec = Math.min(startSec, Math.max(0, duration - 0.2));
      endSec = Math.max(startSec + 0.2, Math.min(duration, endSec));
    }

    const mirrorEnabled = $("mcMirror").checked;
    const rawCropX = Number($("mcCropX").value) / 100;
    const rawCropW = Number($("mcCropW").value) / 100;
    const mappedCropX = mirrorEnabled
      ? Math.max(0, Number((1 - rawCropX - rawCropW).toFixed(4)))
      : rawCropX;

    return {
      workflow: "movie_cut",
      performanceTier: state.tier,
      profile,
      inputVideo: describeFile(f.input),
      outputFilename: $("mcOutputName").value.trim() || null,
      trimStartSec: Number(startSec.toFixed(2)),
      trimEndSec: Number(endSec.toFixed(2)),
      personalVideo: describeFile(f.personal),
      personalPosition: $("mcPersonalPos").value,
      personalScale: Number($("mcPersonalScale").value) || 0.28,
      personalStartSec: Math.max(0, Number($("mcPersonalStart").value) || 0),
      personalAudioMix: $("mcPersonalAudio").checked,
      cropMode: $("mcCropMode").value,
      fitMode: $("mcFitMode").value,
      manualCrop:
        $("mcCropMode").value === "MANUAL"
          ? {
              xRatio: mappedCropX,
              yRatio: Number($("mcCropY").value) / 100,
              widthRatio: rawCropW,
              heightRatio: Number($("mcCropH").value) / 100,
            }
          : null,
      aiVoiceCut: $("mcAiVoiceCut").checked,
      backgroundMusicRemover: $("mcBgmRemover").checked,
      voiceClearStrength: (Number($("mcVoiceStrength").value) || 50) / 100,
      noiseReductionMode: $("mcNoiseMode").value,
      loudnessNormalize: $("mcLoudnorm").checked,
      mirror: mirrorEnabled,
      flipEverySec: Math.max(0, Number($("mcFlipEvery").value) || 0),
      playForSec: Math.max(0.5, Number($("mcPlayFor").value) || 5),
      freezeForSec: Math.max(0, Number($("mcFreezeFor").value) || 0),
      subtleZoom: Number(clampNum($("mcSubtleZoom").value, 1.0, profile.maxZoom, 1.0).toFixed(2)),
      colourGrading: {
        brightness: Number($("cgBrightness").value) || 0,
        contrast: Number($("cgContrast").value) || 1,
        saturation: Number($("cgSaturation").value) || 1,
        gamma: Number($("cgGamma").value) || 1,
        hue: Number($("cgHue").value) || 0,
        temperature: Number($("cgTemp").value) || 0,
      },
    };
  }

  async function dispatchWorkflow(workflow) {
    const access = evaluateAccessStatus();
    if (!access.allowed) {
      $("jobStatusText").textContent = access.summary;
      appendLog(`[BLOCKED] ${access.summary}`);
      $("licenseModal").classList.remove("hidden");
      return;
    }

    let payload;
    try {
      payload = buildJobPayload(workflow);
    } catch (err) {
      $("jobStatusText").textContent = err.message;
      appendLog(`[VALIDATION] ${err.message}`);
      return;
    }

    const bridge = detectNativeFFmpegBridge();
    if (!bridge.available) {
      $("progressFill").style.width = "0%";
      $("progressPercent").textContent = "0.0%";
      $("jobStatusText").textContent =
        "Native Android FFmpeg plugin is not bound yet; validated parameters logged below.";
      appendLog(
        `[NO NATIVE BRIDGE] Validated ${workflow} job (no fake render run): ${JSON.stringify(payload)}`
      );
      return;
    }

    const cancelBtn = $("cancelJobBtn");
    cancelBtn.disabled = false;
    $("progressFill").style.width = "0%";
    $("progressPercent").textContent = "0.0%";
    $("jobStatusText").textContent = `Running ${workflow} via ${bridge.pluginName}...`;
    appendLog(`[START] ${workflow} dispatched to ${bridge.pluginName}`);

    let progressListener = null;
    try {
      let result;
      if (bridge.kind === "webview") {
        result = await new Promise((resolve, reject) => {
          let settled = false;
          let targetJobId = null;

          window.__ta4ifNativeEvent = (ev) => {
            if (!ev || typeof ev !== "object") return;
            if (targetJobId && ev.jobId && ev.jobId !== targetJobId) return;

            if (ev.type === "progress") {
              const pct = Math.max(0, Math.min(100, Number(ev.percent) || 0));
              $("progressFill").style.width = `${pct.toFixed(1)}%`;
              $("progressPercent").textContent = `${pct.toFixed(1)}%`;
            } else if (ev.type === "log" && ev.line) {
              appendLog(`[FFMPEG] ${ev.line}`);
            } else if (ev.type === "complete" && !settled) {
              settled = true;
              window.__ta4ifNativeEvent = null;
              resolve(ev);
            }
          };

          try {
            const ack = JSON.parse(bridge.plugin.executeJob(JSON.stringify(payload)));
            if (!ack || !ack.accepted) {
              settled = true;
              window.__ta4ifNativeEvent = null;
              resolve({ success: false, error: (ack && ack.error) || "Native FFmpeg rejected job." });
              return;
            }
            targetJobId = ack.jobId || null;
            state.activeJobId = targetJobId;
          } catch (err) {
            settled = true;
            window.__ta4ifNativeEvent = null;
            reject(err);
          }
        });
      } else {
        if (typeof bridge.plugin.addListener === "function") {
          progressListener = await bridge.plugin.addListener("progress", (ev) => {
            const pct = Math.max(0, Math.min(100, Number(ev && ev.percent) || 0));
            $("progressFill").style.width = `${pct.toFixed(1)}%`;
            $("progressPercent").textContent = `${pct.toFixed(1)}%`;
          });
        }
        result = await bridge.plugin.executeJob(payload);
      }

      if (result && result.success) {
        $("progressFill").style.width = "100%";
        $("progressPercent").textContent = "100.0%";
        $("jobStatusText").textContent = `Completed: ${result.outputPath || "Saved"}`;
        appendLog(`[SUCCESS] Output: ${result.outputPath || "OK"}`);

        const trial = loadTrialState();
        trial.exportsUsed = Number(trial.exportsUsed || 0) + 1;
        localStorage.setItem(TRIAL_STORAGE_KEY, JSON.stringify(trial));
        refreshLicenseUI();
      } else if (result && result.cancelled) {
        $("jobStatusText").textContent = "Render cancelled by user.";
        appendLog("[CANCELLED] Native FFmpeg job cancelled cleanly.");
      } else {
        $("jobStatusText").textContent = (result && result.error) || "Native FFmpeg job failed.";
        appendLog(`[ERROR] ${(result && result.error) || "Unknown native FFmpeg failure."}`);
      }
    } catch (err) {
      $("jobStatusText").textContent = `Bridge error: ${err.message || err}`;
      appendLog(`[ERROR] ${err.message || err}`);
    } finally {
      state.activeJobId = null;
      cancelBtn.disabled = true;
      window.__ta4ifNativeEvent = null;
      if (progressListener && typeof progressListener.remove === "function") {
        progressListener.remove();
      }
    }
  }

  // -------------------------------------------------------------------
  // Event Wiring
  // -------------------------------------------------------------------

  function init() {
    loadAIConnectorState();
    const caps = readAndroidNativeCapabilities();
    const savedTier = localStorage.getItem(TIER_STORAGE_KEY);
    if (savedTier && PERFORMANCE_PROFILES[savedTier]) {
      $("tierSelect").value = savedTier;
    } else if (caps && PERFORMANCE_PROFILES[caps.recommendedTier]) {
      $("tierSelect").value = caps.recommendedTier;
    }
    applyPerformanceTier($("tierSelect").value);
    refreshBridgeBanner();
    refreshLicenseUI();
    refreshAIModalUI();

    $("tierSelect").addEventListener("change", (e) => applyPerformanceTier(e.target.value));
    $("bridgeBadge").addEventListener("click", () => {
      refreshBridgeBanner();
      appendLog("Refreshed native Android capability & FFmpeg bridge detection.");
    });

    // AI Bridges Modal wiring
    $("aiBridgeBadge").addEventListener("click", () => {
      refreshAIModalUI(state.aiConfig.activeModel);
      $("aiBridgeFeedback").textContent = "";
      $("aiBridgeModal").classList.remove("hidden");
    });
    $("closeAiBridgeBtn").addEventListener("click", () => {
      $("aiBridgeModal").classList.add("hidden");
    });
    $("aiProviderSelect").addEventListener("change", (e) => {
      state.aiConfig.activeProviderId = e.target.value;
      const prof = getActiveProvider();
      state.aiConfig.activeModel = prof.defaultModel;
      $("aiApiKeyInput").value = "";
      refreshAIModalUI(prof.defaultModel);
    });
    $("aiModelSelect").addEventListener("change", (e) => {
      $("aiCustomModelInput").value = e.target.value;
    });
    $("aiClearKeyBtn").addEventListener("click", () => {
      const pid = $("aiProviderSelect").value;
      delete state.aiConfig.apiKeys[pid];
      $("aiApiKeyInput").value = "";
      saveAIConnectorState();
      refreshAIModalUI();
      $("aiBridgeFeedback").textContent = "Stored API key cleared for active provider.";
    });
    $("aiSaveBtn").addEventListener("click", () => {
      try {
        saveAIFromModal();
        $("aiBridgeFeedback").textContent = "AI bridge settings saved locally.";
      } catch (err) {
        $("aiBridgeFeedback").textContent = err.message || String(err);
      }
    });
    $("aiSyncCatalogBtn").addEventListener("click", syncRemoteCatalogFromModal);
    $("aiFetchModelsBtn").addEventListener("click", async () => {
      const fb = $("aiBridgeFeedback");
      fb.textContent = "Querying provider's live model list over HTTPS...";
      try {
        await fetchLiveModelsForActiveProvider(false);
      } catch (err) {
        fb.textContent = `Fetch failed (${err.message}). Keeping cached models.`;
      }
    });
    $("aiTestBtn").addEventListener("click", async () => {
      const fb = $("aiBridgeFeedback");
      const t0 = performance.now();
      fb.textContent = "Testing provider endpoint & rate-limit status...";
      try {
        const count = await fetchLiveModelsForActiveProvider(true);
        const ms = (performance.now() - t0).toFixed(0);
        fb.textContent = `Connected (${count} models reachable, ${ms} ms).`;
      } catch (err) {
        const ms = (performance.now() - t0).toFixed(0);
        fb.textContent = `Test failed (${ms} ms): ${err.message}`;
      }
    });

    // Tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.tab;
        state.activeTab = target;
        document.querySelectorAll(".tab-btn").forEach((b) => {
          const active = b === btn;
          b.classList.toggle("active", active);
          b.setAttribute("aria-selected", String(active));
        });
        document.querySelectorAll(".tab-panel").forEach((panel) => {
          panel.classList.toggle("active", panel.id === `tab-${target}`);
        });
        syncPreviewForActiveTab();
      });
    });

    // Video metadata & time updates
    const previewVideo = $("previewVideo");
    previewVideo.addEventListener("loadedmetadata", () => {
      const store = state.tabFiles[state.activeTab];
      if (!store) return;
      store.meta = {
        width: previewVideo.videoWidth || 0,
        height: previewVideo.videoHeight || 0,
        duration: Number.isFinite(previewVideo.duration) ? previewVideo.duration : 0,
      };
      if (state.activeTab === "movieCut" && store.meta.duration > 0) {
        if (store.trimStart === null || store.trimEnd === null) {
          store.trimStart = 0;
          store.trimEnd = Number(store.meta.duration.toFixed(1));
        }
        $("mcTrimStart").value = String(store.trimStart);
        $("mcTrimEnd").value = String(store.trimEnd);
      }
      syncPreviewForActiveTab();
      appendLog(
        `Loaded ${state.activeTab} video: ${store.meta.width}x${store.meta.height}, ${formatTimecode(store.meta.duration)}`
      );
    });
    previewVideo.addEventListener("timeupdate", () => {
      const store = state.tabFiles[state.activeTab];
      const dur = (store && store.meta && store.meta.duration) || previewVideo.duration || 0;
      $("previewTimeLabel").textContent =
        `${formatTimecode(previewVideo.currentTime)} / ${formatTimecode(dur)}`;
    });

    // File pickers & clear buttons
    $("vmMainFile").addEventListener("change", (e) => {
      const file = e.target.files[0] || null;
      state.tabFiles.videoMaker.main = file;
      loadVideoIntoPreview("videoMaker", file);
    });
    $("vmPersonalFile").addEventListener("change", (e) => {
      state.tabFiles.videoMaker.personal = e.target.files[0] || null;
    });
    $("vmBlockerFile").addEventListener("change", (e) => {
      state.tabFiles.videoMaker.blocker = e.target.files[0] || null;
    });

    $("shInputFile").addEventListener("change", (e) => {
      const file = e.target.files[0] || null;
      state.tabFiles.shorts.input = file;
      loadVideoIntoPreview("shorts", file);
    });
    $("shBgmFile").addEventListener("change", (e) => {
      state.tabFiles.shorts.bgm = e.target.files[0] || null;
    });

    $("mcInputFile").addEventListener("change", (e) => {
      const file = e.target.files[0] || null;
      state.tabFiles.movieCut.input = file;
      state.tabFiles.movieCut.trimStart = null;
      state.tabFiles.movieCut.trimEnd = null;
      loadVideoIntoPreview("movieCut", file);
    });
    $("mcPersonalFile").addEventListener("change", (e) => {
      state.tabFiles.movieCut.personal = e.target.files[0] || null;
    });

    document.querySelectorAll("[data-clear-file]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const inputId = btn.dataset.clearFile;
        const inputEl = $(inputId);
        if (inputEl) inputEl.value = "";
        if (inputId === "vmMainFile") {
          state.tabFiles.videoMaker.main = null;
          loadVideoIntoPreview("videoMaker", null);
        } else if (inputId === "vmPersonalFile") {
          state.tabFiles.videoMaker.personal = null;
        } else if (inputId === "vmBlockerFile") {
          state.tabFiles.videoMaker.blocker = null;
        } else if (inputId === "shInputFile") {
          state.tabFiles.shorts.input = null;
          loadVideoIntoPreview("shorts", null);
        } else if (inputId === "shBgmFile") {
          state.tabFiles.shorts.bgm = null;
        } else if (inputId === "mcInputFile") {
          state.tabFiles.movieCut.input = null;
          state.tabFiles.movieCut.trimStart = null;
          state.tabFiles.movieCut.trimEnd = null;
          $("mcTrimStart").value = "0";
          $("mcTrimEnd").value = "0";
          loadVideoIntoPreview("movieCut", null);
        } else if (inputId === "mcPersonalFile") {
          state.tabFiles.movieCut.personal = null;
        }
      });
    });

    // SHORTS controls + AI Suggest
    $("shCropMode").addEventListener("change", (e) => {
      $("shManualOffsets").classList.toggle("hidden", e.target.value !== "MANUAL");
    });
    $("shOffsetX").addEventListener("input", (e) => {
      $("shOffsetXVal").textContent = Number(e.target.value).toFixed(2);
    });
    $("shOffsetY").addEventListener("input", (e) => {
      $("shOffsetYVal").textContent = Number(e.target.value).toFixed(2);
    });
    $("shVoiceClean").addEventListener("input", (e) => {
      $("shVoiceCleanVal").textContent = String(e.target.value);
    });
    $("shAiSuggestBtn").addEventListener("click", runShortsAISuggest);

    // MOVIE CUT interactive controls + AI Recommend
    $("mcCropMode").addEventListener("change", (e) => {
      $("mcManualCropControls").classList.toggle("hidden", e.target.value !== "MANUAL");
      updateManualCropBox();
    });
    $("mcFitMode").addEventListener("change", applyLivePreviewStyles);
    $("mcMirror").addEventListener("change", applyLivePreviewStyles);
    $("mcSubtleZoom").addEventListener("input", applyLivePreviewStyles);
    ["mcCropX", "mcCropY", "mcCropW", "mcCropH"].forEach((id) => {
      $(id).addEventListener("input", updateManualCropBox);
    });
    ["cgBrightness", "cgContrast", "cgSaturation", "cgHue", "cgTemp"].forEach((id) => {
      $(id).addEventListener("input", applyLivePreviewStyles);
    });
    $("mcVoiceStrength").addEventListener("input", (e) => {
      $("mcVoiceStrengthVal").textContent = String(e.target.value);
    });
    $("mcTrimStart").addEventListener("change", (e) => {
      state.tabFiles.movieCut.trimStart = Number(e.target.value) || 0;
    });
    $("mcTrimEnd").addEventListener("change", (e) => {
      state.tabFiles.movieCut.trimEnd = Number(e.target.value) || 0;
    });
    $("mcSetInBtn").addEventListener("click", () => {
      const val = Number(previewVideo.currentTime.toFixed(1));
      $("mcTrimStart").value = String(val);
      state.tabFiles.movieCut.trimStart = val;
    });
    $("mcSetOutBtn").addEventListener("click", () => {
      const val = Number(previewVideo.currentTime.toFixed(1));
      $("mcTrimEnd").value = String(val);
      state.tabFiles.movieCut.trimEnd = val;
    });
    $("mcResetColoursBtn").addEventListener("click", () => {
      $("cgBrightness").value = "0";
      $("cgContrast").value = "1";
      $("cgSaturation").value = "1";
      $("cgGamma").value = "1";
      $("cgHue").value = "0";
      $("cgTemp").value = "0";
      applyLivePreviewStyles();
      appendLog("Colour grading reset to neutral defaults.");
    });
    $("mcAiRecommendBtn").addEventListener("click", runMovieCutAIRecommend);

    // Run buttons & cancel
    $("vmRunBtn").addEventListener("click", () => dispatchWorkflow("videoMaker"));
    $("shRunBtn").addEventListener("click", () => dispatchWorkflow("shorts"));
    $("mcRunBtn").addEventListener("click", () => dispatchWorkflow("movieCut"));
    $("cancelJobBtn").addEventListener("click", async () => {
      const bridge = detectNativeFFmpegBridge();
      if (bridge.available && typeof bridge.plugin.cancelJob === "function") {
        await bridge.plugin.cancelJob();
        appendLog("[CANCEL] Requested native FFmpeg job cancellation.");
      } else if (window.AndroidFFmpegBridge && typeof window.AndroidFFmpegBridge.cancelJob === "function") {
        window.AndroidFFmpegBridge.cancelJob();
        appendLog("[CANCEL] Cancellation check dispatched.");
      }
    });
    $("clearLogBtn").addEventListener("click", () => {
      $("diagnosticsLog").textContent = "";
    });

    // License Modal
    $("licenseBadge").addEventListener("click", () => {
      refreshLicenseUI();
      $("licenseModal").classList.remove("hidden");
    });
    $("closeLicenseBtn").addEventListener("click", () => {
      $("licenseModal").classList.add("hidden");
    });
    $("activateLicenseBtn").addEventListener("click", handleActivateLicense);
    $("deactivateLicenseBtn").addEventListener("click", () => {
      localStorage.removeItem(LICENSE_STORAGE_KEY);
      $("licenseFeedback").textContent = "Stored license cleared.";
      refreshLicenseUI();
    });

    window.addEventListener("online", refreshAIBridgeBadge);
    window.addEventListener("offline", refreshAIBridgeBadge);

    const aiStatus = getAIBridgeStatusSummary();
    appendLog(
      `${APP_NAME} mobile shell initialized. AI Bridge: ${aiStatus.providerId}/${aiStatus.activeModel} (${aiStatus.syncSource}${aiStatus.fallbackReason ? `, ${aiStatus.fallbackReason}` : ""}).`
    );
  }

  document.addEventListener("DOMContentLoaded", init);
})();
