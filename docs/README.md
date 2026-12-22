# stashtool 项目档案（文档索引）

> 本目录是 stashtool 开发仓库的设计与记录档案。**先读本页定位，再读对应文档**；
> 代码与文档冲突时的权威顺序：`docs/90+` 功能设计 > `docs/00` 总览 > 代码注释。

## 当前功能面（2026-12）

| 模块 | 入口 | 设计文档 |
|---|---|---|
| Emby 协议网关（单端口 `/emby/**`） | `stashtool/emby/` | `00`、`10`、`40`、`60` |
| 管理界面（`/admin` Vue SPA + `/admin/api`） | `admin-ui/` | `00`、`10`、`50` |
| 配置 schema（171 字段 / 16 分组） | `stashtool/settings.py` | `00`、`40` |
| StashDB 浏览本地化（场景/演员/工作室/TPDB） | `stashtool/stashdb/` | `90`、`91` |
| PornoLab 原生搜索与详情 | `stashtool/stashdb/pornolab*.py` | `93`、`94` |
| 下载管理（磁力 → 115 → PikPak → 本地/归类桶） | `stashtool/downloads/` | `95` |
| 文件刮削（入库 → 指纹 → 多源合并 → 写回 + 附加活） | `stashtool/scrape/` | `96` |
| 发布口径（仅公开仓库） | `scripts/publish.py`、`publish.toml` | `80` |

## 模块收口（2026-12 架构评审，保持单一权威）

- 配置层：`stashtool/config_io.py`（JSON 读/原子写/备份/MASK）；`settings.py` 的 `Field.validate`
  携带按 key 校验（`_FIELD_VALIDATORS`），默认值/枚举在 settings 与 `downloads/flow_rules.py` 单一来源；
  自定义库身份由 `library_filters.py` 负责（`next_library_id` / `create_library`）。
- Emby 层：`emby/request_params.py`（`settings_of`/`stash_of`/`paging`）；`emby/item_query.py`
  （ParentId → scene_filter / 子句 + 公共上限 + 种子分页）；`emby/media_cache.py`（`TTLCache` 统一 TTL/LRU/字节预算）；
  `emby/media_source.py`（MediaSource 形状与公共测试片替换）。
- 前端：`stashdb/detailList.js`（详情页列表状态机/分页）、`stashdb/filterPresets.js`（零依赖存储）+
  `stashdb/presetStore.js`（reactive 外壳）+ `stashdb/filterContract.js`（筛选契约）、
  `stashdb/uiUtils.js`（query/深链/鉴权图片地址/错误映射）；浏览页纯逻辑：
  `stashdb/browseModel.js`（取值域/日期/值归一）、`stashdb/browseDraft.js`（草稿差异/应用计划）、
  `stashdb/browseRequest.js`（窗口请求体/快捷标签组合）、`stashdb/browseQuery.js`（地址栏 query/在库映射）、
  `stashdb/browseChips.js`（生效条件 chip 描述）、`stashdb/browsePaging.js`（页码/窗口/现场 key）。
- 下载/刮削：`downloads/backends.py`（CD2/PikPak 客户端生命周期，Manager 可注入替身）；
  `downloads/pipeline.py`（状态→阶段分派表 `STAGES`/`StageAdapter`、阶段判定路由纯函数、
  共享异常/常量单一定义）；
  `scrape/dedupe.py` 的 `DuplicateScanner`（report / ignore / stats_for / find_group / refresh_after_delete）
  是 API 层唯一入口。
- 门禁：`scripts/verify_harness.py`（共享 FakeSettings / FakeStash / run）；新门禁脚本优先复用。

## 文档清单

| 文档 | 内容 | 状态 |
|---|---|---|
| `GLOSSARY.md` | 领域术语表（每个概念只留一个叫法，含 _Avoid_ 禁用词） | 有效 |
| `docs/adr/*.md` | 架构决策记录（为何这样收口；改决策时写新 ADR） | 有效 |
| `00-设计总览.md` | 项目目标、架构、配置模型、协议面切割 | 有效（历史背景多，模块清单以本页为准） |
| `10-功能清单与UI映射.md` | 功能编号 A/B 与页面、配置键对应表 | 有效，新功能同步登记 |
| `20-重构路线.md` | sjp → stashtool 迁移路线 | 历史记录 |
| `30-MP-UI-拆解与借鉴.md` | 管理界面信息架构参考 | 历史记录 |
| `40-核心与前端契约.md` | 前端/后端契约（路由 + 覆盖门禁） | 有效 |
| `50-管理前端UI重设计.md` | UI 规范（令牌分三层、组件约定） | 有效 |
| `60-直链加速.md` | 直链加速（Alist/CD2 302）设计与试算 | 有效 |
| `60-网页端资源.md` | 网页端资源抓取与清单（仅发布仓库） | 有效 |
| `70-自定义媒体库-SavedFilters.md` | 自定义库 + Stash 筛选器映射 | 有效 |
| `90-StashDB本地化.md` | StashDB 浏览、窗口、演员/工作室/TPDB 页 | 权威设计 |
| `91-StashDB语料与抓取.md` | 快捷标签语料同步/对账/窗口 | 权威设计 |
| `92` | **空号**（编号跳过，未使用） | — |
| `95-下载管理.md` | 下载状态机、115/PikPak/CD2 链路 | 权威设计 |
| `96-文件刮削.md` | 刮削管线、附加活、通知、重复文件 | 权威设计 |
| `97-开发与验证流程.md` | **日常开发/提交/验证纪律（先读）** | 有效 |

## 脚本索引

| 脚本 | 用途 |
|---|---|
| `scripts/verify_all.py` | **提交前一条命令跑完全部离线门禁**（不含需要活实例的 smoke/sorting/live） |
| `scripts/check_ui_coverage.py` | 配置分组 ↔ 前端归属、功能 ↔ 路由契约 |
| `scripts/verify_smoke.py` | 活实例冒烟（Emby 面 + 管理面，需 token） |
| `scripts/verify_hardening.py` | 安全/健壮性回归（SSRF、管理鉴权、资产类型、路由顺序、设置原子性） |
| `scripts/verify_harness.py` | 离线门禁共享测试替身（FakeSettings / FakeStash / run，带自检） |
| 其余 `scripts/verify_*.py` | 各模块离线门禁（由 `verify_all.py` 自动发现；活实例类见其 `LIVE_ONLY`） |
| `scripts/publish.py` | 发布仓库计划/同步/发布（`publish.toml` 口径） |

## 运行实例

- 仓库：`/path/to/stashtool/git/repos/stashtool`（开发仓库，本仓库）
- Docker 源码挂载：Emby 面 `18098 → 8096`，管理面 `18097 → 8097`；改 Python 自动热重载，改前端需 `cd admin-ui && npm run build`
- 配置：容器内 `/app/config/config.json`（= 仓库 `config/`，已 gitignore）；环境变量优先级高于 json
- 本机 dev：`PYTHONPATH=. python3 scripts/dev_run.py --port 18096 --reload`
