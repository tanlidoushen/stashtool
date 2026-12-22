# 90 · StashDB 本地化（把 stashdb-proxy 的全量能力并入 stashtool）

> 目标仓库：stashtool 开发仓库
> 移植来源：stashdb-proxy（Go，只读参考，功能上线后可以停掉）
> 本文件是**唯一权威设计**：字段、路径、形状、分批边界都以此为准；实现与本文冲突时改实现。

---

## 阅读导航（§ 号速查，本卷很长，先按编号定位再读）

- §1 目标与非目标
- §2 移植来源盘点（Go → Python）
- §3 架构
- §4 配置（新增 `stashdb` 分组）
- §5 存储布局
- §6 API 契约（全部在管理面）
- §7 后端模块规格
- §8 前端规格
- §9 门禁（改完必跑）
- §10 分批与文件所有权（并行派活）
- §11 风险与对策
- §12 里程碑
- §13 演员详情页（本地实现，对照 stash-box 开源前端）
- §14 工作室详情页（本地实现，对照 stash-box 开源前端）
- §15 浏览页 UI 重做：照 MoviePilot 的 TMDB 查看页（2026-12）
- §16 浏览页版面重做：照 MP 发现页的「页头 → 页签 → 吸顶筛选条 → 分区 → 网格」（2026-12）
- §17 默认首页：发现流（热门 / 最新添加，2026-12）
- §18 列表加载方式：无限滚动 / 翻页可切换（2026-12）
- §19 筛选面板改「草稿 + 应用筛选」；发行日期下推上游（2026-12 用户反馈）
- §20 场景详情页 + 演员页标签筛选（2026-12 用户需求）
- §21 API Key 认证 / 演员收藏 / 折叠筛选 / 数字翻页 / 侧栏折叠（2026-12 用户需求）
- §22 演员页筛选合并 + 演员/工作室选择器重做 + 照片组（2026-12 用户需求）
- §23 主界面排序加「人气」+ 方向透传（2026-12 用户需求）
- §24 演员页排序改「面板外独立轨道」（2026-12 用户需求）
- §25 工作室详情页的场景筛选（2026-12 用户需求）
- §26 公共模式 × StashDB 浏览：图片模糊遮罩（2026-12 用户需求）
- §27 筛选控件统一重做：一张「筛选卡」骨架 + 一种 chip（2026-12 用户需求）
- §28 标签收藏改「chip 内直改」+ 卡片小字加提交数/跨性别标记（2026-12 用户需求）
- §29 卡片标题改单行省略 + 底部信息压成两行（2026-12 用户需求）
- §30 卡底第二行：工作室名太长不再挤掉日期（2026-12 用户需求）
- §31 在库同步：手动按钮 + 刮削入库增量（2026-12-13 用户反馈）
- §32 排序方向：四个排序都能切，本地排序要有加载反馈（2026-12-13 用户反馈）
- §33 演员页：一份数据排所有排序（人气移除 + 全量落盘 + 后台预取）（2026-12-13 用户需求）
- §34 演员页「TPDB 场景」页签：拿本地 Stash 的 theporndb 链接生成 TPDB 场景卡（2026-12-13 用户需求）
- §35 浏览体验增强：返回保留现场 / 增量渲染 / 快捷键 / 已看 / 常用组合 / 转码 / 预热（2026-12）
- §36 筛选「标签组」条件（2026-12-20）
- §37 详情页筛选也接「标签组」（演员/工作室场景筛选卡，2026-12-20）

---

## 1. 目标与非目标

**目标**：stashtool 内原生实现 stashdb-proxy 的浏览增强（登录、场景浏览、卡片、筛选/排序/窗口服务、图片缓存、标签搜索、在库索引、收藏标签、快捷标签本地面板），管理界面新增「StashDB 浏览」一整页。运行时不依赖 8900 那个 Go 进程。

**非目标（明确不做）**：

- stashdb.org 整站反代、HTML 注入、原站 React 页面增强（`reverseHandler` / `enhance.js` 注入路径）；
- `/graphql` 透传（客户端可直连官方站，本项目不提供通用 GraphQL 代理）；
- stashdb 写操作（编辑、投票、提交）；
- javdb-proxy 的任何能力（那是另一个项目）；
- Emby 协议面（`:8096`）暴露本功能：新端点只在管理面（`ADMIN_PORT`），Emby 面对应路径一律 404。

**唯一允许的"降级"**：`quickTags`（快捷标签全量语料）默认空配置；未配置时页面上没有对应按钮，其它功能不受影响。

---

## 2. 移植来源盘点（Go → Python）

| Go 文件 / 段 | 职责 | Python 目标 |
|---|---|---|
| `auth.go`（loginManager） | 用户名+密码 → `POST /login` 表单 → `Set-Cookie: stashbox=…`；6h 续期、失败 5min 退避；**初次也进循环** | `stashdb/client.py` |
| `main.go` graphqlFetch | 带 Cookie/Origin/Referer/UA 的 GraphQL POST，`Accept-Encoding` 不压缩 | `client.py` |
| `main.go` buildPrefetchQuery / validPrefetchFilter | 由前端拼好的 filter 串构造 queryScenes | `queries.py`（**改为结构化 scope → 白名单拼串**） |
| `main.go` crawlRange / loadRangeCached / prefetchCache | 按 250 条/页抓取一段（并发 4），磁盘窗口缓存（默认 TTL 24h、2000MB） | `window.py` |
| `main.go` winEntry / buildWinEntries | 派生字段（女演员/男演员/胸型/无年龄/最年轻年龄/提交数/日期键） | `window.py` |
| `main.go` windowHandler | 过滤 + 排序 + 分页，返回当前页切片与窗口元信息 | `window.py` + `api.py` |
| `main.go` tagIndex / searchTagUpstream / searchTagsHandler / resolveTagsHandler | 本地 Stash 全量标签索引（中文/别名/ stash_id/scene_count）+ stashdb `searchTag` 兜底 | `tags.py` |
| `main.go` sceneIndex / resolveScenesHandler / refreshScenesHandler | stashdb 场景 id → 本地场景 id（`stash_ids` 里的 stashdb.org 条目） | `local_index.py` |
| `main.go` favTagStore / favTagsHandler | 收藏标签 JSON 存储（tmp+rename 原子写） | `favtags.py` |
| `main.go` searchConfigHandler | 磁力/全局搜索 URL + `tagSearch{cloudFallback, limit}` 下发 | `api.py`（从 settings 读） |
| `main.go` proxyHandler（`/images/`、`/flag/`、`/favicon/`） | 图片/国旗/favicon 磁盘缓存代理（TTL/容量、单飞、`X-Cache-Status`） | `assets.py` |
| `quicktags.go` 全文件 | 快捷标签全量语料：三层同步（首次全量 / 周期增量 / 每日对账）、偏移索引、本地窗口、字段剥离 | `quicktags.py` |
| `transport.go` resilientTransport | 代理为主 / 直连兜底，请求可重放才重试 | `client.py`（简化为「按配置顺序尝试，网络错误换另一条」） |
| `web/card-renderer.js` | 卡片 HTML（指纹条/演员头像/年龄/胸型/国旗/外链） | `admin-ui/src/stashdb/card.js`（1:1 移植） |
| `web/sorter.js` / `toolbar.js` / `pagination.js` / `prefetch.js` | 视图状态、工具栏、分页、窗口查询 | `admin-ui/src/stashdb/useStashdbView.js` + `StashdbToolbar.vue` + `StashdbPager.vue`（语义 1:1，实现为 Vue） |
| `web/styles.js` + Bootstrap 类 | 卡片样式 | `admin-ui/src/stashdb/cards.css`（Bootstrap 子集，作用域 `.sdb-root`） |

**参考基线数**（用于验收对照，Go 侧实测）：`queryScenes(text:"riley reid")` → total **360**；`searchTag("anal")` 首条 `Anal Creampie`；`/images/<id>?maxheight=200` → `image/webp`（stashdb 会转码）。

---

## 3. 架构

```
浏览器 (管理面 :8097)
  #/stashdb  ──► /admin/api/stashdb/*  ──┐
                 /admin/api/stashdb/img  │
                                         ▼
                            stashtool/stashdb/ (async, httpx)
                              client ── 登录/会话 ──►  stashdb.org /graphql /login /images
                              window ── 窗口缓存(磁盘+LRU内存) ──┘
                              tags / local_index ──► 本地 Stash GraphQL (已有 StashClient)
                              quicktags ── JSONL 语料 + 后台调度
                              assets ── 图片/国旗/favicon 磁盘缓存
```

- **只在管理面注册**：`create_app(mode in ("all","admin"))` 时 `include_router(build_stashdb_router())`；`mode=="emby"` 时 `/admin/stashdb*` 由现有 admin 404 分支覆盖。管理面与 Emby 面共享同一进程与 Settings，所以缓存/会话只有一份。
- **并发**：全部 `httpx.AsyncClient`；分页抓取 `asyncio.Semaphore(4)`；磁盘读写 `asyncio.to_thread`；窗口派生在事件循环内做（单窗口 ≤5 万条，纯 CPU 约几十毫秒）。
- **不新增强依赖**：`httpx`（已有）、`asyncio`、`json`、`hashlib`。图片缓存不引 Pillow 处理（stashdb 已给 `image/webp`，原样透传 Content-Type）。
- **错误不静默**：上游 401/未登录/未配置分别返回可识别的 JSON，不返回空列表（这条是 stashtool 与 sjp 的既有纪律）。

---

## 4. 配置（新增 `stashdb` 分组）

`GROUPS` 追加 `{"id": "stashdb", "name": "StashDB 浏览"}`；`SECTION_OF['stashdb'] = 'page'`，**全部字段进 `PAGE_MANAGED_KEYS`**（在 StashDB 页面内编辑，设置页不重复渲染）。

| key | 标签 | type | 默认 | 说明 |
|---|---|---|---|---|
| `STASHDB_URL` | 站点地址 | url | `https://stashdb.org` | 不带 `/graphql`；支持换 stash-box 实例 |
| `STASHDB_API_KEY` | API Key | password | `` | 站点账号页生成，走 `ApiKey` 请求头；浏览/图片/收藏共用；GET 掩码 `******` |
| `STASHDB_PROXY` | 回源代理 | text | `` | 如 `http://proxy.local:7890`；留空=直连 |
| `STASHDB_PREFER_PROXY` | 代理优先 | bool | true | true=代理为主直连兜底；false=直连为主代理兜底 |
| `STASHDB_VERIFY_TLS` | 校验 TLS | bool | true | |
| `STASHDB_IMAGE_TTL_DAYS` | 图片缓存天数 | int | 30 | 0=不缓存 |
| `STASHDB_IMAGE_CACHE_GB` | 图片缓存上限(GB) | int | 10 | 超限按 mtime 删最旧 |
| `STASHDB_WINDOW_TTL_HOURS` | 窗口缓存时长(小时) | int | 24 | 场景窗口落盘 TTL |
| `STASHDB_WINDOW_CACHE_MB` | 窗口缓存上限(MB) | int | 2000 | |
| `STASHDB_REFRESH_MINUTES` | 本地索引刷新(分钟) | int | 60 | 标签/场景索引 TTL |
| `STASHDB_LOCAL_MATCH` | 本地库比对 | bool | true | 关掉则「在库」筛选与角标全不出现 |
| `STASHDB_PLAYER_URL` | 本地播放地址 | url | `` | 空=用 `STASH_URL`；「在库」卡片点击跳这里 |
| `STASHDB_DEFAULT_PER_PAGE` | 每页条数 | int | 40 | 前端首次进入的 perPage |
| `STASHDB_TAG_SEARCH` | 标签搜索行为 | json | `{"cloudFallback": false, "limit": 0}` | `limit=0` 不限制 |
| `STASHDB_SEARCH_LINKS` | 磁力/全局搜索 | json | `{"magnetUrl": "", "globalSearchUrl": ""}` | 空=卡片不渲染对应按钮 |
| `STASHDB_QUICK_TAGS` | 快捷标签 | json | `[]` | `[{key,name,label,syncCron,reconcileCron,enabled}]`（cron 5 字段，留空=该档不自动），见 §7.8 |

写入口径（`settings.py` 新增校验，禁止静默接受坏值）：

- `STASHDB_URL`/`STASHDB_PLAYER_URL`：必须以 `http(s)://` 开头、不带路径查询串（站点地址末尾斜杠去掉）；`STASHDB_URL` 不以 `/graphql` 结尾（自动剥掉）。
- `STASHDB_TAG_SEARCH`：dict；`cloudFallback` 布尔；`limit` 整数 ≥0。
- `STASHDB_SEARCH_LINKS`：dict，只接受 `magnetUrl`/`globalSearchUrl` 两个 http(s) 键。
- `STASHDB_QUICK_TAGS`：list[dict]；`key` 唯一且 `[a-z0-9_-]+`；`name` 必填；`syncCron`/`reconcileCron` 为 5 字段 cron（分 时 日 月 周）或空串（该档不自动），旧 `syncHours`/`reconcileHours` 收下并换算成近似 cron 写回；`enabled` 布尔默认 true；`tagId` 只由后端解析后写回（不手填）。

---

## 5. 存储布局

```
{config}/stashdb/
  session.json                 # {cookie, updated_at}（自动登录成功时落盘，重启可复用）
  fav-tags.json                # [{id, name, addedAt}]
  quick-tags/<key>.jsonl       # 每行一个场景 JSON，按 updated_at DESC
  quick-tags/<key>.meta.json   # {tagId, total, syncedAt, reconciledAt, capped}
  cache/windows/<md5>.json     # {scope, from, count, total, scenes[], syncedAt}
  cache/images/<sha1>.<ext>    # 二进制 + <sha1>.json 元数据 {ct, saved_at}
```

- 所有写入 tmp+rename；启动清理 `*.tmp`。
- 清理端点：`POST /admin/api/stashdb/cache/clear?kind=images|windows|quick|all`。
- 发布口径：`{config}/` 本来就 gitignore，新目录无需额外规则；`publish.toml` 只需确认新代码没有内网 IP（见 §11）。

---

## 6. API 契约（全部在管理面）

前缀 `/admin/api/stashdb`。**所有形状照 Go 侧字段名 1:1**（前端可移植、可与旧代理对拍）。鉴权沿用 `check_admin`（`X-Admin-Token` 或 `api_key` 查询串；`ADMIN_AUTH_ENABLED` 关闭时免 token）。

| 方法 | 路径 | 请求 | 响应要点 |
|---|---|---|---|
| GET | `/config` | — | `{enabled, base, loggedIn, localMatch, playerUrl, perPage, tagSearch{cloudFallback,limit}, search{magnetUrl,globalSearchUrl}, quickTags:[…], imageBase}` |
| POST | `/auth/verify` | `{apiKey?}`（空=验配置里已存的 Key） | `{ok, loggedIn, me?, error?}`；旧路径 `/auth/login` 同义保留 |
| GET | `/auth-status` | — | `{enabled, loggedIn, lastAt, lastErr, cookiePrefix}` |
| POST | `/window` | 见下 | 与 Go `/api/window` 同形 |
| POST | `/prefetch` | `{scope, sort, from, count}` | `{scope, from, count, total, fetched, truncated, scenes, syncedAt, cached}` |
| GET | `/tag-search?q=&limit=` | — | `{enabled, results:[{id,localId,zh,en,orig,aliases,sceneCount,mapped}]}` |
| GET | `/tags/resolve?names=a,b` | — | `{enabled, results:[{name, zh, isAlias, found}]}` |
| GET | `/fav-tags` | — | `{tags:[{id,name,addedAt}]}` |
| POST | `/fav-tags` | `{id, name}` | `{tags:[…]}` |
| DELETE | `/fav-tags?id=` | — | `{tags:[…]}` |
| POST | `/refresh-scenes` | — | `{ok, count}` / `{enabled:false}` |
| POST | `/resolve-scenes` | `{ids:[stashdb scene id]}` | `{results:[{id, found, localId?, url?}]}` |
| GET | `/quick-tags` | — | `{enabled, tags:[{key,name,label,ready,total,loaded,capped,syncedAt,reconciledAt,error}]}` |
| POST | `/quick-tags/sync` | `{key, full?:bool}` | `{ok, key, full, total}` |
| GET | `/img/{image_id}?maxheight=` | — | 图片字节；`X-Cache-Status: HIT|MISS`；`Cache-Control: public, max-age=86400` |
| GET | `/flag/{cc}.svg` | — | SVG 字节（flagcdn 回源，缓存） |
| GET | `/favicon/{host}` | — | 图标字节（DDG/站点 favicon 回源，缓存） |
| POST | `/cache/clear` | `?kind=` | `{ok, cleared}` |

### 6.1 `/window` 请求（**结构化，不再是 GraphQL 串**）

```json
{
  "scope": {
    "text": "riley reid",
    "tags": ["<uuid>", "..."],
    "tag_modifier": "ALL",
    "performers": ["<uuid>"],
    "studios": ["<uuid>"],
    "favorites": null
  },
  "view": {
    "method": "default|age|submissions|date",
    "direction": "desc|asc",
    "genderRules": [],           // 演员条件：[{gender, op, value}]，多条 AND；空 = 不限制
    "compositions": [],          // 上一版「场景构成」白名单：仅为兼容保留，前端已不再发
    "hideNoFemale": false, "hideNoMale": false,   // 更早的两个布尔开关：同样只为兼容保留
    "breast": "none|natural|fake",
    "hideYoungFemaleAge": 0, "femaleAgeMin": 0, "femaleAgeMax": 0,
    "noAgeFemale": "none|hide|only",
    "releaseFrom": 0, "releaseTo": 0,
    "localFilter": "none|hide|only"
  },
  "from": 0, "count": 1000, "all": true, "refresh": false,
  "page": 1, "perPage": 40,
  "localKey": "", "extraTags": [], "tagModifier": ""
}
```

服务端把 `scope` 规范化（去重、排序、只留白名单键）后 `md5(json.dumps(...,sort_keys=True))` 作为缓存 key 的 scope 段；`filter` 由 `queries.build_scene_filter(scope)` 生成（标签 modifier → `INCLUDES_ALL|INCLUDES|EXCLUDES`，演员/工作室 → `INCLUDES`，文本 → `text:`，收藏 → `favorites:`）。

### 6.2 `/window` 响应（与 Go 一致）

```json
{"scope":"<md5>","from":0,"to":1000,"count":1000,"total":12345,"fetched":1000,
 "truncated":true,"cached":false,"syncedAt":1699999999,
 "window":{"N":1000,"K":13,"k":1},
 "page":1,"perPage":40,"filteredTotal":812,"sort":"default","scenes":[{...}]}
```

`localKey` 非空时响应额外带 `local:true`、`localKey`、`quick:{key,name,label,tagId,total,loaded,capped}`、`reconciledAt`，语义见 §7.8。

错误形状（HTTP 200 + 明确字段，前端据此提示，不显示成"0 条"）：

| 场景 | 响应 |
|---|---|
| 未配置站点/凭据且无 cookie | `{"error":"not_configured"}` + `detail` 文案 |
| 会话失效且续期失败 | `{"error":"not_authorized"}` |
| 上游 GraphQL/网络失败 | HTTP 502 `{"error":"upstream_failed","detail":…}` |
| 本地面板未就绪 | `{"local":true,"localKey":…,"error":"quick_not_ready"}`（前端回落上游窗口，与 Go 同） |

---

## 7. 后端模块规格

### 7.1 `stashdb/client.py`

```python
class StashDBError(RuntimeError): ...
class StashDBSession:
    def __init__(self, settings): ...
    @property api_key -> str                 # STASHDB_API_KEY
    def enabled() -> bool                    # 有 Key 才算可用
    async def graphql(self, query, variables=None) -> dict   # 返回 data，带 ApiKey 头
    async def verify(self) -> dict           # me { id name }，验证并记录账号
    async def migrate_legacy_credentials() -> bool
    def status() -> dict                     # auth-status 形状（keyMask/me/lastErr）
    async def start(); async def stop()
```

要点：

- **只走 API Key**：请求头 `ApiKey: <key>`（头名就是 `ApiKey`，不是 `Authorization`）。
  同一把钥匙覆盖 GraphQL、`/images/*` 与收藏写入，所以不再保存账号密码、没有 6 小时续期循环。
- 启动时 `migrate_legacy_credentials()`：若配置里还有旧的 `STASHDB_USERNAME/PASSWORD/COOKIE`
  而 `STASHDB_API_KEY` 为空，就用旧凭据登录一次、`me { api_key }` 取回 Key、写入配置并
  `drop_keys()` 清掉旧键；任一步失败保持原状（下次启动再试）。
- 401/403 或 GraphQL `not authorized` 一律翻成 `StashDBError("not_authorized")`，**不自动重登**。
- 回源头：`Origin`/`Referer`、`Content-Type: application/json`、`User-Agent: Mozilla/5.0 (stashtool)`；
  `Accept-Encoding: identity`（错误体要能直接看）。
- 主备回源同前：按 `STASHDB_PREFER_PROXY` 决定先代理还是先直连，网络错误/502/503/504 换另一条重试一次；
  连续 3 次失败切「备用优先」，5 分钟后试探回主路径。

### 7.2 `stashdb/queries.py`

单一真相源：

- `SCENE_FIELDS`（与 `prefetchSceneFields` 逐字段一致，见 §2 基线；新增字段在这里加，前端 `card.js` 同步）。
- `build_scene_filter(scope: dict) -> str`：白名单字段（`text|tags|performers|studios|favorites`），字符串值做 JSON 转义（`json.dumps` 保证引号），拒绝任何含 `{`/`}`/`mutation`/`__` 的原始输入；tags 为空列表时**不加条件**（等于不过滤），但 `tag_modifier=EXCLUDE` 且 tags 为空要报 400（否则语义静默反转）。
- `build_prefetch_query(filter, sort_field)`：`SORT_WHITELIST = {DATE,TITLE,TRENDING,POPULARITY,CREATED_AT,UPDATED_AT,DURATION}`，其余回落 `UPDATED_AT`；`direction` 由调用方给（窗口固定 DESC）。
- `build_search_tag_query` / `build_find_performers` / `build_find_studios`（前端 scope 联想用；也要走这里，不散落）。
- 单元可测：给定 scope → 期望串（覆盖空/单值/多值/EXCLUDE/转义）。

### 7.3 `stashdb/window.py`

常量与 Go 一致：`BATCH=250`、`MAX_ALL=50000`、`ALL_FALLBACK=20000`、`WIN_STORE_MAX=4`、`PER_PAGE_MAX=1000`。

- `crawl_range(filter, sort_field, from, count, all)`：先抓首页拿 total；`all and from==0` 时按上限自适应；其余页 `Semaphore(4)` 并发；单页失败只记日志不整体失败。
- `load_range_cached(scope_id, filter, sort_field, from, count, all, refresh)`：磁盘缓存 key = `md5(scope_id|filter|sort|from|count)`；TTL `STASHDB_WINDOW_TTL_HOURS`；命中续期（touch mtime）；容量超 `STASHDB_WINDOW_CACHE_MB` 按 mtime 删最旧。
- `WinEntry`：`raw,id,has_female,has_male,has_natural,has_fake,no_age_female,youngest_age,submissions,date_key`；构造规则逐条照 `buildWinEntries`：**女演员 = `FEMALE` + `TRANSGENDER_FEMALE`**（`FEMALE_GENDERS`，卡片上跨性别女也按女显示，只算 `FEMALE` 会把带跨性别女的场景整条筛掉）；**男演员只算 `MALE`**（跨性别男不计，沿用原版口径）；按性别记人数（`n_female/n_trans_female/n_male/n_trans_male/n_other_gender/n_no_gender/n_performers`），
  「演员条件」按 `gender` + `op`(gte/eq/lte) + `value` 过滤、多条 AND（`view.genderRules`，最多 6 条；
  字段口径：`female_all`=女+跨性别女、`male_all`=男+跨性别男、`female`/`male` 只算对应枚举、
  `other_gender`=非二元/间性/UNKNOWN、`unknown`=上游没录性别、`any`=演员总数）；
  另派生互斥的 `composition`（`both/female_only/male_only/other`）供旧字段换算，测例断言旧布尔开关与新条件等价；非男方参与胸型；女演员缺生日或年龄算不出 → `no_age_female=True` 且不参与 youngest。
