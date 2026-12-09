#!/usr/bin/env python3
"""自定义媒体库专项验证（Saved Filters 口径）。

覆盖四块：
1. 表单 payload → 校验 → 自动排序 → 客户端库清单（含老配置 tags/paths 迁移）；
2. 按文件路径圈库：清单规范化 → 前缀锚定正则 → 两处作用域解析；
3. Stash 已保存筛选器 → GraphQL 条件翻译（层级标签/缺失字段/布尔/枚举/区间/AND）；
4. 一键导入：建库、去重、跳过不支持的 FilterMode、写入媒体库顺序。
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from stashtool import library_filters  # noqa: E402
from stashtool.admin.api import build_admin_router  # noqa: E402
from stashtool.settings import Settings  # noqa: E402


class CustomLibraryApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stashtool-custom-libraries-")
        self.settings = Settings(self.tmp.name)
        self.settings.update({"LIBRARY_ORDER": ["stash-scenes"]})
        app = FastAPI()
        app.include_router(build_admin_router())
        app.state.settings = self.settings
        app.state.stash = None
        app.state.started_at = time.time()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def test_filter_payload_add_edit_delete_and_validation(self):
        with patch.dict(os.environ, {"ADMIN_AUTH_ENABLED": "false"}):
            row = {"id": "clib-1", "name": "测试库", "mode": "scenes",
                   "filter": {"tags": {"modifier": "INCLUDES_ALL",
                                       "value": {"items": [{"id": "11", "label": "标签甲"},
                                                           {"id": "12", "label": "标签乙"}],
                                                 "depth": 0, "excluded": []}}},
                   "find": {"sort": "date", "direction": "DESC"}}
            response = self.client.patch("/admin/api/settings",
                                         json={"CUSTOM_LIBRARIES": [row]})
            self.assertEqual(response.status_code, 200, response.text)
            stored = self.settings.get("CUSTOM_LIBRARIES")[0]
            self.assertEqual(stored["mode"], "scenes")
            self.assertEqual(stored["find"], {"sort": "date", "direction": "DESC"})
            self.assertEqual(stored["filter"]["tags"]["modifier"], "INCLUDES_ALL")
            self.assertEqual(self.settings.get("LIBRARY_ORDER"), ["stash-scenes", "clib-1"])
            libraries = self.client.get("/admin/api/libraries").json()["items"]
            self.assertIn("clib-1", [lib["id"] for lib in libraries])

            # 演员库：磁贴型（collection_type 不是 movies）
            performer_row = {"id": "clib-2", "name": "女演员", "mode": "performers",
                             "filter": {"gender": {"modifier": "INCLUDES",
                                                   "value": ["Female"]}}}
            response = self.client.patch(
                "/admin/api/settings",
                json={"CUSTOM_LIBRARIES": [row, performer_row]})
            self.assertEqual(response.status_code, 200, response.text)
            tiles = {lib["id"]: lib for lib in
                     self.client.get("/admin/api/libraries").json()["items"]}
            self.assertEqual(tiles["clib-1"]["collection_type"], "movies")
            self.assertEqual(tiles["clib-2"]["collection_type"], "")
            catalog = self.client.get("/admin/api/library-catalog").json()["items"]
            self.assertEqual({item["id"]: item.get("mode") for item in catalog}["clib-2"],
                             "performers")

            # 老配置（tags/logic/paths）仍然接受：换算成 filter（标签只存名字）
            legacy = {"id": "clib-3", "name": "老库", "tags": "甲，乙", "logic": "all",
                      "paths": ["/netdisk/x/"]}
            response = self.client.patch("/admin/api/settings",
                                         json={"CUSTOM_LIBRARIES": [legacy]})
            self.assertEqual(response.status_code, 200, response.text)
            legacy_stored = self.settings.get("CUSTOM_LIBRARIES")[0]
            self.assertNotIn("tags", legacy_stored)
            self.assertNotIn("paths", legacy_stored)
            self.assertEqual(legacy_stored["mode"], "scenes")
            self.assertEqual(legacy_stored["filter"]["tags"]["modifier"], "INCLUDES_ALL")
            self.assertEqual([i["label"] for i in
                              legacy_stored["filter"]["tags"]["value"]["items"]], ["甲", "乙"])
            self.assertEqual(legacy_stored["filter"]["path"]["modifier"], "MATCHES_REGEX")

            response = self.client.patch("/admin/api/settings",
                                         json={"CUSTOM_LIBRARIES": []})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self.settings.get("LIBRARY_ORDER"), ["stash-scenes"])
            self.assertNotIn("clib-1", [lib["id"] for lib in
                                        self.client.get("/admin/api/libraries").json()["items"]])

            good = {"id": "clib-1", "name": "合法", "mode": "scenes",
                    "filter": {"rating100": {"modifier": "GREATER_THAN", "value": 50}}}
            bad_rows = [
                [{"id": "clib-1", "name": "", "filter": good["filter"]}],
                [dict(good), {**good, "id": "clib-2", "name": "合法"}],
                [dict(good), {**good, "name": "另一个"}],
                [{**good, "mode": "tags"}],
                [{**good, "filter": {"rating100": {"modifier": "LIKE", "value": 3}}}],
                [{**good, "find": {"sort": "playcount"}}],
                [{**good, "find": {"direction": "UP"}}],
                [{"id": "bad-id", "name": "id 不合法", "filter": {"is_missing": "cover"}}],
            ]
            for rows in bad_rows:
                response = self.client.patch("/admin/api/settings",
                                             json={"CUSTOM_LIBRARIES": rows})
                self.assertEqual(response.status_code, 400, rows)


class LibraryFilterTranslationTests(unittest.TestCase):
    """保存筛选器（object_filter）→ GraphQL 输入。"""

    def _run(self, raw, mode="scenes", resolver=None):
        return asyncio.run(library_filters.to_graphql(raw, mode, resolver))

    def test_hierarchical_and_plain_and_bool(self):
        raw = {
            "tags": {"modifier": "INCLUDES_ALL",
                     "value": {"items": [{"id": "1", "label": "甲"}, {"id": "2", "label": "乙"}],
                               "depth": -1, "excluded": [{"id": "9", "label": "丙"}]}},
            "is_missing": {"modifier": "EQUALS", "value": "cover"},
            "organized": {"modifier": "EQUALS", "value": "true"},
            "path": {"modifier": "EXCLUDES", "value": "/mnt/x"},
        }
        out = self._run(raw)
        self.assertEqual(out["tags"], {"value": ["1", "2"], "modifier": "INCLUDES_ALL",
                                       "depth": -1, "excludes": ["9"]})
        self.assertEqual(out["is_missing"], "cover")
        self.assertIs(out["organized"], True)
        self.assertEqual(out["path"], {"value": "/mnt/x", "modifier": "EXCLUDES"})

    def test_name_only_items_resolve_and_unresolved_become_empty(self):
        async def resolve(kind, label):
            return {"甲": "77"}.get(label)

        out = self._run({"tags": {"modifier": "INCLUDES",
                                  "value": {"items": [{"label": "甲"}, {"label": "不存在"}]}}},
                        resolver=resolve)
        self.assertEqual(out["tags"]["value"], ["77"])

        out = self._run({"tags": {"modifier": "INCLUDES",
                                  "value": {"items": [{"label": "不存在"}]}}},
                        resolver=resolve)
        self.assertEqual(out["tags"]["value"], [])  # 不放大范围

    def test_enum_gender_resolution_and_range(self):
        out = self._run({"gender": {"modifier": "INCLUDES", "value": ["Female"]}},
                        mode="performers")
        self.assertEqual(out["gender"], {"value_list": ["FEMALE"], "modifier": "INCLUDES"})
        out = self._run({"gender": {"modifier": "EQUALS", "value": ["Male"]}},
                        mode="performers")
        self.assertEqual(out["gender"], {"value": "MALE", "modifier": "EQUALS"})
        # 筛选面板存显示串，GraphQL 要枚举
        out = self._run({"resolution": {"modifier": "EQUALS", "value": "1080p"}})
        self.assertEqual(out["resolution"]["value"], "FULL_HD")
        out = self._run({"duration": {"modifier": "BETWEEN", "value": "600",
                                      "value2": "1800"}})
        self.assertEqual(out["duration"], {"value": 600, "value2": 1800,
                                           "modifier": "BETWEEN"})

    def test_and_list_merges_and_or_list_rejected(self):
        out = self._run({"AND": [{"rating100": {"modifier": "GREATER_THAN", "value": 10}},
                                 {"is_missing": {"modifier": "EQUALS", "value": "date"}}]})
        self.assertEqual(out["AND"], {"rating100": {"modifier": "GREATER_THAN", "value": 10},
                                      "is_missing": "date"})
        with self.assertRaises(ValueError):
            self._run({"OR": [{"is_missing": {"modifier": "EQUALS", "value": "date"}},
                              {"is_missing": {"modifier": "EQUALS", "value": "url"}}]})

    def test_int_criterion_is_null_is_dropped(self):
        # IntCriterionInput.value 是 Int!，表达不了空值：宁可丢弃也不发坏查询
        out = self._run({"rating100": {"modifier": "IS_NULL"}})
        self.assertEqual(out, {})


class FakeStash:
    """按 query 关键字回答 findScenes/findPerformers/findSavedFilters。"""

    def __init__(self, filters=None, counts=None):
        self.filters = filters or []
        self.counts = counts or {}

    async def query(self, query, variables=None):
        if "findSavedFilters" in query:
            return {"findSavedFilters": self.filters}
        for finder, plural in (("findScenes", "scenes"), ("findPerformers", "performers"),
                               ("findStudios", "studios"), ("findMovies", "movies")):
            if finder in query:
                return {finder: {"count": self.counts.get(finder, 5), plural: []}}
        return {}


class SavedFilterImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stashtool-saved-filters-")
        self.settings = Settings(self.tmp.name)
        self.settings.update({"LIBRARY_ORDER": ["stash-scenes"]})
        self.filters = [
            {"id": "1", "name": "标签甲", "mode": "SCENES",
             "find_filter": {"sort": "date", "direction": "DESC"},
             "object_filter": {"tags": {"modifier": "INCLUDES_ALL",
                                        "value": {"items": [{"id": "11", "label": "标签甲"}],
                                                  "depth": 0, "excluded": []}}}},
            {"id": "2", "name": "女演员", "mode": "PERFORMERS",
             "find_filter": {"sort": "scenes_count", "direction": "DESC"},
             "object_filter": {"gender": {"modifier": "INCLUDES", "value": ["Female"]}}},
            {"id": "3", "name": "图片筛选", "mode": "IMAGES",
             "find_filter": {}, "object_filter": {}},
        ]
        app = FastAPI()
        app.include_router(build_admin_router())
        app.state.settings = self.settings
        app.state.stash = FakeStash(self.filters)
        app.state.started_at = time.time()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def test_list_and_import_and_dedupe(self):
        with patch.dict(os.environ, {"ADMIN_AUTH_ENABLED": "false"}):
            listing = self.client.get("/admin/api/saved-filters?counts=1").json()
            self.assertEqual(listing["total"], 3)
            by_name = {item["name"]: item for item in listing["items"]}
            self.assertTrue(by_name["标签甲"]["supported"])
            self.assertEqual(by_name["标签甲"]["count"], 5)
            self.assertFalse(by_name["图片筛选"]["supported"])
            self.assertTrue(by_name["女演员"]["supported"])
            self.assertIn("gender", by_name["女演员"]["filter"])

            response = self.client.post("/admin/api/saved-filters/import",
                                        json={"ids": ["1", "2", "3"]})
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual([item["name"] for item in body["created"]], ["标签甲", "女演员"])
            self.assertEqual([item["name"] for item in body["skipped"]], ["图片筛选"])
            libs = {lib["name"]: lib for lib in self.settings.get("CUSTOM_LIBRARIES")}
            self.assertEqual(set(libs), {"标签甲", "女演员"})
            self.assertEqual(libs["标签甲"]["mode"], "scenes")
            self.assertEqual(libs["标签甲"]["source"], "1")
            self.assertEqual(libs["标签甲"]["find"], {"sort": "date", "direction": "DESC"})
            self.assertEqual(libs["女演员"]["mode"], "performers")
            self.assertEqual(libs["女演员"]["filter"]["gender"],
                             {"modifier": "INCLUDES", "value": ["Female"]})
            self.assertEqual(self.settings.get("LIBRARY_ORDER"),
                             ["stash-scenes", libs["标签甲"]["id"], libs["女演员"]["id"]])

            # 再导入一次：全部跳过（source 去重），不会重复建库
            again = self.client.post("/admin/api/saved-filters/import",
                                     json={"all": True}).json()
            self.assertEqual(again["created"], [])
            self.assertEqual([item["reason"] for item in again["skipped"]],
                             ["已导入过", "已导入过", "IMAGES 筛选器没有对应的媒体库形态"])

            # 已导入标记能回读
            listing = self.client.get("/admin/api/saved-filters").json()
            imported = {item["name"]: item["imported"] for item in listing["items"]}
            self.assertEqual([x["name"] for x in imported["标签甲"]], ["标签甲"])

    def test_name_collision_gets_suffix(self):
        with patch.dict(os.environ, {"ADMIN_AUTH_ENABLED": "false"}):
            self.client.patch("/admin/api/settings", json={"CUSTOM_LIBRARIES": [
                {"id": "clib-9", "name": "标签甲", "mode": "scenes",
                 "filter": {"is_missing": "cover"}}]})
            body = self.client.post("/admin/api/saved-filters/import",
                                    json={"ids": ["1"]}).json()
            self.assertEqual([item["name"] for item in body["created"]], ["标签甲 (2)"])

    def test_preview_returns_count_and_error(self):
        with patch.dict(os.environ, {"ADMIN_AUTH_ENABLED": "false"}):
            ok = self.client.post("/admin/api/library-filter/preview", json={
                "mode": "scenes",
                "filter": {"is_missing": "cover"}}).json()
            self.assertEqual(ok["count"], 5)
            self.assertEqual(ok["error"], "")
            bad_mode = self.client.post("/admin/api/library-filter/preview",
                                        json={"mode": "nope", "filter": {}})
            self.assertEqual(bad_mode.status_code, 400)


class LibraryPathScopeTests(unittest.TestCase):
    """按文件路径圈库：清单规范化 → 前缀锚定正则 → 两处作用域解析。"""

    def test_normalise_and_regex(self):
        from stashtool import library_paths as lp

        self.assertEqual(lp.normalise("/a/b/, /a/c\n/a/b"), ["/a/b", "/a/c"])
        self.assertEqual(lp.normalise(""), [])
        self.assertEqual(lp.normalise(None), [])
        with self.assertRaises(ValueError):
            lp.normalise("relative/path")
        with self.assertRaises(ValueError):
            lp.normalise("/a/b, 相对路径")

        # 单路径：前缀锚定，`…/目录01` 不会吃到 `…/目录010`
        self.assertEqual(lp.regex(["/a/目录01"]), "^(/a/目录01)(/|$)")
        # 多路径合并成一个条件（长路径在前只为可读）
        self.assertEqual(lp.regex(["/a/b", "/a/b/c"]), "^(/a/b/c|/a/b)(/|$)")
        # 正则元字符转义
        self.assertEqual(lp.regex(["/a/(v1)+x.mp4"]), "^(/a/\\(v1\\)\\+x\\.mp4)(/|$)")
        # 根路径 = 整库
        self.assertEqual(lp.regex(["/"]), "^(/|$)")
        self.assertIsNone(lp.criterion([]))
        self.assertEqual(lp.criterion(["/x"]),
                         {"path": {"value": "^(/x)(/|$)", "modifier": "MATCHES_REGEX"}})
        # 变量类型：标签是 [ID!]，路径是 String，整份筛选条件是 SceneFilterType
        self.assertEqual(lp.var_decls({"ids": ["1"], "pathre": "^", "sf": {}}),
                         "$ids: [ID!], $pathre: String!, $sf: SceneFilterType")

    def test_scope_resolution_carries_path_criterion(self):
        import types
        from unittest.mock import patch as mock_patch

        from stashtool.emby.endpoints import panels
        from stashtool.emby.router import _scene_scope

        class _FakeStash:
            """只回 findTags：名字在映射里就有 id，否则空。"""

            def __init__(self, known):
                self.known = known

            async def query(self, query, variables=None):
                name = (variables or {}).get("n", "")
                hit = self.known.get(name)
                return {"findTags": {"tags": [{"id": hit, "name": name}] if hit else []}}

        async def _fake_stash_query(query, variables=None):
            return {"findTags": {"tags": []}}

        known = {"甲": "77"}
        with tempfile.TemporaryDirectory(prefix="stashtool-path-scope-") as tmp:
            settings = Settings(tmp)
            settings.update({"CUSTOM_LIBRARIES": [
                {"id": "clib-1", "name": "目录库", "paths": ["/netdisk/a", "/netdisk/b"]},
                {"id": "clib-2", "name": "目录+标签", "tags": ["甲"], "paths": ["/netdisk/c"]},
                {"id": "clib-3", "name": "失效标签", "tags": ["已删除"]},
            ]})
            request = types.SimpleNamespace(app=types.SimpleNamespace(
                state=types.SimpleNamespace(settings=settings,
                                            stash=_FakeStash(known))))

            # 纯路径库：一个 path 条件，前缀锚定
            scope = asyncio.run(_scene_scope(request, "clib-1"))
            self.assertEqual(scope, {"path": {
                "value": "^(/netdisk/a|/netdisk/b)(/|$)", "modifier": "MATCHES_REGEX"}})

            # 路径 + 标签叠加：两个条件（Stash 同级 = 与关系）；标签名解析成 id
            self.assertEqual(asyncio.run(_scene_scope(request, "clib-2")),
                             {"tags": {"value": ["77"], "modifier": "INCLUDES", "depth": 0},
                              "path": {"value": "^(/netdisk/c)(/|$)",
                                       "modifier": "MATCHES_REGEX"}})

            # 标签全解析失败 → 空集，不能退化成整库
            self.assertEqual(asyncio.run(_scene_scope(request, "clib-3")),
                             {"tags": {"value": [], "modifier": "INCLUDES", "depth": 0}})

            # panels 子句：整份条件一个 $sf 变量，类型是 SceneFilterType
            with mock_patch.object(panels, "stash_query", _fake_stash_query):
                clause, variables = asyncio.run(
                    panels.scene_filter_clause_for_parent(request, "clib-1"))
            self.assertEqual(clause, "scene_filter: $sf")
            self.assertEqual(variables, {"sf": {"path": {
                "value": "^(/netdisk/a|/netdisk/b)(/|$)", "modifier": "MATCHES_REGEX"}}})
            self.assertEqual(panels._var_decl(variables), "($sf: SceneFilterType)")


class TagGroupMergeTests(unittest.TestCase):
    """旧的「标签组库」（TAG_GROUPS）启动时并入自定义媒体库。"""

    def _write(self, tmp, payload):
        with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)

    def test_tag_groups_expand_into_custom_libraries(self):
        with tempfile.TemporaryDirectory(prefix="stashtool-tag-groups-") as tmp:
            self._write(tmp, {
                "TAG_GROUPS": ["甲组", "乙组"],
                "CUSTOM_LIBRARIES": [
                    {"id": "clib-vr", "name": "VR", "tags": ["3D"], "logic": "any"},
                ],
                "LIBRARY_ORDER": ["stash-scenes", "clib-vr", "tag_groups", "stash-performers"],
                "PUBLIC_HIDE_LIBRARIES": ["tag-乙组", "stash-performers"],
            })
            settings = Settings(tmp)
            self.assertNotIn("TAG_GROUPS", settings._data)
            libs = settings.get("CUSTOM_LIBRARIES")
            # 现有库原样保留（已迁成 filter）；新库按名字排序展开（乙组 U+4E59 < 甲组 U+7532）
            self.assertEqual(libs[0]["id"], "clib-vr")
            self.assertEqual(libs[0]["filter"]["tags"]["value"]["items"], [{"label": "3D"}])
            self.assertEqual([lib["name"] for lib in libs[1:]], ["乙组", "甲组"])
            for lib in libs[1:]:
                self.assertEqual(lib["mode"], "scenes")
                self.assertEqual(lib["filter"]["tags"]["modifier"], "INCLUDES")
                self.assertEqual(lib["filter"]["tags"]["value"]["items"],
                                 [{"label": lib["name"]}])
            self.assertEqual(settings.get("LIBRARY_ORDER"),
                             ["stash-scenes", "clib-vr", "clib-1", "clib-2", "stash-performers"])
            self.assertEqual(settings.get("PUBLIC_HIDE_LIBRARIES"), ["clib-1", "stash-performers"])
            # 挂到客户端库清单里就是普通自定义库，不再有 tag-* 磁贴
            from stashtool.emby.router import libraries
            tiles = {lib["id"] for lib in libraries(settings, include_hidden=True)}
            self.assertIn("clib-1", tiles)
            self.assertFalse(any(t.startswith("tag-") for t in tiles))
            # 幂等：再启动一次不重复迁移
            again = Settings(tmp)
            self.assertEqual(again.get("CUSTOM_LIBRARIES"), libs)
            self.assertEqual(again.get("LIBRARY_ORDER"), settings.get("LIBRARY_ORDER"))

    def test_tag_group_name_reuses_existing_library(self):
        with tempfile.TemporaryDirectory(prefix="stashtool-tag-groups-") as tmp:
            self._write(tmp, {
                "TAG_GROUPS": ["乙组", "丙组"],
                "CUSTOM_LIBRARIES": [
                    {"id": "clib-x", "name": "乙组", "tags": ["甲", "乙"], "logic": "all"},
                ],
                "LIBRARY_ORDER": ["tag_groups"],
            })
            settings = Settings(tmp)
            libs = {lib["name"]: lib for lib in settings.get("CUSTOM_LIBRARIES")}
            self.assertEqual(set(libs), {"乙组", "丙组"})
            self.assertEqual(libs["乙组"]["id"], "clib-x")
            self.assertEqual([item["label"] for item in
                              libs["乙组"]["filter"]["tags"]["value"]["items"]], ["甲", "乙"])
            self.assertEqual(libs["乙组"]["filter"]["tags"]["modifier"], "INCLUDES_ALL")
            # 展开顺序照旧按名字排序（丙组 U+4E19 < 乙组 U+4E59）
            self.assertEqual(settings.get("LIBRARY_ORDER"), ["clib-1", "clib-x"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
