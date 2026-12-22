#!/usr/bin/env python3
"""门禁：StashDB 标签索引 + 收藏标签（B4）。**不联网**。

假 Stash client（固定标签集）+ monkeypatch 的 `runtime.session.graphql`（假 stashdb），
覆盖 docs/90 §9 里这张表要求的全部断言：

- 索引条数、别名映射、只认 stashdb 映射（其它 endpoint 当无映射）
- 搜索排序（有映射 > 前缀 > scene_count > 名短 > 字典序）与**确定性**（同查询 5 次逐字一致）
- 中文子串与单字命中、同标签多词命中合并
- `limit=0` 不截断、limit 生效
- `mapped=false` 项 id 为空
- 云端兜底合并去重、本地优先、云端回填 zh、deleted 过滤、兜底失败不影响本地
- `resolve` 主名/别名/未找到、`lookup`
- 公共模式绕过（`public_bypass`）
- 刷新单飞（TTL 内不重复拉）、刷新失败保留旧索引
- 收藏标签 add/去重/remove/幂等/持久化/损坏回退/原子写无残留 tmp
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import logging

logging.getLogger("stashtool.stashdb").setLevel(logging.ERROR)

from stashtool.emby import public_filter           # noqa: E402
from stashtool.stashdb.favtags import FavTagStore  # noqa: E402
from stashtool.stashdb.runtime import Runtime      # noqa: E402

PASS = 0
TOTAL = 0
FAILURES = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, TOTAL
    TOTAL += 1
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL {name} {detail}".rstrip())


def eq(name: str, got, want) -> None:
    check(name, got == want, f"(got={got!r} want={want!r})")


def sl(index, q: str, limit: int = 0):
    """`search_local` 是 async（对外契约），门禁里用同步壳逐个 await 太啰嗦。"""
    return asyncio.run(index.search_local(q, limit))


# ---------------------------------------------------------------- 测试替身

class FakeSettings:
    """只实现 `get`/`config_dir`（Settings 的最小可替身）。"""

    def __init__(self, config_dir: str):
        self.config_dir = config_dir
        self._values = {
            "STASH_URL": "http://stash.invalid:9999",
            "STASHDB_URL": "https://stashdb.org",
            "STASHDB_REFRESH_MINUTES": 60,
            "STASHDB_TAG_SEARCH": {"cloudFallback": False, "limit": 0},
        }

    def get(self, key):
        return self._values.get(key)

    def set(self, key, value):
        self._values[key] = value


LOCAL_TAGS = [
    # 有 stashdb 映射 + 英文别名（orig 与中文主名都能测到）
    {"id": "101", "name": "口交", "aliases": ["Blowjob", "Oral"], "scene_count": 500,
     "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "uuid-bj"}]},
    {"id": "102", "name": "Anal Creampie", "aliases": ["肛门内射"], "scene_count": 900,
     "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "uuid-ac"}]},
    {"id": "103", "name": "Anal", "aliases": ["示例标签A", "Anal Sex"], "scene_count": 2000,
     "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "uuid-anal"}]},
    # 无映射
    {"id": "104", "name": "Anal Painal", "aliases": [], "scene_count": 30, "stash_ids": []},
    # endpoint 不是 stashdb：也必须当无映射（云端筛选用不了这个 id）
    {"id": "105", "name": "性感内衣", "aliases": ["Lingerie"], "scene_count": 120,
     "stash_ids": [{"endpoint": "https://example.invalid/graphql", "stash_id": "ext-1"}]},
    {"id": "106", "name": "口交特写", "aliases": ["Blowjob Closeup"], "scene_count": 5,
     "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "uuid-bjcloseup"}]},
]


class FakeStash:
    """本地 Stash 替身：固定标签集，并记录是否在公共模式上下文里被调用。"""

    def __init__(self, tags=None, fail=False):
        self.tags = tags if tags is not None else LOCAL_TAGS
        self.fail = fail
        self.calls = 0
        self.saw_public = None
        self.query_text = ""

    async def query(self, query, variables=None):
        self.calls += 1
        self.query_text = query
        self.saw_public = public_filter.is_public_request()
        if self.fail:
            raise RuntimeError("local stash down")
        return {"findTags": {"tags": self.tags}}


CLOUD_ROWS = [
    {"id": "uuid-anal", "name": "Anal", "deleted": False},        # 本地已有：应被去重
    {"id": "uuid-new", "name": "Anal New", "deleted": False},     # 本地没有：应追加
    {"id": "uuid-dead", "name": "Anal Dead", "deleted": True},    # 已删：应过滤
    {"id": "uuid-bj9", "name": "Blowjob", "deleted": False},      # 别名反查回填中文
]


class FakeSession:
    """stashdb 会话替身：只实现 graphql。"""

    def __init__(self, rows=None, fail=False):
        self.rows = rows if rows is not None else CLOUD_ROWS
        self.fail = fail
        self.calls = 0
        self.variables = []

    async def graphql(self, query, variables=None):
        self.calls += 1
        self.variables.append(dict(variables or {}))
        if "searchTag" not in query:
            raise AssertionError(f"意外的云端查询：{query[:60]}")
        if self.fail:
            raise RuntimeError("stashdb down")
        return {"searchTag": self.rows}


# ---------------------------------------------------------------- 断言

def check_index(index, stash) -> None:
    print("\n[索引]")
    eq("主名表 6 条", len(index._by_name), 6)
    eq("别名表 7 条", len(index._by_alias), 7)
    eq("别名 Blowjob → 口交", index._by_alias["blowjob"].name, "口交")
    eq("stashdb 映射只认 stashdb endpoint", index._by_name["anal"].stashdb_id, "uuid-anal")
    eq("非 stashdb endpoint 视作无映射", index._by_name["性感内衣"].stashdb_id, "")
    eq("无 stash_ids 视作无映射", index._by_name["anal painal"].stashdb_id, "")
    eq("拉取用全量 per_page:-1", "per_page: -1" in stash.query_text, True)
    eq("全量拉取绕过公共模式", stash.saw_public, False)


def check_search(index) -> None:
    print("\n[搜索]")
    rows = sl(index, "anal", 0)
    eq("anal 命中 3 条（同标签多词合并）", [r["zh"] for r in rows],
       ["Anal", "Anal Creampie", "Anal Painal"])
    eq("有映射优先 + scene_count 降序", [r["mapped"] for r in rows], [True, True, False])
    eq("多词命中展示词取最短", rows[0]["en"], "anal")
    eq("英文别名给 orig", rows[0]["orig"], "Anal Sex")
    eq("无之英文别名时 orig 为空", rows[1]["orig"], "")
    eq("未映射项 id 为空", [r["id"] for r in rows], ["uuid-anal", "uuid-ac", ""])
    eq("返回形状字段齐全", sorted(rows[0].keys()),
       sorted(["id", "localId", "zh", "en", "orig", "aliases", "sceneCount", "mapped"]))

    cn = sl(index, "口交", 0)
    eq("中文子串命中 2 条", [r["zh"] for r in cn], ["口交", "口交特写"])
    eq("中文命中带 localId", [r["localId"] for r in cn], ["101", "106"])

    single = sl(index, "内", 0)
    eq("中文单字命中", [r["localId"] for r in single], ["102", "105"])
    eq("单字命中仍有映射优先", [r["mapped"] for r in single], [True, False])

    eq("大小写不敏感", [r["zh"] for r in sl(index, "ANAL", 0)],
       [r["zh"] for r in sl(index, "anal", 0)])
    eq("空查询回空", sl(index, "   ", 0), [])
    eq("无命中回空", sl(index, "zzzz", 0), [])

    full = sl(index, "a", 0)
    eq("limit=0 不截断（a 命中 4 条）", len(full), 4)
    eq("limit=0 与 limit=1000 等价", len(sl(index, "a", 1000)), len(full))
    eq("limit=2 生效", len(sl(index, "a", 2)), 2)

    # 确定性：同一查询连打 5 次必须逐字一致（排序不许随遍历顺序抖）
    baseline = json.dumps(sl(index, "anal", 0), ensure_ascii=False, sort_keys=True)
    same = all(
        json.dumps(sl(index, "anal", 0), ensure_ascii=False, sort_keys=True) == baseline
        for _ in range(5)
    )
    eq("同查询 5 次结果逐字一致", same, True)
    baseline_a = json.dumps(sl(index, "a", 0), ensure_ascii=False, sort_keys=True)
    same_a = all(
        json.dumps(sl(index, "a", 0), ensure_ascii=False, sort_keys=True) == baseline_a
        for _ in range(5)
    )
    eq("多词合并也不抖（a × 5）", same_a, True)


def check_cloud(index, settings) -> None:
    print("\n[云端兜底]")
    settings.set("STASHDB_TAG_SEARCH", {"cloudFallback": False, "limit": 0})

    async def run():
        return await index.search("anal", 0)

    plain = asyncio.run(run())
    eq("关闭兜底时不打云端", [r["id"] for r in plain["results"]],
       ["uuid-anal", "uuid-ac", ""])

    settings.set("STASHDB_TAG_SEARCH", {"cloudFallback": True, "limit": 0})
    session = FakeSession()
    index.runtime.session.graphql = session.graphql

    merged = asyncio.run(run())
    ids = [r["id"] for r in merged["results"]]
    eq("云端合并去重（本地优先、deleted 过滤）", ids,
       ["uuid-anal", "uuid-ac", "", "uuid-new", "uuid-bj9"])
    eq("本地结果排在前", [r["mapped"] for r in merged["results"][:3]], [True, True, False])
    eq("云端重复 id 只出现一次", ids.count("uuid-anal"), 1)
    eq("云端回填别名对应的中文", merged["results"][4]["zh"], "口交")
    eq("云端无中文时 zh 为空", merged["results"][3]["zh"], "")
    eq("limit=0 时云端 limit 传 None（不限制）", session.variables[-1]["limit"], None)
    eq("云端查询带 term", session.variables[-1]["term"], "anal")
    eq("云端结果形状与本地一致", sorted(merged["results"][4].keys()),
       sorted(["id", "localId", "zh", "en", "orig", "aliases", "sceneCount", "mapped"]))

    limited = asyncio.run(_search_limit(index))
    eq("limit 截断合并结果", len(limited["results"]), 2)

    broken = FakeSession(fail=True)
    index.runtime.session.graphql = broken.graphql
    survived = asyncio.run(run())
    eq("云端失败不影响本地结果", [r["id"] for r in survived["results"]],
       ["uuid-anal", "uuid-ac", ""])

    back = FakeSession(rows=[{"id": "uuid-bj", "name": "Blowjob", "deleted": False}])
    index.runtime.session.graphql = back.graphql
    one = asyncio.run(run())
    eq("云端 id 与本地 id 相同则只保留本地", len([r for r in one["results"]
                                       if r["id"] == "uuid-bj"]), 1)

    settings.set("STASHDB_TAG_SEARCH", {"cloudFallback": False, "limit": 0})


async def _search_limit(index):
    return await index.search("anal", 2)


def check_resolve(index) -> None:
    print("\n[resolve / lookup]")

    async def run():
        return await index.resolve(["Anal", "blowjob", "不存在", "Anal", "  "])

    out = asyncio.run(run())
    eq("resolve 去重后 3 条", len(out["results"]), 3)
    eq("主名命中", out["results"][0],
       {"name": "Anal", "zh": "Anal", "isAlias": False, "found": True})
    eq("别名命中", out["results"][1],
       {"name": "blowjob", "zh": "口交", "isAlias": True, "found": True})
    eq("未找到", out["results"][2],
       {"name": "不存在", "zh": "", "isAlias": False, "found": False})
    eq("lookup 精确取条目", index.lookup("Anal Sex").id, "103")
    eq("lookup 未命中回 None", index.lookup("nope"), None)


def check_by_ids(index) -> None:
    print("\n[按 id 回显]")
    rows = asyncio.run(index.info_many(["uuid-anal", "uuid-bj", "uuid-anal", "uuid-missing", " "]))
    eq("按 id 去重保序", [r["id"] for r in rows], ["uuid-anal", "uuid-bj", "uuid-missing"])
    eq("已知 id 中文名/英文名/条数", rows[0],
       {"id": "uuid-anal", "zh": "Anal", "en": "Anal Sex", "sceneCount": 2000})
    eq("别名回显", (rows[1]["zh"], rows[1]["en"], rows[1]["sceneCount"]), ("口交", "Blowjob", 500))
    eq("未知 id 保留占位", rows[2], {"id": "uuid-missing", "zh": "", "en": "", "sceneCount": 0})
    eq("空 id 返回空对象", index.info_for_stashdb_id("  "), {})


def check_refresh(index, settings) -> None:
    print("\n[刷新]")
    fresh_stash = FakeStash()
    index.bind_stash(fresh_stash)
    index.invalidate()

    # 公共模式开着时刷新：索引必须仍是全量
    token = public_filter._PUBLIC_CTX.set(True)
    try:
        ok = asyncio.run(index.ensure_fresh())
    finally:
        public_filter._PUBLIC_CTX.reset(token)
    eq("刷新成功", ok, True)
    eq("刷新绕过公共模式", fresh_stash.saw_public, False)
    eq("公共模式开着时索引仍全量", len(index._by_name), 6)

    ok_again = asyncio.run(index.ensure_fresh())
    eq("TTL 内单飞（只拉一次）", (ok_again, fresh_stash.calls), (True, 1))

    bad = FakeStash(fail=True)
    index.bind_stash(bad)
    index.invalidate()
    eq("刷新失败返回 False 不抛", asyncio.run(index.ensure_fresh()), False)
    eq("刷新失败保留旧索引", [r["zh"] for r in sl(index, "anal", 0)],
       ["Anal", "Anal Creampie", "Anal Painal"])

    index.bind_stash(FakeStash())


def check_fav(rt) -> None:
    print("\n[收藏标签]")
    path = rt.store.fav_tags_path
    store = FavTagStore(rt)
    eq("初始为空", store.all(), [])

    added = asyncio.run(store.add("uuid-anal", "Anal"))
    eq("add 一条", len(added), 1)
    eq("addedAt 有值", added[0]["addedAt"] > 0, True)
    eq("add 字段形状", sorted(added[0].keys()), sorted(["id", "name", "addedAt"]))

    dup = asyncio.run(store.add("uuid-anal", "改了名"))
    eq("同 id 去重", len(dup), 1)
    eq("已存在时不改名（与 Go 一致）", dup[0]["name"], "Anal")

    two = asyncio.run(store.add("uuid-bj", "口交"))
    eq("add 第二条", len(two), 2)
    eq("落盘内容正确", json.loads(path.read_text(encoding="utf-8")),
       [{"id": "uuid-anal", "name": "Anal", "addedAt": two[0]["addedAt"]},
        {"id": "uuid-bj", "name": "口交", "addedAt": two[1]["addedAt"]}])
    eq("没有残留 tmp", list(path.parent.glob("*.tmp")), [])

    eq("新实例从磁盘读回", len(FavTagStore(rt).all()), 2)

    left = asyncio.run(FavTagStore(rt).remove("uuid-anal"))
    eq("remove 一条", [t["id"] for t in left], ["uuid-bj"])
    eq("remove 幂等", [t["id"] for t in asyncio.run(FavTagStore(rt).remove("nope"))],
       ["uuid-bj"])
    eq("remove 空 id 不动数据",
       [t["id"] for t in asyncio.run(FavTagStore(rt).remove(""))], ["uuid-bj"])

    # 损坏文件回退空列表，之后还能正常写
    path.write_text("{not json", encoding="utf-8")
    eq("损坏文件回退空列表", FavTagStore(rt).all(), [])
    recovered = asyncio.run(FavTagStore(rt).add("uuid-x", "X"))
    eq("损坏后仍可写", [t["id"] for t in recovered], ["uuid-x"])
    eq("损坏恢复后文件可解析", json.loads(path.read_text(encoding="utf-8"))[0]["id"], "uuid-x")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="stashdb-tags-"))
    try:
        settings = FakeSettings(str(tmp))
        rt = Runtime(settings)
        index = rt.tags()

        stash = FakeStash()
        index.bind_stash(stash)
        eq("ensure_fresh 首次成功", asyncio.run(index.ensure_fresh()), True)
        check_index(index, stash)
        check_search(index)
        check_cloud(index, settings)
        check_resolve(index)
        check_by_ids(index)
        check_refresh(index, settings)
        check_fav(rt)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILURES:
        for item in FAILURES:
            print(f"FAILED: {item}")
        print(f"FAIL {PASS}/{TOTAL}")
        return 1
    print(f"OK {PASS}/{TOTAL}")
    return 0


if __name__ == "__main__":
    sys.exit(main())