/*
 * 事件：鼠标悬停预览 + 触屏「点一下」预览
 * ------------------------------------------------------------------------
 * 全部挂在 document 上做事件委托，不扫 DOM、不挂 MutationObserver：
 * 虚拟滚动会不停重建卡片，逐个绑定必然泄漏。
 *
 * 鼠标（2026-12-11 用户定调：悬停即播、和触屏同一套行为）：
 *   · pointerover 命中场景卡片就**立刻**起播，不再等 hoverDelayMs（默认 0）；
 *     快速划过一屏会各拉一次预览，代价是带宽，换来「指到就动」；
 *   · 声音与触屏同一个开关（config.sound，服务端 CARD_PREVIEW_SOUND 可覆盖）；
 *   · 移出卡片（不是移到自己的子元素）立刻收，滚出视口 / 切页也收。
 *
 * 触屏语义（2026-12-07 用户定调：只有点一下才出预览，滑动不出）：
 *   · 手指落下（pointerdown）只记起点，**不**起播 —— 滑着碰到卡片不算；
 *   · 松手（pointerup）时同时满足「位移 ≤ touchMoveCancelPx」与「时长 ≤ tapMaxMs」
 *     才算点一下，这时才起播（一直循环）；
 *   · 滑动/缩放/长按菜单期间浏览器发 pointercancel → 那一下直接作废，不动正在播的预览；
 *   · 起播那一下的 click 吞掉（点一下不至于直接跳详情）；这张卡已经在播时
 *     再点一下 → 这一下放行给 Emby 进详情，预览收掉；
 *   · 点空白 / 点演员片商合集这类没预览的卡 → 收掉预览，正常导航；
 *   · 卡片滚出视口、切页、点别的卡才收 —— 不做别的限制。
 *   · ⚠️ 不用长按：Android WebView 在手势判定期会发 pointercancel，长按计时
 *     基本等不到松手就被取消（真机长按版一次画面都没出过）。
 */

import { global, doc } from './env.js';
import { state, log } from './10-constants.js';
import { config } from './20-config.js';
import { cardOf, sceneIdOf } from './30-target.js';
import { start, stop } from './50-playback.js';

function cardInViewport(card) {
    if (!card || typeof card.getBoundingClientRect !== "function") return false;
    if (card.isConnected === false) return false;
    var rect = card.getBoundingClientRect();
    var height = global.innerHeight || (doc.documentElement && doc.documentElement.clientHeight) || 0;
    var width = global.innerWidth || (doc.documentElement && doc.documentElement.clientWidth) || 0;
    return rect.bottom > 0 && rect.top < height && rect.right > 0 && rect.left < width;
}

// 看门狗：Emby 切页不一定发 hashchange（它可能用 Navigation API 拦截 + pushState），
// 旧视图被隐藏后预览 video 还挂在原卡片上，音频会继续响。播放期间每 700ms 检察一次：
// 卡片不在视口 / 已从文档摘掉就收掉。
var watchTimer = 0;

function watchCurrent() {
    if (watchTimer) return;
    watchTimer = setInterval(function () {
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
    if (state.hoverCard === card) return; // 在卡片内部换元素，不重启计时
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
        // 默认立刻起播：指到卡片就出画面
        if (start(card, itemId)) watchCurrent();
        return;
    }
    state.hoverTimer = setTimeout(function () {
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
    if (to && card.contains(to)) return; // 移到卡片自己的子元素
    stop();
}

// 触屏落下：只记起点。滑着碰到的卡片一律不碰播放器
function onPointerDown(event) {
    if (event.pointerType !== "touch") return;
    // 多指（双指缩放）不是「点一下」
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

// 是不是「点一下」：同一根手指、位移没超阈值、按住没超时长
function isTap(event, tap) {
    if (tap.pointerId !== undefined && event.pointerId !== undefined && tap.pointerId !== event.pointerId) {
        return false;
    }
    var cfg = config();
    var dx = (event.clientX || 0) - tap.x;
    var dy = (event.clientY || 0) - tap.y;
    if (Math.sqrt(dx * dx + dy * dy) > cfg.touchMoveCancelPx) return false;
    return Date.now() - tap.at <= cfg.tapMaxMs;
}

// 点一下之后的处理：起播、收掉、或放行导航
function handleTap(card) {
    if (!card) {
        stop(); // 点空白：收掉正在播的预览
        return;
    }
    if (card.isConnected === false) return; // 卡片已被虚拟滚动回收
    var itemId = sceneIdOf(card);
    if (!itemId) {
        stop(); // 演员/片商/合集/库磁贴：没有预览片，正常导航
        return;
    }
    if (state.current && state.current.card === card) {
        // 已经在播这张卡：这一下放行进详情，预览收掉
        stop();
        return;
    }
    // 只有真的起播了才吞掉随后那一下 click —— 起不来还吞，就是「点卡片没反应」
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
    if (!isTap(event, tap)) return; // 滑动 / 按住：什么也不做
    handleTap(tap.card);
}

// 浏览器接管手势（滑动、缩放、长按菜单）：只丢掉这一下待判定的按下，
// 正在播的预览不收（否则一滑就停）。
function onPointerCancel(event) {
    if (event.pointerType !== "touch") return;
    state.tap = null;
}

// 触屏起播的那一下 click 要吞掉，否则松手就跳进详情页
function onClickCapture(event) {
    if (Date.now() > state.suppressClickBefore) return;
    var card = cardOf(event.target);
    if (!card) return;
    state.suppressClickBefore = 0;
    event.preventDefault();
    event.stopPropagation();
}

// 滚动不直接收：只有卡片真的滚出视口才收。
// 鼠标悬停的「待启动」计时顺手清掉（滚动后卡片换了位置，等下一次 pointerover 重新计时）。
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

// 站内切页不销毁旧视图，路由一变就收掉，免得挂在看不见的旧卡片上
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

export {
    bind,
    onPointerOver,
    onPointerOut,
    onPointerDown,
    onPointerUp,
    onPointerCancel,
    onClickCapture,
    onScroll,
    cardInViewport
};