- `parse_date_parts` / `date_sort_key` / `age_at_scene`：**必须容忍 `1996`、`1996-05`**（缺省月日=1），与 JS `new Date()` 同口径；这是 Go 侧专门修过的漏筛选坑。
- `apply_view(entries, view) -> list[int]`：过滤顺序与 Go 一致（hideNoFemale → hideNoMale → breast → release → 年龄 → noAgeFemale → localFilter）。
- `sort_indices(indices, entries, method, direction)`：`age` 双向（asc = 最年轻在前，无年龄恒末尾）、
  `submissions` 双向（desc = 最多在前）、`date` 双向（`date_key==0` 恒排末尾）、其它保持窗口序（UPDATED_AT DESC）。
  方向为空串的老调用按自然方向（age asc / submissions desc）；`normalize_view` 在**没给** direction 时
  也补自然方向，避免「选年龄」继承上一次的 desc。
- `window_meta(from, count, total)`：`N=count,K=ceil(total/N),k=from//N+1`，防 0 除。
- 端点流程：内存 LRU 窗口 → 磁盘缓存 → 抓取；`localFilter` 需要本地索引时调 `local_index.resolve` 批量判断。
- **单标签自动接管语料（`_corpus_key_for_scope`）**：`localKey` 为空、但 scope 恰好是「一个已有本地语料的标签」（无关键词/演员/工作室/收藏、单个标签、非 EXCLUDE 态）时，
  `query()` 直接把请求转给 `QuickTagStore.local_window`（回包标 `autoLocal: true`）。这样在「全部」页签用标签筛选也拿到**整份语料上的真值**与后端分页，
  而不是「已抓窗口」（默认 1000 条）内的命中数——实测示例标签A +「隐藏无女演员」：改前 786（1000 条窗口内），改后 131,293（真值），单页 33–69ms。
  语料没就绪/查找失败 → 回落到原上游窗口路径，行为不变；多标签、带演员/工作室/关键词、EXCLUDE 仍走上游（语料表达不了并集/排除）。

### 7.4 `stashdb/assets.py`

- `fetch(kind, key)`：`kind in {img, flag, favicon}`；磁盘 key = `sha1(kind:key:query)`；命中且未过 TTL 直接回字节 + `X-Cache-Status: HIT`；否则回源（`img` → `{STASHDB_URL}/images/{id}?maxheight=…`，`flag` → `https://flagcdn.com/{cc}.svg`，`favicon` → `https://icons.duckduckgo.com/ip3/{host}.ico` 失败回落 `https://{host}/favicon.ico`），写盘并回 `MISS`。
- 单飞：`dict[key, asyncio.Lock]`，锁内复查缓存（防击穿）。
- 非 200 不缓存，原样透传状态码（`flag`/`favicon` 失败给 1×1 透明 PNG 或 404，前端 `onerror` 已处理）。
- 容量控制：每次写入后每 5 分钟最多跑一次 `enforce()`（后台任务），按 mtime 删到上限内。
- `Content-Type` 原样透传（stashdb 的 `image/webp` 常见）；`Cache-Control: public, max-age=86400`。

### 7.5 `stashdb/tags.py`

- `sync_all()`：拉本地 Stash `findTags(filter:{per_page:-1}){ id name aliases scene_count stash_ids{endpoint stash_id} }`；只认 `stashdb.org` 映射；建三张表 `by_name`/`by_alias`/`search_terms`；`stashdbName` 映射（`stashdb tag id → 英文原名`）从**本地 Stash 标签的 stash_id + 英文别名**推导（不再依赖 Go 侧 `data/stashdb-tags.json` 快照；若文件存在则作为补充来源）。
- `search(q, limit)`：子串匹配主名/别名；排序「有映射 > 前缀命中 > scene_count 降序 > 名字短 > 字典序」；**同一标签多词命中必须合并**（`seen` 下标，任一前缀即 prefix，展示词取最短），否则排序抖动。
- `resolve(name)` / `lookup(name)`。
- `merged_search(q, limit)`：本地命中 + （`cloudFallback` 开时）`searchTag` 兜底，按 `id or localId` 去重，本地优先；云端结果回填 `zh`（本地别名反查）。
- 单飞刷新 + TTL `STASHDB_REFRESH_MINUTES`；刷新失败保留旧索引（不清空）。

### 7.6 `stashdb/local_index.py`

- `sync_all()`：`findScenes(scene_filter:{}, filter:{per_page:-1}){ scenes { id stash_ids{endpoint stash_id} } }`（28k 场景约 3s，`timeout=120`）；只收 `stashdb.org`。
- `resolve(stashdb_id) -> local_id | None`；`ensure_fresh()`（TTL 同 §7.5，单飞）；`force_refresh() -> count`。
- `play_url(local_id)`：`STASHDB_PLAYER_URL` 或 `STASH_URL` + `/scenes/{id}`。
- `note_scene(local_id, stash_ids) -> added`：**刮削写库后的增量并入**（`scrape/worker.py` 的 `_note_local_index`，写库成功 → 只查这一条场景的 `stash_ids` → 并进内存映射）。没有它的话，TTL（默认 60 分钟）内刚入库的场景在浏览页里还是「不在库」，「隐藏已在库」会漏。口径：只收 `stashdb.org`、先到先得（与 `sync_all` 一致）；索引还没建过时**不半建**（`ready=False` 时直接返回，交给下一次 `ensure_fresh()` 建全量，半份索引会让隐藏漏掉其它场景）。
- ⚠️ 索引必须在**绕过公共模式**的前提下取全量（`stashtool/emby/public_filter.py` 的 `public_bypass()` 包住），否则公共模式开着时索引只有子集、在库标记大面积缺失。
- ⚠️ worker 里取运行时用 `stashdb.runtime.bind(settings)`——`runtime.of()` 只吃 FastAPI `request`（`of(Settings())` 会在 `request.app` 上抛 `AttributeError`，实测踩过）。

### 7.7 `stashdb/favtags.py`

同 Go：`load/all/add/remove`，`id` 去重、原子写、损坏回退空列表、`addedAt` 时间戳。

### 7.8 `stashdb/quicktags.py`（最重）

数据形状与 Go 一致：

- `<key>.jsonl` 每行一个场景 JSON（`prefetchSceneFields` + 额外 `tags{id}` 交集用），按 `updated_at` DESC。
- `<key>.meta.json`：`{tagIds, tagMatch, total, syncedAt, reconciledAt, capped}`（标签组；旧 `{tagId}` 兼容读）。
- 标签组（2026-12-20）：一个语料 = 多个 StashDB 标签 `tagIds[]` + `tagMatch` = `OR`（任一出现）/ `AND`（全部出现）；
  上游 `queryScenes.tags` 用 `INCLUDES` / `INCLUDES_ALL`。配置项 `STASHDB_QUICK_TAGS` 条目：
  `{key,name,label,syncCron,reconcileCron,schedule,enabled,tagIds[],tagMatch,maxItems?}`（旧 `tagId` 收下并归一成 `tagIds:[id]`；旧 `syncHours`/`reconcileHours` 迁移期换算成 cron）。
  `QUICK_DEFAULT_MAX` 调到 **300000**（150 个示例标签A/肛门标签 OR 实测 244,699 条）。元字段 `tagIds/tagMatch` 与配置不一致的磁盘语料不加载（等重抓）。
- 单标签语料才会把该 tag id 登记进 `by_tag_id`（浏览页只选一个标签时自动走本地）；多标签组不登记。
- 内存索引只存 `(offset, length, id(16B uuid), updated, hasFemale, hasMale, hasNatural, hasFake, noAgeFemale, youngest, submissions, tags[interned uint32])`，当页按偏移回读（16.5 万条 ≈ 112MB 常驻；**禁止整份 JSON 驻留**）。
- 三层同步：首次全量（4 路流水线按页写，边写边建索引）→ 周期头部增量（`UPDATED_AT` DESC 逐页比对，连续 N 页无新/无改动即停）→ 每日全量对账重写压实（清掉被移出标签的场景）。写 `.tmp` 原子替换，启动清理残留。
- `local_window(req)` 语义逐条照 `localWindow`：`extraTags` → interned id（未见过的标签给一个永不命中的占位 id）；modifier `ALL/OR/EXCLUDE`；其余过滤与排序复用 `window.apply_view`/`sort_indices`（**同一实现**，不要第二份）；分页；返回场景前剥掉 `tags` 字段（字节级去字段，保持与上游响应逐字段一致）。
- **`scope` 兜底（不能静默忽略）**：本地面板不读 `scope`，所以 `extraTags` 为空而 `scope.tags` 有值时，按「`scope.tags` 去掉语料标签自己」当额外标签、标签关系也取 `scope.tag_modifier`。
  单标签语料才去掉自身（语料全是带该标签的场景）；**标签组语料**的组员标签不是每场都带齐（OR 组），照常当额外标签交集，EXCLUDE 组员也本地可算。
  没有这层时，前端只把条件写进 `scope.tags` 就会「筛选看起来没生效」（条数一点不变）——2026-12 实测：示例标签A页签里加「示例标签B」全包含，改前 168,151、改后 22,170。
- **本地表达不了的 scope 一律回 `quick_not_ready`**（让前端回落上游窗口，宁慢也不错）：`scope.text` 非空、`performers`/`studios` 非空、`favorites` 非 null、
  以及「任一（OR）+ 额外标签」（并集范围比语料大：示例标签A ∪ X ⊃ 示例标签A）。本地索引里只有派生字段与标签 id，关键词/演员/工作室根本没索引。
- 未命中语料（未知 key/未就绪/`localKey` 指向别处）：回 `{local:true,error:"quick_not_ready"}`，前端回落上游窗口（与 Go 一致）。
- 后台调度：`asyncio.create_task` 的调度器，启动即决定该抓哪一档；`sync` 端点支持 `full=true` 强制全量。
  ⚠️ 开发期热重载盯的是**整个 `stashtool/` 目录**（`app.py::_supervise` 用 watchfiles），所以改 `.py`、甚至 `npm run build` 写 `stashtool/webui/`
  都会重启进程：正在跑的全量/对账会被打断（`.tmp` 清掉、下一轮从头再来）。要跑 16 万条级别的对账就别在期间改代码。
- 安全：`resolve_tag_id` 用 `tags.lookup(name)` 取本地标签的 stashdb id；取不到用 `searchTag`；都没有则报错（不静默用空 tag）。

### 7.9 `stashdb/api.py`

- `build_stashdb_router() -> APIRouter(prefix="/admin/api/stashdb")`；每个端点首行 `_guard(request)`（复用 `stashtool.admin.api` 的 check_admin 逻辑，抽成公共函数）。
- 事件循环保护：任何同步磁盘/CPU 大于 ~50ms 的调用走 `asyncio.to_thread`。
- 图片端点**不接受 `maxheight` 之外未知参数**；`maxheight` 限制 16..2000。
- 统一异常处理：`StashDBError("not_authorized"|"not_configured")` → 200 + `{error}`；其它 → 502 `{error:"upstream_failed",detail}`。

---

## 8. 前端规格

### 8.1 登记

- `admin-ui/src/routes.meta.js`：`NAV_GROUPS` 保持 `['总览','系统']`；新增 `{ path: '/stashdb', name: 'stashdb', title: 'StashDB 浏览', group: '总览', feature: 'stashdb', icon: 'search' }`（放在 `/gateway` 之后）。
- `stashtool/admin/api.py` 的 `FEATURES` 追加 `{"id":"stashdb","name":"StashDB 浏览","status":"ready","route":"stashdb"}`。
- `admin-ui/src/router.js` 的 `COMPONENTS` 追加 `stashdb: page(() => import('./pages/StashDB.vue'))`。
- `admin-ui/src/config-ui.js`：`SECTION_OF.stashdb = 'page'`；`PAGE_MANAGED_KEYS` 加入 §4 全部键。

### 8.2 页面信息架构

`pages/StashDB.vue`（只读 `store`，不 props 穿透）：

```
page-head  「StashDB 浏览」+ 状态胶囊（已登录/未登录 · 本地库 在库 N）
连接卡（未配置或未登录时才显示，默认折叠）：站点地址/账号/密码/代理 + 「登录」按钮 + 错误提示
搜索行：文本框（Enter 搜索）+ 作用域 chips（标签/演员/工作室，可删）+ 「标签筛选」多选下拉（含收藏标签）
工具栏（StashdbToolbar）：排序段（默认/年龄/提交数/发行日期↑↓）｜演员条件（字段+比较符+人数，多条 AND；预设：排除男同 / 只看男女都有 / 排除女同）+ 胸型/年龄区间/隐藏未成年年龄/无年龄女演员/发行日期区间｜本地段（在库：全部/隐藏已有/只看在库）｜快捷标签段（若配置）｜动作（全量窗口开关 + 每页条数 + 刷新）
状态栏：命中 N 条 · 已加载区间 · 同步时间（固定宽度占位，防抖）
卡片网格：StashdbCard（§8.3），`grid-template-columns: repeat(auto-fill, minmax(260px, 1fr))`
分页：页码 + 上一页/下一页 + 每页下拉（20/40/60/120/250/500/1000 + 自定义）
```

- URL 深链：`#/stashdb?q=&tags=&tagmod=&group=&performers=&studios=&page=&perPage=&sort=&dir=`（`group` = 筛选标签组 key），刷新/分享可复原；作用域与筛选状态同时写 localStorage（键沿用 `sewf_*`，新键 `sewf_tag_group`，与旧代理一致）。
- 响应式：≥1024 三列以上；768 两列；≤640 单列、工具栏分组纵向堆叠、搜索行输入 16px、触控目标 ≥44px。
- 深色主题只用语义令牌（`--surface/--fg/--border/--primary`），卡片自己的品牌色属于内容层，允许用固定色值（指纹条/头像渐变与旧代理一致）。

### 8.3 卡片移植 `admin-ui/src/stashdb/card.js`

- 从 `web/card-renderer.js` **逐函数搬运**（`esc/formatDuration/formatDate/getTotalSubmissions/getFingerprintColor/renderFingerprintBar/renderUrlButtons/calculateAgeAtScene/hasUnagedFemale/sortPerformers/renderPerformersList/renderCard`），只改三处：
  1. `Config.BASE_URL` → `sdb.base`（`/admin/api/stashdb`，由 `useStashdbView` 注入；`flag` 用 `${base}/flag/${cc}.svg`，图片用 `${base}/img/${id}?maxheight=400&api_key=…`）；
  2. 场景/演员/工作室详情链接 → `{STASHDB_URL}/scenes/{id}` 等（新窗口打开）；
  3. 「在库」角标与点击行为 → 本地播放地址（由 `/resolve-scenes` 的 `url` 给出）。
- 保持原 markup 与 class（`col-3`、`card`、`card-body`、`card-footer`、`text-truncate`、`float-end`…），由 `cards.css` 在 `.sdb-root` 作用域内补齐这些 Bootstrap 子集，保证视觉与旧代理一致且不污染管理界面。
- 卡片数据属性（`data-scene-id/data-fingerprint-count/...`）全部保留：DOM 级过滤与调试依赖它们。

### 8.4 视图状态 `admin-ui/src/stashdb/useStashdbView.js`

- 导出 `state`（reactive）+ 方法：`setSort/setDirection/toggleHideNoFemale/toggleHideNoMale/setBreast/setAgeRange/setHideYoungFemaleAge/setNoAgeFemale/setReleaseRange/setLocalFilter/setPerPage/setPage/togglePrefetch/applyScope`。
- `buildWindowBody()` 生成 §6.1 请求体（`scope` 结构化，`view` 字段名与 Go 完全一致）。
- 持久化键沿用：`sewf_sort_method`、`sewf_sort_direction`、`sewf_hide_no_female`、`sewf_hide_no_male`、`sewf_breast_filter`、`sewf_female_age_min`、`sewf_max_female_age`、`sewf_hide_young_female_age`、`sewf_no_age_female`、`sewf_release_from`、`sewf_release_to`、`sewf_local_filter`、`sewf_per_page`、`sewf_prefetch_enabled`、`sewf_prefetch_count`、`sewf_tag_filter`、`sewf_quick_tags`。
- 日期区间输入沿用旧规则：起始端不足补段首、结束端不足补段末（`2019` → `2019-01-01` / `2019-12-31`），非法输入只标红不改状态。

---

## 9. 门禁（改完必跑）

| 脚本 | 覆盖 |
|---|---|
| `scripts/verify_stashdb_window.py` | `httpx.MockTransport` 假上游：scope→filter 串、窗口对齐、全爬自适应、派生字段、七类过滤、四种排序/方向、分页与窗口元信息、磁盘缓存命中/刷新、0 条不崩、错误形状 |
| `scripts/verify_stashdb_tags.py` | 标签索引（主名/别名/映射/scene_count）、搜索排序与去重确定性（同查询 5 次一致）、中文单字、limit=0、云端合并与本地优先、resolve、收藏标签 CRUD/原子写/损坏回退 |
| `scripts/verify_stashdb_assets.py` | 缓存 HIT/MISS/单飞/非 200 不缓存/TTL/容量清理/Content-Type 透传 |
| `scripts/verify_stashdb_quick.py` | JSONL 索引、本地窗口语义（ALL/OR/EXCLUDE + 全量过滤组合）、字段剥离、增量追写、对账压实、未就绪回落 |
| `scripts/verify_stashdb_live.py` | **与在跑的 Go 代理对拍**（需凭据+网络，手动跑）：同一 scope/view 的 `total` + 前 3 页 `id` 序列逐条相等；`/img/<id>?maxheight=200` md5 相等；`searchTag` 首条相等；`resolve-scenes` 结果集相等 |
| `scripts/verify_smoke.py`（增补） | `/admin/api/stashdb/config` 形状；`/window` 零结果 200；Emby 面 `/admin/api/stashdb/config` 404；`/admin` 页面 200 |
| `scripts/check_ui_coverage.py` | 新分组/字段/feature/路由双向一致 |
| 前端 | `cd admin-ui && npm run build`；随后**视觉验收**：桌面 1440 / 平板 768 / 手机 390 + 深色主题截图交 `vision_analyze`，并用几何断言查溢出（`right > innerWidth` + 同类元素矩形相交） |

`verify_stashdb_live.py` 的判定口径：**只比结构与 id 序列**，不比派生排序的并列名次（上游 `updated_at` 排序在两次抓取间可能微动，比对前先对同一条请求取代理缓存：加 `refresh=false` 且代理已缓存过）。

---

## 10. 分批与文件所有权（并行派活）

> 规则：每批**只许改自己列出的文件**；跨批需要的常量/形状先在 §6/§7 定好，不许改别人的文件。父级负责集成、跑全量门禁、前端构建与视觉验收。

| 批 | 内容 | 独占文件 | 验收 |
|---|---|---|---|
| **B1** | 配置与基础设施：settings 分组/字段/校验、`stashdb/store.py`、`client.py`（登录/会话/主备回源）、`runtime.py`、`guards.py`、`api.py` 骨架（config/auth-status/auth-login/cache-clear）、app.py 挂载、前端路由与导航登记 | `stashtool/settings.py`、`stashtool/stashdb/{__init__,store,client,runtime,guards,api,config_fields}.py`、`stashtool/app.py`、`stashtool/admin/api.py`、`admin-ui/src/{routes.meta,router,config-ui,api}.js` | `/admin/api/stashdb/config`、`/auth-status`、`/auth/login` 实测；`check_ui_coverage.py` |
| **B2** | 窗口服务：`queries.py` + `window.py` + `api_window.py` + `scripts/verify_stashdb_window.py` | 同名文件 | `verify_stashdb_window.py`（MockTransport 假上游） |
| **B3** | 资产缓存：`assets.py` + `api_assets.py` + `scripts/verify_stashdb_assets.py` | 同名文件 | `verify_stashdb_assets.py`；与代理 `/images` md5 对拍 |
| **B4** | 标签与收藏：`tags.py`、`favtags.py`、`api_tags.py`、`scripts/verify_stashdb_tags.py` | 同名文件 | `verify_stashdb_tags.py` |
| **B5** | 在库索引：`local_index.py` + `api_local.py` + `scripts/verify_stashdb_local.py` | 同名文件 | `verify_stashdb_local.py` |
| **B6** | 快捷标签：`quicktags.py` + `api_quick.py` + 后台调度 + `scripts/verify_stashdb_quick.py` | 同名文件 | `verify_stashdb_quick.py` |
| **F1** | 前端外壳：`pages/StashDB.vue`（替换骨架）、`stashdb/useStashdbView.js`、`stashdb/StashdbToolbar.vue`、`stashdb/StashdbPager.vue` | 同名文件 | `npm run build` + 浏览器实跑（文本搜索出卡片） |
| **F2** | 卡片与样式：`stashdb/card.js`、`stashdb/cards.css` | 同名文件 | node 自检（卡片 HTML 与旧代理同构）、视觉验收 |
| **F3** | 搜索/标签 UI：`stashdb/StashdbTagPicker.vue`、`stashdb/StashdbQuickTags.vue`、连接卡 `stashdb/StashdbConnect.vue` | 同名文件（F1 留插槽） | 活体：中文搜索命中、收藏增删、快捷标签切换 |
| **G1** | 门禁与文档：`scripts/verify_stashdb_live.py`（父级）、`verify_smoke.py` 增补、`docs/10` 同步、发布口径 | 同名文件 | 全部脚本通过 |
| **G2** | 发布口径：`publish.toml` 新增规则（新文件里的内网地址/路径占位）、`scripts/publish.py --check` 干净 | `publish.toml` | `python3 scripts/publish.py check` 无冲突 |

依赖：B2/B3/B4/B5/B6 依赖 B1 的 `client.py`+`store.py` 契约（§7.1/§5，不依赖 B1 的代码写完才能开工——契约在本文）；F1/F2/F3 依赖 §6 契约；G 在 B/F 之后。

**并发额度**：第一批同时派 B1、B2、B3（互不重叠）；F2（卡片移植）可与 B1 并行（纯前端、只依赖 §6 形状）。第二批派 B4、B5、F1、F3。第三批 B6（最重）与 G1、G2。

---

## 11. 风险与对策

| 风险 | 对策 |
|---|---|
| 上游 schema 演进（stash-box 版本差异） | 字段集只在一处（`queries.py`）；`verify_stashdb_live.py` 上线前后各跑一次 |
| 会话失效 | 同 Go：初次即进循环；`/auth-status` 可见；401 自动重登一次 |
| 大窗口内存 | 内存 LRU 4 个窗口 + 磁盘缓存；`MAX_ALL=50000` 上限 |
| 快捷标签 770MB 语料 | 默认空配置；同步任务串行、可中断；磁盘上限与清理端点；索引只留 112MB 常量级结构 |
| 图片缓存打爆磁盘 | 容量上限 + 每 5 分钟 enforcement；`cache/clear` 一键清 |
| 管理面被当成 Emby 面暴露 | 端点只在 admin app 注册；smoke 断言 emby 面 404 |
| 迁移期两套并存（Go 代理仍在跑） | 只读参考，端口不同；比对脚本用同一个 stashdb 会话口径即可（各自登录互不影响） |
| 发布版泄漏内网信息 | 新代码只出现 `https://stashdb.org`、`/path/to` 占位；G2 用 `publish.py check` 扫 |

