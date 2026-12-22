/*! Stash 卡片 · 悬停动态预览 | 由 webclient-jscss/src/stash-card-preview 构建，勿手改本文件 | stash-card-preview.js */
(() => {
  // src/stash-card-preview/env.js
  var global = window;
  var doc = global.document;

  // src/stash-card-preview/10-constants.js
  var BUILD = "cp8";
  var STYLE_ID = "stashCardPreviewStyle";
  var STORE_KEY = "stashtool.cardPreview";
  var ITEM_RE = /\/items\/(scene-[^/?#"'\s)]+)\/images\//i;
  var DEFAULTS = {
    // mp4 | webp | auto（auto = 先放 mp4，出错再退 webp）；服务端开关优先
    mode: "mp4",
    enabled: true,
    // 预览是否出声：鼠标悬停与触屏点按同一个开关（mp4 才有音轨）。
    // 服务端 CARD_PREVIEW_SOUND（「公共模式 → 卡片预览 → 出声」）优先级更高。
    sound: true,
    // 鼠标停多久再开始拉预览：0 = 立刻起播（悬停即出画面，不再先等一段）
    hoverDelayMs: 0,
    // 触屏：按下到松手超过这个时长就不算「点一下」（按住不放不动它）
    tapMaxMs: 600,
    // 触屏：按下到松手的位移超过它当滑动，不算「点一下」
    touchMoveCancelPx: 12,
    // 超过这个时间还没出画面就放弃（Stash 偶尔有损坏的预览片）
    startTimeoutMs: 2500,
    // 同一个场景失败后冷却多久（期间不再尝试）
    failureTtlMs: 6e5,
    // 起播那一下的 click 要吞掉，不然松手就跳进详情页
    clickSuppressMs: 800
  };
  var state = {
    installed: false,
    video: null,
    // 单例 <video> 覆盖层（多卡之间搬来搬去，只占一个解码器）
    img: null,
    // 单例 <img> 覆盖层（动画 WebP）
    current: null,
    // {card, itemId, layer, mode, token}
    hoverCard: null,
    hoverTimer: 0,
    tap: null,
    // 触屏待判定的按下：{pointerId, card, x, y, at}
    startTimer: 0,
    seq: 0,
    failed: /* @__PURE__ */ new Map(),
    // itemId → 失败时刻
    suppressClickBefore: 0,
    config: null,
    // 服务端开关（15-server.js 从 /PublicMode/Configuration 拉）：预览源 + 公共模式强制 WebP + 是否出声
    server: { mode: "", publicWebp: false, sound: null }
  };
  function log(message) {
    if (global.console && global.console.log) {
      global.console.log("[卡片预览] " + message);
    }
  }

  // src/stash-card-preview/20-config.js
  var STORE_VERSION = 4;
  function normalizeMode(value) {
    var text = String(value || "").toLowerCase();
    if (text === "mp4" || text === "webp" || text === "auto") return text;
    return "";
  }
  function positive(value, fallback) {
    var number = Number(value);
    return isFinite(number) && number > 0 ? number : fallback;
  }
  function nonNegative(value, fallback) {
    var number = Number(value);
    return isFinite(number) && number >= 0 ? number : fallback;
  }
  function migrateStored(parsed) {
    if (parsed.__v === STORE_VERSION) return parsed;
    delete parsed.mode;
    parsed.__v = STORE_VERSION;
    try {
      global.localStorage.setItem(STORE_KEY, JSON.stringify(parsed));
    } catch (error) {
    }
    return parsed;
  }
  function readStored() {
    try {
      var raw = global.localStorage.getItem(STORE_KEY);
      var parsed = raw ? JSON.parse(raw) : null;
      if (!parsed || typeof parsed !== "object") return {};
      return migrateStored(parsed);
    } catch (error) {
      return {};
    }
  }
  function saveStored(patch) {
    var merged = readStored();
    var key;
    for (key in patch) {
      if (Object.prototype.hasOwnProperty.call(patch, key)) merged[key] = patch[key];
    }
    merged.__v = STORE_VERSION;
    try {
      global.localStorage.setItem(STORE_KEY, JSON.stringify(merged));
    } catch (error) {
    }
  }
  function config() {
    var result = {};
    var key;
    for (key in DEFAULTS) {
      if (Object.prototype.hasOwnProperty.call(DEFAULTS, key)) result[key] = DEFAULTS[key];
    }
    var server = state.server || {};
    if (normalizeMode(server.mode)) result.mode = server.mode;
    var custom = global.StashCardPreviewConfig;
    if (custom && typeof custom === "object") {
      for (key in custom) {
        if (Object.prototype.hasOwnProperty.call(custom, key) && custom[key] !== void 0) {
          result[key] = custom[key];
        }
      }
    }
    var stored = readStored();
    for (key in stored) {
      if (Object.prototype.hasOwnProperty.call(stored, key) && stored[key] !== void 0) {
        result[key] = stored[key];
      }
    }
    result.mode = normalizeMode(result.mode) || "mp4";
    if (result.sound === void 0 && result.soundOnTap !== void 0) result.sound = result.soundOnTap;
    delete result.soundOnTap;
    if (server.publicWebp) result.mode = "webp";
    result.enabled = result.enabled !== false && result.enabled !== "false";
    result.sound = result.sound !== false && result.sound !== "false";
    if (server.sound === true || server.sound === false) result.sound = server.sound;
    result.hoverDelayMs = nonNegative(result.hoverDelayMs, DEFAULTS.hoverDelayMs);
    result.tapMaxMs = positive(result.tapMaxMs, DEFAULTS.tapMaxMs);
    result.touchMoveCancelPx = nonNegative(result.touchMoveCancelPx, DEFAULTS.touchMoveCancelPx);
    result.startTimeoutMs = Math.max(500, Number(result.startTimeoutMs) || 0);
    state.config = result;
    return result;
  }
  function setMode(mode) {
    var next = normalizeMode(mode);
    if (!next) {
      log("未知的预览类型：" + mode + "（只认 mp4 / webp / auto）");
      return false;
    }
    saveStored({ mode: next });
    if (global.StashCardPreviewConfig && typeof global.StashCardPreviewConfig === "object") {
      global.StashCardPreviewConfig.mode = next;
    }
    log("预览类型 → " + next);
    return true;
  }
  function setEnabled(enabled) {
    saveStored({ enabled: enabled !== false });
    log("卡片预览 " + (enabled !== false ? "开" : "关"));
    return enabled !== false;
  }

  // src/stash-card-preview/15-server.js
  var REFRESH_MS = 4e3;
  function clientApi() {
    var api = global.ApiClient;
    if (api && typeof api.getUrl === "function" && typeof api.getJSON === "function") {
      return api;
    }
    var avdb = global.AvdbMagicToolsClient;
    if (avdb && typeof avdb.getRuntime === "function") {
      try {
        var runtime = avdb.getRuntime();
        if (runtime && runtime.apiClient) {
          return runtime.apiClient;
        }
      } catch (error) {
      }
    }
    return null;
  }
  function normalizeMode2(value) {
    var text = String(value || "").toLowerCase();
    return text === "mp4" || text === "webp" || text === "auto" ? text : "";
  }
  function apply(config2) {
    var previous = state.server.publicWebp;
    state.server.mode = normalizeMode2(config2 && config2.CardPreviewMode);
    state.server.publicWebp = !!(config2 && config2.CardPreviewPublicWebp);
    var sound = config2 && config2.CardPreviewSound;
    state.server.sound = sound === true || sound === false ? sound : null;
    if (state.server.publicWebp && !previous) {
      log("公共模式已开启：卡片预览固定用动画 WebP");
    }
  }
  function refresh() {
    var api = clientApi();
    if (!api) return Promise.resolve(false);
    return Promise.resolve(api.getJSON(api.getUrl("PublicMode/Configuration"))).then(function(config2) {
      apply(config2);
      return true;
    }).catch(function() {
      return false;
    });
  }
  function watch() {
    refresh();
    global.setInterval(refresh, REFRESH_MS);
    doc.addEventListener("visibilitychange", refresh);
    global.addEventListener("hashchange", refresh);
    global.addEventListener("popstate", refresh);
  }

  // src/stash-card-preview/30-target.js
  function cardOf(node) {
    var el = node;
    while (el && el !== doc) {
      if (el.nodeType === 1 && el.classList && el.classList.contains("card")) {
        if (el.classList.contains("imageSizeTestCard")) return null;
        return isLibraryCard(el) ? el : null;
      }
      el = el.parentNode;
    }
    return null;
  }
  function isLibraryCard(card) {
    if (!card || typeof card.closest !== "function") return false;
    if (!card.closest(".itemsContainer")) return false;
    if (card.closest(".chaptersItemsContainer")) return false;
    if (card.closest(".appearsOnListsItemsContainer")) return false;
    if (card.closest(".similarItemsContainer, .linkedItems")) return true;
    if (card.closest(".itemView")) return false;
    return true;
  }
  function matchItem(text) {
    if (!text) return "";
    if (/\/images\/chapter\//i.test(text)) return "";
    var found = ITEM_RE.exec(text);
    return found ? found[1] : "";
  }
  function imageSource(card) {
    var image = card.querySelector("img.cardImage") || card.querySelector("img");
    var src = image ? image.getAttribute("src") || "" : "";
    if (src) return src;
    var nodes = card.querySelectorAll(".cardImage, .cardImageContainer");
    for (var i = 0; i < nodes.length; i++) {
      if (!global.getComputedStyle) break;
      var bg = global.getComputedStyle(nodes[i]).backgroundImage || "";
      var found = /url\((?:"|')?([^"')]+)/i.exec(bg);
      if (found) return found[1];
    }
    return "";
  }
  function sceneIdOf(card) {
    if (!card || !card.querySelector) return "";
    var src = imageSource(card);
    var id = matchItem(src);
    if (id) return id;
    if (!src) return "";
    var found = /url\((?:"|')?([^"')]+)/i.exec(src);
    return found ? matchItem(found[1]) : "";
  }
  function apiOrigin() {
    if (global.ApiClient && typeof global.ApiClient.serverAddress === "function") {
      try {
        var address = String(global.ApiClient.serverAddress() || "");
        if (address) return address.replace(/\/+$/, "");
      } catch (error) {
      }
    }
    return global.location ? String(global.location.origin || "").replace(/\/+$/, "") : "";
  }
  function itemBase(card) {
    var src = imageSource(card);
    var index = src.toLowerCase().indexOf("/items/");
    if (index > 0) {
      var base = src.slice(0, index);
      if (/^https?:\/\//i.test(base)) return base;
      if (base.charAt(0) === "/") {
        var origin = apiOrigin();
        if (origin) return origin + base;
      }
    }
    return apiOrigin();
  }
  function layerHost(card) {
    if (!card) return null;
    var host = card.querySelector(".cardImageContainer") || card.querySelector(".cardBox");
    return host || card;
  }

  // src/stash-card-preview/40-overlay.js
  var STYLE_TEXT = [
    ".scpLayer{position:absolute;top:0;left:0;right:0;bottom:0;inset:0;width:100%;height:100%;",
    "display:block;object-fit:cover;object-position:center center;pointer-events:none;",
    "z-index:3;opacity:0;transition:opacity .18s ease;border-radius:inherit;background:#000}",
    ".scpLayer.scpOn{opacity:1}"
  ].join("");
  function ensureStyles() {
    if (doc.getElementById(STYLE_ID)) return;
    var style = doc.createElement("style");
    style.id = STYLE_ID;
    style.textContent = STYLE_TEXT;
    (doc.head || doc.documentElement).appendChild(style);
  }
  function videoLayer() {
    if (state.video) return state.video;
    var video = doc.createElement("video");
    video.className = "scpLayer scpVideo";
    video.muted = true;
    video.defaultMuted = true;
    video.loop = true;
    video.playsInline = true;
    video.setAttribute("muted", "");
    video.setAttribute("playsinline", "");
    video.setAttribute("webkit-playsinline", "");
    video.setAttribute("preload", "auto");
    video.setAttribute("disablepictureinpicture", "");
    video.setAttribute("disableremoteplayback", "");
    state.video = video;
    return video;
  }
  function imageLayer() {
    if (state.img) return state.img;
    var img = doc.createElement("img");
    img.className = "scpLayer scpImage";
    img.alt = "";
    img.draggable = false;
    state.img = img;
    return img;
  }
  function attach(layer, host) {
    if (!layer || !host) return;
    if (layer.parentNode === host && host.lastChild === layer) return;
    host.appendChild(layer);
  }
  function hide(layer) {
    if (!layer) return;
    layer.classList.remove("scpOn");
    layer.onload = null;
    layer.onerror = null;
    layer.onplaying = null;
    layer.onstalled = null;
    if (layer.tagName === "VIDEO") {
      try {
        layer.pause();
      } catch (error) {
      }
      try {
        layer.removeAttribute("src");
        layer.load();
      } catch (error) {
      }
    } else {
      try {
        layer.removeAttribute("src");
      } catch (error) {
      }
    }
    if (layer.parentNode) layer.parentNode.removeChild(layer);
  }
  function releaseAll() {
    hide(state.video);
    hide(state.img);
  }

  // src/stash-card-preview/50-playback.js
  function failedRecently(itemId) {
    var at = state.failed.get(itemId);
    if (!at) return false;
    if (Date.now() - at < config().failureTtlMs) return true;
    state.failed.delete(itemId);
    return false;
  }
  function markFailed(itemId) {
    state.failed.set(itemId, Date.now());
    if (state.failed.size > 400) {
      var now = Date.now();
      state.failed.forEach(function(at, key) {
        if (now - at > config().failureTtlMs) state.failed.delete(key);
      });
    }
  }
  function clearCurrent() {
    if (state.startTimer) {
      clearTimeout(state.startTimer);
      state.startTimer = 0;
    }
    var current = state.current;
    state.current = null;
    if (current) hide(current.layer);
  }
  function stop() {
    state.seq += 1;
    if (state.hoverTimer) {
      clearTimeout(state.hoverTimer);
      state.hoverTimer = 0;
    }
    state.hoverCard = null;
    clearCurrent();
  }
  function begin(card, itemId, host, mode, cfg, base, audible) {
    state.seq += 1;
    var token = state.seq;
    var layer = mode === "webp" ? imageLayer() : videoLayer();
    var url = (base || "") + (mode === "webp" ? "/Items/" + itemId + "/Images/Backdrop/1" : "/Videos/preview-" + itemId + "/stream");
    var entry = { card, itemId, layer, mode, token };
    state.current = entry;
    layer.classList.remove("scpOn");
    attach(layer, host);
    function settle(ok) {
      if (state.current !== entry) return;
      if (state.startTimer) {
        clearTimeout(state.startTimer);
        state.startTimer = 0;
      }
      if (ok) {
        layer.classList.add("scpOn");
        return;
      }
      hide(layer);
      state.current = null;
      if (mode === "mp4" && cfg.mode === "auto") {
        begin(card, itemId, host, "webp", cfg, base, audible);
        return;
      }
      markFailed(itemId);
      log("预览加载失败：" + itemId + " " + url);
    }
    layer.onload = function() {
      if (mode === "webp") settle(true);
    };
    layer.onerror = function() {
      settle(false);
    };
    layer.onplaying = function() {
      if (mode !== "webp") settle(true);
    };
    try {
      layer.src = url;
    } catch (error) {
      settle(false);
      return;
    }
    function playMuted(mute) {
      layer.muted = mute;
      try {
        var playing = layer.play();
        if (playing && typeof playing.catch === "function") {
          playing.catch(function() {
            if (state.current !== entry) return;
            if (mute) return;
            log("带声音起播被拦下，改静音：" + itemId);
            playMuted(true);
          });
        }
      } catch (error) {
        if (!mute) playMuted(true);
      }
    }
    if (mode !== "webp") {
      layer.volume = 1;
      playMuted(!audible);
    }
    var timeoutMs = mode === "webp" ? Math.max(cfg.startTimeoutMs, 8e3) : cfg.startTimeoutMs;
    state.startTimer = setTimeout(function() {
      state.startTimer = 0;
      settle(false);
    }, timeoutMs);
  }
  function start(card, itemId) {
    var cfg = config();
    if (!cfg.enabled) return false;
    if (!itemId || failedRecently(itemId)) return false;
    var host = layerHost(card);
    if (!host) return false;
    ensureStyles();
    clearCurrent();
    var audible = !!cfg.sound;
    begin(card, itemId, host, cfg.mode === "auto" ? "mp4" : cfg.mode, cfg, itemBase(card), audible);
    return true;
  }

  // src/stash-card-preview/60-events.js
  function cardInViewport(card) {
    if (!card || typeof card.getBoundingClientRect !== "function") return false;
    if (card.isConnected === false) return false;
    var rect = card.getBoundingClientRect();
    var height = global.innerHeight || doc.documentElement && doc.documentElement.clientHeight || 0;
    var width = global.innerWidth || doc.documentElement && doc.documentElement.clientWidth || 0;
    return rect.bottom > 0 && rect.top < height && rect.right > 0 && rect.left < width;
  }
  var watchTimer = 0;
  function watchCurrent() {
    if (watchTimer) return;
    watchTimer = setInterval(function() {
      if (!state.current) {
        clearInterval(watchTimer);
        watchTimer = 0;
        return;
      }
      if (!cardInViewport(state.current.card)) stop();
    }, 700);
  }
  function onPointerOver(event) {
    if (event.pointerType === "touch") return;
    var card = cardOf(event.target);
    if (!card) return;
    if (state.hoverCard === card) return;
    var itemId = sceneIdOf(card);
    if (!itemId) {
      stop();
      return;
    }
    if (state.hoverTimer) clearTimeout(state.hoverTimer);
    state.hoverTimer = 0;
    state.hoverCard = card;
    var delay = config().hoverDelayMs;
    if (delay <= 0) {
      if (start(card, itemId)) watchCurrent();
      return;
    }
    state.hoverTimer = setTimeout(function() {
      state.hoverTimer = 0;
      if (state.hoverCard !== card) return;
      if (start(card, itemId)) watchCurrent();
    }, delay);
  }
  function onPointerOut(event) {
    if (event.pointerType === "touch") return;
    var card = cardOf(event.target);
    if (!card || state.hoverCard !== card) return;
    var to = event.relatedTarget;
    if (to && card.contains(to)) return;
    stop();
  }
  function onPointerDown(event) {
    if (event.pointerType !== "touch") return;
    if (event.isPrimary === false) {
      state.tap = null;
      return;
    }
    state.tap = {
      pointerId: event.pointerId,
      card: cardOf(event.target),
      x: event.clientX || 0,
      y: event.clientY || 0,
      at: Date.now()
    };
  }
  function isTap(event, tap) {
    if (tap.pointerId !== void 0 && event.pointerId !== void 0 && tap.pointerId !== event.pointerId) {
      return false;
    }
    var cfg = config();
    var dx = (event.clientX || 0) - tap.x;
    var dy = (event.clientY || 0) - tap.y;
    if (Math.sqrt(dx * dx + dy * dy) > cfg.touchMoveCancelPx) return false;
    return Date.now() - tap.at <= cfg.tapMaxMs;
  }
  function handleTap(card) {
    if (!card) {
      stop();
      return;
    }
    if (card.isConnected === false) return;
    var itemId = sceneIdOf(card);
    if (!itemId) {
      stop();
      return;
    }
    if (state.current && state.current.card === card) {
      stop();
      return;
    }
    if (!start(card, itemId)) {
      stop();
      return;
    }
    state.suppressClickBefore = Date.now() + config().clickSuppressMs;
    watchCurrent();
  }
  function onPointerUp(event) {
    if (event.pointerType !== "touch") return;
    var tap = state.tap;
    if (!tap) return;
    state.tap = null;
    if (!isTap(event, tap)) return;
    handleTap(tap.card);
  }
  function onPointerCancel(event) {
    if (event.pointerType !== "touch") return;
    state.tap = null;
  }
  function onClickCapture(event) {
    if (Date.now() > state.suppressClickBefore) return;
    var card = cardOf(event.target);
    if (!card) return;
    state.suppressClickBefore = 0;
    event.preventDefault();
    event.stopPropagation();
  }
  function onScroll() {
    if (state.hoverTimer) {
      clearTimeout(state.hoverTimer);
      state.hoverTimer = 0;
      state.hoverCard = null;
    }
    if (!state.current) return;
    if (!cardInViewport(state.current.card)) stop();
  }
  function onVisibilityChange() {
    if (doc.hidden) stop();
  }
  function onRouteChange() {
    state.tap = null;
    stop();
  }
  function bind() {
    doc.addEventListener("pointerover", onPointerOver, true);
    doc.addEventListener("pointerout", onPointerOut, true);
    doc.addEventListener("pointerdown", onPointerDown, true);
    doc.addEventListener("pointerup", onPointerUp, true);
    doc.addEventListener("pointercancel", onPointerCancel, true);
    doc.addEventListener("click", onClickCapture, true);
    doc.addEventListener("scroll", onScroll, { capture: true, passive: true });
    doc.addEventListener("visibilitychange", onVisibilityChange);
    global.addEventListener("hashchange", onRouteChange);
    global.addEventListener("popstate", onRouteChange);
    log("listeners bound");
  }

  // src/stash-card-preview/main.js
  function prefersReducedMotion() {
    try {
      return !!(global.matchMedia && global.matchMedia("(prefers-reduced-motion: reduce)").matches);
    } catch (error) {
      return false;
    }
  }
  function install() {
    if (state.installed) return;
    if (prefersReducedMotion()) {
      log("系统开启了「减少动态效果」，不安装");
      return;
    }
    state.installed = true;
    bind();
    watch();
    global.__stashCardPreview = { version: 1, build: BUILD };
    global.StashCardPreview = {
      build: BUILD,
      get config() {
        return config();
      },
      get mode() {
        return config().mode;
      },
      // 公共模式强制 WebP 是否生效（服务端开关，且公共模式打开）
      get publicWebp() {
        return !!(state.server && state.server.publicWebp);
      },
      refreshServer: refresh,
      setMode,
      setEnabled
    };
    log("installed " + BUILD + "（" + config().mode + "）");
  }
  if (global.__stashCardPreview && global.__stashCardPreview.version) {
    log("already installed, skip");
  } else {
    install();
  }
})();
