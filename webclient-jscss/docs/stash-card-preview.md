# Stash 卡片 · 悬停动态预览

> 对齐原版 Stash（`:9999`）的场景卡片：鼠标指到卡片**立刻**在封面上原地播放这一段
> 动画预览，手机上点一下再播，移开即停。预览源两种（mp4【默认】/ 动画 WebP），
> 管理界面「Emby 网关 → 公共模式」里一键切换；公共模式打开时自动锁成动画 WebP。
> 声音一个开关管两路（悬停 / 点按），同样在那个页面里改。
> 后端两条映射本来就已就位，这条脚本只是把它们接到网页端卡片上。

## 条目信息

| 项 | 值 |
|---|---|
| 线上条目名 | `Stash 卡片预览`（「个性化管理」里按名字匹配） |
| 产物文件 | `dist/stash-card-preview.js` · 672 行 / 21.4 KB |
| 源码 | `src/stash-card-preview/`（8 个模块，手写，非迁移） |
| 构建 | `node build.mjs stash-card-preview` |
| 部署 | `python3 tools/deploy.py --only stash-card-preview --add-missing --apply` |
| 生效条件 | 网页端/客户端 WebView；系统未开「减少动态效果」；卡片是场景（`scene-<id>`） |

## 模块表

| 文件 | 标题 | 职责 |
|---|---|---|
| `env.js` | 运行环境 | `window` / `document` 引用 |
| `10-constants.js` | 常量与状态 | `BUILD`、样式 id、localStorage 键、卡片封面里 `scene-<id>` 的正则、`DEFAULTS`（`mode` / `sound` / `hoverDelayMs` / 超时 / 冷却）、`state`（单例 video/img、计时器、失败表、服务端开关）、`log` |
| `15-server.js` | 服务端开关 | 每 4s + 切页 + 页面可见时读 `PublicMode/Configuration` 的 `CardPreviewMode` / `CardPreviewPublicWebp` / `CardPreviewSound`（管理界面一键开关），拿不到就用本地默认值 |
| `20-config.js` | 配置读取与切换 | 默认值 ← 服务端开关 ← `window.StashCardPreviewConfig` ← localStorage 合并、`mode` 归一化（公共模式强制 WebP）、`sound` 归一化（服务端出声开关压过本地）、`setMode` / `setEnabled` |
| `30-target.js` | 卡片识别 | `cardOf`（向上找 `.card`）、`isLibraryCard`（媒体库轨 + 详情页的 `.similarItemsContainer` / `.linkedItems`）、`sceneIdOf`（从 `img.src` / `background-image` 取 `scene-<id>`）、`layerHost`（`.cardImageContainer`） |
| `40-overlay.js` | 覆盖层 | 样式注入、单例 `<video>` / `<img>` 创建、搬移挂载、`hide`（`pause` + 断 `src` 断下载） |
| `50-playback.js` | 播放调度 | `start` / `stop` / `clearCurrent`、mp4 失败退 webp、出画面才淡入、超时与失败冷却 |
| `60-events.js` | 事件（委托） | `pointerover/out` 悬停、`pointerdown` 记起点 + `pointerup` 判轻触、起播那一下的 click 拦截、700ms 看门狗（卡片出视口/被摘掉就收）、滚动/路由/可见性收尾 |
| `main.js` | 入口 | 减少动态效果时跳过、防重复安装、挂监听、暴露 `window.StashCardPreview` |

## 预览源（后端已映射）

| 类型 | 客户端取的地址 | 后端实现 |
|---|---|---|
| mp4 | `/Videos/preview-scene-<id>/stream` | `emby/endpoints/theme_media.py::stream_preview` → Stash `/scene/<id>/preview`（透传 Range） |
| webp | `/Items/scene-<id>/Images/Backdrop/1` | `emby/router.py::item_image` → Stash `/scene/<id>/webp`（动画 WebP，`image/webp`） |

两条都**免 token**（`auth.py` 里流与图片路径本就公开），`<video>` / `<img>` 直接取。
`BACKDROP_WEBP_FIRST` 打开时预览 WebP 在 index 0，**本脚本固定写 `/Images/Backdrop/1`**：
那条开关只影响客户端「背景图」的槽位顺序，卡片预览不跟着翻转（真要跟着翻，
把 `50-playback.js` 里的 URL 改成随开关走即可）。

## 配置

三层合并，后者覆盖前者，每次取预览前重算（改完下一张卡片就生效，不用刷新）：