---

## 12. 里程碑

1. **M1（B1+B2+B3+F1+F2）**：能搜文本/标签、出卡片与图片、排序筛选分页可用 —— 可用性闭环。
2. **M2（B4+B5+F3）**：中文标签搜索、收藏标签、在库标记与跳转 —— 与旧代理体验齐平。
3. **M3（B6）**：快捷标签全量本地面板 —— 大语料 browsing。
4. **M4（G1+G2）**：门禁齐全、发布口径干净、文档同步，Go 代理可下线。

---

## 13. 演员详情页（本地实现，对照 stash-box 开源前端）

**背景**：卡片上的演员链接原先直接跳 `{STASHDB_URL}/performers/{id}`（外站）。这一节把它改成 stashtool 自己的页面：
`#/stashdb/performer/<uuid>`，信息架构照 stash-box 开源前端 `frontend/src/pages/performers/`
（`Performer.tsx` + `components/performerInfo.tsx` + `components/scenePairings.tsx`），
字段/枚举值按旧代理 `stashdb-proxy/web/hanhua.js` 的汉化表翻成中文。**不做**编辑/合并/投票等写操作（同 §1 非目标）；唯一的写操作是**收藏/取消收藏**（见 §21.2）。

### 13.1 上游原版长什么样（对照口径）

| 区块 | stash-box 原版 | 本实现 |
|---|---|---|
| 头部 | 性别图标 + 名称 + 收藏星；`merged into` 提示 | 同（收藏星只显示，不写回）+「在 StashDB 打开」外链 |
| 信息卡 | 左栏表格：Career / Birthdate(+年龄) / Deathdate / Height / Measurements / Breast type / Nationality / Ethnicity / Eye color / Hair color / Tattoos / Piercings / Aliases；空值行不隐藏 | 同，**全部中文标签**、空值行不渲染，国籍带国旗 |
| 照片 | 右栏 `Image`（多图，灯箱，600px） | 右栏主图 + 缩略图条（点击切换，最多 12 张），点主图新窗口看原图 |
| 外链 | 信息卡下方 `HighlightedLinks` | 「链接」标签页（favicon + 站点名 + 完整 URL） |
| 标签页 | Scenes / Scene Pairings / Links / Edits | 场景 / 场景搭档 / 链接（**无 Edits**：不做写操作） |
| 场景页 | 按工作室多选筛选（父工作室分组）+ 场景网格 40/页 | 工作室 chips（平铺、带作品数、可多选）+ 场景网格（复用 `card.js`）+ 分页 |
| 场景搭档 | `queryPerformers(performed_with:)`，每行「共同 N 部」，可按共同作品数排序 | 同取数，但**上游部署版没有 `SHARED_SCENE_COUNT` 枚举**（实测 422），所以排序只给 作品数/名字/生日/出道年份，共同作品数逐行现算并显示 |

实测差异（2026-12，stashdb.org）：
- `PerformerSortEnum` = `NAME/BIRTHDATE/DEATHDATE/SCENE_COUNT/CAREER_START_YEAR/DEBUT/LAST_SCENE/POPULARITY/CREATED_AT/UPDATED_AT`（**没有** `SHARED_SCENE_COUNT`）；
- `Performer.queryScenes` 字段不存在（开源 develop 分支才有），`Performer.scenes(input: PerformerScenesInput)` 只支持 `performed_with/studio_id/tags` 过滤、不支持分页；
- 共同作品数只能按「一次 `queryScenes(performers:{value:[a,b], modifier:INCLUDES_ALL}){count}` 一个搭档」现算（实测单条 0.35s，4 并发 8 个搭档 2.2s）→ 逐页 24 个约 5s，**必须缓存**。

### 13.2 API（管理面，鉴权同 §6）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/api/stashdb/performer/{id}?refresh=` | 详情（`findPerformer` 一次取全 + 中文标签） |
| GET | `/admin/api/stashdb/performer/{id}/scenes?page=&per_page=&studios=a,b&tags=&tagmod=&sort=&dir=&date_from=&date_to=&parent=&local=` | 出演场景（`sort` 白名单 `default|date|age|submissions`，四项都由同一份全量数据本地算出等价序、见 §33；`created_at`/`duration` 仅兼容旧深链；标签/日期/工作室/网络筛选见 §22；`local=none|hide|only` = 本地库筛选（隐藏已在库 / 只看已在库），与浏览页 §11 同一口径，回包带 `localFilter`；字段 = `queries.SCENE_FIELDS`） |
| GET | `/admin/api/stashdb/entity-search?type=performer|studio&q=&limit=` | 演员/工作室名称搜索（选择器用；q 是 UUID/详情页链接时按 id 反查，见 §22.2） |
| GET | `/admin/api/stashdb/performer/{id}/pairings?page=&per_page=&q=&gender=&sort=&dir=` | 场景搭档（`queryPerformers(performed_with:)` + 共同作品数） |

`{id}` 必须是 UUID（正则校验，非法 400）。错误形状同 §6.2（200 + `{error:"not_configured"|"not_authorized"}`；
上游失败 502 `{error:"upstream_failed",detail}`）。

**详情响应**（值已翻译，前端不再维护第二份对照表）：

```json
{"siteUrl":"https://stashdb.org","urlsBases":{},
 "performer":{"id":"…","name":"Riley Reid","disambiguation":"","aliases":["…"],
  "deleted":false,"mergedInto":null,
  "gender":"FEMALE","genderLabel":"女","genderIcon":"♀️","isFavorite":true,
  "age":35,"birthDate":"1991-07-09","deathDate":"",
  "career":"2010 年至今","height":"160 厘米","measurements":"32A-24-34",
  "breastType":"NATURAL","breastLabel":"天然",
  "country":"US","countryName":"美国",
  "ethnicity":"CAUCASIAN","ethnicityLabel":"白人",
  "eyeColor":"GREEN","eyeColorLabel":"绿色",
  "hairColor":"BRUNETTE","hairColorLabel":"深棕",
  "tattoos":[{"location":"…","description":"…"}],"piercings":[],
  "tattooText":"…","piercingText":"",
  "sceneCount":1294,
  "studios":[{"id":"…","name":"…","parentId":"…","parentName":"…","sceneCount":6}],
  "urls":[{"url":"…","site":"Wikipedia","domain":"en.wikipedia.org"}],
  "images":[{"id":"…","width":800,"height":1200}]}}
```

**场景响应**：`{count, page, perPage, studios:[id], scenes:[…SCENE_FIELDS…]}`；`studios` 为空 = 不筛选。
**搭档响应**：`{count, page, perPage, sort, direction, performers:[{id,name,gender,genderIcon,isFavorite,deleted,images:[{id}],sceneCount,sharedCount}]}`。
`sort` 白名单 `name|birthdate|scene_count|career_start_year|debut|last_scene|created_at`（默认 `scene_count`，方向默认 `DESC`；「人气」已移除——`Performer` 上没有任何热度数值字段，见 §33）；
`gender` 白名单 = `GenderFilterEnum`（`UNKNOWN|MALE|FEMALE|TRANSGENDER_MALE|TRANSGENDER_FEMALE|INTERSEX|NON_BINARY`）。

### 13.3 字段翻译（`stashtool/stashdb/labels.py`，纯函数、零依赖）

- `COUNTRY_ZH`：ISO 3166-1 alpha-2 → 中文（CLDR `zh-Hans` 全量 249 个码，`HK/MO` 简化为「香港/澳门」）。
- 枚举表（键与上游 GraphQL 枚举逐字一致）：`GENDER_ZH/GENDER_ICON`、`ETHNICITY_ZH`、`HAIR_ZH`、`EYE_ZH`、`BREAST_ZH`。
- 文案：`career_text(start,end)` → `2010 年至今` / `2005–2015 年` / ``；`measurements_text(band,cup,waist,hip)` → `32A-24-34`（缺项用 `?`）；
  `height_text` → `160 厘米`；`body_mod_text([{location,description}])` → `背部右侧肩胛：汉字, 左肩：“XXX”`（无描述只写位置）。
- 未知枚举值原样返回（不上游新增就显示空白）。

### 13.4 前端

- 路由：`routes.meta.js` 追加 `{ path:'/stashdb/performer/:id', name:'stashdb-performer', title:'演员详情', group:'总览', feature:'stashdb', hidden:true }`
  （`hidden` → 不进侧栏与命令面板；`router.js` 的 `COMPONENTS` 挂 `pages/StashdbPerformer.vue`）。
- 卡片链接改本地：`card.js` 的 `createCardContext` 接受 `performerPath`（默认空 = 老行为跳外站）。
  两处页面（浏览页 / 演员页）都传 `performerPath: '/stashdb/performer/'`，渲染成 `href="#/stashdb/performer/<id>"`（**不再 `target="_blank"`**）。
- 页面布局（`.sdb-perf` 作用域，只用 §0 的语义令牌）：
  - 头部：返回「StashDB 浏览」+ 姓名 + 性别图标/标签 + 收藏星 + 别名 + 「在 StashDB 打开」；
  - ≥1024 两栏（左信息卡 + 右主图/缩略图），<1024 上下堆叠，≤640 单列、触控目标 44px、标签条横向滚动；
  - 标签页状态进地址栏（`#tab=scenes|pairings|links`），刷新/分享可复原；
  - 场景网格复用 `card.js` 的 `renderCardHTML` + `cards.css`（外套 `.sdb-root`），「在库」角标沿用 `/resolve-scenes`；
  - 空/错误状态照 StashDB 页口径（不装成 0 条）：未配置 → 提示去连接；未登录 → 提示重登；上游失败 → 可重试。

### 13.5 缓存与门禁

- 进程内 TTL 缓存（`stashdb/performer.py`）：详情 10 分钟、场景页 5 分钟、搭档页 10 分钟、**共同作品数 6 小时**（`(pid, partner_id)` 键）；
  `?refresh=1` 只跳详情缓存；`POST /admin/api/stashdb/cache/clear?kind=windows|all` 一并清空。
- 离线门禁 `scripts/verify_stashdb_performer.py`（`httpx.MockTransport` 假上游，不联网）：UUID 校验、详情字段/中文标签、
  空值行过滤、measurements/career/body_mod 文案、场景分页与 studios 子句、搭档排序白名单回落、共同作品数缓存命中、错误形状。
- 活体验收：真实演员（如 `Riley Reid`）逐项对拍 StashDB 原站页面（姓名/生日/身高/三围/胸型/国籍/族裔/瞳色/发色/纹身/别名/链接数量），
  场景列表 `count` 与 StashDB 一致、工作室筛选计数一致，搭档首屏共同作品数与「两人同片」实查一致。

---

## 14. 工作室详情页（本地实现，对照 stash-box 开源前端）

与 §13 同一套做法：卡片上的工作室名原先直跳 `{STASHDB_URL}/studios/{id}`，现在进本地页面
`#/stashdb/studio/<uuid>`。信息架构照 `frontend/src/pages/studios/Studio.tsx`：
头部（名字/收藏/父工作室/别名/主页链接/logo）+ 子工作室预览 + 链接 + 标签页。**不做**编辑/删除。

### 14.1 部署版与开源分支的差异（决定了取数方式，2026-12 实测）

- `Studio` 类型**没有** `scene_count`；`StudioSortEnum` 只有 `NAME/CREATED_AT/UPDATED_AT`
  → 作品数一律用 `queryScenes{count}` 现算。
- `SceneQueryInput.parentStudio` 是 **String**（父工作室 id），含后代工作室：
  「Vixen Media Group」= 4652 条、自身 `studios: INCLUDES` = 0。
- `Studio.sub_studios(input: StudioQueryInput)` → `{count, studios[]}`（分页/名字/排序在 input 里）。
- `Studio.performers(input: PerformerQueryInput!)` → `{count}`（只算该工作室本身，
  父工作室通常为 0：演员挂在子店上），列表走 `queryPerformers(studio_id:)`。

### 14.2 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/api/stashdb/studio/{id}?refresh=` | 详情 + 作品数（含/不含子店）+ 子工作室数 + 演员数 |
| GET | `/admin/api/stashdb/studio/{id}/scenes?page=&per_page=&scope=all|self&tags=&tagmod=&sort=&dir=&date_from=&date_to=` | 场景（all = `parentStudio`，self = `studios INCLUDES`；筛选见 §25） |
| GET | `/admin/api/stashdb/studio/{id}/performers?page=&per_page=&q=&gender=&sort=&dir=` | 演员（排序白名单同 §13.2） |
| GET | `/admin/api/stashdb/studio/{id}/substudios?page=&per_page=&q=&sort=&dir=` | 子工作室（排序 `name|created_at|updated_at`，默认 name ASC） |

**详情响应**：

```json
{"siteUrl":"https://stashdb.org",
 "studio":{"id":"…","name":"Vixen Media Group","aliases":[],"deleted":false,"isFavorite":false,
  "parent":null,
  "urls":[{"url":"…","site":"Home","domain":"vixengroup.com"}],
  "homeUrl":{"url":"…","site":"Home","domain":"…"},
  "images":[{"id":"…","width":-1,"height":-1}],
  "subStudioCount":12,"performerCount":0,"sceneCount":4652,"ownSceneCount":0}}
```

`homeUrl` = `urls` 里 site 为 `Home` 的第一条，没有就取第一条（`null` = 没有外链）。
场景响应：`{count,page,perPage,scope,scenes:[…SCENE_FIELDS…]}`；
演员响应：`{count,page,perPage,sort,direction,gender,query,performers:[{id,name,gender,genderIcon,genderLabel,age,country,countryName,breastLabel,isFavorite,deleted,sceneCount,images}]}`；
子工作室响应：`{count,page,perPage,sort,direction,query,studios:[{id,name,deleted,isFavorite,images}]}`。

### 14.3 前端

- 路由：`{ path:'/stashdb/studio/:id', name:'stashdb-studio', title:'工作室详情', group:'总览', feature:'stashdb', hidden:true }`。
- `card.js` 的 `createCardContext` 新增 `studioPath`（默认空 = 老行为跳外站）；页面传 `/stashdb/studio/`，
  场景卡片里的工作室名变成同页 hash 跳转（不再新窗口）。
- 布局：头部（返回「StashDB 浏览」+ 名字 + 收藏星 + 父工作室链接 + 别名 + 主页链接 + logo）；
  统计行（作品 N（含子工作室）· 本店 M · 子工作室 K · 演员 J）；
  ≥1024 两栏（左信息 + 右 logo），≤640 单列；标签条横向滚动。
- 标签页（状态进地址栏 `?tab=`）：场景 / 本店场景（仅有子店时）/ 子工作室（仅有子店时）/ 演员 / 链接。
  - 场景：网格复用 `renderCardHTML`（ctx 带 `performerPath`/`studioPath` + 在库 resolveMap）+ 分页；
  - 演员：筛选（名字防抖 / 性别 / 排序 / 方向）+ 卡片网格（头像 + 名字 + 性别图标 + 年龄 + 国籍 + 作品数 + 胸型），点进演员页；
    父工作室（`performerCount=0` 且有子店）显示「父工作室不直接挂演员，点上方子工作室查看」；
  - 子工作室：卡片网格（logo + 名字），点进对应工作室页；分页；
  - 链接：与演员页同款（favicon + 站点名 + URL）。

### 14.4 缓存与门禁

- 进程内 TTL：详情 10 分钟（含两次 count）、场景页 5 分钟、演员页 10 分钟、子工作室页 10 分钟；
  `?refresh=1` 跳详情缓存；`POST /admin/api/stashdb/cache/clear?kind=windows|all` 一并清空。
- `scripts/verify_stashdb_performer.py` 同时覆盖工作室：白名单/文案/详情/场景 scope/演员/子工作室/端点校验与 404。
- 活体验收（2026-12）：`Vixen Media Group`（12 个子店，含子店 4652、自身 0、演员 0）；
  `Blacked`（含/自身都 833、演员 591、女性筛选 521）；子工作室首条 `Blacked`。

---

## 15. 浏览页 UI 重做：照 MoviePilot 的 TMDB 查看页（2026-12）

用户对原「Bootstrap 卡片 + 长工具栏」不满意，指定参考 MoviePilot 的 TMDB 查看页。**视觉 + 代码两层**都拆过：
本地浅克隆 `jxxghp/MoviePilot-Frontend`（v3.3.3）读实现，实机（`:3000`）需要登录、Hermes 侧无凭据所以没有实拍，
视觉口径以仓库 `DESIGN.md` + 组件 CSS 为准；我们的实机截图只用于验收自己改完的效果。

### 15.1 MP 那边的做法（读代码得到，不是猜）

| MP 文件 | 关键做法 | 我们对应的实现 |
|---|---|---|
| `views/discover/TheMovieDbView.vue` | 筛选字典（排序/类型/语言）+ `reactive(filterParams)`；**任何筛选变化就 `currentKey++`**，靠 `:key` 让列表组件整体重建 = 回到第一页 | `useStashdbView` 的状态 + 页面 `watch(...) → load({reset:true})`（语义相同，不重建组件） |
| `components/filter/AppFilterBar.vue` | 无框流式筛选轨道：`#primary` 槽常驻；其余行在窄屏折叠，折叠时胶囊上显示**已生效条件数** | `StashdbToolbar.vue`：排序 chips 常驻 +「更多筛选 (n)」折叠面板；折叠默认关，桌面也不再铺满 |
| `views/discover/MediaCardListView.vue` | `VInfiniteScroll` + 未填满视口就连续取页、去重（媒体身份 key）、`isTerminal`（空页/重复页签名）终止、失败给重试、空态 `NoDataFound` | `StashDB.vue`：IntersectionObserver 续页、按 scene id 去重、`已加载 == 窗口条数` 时按 250 步长扩窗、`加载更多` 兜底按钮、`已经到底了` 收尾 |
| `components/cards/MediaCard.vue` | 实图铺满 + 悬停上浮；标题/年份/简介压在**底部压暗遮罩**上（`on-media` 固定浅色字）；角标是烟熏胶囊（`rgba(13,14,17,.72)` + 1px 亮边）；`container-type: inline-size` + 容器查询收敛窄卡 | `stashdb/card.js` 的 `renderCardHTML`：16:9 媒体区 + `.sdb-card-scrim` 渐变 + `.sdb-badge` 烟熏胶囊（在库/♀/♂/指纹）+ 标题两行截断 + 工作室·日期·时长，容器查询 <220/<170 收敛 |
| `components/cards/BackdropCard.vue` | 3:2 横向卡、标题+副标题叠在底部 | 我们场景是 16:9 横图，直接借用它的「标题压在图上」版式 |
| `utils/posterCardLayout.ts` | 移动端 104px 最小卡宽 / 8px 间距，桌面 144px / 16px，同一套公式给网格与横滑 | `cards.css`：桌面 `minmax(248px,1fr)`、≤1024 228、≤768 两列、≤640 单列 |
| `DESIGN.md` | 语义令牌（background/surface/muted/foreground/muted-foreground/faint/on-media/border/ring）、`.num` 等宽数字、四档字号、五档圆角 | 沿用 stashtool 自己的语义令牌（`--surface/--fg/--fg-muted/--fg-faint/--border/--primary…`），压在图上固定浅色字；数字挂 `.num`/`tabular-nums` |

**刻意不像 MP 的地方**：不引 Vuetify（本项目零 UI 框架）；卡片保留「演员条」与「在库角标」（本域的核心信息，MP 藏在悬停层里）；
触屏没有 hover，所以操作行常显、信息不做悬停才出现。

### 15.2 本轮实际改动

- `admin-ui/src/stashdb/card.js`：`renderCardHTML` / `renderPerformersHTML` 重写（结构：媒体区 + 遮罩 + 角标 + 标题层 + 演员条 + 操作行）；
  保留 `data-*` 与「在库」`resolveMap` 口径；外链只留一枚 🔗（多 favicon 在卡底会变成认不出的字母）。
  新增 `assetUrl()`：国旗/favicon 也要带 `api_key`（开鉴权后否则 401 破图）。
- `admin-ui/src/stashdb/cards.css`：整份按 MP 视觉重写（卡片/角标/演员条/操作行/容器查询/响应式），删掉旧 Bootstrap 子集。
- `admin-ui/src/stashdb/StashdbToolbar.vue`：从「六组控件平铺」改成胶囊筛选轨道（排序 chips 常驻 + 更多筛选折叠面板，折叠态显示生效条件数）。
- `admin-ui/src/pages/StashDB.vue`：无限滚动（累积列表 + 窗口扩容）、搜索框胶囊化、连接卡默认不挂（页头「连接」再展开）、
  「高级条件」（演员/工作室 UUID）默认收起、状态行改「共 N 条 · 已加载 M」。首屏首卡位置 500px → **378px**（1440×900）。
- `admin-ui/src/stashdb/StashdbTagPicker.vue`：标签组合（全部/任一/排除）只在有已选标签时出现。

### 15.3 踩到的坑

- **国旗被头像规则吃掉**：`.sdb-perf-avatar img { width:100% }` 特异度 (0,2,1) 压过 `.sdb-perf-flag` (0,2,0)，国旗被拉成 40×52。
  修法：头像规则改 `> img:not(.sdb-perf-flag)`，国旗规则升到 `.sdb-perf-avatar .sdb-perf-flag`。
- **无限滚动的窗口 count 必须固定**：`/window` 的磁盘缓存 key 含 `count`，`buildWindowBody` 里 `count = max(prefetch.count, page*perPage)`
  会让每翻一页换一个 key、每页都重新爬一遍（实测每页 26s、缓存永不命中）。做法：`buildWindowBody({count})` 支持固定的请求窗口，
  页面用 `reqCount` 一直传；窗口真的用完（已加载 == `res.fetched`）才按 250 加一档。
- **`state.page` 不能进页面的 watch 依赖**：续页自己也改 page，放进去会「加载一页→重置→再加载」死循环。
- **`asBool(null, true)` 返回 false**（空串被当成 false），所以 `prefetch.enabled` 默认是关的、窗口是 `count=1000` 的普通窗口；
  这是旧行为，本轮沿用（`all=true` 的自适应窗口先不开，避免首屏 trigger 全爬）。
- **页面自有类名别和卡片类名撞车（2026-12 修）**：三页（主页 / 演员详情 / 工作室详情）共用 `stashdb/card.js` + `cards.css`，
  演员详情页自己的头像/国旗/收藏星也用了 `.sdb-perf-avatar` / `.sdb-perf-flag` / `.sdb-perf-fav`（页头 70×90、国旗 22×16、星 17px），
  而页面样式是 `.sdb-perf .sdb-perf-avatar{…}`（页面根就是 `.sdb-perf`）→ **卡片里的演员头像被连带改成 70×90 方块、国旗变 22×16 不再绝对定位**，
  于是「主页卡片和详情页卡片人物那块不一样」。修法：页面自有类名一律加 `self`（`.sdb-perf-self-avatar/-flag/-fav`）；
  页面也不再覆盖 `.sdb-root .row` 的列数（列数交给 cards.css 的 auto-fill，三页才真一致）。
  排查手法：把页面 CSS 选择器里的类名与 `cards.css` 的类名求交集 + 在浏览器里量 `.sdb-card .sdb-perf-avatar` 的计算尺寸（三页应同为 40×52）。

### 15.4 验收口径

- 构建：`cd admin-ui && npm run build`（产物进 `stashtool/webui/`，要提交）。
- 几何：1440/1024/768/390 四档 `documentElement.scrollWidth == clientWidth`；卡片两两 `getBoundingClientRect` 无相交；
  溢出元素必须落在 `overflow-x != visible` 的容器里（演员条/胶囊条横向滚动）。
