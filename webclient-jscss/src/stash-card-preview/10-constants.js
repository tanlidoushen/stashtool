/*
 * 常量与状态
 * ------------------------------------------------------------------------
 * 版本号、样式 id、默认配置（含 mp4 / webp 两种预览源）、卡片 → 条目 id 的正则、
 * 以及运行期状态（单例 video/img 覆盖层、待启动计时器、失败场景的冷却表）。
 *
 * 预览源（后端已映射，见 stashtool/emby）：
 *   mp4  → /Videos/preview-scene-<id>/stream   （Stash /scene/<id>/preview，theme_media 代理）【默认】
 *   webp → /Items/scene-<id>/Images/Backdrop/1 （Stash /scene/<id>/webp，动画 WebP）
 * 两条都免 token（auth 里 stream 与图片路径公开），<video>/<img> 直接取即可。
 * 默认 mp4（带声音）；公共模式打开时强制 webp（mp4 会被后端换成公开测试片），
 * 源的一键开关在管理界面「Emby 网关 → 公共模式」，见 15-server.js。
 */

import { global, doc } from './env.js';

// 诊断用版本号：真机排查时和 dist 的 *.sha256 对照，确认跑的是哪一版
var BUILD = "cp8";

var STYLE_ID = "stashCardPreviewStyle";

// localStorage 里的配置键：{mode, enabled}，改完刷新页面即可，不用重新下发脚本
var STORE_KEY = "stashtool.cardPreview";

// 卡片封面的地址里带着条目 id：/Items/scene-29751/Images/Primary?…
// （顺着也认 /emby/items/… 的小写形态与背景图里的 url("…")）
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
    failureTtlMs: 600000,
    // 起播那一下的 click 要吞掉，不然松手就跳进详情页
    clickSuppressMs: 800
};

var state = {
    installed: false,
    video: null,        // 单例 <video> 覆盖层（多卡之间搬来搬去，只占一个解码器）
    img: null,          // 单例 <img> 覆盖层（动画 WebP）
    current: null,      // {card, itemId, layer, mode, token}
    hoverCard: null,
    hoverTimer: 0,
    tap: null,          // 触屏待判定的按下：{pointerId, card, x, y, at}
    startTimer: 0,
    seq: 0,
    failed: new Map(),  // itemId → 失败时刻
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

export { BUILD, STYLE_ID, STORE_KEY, ITEM_RE, DEFAULTS, state, log };