1. `DEFAULTS`（`10-constants.js`）
2. `window.StashCardPreviewConfig`（页面/前面的 customjs 里给）
3. `localStorage["stashtool.cardPreview"]`（控制台里 `setMode` 写的就是这个）

| 键 | 默认 | 说明 |
|---|---|---|
| `mode` | `"mp4"` | `mp4` / `webp` / `auto`（auto = 先 mp4，出错退 webp）；服务端开关（`CARD_PREVIEW_MODE`）会覆盖它，公共模式强制 WebP 优先级最高 |
| `enabled` | `true` | 关掉后完全不拦截 |
| `sound` | `true` | 预览是否出声：鼠标悬停与触屏点按同一个开关（mp4 才有音轨）；服务端 `CARD_PREVIEW_SOUND` 压过它 |
| `hoverDelayMs` | `0` | 鼠标停多久才开始拉预览；`0` = 立刻起播（想回到「停一下再播」自己调大） |
| `tapMaxMs` | `600` | 按下到松手超过这个时长就不算轻触（不起播） |
| `startTimeoutMs` | `2500` | 超过这个时间还没出画面就放弃 |
| `failureTtlMs` | `600000` | 同一场景失败后的冷却期 |
| `touchMoveCancelPx` | `12` | 按下到松手的位移超过它当滑动，不算轻触 |
| `clickSuppressMs` | `800` | 轻触起播后吞掉的那一下 click 的时限 |

合并顺序：`DEFAULTS` → **服务端开关**（`CARD_PREVIEW_MODE`）→ `window.StashCardPreviewConfig`
→ `localStorage`；`CARD_PREVIEW_PUBLIC_WEBP` 且公共模式打开时最后再强制 `webp`
（mp4 预览在公共模式下会被后端换成公开测试片，卡片上不该出现测试片）；
`CARD_PREVIEW_SOUND` 是布尔时最后压过 `sound`（对外展示可统一静音）。

localStorage 记录里带 `__v` 版本戳（当前 4）：每次改默认预览源就 +1，老记录里的 `mode`
首次读到时**丢掉一次**，直接吃新默认；之后 `setMode` 照常写入，不会被再丢掉。

**一键开关**（推荐，全端统一）：管理界面「Emby 网关 → 公共模式 → 卡片预览」的
「预览源」下拉 + 「公共模式下强制动画 WebP」+「预览出声」开关，存 `CARD_PREVIEW_MODE` /
`CARD_PREVIEW_PUBLIC_WEBP` / `CARD_PREVIEW_SOUND`，脚本每 4 秒读一次，改完最多 4 秒生效。

只改当前设备：`StashCardPreview.setMode("webp")` / `("mp4")` / `("auto")`、
`StashCardPreview.setEnabled(false)`、`StashCardPreview.mode`、
`StashCardPreview.publicWebp`（公共模式是否锁定 WebP）、`StashCardPreview.refreshServer()`。

## 行为

- **鼠标悬停**：指到卡片**立刻**起播（`hoverDelayMs` 默认 `0`，不再等一段），出画面后
  180ms 淡入盖住封面；移开立刻 `pause` + 断 `src`（没下完的 Range 请求一起断），不留在后台。
  声音同触屏一个开关（`sound`），悬停不是用户手势，被自动播策略拦下时退回静音继续播。
- **触屏**：**点一下才开始播**（松手时位移 ≤ `touchMoveCancelPx` 且时长 ≤ `tapMaxMs`），
  然后一直循环，直到滚出视口 / 切页 / 点别的卡。**点这一下是用户手势**，按同一个 `sound`
  开关决定是否出声（预览片本身有 AAC 音轨）；被自动播策略拦下时退回静音继续播。
  滑动、双指缩放、长按（浏览器发 `pointercancel`，或位移/时长超阈值）**一律不起播**，
  也不打断正在播的预览。预览正在播的那张卡再点一下 → 这一下放行进详情（Emby 原生导航），
  预览收掉；起播那一下的 click 被吞掉（只在这张卡真的起播时才吞）。
- **声音**：鼠标悬停与触屏点按共用一个开关（`sound`，服务端 `CARD_PREVIEW_SOUND` 可覆盖）。
  `start()` 里按它决定起播时 `muted` 与否、`volume=1` 再 `play()`；`play()` 被拒
  （无用户手势/系统策略）时自动 `muted=true` 重试，画面不丢，日志里出「带声音起播被拦下，改静音」。
  动画 WebP 没有音轨，开关对 webp 源无效果。
