"""文件刮削·写库降级（离线门禁）。

跑法：`PYTHONPATH=. python3 scripts/verify_scrape_write.py`

不联网、不碰真 Stash：用 FakeStash 接住 GraphQL，断言的是**失败时的降级行为**：

1. 工作室别名撞别的工作室名（Stash 硬校验，实测 `studioUpdate` 报
   `studio with name 'X' already exists`）→ 丢掉别名重试，而不是整条任务判失败；
2. 单个工作室 / 演员写不进去 → 只记事件，场景字段照写（否则一条元数据都进不了库）；
3. 标签名被占 → 强制重读索引复用已有标签，还没有就跳过该标签。

回归用例来自实例：`NatashaTeenFilms`（本地独立工作室名）与 stashdb 的
`Natasha Teen Productions` 的别名同名，导致场景 29768 三次重试全废。
"""
from __future__ import annotations

import asyncio
import sys

from stashtool.scrape import write
from stashtool.stash.client import StashError

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


# ── 假 Stash ────────────────────────────────────────────────


class FakeStash:
    """按查询关键字回放响应，记录每次调用的 (查询, 变量)。"""

    def __init__(self, *, tags=None, studios=None, performers=None,
                 tag_create=None, studio_create=None, studio_update=None,
                 performer_create=None, scene_update=None, empty_first_index=False):
        self.tags = list(tags or [])
        self.studios = list(studios or [])
        self.performers = list(performers or [])
        self.tag_create = tag_create
        self.studio_create = studio_create
        self.studio_update = studio_update
        self.performer_create = performer_create
        self.scene_update = scene_update
        self.empty_first_index = empty_first_index
        self.calls = []
        self._tag_round = 0

    async def query(self, query, variables=None):
        variables = variables or {}
        self.calls.append((query, variables))
        if "findTags" in query:
            # empty_first_index：第一次读索引故意返回空，用来复现「索引过期 → create 撞重名」
            rows = [] if (self.empty_first_index and self._tag_round == 0) else self.tags
            self._tag_round += 1
            return {"findTags": {"tags": rows}}
        if "tagCreate" in query:
            if self.tag_create:
                return self.tag_create(variables)
            return {"tagCreate": {"id": "900"}}
        if "findStudios" in query:
            return {"findStudios": {"count": len(self.studios), "studios": self.studios}}
        if "studioCreate" in query:
            if self.studio_create:
                return self.studio_create(variables)
            return {"studioCreate": {"id": "500"}}
        if "studioUpdate" in query:
            if self.studio_update:
                return self.studio_update(variables)
            return {"studioUpdate": {"id": "88"}}
        if "findPerformers" in query:
            return {"findPerformers": {"count": 0, "performers": []}}
        if "performerCreate" in query:
            if self.performer_create:
                return self.performer_create(variables)
            return {"performerCreate": {"id": "700"}}
        if "performerUpdate" in query:
            return {"performerUpdate": {"id": "700"}}
        if "sceneUpdate" in query:
            if self.scene_update:
                return self.scene_update(variables)
            return {"sceneUpdate": {"id": "29768"}}
        raise AssertionError(f"未覆盖的查询：{query[:60]}")

    # -- 断言辅助
    def find(self, keyword):
        return [(q, v) for q, v in self.calls if keyword in q]

    def scene_input(self):
        rows = self.find("sceneUpdate")
        assert rows, "没有调用 sceneUpdate"
        return rows[-1][1]["input"]


SCENE = {"id": "29768", "performers": [], "stash_ids": [], "tags": [],
         "title": "", "path": "/netdisk/x.mp4"}

STUDIO = {
    "name": "Natasha Teen Productions",
    "urls": ["https://www.analvids.com/studios/natasha-teen-productions"],
    "aliases": ["NatashaTeenFilms"],
    "remote_site_id": "89af357d-3246-47e4-899d-42be614688bf",
    "stash_ids": [{"endpoint": "https://stashdb.org/graphql",
                   "stash_id": "89af357d-3246-47e4-899d-42be614688bf"}],
    "parent": None,
}

