#!/usr/bin/env python3
"""门禁：演员详情页（docs/90 §13，离线）。

不联网：假 session 直接回 GraphQL data；断言
1) `labels.py` 的中文标签/文案（含未知枚举回原文、空值给空串）；
2) `queries.py` 的排序/性别白名单与三个查询形状；
3) `PerformerService` 的详情载荷、场景分页与工作室子句、搭档共同作品数、TTL 缓存、失败降级；
4) 端点参数校验（UUID / studios）与错误形状（404 not_found）。

跑法：`python3 scripts/verify_stashdb_performer.py`，全过输出 `OK n/n` 且退出码 0。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from starlette.requests import Request  # noqa: E402

from stashtool.stashdb import labels, queries  # noqa: E402
from stashtool.stashdb.api_performer import router as performer_router  # noqa: E402
from stashtool.stashdb import api_performer  # noqa: E402
from stashtool.stashdb.client import StashDBError  # noqa: E402
from stashtool.stashdb.performer import PerformerService  # noqa: E402
from stashtool.stashdb.store import Store  # noqa: E402

logging.getLogger("stashtool").setLevel(logging.CRITICAL)

PID = "90a42491-f3f6-4764-8da8-564be11140f6"
PARTNER_A = "10b7b7d9-cc6f-4f90-ab78-cc082971400f"
PARTNER_B = "a311ff77-1978-445d-a79f-0279d7c0bfe1"
STUDIO_1 = "16045e86-cf80-40ce-ab1d-379ef831e4cf"
STUDIO_2 = "9852dd7e-0e73-4862-b231-c4ea55bf50b1"
TAG_1 = "86783b99-3e60-4be0-909e-d00afe65c9ef"
TAG_2 = "7fc3d551-638b-4d29-bb28-270c405070d4"

# ---------------------------------------------------------------- 假件


RAW_PERFORMER = {
    "id": PID,
    "name": "Riley Reid",
    "disambiguation": "US performer",
    "deleted": False,
    "merged_into_id": None,
    "aliases": ["Riley", ""],
    "gender": "FEMALE",
    "birth_date": "1991-07-09",
    "death_date": None,
    "age": 35,
    "height": 160,
    "hair_color": "BRUNETTE",
    "eye_color": "GREEN",
    "ethnicity": "CAUCASIAN",
    "country": "US",
    "career_start_year": 2010,
    "career_end_year": None,
    "breast_type": "NATURAL",
    "band_size": 32,
    "cup_size": "A",
    "waist_size": 24,
    "hip_size": 34,
    "tattoos": [
        {"location": "Back of right shoulder", "description": None},
        {"location": "Spine", "description": "Kanji"},
    ],
    "piercings": None,
    "urls": [
        {"url": "https://www.wikipedia.org/wiki/Riley_Reid", "site": {"name": "Wikipedia"}},
        {"url": "", "site": {"name": "空链接"}},
    ],
    "images": [{"id": "img-1", "width": 800, "height": 1200}, {"id": "", "width": 0, "height": 0}],
    "is_favorite": True,
    "scene_count": 1294,
    "studios": [
        {"scene_count": 4, "studio": {"id": STUDIO_2, "name": "DanaDeArmond", "parent": None}},
        {"scene_count": 6, "studio": {"id": STUDIO_1, "name": "James Deen",
                                      "parent": {"id": "parent-1", "name": "Full Porn Network"}}},
        {"scene_count": 0, "studio": {"id": "", "name": "无 id 的工作室", "parent": None}},
    ],
}

RAW_SCENES = {"count": 1294, "scenes": [{"id": "scene-1"}, {"id": "scene-2"}]}

RAW_PAIRINGS = {
    "count": 753,
    "performers": [
        {"id": PARTNER_A, "name": "Mick Blue", "gender": "MALE", "is_favorite": False,
         "deleted": False, "scene_count": 4091, "images": [{"id": "pimg-1"}]},
        {"id": PARTNER_B, "name": "Mike Adriano", "gender": "MALE", "is_favorite": True,
         "deleted": False, "scene_count": 3804, "images": []},
    ],
}

SHARED = {PARTNER_A: 27, PARTNER_B: 20}

# ---------------------------------------------------------------- 工作室假件

SID_PARENT = "b62bc449-c3d9-49ff-9a16-8f5b1bfa20b9"
SID_CHILD = "324ea274-1afb-4f80-aa66-c6ddb52b9b56"
SID_LEAF = "44e8ac11-9ed4-42e5-a9f4-bc2c138a5a6e"

RAW_STUDIO_PARENT = {
    "id": SID_PARENT,
    "name": "Vixen Media Group",
    "aliases": [],
    "deleted": False,
    "is_favorite": False,
    "parent": None,
    "urls": [
        {"url": "https://traxxx.me/network/vixen/", "site": {"name": "Traxxx"}},
        {"url": "https://www.vixengroup.com", "site": {"name": "Home"}},
    ],
    "images": [{"id": "simg-1", "width": -1, "height": -1}],
    "sub_studios": {"count": 12},
    "performers": {"count": 0},
}

RAW_STUDIO_CHILD = {
    "id": SID_CHILD,
    "name": "Blacked",
    "aliases": ["Blacked Raw"],
    "deleted": False,
    "is_favorite": True,
    "parent": {"id": SID_PARENT, "name": "Vixen Media Group"},
    "urls": [{"url": "https://www.blacked.com/", "site": {"name": "Home"}}],
    "images": [{"id": "simg-2", "width": 295, "height": 139}],
    "sub_studios": {"count": 0},
    "performers": {"count": 591},
}

# 父工作室「含子店」有 4652 条、自身 0；子工作室两个口径都是 833。
STUDIO_COUNTS = {SID_PARENT: {"all": 4652, "self": 0}, SID_CHILD: {"all": 833, "self": 833}}
RAW_STUDIO_SCENES = {"count": 4652, "scenes": [{"id": "scene-9"}]}
RAW_STUDIO_PERFORMERS = {
    "count": 521,
    "performers": [
        {"id": PARTNER_A, "name": "Kira Noir", "gender": "FEMALE", "age": 32, "country": "US",
         "breast_type": "FAKE", "is_favorite": False, "deleted": False, "scene_count": 733,
         "images": [{"id": "kimg-1"}]},
    ],
}
RAW_SUB_STUDIOS = {
    "count": 12,
    "studios": [
        {"id": SID_CHILD, "name": "Blacked", "deleted": False, "is_favorite": True,
         "images": [{"id": "simg-2"}]},
        {"id": SID_LEAF, "name": "Deeper", "deleted": False, "is_favorite": False, "images": []},
    ],
}


class FakeSession:
    """按查询内容分派的假会话：记录每次调用（查询 + 变量）。"""

    base = "https://stashdb.org"

    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.performer = RAW_PERFORMER
        self.scenes = RAW_SCENES
        self.pairings = RAW_PAIRINGS
        self.shared_fail = False
        self.shared_delay = 0.0
        self.studio = RAW_STUDIO_PARENT
        # 日期区间的两次 count（LESS_THAN 结束端 / GREATER_THAN 起始端）；全集用 self.scenes["count"]
        self.range_end = 1020
        self.range_start = 345

    async def graphql(self, query: str, variables: Dict[str, Any] | None = None) -> Dict[str, Any]:
        variables = variables or {}
        self.calls.append({"query": query, "variables": variables})
        if "findPerformer" in query:
            return {"findPerformer": self.performer}
        if "SharedScenes" in query:
            if self.shared_delay:
                await asyncio.sleep(self.shared_delay)
            if self.shared_fail:
                raise StashDBError("upstream_failed", "假失败")
            return {"queryScenes": {"count": SHARED.get(variables.get("b"), 0)}}
        if "PerformerPairings" in query:
            return {"queryPerformers": self.pairings}
        if "PerformerScenes" in query:
            if "date:" in query and "LESS_THAN" in query:
                return {"queryScenes": {"count": self.range_end, "scenes": self.scenes["scenes"]}}
            if "date:" in query and "GREATER_THAN" in query:
                return {"queryScenes": {"count": self.range_start, "scenes": self.scenes["scenes"]}}
            return {"queryScenes": self.scenes}
        if "FavoritePerformer" in query:
            self.favorite_calls = getattr(self, "favorite_calls", [])
            self.favorite_calls.append(dict(variables))
            return {"favoritePerformer": True}
        if "StudioDetail" in query:
            return {"findStudio": self.studio}
        if "StudioScenes" in query:
            sid = variables.get("id") or variables.get("parent")
            scope = "self" if variables.get("id") else "all"
            count = (STUDIO_COUNTS.get(str(sid)) or {}).get(scope, 0)
            return {"queryScenes": {"count": count, "scenes": [{"id": "scene-9"}]}}
        if "StudioPerformers" in query:
            return {"queryPerformers": RAW_STUDIO_PERFORMERS}
        if "SubStudios" in query:
            return {"findStudio": {"sub_studios": RAW_SUB_STUDIOS}}
        raise AssertionError(f"没有预期到的查询：{query[:60]}")

    def count(self, marker: str) -> int:
        return sum(1 for call in self.calls if marker in call["query"])


# 假运行时默认「不落盘」（TTL=0）且配置目录在临时目录，避免门禁写进仓库。
_FAKE_CONFIG_DIR = tempfile.mkdtemp(prefix="stashdb-verify-")
_FAKE_SETTINGS = SimpleNamespace(
    config_dir=_FAKE_CONFIG_DIR,
    get=lambda key, default=None: 0 if key == "STASHDB_PERFORMER_FULL_TTL_HOURS" else default,
)


class FakeRuntime:
    def __init__(self, session, settings=None):
        self.session = session
        self.settings = settings or _FAKE_SETTINGS
        self.store = Store(self.settings)
        self._performer = None
        self._local = None          # 本地库索引；None = 未装配（生产里是 ImportError 那种缺失）

    def local(self):
        if self._local is None:
            raise ModuleNotFoundError("local_index 未装配")
        return self._local

    def performer(self):
        if self._performer is None:
            self._performer = PerformerService(self)
        return self._performer


# ---------------------------------------------------------------- 断言器

_PASS = 0
_FAIL = 0
_FAILURES: List[str] = []


def check(name, condition, detail=""):
    global _PASS, _FAIL
    if condition:
        _PASS += 1
    else:
        _FAIL += 1
        _FAILURES.append(f"{name}{('：' + detail) if detail else ''}")


def check_eq(name, actual, expected):
    check(name, actual == expected, f"期望 {expected!r}，实际 {actual!r}")


# ---------------------------------------------------------------- 标签与文案


def test_labels():
    check_eq("国籍 alpha-2 大写", labels.country_label("US"), "美国")
    check_eq("国籍 alpha-2 小写也认", labels.country_label("jp"), "日本")
    check_eq("国籍 香港按中文习惯简化", labels.country_label("HK"), "香港")
    check_eq("国籍 未知码原样返回", labels.country_label("QQ"), "QQ")
    check_eq("国籍 空值给空串", labels.country_label(None), "")

    check_eq("性别 FEMALE", labels.gender_label("FEMALE"), "女")
    check_eq("性别 TRANSGENDER_MALE", labels.gender_label("TRANSGENDER_MALE"), "跨性别男")
    check_eq("性别图标 FEMALE", labels.gender_icon("FEMALE"), "♀️")
    check_eq("性别 未知枚举回原文", labels.gender_label("ALIEN"), "ALIEN")

    check_eq("族裔 INDIAN", labels.label(labels.ETHNICITY_ZH, "INDIAN"), "印度")
    check_eq("发色 BALD", labels.label(labels.HAIR_ZH, "BALD"), "光头")
    check_eq("瞳色 HAZEL", labels.label(labels.EYE_ZH, "HAZEL"), "榛色")
    check_eq("胸型 NA", labels.label(labels.BREAST_ZH, "NA"), "未标注")

    check_eq("职业生涯 有起无终", labels.career_text(2010, None), "2010 年至今")
    check_eq("职业生涯 有起有终", labels.career_text(2005, 2015), "2005–2015 年")
    check_eq("职业生涯 只有终", labels.career_text(None, 2015), "至 2015 年")
    check_eq("职业生涯 全空", labels.career_text(None, None), "")

    check_eq("身高", labels.height_text(160), "160 厘米")
    check_eq("身高 0 不算「0 厘米」", labels.height_text(0), "")
    check_eq("身高 非法值", labels.height_text("abc"), "")

    check_eq("三围 齐全", labels.measurements_text(32, "A", 24, 34), "32A-24-34")
    check_eq("三围 缺项占位", labels.measurements_text(32, None, None, 34), "32?-??-34")
    check_eq("三围 全空", labels.measurements_text(None, None, None, None), "")

    check_eq("纹身/穿孔文案", labels.body_mod_text([
        {"location": "Spine", "description": "Kanji"},
        {"location": "Left shoulder", "description": None},
        {"location": "", "description": "只有描述"},
        None,
    ]), "Spine：Kanji，Left shoulder，只有描述")
    check_eq("纹身/穿孔 空列表", labels.body_mod_text(None), "")


# ---------------------------------------------------------------- 查询形状


def test_queries():
    check_eq("排序白名单 共同作品数不存在 → 回落默认",
             queries.normalize_pairing_sort("shared_scene_count"), "scene_count")
    check_eq("排序白名单 大小写归一", queries.normalize_pairing_sort("NAME"), "name")
    check_eq("排序白名单 未知值回落", queries.normalize_pairing_sort("../../etc"), "scene_count")
    check_eq("排序白名单 空值回落", queries.normalize_pairing_sort(None), "scene_count")

    check_eq("性别筛选 小写归一", queries.normalize_pairing_gender("female"), "FEMALE")
    check_eq("性别筛选 UNKNOWN 合法", queries.normalize_pairing_gender("UNKNOWN"), "UNKNOWN")
    check_eq("性别筛选 非法值 → 不筛选", queries.normalize_pairing_gender("bogus"), "")

    detail = queries.build_performer_query()
    for field in ("aliases", "career_start_year", "cup_size", "tattoos", "piercings",
                  "urls", "images", "scene_count", "studios"):
        check(f"详情查询含字段 {field}", field in detail)
    check("详情查询用变量不用拼串", "findPerformer(id: $id)" in detail)

    scenes = queries.build_performer_scenes_query()
    check("场景查询带工作室条件变量", "studios: { value: $studios, modifier: INCLUDES }" in scenes)
    check("场景查询排序走变量", "sort: $sort" in scenes and "direction: $dir" in scenes)
    check("场景查询声明排序变量", "SceneSortEnum!" in scenes and "SortDirectionEnum!" in scenes)
    check("场景查询复用 SCENE_FIELDS", "fingerprints" in scenes and "performers {" in scenes)
    check("无标签/日期/父级时不加条件",
          "tags:" not in scenes and "date:" not in scenes and "parentStudio:" not in scenes)

    ranged = queries.build_performer_scenes_query(None, "ALL", 20190101, 20191231)
    check("日期区间下推结束端（偏移一天 + 裸年份）",
          'date: { value: "2020", modifier: LESS_THAN }' in ranged)
    start_only = queries.build_performer_scenes_query(None, "ALL", 20190101, 0)
    check("只给起始端推 GREATER_THAN", 'modifier: GREATER_THAN' in start_only)
    parented = queries.build_performer_scenes_query(None, "ALL", 0, 0, SID_PARENT)
    check("父工作室（网络）下推 parentStudio", 'parentStudio: "%s"' % SID_PARENT in parented)
    check_eq("演员页排序白名单 人气已移除 → 回落日期",
             queries.normalize_performer_scene_sort("POPULARITY"), "date")
    check("演员页排序白名单不含 popularity", "popularity" not in queries.PERFORMER_SCENE_SORTS)
    check("搭档排序白名单不含 popularity", "popularity" not in queries.PAIRING_SORTS)
    check_eq("演员页排序白名单 未知回落日期", queries.normalize_performer_scene_sort("hot"), "date")
    check_eq("演员页排序白名单 默认", queries.normalize_performer_scene_sort("default"), "default")
    check_eq("演员页排序白名单 女演员年龄", queries.normalize_performer_scene_sort("age"), "age")
    check_eq("演员页排序白名单 提交数", queries.normalize_performer_scene_sort("submissions"), "submissions")
    check("本地排序集合 = age/submissions", set(queries.LOCAL_SCENE_SORTS) == {"age", "submissions"})
    check_eq("default 下推 UPDATED_AT", queries.PERFORMER_SCENE_SORTS["default"], "UPDATED_AT")
    check_eq("ANY 是 OR 的别名", queries.normalize_tag_modifier("ANY"), "OR")
    check_eq("标签组合枚举 ANY→INCLUDES", queries.TAG_MODIFIERS["OR"], "INCLUDES")

    tagged_all = queries.build_performer_scenes_query([TAG_1], "ALL")
    check("标签筛选进查询（交集）", 'tags: { value: ["%s"], modifier: INCLUDES_ALL }' % TAG_1 in tagged_all)
    tagged_or = queries.build_performer_scenes_query([TAG_2, TAG_1], "OR")
    check("标签筛选进查询（并集，id 排序稳定）",
          'tags: { value: ["%s","%s"], modifier: INCLUDES }'
          % tuple(sorted([TAG_1, TAG_2])) in tagged_or)
    check("标签筛选进查询（排除）",
          "EXCLUDES" in queries.build_performer_scenes_query([TAG_1], "EXCLUDE"))
    try:
        queries.build_performer_scenes_query([TAG_1], "BOGUS")
        check("非法标签组合 抛 ValueError", False)
    except ValueError:
        check("非法标签组合 抛 ValueError", True)

    pairings = queries.build_pairings_query()
    check("搭档查询用 performed_with", "performed_with: $id" in pairings)
    check("搭档查询排序走变量", "sort: $sort" in pairings)

    favorite = queries.build_favorite_performer_mutation()
    check("收藏 mutation 用 favoritePerformer", "favoritePerformer(id: $id, favorite: $favorite)" in favorite)
    check("收藏 mutation 带布尔变量", "$favorite: Boolean!" in favorite)

    shared = queries.build_shared_count_query()
    check("共同作品数用 INCLUDES_ALL", "INCLUDES_ALL" in shared)
    check("共同作品数只取 count", "count" in shared and "scenes {" not in shared)


# ---------------------------------------------------------------- 详情


async def test_detail():
    session = FakeSession()
    svc = FakeRuntime(session).performer()

    data = await svc.detail(PID)
    perf = data["performer"]
    check_eq("详情 base", data["siteUrl"], "https://stashdb.org")
    check_eq("姓名", perf["name"], "Riley Reid")
    check_eq("别名去空值", perf["aliases"], ["Riley"])
    check_eq("性别中文", perf["genderLabel"], "女")
    check_eq("性别图标", perf["genderIcon"], "♀️")
    check_eq("国籍中文", perf["countryName"], "美国")
    check_eq("族裔中文", perf["ethnicityLabel"], "白人")
    check_eq("发色中文", perf["hairColorLabel"], "深棕")
    check_eq("瞳色中文", perf["eyeColorLabel"], "绿色")
    check_eq("胸型中文", perf["breastLabel"], "天然")
    check_eq("职业生涯", perf["career"], "2010 年至今")
    check_eq("身高", perf["height"], "160 厘米")
    check_eq("三围", perf["measurements"], "32A-24-34")
    check_eq("纹身文案", perf["tattooText"], "Back of right shoulder，Spine：Kanji")
    check_eq("没有穿孔给空串", perf["piercingText"], "")
    check_eq("收藏态", perf["isFavorite"], True)
    check_eq("作品数", perf["sceneCount"], 1294)
    check_eq("逝世日期空串", perf["deathDate"], "")

    check_eq("工作室按作品数降序（且丢掉无 id 的）",
             [s["name"] for s in perf["studios"]], ["James Deen", "DanaDeArmond"])
    check_eq("工作室父级信息", perf["studios"][0]["parentName"], "Full Porn Network")
    check_eq("工作室缺父级给空串", perf["studios"][1]["parentName"], "")

    check_eq("外链去空值", len(perf["urls"]), 1)
    check_eq("外链域名去掉 www.", perf["urls"][0]["domain"], "wikipedia.org")
    check_eq("外链站点名", perf["urls"][0]["site"], "Wikipedia")
    check_eq("图片去无 id 的", [img["id"] for img in perf["images"]], ["img-1"])

    # 缓存：TTL 内不再打上游；refresh 强制重拉
    before = session.count("findPerformer")
    await svc.detail(PID)
    check_eq("详情 TTL 内命中缓存", session.count("findPerformer"), before)
    await svc.detail(PID, refresh=True)
    check_eq("refresh 跳过缓存", session.count("findPerformer"), before + 1)

    # 演员不存在
    empty = FakeSession()
    empty.performer = None
    try:
        await FakeRuntime(empty).performer().detail(PID)
        check("演员不存在要抛 not_found", False)
    except StashDBError as exc:
        check_eq("演员不存在错误码", exc.code, "not_found")

    # invalidate 后重新拉
    svc.invalidate()
    before = session.count("findPerformer")
    await svc.detail(PID)
    check_eq("invalidate 后重新拉详情", session.count("findPerformer"), before + 1)


# ---------------------------------------------------------------- 场景


async def test_scenes():
    session = FakeSession()
    svc = FakeRuntime(session).performer()
    # 预取归 test_full_cache 单独验证：这里关掉，保证首屏各用例仍按「回源」路径断言
    svc._schedule_prefetch = lambda *args, **kwargs: None

    data = await svc.scenes(PID)
    check_eq("场景默认每页 40", data["perPage"], 40)
    check_eq("场景默认第 1 页", data["page"], 1)
    check_eq("场景总数", data["count"], 1294)
    check_eq("场景原样返回条目", [s["id"] for s in data["scenes"]], ["scene-1", "scene-2"])
    last = session.calls[-1]["variables"]
    check_eq("无工作室筛选时传 null", last["studios"], None)
    check_eq("场景查询带演员 id", last["id"], PID)
    check_eq("默认排序枚举 DATE", last["sort"], "DATE")
    check_eq("默认方向 DESC", last["dir"], "DESC")

    # 页/每页归一 + 工作室筛选
    data = await svc.scenes(PID, page=0, per_page=999, studios=[STUDIO_1, STUDIO_1, " "])
    check_eq("页码下限 1", data["page"], 1)
    check_eq("每页上限 100", data["perPage"], 100)
    check_eq("工作室去重去空", data["studios"], [STUDIO_1])
    check_eq("工作室筛选进查询", session.calls[-1]["variables"]["studios"], [STUDIO_1])

    # 缓存键含工作室与分页
    before = session.count("PerformerScenes")
    await svc.scenes(PID, page=0, per_page=999, studios=[STUDIO_1])
    check_eq("同参数命中场景缓存", session.count("PerformerScenes"), before)
    await svc.scenes(PID, page=2, per_page=40, studios=[STUDIO_1])
    check_eq("换页不命中缓存", session.count("PerformerScenes"), before + 1)
    await svc.scenes(PID, page=2, per_page=40, studios=[STUDIO_2, STUDIO_1])
    check_eq("换工作室不命中缓存", session.count("PerformerScenes"), before + 2)
    check_eq("多工作室排序稳定", session.calls[-1]["variables"]["studios"], [STUDIO_1, STUDIO_2])

    # 标签筛选：下推查询 + 回显 + 缓存键含标签/组合方式
    data = await svc.scenes(PID, tags=[TAG_1, TAG_1, " "], tag_modifier="ALL")
    check_eq("标签去重去空", data["tags"], [TAG_1])
    check_eq("标签组合方式回显", data["tagModifier"], "ALL")
    check("标签条件下推查询", 'tags: { value: ["%s"], modifier: INCLUDES_ALL }' % TAG_1
          in session.calls[-1]["query"])
    before_tags = session.count("PerformerScenes")
    await svc.scenes(PID, tags=[TAG_1], tag_modifier="ALL")
    check_eq("同标签同组合命中缓存", session.count("PerformerScenes"), before_tags)
    await svc.scenes(PID, tags=[TAG_1], tag_modifier="OR")
    check_eq("换组合方式不命中缓存", session.count("PerformerScenes"), before_tags + 1)
    await svc.scenes(PID, tags=[TAG_2], tag_modifier="OR")
    check_eq("换标签不命中缓存", session.count("PerformerScenes"), before_tags + 2)
    data = await svc.scenes(PID)
    check_eq("无标签时回显空串", (data["tags"], data["tagModifier"]), ([], ""))
    try:
        await svc.scenes(PID, tags=[TAG_1], tag_modifier="BOGUS")
        check("服务层挡非法组合方式", False)
    except ValueError:
        check("服务层挡非法组合方式", True)

    # 排序 / 方向：下推变量 + 进缓存 key（人气已移除，这里验发行日期）
    session.calls.clear()
    data = await svc.scenes(PID, sort="date", direction="ASC")
    variables = [c["variables"] for c in session.calls if "PerformerScenes" in c["query"]][-1]
    check_eq("排序下推枚举", variables["sort"], "DATE")
    check_eq("方向下推枚举", variables["dir"], "ASC")
    check_eq("排序键回显", (data["sort"], data["direction"]), ("date", "ASC"))
    before_sort = session.count("PerformerScenes")
    await svc.scenes(PID, sort="date", direction="ASC")
    check_eq("同排序同方向命中缓存", session.count("PerformerScenes"), before_sort)
    await svc.scenes(PID, sort="date", direction="DESC")
    check_eq("换方向不命中缓存", session.count("PerformerScenes"), before_sort + 1)
    data = await svc.scenes(PID, sort="../../etc", direction="???")
    check_eq("非法排序回落日期", (data["sort"], data["direction"]), ("date", "DESC"))
    data = await svc.scenes(PID, sort="popularity")
    check_eq("「人气」已移除 → 回落发行日期", data["sort"], "date")

    # 日期区间：两端都下推时按两次 count 求交集，排序强制日期、末页截断
    session.calls.clear()
    # 取页时上游仍回 40 条（服务层只按交集条数截断），全集 1294 不能跟着改
    session.scenes = {"count": 1294, "scenes": [{"id": "s-%02d" % i} for i in range(40)]}
    data = await svc.scenes(PID, page=1, per_page=40, date_from=20190101, date_to=20191231)
    check_eq("区间条数 = A + B - 全集", data["count"], 71)
    check_eq("区间排序强制日期", data["sort"], "date")
    check_eq("区间首页 40 条", len(data["scenes"]), 40)
    count_queries = [c for c in session.calls if "PerformerScenes" in c["query"]]
    check_eq("区间先做 3 次 count 再取页", len(count_queries), 4)
    check("区间 count 查询 per=1", all(c["variables"]["per"] == 1 for c in count_queries[:3]))
    before_range = session.count("PerformerScenes")
    await svc.scenes(PID, page=1, per_page=40, date_from=20190101, date_to=20191231)
    check_eq("同区间命中缓存", session.count("PerformerScenes"), before_range)
    data = await svc.scenes(PID, page=2, per_page=40, date_from=20190101, date_to=20191231)
    check_eq("区间末页按交集截断", len(data["scenes"]), 31)
    data = await svc.scenes(PID, page=3, per_page=40, date_from=20190101, date_to=20191231)
    check_eq("超出区间页给空列表", data["scenes"], [])

    # 本地排序（女演员年龄 / 提交数 / 默认 updated）：拉全量后排，顺序与浏览页同口径
    session.calls.clear()
    session.scenes = {"count": 3, "scenes": [
        {"id": "s1", "date": "2020-05-01", "updated": "2024-01-01T00:00:00Z",
         "performers": [{"performer": {"gender": "FEMALE", "birth_date": "1995-05-01"}}],
         "fingerprints": [{"submissions": 10}]},
        {"id": "s2", "date": "2018-01-01", "updated": "2025-01-01T00:00:00Z",
         "performers": [{"performer": {"gender": "TRANSGENDER_FEMALE", "birth_date": "2000-01-01"}}],
         "fingerprints": [{"submissions": 3}]},
        {"id": "s3", "date": "2019", "updated": "2023-01-01T00:00:00Z",
         "performers": [], "fingerprints": []},
    ]}
    data = await svc.scenes(PID, sort="age")
    check_eq("年龄升序（跨性别女也算女）、无年龄末尾",
             [s["id"] for s in data["scenes"]], ["s2", "s1", "s3"])
    check_eq("年龄排序也比较不回显 date", data["sort"], "age")
    data = await svc.scenes(PID, sort="age", direction="DESC")
    check_eq("年龄排序 DESC 反转（最年长在前，无年龄仍末尾）",
             [s["id"] for s in data["scenes"]], ["s1", "s2", "s3"])
    data = await svc.scenes(PID, sort="submissions")
    check_eq("提交数降序", [s["id"] for s in data["scenes"]], ["s1", "s2", "s3"])
    data = await svc.scenes(PID, sort="submissions", direction="ASC")
    check_eq("提交数 ASC（最少在前）", [s["id"] for s in data["scenes"]], ["s3", "s2", "s1"])
    # 默认（UPDATED_AT）：手上没有全量时首屏下推上游；全量到手后改走本地 updated 排序
    session.calls.clear()
    svc._all.clear()
    svc._scenes.clear()
    data = await svc.scenes(PID, sort="default")
    check_eq("默认排序首屏下推 UPDATED_AT",
             [c["variables"] for c in session.calls if "PerformerScenes" in c["query"]][-1]["sort"],
             "UPDATED_AT")
    await svc._all_scenes(PID, [], [], "", "")          # 等价于后台预取完成
    data = await svc.scenes(PID, sort="default", direction="ASC")
    check_eq("默认 + 全量在手：本地按 updated 升序",
             [s["id"] for s in data["scenes"]], ["s3", "s1", "s2"])
    data = await svc.scenes(PID, sort="default", date_from=20000101, date_to=20301231)
    check_eq("默认 + 区间：按 updated 倒序", [s["id"] for s in data["scenes"]], ["s2", "s1", "s3"])
    data = await svc.scenes(PID, sort="default", direction="ASC", date_from=20000101, date_to=20301231)
    check_eq("默认 + 区间：可切升序", [s["id"] for s in data["scenes"]], ["s3", "s1", "s2"])
    data = await svc.scenes(PID, sort="age", date_from=20190101, date_to=20201231)
    check_eq("本地排序 + 日期区间（区间内 2 部）",
             ([s["id"] for s in data["scenes"]], data["count"]), (["s1", "s3"], 2))
    check_eq("本地排序不标记截断", data["truncated"], False)
    before_local = session.count("PerformerScenes")
    await svc.scenes(PID, sort="age", date_from=20190101, date_to=20201231)
    check_eq("本地排序结果命中缓存", session.count("PerformerScenes"), before_local)

    # 父工作室（整个网络）下推 + 起止颠倒按区间处理
    session.calls.clear()
    data = await svc.scenes(PID, parent=SID_PARENT)
    check("父工作室进查询", 'parentStudio: "%s"' % SID_PARENT in session.calls[-1]["query"])
    check_eq("父工作室回显", data["parent"], SID_PARENT)
    session.calls.clear()
    svc._all.clear()
    svc._scenes.clear()
    await svc.scenes(PID, date_from=20200101, date_to=20190101)
    bound_queries = [c["query"] for c in session.calls if "PerformerScenes" in c["query"]]
    check("起止颠倒按区间处理（两次单端 count 都带 date）",
          sum(1 for q in bound_queries if "date:" in q) >= 2)

    empty = FakeSession()
    empty.scenes = {"count": 0, "scenes": []}
    data = await FakeRuntime(empty).performer().scenes(PID)
    check_eq("0 条不崩（空数组）", data["scenes"], [])
    check_eq("0 条计数为 0", data["count"], 0)


# ---------------------------------------------------------------- 一份数据排所有排序


FULL_SCENES = [
    {"id": "f3", "date": "2019-03-01", "updated": "2024-03-01T00:00:00Z",
     "performers": [{"performer": {"gender": "FEMALE", "birth_date": "1990-03-01"}}],
     "fingerprints": [{"submissions": 5}, {"submissions": 7}]},
    {"id": "f1", "date": "2021-01-01", "updated": "2025-01-01T00:00:00Z",
     "performers": [{"performer": {"gender": "FEMALE", "birth_date": "2001-06-01"}}],
     "fingerprints": [{"submissions": 1}]},
    {"id": "f2", "date": "2021-01-01", "updated": "2023-05-01T00:00:00Z",
     "performers": [{"performer": {"gender": "MALE", "birth_date": "1980-01-01"}}],
     "fingerprints": []},
    {"id": "f4", "date": "", "updated": "", "performers": [], "fingerprints": []},
]


async def test_full_data():
    """四种排序都由同一份全量数据算出（人气已移除，不再有「必须回源」的排序）。"""
    svc = FakeRuntime(FakeSession()).performer()
    bag = {"scenes": FULL_SCENES, "total": len(FULL_SCENES), "truncated": False}

    def cut(sort_key, direction="DESC", dir_given=True, date_from=0, date_to=0):
        page = svc._page_from_full(bag, 1, 40, [], [], "", "", sort_key,
                                   direction, dir_given, date_from, date_to)
        return [scene["id"] for scene in page["scenes"]], page

    ids, page = cut("date")
    check_eq("发行日期 DESC（同日期按 id 稳定、无日期末尾）", ids, ["f1", "f2", "f3", "f4"])
    check_eq("发行日期排序回显", (page["sort"], page["direction"]), ("date", "DESC"))
    check_eq("发行日期 ASC（无日期仍末尾）", cut("date", "ASC")[0], ["f3", "f1", "f2", "f4"])

    check_eq("默认 = updated 倒序", cut("default")[0], ["f1", "f3", "f2", "f4"])
    check_eq("默认 = updated 升序（无 updated 仍末尾）", cut("default", "ASC")[0],
             ["f2", "f3", "f1", "f4"])

    check_eq("年龄 默认方向 = 最年轻在前，无年龄末尾",
             cut("age", "ASC", dir_given=False)[0], ["f1", "f3", "f2", "f4"])
    check_eq("年龄 显式 DESC = 最年长在前", cut("age", "DESC")[0], ["f3", "f1", "f2", "f4"])

    check_eq("提交数 DESC（合计多值指纹）", cut("submissions")[0], ["f3", "f1", "f2", "f4"])
    check_eq("提交数 ASC（同 0 按 id 稳定）", cut("submissions", "ASC")[0],
             ["f2", "f4", "f1", "f3"])

    ids, page = cut("date", date_from=20200101, date_to=20211231)
    check_eq("本地按日期区间过滤", (ids, page["count"]), (["f1", "f2"], 2))

    # 全量在手 → 所有排序都不再回源
    session = FakeSession()
    session.scenes = {"count": len(FULL_SCENES), "scenes": FULL_SCENES}
    svc = FakeRuntime(session).performer()
    svc._schedule_prefetch = lambda *args, **kwargs: None
    svc._all.put(svc._all_key(PID, [], [], "", ""),
                 {"scenes": FULL_SCENES, "total": 4, "truncated": False})
    session.calls.clear()
    for sort_key in ("default", "date", "age", "submissions"):
        await svc.scenes(PID, sort=sort_key)
    check_eq("全量在手：四种排序全部本地、零回源", session.count("PerformerScenes"), 0)


async def test_local_filter():
    """本地库筛选（docs/90 §20.2）：先在全量上筛，再排序分页——与浏览页 window.apply_view 同口径。"""
    svc = FakeRuntime(FakeSession()).performer()
    bag = {"scenes": FULL_SCENES, "total": len(FULL_SCENES), "truncated": False}

    def cut(mode, ids):
        page = svc._page_from_full(bag, 1, 40, [], [], "", "", "date", "DESC", True, 0, 0,
                                   mode, ids)
        return [scene["id"] for scene in page["scenes"]], page

    check_eq("本地库 only 只留在库的", cut("only", {"f1", "f3"})[0], ["f1", "f3"])
    check_eq("本地库 hide 去掉在库的", cut("hide", {"f1"})[0], ["f2", "f3", "f4"])
    check_eq("本地库筛选回显", cut("only", {"f1"})[1]["localFilter"], "only")
    check_eq("索引不可用（None）时不筛", len(cut("hide", None)[0]), 4)
    check_eq("索引为空集时 only 命中 0 条", cut("only", set())[0], [])
    check_eq("索引为空集时 hide 保留全部", len(cut("hide", set())[0]), 4)

    # 走 scenes()：索引只认 f2 → 「只看已在库」只剩 1 部，且条数是筛后的真值（不是 page 内的）
    class FakeIndex:
        def __init__(self, ids):
            self.ids = ids

        async def ensure_fresh(self):
            return None

        def resolve(self, scene_id):
            return {"sceneId": "9"} if scene_id in self.ids else None

    settings = SimpleNamespace(
        config_dir=_FAKE_CONFIG_DIR,
        get=lambda key, default=None: {"STASHDB_PERFORMER_FULL_TTL_HOURS": 0,
                                       "STASHDB_LOCAL_MATCH": True}.get(key, default))
    session = FakeSession()
    session.scenes = {"count": len(FULL_SCENES), "scenes": FULL_SCENES}
    runtime = FakeRuntime(session, settings)
    runtime._local = FakeIndex({"f2"})
    svc = runtime.performer()
    svc._schedule_prefetch = lambda *args, **kwargs: None

    page = await svc.scenes(PID, sort="date", local_filter="only")
    check_eq("scenes(only) 命中在库那部", ([s["id"] for s in page["scenes"]], page["count"]),
             (["f2"], 1))
    check_eq("scenes 回显 localFilter", page["localFilter"], "only")

    # 设置里关掉「本地库比对」→ 不筛（返回 None 的降级路径），不能悄悄变成只显示在库
    off = SimpleNamespace(config_dir=_FAKE_CONFIG_DIR,
                          get=lambda key, default=None: 0 if key == "STASHDB_PERFORMER_FULL_TTL_HOURS"
                          else default)
    runtime_off = FakeRuntime(FakeSession(), off)
    runtime_off.session.scenes = {"count": len(FULL_SCENES), "scenes": FULL_SCENES}
    runtime_off._local = FakeIndex({"f2"})
    svc_off = runtime_off.performer()
    svc_off._schedule_prefetch = lambda *args, **kwargs: None
    page = await svc_off.scenes(PID, sort="date", local_filter="only")
    check_eq("未开启本地库比对时不过滤", page["count"], len(FULL_SCENES))


async def test_full_disk():
    """全量落盘：重启后从盘命中，一份数据继续管所有排序。"""
    config_dir = tempfile.mkdtemp(prefix="stashdb-permfull-")
    settings = SimpleNamespace(config_dir=config_dir,
                               get=lambda key, default=None: {
                                   "STASHDB_PERFORMER_FULL_TTL_HOURS": 24}.get(key, default))
    session = FakeSession()
    session.scenes = {"count": len(FULL_SCENES), "scenes": FULL_SCENES}
    svc = FakeRuntime(session, settings).performer()
    svc._schedule_prefetch = lambda *args, **kwargs: None
    await svc._all_scenes(PID, [], [], "", "")
    files = list((Path(config_dir) / "stashdb" / "cache" / "performer-full").glob("*.json"))
    check_eq("全量落盘 1 份", len(files), 1)
    check("落盘键写进文件", json.loads(files[0].read_text())["key"].startswith(PID))

    # 模拟重启：新 service 只有盘、上游被禁
    dead = FakeSession()
    dead.scenes = {"count": 0, "scenes": []}
    fresh = FakeRuntime(dead, settings).performer()
    fresh._schedule_prefetch = lambda *args, **kwargs: None
    data = await fresh.scenes(PID, sort="age")
    check_eq("重启后本地排序仍可用（零回源）", dead.count("PerformerScenes"), 0)
    check_eq("重启后全量条数来自落盘", data["count"], len(FULL_SCENES))
    lookup = await fresh._full_lookup(PID, [], [], "", "")
    check("落盘命中后填入内存", lookup is not None and len(lookup["scenes"]) == len(FULL_SCENES))

    # TTL=0 = 不落盘
    config_zero = tempfile.mkdtemp(prefix="stashdb-noperm-")
    zero = SimpleNamespace(config_dir=config_zero,
                           get=lambda key, default=None: {
                               "STASHDB_PERFORMER_FULL_TTL_HOURS": 0}.get(key, default))
    zero_session = FakeSession()
    zero_session.scenes = {"count": 2, "scenes": FULL_SCENES[:2]}
    await FakeRuntime(zero_session, zero).performer()._all_scenes(PID, [], [], "", "")
    check("TTL=0 不落盘",
          not (Path(config_zero) / "stashdb" / "cache" / "performer-full").exists())


async def test_prefetch():
    """首屏回源时排一次后台预取；同条件不重复排队，完成后清账。"""
    session = FakeSession()
    session.scenes = {"count": 2, "scenes": FULL_SCENES[:2]}
    svc = FakeRuntime(session).performer()
    svc._schedule_prefetch(PID, [], [], "", "")
    key = svc._all_key(PID, [], [], "", "")
    svc._schedule_prefetch(PID, [], [], "", "")
    check_eq("同条件只排一个预取任务", len(svc._prefetch_tasks), 1)
    await asyncio.gather(*list(svc._prefetch_tasks.values()))
    check("预取完成后全量在内存", svc._all.get(key) is not None)
    check_eq("预取任务完成后清账", len(svc._prefetch_tasks), 0)

    # 点「年龄」时若同一份全量正在预取：等它，而不是把同一批页再抓一遍
    svc2 = FakeRuntime(session).performer()
    key2 = svc2._all_key(PID, [], [], "", "")
    check("没有预取任务时 _await_prefetch 返回 None", await svc2._await_prefetch(key2) is None)
    session.calls.clear()
    svc2._schedule_prefetch(PID, [], [], "", "")
    bag = await svc2._await_prefetch(key2)
    check("等到预取落地", bag is not None and len(bag["scenes"]) == 2)
    check_eq("等待期间只抓了一遍", session.count("PerformerScenes"), 1)


# ---------------------------------------------------------------- 场景搭档


async def test_pairings():
    session = FakeSession()
    svc = FakeRuntime(session).performer()

    data = await svc.pairings(PID)
    check_eq("搭档默认排序", data["sort"], "scene_count")
    check_eq("搭档默认方向", data["direction"], "DESC")
    check_eq("搭档总数", data["count"], 753)
    rows = data["performers"]
    check_eq("搭档条数", len(rows), 2)
    check_eq("共同作品数逐行填入",
             [(r["name"], r["sharedCount"]) for r in rows], [("Mick Blue", 27), ("Mike Adriano", 20)])
    check_eq("搭档性别图标", rows[0]["genderIcon"], "♂️")
    check_eq("搭档收藏态", rows[1]["isFavorite"], True)
    check_eq("搭档作品数", rows[0]["sceneCount"], 4091)
    check_eq("搭档头像", rows[0]["images"], [{"id": "pimg-1"}])

    variables = [c["variables"] for c in session.calls if "PerformerPairings" in c["query"]][0]
    check_eq("搭档查询排序枚举", variables["sort"], "SCENE_COUNT")
    check_eq("搭档查询方向枚举", variables["dir"], "DESC")
    check_eq("搭档查询 names 为 None", variables["names"], None)
    check_eq("搭档查询 gender 为 None", variables["gender"], None)

    # 缓存：整页与共同作品数都不再打上游
    shared_before = session.count("SharedScenes")
    pairings_before = session.count("PerformerPairings")
    await svc.pairings(PID)
    check_eq("搭档页 TTL 内命中缓存", session.count("PerformerPairings"), pairings_before)
    check_eq("共同作品数 TTL 内命中缓存", session.count("SharedScenes"), shared_before)

    # 换排序：重新取列表，但共同作品数复用
    session.calls.clear()
    await svc.pairings(PID, sort="NAME", direction="ASC", q="  Mick  ", gender="male")
    variables = [c["variables"] for c in session.calls if "PerformerPairings" in c["query"]][0]
    check_eq("排序键归一为枚举", variables["sort"], "NAME")
    check_eq("方向归一", variables["dir"], "ASC")
    check_eq("名字筛选去空白", variables["names"], "Mick")
    check_eq("性别筛选用大写枚举", variables["gender"], "MALE")
    check_eq("换排序不重复算共同作品数", session.count("SharedScenes"), 0)

    # 共同作品数失败：整页仍可用，字段给 None
    failing = FakeSession()
    failing.shared_fail = True
    data = await FakeRuntime(failing).performer().pairings(PID)
    check_eq("共同作品数失败不影响列表", len(data["performers"]), 2)
    check_eq("失败时共同作品数给 None",
             [r["sharedCount"] for r in data["performers"]], [None, None])

    # 非法排序/性别回落
    session.calls.clear()
    await svc.pairings(PID, sort="'; drop table", gender="ALIEN", page=-5, per_page=0)
    variables = [c["variables"] for c in session.calls if "PerformerPairings" in c["query"]][0]
    check_eq("非法排序回落默认", variables["sort"], "SCENE_COUNT")
    check_eq("非法性别不筛选", variables["gender"], None)
    check_eq("页码下限 1（负值）", variables["page"], 1)
    check_eq("每页下限 1", variables["per"], 1)


# ---------------------------------------------------------------- 端点


def make_request(runtime, path_params=None, query=""):
    app = SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(get=lambda key: False), stashdb=runtime))
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET",
        "path": "/admin/api/stashdb/performer", "raw_path": b"/admin/api/stashdb/performer",
        "query_string": query.encode(), "headers": [], "app": app, "root_path": "",
        "scheme": "http", "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 1),
        "path_params": path_params or {},
    }
    return Request(scope)


async def test_api():
    session = FakeSession()
    runtime = FakeRuntime(session)

    resp = await api_performer.performer_detail(make_request(runtime, {"pid": "not-a-uuid"}))
    check_eq("非法演员 id 回 400", getattr(resp, "status_code", None), 400)
    check_eq("非法演员 id 错误码", json.loads(resp.body)["error"], "bad_request")

    resp = await api_performer.performer_detail(make_request(runtime, {"pid": PID}))
    check_eq("详情端点直接回载荷", resp["performer"]["name"], "Riley Reid")

    resp = await api_performer.performer_detail(make_request(
        runtime, {"pid": PID}, query="refresh=1"))
    check_eq("refresh=1 跳过缓存", session.count("findPerformer"), 2)

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="studios=bad-id"))
    check_eq("非法工作室 id 回 400", getattr(resp, "status_code", None), 400)

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="page=2&per_page=60&studios=" + STUDIO_1))
    check_eq("场景端点转发分页", (resp["page"], resp["perPage"]), (2, 60))
    check_eq("场景端点转发工作室", resp["studios"], [STUDIO_1])

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="tags=%s,%s&tagmod=or" % (TAG_1, TAG_2)))
    check_eq("场景端点转发标签", resp["tags"], sorted([TAG_1, TAG_2]))
    check_eq("场景端点组合方式大写", resp["tagModifier"], "OR")

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="tags=not-a-uuid"))
    check_eq("非法标签 id 回 400", getattr(resp, "status_code", None), 400)

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="tags=%s&tagmod=BOGUS" % TAG_1))
    check_eq("非法组合方式回 400", getattr(resp, "status_code", None), 400)

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="tagmod=EXCLUDE"))
    check_eq("排除但没给标签回 400", getattr(resp, "status_code", None), 400)

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="tag_group=" + ("a" * 60)))
    check_eq("tag_group 超长/非法回 400", getattr(resp, "status_code", None), 400)
    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="tag_group=anal"))
    check_eq("tag_group 合法 key 放行（无该组时忽略条件）", resp.get("tags"), [])

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="tags=%s&tagmod=ANY" % TAG_1))
    check_eq("ANY 别名按「任一」处理", resp["tagModifier"], "OR")

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="sort=date&dir=asc&parent=" + SID_PARENT))
    check_eq("场景端点转发排序/方向/父工作室",
             (resp["sort"], resp["direction"], resp["parent"]), ("date", "ASC", SID_PARENT))

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="date_from=20190101&date_to=20191231"))
    check_eq("场景端点转发日期区间（条数按交集）", (resp["count"], resp["sort"]),
             (71, "date"))

    resp = await api_performer.performer_scenes(make_request(
        runtime, {"pid": PID}, query="parent=not-a-uuid"))
    check_eq("非法父工作室回 400", getattr(resp, "status_code", None), 400)

    resp = await api_performer.performer_pairings(make_request(
        runtime, {"pid": PID}, query="sort=name&dir=asc&gender=female&q=ri"))
    check_eq("搭档端点转发排序", (resp["sort"], resp["direction"]), ("name", "ASC"))
    check_eq("搭档端点转发性别", resp["gender"], "FEMALE")

    # 演员不存在 → 404 not_found
    empty = FakeSession()
    empty.performer = None
    resp = await api_performer.performer_detail(make_request(FakeRuntime(empty), {"pid": PID}))
    check_eq("不存在回 404", getattr(resp, "status_code", None), 404)
    check_eq("不存在错误码", json.loads(resp.body)["error"], "not_found")

    # 收藏：服务层写上游 + 同步改详情缓存
    await runtime.performer().detail(PID)
    result = await runtime.performer().set_favorite(PID, False)
    check_eq("收藏返回新状态", result, {"id": PID, "isFavorite": False})
    calls = getattr(session, "favorite_calls", [])
    check_eq("收藏变量 id", calls[-1].get("id"), PID)
    check_eq("收藏变量 favorite", calls[-1].get("favorite"), False)
    cached = await runtime.performer().detail(PID)
    check_eq("详情缓存跟着改", cached["performer"]["isFavorite"], False)

    # 收藏端点：非法 UUID / 非布尔 / 正常
    resp = await api_performer.performer_favorite(make_request(runtime, {"pid": "nope"}))
    check_eq("收藏非法 id 回 400", getattr(resp, "status_code", None), 400)
    req = make_request(runtime, {"pid": PID})
    req._body = b'{"favorite": "yes"}'
    resp = await api_performer.performer_favorite(req)
    check_eq("收藏非布尔回 400", getattr(resp, "status_code", None), 400)
    req = make_request(runtime, {"pid": PID})
    req._body = b'{"favorite": true}'
    resp = await api_performer.performer_favorite(req)
    check_eq("收藏端点回 ok", resp.get("ok"), True)
    check_eq("收藏端点回状态", resp.get("isFavorite"), True)

    paths = {getattr(route, "path", "") for route in performer_router.routes}
    check("四个端点都已注册",
          {"/performer/{pid}", "/performer/{pid}/scenes", "/performer/{pid}/favorite",
           "/performer/{pid}/pairings"} <= paths, str(paths))


# ---------------------------------------------------------------- 工作室（docs/90 §14）


def test_studio_queries():
    from stashtool.stashdb import studio as studio_mod
    check_eq("子工作室排序 白名单", studio_mod.normalize_studio_sort("UPDATED_AT"), "updated_at")
    check_eq("子工作室排序 未知回落 name", studio_mod.normalize_studio_sort("scene_count"), "name")
    check_eq("场景范围 self", studio_mod.normalize_scope("SELF"), "self")
    check_eq("场景范围 其它一律 all", studio_mod.normalize_scope("bogus"), "all")

    detail = queries.build_studio_detail_query()
    check("工作室详情含子工作室计数", "sub_studios(input: { per_page: 1 }) { count }" in detail)
    check("工作室详情含演员计数", "performers(input: { per_page: 1 }) { count }" in detail)
    check("工作室详情不含 scene_count（上游没有）", "scene_count" not in detail)

    all_q = queries.build_studio_scenes_query("all")
    self_q = queries.build_studio_scenes_query("self")
    check("all 用 parentStudio 变量", "parentStudio: $parent" in all_q and "$parent: String!" in all_q)
    check("all 不声明未使用的 $id", "$id" not in all_q)
    check("self 用 studios INCLUDES", "studios: { value: [$id], modifier: INCLUDES }" in self_q)
    check("self 不声明未使用的 $parent", "$parent" not in self_q)
    check("场景查询复用 SCENE_FIELDS", "fingerprints" in all_q and "performers {" in all_q)

    perf_q = queries.build_studio_performers_query()
    check("工作室演员用 studio_id", "studio_id: $id" in perf_q)

    sub_q = queries.build_sub_studios_query()
    check("子工作室走 sub_studios(input:)", "sub_studios(input: {" in sub_q)
    check("子工作室排序走变量", "sort: $sort" in sub_q)


async def test_studio_service():
    session = FakeSession()
    svc = FakeRuntime(session)
    # FakeRuntime 只有 performer()；这里直接构造 StudioService
    from stashtool.stashdb.studio import StudioService
    service = StudioService(svc)

    data = await service.detail(SID_PARENT)
    st = data["studio"]
    check_eq("工作室名", st["name"], "Vixen Media Group")
    check_eq("父工作室为 None", st["parent"], None)
    check_eq("含子店作品数", st["sceneCount"], 4652)
    check_eq("自身作品数（有子店时单独查）", st["ownSceneCount"], 0)
    check_eq("子工作室数", st["subStudioCount"], 12)
    check_eq("演员数", st["performerCount"], 0)
    check_eq("homeUrl 取 site=Home 的那条", st["homeUrl"]["url"], "https://www.vixengroup.com")
    check_eq("homeUrl 域名去 www.", st["homeUrl"]["domain"], "vixengroup.com")
    check_eq("外链条数", len(st["urls"]), 2)
    check_eq("logo 尺寸未知也能原样带回", st["images"], [{"id": "simg-1", "width": -1, "height": -1}])

    # 有子店：两次 count（all + self）
    counts = [c["variables"] for c in session.calls if "StudioScenes" in c["query"]]
    check_eq("父工作室查了两次 count", len(counts), 2)

    # 无子店：省掉 self count，own == all
    session2 = FakeSession()
    session2.studio = RAW_STUDIO_CHILD
    service2 = StudioService(FakeRuntime(session2))
    data = await service2.detail(SID_CHILD)
    st = data["studio"]
    check_eq("子店 含子店作品数", st["sceneCount"], 833)
    check_eq("无子店时 ownSceneCount 复用 all", st["ownSceneCount"], 833)
    check_eq("父工作室信息", st["parent"], {"id": SID_PARENT, "name": "Vixen Media Group"})
    counts = [c for c in session2.calls if "StudioScenes" in c["query"]]
    check_eq("无子店只查一次 count", len(counts), 1)

    # 缓存 + refresh
    before = session2.count("StudioDetail")
    await service2.detail(SID_CHILD)
    check_eq("工作室详情 TTL 内命中缓存", session2.count("StudioDetail"), before)
    await service2.detail(SID_CHILD, refresh=True)
    check_eq("refresh 跳过详情缓存", session2.count("StudioDetail"), before + 1)

    # 不存在
    empty = FakeSession()
    empty.studio = None
    try:
        await StudioService(FakeRuntime(empty)).detail(SID_PARENT)
        check("工作室不存在要抛 not_found", False)
    except StashDBError as exc:
        check_eq("工作室不存在错误码", exc.code, "not_found")

    # 场景：scope 与变量
    session3 = FakeSession()
    service3 = StudioService(FakeRuntime(session3))
    data = await service3.scenes(SID_PARENT)
    check_eq("场景默认 scope=all", data["scope"], "all")
    check_eq("场景默认每页 40", data["perPage"], 40)
    variables = [c["variables"] for c in session3.calls if "StudioScenes" in c["query"]][-1]
    check_eq("all 传 parent 变量", variables.get("parent"), SID_PARENT)
    check_eq("all 不传 id 变量", variables.get("id"), None)

    data = await service3.scenes(SID_PARENT, scope="self", page=2, per_page=10)
    check_eq("self scope", data["scope"], "self")
    variables = [c["variables"] for c in session3.calls if "StudioScenes" in c["query"]][-1]
    check_eq("self 传 id 变量", variables.get("id"), SID_PARENT)

    before = session3.count("StudioScenes")
    await service3.scenes(SID_PARENT, scope="self", page=2, per_page=10)
    check_eq("场景缓存命中（scope 参与 key）", session3.count("StudioScenes"), before)
    await service3.scenes(SID_PARENT, scope="all", page=2, per_page=10)
    check_eq("换 scope 不命中缓存", session3.count("StudioScenes"), before + 1)

    # 演员
    data = await service3.performers(SID_CHILD, gender="female", sort="NAME", direction="asc")
    check_eq("工作室演员总数", data["count"], 521)
    row = data["performers"][0]
    check_eq("演员性别中文", row["genderLabel"], "女")
    check_eq("演员国籍中文", row["countryName"], "美国")
    check_eq("演员胸型中文", row["breastLabel"], "假体")
    check_eq("演员作品数", row["sceneCount"], 733)
    variables = [c["variables"] for c in session3.calls if "StudioPerformers" in c["query"]][-1]
    check_eq("演员查询 studio_id", variables["id"], SID_CHILD)
    check_eq("演员查询性别枚举", variables["gender"], "FEMALE")
    check_eq("演员查询排序枚举", variables["sort"], "NAME")
    check_eq("演员查询方向", variables["dir"], "ASC")

    # 子工作室
    data = await service3.substudios(SID_PARENT, q="  black  ")
    check_eq("子工作室总数", data["count"], 12)
    check_eq("子工作室首条", data["studios"][0]["name"], "Blacked")
    check_eq("子工作室默认排序 name", data["sort"], "name")
    check_eq("子工作室默认方向 ASC", data["direction"], "ASC")
    variables = [c["variables"] for c in session3.calls if "SubStudios" in c["query"]][-1]
    check_eq("子工作室名字筛选去空白", variables["names"], "black")
    check_eq("子工作室查询 id", variables["id"], SID_PARENT)

    service3.invalidate()
    before = session3.count("StudioDetail")
    await service3.detail(SID_PARENT)
    check_eq("invalidate 后重新拉详情", session3.count("StudioDetail"), before + 1)


async def test_studio_api():
    from stashtool.stashdb import api_studio
    session = FakeSession()
    runtime = FakeRuntime(session)

    class StudioRuntime(FakeRuntime):
        def __init__(self, sess):
            super().__init__(sess)
            from stashtool.stashdb.studio import StudioService
            self._studio_service = StudioService(self)

        def studio(self):
            return self._studio_service

    rt = StudioRuntime(session)

    resp = await api_studio.studio_detail(make_request(rt, {"sid": "nope"}))
    check_eq("非法工作室 id 回 400", getattr(resp, "status_code", None), 400)

    resp = await api_studio.studio_detail(make_request(rt, {"sid": SID_PARENT}))
    check_eq("工作室详情端点回载荷", resp["studio"]["name"], "Vixen Media Group")

    resp = await api_studio.studio_scenes(make_request(
        rt, {"sid": SID_PARENT}, query="scope=self&page=3&per_page=60"))
    check_eq("工作室场景端点转发", (resp["scope"], resp["page"], resp["perPage"]), ("self", 3, 60))

    resp = await api_studio.studio_performers(make_request(
        rt, {"sid": SID_CHILD}, query="sort=name&dir=asc&gender=female"))
    check_eq("工作室演员端点转发", (resp["sort"], resp["direction"], resp["gender"]),
             ("name", "ASC", "FEMALE"))

    resp = await api_studio.studio_substudios(make_request(
        rt, {"sid": SID_PARENT}, query="q=black&sort=updated_at&dir=desc"))
    check_eq("子工作室端点转发", (resp["sort"], resp["direction"], resp["query"]),
             ("updated_at", "DESC", "black"))

    empty = FakeSession()
    empty.studio = None
    rt_empty = StudioRuntime(empty)
    resp = await api_studio.studio_detail(make_request(rt_empty, {"sid": SID_PARENT}))
    check_eq("工作室不存在回 404", getattr(resp, "status_code", None), 404)
    check_eq("工作室不存在错误码", json.loads(resp.body)["error"], "not_found")

    paths = {getattr(route, "path", "") for route in api_studio.router.routes}
    check("工作室四个端点都已注册",
          {"/studio/{sid}", "/studio/{sid}/scenes", "/studio/{sid}/performers",
           "/studio/{sid}/substudios"} <= paths, str(paths))


# ---------------------------------------------------------------- main


async def main() -> int:
    test_labels()
    test_queries()
    test_studio_queries()
    await test_detail()
    await test_scenes()
    await test_full_data()
    await test_local_filter()
    await test_full_disk()
    await test_prefetch()
    await test_pairings()
    await test_api()
    await test_studio_service()
    await test_studio_api()
    total = _PASS + _FAIL
    if _FAIL:
        for line in _FAILURES:
            print("  ✗ " + line)
        print(f"FAIL {_PASS}/{total}")
        return 1
    print(f"OK {_PASS}/{total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
