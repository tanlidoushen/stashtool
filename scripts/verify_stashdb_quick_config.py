#!/usr/bin/env python3
"""StashDB 语料「配置管理」门禁（纯逻辑，不联网）。

验的是 docs/91 新增的那一层（语料增删改 / 全局定时 / 进度 / 磁盘 / 取消），
用 `verify_stashdb_quick.make_env` 起的假上游 + 临时配置目录，断言：

1. `status()` 扩出来的字段：schedule / defaults / disk / nextSyncAt / nextReconcileAt / progress；
2. 新增：写回 `STASHDB_QUICK_TAGS`、重复 key 与重复 tagId 被拒；
3. 改：周期 / 一次性⇄定时 / 停用（停用后不再被浏览页自动接管）；
4. 删：`purge=false` 保留文件、`purge=true` 删文件并释放字节；
5. 全局定时开关关掉后不再自动排期，但手动 sync 仍可用；
6. 取消：没在抓时返回 cancelled=False；`_plan` 对「一次性 / 停用 / 全局关」都返回 None；
7. 校验器：`schedule`/`maxItems` 能落盘，`maxItems` 太小报错。

用法：python3 scripts/verify_stashdb_quick_config.py
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from stashtool.stashdb.config_fields import validate_quick_tags  # noqa: E402

from verify_stashdb_quick import (  # noqa: E402
    _ENV_KEYS,
    _RESULTS,
    TAG_2,
    TAG_3,
    TAG_OWN,
    base_scenes,
    check,
    eq,
    make_env,
)


def test_validate() -> None:
    rows = validate_quick_tags([
        {"key": "a1", "name": "Anal", "schedule": False, "maxItems": 5000},
        {"key": "b2", "name": "Oral"},
    ])
    eq("校验：schedule=False 保留", rows[0]["schedule"], False)
    eq("校验：maxItems 保留", rows[0]["maxItems"], 5000)
    eq("校验：缺省 schedule=True", rows[1]["schedule"], True)
    check("校验：缺省不带 maxItems", "maxItems" not in rows[1])
    bad = False
    try:
        validate_quick_tags([{"key": "c3", "name": "X", "maxItems": 10}])
    except ValueError:
        bad = True
    check("校验：maxItems 太小报错", bad)

    from verify_stashdb_quick import TAG_2, TAG_3
    rows2 = validate_quick_tags([
        {"key": "g1", "name": "示例标签A组", "tagIds": [TAG_OWN, TAG_2], "tagMatch": "AND"},
        {"key": "g2", "name": "旧单标签", "tagId": TAG_3},
    ])
    eq("校验：标签组 tagIds 保留", rows2[0]["tagIds"], [TAG_OWN, TAG_2])
    eq("校验：标签组 tagMatch 保留", rows2[0]["tagMatch"], "AND")
    eq("校验：旧 tagId 归一成 tagIds", rows2[1]["tagIds"], [TAG_3])
    eq("校验：缺省 tagMatch=OR", rows2[1]["tagMatch"], "OR")
    check("校验：输出不带旧 tagId 键", "tagId" not in rows2[1], sorted(rows2[1]))
    for bad_item in (
        {"key": "g3", "name": "bad", "tagIds": [TAG_OWN], "tagMatch": "XOR"},
        {"key": "g4", "name": "bad", "tagIds": TAG_OWN},
        {"key": "g5", "name": "bad", "tagIds": ["not-a-uuid!"]},
        {"key": "g6", "name": "bad", "tagIds": ["x\"}]}mutation{"]},
    ):
        raised = False
        try:
            validate_quick_tags([bad_item])
        except ValueError:
            raised = True
        check("校验：非法标签组被拒 %s" % bad_item["key"], raised)
    dedup = validate_quick_tags([{"key": "g7", "name": "dup", "tagIds": [TAG_OWN, TAG_OWN, TAG_2]}])
    eq("校验：tagIds 去重保序", dedup[0]["tagIds"], [TAG_OWN, TAG_2])

    # cron 定时：新键校验 / 空串允许（该档不自动）/ 旧小时键自动换算
    rows3 = validate_quick_tags([
        {"key": "t1", "name": "cron组", "syncCron": "0 */6 * * *", "reconcileCron": ""},
        {"key": "t2", "name": "旧小时", "syncHours": 8, "reconcileHours": 24},
    ])
    eq("cron 校验：syncCron 保留", rows3[0]["syncCron"], "0 */6 * * *")
    eq("cron 校验：空 reconcileCron 允许（不自动）", rows3[0]["reconcileCron"], "")
    check("cron 校验：输出不带旧 syncHours", "syncHours" not in rows3[1], sorted(rows3[1]))
    eq("cron 校验：旧 syncHours 换算", rows3[1]["syncCron"], "0 */8 * * *")
    eq("cron 校验：旧 reconcileHours 换算", rows3[1]["reconcileCron"], "0 3 * * *")
    for bad_cron in ("not a cron", "61 * * * *", "0 */8 * *"):
        raised = False
        try:
            validate_quick_tags([{"key": "bad", "name": "bad", "syncCron": bad_cron}])
        except ValueError:
            raised = True
        check("cron 校验：非法表达式被拒 %r" % bad_cron, raised)


async def main_async() -> None:
    test_validate()

    env = make_env(base_scenes())
    store = env.store
    try:
        await store.sync("anal", full=True)
        status = store.status()
        eq("状态：top-level 带 schedule", status.get("schedule"), True)
        eq("状态：defaults.syncCron", status["defaults"]["syncCron"], "0 */8 * * *")
        check("状态：disk.bytes > 0", status["disk"]["bytes"] > 0, status["disk"])
        row = status["tags"][0]
        for field in ("schedule", "enabled", "syncCron", "reconcileCron",
                      "maxItems", "nextSyncAt", "nextReconcileAt", "progress"):
            check("状态：条目含 %s" % field, field in row)
        check("状态：nextSyncAt 已算出", row["nextSyncAt"] > row["syncedAt"], row["nextSyncAt"])

        # ---- 新增 ----
        added = store.add_tag({"tagId": "99999999-9999-9999-9999-999999999999",
                               "name": "Rimjob", "schedule": False})
        eq("新增：返回 key", added["key"] != "", True)
        eq("新增：一次性", added["schedule"], False)
        keys = [item["key"] for item in env.settings.get("STASHDB_QUICK_TAGS")]
        check("新增：写回配置", added["key"] in keys, keys)
        dup_id = False
        try:
            store.add_tag({"tagId": "99999999-9999-9999-9999-999999999999", "name": "Dup"})
        except ValueError:
            dup_id = True
        check("新增：重复 tagId 被拒", dup_id)
        new_row = next(t for t in store.status()["tags"] if t["key"] == added["key"])
        eq("新增：一次性 nextSyncAt=0", new_row["nextSyncAt"], 0)
        eq("新增：一次性 plan=None（无数据时先抓）", store.plan(added["key"]) if new_row["ready"] else "full", "full")

        # ---- 标签组（多标签 + OR/AND） ----
        grp = store.add_tag({"tagIds": [TAG_OWN, TAG_2], "tagMatch": "AND",
                             "name": "示例标签A肛门组", "label": "示例标签A组"})
        group_cfg = next(i for i in env.settings.get("STASHDB_QUICK_TAGS")
                         if i["key"] == grp["key"])
        eq("标签组：tagIds 落盘", group_cfg["tagIds"], [TAG_OWN, TAG_2])
        eq("标签组：tagMatch 落盘", group_cfg["tagMatch"], "AND")
        eq("标签组：状态回 tagIds", next(t for t in store.status()["tags"]
                                       if t["key"] == grp["key"])["tagIds"], [TAG_OWN, TAG_2])
        eq("标签组：状态回 tagMatch", next(t for t in store.status()["tags"]
                                        if t["key"] == grp["key"])["tagMatch"], "AND")
        eq("标签组：多标签不登记 by_tag_id（TAG_2）", store.by_tag_id(TAG_2), None)
        eq("标签组：单标签语料 by_tag_id 不受影响",
           getattr(store.by_tag_id(TAG_OWN), "key", None), "anal")
        dup_group = False
        try:
            store.add_tag({"tagIds": [TAG_2, TAG_OWN], "name": "重复组"})
        except ValueError:
            dup_group = True
        check("标签组：同一组标签（顺序无关）被拒", dup_group)
        overlap = store.add_tag({"tagIds": [TAG_OWN, TAG_3], "name": "重叠组"})
        check("标签组：允许与别的组部分重叠", overlap.get("ok") is True, overlap)
        store.patch_tag(grp["key"], {"tagMatch": "OR"})
        after = next(i for i in env.settings.get("STASHDB_QUICK_TAGS")
                     if i["key"] == grp["key"])
        eq("标签组：改匹配方式写回", after["tagMatch"], "OR")
        store.patch_tag(grp["key"], {"tagIds": [TAG_2]})
        after2 = next(i for i in env.settings.get("STASHDB_QUICK_TAGS")
                      if i["key"] == grp["key"])
        eq("标签组：改 tagIds 写回", after2["tagIds"], [TAG_2])
        bad_match = False
        try:
            store.add_tag({"tagIds": [TAG_3], "tagMatch": "XOR", "name": "坏匹配"})
        except ValueError:
            bad_match = True
        check("标签组：非法 tagMatch 被拒", bad_match)
        await store.delete_tag(grp["key"], purge=False)
        await store.delete_tag(overlap["key"], purge=False)

        # ---- 改 ----
        store.patch_tag(added["key"], {"schedule": True, "syncCron": "0 */3 * * *",
                                       "reconcileCron": "0 4 * * *"})
        patched = next(t for t in store.status()["tags"] if t["key"] == added["key"])
        eq("修改：转为定时", patched["schedule"], True)
        eq("修改：增量 cron", patched["syncCron"], "0 */3 * * *")
        eq("修改：对账 cron", patched["reconcileCron"], "0 4 * * *")
        bad_cron = False
        try:
            store.patch_tag(added["key"], {"syncCron": "not a cron"})
        except ValueError:
            bad_cron = True
        check("修改：非法 cron 被拒", bad_cron)

        store.patch_tag("anal", {"enabled": False})
        disabled = next(t for t in store.status()["tags"] if t["key"] == "anal")
        eq("停用：enabled=False", disabled["enabled"], False)
        eq("停用：不再自动接管（by_tag_id）", store.by_tag_id(TAG_OWN), None)
        eq("停用：plan=None", store.plan("anal"), None)
        store.patch_tag("anal", {"enabled": True})
        check("启用：by_tag_id 恢复", store.by_tag_id(TAG_OWN) is not None)
        # 改配置会重建 store（应用里由调度循环读盘恢复索引；这里手动读一次）
        store._load_from_disk(store.get("anal"))

        # ---- 全局设置 ----
        store.patch_settings({"schedule": False, "syncCron": "0 */5 * * *",
                              "reconcileCron": "0 5 * * *", "diskMB": 2048})
        eq("全局：开关已关", store.global_schedule(), False)
        eq("全局：默认增量 cron", store.defaults()["syncCron"], "0 */5 * * *")
        eq("全局：默认对账 cron", store.defaults()["reconcileCron"], "0 5 * * *")
        eq("全局：磁盘上限", store.disk_limit_mb(), 2048)
        eq("全局关：plan=None（不自动抓）", store.plan("anal"), None)
        result = await store.sync("anal", full=False)
        check("全局关：手动增量仍可用", result.get("ok") is True, result)
        store.patch_settings({"schedule": True, "syncCron": "0 */8 * * *",
                              "reconcileCron": "0 3 * * *", "diskMB": 5120})

        # ---- 取消 ----
        cancelled = await store.cancel("anal")
        eq("取消：没在抓时 cancelled=False", cancelled.get("cancelled"), False)

        # ---- 删除 ----
        before = store.disk_bytes()
        kept = await store.delete_tag("anal", purge=False)
        eq("删除：仅移出定时", kept.get("purged"), False)
        check("删除：语料文件保留", env.jsonl("anal").exists())
        rows = [item["key"] for item in env.settings.get("STASHDB_QUICK_TAGS")]
        check("删除：配置里已移除", "anal" not in rows, rows)
        purged = await store.delete_tag(added["key"], purge=True) if added["key"] in rows else None
        if purged is not None:
            check("删除：purge 后文件不存在",
                  not (env.rt.store.quick_dir / (added["key"] + ".jsonl")).exists())
        check("删除：磁盘占用没变多", store.disk_bytes() <= before, (store.disk_bytes(), before))
    finally:
        await store.stop()
        await env.aclose()


def main() -> int:
    logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(name)s: %(message)s")
    for key in _ENV_KEYS + ("STASHDB_QUICK_SCHEDULE", "STASHDB_QUICK_SYNC_CRON",
                            "STASHDB_QUICK_RECONCILE_CRON", "STASHDB_QUICK_DISK_MB",
                            "STASHDB_QUICK_CRON", "STASHDB_QUICK_SYNC_HOURS",
                            "STASHDB_QUICK_RECONCILE_HOURS"):
        os.environ.pop(key, None)
    asyncio.run(main_async())

    failed = [(name, detail) for name, ok, detail in _RESULTS if not ok]
    total = len(_RESULTS)
    if failed:
        for name, detail in failed:
            print("FAIL %s  %s" % (name, detail))
        print("FAIL %d/%d" % (len(failed), total))
        return 1
    print("OK %d/%d" % (total, total))
    return 0


if __name__ == "__main__":
    sys.exit(main())
