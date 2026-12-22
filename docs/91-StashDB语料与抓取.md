# 91 · StashDB 语料与抓取（设置界面设计）

> 状态：**已实现**（2026-12；界面 2026-12-21 重做为独立页面）。原型：`docs/mockups/quicktag-crawl-ui.html`
> 落地：`stashdb/quicktags.py`（增删改/进度/取消/磁盘上限）+ `stashdb/api_quick.py`（5 个端点）
> + `stashdb/api_tags.py` 的 `GET /tags/by-ids`（按 stashdb tag id 回显标签名）
> + `admin-ui/src/pages/StashdbCorpus.vue`（`#/stashdb/corpus`，入口在 StashDB 页签右侧「语料」）
> + 门禁 `scripts/verify_stashdb_quick_config.py`（41 项）、`scripts/verify_stashdb_tags.py`（含 by-ids）。
> 关联：`docs/90-StashDB本地化.md` §7.8（`quicktags.py`）、§7.3（窗口服务自动接管语料）

## 1. 现状（两个项目都一样）

| 位置 | 现在有什么 | 缺什么 |
|---|---|---|
| stashdb-proxy（8900，Go） | 页签上的「同步语料」按钮：点击 = 增量、Shift + 点击 = 全量对账；同步中轮询状态、按钮上显示条数 | 语料只能在 `config.json` 的 `quickTags[]` 里手写；看不到下次抓取时间、进度、占用；不能临时抓别的标签、不能暂停/删除/改周期 |
| stashtool（18097） | 同上（`/quick-tags` + `/quick-tags/sync`），配置来自设置页的 `STASHDB_QUICK_TAGS` JSON 文本框 | 同上；且设置页是个裸 JSON 文本框，改一条要懂 schema |

结论：抓取能力后端早就有了（首次全量 / 周期增量 / 每日对账 / 偏移索引 / 本地窗口），
**缺的是一层「看得见、改得动」的管理界面**。

## 2. 目标

1. 语料的增删改、周期、开关全在页面里做，不再碰 JSON。
2. 能一眼看出：份数、条数、磁盘占用、上次/下次增量与对账、当前是否在抓、进度、失败原因。
3. 支持**临时全量抓任意标签**（不进定时），也支持**定时抓取**（全局默认 + 单条覆盖）。
4. 抓取中可取消；删除时可选择「只移出定时」或「连文件一起删」。

## 3. 界面结构（2026-12-21 重做）

入口：StashDB 浏览页 → 快捷标签页签右侧 **`语料`**（虚线描边，和页签同排）→ 跳到独立页面
`#/stashdb/corpus`（路由 `hidden: true`，不占侧栏；页头有「返回 StashDB 浏览」）。
独立页 + 居中编辑对话框替代原来的 460px 侧滑抽屉：抽屉太窄，标签组（实测 146 个标签）
和周期/开关挤在一起，增改都难用。

```
语料与抓取                                     [← 返回 StashDB 浏览] [+ 新建语料组]
┌ 全局定时与磁盘 ─────────────────────────────────────── [已保存] ┐
│ [开关] 定时抓取总开关 | 默认增量周期 [每 8 小时▾] | 默认对账周期 [每天 03:00▾] │
│ 语料磁盘上限 [5120] MB | 磁盘占用 ▓▓▓░░░ 910 MB / 5.00 GB (18%)   │
│ 当前默认周期：…                                  [保存全局设置]    │
└──────────────────────────────────────────────────────────────┘
语料组 1 份 · 1 就绪                                            [刷新]
┌ 示例标签A ──────────────────────────────────────────────── [就绪] ┐
│ 201,175 条 · 增量 每 8 小时 · 对账 每 10 天 03:00             │
│ [匹配：任一（OR）] [纯示例标签A] [肛阴交替插入] … [+138]            │
│ 上次增量 08:01      下次增量 16:00      下次对账 12-31 03:00   │
│ [立即增量] [全量重抓] [编辑]                          [删除]   │
└──────────────────────────────────────────────────────────────┘
```

### 3.1 列表卡片

| 元素 | 内容 / 行为 |
|---|---|
| 标题行 | 组名（`label`）+ 原名（`name`，不同时显示）+ 状态胶囊：`未就绪 / 就绪 / 抓取中 / 已停用 / 一次性 / 失败` |
| 元信息行 | `条数`（未就绪显示「尚无语料」）+ 增量周期 + 对账周期（预设周期显示中文，自定义原样显示 cron） |
| 标签行 | `匹配：任一（OR）/全部（AND）` + 前 8 个标签（名字由 `/tags/by-ids` 回显）+ `+N`；一次性/停用另标胶囊 |
| 时间行 | 上次增量、下次增量、下次对账（不自动抓显示「不自动抓」） |
| 抓取中 | 进度条 + `已抓 N/M（p%）· x 条/秒 · 约 N 秒` + `取消抓取`（清 `.tmp`，保留上一份语料） |
| 操作 | `立即增量`（主）/ `全量重抓` / `编辑`（打开编辑器）/ `删除`（行内二次确认：删语料文件 / 仅移出定时 / 取消） |
| 失败 | 红色边 + 失败原因（`not authorized` / `upstream_failed` …） |

