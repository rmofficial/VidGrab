/* ==========================================================================
   VidGrab — app logic (vanilla JS, no build step)
   Runs inside the Android WebView asset loader (Kotlin bridge) and also in a
   plain browser for development (with a browser-download fallback).
   ========================================================================== */
(function () {
  'use strict';

  // ------------------------------------------------------------------ constants
  const STORAGE = {
    settings: 'vidgrab.settings.v1',
    active: 'vidgrab.active.v1',
    history: 'vidgrab.history.v1',
    onboarded: 'vidgrab.onboarded.v1',
    recent: 'vidgrab.recent.v1',
  };
  const THEMES = ['dark', 'light', 'system'];
  const PREF_FORMATS = ['auto', 'mp4', 'webm', 'mkv', 'm4a', 'mp3'];
  const MAX_RECENT = 8;
  const PLATFORM_COLORS = {
    YouTube: '#FF0033', Facebook: '#1877F2', Instagram: '#E4405F', TikTok: '#25F4EE',
    'X (Twitter)': '#94A3B8', Twitter: '#94A3B8', Vimeo: '#1AB7EA', Dailymotion: '#0D8BF0',
    Reddit: '#FF4500', Twitch: '#9146FF', SoundCloud: '#FF5500', Pinterest: '#E60023',
  };
  const THEME_BG = { dark: '#08070F', light: '#F4F2FB' };
  const FALLBACK_BACKEND = 'http://10.0.2.2:8000';
  // Pre-1.3 builds stored this emulator-only alias as the default even on real
  // phones. On real devices it is migrated to the native default on load.
  const LEGACY_EMULATOR_BACKEND = 'http://10.0.2.2:8000';
  const MAX_HISTORY = 50;
  // Network resilience: keep retrying with capped exponential backoff and
  // never discard a resumable job just because the connection dropped.
  const RETRY_MAX_DELAY_MS = 12000;
  // Retry delays (ms) while the native side auto-starts the built-in backend.
  const BACKEND_AUTOSTART_RETRY_MS = [600, 1100, 1600, 2200, 3000, 4000, 5000, 6500];
  const FALLBACK_SITES = {
    total_extractors: 1006,
    featured: [
      { name: 'YouTube', color: '#FF0033' },
      { name: 'Facebook', color: '#1877F2' },
      { name: 'Instagram', color: '#E4405F' },
      { name: 'TikTok', color: '#25F4EE' },
      { name: 'X (Twitter)', color: '#94A3B8' },
      { name: 'Vimeo', color: '#1AB7EA' },
    ],
  };

  // ------------------------------------------------------------- dom helpers
  const $ = (selector, root) => (root || document).querySelector(selector);
  const $$ = (selector, root) => Array.prototype.slice.call((root || document).querySelectorAll(selector));

  function escapeHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  // Only pause work when the page is truly backgrounded. Checking for the
  // exact 'hidden' state keeps headless/test environments (prerender) running.
  function isAppHidden() {
    return typeof document !== 'undefined' && document.visibilityState === 'hidden';
  }

  // ---------------------------------------------------------------- animations
  function prefersReducedMotion() {
    try {
      return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    } catch (_) {
      return false;
    }
  }

  // Play a one-shot entrance only when a section is revealed. The class is
  // removed on animationend so switching tabs (display none -> block) never
  // replays entrance animations on every child card.
  function animateIn(el) {
    if (!el || prefersReducedMotion()) return;
    el.classList.remove('enter-fade');
    // Restart cleanly if the element is revealed again before finishing.
    void el.offsetWidth;
    el.classList.add('enter-fade');
    const cleanup = (event) => {
      if (event && event.target !== el) return;
      el.classList.remove('enter-fade');
      el.removeEventListener('animationend', cleanup);
      el.removeEventListener('animationcancel', cleanup);
    };
    el.addEventListener('animationend', cleanup);
    el.addEventListener('animationcancel', cleanup);
  }

  function numberOr(value, fallback) {
    const n = typeof value === 'number' ? value : parseFloat(value);
    return typeof n === 'number' && isFinite(n) ? n : fallback;
  }

  function shortText(text, max) {
    const clean = String(text == null ? '' : text).replace(/\s+/g, ' ').trim();
    if (clean.length <= max) return clean;
    return clean.slice(0, Math.max(0, max - 1)).trimEnd() + '…';
  }

  // ---------------------------------------------------------------- formatting
  function formatBytes(bytes) {
    const value = numberOr(bytes, null);
    if (value === null || value < 0) return '—';
    if (value < 1024) return Math.round(value) + ' B';
    const units = ['KB', 'MB', 'GB', 'TB'];
    let amount = value / 1024;
    let unit = units[0];
    for (let i = 0; i < units.length; i++) {
      unit = units[i];
      if (amount < 1024 || i === units.length - 1) break;
      amount /= 1024;
    }
    if (amount >= 100) return amount.toFixed(0) + ' ' + unit;
    if (amount >= 10) return amount.toFixed(1) + ' ' + unit;
    return amount.toFixed(2) + ' ' + unit;
  }

  function formatEta(seconds) {
    const s = numberOr(seconds, null);
    if (s === null || s < 0) return '';
    if (s < 1) return 'almost done';
    if (s < 60) return Math.round(s) + 's left';
    if (s < 3600) {
      const m = Math.floor(s / 60);
      const sec = Math.round(s % 60);
      return sec > 0 ? m + 'm ' + sec + 's left' : m + 'm left';
    }
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return h + 'h ' + m + 'm left';
  }

  function formatWhen(timestamp) {
    const d = new Date(numberOr(timestamp, Date.now()));
    if (isNaN(d.getTime())) return '';
    const now = new Date();
    const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
    let time = '';
    let date = '';
    try {
      time = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    } catch (_) {
      time = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
    }
    try {
      date = d.toLocaleDateString([], { month: 'short', day: 'numeric' });
    } catch (_) {
      date = (d.getMonth() + 1) + '/' + d.getDate();
    }
    if (sameDay) return 'Today, ' + time;
    return d.getFullYear() === now.getFullYear() ? date + ', ' + time : date + ' ' + d.getFullYear() + ', ' + time;
  }

  // ------------------------------------------------------------------- storage
  const store = {
    get(key, fallback) {
      try {
        const raw = window.localStorage.getItem(key);
        return raw === null ? fallback : JSON.parse(raw);
      } catch (_) {
        return fallback;
      }
    },
    set(key, value) {
      try {
        window.localStorage.setItem(key, JSON.stringify(value));
        return true;
      } catch (_) {
        return false;
      }
    },
  };

  // ------------------------------------------------------------- native bridge
  let appInfo = {
    name: 'VidGrab',
    version: '1.4.26',
    versionCode: 33,
    defaultBackendUrl: FALLBACK_BACKEND,
    downloadsFolder: 'Downloads/VidGrab',
  };
  const native = {
    get available() {
      return !!(window.VidGrabNative && typeof window.VidGrabNative.getAppInfo === 'function');
    },
    call(name) {
      if (!this.available) return undefined;
      try {
        const fn = window.VidGrabNative[name];
        if (typeof fn !== 'function') return undefined;
        return fn.apply(window.VidGrabNative, Array.prototype.slice.call(arguments, 1));
      } catch (err) {
        try {
          console.warn('VidGrabNative.' + name + ' failed:', err && err.message);
        } catch (_) {}
        return undefined;
      }
    },
  };

  function nativeCan(name) {
    return !!(
      window.VidGrabNative &&
      typeof window.VidGrabNative === 'object' &&
      typeof window.VidGrabNative[name] === 'function'
    );
  }

  // Tell the native splash overlay that the first Home frame has been painted
  // so it can fade out smoothly instead of cutting the intro animation short.
  function notifyNativeUiReady() {
    if (!nativeCan('notifyUiReady')) return;
    const send = () => {
      if (!nativeCan('notifyUiReady')) return;
      try {
        window.VidGrabNative.notifyUiReady();
      } catch (_) {}
    };
    if (typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(() => window.requestAnimationFrame(send));
    } else {
      setTimeout(send, 80);
    }
  }

  function readAppInfo() {
    if (!native.available) return;
    const raw = native.call('getAppInfo');
    if (typeof raw !== 'string' || !raw) return;
    try {
      const info = JSON.parse(raw);
      if (info && typeof info === 'object') appInfo = Object.assign({}, appInfo, info);
    } catch (_) {}
  }

  // --------------------------------------------------------------------- state
  const state = {
    settings: { backendUrl: '', apiKey: '', theme: 'dark', preferredFormat: 'auto', autoAnalyze: true, preferBest: false },
    health: null,
    healthError: null,
    healthChecking: false,
    lastHealthAt: 0,
    backendAutoStart: {
      active: false,
      status: '',
      pillText: 'Starting server…',
      message: '',
      attempt: 0,
      timer: null,
      url: '',
      lastDispatchAt: 0,
      lastNotified: '',
    },
    sites: null,
    tab: 'home',
    analysis: null,
    analysisExpiresAt: 0,
    expiryExpired: false,
    selectedFormatId: null,
    selectedOptionId: null,
    optionByFormat: {},
    quickPickKey: '',
    formatTabKey: '',
    analyzing: false,
    analyzeController: null,
    analysisError: null,
    startingDownload: false,
    active: [],
    history: [],
    historyFilter: 'all',
    recent: [],
    modal: null,
    lastAnalyzedUrl: '',
    descOpen: false,
    loadingTimer: null,
    loadingStartedAt: 0,
    loadingStage: -1,
    loadingHoldTitle: '',
    loadingHoldText: '',
  };

  let els = {};
  let modalResolve = null;
  let modalSeq = 0;

  // ------------------------------------------------------------------ url utils
  function joinUrl(base, path) {
    const b = String(base || '').replace(/\/+$/, '');
    const p = String(path || '');
    return b + (p.charAt(0) === '/' ? p : '/' + p);
  }

  function normalizeBackendUrl(raw) {
    let value = String(raw == null ? '' : raw).trim();
    if (!value) return '';
    if (value.indexOf('//') === 0) value = 'https:' + value;
    else if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(value)) value = 'http://' + value;
    value = value.replace(/\/+$/, '');
    try {
      const url = new URL(value);
      if (url.protocol !== 'http:' && url.protocol !== 'https:') return '';
      if (!url.hostname) return '';
      return value;
    } catch (_) {
      return '';
    }
  }

  function normalizeVideoUrl(raw) {
    let value = String(raw == null ? '' : raw).trim();
    if (!value) return null;
    if (value.indexOf('//') === 0) {
      value = 'https:' + value;
    } else if (!/^[a-z][a-z0-9+.-]*:/i.test(value)) {
      if (/^[\w-]+(\.[\w-]+)+(:\d+)?(\/\S*)?$/i.test(value)) value = 'https://' + value;
      else return null;
    }
    try {
      const url = new URL(value);
      if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
      if (!url.hostname) return null;
      if (url.hostname.indexOf('.') === -1 && url.hostname !== 'localhost') return null;
      return url.toString();
    } catch (_) {
      return null;
    }
  }

  function extractUrlFromText(text) {
    const raw = String(text == null ? '' : text);
    const direct = raw.match(/https?:\/\/[^\s<>"'`]+/i);
    if (direct) {
      const cleaned = direct[0].replace(/[)\],.;!?]+$/g, '');
      if (normalizeVideoUrl(cleaned)) return cleaned;
    }
    const bare = raw.match(/\b(?:www\.)?[\w-]+(?:\.[\w-]+)+(?::\d+)?\/[^\s<>"'`]*/i);
    if (bare) {
      const cleaned = bare[0].replace(/[)\],.;!?]+$/g, '');
      if (normalizeVideoUrl(cleaned)) return cleaned;
    }
    return '';
  }

  function defaultBackendUrl() {
    return normalizeBackendUrl(appInfo.defaultBackendUrl) || FALLBACK_BACKEND;
  }

  // ---------------------------------------------------- local backend auto-start
  function isLocalBackendUrl(raw) {
    const normalized = normalizeBackendUrl(raw);
    if (!normalized) return false;
    try {
      const url = new URL(normalized);
      const host = String(url.hostname || '').toLowerCase();
      return host === '127.0.0.1' || host === 'localhost' || host === '::1' || host === '[::1]';
    } catch (_) {
      return false;
    }
  }

  function localAutoStartAvailable() {
    return native.available && nativeCan('autoStartBackend');
  }

  function syncBackendUrlToNative() {
    if (!native.available || !nativeCan('setBackendUrl')) return;
    native.call('setBackendUrl', state.settings.backendUrl);
  }

  function parseNativeJson(raw) {
    if (typeof raw !== 'string' || !raw) return null;
    try {
      const value = JSON.parse(raw);
      return value && typeof value === 'object' ? value : null;
    } catch (_) {
      return null;
    }
  }

  function stopBackendAutoStartRetry() {
    const auto = state.backendAutoStart;
    if (!auto) return;
    if (auto.timer) {
      clearTimeout(auto.timer);
      auto.timer = null;
    }
    auto.attempt = 0;
  }

  function scheduleBackendHealthRetry(url) {
    const auto = state.backendAutoStart;
    if (!auto || !auto.active) return;
    if (auto.timer) {
      clearTimeout(auto.timer);
      auto.timer = null;
    }
    if (!url || auto.url !== url) return;
    if (auto.status === 'permission_requested') return;
    if (auto.attempt >= BACKEND_AUTOSTART_RETRY_MS.length) return;
    const delay = BACKEND_AUTOSTART_RETRY_MS[auto.attempt];
    auto.timer = setTimeout(() => {
      auto.timer = null;
      if (!auto.active || auto.url !== url) return;
      if (auto.status === 'permission_requested') return;
      if (!isLocalBackendUrl(state.settings.backendUrl)) return;
      if (normalizeBackendUrl(state.settings.backendUrl) !== url) return;
      auto.attempt += 1;
      checkHealth({ autoRetry: true, force: true, skipAutoStart: true, silent: true });
    }, delay);
  }

  function notifyBackendAutoStartProblem(message, key) {
    const auto = state.backendAutoStart;
    if (!auto) return;
    const token = key || message || '';
    if (!token || auto.lastNotified === token) return;
    auto.lastNotified = token;
    if (message) toast(message, 'warning', 5200);
  }

  function applyBackendAutoStartResult(result) {
    const auto = state.backendAutoStart;
    if (!result || typeof result !== 'object') return;
    const status = String(result.status || '');
    if (!status || status === 'idle' || status === 'not_local') return;
    const message = typeof result.message === 'string' ? result.message : '';
    const currentUrl = normalizeBackendUrl(state.settings.backendUrl);
    if (status === 'checking' || status === 'starting') {
      if (state.health) return;
      if (!isLocalBackendUrl(currentUrl)) return;
      auto.active = true;
      auto.status = status;
      auto.pillText = 'Starting server…';
      auto.message = message || 'Starting the built-in server…';
      auto.attempt = 0;
      auto.url = currentUrl;
      auto.lastNotified = '';
      if (auto.timer) {
        clearTimeout(auto.timer);
        auto.timer = null;
      }
      state.healthError = null;
      updateHealthPillFromState();
      updateHealthDerivedUI();
      scheduleBackendHealthRetry(currentUrl);
      return;
    }
    if (status === 'online') {
      // The native side already waited for /api/v1/health to answer. Pull the
      // real health payload immediately instead of waiting for the next retry
      // tick so the pill flips to Online the moment the server is ready.
      if (state.health) return;
      if (!isLocalBackendUrl(currentUrl)) return;
      auto.active = true;
      auto.status = 'online';
      auto.pillText = 'Starting server…';
      auto.message = message || 'Server started — connecting…';
      auto.attempt = 0;
      auto.url = currentUrl;
      auto.lastNotified = '';
      if (auto.timer) {
        clearTimeout(auto.timer);
        auto.timer = null;
      }
      state.healthError = null;
      updateHealthPillFromState();
      updateHealthDerivedUI();
      checkHealth({ force: true, autoRetry: true, skipAutoStart: true, silent: true, timeout: 4000 });
      return;
    }
    if (status === 'permission_requested') {
      if (state.health || !isLocalBackendUrl(currentUrl)) return;
      auto.active = true;
      auto.status = status;
      auto.pillText = 'Starting server…';
      auto.message = message || 'Starting the built-in server…';
      auto.attempt = 0;
      auto.url = currentUrl;
      if (auto.timer) {
        clearTimeout(auto.timer);
        auto.timer = null;
      }
      state.healthError = null;
      updateHealthPillFromState();
      updateHealthDerivedUI();
      return;
    }
    if (status === 'termux_missing' || status === 'permission_denied' || status === 'error' || status === 'offline') {
      if (auto.timer) {
        clearTimeout(auto.timer);
        auto.timer = null;
      }
      auto.active = false;
      auto.status = status;
      auto.attempt = BACKEND_AUTOSTART_RETRY_MS.length;
      const fallbacks = {
        termux_missing: 'The local server could not start. Tap to retry, or set a remote Server URL in Settings.',
        permission_denied: 'The local server could not start. Tap to retry, or set a remote Server URL in Settings.',
        error: "The built-in server couldn't start.",
        offline: 'The built-in server did not respond in time. Tap to retry or reopen VidGrab.',
      };
      const text = message || fallbacks[status] || 'The local server is offline.';
      if (!state.health && isLocalBackendUrl(currentUrl)) {
        state.healthError = ApiError('network', text, 0, { autoStart: status });
        updateHealthPillFromState();
        updateHealthDerivedUI();
      }
      notifyBackendAutoStartProblem(text, status + '|' + text);
    }
  }

  function autoStartRequest(url, allowPermissionPrompt) {
    const auto = state.backendAutoStart;
    const normalized = normalizeBackendUrl(url);
    if (!localAutoStartAvailable() || !isLocalBackendUrl(normalized)) return false;
    auto.active = true;
    auto.status = 'checking';
    auto.pillText = 'Starting server…';
    auto.message = 'Starting the built-in server…';
    auto.attempt = 0;
    auto.url = normalized;
    auto.lastDispatchAt = Date.now();
    auto.lastNotified = '';
    if (auto.timer) {
      clearTimeout(auto.timer);
      auto.timer = null;
    }
    state.health = null;
    const raw = native.call('autoStartBackend', normalized, !!allowPermissionPrompt);
    const result = parseNativeJson(raw);
    if (result) applyBackendAutoStartResult(result);
    if (auto.active && auto.status !== 'permission_requested') {
      updateHealthPillFromState();
      updateHealthDerivedUI();
      scheduleBackendHealthRetry(normalized);
    }
    return true;
  }

  function syncAutoStartStatusFromNative() {
    if (!localAutoStartAvailable()) return;
    if (!isLocalBackendUrl(state.settings.backendUrl)) return;
    const result = parseNativeJson(native.call('getBackendAutoStartStatus'));
    if (!result) return;
    if (result.status === 'checking' || result.status === 'starting' || result.status === 'permission_requested') {
      applyBackendAutoStartResult(result);
    }
  }

  // ------------------------------------------------------------------ settings
  function loadSettings() {
    const saved = store.get(STORAGE.settings, {}) || {};
    const theme = THEMES.indexOf(saved.theme) !== -1 ? saved.theme : 'dark';
    const preferredFormat = PREF_FORMATS.indexOf(saved.preferredFormat) !== -1 ? saved.preferredFormat : 'auto';
    const autoAnalyze = saved.autoAnalyze !== false;
    const preferBest = saved.preferBest === true;
    // The backend is bundled inside the app, so there is no Server URL or API
    // key UI any more. Ignore any legacy saved remote URL/key from older builds.
    state.settings = { backendUrl: defaultBackendUrl(), apiKey: '', theme, preferredFormat, autoAnalyze, preferBest };
    if (saved && (saved.backendUrl || saved.apiKey)) persistSettings();
  }

  function persistSettings() {
    store.set(STORAGE.settings, state.settings);
  }

  // -------------------------------------------------------------- recent links
  function loadRecent() {
    const raw = store.get(STORAGE.recent, []);
    state.recent = Array.isArray(raw)
      ? raw.filter((item) => item && typeof item.url === 'string' && item.url).slice(0, MAX_RECENT)
      : [];
  }

  function rememberRecent(url, data) {
    if (!url) return;
    const title = shortText((data && data.title) || '', 90);
    const platform = (data && data.platform) || '';
    state.recent = [{ url, title, platform, at: Date.now() }]
      .concat(state.recent.filter((item) => item.url !== url))
      .slice(0, MAX_RECENT);
    store.set(STORAGE.recent, state.recent);
    renderRecent();
  }

  function clearRecentLinks() {
    state.recent = [];
    store.set(STORAGE.recent, []);
    renderRecent();
  }

  function platformColor(name) {
    const key = String(name || '');
    return PLATFORM_COLORS[key] || '#8B6CFF';
  }

  function renderRecent() {
    if (!els.recentSection || !els.recentChips) return;
    const items = state.recent;
    if (!items.length) {
      els.recentSection.hidden = true;
      els.recentChips.innerHTML = '';
      return;
    }
    els.recentChips.innerHTML = items.map((item, index) => {
      const fallbackTitle = String(item.url || '').replace(/^https?:\/\/(www\.)?/i, '') || 'Video link';
      const label = shortText(item.title || fallbackTitle, 26);
      const sub = item.platform || 'Recent';
      return (
        '<button type="button" class="recent-chip" data-recent-index="' + index + '" title="' + escapeHtml(item.url) + '">' +
        '<span class="recent-chip-dot" style="background:' + platformColor(item.platform) + '"></span>' +
        '<span class="recent-chip-text"><strong>' + escapeHtml(label) + '</strong><small>' + escapeHtml(sub) + '</small></span>' +
        '</button>'
      );
    }).join('');
    els.recentSection.hidden = false;
  }

  // --------------------------------------------------------------------- theme
  const darkMql = typeof window.matchMedia === 'function' ? window.matchMedia('(prefers-color-scheme: dark)') : null;

  function resolvedTheme() {
    const pref = state.settings.theme;
    if (pref === 'system') return darkMql && !darkMql.matches ? 'light' : 'dark';
    return pref === 'light' ? 'light' : 'dark';
  }

  function syncThemeSegment() {
    if (!els.themeSegment) return;
    $$('button[data-theme]', els.themeSegment).forEach((btn) => {
      const active = btn.dataset.theme === state.settings.theme;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-checked', active ? 'true' : 'false');
    });
  }

  let themeSwitchSeq = 0;

  function applyTheme() {
    const theme = resolvedTheme();
    const root = document.documentElement;
    const changed = root.dataset.theme !== theme;
    if (changed) {
      // Suppress CSS transitions for this one style flush so the
      // whole page switches theme instantly instead of animating hundreds of
      // cards, buttons and gradients at once.
      const seq = ++themeSwitchSeq;
      root.classList.add('theme-switching');
      root.dataset.theme = theme;
      try { void root.offsetHeight; } catch (_) {}
      const release = () => {
        if (seq !== themeSwitchSeq) return;
        root.classList.remove('theme-switching');
      };
      if (typeof window.requestAnimationFrame === 'function') {
        window.requestAnimationFrame(() => window.requestAnimationFrame(release));
      }
      try { setTimeout(release, 180); } catch (_) {}
    } else {
      root.dataset.theme = theme;
    }
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', THEME_BG[theme]);
    if (native.available) native.call('setSystemBars', theme === 'dark', THEME_BG[theme]);
    syncThemeSegment();
  }

  // ------------------------------------------------------------------ api layer
  function ApiError(code, message, status, extra) {
    const err = new Error(message || 'Request failed.');
    err.name = 'ApiError';
    err.code = code || 'error';
    err.status = numberOr(status, 0);
    if (extra && typeof extra === 'object') Object.assign(err, extra);
    return err;
  }

  async function apiRequest(path, options) {
    const opts = options || {};
    const baseUrl = normalizeBackendUrl(opts.baseUrl || state.settings.backendUrl) || state.settings.backendUrl || defaultBackendUrl();
    const apiKey = opts.apiKey != null ? opts.apiKey : state.settings.apiKey;
    const timeout = numberOr(opts.timeout, 15000);
    const url = joinUrl(baseUrl, path);
    const controller = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      try { controller.abort(); } catch (_) {}
    }, timeout);
    const externalSignal = opts.signal || null;
    const onExternalAbort = () => { try { controller.abort(); } catch (_) {} };
    if (externalSignal) {
      if (externalSignal.aborted) onExternalAbort();
      else externalSignal.addEventListener('abort', onExternalAbort, { once: true });
    }
    const headers = { Accept: 'application/json' };
    if (apiKey) headers['X-API-Key'] = apiKey;
    let body;
    if (opts.body !== undefined) {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(opts.body);
    }
    let response;
    try {
      response = await fetch(url, {
        method: opts.method || 'GET',
        headers,
        body,
        signal: controller.signal,
        cache: 'no-store',
      });
    } catch (_err) {
      if (externalSignal && externalSignal.aborted) throw ApiError('aborted', 'Request cancelled.', 0);
      if (timedOut) {
        throw ApiError('timeout', 'The video service took too long to answer. Try again in a moment.', 0);
      }
      throw ApiError('network', "Couldn't reach the video service. Make sure the app's server is running, then try again.", 0);
    } finally {
      clearTimeout(timer);
      if (externalSignal) externalSignal.removeEventListener('abort', onExternalAbort);
    }

    let text = '';
    try { text = await response.text(); } catch (_) { text = ''; }
    let data = null;
    let parseFailed = false;
    if (text) {
      try { data = JSON.parse(text); } catch (_) { parseFailed = true; }
    }

    if (!response.ok) {
      const errObj = data && typeof data === 'object' && data.error && typeof data.error === 'object' ? data.error : null;
      const code = errObj && typeof errObj.code === 'string' ? errObj.code : 'http_' + response.status;
      let message = errObj && typeof errObj.message === 'string' ? errObj.message.trim() : '';
      if (!message) {
        if (response.status === 401) message = 'The server rejected the API key. Check the key in Settings.';
        else if (response.status === 404) message = 'The server could not find what was requested (404). Check the Server URL in Settings.';
        else if (response.status === 429) message = 'The server is busy. Wait a moment and try again.';
        else if (response.status >= 500) message = 'The backend ran into a problem (HTTP ' + response.status + '). Try again in a moment.';
        else message = 'The request failed (HTTP ' + response.status + ').';
      }
      const retryable = response.status === 408 || response.status === 425 || response.status === 429 || response.status >= 500;
      throw ApiError(code, message, response.status, { retryable });
    }
    if (parseFailed || data === null || typeof data !== 'object') {
      throw ApiError('bad_response', 'The server sent a response VidGrab could not read. Check that the Server URL points to the VidGrab backend.', response.status);
    }
    return data;
  }

  function isRetryableApiError(err) {
    if (!err) return false;
    if (err.code === 'network' || err.code === 'timeout') return true;
    if (err.retryable) return true;
    return [408, 425, 429, 500, 502, 503, 504].indexOf(err.status) !== -1;
  }

  // ------------------------------------------------------------------- toasts
  function toast(message, tone, duration) {
    const host = els.toastHost;
    if (!host) return;
    const kind = tone || 'info';
    const icon = kind === 'success' ? 'i-check-circle' : (kind === 'error' || kind === 'warning') ? 'i-alert' : 'i-info';
    const el = document.createElement('div');
    el.className = 'toast ' + kind;
    el.setAttribute('role', 'status');
    el.innerHTML = '<span class="toast-icon"><svg class="icon"><use href="#' + icon + '"></use></svg></span><span>' + escapeHtml(message) + '</span>';
    host.appendChild(el);
    while (host.children.length > 3) host.firstElementChild.remove();
    const ttl = Math.min(Math.max(numberOr(duration, 3200), 1800), 6000);
    const remove = () => {
      if (!el.parentNode) return;
      el.classList.add('leaving');
      setTimeout(() => el.remove(), 230);
    };
    const timer = setTimeout(remove, ttl);
    el.addEventListener('click', () => {
      clearTimeout(timer);
      remove();
    });
  }

  // -------------------------------------------------------------------- modal
  function openModal(options) {
    const opts = options || {};
    if (modalResolve) {
      const stale = modalResolve;
      modalResolve = null;
      stale(false);
    }
    modalSeq += 1;
    state.modal = { id: modalSeq, hideCancel: !!opts.hideCancel, onClose: opts.onClose || null };
    els.modalIcon.hidden = !opts.icon;
    els.modalIcon.className = 'modal-icon' + (opts.danger ? ' danger' : '');
    els.modalIcon.innerHTML = opts.icon ? '<svg class="icon"><use href="#' + opts.icon + '"></use></svg>' : '';
    els.modalTitle.textContent = opts.title || '';
    els.modalBody.innerHTML = opts.bodyHtml || '';
    els.modalConfirm.textContent = opts.confirmLabel || 'OK';
    els.modalConfirm.className = 'btn ' + (opts.danger ? 'btn-danger' : 'btn-primary');
    els.modalCancel.hidden = !!opts.hideCancel;
    els.modalCancel.textContent = opts.cancelLabel || 'Cancel';
    els.modalRoot.hidden = false;
    document.body.classList.add('modal-open');
    const modalId = modalSeq;
    setTimeout(() => {
      if (!state.modal || state.modal.id !== modalId) return;
      try {
        (opts.danger ? els.modalCancel : els.modalConfirm).focus({ preventScroll: true });
      } catch (_) {}
    }, 80);
    return new Promise((resolve) => {
      modalResolve = resolve;
    });
  }

  function closeModal(result) {
    if (els.modalRoot.hidden) return;
    els.modalRoot.hidden = true;
    document.body.classList.remove('modal-open');
    const opts = state.modal;
    state.modal = null;
    const resolve = modalResolve;
    modalResolve = null;
    if (opts && typeof opts.onClose === 'function') {
      try { opts.onClose(!!result); } catch (_) {}
    }
    if (resolve) resolve(!!result);
  }

  function showWelcome() {
    openModal({
      icon: 'i-shield',
      title: 'Welcome to VidGrab',
      hideCancel: true,
      confirmLabel: 'I understand',
      bodyHtml:
        '<p>Download public videos in the exact format, quality and size you choose.</p>' +
        '<div class="welcome-points">' +
        '<div class="welcome-point"><span class="wp-icon"><svg class="icon"><use href="#i-layers"></use></svg></span><div><strong>Pick format, quality &amp; size</strong><span>MP4, WEBM, MKV, M4A or MP3 — you decide before every download.</span></div></div>' +
        '<div class="welcome-point"><span class="wp-icon"><svg class="icon"><use href="#i-folder"></use></svg></span><div><strong>Saves to Downloads/VidGrab</strong><span>Track progress, then open or share saved files from the Downloads tab.</span></div></div>' +
        '<div class="welcome-point"><span class="wp-icon"><svg class="icon"><use href="#i-shield"></use></svg></span><div><strong>Play fair</strong><span>Only save videos you own or have permission to download. VidGrab never bypasses DRM, paywalls or private accounts.</span></div></div>' +
        '</div>',
      onClose: () => {
        store.set(STORAGE.onboarded, true);
      },
    }).catch(() => {});
  }

  // -------------------------------------------------------------- health/sites
  function setHealthPill(kind, text, title) {
    els.healthPill.classList.remove('is-checking', 'is-online', 'is-degraded', 'is-offline');
    els.healthPill.classList.add('is-' + kind);
    els.healthText.textContent = text;
    els.healthPill.title = title || 'Tap to re-check the backend connection';
  }

  function updateHealthPillFromState() {
    const auto = state.backendAutoStart;
    if (auto && auto.active && !state.health) {
      setHealthPill('checking', auto.pillText || 'Starting server…', auto.message || 'Starting the built-in server…');
      return;
    }
    if (state.health) {
      const ok = state.health.status === 'ok';
      setHealthPill(ok ? 'online' : 'degraded', ok ? 'Online' : 'Degraded', ok
        ? 'Connected to ' + (state.health.name || 'VidGrab') + ' ' + (state.health.version || '')
        : "Connected, but the built-in converter isn't ready");
    } else if (state.healthError) {
      setHealthPill('offline', 'Offline', state.healthError.message || 'Backend unreachable');
    }
  }

  async function checkHealth(options) {
    const opts = options || {};
    const auto = state.backendAutoStart;
    if (state.healthChecking && !opts.force) return false;
    state.healthChecking = true;
    if (opts.autoRetry && auto.active) {
      setHealthPill('checking', auto.pillText || 'Starting server…', auto.message || 'Starting the built-in server…');
    } else if (!opts.autoRetry) {
      setHealthPill('checking', 'Checking…', 'Tap to re-check the backend connection');
    }
    try {
      const data = await apiRequest('/api/v1/health', { timeout: opts.timeout || 8000 });
      state.health = data;
      state.healthError = null;
      state.lastHealthAt = Date.now();
      state.healthChecking = false;
      auto.active = false;
      auto.status = 'online';
      auto.lastNotified = '';
      stopBackendAutoStartRetry();
      updateHealthPillFromState();
      if (opts.notify) {
        if (data.status === 'ok') toast('Backend is online', 'success', 2200);
        else toast('Backend is online, but FFmpeg is missing — some formats are off.', 'warning', 4200);
      }
      return true;
    } catch (err) {
      state.health = null;
      state.healthError = err;
      state.lastHealthAt = Date.now();
      const url = normalizeBackendUrl(state.settings.backendUrl);
      const isNetwork = !!(err && (err.code === 'network' || err.code === 'timeout'));
      if (isNetwork && !opts.skipAutoStart && isLocalBackendUrl(url) && localAutoStartAvailable()) {
        if (!auto.active) {
          autoStartRequest(url, !!opts.allowPermission);
        }
        if (auto.active) {
          if (opts.notify) toast('Starting the local server…', 'info', 2600);
          updateHealthPillFromState();
          updateHealthDerivedUI();
          return false;
        }
      }
      if (opts.autoRetry && auto.active && auto.url === url) {
        updateHealthPillFromState();
        if (auto.attempt < BACKEND_AUTOSTART_RETRY_MS.length) {
          if (!auto.timer) scheduleBackendHealthRetry(url);
        } else {
          auto.active = false;
          stopBackendAutoStartRetry();
          auto.status = 'offline';
          auto.attempt = BACKEND_AUTOSTART_RETRY_MS.length;
          const message = 'The built-in server is still offline. Tap to retry or reopen VidGrab.';
          state.healthError = ApiError('network', message, 0, { autoStart: 'offline' });
          updateHealthPillFromState();
          updateHealthDerivedUI();
          if (!opts.silent) notifyBackendAutoStartProblem(message, 'offline|retries');
          if (opts.notify) toast("Backend is offline. The built-in server didn't start — tap to retry.", 'error', 4200);
        }
        return false;
      }
      updateHealthPillFromState();
      if (opts.notify) {
        const offline = err && err.code === 'network';
        if (isLocalBackendUrl(url) && localAutoStartAvailable() && offline) {
          toast("Backend is offline. Start the built-in server or check the Server URL.", 'error', 4200);
        } else {
          toast(offline ? "Backend is offline. Check the Server URL in Settings." : (err.message || "Couldn't reach the backend."), 'error', 4200);
        }
      }
      return false;
    } finally {
      state.healthChecking = false;
      updateHealthDerivedUI();
    }
  }

  function updateHealthDerivedUI() {
    if (els.aboutServerStatus) {
      if (state.health) {
        els.aboutServerStatus.textContent = 'Connected · FFmpeg ' + (state.health.ffmpeg_available ? 'ready' : 'missing');
      } else if (state.backendAutoStart && state.backendAutoStart.active) {
        els.aboutServerStatus.textContent = 'Starting server…';
      } else if (state.healthError) {
        els.aboutServerStatus.textContent = 'Offline';
      } else {
        els.aboutServerStatus.textContent = 'Not checked yet';
      }
    }
    if (els.resFfmpegNote) {
      const show = !!(state.analysis && state.health && state.health.ffmpeg_available === false);
      if (show) {
        els.resFfmpegNote.textContent = "The built-in converter isn't ready on this device, so merged HD video, MKV conversion and MP3 are switched off. Single-file video and M4A audio still work.";
        els.resFfmpegNote.hidden = false;
      } else {
        els.resFfmpegNote.hidden = true;
        els.resFfmpegNote.textContent = '';
      }
    }
  }

  // The embedded Python server can take a couple of seconds to bind during a
  // cold launch. Wait for it automatically instead of failing the first
  // analyze with a transient "Can't reach the backend" error. Probes are
  // lightweight and avoid thrashing the health pill / last-error DOM on every
  // tick while the server is still warming up.
  async function waitForBackendReady(signal, timeoutMs) {
    if (state.health) return true;
    const url = normalizeBackendUrl(state.settings.backendUrl);
    if (!isLocalBackendUrl(url) || !localAutoStartAvailable()) return false;
    const deadline = Date.now() + numberOr(timeoutMs, 20000);
    const auto = state.backendAutoStart;
    if (!auto.active && auto.status !== 'error' && auto.status !== 'offline') {
      autoStartRequest(url, true);
    }
    // The analyze flow probes for readiness itself; pause the normal background
    // health-retry timer so two pollers don't overlap during cold startup.
    if (auto.timer) {
      clearTimeout(auto.timer);
      auto.timer = null;
    }
    state.loadingHoldTitle = 'Starting the video service\u2026';
    state.loadingHoldText = 'The built-in server is warming up. This only takes a moment on first launch.';
    tickLoading();
    let ready = false;
    try {
      while (Date.now() < deadline) {
        if (state.health) {
          ready = true;
          return true;
        }
        if (signal && signal.aborted) throw ApiError('aborted', 'Request cancelled.', 0);
        try {
          const data = await apiRequest('/api/v1/health', {
            timeout: Math.min(1500, Math.max(500, deadline - Date.now())),
          });
          if (data && typeof data === 'object') {
            state.health = data;
            state.healthError = null;
            state.lastHealthAt = Date.now();
            state.healthChecking = false;
            auto.active = false;
            auto.status = 'online';
            auto.lastNotified = '';
            stopBackendAutoStartRetry();
            updateHealthPillFromState();
            updateHealthDerivedUI();
            ready = true;
            return true;
          }
        } catch (_) {}
        if (signal && signal.aborted) throw ApiError('aborted', 'Request cancelled.', 0);
        if (auto.status === 'error' || auto.status === 'offline') return false;
        await sleep(220);
      }
      return !!state.health;
    } finally {
      // If the attempt was cancelled or timed out while the server is still
      // warming up, hand control back to the regular health retry/status UI.
      if (!ready && !state.health && auto.active && !auto.timer && auto.status !== 'permission_requested') {
        scheduleBackendHealthRetry(url);
      }
    }
  }

  async function loadSites() {
    try {
      const data = await apiRequest('/api/v1/sites', { timeout: 8000 });
      if (data && Array.isArray(data.featured) && data.featured.length) {
        state.sites = data;
        renderPlatforms();
      }
    } catch (_) {
      // Keep the built-in fallback chips.
    }
  }

  function renderPlatforms() {
    const source = state.sites && Array.isArray(state.sites.featured) && state.sites.featured.length ? state.sites.featured : FALLBACK_SITES.featured;
    const total = state.sites && numberOr(state.sites.total_extractors, 0) > source.length ? numberOr(state.sites.total_extractors, 0) : FALLBACK_SITES.total_extractors;
    const shown = source.slice(0, 6);
    let html = shown.map((site) => {
      const color = /^#[0-9a-fA-F]{3,8}$/.test(String(site && site.color)) ? site.color : '#8B6CFF';
      return '<span class="platform-chip"><span class="platform-dot" style="background:' + color + '"></span>' + escapeHtml(site && site.name ? site.name : 'Site') + '</span>';
    }).join('');
    if (total > shown.length) {
      html += '<span class="platform-chip more">+' + escapeHtml(String(total - shown.length)) + ' more sites</span>';
    }
    els.platformRow.innerHTML = html;
  }

  // ------------------------------------------------------------- URL & analyze
  function onUrlInputChanged() {
    els.clearUrlBtn.hidden = els.urlInput.value.length === 0;
    els.urlShell.classList.remove('is-invalid');
    if (state.analysisError) hideAnalyzeError();
  }

  function markUrlInvalid() {
    els.urlShell.classList.remove('is-invalid');
    // Force a reflow so the shake animation restarts.
    void els.urlShell.offsetWidth;
    els.urlShell.classList.add('is-invalid');
  }

  function hideAnalyzeError() {
    state.analysisError = null;
    els.analyzeError.hidden = true;
    els.analyzeError.classList.remove('enter-fade');
  }

  function renderAnalyzeError() {
    const info = state.analysisError;
    if (!info) {
      els.analyzeError.hidden = true;
      els.analyzeError.classList.remove('enter-fade');
      return;
    }
    els.analyzeErrorTitle.textContent = info.title || "Couldn't fetch formats";
    els.analyzeErrorMessage.textContent = info.message || '';
    const action = info.action || 'retry';
    els.analyzeErrorAction.hidden = false;
    els.analyzeErrorAction.dataset.action = action;
    els.analyzeErrorActionText.textContent = info.actionLabel || 'Try again';
    const wasHidden = els.analyzeError.hidden;
    els.analyzeError.hidden = false;
    if (wasHidden) animateIn(els.analyzeError);
    // The error card sits below the hero and the fixed bottom nav, so bring it
    // into view when a fetch fails instead of leaving it off-screen.
    setTimeout(() => {
      if (!state.analysisError || !els.analyzeError || els.analyzeError.hidden) return;
      try { els.analyzeError.scrollIntoView({ behavior: 'smooth', block: 'center' }); } catch (_) {}
    }, 60);
  }

  function analyzeErrorInfo(err) {
    const code = (err && err.code) || 'error';
    const message = (err && err.message) || 'Something went wrong while fetching formats.';
    const retry = { action: 'retry', actionLabel: 'Try again' };
    if (code === 'network' || code === 'timeout') {
      return Object.assign({ title: code === 'timeout' ? 'Backend took too long' : "Can't reach the backend", message }, retry);
    }
    if (err && err.status === 401) return Object.assign({ title: 'Backend rejected the request', message }, retry);
    if (err && err.status === 404) return Object.assign({ title: 'Backend endpoint missing', message }, retry);
    const titles = {
      drm_protected: 'DRM-protected video',
      playlist_unsupported: "Playlists aren't supported",
      live_unsupported: "Live streams aren't supported",
      unsupported_url: 'Link not supported',
      no_formats: 'No downloadable formats',
      bot_check: 'Sign-in check required',
      age_restricted: 'Age-restricted video',
      login_required: 'Login required',
      geo_restricted: 'Not available in this region',
      video_unavailable: 'Video unavailable',
      extract_failed: "Couldn't read this video",
      analyze_failed: "Couldn't read this video",
      instagram_unavailable: 'Instagram post unavailable',
      instagram_blocked: 'Instagram video blocked',
      instagram_no_video: 'Not a video',
      instagram_rate_limited: 'Instagram is limiting requests',
      instagram_fetch_failed: "Couldn't load Instagram video",
      instagram_private: 'Private or followers-only Instagram post',
      pornhub_unavailable: 'PornHub video unavailable',
      pornhub_blocked: 'PornHub refused the request',
      pornhub_fetch_failed: "Couldn't load PornHub video",
      network_error: 'Network hiccup',
      download_failed: 'Request blocked or interrupted',
      invalid_url: 'Invalid link',
      invalid_request: 'Invalid request',
      server_storage_full: 'Not enough storage',
      ffmpeg_error: "Couldn't convert the file",
    };
    return Object.assign({ title: titles[code] || "Couldn't fetch formats", message }, retry);
  }

  const LOADING_STAGES = [
    { after: 0, title: 'Reading video details…', text: 'Fetching available formats, codecs and file sizes. This usually takes a few seconds.' },
    { after: 2.5, title: 'Checking every quality & format…', text: 'Mapping video, audio and conversion options with exact sizes.' },
    { after: 6, title: 'Still working on it…', text: 'Busy sites and big videos can take a few extra seconds. Hang tight.' },
    { after: 14, title: 'Almost there…', text: 'The site is responding slowly. You can keep waiting or cancel and try again.' },
  ];

  function stopLoadingTicker() {
    if (state.loadingTimer) {
      clearInterval(state.loadingTimer);
      state.loadingTimer = null;
    }
    state.loadingStage = -1;
  }

  function tickLoading() {
    if (!state.analyzing) return;
    if (isAppHidden()) return;
    const elapsed = Math.max(0, (Date.now() - state.loadingStartedAt) / 1000);
    if (els.analyzeElapsed) {
      const elapsedText = elapsed < 10 ? elapsed.toFixed(1) + 's' : Math.round(elapsed) + 's';
      if (els.analyzeElapsed.textContent !== elapsedText) els.analyzeElapsed.textContent = elapsedText;
    }
    if (state.loadingHoldTitle) {
      if (els.analyzeLoadingTitle && els.analyzeLoadingTitle.textContent !== state.loadingHoldTitle) {
        els.analyzeLoadingTitle.textContent = state.loadingHoldTitle;
      }
      if (els.analyzeLoadingText && els.analyzeLoadingText.textContent !== state.loadingHoldText) {
        els.analyzeLoadingText.textContent = state.loadingHoldText;
      }
      return;
    }
    let idx = 0;
    for (let i = 0; i < LOADING_STAGES.length; i++) {
      if (elapsed >= LOADING_STAGES[i].after) idx = i;
    }
    if (idx !== state.loadingStage) {
      state.loadingStage = idx;
      if (els.analyzeLoadingTitle) els.analyzeLoadingTitle.textContent = LOADING_STAGES[idx].title;
      if (els.analyzeLoadingText) els.analyzeLoadingText.textContent = LOADING_STAGES[idx].text;
    }
  }

  function startLoadingTicker() {
    stopLoadingTicker();
    state.loadingHoldTitle = '';
    state.loadingHoldText = '';
    state.loadingStartedAt = Date.now();
    if (els.analyzeElapsed) els.analyzeElapsed.textContent = '0.0s';
    if (els.analyzeLoadingTitle) els.analyzeLoadingTitle.textContent = LOADING_STAGES[0].title;
    if (els.analyzeLoadingText) els.analyzeLoadingText.textContent = LOADING_STAGES[0].text;
    state.loadingStage = 0;
    state.loadingTimer = setInterval(tickLoading, 200);
  }

  function setAnalyzing(busy) {
    state.analyzing = !!busy;
    els.analyzeBtn.disabled = !!busy;
    els.analyzeBtn.classList.toggle('is-busy', !!busy);
    els.analyzeBtnText.textContent = busy ? 'Fetching formats…' : 'Fetch formats';
    const wasHidden = els.analyzeLoading.hidden;
    els.analyzeLoading.hidden = !busy;
    if (busy && wasHidden) animateIn(els.analyzeLoading);
    else if (!busy) els.analyzeLoading.classList.remove('enter-fade');
    if (busy) startLoadingTicker();
    else stopLoadingTicker();
  }

  function abortAnalyze() {
    const controller = state.analyzeController;
    state.analyzeController = null;
    if (controller) {
      try { controller.abort(); } catch (_) {}
    }
    setAnalyzing(false);
  }

  async function handlePaste() {
    let text = '';
    if (native.available) {
      const clip = native.call('getClipboardText');
      if (typeof clip === 'string') text = clip;
    }
    if (!text && navigator.clipboard && typeof navigator.clipboard.readText === 'function') {
      try { text = await navigator.clipboard.readText(); } catch (_) { text = ''; }
    }
    const url = extractUrlFromText(text) || (normalizeVideoUrl(String(text).trim()) ? String(text).trim() : '');
    if (!url) {
      toast('No link found in your clipboard. Copy a video link and try again.', 'warning', 3000);
      try { els.urlInput.focus(); } catch (_) {}
      return;
    }
    els.urlInput.value = url;
    onUrlInputChanged();
    if (state.settings.autoAnalyze === false) {
      toast('Link pasted — tap Fetch formats when ready.', 'info', 2600);
      try { els.urlInput.focus(); } catch (_) {}
      return;
    }
    handleAnalyze();
  }

  async function handleAnalyze() {
    if (state.analyzing) return;
    const normalized = normalizeVideoUrl(els.urlInput.value);
    if (!normalized) {
      markUrlInvalid();
      toast('Enter a valid video link (it should start with http:// or https://).', 'warning', 3200);
      try { els.urlInput.focus(); } catch (_) {}
      return;
    }
    hideAnalyzeError();

    // A failed fetch must not leave the previous video's preview and download
    // buttons on screen for a different link the user just tried.
    state.analysis = null;
    state.selectedFormatId = null;
    state.selectedOptionId = null;
    state.optionByFormat = {};
    state.expiryExpired = false;
    syncExpiryTicker();
    renderResult();
    setAnalyzing(true);

    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    state.analyzeController = controller;

    try {
      const backendReady = await waitForBackendReady(controller ? controller.signal : null, 20000);
      state.loadingHoldTitle = '';
      state.loadingHoldText = '';
      state.loadingStage = -1;
      tickLoading();
      if (state.analyzeController !== controller) return;
      if (!backendReady) {
        if (controller && controller.signal.aborted) throw ApiError('aborted', 'Request cancelled.', 0);
        const reason = (state.healthError && state.healthError.message)
          || "The built-in video service didn't start in time. Tap Try again.";
        throw ApiError('network', reason, 0);
      }
      const data = await apiRequest('/api/v1/analyze', {
        method: 'POST',
        body: { url: normalized },
        timeout: 90000,
        signal: controller ? controller.signal : undefined,
      });
      if (state.analyzeController !== controller) return;
      if (!applyAnalysisData(data)) {
        throw ApiError('no_formats', 'No downloadable formats were found for this link.', 422);
      }
      state.lastAnalyzedUrl = normalized;
      rememberRecent(normalized, data);
    } catch (err) {
      if (err && err.code === 'aborted') return;
      if (state.analyzeController !== controller) return;
      state.analysisError = analyzeErrorInfo(err);
      renderAnalyzeError();
      renderResult();
    } finally {
      if (state.analyzeController === controller) {
        state.analyzeController = null;
        state.loadingHoldTitle = '';
        state.loadingHoldText = '';
        setAnalyzing(false);
        syncExpiryTicker();
      }
    }
  }

  function applyAnalysisData(data) {
    if (!data || typeof data !== 'object' || typeof data.analysis_id !== 'string' || !Array.isArray(data.formats)) return false;
    const groups = data.formats.filter((g) => g && typeof g.id === 'string' && Array.isArray(g.options) && g.options.length > 0);
    if (!groups.length) return false;
    const analysis = Object.assign({}, data, { formats: groups });

    let group = null;
    if (state.settings.preferredFormat && state.settings.preferredFormat !== 'auto') {
      group = groups.find((g) => g.id === state.settings.preferredFormat) || null;
    }
    if (!group) group = groups.find((g) => g.id === analysis.default_format) || groups[0];
    let option = null;
    if (state.settings.preferBest) {
      option = group.options.find((o) => o.best_quality) || pickBestOption(group.options);
    }
    if (!option) {
      option = group.options.find((o) => o.id === analysis.default_option_id)
        || group.options.find((o) => o.recommended)
        || group.options[0];
    }
    if (!option) return false;
    state.descOpen = false;

    const ttl = numberOr(analysis.expires_in_seconds, 1800);
    state.analysis = analysis;
    state.selectedFormatId = group.id;
    state.selectedOptionId = option.id;
    state.optionByFormat = {};
    state.optionByFormat[group.id] = option.id;
    state.expiryExpired = false;
    state.analysisExpiresAt = Date.now() + Math.max(1, ttl) * 1000;
    syncExpiryTicker();
    renderResult();
    setTimeout(() => {
      if (!state.analysis || !els.resultSection) return;
      try { els.resultSection.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (_) {}
    }, 80);
    return true;
  }

  function clearAnalysis() {
    state.analysis = null;
    state.analysisError = null;
    state.selectedFormatId = null;
    state.selectedOptionId = null;
    state.optionByFormat = {};
    state.analysisExpiresAt = 0;
    state.expiryExpired = false;
    syncExpiryTicker();
    hideAnalyzeError();
    renderResult();
    try { window.scrollTo({ top: 0, behavior: 'auto' }); } catch (_) {}
  }

  // ------------------------------------------------------------ result rendering
  function currentGroups() {
    return state.analysis && Array.isArray(state.analysis.formats) ? state.analysis.formats : [];
  }

  function selectedGroup() {
    const groups = currentGroups();
    if (!groups.length) return null;
    return groups.find((g) => g.id === state.selectedFormatId) || groups[0];
  }

  function selectedOption() {
    const group = selectedGroup();
    if (!group || !Array.isArray(group.options)) return null;
    return group.options.find((o) => o.id === state.selectedOptionId) || group.options[0] || null;
  }

  function toggleMeta(wrapEl, valueEl, text) {
    const value = typeof text === 'string' ? text.trim() : '';
    if (value) {
      valueEl.textContent = value;
      wrapEl.hidden = false;
    } else {
      valueEl.textContent = '';
      wrapEl.hidden = true;
    }
  }

  function summarizeOption(formatLabel, option) {
    const opt = option || {};
    const parts = [];
    const label = formatLabel || String(opt.output_ext || '').toUpperCase();
    if (label) parts.push(label);
    const quality = opt.quality_label || '';
    if (quality && quality.toUpperCase() !== String(label).toUpperCase()) {
      parts.push(quality + (opt.kind === 'video' && numberOr(opt.fps, 0) > 30 ? ' ' + Math.round(numberOr(opt.fps, 0)) + 'fps' : ''));
    } else if (opt.kind === 'video' && numberOr(opt.fps, 0) > 30) {
      parts.push(Math.round(numberOr(opt.fps, 0)) + 'fps');
    }
    if (opt.size_text) parts.push(opt.size_text);
    return parts.join(' · ');
  }

  function optionHeight(option) {
    const direct = numberOr(option && option.height, 0);
    if (direct > 0) return direct;
    const text = String((option && (option.quality_label || option.quality)) || '');
    const match = text.match(/(\d{3,4})p/i);
    return match ? parseInt(match[1], 10) : 0;
  }

  function pickBestOption(options) {
    let best = null;
    (options || []).forEach((o) => {
      if (!o) return;
      if (!best) { best = o; return; }
      const h = optionHeight(o);
      const bh = optionHeight(best);
      if (h > bh || (h === bh && numberOr(o.size_bytes, 0) > numberOr(best.size_bytes, 0))) best = o;
    });
    return best;
  }

  function pickSmallestVideoOption() {
    let pick = null;
    currentGroups().forEach((group) => {
      if (group.kind !== 'video') return;
      (group.options || []).forEach((option) => {
        const size = numberOr(option.size_bytes, -1);
        if (size <= 0) return;
        if (!pick || size < pick.size || (size === pick.size && optionHeight(option) < optionHeight(pick.option))) {
          pick = { group, option, size };
        }
      });
    });
    return pick;
  }

  function pickAudioOption() {
    const groups = currentGroups();
    const mp3 = groups.find((g) => g.id === 'mp3');
    if (mp3 && Array.isArray(mp3.options) && mp3.options.length) return { group: mp3, option: mp3.options[0] };
    const audio = groups.find((g) => g.kind === 'audio');
    if (audio && Array.isArray(audio.options) && audio.options.length) return { group: audio, option: audio.options[0] };
    return null;
  }

  function pickBestPick() {
    const groups = currentGroups();
    const preferredId = state.settings.preferredFormat;
    const preferredGroup = groups.find((g) => g.id === preferredId && g.kind === 'video');
    if (preferredGroup) {
      const preferredOption = preferredGroup.options.find((o) => o.best_quality) || pickBestOption(preferredGroup.options);
      return preferredOption ? { group: preferredGroup, option: preferredOption } : null;
    }
    // No explicit format preference: pick the backend's highest-quality option
    // across all containers (4K/2K/high-fps original stream, never re-encoded).
    for (const g of groups) {
      if (g.kind !== 'video') continue;
      const best = (g.options || []).find((o) => o.best_quality);
      if (best) return { group: g, option: best };
    }
    const group = groups.find((g) => g.id === 'mp4' && g.kind === 'video')
      || groups.find((g) => g.kind === 'video');
    if (!group) return null;
    const option = pickBestOption(group.options);
    return option ? { group, option } : null;
  }

  function quickPickDefs() {
    const defs = [];
    const best = pickBestPick();
    if (best) defs.push({ id: 'best', label: 'Best quality', icon: 'i-zap', target: best });
    const smallest = pickSmallestVideoOption();
    if (smallest) defs.push({ id: 'small', label: 'Smallest size', icon: 'i-download', target: smallest });
    const audio = pickAudioOption();
    if (audio) {
      defs.push({
        id: 'audio',
        label: audio.group.id === 'mp3' ? 'MP3 audio' : 'Audio only',
        icon: 'i-music',
        target: audio,
      });
    }
    return defs;
  }

  function quickPickSignature(defs) {
    return defs.map((def) => def.id + '|' + def.label + '|' + def.icon + '|' + def.target.group.id + '|' + def.target.option.id + '|' +
      summarizeOption(def.target.group.label || String(def.target.group.id).toUpperCase(), def.target.option)).join('~');
  }

  function syncQuickPickStates(defs) {
    if (!els.quickPicks) return;
    const byId = {};
    (defs || quickPickDefs()).forEach((def) => { byId[def.id] = def; });
    $$('[data-quick-pick]', els.quickPicks).forEach((btn) => {
      const def = byId[btn.dataset.quickPick];
      const active = !!def && def.target.group.id === state.selectedFormatId && def.target.option.id === state.selectedOptionId;
      if (btn.classList.contains('is-active') !== active) {
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
      }
    });
  }

  function renderQuickPicks() {
    if (!els.quickPicks) return;
    const defs = quickPickDefs();
    if (!defs.length) {
      if (!els.quickPicks.hidden || els.quickPicks.childElementCount) {
        els.quickPicks.hidden = true;
        els.quickPicks.textContent = '';
      }
      state.quickPickKey = '';
      return;
    }
    const key = quickPickSignature(defs);
    // Quick picks only change when the analysed formats change. On option
    // taps just flip the active class in place — rebuilding this innerHTML
    // on every tap was causing a layout/paint spike.
    if (key !== state.quickPickKey) {
      state.quickPickKey = key;
      els.quickPicks.innerHTML = defs.map((def) => {
        const active = def.target.group.id === state.selectedFormatId && def.target.option.id === state.selectedOptionId;
        const sub = summarizeOption(def.target.group.label || String(def.target.group.id).toUpperCase(), def.target.option);
        return (
          '<button type="button" class="quick-pick' + (active ? ' is-active' : '') + '" data-quick-pick="' + def.id + '" aria-pressed="' + (active ? 'true' : 'false') + '">' +
          '<span class="quick-pick-icon"><svg class="icon"><use href="#' + def.icon + '"></use></svg></span>' +
          '<span class="quick-pick-text"><strong>' + escapeHtml(def.label) + '</strong><small>' + escapeHtml(sub) + '</small></span>' +
          '</button>'
        );
      }).join('');
    }
    if (els.quickPicks.hidden) els.quickPicks.hidden = false;
    syncQuickPickStates(defs);
  }

  function applyQuickPick(id) {
    const def = quickPickDefs().find((item) => item.id === id);
    if (!def) return;
    selectFormat(def.target.group.id);
    selectOption(def.target.option.id);
  }

  function renderResultExtras(data) {
    if (els.resCachedBadge) els.resCachedBadge.hidden = !data.cached;

    if (els.resHighlights) {
      const chips = [];
      let maxHeight = 0;
      let hasAudio = false;
      currentGroups().forEach((group) => {
        if (group.kind === 'audio') hasAudio = true;
        (group.options || []).forEach((option) => {
          if (option.kind === 'video') {
            const h = optionHeight(option);
            if (h > maxHeight) maxHeight = h;
          }
        });
      });
      if (maxHeight > 0) {
        chips.push({ icon: 'i-video', text: 'Up to ' + (maxHeight >= 2160 ? '4K' : Math.round(maxHeight) + 'p') });
      }
      chips.push({ icon: 'i-layers', text: currentGroups().length + ' formats' });
      if (hasAudio) chips.push({ icon: 'i-music', text: 'Audio & MP3' });
      if (data.cached) {
        const ms = numberOr(data.elapsed_ms, -1);
        chips.push({ icon: 'i-zap', text: ms >= 0 ? 'Cached · ' + Math.round(ms) + ' ms' : 'Cached · instant' });
      } else {
        const ms = numberOr(data.elapsed_ms, -1);
        if (ms >= 0) {
          const secs = ms / 1000;
          chips.push({ icon: 'i-clock', text: 'Fetched in ' + (secs >= 10 ? Math.round(secs) + ' s' : secs.toFixed(1) + ' s') });
        }
      }
      els.resHighlights.innerHTML = chips.map((chip) =>
        '<span class="res-chip"><svg class="icon"><use href="#' + chip.icon + '"></use></svg>' + escapeHtml(chip.text) + '</span>'
      ).join('');
      els.resHighlights.hidden = chips.length === 0;
    }

    if (els.resDesc && els.resDescToggle) {
      const desc = typeof data.description === 'string' ? data.description.trim() : '';
      if (desc) {
        els.resDesc.textContent = desc;
        els.resDesc.hidden = !state.descOpen;
        els.resDescToggle.hidden = false;
        els.resDescToggle.setAttribute('aria-expanded', state.descOpen ? 'true' : 'false');
        if (els.resDescToggleText) els.resDescToggleText.textContent = state.descOpen ? 'Hide description' : 'Show description';
      } else {
        els.resDesc.hidden = true;
        els.resDesc.textContent = '';
        els.resDescToggle.hidden = true;
        els.resDescToggle.setAttribute('aria-expanded', 'false');
      }
    }
  }

  function renderResult() {
    const data = state.analysis;
    if (!data) {
      els.resultSection.hidden = true;
      els.resultSection.classList.remove('enter-fade');
      return;
    }
    const groups = currentGroups();
    if (!groups.length) {
      els.resultSection.hidden = true;
      els.resultSection.classList.remove('enter-fade');
      return;
    }

    let group = groups.find((g) => g.id === state.selectedFormatId);
    if (!group) {
      group = groups.find((g) => g.id === data.default_format) || groups[0];
      state.selectedFormatId = group.id;
    }
    let option = group.options.find((o) => o.id === state.selectedOptionId);
    if (!option) {
      option = group.options.find((o) => o.id === state.optionByFormat[group.id])
        || group.options.find((o) => o.recommended)
        || group.options[0];
      state.selectedOptionId = option ? option.id : null;
    }
    if (option) state.optionByFormat[group.id] = option.id;

    // Thumbnail with graceful fallback.
    const thumbUrl = typeof data.thumbnail === 'string' && /^https?:\/\//i.test(data.thumbnail) ? data.thumbnail : '';
    els.resThumb.onload = () => {
      els.resThumb.hidden = false;
      els.resThumbFallback.hidden = true;
    };
    els.resThumb.onerror = () => {
      els.resThumb.hidden = true;
      els.resThumbFallback.hidden = false;
    };
    if (thumbUrl) {
      els.resThumbFallback.hidden = false;
      if (els.resThumb.getAttribute('src') !== thumbUrl) {
        els.resThumb.hidden = true;
        els.resThumb.referrerPolicy = 'no-referrer';
        els.resThumb.src = thumbUrl;
      }
      if (els.resThumb.complete && els.resThumb.naturalWidth > 0) {
        els.resThumb.hidden = false;
        els.resThumbFallback.hidden = true;
      }
    } else {
      els.resThumb.removeAttribute('src');
      els.resThumb.hidden = true;
      els.resThumbFallback.hidden = false;
    }

    els.resPlatform.textContent = data.platform || 'Video';
    if (data.duration_text) {
      els.resDuration.textContent = data.duration_text;
      els.resDuration.hidden = false;
    } else {
      els.resDuration.hidden = true;
    }
    els.resTitle.textContent = data.title || 'Untitled video';
    toggleMeta(els.resUploaderWrap, els.resUploader, data.uploader);
    toggleMeta(els.resViewsWrap, els.resViews, data.view_count_text);
    toggleMeta(els.resDateWrap, els.resDate, data.upload_date_text);
    renderResultExtras(data);

    if (els.formatCountPill) {
      const optionCount = groups.reduce((sum, g) => sum + (Array.isArray(g.options) ? g.options.length : 0), 0);
      els.formatCountPill.textContent = groups.length + (groups.length === 1 ? ' format' : ' formats') + ' · ' + optionCount + (optionCount === 1 ? ' option' : ' options');
      els.formatCountPill.hidden = false;
    }

    renderFormatTabs(groups, group.id);
    els.formatDesc.textContent = group.description || '';
    renderOptionList(group, option ? option.id : null);
    renderQuickPicks();
    updateHealthDerivedUI();

    const wasHidden = els.resultSection.hidden;
    els.resultSection.hidden = false;
    if (wasHidden) animateIn(els.resultSection);
    tickExpiry();
  }

  function formatTabsSignature(groups) {
    return groups.map((group) => group.id + '|' + (group.label || '') + '|' + (group.kind || '') + '|' + (Array.isArray(group.options) ? group.options.length : 0)).join('~');
  }

  function renderFormatTabs(groups, activeId) {
    const key = formatTabsSignature(groups);
    if (key !== state.formatTabKey) {
      state.formatTabKey = key;
      els.formatTabs.innerHTML = groups.map((group) => {
        const active = group.id === activeId;
        const isAudio = group.kind === 'audio';
        const count = Array.isArray(group.options) ? group.options.length : 0;
        const countText = count > 0 ? ' · ' + count + (count === 1 ? ' option' : ' options') : '';
        return (
          '<button type="button" role="tab" aria-selected="' + (active ? 'true' : 'false') + '" class="format-tab' + (active ? ' is-active' : '') + '" data-format-id="' + escapeHtml(group.id) + '">' +
          '<span class="tab-icon"><svg class="icon"><use href="#' + (isAudio ? 'i-music' : 'i-video') + '"></use></svg></span>' +
          '<span class="tab-text"><span class="tab-label">' + escapeHtml(group.label || String(group.id).toUpperCase()) + '</span>' +
          '<span class="tab-kind">' + (isAudio ? 'Audio' : 'Video') + countText + '</span></span>' +
          '</button>'
        );
      }).join('');
    }
    // Switching formats only moves the active state; keeping the existing
    // buttons preserves the horizontal scroll position and avoids a rebuild.
    $$('[data-format-id]', els.formatTabs).forEach((btn) => {
      const active = btn.dataset.formatId === activeId;
      if (btn.classList.contains('is-active') !== active) {
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
      }
    });
  }

  function renderOptionList(group, activeOptionId) {
    els.optionList.innerHTML = group.options.map((option) => {
      const selected = option.id === activeOptionId;
      const badges = [];
      if (option.recommended) {
        badges.push('<span class="badge badge-rec"><svg class="icon"><use href="#i-star"></use></svg>Recommended</span>');
      }
      if (option.best_quality) {
        badges.push('<span class="badge badge-best"><svg class="icon"><use href="#i-zap"></use></svg>Best quality</span>');
      }
      if (option.is_merged) {
        badges.push('<span class="badge badge-merge" title="Video and audio are combined with FFmpeg on the server">Merged</span>');
      } else if (option.needs_ffmpeg) {
        badges.push('<span class="badge badge-convert" title="Converted with FFmpeg on the server">Converted</span>');
      }
      const qualityText = String(option.quality_label || '') + (option.kind === 'video' && numberOr(option.fps, 0) > 30 ? ' · ' + Math.round(numberOr(option.fps, 0)) + ' fps' : '');
      const subParts = [];
      if (option.codec_text) subParts.push(option.codec_text);
      if (option.kind === 'video' && option.resolution_label) subParts.push(option.resolution_label);
      const exactSize = numberOr(option.size_bytes, 0) > 0;
      const sizeNote = option.size_is_estimate && exactSize ? 'estimated' : '';
      const sizeText = option.size_text || 'Size on download';
      const downloadLabel = 'Download ' + qualityText.trim() + ' ' + sizeText;
      const busyDisabled = state.startingDownload ? ' disabled' : '';
      return (
        '<div class="option-row' + (selected ? ' is-selected' : '') + '" data-option-row="' + escapeHtml(option.id) + '">' +
        '<div class="option' + (selected ? ' is-selected' : '') + '" role="radio" tabindex="0" aria-checked="' + (selected ? 'true' : 'false') + '" data-option-id="' + escapeHtml(option.id) + '">' +
        '<span class="radio"><svg class="icon"><use href="#i-check"></use></svg></span>' +
        '<span class="option-main">' +
        '<span class="option-top"><span class="option-quality">' + escapeHtml(qualityText) + '</span>' + badges.join('') + '</span>' +
        '<span class="option-sub">' + escapeHtml(subParts.join(' · ')) + '</span>' +
        '</span>' +
        '<span class="option-right"><span class="option-size">' + escapeHtml(sizeText) + '</span>' +
        (sizeNote ? '<span class="option-size-note">' + sizeNote + '</span>' : '') +
        '</span>' +
        '</div>' +
        '<button type="button" class="option-download' + (selected ? ' is-selected' : '') + '" data-download-option="' + escapeHtml(option.id) + '" aria-label="' + escapeHtml(downloadLabel) + '"' + busyDisabled + '>' +
        '<svg class="icon"><use href="#i-download"></use></svg><span>Download</span>' +
        '</button>' +
        '</div>'
      );
    }).join('');
  }

  function selectFormat(formatId) {
    const groups = currentGroups();
    const group = groups.find((g) => g.id === formatId);
    if (!group) return;
    if (state.selectedFormatId === group.id && els.optionList.childElementCount) {
      // Already showing this format's options: don't rebuild the list just
      // to re-select it (e.g. quick pick in the current tab).
      renderFormatTabs(groups, group.id);
      return;
    }
    state.selectedFormatId = group.id;
    const preferred = group.options.find((o) => o.id === state.optionByFormat[group.id])
      || group.options.find((o) => o.recommended)
      || group.options[0];
    state.selectedOptionId = preferred ? preferred.id : null;
    if (preferred) state.optionByFormat[group.id] = preferred.id;
    renderFormatTabs(groups, group.id);
    els.formatDesc.textContent = group.description || '';
    renderOptionList(group, state.selectedOptionId);
    renderQuickPicks();
  }

  function selectOption(optionId) {
    const group = selectedGroup();
    if (!group) return;
    const option = group.options.find((o) => o.id === optionId);
    if (!option) return;
    state.selectedOptionId = option.id;
    state.optionByFormat[group.id] = option.id;
    $$('.option', els.optionList).forEach((el) => {
      const isSelected = el.dataset.optionId === option.id;
      el.classList.toggle('is-selected', isSelected);
      el.setAttribute('aria-checked', isSelected ? 'true' : 'false');
      const row = el.closest ? el.closest('.option-row') : null;
      if (row) row.classList.toggle('is-selected', isSelected);
    });
    $$('.option-download', els.optionList).forEach((btn) => {
      btn.classList.toggle('is-selected', btn.dataset.downloadOption === option.id);
    });
    renderQuickPicks();
  }

  // ------------------------------------------------------------ expiry countdown
  let expiryTimer = null;

  function syncExpiryTicker() {
    const needed = !isAppHidden() && !!(state.analysis && state.analysisExpiresAt && !state.expiryExpired);
    if (needed && !expiryTimer) {
      expiryTimer = setInterval(tickExpiry, 1000);
    } else if (!needed && expiryTimer) {
      clearInterval(expiryTimer);
      expiryTimer = null;
    }
  }

  function tickExpiry() {
    if (!state.analysis || !state.analysisExpiresAt) {
      syncExpiryTicker();
      return;
    }
    if (isAppHidden()) return;
    const remainingMs = state.analysisExpiresAt - Date.now();
    const expired = remainingMs <= 0;
    state.expiryExpired = expired;
    if (els.expiryNote.classList.contains('is-expired') !== expired) {
      els.expiryNote.classList.toggle('is-expired', expired);
    }
    let nextText;
    if (expired) {
      nextText = 'Preview expired — refresh to download again';
    } else {
      const total = Math.ceil(remainingMs / 1000);
      const minutes = Math.floor(total / 60);
      const seconds = total % 60;
      nextText = 'Preview valid for ' + minutes + ':' + String(seconds).padStart(2, '0');
    }
    if (els.expiryText.textContent !== nextText) els.expiryText.textContent = nextText;
    if (expired) syncExpiryTicker();
  }

  // ------------------------------------------------------------- starting jobs
  function setDownloadBusy(busy) {
    state.startingDownload = !!busy;
    if (els.optionList) {
      $$('.option-download', els.optionList).forEach((btn) => {
        btn.disabled = !!busy;
        btn.classList.toggle('is-busy', !!busy);
      });
    }
  }

  async function handleDownloadClick() {
    if (state.analyzing || state.startingDownload || !state.analysis) return;
    if (state.expiryExpired || Date.now() >= state.analysisExpiresAt) {
      state.expiryExpired = true;
      els.expiryNote.classList.add('is-expired');
      toast('Preview expired — fetching fresh formats…', 'info', 2400);
      handleAnalyze();
      return;
    }
    const group = selectedGroup();
    const option = selectedOption();
    if (!group || !option) {
      toast('Pick a format and quality first.', 'warning');
      return;
    }
    setDownloadBusy(true);
    const baseUrl = state.settings.backendUrl;
    const apiKey = state.settings.apiKey;
    try {
      const snap = await apiRequest('/api/v1/download', {
        method: 'POST',
        body: { analysis_id: state.analysis.analysis_id, option_id: option.id },
        timeout: 20000,
        baseUrl,
        apiKey,
      });
      if (!snap || typeof snap.job_id !== 'string' || !snap.job_id) {
        throw ApiError('bad_response', 'The backend returned an unexpected response. Please try again.', 0);
      }
      const job = createJobFromSnapshot(snap, {
        baseUrl,
        apiKey,
        analysisTitle: state.analysis.title,
        analysisPlatform: state.analysis.platform,
        group,
        option,
      });
      state.active.unshift(job);
      saveActive();
      renderDownloadsUI();
      switchTab('downloads');
      watchBackendJob(job);
      ensureJobRunning(job.jobId);
    } catch (err) {
      if (err && err.status === 410) {
        state.analysis = null;
        state.analysisExpiresAt = 0;
        syncExpiryTicker();
        renderResult();
        state.analysisError = {
          title: 'Preview expired',
          message: err.message || 'This preview has expired. Fetch the link again to get fresh formats.',
          action: 'retry',
          actionLabel: 'Fetch formats again',
        };
        renderAnalyzeError();
        toast('Preview expired — fetch the link again.', 'warning', 3200);
      } else if (err && err.status === 401) {
        state.analysisError = { title: 'Backend rejected the request', message: err.message, action: 'retry', actionLabel: 'Try again' };
        renderAnalyzeError();
        toast(err.message || 'API key rejected.', 'error', 4200);
      } else {
        toast((err && err.message) || "Couldn't start the download. Please try again.", 'error', 4600);
      }
    } finally {
      setDownloadBusy(false);
    }
  }

  function createJobFromSnapshot(snap, ctx) {
    const option = snap.option && typeof snap.option === 'object' ? snap.option : (ctx.option || {});
    const formatLabel = snap.format_label || (ctx.group && ctx.group.label) || String(option.output_ext || '').toUpperCase() || 'FILE';
    const kind = option.kind || (ctx.group && ctx.group.kind) || 'video';
    return {
      jobId: snap.job_id,
      baseUrl: ctx.baseUrl,
      apiKey: ctx.apiKey,
      title: snap.title || ctx.analysisTitle || 'Untitled video',
      platform: snap.platform || ctx.analysisPlatform || '',
      kind: kind === 'audio' ? 'audio' : 'video',
      formatLabel: formatLabel,
      optionSummary: summarizeOption(formatLabel, option),
      fileName: typeof snap.filename === 'string' ? snap.filename : '',
      fileSize: Math.max(0, numberOr(snap.file_size, 0)),
      mimeType: snap.mime_type || 'application/octet-stream',
      option: option,
      phase: 'backend',
      status: snap.status || 'queued',
      stage: snap.stage || 'Queued',
      progress: Math.max(0, Math.min(100, numberOr(snap.progress, 0))),
      downloadedBytes: Math.max(0, numberOr(snap.downloaded_bytes, 0)),
      totalBytes: snap.total_bytes != null ? numberOr(snap.total_bytes, null) : null,
      speedBps: snap.speed_bps != null ? numberOr(snap.speed_bps, null) : null,
      etaSeconds: snap.eta_seconds != null ? numberOr(snap.eta_seconds, null) : null,
      conversionPercent: snap.conversion_percent != null ? Math.max(0, Math.min(100, numberOr(snap.conversion_percent, 0))) : null,
      conversionSpeed: snap.conversion_speed != null ? numberOr(snap.conversion_speed, null) : null,
      fileUrl: typeof snap.file_url === 'string' ? snap.file_url : null,
      downloadId: null,
      transient: '',
      pollFailures: 0,
      retryStartedAt: 0,
      retrying: false,
      retryCount: 0,
      saveAttempts: 0,
      saveRetryAt: 0,
      cancelRequested: false,
      paused: snap.status === 'paused' || snap.paused === true,
      pausePending: '',
      saveStatus: '',
      createdAt: Date.now(),
      completedAt: null,
    };
  }

  function applyJobSnapshot(job, snap) {
    if (!snap || typeof snap !== 'object') return;
    if (typeof snap.status === 'string') job.status = snap.status;
    if (typeof snap.stage === 'string' && snap.stage) job.stage = snap.stage;
    if (typeof snap.progress === 'number' && isFinite(snap.progress)) job.progress = Math.max(0, Math.min(100, snap.progress));
    if (typeof snap.downloaded_bytes === 'number' && isFinite(snap.downloaded_bytes)) job.downloadedBytes = Math.max(0, snap.downloaded_bytes);
    if (snap.total_bytes != null) job.totalBytes = numberOr(snap.total_bytes, job.totalBytes);
    if (snap.speed_bps != null) job.speedBps = numberOr(snap.speed_bps, null);
    if (snap.eta_seconds != null) job.etaSeconds = numberOr(snap.eta_seconds, null);
    job.conversionPercent = snap.conversion_percent != null
      ? Math.max(0, Math.min(100, numberOr(snap.conversion_percent, 0)))
      : null;
    job.conversionSpeed = snap.conversion_speed != null ? numberOr(snap.conversion_speed, null) : null;
    if (typeof snap.title === 'string' && snap.title) job.title = snap.title;
    if (typeof snap.format_label === 'string' && snap.format_label) job.formatLabel = snap.format_label;
    if (typeof snap.filename === 'string' && snap.filename) job.fileName = snap.filename;
    if (snap.file_size != null) job.fileSize = Math.max(0, numberOr(snap.file_size, job.fileSize || 0));
    if (typeof snap.mime_type === 'string' && snap.mime_type) job.mimeType = snap.mime_type;
    if (typeof snap.file_url === 'string' && snap.file_url) job.fileUrl = snap.file_url;
    if (typeof snap.retrying === 'boolean') job.retrying = snap.retrying;
    if (snap.retry_count != null) job.retryCount = Math.max(0, numberOr(snap.retry_count, job.retryCount || 0));
    if (snap.option && typeof snap.option === 'object') {
      job.option = snap.option;
      if (snap.option.kind) job.kind = snap.option.kind === 'audio' ? 'audio' : 'video';
    }
    job.optionSummary = summarizeOption(job.formatLabel, job.option);
  }

  // ------------------------------------------------------------ active storage
  let activeProgressSaveTimer = null;
  let activeProgressSavedAt = 0;

  function saveActive() {
    if (activeProgressSaveTimer) {
      clearTimeout(activeProgressSaveTimer);
      activeProgressSaveTimer = null;
    }
    activeProgressSavedAt = Date.now();
    store.set(STORAGE.active, state.active);
  }

  // Polling ticks update progress many times per second; persist those at most
  // about once a second so localStorage serialization can't stutter the UI.
  function saveActiveProgress() {
    const now = Date.now();
    const elapsed = now - activeProgressSavedAt;
    if (elapsed >= 1200) {
      saveActive();
      return;
    }
    if (activeProgressSaveTimer) return;
    activeProgressSaveTimer = setTimeout(() => {
      activeProgressSaveTimer = null;
      activeProgressSavedAt = Date.now();
      store.set(STORAGE.active, state.active);
    }, 1200 - elapsed);
  }

  function loadActive() {
    const raw = store.get(STORAGE.active, []);
    const list = Array.isArray(raw) ? raw : [];
    state.active = list.filter((item) => item && typeof item.jobId === 'string' && item.jobId && typeof item.baseUrl === 'string' && item.baseUrl).map((item) => {
      const job = Object.assign({}, item);
      job.phase = ['backend', 'ready', 'saving_pending', 'saving'].indexOf(item.phase) !== -1 ? item.phase : 'backend';
      job.pollFailures = 0;
      job.retryStartedAt = 0;
      job.retrying = !!item.retrying;
      job.retryCount = Math.max(0, numberOr(item.retryCount, 0));
      job.saveAttempts = Math.max(0, numberOr(item.saveAttempts, 0));
      job.saveRetryAt = 0;
      job.transient = typeof item.transient === 'string' ? item.transient : '';
      job.cancelRequested = !!item.cancelRequested;
      job.saveStatus = typeof item.saveStatus === 'string' ? item.saveStatus : '';
      job.pausePending = '';
      job.paused = item.paused === true || item.status === 'paused';
      if (job.phase === 'saving' && job.paused && !job.saveStatus) job.saveStatus = 'paused';
      job.option = item.option && typeof item.option === 'object' ? item.option : {};
      job.kind = item.kind === 'audio' ? 'audio' : 'video';
      job.downloadId = typeof item.downloadId === 'number' && isFinite(item.downloadId) && item.downloadId > 0 ? item.downloadId : null;
      job.totalBytes = typeof item.totalBytes === 'number' && isFinite(item.totalBytes) ? item.totalBytes : null;
      job.fileSize = Math.max(0, numberOr(item.fileSize, 0));
      job.progress = Math.max(0, Math.min(100, numberOr(item.progress, 0)));
      job.apiKey = typeof item.apiKey === 'string' ? item.apiKey : '';
      job.baseUrl = normalizeBackendUrl(item.baseUrl) || item.baseUrl;
      if ((job.phase === 'saving' || job.phase === 'saving_pending') && job.downloadId == null) job.phase = 'ready';
      return job;
    });
  }

  function saveHistory() {
    store.set(STORAGE.history, state.history);
  }

  function loadHistory() {
    const raw = store.get(STORAGE.history, []);
    const list = Array.isArray(raw) ? raw : [];
    state.history = list.filter((item) => item && typeof item.id === 'string' && ['saved', 'failed', 'cancelled'].indexOf(item.status) !== -1).slice(0, MAX_HISTORY).map((item) => ({
      id: item.id,
      jobId: typeof item.jobId === 'string' ? item.jobId : '',
      title: typeof item.title === 'string' ? item.title : 'Untitled video',
      platform: typeof item.platform === 'string' ? item.platform : '',
      kind: item.kind === 'audio' ? 'audio' : 'video',
      formatLabel: typeof item.formatLabel === 'string' ? item.formatLabel : '',
      optionSummary: typeof item.optionSummary === 'string' ? item.optionSummary : '',
      fileName: typeof item.fileName === 'string' ? item.fileName : '',
      fileSize: Math.max(0, numberOr(item.fileSize, 0)),
      mimeType: typeof item.mimeType === 'string' ? item.mimeType : '',
      status: item.status,
      error: typeof item.error === 'string' ? item.error : null,
      downloadId: typeof item.downloadId === 'number' && isFinite(item.downloadId) && item.downloadId > 0 ? item.downloadId : null,
      completedAt: numberOr(item.completedAt, Date.now()),
    }));
  }

  function getActive(jobId) {
    return state.active.find((job) => job.jobId === jobId) || null;
  }

  function isJobPaused(job) {
    if (!job) return false;
    if (job.phase === 'backend') return job.paused === true || job.status === 'paused';
    if (job.phase === 'saving') return job.paused === true || job.saveStatus === 'paused';
    return false;
  }

  function canPauseJob(job) {
    if (!job || job.cancelRequested || job.pausePending) return false;
    if (job.phase === 'backend') return job.status === 'downloading';
    if (job.phase === 'saving' && job.downloadId != null) {
      return native.available && nativeCan('pauseDownload');
    }
    return false;
  }

  function showPauseControl(job) {
    if (!job) return false;
    if (job.pausePending) return true;
    if (isJobPaused(job)) {
      if (job.phase === 'backend') return true;
      return job.phase === 'saving' && native.available && nativeCan('resumeDownload');
    }
    return canPauseJob(job);
  }

  function watchBackendJob(job) {
    if (!job || !job.jobId) return;
    if (!native.available || !nativeCan('watchBackendJob')) return;
    try {
      native.call('watchBackendJob', job.jobId, job.baseUrl, job.apiKey || '');
    } catch (_) {}
  }

  // Tell the backend that connectivity returned so any download sleeping in
  // retry backoff resumes immediately from its saved partial bytes instead
  // of waiting for the next backoff timer or socket timeout.
  function wakeBackendRetries() {
    const targets = new Map();
    for (const job of state.active) {
      if (!job || job.phase !== 'backend' || !job.baseUrl) continue;
      if (isJobPaused(job) || job.pausePending === 'pause') continue;
      const key = job.baseUrl + '\n' + (job.apiKey || '');
      if (!targets.has(key)) targets.set(key, { baseUrl: job.baseUrl, apiKey: job.apiKey || '' });
    }
    targets.forEach((target) => {
      apiRequest('/api/v1/jobs/wake', {
        method: 'POST',
        baseUrl: target.baseUrl,
        apiKey: target.apiKey,
        timeout: 5000,
      }).catch(() => {});
    });
  }

  function unwatchBackendJob(jobId) {
    if (!jobId) return;
    if (!native.available || !nativeCan('unwatchBackendJob')) return;
    try {
      native.call('unwatchBackendJob', jobId);
    } catch (_) {}
  }

  function tryAdoptNativeDownload(jobId) {
    const current = getActive(jobId);
    if (!current || !native.available || !nativeCan('getDownloadByJob')) return false;
    let nativeId = -1;
    try {
      nativeId = Number(native.call('getDownloadByJob', jobId));
    } catch (_) {
      nativeId = -1;
    }
    if (!isFinite(nativeId) || nativeId <= 0) return false;
    // Only adopt a task that is actually alive or completed. Failed/missing
    // native records are retried through the normal backend -> save path.
    let info = null;
    try {
      if (nativeCan('getDownloadInfo')) {
        const raw = native.call('getDownloadInfo', nativeId);
        info = typeof raw === 'string' ? JSON.parse(raw) : raw;
      }
    } catch (_) {
      info = null;
    }
    if (!info || typeof info !== 'object') return false;
    const status = String(info.status || '');
    if (['running', 'pending', 'queued', 'paused', 'successful'].indexOf(status) === -1) return false;
    current.phase = 'saving';
    current.downloadId = nativeId;
    current.status = 'downloading';
    current.paused = status === 'paused';
    current.pausePending = '';
    current.saveStatus = status === 'successful' ? 'successful' : (status === 'paused' ? 'paused' : 'queued');
    current.stage = status === 'successful' ? 'Saving to device…' : (status === 'paused' ? 'Paused' : 'Saving to device…');
    current.transient = status === 'paused' && info.reason ? String(info.reason) : '';
    current.pollFailures = 0;
    saveActive();
    refreshActiveUI();
    return true;
  }

  // --------------------------------------------------------------- job lifecycle
  function absoluteFileUrl(job) {
    const path = job.fileUrl && typeof job.fileUrl === 'string' ? job.fileUrl : '/api/v1/jobs/' + encodeURIComponent(job.jobId) + '/file';
    return /^https?:\/\//i.test(path) ? path : joinUrl(job.baseUrl, path);
  }

  function safeFileName(raw, fallback) {
    let name = String(raw == null ? '' : raw)
      .replace(/[\u0000-\u001f]/g, ' ')
      .replace(/[\\/:*?"<>|]/g, ' ')
      .replace(/\s+/g, ' ')
      .trim()
      .replace(/^\.+|\.+$/g, '');
    if (!name) name = fallback;
    if (name.length > 110) {
      const dot = name.lastIndexOf('.');
      if (dot > 0 && name.length - dot <= 9) name = name.slice(0, 110 - (name.length - dot)) + name.slice(dot);
      else name = name.slice(0, 110);
    }
    return name || fallback;
  }

  function downloadFileName(job) {
    if (job.fileName && job.fileName.trim()) return safeFileName(job.fileName, 'vidgrab-video.mp4');
    const ext = (job.option && job.option.output_ext) || String(job.formatLabel || 'mp4').toLowerCase();
    const base = safeFileName(job.title || 'vidgrab-video', 'vidgrab-video').replace(/\.[A-Za-z0-9]{2,4}$/, '') || 'vidgrab-video';
    return base + '.' + (/^[a-z0-9]{2,5}$/.test(ext) ? ext : 'mp4');
  }

  function cleanupBackendJob(job) {
    if (!job || !job.jobId) return;
    unwatchBackendJob(job.jobId);
    apiRequest('/api/v1/jobs/' + encodeURIComponent(job.jobId), {
      method: 'DELETE',
      baseUrl: job.baseUrl,
      apiKey: job.apiKey,
      timeout: 10000,
    }).catch(() => {});
  }

  /**
   * Move a job from the active list into history. Idempotent: returns the new
   * history entry for the caller that finalized it, and null for everyone else.
   */
  function finalizeJob(jobId, outcome, details) {
    const info = details || {};
    const job = getActive(jobId);
    if (!job) return null;
    state.active = state.active.filter((item) => item.jobId !== jobId);
    const now = Date.now();
    const saved = outcome === 'saved';
    const savedName = saved ? safeFileName(info.fileName || job.fileName || downloadFileName(job), downloadFileName(job)) : (job.fileName || '');
    const savedBytes = saved ? Math.max(0, numberOr(info.bytes, job.fileSize || 0)) : Math.max(0, job.fileSize || 0);
    const savedMime = info.mimeType || job.mimeType || '';
    const downloadId = info.downloadId != null ? numberOr(info.downloadId, null) : (job.downloadId != null ? job.downloadId : null);
    const entry = {
      id: job.jobId + ':' + now,
      jobId: job.jobId,
      title: job.title || 'Untitled video',
      platform: job.platform || '',
      kind: job.kind === 'audio' ? 'audio' : 'video',
      formatLabel: job.formatLabel || '',
      optionSummary: job.optionSummary || job.formatLabel || '',
      fileName: savedName,
      fileSize: savedBytes,
      mimeType: savedMime,
      status: outcome,
      error: outcome === 'failed' ? (info.error || 'Something went wrong.') : null,
      downloadId: downloadId,
      completedAt: now,
    };
    state.history.unshift(entry);
    if (state.history.length > MAX_HISTORY) state.history.length = MAX_HISTORY;
    saveActive();
    saveHistory();
    if (info.cleanupBackend === false) unwatchBackendJob(job.jobId);
    else cleanupBackendJob(job);
    renderDownloadsUI();
    return entry;
  }

  function failJob(jobId, message, options) {
    const text = message || "The download couldn't be completed.";
    const details = Object.assign({ error: text }, options || {});
    const entry = finalizeJob(jobId, 'failed', details);
    if (entry) toast('Download failed: ' + shortText(text, 96), 'error', 5000);
    return entry;
  }

  // Keep a download active and retry the local save with capped exponential
  // backoff. The backend's ready file is preserved until the device copy is
  // actually published, so a temporary service/storage failure never
  // destroys already-downloaded progress.
  function scheduleSaveRetry(jobId, reason) {
    const job = getActive(jobId);
    if (!job) return;
    const now = Date.now();
    if (job.phase === 'ready' && numberOr(job.saveRetryAt, 0) > now) {
      // An event and the synchronous return value both reported the same
      // failure; just refresh the message without consuming another attempt.
      if (reason) {
        job.transient = String(reason) + ' Retrying automatically…';
        saveActive();
        refreshActiveUI();
      }
      return;
    }
    const attempts = Math.max(0, numberOr(job.saveAttempts, 0)) + 1;
    job.saveAttempts = attempts;
    job.phase = 'ready';
    job.status = 'ready';
    job.downloadId = null;
    job.paused = false;
    job.pausePending = '';
    job.saveStatus = '';
    job.stage = 'Waiting to save…';
    job.progress = 100;
    job.transient = (reason ? String(reason) + ' ' : '') +
      'Retrying the device save automatically (attempt ' + attempts + ')…';
    job.pollFailures = 0;
    const delay = Math.min(15000, Math.max(800, Math.round(800 * Math.pow(1.6, Math.min(attempts - 1, 9)))));
    job.saveRetryAt = now + delay;
    saveActive();
    refreshActiveUI();
  }

  async function recoverFailedSave(jobId, reason) {
    const job = getActive(jobId);
    if (!job) return;
    const attempts = Math.max(0, numberOr(job.saveAttempts, 0));
    if (!native.available || attempts >= 40) {
      failJob(jobId, reason || "The system couldn't save the file.", { cleanupBackend: false });
      return;
    }
    scheduleSaveRetry(jobId, reason || "Saving to device was interrupted.");
  }

  function retryFromBackend(jobId, message) {
    const job = getActive(jobId);
    if (!job) return;
    job.phase = 'backend';
    job.downloadId = null;
    job.paused = false;
    job.pausePending = '';
    job.saveStatus = '';
    job.stage = 'Checking download on the server…';
    job.transient = message || 'Checking the server copy again…';
    job.pollFailures = 0;
    job.retryStartedAt = 0;
    saveActive();
    refreshActiveUI();
    watchBackendJob(job);
    ensureJobRunning(jobId);
  }

  // ------------------------------------------------------------------- pollers
  const pumps = new Map();

  function ensureJobRunning(jobId) {
    if (!jobId || pumps.has(jobId)) return;
    if (!getActive(jobId)) return;
    const token = {};
    pumps.set(jobId, token);
    runPump(jobId, token).catch((err) => {
      try { console.warn('Job pump error:', err && err.message); } catch (_) {}
      if (pumps.get(jobId) === token) pumps.delete(jobId);
    });
  }

  async function runPump(jobId, token) {
    try {
      while (pumps.get(jobId) === token) {
        const job = getActive(jobId);
        if (!job) break;
        if (isAppHidden()) {
          // Don't poll in the background: save battery/data. The native
          // foreground service keeps watching/saving; onAppVisible() wakes the
          // pump as soon as the user returns.
          await sleep(1500);
          continue;
        }
        if (job.phase === 'backend' && (isJobPaused(job) || job.pausePending === 'resume')) {
          // A paused backend job has nothing to poll until the user acts, and a
          // resume POST is already in flight. While a pause POST is being
          // processed we keep polling: the backend may briefly still report
          // "downloading" (stage "Pausing…") before it flips to "paused".
          await sleep(1000);
          continue;
        }
        let delay = 350;
        try {
          if (job.phase === 'backend') {
            await pollBackend(job);
            const polled = getActive(jobId);
            if (polled && polled.phase === 'backend' && polled.status === 'processing') delay = 700;
          } else if (job.phase === 'ready') {
            const retryAt = numberOr(job.saveRetryAt, 0);
            if (retryAt > Date.now()) {
              delay = Math.min(Math.max(250, retryAt - Date.now()), 1000);
            } else {
              await triggerSave(job);
              const left = numberOr((getActive(jobId) || {}).saveRetryAt, 0) - Date.now();
              delay = left > 0 ? Math.min(Math.max(250, left), 1000) : 250;
            }
          } else if (job.phase === 'saving' || job.phase === 'saving_pending') {
            await pollSaving(job);
            delay = 600;
          } else {
            break;
          }
        } catch (pumpErr) {
          // A single unexpected poll/save error must never kill the pump and
          // leave the card frozen. Back off and retry like a transient error.
          const current = getActive(jobId);
          if (!current) break;
          current.pollFailures = (current.pollFailures || 0) + 1;
          current.retrying = true;
          current.transient = 'Connection hiccup — retrying automatically (attempt ' + current.pollFailures + ').';
          saveActiveProgress();
          refreshActiveUI();
          delay = Math.min(RETRY_MAX_DELAY_MS, Math.round(900 * Math.pow(1.5, Math.min(current.pollFailures - 1, 8))));
        }
        if (pumps.get(jobId) !== token) break;
        const after = getActive(jobId);
        if (!after) break;
        if (after.phase === 'backend' && after.pollFailures > 0) {
          delay = Math.min(RETRY_MAX_DELAY_MS, Math.round(1000 * Math.pow(1.5, Math.min(after.pollFailures - 1, 8))));
        } else if ((after.phase === 'saving' || after.phase === 'saving_pending') && after.pollFailures > 0) {
          delay = Math.min(RETRY_MAX_DELAY_MS, Math.round(900 * Math.pow(1.5, Math.min(after.pollFailures - 1, 8))));
        }
        await sleep(delay);
      }
    } finally {
      if (pumps.get(jobId) === token) pumps.delete(jobId);
    }
  }

  async function pollBackend(job) {
    if (job.phase !== 'backend') return;
    try {
      const snap = await apiRequest('/api/v1/jobs/' + encodeURIComponent(job.jobId), {
        baseUrl: job.baseUrl,
        apiKey: job.apiKey,
        timeout: 15000,
      });
      const current = getActive(job.jobId);
      if (!current || current.phase !== 'backend') return;
      current.pollFailures = 0;
      current.retryStartedAt = 0;
      current.transient = '';
      applyJobSnapshot(current, snap);
      if (snap.retrying === true && current.status === 'downloading') {
        current.transient = 'Connection lost — retrying automatically. Saved progress is kept.';
      }

      if (snap.status === 'ready') {
        current.phase = 'ready';
        current.status = 'ready';
        current.stage = 'Ready to save';
        current.progress = 100;
        current.paused = false;
        current.pausePending = '';
        current.retrying = false;
        current.speedBps = null;
        current.etaSeconds = null;
        current.transient = '';
        saveActive();
        refreshActiveUI();
        return;
      }
      if (snap.status === 'failed') {
        const resumable = snap.resumable === true || snap.error_code === 'network_error' || snap.error_code === 'timeout';
        if (resumable) {
          // The backend retried for its whole window while offline. Keep the
          // partial files and ask it to resume instead of discarding them.
          current.retrying = true;
          current.retryCount = Math.max(0, numberOr(snap.retry_count, current.retryCount || 0));
          current.stage = 'Resuming from saved progress…';
          current.transient = 'Connection lost — resuming automatically from saved progress…';
          saveActive();
          refreshActiveUI();
          try {
            const resumed = await apiRequest('/api/v1/jobs/' + encodeURIComponent(job.jobId) + '/resume', {
              method: 'POST',
              baseUrl: current.baseUrl,
              apiKey: current.apiKey,
              timeout: 15000,
            });
            const fresh = getActive(job.jobId);
            if (!fresh) return;
            fresh.pollFailures = 0;
            fresh.retryStartedAt = 0;
            fresh.transient = '';
            applyJobSnapshot(fresh, resumed);
            if (resumed.status === 'failed' && resumed.resumable !== true) {
              failJob(job.jobId, resumed.error || snap.error || 'The download failed on the server.');
              return;
            }
            fresh.paused = resumed.status === 'paused';
            saveActive();
            refreshActiveUI();
          } catch (resumeErr) {
            const fresh = getActive(job.jobId);
            if (!fresh) return;
            if (resumeErr && resumeErr.code === 'job_not_resumable') {
              failJob(job.jobId, snap.error || 'This download failed permanently. Please start a new download.');
              return;
            }
            if (resumeErr && resumeErr.code === 'job_not_found') {
              if (!tryAdoptNativeDownload(job.jobId)) {
                failJob(job.jobId, 'The backend no longer has this download. It may have expired — please start it again.', { cleanupBackend: false });
              }
              return;
            }
            fresh.pollFailures = (fresh.pollFailures || 0) + 1;
            fresh.transient = 'Connection lost — retrying automatically from saved progress… (attempt ' + fresh.pollFailures + ')';
            saveActive();
            refreshActiveUI();
          }
          return;
        }
        failJob(job.jobId, snap.error || 'The download failed on the server.');
        return;
      }
      if (snap.status === 'cancelled') {
        finalizeJob(job.jobId, 'cancelled');
        toast('Download cancelled', 'info', 2400);
        return;
      }
      if (snap.status === 'paused') {
        current.phase = 'backend';
        current.paused = true;
        current.pausePending = '';
        current.retrying = false;
        current.stage = 'Paused';
        current.speedBps = null;
        current.etaSeconds = null;
        current.transient = '';
        saveActive();
        refreshActiveUI();
        return;
      }
      if (snap.status === 'queued' || snap.status === 'downloading' || snap.status === 'processing') {
        current.paused = false;
        if (current.pausePending === 'resume') current.pausePending = '';
      }
      saveActiveProgress();
      refreshActiveUI();
    } catch (err) {
      const current = getActive(job.jobId);
      if (!current) return;
      if (err && err.code === 'job_not_found') {
        if (tryAdoptNativeDownload(job.jobId)) return;
        failJob(job.jobId, 'The backend no longer has this download. It may have expired or the server restarted — please try again.');
        return;
      }
      if (err && err.status === 401) {
        failJob(job.jobId, err.message || 'The server rejected the API key while checking this download.');
        return;
      }
      if (err && err.status === 410) {
        failJob(job.jobId, err.message || 'This download expired on the server. Please try again.');
        return;
      }
      if (isRetryableApiError(err)) {
        current.pollFailures = (current.pollFailures || 0) + 1;
        if (!current.retryStartedAt) current.retryStartedAt = Date.now();
        current.retrying = true;
        current.transient = 'Connection lost — retrying automatically… (attempt ' + current.pollFailures + '). Saved progress is kept.';
        saveActive();
        refreshActiveUI();
        return;
      }
      failJob(job.jobId, err && err.message ? err.message : 'The download failed.');
    }
  }

  async function triggerSave(job) {
    const current = getActive(job.jobId);
    if (!current || current.phase !== 'ready') return;
    if (numberOr(current.saveRetryAt, 0) > Date.now()) return;
    const fileUrl = absoluteFileUrl(current);
    const fileName = downloadFileName(current);
    const mimeType = current.mimeType || 'application/octet-stream';
    current.transient = '';
    current.pollFailures = 0;

    if (!native.available) {
      current.phase = 'saving';
      current.stage = 'Saving through browser…';
      current.progress = 0;
      current.downloadedBytes = 0;
      current.totalBytes = current.fileSize || null;
      saveActive();
      refreshActiveUI();
      await browserFallbackSave(current, fileUrl, fileName);
      return;
    }

    let result;
    try {
      result = native.call('enqueueDownload', fileUrl, fileName, mimeType, current.jobId, current.apiKey || '');
    } catch (_) {
      scheduleSaveRetry(current.jobId, "Couldn't reach the Android download service.");
      return;
    }
    const again = getActive(current.jobId);
    if (!again || again.phase !== 'ready') return;
    const idNum = Number(result);
    if (idNum === -2) {
      again.phase = 'saving_pending';
      again.stage = 'Waiting for storage permission…';
      again.transient = 'Allow storage access in the system dialog to save this file.';
      again.downloadId = null;
      again.saveRetryAt = 0;
      saveActive();
      refreshActiveUI();
      return;
    }
    if (!isFinite(idNum) || idNum < 0) {
      // Keep the backend's ready copy and retry the local save later.
      scheduleSaveRetry(again.jobId, "The system couldn't start saving the file.");
      return;
    }
    again.phase = 'saving';
    again.downloadId = idNum;
    again.paused = false;
    again.pausePending = '';
    again.saveStatus = 'queued';
    again.stage = 'Saving to device…';
    again.transient = '';
    again.progress = 0;
    again.downloadedBytes = 0;
    again.totalBytes = again.fileSize || again.totalBytes || null;
    again.speedBps = null;
    again.etaSeconds = null;
    again.pollFailures = 0;
    again.retrying = false;
    again.saveAttempts = 0;
    again.saveRetryAt = 0;
    saveActive();
    refreshActiveUI();
  }

  async function browserFallbackSave(job, fileUrl, fileName) {
    try {
      const headers = {};
      if (job.apiKey) headers['X-API-Key'] = job.apiKey;
      const response = await fetch(fileUrl, { headers, cache: 'no-store' });
      if (!response.ok) throw new Error('The server returned HTTP ' + response.status + ' while saving the file.');
      const blob = await response.blob();
      const objectUrl = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = objectUrl;
      anchor.download = fileName;
      anchor.rel = 'noopener';
      anchor.style.display = 'none';
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => {
        try { URL.revokeObjectURL(objectUrl); } catch (_) {}
      }, 60000);
      const entry = finalizeJob(job.jobId, 'saved', { fileName, bytes: blob.size, mimeType: blob.type || job.mimeType });
      if (entry) toast('Download complete', 'success', 2600);
    } catch (err) {
      failJob(job.jobId, (err && err.message) || "The browser couldn't save the file.", { cleanupBackend: false });
    }
  }

  async function pollSaving(job) {
    const current = getActive(job.jobId);
    if (!current) return;
    if (current.phase === 'saving_pending' && current.downloadId == null) return; // waiting for permission/queue event
    if (current.downloadId == null) {
      failJob(current.jobId, 'The system download did not start. Please try again.');
      return;
    }
    if (!native.available) return; // browser fallback handles itself
    const id = Number(current.downloadId);
    let info = null;
    try {
      const raw = native.call('getDownloadInfo', id);
      info = typeof raw === 'string' ? JSON.parse(raw) : raw;
    } catch (_) {
      info = null;
    }
    const still = getActive(current.jobId);
    if (!still || (still.phase !== 'saving' && still.phase !== 'saving_pending')) return;
    if (!info || typeof info !== 'object') {
      still.pollFailures = (still.pollFailures || 0) + 1;
      still.retrying = true;
      still.transient = "Couldn't read the download status — retrying automatically… (attempt " + still.pollFailures + ')';
      saveActive();
      refreshActiveUI();
      return;
    }
    still.pollFailures = 0;
    const status = String(info.status || 'unknown');
    if (status === 'successful' || info.success === true) {
      const entry = finalizeJob(still.jobId, 'saved', {
        fileName: info.fileName || still.fileName || downloadFileName(still),
        bytes: numberOr(info.bytes, still.fileSize || 0),
        mimeType: info.mimeType || still.mimeType,
        downloadId: id,
      });
      if (entry) toast('Saved to Downloads/VidGrab', 'success', 3000);
      return;
    }
    if (status === 'failed') {
      await recoverFailedSave(still.jobId, info.reason || "The system couldn't save the file.");
      return;
    }
    if (status === 'cancelled') {
      const entry = finalizeJob(still.jobId, 'cancelled');
      if (entry) toast('Download cancelled', 'info', 2400);
      return;
    }
    if (status === 'missing') {
      retryFromBackend(still.jobId, 'The system lost track of this save — checking the server copy again…');
      return;
    }

    const runningStatuses = ['running', 'pending', 'queued'];
    if (status === 'paused') {
      still.paused = true;
      still.saveStatus = 'paused';
      still.retrying = info.retrying === true;
      still.transient = info.reason ? String(info.reason) : '';
      if (still.pausePending === 'pause') still.pausePending = '';
    } else if (runningStatuses.indexOf(status) !== -1) {
      still.paused = false;
      still.saveStatus = status === 'running' ? 'running' : 'queued';
      still.retrying = info.retrying === true;
      if (still.retrying) {
        still.transient = 'Connection lost — retrying automatically (attempt ' +
          Math.max(1, numberOr(info.retryCount, 1)) + '). Saved progress is kept.';
      } else {
        still.transient = '';
      }
      if (still.pausePending === 'resume') still.pausePending = '';
    } else {
      still.saveStatus = status;
      still.transient = '';
    }

    let stage = 'Saving to device…';
    if (still.pausePending === 'pause') stage = 'Pausing…';
    else if (still.pausePending === 'resume') stage = 'Resuming…';
    else if (isJobPaused(still)) stage = 'Paused';
    else if (status === 'pending' || status === 'queued') stage = 'Starting to save…';
    still.phase = 'saving';
    still.stage = stage;

    const reportedTotal = numberOr(info.totalBytes, 0);
    const total = reportedTotal > 0 ? reportedTotal : (still.fileSize || 0);
    const got = Math.max(0, numberOr(info.bytes, still.downloadedBytes || 0));
    still.totalBytes = total || still.totalBytes || null;
    still.downloadedBytes = got;
    still.progress = total > 0 ? Math.min(99, Math.max(0, (got / total) * 100)) : Math.max(0, numberOr(still.progress, 0));
    const transferring = status === 'running' && still.paused !== true && still.retrying !== true && !still.pausePending;
    const liveSpeed = numberOr(info.speedBps, 0);
    still.speedBps = transferring && liveSpeed > 0 ? liveSpeed : null;
    still.etaSeconds = transferring && info.etaSeconds != null ? numberOr(info.etaSeconds, null) : null;
    saveActiveProgress();
    refreshActiveUI();
  }

  // --------------------------------------------------------------- native events
  function onNativeEvent(raw) {
    let ev;
    try {
      ev = typeof raw === 'string' ? JSON.parse(raw) : raw;
    } catch (_) {
      return;
    }
    if (!ev || typeof ev !== 'object') return;

    if (ev.type === 'backend_autostart') {
      applyBackendAutoStartResult(ev);
      return;
    }

    if (ev.type === 'save_queued') {
      const job = getActive(ev.jobId);
      if (!job) return;
      const id = Number(ev.downloadId);
      if (!isFinite(id) || id <= 0) return;
      if (job.phase === 'saving' && job.downloadId === id) return;
      job.downloadId = id;
      job.phase = 'saving';
      job.paused = false;
      job.pausePending = '';
      job.saveStatus = 'queued';
      job.stage = 'Saving to device…';
      job.transient = '';
      job.progress = 0;
      job.downloadedBytes = 0;
      job.speedBps = null;
      job.etaSeconds = null;
      job.totalBytes = job.fileSize || job.totalBytes || null;
      job.pollFailures = 0;
      saveActive();
      refreshActiveUI();
      ensureJobRunning(job.jobId);
      return;
    }

    if (ev.type === 'save_failed') {
      const job = getActive(ev.jobId);
      if (!job) return;
      scheduleSaveRetry(job.jobId, ev.reason || "The system couldn't save the file.");
      return;
    }

    if (ev.type === 'download_complete') {
      const id = Number(ev.downloadId);
      let job = ev.jobId ? getActive(ev.jobId) : null;
      if (!job && isFinite(id)) job = state.active.find((item) => Number(item.downloadId) === id) || null;
      if (!job) return;
      if (ev.success) {
        const entry = finalizeJob(job.jobId, 'saved', {
          fileName: ev.fileName || job.fileName,
          bytes: numberOr(ev.bytes, job.fileSize || 0),
          mimeType: ev.mimeType || job.mimeType,
          downloadId: isFinite(id) && id > 0 ? id : job.downloadId,
        });
        if (entry) toast('Saved to Downloads/VidGrab', 'success', 3000);
      } else {
        recoverFailedSave(job.jobId, ev.reason || "The system couldn't save the file.");
      }
      return;
    }

    if (ev.type === 'download_cancelled') {
      const id = Number(ev.downloadId);
      let job = ev.jobId ? getActive(ev.jobId) : null;
      if (!job && isFinite(id)) job = state.active.find((item) => Number(item.downloadId) === id) || null;
      if (!job) return;
      const entry = finalizeJob(job.jobId, 'cancelled');
      if (entry) toast('Download cancelled', 'info', 2400);
    }
  }

  // ------------------------------------------------------------ pause / resume
  async function requestPauseJob(jobId) {
    const job = getActive(jobId);
    if (!job || job.pausePending || job.cancelRequested || isJobPaused(job)) return;

    if (job.phase === 'backend') {
      if (job.status !== 'downloading') return;
      job.pausePending = 'pause';
      job.stage = 'Pausing…';
      job.speedBps = null;
      job.etaSeconds = null;
      saveActive();
      refreshActiveUI();
      try {
        const snap = await apiRequest('/api/v1/jobs/' + encodeURIComponent(jobId) + '/pause', {
          method: 'POST',
          baseUrl: job.baseUrl,
          apiKey: job.apiKey,
          timeout: 15000,
        });
        const current = getActive(jobId);
        if (!current) return;
        applyJobSnapshot(current, snap);
        if (snap.status === 'paused') {
          current.paused = true;
          current.pausePending = '';
          current.stage = 'Paused';
          current.speedBps = null;
          current.etaSeconds = null;
          toast('Download paused', 'info', 2200);
        } else if (snap.status === 'ready' || snap.status === 'failed' || snap.status === 'cancelled') {
          current.pausePending = '';
        }
        saveActive();
        refreshActiveUI();
        ensureJobRunning(jobId);
      } catch (err) {
        const current = getActive(jobId);
        if (!current) return;
        current.pausePending = '';
        if (err && err.code === 'job_not_pausable') {
          toast('This download is already finishing — it can’t be paused right now.', 'info', 3000);
          try {
            const snap = await apiRequest('/api/v1/jobs/' + encodeURIComponent(jobId), {
              baseUrl: current.baseUrl,
              apiKey: current.apiKey,
              timeout: 12000,
            });
            const fresh = getActive(jobId);
            if (fresh) {
              applyJobSnapshot(fresh, snap);
              if (snap.status === 'paused') fresh.paused = true;
            }
          } catch (_) {}
        } else if (err && err.code === 'job_not_found') {
          if (!tryAdoptNativeDownload(jobId)) {
            failJob(jobId, 'The backend no longer has this download. It may have expired or the server restarted — please try again.');
          }
          return;
        } else if (err && err.code === 'job_cancelling') {
          toast('This download is already being cancelled.', 'info', 2400);
        } else {
          toast((err && err.message) || "Couldn't pause the download. Try again.", 'error', 3600);
        }
        saveActive();
        refreshActiveUI();
      }
      return;
    }

    if (job.phase === 'saving' && job.downloadId != null) {
      if (!native.available || !nativeCan('pauseDownload')) {
        toast('Pausing device saves is only available in the installed Android app.', 'warning', 3200);
        return;
      }
      job.pausePending = 'pause';
      job.stage = 'Pausing…';
      saveActive();
      refreshActiveUI();
      let ok = false;
      try {
        ok = native.call('pauseDownload', Number(job.downloadId));
      } catch (_) {
        ok = false;
      }
      if (!ok) {
        const current = getActive(jobId);
        if (!current) return;
        current.pausePending = '';
        current.stage = isJobPaused(current) ? 'Paused' : 'Saving to device…';
        saveActive();
        refreshActiveUI();
        toast("Couldn't pause this download right now. Try again in a moment.", 'error', 3200);
      }
    }
  }

  async function requestResumeJob(jobId) {
    const job = getActive(jobId);
    if (!job || job.pausePending || job.cancelRequested) return;

    if (job.phase === 'backend') {
      if (!isJobPaused(job)) return;
      job.pausePending = 'resume';
      job.stage = 'Resuming…';
      saveActive();
      refreshActiveUI();
      // Register the foreground watcher now so background continuation keeps
      // running even if the app process is killed mid-request; WatchWorker
      // ignores a stale "paused" snapshot for a short grace period.
      watchBackendJob(job);
      try {
        const snap = await apiRequest('/api/v1/jobs/' + encodeURIComponent(jobId) + '/resume', {
          method: 'POST',
          baseUrl: job.baseUrl,
          apiKey: job.apiKey,
          timeout: 15000,
        });
        const current = getActive(jobId);
        if (!current) return;
        applyJobSnapshot(current, snap);
        current.paused = snap.status === 'paused';
        current.pausePending = '';
        if (!current.paused) watchBackendJob(current);
        saveActive();
        refreshActiveUI();
        ensureJobRunning(jobId);
        if (snap.status === 'queued' || snap.status === 'downloading' || snap.status === 'processing') {
          toast('Download resumed', 'info', 2000);
        }
      } catch (err) {
        const current = getActive(jobId);
        if (!current) return;
        current.pausePending = '';
        if (err && err.code === 'job_not_found') {
          failJob(jobId, 'The server no longer has this paused download. It may have restarted — please start it again.');
          return;
        }
        current.stage = 'Paused';
        saveActive();
        refreshActiveUI();
        toast((err && err.message) || "Couldn't resume the download. Try again.", 'error', 3600);
      }
      return;
    }

    if (job.phase === 'saving' && job.downloadId != null) {
      if (!native.available || !nativeCan('resumeDownload')) {
        toast('Resuming device saves is only available in the installed Android app.', 'warning', 3200);
        return;
      }
      job.pausePending = 'resume';
      job.stage = 'Resuming…';
      saveActive();
      refreshActiveUI();
      let ok = false;
      try {
        ok = native.call('resumeDownload', Number(job.downloadId));
      } catch (_) {
        ok = false;
      }
      if (!ok) {
        const current = getActive(jobId);
        if (!current) return;
        current.pausePending = '';
        current.stage = 'Paused';
        saveActive();
        refreshActiveUI();
        toast("Couldn't resume this download. Tap Resume to try again.", 'error', 3200);
      }
    }
  }

  // ------------------------------------------------------------- cancel & remove
  async function requestCancelJob(jobId) {
    const job = getActive(jobId);
    if (!job) return;
    const onServer = job.phase === 'backend';
    const confirmed = await openModal({
      icon: 'i-x',
      title: 'Cancel this download?',
      bodyHtml: '<p><strong>' + escapeHtml(shortText(job.title || 'This video', 80)) + '</strong> won’t be saved. ' +
        (onServer
          ? 'The partial file on the server will be removed.'
          : 'If it is already saving to your device, the incomplete file will be discarded.') +
        '</p>',
      confirmLabel: 'Cancel download',
      cancelLabel: 'Keep it',
      danger: true,
    });
    if (!confirmed) return;

    const fresh = getActive(jobId);
    if (!fresh) return;

    if (fresh.phase !== 'backend') {
      if (native.available) {
        if (fresh.downloadId != null) {
          native.call('cancelDownload', Number(fresh.downloadId));
        } else {
          native.call('cancelPendingSave', fresh.jobId);
        }
      }
      const entry = finalizeJob(jobId, 'cancelled');
      if (entry) toast('Download cancelled', 'info', 2400);
      return;
    }

    fresh.cancelRequested = true;
    fresh.pausePending = '';
    fresh.stage = 'Cancelling…';
    saveActive();
    refreshActiveUI();
    try {
      const snap = await apiRequest('/api/v1/jobs/' + encodeURIComponent(jobId) + '/cancel', {
        method: 'POST',
        baseUrl: fresh.baseUrl,
        apiKey: fresh.apiKey,
        timeout: 15000,
      });
      const current = getActive(jobId);
      if (!current) return;
      applyJobSnapshot(current, snap);
      if (snap.status === 'cancelled') {
        const entry = finalizeJob(jobId, 'cancelled');
        if (entry) toast('Download cancelled', 'info', 2400);
      } else if (snap.status === 'failed') {
        failJob(jobId, snap.error || 'The download failed.');
      } else if (snap.status === 'ready') {
        current.phase = 'ready';
        saveActive();
        refreshActiveUI();
      } else {
        saveActive();
        refreshActiveUI();
      }
    } catch (err) {
      const current = getActive(jobId);
      if (!current) return;
      if (err && err.code === 'job_not_found') {
        const entry = finalizeJob(jobId, 'cancelled');
        if (entry) toast('Download cancelled', 'info', 2400);
        return;
      }
      current.cancelRequested = false;
      saveActive();
      refreshActiveUI();
      toast((err && err.message) || "Couldn't cancel the download. Try again.", 'error', 4200);
    }
  }

  async function handleClearHistory() {
    if (!state.history.length) return;
    const confirmed = await openModal({
      icon: 'i-trash',
      title: 'Clear history?',
      bodyHtml: '<p>This clears the list in the app only. Files you already saved stay in <strong>Downloads/VidGrab</strong>, and active downloads keep running.</p>',
      confirmLabel: 'Clear history',
      cancelLabel: 'Keep it',
      danger: true,
    });
    if (!confirmed) return;
    state.history = [];
    state.historyFilter = 'all';
    saveHistory();
    renderDownloadsUI();
    toast('History cleared', 'info', 2200);
  }

  function removeHistoryEntry(historyId) {
    const entry = state.history.find((item) => item.id === historyId);
    if (!entry) return;
    state.history = state.history.filter((item) => item.id !== historyId);
    saveHistory();
    renderDownloadsUI();
    toast(entry.status === 'saved' ? 'Removed from history — the file stays in Downloads/VidGrab.' : 'Removed from history.', 'info', 2800);
  }

  // ------------------------------------------------------- downloads rendering
  function buildActiveCard(job) {
    const card = document.createElement('article');
    card.className = 'dl-card';
    card.dataset.jobId = job.jobId;
    card.innerHTML =
      '<div class="dl-head">' +
      '<div class="dl-format-orb" data-role="orb"><svg class="icon"><use href="#i-video" data-role="orb-icon"></use></svg></div>' +
      '<div class="dl-title-wrap">' +
      '<h4 class="dl-title" data-role="title"></h4>' +
      '<p class="dl-meta" data-role="meta"></p>' +
      '</div>' +
      '<div class="dl-head-actions">' +
      '<button class="icon-btn dl-pause" type="button" data-action="toggle-pause" aria-label="Pause download" title="Pause download" hidden>' +
      '<svg class="icon"><use href="#i-pause" data-role="pause-icon"></use></svg></button>' +
      '<button class="icon-btn dl-cancel" type="button" data-action="cancel-job" aria-label="Cancel download" title="Cancel download">' +
      '<svg class="icon"><use href="#i-x"></use></svg></button>' +
      '</div>' +
      '</div>' +
      '<div class="dl-progress">' +
      '<div class="progress-track"><div class="progress-fill" data-role="bar"></div></div>' +
      '<div class="dl-status-row"><span class="dl-stage" data-role="stage"></span><span class="dl-stats" data-role="stats"></span></div>' +
      '</div>' +
      '<p class="dl-note" data-role="note" hidden></p>' +
      '<div class="dl-foot"><span class="dl-file" data-role="file"></span><span class="dl-pct" data-role="pct"></span></div>';
    card._vgParts = {};
    const cachePart = (role) => {
      card._vgParts[role] = card.querySelector('[data-role="' + role + '"]');
      return card._vgParts[role];
    };
    ['orb', 'orb-icon', 'title', 'meta', 'bar', 'stage', 'stats', 'pct', 'note', 'file'].forEach(cachePart);
    card._vgCancel = card.querySelector('[data-action="cancel-job"]');
    card._vgPause = card.querySelector('[data-action="toggle-pause"]');
    card._vgPauseIcon = card.querySelector('[data-role="pause-icon"]');
    return card;
  }

  function updateActiveCard(card, job) {
    const parts = card._vgParts || {};
    const part = (role) => parts[role] || card.querySelector('[data-role="' + role + '"]');
    const isAudio = job.kind === 'audio';
    const orb = part('orb');
    orb.classList.toggle('audio', isAudio);
    orb.classList.toggle('video', !isAudio);
    part('orb-icon').setAttribute('href', isAudio ? '#i-music' : '#i-video');
    const titleEl = part('title');
    const titleText = job.title || 'Untitled video';
    if (titleEl.textContent !== titleText) titleEl.textContent = titleText;
    const metaEl = part('meta');
    const metaText = job.optionSummary || job.formatLabel || '';
    if (metaEl.textContent !== metaText) metaEl.textContent = metaText;

    const paused = isJobPaused(job);
    const pending = job.pausePending || '';
    card.classList.toggle('is-paused', paused || pending === 'resume');

    const bar = part('bar');
    bar.classList.remove('is-processing', 'is-saving', 'is-indeterminate', 'is-paused');
    bar.classList.toggle('is-paused', paused);
    let pct = 0;
    let indeterminate = false;
    let stage = '';
    let stats = '';
    let pctText = '';

    if (job.phase === 'backend') {
      const converting = job.status === 'processing' && job.conversionPercent != null && isFinite(job.conversionPercent);
      if (converting) {
        // Show real FFmpeg conversion progress instead of a static 99%.
        pct = Math.max(0, Math.min(100, numberOr(job.conversionPercent, 0)));
        pctText = Math.floor(pct >= 99.95 ? 100 : pct) + '%';
        bar.classList.add('is-processing');
      } else {
        pct = Math.max(0, Math.min(100, numberOr(job.progress, 0)));
        if (job.status === 'processing') bar.classList.add('is-processing');
        if (job.status === 'queued' && pct <= 0) {
          indeterminate = true;
          pctText = 'Queued';
        } else if (pct > 0) {
          pctText = Math.floor(pct >= 99.95 ? 100 : pct) + '%';
        }
      }
      const rawStage = job.stage || (job.status === 'queued' ? 'Queued' : 'Starting download…');
      if (pending === 'pause') stage = 'Pausing…';
      else if (pending === 'resume') stage = 'Resuming…';
      else if (paused) stage = 'Paused';
      else stage = job.cancelRequested && job.status === 'downloading' && !/cancel/i.test(rawStage) ? 'Cancelling…' : rawStage;
      if (converting && !paused && pending !== 'pause') {
        if (pctText && !/\d+%/.test(stage)) stage = stage + ' ' + pctText;
        const convSpeed = numberOr(job.conversionSpeed, 0);
        if (convSpeed > 0) {
          stats = (convSpeed >= 10 ? convSpeed.toFixed(0) : convSpeed.toFixed(1)) + 'x';
        }
      } else if (job.status === 'downloading' || paused) {
        const bits = [];
        if (!paused && numberOr(job.speedBps, 0) > 0) bits.push(formatBytes(job.speedBps) + '/s');
        if (!paused && job.etaSeconds != null && numberOr(job.etaSeconds, -1) >= 0) bits.push(formatEta(job.etaSeconds));
        if (!bits.length && numberOr(job.totalBytes, 0) > 0) {
          bits.push(formatBytes(job.downloadedBytes) + ' / ' + formatBytes(job.totalBytes));
        }
        stats = bits.filter(Boolean).join(' · ');
      }
    } else if (job.phase === 'ready') {
      pct = 100;
      pctText = '100%';
      stage = 'Ready to save';
    } else if (job.phase === 'saving_pending') {
      indeterminate = true;
      stage = 'Waiting for storage permission…';
    } else {
      if (!paused) bar.classList.add('is-saving');
      const total = numberOr(job.totalBytes || job.fileSize, 0);
      const got = Math.max(0, numberOr(job.downloadedBytes, 0));
      if (total > 0) {
        pct = Math.max(0, Math.min(99.5, (got / total) * 100));
        pctText = Math.floor(pct) + '%';
      } else {
        indeterminate = true;
      }
      if (!paused && !job.retrying && job.phase === 'saving') {
        const bits = [];
        if (numberOr(job.speedBps, 0) > 0) bits.push(formatBytes(job.speedBps) + '/s');
        if (job.etaSeconds != null && numberOr(job.etaSeconds, -1) >= 0) bits.push(formatEta(job.etaSeconds));
        if (bits.length) stats = bits.join(' · ');
      }
      if (!stats && total > 0) stats = formatBytes(got) + ' / ' + formatBytes(total);
      else if (!stats && got > 0) stats = formatBytes(got);
      if (pending === 'pause') stage = 'Pausing…';
      else if (pending === 'resume') stage = 'Resuming…';
      else if (paused) stage = 'Paused';
      else stage = job.stage || 'Saving to device…';
    }

    if (indeterminate) {
      bar.classList.add('is-indeterminate');
      bar.style.width = '';
    } else {
      bar.style.width = String(Math.max(0, Math.min(100, pct))) + '%';
    }
    const stageEl = part('stage');
    if (stageEl.textContent !== stage) stageEl.textContent = stage;
    const statsEl = part('stats');
    if (statsEl.textContent !== stats) statsEl.textContent = stats;
    const pctEl = part('pct');
    if (pctEl.textContent !== pctText) pctEl.textContent = pctText;

    const note = part('note');
    if (job.transient) {
      if (note.hidden) note.hidden = false;
      if (note.textContent !== job.transient) note.textContent = job.transient;
    } else {
      if (!note.hidden) note.hidden = true;
      if (note.textContent) note.textContent = '';
    }
    const fileEl = part('file');
    const fileText = job.fileName || 'Starting download…';
    if (fileEl.textContent !== fileText) fileEl.textContent = fileText;

    const cancelBtn = card._vgCancel || card.querySelector('[data-action="cancel-job"]');
    const cancelling = !!job.cancelRequested && job.phase === 'backend';
    if (cancelBtn) {
      cancelBtn.disabled = cancelling;
      cancelBtn.setAttribute('aria-label', cancelling ? 'Cancelling download' : 'Cancel download');
    }

    const pauseBtn = card._vgPause || card.querySelector('[data-action="toggle-pause"]');
    if (pauseBtn) {
      const show = showPauseControl(job);
      pauseBtn.hidden = !show;
      const pauseIcon = card._vgPauseIcon || pauseBtn.querySelector('[data-role="pause-icon"]');
      const busy = pending === 'pause' || pending === 'resume';
      let icon = '#i-pause';
      let label = 'Pause download';
      if (pending === 'pause') {
        icon = '#i-pause';
        label = 'Pausing download…';
      } else if (pending === 'resume') {
        icon = '#i-play';
        label = 'Resuming download…';
      } else if (paused) {
        icon = '#i-play';
        label = 'Resume download';
      }
      if (pauseIcon) pauseIcon.setAttribute('href', icon);
      pauseBtn.disabled = busy || (!paused && !canPauseJob(job));
      pauseBtn.setAttribute('aria-label', label);
      pauseBtn.title = label;
    }
  }

  function activeCardSignature(job) {
    return [
      job.phase, job.status, job.stage, job.progress, job.conversionPercent, job.conversionSpeed,
      job.speedBps, job.etaSeconds, job.downloadedBytes, job.totalBytes, job.fileSize,
      job.paused ? 1 : 0, job.pausePending || '', job.cancelRequested ? 1 : 0, job.transient || '',
      job.retrying ? 1 : 0, job.saveStatus || '', job.fileName || '', job.title || '',
      job.optionSummary || '', job.formatLabel || '', job.kind || '',
    ].join('\u0001');
  }

  function syncActiveList() {
    const list = els.activeList;
    state.active.forEach((job, index) => {
      let card = null;
      for (let i = 0; i < list.children.length; i++) {
        if (list.children[i].dataset.jobId === job.jobId) {
          card = list.children[i];
          break;
        }
      }
      if (!card) {
        card = buildActiveCard(job);
        card._vgSignature = '';
      }
      const atIndex = list.children[index] || null;
      if (atIndex !== card) list.insertBefore(card, atIndex);
      const signature = activeCardSignature(job);
      if (card._vgSignature !== signature) {
        card._vgSignature = signature;
        updateActiveCard(card, job);
      }
    });
    Array.prototype.slice.call(list.children).forEach((card) => {
      if (!state.active.some((job) => job.jobId === card.dataset.jobId)) card.remove();
    });
  }

  function historyCardHtml(entry) {
    const isSaved = entry.status === 'saved';
    let chip;
    if (entry.status === 'saved') {
      chip = '<span class="status-chip success"><svg class="icon"><use href="#i-check"></use></svg>Saved</span>';
    } else if (entry.status === 'cancelled') {
      chip = '<span class="status-chip neutral">Cancelled</span>';
    } else {
      chip = '<span class="status-chip danger"><svg class="icon"><use href="#i-alert"></use></svg>Failed</span>';
    }
    const metaParts = [];
    if (entry.optionSummary) metaParts.push(entry.optionSummary);
    if (isSaved && numberOr(entry.fileSize, 0) > 0) metaParts.push(formatBytes(entry.fileSize));
    const when = formatWhen(entry.completedAt);
    if (when) metaParts.push(when);

    const canOpen = native.available && entry.downloadId != null;
    const actions = [];
    if (isSaved && canOpen) {
      actions.push('<button class="btn btn-ghost btn-sm" type="button" data-action="open" data-history-id="' + escapeHtml(entry.id) + '"><svg class="icon"><use href="#i-external"></use></svg><span>Open</span></button>');
      actions.push('<button class="btn btn-ghost btn-sm" type="button" data-action="share" data-history-id="' + escapeHtml(entry.id) + '"><svg class="icon"><use href="#i-share"></use></svg><span>Share</span></button>');
    }
    actions.push('<button class="icon-btn" type="button" data-action="remove" data-history-id="' + escapeHtml(entry.id) + '" aria-label="Remove from history" title="Remove from history"><svg class="icon"><use href="#i-trash"></use></svg></button>');

    return (
      '<article class="dl-card" data-history-id="' + escapeHtml(entry.id) + '">' +
      '<div class="dl-head">' +
      '<div class="dl-format-orb ' + (entry.kind === 'audio' ? 'audio' : 'video') + '"><svg class="icon"><use href="#' + (entry.kind === 'audio' ? 'i-music' : 'i-video') + '"></use></svg></div>' +
      '<div class="dl-title-wrap">' +
      '<h4 class="dl-title">' + escapeHtml(entry.title || 'Untitled video') + '</h4>' +
      '<p class="dl-meta">' + escapeHtml(metaParts.join(' · ')) + '</p>' +
      '</div>' + chip +
      '</div>' +
      (!isSaved && entry.error ? '<p class="dl-error">' + escapeHtml(entry.error) + '</p>' : '') +
      (isSaved && entry.fileName ? '<p class="dl-file" style="margin:10px 0 0">' + escapeHtml(entry.fileName) + '</p>' : '') +
      '<div class="dl-actions">' + actions.join('') + '</div>' +
      '</article>'
    );
  }

  function historyFilterCounts() {
    const counts = { all: state.history.length, saved: 0, failed: 0, cancelled: 0 };
    state.history.forEach((item) => {
      if (item.status === 'saved') counts.saved += 1;
      else if (item.status === 'cancelled') counts.cancelled += 1;
      else counts.failed += 1;
    });
    return counts;
  }

  function syncHistoryFilters() {
    if (!els.historyFilters) return;
    const counts = historyFilterCounts();
    $$('[data-history-filter]', els.historyFilters).forEach((btn) => {
      const key = btn.dataset.historyFilter;
      const active = key === state.historyFilter;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      const count = btn.querySelector('.filter-count');
      if (count) count.textContent = String(counts[key] || 0);
    });
    els.historyFilters.hidden = state.history.length === 0;
  }

  function renderHistory() {
    syncHistoryFilters();
    if (!state.history.length) {
      els.historyList.innerHTML = '';
      return;
    }
    const filter = state.historyFilter;
    const entries = state.history.filter((item) => {
      if (filter === 'saved') return item.status === 'saved';
      if (filter === 'failed') return item.status !== 'saved' && item.status !== 'cancelled';
      if (filter === 'cancelled') return item.status === 'cancelled';
      return true;
    });
    if (!entries.length) {
      const labels = { saved: 'saved', failed: 'failed', cancelled: 'cancelled' };
      els.historyList.innerHTML = '<p class="history-empty">No ' + (labels[filter] || '') + ' downloads yet.</p>';
      return;
    }
    els.historyList.innerHTML = entries.map(historyCardHtml).join('');
  }

  let downloadsMetaSignature = '';

  function updateDownloadsMeta() {
    const activeCount = state.active.length;
    const savedEntries = state.history.filter((item) => item.status === 'saved');
    const savedCount = savedEntries.length;
    const totalBytes = savedEntries.reduce((sum, item) => sum + Math.max(0, numberOr(item.fileSize, 0)), 0);
    const signature = activeCount + '|' + savedCount + '|' + totalBytes + '|' + state.history.length;
    if (signature === downloadsMetaSignature) return;
    downloadsMetaSignature = signature;
    const parts = [];
    if (activeCount > 0) parts.push(activeCount + ' in progress');
    if (savedCount > 0) parts.push(savedCount + ' saved');
    els.downloadsSub.textContent = parts.length ? parts.join(' · ') : 'Track progress and open your saved files.';
    els.activeCountPill.textContent = String(activeCount);
    els.activeSection.hidden = activeCount === 0;
    els.historySection.hidden = state.history.length === 0;
    els.downloadsEmpty.hidden = activeCount > 0 || state.history.length > 0;
    els.navBadge.hidden = activeCount === 0;
    els.navBadge.textContent = activeCount > 99 ? '99+' : String(activeCount);

    if (els.downloadStats) {
      if (els.statActive) els.statActive.textContent = String(activeCount);
      if (els.statSaved) els.statSaved.textContent = String(savedCount);
      if (els.statSize) els.statSize.textContent = totalBytes > 0 ? formatBytes(totalBytes) : '0 B';
      els.downloadStats.hidden = activeCount === 0 && state.history.length === 0;
    }
  }

  // Polling can update several jobs at once; coalesce DOM writes to at most
  // one pass per animation frame and skip entirely while backgrounded.
  let activeUiQueued = false;

  /** Lightweight refresh used while polling: active cards + counts only. */
  function refreshActiveUI() {
    if (isAppHidden()) return;
    if (activeUiQueued) return;
    const flush = () => {
      activeUiQueued = false;
      if (isAppHidden()) return;
      syncActiveList();
      updateDownloadsMeta();
    };
    if (typeof window.requestAnimationFrame === 'function') {
      activeUiQueued = true;
      window.requestAnimationFrame(flush);
    } else {
      flush();
    }
  }

  /** Full refresh after adding/removing active jobs or changing history. */
  function renderDownloadsUI() {
    syncActiveList();
    renderHistory();
    updateDownloadsMeta();
  }

  function onAppVisible() {
    refreshActiveUI();
    if (state.analysis) {
      tickExpiry();
      syncExpiryTicker();
    }
    if (state.analyzing) tickLoading();
    wakeBackendRetries();
    if (state.backendAutoStart && state.backendAutoStart.active) {
      updateHealthPillFromState();
    } else if (!state.health || state.healthError || (Date.now() - state.lastHealthAt) > 20000) {
      checkHealth({ force: true, allowPermission: false, silent: true });
    }
    state.active.slice().forEach((job) => {
      if (job.phase === 'backend' && !isJobPaused(job) && !job.pausePending) watchBackendJob(job);
    });
    state.active.slice().forEach((job) => ensureJobRunning(job.jobId));
    state.active.slice().forEach((job) => {
      if ((job.phase === 'saving' || job.phase === 'saving_pending') && job.downloadId != null) {
        pollSaving(job);
      }
    });
  }

  // ------------------------------------------------------------ settings screen
  function syncPrefsUI() {
    if (els.prefFormatGroup) {
      $$('[data-pref-format]', els.prefFormatGroup).forEach((btn) => {
        const active = btn.dataset.prefFormat === state.settings.preferredFormat;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-checked', active ? 'true' : 'false');
      });
    }
    if (els.autoAnalyzeToggle) els.autoAnalyzeToggle.setAttribute('aria-checked', state.settings.autoAnalyze ? 'true' : 'false');
    if (els.preferBestToggle) els.preferBestToggle.setAttribute('aria-checked', state.settings.preferBest ? 'true' : 'false');
  }

  async function handleResetSettings() {
    const confirmed = await openModal({
      icon: 'i-refresh',
      title: 'Reset settings?',
      bodyHtml: '<p>Appearance, preferred format, auto-fetch and quality preferences go back to defaults. Your history, saved files and active downloads stay as they are.</p>',
      confirmLabel: 'Reset',
      cancelLabel: 'Keep settings',
      danger: true,
    });
    if (!confirmed) return;
    state.settings = {
      backendUrl: defaultBackendUrl(),
      apiKey: '',
      theme: 'dark',
      preferredFormat: 'auto',
      autoAnalyze: true,
      preferBest: false,
    };
    persistSettings();
    syncBackendUrlToNative();
    applyTheme();
    syncPrefsUI();
    stopBackendAutoStartRetry();
    state.backendAutoStart.active = false;
    state.backendAutoStart.status = '';
    hideAnalyzeError();
    toast('Settings reset', 'success', 2200);
    state.health = null;
    state.healthError = null;
    checkHealth();
    loadSites();
  }

  function openFolderNative() {
    if (!native.available) {
      toast('Opening the downloads folder is only available in the Android app.', 'info', 2800);
      return;
    }
    native.call('openDownloadsFolder');
  }

  function openAppSettingsNative() {
    if (!native.available) {
      toast('App permissions are only available in the Android app.', 'info', 2800);
      return;
    }
    native.call('openAppSettings');
  }

  function openDeveloperUrl(url) {
    const value = String(url || '').trim();
    if (!value) return;
    if (native.available && nativeCan('openUrl')) {
      native.call('openUrl', value);
      return;
    }
    try {
      if (/^https?:\/\//i.test(value)) window.open(value, '_blank', 'noopener');
      else window.location.href = value;
    } catch (_) {
      toast('Could not open this contact link.', 'warning', 2600);
    }
  }

  function updateAboutInfo() {
    if (els.aboutVersion) {
      const version = appInfo.version || '1.4.26';
      els.aboutVersion.textContent = 'Version ' + version + (native.available ? '' : ' · web preview');
    }
  }

  // ----------------------------------------------------------------- tab switch
  let tabEnterTimer = null;
  let tabEnterView = null;
  let tabEnteredOnce = false;

  function endTabEnter() {
    if (tabEnterTimer) {
      clearTimeout(tabEnterTimer);
      tabEnterTimer = null;
    }
    if (tabEnterView) {
      tabEnterView.classList.remove('is-tab-entering');
      tabEnterView.removeEventListener('animationend', onTabEnterEnd);
      tabEnterView = null;
    }
  }

  function onTabEnterEnd(event) {
    if (!tabEnterView || event.target !== tabEnterView) return;
    endTabEnter();
  }

  function switchTab(tab) {
    if (['home', 'downloads', 'settings'].indexOf(tab) === -1) tab = 'home';
    const previous = state.tab;
    const first = !tabEnteredOnce;
    const changed = previous !== tab;
    tabEnteredOnce = true;
    state.tab = tab;
    const views = {
      home: els.viewHome,
      downloads: els.viewDownloads,
      settings: els.viewSettings,
    };
    endTabEnter();
    els.viewHome.hidden = tab !== 'home';
    els.viewDownloads.hidden = tab !== 'downloads';
    els.viewSettings.hidden = tab !== 'settings';
    els.navButtons.forEach((btn) => {
      const active = btn.dataset.tab === tab;
      btn.classList.toggle('is-active', active);
      if (active) btn.setAttribute('aria-current', 'page');
      else btn.removeAttribute('aria-current');
    });
    const activeView = views[tab];
    if (activeView && (first || changed) && !prefersReducedMotion()) {
      tabEnterView = activeView;
      activeView.classList.add('is-tab-entering');
      activeView.addEventListener('animationend', onTabEnterEnd);
      // Fallback only in case animationend never fires.
      tabEnterTimer = setTimeout(endTabEnter, 450);
    }
    try { window.scrollTo({ top: 0, behavior: 'auto' }); } catch (_) {}
  }

  // ------------------------------------------------------------ global handlers
  function handleBack() {
    try {
      if (!els.modalRoot.hidden) {
        closeModal(false);
        return true;
      }
      if (state.tab !== 'home') {
        switchTab('home');
        return true;
      }
      if (state.analyzing) {
        abortAnalyze();
        return true;
      }
      if (state.analysis || state.analysisError || !els.resultSection.hidden) {
        clearAnalysis();
        return true;
      }
      return false;
    } catch (_) {
      return false;
    }
  }

  function handleShareText(text) {
    try {
      switchTab('home');
      const raw = String(text == null ? '' : text);
      const url = extractUrlFromText(raw) || (normalizeVideoUrl(raw.trim()) ? raw.trim() : '');
      if (!url) {
        toast('No video link found in the shared text.', 'warning', 2800);
        return;
      }
      els.urlInput.value = url;
      onUrlInputChanged();
      if (state.settings.autoAnalyze === false) {
        toast('Link ready — tap Fetch formats when you want the options.', 'info', 2600);
        return;
      }
      handleAnalyze();
    } catch (_) {}
  }

  // ------------------------------------------------------------------ elements
  function cacheElements() {
    els = {
      healthPill: $('#healthPill'),
      healthText: $('#healthText'),
      viewHome: $('#view-home'),
      viewDownloads: $('#view-downloads'),
      viewSettings: $('#view-settings'),
      urlInput: $('#urlInput'),
      urlShell: $('#urlInput').closest('.input-shell'),
      clearUrlBtn: $('#clearUrlBtn'),
      pasteBtn: $('#pasteBtn'),
      analyzeBtn: $('#analyzeBtn'),
      analyzeBtnText: $('#analyzeBtnText'),
      platformRow: $('#platformRow'),
      analyzeError: $('#analyzeError'),
      analyzeErrorTitle: $('#analyzeErrorTitle'),
      analyzeErrorMessage: $('#analyzeErrorMessage'),
      analyzeErrorAction: $('#analyzeErrorAction'),
      analyzeErrorActionText: $('#analyzeErrorActionText'),
      analyzeLoading: $('#analyzeLoading'),
      analyzeLoadingTitle: $('#analyzeLoadingTitle'),
      analyzeLoadingText: $('#analyzeLoadingText'),
      analyzeElapsed: $('#analyzeElapsed'),
      analyzeCancelBtn: $('#analyzeCancelBtn'),
      recentSection: $('#recentSection'),
      recentChips: $('#recentChips'),
      clearRecentBtn: $('#clearRecentBtn'),
      resultSection: $('#resultSection'),
      resCachedBadge: $('#resCachedBadge'),
      resHighlights: $('#resHighlights'),
      resCopyLinkBtn: $('#resCopyLinkBtn'),
      resOpenLinkBtn: $('#resOpenLinkBtn'),
      resShareLinkBtn: $('#resShareLinkBtn'),
      resDescToggle: $('#resDescToggle'),
      resDescToggleText: $('#resDescToggleText'),
      resDesc: $('#resDesc'),
      quickPicks: $('#quickPicks'),
      resThumb: $('#resThumb'),
      resThumbFallback: $('#resThumbFallback'),
      resPlatform: $('#resPlatform'),
      resDuration: $('#resDuration'),
      resTitle: $('#resTitle'),
      resUploaderWrap: $('#resUploaderWrap'),
      resUploader: $('#resUploader'),
      resViewsWrap: $('#resViewsWrap'),
      resViews: $('#resViews'),
      resDateWrap: $('#resDateWrap'),
      resDate: $('#resDate'),
      resFfmpegNote: $('#resFfmpegNote'),
      formatTabs: $('#formatTabs'),
      formatDesc: $('#formatDesc'),
      formatCountPill: $('#formatCountPill'),
      optionList: $('#optionList'),
      expiryNote: $('#expiryNote'),
      expiryText: $('#expiryText'),
      downloadsSub: $('#downloadsSub'),
      openFolderBtn: $('#openFolderBtn'),
      activeSection: $('#activeSection'),
      activeCountPill: $('#activeCountPill'),
      activeList: $('#activeList'),
      historySection: $('#historySection'),
      historyFilters: $('#historyFilters'),
      historyList: $('#historyList'),
      downloadStats: $('#downloadStats'),
      statActive: $('#statActive'),
      statSaved: $('#statSaved'),
      statSize: $('#statSize'),
      clearHistoryBtn: $('#clearHistoryBtn'),
      downloadsEmpty: $('#downloadsEmpty'),
      prefFormatGroup: $('#prefFormatGroup'),
      autoAnalyzeToggle: $('#autoAnalyzeToggle'),
      preferBestToggle: $('#preferBestToggle'),
      themeSegment: $('#themeSegment'),
      openDownloadsFolderBtn: $('#openDownloadsFolderBtn'),
      openAppSettingsBtn: $('#openAppSettingsBtn'),
      resetSettingsBtn: $('#resetSettingsBtn'),
      aboutVersion: $('#aboutVersion'),
      aboutText: $('#aboutText'),
      aboutServerStatus: $('#aboutServerStatus'),
      navBadge: $('#navBadge'),
      navButtons: $$('.nav-btn'),
      toastHost: $('#toastHost'),
      modalRoot: $('#modalRoot'),
      modalBackdrop: $('.modal-backdrop'),
      modalIcon: $('#modalIcon'),
      modalTitle: $('#modalTitle'),
      modalBody: $('#modalBody'),
      modalCancel: $('#modalCancel'),
      modalConfirm: $('#modalConfirm'),
    };
  }

  // -------------------------------------------------------------------- events
  function bindEvents() {
    // --- native callbacks
    window.VidGrabOnNativeEvent = function (payload) {
      onNativeEvent(payload);
    };
    window.VidGrabOnShare = function (text) {
      handleShareText(text);
    };
    window.VidGrabHandleBack = function () {
      return handleBack();
    };
    window.VidGrabOnAppResume = function () {
      onAppVisible();
    };
    window.VidGrabOnSplashHidden = function () {
      startDeferredStartup();
    };

    // --- top bar
    els.healthPill.addEventListener('click', () => checkHealth({ notify: true, force: true, allowPermission: true }));

    // --- bottom nav + data-goto buttons
    els.navButtons.forEach((btn) => btn.addEventListener('click', () => switchTab(btn.dataset.tab)));
    document.addEventListener('click', (event) => {
      const go = event.target.closest ? event.target.closest('[data-goto]') : null;
      if (go) switchTab(go.dataset.goto);
    });

    // --- analyzer card
    els.urlInput.addEventListener('input', onUrlInputChanged);
    els.urlInput.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        handleAnalyze();
      }
    });
    els.clearUrlBtn.addEventListener('click', () => {
      els.urlInput.value = '';
      onUrlInputChanged();
      hideAnalyzeError();
      try { els.urlInput.focus(); } catch (_) {}
    });
    els.pasteBtn.addEventListener('click', handlePaste);
    els.analyzeBtn.addEventListener('click', handleAnalyze);
    if (els.analyzeCancelBtn) els.analyzeCancelBtn.addEventListener('click', abortAnalyze);
    if (els.recentChips) {
      els.recentChips.addEventListener('click', (event) => {
        const chip = event.target.closest ? event.target.closest('[data-recent-index]') : null;
        if (!chip) return;
        const item = state.recent[Number(chip.dataset.recentIndex)];
        if (!item) return;
        els.urlInput.value = item.url;
        onUrlInputChanged();
        handleAnalyze();
      });
    }
    if (els.clearRecentBtn) {
      els.clearRecentBtn.addEventListener('click', () => {
        clearRecentLinks();
        toast('Recent links cleared', 'info', 2000);
      });
    }
    els.analyzeErrorAction.addEventListener('click', () => {
      handleAnalyze();
    });

    // --- result selection
    els.formatTabs.addEventListener('click', (event) => {
      const tab = event.target.closest ? event.target.closest('[data-format-id]') : null;
      if (tab) selectFormat(tab.dataset.formatId);
    });
    els.optionList.addEventListener('click', (event) => {
      const downloadBtn = event.target.closest ? event.target.closest('[data-download-option]') : null;
      if (downloadBtn) {
        if (state.analyzing || state.startingDownload) return;
        selectOption(downloadBtn.dataset.downloadOption);
        handleDownloadClick();
        return;
      }
      const option = event.target.closest ? event.target.closest('[data-option-id]') : null;
      if (option) selectOption(option.dataset.optionId);
    });
    els.optionList.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      const target = event.target;
      if (!target || !target.closest || target.closest('button')) return;
      const option = target.closest('[data-option-id]');
      if (!option) return;
      event.preventDefault();
      selectOption(option.dataset.optionId);
    });
    if (els.quickPicks) {
      els.quickPicks.addEventListener('click', (event) => {
        const pick = event.target.closest ? event.target.closest('[data-quick-pick]') : null;
        if (pick) applyQuickPick(pick.dataset.quickPick);
      });
    }
    if (els.resDescToggle) {
      els.resDescToggle.addEventListener('click', () => {
        state.descOpen = !state.descOpen;
        renderResultExtras(state.analysis || {});
      });
    }
    const resultLink = () => {
      const data = state.analysis;
      if (data && typeof data.webpage_url === 'string' && /^https?:\/\//i.test(data.webpage_url)) return data.webpage_url;
      return state.lastAnalyzedUrl || normalizeVideoUrl(els.urlInput.value) || '';
    };
    const copyResultLink = (message) => {
      const link = resultLink();
      if (!link) {
        toast('No link to copy yet.', 'warning', 2200);
        return;
      }
      const done = () => toast(message || 'Link copied', 'success', 2000);
      if (native.available) {
        native.call('copyText', 'Video link', link);
        done();
      } else if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        navigator.clipboard.writeText(link).then(done, () => toast("Couldn't copy the link.", 'error', 2400));
      } else {
        toast('Copy this link: ' + link, 'info', 3400);
      }
    };
    if (els.resCopyLinkBtn) els.resCopyLinkBtn.addEventListener('click', () => copyResultLink('Link copied'));
    if (els.resOpenLinkBtn) {
      els.resOpenLinkBtn.addEventListener('click', () => {
        const link = resultLink();
        if (!link) return;
        if (native.available) {
          native.call('openUrl', link);
        } else {
          try { window.open(link, '_blank', 'noopener'); } catch (_) {}
        }
      });
    }
    if (els.resShareLinkBtn) {
      els.resShareLinkBtn.addEventListener('click', () => {
        const link = resultLink();
        if (!link) return;
        if (navigator.share && typeof navigator.share === 'function') {
          try {
            navigator.share({ title: (state.analysis && state.analysis.title) || 'Video link', url: link }).catch(() => {});
          } catch (_) {
            copyResultLink('Link copied — paste it to share');
          }
        } else {
          copyResultLink('Link copied — paste it to share');
        }
      });
    }

    // --- active downloads
    els.activeList.addEventListener('click', (event) => {
      const btn = event.target.closest ? event.target.closest('[data-action]') : null;
      if (!btn) return;
      const card = btn.closest('[data-job-id]');
      if (!card) return;
      const action = btn.dataset.action;
      if (action === 'cancel-job') {
        requestCancelJob(card.dataset.jobId);
      } else if (action === 'toggle-pause') {
        const job = getActive(card.dataset.jobId);
        if (!job || job.pausePending) return;
        if (isJobPaused(job)) requestResumeJob(job.jobId);
        else requestPauseJob(job.jobId);
      }
    });
    els.openFolderBtn.addEventListener('click', openFolderNative);

    // --- history
    els.historyList.addEventListener('click', (event) => {
      const btn = event.target.closest ? event.target.closest('[data-action]') : null;
      if (!btn) return;
      const entry = state.history.find((item) => item.id === btn.dataset.historyId);
      if (!entry) return;
      const action = btn.dataset.action;
      if (action === 'remove') {
        removeHistoryEntry(entry.id);
      } else if (action === 'open') {
        const ok = native.call('openDownload', Number(entry.downloadId));
        if (ok === false) toast("Couldn't open the file. It may have been moved or deleted.", 'warning', 3000);
      } else if (action === 'share') {
        const ok = native.call('shareDownload', Number(entry.downloadId), entry.fileName || '', entry.mimeType || '');
        if (ok === false) toast("Couldn't share the file. It may have been moved or deleted.", 'warning', 3000);
      }
    });
    els.clearHistoryBtn.addEventListener('click', handleClearHistory);
    if (els.historyFilters) {
      els.historyFilters.addEventListener('click', (event) => {
        const btn = event.target.closest ? event.target.closest('[data-history-filter]') : null;
        if (!btn) return;
        const value = btn.dataset.historyFilter;
        if (['all', 'saved', 'failed', 'cancelled'].indexOf(value) === -1) return;
        state.historyFilter = value;
        renderHistory();
      });
    }

    // --- settings
    els.themeSegment.addEventListener('click', (event) => {
      const btn = event.target.closest ? event.target.closest('button[data-theme]') : null;
      if (!btn) return;
      const theme = btn.dataset.theme;
      if (THEMES.indexOf(theme) === -1) return;
      state.settings.theme = theme;
      persistSettings();
      applyTheme();
    });
    els.openDownloadsFolderBtn.addEventListener('click', openFolderNative);
    els.openAppSettingsBtn.addEventListener('click', openAppSettingsNative);
    els.resetSettingsBtn.addEventListener('click', handleResetSettings);
    $$('[data-developer-url]').forEach((btn) => {
      btn.addEventListener('click', () => openDeveloperUrl(btn.dataset.developerUrl));
    });
    if (els.prefFormatGroup) {
      els.prefFormatGroup.addEventListener('click', (event) => {
        const btn = event.target.closest ? event.target.closest('[data-pref-format]') : null;
        if (!btn) return;
        const value = btn.dataset.prefFormat;
        if (PREF_FORMATS.indexOf(value) === -1) return;
        state.settings.preferredFormat = value;
        persistSettings();
        syncPrefsUI();
        toast(value === 'auto' ? 'Preferred format: Auto' : 'Preferred format: ' + value.toUpperCase(), 'info', 1800);
      });
    }
    if (els.autoAnalyzeToggle) {
      els.autoAnalyzeToggle.addEventListener('click', () => {
        state.settings.autoAnalyze = !state.settings.autoAnalyze;
        persistSettings();
        syncPrefsUI();
        toast(state.settings.autoAnalyze ? 'Auto-fetch enabled' : 'Auto-fetch off — links wait for you to tap Fetch formats.', 'info', 2400);
      });
    }
    if (els.preferBestToggle) {
      els.preferBestToggle.addEventListener('click', () => {
        state.settings.preferBest = !state.settings.preferBest;
        persistSettings();
        syncPrefsUI();
        toast(state.settings.preferBest ? 'Best quality will be preselected' : 'Default quality will be preselected', 'info', 2400);
      });
    }

    // --- modal
    els.modalConfirm.addEventListener('click', () => closeModal(true));
    els.modalCancel.addEventListener('click', () => closeModal(false));
    els.modalBackdrop.addEventListener('click', () => {
      if (state.modal && !state.modal.hideCancel) closeModal(false);
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !els.modalRoot.hidden) closeModal(false);
    });

    // --- lifecycle
    if (darkMql) {
      const onSchemeChange = () => {
        if (state.settings.theme === 'system') applyTheme();
      };
      if (typeof darkMql.addEventListener === 'function') darkMql.addEventListener('change', onSchemeChange);
      else if (typeof darkMql.addListener === 'function') darkMql.addListener(onSchemeChange);
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        syncExpiryTicker();
        return;
      }
      onAppVisible();
    });
    window.addEventListener('offline', () => {
      let changed = false;
      state.active.forEach((job) => {
        if (job.phase === 'backend' && job.status === 'downloading' && !isJobPaused(job)) {
          job.retrying = true;
          job.transient = 'Internet connection lost — VidGrab will continue automatically from saved progress when it returns.';
          changed = true;
        }
      });
      if (changed) {
        saveActive();
        refreshActiveUI();
      }
    });
    window.addEventListener('online', () => {
      if (!state.health) checkHealth();
      wakeBackendRetries();
    });
  }

  // ---------------------------------------------------------------------- init
  let initDeferredStarted = false;

  function init() {
    cacheElements();
    readAppInfo();
    loadSettings();
    syncBackendUrlToNative();
    loadActive();
    loadHistory();
    loadRecent();
    applyTheme();
    syncPrefsUI();
    bindEvents();
    renderPlatforms();
    renderRecent();
    updateAboutInfo();
    renderDownloadsUI();
    updateHealthDerivedUI();
    switchTab('home');

    // Let the first Home frame paint and hand off from the native splash
    // before starting network probes and background job reconciliation. On
    // Android the native layer calls VidGrabOnSplashHidden once its splash
    // fade has completely finished so backend/network work never competes
    // with the reveal animation; the timer is only a safety net.
    notifyNativeUiReady();
    if (nativeCan('notifyUiReady')) {
      setTimeout(startDeferredStartup, 1400);
    } else {
      setTimeout(startDeferredStartup, 40);
    }
  }

  function startDeferredStartup() {
    if (initDeferredStarted) return;
    initDeferredStarted = true;

    checkHealth();
    syncAutoStartStatusFromNative();
    loadSites();
    syncExpiryTicker();

    // Resume anything that was still in flight when the app was last closed.
    state.active.slice().forEach((job) => {
      if (job.phase === 'backend' && !isJobPaused(job) && !job.pausePending) watchBackendJob(job);
    });
    state.active.slice().forEach((job) => ensureJobRunning(job.jobId));

    if (!store.get(STORAGE.onboarded, false)) {
      setTimeout(showWelcome, 420);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