- **作用范围**：卡片必须在 `.itemsContainer` 里；图地址带 `/Images/Chapter/`、以及
  演员/片商/合集/库磁贴（没有 `scene-<id>`）一律不动。
  详情页里**只放行两条内容轨**：`.similarItemsContainer`（影片详情「其他类似」）与
  `.linkedItems`（合集 / 演员详情的条目列表「项目」/「出演的视频」）。
  其余详情区块一律排除 —— 章节（`.chaptersItemsContainer`）、所属合集
  （`.appearsOnListsItemsContainer`）、剧照（AVDB `.avdbMagicToolsExtraFanartSlider`）、
  顶部大封面（`.detailImageContainer`）都是同一套 `.card` 结构，不排除就会在缩略图或
  大封面上播整片预览。新增详情页区块时**先看它属于哪一类容器**再决定放不放行。
- **看门狗（防音频残留）**：播放期间每 700ms 查一次当前卡片 —— 不在视口 / 已从文档摘掉
  就 `stop()`。Emby 切页不一定发 `hashchange`（它可能用 Navigation API 拦截 + `pushState`），
  只靠路由事件会出现「进了详情页，旧卡片预览的音频还在响」。
- **单例播放层**：全页只有一个 `<video>` 和一个 `<img>`，在卡片之间搬动。多卡同时各开
  一路解码在 NAS 上会直接卡死（封面生成曾因并发 7 路上把机器打挂过）。
- **失败冷却**：加载失败（Stash 没生成预览片 / 片段损坏）的场景进表，10 分钟内不再尝试。

## 坑

- **Emby 4.10 的卡片不在 DOM 上带条目 id**：`data-id` 只有库磁贴那种静态卡有，场景卡是
  JS 闭包持有 item 的，外部脚本拿不到。唯一可靠的来源是封面地址
  `/emby/Items/scene-29751/Images/Primary?…`（背景图形态是 `background-image:url(…)`）。
  两种都解析，正则 `/\/items\/(scene-[^/?#"'\s)]+)\/images\//i`。
- **别用逐卡绑定 + `MutationObserver`**：虚拟滚动会不停重建卡片，逐个绑必然泄漏；
  本条目全部走 document 上的事件委托。
- **覆盖层要 `pointer-events:none`**：否则盖上去之后 hover 判定落在视频上，
  `pointerout` 提前触发，预览会在原地点闪烁。
- **`contain:strict` 会把覆盖层裁在卡片里**（正好要这个效果），圆角靠
  `border-radius:inherit` 跟宿主对齐；别给它加 `overflow` 相关的额外包装。
- **`hide` 必须 `removeAttribute("src") + load()`**：只 `pause` 的话浏览器会把整段
  预览片下完；连续划过一排卡片就是一路白下载。
- **登录后才注入**：`modules/CustomCssJS.js` 在 `localusersignedin` 时取
  `/CustomCssJS/Scripts`。刷新页面（自动登录）不一定触发注入，验证时走一次真实登录。
- **请求地址必须拼成绝对 URL**：Android 客户端是从 `file:///android_asset/www/index.html`
  起的页面，脚本里写 `/Videos/preview-…` 会解析成 `file:///Videos/…`，永远到不了服务端。
  正确做法是沿用卡片封面自己的地址前缀（`http://host:port/emby`，见 `30-target.js` 的
  `itemBase`），网页端与客户端都天然正确。写相对路径的后果不是「没效果」而是
  **预览拉不到 + click 被吞 = 卡片点了没反应**。
- **只有真的起播了才吞 click**：`start()` 返回布尔，失败（没前缀 / 已在冷却表）时不吞，
  交给 Emby 正常导航 —— 否则一个坏场景会让整张卡彻底点不动。
- **桌面浏览器没有触摸点也不影响**：本条目区分 `pointerType`，不依赖 `maxTouchPoints`。
- **别在触屏上做「长按出预览」**：Android WebView 在手势判定期会发 `pointercancel`，
  长按计时基本等不到松手就被取消（真机长按版一次画面都没出过）。
- **触屏起播只能挂在 `pointerup` 上**：`pointerdown` 只记起点。挂在 `pointerdown` 会让
  「滑着碰到」的卡片也开播，用户明确不要。判「点一下」的两个门限：
  `touchMoveCancelPx`（位移）与 `tapMaxMs`（时长）；`pointercancel` 只丢掉这一下待判定的
  按下，**正在播的预览不收**，否则一滑就停。
- **轻触起播要吞掉那一下 click**（`clickSuppressMs` 窗口内 `preventDefault + stopPropagation`），
  不吞就会播着预览同时跳进详情页；判断「这张卡已经在播」时放行，第二次点击才是进详情。
