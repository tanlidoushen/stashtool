"""文件刮削·合并与写库策略（离线门禁）。

跑法：`PYTHONPATH= python3 scripts/verify_scrape_merge.py`
"""
from __future__ import annotations

import asyncio
import sys

from stashtool.scrape import box, merge
from stashtool.scrape.sources import ScrapeSource

SRC = {
    "stashdb": ScrapeSource("stashdb", "StashDB", "https://stashdb.org/graphql",
                            domain="stashdb.org"),
    "theporndb": ScrapeSource("theporndb", "ThePornDB", "https://theporndb.net/graphql",
                              domain="theporndb.net"),
    "fansdb": ScrapeSource("fansdb", "FansDB", "https://fansdb.cc/graphql",
                           domain="fansdb.cc"),
}


def _data(source, **overrides):
    base = {
        "title": "", "date": "", "details": "", "director": "", "image": "",
        "urls": [], "remote_site_id": source.id + "-sid",
        "stash_ids": [{"endpoint": source.endpoint, "stash_id": source.id + "-sid"}],
        "studio": None, "performers": [], "tags": [],
        "source": source.id, "source_name": source.name,
    }
    base.update(overrides)
    return base


CASES = []


def case(fn):
    CASES.append(fn)
    return fn


@case
def test_single_fields_follow_route_order():
    a = _data(SRC["stashdb"], title="A 标题", date="2024-01-01", details="D1")
    b = _data(SRC["theporndb"], title="B 标题", details="D2", director="Dir")
    merged = merge.merge_all([(SRC["stashdb"], a), (SRC["theporndb"], b)])
    assert merged["title"] == "A 标题"
    assert merged["details"] == "D1"
    assert merged["director"] == "Dir"
    assert merged["date"] == "2024-01-01"


@case
def test_union_fields():
    a = _data(SRC["stashdb"], urls=["https://a"], tags=["Anal", "4K"])
    b = _data(SRC["theporndb"], urls=["https://a", "https://b"], tags=["anal", "Blonde"])
    merged = merge.merge_all([(SRC["stashdb"], a), (SRC["theporndb"], b)])
    assert merged["urls"] == ["https://a", "https://b"], merged["urls"]
    assert merged["tags"] == ["Anal", "4K", "Blonde"], merged["tags"]
    assert len(merged["stash_ids"]) == 2
    assert merged["sources_used"] == ["stashdb", "theporndb"]
    assert "code" not in merged


@case
def test_studio_priority_and_multi_studio():
    a = _data(SRC["stashdb"], studio={"name": "Dirty Auditions", "urls": [], "aliases": [],
                                      "remote_site_id": "s1", "parent": None, "details": ""})
    b = _data(SRC["theporndb"], studio={"name": "ThePornDB: Dirty Auditions", "urls": ["https://x"],
                                        "aliases": [], "remote_site_id": "t1", "parent": None,
                                        "details": ""})
    c = _data(SRC["fansdb"], studio={"name": "realmikeadriano (OnlyFans)", "urls": [],
                                     "aliases": [], "remote_site_id": "f1", "parent": None,
                                     "details": ""})
    merged = merge.merge_all([(SRC["stashdb"], a), (SRC["theporndb"], b), (SRC["fansdb"], c)])
    # fansdb 优先级最高 → 场景挂它；两个同名（含前缀）合并成另一个独立工作室
    assert merged["studio"]["name"] == "realmikeadriano (OnlyFans)"
    others = merged["_other_studios"]
    assert len(others) == 1 and others[0]["name"] == "Dirty Auditions", others
    assert len(others[0]["stash_ids"]) == 2


@case
def test_performer_cross_ref_and_name():
    a = _data(SRC["stashdb"], performers=[
        {"name": "Stella Luxx", "urls": ["https://stashdb.org/performers/x"],
         "aliases": ["Stella"], "images": [], "remote_site_id": "p1", "gender": "FEMALE"},
        {"name": "Dan Damage", "urls": [], "aliases": [], "images": [],
         "remote_site_id": "p2", "gender": "MALE"},
    ])
    b = _data(SRC["theporndb"], performers=[
        {"name": "Stella Luxx", "urls": ["https://theporndb.net/performers/x"],
         "aliases": ["Luxx"], "images": ["https://img"], "remote_site_id": "q1",
         "country": "US"},
        {"name": "stella", "urls": ["https://stashdb.org/performers/x"],
         "aliases": [], "images": [], "remote_site_id": "q2"},
    ])
    merged = merge.merge_all([(SRC["stashdb"], a), (SRC["theporndb"], b)])
    performers = merged["performers"]
    assert len(performers) == 2, [p["name"] for p in performers]
    stella = performers[0]
    assert "Luxx" in stella["aliases"] and "Stella" in stella["aliases"]
    assert stella["country"] == "US"
    assert len(stella["_stash_ids"]) == 2, stella["_stash_ids"]