- 视觉：截图交 `vision_analyze` 挑刺后再改（本轮已按它的反馈压缩首屏：连接卡收进页头、高级条件收起、外链图标合并、演员国旗修尺寸）。
- 功能：滚动到底能续页（40 → 80 → …）、续页后状态行「已加载」跟着变、筛选变化回到第一页、清空条件回到引导态。

---

## 16. 浏览页版面重做：照 MP 发现页的「页头 → 页签 → 吸顶筛选条 → 分区 → 网格」（2026-12）

§15 换了卡片的视觉语言，但页面骨架还是「页头 + 三行搜索 + 排序挤中间」。本轮把**版面**按 MoviePilot 发现页的
节奏重做，桌面与手机同一套结构、不同密度。参考仍是本地克隆的 `MoviePilot-Frontend`（`DESIGN.md` +
`TheMovieDbView.vue` / `AppFilterBar.vue` / `MediaCardListView.vue`），配色继续用 stashtool 的金棕令牌。

### 16.1 结构（`pages/StashDB.vue`）

| 区块 | 内容 | 手机（≤640） |
|---|---|---|
| 页头 `.sdb-head` | `h1` + 一行副标；右侧「已登录/未登录」状态胶囊 + 「连接设置」 | 竖排，状态与按钮各占一侧 |
| 快捷标签页签 `.sdb-tabs` | 快捷标签从「筛选面板里的一行 chip」升格成**行内页签**：`全部 / 各快捷标签`，选中态为 primary-soft 胶囊；选中时右侧出现「同步语料」 | 横向滚动，44px 高 |
| 筛选条 `.sdb-bar`（sticky） | 一行装三组：搜索胶囊（含 ✕ 清除）＋ 搜索按钮 ｜ 分隔线 ｜ 排序 chips ＋ 升降序 ｜ 右侧「筛选 (n)」 | 搜索满行、排序胶囊横滚、筛选取代成整行按钮 |
| 筛选面板 `.sdb-bar-panel` | 标签选择器 → 演员/工作室 → 演员条件 / 女演员年龄 / 发行日期 / 本地库（`auto-fit minmax(236px,1fr)`，桌面 4 列）→ 分割线下「窗口与缓存」 | 单列堆叠，控件 44px、输入 16px |
| 生效条件 `.sdb-activebar` | 面板收起时也能看到已选标签，点 ✕ 直接摘 | 同上 |
| 结果区 `.sdb-results` | 分区头：竖条 +「场景」+ 短统计（`共 N · 已加载 M · 在库 K`，完整含同步时间的信息进 `title`）＋「清空条件」＋ 刷新；下面是卡片网格 | 分区头换行，图标按钮 42px |

- **筛选条吸顶**：`position: sticky; top: 64px`（手机 `calc(58px + env(safe-area-inset-top))`），背景用 `var(--bg)` 实心，
  否则卡片会从缝里透出来；`z-index: 20` 低于顶栏（30）与侧栏（40）。
- **空态**：`max-width: 620px`、左对齐、实线边框（虚线像上传占位区），带「打开筛选」按钮——按钮改的是
  **store 里的 `state.panelOpen`**，与筛选条上的「筛选」共享同一开关（早期用组件内 `ref`，空态按钮够不着）。
- **卡片网格**：`minmax(260px,1fr)`（1440 下 4 列）；≤1024 4→3、≤768 2、≤640 1 列，与 §15 的卡片样式不变。

### 16.2 踩到的坑

- **`button:not(…)` 基础规则是 (0,1,1)**：单 class 的 `.sdb-chip { min-height: 34px }` 会被它压掉（渲染成 36px 白底）。
  页面样式一律写 `.sdb-page .xxx`（0,2,0），组件里的 `<style scoped>` 自带 `[data-v-*]`（0,2,0）也够；
  别再写裸 class。
- **容器缺 emoji 字体**：🔍 / ⚙ / 🌐 / 🔗 在容器里全变豆腐块（卡片操作行尤其明显）。搜索图标、筛选漏斗、
  卡片操作行（播放/磁力/全局/链接/外链）都换成**内联 SVG**（`currentColor` + `width=15`），颜色跟令牌走，
  也不再受客户端字体影响。`card.js` 里旧的 `renderSearchIcon()` 是死代码，留着没动。
- **快捷标签页签要用 `setQuickKey`**：它决定后端 `localKey`（本地语料窗口），不是普通筛选项；
  所以「清空条件」要一并 `setQuickKey('')` 回「全部」，否则清了条件还在快捷标签窗口里。
- **`localKey` 的三个伴生字段不能写死**：`buildWindowBody` 必须按当前已应用的标签筛选算出 `extraTags`/`tagModifier`
  （去掉语料标签自己），并按 Go `QuickTags.expressible` 的口径判断「本地面板能不能表达这个 scope」：
  关键词/演员/工作室 → 回落上游；「任一（OR）+ 额外标签」也回落（并集比语料大）。回落时**把语料 tagId 并进 `scope.tags`**，
  否则页签的「只在示例标签A里」这层会丢。写成 `extraTags: []` 的现象就是「在语料页签里加标签筛选，条数一点没变」。
- **排序方向**只显示 `↓/↑` 单字符（原来写「↓ 降序」在窄屏会把排序行撑到换行）。

### 16.3 验收（本轮实测）

- `npm run build` → `check_ui_coverage.py` 通过；`verify_smoke.py` **56/56**（`--base :18098 --admin-base :18097`）。
- 几何：1440/1024/768/390 四档 `scrollWidth == clientWidth`、无越界元素（排除 `overflow` 容器的子元素）、
  卡片两两无相交；手机端实测 `chip/go/ghost/searchbox/toggle = 44px`。
- 视觉：`vision_analyze` 逐轮挑刺（首轮抓到「两个搜索框打架」「空态像占位区」「排序无分组」「豆腐块图标」），
  改完桌面/手机/深色各看一遍。深色下 `--bg=rgb(23,21,18)`，筛选条吸顶无透光。

### 16.4 第二轮细修（同一轮验收里被视觉模型挑出来的）

- **演员名截断**：52px 列里单行只剩 `Brookly…`。改成**两行截断**（`-webkit-line-clamp:2` + `min-height:2.5em`），
  桌面列宽 56px、手机（单列宽卡）64px/头像 46×60。`min-height` 是关键：一行名与两行名混排时，
  「性别·年龄」行才能落在同一基线上（实测同一张卡 7 个 `.sdb-perf-marks` 的 y 全等）。
- **筛选面板跨列**：原来 7 个块全走 `auto-fit`，结果是「演员/工作室」跨满行却只有一颗按钮、
  右侧一大片空。改成显式跨列后每行都填满：`4 / (1+1+2) / (2+2) / 4`。
- ⚠️ **slot 内容不吃子组件的 `<style scoped>`**：`<StashdbToolbar>` 里的 `<slot name="advanced">` 渲染的是
  **页面**的 DOM（带页面的 `data-v-*`），所以工具栏 scoped 的 `.sdb-field / .sdb-field-label / .sdb-field-wide`
  一条都不生效——现象是「`grid-column: span 2` 写在工具栏里，算出来的却是 `auto`，元素照样占满整行」。
  做法：骨架样式（`.sdb-field*`）在页面样式里再来一份 `.sdb-page .sdb-field*`；而且 slot 必须放在
  `.sdb-panel-grid` **里面**（早先放在 grid 外，跨列属性根本无从生效）。

---

## 17. 默认首页：发现流（热门 / 最新添加，2026-12）

原来「空条件 → 空白引导态」，用户要自己先想一个关键词才能看到东西；而 stashdb.org 首页（老反代呈现的就是它）
有「热门场景 / 最新添加」两条轨。现在没有条件时直接出内容。

### 17.1 数据面：`/window` 支持上游排序

- 请求体新增 `sort`（`SceneSortEnum` 名），`window.query()` 用 `normalize_sort()` 归一后传给 `_ensure_window`；
  **空/未知一律回落 `UPDATED_AT`**，所以「带条件的旧请求」行为一字未变。
- 线上 schema 实测（2026-12-10，`queryScenes` 只读探针）：
  `TRENDING` → total **177385**（热门场景，与 stashdb.org 首页「Trending」同源）、
  `CREATED_AT` → **1139723**（最新添加）、`POPULARITY` 可用但语义是「历史最热」、
  `DATE` 按发行日期。前两者进 UI，后两者不进。
- 缓存 key 本来就含 `sort`（`filter_cache_key(sig, filter, sort, from, count)`），所以两种排序各自一份窗口、互不覆盖。
- 响应新增 `sortField` 回显（`sort` 仍是 `view.method`，两者含义不同：前者是**上游取哪一段**，后者是**窗口内怎么重排**）。
- 门禁：`verify_stashdb_window.py` 新增 `test_feed_sort()`（11 条）——TRENDING 透传 / CREATED_AT 回显 /
  未知回落 UPDATED_AT / 不带 sort 的老行为 / 两种排序不共用缓存。现 **172/172**。

### 17.2 前端：`feedActive`（没有任何条件时才生效）

- 判定就是 `!hasScope`（关键词 / 标签 / 演员 / 工作室 / 快捷标签全空）。加任一条件 → 发现流条消失、回到
  `UPDATED_AT` 的老口径（过滤场景下不该被 trending 采样改变结果集）。
- **窗口必须有界**：`FEED_COUNT = 250` 起（= 后端 `BATCH`，一次上游页），续页只在「已加载 == 窗口条数」时
  `+250`，`FEED_MAX = 1000` 封顶——绝不发 `all=true`（那会触发两万条全爬）。
  底部文案直接写明「发现流只取前 1000 部 · 已显示 N 部，加个条件继续」。
- 分区头统计换成 `热门 · 已加载 40 / 250`：发现流里 `filteredTotal` 只是这一段窗口，写「共 250」会被误读成全站总数。
- 切换控件是分段控件（`发现 [热门][最新添加]`），选中态用 `--primary` 实底；说明文字只写
  「未加筛选条件时自动展示，最多前 1000 部」，不再重复当前标签（标签已在页签与分区头出现）。
- 空态：原来那块「还没有筛选条件」删掉了；只有**这一栏真的没片**时才出空态，文案按发现流/有条件分开。
- 偏好存 `localStorage['sewf_feed_sort']`（不进 URL）：发现流是浏览偏好，不是查询条件。

### 17.3 冷热耗时（本机实测）

| 请求 | 冷（回源） | 热（磁盘/内存缓存） |
|---|---|---|
| `sort=TRENDING, count=250` | 19.6s | 6ms |
| `sort=CREATED_AT, count=250` | 6.1s | — |

trending 在上游本身就重（要算热度），所以首次进页面会看到「正在抓取场景窗口，首次会慢一些…」；
之后同参数走缓存是毫秒级。**不要为了首屏快就去调小 count**：`BATCH=250` 是分页对齐单位，抓 40 条也要付一次整页的钱。

### 16.5 与管理界面做视觉统一（第三轮，2026-12）

用户反馈「StashDB 板块和另外两个板块（概览 / Emby 网关）视觉不统一」。核对下来不是审美问题，是**控件没走同一套件**：
本页自建了 `.sdb-head / .sdb-state / .sdb-ghost / .sdb-feed-tab / .sdb-section-head / .sdb-empty / .sdb-searchbox` 一整套，
而其它页用的是 `style.css` 里的 `.page-head / .pill / .btn / .tabs+.tab / .workspace-toolbar / .empty-state / .card`。
量出来的差异（1440）：h1 24px vs 25px、副标 12.5 vs 13、页签 28 vs 32、按钮 34 胶囊 vs 36 方角、面板圆角 14 vs 12。

映射（本轮全部换掉）：

| 位置 | 原来 | 现在 |
|---|---|---|
| 页头 | `.sdb-head` 自建 | `.page-head` + `.page-actions`（h1 25/680、p 13px、mb 24 全部继承） |
| 登录态 | `.sdb-state` 自带圆点胶囊 | `.pill` + `.ok/.warn` |
| 连接设置 / 清空条件 / 刷新 / 加条件 | `.sdb-ghost` `.sdb-mini` `.sdb-icon-btn` | `.btn` / `.btn.quiet` / `.btn.icon-only` |
| 快捷标签 · 发现流 · 排序 | 三套自建胶囊 | 统一 `.tabs` + `.tab`（`.active` = 白底浮起，与网关页签一致） |
| 搜索框 | 胶囊 + 内嵌图标 | 全局 `input` 样式 + 绝对定位图标（同 `.list-search` / `.settings-search`）；清除键做成框内 ✕ |
| 筛选面板 | 自建 14px 圆角容器 | `.card` + `.card-body`（圆角 `--radius` 12px） |
| 分区头 | h2 16px + 3px 竖条 | `.workspace-toolbar`（strong 14px + `span.muted` + 右侧 `.actions`） |
| 空态 | `.sdb-empty` 虚线卡 | `.empty-state`（h2 + p + `.btn`） |
| 多选筛选（内容/胸型/本地库/窗口） | 灰色分段里的白胶囊（换行后像标签云） | **开关** `.switch-row`（布尔）+ **下拉** `select`（三态），与公共模式/设置页同款 |

媒体卡片（`.sdb-root .card` 那套 14px / 16:9 / scrim）保持不变：那是内容域的视觉，参照物是 MoviePilot 的媒体卡，
不属于后台表单件。窄屏 44px 触控、`.page-head` 竖排、`.workspace-toolbar` 换列都由 `style.css` 的全局断点接手，
本页不用再写一遍。

⚠️ 踩到的坑：**`.tabs` 全局是 `width: max-content` + 默认 `flex-wrap: nowrap`**，把多选项塞进面板的窄格里会直接
挤出横向滚动条（实测 `scrollWidth 346 > clientWidth 257`）。要么给该组加 `.sdb-bar .tabs { flex-wrap: wrap }`
（scoped 后 0,3,0 才压得住），要么别把多选做成分段控件——本轮选了后者（改开关/下拉），分段只留给单选。

### 16.6 统一口径已固化（门禁 + 清单）

- **清单**：新增页面/板块必须遵守的通用件映射、局部微调写法、验收三件套写在
  `docs/50-管理前端UI重设计.md` 第 8 节（新板块开工前先读）。
- **门禁**：`python3 scripts/check_ui_consistency.py`（离线，已加入 `publish.toml` 的 `[gates]`）：
  ① 禁 `:root`；② 非 scoped 样式禁裸元素选择器/共享组件类；③ 禁重定义共享组件类（scoped 放行）；
  ④ 路由表里的页面必须用 `.page-head`（两个 StashDB 详情页在 `PAGE_HEAD_EXEMPT` 里显式豁免）。
  现状 23 个 `.vue` + 2 个 `.css`、376 条规则通过；反面用例（裸 `.btn`、裸 `table`、`:root`、`card` 用 999px 圆角）实测会红。
- **追加一轮（用户截图指出）**：折叠态「已连接 StashDB」曾把 `.card` 写成 `border-radius: 999px`（胶囊卡），
  与全站卡片圆角 `--radius` 不一致；已改回标准卡片（12px）+ `.btn.quiet`，并把「类名含 card 不许胶囊圆角」
  加进门禁第 4 条。同轮把 `StashdbTagPicker` 的自建分段（`.sdb-seg`）换成全局 `.tabs`+`.tab`、
  `StashdbConnect` 的自建按钮（`.sdb-btn`）换成 `.btn`；窄屏把「发现」改成与「排序」同款（说明在上、分段在下），
  分区头的单颗图标按钮不再被全局 `.workspace-toolbar` 撑满整行。
- **背景**：本页第一版正是「自建控件」的典型，量出来的偏差与本轮修正见 §16.5。

### 16.7 筛选面板改成吸顶条下的浮层（2026-12 手机端反馈）

用户反馈：**手机端滚到列表中段再点「筛选」，整条筛选浮层直接没了，感觉很突兀。**

根因不是渲染失败，是面板的排版位置：原先面板是**文档流里的块**，为了让「面板比视口高时下半截滚得到」，
收起态 sticky 的 `.sdb-bar` 在展开时会切成 `position: static`。于是页面已经滚到 3000px 时点开筛选，
筛选条＋面板一起回到文档顶部（实测 `bar.top` 从 58 → **-3694.5**、`panel.top` -3574.5），视口里只剩列表
——用户看到的就是「点了筛选，浮层直接消失」。

改法：**面板改成挂在吸顶条下面的浮层，筛选条始终 sticky。**

- `.sdb-bar-panel { position: absolute; top: 100%; left/right: 0; overflow-y: auto }`，
  `border-color: var(--border-strong)` + `box-shadow: var(--shadow-float)`（与 `.clib-drop` / 命令面板同一份浮层令牌）。
- 高度由 JS 按视口剩余空间封顶（`maxHeight = innerHeight - bar.getBoundingClientRect().bottom - 14`，
  面板展开时 `nextTick` 量一次，`resize`/`orientationchange` 再量），超出部分在面板内滚动
  （`overscroll-behavior: contain`，手机单列面板约 890px、视口 844px）。
- 出现动画 `.16s` 淡入下滑，`prefers-reduced-motion` 下关掉。
- `top: 100%` 而不是 `calc(100% + 6px)`：留 6px 缝会把后面的卡片透出来（视觉模型一眼看出「顶上透出彩色碎片」）。

验收（本机实测，390×844 / 768×1024 / 1024×768 / 1440×900 四档，浅色 + 深色）：

- 滚到 3000px 点筛选：`scrollY` 不变、`barTop` 仍是 58/64、`panel.top == bar` 的 padding box 底（-1px 只盖住边框），
  面板底 823 ≤ 844；页面行不再「跳走」。
- 面板内滚到底：`panel.scrollTop=238` 时 `.sdb-field-foot` 的 `bottom=819 ≤ 844`，「窗口与缓存」整块可达，
  `elementFromPoint` 命中面板内控件（不是浮层挡着）。
- 展开态滚页面：`barTop` 恒 58、面板跟随（始终 172）；收起后 `scrollY` 不变、面板消失、列表不动。
- 四档 `scrollWidth == clientWidth`、面板内无越界元素（`right > panel.right + 1` 计数 0）。
- `check_ui_consistency.py` / `check_ui_coverage.py` / `verify_smoke.py` 56/56 全通过。

## 18. 列表加载方式：无限滚动 / 翻页可切换（2026-12）

浏览页默认仍是瀑布流（滚到底续页，照 MP 的 `VInfiniteScroll`），新增「翻页」并可随时切换。
开关在「Emby 网关」同级的**筛选面板 → 窗口与缓存**里（分段：无限滚动 / 翻页），
与「每页条数」放在一起——它俩本来就是一回事。偏好存 `localStorage['sewf_page_mode']`（按设备记，
和 `sewf_per_page` 等视图偏好同口径，不动服务端配置），刷新后保留。

### 18.1 数据面：一个字段都不用加

`POST /window` 早就有 `page` / `perPage`：`page` 是**窗口内**的切片序号，`from/count` 才是「抓多大一段」。
所以翻页只是换了一种切法：

- 无限滚动：`from=0`、`count` 固定（默认 1000），每续一页 `page+1`、窗口用完再按 250 扩容。
- 翻页：`from=0`、`count = ceil(page * perPage / 250) * 250`（发现流再按 `FEED_MAX=1000` 封顶）、
  `page=N`、`perPage=P`，一页换一页（列表整页替换，不累积）。
  **from 恒 0 是有意的**：窗口磁盘缓存的 key 含 `count`，只要不跨 250 段，相邻几页复用同一份缓存；
  换成 `from=offset` 会让「250 的对齐」与「P 的对齐」打架（P=40 时 offset-from 不是 40 的倍数，
  窗口内页码就切错），所以宁可让窗口从 0 长起来。

### 18.2 两个必须处理的边界

- **视图过滤会把窗口内条数砍小**（隐藏无女演员、年龄区间、在库过滤等）：目标页越界但上游还有更多时，
  客户端把 `count` **翻一倍重试**一次（`2*count`，直到 `FEED_MAX`/`WINDOW_MAX` 上限），
  页面才能拿到这一页该有的 40 条。不重试的表现是「第 7 页空白」。
- **上游给的比要的少**（实测「热门」TRENDING 只肯给 500 条）：再扩窗也变不出数据，
  `pagerHasNext` 以 `fetched < count` 判「上游见底」，把「下一页」关掉；
  越界页给「这一页没有内容 · 回上一页」，不是「没有符合条件的场景」。

### 18.3 前端要点

- `useStashdbView.js`：`state.pageMode`（`scroll|pager`）+ `setPageMode()`，进 `loadPersisted/persist`；
  `state.pageMode` 进页面那个「条件变了就重来」的 watch 依赖（切模式立即重取）。
- `StashDB.vue`：`load()` 里 `pager ? 整页替换 : 累积`；翻页模式 `state.page` 是**当前页**（不是下一页），
  `gotoPage()` 换页后写地址栏（`#/stashdb?page=3` 可深链/刷新复原）并把结果区滚到吸顶条下面
  （用文档坐标算，别拿吸顶条的 `rect` 相减）。
- 翻页模式屏蔽续页：`loadMore()` 直接 return，无限滚动的 `IntersectionObserver` 继续挂着也不会有副作用。
- 「全量窗口」开关与窗口条数只在无限滚动下显示——翻页模式的 `count` 由页码算，调它没意义。

### 18.4 验收（本机实测）

- 翻页：第 1/2/3 页各 40 条且内容不重叠；`#/stashdb?page=3` 刷新后仍在第 3 页；
  每页 250 条时窗口按 250→500→750→1000 增长，「下一页」到上限后禁用。
- 无限滚动：切回后「加载更多」与滚动续页照旧（40 → 250 → …）。
- 布局：390/1440 两档 `scrollWidth == clientWidth`，翻页按钮手机 44px、桌面 36px，
  换页后 `results.top` 落在吸顶条下方 8px。

## 19. 筛选面板改「草稿 + 应用筛选」；发行日期下推上游（2026-12 用户反馈）

用户反馈两条：**「筛选改一下就立刻生效，想要点确定才生效」**、**「年份筛选好像被固定住了」**。

### 19.1 面板条件进草稿，点「应用筛选」才生效

老做法是每个控件直接写 `state.view`，页面 `watch(state.view) → 160ms 后 load({reset:true})`：
点一下控件就要重抓一遍窗口（1000 条十几秒），想连着调三四个条件就是干等三四轮；
而日期框还在 `blur`/`change` 上直接生效，**用户字还没打完就被提交、还被改写成 `2019-01-01`**
——「年份被固定住」的观感正是这么来的。

现在（`useStashdbView.js` 的 `draft` + `StashdbToolbar.vue`）：

| 改动点 | 说明 |
| --- | --- |
| 草稿 `draft` | 面板里的**全部**条件：演员条件 / 胸型 / 本地库 / 年龄区间 / 隐藏年龄 / 无年龄数据 / 发行日期 / 标签 / 标签关系 / 演员·工作室 |
| `draftChanges()` | 草稿与已应用状态的字段级差异，驱动「待应用：胸型、标签」字样、`筛选` 按钮上的黄点、按钮的 disabled |
| `applyDraft()` | 一次性写 `state.view` + `state.scope` + `state.tagModifier`，`page=1`、`persist()`；页面那个 watch 因此**只触发一次**请求 |
| `discardDraft()` | 草稿退回已应用状态（「撤销更改」） |
| `draftProblem()` | 非法日期 / 起晚于止 → 整份草稿都不应用（不做「应用一半」，否则输入框与结果对不上） |
| 日期回显 | 输入框只保留用户输入的原文（`2019` 就显示 `2019`），另给「当前输入 = 2019-01-01 – 2019-12-31」「已生效：…」两行提示 |

- 排序 / 方向 / 每页条数 / 加载方式 / 窗口与缓存**不攒草稿**：它们是翻看方式不是筛选条件，改完要立刻看到效果。
- 应用条复用全局 `.savebar`（吸在面板底部，长面板也看得见），面板里没有待应用项时两个按钮都 disabled。
- `applyQuery()` / `resetView()` / 「清空条件」都会 `loadDraft()`，避免面板里留下「幽灵条件」。

