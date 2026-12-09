# 自定义媒体库（Saved Filters 口径）设计说明

## 为什么重做

旧的自定义库只能「按标签（任一/全部）+ 按文件路径前缀」圈片，而 Stash 自己的
筛选面板（Saved Filters）有 40 多个条件：评分、日期、时长、分辨率/方向、码率、
演员/工作室/合集、缺失字段（`is_missing`）、已整理、AND/OR/NOT 组合……两条能力
先天不对等，用户在 Stash 里调好的筛选器没法搬过来，只能手动重建一个近似品。

2026-12 起自定义库的筛选条件**直接采用 Stash 已保存筛选器的 `object_filter`
形状**，因此：

- 「一键导入」= 原样搬过来，不丢条件、不改语义；
- 能力上限 = Stash 筛选面板的上限，以后 Stash 加字段不用改我们的配置结构；
- 场景库之外的演员 / 工作室 / 合集筛选器也能落成对应形态的磁贴库。

## 数据模型

`CUSTOM_LIBRARIES` 每项：

```json
{
  "id": "clib-4",
  "name": "180",
  "mode": "scenes",                 // scenes | performers | studios | movies
  "filter": {                        // Stash object_filter 原样形状
    "tags": {"modifier": "INCLUDES_ALL",
             "value": {"items": [{"id": "189", "label": "180°视角"}],
                       "depth": 0, "excluded": []}},
    "is_missing": {"modifier": "EQUALS", "value": "cover"}
  },
  "find": {"sort": "date", "direction": "DESC"},   // 客户端没发 SortBy 时的默认排序
  "source": "6"                                     // 来源于哪条 Stash 已保存筛选器
}
```

- `mode` 决定实体与 Emby 侧形态：`scenes`/`movies` 是影片型库（`CollectionType=movies`），
  `performers`/`studios` 是磁贴型库（与内置的演员/工作室库同形）。
- 标签等 ID 条件同时保留 `id` 与 `label`：查询用 id，界面用 label；
  老配置（只有标签名）保留 `label` 缺 `id`，查询时按名字解析（15 分钟缓存）。
- `find.sort` 的取值必须是该实体在 Stash 里真实支持的排序字段
  （清单抄自 `pkg/sqlite/*.go` 的 `*SortOptions`），写入口径会拒绝非法值。
- 旧的 `tags` / `logic` / `paths` 三键在 `Settings.load()` 里一次性换算成
  `filter`（`_migrate_custom_libraries`），运行期只认 `filter`，不再有第二套路径。

## 翻译层（stashtool/library_filters.py）

保存筛选器格式与 GraphQL 输入格式并不一致，差异全部集中在 `to_graphql()`：

| 存盘形状 | GraphQL 需要 | 处理 |
|---|---|---|
| `tags/studios/groups/performer_tags.value = {items,depth,excluded}` | `HierarchicalMultiCriterionInput{value:[ID!],modifier,depth,excludes}` | 取 `items[].id`（无 id 用 label 反查）、`excluded → excludes` |
| `performers/movies/galleries`（同样带 items） | `MultiCriterionInput{value:[ID!],modifier,excludes}` | 同上，不带 depth |
| `is_missing` / `has_markers`：`{modifier, value:"cover"}` | 字段本身是 `String` | 只接受 `EQUALS`，直接取值 |
| `organized/interactive/...`：`{modifier, value:"true"}` | `Boolean` | 转布尔，`NOT_EQUALS` 取反 |
| `gender`：`{value:["Female"]}` | `GenderCriterionInput{value_list:[GenderEnum!]}` | 枚举大写；单值 + EQUALS 时用 `value` |
| `resolution`：`"1080p"` | `ResolutionEnum` | 显示串 → 枚举（`FULL_HD` 等） |
| `duration/rating100/...`：可能带 `value2` | `IntCriterionInput` | 数字化；`IS_NULL` 在 Int 条件上无法表达，丢弃 |
| `AND/OR/NOT`：可能是列表 | schema 是**单个** FilterType | AND/NOT 列表合并成一个对象；OR 列表无法表达 → 报错 |
| 未知字段 | — | 原样透传，由 Stash 的 GraphQL 校验报错（预览/导入都会把错误原文回显） |