@case
def test_duration_mismatch():
    assert box.duration_mismatch(1000, 1500) is True
    assert box.duration_mismatch(1000, 1100) is False
    # 短片段：容差至少 120s
    assert box.duration_mismatch(300, 500) is True
    assert box.duration_mismatch(300, 380) is False
    assert box.duration_mismatch(None, 500) is False
    assert box.duration_mismatch(1000, None) is False


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeHttp:
    """假 stash-box：指纹查询回一串带时长的候选。"""

    def __init__(self, candidates, durations):
        self.candidates = candidates
        self.durations = durations
        self.calls = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 —— 照 httpx 的签名
        query = (json or {}).get("query") or ""
        self.calls.append(query)
        if "findScenesBySceneFingerprints" in query:
            rows = [[{"id": cid, "title": cid, "duration": self.durations.get(cid)}
                     for cid in self.candidates]]
            return _Resp({"data": {"findScenesBySceneFingerprints": rows}})
        return _Resp({})


class _FakeStash:
    """假 Stash：`scrapeSingleScene` 按入参回一串候选场景。"""

    def __init__(self, rows):
        self.rows = rows

    async def query(self, query, variables=None, **_kwargs):
        return {"scrapeSingleScene": self.rows}


@case
def test_fingerprint_multi_candidate_picks_right_duration():
    """指纹多候选要按时长挑真身（实测 287e4da9=3079s 抢了本地 3929s 的那部片）。"""
    fp = {"phash": "f1682c8ce3b8647b"}
    http = _FakeHttp(["wrong-3079", "right-3929"], {"wrong-3079": 3079, "right-3929": 3929})
    got = asyncio.run(box.fingerprint_search(http, SRC["stashdb"], "k", fp, local_duration=3929.26))
    assert got == "right-3929", got

    # 关掉时长校验 → 保持旧行为（第一个候选）
    http2 = _FakeHttp(["wrong-3079", "right-3929"], {"wrong-3079": 3079, "right-3929": 3929})
    got2 = asyncio.run(box.fingerprint_search(http2, SRC["stashdb"], "k", fp,
                                              local_duration=3929.26, duration_check=False))
    assert got2 == "wrong-3079", got2

    # 候选时长都不符 → 回落第一个，交给 prune_by_duration 照旧剔除
    http3 = _FakeHttp(["wrong-3079", "wrong-2500"], {"wrong-3079": 3079, "wrong-2500": 2500})
    got3 = asyncio.run(box.fingerprint_search(http3, SRC["stashdb"], "k", fp, local_duration=3929.26))
    assert got3 == "wrong-3079", got3

    # 只有 1 个候选 → 只发一次指纹查询
    http4 = _FakeHttp(["only-3929"], {"only-3929": 3929})
    got4 = asyncio.run(box.fingerprint_search(http4, SRC["stashdb"], "k", fp, local_duration=3929.26))
    assert got4 == "only-3929" and len(http4.calls) == 1, (got4, http4.calls)


@case
def test_fetch_full_picks_requested_remote_id():
    """Stash 会把相近场景一起返回（实测请求 37028ff9 回了 [287e4da9, 37028ff9]）。"""
    rows = [
        {"title": "Wild Girls Night", "remote_site_id": "287e4da9", "performers": [],
         "studio": None, "tags": [], "urls": []},
        {"title": "Girls Night", "remote_site_id": "37028ff9", "performers": [],
         "studio": None, "tags": [], "urls": []},
    ]
    data = asyncio.run(box.fetch_full(_FakeStash(rows), SRC["stashdb"], "37028ff9", "11037"))
    assert data and data["title"] == "Girls Night", data
    assert data["stash_ids"][0]["stash_id"] == "37028ff9", data["stash_ids"]

    # 返回里没有指定 id → 回落第一条（不写空）
    data2 = asyncio.run(box.fetch_full(_FakeStash(rows), SRC["stashdb"], "nope", "11037"))
    assert data2 and data2["title"] == "Wild Girls Night", data2


@case
def test_urls_normalization():
    assert box.normalized_urls(["https://a", {"url": "https://b"}, "https://a"]) == \
        ["https://a", "https://b"]


@case
def test_image_size_and_best():
    # 24 字节 PNG 头：宽 800 高 600
    png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (800).to_bytes(4, "big") + (600).to_bytes(4, "big")
    width, height, kind = merge.image_size(png, "image/png")
    assert (width, height, kind) == (800, 600, "png")
    assert merge.image_size(b"<?xml version='1.0'?><svg></svg>", "image/svg+xml")[2] == "svg"


@case
def test_performer_input_alias_and_height():
    from stashtool.scrape import write
    inp = write._performer_input({"name": "A", "aliases": ["B"], "height": "165",
                                  "urls": ["https://u"], "image": "https://i",
                                  "_stash_ids": [{"endpoint": "e", "stash_id": "s"}]})
    assert inp["alias_list"] == ["B"]
    assert inp["height_cm"] == 165
    assert inp["stash_ids"][0]["stash_id"] == "s"


