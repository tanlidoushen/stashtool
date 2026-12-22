"""文件刮削·源与路由（离线门禁）。

跑法：`PYTHONPATH=. python3 scripts/verify_scrape_sources.py`
"""
from __future__ import annotations

import sys

from stashtool.scrape import sources
from stashtool.scrape.config_fields import (cross_check, defaults_routes, defaults_sources,
                                            validate_routes, validate_sources,
                                            validate_watch_dirs)

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


@case
def test_defaults():
    routes = defaults_routes()
    srcs = defaults_sources()
    assert routes["western"] == ["stashdb", "theporndb", "fansdb"], routes
    assert routes["jav"] == []
    assert [s["id"] for s in srcs][:3] == ["stashdb", "theporndb", "fansdb"]
    cross_check(routes, srcs)


@case
def test_validate_routes():
    out = validate_routes({"western": ["stashdb", "FansDB"], "jav": []})
    assert out["western"] == ["stashdb", "fansdb"], out
    for bad in ({"western": ["StashDB", "stashdb"]}, {"western": "stashdb"},
                {"unknown": ["x"]}, {"western": [""]}):
        try:
            validate_routes(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"should reject {bad}")


@case
def test_validate_sources():
    rows = validate_sources([{"id": "x1", "endpoint": "https://a.example/graphql/"}])
    assert rows[0]["endpoint"] == "https://a.example/graphql"
    assert rows[0]["kind"] == "stash_box" and rows[0]["fingerprint"] is True
    for bad in ([{"id": "Bad Id", "endpoint": "https://a/graphql"}],
                [{"id": "a"}, ],
                [{"id": "a", "endpoint": "ftp://a"}],
                [{"id": "a", "endpoint": "https://a/graphql", "kind": "nope"}],
                []):
        try:
            validate_sources(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"should reject {bad}")
    # 重复 id
    try:
        validate_sources([{"id": "a", "endpoint": "https://a/graphql"},
                          {"id": "a", "endpoint": "https://b/graphql"}])
    except ValueError:
        pass
    else:
        raise AssertionError("duplicate id should reject")


@case
def test_cross_check():
    routes = {"western": ["ghost"], "jav": []}
    try:
        cross_check(routes, defaults_sources())
    except ValueError as exc:
        assert "ghost" in str(exc)
    else:
        raise AssertionError("missing source should reject")


@case
def test_watch_dirs():
    rows = validate_watch_dirs([{"path": "/115/a/", "content_type": "western"}])
    assert rows[0]["path"] == "/115/a" and rows[0]["enabled"] is True
    for bad in ([{"path": "relative"}], [{"path": "/a/../b"}],
                [{"path": "/a", "content_type": "nope"}]):
        try:
            validate_watch_dirs(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"should reject {bad}")


class _Settings:
    def __init__(self, data):
        self.data = data

    def get(self, key):
        return self.data.get(key)


@case
def test_routes_and_paths():
    settings = _Settings({
        "SCRAPE_SOURCES": defaults_sources(),
        "SCRAPE_ROUTES": {"western": ["fansdb", "stashdb"], "jav": []},
        "SCRAPE_STASH_PREFIX": "/netdisk/CloudDrive",
    })
    assert [s.id for s in sources.route_sources(settings, "western")] == ["fansdb", "stashdb"]
    assert sources.route_sources(settings, "jav") == []
    assert sources.to_stash_path(settings, "/115/a.mp4") == "/netdisk/CloudDrive/115/a.mp4"
    assert sources.to_stash_path(settings, "/netdisk/CloudDrive/115/a.mp4") == "/netdisk/CloudDrive/115/a.mp4"
    assert sources.to_cd2_path(settings, "/netdisk/CloudDrive/115/a.mp4") == "/115/a.mp4"
    assert sources.to_cd2_path(settings, "/115/a.mp4") == "/115/a.mp4"


@case
def test_detect_helpers():
    assert sources.looks_like_jav("MISM-470-LTX.mp4")
    assert sources.looks_like_jav("[4k688.com]SODS-090.mp4")
    assert sources.looks_like_jav("【无码】abc.mp4") is True  # 中文标题 → JAV 信号
    assert sources.looks_like_jav("おならと純情.mp4") is True
    assert sources.looks_like_jav("Morning Ritual.mp4") is False
    assert sources.looks_like_jav("My Stepbrother Took My Ass 5 - Scene 4.mp4") is False
    assert sources.looks_like_jav("FC2-PPV-1234567.mp4") is True
    assert sources.tags_say_type(["日本影片"]) == "jav"
    assert sources.tags_say_type(["Non-JAV"]) == "western"
    assert sources.tags_say_type(["4K"]) is None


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