取作用域的三个入口都走同一份翻译结果：
`router._scene_scope`（列表/详情/计数/文件夹）、
`panels.scene_filter_clause_for_parent`（`Items/Filters|Years|Tags|Genres|Studios` 与
`Similar`/`InstantMix` 的候选池，整份条件作为一个 `$sf: SceneFilterType` 变量）、
`library_cards._scope_for`（磁贴封面素材）。

磁贴型自定义库走 `router._custom_folders`：`findPerformers/Studios/Movies` +
`performer_filter/studio_filter/movie_filter` 变量，「收藏」tab 与内置库同口径
（演员/工作室用原生 `favorite`，合集用 `FAVORITE_TAG` 标签）。

## 管理界面

`admin-ui/src/components/CustomLibrariesEditor.vue` + `admin-ui/src/library-filter-fields.js`
（样式在 `admin-ui/src/style.css` 的 `.clib-*` 段）：

- **列表是一排折叠卡**：图标 + 名称 + 库类型 + 条件摘要 + 命中数；点一条就地展开编辑器
  （不用抽屉/弹窗），一次只展开一条。桌面占满设置页宽度，手机上整宽单列。
- **条件用「条件组」可视化编辑，不写 JSON**：根级条件之间可选「全部满足 / 任一满足 /
  都不满足」，组可以嵌套（组头自带同一组按钮 + `＋条件 / ＋子分组 / 移除组`）；
  嵌套层靠缩进 + 左侧引导线 + 底色区分。文本/数字/时长/日期/布尔/枚举（性别多选）/
  缺失字段各有对应控件；实体（标签/演员/工作室/合集）走 `/admin/api/lookup` 联想，
  支持上下键选择与回车按名字添加。
- **认不出的条件原样保留**：`filterToTree()` 只解析字段目录里有的键，Stash 新增字段、
  写成列表的 `AND/OR/NOT` 等会落成「原始条件」只读行，编辑别的行时不会被吞掉。
- 字段下拉按「常用 / 文字 / 资料 / 演出 / 作品 / 外形 / 技术 / 状态 / 时间」分组
  （`optgroup`），同层已用过的字段在下拉里置灰，避免同键互相覆盖。
- 「试算命中」：`POST /admin/api/library-filter/preview` → 真实计数 + 样例 + Stash 报错原文；
  展开卡片时自动跑一次，改完条件标「条件已修改」，点「重新试算」刷新。
  该端点**必须带解析回调**（`_filter_resolver`）：label-only 的标签/演员不解析会被翻成
  `tags: {value: []}`，而 Stash 对空 id 列表等于「不过滤」——表现为命中数永远是整库（28109 条）。
- 「从 Stash 导入已保存筛选器」：列出全部筛选器（类型、命中数、中文条件摘要、是否已导入），
  勾选/全选后一键建库；摘要用前端同一套中文短句，不再出现 `is_missing = cover` 这种原文。
  重复导入按 `source` 去重，重名自动加 `(2)`，没有对应 Emby 形态的 FilterMode
  （IMAGES/GALLERIES/SCENE_MARKERS/TAGS/GROUPS）跳过并说明原因。

导入会**立即写盘**并同步 `LIBRARY_ORDER`（与设置页的「保存」互不影响，
表单里其它未保存的修改仍由保存条提交）。

## 验收

```bash
PYTHONPATH=. python3 scripts/verify_custom_libraries.py     # 13 条：校验/迁移/翻译/导入
python3 scripts/check_ui_coverage.py
PYTHONPATH=. python3 scripts/verify_smoke.py --base http://127.0.0.1:18098 \
    --admin-base http://127.0.0.1:18097 --token "$TOKEN"
PYTHONPATH=. python3 scripts/compare_sjp.py --token "$SJP" --token-b "$ST" --b http://127.0.0.1:18098
PYTHONPATH=. python3 scripts/verify_sorting.py --token "$SJP" --b http://127.0.0.1:18098
```

活体验收（本机 2026-12 实测）：12 条已保存筛选器全部导入、逐条命中数与
Stash 直查一致（`/emby/Items?ParentId=clib-*` 的 `TotalRecordCount`、
`/emby/Items/clib-*` 的 `ChildCount`、预览计数三者相等）；演员筛选器导入成磁贴库后
列表出 `performer-*`；迁移前后的 6 个老库计数不变（110/4/2206/12973/1811/9083）。