STUDIO_ROW = {
    "id": "88", "name": "Natasha Teen Productions", "urls": [], "image_path": "",
    "aliases": [], "parent_studio": {"id": "60"},
    "stash_ids": [{"endpoint": "https://stashdb.org/graphql",
                   "stash_id": "89af357d-3246-47e4-899d-42be614688bf"}],
}


# ── 用例 ────────────────────────────────────────────────────


@case
def test_studio_alias_conflict_degrades_to_no_aliases():
    """别名撞别的工作室名 → 第二次不带别名重试，整体不抛错。"""
    seen = []

    def update(variables):
        inp = variables["input"]
        seen.append(inp)
        if inp.get("aliases"):
            raise StashError("[{'message': \"studio with name 'NatashaTeenFilms' already exists\","
                             " 'path': ['studioUpdate']}]")
        return {"studioUpdate": {"id": inp["id"]}}

    stash = FakeStash(studios=[STUDIO_ROW], studio_update=update)
    asyncio.run(write.create_or_find_studio(stash, STUDIO))
    assert len(seen) == 2, seen
    assert seen[0]["aliases"] == ["NatashaTeenFilms"], seen[0]
    assert "aliases" not in seen[1], seen[1]
    assert seen[1]["id"] == "88"


@case
def test_studio_create_alias_conflict_degrades():
    """新建工作室时同样降级（studioCreate 也走别名唯一性校验）。"""
    seen = []

    def create(variables):
        inp = variables["input"]
        seen.append(inp)
        if inp.get("aliases"):
            raise StashError("[{'message': \"studio with name 'X' already exists\"}]")
        return {"studioCreate": {"id": "501"}}

    stash = FakeStash(studio_create=create)
    sid = asyncio.run(write.create_or_find_studio(stash, STUDIO))
    assert sid == "501", sid
    assert len(seen) == 2, seen
    assert "aliases" not in seen[1], seen[1]


@case
def test_studio_write_failure_does_not_block_scene():
    """工作室彻底写不进去（非别名冲突）→ 场景照写，只是不挂工作室。"""
    def update(variables):
        raise StashError("HTTP 500: boom")

    stash = FakeStash(studios=[STUDIO_ROW], studio_update=update,
                      studio_create=lambda variables: (_ for _ in ()).throw(StashError("boom")))
    merged = {"title": "T", "date": "2026-12-06", "studio": STUDIO, "performers": [], "tags": []}
    summary = asyncio.run(write.write_scene(stash, SCENE, merged))
    inp = stash.scene_input()
    assert "studio_id" not in inp, inp
    assert inp["title"] == "T"
    assert summary["studio"] == "Natasha Teen Productions"


@case
def test_performer_failure_skips_only_that_performer():
    """单个演员写不进去 → 其余演员照挂，场景照写。"""
    def create(variables):
        if variables["input"]["name"] == "Boris Jackson":
            raise StashError("[{'message': \"performer with name 'Boris Jackson' already exists\"}]")
        return {"performerCreate": {"id": "701"}}

    stash = FakeStash(performer_create=create)
    merged = {"title": "T", "studio": None, "tags": [],
              "performers": [{"name": "Mia Walker"}, {"name": "Boris Jackson"}]}
    asyncio.run(write.write_scene(stash, SCENE, merged))
    inp = stash.scene_input()
    assert inp["performer_ids"] == ["701"], inp


@case
def test_tag_conflict_rereads_index_and_reuses():
    """tagCreate 报重名 → 强制重读索引，复用已有标签 id。"""
    write.invalidate_tags()

    def create(variables):
        raise StashError("[{'message': \"tag with name '示例标签A' already exists\"}]")

    stash = FakeStash(tags=[{"id": "12", "name": "示例标签A", "aliases": []}], tag_create=create,
                      empty_first_index=True)
    ids = asyncio.run(write.ensure_tag_ids(stash, ["示例标签A"]))
    assert ids == ["12"], ids
    assert len(stash.find("findTags")) >= 2, stash.calls


