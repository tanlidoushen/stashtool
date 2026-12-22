/*
 * Stash 卡片预览 —— 入口
 * ------------------------------------------------------------------------
 * 构建：node build.mjs stash-card-preview  →  dist/stash-card-preview.js
 * 部署：python3 tools/deploy.py --only stash-card-preview --add-missing --apply
 *
 * 效果对齐原版 Stash（9999）的场景卡片：鼠标指到卡片立刻原地播放这一段动画预览
 * （触屏是点一下再播），移开即停。预览源两种，可切：
 *   · mp4  —— Stash 生成的预览片（/Videos/preview-scene-<id>/stream）【默认】
 *   · webp —— Stash 的动画 WebP（/Items/scene-<id>/Images/Backdrop/1）
 * 预览源 / 公共模式锁定 WebP / 是否出声一键开关：「Emby 网关 → 公共模式」页
 * （存后端 CARD_PREVIEW_MODE / CARD_PREVIEW_PUBLIC_WEBP / CARD_PREVIEW_SOUND），
 * 脚本每 4s 读 /PublicMode/Configuration，改完最多 4 秒生效（见 15-server.js）。
 * 公共模式打开时自动锁成 webp（mp4 预览会被后端换成公开测试片）。
 * 只改这台设备：StashCardPreview.setMode("webp"|"mp4"|"auto")，写
 * localStorage（stashtool.cardPreview），刷新后仍然生效。
 *
 * 只对场景卡片生效：演员/片商/合集/库磁贴没有预览片，识别不到 scene-<id> 就不动。
 */

import { global } from './env.js';
import { BUILD, state, log } from './10-constants.js';
import { config, setMode, setEnabled } from './20-config.js';
import { refresh as refreshServer, watch as watchServer } from './15-server.js';
import { bind } from './60-events.js';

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
    watchServer(); // 服务端开关：预览源 + 公共模式强制 webp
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
        refreshServer: refreshServer,
        setMode: setMode,
        setEnabled: setEnabled
    };
    log("installed " + BUILD + "（" + config().mode + "）");
}

if (global.__stashCardPreview && global.__stashCardPreview.version) {
    // 换服务器 / 重新登录会重复注入：装两遍会各起一路监听与播放
    log("already installed, skip");
} else {
    install();
}
