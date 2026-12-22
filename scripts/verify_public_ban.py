#!/usr/bin/env python3
"""公共模式·标签屏蔽专项（对应 sjp `public_mode.py` 的 `ban_tags`）。

    PYTHONPATH=. python3 scripts/verify_public_ban.py

覆盖三层防护 + 无图隐藏（sjp `hide_no_image`）：
1. 查询层：`prepare_query` 给 findScenes 补 EXCLUDES / `NOT: {is_missing: "cover"}`
   （变量/内联对象/无参 count/已有 AND 合并；`ids:` 查询不动）。
2. 路径层：路径或查询串里出现被屏蔽的 scene-id → 404（详情/图片/播放入口）。
3. 响应层：`findScenes(ids: …)` 忽略 scene_filter，JSON 列表要按 Id 过滤；
   没有 ImageTags 的 `performer-*` 在隐藏无图时一并丢弃。
外加配置写入口径（去空、忽略大小写去重）与「公共模式关闭/标签缺失」的退出行为。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402

from stashtool.emby import public_filter  # noqa: E402
from stashtool.settings import Settings  # noqa: E402

TAG_ID = "4037"
BANNED = {"2", "23"}
ALLOWED = "29751"


class FakeStash:
    """只回答公共模式需要的两个查询，并记录收到的请求。"""

    graphql_url = "http://fake.invalid/graphql"

    def __init__(self, tag_found: bool = True):
        self.tag_found = tag_found
        self.calls = []

    async def query(self, query, variables=None):
        self.calls.append((query, variables))
        if "findTags" in query:
            tags = []
            if self.tag_found:
                tags = [{"id": TAG_ID, "name": (variables or {}).get("n") or "示例标签A",
                         "scene_count": 200}]
            return {"findTags": {"tags": tags}}
        if "findScenes" in query:
            return {"findScenes": {"scenes": [{"id": i} for i in sorted(BANNED)]}}
        return {}


def _items_app(items):
    async def listing(_request):
        return JSONResponse({"Items": items, "TotalRecordCount": len(items), "StartIndex": 0})

    async def detail(request):
        return JSONResponse({"Name": "被屏蔽影片", "Id": request.path_params["item_id"]})

    async def image(_request):
        return JSONResponse({"ok": True})

    return Starlette(routes=[
        Route("/Items", listing),
        Route("/Items/{item_id}", detail),
        Route("/Items/{item_id}/Images/Primary", image),
        Route("/Videos/{item_id}/stream", image),
    ])


class QueryRewriteTests(unittest.TestCase):
    def setUp(self):
        public_filter._reset()      # 默认 hide_no_image=False，另有专项用例

    def test_variable_filter_gets_excludes(self):
        variables = {"scene_filter": {"tags": {"value": ["1365"], "modifier": "INCLUDES"}}}
        query = ("query($scene_filter: SceneFilterType) { findScenes(scene_filter: $scene_filter)"
                 " { count } }")
        out, new_vars = public_filter.prepare_query(query, variables, [TAG_ID])
        self.assertEqual(out, query)
        self.assertEqual(new_vars["scene_filter"]["tags"], {"value": ["1365"], "modifier": "INCLUDES"})
        self.assertEqual(new_vars["scene_filter"]["AND"]["tags"],
                         {"value": [TAG_ID], "modifier": "EXCLUDES"})
        # 不能就地改调用方传进来的 dict
        self.assertNotIn("AND", variables["scene_filter"])

    def test_missing_scene_filter_variable_is_created(self):
        query = ("query($scene_filter: SceneFilterType) { findScenes(scene_filter: $scene_filter)"
                 " { count } }")
        _, new_vars = public_filter.prepare_query(query, {}, [TAG_ID])
        self.assertEqual(new_vars["scene_filter"]["AND"]["tags"]["value"], [TAG_ID])

    def test_existing_and_is_merged(self):
        variables = {"scene_filter": {"tags": {"value": ["1365"], "modifier": "INCLUDES"},
                                      "AND": {"NOT": {"is_missing": "cover"}}}}
        _, new_vars = public_filter.prepare_query(
            "query($scene_filter: SceneFilterType) { findScenes(scene_filter: $scene_filter) { count } }",
            variables, [TAG_ID])
        merged = new_vars["scene_filter"]["AND"]
        self.assertEqual(merged["NOT"], {"is_missing": "cover"})
        self.assertEqual(merged["tags"]["modifier"], "EXCLUDES")

    def test_inline_filter_and_no_argument_count(self):
        inline = ('query { findScenes(scene_filter: {tags: {value: ["1365"], modifier: INCLUDES}},'
                  ' filter: {per_page: 5}) { count } }')
        out, _ = public_filter.prepare_query(inline, {}, [TAG_ID])
        self.assertIn('AND: {tags: {value: ["%s"], modifier: EXCLUDES}}' % TAG_ID, out)

        count_q = "query { findScenes { count } findPerformers { count } }"
        out, _ = public_filter.prepare_query(count_q, {}, [TAG_ID])
        self.assertIn('findScenes(scene_filter: {AND: {tags: {value: ["%s"], modifier: EXCLUDES}}})'
                      % TAG_ID, out)
        self.assertIn("findPerformers { count }", out)

    def test_ids_query_left_alone_but_untouched_when_no_tags(self):
        ids_q = "query($ids: [ID!]) { findScenes(ids: $ids) { scenes { id } } }"
        out, _ = public_filter.prepare_query(ids_q, {"ids": list(BANNED)}, [])
        self.assertEqual(out, ids_q)
        out, _ = public_filter.prepare_query(ids_q, {"ids": list(BANNED)}, [TAG_ID])
        self.assertIn("scene_filter: {AND: {tags:", out)   # 注入无害，ids 会忽略它

    def test_uncertain_shapes_are_not_broken(self):
        # 内联对象里已经手写了 AND：不拼字符串，交给响应层过滤
        q = ("query { findScenes(scene_filter: {AND: {NOT: {is_missing: \"cover\"}}})"
             " { count } }")
        out, _ = public_filter.prepare_query(q, {}, [TAG_ID])
        self.assertEqual(out, q)

    def test_top_level_not_is_left_alone(self):
        # v0.32 同层 AND+NOT 会报错（`cannot have AND and NOT in the same filter`）：
        # 已有顶层 NOT 的查询一律不动，交给响应层过滤
        inline = 'query { findScenes(scene_filter: {NOT: {is_missing: "date"}}) { count } }'
        out, _ = public_filter.prepare_query(inline, {}, [TAG_ID], True)
        self.assertEqual(out, inline)
        variables = {"scene_filter": {"NOT": {"is_missing": "date"}}}
        vq = ("query($scene_filter: SceneFilterType) { findScenes(scene_filter: $scene_filter)"
              " { count } }")
        out2, new_vars = public_filter.prepare_query(vq, variables, [TAG_ID], True)
        self.assertEqual(out2, vq)
        self.assertEqual(new_vars["scene_filter"], {"NOT": {"is_missing": "date"}})

    def test_hide_no_image_alone_injects_not_clause(self):
        # 没有屏蔽标签、只开「隐藏无图」也要注入
        q = "query { findScenes { count } }"
        out, _ = public_filter.prepare_query(q, {}, [], True)
        self.assertIn('findScenes(scene_filter: {AND: {NOT: {is_missing: "cover"}}})', out)

        variables = {"scene_filter": {"tags": {"value": ["1365"], "modifier": "INCLUDES"}}}
        vq = ("query($scene_filter: SceneFilterType) { findScenes(scene_filter: $scene_filter)"
              " { count } }")
        s_out, new_vars = public_filter.prepare_query(vq, variables, [], True)
        self.assertEqual(s_out, vq)
        self.assertEqual(new_vars["scene_filter"]["AND"], {"NOT": {"is_missing": "cover"}})
        self.assertNotIn("AND", variables["scene_filter"])

    def test_hide_no_image_combined_with_tags(self):
        inline = ('query { findScenes(scene_filter: {tags: {value: ["1365"], modifier: INCLUDES}},'
                  ' filter: {per_page: 5}) { count } }')
        out, _ = public_filter.prepare_query(inline, {}, [TAG_ID], True)
        self.assertIn('AND: {tags: {value: ["%s"], modifier: EXCLUDES}, '
                      'NOT: {is_missing: "cover"}}' % TAG_ID, out)
        # 已有 AND 只含 NOT 时，标签排除要并进去
        variables = {"scene_filter": {"AND": {"NOT": {"is_missing": "cover"}}}}
        _, new_vars = public_filter.prepare_query(
            "query($scene_filter: SceneFilterType) { findScenes(scene_filter: $scene_filter) { count } }",
            variables, [TAG_ID], True)
        self.assertEqual(new_vars["scene_filter"]["AND"]["NOT"], {"is_missing": "cover"})
        self.assertEqual(new_vars["scene_filter"]["AND"]["tags"]["value"], [TAG_ID])

    def test_hide_no_image_off_changes_nothing(self):
        q = "query { findScenes { count } }"
        out, _ = public_filter.prepare_query(q, {}, [], False)
        self.assertEqual(out, q)

    def test_hide_no_image_filters_performers(self):
        # 有 performer_filter 的内联对象：并进去
        q = ('query($f: FindFilterType) { findPerformers(filter: $f,'
             ' performer_filter: {filter_favorites: true}) { count } }')
        out, _ = public_filter.prepare_query(q, {}, [], True)
        self.assertIn('performer_filter: {filter_favorites: true, '
                      'NOT: {is_missing: "image"}}', out)
        # 没有 performer_filter：补一个
        q2 = "query { findPerformers { count } }"
        out2, _ = public_filter.prepare_query(q2, {}, [], True)
        self.assertIn('findPerformers(performer_filter: {NOT: {is_missing: "image"}})', out2)
        # 变量形式：不动查询串，改 variables
        q3 = "query($pf: PerformerFilterType) { findPerformers(performer_filter: $pf) { count } }"
        out3, v3 = public_filter.prepare_query(q3, {"pf": {"filter_favorites": True}}, [], True)
        self.assertEqual(out3, q3)
        self.assertEqual(v3["pf"], {"filter_favorites": True, "NOT": {"is_missing": "image"}})
        # 开关关掉：演员查询原样
        out4, _ = public_filter.prepare_query(q2, {}, [], False)
        self.assertEqual(out4, q2)


class MiddlewareTests(unittest.TestCase):
    def setUp(self):
        public_filter._reset()
        self.tmp = tempfile.TemporaryDirectory(prefix="stashtool-public-ban-")
        self.settings = Settings(self.tmp.name)
        self.settings.update({"PUBLIC_MODE": True, "PUBLIC_BAN_TAGS": ["示例标签A"]})
        self.stash = FakeStash()
        items = [
            {"Id": "scene-2", "Name": "被屏蔽"},
            {"Id": "scene-%s" % ALLOWED, "Name": "正常"},
            {"Id": "performer-7", "Name": "有头像演员", "ImageTags": {"Primary": "img"}},
            {"Id": "performer-8", "Name": "无头像演员", "ImageTags": {}},
        ]
        app = public_filter.PublicBanMiddleware(
            _items_app(items), settings=self.settings, stash=self.stash)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()
        public_filter._reset()

    def test_list_drops_banned_items(self):
        response = self.client.get("/Items")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual([i["Id"] for i in payload["Items"]],
                         ["scene-%s" % ALLOWED, "performer-7"])
        self.assertEqual(payload["TotalRecordCount"], 2)

    def test_no_image_performer_is_dropped_by_default(self):
        ids = [i["Id"] for i in self.client.get("/Items").json()["Items"]]
        self.assertNotIn("performer-8", ids)
        self.assertIn("performer-7", ids)

    def test_no_image_performer_kept_when_toggle_off(self):
        self.settings.update({"PUBLIC_HIDE_NO_IMAGE": False})
        ids = [i["Id"] for i in self.client.get("/Items").json()["Items"]]
        self.assertIn("performer-8", ids)
        self.assertIn("performer-7", ids)

    def test_hide_no_image_only_without_ban_tags(self):
        # 标签清空、只留无图隐藏：不应该直通（还要过滤演员），且不查标签
        public_filter._reset()
        self.settings.update({"PUBLIC_BAN_TAGS": []})
        payload = self.client.get("/Items").json()
        self.assertEqual([i["Id"] for i in payload["Items"]],
                         ["scene-2", "scene-%s" % ALLOWED, "performer-7"])
        self.assertEqual([c for c in self.stash.calls if "findTags" in c[0]], [])
        self.assertTrue(public_filter.snapshot()["hide_no_image"])

    def test_banned_scene_paths_are_404(self):
        for path in ("/Items/scene-2", "/Items/scene-2/Images/Primary",
                     "/Videos/scene-2/stream", "/Items?Ids=scene-23"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 404, path)
            self.assertEqual(response.json(), {"error": "not found"})

    def test_allowed_scene_still_passes(self):
        self.assertEqual(self.client.get("/Items/scene-%s" % ALLOWED).status_code, 200)
        self.assertEqual(self.client.get("/Items/scene-%s/Images/Primary" % ALLOWED).status_code, 200)

    def test_resolution_happens_once(self):
        self.client.get("/Items")
        self.client.get("/Items")
        tags = [c for c in self.stash.calls if "findTags" in c[0]]
        self.assertEqual(len(tags), 1, "同一个配置只该解析一次（15 分钟缓存）")
        self.assertEqual(tags[0][1], {"n": "示例标签A"})
        scenes = [c for c in self.stash.calls if "findScenes" in c[0]]
        self.assertTrue(scenes and scenes[0][1] == {"t": [TAG_ID]})

    def test_public_mode_off_is_passthrough(self):
        self.settings.update({"PUBLIC_MODE": False})
        payload = self.client.get("/Items").json()
        self.assertEqual(len(payload["Items"]), 4)
        self.assertEqual(self.client.get("/Items/scene-2").status_code, 200)
        self.assertEqual([c for c in self.stash.calls if "findTags" in c[0]], [])

    def test_missing_tag_is_reported_without_filtering(self):
        public_filter._reset()
        self.settings.update({"PUBLIC_BAN_TAGS": ["不存在的标签"]})
        stash = FakeStash(tag_found=False)
        app = public_filter.PublicBanMiddleware(_items_app([{"Id": "scene-2"}]), settings=self.settings,
                                                stash=stash)
        client = TestClient(app)
        try:
            self.assertEqual(len(client.get("/Items").json()["Items"]), 1)
            self.assertEqual(public_filter.snapshot()["missing"], ["不存在的标签"])
        finally:
            client.close()

    def test_changing_tags_recomputes(self):
        self.client.get("/Items")
        self.settings.update({"PUBLIC_BAN_TAGS": ["示例标签A", "示例标签B"]})
        self.client.get("/Items")
        names = [c[1]["n"] for c in self.stash.calls if "findTags" in c[0]]
        self.assertEqual(names, ["示例标签A", "示例标签A", "示例标签B"])


class BypassTests(unittest.TestCase):
    def test_public_bypass_restores_flag(self):
        token = public_filter._PUBLIC_CTX.set(True)
        try:
            self.assertTrue(public_filter.is_public_request())
            with public_filter.public_bypass():
                self.assertFalse(public_filter.is_public_request())
            self.assertTrue(public_filter.is_public_request())
        finally:
            public_filter._PUBLIC_CTX.reset(token)


class SettingsTests(unittest.TestCase):
    def test_normalisation(self):
        tmp = tempfile.TemporaryDirectory(prefix="stashtool-public-ban-cfg-")
        try:
            settings = Settings(tmp.name)
            settings.update({"PUBLIC_BAN_TAGS": " 示例标签A ，Anal,anal,,  "})
            self.assertEqual(settings.get("PUBLIC_BAN_TAGS"), ["示例标签A", "Anal"])
            settings.update({"PUBLIC_BAN_TAGS": []})
            self.assertEqual(settings.get("PUBLIC_BAN_TAGS"), [])
            with self.assertRaises(ValueError):
                settings.update({"PUBLIC_BAN_TAGS": {"nope": 1}})
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
