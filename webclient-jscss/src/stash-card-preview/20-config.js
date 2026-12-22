/*
 * 配置：默认值 ← 服务端开关 ← window.StashCardPreviewConfig ← localStorage
 * ------------------------------------------------------------------------
 * 常规改法是一键开关：「Emby 网关 → 公共模式」页的「卡片预览源」下拉，存后端、
 * 所有浏览器/客户端统一生效（脚本每 4s 读一次，见 15-server.js）。
 * 只调当前这台设备（不用重新构建/下发）：
 *   StashCardPreview.setMode("webp")      // 或 "mp4" / "auto"（服务端默认 mp4）
 *   StashCardPreview.setEnabled(false)    // 临时关掉
 * 也可以直接写 localStorage["stashtool.cardPreview"] = '{"mode":"webp"}'。
 * 例外：公共模式打开且「公共模式下卡片预览改用 WebP」开着时锁定 webp，
 * 上面的覆盖对它无效（mp4 预览会被后端换成公开测试片）。
 * 每次取预览前都重算一遍，改完下一张卡片就生效。
 */

import { global } from './env.js';
import { DEFAULTS, STORE_KEY, state, log } from './10-constants.js';

// localStorage 里的配置带了版本戳；每次改默认预览源就把版本戳 +1，老记录里的 mode
//（之前测试期在控制台切出来的值）丢掉一次，直接吃新的默认值（现在 mp4 + 服务端开关）。
// 之后 setMode 照样能改，且不会被再次丢掉。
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
        // 隐私模式/禁用存储：只影响本次会话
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
        // 隐私模式/禁用存储：只在本次会话里生效
    }
}

function config() {
    var result = {};
    var key;
    for (key in DEFAULTS) {
        if (Object.prototype.hasOwnProperty.call(DEFAULTS, key)) result[key] = DEFAULTS[key];
    }
    // 服务端开关（管理界面一键切换）先铺一层，下面的 window / localStorage 仍可临时覆盖
    var server = state.server || {};
    if (normalizeMode(server.mode)) result.mode = server.mode;
    var custom = global.StashCardPreviewConfig;
    if (custom && typeof custom === "object") {
        for (key in custom) {
            if (Object.prototype.hasOwnProperty.call(custom, key) && custom[key] !== undefined) {
                result[key] = custom[key];
            }
        }
    }
    var stored = readStored();
    for (key in stored) {
        if (Object.prototype.hasOwnProperty.call(stored, key) && stored[key] !== undefined) {
            result[key] = stored[key];
        }
    }
    result.mode = normalizeMode(result.mode) || "mp4";
    // 老记录用 soundOnTap（只有触屏出声），现在两路统一成一个 sound 开关
    if (result.sound === undefined && result.soundOnTap !== undefined) result.sound = result.soundOnTap;
    delete result.soundOnTap;
    // 公共模式保护优先级最高：开着就锁 webp（mp4 预览会被后端换成公开测试片）
    if (server.publicWebp) result.mode = "webp";
    result.enabled = result.enabled !== false && result.enabled !== "false";
    result.sound = result.sound !== false && result.sound !== "false";
    // 服务端「卡片预览出声」压过本地：公共模式下对外展示时可以一键静音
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

export { config, setMode, setEnabled, normalizeMode };