### 19.2 发行日期下推上游（真按年份筛）

页面原来只在**窗口内**过日期：发现流 250 条、全量窗口最多 5 万，而全站 114 万条，
窗口几乎全是最近几个月 —— 填 2019 命中 0 条，换哪年都一样，看着就是「年份筛选失效」。

现在 `build_scene_filter(scope, date_from, date_to)` 把区间拼成上游 `SceneQueryInput.date`
（`DateCriterionInput`，`modifier` + `value`）：

- `CriterionModifier` **没有 BETWEEN**，一个 input 只能带一个边界 → **有结束端就推结束端**
  （`date < 结束日+1`，结果集正好从区间尾部往回数），只有起点就推起点；另一端仍由本地 `apply_view` 兜底。
- 带日期条件时上游排序强制 `DATE`（覆盖发现流的 TRENDING/CREATED_AT），`sortField` 回显 `DATE`。
- 缓存 key 是 `md5(scope|filter|sort|from|count)`，日期进了 `filter` → **换年份天然换窗口**，不会命中旧缓存。
- 上游日期比较是**字符串**语义：只填年份的日期（`"2020"`）是 `"2020-01-01"` 的前缀，`date < "2020-01-01"`
  会把下一年的年份日期一起带进来（实测 250 条窗口里 177 条这种脏数据，本地再过滤只剩 73 条）。
  所以结束端正好是 12-31 时边界写成**裸年份**（`date < "2020"`）：2020 的年份日期被挡住，
  2019 的完整/年份日期都还在（实测同条件窗口命中率 73/250 → 250/250）。
- 前端在有日期条件时不再显示「发现 热门/最新添加」页签（上游排序被 DATE 接管，那两个页签按了也没用）。

验收（本机容器实测）：

- 面板改胸型 → `POST /window` 次数 **0**，结果不变，按钮变「待应用：胸型」；点应用 → 1 次请求、面板收起、badge 变 1。
- 日期框填 `2019`（只填年份）→ 不提交、不改写，提示「当前输入 = 2019-01-01 – 不限」。
- 应用 `2019 – 2019` → 上游 `date: { value: "2020", modifier: LESS_THAN }` + `sort: DATE`，
  卡片日期全为 2019-12-31（窗口内 250/250 命中）；`2019 起` → 仍是 2026 最新（语义正确：只要从 2019 往后）。
- `verify_stashdb_window.py` 225/225（新增 19 条：`date_bound` 边界/裸年份、`/window` 下推与缓存隔离）。

---

## 20. 场景详情页 + 演员页标签筛选（2026-12 用户需求）

用户原话：**「stashdb 你做个场景详情页，然后个人详情给我加上标签筛选」「我还是没看到标签筛选在哪」**，
同时反馈发行日期控件「**那个筛选可以设定年月日；预填内容不要有具体年份，容易误导人**」。

### 20.1 场景详情页（只读）

- 后端：`stashdb/scene.py`（`SceneService.detail`，进程内 TTL 10 分钟）+ `stashdb/api_scene.py`
  （`GET /admin/api/stashdb/scene/{id}?refresh=`）；查询在 `queries.build_scene_detail_query()`，
  字段常量 `SCENE_DETAIL_FIELDS`（标题/简介/发行与拍摄日期/时长/导演/番号/外链/工作室/演员/标签/剧照/指纹）。
- 载荷：`{siteUrl, scene:{…}}`，本地先翻译：`durationText`（秒 → `34:31`）、演员 `genderLabel/genderIcon`、
  标签 `zh`（**优先本地 Stash 标签映射主名** `TagIndex.name_for_stashdb_id`；没映射才回落上游标签别名里的
  CJK 字串，仍没有给空串由前端回落英文名）、外链 `domain`（去 `www.`）。
- 前端：`pages/StashdbScene.vue`，路由 `{ path:'/stashdb/scene/:id', name:'stashdb-scene', hidden:true }`；
  版面 = 返回头（本地播放 / 磁力 / 全局搜索 / 在 StashDB 打开 / 刷新）→ 标题 + 信息 chips → 左栏
  （剧照 + 缩略图 / 简介可展开 / 外链 / 指纹）+ 右栏（演员头像列表 / 标签 chips）。
  标签 chip 点进 `#/stashdb?tags=<id>`；演员/工作室名进各自详情页。
- 卡片链接改本地：`card.js` 新增 `scenePath` 上下文（缺省空 = 老行为跳外站），浏览页/演员页/工作室页
  都传 `'/stashdb/scene/'`，卡片标题与封面变 hash 跳转（不再 `target=_blank`）。
- 写操作不做：编辑 / 指纹投票 / 合并一律走「在 StashDB 打开」外链。

### 20.2 演员页「标签筛选」

- 后端：`/performer/{id}/scenes` 增加 `tags=a,b` + `tagmod=ALL|OR|EXCLUDE`（与浏览页同一套语义），
  `queries.build_performer_scenes_query(tags, tag_modifier)` 拼进 `tags: { value: [...], modifier: … }`；
  缓存 key 追加标签与组合方式；非法组合方式 / 非法 UUID / 「EXCLUDE 但没给标签」都回 400。
> 2026-12 起演员页改成「标签 + 工作室 + 排序 + 日期」合并面板，`TagFilterBar.vue` 已删除；
> 现在的实现见 §22（本节保留当时的交互口径说明）。

- 前端（历史）：`stashdb/TagFilterBar.vue`（props/emit 版，不碰浏览页的 `useStashdbView` 单例）——
  搜索下拉（本地中文/英文/别名）+ 已选 chips + 全部包含 / 任一 / 排除 + 收藏标签 + 清空；
  演员页放在工作室 chips 之下、状态行之上，**改动即重查**（与工作室 chip 同一交互口径）。
  空结果文案区分「标签筛选下没有场景」与「上游没有场景」。
- 实测（Mick Blue 4091 场）：无筛选 4091 → 吮阳 2680；吮阳 + 双人口交 ALL 262 / OR 2701 / EXCLUDE 1390。

### 20.3 发行日期控件文案

- 占位符不再写具体年份（`如 2019` → `年-月-日`），提示改为「可填 年 / 年-月 / 年-月-日（只填年 = 整年，
  点日历可选到具体某天）」；`title` 里也不留具体年份示例，避免被当成已填好的值。
- 控件能力不变：文本可手输 `2019` / `2019-05` / `2019-05-12`，日历按钮走隐藏 `input[type=date]` 的
  `showPicker()` 选到具体某天（Chrome 实测可弹出并回填 `YYYY-MM-DD`）。

### 20.4 门禁与验收

- `scripts/verify_stashdb_scene.py`（新增，离线）：查询形状、时长/标签/域名映射、空值过滤、
  TTL 缓存与 `refresh` 绕缓存、404、端点 UUID 校验（50 项）。
- `scripts/verify_stashdb_performer.py` 扩到 215 项：标签条件下推（交集/并集/排除的枚举映射）、
  标签去重与缓存键、端点转发与三类 400。
- `scripts/check_ui_consistency.py`：场景详情页登记进 `PAGE_HEAD_EXEMPT`（详情页自建 head 带返回入口）。
- 活体验收：用户给的演员页出现「标签筛选」行，选「吮阳」后 161 → 43 部；场景详情页标题/日期/时长/番号/
  演员（头像+年龄）/标签（中英）/剧照/简介/外链/指纹全部渲染；390px 无横向溢出；深色主题对比正常。

### 20.5 演员页「本地库」筛选（2026-12 补）

用户反馈：浏览页工具栏有「本地库：全部 / 隐藏已在库 / 只看已在库」，演员详情页的筛选面板里没有。

- **后端**：`/performer/{id}/scenes` 加 `local=none|hide|only`（别名 `local_filter`），
  `PerformerService.scenes(local_filter=)` 把它当**必须走全量**的条件（与 `age`/`submissions`
  排序共用同一份全量缓存）：先在全量上筛、再排序切片，`count` 才是真值；只筛当前页会让页码与条数对不上。
  过滤落在 `_page_from_full(..., local_mode, local_ids)`，判断见 `_local_ids()`——
  与浏览页 `window.apply_view` 同一口径：`local_ids=None` = 不筛（`STASHDB_LOCAL_MATCH` 关着，
  前端本来就把下拉禁用）；索引缺失/刷新失败 → 空集（`hide` 保留全部、`only` 命中 0，
  绝不静默变成「显示全库」）。回包带 `localFilter` 便于自检。
- **⚠️ 注入坑（必踩）**：本地索引的 Stash 客户端只在端点里注入（`index.set_stash(app.state.stash)`）。
  浏览页靠 `/refresh-scenes` 注入过，演员页若不注入，`_sync_all` 抛「客户端未注入」→ 索引恒空集
  →「只看已在库」永远 0 条。所以 `api_performer.performer_scenes` 在 `local` 非 none 时先注入。
- **前端**：`stashdb/StashdbPerformerFilter.vue` 新增 `showLocal` / `localEnabled` 两个 prop
  （工作室详情页不传 = 不显示这一项，别给个点了没用的开关）——面板里加「本地库」下拉、
  已选条件 chip（类型「本地库」）、`activeCount`/`changes`/`clearApplied` 都带上它；
  `pages/StashdbPerformer.vue` 的 `filters.localFilter` 进请求参数，空态文案区分「只看在库时没有命中」。
- **实测（Abella Danger `4986534e…`，1087 部上游）**：none 1087 / only 164 / hide 923，
  164 + 923 = 1087（本地 187 部里只有 164 部带 stashdb stash_id，差额正常）。
  首次请求要拉一份全量（≈37s），之后走内存/落盘缓存（1.2s / 0.0s）。

---

## 21. API Key 认证 / 演员收藏 / 折叠筛选 / 数字翻页 / 侧栏折叠（2026-12 用户需求）

用户反馈四条：**「stashdb 已经是纯 api，取消账密，只用 API Key」**、**「演员详情的工作室栏太占地方，改成可收拉」**、
**「人物做成可以收藏/取消收藏」**、**「场景和人物下的标签选择重新设计」**；另加两条：**「stashdb 翻页只有一个页码，
照原型反代做成数字页码」**、**「侧边栏可以收起打开」**。

### 21.1 连接设置：账号密码 → API Key

- 配置项从 `STASHDB_USERNAME/PASSWORD/COOKIE` 三项换成 `STASHDB_API_KEY` 一项（password 类型，GET 掩码）。
- 认证头是 `ApiKey`；`/admin/api/stashdb/auth/verify` 用 `me { id name }` 验证并回显账号名，
  `{apiKey}` 会先落盘再验证（环境变量锁定该键时回 `env_locked`，不写盘）。
- 启动迁移：旧三项存在且 Key 为空 → 登录一次拿 Key、写配置、清旧键；失败保留原值（门禁 `verify_stashdb_auth.py`）。
- 连接卡重做：站点 / API Key / 回源代理 / 代理优先 / 校验 TLS；按钮「保存并验证」「验证已保存的 Key」，
  折起态显示「已连接 <站点> · API Key 认证 · 账号 <me.name>」。

### 21.2 演员收藏（唯一的写操作）

- `queries.build_favorite_performer_mutation()` → `favoritePerformer(id: ID!, favorite: Boolean!): Boolean!`
  （实测 `PerformerUpdateInput` 没有 favorite，别走 `performerUpdate`）。
- `PerformerService.set_favorite(pid, favorite)`：写上游成功后同步改详情缓存里的 `isFavorite`。
- 端点 `POST /admin/api/stashdb/performer/{id}/favorite` body `{favorite: bool}` → `{ok, id, isFavorite}`；
  400（非布尔/UUID 非法）、200+`{error:"not_authorized"}`、502 三种错误形状同 §6.2。
- 前端头部星形按钮：`aria-pressed` + 「收藏/已收藏」，失败在标题下给 banner（不改本地状态）。
- 收藏状态跟着 API Key 的**账号**走（换 Key = 换账号的收藏集）。

### 21.3 演员页「工作室」与「标签筛选」都改成折叠条（已被 §22 合并面板取代）

- 工作室（历史）：头部「工作室 N · 已选 M · 清空 · 展开/收起」，默认**收起**；展开才渲染父级分组的 chip 墙
  （原来几十个 chip 会直接把场景列表挤出首屏）。
- 标签筛选（`TagFilterBar.vue`）：折叠态一行 = 标签图标 + 已选数量 + 已选 chips + 组合方式 + 选择/清空；
  展开才出现搜索框、下拉结果、收藏标签（收藏标签独占一行，标题「收藏标签」）。
- 两块的右侧折叠按钮统一成 `.btn quiet` 28px；手机端 44px 触控、按钮不拉成整行。
- 场景详情页的标签卡改成**多选 + 一次应用**：卡内搜索（本场景标签）、已选 chips、组合方式（全部包含/任一/排除）、
  「在浏览页筛选」；跳转前把 `{id,name}` 写进 `useStashdbView` 并 `persist()`，否则浏览页只剩 UUID 前缀
  （`loadPersisted()` 会先覆盖内存状态）。

### 21.4 浏览页翻页：数字页码条（照 Go 反代 `pagination.js`）

`pageButtons` 口径与 Go 一致：≤7 页全列；否则 `1 … cur-1 cur cur+1 … last`（cur 在两端时按 Go 的窗口收敛）。
另有 `‹ ›` 上/下一页、跳至输入框（Enter/blur 夹到 `1..pageTotal`）、每页下拉（20/40/60/120/250/500/1000，改动回第 1 页）、
右侧「第 N / M+ 页」。`M+` 表示窗口被 `truncated`（继续翻会按 250 扩窗，不是总数）。

### 21.5 管理界面侧边栏折叠

`App.vue` 桌面端 topbar 加 ☰：`.shell.nav-collapsed { grid-template-columns: 72px 1fr }`，
品牌文字/导航文字/底部状态卡隐藏，图标居中带 `title`；状态存 `localStorage['stash_nav_collapsed']`。
≤1023px 仍走原来的抽屉逻辑（`isCompact` 时不加折叠类）。

### 21.6 门禁与验收

- 新增 `scripts/verify_stashdb_auth.py`（23 项）：ApiKey 头/不自动登录/verify/401 翻译/旧凭据迁移与失败保留。
- `verify_stashdb_performer.py` 扩到 225 项（收藏 mutation 形状、服务层缓存同步、端点 400/OK）。
- 其余 `verify_stashdb_{window,quick,scene,tags,assets}`、`check_ui_*`、`verify_smoke.py` **56/56** 全过。
- 活体验收：API Key 认证 `me=tanlidoushen`；收藏 `favoritePerformer` 双向写入后读回一致；
  翻页 1→2→跳第 5 页地址栏 `?page=5` 且卡片换页；四档宽度 `scrollWidth == clientWidth`。

---

## 22. 演员页筛选合并 + 演员/工作室选择器重做 + 照片组（2026-12 用户需求）

用户原话：**「人物详情的标签筛选 / 工作室筛选 合并到一个模块，参考主界面的筛选，加上其他的筛选的功能，
人物工作室的选择你重新设计一下」「人物详情有个演员图片，一张大图下面是 小图，改成点击小图就会切换大图」**。

### 22.1 一个面板装下四种条件（草稿 + 应用筛选）

- 新增 `admin-ui/src/stashdb/StashdbPerformerFilter.vue`，删掉 `TagFilterBar.vue` 与工作室 chip 墙：
  面板字段 = **标签**（搜索下拉 + 全部包含/任一/排除）· **工作室**（三段式：不限 / 具体工作室 / 整个网络）·
  **发行日期**（起止，手输 + 日历）；**排序不在面板里** —— 是面板上方一条独立轨道
  （默认 / 女演员年龄 / 提交数 / 发行日期 + ↑↓，点了立即生效，见 §24、§33）。
- 交互照 §19：**面板里只写草稿**，点「应用筛选」才 `emit('apply', …)` → 页面 `onFilterApply()` 写
  `filters` 并 `loadScenes()`；「撤销更改」回退草稿；非法日期 / 起晚于止整份不应用。
  面板外的「已选条件」chips（标签/组合/工作室/网络/日期）点 ✕ 立即去条件并重查（与浏览页已选标签同口径）；
  排序不在这里显示——它自己在面板外的轨道上常驻，当前项高亮。
- 四项排序都能带两端日期：全量到手后在本地过滤区间、排序、切片（§33）；没有全量时只有 `date`/`default`
  会先走上游分页，`default` 带两端日期则必须先拉全量（上游序没法「前缀切片」）。
- 工作室两段式的语义（实测 `SceneQueryInput`）：
  - 具体工作室 = `studios: { value: [...], modifier: INCLUDES }`（多选，任一命中）；
  - 整个网络 = `parentStudio: "<父工作室 UUID>"`（单值，含旗下全部子站；实测 Riley Reid 43 部）；
  - 两个入口互斥（切模式清另一个），避免「工作室 ∩ 网络」这种没人想要的交集。
- 排序白名单 `default/date/age/submissions`（+ 兼容旧深链的 created_at/duration；人气已移除，见 §33），
  未知值回落 `date`；方向 `ASC/DESC`，**四项都认方向**（2026-12 修：`age`/`submissions` 原来钉死
  方向，按钮点了没反应；现在 `age` 的 ASC = 最年轻在前/ DESC = 最年长在前，`submissions` 的
  DESC = 最多在前 / ASC = 最少在前，无年龄恒末尾；两端日期 + `default` 那条本地路同理）。

### 22.2 演员 / 工作室选择器：UUID 输入框 → 名称搜索

- 新端点 `GET /admin/api/stashdb/entity-search?type=performer|studio&q=&limit=`（`stashdb/api_search.py`）：
  - 名字搜索走部署版实测可用的 `searchPerformers(term, limit){ count performers{…} }` /
    `searchStudio(term, limit)`（**不是** `queryPerformers(names:)`，后者按名字精确/别名匹配，联想效果差）；
  - `q` 里含 UUID（裸 UUID 或详情页链接）时改用 `findPerformer(id:)` / `findStudio(id:)` 反查，
    芯片里是真实名字而不是 id 前 8 位；
  - 演员行带 `gender/genderIcon/genderLabel/sceneCount/imageId`；工作室行带 `parentId/parentName/aliases`；
    `limit` 夹 1..30（默认 12），非法 `type` 回 400 `bad_request`，上游失败统一 502。
- 新组件 `admin-ui/src/stashdb/StashdbEntityPicker.vue`：
  - 浏览页（`StashDB.vue` 的「演员 / 工作室」字段）走远程搜索（260ms 防抖）；
  - 演员页的工作室选择走 `local` 候选：只列**该演员出演过**的工作室、按作品数排前 24 家、带所属网络，
    输入名字过滤（命中数实时提示），点一下加入、再点移出。342 家不会再一次性铺满一屏。
  - 浏览页原来的两个 UUID 输入框与 `.sdb-adv-*` 样式随之删除；`draft.performers/studios` 仍由这一层
    v-model 写入，`draftChanges()` 照旧按 id 比对。
- `StashdbTagPicker.vue` 支持受控模式（`v-model:tags` / `v-model:modifier`），浏览页不传 props 时
  仍读写 `useStashdbView` 的草稿单例 —— 演员页的面板与浏览页的草稿因此互不污染。

### 22.3 发行日期区间：两端都真筛（下推 + 交集计数）

上游 `SceneQueryInput.date` 是 `DateCriterionInput`，`CriterionModifier` **没有 BETWEEN**（实测 422），
一次只能带一个边界。演员页按「两端都在」的特殊路径处理，而不是像浏览页那样只推一端后靠窗口兜底：

- 两条路径：`A = date < 结束日+1`（DESC 时取这一端，区间结果是 A 的**前缀**）、
  `B = date > 起始日-1`（ASC 时取这一端，同样前缀）；排序在两端都填时强制 `DATE`（面板里下拉禁用并说明）。
- 真实条数 `R = |A| + |B| - |全集|`（`PerformerService._range_total()`，两次 `per_page:1` count + 一次全集 count，
  5 分钟 TTL 缓存）。`page*per > R` 时不再请求上游，直接回空页；最后一页按 `R` 截断，
  多出来的另一端日期不会混进结果。
- 实测 Riley Reid：全集 1294 → 2019–2019 = **71**（第 1 页 40 + 第 2 页 31）；`ASC` 反向同口径；
  `Vixen Media Group` 网络 ∩ 2019 = 4 部。

### 22.4 标签组合「任一」曾经是坏的（顺手修）

浏览页前端把「任一」写成 `ANY`，后端 `normalize_scope` 只认 `ALL/OR/EXCLUDE` → `/window` 直接
400 `tag_modifier 非法：'ANY'`（实测）。现在两端都收：后端 `normalize_tag_modifier()` 把 `ANY` 当 `OR`
的别名（`TAG_MODIFIER_ALIASES`），前端 `TAG_MODIFIERS` 改成 `ALL/OR/EXCLUDE`、`normalizeTagModifier()`
把旧深链里的 `ANY` 迁到 `OR`（地址栏会随之改写成 `tagmod=OR`）。

### 22.5 照片组：点击小图切大图

- 行为本来就是「点小图切大图」（`@click="imageIndex = index"`），2026-12 复核桌面 / 390px 均生效；
  本次补的是**可见性**：大图右下角加「当前 / 总数」角标（例 `1 / 42`），缩略图加
  `title="点击切换大图：第 N 张"`，避免用户不知道小图可点、或切了看不出切了。
- 若用户仍看到旧行为，先确认浏览器拿到的 `index-*.js` 是新包（`/admin/` 的 index.html 引用的 hash）。
- **手机端触摸复核（2026-12，真 `Input.dispatchTouchEvent`，不是 `element.click()`）**：
  390×844 / 360×780、浅色与深色四档，`touchStart`+`touchEnd` 点第 2/6/10/11 张全部切换成功、
  角标与 `.active` 同步；小图条 `overflow-x: auto` 手指横扫可滚（`scrollLeft` 0→239），滚后再点靠后的小图生效；
  缩略图触控区 48×48（≥44），`documentElement.scrollWidth == 350/390`（无整页横向溢出）。
- 顺手修掉的手机端缺陷：`@media (max-width:1023px)` 里大图写死 `aspect-ratio: 16/10`，
  2:3 竖幅人像被 `object-fit: cover` 裁得只剩额头，切了也看不出换了哪张；
  改成与桌面同款 `aspect-ratio: 3/4; max-height: 58svh`（390px 下 362×483），保留 `object-position: top`。
  场景详情页（`StashdbScene.vue`）的剧照本来就是 16:9 横图，**不用**改。

### 22.6 门禁与验收

- `scripts/verify_stashdb_performer.py` 256 项：查询形状（排序/方向走变量）、日期区间交集与末页截断、
  父工作室下推、`ANY` 别名、端点转发（sort/dir/date/parent）与 400。
- 新增 `scripts/verify_stashdb_search.py`（29 项）：type 白名单、limit 夹紧、行形状、UUID/链接反查、502 形状。
- `verify_stashdb_{window,quick,scene,tags}`、`check_ui_coverage.py`、`check_ui_consistency.py` 全过。
- 浏览器实测（容器 18097）：面板四项齐全；「具体工作室」搜 Vixen → 8 家、选 Femdom Empire 50 部；
  「整个网络」选 Vixen Media Group 43 部；网络 ∩ 2019 = 4 部；再叠标签「示例标签A/肛口大开」任一 = 2 部；
  面板外 ✕ / 清空立即重查；浏览页演员搜 Riley Reid、工作室搜 Blacked → 应用后在库 3/5；
  标签「任一」不再 400；桌面 / 390px / 深色三档无横向溢出、截图核验通过。

---

