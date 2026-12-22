"""UI 覆盖门禁：核心数据契约 ↔ 前端路由/布局契约 双向核对。

    python3 scripts/check_ui_coverage.py

不再用正则扫前端源码：路由契约是 `admin-ui/src/routes.meta.js`（纯数据、零依赖），
布局契约是 `admin-ui/src/config-ui.js`，两者都用 node 真实 import 后校验。

检查项
1. 后端：每个分组至少一个字段；字段的 group/type 合法；字段 key 唯一。
2. 布局：后端每个分组在前端 SECTION_OF 里有归属；SECTION_OF 不指向不存在的分组。
3. 功能：FEATURES.id 唯一；ready 必须声明 route，且该 route 确实在前端路由表里；
   planned 的 route 必须是 None。
4. 路由：name 唯一；group 必须是 NAV_GROUPS 之一；feature 必须指向已存在的 FEATURES。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from stashtool.admin.api import FEATURES  # noqa: E402
from stashtool.settings import FIELDS, GROUPS  # noqa: E402

VALID_TYPES = {"text", "password", "url", "int", "float", "bool",
               "select", "tags", "json", "order", "textarea"}

fails: list[str] = []


def load_js(rel: str, expr: str):
    """用 node 真实 import 前端纯数据模块，拿 JSON 结果。"""
    url = (ROOT / rel).resolve().as_uri()
    code = f"import('{url}').then(m => process.stdout.write(JSON.stringify({expr})))"
    proc = subprocess.run(["node", "--input-type=module", "-e", code],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"{rel}: {proc.stderr.strip() or 'node 执行失败'}")
    return json.loads(proc.stdout or "null")


# ---------------------------------------------------------------- 1. 后端 schema
group_ids = {g["id"] for g in GROUPS}
per_group: dict[str, int] = {gid: 0 for gid in group_ids}
seen_keys: set[str] = set()

for fld in FIELDS:
    if fld.key in seen_keys:
        fails.append(f"字段 key 重复：{fld.key}")
    seen_keys.add(fld.key)
    if fld.group not in group_ids:
        fails.append(f"字段 {fld.key} 的 group={fld.group} 不在 GROUPS 里")
    else:
        per_group[fld.group] += 1
    if fld.type not in VALID_TYPES:
        fails.append(f"字段 {fld.key} 的 type={fld.type} 不是合法值类型")

for gid, count in per_group.items():
    if count == 0:
        fails.append(f"设置分组 {gid} 没有任何字段（前端会渲染成空白页）")

# ---------------------------------------------------------------- 2. 前端布局契约
try:
    config_ui = load_js("admin-ui/src/config-ui.js",
                        "{ sectionOf: m.SECTION_OF, sections: m.SETTINGS_SECTIONS }")
    section_of: dict[str, str] = config_ui["sectionOf"] or {}
    section_ids = {s["id"] for s in config_ui["sections"]}
except Exception as exc:  # noqa: BLE001
    fails.append(f"读不到前端 config-ui.js：{exc}")
    section_of, section_ids = {}, set()

for gid in group_ids:
    if gid not in section_of:
        fails.append(f"分组 {gid} 在前端 config-ui.js 的 SECTION_OF 里没有归属（界面上找不到）")
    elif section_of[gid] != "page" and section_of[gid] not in section_ids:
        fails.append(f"分组 {gid} 归属的 section={section_of[gid]} 不在 SETTINGS_SECTIONS 里")
for gid in section_of:
    if gid not in group_ids:
        fails.append(f"config-ui.js 的 SECTION_OF 指向不存在的分组 {gid}")

# ---------------------------------------------------------------- 3/4. 功能与路由
try:
    meta = load_js("admin-ui/src/routes.meta.js",
                   "{ routes: m.ROUTE_META, groups: m.NAV_GROUPS }")
    routes = meta["routes"] or []
    nav_groups = meta["groups"] or []
except Exception as exc:  # noqa: BLE001
    fails.append(f"读不到前端 routes.meta.js：{exc}")
    routes, nav_groups = [], []

route_names = [r.get("name") for r in routes]
if len(route_names) != len(set(route_names)):
    fails.append(f"路由 name 重复：{sorted(route_names)}")
route_name_set = set(route_names)

feature_ids = [f["id"] for f in FEATURES]
if len(feature_ids) != len(set(feature_ids)):
    fails.append(f"FEATURES id 重复：{sorted(feature_ids)}")
feature_id_set = set(feature_ids)

for feat in FEATURES:
    status = feat.get("status")
    route = feat.get("route")
    if status == "ready":
        if not route:
            fails.append(f"功能 {feat['id']} 标记为 ready，但没声明 route")
        elif route not in route_name_set:
            fails.append(f"功能 {feat['id']} 的 route={route} 不在前端路由表里")
    elif route is not None:
        fails.append(f"功能 {feat['id']} 还没 ready（{status}），route 应为 None，实际是 {route}")

for r in routes:
    if r.get("group") not in nav_groups:
        fails.append(f"路由 {r.get('name')} 的 group={r.get('group')} 不在 NAV_GROUPS 里（侧栏会漏掉）")
    if r.get("feature") and r["feature"] not in feature_id_set:
        fails.append(f"路由 {r.get('name')} 绑定的 feature={r['feature']} 不在 FEATURES 里")

# 反向：每个 ready 功能在侧栏里真的点得到（route 有页面且 group 合法）
for feat in FEATURES:
    if feat.get("status") == "ready" and feat.get("route") in route_name_set:
        hit = next(r for r in routes if r.get("name") == feat["route"])
        if hit.get("hidden"):
            fails.append(f"功能 {feat['id']} 的路由 {hit['name']} 是 hidden，侧栏点不到")

# ---------------------------------------------------------------- 汇总
print(f"设置分组 {len(group_ids)} 个，字段 {len(FIELDS)} 个，"
      f"功能 {len(FEATURES)} 个，前端路由 {len(routes)} 条")
if fails:
    print("\n未通过：")
    for msg in fails:
        print("  - " + msg)
    sys.exit(1)
print("UI 覆盖检查通过（核心与前端契约一致）")