### 3.2 新建 / 编辑（同一个对话框）

「新建语料组」与每行「编辑」共用居中对话框（桌面 760px，手机全屏），一次表单改完：
组名（留空按首个标签自动生成）、标签组搜索与已选 chips（可多选 / 点 chip 移除，已选多时内部滚动）、
匹配方式（`任一（OR）`/`全部（AND）`，`.tabs`）、抓取计划（参与定时 / 启用）、
增量周期与全量对账周期（**预设下拉**：不自动 / 每 1·2·4·6·8·12 小时 / 每天 03:00 等，或「自定义 cron…」填 5 字段）、
条数上限（默认 300000，至少 1000）。编辑已有组时改标签组/匹配方式会弹 warn 提示
「旧语料作废并自动重抓」（后端 `_load_from_disk` 发现 meta 的 tagIds/tagMatch 不一致就不加载旧语料）。

- 保存走 `POST /quick-tags`（新建）或 `PATCH /quick-tags/{key}`（编辑），成功后关框、刷新列表。
- 搜索复用 `GET /admin/api/stashdb/tag-search`（本地中文/别名索引 + 云端兜底）；结果行显示
  中文名 + 英文名 + 场景数 + `已选` / `已在「某组」` / `加入组`（无 StashDB 映射的行灰显不可选）。
- 已选标签名字由 `GET /admin/api/stashdb/tags/by-ids?ids=a,b`（分批 80 个）回显；未映射的用 id 前 8 位兜底。
- 校验在客户端先拦一遍（未选标签 / 组名为空 / 自定义 cron 不是 5 字段 / 上限 < 1000），
  服务端仍走 `validate_quick_tags` 二次校验。

> 标签组（2026-12-20）：可搜多个标签组成**标签组**（点选加入组、可移除），选 `任一（OR）`/`全部（AND）`；
> `POST /quick-tags` 传 `{tagIds[], tagMatch, name, label, schedule}`。可以建多组（各自一份语料 + 页签），
> 标签允许跨组重叠，完全相同的标签集合会被拒。
> `PATCH /quick-tags/{key}` 支持 `{tagIds, tagMatch, label, schedule, enabled, syncCron, reconcileCron, maxItems}`。
> 上游 `queryScenes.tags` 只有一段条件：
> 「标签组(OR) + 额外标签 + 关键词/演员/工作室」这种组合上游表达不了，前端 `quickComboIssue()` 会直接提示（不发错查询）。
> 演员 / 关键词等组合条件仍走上游窗口（与现状一致）。

## 4. 后端契约（需要新增/扩展）

### 4.1 `GET /admin/api/stashdb/quick-tags`（扩展）

```json
{
  "enabled": true,
  "schedule": true,                 // 新：全局定时抓取开关
  "defaults": {"syncCron": "0 */8 * * *", "reconcileCron": "0 3 * * *", "maxItems": 300000},
  "disk": {"bytes": 805000000, "limitBytes": 5368709120},
  "tags": [{
    "key": "anal", "name": "示例标签A", "label": "示例标签A", "tagIds": ["…"], "tagMatch": "OR", "tagId": "…",
    "ready": true, "total": 244699, "loaded": 244699, "capped": false,
    "syncedAt": 1796951492, "reconciledAt": 1796945941,
    "nextSyncAt": 1796976292, "nextReconcileAt": 1797032341,   // 下一次 cron 触发点
    "syncCron": "0 */8 * * *", "reconcileCron": "0 3 */10 * *",  // 空串=该档不自动
    "schedule": true,               // false = 一次性
    "syncing": false, "error": "",
    "progress": {"fetched": 1550, "total": 4078, "rate": 260, "startedAt": 1796951600} // 抓取中才有
  }]
}
```

### 4.2 写操作

| 方法 | 路径 | 作用 |
|---|---|---|
| `POST` | `/quick-tags` | 新增一条 `{tagIds[]（兼容 tagId）, tagMatch, name, label, key?, schedule, syncCron?, reconcileCron?, maxItems?}` → 写 `STASHDB_QUICK_TAGS` + `reload()`，可选 `startNow`（默认 true） |
| `PATCH` | `/quick-tags/{key}` | 改 cron（`syncCron`/`reconcileCron`，留空=该档不自动）/ 暂停（`enabled:false` 保留语料停定时）/ 转定时（`schedule:true`）/ 改 `tagIds`、`tagMatch`（旧语料过期等重抓）、`label` |
| `DELETE` | `/quick-tags/{key}?purge=1` | `purge=0` 只移出配置（语料留着）；`purge=1` 连 `<key>.jsonl/.meta.json` 一起删 |
| `POST` | `/quick-tags/{key}/cancel` | 取消进行中的抓取：cancel task → 删 `.tmp` → 保留上一份可用语料 |
| `POST` | `/quick-tags/settings` | 全局开关 + 默认 cron + 磁盘上限（`diskMB`） |
| `GET` | `/tags/by-ids?ids=a,b` | stashdb tag id → `{id, zh, en, sceneCount}`（编辑器/列表回显标签名；未映射也保留一行） |

