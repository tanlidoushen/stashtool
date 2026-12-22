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


class PipelineMixinsTests(unittest.TestCase):
    """manager 阶段拆分：下载/复制/归档阶段分别来自 *_pipeline module，manager 只留调度。"""

    def test_manager_stage_mixins(self):
        from stashtool.downloads import archive_pipeline, copy_pipeline, download_pipeline
        from stashtool.downloads.manager import DownloadManager

        self.assertIn(download_pipeline.DownloadPipelineMixin, DownloadManager.__mro__)
        self.assertIn(copy_pipeline.CopyPipelineMixin, DownloadManager.__mro__)
        self.assertIn(archive_pipeline.ArchivePipelineMixin, DownloadManager.__mro__)
        self.assertEqual(DownloadManager._poll_download.__module__,
                         "stashtool.downloads.download_pipeline")
        self.assertEqual(DownloadManager._start_copy.__module__,
                         "stashtool.downloads.copy_pipeline")
        self.assertEqual(DownloadManager._poll_archive_dir.__module__,
                         "stashtool.downloads.archive_pipeline")
        # 调度/生命周期仍留在 manager 本体
        self.assertEqual(DownloadManager.step.__module__, "stashtool.downloads.manager")
        self.assertEqual(DownloadManager.submit.__module__, "stashtool.downloads.manager")


class ArchiveOpsTests(unittest.TestCase):
    """downloads/archive_ops：归档清单/目录枚举/扫描提交/状态查询/cron 可独立测。"""

    def test_archive_ops(self):
        import asyncio
        import json
        import tempfile
        from stashtool.downloads import archive_ops
        from stashtool.settings import Settings

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(tmp)
            settings.update({"VIDEO_EXTS": ["mp4", "mkv"]})

            class FakeCD2:
                def sub_files(self, path):
                    return [
                        {"name": "a.mp4", "path": "/dir/a.mp4", "size": 10, "isDirectory": False},
                        {"name": "sub", "path": "/dir/sub", "size": 0, "isDirectory": True},
                        {"name": "note.txt", "path": "/dir/note.txt", "size": 3, "isDirectory": False},
                    ]

                def find_child(self, folder, name):
                    if name == "x":
                        return None
                    return {"name": name, "isDirectory": True, "path": f"{folder}/{name}"}

            items = archive_ops.archive_dir_items(FakeCD2(), "/dir", settings)
            self.assertEqual([i["name"] for i in items], ["a.mp4", "sub", "note.txt"])
            self.assertEqual(items[0]["video"], True)
            self.assertEqual(items[1]["video"], False)
            self.assertEqual(items[0]["local"], "/dir/a.mp4")

            task = {"archive_items": json.dumps([{"name": "a.mp4"}, {"bad": 1}, "x"]),
                    "tree": json.dumps([{"path": "a"}, {"path": "b"}]), "name": "n"}
            self.assertEqual(len(archive_ops.archive_items(task)), 1)
            self.assertTrue(asyncio.run(archive_ops.archive_is_dir(FakeCD2(), task, "/dir")))
            self.assertFalse(asyncio.run(archive_ops.archive_is_dir(FakeCD2(), {}, "/dir/x")))

            class FakeStash:
                def __init__(self):
                    self.calls = []

                async def query(self, gql, variables):
                    self.calls.append((gql, variables))
                    if "metadataScan" in gql:
                        return {"metadataScan": "42"}
                    if "jobQueue" in gql:
                        return {"jobQueue": [{"id": "42", "status": "FINISHED"}]}
                    return {"findJob": {"status": "READY"}}

            stash = FakeStash()
            job = asyncio.run(archive_ops.submit_basic_scan(stash, ["/a", "/b"]))
            self.assertEqual(job, "42")
            self.assertEqual(stash.calls[0][1]["input"]["paths"], ["/a", "/b"])
            self.assertFalse(stash.calls[0][1]["input"]["rescan"])
            self.assertEqual(asyncio.run(archive_ops.job_status(stash, "42")), "FINISHED")
            self.assertEqual(asyncio.run(archive_ops.job_status(stash, "99")), "READY")

            self.assertEqual(archive_ops.next_cron("", 1000), 1000 + 8 * 3600)
            self.assertGreater(archive_ops.next_cron("0 */8 * * *", 1000), 1000)


