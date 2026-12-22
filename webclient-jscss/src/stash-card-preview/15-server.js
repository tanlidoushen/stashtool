/*
 * 服务端开关：卡片预览源 / 公共模式自动切 WebP
 * ------------------------------------------------------------------------
 * 一键开关在管理界面「Emby 网关 → 公共模式」页（存后端配置 CARD_PREVIEW_MODE /
 * CARD_PREVIEW_PUBLIC_WEBP / CARD_PREVIEW_SOUND），脚本从 /PublicMode/Configuration 读：
 *   { CardPreviewMode: "mp4"|"webp"|"auto", CardPreviewPublicWebp: bool, CardPreviewSound: bool }
 * 每 4 秒 + 切页 + 页面重新可见时刷新，改完不用重下发脚本、最多 4 秒生效。
 *
 * 拿不到（未登录 / ApiClient 还没就绪）就保持本地默认值，悬停预览照常工作；
 * 下一轮再试。掩码脚本（public-mode-mask）读的是同一个端点。
 */

import { global, doc } from './env.js';
import { state, log } from './10-constants.js';

var REFRESH_MS = 4000;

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
            // 客户端尚未就绪：下一轮再试
        }
    }
    return null;
}

function normalizeMode(value) {
    var text = String(value || "").toLowerCase();
    return text === "mp4" || text === "webp" || text === "auto" ? text : "";
}

function apply(config) {
    var previous = state.server.publicWebp;
    state.server.mode = normalizeMode(config && config.CardPreviewMode);
    state.server.publicWebp = !!(config && config.CardPreviewPublicWebp);
    // 出声开关：老后端不返回这个字段 → null，保持本地默认值
    var sound = config && config.CardPreviewSound;
    state.server.sound = sound === true || sound === false ? sound : null;
    if (state.server.publicWebp && !previous) {
        log("公共模式已开启：卡片预览固定用动画 WebP");
    }
}

function refresh() {
    var api = clientApi();
    if (!api) return Promise.resolve(false);
    return Promise.resolve(api.getJSON(api.getUrl("PublicMode/Configuration")))
        .then(function (config) {
            apply(config);
            return true;
        })
        .catch(function () {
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

export { refresh, watch };