@case
def test_tag_conflict_without_existing_is_skipped():
    """标签既建不了、索引里也没有 → 跳过这个标签，不拖死写库。"""
    write.invalidate_tags()

    def create(variables):
        raise StashError("[{'message': \"tag with name 'X' already exists\"}]")

    stash = FakeStash(tag_create=create)
    ids = asyncio.run(write.ensure_tag_ids(stash, ["X"]))
    assert ids == [], ids


@case
def test_name_conflict_matcher():
    assert write._name_conflict(StashError("studio with name 'A' already exists"))
    assert write._name_conflict(StashError("name 'A' is used as alias for 'B'"))
    assert not write._name_conflict(StashError("HTTP 500: boom"))


@case
def test_performer_alias_equal_name_is_dropped():
    """远端常把本身名当别名（`Boris Jackson` + 别名 `boris jackson`）→ 必须过滤。

    Stash `performer.ValidateAliases` 对「别名 == name」直接回
    `performer contains duplicate alias`，整位演员就写不进去了。
    """
    written = {}

    def create(variables):
        written.update(variables["input"])
        return {"performerCreate": {"id": "702"}}

    stash = FakeStash(performer_create=create)
    merged = {"title": "T", "studio": None, "tags": [],
              "performers": [{"name": "Boris Jackson",
                              "aliases": ["Boris Jackson", "borisjackson07", "BorisJackson07"]}]}
    asyncio.run(write.write_scene(stash, SCENE, merged))
    assert written["alias_list"] == ["borisjackson07"], written


@case
def test_performer_alias_dedupe_on_update():
    """已有演员补别名时同样去重（对本地已存的 name 判断，不是远端名）。"""
    stash = FakeStash()
    existing = {"id": "55", "name": "Boris Jackson", "alias_list": [], "stash_ids": [],
                "urls": [], "image_path": ""}
    asyncio.run(write._fill_performer(stash, existing,
                                      {"name": "Boris Jackson", "aliases": ["Boris Jackson", "Bj"]}))
    rows = stash.find("performerUpdate")
    assert rows, "没有调用 performerUpdate"
    assert rows[-1][1]["input"]["alias_list"] == ["Bj"], rows[-1][1]


@case
def test_scene_existing_tags_are_kept():
    """场景原有标签必须保留（只加不删）：重跑/forced 不能把本地标签冲掉。"""
    stash = FakeStash(tags=[{"id": "12", "name": "示例标签A", "aliases": []},
                            {"id": "31", "name": "Anal", "aliases": []}])
    scene = dict(SCENE, tags=[{"id": "77", "name": "我自己的标签", "aliases": []}])
    merged = {"title": "T", "studio": None, "tags": ["示例标签A"], "performers": []}
    asyncio.run(write.write_scene(stash, scene, merged, add_tag="欧美制作"))
    ids = stash.scene_input()["tag_ids"]
    assert ids[0] == "77", ids
    assert "12" in ids, ids
    assert len(ids) == len(set(ids)), ids


@case
def test_already_scraped_judgement_uses_metadata():
    """有 stash_id 但标题/工作室/演员全空 → 不算已刮（残条要继续刮）。"""
    from stashtool.scrape import box

    assert not box.looks_scraped({"stash_ids": [{"endpoint": "e", "stash_id": "s"}]})
    assert box.looks_scraped({"stash_ids": [], "title": "T"})
    assert box.looks_scraped({"stash_ids": [], "studio": {"id": "5", "name": "True Anal"}})
    assert box.looks_scraped({"stash_ids": [], "performers": [{"id": "7", "name": "X"}]})
    assert not box.looks_scraped(None)


@case
def test_enrich_completed_marker():
    """「写库后附加活有没有跑完」由 ENRICH_DONE 标记判定（决定重跑时补不补做）。"""
    from stashtool.scrape import worker

    w = {"kind": "write", "message": "工作室：X（已挂）"}
    done = {"kind": "enrich", "message": worker.ENRICH_DONE}
    half = {"kind": "enrich", "message": "校验码：开始算 ed2k（2833MB）…"}

    assert not worker.enrich_completed([])
    assert not worker.enrich_completed([w, half])
    assert worker.enrich_completed([w, half, done])
    # 又写过一次库（新的 write 之后没有标记）= 还没跑完
    assert not worker.enrich_completed([w, done, w])


