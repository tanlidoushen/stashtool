# stashtool

把 **Stash** 媒体库以 **Emby 协议** 暴露给各类客户端（网页端、Yamby / Infuse / SenPlayer / Swiftfin 等），
并把折腾 Stash 时散落在各处的开关收进一个自托管的管理界面。

后端 FastAPI，前端独立 Vue 3 SPA（构建产物由后端托管），数据全部来自 Stash GraphQL，
**不在本地保存媒体副本**。

- 协议面：只实现 Emby（`/emby/**` 与裸路径等价），不带 Jellyfin 那套身份和端点。
- 管理面：`/admin` SPA + `/admin/api/**`；新功能必须同时落配置 schema 与界面。
- 播放链路：`STREAM_MODE` 四档（Stash 302 直通 / Alist 直链 / CloudDrive2 直链 / 服务器转发），
  算不出直链或协议不一致时逐级回落，支持 Range 拖动。

## 功能概览

| 分类 | 内容 |
|---|---|
| 媒体库 | 场景 / 演员 / 工作室 / 合集 / 流派 / 标签；自定义库按 **Stash 已保存筛选器** 同口径配置（标签/演员/工作室/合集/评分/日期/时长/分辨率/缺失标记/路径 + AND-OR-NOT 嵌套），可一键导入 Stash 里已有的筛选器；库顺序、磁贴封面生成（APNG）、逐库小字 |
| 浏览 | 文件夹视图（按磁盘目录）、类型与标签筛选、年份、收藏、已看/未看、多字段排序、相关推荐 |
| 播放 | PlaybackInfo / DirectStream、HLS、进度条拖动预览（Trickplay + BIF）、章节与标记、多文件场景、动态背景（WebP） |
| 客户端适配 | 按 UA 下发客户端档案（演员条目类型、播放列表形态，卡片表单编辑）、竖版/横版海报策略、未知路径兜底 |
| 网页端 | 本地托管 Emby 网页客户端（**需自己抽取**，见下）、品牌化主题、登录后注入脚本 |
| 注入脚本 | 自带 4 条：卡片悬停/轻触预览、播放手势、预览时间轴、公共模式模糊遮罩（第三方插件的脚本不随仓库分发） |
| 公共模式 | 一键对外演示：按标签屏蔽影片、隐藏指定媒体库、隐藏无封面条目、封面模糊、测试片替换、统计遮蔽 |
| 直链加速 | 把 Stash 路径映射成 Alist / CloudDrive2 直链让客户端直连，含试算与缓存管理 |
| 运维 | 概览与诊断、日志、配置备份/恢复、图片缓存管理、数据桥（AVDB 等外部接口） |

## 快速开始（Docker）

```bash
cp .env.example .env      # 填 STASH_URL / STASH_API_KEY / ACCESS_TOKEN
docker compose up -d --build
```

- Emby 协议面：`http://<host>:18098`，网页端 `http://<host>:18098/web/index.html`
- 管理界面：`http://<host>:18097/admin`
- 容器用 **host 网络**：视频流要跟着 Stash 的 302 去拉网盘 CDN 的字节，桥接网络会被拒。

`.env` 里最关键的几项：

| 键 | 说明 |
|---|---|
| `STASHTOOL_SRC` | 宿主上本仓库的绝对路径（源码挂载进容器，改代码即重载） |
| `STASH_URL` / `STASH_API_KEY` | Stash 地址与 API Key |
| `PORT` / `ADMIN_PORT` | Emby 面 / 管理面端口（相同则并回单端口） |
| `SERVER_ID` / `SERVER_NAME` | 服务器身份；与其他网关保持一致时客户端切换无感 |
| `SJS_USER` / `SJS_PASSWORD` / `ACCESS_TOKEN` | 客户端账号与 API Token |

## 网页端资源（必须自己抽一次）

本仓库**不分发** Emby 服务端的网页客户端（`/web/**` 的 js/css/语言包属于 Emby 的代码），
所以网页端要由你从自己的 Emby 里抽一份。抽取后由本服务本地托管，运行时不再依赖那台 Emby：

```bash
# 从正在运行的 Emby 抽（文件清单见 scripts/webclient_manifest.txt）
python3 scripts/fetch_webclient.py --source http://127.0.0.1:8096

# 或从 docker 里的那份目录抽
docker cp embyserver:/system/dashboard-ui ./ui
python3 scripts/fetch_webclient.py --from-dir ./ui
```

没有现成 Emby 的话，临时起一个只用来抽文件即可：

```bash
docker run -d --rm --name emby-tmp -p 8096:8096 emby/embyserver:latest
python3 scripts/fetch_webclient.py --source http://127.0.0.1:8096
docker stop emby-tmp
```

不抽也能用：所有**原生客户端**（Yamby / Infuse / SenPlayer / Swiftfin）都不受影响，
只是浏览器打开 `/web/index.html` 会看到一页说明。

网页端里的插件设置页（「个性化」「Stash 管理」）同样不随仓库分发：没有这些资源时，
页面会跳到管理界面 `/admin`。要原样使用 Emby 内的插件页，用 `--plugin-pages` 从装了
对应插件的实例抽取。

