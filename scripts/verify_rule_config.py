"""下载 / 文件刮削「规则可配置」门禁（离线）。

    PYTHONPATH=. python3 scripts/verify_rule_config.py

覆盖：新增设置键的 schema / 默认值 / 保存校验；规则读取在设置覆盖后生效
（视频扩展名、个人关键词、桶序号位数、内容类型判定、类型判定标签与番号正则、
时长校验、已刮判据、工作室优先级与前缀、重复检测临时目录/副本命名、
雪碧图判据、ed2k 开关、通知类型标签、写真标题模板）。
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import tempfile

from stashtool import media_rules
from stashtool.downloads import classify, flow_rules
from stashtool.downloads.manager import DownloadManager
from stashtool.scrape import assets, box, checksums, dedupe, gallery, merge, notify, sources, worker
from stashtool.scrape.sources import ScrapeSource
from stashtool.settings import FIELDS_BY_KEY, GROUPS, Settings

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


class _S:
    """最小 settings 替身：get(key) 缺键返回 None，带 config_dir。"""

    def __init__(self, **data):
        self.data = dict(data)
        self.config_dir = tempfile.mkdtemp(prefix="rules-")

    def get(self, key):
        return self.data.get(key)


@case
def test_schema_fields():
    groups = {g["id"] for g in GROUPS}
    assert "media" in groups
    expected = {
        "VIDEO_EXTS": "media",
        "DOWNLOAD_CLASSIFY_CONTENT_TYPE": "downloads",
        "DOWNLOAD_PIKPAK_RETRY_SECONDS": "downloads",
        "DOWNLOAD_BUCKET_DIGITS": "downloads",
        "DOWNLOAD_CLEANUP_STATION": "downloads",
        "SCRAPE_JAV_TAG_NAMES": "scrape",
        "SCRAPE_WESTERN_TAG_NAMES": "scrape",
        "SCRAPE_JAV_CJK_DETECT": "scrape",
        "SCRAPE_JAV_FILENAME_PATTERN": "scrape",
        "SCRAPE_ADD_REGION_TAG": "scrape",
        "SCRAPE_ADD_TAG_WESTERN": "scrape",
        "SCRAPE_ADD_TAG_JAV": "scrape",
        "SCRAPE_STUDIO_PRIORITY": "scrape",
        "SCRAPE_STUDIO_NAME_PREFIXES": "scrape",
        "SCRAPE_DURATION_TOLERANCE_PERCENT": "scrape",
        "SCRAPE_DURATION_MIN_DIFF_SEC": "scrape",
        "SCRAPE_SKIP_SCRAPED_FIELDS": "scrape",
        "SCRAPE_POLL_SECONDS": "scrape",
        "SCRAPE_RETRY_BASE_SEC": "scrape",
        "SCRAPE_RETRY_MAX_SEC": "scrape",
        "SCRAPE_MARKER_TT_TAG_NAME": "scrape",
        "SCRAPE_MARKER_TT_TITLE_PREFIX": "scrape",
        "SCRAPE_MARKER_TPDB_TAG_NAME": "scrape",
        "SCRAPE_MARKER_TPDB_TITLE_PREFIX": "scrape",
        "SCRAPE_GALLERY_TITLE_TEMPLATE": "scrape",
        "SCRAPE_ED2K_ENABLED": "scrape",
        "SCRAPE_DUPLICATE_TEMP_SEGMENTS": "scrape",
        "SCRAPE_DUPLICATE_COPY_NAME_PATTERN": "scrape",
        "SCRAPE_SPRITE_MIN_FRAMES": "scrape",
        "SCRAPE_SPRITE_INTERVAL_MIN_MS": "scrape",
        "SCRAPE_SPRITE_INTERVAL_MAX_MS": "scrape",
    }
    for key, group in expected.items():
        field = FIELDS_BY_KEY.get(key)
        assert field is not None, f"缺少字段 {key}"
        assert field.group == group, (key, field.group, group)
    keywords = FIELDS_BY_KEY["DOWNLOAD_CLASSIFY_KEYWORDS"].default
    assert keywords.split(",") == list(classify.DEFAULT_KEYWORDS), keywords
    assert FIELDS_BY_KEY["DOWNLOAD_CLASSIFY_CONTENT_TYPE"].choices[0]["value"] == "auto"


@case
def test_rule_defaults_single_source():
    """默认值/枚举只有一份源：schema 的 default/choices 必须等于媒体领域常量；前端选项文件同值。"""
    from pathlib import Path
    from stashtool import settings as settings_mod

    assert FIELDS_BY_KEY["VIDEO_EXTS"].default == list(media_rules.DEFAULT_VIDEO_EXTS)
    assert (FIELDS_BY_KEY["DOWNLOAD_CLASSIFY_KEYWORDS"].default.split(",")
            == list(media_rules.DEFAULT_CLASSIFY_KEYWORDS) == list(classify.DEFAULT_KEYWORDS))
    assert [c["value"] for c in FIELDS_BY_KEY["DOWNLOAD_CLASSIFY_CONTENT_TYPE"].choices] \
        == list(media_rules.CLASSIFY_CONTENT_TYPES)
    assert ([c["value"] for c in FIELDS_BY_KEY["DOWNLOAD_PRIMARY_BACKEND"].choices]
            == list(media_rules.DOWNLOAD_BACKENDS) == list(flow_rules.BACKENDS))
    assert FIELDS_BY_KEY["SCRAPE_SKIP_SCRAPED_FIELDS"].default \
        == list(settings_mod.DEFAULT_SKIP_SCRAPED_FIELDS)
    assert " / ".join(settings_mod.SKIP_SCRAPED_FIELD_CHOICES) in FIELDS_BY_KEY["SCRAPE_SKIP_SCRAPED_FIELDS"].help

    root = Path(__file__).resolve().parents[1]
    js = (root / "admin-ui/src/download-rule-choices.js").read_text(encoding="utf-8")
    vue = (root / "admin-ui/src/components/DownloadFlowRulesEditor.vue").read_text(encoding="utf-8")
    for value in (*media_rules.DOWNLOAD_BACKENDS, *media_rules.MOVE_ACTIONS):
        assert f"value: '{value}'" in js, value
    for value in media_rules.DOWNLOAD_BACKENDS:
        assert f'value="{value}"' not in vue, f"前端组件又硬编码了枚举 {value}"
    assert "download-rule-choices" in vue


@case
def test_settings_update_validation():
    tmp = tempfile.mkdtemp(prefix="rules-settings-")
    try:
        st = Settings(tmp)
        st.update({
            "VIDEO_EXTS": ".MP4, mkv",
            "SCRAPE_JAV_FILENAME_PATTERN": r"^ABC-\d+$",
            "SCRAPE_DUPLICATE_COPY_NAME_PATTERN": r"-COPY\d*$",
            "SCRAPE_SKIP_SCRAPED_FIELDS": "Title, studio",
            "DOWNLOAD_BUCKET_DIGITS": 2,
            "SCRAPE_DURATION_TOLERANCE_PERCENT": 20,
            "DOWNLOAD_CLASSIFY_CONTENT_TYPE": "jav",
        })
        assert st.get("VIDEO_EXTS") == ["mp4", "mkv"]
        assert st.get("SCRAPE_SKIP_SCRAPED_FIELDS") == ["title", "studio"]
        assert st.get("DOWNLOAD_BUCKET_DIGITS") == 2

        bad_patches = [
            {"SCRAPE_JAV_FILENAME_PATTERN": "("},
            {"SCRAPE_DUPLICATE_COPY_NAME_PATTERN": "[a-"},
            {"VIDEO_EXTS": ["mp4", "bad ext"]},
            {"VIDEO_EXTS": []},
            {"SCRAPE_SKIP_SCRAPED_FIELDS": ["title", "nope"]},
            {"SCRAPE_SKIP_SCRAPED_FIELDS": []},
            {"DOWNLOAD_BUCKET_DIGITS": 0},
            {"DOWNLOAD_BUCKET_DIGITS": 7},
            {"SCRAPE_DURATION_TOLERANCE_PERCENT": 101},
            {"SCRAPE_RETRY_BASE_SEC": -1},
            {"DOWNLOAD_CLASSIFY_CONTENT_TYPE": "unknown"},
        ]
        for patch in bad_patches:
            try:
                st.update(patch)
            except ValueError:
                pass
            else:
                raise AssertionError(f"应拒绝：{patch}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@case
def test_media_rules_and_classify():
    s = _S(VIDEO_EXTS=["MP4", ".mkv"])
    assert media_rules.video_exts(s) == ("mp4", "mkv")
    assert media_rules.is_video_name("x.MKV", media_rules.video_exts(s))
    assert not media_rules.is_video_name("x.avi", media_rules.video_exts(s))
    assert media_rules.is_video_name("x.avi", media_rules.video_exts(_S()))
    assert media_rules.video_regex(("MP4", "mkv")) == r"\.(mp4|mkv)$"
    assert classify.is_video("a.mp4", _S(VIDEO_EXTS=["mkv"])) is False
    assert classify.is_video("a.mp4", _S(VIDEO_EXTS=["mp4"])) is True
    assert worker._is_video_name("a.mkv", _S(VIDEO_EXTS=["mp4"])) is False

    assert classify.normalize_keywords("OnlyFans, only fans; custom") == [
        "onlyfans", "only fans", "custom"]
    assert classify.normalize_keywords("", default=["A"]) == ["a"]
    assert classify.normalize_keywords(None) == list(classify.DEFAULT_KEYWORDS)


@case
def test_bucket_digits_and_content_type():
    class FakeCD2:
        def __init__(self):
            self.ensured = []

        def sub_files(self, path, force_refresh=False):
            return []

        def ensure_folder(self, path):
            self.ensured.append(path)

    client = FakeCD2()
    result = classify.choose_bucket(client, "/base", prefix="B", limit=10, need=1, digits=2)
    assert result["path"] == "/base/B01", result
    assert client.ensured == ["/base/B01"]
    default = classify.choose_bucket(FakeCD2(), "/base", prefix="目录")
    assert default["path"] == "/base/目录001", default

    tmp = tempfile.mkdtemp(prefix="rules-manager-")
    mgr = None
    try:
        settings = _S(
            DOWNLOAD_CLASSIFY_CONTENT_TYPE="auto",
            DOWNLOAD_CLASSIFY_ROOT="/115/日本影片/20_欧美AV",
            DOWNLOAD_BUCKET_DIGITS=2,
            DOWNLOAD_CLEANUP_STATION=False,
            DOWNLOAD_PIKPAK_RETRY_SECONDS=120,
        )
        settings.config_dir = tmp
        mgr = DownloadManager(settings)
        assert mgr._classify_content_type("/115/日本影片/20_欧美AV") == "jav"
        assert mgr._classify_content_type("/115/成人影视/20_欧美AV") == "western"
        assert mgr._pikpak_retry_seconds() == 120
        cfg = mgr.config()
        assert cfg["bucket_digits"] == 2 and cfg["cleanup_station"] is False
        assert cfg["classify_content_type"] == "jav", cfg["classify_content_type"]
        assert mgr._classify_content_type("anything") == "western"

        mgr.settings.data["DOWNLOAD_CLASSIFY_CONTENT_TYPE"] = "jav"
        assert mgr._classify_content_type("/115/成人影视/20_欧美AV") == "jav"
        mgr.settings.data["DOWNLOAD_CLASSIFY_CONTENT_TYPE"] = "western"
        assert mgr._classify_content_type("/115/日本影片") == "western"
    finally:
        if mgr is not None and getattr(mgr, "store", None) is not None:
            try:
                mgr.store.close()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(tmp, ignore_errors=True)


@case
def test_source_type_rules():
    s = _S(SCRAPE_JAV_TAG_NAMES=["我的JAV"], SCRAPE_WESTERN_TAG_NAMES=["我的欧美"])
    assert sources.tags_say_type(["我的jav"], s) == "jav"
    assert sources.tags_say_type(["我的欧美"], s) == "western"
    assert sources.tags_say_type(["日本影片"], s) is None
    assert sources.tags_say_type(["日本影片"]) == "jav"

    s2 = _S(SCRAPE_JAV_CJK_DETECT=False, SCRAPE_JAV_FILENAME_PATTERN=r"^XYZ-\d+")
    assert sources.looks_like_jav("XYZ-12.mp4", s2) is True
    assert sources.looks_like_jav("MISM-470.mp4", s2) is False
    assert sources.looks_like_jav("中文标题.mp4", _S(SCRAPE_JAV_CJK_DETECT=False)) is False

    assert notify._type_of({"tags": [{"name": "MyJav"}]}, "",
                           _S(SCRAPE_JAV_TAG_NAMES=["myjav"], SCRAPE_WESTERN_TAG_NAMES=["w"])) == "jav"
    # 显式清空（保存成空列表）= 关闭这条标签规则，而不是悄悄回默认
    assert sources.tags_say_type(["日本影片"], _S(SCRAPE_JAV_TAG_NAMES=[])) is None


@case
def test_duration_and_scraped_rules():
    s = _S(SCRAPE_DURATION_TOLERANCE_PERCENT=50, SCRAPE_DURATION_MIN_DIFF_SEC=0)
    tol, min_sec = box.duration_rule(s)
    assert (tol, min_sec) == (0.5, 0.0)
    assert box.duration_mismatch(100, 140, tolerance=tol, min_sec=min_sec) is False
    assert box.duration_mismatch(100, 160, tolerance=tol, min_sec=min_sec) is True
    assert box.duration_rule(None) == (0.15, 120.0)

    scene = {"title": "", "studio": None, "performers": [], "date": "2024-01-01"}
    assert box.looks_scraped(scene) is False
    assert box.looks_scraped(scene, ["date"]) is True
    assert box.looks_scraped({"performers": [{"id": "1"}]}, ["title"]) is False
    assert box.looks_scraped({"performers": [{"id": "1"}]}, ["performers"]) is True
    assert box.looks_scraped({"tags": [{"id": "1"}]}, ["tags"]) is True


@case
def test_merge_priority_and_prefix():
    a = ScrapeSource("stashdb", "StashDB", "https://stashdb.org/graphql", domain="stashdb.org")
    b = ScrapeSource("theporndb", "ThePornDB", "https://theporndb.net/graphql", domain="theporndb.net")

    def data(source, name):
        return {
            "title": "T", "date": "", "details": "", "director": "", "image": "",
            "urls": [], "remote_site_id": source.id + "-sid",
            "stash_ids": [{"endpoint": source.endpoint, "stash_id": source.id + "-sid"}],
            "studio": {"name": name, "urls": [], "aliases": [], "remote_site_id": "s1",
                       "parent": None, "details": ""},
            "performers": [], "tags": [], "source": source.id, "source_name": source.name,
        }

    default = merge.merge_all([(a, data(a, "Alpha")), (b, data(b, "Beta"))])
    assert default["studio"]["name"] == "Alpha", default["studio"]
    swapped = merge.merge_all([(a, data(a, "Alpha")), (b, data(b, "Beta"))],
                              settings=_S(SCRAPE_STUDIO_PRIORITY=["theporndb", "stashdb"]))
    assert swapped["studio"]["name"] == "Beta", swapped["studio"]

    s = _S(
        SCRAPE_STUDIO_NAME_PREFIXES=["mydb"],
        SCRAPE_SOURCES=[{"id": "srcx", "name": "SrcX", "endpoint": "https://srcx.example/graphql",
                         "kind": "stash_box", "fingerprint": True,
                         "domain": "srcx.example", "enabled": True}],
    )
    prefixes = merge.studio_prefixes(s)
    assert "mydb" in prefixes and "srcx" in prefixes, prefixes
    assert merge.norm_studio_name("MyDB: Alpha", prefixes) == "alpha"
    assert merge.norm_studio_name("SrcX: Beta", prefixes) == "beta"
    assert merge.norm_studio_name("ThePornDB: Dirty Auditions") == "dirty auditions"
    assert merge.norm_studio_name("MyDB: Alpha", ()) == "mydb: alpha"


@case
def test_dedupe_rules():
    canonical = next(getattr(dedupe, name) for name in dir(dedupe)
                     if name.startswith("canonical_"))
    s = _S(SCRAPE_STASH_PREFIX="/p", SCRAPE_DUPLICATE_TEMP_SEGMENTS=["mytmp"])
    assert canonical(s, "/p/A/B/mytmp/f.mp4") is None
    assert canonical(s, "/p/A/B/f.mp4") == "A/B"
    assert canonical(_S(SCRAPE_STASH_PREFIX="/p"), "/p/A/B/f.mp4") == "A/B"
    assert dedupe.temp_segments(_S()) == set(dedupe.DEFAULT_TEMP_SEGMENTS)
    assert dedupe.temp_segments(_S(SCRAPE_DUPLICATE_TEMP_SEGMENTS=[])) == set()

    s2 = _S(SCRAPE_DUPLICATE_COPY_NAME_PATTERN=r"-DUP\d*$")
    pat = dedupe._dup_name_re(s2)
    assert dedupe._dup_name_penalty("/a/x-DUP2.mp4", pat) == 1
    assert dedupe._dup_name_penalty("/a/x(1).mp4", pat) == 0
    assert dedupe._dup_name_penalty("/a/x(1).mp4") == 1


@case
def test_sprite_thresholds():
    vtt = ("WEBVTT\n\n"
           "00:00:00.000 --> 00:00:10.000\na.jpg#xywh=0,0,160,90\n\n"
           "00:00:10.000 --> 00:00:20.000\na.jpg#xywh=160,0,160,90\n")

    class FakeStash:
        base = "http://stash.test"
        settings = None

        async def probe(self, path, limit=4096):
            return {"status": 200, "content_type": "image/jpeg"}

    async def fake_text(stash, url):
        return vtt

    original = assets._fetch_text
    assets._fetch_text = fake_text
    try:
        paths = {"vtt": "/v.vtt", "sprite": "/s.jpg"}
        ok = asyncio.run(assets._sprite_state(FakeStash(), paths, _S()))
        assert ok["ok"] is True, ok
        few = asyncio.run(assets._sprite_state(FakeStash(), paths,
                                               _S(SCRAPE_SPRITE_MIN_FRAMES=3)))
        assert few["reason"] == "too_few_frames", few
        narrow = asyncio.run(assets._sprite_state(
            FakeStash(), paths,
            _S(SCRAPE_SPRITE_INTERVAL_MIN_MS=12000, SCRAPE_SPRITE_INTERVAL_MAX_MS=13000)))
        assert narrow["reason"] == "interval_out_of_range", narrow
    finally:
        assets._fetch_text = original


@case
def test_ed2k_switch_and_gallery_title():
    s = _S(SCRAPE_ED2K_ENABLED=False, SCRAPE_ED2K_MAX_MB=0, SCRAPE_ED2K_TIMEOUT=5)
    result = asyncio.run(checksums.ed2k_only(s, "/a/b.mp4", expected_size=100))
    assert result["skipped"] is True and result["ed2k"] == "", result

    assert gallery.gallery_title(_S(), "Ann", "https://fansdb.cc/graphql") == "Ann - fansdb.cc"
    assert gallery.gallery_title(_S(SCRAPE_GALLERY_TITLE_TEMPLATE="{name}@{domain}"),
                                 "Ann", "https://fansdb.cc/graphql") == "Ann@fansdb.cc"
    assert gallery.gallery_title(_S(SCRAPE_GALLERY_TITLE_TEMPLATE="{name"),
                                 "Ann", "https://fansdb.cc/graphql") == "Ann - fansdb.cc"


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
