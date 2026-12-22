/*
 * 播放调度：谁该播、播哪种、什么时候收
 * ------------------------------------------------------------------------
 * 一次预览 = 鼠标悬停（立刻起播）或触屏轻点（松手即起播）某张媒体库场景卡片：
 *   1. 卡片封面里解析出 scene-<id> 与接口前缀（绝对 URL，见 30-target.js）；
 *   2. 按配置挑预览源（mp4 / webp，auto 时 mp4 失败退 webp）；
 *   3. 单例覆盖层搬到这张卡上，出画面才淡入（没出画面前保留海报，不闪黑块）；
 *   4. 移开/滚出视口/切页立刻收：pause + 断 src，不留下后台下载。
 * 失败过的场景进冷却表，十分钟内不再尝试（Stash 有损坏的预览片）。
 *
 * `start()` 返回布尔：只有真的开始加载才返回 true。触屏那条用它决定要不要吞掉
 * 随后那一下 click —— 起播失败还把 click 吞了，就是「点卡片没反应」。
 */

import { state, log } from './10-constants.js';
import { config } from './20-config.js';
import { layerHost, itemBase } from './30-target.js';
import { ensureStyles, videoLayer, imageLayer, attach, hide, releaseAll } from './40-overlay.js';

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
        state.failed.forEach(function (at, key) {
            if (now - at > config().failureTtlMs) state.failed.delete(key);
        });
    }
}

// 收掉「正在播的那一层」与它的超时计时器（不动悬停状态）
function clearCurrent() {
    if (state.startTimer) {
        clearTimeout(state.startTimer);
        state.startTimer = 0;
    }
    var current = state.current;
    state.current = null;
    if (current) hide(current.layer);
}

// 全停：待启动的悬停计时、当前播放一起清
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
    // base 来自卡片封面地址（http://host:port/emby）；为空时退回同源相对路径
    var url = (base || "") + (mode === "webp"
        ? "/Items/" + itemId + "/Images/Backdrop/1"
        : "/Videos/preview-" + itemId + "/stream");
    var entry = { card: card, itemId: itemId, layer: layer, mode: mode, token: token };

    state.current = entry;
    layer.classList.remove("scpOn");
    attach(layer, host);

    function settle(ok) {
        // 已经切到别的卡/收了：迟到的事件一律丢弃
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

    layer.onload = function () {
        if (mode === "webp") settle(true);
    };
    layer.onerror = function () {
        settle(false);
    };
    layer.onplaying = function () {
        if (mode !== "webp") settle(true);
    };

    try {
        layer.src = url;
    } catch (error) {
        settle(false);
        return;
    }
    // 悬停与触屏点按播放同一套：声音统一由 cfg.sound 决定（服务端 CARD_PREVIEW_SOUND 可覆盖）。
    // 悬停不是用户手势，浏览器可能拦下有声音的自动播 → 拦下就退回静音，画面不断。
    function playMuted(mute) {
        layer.muted = mute;
        try {
            var playing = layer.play();
            if (playing && typeof playing.catch === "function") {
                playing.catch(function () {
                    if (state.current !== entry) return;
                    if (mute) return; // 静音也被拦：等超时收场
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
    // 动画 WebP 是一整张图（实测 0.7~1 MB），要整张下完 onload 才触发；给它的启动
    // 时间比 mp4 宽一截，免得刚进页面带宽被占时被当成坏片、白进十分钟冷却。
    var timeoutMs = mode === "webp" ? Math.max(cfg.startTimeoutMs, 8000) : cfg.startTimeoutMs;
    state.startTimer = setTimeout(function () {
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
    // 鼠标悬停与触屏点按同一个声音开关（mp4 才有音轨；webp 无音频）
    var audible = !!cfg.sound;
    begin(card, itemId, host, cfg.mode === "auto" ? "mp4" : cfg.mode, cfg, itemBase(card), audible);
    return true;
}

export { start, stop, clearCurrent, releaseAll };