class AccountRoutesSeamTests(unittest.TestCase):
    """account_routes module boundary：系统/用户/视图路由与库磁贴 helpers 独立成 module。"""

    def test_account_routes_boundary(self):
        from stashtool.emby import account_routes as ar
        from stashtool.emby import router as router_mod
        from stashtool.settings import Settings as RealSettings

        self.assertTrue(router_mod.libraries is ar.libraries)
        self.assertTrue(router_mod._resolve_library_id is ar._resolve_library_id)
        paths = {getattr(r, "path", "") for r in ar.router.routes}
        for want in ("/System/Info/Public", "/Users/Public", "/Users/{user_id}/Views",
                     "/Library/VirtualFolders", "/Users/{user_id}/Items/Root"):
            self.assertIn(want, paths)
        # 库磁贴 + 公共模式藏库
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            st = RealSettings(tmp)
            st.update({"LIBRARY_ORDER": ["stash-scenes", "clib-1"],
                       "CUSTOM_LIBRARIES": [{"id": "clib-1", "name": "演员库",
                                             "mode": "performers"}],
                       "PUBLIC_MODE": True, "PUBLIC_HIDE_LIBRARIES": ["stash-scenes"]})
            ids = [lib["id"] for lib in ar.libraries(st, None)]
            self.assertEqual(ids, ["clib-1"])
            self.assertEqual(ar.libraries(st, None, include_hidden=True)[0]["id"], "stash-scenes")


class LandingModuleTests(unittest.TestCase):
    """downloads/landing：CD2 落点核对/目录遍历从 manager 收口后可独立测。"""

    def test_landing_helpers(self):
        import json
        from stashtool.downloads import landing
        from stashtool.downloads import manager as mgr_mod

        class FakeCD2:
            def __init__(self):
                self.files = {
                    "/base": [
                        {"name": "a.mp4", "path": "/base/a.mp4", "size": 10, "isDirectory": False},
                        {"name": "d", "path": "/base/d", "isDirectory": True, "size": 0},
                        {"name": "loose (1).mp4", "path": "/base/loose (1).mp4", "size": 7, "isDirectory": False},
                    ],
                    "/base/d": [
                        {"name": "b.mp4", "path": "/base/d/b.mp4", "size": 5, "isDirectory": False},
                    ],
                }
                self.ensured = []

            def sub_files(self, folder):
                return self.files.get(folder, [])

            def find_child(self, folder, name):
                for row in self.sub_files(folder):
                    if row["name"] == name:
                        return dict(row)
                return None

            def ensure_folder(self, path):
                self.ensured.append(path)

        client = FakeCD2()
        self.assertEqual(landing.tree_size(client, "/base"), 22)
        hit = landing.landed_any(client, "/base", "a.mp4", 10)
        self.assertEqual(hit["size"], 10)
        self.assertIsNone(landing.landed_any(client, "/base", "a.mp4", 11))
        loose = landing.landed_loose(client, "/base", "loose", 7)
        self.assertEqual(loose["name"], "loose (1).mp4")
        self.assertTrue(landing.child_has_size(client, "/base", "d/b.mp4", 5))
        self.assertFalse(landing.child_has_size(client, "/base", "d/b.mp4", 6))

        task = {"folder_115": "/base", "name": "d",
                "tree": json.dumps([{"path": "b.mp4", "size": 5}]),
                "size": 5, "magnet": ""}
        got = landing.landed_115(client, task, "/fallback")
        self.assertEqual(got["name"], "d")
        self.assertEqual(got["path"], "/base/d")

        off_client = type("Off", (), {
            "offline_account": lambda self, folder: {"cloudName": "c", "cloudAccountId": "1"},
            "list_offline": lambda self, cloud, acct, page=1: {"files": [
                {"infoHash": "abc", "name": "x"}], "pageCount": 1},
        })()
        found = landing.find_offline(off_client, {
            "cd2_account": "{}", "folder_115": "/base", "info_hash": "ABC", "name": "x"})
        self.assertEqual(found["name"], "x")
        landing.ensure_folder(client, "/new")
        self.assertEqual(client.ensured, ["/new"])
        self.assertTrue(mgr_mod._same_name is landing.same_name)