## 23. 主界面排序加「人气」+ 方向透传（2026-12 用户需求）

用户原话：**「主界面的排序也加上，api 端的排序 人气 ↑ 升序」**。浏览页原来四项（默认 / 女演员年龄 /
提交数 / 发行日期）都是**窗口内本地排序**，上游 `sort` 只跟发现流（TRENDING / CREATED_AT）走；现在把
「人气」作为唯一**透传上游**的排序，并让 ↑↓ 方向对它生效（演员页同步加同一项）。

### 23.1 后端：`method=popularity` → 上游 `POPULARITY` + 方向

- `normalize_view()` 的 method 白名单加 `popularity`；`sort_indices()` 对它**不重排**（窗口已是上游序）。
- `window.query()` / `prefetch()`：`view.method == popularity` → `sort_field = POPULARITY`，
  `sort_field` 不再受发现流 `req.sort` 影响；方向取 `view.direction`（`ASC/DESC`）透传上游。
- `queries.build_prefetch_query(filter, sort, direction)` 加方向参数（默认 DESC 保持老行为）；
  `filter_cache_key(...)` 把方向并进 md5（`人气 ASC` 与 `人气 DESC` 是两段不同窗口，必须分开缓存）。
- 与发行日期区间互斥：带日期条件时窗口必须按 `DATE` 从区间尾往回抓（另一端本地过滤），
  所以 `popularity + 日期` 会回落 `DATE`，并把回显的 `sort` 一起改成 `date`（别报「人气」却给日期序）。

### 23.2 前端：第五个页签 + 方向可用性

- `SORT_METHODS / SORT_LABELS` 加 `popularity: 人气`；工具栏排序轨道加「人气」页签（仍是直接生效，不攒草稿）。
- 方向按钮：**不再禁用**。`age` / `submissions` 也认方向（见 §13.3 口径），只是这两项要拉全量
  本地排、首屏慢（见下一条）。
- 已应用日期条件时「人气」页签禁用（`title` 说明原因）；`applyDraft()` 里若把日期应用上去而当前是
  人气，`method` 自动回落 `date`（深链 `?sort=popularity&from=...` 同样在 `applyQuery()` 里回落）。
- 手机 390px：五项 + 方向键收紧内边距（9px）后能排一行（工具栏高 115px，换行版 163px 已弃用）。

### 23.3 演员页同步（§22 补充，后续被 §33 取代）

- 排序与浏览页同一组：默认 / 女演员年龄 / 提交数 / 发行日期；从面板下拉改成面板外的独立页签轨道（§24）。
- 2026-12 后续把「人气」从演员页移除，并把四个排序统一到**一份全量数据**上（§33）：
  `PerformerService._all_scenes()` 拉全量（100/页、≤5000 条）→ 本地过滤/排序/切片，内存 1h + 落盘 24h + 首屏后台预取。
- 截断保护：全量超过 5000 条时响应带 `truncated: true`，页面状态行显示「只对前 5000 部排序」。

### 23.4 门禁与验收

- `verify_stashdb_window.py` 237 项：`build_prefetch_query` 方向参数、缓存 key 含方向、
  人气 DESC/ASC 各自回源、`sortField=POPULARITY`、人气+日期回落 `DATE`/`date`。
- `verify_stashdb_performer.py` 299 项：默认首屏下推 `UPDATED_AT`、全量在手后四种排序零回源、
  落盘/重启命中、预取去重、人气已从场景/搭档两个白名单移除。
- 实测（容器）：浏览页 `POST /window` 人气 ASC → `sortField=POPULARITY`；人气+2019 区间 → `DATE/date`；
  切方向后首条卡片变化；演员页四种排序 0.002–0.03s（§33）；390px 排序轨道一行放下且无横向溢出。

---

## 24. 演员页排序改「面板外独立轨道」（2026-12 用户需求）

用户原话：**「女演员年龄 / 提交数 / 发行日期 你改下改成和主界面一样单独出来的」**。

- 排序从筛选面板里的 `<select>` 拿出来，做成面板上方常驻的一条轨道：
  `排序 [默认|女演员年龄|提交数|发行日期|↓]`，与浏览页吸顶条里的排序轨道同款
  （`.tabs + .tab`，手机端隐藏「排序」文字标签、页签内边距 6px/间距 1px 排一行）。
- **点一下立即生效**（不攒草稿）：`setSort()` / `toggleDirection()` 用当前已应用条件做一份快照
  （`appliedSnapshot()`）改一项就 `emit('apply', …)`，页面重置到第 1 页重查；排序不再进「待应用」提示、
  不再有面板外的排序 chip（轨道本身就是常驻可见状态）。
- 面板里只剩 **标签 / 工作室 / 发行日期** 三块；改日期不动排序（四项都能带区间，本地过滤）。
- 方向键仍与页签同一组（和浏览页完全一致）；`age`/`submissions` 方向固定（按钮禁用 + 文案说明），
  且箭头显示**真实顺序**（年龄升序 ↑、提交数降序 ↓），不沿用上次点过的 ↑↓（浏览页同口径）。
- 验收：桌面 1440 / 手机 390 × 浅色 + 深色截图核验，五项 + 方向一行放下、无横向溢出；
  点「女演员年龄」首条变成 ♀18 岁、点「提交数」首条变化、发行日期区间下切 ↑ 首条 2019-01-11 / ↓ 2019-12-25；
  `check_ui_consistency.py`、`check_ui_coverage.py`、`verify_smoke.py` 全过。

---

## 25. 工作室详情页的场景筛选（2026-12 用户需求）

用户原话：**「stashbd的工作室详情也加上类似演员详情和主界面的筛选」**。演员页（§22/§24）那套
「面板外排序轨道 + 面板内标签/日期 + 已选条件 chips + 草稿应用」原样搬到工作室页，唯一去掉的是
「工作室」条件——页面本身已经限定了工作室，再筛一遍没有意义。

### 25.1 前端

- **复用同一个组件**：`admin-ui/src/stashdb/StashdbPerformerFilter.vue` 新增
  `showStudios`（默认 `true`）。工作室页传 `:show-studios="false"`，面板里只剩 **标签 + 发行日期**，
  排序轨道、chips、草稿/应用/撤销、日期控件与手机端布局全部与演员页一致（不复制第二份）。
- `pages/StashdbStudio.vue`：`sceneFilters` 一份条件被两个 scope（场景 / 本店场景）共用；
  应用筛选后两个 scope 的页码都回 1、只重查当前 scope；切 tab 用同一条件重查（实测切到「演员」再切回来，
  条件与结果都还在）。`resetTabs()` 会连同筛选一起清空（换工作室 / 重新进页面 = 干净状态）。
- 空态文案按条件分支：有标签 → 「这组标签下没有场景」；有日期 → 「这个发行日期区间内没有场景」；
  都没有才回落到「本店没有直接挂的场景 / 上游暂无场景」。
- 排序轨道多一条提示：选了 `女演员年龄 / 提交数` 或两端日期时显示
  「先拉全量再排，首屏较慢（之后走缓存）」。

### 25.2 后端

- `queries.build_studio_scenes_query(scope, tags, tag_modifier, date_from, date_to)`：
  在原 `parentStudio`（含子店）/ `studios INCLUDES`（本店）条件上追加
  - 标签：`ALL → INCLUDES_ALL`、`OR → INCLUDES`、`EXCLUDE → EXCLUDES`（与浏览页/演员页同一张表）；
  - 发行日期：只推**一个**边界（上游 `date` 没有 BETWEEN，见 `date_bound()`），
  - 排序/方向改成变量 `$sort` / `$dir`（原来是写死的 `DATE DESC`）。
- `studio.py::StudioService.scenes()` 的管道与演员页同口径：
  - **下推**：标签、单个日期边界、上游排序枚举 → 一条 GraphQL，`count` 直接用上游的；
  - **本地**：`age` / `submissions`（上游无对应枚举）或**两端日期都填**（要按日期序覆盖整个区间）→
    `_all_scenes()` 分页抓全量（250 条/页、单次上限 5000、并发 4、5 分钟缓存），再本地过滤日期、
    排序、切片；`truncated` 透出给前端提示「只对前 5000 部排序」。
  - 人气排序 + 两端日期互斥：返回前回落成 `date`（界面同时禁用「人气」）。
  - 缓存键含 `tags / tagModifier / sort / dir / dateFrom / dateTo`；`cache/clear` 的
    `invalidate()` 连带清 `_all`。
- `api_studio.py::/studio/{id}/scenes` 新增 `tags`（CSV，逐项 UUID 校验、去重、≤30）、
  `tagmod`/`tag_modifier`（白名单，非法 400）、`sort`、`dir`、`date_from`、`date_to`（YYYYMMDD 整数）。
  响应多出 `tags / tagModifier / sort / direction / dateFrom / dateTo / truncated`。

### 25.3 实测（本机，2026-12）

| 场景 | 结果 |
|---|---|
| `Vixen`（子店，657 部）无筛选 | 657，首条 2019 时间序 = 发行日期 ↓ |
| 同上 + 标签 `示例标签A` ALL | 1224 部（父店 `Vixen Media Group`，4653 部里的命中数） |
| 同上 + 发行日期 2019 | 73 部（2 页），首条 `2019-12-30`；父店同条件 428 部、首条 `2019-12-31` |
| `scope=self` | 0（父店自身不挂场景，与 §14 口径一致） |
| `sort=popularity` | 上游 `POPULARITY` + 方向，首条与浏览页同款热门片 |
| `sort=age` / `submissions` | 本地全量后重排；657 部冷启约 20 秒（一次），之后走缓存 |
| 非法 tags | `400 {"error":"bad_request","detail":"tags 里不是合法的 StashDB UUID：…"}` |

门禁：`verify_stashdb_performer.py`（271/271）、`check_ui_consistency.py`、`check_ui_coverage.py` 全过；
桌面 1440 / 手机 390 × 浅色 + 深色截图核验：排序五项 + 方向在 390px 一行放下、日期输入 265×44 未截断、
无横向溢出、面板内只有「标签 / 发行日期」两块。

---

## 26. 公共模式 × StashDB 浏览：图片模糊遮罩（2026-12 用户需求）

用户原话：**「另外stash版本也使用于公共模式隐藏内容」**，随后澄清：**「stashbd在公共模式主要是把图片加上
emby兼容端口那里的一样的遮罩，而不是把stashbd的信息隐藏」**。所以这里要的和网页端注入脚本
`webclient-jscss/src/public-mode-mask` 是同一件事：**只改显示，不动信息**——标题、标签、演员名、
在库角标全都照旧，只有「内容图」被模糊压暗。

### 26.1 开关与数据面

- 判据与网页端完全一致：`PUBLIC_MODE` 为真且 `PUBLIC_IMAGE_MASK` 不是 `false`。
- 新增轻量端点 `GET /admin/api/stashdb/display` → `{"publicMask": bool}`（不碰上游、不读索引），
  专供前端轮询；`/stashdb/config` 里也带同一个 `publicMask`，供首次渲染直接用。
- **不做服务端模糊**（与网页端同样的理由）：逐图重编码会把 NAS 的 CPU 打满，缓存里还会混两套字节；
  公共模式的定位是「临时对外展示」，遮住观感足够，真要连字节都不给就藏库。

### 26.2 前端

- `admin-ui/src/stashdb/publicMask.js`：`usePublicMask()` 在 `App.vue` 启动时调一次
  （全局生效，四个 StashDB 页不用各自接入），每 15 秒对一次 `/stashdb/display`，
  切回标签页（`visibilitychange`）立刻对齐；读失败保持现状。
- 样式挂在 `body.sdb-public-mask` 下（`admin-ui/src/stashdb/publicMask.css`），强度照网页端：
  `filter: blur(14px) brightness(.68)` + `transform: scale(1.06)`，容器 `overflow: hidden` 防模糊边露白。
- **遮**（内容图）：场景封面 `.sdb-card-img`（浏览页/演员页/工作室页的卡片）、演员头像
  `.sdb-perf-avatar > img`（含卡片、搭档、工作室演员列表）、演员页大图与缩略图
  `.sdb-perf-photo-main img` / `.sdb-perf-thumb img`、场景剧照 `.sdb-scn-photo-main img` /
  `.sdb-scn-thumb img`、场景页演员头像 `.sdb-scn-perf img`、工作室页演员头像 `.sdb-studio-avatar img`。
- **不遮**（品牌/图标，同网页端「库磁贴不遮」那条原则）：厂牌 logo `.sdb-studio-logo`、
  子工作室 logo `.sdb-studio-sub-logo`、国旗 `.sdb-perf-flag`、外链 favicon（`.sdb-*-link-icon`）。

### 26.3 实测（本机，2026-12，`PUBLIC_MODE=1` + `PUBLIC_IMAGE_MASK=1`）

| 位置 | computed `filter` |
|---|---|
| 浏览页卡片封面 `.sdb-card-img` | `blur(14px) brightness(0.68)` + `matrix(1.06, …)` |
| 卡片演员头像 `.sdb-perf-avatar > img` | `blur(14px) brightness(0.68)` |
| 演员页大图 / 缩略图 | 同上一行 |
| 场景页剧照 / 演员头像 | 同上一行 |
| 工作室页 logo | `none`（不遮） |
| 国旗 `.sdb-perf-flag` | `none`（不遮） |

手摘 `body.sdb-public-mask` 后 15 秒轮询自动恢复；桌面 1440 与手机 390 × 浅色 + 深色截图核验：
模糊压暗生效、文字与按钮清晰、无横向溢出、模糊边缘无露白。

### 26.4 走过一次弯路（别再回头）

第一版按「公共模式隐藏内容」的字面把它做成**把屏蔽标签的本地命中当「不在库」**（连同提示条与
`verify_stashdb_local.py` 的 4 条断言），用户直接否掉：「主要是把图片加上…一样的遮罩，而不是把
stashbd 的信息隐藏」。所以：**这套系统里「公共模式」在浏览页的落点只有视觉遮罩**，
「在库」角标、本地播放入口、筛选与计数一律不受影响。

---

## 27. 筛选控件统一重做：一张「筛选卡」骨架 + 一种 chip（2026-12 用户需求）

用户原话：**「stashdb模块的主界面 演员详情。场景详情的筛选控制不是一次生成的而是分别调整添加的，
导致整体看着并不一致，单独查看，也不协调，现在你给我重新设计一下排版的ui，做到自身的协调，
同时和项目本身视觉一致」**。

### 27.1 问题不是审美，是同一个功能写了五份

四处筛选控件分四次加：浏览页吸顶条（§16/§19）、演员页面板（§22）、演员页排序轨道（§24）、
场景页标签卡（§20）。结果同一件事有五种 chip：`.sdb-pick`（10px）/ `.sdb-tag-chip`（12px）/
`.sdb-fav-chip`（11px）/ `.sdb-pfilter-chip`（12px + 种类）+ `.sdb-scn-tag`（12px，选中是实心主色）。
尺寸也对不上：页签 28 vs 32 vs 40，按钮 28 vs 32 vs 36，圆角 7/8/9/10。
更明显的是**版面没有骨架**：演员页的「排序轨道」「筛选按钮」「未加筛选」是三行各自浮在页面背景上，
列表状态行又另起一行，谁都不属于谁；面板展开后是全宽单列，字段之间只有间距没有分节线，
「应用筛选」掉在面板最底下（长面板时滚出视口）。

### 27.2 统一成一套：`admin-ui/src/stashdb/filters.css`

新增共用样式（全局 css，只消费语义令牌，不定义 `:root`、不写裸元素选择器）：

| 类 | 作用 |
|---|---|
| `.sdb-fcard` | 筛选卡骨架（外层仍是 `.card`，这里只排内部行） |
| `.sdb-fbar` | 工具条一行：行首标签 + 控件 + 右侧 `.sdb-fend` 动作；行与行之间只用 1px 线分节 |
| `.sdb-flabel` / `.sdb-fnote` / `.sdb-fmuted` | 行首标签（12px）/ 限制说明（11px faint）/ 占位说明 |
| `.sdb-fchips` | 已选条件行（面板收起时也常驻） |
| `.sdb-fpanel` | 面板：字段用全局 `.form-grid` + `.field`（与设置页同款），底部 `.form-foot` 应用条 |
| `.sdb-chip` / `.is-on` / `.is-plain` + `.sdb-chip-k/.sdb-chip-n/.sdb-chip-name/.sdb-chip-x/.sdb-chip-star` | **唯一的一种 chip**：已选条件、可选标签、网络、收藏全用它 |
| `.sdb-fbtn.is-on` / `.sdb-dirty-dot` | 筛选开关的生效态与「有未应用改动」圆点（浏览页与详情页共用） |

两处刻意的写法（别再改回去）：

- **chip 规则写成 `.sdb-chip.sdb-chip`**：全局按钮基线是 `button:not(...)`（特异性 0,1,1），
  单类名压不过它，`<button class="sdb-chip">` 会被撑成 36px 方角按钮。
- **chip 选中态用实心主色**（与当前页码、主按钮同档）。试过 `--primary-soft` 描边版，
  28px 高的矩形上一眼看不出选没选（浅色主题实测：`#f1e8df` vs `#faf9f7` 几乎同色）。

### 27.3 三处落点

**演员详情 · 场景页签**（`StashdbPerformerFilter.vue` 重写）

```
┌ card ───────────────────────────────────────────────────────────┐
│ 排序 [默认|女演员年龄|提交数|发行日期] [↓]   [筛选 2] [清空条件] │  sdb-fbar
├─────────────────────────────────────────────────────────────────┤
│ 已选 [标签 示例标签A ✕][网络 Vixen ✕][日期 2019 – 2019 ✕]              │  sdb-fchips
├─────────────────────────────────────────────────────────────────┤
│ 标签（通栏）/ 工作室 · 发行日期（两列）                            │  sdb-fpanel
│ 提示 …                                     [撤销更改][应用筛选]   │  .form-foot
└─────────────────────────────────────────────────────────────────┘
```

- 排序仍是「点了立即生效」的独立轨道，但挪进卡里、和「筛选」同一行；三个次级说明合并成 `.sdb-fnote`。
- 没有条件时不再显示「未加筛选」这行灰字（按钮上没有计数就说明没有条件），有未应用改动才显示提示行。
- 面板改两列（`auto-fit` → `.form-grid` 两列）：标签通栏，工作室与发行日期各占一列；工作室从胶囊链改成 chip，
  与标签同一种选中语言。工作室详情页传 `show-studios=false` 时发行日期自动 `wide` 通栏。
- 列表不再混在筛选区：`场景 <strong>` + 「共 N 部 · 第 x/y 页」+ 刷新按钮收进 `.workspace-toolbar`
  （与浏览页列表头同款）；空态换 `.empty-state`；翻页条换成 `.btn` + ‹ › + 34px 页码（与浏览页 `.sdb-pager` 同尺寸）。

**演员详情 · 场景搭档页签**：原先是裸 `input/select/select/button` 一行，现改成同款 `.sdb-fcard` + `.sdb-fbar`
（查找 / 性别 / 排序 / 方向 + 说明），列表头同样是 `.workspace-toolbar`，翻页同样 `.btn`。三种条件本来就即时生效，
所以没有草稿与应用条。

**场景详情 · 标签卡**（320px 侧栏）：标题 + 搜索 / 标签 chip 云 / 已选条 三行都用同一骨架，
卡片本身 `padding: 0` 由行提供内边距；已选条的模式页签回到标准 `.tab`（不再压成 11px/26px），
按钮回到 `.btn` 标准高度；320px 下按钮必然换行，换行后「清空」贴左、「在浏览页筛选」贴右。

**浏览页**：chip 换成 `.sdb-chip`（带「标签」种类前缀），筛选按钮加 `.sdb-fbtn`。
顺手修掉一个真不一致：`activeCount` 原先只数面板字段（胸型/年龄/日期/本地库），
**不算标签/演员/工作室**——只加一个标签时按钮既不变色也没有计数，和演员页对不上；现在三者也计入。

### 27.4 门禁与实测

- `npm run build` 通过；`check_ui_consistency.py` 574 条规则通过（27 个 .vue + 4 个 .css）；
  `check_ui_coverage.py`、`verify_stashdb_assets.py`（49/49）、`verify_smoke.py`（56/56，双端口）通过。
- 几何（1440×1000，容器 18097）：筛选卡 1125×383；工具条 64px 高；排序页签 32px（轨道 40）；
  筛选按钮 36px；面板 2 列，工作室分段与日期输入顶对齐（40 vs 38）；应用按钮 36px。
- 手机 390：`scrollWidth == clientWidth == 390`；日期框 273 + 日历 44，「起/止」标签不换行；
  底部两个按钮各 40px 高；场景标签卡已选条 117px、按钮 40px。
- 深色主题：卡片 `#211e1a`、chip 选中 `--primary`、面板分节线可见；未新增裸色值（全走令牌）。
- 视觉模型复核（桌面/手机/深色）：排序与筛选同处一张卡后不再被误读成「二级页签」；
  标签 chip 选中态可辨认；已选条两行排布（状态 + 模式 / 清空 + 主操作）层级清楚。

---

## 28. 标签收藏改「chip 内直改」+ 卡片小字加提交数/跨性别标记（2026-12 用户需求）

用户原话：**「筛选的标签部分重新设计一下，现在收藏取消收藏都不方便」**、
**「场景卡片的小字部分把提交数和变性人的标志加上」**。

### 28.1 收藏标签：从「回搜索框点星」改成 chip 上直改

旧形态只有两个入口：搜索结果里的 ☆（收藏）和收藏行的普通 chip（点一下加入筛选），
**取消收藏必须再搜一遍同名标签**；而且下拉行是 `grid-column: 1 / -2` 的别名跨列，
把计数和星键挤到第二行，星星按钮被 grid 拉伸成整行宽的隐形大按钮（字形居中漂在行中间，
点行中间反而触发收藏）——这也是「不方便」的一半原因。

现在（`StashdbTagPicker.vue` + `filters.css`）：

- **已选 chip** = `☆/★` + 名字 + `✕`：星键直接收藏/取消收藏当前标签，不用再搜一遍；
  `✕` 仍是移出筛选；两者互不影响（取消收藏不会把标签从条件里拿掉）。
- **收藏行**常驻：chip = `★ + 名字`（点击加入/移出筛选）+ 尾部 `✕`（直接取消收藏）。
  空收藏时给一行 11px 说明「搜索结果里点 ☆，或在已选标签上点 ☆」，否则没人知道这里能收藏。
- 下拉行**显式落格**：名字/计数/星各占 `grid-column`（名字 1、计数 2、星 3 `justify-self:end`），
  星键固定 26px（手机 34px），不再被拉伸成整行宽。
- 新增共用件 `.sdb-chip-split` / `.sdb-chip-main` / `.sdb-chip-fav`（`filters.css`）：
  chip 主体是按钮，主样式必须写在共用文件里，否则会被全局 `button:not(...)` 基线撑成 36px 方角。
  实心选中态（`.is-on`）上的 `✕`/星改前景主色——`fg-muted` 压在 `--primary` 底上几乎看不见。
- 收藏写盘仍走 `POST/DELETE /admin/api/stashdb/fav-tags`（返回全量列表，前端整表覆盖）；
  失败静默（收藏是便利功能，不打断筛选）。

### 28.2 卡片角标：加 ⚧N（提交数已撤回）

用户先说「小字部分把提交数和变性人的标志加上」，随后**撤回**并改成：
**「♀1 ♂1 之外加 ⚧1 就行」**——角标区加一枚 ⚧，不要动小字行；看了截图后又补一句
**「这段再加一个提交」**，于是角标区再加一枚 `提交 N`。

