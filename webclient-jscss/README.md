# SJP 注入脚本源码（jscss）

「个性化管理」（CustomCssJS，存 `/config/customcssjs.json`）里那 11 条脚本的**模块化源码 + 构建产物**。

原来是 8 个单文件，少的 200 行、多的 2700 行，合计 9.6k 行；改一处要在两千行里翻。现在每条拆成若干百来行的小模块（共 104 个文件），构建回一个单文件，整份粘进「个性化管理」即可，行为与拆分前一致（有自动校验，见下）。

## 一览

| id | 线上条目名 | 源文件（行） | src 文件数 | 产物 dist（行） |
|---|---|---|---|---|
| `avdb-core` | AVDB 共享核心 | `AvdbMagicToolsClient.js`（1543） | 14 | `AvdbMagicToolsClient.js`（1183） |
| `avdb-daily` | AVDB 每日推荐 | `AvdbMagicToolsDailyRecommendFeature.js`（2719） | 19 | `AvdbMagicToolsDailyRecommendFeature.js`（2257） |
| `avdb-actor-wall` | AVDB 演员墙 | `AvdbMagicToolsActorWallFeature.js`（820） | 7 | `AvdbMagicToolsActorWallFeature.js`（689） |
| `avdb-extra-fanart` | AVDB 影片剧照 | `AvdbMagicToolsExtraFanartFeature.js`（801） | 8 | `AvdbMagicToolsExtraFanartFeature.js`（611） |
| `avdb-actor-stills` | AVDB 演员写真 | `AvdbMagicToolsActorStillsFeature.js`（1073） | 9 | `AvdbMagicToolsActorStillsFeature.js`（924） |
| `avdb-boot` | AVDB 启动器 | `avdb-home.boot.js`（202） | 6 | `avdb-home.boot.js`（176） |
| `sjp-javdb` | SJP JavDB 评论 | `sjp-javdb.js`（1110） | 11 | `sjp-javdb.js`（1000） |
| `preview-timeline` | SJP 预览时间轴 | `sjp-preview-timeline.js`（1307） | 14 | `sjp-preview-timeline.js`（1154） |
| `stash-gesture` | Stash 客户端手势 | 从客户端 APK 的 AMD 插件迁移（`../assets/stash-gesture/stashgesture-plugins.js`，375） | 7 | `stash-gesture.js`（524） |
| `stash-card-preview` | Stash 卡片预览 | 手写（`src/stash-card-preview/`） | 8 | `stash-card-preview.js`（672） |
| `public-mode-mask` | 公共模式模糊遮罩 | 手写（`src/public-mode-mask/main.js`，122） | 1 | `public-mode-mask.js`（103） |

> src 文件数含 `main.js`（入口）与 `env.js`（原 IIFE 形参），单个模块 60–300 行。

> 前 5 个是 Avdb Magic Tools 的厂商解包产物（上游未声明许可证），**只本机自用、不外发**；本代理在 `avdb-core` / `avdb-daily` / `avdb-actor-wall` / `avdb-actor-stills` 上各打过补丁，改动点在各自 `docs/<id>.md` 里标了「坑」。

## 目录

```
jscss/
├── entries/<id>.json      拆分规划：源文件、线上条目名、模块边界、每模块职责
├── src/<id>/              源码本体（ESM，一模一文件，文件头写职责 + 原始行号）
│   ├── env.js             原外层 IIFE 的 window 形参 → 模块级常量
│   ├── NN-xxx.js          按职责切的模块（导入导出关系由 split 自动生成）
│   └── main.js            入口：按顺序 import 各模块 + 原文件尾部语句
├── dist/                  构建产物（单文件 IIFE）+ manifest.json + *.sha256
├── docs/<id>.md           每条的模块表（自动生成）＋ 配置与坑（手写补充）
├── docs/配置说明.md        11 个条目的配置总表
├── build.mjs              esbuild 打包（bundle → iife）
└── tools/
    ├── analyze.mjs        源码结构分析（顶层单元 + 作用域感知的引用/赋值）
    ├── scan.mjs           打印某文件的顶层单元表，写规划时用
    ├── split.mjs          迁移工具：按规划把原文件拆成 src/（一次性）
    ├── equivalence.mjs    等价性校验：拆分无损 + 产物可解析
    ├── smoke.mjs          冒烟对比：假 Emby 环境跑「原文件 vs 产物」
    ├── gen-docs.mjs       生成 docs/<id>.md
    └── deploy.py          写回线上 customcssjs.json（默认演练，--apply 才写）
```

## 日常流程

```bash
cd webclient-jscss
npm install                     # 首次：装 acorn + esbuild（node_modules 不入库）

# 1. 改代码：直接改 src/<id>/ 里的模块
# 2. 构建：单条 或 全量
node build.mjs sjp-javdb
npm run build

# 3. 部署（先演练看差异，再写入；写入前自动备份、写完回读逐字节校验）
python3 tools/deploy.py --only sjp-javdb
python3 tools/deploy.py --only sjp-javdb --apply

# 4. 浏览器 Ctrl+Shift+R 硬刷新
```

新增/调整模块后刷新文档：`node tools/gen-docs.mjs`。

## 铁律

1. **`src/` 是源码，`dist/` 是产物。** 别手改 `dist`（下次构建就覆盖）；也别为了改一行去跑 `split.mjs` —— 它只是迁移工具，会按**原样文件**整目录重建（加 `--force` 才覆盖，会丢手改内容）。`src/<id>/` 已存在时它会直接跳过。
2. **顶层可变绑定必须和写它的函数同模块。** ESM 的 `import` 是只读绑定，跨模块 `x = ...` 会直接抛错。`split.mjs` 会检查规划，冲突时列出来。已按此约束落地的例子：`sjp-javdb` 的 `mountedView`/`pendingSince` 与 `sync` 同在 `70-sync.js`；`avdb-core` 的 `runtime` 与 `init`/`destroy` 同在 `10-runtime.js`。
3. **`treeShaking: false`**。这些模块里有大量「只挂到 window、没人 import」的函数，不能被摇掉。
4. **产物会被 esbuild 重新排版**（4 空格 → 2 空格、引号统一、相邻字符串常量折叠、行注释位置变化），属正常，语义不变。**读代码读 `src/`**。
5. 脚本在页面里由 `modules/CustomCssJS.js` 逐条 `new Function()` 执行，共用 `window`；跨条目通信只走 `window.X`，条目内部跨模块走 `import`。

## 校验三道关

| 命令 | 查什么 | 什么时候跑 |
|---|---|---|
| `node tools/equivalence.mjs` | 拆分无损：标识符 / 字面量 / 函数与声明数量与原文件一一对上；产物能解析、无 `import/export` 残留 | 迁移期；之后若只改 src，这里的差异就是你的改动本身 |
| `node tools/smoke.mjs` | 同一套假 Emby 环境（DOM/定时器/ApiClient 桩）分别跑原文件与产物，比较导出的全局、console 输出、异常、定时器数量 | 每次构建后 |
| `tools/deploy.py` 回读校验 | 线上 `customcssjs.json` 的内容与 `dist/` 逐字节一致 | 每次 `--apply` |

## 已知取舍

- 注释都留在 `src`；`dist` 只保留 `/*!` 横幅和部分行注释。
- 这次只做「搬家不改逻辑」：请求、图片队列、布局算法一行没重写，方便你拿原文件和 `src/` 对照 review。
- AVDB 那 5 个条目的源码来自插件解包，模块标题按「函数职责」归类；厂商原文件未改动，仍是唯一对照基准。