class FolderViewSeamTests(unittest.TestCase):
    """folder_view module boundary：磁贴库列表/目录卡片可离线调用，router 重导出同一实现。"""

    def test_folder_view_boundary(self):
        import asyncio
        from types import SimpleNamespace
        from stashtool.emby import folder_view
        from stashtool.emby import router as router_mod

        settings = {"CUSTOM_LIBRARIES": [
            {"id": "clib-1", "name": "演员合集库", "mode": "performers",
             "tags": ["甲"]},
        ], "SERVER_ID": "srv"}

        class FakeSettings(dict):
            def get(self, key, default=None):
                return dict.get(self, key, default)

        class FakeStash:
            async def query(self, *_a, **_kw):
                raise AssertionError("不应回源")

        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(
                settings=FakeSettings(settings), stash=FakeStash())),
            query_params={},
        )
        self.assertTrue(router_mod._folders is folder_view._folders)
        self.assertTrue(router_mod._CONTAINER_LIBS is folder_view._CONTAINER_LIBS)
        cont = asyncio.run(folder_view._custom_container(request, "clib-1"))
        self.assertEqual(cont["id"], "clib-1")
        self.assertIsNone(asyncio.run(folder_view._custom_container(request, "stash-scenes")))

        card = folder_view._folder_item(FakeSettings(settings), "stash-scenes", "/a/b", "9")
        self.assertEqual(card["Type"], "Folder")
        self.assertTrue(card["IsFolder"])
        self.assertEqual(card["Name"], "b")
        self.assertEqual(card["PrimaryImageItemId"], "scene-9")
        self.assertEqual(card["PrimaryImageTag"], "img")

        empty = asyncio.run(folder_view._folders(request, "stash-unknown", 20, 0, ""))
        self.assertEqual(empty, {"Items": [], "TotalRecordCount": 0, "StartIndex": 0})

    def test_scenes_by_ids_uses_router_scene_fields(self):
        import asyncio
        from stashtool.emby import folder_view
        from stashtool.emby import router as router_mod

        seen = {}

        class FakeStash:
            async def query(self, query, variables=None):
                seen["query"] = query
                seen["variables"] = variables
                return {"findScenes": {"scenes": [{"id": "a"}, {"id": "b"}]}}

        self.assertEqual(asyncio.run(folder_view._scenes_by_ids(FakeStash(), [])), {})
        out = asyncio.run(folder_view._scenes_by_ids(FakeStash(), ["a", "b"]))
        self.assertEqual(set(out), {"a", "b"})
        self.assertIn(router_mod.SCENE_FIELDS, seen["query"])
        self.assertEqual(seen["variables"], {"ids": ["a", "b"]})