- `card.js`：`otherGenderPerformers(performers)` 取「卡片小字显示 ⚧ 的那一组」= `gender` 既非
  `FEMALE` 也非 `MALE`（TRANSGENDER_* / NON_BINARY / INTERSEX / UNKNOWN 都算）。第一版只认
  `TRANSGENDER_*`，用户拿 Lulu Chu（StashDB 记为 `NON_BINARY`）那张卡来问「⚧ 加哪儿了」——口径
  必须和演员小字的 ⚧ 完全一致，别按字面只收「变性」。
- 角标顺序：`在库 → ♀N → ♂N → ⚧N → 指纹 N → 提交 N`，全部复用 `.sdb-badge`（21px 烟熏胶囊）。
  - `⚧N`：`title="其他性别演员 N 位：名字、名字"`；`cards.css` 新增紫点 `.dot.trans`（`#c07bf0`）。
  - `提交 N`：`getTotalSubmissions(fingerprints)` = 各指纹 `submissions` 之和（与「提交数」排序同口径），
    `title="所有指纹的提交次数合计 N 次"`。
  - `指纹 N` 仍是 `fingerprints.length`（条数，不是提交次数），tooltip 里同时给「N 条 · 提交 M 次」。
- ♀ 角标口径不变（`FEMALE + TRANSGENDER_FEMALE`，§21）：跨性别女同时计入 ♀N 和 ⚧N，⚧ 是补充不是替代。
- 角标行改成 `flex-wrap: wrap`：6 枚（在库 + ♀ + ♂ + ⚧ + 指纹 + 提交）在 269px 卡上会折成两行，
  实测不压标题、不溢出；<170px 容器仍把 `指纹`/`提交` 两枚收掉。
- 小字行保持「工作室 · 日期 · 时长」原样（`join(' · ')`，未做分隔点改造；后续 §30 已改）。

### 28.3 验收

- `npm run build` 通过；`check_ui_consistency.py`（27 个 .vue + 4 个 .css，576 条规则）、
  `verify_stashdb_assets.py`（49/49）、`verify_stashdb_tags.py`（68/68）通过。
- 活体（容器 18097）：搜索结果 `☆` → 收藏行出现 `★ 名字 ✕` → 点 `✕` 收藏行变空（已选 chip 的星转 ☆）
  → 点已选 chip 的 `☆` 又收藏回来；点行内名字只加入筛选、不误触收藏。
- 几何：1440 下拉行 1047 宽，名字 972 / 计数 17@1280 / 星 26@1305（贴右）；手机 390 行 320，
  星 34@313、`scrollWidth == clientWidth == 390`。
- 角标实测：跨性别场景为 `♀3 ⚧2 指纹 4`（title 列出 Larissa TS、Aya Doll），
  同排四枚角标都是 21px 高、同一 y、无换行；手机 390 下 `scrollWidth == clientWidth == 390`。
  10.5px 下 ⚧ 走系统单色字形（不是彩色 emoji），笔画比 ♀ 密一点但不出胶囊。

---

## 29. 卡片标题改单行省略 + 底部信息压成两行（2026-12 用户需求）

用户需求原文：「处理下 stashdb 的卡片 做下布局的优化 标题改成一行就行 超出为省略号 也不要这么大字 主要还是要看图片」。

### 29.1 改动（只动 `admin-ui/src/stashdb/cards.css` + `card.js` 一行）

- **标题恒一行**：`-webkit-line-clamp: 2` + `min-height: 2.5em` 换成
  `white-space: nowrap; overflow: hidden; text-overflow: ellipsis`；字号 14px → **12.5px**、字重 600 → 550
  （容器 <220px 时 12px）。`card.js` 给标题补 `title="…"`，截断后悬停能看全。
- **去掉「两行标题」导致的空档**：`min-height` 一撤，单双行标题的基线差异自然消失（标题高度统一 17px）。
- **元信息单行**：`.sdb-card-meta` 从 `display:flex; flex-wrap:wrap` 改成 block + nowrap + 省略号。
  原来「工作室 · 日期 · 时长」在 230px 窄卡上会折成两行（实测同一排卡片底部高度 59 / 78 两种），现在恒 14px 一行。
- **编号与元信息同行**：`.sdb-card-bottom` 改 `display:grid`，两列 `minmax(0,1fr) auto`：
  标题 `grid-column: 1 / -1` 独占第一行，元信息落第一列（可省略）、编号 `.sdb-card-code` 落第二列右对齐。
  底部块高度由「标题 / 元信息 / 编号」三行压成**两行（53px）**。
- **让图片当主角**：`.sdb-card-scrim` 高度 64% → 40%、末端不透明度 .88 → .42；文字块自带一层
  14px 过渡的「透明 → .6 → .85」渐变，亮图上仍压得住，但只在底部 53px 内生效（图片 150px 高，占 35%）。
  标题/元信息/编号各加一层 `text-shadow`（0 1px 3px rgba(0,0,0,.65)），亮背景（白衣服/肤色高光）下不再发糊。

### 29.2 验收

- `npm run build` 通过；`check_ui_consistency.py` 通过；`verify_stashdb_local.py` 50/50、`verify_stashdb_scene.py` 50/50。
- 几何（1440×900，40 张卡）：卡片 269×291、媒体 269×150；标题恒 17px 高、13/40 触发省略号；
  元信息恒 14px 一行；`.sdb-card-bottom` 高度实测**全部 53px**（改前 59 / 78 并存）；卡片两两无相交、
  `scrollWidth == clientWidth`；手机 390 下卡片 362 宽、`scrollWidth == clientWidth == 390`。
- 视觉（`vision_analyze`）：桌面浅色 / 桌面深色 / 手机 390 三档截图复核——标题单行省略统一、
  底部渐变无生硬黑边、亮图上白字可读、图片仍是第一视觉焦点。
- 坑：无头浏览器里 `document.visibilityState == 'hidden'`，Chrome 不触发 `loading="lazy"` 的图片请求
  （截图里全是灰块）；QC 前要 `img.loading='eager'; img.src = img.src` 强制加载，这不是页面 bug。

---

## 30. 卡底第二行：工作室名太长不再挤掉日期（2026-12 用户需求）

用户需求原文：「工作室代码有时候会因为太长挤压到场景卡片的日期，你给我处理一下改成太长时自动省略号」。

### 30.1 改前为什么会被挤掉

`.sdb-card-bottom` 是 `grid`：第一列 `minmax(0,1fr)` 放标题与「工作室 · 日期 · 时长」整条
（block + `nowrap` + `text-overflow: ellipsis`），第二列 `auto` 放番号。两个问题：

- 元信息是**整条一起省略**的：工作室名太长时省略号落在整行末尾，先被吃掉的就是日期和时长；
- 第二列 `auto` 会被长番号撑开，把第一列压到接近 0 —— 长番号同样会顶掉日期。

### 30.2 改法（`card.js` 元信息分段 + `cards.css` 改 flex）

- `card.js`：`metaParts` 不再 `join(' · ')`，改成「工作室 `<a>` + 日期 `<span>` + 时长 `<span>`」三段，
  分隔点交给 CSS；`codeHtml` 从 `sdb-card-bottom` 的直接子元素挪进 `.sdb-card-meta`（同一行 flex 成员）；
  工作室名与番号都补 `title`，截断后悬停可看全。
- `cards.css`：`.sdb-card-bottom` 由 `grid` 改 **flex 列**（标题一行、元信息一行）；
  `.sdb-card-meta` 改 **flex 行**，压缩优先级写死：
  - 日期、时长：`flex: 0 0 auto` —— **永远完整**，谁太长都动不了它们；
  - 工作室名 `a`：`flex: 0 100 auto; min-width: 3em` + 省略号 —— 先让它吃省略号，压到 3em 下限才轮到番号；
  - 番号 `.sdb-card-code`：`flex: 0 1 auto; min-width: 0` + 省略号 + `margin-left: auto`（有富余空间时靠右）；
  - 分隔点用 `.sdb-card-meta > * + *::before { content: '·' }` 生成（作为固定项的 ::before，不会单独被压缩、
    也不会残留在行首）；番号前 `content: none`，免得右对齐的番号前多一个悬空「·」。
- 容器查询只有 `<170px` 收时长（原口径），没有再按宽度藏番号。

### 30.3 验收

- `npm run build` 通过；`check_ui_coverage.py`、`check_ui_consistency.py`（576 条规则）通过；
  `verify_stashdb_window` 237/237、`assets` 49/49、`tags` 68/68、`local` 50/50、`scene` 50/50、`quick` 209/209。
- 静态样例（真实 `card.js` 渲染 + 真实 `cards.css`，卡宽 260 / 228 / 200 / 170）：
  工作室名超长 → 自己吃省略号；日期、时长、番号全部完整；番号超长 → 只有番号截断；
  两种都超长 → 工作室名先压到 3em，再由番号让位；任何宽度下 `meta.scrollWidth == meta.clientWidth`。
- 活体（容器 18097，40 张卡）：卡宽 230 时 `dateClipped = 0`、`codeClipped = 0`、行溢出 0；
  工作室名超长的卡（Step Siblings Caught / Family Strokes: The Series）以省略号收尾，日期时长完整。
- 视觉（`vision_analyze`）：桌面浅色 / 桌面深色 / 手机 390 三档截图复核——单行不换行、无叠字、
  番号靠右、省略号位置正确。
- 坑：`.sdb-card-bottom` 的 `grid` → `flex` 之后，`grid-column: 2` / `grid-column: 1 / -1` 这类遗留属性要一起删，
  否则看着「没生效」；`sdb-card-code` 的 `max-width: cqw` 方案试过，cqw 只能封顶番号，压不动它抢格子的行为。

## 31. 在库同步：手动按钮 + 刮削入库增量（2026-12-13 用户反馈）

> 反馈原话：「stashdb 浏览界面 由于本地库的变化不能及时同步 本地库 隐藏已在库 开启后也经常漏
> 增加一个按键可以手动同步 同时在刮削入库时候也主动做下增量更新」。

原因有两个，都对得上现象：

1. **索引 TTL 60 分钟**（`STASHDB_REFRESH_MINUTES`）：本地库新扫进来的场景，在这段时间里
   `resolve()` 一律未命中，「隐藏已在库」自然漏；而且没有手动触发入口（`/refresh-scenes`
   早就有了，界面没接）。
2. **刮削写库不通知索引**：`stash_ids` 刚写进 Stash，内存映射还是旧的，只能等下一轮全量同步。

改法：

- **孔径 ①（前端）**：筛选面板「本地库」下面加「同步本地库」按钮 + 「索引每 N 分钟自动同步」提示
  （`StashdbToolbar.vue`）。点它 → `POST /refresh-scenes` → 显示「已同步 N 条映射，正在按新索引重筛」
  → `requestReload(false)` 重取当前页（**不刷上游窗口**：服务端 `localFilter` 是查询时现算的，
  重取就会按新索引筛；`refresh:true` 只会白白重爬一遍上游）。
- **孔径 ②（后端）**：`SceneIndex.note_scene()` + `worker._note_local_index()`。刮削写库成功后
  只查这一条场景的 `stash_ids`（`findScene{id stash_ids{...}}`，带 `public_bypass()`），并进内存映射。
  索引没建过（`ready=False`）时不半建、也不白查 Stash——下一次全量同步会带上它。
- 任何一步失败都只记日志（`[scrape] 在库索引增量更新失败 …`），不影响刮削任务状态。

验证：

- `verify_scrape_heal.py`（6 例）：`note_scene` 不半建 / 只收 stashdb.org / 先到先得；
  worker 在开关关掉或 Stash 报错时不抛（分辨率见 `docs/96` §17 同批门禁）。
- 活体（容器 18097）：筛选面板点「同步本地库」→ `已同步 8639 条映射`，随后窗口按新索引重筛。
- 坑：worker 里要用 `stashdb.runtime.bind(settings)`，`runtime.of()` 只吃 `request`
  （传 `Settings` 进去会抛 `'Settings' object has no attribute 'app'`，第一次真机跑就踩到了，
  因为 `except` 吞成一行 WARNING，容易以为「跑过了」）。

## 32. 排序方向：四个排序都能切，本地排序要有加载反馈（2026-12-13 用户反馈）

> 反馈原话：「演员详情的降序升序点了没作用」。

实测定位到三件事，都不是「按钮没接线」：

1. **`age` / `submissions` 的方向按钮是 `disabled`**（旧口径「固定方向」）。点了当然没反应——
   用户在演员详情页选中「女演员年龄 / 提交数」再点 ↑↓，看到的就是死按钮。
2. **同页「生日」排序（场景搭档）不是死的**，那次看着不动是因为该演员的搭档 `birth_date`
   全为 null（实测上游 stash-box 返回 `birth_date: null`，两种方向自然同序）。
3. **本地排序本身很慢**：`age` / `submissions` 要先把该演员全集拉回来才能排（`_all_scenes`），
   Riley Reid 1294 部实测 44–70 秒。这段时间列表还是旧的那一页，只有一个小小的转圈，
   点完 60 秒没变化，用户的第一反应必然是「点了没作用」。

改法：

- **放开方向**：`window.sort_indices()` 的 `age` / `submissions` 都认 `direction`
  （`age` asc = 最年轻在前、desc = 最年长在前，无年龄恒末尾；`submissions` desc = 最多在前、
  asc = 最少在前）。`performer._local_page` / `studio._local_page` 同步。三个前端组件
  （`StashdbToolbar` / `StashdbPerformerFilter`）删掉 `FIXED_DIRECTION_SORTS` 与禁用态。
- **换排序时给自然方向**：`setSort()`（浏览页 composable + 详情页筛选卡）在选中 `age` 时把方向
  置 `asc`、选中 `submissions` 置 `desc`，否则会继承上一次的 `desc`，切成「最年长在前」还以为是 bug。
  后端 `normalize_view()` 在**没给** direction 时也补自然方向（老调用/深链不吃亏）；
  `performer/studio.scenes()` 用 `dir_given` 区分「没给方向」与「明确给了 DESC」，
  并把这个标记写进缓存 key —— 否则「默认 asc」与「显式 DESC」会撞同一个键，第二次点击拿到旧结果
  （踩过：门禁里 DESC 用例直接返回了 ASC 的顺序）。
- **加载反馈**：`sceneStatus` 在 `loading && loaded` 时显示「正在重新排序…（本地排序先拉全量，可能要几十秒）」，
  不再只留一个小转圈；`_all_scenes` / studio 同款全量翻页并发 4 → 8（44s 量级，且第二次切方向命中
  5 分钟缓存是 0.0s）。
- 门禁：`verify_stashdb_window` 239（age/submissions 双向 + 自然方向）、`verify_stashdb_performer` 272
  （本地页 age DESC 反转、submissions ASC、缓存键含 dir_given）、`verify_stashdb_quick` 217 全绿。
- 活体验证（容器 18097，Riley Reid）：点「女演员年龄」→ `sort=age&dir=ASC`（44s，首张 19 岁）；
  再点 ↑ → `sort=age&dir=DESC`（0.0s 命中全量缓存，首张 1976 年生的 Mick Blue）。列表真的换了序。

---

## 33. 演员页：一份数据排所有排序（人气移除 + 全量落盘 + 后台预取）（2026-12-13 用户需求）

用户原话：**「不能根据一份数据自己排出等价的排序吗，把那个人气排序删了吧」**，随后确认「全删了 这个不需要，一块全做了」。

### 33.1 为什么人气只能删

introspect 部署版 stashdb.org：`Scene` 只有 18 个字段（id / title / details / release_date / production_date /
urls / studio / tags / images / performers / fingerprints / duration / director / code / deleted / edits /
created / updated），**没有任何热度数值**；`SceneSortEnum` 里的 `POPULARITY` 是服务端内部算的序，不暴露原始字段。
所以「本地复现人气」没有数据基础 —— 只能删。演员页两处「人气」（场景筛选轨道、场景搭档下拉）一并移除；
浏览页 / 工作室页那一处走窗口模式（上游排好序后纯切片，不需要回源），保留。

### 33.2 其余四项都等价、都能本地算

| 界面排序 | 上游枚举 | 本地依据 | 落点 |
|---|---|---|---|
| 默认 | `UPDATED_AT` | `scene.updated` | `_page_from_full` else 分支 |
| 发行日期 | `DATE` | `scene.date` | `_page_from_full` date 分支 |
| 女演员年龄 | 无 | `performers[].birth_date` + 场景日期 | age 分支 |
| 提交数 | 无 | `fingerprints[].submissions` 合计 | submissions 分支 |

并列项用 `id` 兜底排序，保证同一份数据每次切出的页序一致（翻页不跳条）；无日期 / 无 `updated` / 无年龄的一律排末尾。

### 33.3 一份数据从哪来、放哪

- `_all_scenes()` 就是这份数据：按 `DATE DESC` 翻页（100/页、并发 8、单次上限 5000）；
- 内存 `_all` 1 小时；落盘 `{config}/stashdb/cache/performer-full/<sha1(key)>.json`，
  默认 TTL 24h（`STASHDB_PERFORMER_FULL_TTL_HOURS`，0=不落盘）、上限 512MB（`STASHDB_PERFORMER_FULL_CACHE_MB`）；
  两项都在**管理界面「设置 → StashDB → 演员全量缓存」**里改（`stashdb` 组因此从 `page` 归到设置页的
  `stashdb` 分区，其余 StashDB 键仍在 `PAGE_MANAGED_KEYS` 里、由「StashDB 浏览」页管理）；
- 键 = `pid|studios|tags|tagmod|parent`（**不含排序**），所以所有排序共用一份；
- `cache/clear?kind=performer` 连带删目录，`kind=all` 也包含它。

### 33.4 首屏不慢的做法

1. `date` / `default` 首屏仍走上游分页（2–4s 出图），同时 `_schedule_prefetch()` 起后台预取（不阻塞渲染）；
2. 全量一到，四种排序全部走 `_page_from_full()`，切排序 / 切方向 / 翻页 ≤50ms；
3. 落盘命中时（第二天再进同一演员、或容器重启后）首屏也是本地，0.01s；
4. 点「年龄 / 提交数」时若预取正在跑，`_await_prefetch()` 等它，而不是把同一批页再抓一遍；
5. 同一条件的预取只排一个任务（`_prefetch_tasks` 去重），并发上限 2（`PREFETCH_CONCURRENCY`）。

### 33.5 实测（容器 18097，Candie Luciani / 307 部）

| 步骤 | 耗时 |
|---|---|
| 清缓存后首屏 `sort=date` | 2.96–4.16s |
| 紧接着点「女演员年龄」（等预取落地） | 8.38s（不是再等一次 17s 全量） |
| 之后 `submissions` / `default` / `date` / `age` | 0.002–0.004s |
| 清内存只留落盘（= 重启后的状态） | 0.004–0.019s |
| 全量落盘体积 | 1.69 MB / 307 部 |

门禁：`verify_stashdb_performer.py` **299/299**（新增：本地四序等价与方向、无值末尾、同值 id 稳定、
落盘/重启命中、TTL=0 不落盘、预取去重与等待）、`verify_stashdb_window.py` **239/239**、`verify_stashdb_scene.py` **50/50**。
UI：桌面 1440 / 手机 390 × 浅色 + 深色截图核验 —— 排序轨道只剩 4 项 + 方向箭头，场景搭档下拉 7 项，均无溢出。

---

## 34. 演员页「TPDB 场景」页签：拿本地 Stash 的 theporndb 链接生成 TPDB 场景卡（2026-12-13 用户需求）

用户原话（大意）：**「刮削流程会在刮削时补一个 TPDB 的链接，现在利用一下——人物详情增加一个按键，
点击后通过 Stash 获取 TPDB 那边的链接，然后根据 TPDB 主页链接生成来源 TPDB 人物详情的场景卡。」**

### 34.1 链路（点一下才走，不预取）

1. 前端 `GET /admin/api/stashdb/performer/{stashdb 演员 UUID}/tpdb?page&per_page&refresh`
   —— 演员页的第 2 个页签「TPDB 场景」，第一次被点开才发请求（与「场景搭档」同规矩）。
2. 后端按 StashDB UUID 在**本地 Stash** 反查演员（`stash_id_endpoint` 只给 `stash_id`、省略 endpoint，
   配置里带不带 `/graphql`、带不带端口都能命中），读它身上的 theporndb 链接：
   - `stash_ids` 里 endpoint 含 `theporndb.net`（排除 `?type=JAV`）→ TPDB UUID；
   - 否则 `urls` 里的 `https://theporndb.net/performers/<slug>` → slug（抓削流程补的多是这一种）。
3. 拿 UUID / slug 打 TPDB 官方 API：`GET {api.theporndb.net}/performers/{uuid|slug}/scenes?page&per_page`
   —— API Key 取自 Stash `stashBoxes` 里 theporndb 那条（与刮削的合集/标记同一把，不在 stashtool 里存第二份）。
4. 场景按 UUID 逐条问本地 Stash（`findScenes` + `stash_id_endpoint` EQUALS，6 并发、单条 10s 上限）
   → 命中就带 `local:{id,url}`，卡片出现「在库」角标与播放按钮。`STASHDB_LOCAL_MATCH` 关掉时整段跳过。
5. 卡片封面**不走客户端直连**：`GET /admin/api/stashdb/tpdb-img?url=`（只放行 `https` + `*.theporndb.net`）
   由服务端代取并落 `AssetCache`（kind=`tpdb`，与 stashdb 图片同一套磁盘缓存/容量清理），
   浏览器拿到的永远是同源地址 —— 图床在浏览器侧慢或被挡时卡片不会留一片灰。

三种「没链路」是正常状态（200 + `linked:false` + `reason`），前端各给一句人话提示：

| reason | 含义 | 界面 |
|---|---|---|
| `not_in_stash` | 本地 Stash 里没有这位演员的 stash_id 映射 | 「本地 Stash 里没有这位演员」 |
| `no_tpdb_link` | 演员在本地库，但身上没有 theporndb 链接 | 「刮削一次就会写进演员条目」+ 去「文件刮削」 |
| `stash_unavailable` | Stash 客户端没注入（配置坏了） | 指向「设置 → 连接」 |

### 34.2 为什么走 TPDB API 不走演员页 HTML

登录后的 TPDB 演员页（Inertia 载荷 `props.scenes`）每页 12 条、**没有场景 UUID**——
没有 UUID 就换不出「在库」角标（本地库的对账键就是 TPDB 的 scene uuid）。API 一条记录直接给
`id(uuid) / slug / site{name,short_name,url} / performers / background{medium,...} / posters`，
`per_page` 实测上限 **25**（30 起 422；请求参数本身合法，是上游在夹）。

### 34.3 文件与职责

| 文件 | 内容 |
|---|---|
| `stashtool/stashdb/tpdb.py` | `TpdbService`：`link()`（链接解析，10 分钟缓存）/ `scenes()`（场景页，5 分钟缓存）/ `_local_map()`（在库比对）/ `_api_json()`（HTTP + 错误映射） |
| `stashtool/stashdb/api_performer.py` | `GET /performer/{pid}/tpdb`：UUID 校验、注入 `app.state.stash`、软错误 200 |
| `stashtool/stashdb/api_assets.py` | `GET /tpdb-img?url=`：主机白名单校验（`tpdb_image_url()`）+ 走 `AssetCache` |
| `stashtool/stashdb/assets.py` | `_fetch` 新增 `kind="tpdb"`：按完整 URL 回源、落盘、`X-Cache-Status` |
| `admin-ui/src/stashdb/tpdbCard.js` | `renderTpdbCardHTML()`：复用 cards.css 的 `.sdb-*` 卡片 class，多「TPDB」来源角标与 TPDB 原页按钮 |
| `admin-ui/src/pages/StashdbPerformer.vue` | 第 2 个页签「TPDB 场景」+ 来源行（写明是本地 Stash 演员 #id 的哪条链接）+ 翻页（12/24 每页） |
| `stashtool/stashdb/runtime.py` | `Runtime.tpdb()` 懒加载单例；`cache/clear?kind=performer|all` 一并清 |