写配置统一走「改 `STASHDB_QUICK_TAGS`（或新键）→ `QuickTagStore.reload()`」，不再直接改 `config.json` 文本。

### 4.3 新增配置项

| 键 | 默认 | 说明 |
|---|---|---|
| `STASHDB_QUICK_SCHEDULE` | `true` | 全局定时抓取开关（关 = 只保留语料） |
| `STASHDB_QUICK_SYNC_CRON` | `0 */8 * * *` | 新增条目的默认增量 cron（标准 5 字段：分 时 日 月 周） |
| `STASHDB_QUICK_RECONCILE_CRON` | `0 3 * * *` | 新增条目的默认全量对账 cron |
| `STASHDB_QUICK_DISK_MB` | `5120` | 语料磁盘上限；超了按最久未用（meta `syncedAt` 最旧）淘汰整份语料 |

### 4.4 内部改动

- `quicktags.py`：抓取函数（`_crawl_full` / `_crawl_incremental`）每页更新 `tag.progress`；`sync()` 保留 `asyncio.Task` 句柄供 `cancel()`；`schedule:false` 的条目在 `_plan()` 里直接返回 `None`（不排定时），但仍允许手动 sync。
- 状态里的 `nextSyncAt / nextReconcileAt` 由「上次同步/对账之后的下一个 cron 触发点」算，不落盘；cron 空串给 0。
- 旧配置迁移：启动时 `_migrate_quick_schedule` 把 `STASHDB_QUICK_CRON` / `STASHDB_QUICK_SYNC_HOURS` / `STASHDB_QUICK_RECONCILE_HOURS` 和每条 `syncHours` / `reconcileHours` 换算成 cron（`8h → 0 */8 * * *`、`24h → 0 3 * * *`、`240h → 0 3 */10 * *`）后删旧键。
- 语料目录大小：`quick-tags` 目录 `os.scandir` 求和，带 30s 缓存（避免每次 status 都扫盘）。

## 5. 已定稿的取舍（按「最完善」定，附理由）

| # | 决定 | 理由 |
|---|---|---|
| 1 | 入口只有 StashDB 页的「⚙ 语料」抽屉；设置页那个裸 JSON 字段（`STASHDB_QUICK_TAGS`）从表单撤掉，换成一行「在 StashDB 浏览页管理 →」链接（键保留） | 两处都能改必然漂移；语料的使用场景就在浏览页 |
| 2 | 「只抓这一次」抓完**保留语料、不进定时**，行上标「一次性」+「转为定时」 | 临时看某标签是常见需求，抓完即删等于白抓；自动转定时又会偷偷多跑一份 |
| 3 | **做「取消抓取」**：中断任务 + 删 `.tmp` + 保留上一份语料（列表标「可能过期」） | 全量十分钟级，卡住不能干等 |
| 4 | 定时 = **全局开关 + 全局默认周期 + 单条覆盖**；全局关掉时手动同步仍可用 | 一个总开关应对出门/排障，单条满足个别标签抓勤一点 |
| 5 | 删除**默认连文件一起删**，弹窗里给「仅移出定时（保留语料）」 | 点删除多半是想腾空间 |
| 6 | 磁盘上限默认 **5 GB**，超了按「最久没同步」整份淘汰并提示 | 单标签最大约 0.8 GB，5 GB ≈ 6 份；有上限才不会塞满系统盘 |

附加细节：新增时标签已存在 → 提示并跳到该行；「加入定时抓取」前按 `条数 ÷ 250` 估时（>3 万条先提示）；
每行「上次增量」可展开看最近一次结果；抽屉关掉抓取继续跑，重开仍能看到进度（进度只在服务端）。

## 6. 落地顺序（确认后开做）

1. 后端：status 扩字段（schedule/nextAt/progress/disk）+ 写操作四个端点 + cancel + `schedule` 语义 + 磁盘上限；门禁 `scripts/verify_stashdb_quick_config.py`（离线，用临时配置目录）。
2. 前端：`pages/StashdbCorpus.vue`（独立页面 `#/stashdb/corpus`：列表 + 新建/编辑对话框 + 进度轮询），入口替换现有「同步语料」按钮。
3. 验收：手机 390 / 桌面 1440、深浅色；抓取中进度真的走；取消后 `.tmp` 清掉、语料仍可用；一次性语料不出现在定时里；删除 `purge=1` 后磁盘占用下降。
## 附：筛选端把语料组当筛选条件（docs/90 §36/§37）

- 浏览页筛选 `?group=<key>`；演员/工作室详情场景筛选卡 → `performer|studio /scenes?tag_group=<key>`（后端 `quick.group_condition(key)` 展开 tagIds + OR/AND，绕开 `_MAX_TAGS=30`）。
- 语义：组按自身 `tagMatch`（OR→INCLUDES / AND→INCLUDES_ALL）；与单个标签互斥；未知 key 忽略。