@case
def test_notify_helpers():
    from stashtool.scrape import notify
    import base64
    raw = b"\xff\xd8hello"
    uri = "data:image/jpeg;base64," + base64.b64encode(raw).decode()
    assert notify._data_uri_bytes(uri) == raw
    assert notify._data_uri_bytes("https://a/b.jpg") is None
    caption = notify._caption({"path": "/a/b/Test.mp4", "sources": ["stashdb"], "elapsed": 1.2},
                              {"title": "T", "studio": "S", "performers": 2, "tags": 3}, True)
    assert "刮削完成" in caption and "Test.mp4" in caption
    failed = notify._caption({"path": "/a/b/Test.mp4"}, {}, False, "boom")
    assert "刮削失败" in failed and "boom" in failed


@case
def test_performer_shared_social_url_is_not_merged():
    """共用同一个社交链接 ≠ 同一人（只看 URL 交集会把两人并成一人）。"""
    shared = "https://twitter.com/samestudio"
    a = _data(SRC["stashdb"], performers=[
        {"name": "Anna Bell", "urls": [shared], "aliases": [], "images": [],
         "remote_site_id": "p1"},
    ])
    b = _data(SRC["theporndb"], performers=[
        {"name": "Bella Ann", "urls": [shared], "aliases": [], "images": [],
         "remote_site_id": "q1"},
    ])
    merged = merge.merge_all([(SRC["stashdb"], a), (SRC["theporndb"], b)])
    assert len(merged["performers"]) == 2, [p["name"] for p in merged["performers"]]


@case
def test_performer_cross_ref_by_performer_page_id():
    """演员页链接 ↔ 对方 remote_site_id 精确命中 → 合并（不靠名字）。"""
    a = _data(SRC["stashdb"], performers=[
        {"name": "Anna Bell", "urls": ["https://stashdb.org/performers/p1"],
         "aliases": [], "images": [], "remote_site_id": "p1"},
    ])
    b = _data(SRC["theporndb"], performers=[
        {"name": "A. Bell", "urls": ["https://stashdb.org/performers/p1"],
         "aliases": [], "images": [], "remote_site_id": "q1"},
    ])
    merged = merge.merge_all([(SRC["stashdb"], a), (SRC["theporndb"], b)])
    performers = merged["performers"]
    assert len(performers) == 1, [p["name"] for p in performers]
    assert len(performers[0]["_stash_ids"]) == 2, performers[0]["_stash_ids"]


@case
def test_prune_by_duration_skips_source_without_fetched_data():
    """命中但全量拉取失败的源（慢源/临时错误）不能进时长校验：否则 KeyError 把整条任务判失败。

    2026-12-15 实测 29951：stashdb+theporndb 都命中，theporndb 拉全量超时 → scraped 只含 stashdb，
    旧代码取 scraped["theporndb"] 抛 KeyError('theporndb')。
    """
    hits = {"stashdb": "a", "theporndb": "b"}
    scraped = {"stashdb": _data(SRC["stashdb"], title="A")}
    http = _FakeHttp([], {})
    kept_hits, kept_data, detail = asyncio.run(
        box.prune_by_duration(http, list(SRC.values()), {}, 2705.0, hits, scraped, enabled=True))
    assert list(kept_hits) == ["stashdb"], kept_hits
    assert list(kept_data) == ["stashdb"] and kept_data["stashdb"]["title"] == "A", kept_data
    assert "StashDB" in detail and "ThePornDB" not in detail, detail


@case
def test_fingerprint_hits_distinguishes_query_error_from_miss():
    """网络失败 ≠ 未命中：全源失败要抛错（让任务重试），单源失败仍用其它源结果。"""
    fp = {"oshash": "x"}

    class _BrokenHttp:
        async def post(self, url, json=None, headers=None):  # noqa: A002
            raise OSError("node down")

    boxes = {"https://stashdb.org/graphql": "k1", "https://theporndb.net/graphql": "k2",
             "https://fansdb.cc/graphql": "k3"}
    srcs = [SRC["stashdb"], SRC["theporndb"]]
    try:
        asyncio.run(box.fingerprint_hits(_BrokenHttp(), srcs, boxes, fp))
        raise AssertionError("全源查询失败应抛 SourceQueryError")
    except box.SourceQueryError as exc:
        assert "所有源指纹查询失败" in str(exc), exc

    # 只有 stashdb 不通、theporndb 有命中 → 正常返回 theporndb 的命中
    http = _FakeHttp(["hit-1"], {"hit-1": 1000})
    good = {"https://theporndb.net/graphql": "k2"}
    hits = asyncio.run(box.fingerprint_hits(http, srcs, {**boxes, "https://theporndb.net/graphql": "k2"},
                                            fp, local_duration=1000))
    # _FakeHttp 对两个源都回同一个候选；这里只验证不抛错、拿到命中
    assert hits.get("theporndb") == "hit-1", hits


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print(f"ok  {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    print(f"{len(CASES) - failed}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