### 34.4 筛选 / 搜索 / 排序：复用「场景」页签那张筛选卡

TPDB 的接口**没有任何筛选参数**（只能按日期倒序翻页），所以条件一律在本地算，分成两条路：

| 请求 | 走哪条 | 代价 |
|---|---|---|
| 无搜索词、无站点/标签/日期/在库条件、排序 = 默认 | 上游分页（1 次请求） | 0.3–1s |
| 上面任一条件成立，或排序换成 发行日期/时长/标题 | 先拉该演员**全量**再本地过滤 + 排序 + 切片 | 10 部 ≈ 1 页秒开；300 部 ≈ 7 页 6s；4600 部 ≈ 187 页 2 分钟（限流） |

- 前端**复用 `StashdbPerformerFilter.vue`**（同一张卡：排序轨道 + 草稿/应用 + chips），
  只多传了几个 props：`sort-choices`（默认/发行日期/时长/标题）、`studio-label="站点"`、
  `show-parent=false`（TPDB 没有「网络」层级）、`show-search`（关键词）、
  `tag-candidates`（标签候选走本地）与 `all-sorts-local`（提示语改成「首次切换要拉全量」）。
  `StashdbTagPicker.vue` 新增可选的 `candidates`：给了候选就只在本地下拉里过滤，不查 StashDB、
  也不显示收藏星（TPDB 的标签没有收藏概念）。
- 搜索口径：标题 / 演员名 / 站点名 / 标签名，大小写不敏感的包含匹配。
- 标签组合：全部包含 / 任一 / 排除（与 StashDB 侧同名同义）；站点按 TPDB 的 site uuid 多选，
  也认 `short_name` 与站名。
- 排序：`default` 用上游顺序；`date/duration/title` 本地排，方向可翻，**缺值（`duration: null`）
  恒排末尾**，同值按 id 稳定 —— 与演员页「无年龄恒末尾」同口径。
- 候选项（站点/标签 + 条数）来自全量，`GET /performer/{pid}/tpdb/facets` 在首屏之后**后台预取**
  （30 分钟缓存）；打开面板时通常已经齐了。面板里看到「正在准备筛选候选…」就是它还在拉。
- **磁力搜索**与 StashDB 卡片同一套：优先 PornoLab 原生弹窗（`data-sdb-pl` + `data-sdb-scene`，
  由 App.vue 挂的 `PornolabSearch` 在 document 上统一接管，带「片商 + 标题」窄查询 + 打分），
  没配 PornoLab 时退回设置里的「磁力/全局搜索」前缀（`STASHDB_SEARCH_LINKS`，留空则不显示按钮）。
  实测 Cherry Kiss 首张卡点磁力 → 弹窗直接给出 1 条 85 分的匹配。

**限流与截断**：ThePornDB 前面是 Cloudflare，并发一高就 1015（实测并发 3 拉 117 页，7 秒内 429）。
所以全量是**串行 + 120ms 间隔 + 退避重试（1.5/3/6s）+ 120s 时间预算**；超预算或被限流就带着
已取到的部分返回 `truncated:true`，并把 `totalAll`（上游总数）与 `collected`（实际取到）分开回给前端，
界面写「只对已取到的 N 部筛选（TPDB 共 M 部），可点 ↻ 再试」——不假装筛的是全集。

### 34.5 有意为之的两处

- **不画 ♀/♂ 计数**：TPDB API 的场景内演员对象**基本不带性别**（`extra.gender` 大量为 `null`，
  只有零星几条有），画出来是「一半卡片有、一半没有」的假信息；演员头像统一首字母占位 + 中性紫渐变。
- **标题单行省略、工作室可压缩**：与 StashDB 卡片同一套 `cards.css`，不为这一个页签另造视觉。

### 34.6 实测（容器 18097，2026-12-13）

| 演员 | 结果 |
|---|---|
| Cherry Kiss Ls（`01a02373-…`，本地 #6049） | 链接来自 `stash_ids` 的 TPDB UUID；10 部 / 1 页；**在库命中 5 部**（本地 9 部里对得上 5 个 TPDB uuid） |
| Mike Adriano（`a311ff77-…`，本地 #2882） | 2907 部；点第 2 页真的换了一批（在库角标 4 个） |
| Cherry Kiss Ls 筛选 | `q=casting` → 3 部；标签 `Gaping` → 10 部；标签「排除 Anal」→ 0 部；`只看已在库` → 6 部（6 个在库角标）；`2026-12` 区间 → 2 部；时长 ASC 排序 → 38:07 起（缺时长的排末尾） |
| Gina Gerson（4600+ 部） | 全量 187 页 / 2 分钟被时间预算截断 → `collected` 2824 + `truncated`，界面明说「只对已取到的 2824 部筛选」 |
| 鮫島（`af53e682-…`，本地 #3520） | `no_tpdb_link` 空态，按钮「去『文件刮削』补 TPDB 链接」 |
| 随机 UUID | `not_in_stash` 空态 |

UI：桌面 1440 / 手机 390 × 浅色 + 深色截图核验 —— 4 列 / 单列网格、角标、来源行换行（中文不拆词）均正常，无横向溢出。

### 34.7 门禁

- `python3 scripts/verify_stashdb_tpdb.py` → **133/133**（链接优先级与 JAV 端点排除、性别映射、
  per_page 夹紧、三种没链路原因、载荷映射（封面/海报/站页/时长/日期/演员链接/在库）、缓存与 `refresh`、
  本地比对关闭不查库、401/403→`tpdb_key_missing`、5xx/非 JSON→`upstream_failed`、端点 400/200/502 三种形状、
  封面代取的主机白名单（放行 cdn/thumb、拦外站/http/伪装域名）、
  筛选（搜索/站点/标签三种组合/日期区间）、四种排序含方向与「缺值恒末尾」、
  全量缓存复用与「换条件只重过滤不重拉」、本地索引只建一次、429 → `rate_limited`、
  端点参数白名单（sort/dir/local/tagmod））。
- 回归：`verify_stashdb_performer.py` 308/308、`verify_stashdb_search.py` 29/29、`check_ui_coverage.py` 通过。

## 35. 浏览体验增强：返回保留现场 / 增量渲染 / 快捷键 / 已看 / 常用组合 / 转码 / 预热（2026-12）

用户反馈「看看有什么方法技巧可以优化浏览体验」，一次落地下面全部项（纯前端为主 + 两处后端）。

### 35.1 返回不丢进度（列表现场缓存）

- 新模块 `admin-ui/src/stashdb/browseSession.js`：模块级 `snapshot` + `navIds`（不落盘；
  列表可能有上千条，sessionStorage 既慢又可能超配额）。
- 点站内链接（场景/演员/工作室）时在 `.sdb-page` 的捕获阶段 `saveSnapshot(true)` 记下列表、
  窗口参数、`resolveMap`、滚动位置与 `lastBodyKey`；详情页 `← StashDB 浏览` 或浏览器后退
  回到 `/stashdb` 时 `restoreSession()` 直接恢复，不再重抓第 1 页、不回顶部。
- 实测（18097，765×380 无头窗口）：滚到 `scrollY=1809` 点开第 25 张卡 → 返回后 `scrollY=1809`、
  列表仍是 80 条（恢复前已加载 80 条）。浏览器 `history.back()` 同样恢复。
- 条件变了（`sessionKey()` 比对 URL + 每页/窗口/语料列表）就不恢复，走正常重查。

### 35.2 增量渲染（不再整墙重画）

- 旧写法 `cardsHtml` computed + `v-html` 每次续页/在库标记更新都重建整墙 DOM
  （实测 800 张 = 4.25MB HTML / 4.0 万节点 / 4580 个 `<img>`，单解析 110ms）。
- 现在 `load()` 先 `resolveLocal()` 拿在库标记，再 `renderAllCards()`（重置）或
  `appendCards()`（`insertAdjacentHTML('beforeend')` 只插新卡）；`.col-3` 加
  `content-visibility:auto` + `contain-intrinsic-size:auto 340px`，卡片图片加 `decoding="async"`。
- 实测：滚到底 40→80 张时第一张 `.col-3` 仍是同一个 DOM 节点（旧写法会被整块替换）。

### 35.3 详情页上下翻 + 页内大图浮层

- `browseSession.navIds` 记当前列表顺序；`StashdbScene.vue` 顶部出现「‹ 上一部 / 下一部 ›」
  与「第 N / M 部」，键盘 ←/→ 翻上一部 / 下一部（输入框聚焦时不抢）。
- 详情主图从「新窗口开原图」改为页内大图浮层（点主图打开，←/→ 翻图集、Esc / 点遮罩关闭，
  右上「原图 ↗」仍开 2000px）；列表里点封面同样是页内大图浮层（标题链接仍进详情）。
- 实测：列表第 25 张 → 详情「第 25 / 80 部」→ 按 → 跳到下一部 → 返回列表仍是 80 条。

### 35.4 键盘快捷键

- `/` 聚焦搜索框、`j`/`↓` 下一张、`k`/`↑` 上一张、`o`/`Enter` 打开选中卡片、
  `p` 播放选中卡片（本地库已有时）、`Esc` 关闭面板/大图/快捷键说明、`?` 打开说明。
- 焦点在按钮/链接上时 Enter 交回原生点击；输入框内不触发。
- 选中卡片加 `.is-kb-active`（主色描边），`scrollIntoView({block:'nearest'})`。

### 35.5 续页预热下一档窗口

- 剩余 ≤ max(2 页, min(200, 窗口 20%)) 时后台发一条 `perPage:1` 的同条件 `/window`
  把下一档窗口（发现流 250→500、普通 +250）落进磁盘缓存，滚到底命中缓存；本地语料
  （`localKey`）不走窗口缓存，跳过。`IntersectionObserver` 预续页边距 600→1200px。

### 35.6 已看标记 + 隐藏已看 + 密度

- `localStorage` 键：`sewf_seen_ids`（最近在前，上限 3000）、`sewf_hide_seen`、
  `sewf_card_density`（compact / standard / large）。点封面/点标题/进详情都会记已看。
- 已看卡片淡化（hover 恢复），「隐藏已看」打开时 `display:none`。面板「浏览」块可切密度：
  紧凑（≤640 两列）/ 标准 / 大图。实测 390 宽紧凑 2 列（176px 每列）、无横向溢出。

### 35.7 生效条件全 chip 化 + 搜索历史 + 常用组合 + 深链补齐

- 生效条件行除标签/关系外，演员、工作室、演员条件、胸型、女演员年龄、隐藏年龄、
  无年龄、发行日期、本地库都渲染成 `.sdb-chip`（点 ✕ 直接摘掉并同步草稿）。
- 搜索框记录最近 12 条（`sewf_search_history`），聚焦出下拉、可点应用、可清空记录。
- 常用组合（`sewf_saved_filters`，最多 20 条）：筛选面板「常用组合」保存当前已生效条件、
  选择后「应用」/「删除」；应用即写 state → 页面 watch 重取 + 写地址栏。
  → 已升级为**筛选预设**（2026-12，见 §35.11）：统一存储 + 工具栏常驻 chip 一键套用 + 详情页共用。
- `toQuery()/applyQuery()` 补齐：`quick`、`feed`、`breast`、`ageMin`、`ageMax`、`hideYoung`、
  `noAge`、`relFrom`、`relTo`、`local`、`gender`（规则 JSON）——分享/刷新完整复原。
  实测 `#/stashdb?quick=anal&breast=fake&ageMin=18&ageMax=25&local=only` 出来 3 个 chip，
  摘掉胸型后地址栏同步去掉 `breast=`；`gender` 规则深链也能还原并删除。
- 排序项补 title（默认 = UPDATED_AT 最近更新；发现流下是该栏目顺序），方向键 title 带上
  当前排序名。**注意**：`applyQuery` 还原 performers/studios 时保留已加载的名字，不再清空。

### 35.8 悬停预览

- 桌面精确指针（`(hover:hover) and (pointer:fine)`）悬停卡片 300ms 后 `position:fixed`
  浮层：大封面（`maxheight=900`）+ 标题 + 工作室/日期/时长/编号 + 演员名（女→其它→男）+ 在库标记；
  指针离开/滚动/按键即消失，不拦截鼠标事件。窄屏/触屏 CSS 隐藏。

### 35.9 后端：缩略图转 webp + 发现流预热

- `stashdb/assets.py`：`img`/`tpdb` 首次回源后 `_maybe_webp()` 用 Pillow 重编码 webp
  （q82；解不开/动图/已 webp/没变小则原样），缓存里存 webp，Content-Type 变 `image/webp`
  （`X-Cache-Status` MISS→HIT 不变）。实测 18097 取一张新图 `maxheight=537`：MISS 返回
  `image/webp` 94166B，二次 HIT 字节一致且 `RIFF/WEBP` 头。
- `stashdb/window.py` 新增 `warm_feed()`：与前端空条件 `/window` 完全同参（scope 空、
  all=false、count=250）把 `TRENDING` / `CREATED_AT` 窗口放热；`Runtime.start()` 起
  `_warm_feeds_loop()`，等 API Key 可用后预热一次、之后每 15 分钟检查（TTL 内只读盘），
  `stop()` 取消；日志出现「发现流预热完成（TRENDING / CREATED_AT）」。

### 35.10 门禁与实测

- `verify_stashdb_window.py` 新增 `test_feed_warm()` → **249/249**；
  `verify_stashdb_assets.py` 新增 `test_webp_transcode()` → **55/55**；
  `python3 scripts/verify_all.py` 全部通过；`npm run build` 成功并更新 `stashtool/webui/`。
- 浏览器实测（18097，新版 bundle）：基础 40 卡首屏无报错；续页 40→80 首卡节点不变；
  点封面开大图浮层且 hash 不变、已看 +1；返回后滚动位置一致；详情 ←/→ 上下翻；
  键盘 j / ? / / / Esc 正常；筛选面板密度/隐藏已看/常用组合保存+套用正常；搜索历史落盘/下拉/清空正常；
  390 宽紧凑 2 列无横向溢出。

### 35.11 筛选预设（2026-12）：一套存储 + 一键套用

用户需求：「对于筛选 可以设定一个保存预设机制 可以一键选择适合的」。

- **统一存储** `admin-ui/src/stashdb/filterPresets.js`：键 `sewf_filter_presets`，形如
  `[{kind, name, data}]`，每种 kind 最多 20 条、同名覆盖、最近保存的在前。
  `kind`：`browse` = 浏览页整套条件（scope + tagModifier + view + quickKey + feedSort，沿用旧常用组合字段）；
  `detail` = 演员 / 工作室详情页的场景筛选卡条件（q / 标签 / 工作室·网络 / 发行日期 / 本地库，**不含排序**）；
  `tpdb` = 演员页 TPDB 页签单独一组（字段值来自 TPDB，不跟 StashDB 混用）。
- **旧键迁移**：启动时读 `sewf_saved_filters` → 转成 `kind=browse` 写入新键并**删除旧键**（只迁一次）。
- **浏览页（`StashdbToolbar.vue`）**：筛选条下面常驻一行 `.sdb-presetbar`（`预设` + 每个预设一颗 `.sdb-chip`），
  **点一下即套用**（`applyFilterCombo` → 写 state → 页面 watch 重取 + 写地址栏）；与当前已生效条件完全一致的那颗
  高亮 `.is-on`（`activeFilterComboName()` 用归一键序 JSON 比对）。**一条预设都没有时这一行也照样显示**：
  「还没有保存的筛选预设」+「保存当前条件」按钮（展开筛选面板并把焦点送到预设名称输入框）——不能因为
  `v-if="savedFilters.length"` 把入口整行藏掉（用户反馈「功能做了看不到」）。面板里的字段叫「筛选预设」，保留
  选择 / 应用 / 删除 / 起名「保存当前」。
- **详情筛选卡（`StashdbPerformerFilter.vue`）**：卡片里（`.sdb-fchips.sdb-presetrow`）常驻同一排预设 chip，
  点一下直接 `emit('apply', …)` 重查；面板底部「筛选预设」一块管理保存 / 删除。
  **空态与浏览页同款**：没有预设时这一行也显示「还没有保存的筛选预设」+「保存当前条件」（展开面板并聚焦名称框），
  别再写 `v-if="presets.length"` 把入口藏掉。
  `presetKind` prop 默认 `detail`（演员页 + 工作室页共用一份），TPDB 页签传 `tpdb`。
  套用前按当前页面能力清洗：工作室页没有工作室/网络筛选 → 丢掉 studios/parent；没有本地库 → localFilter 置 none；
  日期起晚于止视为清空；排序保持当前选择。
- **实测**（18097 新包）：浏览页保存「测试预设A」→ 工具栏出 chip 且高亮 → 胸型改「天然」应用后 chip 熄灭 →
  点 chip 一键恢复（`sewf_breast_filter` 回到 none、chip 重新高亮）；旧键 `sewf_saved_filters` 自动迁成
  `[browse, 旧组合]` 且旧键清空；演员详情页保存 / 套用（清掉日期条件）/ 删除均正常；390 宽下预设行
  `scrollWidth == clientWidth`（347）、chip 高 34px。

## 36. 筛选「标签组」条件（2026-12-20）

需求：「筛选的标签也增加标签组 然后把那个示例标签A标签组加上」。做法 = 复用「⚙ 语料」里配置的标签组（同一份配置，不另存一套）。

- **前端（`StashdbTagPicker.vue`，仅浏览页非受控模式）**：搜索框上方常驻「标签组」行，chips 显示「组名 + N 个 · 任一/全部」；
  点一下即写入 `draft.tagGroup = key`；再点/点 ✕ 取消。**与单个标签互斥（单选一个组）**：选组清空 `draft.tags`
  并把 `draft.tagModifier` 回 `ALL`；选单个标签（搜索/收藏）自动清掉 `draft.tagGroup`。
- **状态/草稿/预设/深链**：`state.scope.tagGroup`（key 字符串，`localStorage` 键 `sewf_tag_group`）；`draft.tagGroup` 走
  「草稿 + 应用筛选」（`draftChanges` 显示「标签组」）；`normalizeCombo` 的 scope 带 `tagGroup` → 预设保存/套用自动带上；
  深链 `?group=<key>`；生效条件行显示 chip「标签组 · 示例标签A（150 个 · 任一）」可一眼移除。
- **请求体**：`POST /window` 顶层带 `tagGroup: key`（不在 scope 里，URL/预设保持短）。后端 `window.query`
  用 `quick.group_condition(key)` 展开成 `scope.tags = tagIds` + `tag_modifier = AND/ALL · OR/OR` 再走原管线；
  `localKey` 分支由 `quicktags.local_window` 直接读 `tagGroup` 按组匹配过滤本地语料（与当前语料同 key 时跳过）。
- **自动接管本地语料**：`_corpus_key_for_scope` 放宽：scope 标签集合恰好等于某个已就绪语料的标签组、
  且关系匹配（OR 组要求 `OR`；AND 组要求 `ALL`；单标签等价）时返回该语料 key；自动接管时把 scope 的 tags 剥掉
  （语料本身就等于该条件，否则本地窗口会把组员标签再当额外交集）。实测「选示例标签A组」= `autoLocal:true`、`filteredTotal 244699`、
  `+ 胸型天然` = **129,191**；`tagGroup + 关键词` 走上游展开 `tags(150个,INCLUDES) + text`（实测 `total 34680`）。
- **上游过滤串上限**：`queries._validate_filter_fragment` 4096 → **16384**（150 个 UUID 的 tags 条件约 6.3KB；`_MAX_IDS=200`）。
- **组合限制**：语料页签 + 另一个筛选标签组在本地可算（`local_window` 的 `tagGroup`）；但回落上游（带了关键词/演员/工作室或
  语料未就绪）时两段标签条件拼不进一段 `tags` → `quickComboIssue()` 直接提示、不发错查询。
- **门禁**：`verify_stashdb_quick.py` 261/261（组接管 / local_window tagGroup 过滤 / AND 组）；`verify_stashdb_window.py` 250/250（含 150 id 过滤串）；
  浏览器实测：面板「标签组」行 → 选「示例标签A 150 个 · 任一」→ 应用 → 地址栏 `?group=anal`、状态「场景共 244699」、生效条 chip；
  深链刷新复现；保存预设（`scope.tagGroup:"anal"`）→ 清空条件 → 点预设 chip 一键恢复；互斥（选单标签→组灭、点组→单标签清）；
  收尾已删测试预设与 `sewf_*` 本地键。

## 37. 详情页筛选也接「标签组」（演员/工作室场景筛选卡，2026-12-20）

需求：「演员场景详情加了筛选标签组了吗」。上一轮 §36 只接了浏览页 `StashdbTagPicker`，演员详情（`StashdbPerformer.vue`）与工作室详情（`StashdbStudio.vue`）的场景筛选卡用的是同一组件（`StashdbPerformerFilter.vue` → `StashdbTagPicker` 受控模式）此前没有组。

- **组件**：`StashdbTagPicker.vue` 受控模式支持 `v-model:tag-group`（props `tagGroup` / emits `update:tagGroup`）；标签组行仍仅本地候选模式（TPDB `candidates` 数组）隐藏。选组 emit `tagGroup + tags=[]`，选单个标签 emit `tagGroup=''`（互斥）。
- **筛选卡 `StashdbPerformerFilter.vue`**：`draft.tagGroup`、应用值 `tagGroup`（`sanitizePresetData` / `filterSnapshot` / 预设保存套用 / 已选 chip「标签组 · 示例标签A（150 个 · 任一）」可单条 ✕ / 清空条件 / 计数）；`groupsEnabled = !Array.isArray(tagCandidates)`，TPDB 页签不显示；`onMounted` 若无 `state.tagGroups` 就 `api.stashdbQuickTags()` 拉一次（只存组配置，不依赖语料就绪）。
- **页面请求**：`StashdbPerformer.vue` / `StashdbStudio.vue` 增加 `filters.tagGroup` / `sceneFilters.tagGroup`；`loadScenes` 带 `tag_group=<key>`（组生效时 `tags/tagmod` 为空）；`resetSceneFilters`/`clear`/`hasSceneFilters`/空态文案同步。
- **后端**：`GET /admin/api/stashdb/performer/{id}/scenes` 与 `GET /admin/api/stashdb/studio/{id}/scenes` 新增 `tag_group=<语料组 key>`（`_GROUP_KEY_RE ^[A-Za-z0-9_.-]{1,48}$`，非法 400）；`performer.scenes` / `studio.scenes` 顶层解析：`quick.reload(); quick.group_condition(key)` → 展开为该组 `tagIds` + `tag_modifier`（OR 组 OR / AND 组 AND），再走原缓存键与查询（**150 个 tag id 不进 URL，也绕开端点 `_MAX_TAGS=30`**）；未知组 key 忽略该条件。
- **实测**：
  - `verify_stashdb_quick.py` 267/267（新增：演员/工作室场景服务 `tag_group` 展开、上游查询带 `INCLUDES` 两 id、未知组忽略、详情 `tag_group` 端点转发）；`verify_stashdb_performer.py` 310/310（新增 `tag_group` 非法 400 / 未知忽略）；`verify_stashdb_window.py` 250/250。
  - API：Luna Colombiana 演员场景 `tag_group=anal` → 46 部、`tagModifier=OR`、回显 150 标签；其工作室 → 24 部。
  - 浏览器：演员详情页筛选卡出现「标签组·示例标签A 150 个·任一」→ 应用后「共 46 部」+ 已选 chip；互斥切换正常；预设保存 `scope.tagGroup:"anal"` → 清空条件（67）→ 点预设 chip 恢复 46；TPDB 页签无标签组行；工作室详情页同样出现标签组并筛出「共 24 部」。