class BackendSeamTests(unittest.TestCase):
    """downloads/backends：CD2 客户端换配置重建/关闭；Manager 可注入 backend 替身。"""

    def test_clients_and_injection(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock
        from stashtool.downloads import backends as bk
        from stashtool.downloads.manager import DownloadManager

        made = []

        class FakeCD2:
            def __init__(self, addr, token, timeout=30):
                self.addr, self.token, self.closed = addr, token, False
                made.append(self)

            def close(self):
                self.closed = True

        class FakePP:
            def __init__(self, cli):
                self.cli = cli

        settings = {"CD2_GRPC": "a:1", "CD2_TOKEN": "t1", "DOWNLOAD_PIKPAK_CLI": "pp"}
        with mock.patch.object(bk, "CD2Client", FakeCD2), mock.patch.object(bk, "PikPakCLI", FakePP):
            clients = bk.BackendClients(settings)
            first = clients.cd2
            self.assertIs(first, clients.cd2)
            settings["CD2_TOKEN"] = "t2"
            second = clients.cd2
            self.assertIsNot(first, second)
            self.assertTrue(first.closed)
            self.assertEqual(second.addr, "a:1")
            self.assertEqual(second.token, "t2")
            self.assertEqual(clients.pikpak.cli, "pp")
            clients.close()
            self.assertTrue(second.closed)
            self.assertIsNone(clients._cd2_client)

        class FakeBackends:
            def __init__(self):
                self.cd2 = object()
                self.pikpak = object()
                self.closed = False

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as tmp:
            fake_settings = SimpleNamespace(config_dir=tmp, get=lambda _key, default=None: default)
            fb = FakeBackends()
            manager = DownloadManager(fake_settings, backends=fb)
            self.assertIs(manager.cd2, fb.cd2)
            self.assertIs(manager.pikpak, fb.pikpak)


class MediaSourceTests(unittest.TestCase):
    """media_source：详情/PlaybackInfo 两种形状 + 公共测试片替换 + 空源。"""

    def test_shapes_and_public_video(self):
        from stashtool.emby import media_source as ms

        base = dict(item_id="scene-9", name="T", path="/a.mp4", container="mp4",
                    duration=60.0, size=1000, bitrate=2000, media_streams=[])
        detail = ms.scene_media_source(detail=True, **base)
        self.assertNotIn("IsRemote", detail)
        self.assertNotIn("DirectStreamUrl", detail)
        self.assertEqual(detail["ETag"] if "ETag" in detail else None, None)
        playback = ms.scene_media_source(public_url="", **base)
        self.assertEqual(playback["DirectStreamUrl"],
                         "/Videos/scene-9/stream?static=true&MediaSourceId=scene-9")
        self.assertEqual(playback["ETag"], "scene-9")
        test = ms.scene_media_source(public_url="https://x/v.mp4", **base)
        self.assertEqual(test["Path"], "https://x/v.mp4")
        self.assertEqual(test["Protocol"], "Http")
        self.assertTrue(test["IsRemote"])
        self.assertEqual(test["DirectStreamUrl"], "https://x/v.mp4")
        preview = ms.preview_media_source(ms_id="preview-9", item_id="preview-scene-9",
                                          ticks=123, public_url="")
        self.assertEqual(preview["Id"], "preview-9")
        self.assertEqual(len(preview["MediaStreams"]), 2)
        empty = ms.empty_media_source()
        self.assertEqual(empty["Id"], "src1")
        self.assertEqual(empty["MediaStreams"], [])


class ItemQueryTests(unittest.TestCase):
    """item_query：ParentId 前缀映射在字典口径/子句口径下一致，自定义库与空集不退化。"""

    def test_scope_forms_match(self):
        from stashtool.emby import item_query

        class _Stash:
            def __init__(self, tags):
                self.tags = tags

            async def query(self, gql, variables=None):
                name = (variables or {}).get("n", "")
                hit = self.tags.get(name)
                return {"findTags": {"tags": [{"id": hit, "name": name}] if hit else []}}

        class _Settings(dict):
            def get(self, key):
                return dict.get(self, key)

        settings = _Settings({"CUSTOM_LIBRARIES": [
            {"id": "clib-1", "name": "路径库", "paths": ["/netdisk/a"]},
            {"id": "clib-2", "name": "标签库", "tags": ["甲"]},
            {"id": "clib-3", "name": "演员库", "mode": "performers", "tags": ["甲"]},
        ]})
        stash = _Stash({"甲": "77"})
        run = asyncio.run

        self.assertEqual(run(item_query.scene_scope(stash, settings, "performer-5")),
                         {"performers": {"value": ["5"], "modifier": "INCLUDES"}})
        self.assertEqual(run(item_query.scene_scope(stash, settings, "group-9")),
                         {"groups": {"value": ["9"], "modifier": "INCLUDES"}})
        self.assertEqual(run(item_query.scope_clause(stash, settings, "group-9")),
                         ("scene_filter: {movies: {value: $ids, modifier: INCLUDES}}",
                          {"ids": ["9"]}))
        self.assertEqual(run(item_query.scope_clause(stash, settings, "tag-%E7%94%B2")),
                         ("scene_filter: {tags: {value: $ids, modifier: INCLUDES}}",
                          {"ids": ["77"]}))
        self.assertEqual(run(item_query.scene_scope(stash, settings, "tag-nope")),
                         {"ids": {"value": [], "modifier": "INCLUDES"}})
        self.assertEqual(run(item_query.scope_clause(stash, settings, "tag-nope")), (None, None))
        clause, cvars = run(item_query.scope_clause(stash, settings, "clib-2"))
        self.assertEqual(clause, "scene_filter: $sf")
        self.assertEqual(cvars["sf"]["tags"]["value"], ["77"])
        self.assertEqual(run(item_query.scene_scope(stash, settings, "clib-3")), {})
        self.assertEqual(run(item_query.scope_clause(stash, settings, "clib-3")), (None, None))
        self.assertEqual(run(item_query.scene_scope(stash, settings, "stash-scenes")), {})
        self.assertEqual(item_query.public_scene_limit(_Settings(PUBLIC_MODE=True,
                                                                 PUBLIC_SCENE_LIMIT=5)), 5)
        self.assertEqual(item_query.public_scene_limit(_Settings(PUBLIC_MODE=False)), 0)


class TTLCacheTests(unittest.TestCase):
    """media_cache.TTLCache：过期、LRU 上限、字节预算、负缓存(None) 区分。"""

    def test_ttl_lru_and_bytes(self):
        from stashtool.emby import media_cache as mc

        now = [1000.0]
        cache = mc.TTLCache(default_ttl=10, max_entries=2, clock=lambda: now[0])
        cache.put("a", 1)
        cache.put("b", 2)
        self.assertEqual(cache.get("a"), 1)          # 访问刷新 LRU
        cache.put("c", 3)                            # 淘汰最久未用的 b
        self.assertIsNone(cache.get("b"))
        self.assertEqual(len(cache), 2)
        now[0] += 11                                 # 过期
        self.assertIsNone(cache.get("a"))
        self.assertEqual(len(cache), 1)

        # 负缓存：缓存的 None 与「没有」可区分
        neg = mc.TTLCache(default_ttl=5, clock=lambda: now[0])
        miss = object()
        neg.put("k", None)
        self.assertIs(neg.get("k", miss), None)
        self.assertIs(neg.get("nope", miss), miss)
        neg.put("short", 1, ttl=1)
        now[0] += 2
        self.assertIsNone(neg.get("short"))

        # 字节预算：写入超限淘汰最旧
        sizes = mc.TTLCache(max_bytes=10, sizer=len, clock=lambda: now[0])
        sizes.put("x", "12345")
        sizes.put("y", "12345")
        sizes.put("z", "12345")
        self.assertIsNone(sizes.get("x"))
        self.assertEqual(sizes.get("z"), "12345")
        self.assertEqual(sizes.pop("z"), "12345")
        self.assertEqual(len(sizes), 1)


class RequestHelperTests(unittest.TestCase):
    """共享请求 helper：paging/query_int 口径 + 实体名解析信封包装。"""

    def test_paging_and_query_int(self):
        from types import SimpleNamespace
        from stashtool.emby import request_params as rp

        req = SimpleNamespace(query_params={"Limit": "abc", "limit": "25", "startIndex": "-3"})
        self.assertEqual(rp.query_int(req, "Limit", "limit", default=60), 25)
        self.assertEqual(rp.paging(req, 60, max_limit=100), (25, 0))
        req2 = SimpleNamespace(query_params={"StartIndex": "40", "Limit": "999"})
        self.assertEqual(rp.paging(req2, 60, max_limit=100), (100, 40))
        self.assertEqual(rp.paging(SimpleNamespace(query_params={})), (60, 0))

    def test_entity_resolver_envelope(self):
        from stashtool.emby import entity_ids

        calls = []

        async def query(gql, variables):
            calls.append(variables)
            return {"data": {"findTags": {"tags": [{"id": "7", "name": "AbC"}]}}}

        wrapped = entity_ids.envelope_query(query)
        ident = asyncio.run(entity_ids.resolve_entity_id(wrapped, "tag", "abc", cached=False))
        self.assertEqual(ident, "7")
        self.assertEqual(calls[0]["n"], "abc")
        self.assertIsNone(asyncio.run(
            entity_ids.resolve_entity_id(wrapped, "bogus", "x", cached=False)))


class LibraryCreateTests(unittest.TestCase):
    """库身份/创建口径（迁移与导入共用）：clib-N 分配、重名、旧配置换算、非法排序拒绝。"""

    def test_identity_allocation(self):
        existing = [{"id": "clib-1", "name": "甲"}, {"id": "clib-3", "name": "乙"}]
        self.assertEqual(library_filters.next_library_id(existing), "clib-2")
        self.assertEqual(library_filters.next_library_id([]), "clib-1")
        self.assertEqual(library_filters.unique_library_name("丙", existing), "丙")
        self.assertEqual(library_filters.unique_library_name("甲", existing), "甲 (2)")
        self.assertEqual(
            library_filters.unique_library_name("甲", existing + [{"name": "甲 (2)"}]),
            "甲 (3)")

    def test_create_library_normalises_and_dedupes(self):
        existing = [{"id": "clib-1", "name": "甲", "mode": "scenes"}]
        entry = library_filters.create_library(
            {"name": "甲", "tags": ["Tag1"], "logic": "any", "paths": []}, existing)
        self.assertEqual(entry["id"], "clib-2")
        self.assertEqual(entry["name"], "甲 (2)")
        self.assertEqual(entry["mode"], "scenes")
        self.assertEqual(entry["filter"]["tags"]["modifier"], "INCLUDES")
        # 显式合法 id 且未占用 → 沿用
        reused = library_filters.create_library(
            {"id": "clib-z", "name": "丁", "mode": "performers", "filter": {}}, existing)
        self.assertEqual(reused["id"], "clib-z")
        self.assertEqual(reused["mode"], "performers")
        with self.assertRaises(ValueError):
            library_filters.create_library({"name": "戊", "mode": "bogus"}, existing)
        with self.assertRaises(ValueError):
            library_filters.create_library(
                {"name": "己", "mode": "performers", "find": {"sort": "scene_count"}}, existing)
        with self.assertRaises(ValueError):
            library_filters.create_library({"name": "   "}, existing)


if __name__ == "__main__":
    unittest.main(verbosity=2)