## 快速开始（本机，不用 Docker）

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
STASH_URL=http://127.0.0.1:9997 STASH_API_KEY=xxx .venv/bin/python -m stashtool
```

前端源码在 `admin-ui/`：

```bash
cd admin-ui && npm install && npm run dev     # vite dev server，/admin/api 代理到后端
npm run build                                  # 产物写到 ../stashtool/webui/（要提交进仓库）
```

## 配置

所有配置集中在 `config/config.json`（不入库），也可以在管理界面里改：

- **概览**：连接状态、媒体库一览、Stash 连接
- **Emby 网关**：客户端接入、注入脚本、库封面、公共模式、数据桥
- **设置**：媒体库顺序与自定义库、客户端档案、播放、图像、安全、系统

环境变量优先级高于配置文件，键名与 `stashtool/settings.py` 的 `Field.key` 一致。

**由环境变量提供的字段不能在管理界面里改**：`GET /admin/api/settings` 的 `locked_by_env`
列出这些键，`PATCH` 会返回 409 说明原因（而不是显示「已保存」却静默失效），从备份恢复时
这类键会被跳过并回在 `skipped_env_locked`。要改它们请改 compose / `.env`，或移除对应环境变量。

## 验收脚本

```bash
python3 scripts/check_ui_coverage.py                     # 核心 schema ↔ 前端布局契约
PYTHONPATH=. python3 scripts/verify_smoke.py --base http://127.0.0.1:18098 \
    --admin-base http://127.0.0.1:18097 --token "$ACCESS_TOKEN"
PYTHONPATH=. python3 scripts/verify_public_mode.py       # 公共模式展示保护
PYTHONPATH=. python3 scripts/verify_public_ban.py        # 公共模式屏蔽标签
PYTHONPATH=. python3 scripts/verify_bridges.py           # 数据桥存储/掩码/备份
PYTHONPATH=. python3 scripts/verify_custom_libraries.py  # 自定义媒体库：筛选条件翻译/迁移/导入
PYTHONPATH=. python3 scripts/verify_client_profiles.py   # 客户端档案写入校验
PYTHONPATH=. python3 scripts/verify_stream_link.py       # 直链加速纯逻辑
PYTHONPATH=. python3 scripts/verify_env_locked.py        # 环境变量锁定提示
```

`verify_smoke.py` 逐条断言**响应形状**（不看状态码）：身份、媒体库磁贴、条目、
图片字节、PlaybackInfo、小写路径命中、插件页与控制器类型等。

## 目录

```
stashtool/            后端 Python 包（FastAPI）
  settings.py         配置数据契约（分组/字段/默认值/校验）+ 环境变量覆盖
  library_filters.py  自定义库筛选条件：Stash object_filter ↔ GraphQL 翻译/校验/旧配置迁移
  library_paths.py    按文件路径圈库：前缀锚定正则 + GraphQL 变量类型表
  stash/              Stash GraphQL 客户端与查询
  emby/               Emby 协议层（中间件 / 身份 / 认证 / endpoints / DTO 映射）
    stream_link.py    直链加速（Stash 路径 → Alist / CloudDrive2 直链）
  webui/              管理前端构建产物（构建生成，勿手改）
  webclient/          Emby 网页客户端（本地抽取，不入库）
admin-ui/             管理前端源码（Vue 3 + Vite）
webclient-jscss/      注入脚本的模块化源码与构建产物
scripts/              验收脚本与网页端抽取工具
docs/                 设计与契约文档
```

## 许可

**AGPL-3.0-or-later**，见 [LICENSE](LICENSE)。

协议实现与部分映射逻辑派生自 MIT 许可的
[feldorn/Stash-Jellyfin-Proxy](https://github.com/feldorn/Stash-Jellyfin-Proxy)，
其版权与 MIT 条款保留在 [NOTICE](NOTICE) 与
[MIT-Stash-Jellyfin-Proxy.txt](MIT-Stash-Jellyfin-Proxy.txt)。
仓库**不包含** Emby 服务端代码、Emby 网页客户端与第三方插件页面资源；相关资源由使用者
从自己的 Emby 实例抽取（见上文）。

## 致谢

- **Stash-Jellyfin-Proxy（sjp）**：最早的 Stash→Emby 网关。本项目的 Emby 协议面与
  大部分 DTO 映射是从它逐函数搬过来再改造的（MIT）。
- **MoviePilot / MoviePilot-Frontend**：管理界面的信息架构（设置分组 + 独立整页、
  卡片式折叠高级项、侧栏由路由表派生）、主题令牌分层与响应式断点都是照它拆的，
  前端是「对着一份 MP 界面重写」的产物（后端 GPL-3.0、前端 MIT）。
- **Rustyfin**（`Sulkta/rustyfin`，AGPL-3.0）：纯 Rust、按官方 OpenAPI 规范做的
  Jellyfin/Emby 协议 clean-room 实现。核对端点形状、鉴权头与 `/socket` 行为时拿它做过对照
  （尤其是「哪些字段是客户端真正依赖的」这类问题），没有复制其代码。
- **Stash / Emby / Jellyfin**：分别提供了数据源与客户端协议的事实标准。

本项目与以上项目均无隶属关系，也未获其背书。