@case
def test_stash_id_conflict_rechecks_duration_before_skip():
    """跳过前复核：远端时长与本地全不符 → 挂错了片，不跳、按未刮重刮（实测 11037）。"""
    from stashtool.scrape import worker as worker_mod

    class FakeStore:
        def __init__(self):
            self.events = []

        def event(self, task_id, kind, message):
            self.events.append((kind, message))

    class FakeStash:
        async def query(self, query, variables=None):
            return {"configuration": {"general": {"stashBoxes": [
                {"endpoint": "https://stashdb.org/graphql", "api_key": "k"}]}}}

    class Resp:
        def __init__(self, duration):
            self._d = duration

        def json(self):
            return {"data": {"findScene": {"duration": self._d}}}

    class FakeHttp:
        def __init__(self, mapping):
            self.mapping = mapping      # {stash_id: duration}

        async def post(self, url, json=None, headers=None):
            rid = ((json or {}).get("variables") or {}).get("id")
            return Resp(self.mapping.get(rid))

    settings = {
        "SCRAPE_DURATION_CHECK": True,
        "SCRAPE_SOURCES": [{"id": "stashdb", "name": "StashDB",
                            "endpoint": "https://stashdb.org/graphql", "fingerprint": True}],
    }
    scene = {"id": "11037", "duration": 3929.26,
             "title": "Wild Girls Night", "studio": {"id": "1", "name": "Blacked Raw"},
             "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "wrong"}]}

    def run(mapping, cfg=settings):
        w = worker_mod.ScrapeWorker(dict(cfg), FakeStash(), FakeStore())
        w._client = lambda: FakeHttp(mapping)
        return asyncio.run(w._stash_id_conflict(dict(scene)))

    note = run({"wrong": 3079})
    assert note and "3079" in note and "3929" in note, note

    assert run({"wrong": 3929}) == ""        # 时长吻合 → 照旧跳过
    assert run({"wrong": None}) == ""        # 查不到时长 → 不判
    assert run({"wrong": 3079}, {**settings, "SCRAPE_DURATION_CHECK": False}) == ""

    # 两个 stash_id：**逐条**看，一条对了也不能替另一条错的开脱（实测 11037 就是
    # stashdb 挂错、TPDB 是对的，当年的跳过判据把它永久漏掉了）
    scene["stash_ids"] = [{"endpoint": "https://stashdb.org/graphql", "stash_id": "wrong"},
                          {"endpoint": "https://stashdb.org/graphql", "stash_id": "right"}]
    mixed = run({"wrong": 3079, "right": 3929})
    assert mixed and "3079" in mixed and "3929" not in mixed.split("）")[-1], mixed


@case
def test_performer_fill_covers_stash_ids_and_merges_urls():
    """已有演员补字段（scanner `update_performer_full` 口径）。

    - `stash_ids`：新值**覆盖同 endpoint**（同端点多值脏数据顺手清掉），新值没带的 endpoint 保留；
    - `urls`：并集（不是「原本为空才写」）。
    """
    stash = FakeStash()
    existing = {
        "id": "55", "name": "Mia Walker", "alias_list": [], "image_path": "/x.jpg",
        "urls": ["https://twitter.com/mia"],
        "stash_ids": [
            {"endpoint": "https://stashdb.org/graphql", "stash_id": "old-stashdb"},
            {"endpoint": "https://stashdb.org/graphql", "stash_id": "old-stashdb-2"},  # 脏数据
            {"endpoint": "https://theporndb.net/graphql", "stash_id": "tp-1"},
        ],
    }
    incoming = {
        "name": "Mia Walker",
        "urls": ["https://twitter.com/mia", "https://www.instagram.com/mia/"],
        "aliases": [],
        "_stash_ids": [
            {"endpoint": "https://stashdb.org/graphql", "stash_id": "new-stashdb"},
            {"endpoint": "https://fansdb.cc/graphql", "stash_id": "fans-1"},
        ],
    }
    asyncio.run(write._fill_performer(stash, existing, incoming))
    inp = stash.find("performerUpdate")[-1][1]["input"]
    ids = {(row["endpoint"], row["stash_id"]) for row in inp["stash_ids"]}
    assert ids == {
        ("https://stashdb.org/graphql", "new-stashdb"),      # 覆盖
        ("https://theporndb.net/graphql", "tp-1"),           # 保留
        ("https://fansdb.cc/graphql", "fans-1"),             # 新增
    }, ids
    assert inp["urls"] == ["https://twitter.com/mia", "https://www.instagram.com/mia/"], inp["urls"]


@case
def test_performer_fill_backfills_scalars_but_keeps_existing():
    """单值字段「本地为空才补」：假胸/职业生涯/简介/身高都能补上，已有值不被覆盖。"""
    stash = FakeStash()
    existing = {"id": "55", "name": "Mia Walker", "alias_list": [], "image_path": "/x.jpg",
                "urls": [], "stash_ids": [], "gender": "FEMALE", "country": "US",
                "fake_tits": "", "details": "", "career_start": "", "height_cm": 0}
    incoming = {"name": "Mia Walker", "gender": "MALE", "country": "CA",
                "fake_tits": "Natural", "career_start": "2015", "career_end": "2022",
                "disambiguation": "US performer", "details": "简介正文", "height": "165",
                "death_date": "", "aliases": [], "urls": [], "_stash_ids": []}
    asyncio.run(write._fill_performer(stash, existing, incoming))
    inp = stash.find("performerUpdate")[-1][1]["input"]
    assert inp["fake_tits"] == "Natural", inp
    assert inp["career_start"] == "2015" and inp["career_end"] == "2022", inp
    assert inp["disambiguation"] == "US performer", inp
    assert inp["details"] == "简介正文", inp
    assert inp["height_cm"] == 165, inp
    assert "gender" not in inp and "country" not in inp, inp     # 已有值不覆盖


@case
def test_performer_fill_is_idempotent():
    """远端没有新信息时不下发 performerUpdate（避免每次刮削都写一遍演员）。"""
    stash = FakeStash()
    existing = {"id": "55", "name": "Mia Walker", "alias_list": ["MW"],
                "image_path": "/x.jpg", "urls": ["https://twitter.com/mia"],
                "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "s1"}],
                "gender": "FEMALE", "fake_tits": "Natural", "height_cm": 165, "details": "bio"}
    incoming = {"name": "Mia Walker", "aliases": ["MW"], "urls": ["https://twitter.com/mia"],
                "gender": "FEMALE", "fake_tits": "Natural", "height": 165, "details": "bio",
                "_stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "s1"}]}
    asyncio.run(write._fill_performer(stash, existing, incoming))
    assert not stash.find("performerUpdate"), stash.find("performerUpdate")


@case
def test_tpdb_bio_parse_handles_quotes_and_escapes():
    """theporndb 的 bio 在 Inertia `data-page` 里，值内引号是转义的。

    实测踩坑：bio 里带 `6'5"` 这种裸引号会让整份 JSON 解析失败 → 只能用正则抠。
    """
    import html as html_lib
    from stashtool.scrape import tpdb_bio

    payload = '{"props":{"performer":{"bio":"He is 6\\"5 tall and\\ncame from Texas"}}}'
    page = '<html><script data-page="' + html_lib.escape(payload) + '"></script></html>'
    assert tpdb_bio._parse_bio(page) == 'He is 6"5 tall and\ncame from Texas'
    # 真实形态（实测 theporndb）：data-page 是标记属性，JSON 在标签体里、不转义
    real = '<script data-page="app" type="application/json">' + payload + '</script>'
    assert tpdb_bio._parse_bio(real) == 'He is 6"5 tall and\ncame from Texas'
    assert tpdb_bio._parse_bio("<html>no data-page</html>") == ""
    assert tpdb_bio._parse_bio('<script data-page="{}"></script>') == ""


@case
def test_tpdb_bio_picks_plain_theporndb_id():
    """演员的 theporndb id 取普通实例（`?type=JAV` 那条不算）。"""
    from stashtool.scrape import tpdb_bio

    performer = {"_stash_ids": [
        {"endpoint": "https://stashdb.org/graphql", "stash_id": "s1"},
        {"endpoint": "https://theporndb.net/graphql", "stash_id": "tp-1"},
    ]}
    assert tpdb_bio.tpdb_id_of(performer) == "tp-1"
    assert tpdb_bio.tpdb_id_of({"_stash_ids": [
        {"endpoint": "https://theporndb.net/graphql?type=JAV", "stash_id": "jav-1"}]}) == ""
    assert tpdb_bio.tpdb_id_of({}) == ""


@case
def test_scene_stash_ids_are_union_not_replace():
    """场景 stash_ids 必须并集写回：SceneUpdateInput 是整表替换，直接写 merged 会删掉旧 id。

    实测成因：只命中 stashdb 的一次重刮会把场景上原有的 theporndb id 抹掉，而合集/章节
    （extras）正是靠它找数据 → 之后每轮都「未命中 ThePornDB API」，静默停摆。
    """
    stash = FakeStash()
    scene = dict(SCENE, stash_ids=[
        {"endpoint": "https://fansdb.cc/graphql", "stash_id": "fans-1"},
        {"endpoint": "https://theporndb.net/graphql", "stash_id": "tp-1"},
    ])
    merged = {"title": "T", "studio": None, "tags": [], "performers": [],
              "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "sd-new"}]}
    asyncio.run(write.write_scene(stash, scene, merged))
    ids = {(row["endpoint"], row["stash_id"]) for row in stash.scene_input()["stash_ids"]}
    assert ids == {
        ("https://fansdb.cc/graphql", "fans-1"),
        ("https://theporndb.net/graphql", "tp-1"),
        ("https://stashdb.org/graphql", "sd-new"),
    }, ids


@case
def test_scene_update_fk_error_rereads_tags_and_retries_once():
    """标签缓存过期 → sceneUpdate 报外键失败 → 重读索引重算 tag_ids，只重试一次。"""
    write.invalidate_tags()
    attempts = []

    def update(variables):
        attempts.append(variables["input"])
        if len(attempts) == 1:
            raise StashError("INSERT INTO scenes_tags (scene_id, tag_id) VALUES "
                             "(29768, 999) ON CONFLICT DO NOTHING: FOREIGN KEY constraint failed")
        return {"sceneUpdate": {"id": "29768"}}

    stash = FakeStash(tags=[{"id": "12", "name": "示例标签A", "aliases": []}], scene_update=update)
    merged = {"title": "T", "studio": None, "tags": ["示例标签A"], "performers": []}
    asyncio.run(write.write_scene(stash, SCENE, merged))
    assert len(attempts) == 2, len(attempts)
    assert "12" in attempts[1]["tag_ids"], attempts[1]        # 重读索引后仍拿到同一个标签 id
    assert len(stash.find("findTags")) >= 2, stash.calls      # 第二次读索引是丢缓存后重读


@case
def test_scene_update_other_errors_are_not_retried():
    """非外键错误照旧上抛（别把真错误吞成「重试一次」）。"""
    attempts = []

    def update(variables):
        attempts.append(1)
        raise StashError("HTTP 500: boom")

    stash = FakeStash(scene_update=update)
    merged = {"title": "T", "studio": None, "tags": [], "performers": []}
    try:
        asyncio.run(write.write_scene(stash, SCENE, merged))
    except StashError:
        pass
    else:
        raise AssertionError("应该上抛 StashError")
    assert len(attempts) == 1, len(attempts)


def main():
    failures = 0
    for fn in CASES:
        try:
            fn()
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
        else:
            print(f"ok   {fn.__name__}")
    print(f"\n{len(CASES) - failures}/{len(CASES)} 通过")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
