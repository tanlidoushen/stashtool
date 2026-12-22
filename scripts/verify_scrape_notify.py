"""刮削结果通知（TG 模板 + 动图）离线门禁。

跑法：`cd /path/to/stashtool/git/repos/stashtool && PYTHONPATH=. python3 scripts/verify_scrape_notify.py`

不联网、不发真消息：
- 发送路径全部走 `httpx.MockTransport`（`notify._client` 被换掉），断言的是**请求形状**
  （哪个方法、caption 内容、是不是 multipart、文件字节里有什么）；
- 动图的 mp4 解析用自造的最小 mp4（一个 vide trak + 一个 soun trak）；
- 有 ffmpeg 时再真跑一次 `build_cover_animation`（lavfi 造 0.4s 预览 + 封面），没有就
  只断言「返回 None」这条回退。
"""
from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
import tempfile

import httpx

from stashtool.scrape import anim, notify

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


# ── 造数据 ────────────────────────────────────────────────────────

TOKEN = "TEST:PLACEHOLDER_TOKEN"      # 占位串，不是真 token
CHAT = "-1000000000000"

JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg-payload" * 4 + b"\xff\xd9"
DATA_URI = "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()


def settings(**over):
    base = {
        "SCRAPE_TG_ENABLED": True,
        "SCRAPE_TG_BOT_TOKEN": TOKEN,
        "SCRAPE_TG_CHAT_ID": CHAT,
        "SCRAPE_TG_NOTIFY": "both",
        "SCRAPE_TG_ANIMATION": False,
        "SCRAPE_TG_ANIMATION_COVER_SECONDS": 2,
        "SCRAPE_TG_ANIMATION_MAX_MB": 20,
        "STASH_URL": "http://stash.example:9999",
    }
    base.update(over)
    return base


TASK = {"id": 42, "path": "/netdisk/CloudDrive/115/成人影视/20_欧美AV/a/TUSHY_100637-LENA_2160P.mp4",
        "scene_id": "29762", "sources": ["stashdb", "theporndb"], "elapsed": 12.34,
        "content_type": "western", "detail": "完成"}

SUMMARY = {
    "title": "Sugar Daddy Anal Tryouts",
    "studio": {"name": "Tushy"},
    "date": "2018-01-11",
    "tags": ["示例标签A", "三人行"],
    "details": "Lena is always broke.",
    "performers": [{"name": "Lena Paul", "gender": "FEMALE"},
                   {"name": "Christian Clay", "gender": "MALE"}],
    "_cover": DATA_URI,
}

SCENE = {
    "id": "29762",
    "title": "Sugar Daddy Anal Tryouts",
    "date": "2018-01-11",
    "studio": {"id": "654", "name": "Tushy"},
    "performers": [{"id": "237", "name": "Lena Paul", "gender": "FEMALE"},
                   {"id": "2942", "name": "Christian Clay", "gender": "MALE"}],
    "tags": [{"id": "59", "name": "三人行"}, {"id": "4037", "name": "示例标签A"}],
    "paths": {"sprite": "http://stash.example:9999/scene/x_sprite.jpg",
              "vtt": "http://stash.example:9999/scene/x_thumbs.vtt",
              "preview": "http://stash.example:9999/scene/29762/preview",
              "screenshot": "http://stash.example:9999/scene/29762/screenshot"},
    "files": [{"path": TASK["path"], "size": 7047086168, "duration": 2240.28}],
}


# ── 最小 mp4（一个 vide trak + 一个 soun trak）────────────────────

def _box(typ: bytes, payload: bytes = b"") -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + typ + payload


def _tkhd(width: int, height: int) -> bytes:
    payload = bytearray(84)                     # v0 载荷，width 在偏移 76
    payload[0] = 0                              # version 0
    payload[76:80] = int(width * 65536).to_bytes(4, "big")
    payload[80:84] = int(height * 65536).to_bytes(4, "big")
    return _box(b"tkhd", bytes(payload))


def _hdlr(handler: bytes) -> bytes:
    # version/flags(4) + pre_defined(4) + handler_type(4) + 保留(12)
    return _box(b"hdlr", bytes(4) + bytes(4) + handler + bytes(12))


def _trak(handler: bytes) -> bytes:
    return _box(b"trak", _tkhd(1920, 1080) + _box(b"mdia", _hdlr(handler)))


def tiny_mp4() -> bytes:
    ftyp = _box(b"ftyp", b"isom" + bytes(4) + b"isomiso2avc1mp41")
    mdat = _box(b"mdat", b"\x11" * 32)
    moov = _box(b"moov", _trak(b"vide") + _trak(b"soun"))
    return ftyp + mdat + moov


# ── 假 TG 端点 ────────────────────────────────────────────────────

class FakeTG:
    """记录每个请求；`routes` 决定每个方法的响应序列（默认 200 ok）。"""

    def __init__(self, routes=None, gets=None):
        self.calls = []
        self.routes = dict(routes or {})
        self.gets = dict(gets or {})

    def _next(self, method):
        seq = self.routes.get(method)
        if not seq:
            return 200, {"ok": True, "result": {"message_id": 1}}
        if len(seq) > 1:
            return seq.pop(0)
        return seq[0]

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        if request.method == "GET":
            self.calls.append({"method": "GET", "url": str(request.url), "body": body})
            target = str(request.url)
            return httpx.Response(200, content=self.gets.get(target, b""))

        method = request.url.path.rsplit("/", 1)[-1]
        media = dict(request.headers).get("content-type", "")
        self.calls.append({"method": method, "body": body, "content_type": media})
        status, payload = self._next(method)
        return httpx.Response(status, json=payload)

    def methods(self):
        return [c["method"] for c in self.calls]

    def only(self, method):
        return [c for c in self.calls if c["method"] == method]


class patch_tg:
    """把 notify._client / new_media 换成 MockTransport 客户端；退避等待变成 0。"""

    def __init__(self, tg):
        self.tg = tg
        self._orig_client = None
        self._orig_media = None
        self._orig_sleep = None

    def __enter__(self):
        from urllib.parse import urlparse

        self._orig_client = notify._client
        self._orig_media = notify.new_media
        self._orig_sleep = notify._sleep

        def factory(_settings):
            return httpx.AsyncClient(transport=httpx.MockTransport(self.tg.handler))

        def media_factory(_settings):
            direct = httpx.AsyncClient(transport=httpx.MockTransport(self.tg.handler))
            proxied = httpx.AsyncClient(transport=httpx.MockTransport(self.tg.handler))
            host = urlparse(str(_settings.get("STASH_URL") or "")).netloc.lower()
            return notify._Media(direct, proxied, host)

        async def no_sleep(_seconds):
            return None

        notify._client = factory
        notify.new_media = media_factory
        notify._sleep = no_sleep
        return self.tg

    def __exit__(self, *exc):
        notify._client = self._orig_client
        notify.new_media = self._orig_media
        notify._sleep = self._orig_sleep
        return False


def run(coro):
    return asyncio.run(coro)


# ── 模板 ──────────────────────────────────────────────────────────

@case
def test_default_templates_match_settings_schema():
    """notify.py 的默认模板必须与 settings.py 的 Field 默认值逐字一致。"""
    from stashtool import settings as settings_mod
    assert notify.DEFAULT_TEMPLATE_DONE == settings_mod._TG_TEMPLATE_DONE_DEFAULT
    assert notify.DEFAULT_TEMPLATE_FAILED == settings_mod._TG_TEMPLATE_FAILED_DEFAULT
    assert notify.DEFAULTS["SCRAPE_TG_ANIMATION_COVER_SECONDS"] == 2
    assert notify.DEFAULTS["SCRAPE_TG_ANIMATION_MAX_MB"] == 20


@case
def test_default_caption_full_card():
    cap = notify.render_caption(settings(), TASK, SUMMARY, ok=True, scene=SCENE)
    base = "http://stash.example:9999"
    assert "刮削完成" in cap
    assert f'href="{base}/scenes/29762"' in cap, cap
    assert "▶️ 查看原视频" in cap
    assert "Sugar Daddy Anal Tryouts" in cap
    # 演员：`#名称` + /performers 链接，男女分开
    assert f'♀️ <b>女优:</b> <a href="{base}/performers/237">#Lena_Paul</a>' in cap, cap
    assert f'♂️ <b>男优:</b> <a href="{base}/performers/2942">#Christian_Clay</a>' in cap, cap
    # 片商：`#名称` + /studios 链接（western → 标签叫「工作室」）
    assert f'🏢 <b>工作室:</b> <a href="{base}/studios/654">#Tushy</a>' in cap, cap
    assert "2018-01-11" in cap
    # 大小与时长各占一行（照 scanner 的卡片，不再挤一行）
    assert "💾 <b>大小:</b> 6.56 GB" in cap, cap                # 7047086168 B，两位小数
    assert "⏱ <b>时长:</b> 37 分钟" in cap, cap                  # 2240.28 s
    assert "GB ｜ ⏱" not in cap
    assert "Lena is always broke." in cap
    # 标签：`#名称` 空格分隔 + /tags 链接
    assert f'🏷️ <b>标签:</b> <a href="{base}/tags/59">#三人行</a>' in cap, cap
    assert f'<a href="{base}/tags/4037">#示例标签A</a>' in cap, cap
    assert ", 示例标签A" not in cap
    assert "stashdb + theporndb" in cap and "12.3s" in cap
    assert "TUSHY_100637-LENA_2160P.mp4" in cap
    # 行序照 scanner：番号/演员/日期/片商/大小/时长/简介，然后标签
    order = ["标题:", "女优:", "男优:", "发行日期:", "工作室:", "大小:", "时长:", "简介:", "标签:"]
    idx = [cap.index(k) for k in order]
    assert idx == sorted(idx), order
    assert "\n" in cap


@case
def test_tag_links_and_count_caps():
    """标签 ≤10 条带链接；>10 条只留名字；>20 条补 +N（1024 装不下那么多链接）。"""
    base = "http://stash.example:9999"
    many = [{"id": str(100 + i), "name": "标签%d" % i} for i in range(12)]
    cap = notify.render_caption(settings(), TASK, {"title": "T"}, ok=True,
                                scene={**SCENE, "tags": many})
    assert f'href="{base}/tags/' not in cap, "12 条标签还给链接会撑爆 1024"
    assert "#标签0" in cap and "#标签11" in cap and "+" not in cap.rsplit("标签:", 1)[-1]

    lots = [{"id": str(200 + i), "name": "标签%d" % i} for i in range(33)]
    cap2 = notify.render_caption(settings(), TASK, {"title": "T"}, ok=True,
                                 scene={**SCENE, "tags": lots})
    tail = cap2.rsplit("标签:", 1)[-1]
    assert "#标签19" in tail and "#标签20" not in tail, tail
    assert "+13" in tail, tail
    # 标签在最后一行：卡片被 1024 截断时先丢标签，源/耗时/路径都还在
    assert "TUSHY_100637-LENA_2160P.mp4" in cap2 and "12.3s" in cap2


@case
def test_region_line_and_type_labels():
    """制作地区 / 番号-工作室代码 / 片商-工作室 跟着内容类型走。"""
    base = "http://stash.example:9999"
    # JAV：场景已挂「日本影片」→ 用这条标签（带链接）；番号 + 片商
    scene = {**SCENE, "code": "ABC-123",
             "tags": [{"id": "7", "name": "日本影片"}] + SCENE["tags"]}
    cap = notify.render_caption(settings(), {**TASK, "content_type": "jav"}, SUMMARY,
                                ok=True, scene=scene)
    assert f'🌐 <b>制作地区:</b> <a href="{base}/tags/7">#日本影片</a>' in cap, cap
    assert "📀 <b>番号:</b> <code>ABC-123</code>" in cap, cap
    assert "🏢 <b>片商:</b>" in cap, cap

    # 类型靠内容类型走，场景没挂类型标签 → 退回 #JAV 纯文本
    cap2 = notify.render_caption(settings(), {**TASK, "content_type": "jav"}, SUMMARY,
                                ok=True, scene=SCENE)
    assert "🌐 <b>制作地区:</b> #JAV" in cap2, cap2
    # 任务上没 content_type 时按场景标签推断 → 仍然是 jav（用带类型的 scene）
    cap3 = notify.render_caption(settings(), {**TASK, "content_type": ""}, SUMMARY,
                                 ok=True, scene=scene)
    assert f'<a href="{base}/tags/7">#日本影片</a>' in cap3, cap3
    assert "📀 <b>番号:</b>" in cap3, cap3

    # western：没有类型标签 → #Non-JAV；无类型信息 → 整行不显示
    cap4 = notify.render_caption(settings(), TASK, SUMMARY, ok=True, scene=SCENE)
    assert "🌐 <b>制作地区:</b> #Non-JAV" in cap4, cap4
    cap5 = notify.render_caption(settings(), {**TASK, "content_type": ""}, SUMMARY,
                                 ok=True, scene=SCENE)
    assert "制作地区" not in cap5, cap5


@case
def test_line_with_all_empty_placeholders_is_dropped():
    """没有工作室/番号 → 整行不显示；有值的行照旧保留。"""
    summary = {"title": "T", "date": "2024-01-01"}
    cap = notify.render_caption(settings(), TASK, summary, ok=True, scene={})
    assert "工作室:" not in cap, cap
    assert "番号:" not in cap, cap
    assert "女优:" not in cap and "男优:" not in cap
    assert "发行日期:</b> 2024-01-01" in cap
    assert "标题:</b> T" in cap
    # 大小/时长同一行、两者都空 → 整行消失
    assert "大小:" not in cap, cap
    # path 有值 → 最后一行保留
    assert "TUSHY_100637-LENA_2160P.mp4" in cap


@case
def test_html_escaping_everywhere():
    summary = {"title": '"><script>alert(1)</script>', "details": "a & b <i>x</i>",
               "studio": {"name": "S & T"}, "tags": ["<b>tag</b>"],
               "performers": [{"id": '"><x', "name": "Ev<il>", "gender": "FEMALE"}]}
    task = {**TASK, "path": '/a/b/<evil>&.mp4'}
    cap = notify.render_caption(settings(), task, summary, ok=True, scene={})
    assert "<script>" not in cap and "&lt;script&gt;" in cap
    assert "&amp;" in cap
    assert "<i>x</i>" not in cap and "&lt;i&gt;x&lt;/i&gt;" in cap
    assert '<b>tag</b>' not in cap and "#&lt;b&gt;tag&lt;/b&gt;" in cap
    assert "S_&amp;_T" in cap
    assert "<evil>" not in cap
    # 演员名字/链接 id 里的尖括号引号也不能提前闭合标签
    assert "Ev<il>" not in cap and "#Ev&lt;il&gt;" in cap
    assert '"><x' not in cap and "%22%3E%3Cx" in cap, cap


@case
def test_failed_template_uses_error_and_file_name():
    cap = notify.render_caption(settings(), TASK, {}, ok=False, error="源全部超时 <500>")
    assert "刮削失败" in cap
    assert "TUSHY_100637-LENA_2160P.mp4" in cap
    assert "源全部超时 &lt;500&gt;" in cap
    assert "刮削完成" not in cap
    # 成功模板里 {error} 为空 → 该行被丢；失败模板里 {error} 为空也丢
    empty = notify.render_caption(settings(), TASK, {}, ok=False, error="")
    assert "<code></code>" not in empty


@case
def test_unknown_placeholder_kept_and_override_template():
    s = settings(SCRAPE_TG_TEMPLATE_DONE="A {title} {nonsense} B")
    cap = notify.render_caption(s, TASK, {"title": "T"}, ok=True, scene={})
    assert cap == "A T {nonsense} B", repr(cap)
    # 空模板 → 回落默认模板
    s2 = settings(SCRAPE_TG_TEMPLATE_DONE="")
    assert "刮削完成" in notify.render_caption(s2, TASK, SUMMARY, ok=True, scene=SCENE)
    # 失败模板可单独改写
    s3 = settings(SCRAPE_TG_TEMPLATE_FAILED="X {error}")
    assert notify.render_caption(s3, TASK, {}, ok=False, error="boom") == "X boom"


@case
def test_caption_truncated_to_1024_with_closed_tags():
    # details 本身有 300 字节选上限，所以用「超长标题 + blockquote 模板」逼出截断
    s = settings(SCRAPE_TG_TEMPLATE_DONE="🎬 头\n<blockquote expandable>{title}</blockquote>\n尾 {tags}")
    long_title = "长" * 3000
    cap = notify.render_caption(s, TASK, {"title": long_title, "tags": ["a", "b"]},
                                ok=True, scene=SCENE)
    assert len(cap) <= notify.CAPTION_LIMIT, len(cap)
    assert cap.endswith("</blockquote>"), cap[-40:]
    assert cap.count("<blockquote") == cap.count("</blockquote>")
    assert "…" in cap

    # 默认模板 + 超长标签列表（没有 scene 时用合并结果的 tags）：标签按条数截断成 +N，
    # 不再靠 1024 硬截断把半个标签留在末尾
    tags = ["tag%d" % i for i in range(400)]
    cap2 = notify.render_caption(settings(), TASK, {"title": "T", "tags": tags},
                                 ok=True, scene={})
    assert len(cap2) <= notify.CAPTION_LIMIT, len(cap2)
    assert not cap2.rstrip().endswith("<")
    assert "+380" in cap2, cap2[-80:]


@case
def test_snapshot_query_shape():
    q = notify.SCENE_NOTIFY_QUERY
    for field in ("paths { sprite vtt preview screenshot }",
                  "files { path size duration }",
                  "performers { id name gender }",
                  "studio { id name }",
                  "tags { id name }",
                  "stash_ids { endpoint stash_id }",
                  "findScene(id: $id)"):
        assert field in q, field


# ── 时机过滤 ──────────────────────────────────────────────────────

@case
def test_notify_timing_filter():
    tg = FakeTG()
    # failed 模式：成功不发
    with patch_tg(tg):
        sent = run(notify.send_result(settings(SCRAPE_TG_NOTIFY="failed"), TASK, SUMMARY,
                                      ok=True, scene=SCENE))
    assert sent is False and tg.calls == [], tg.methods()

    # done 模式：失败不发
    tg = FakeTG()
    with patch_tg(tg):
        sent = run(notify.send_result(settings(SCRAPE_TG_NOTIFY="done"), TASK, {},
                                      ok=False, error="boom", scene=SCENE))
    assert sent is False and tg.calls == [], tg.methods()

    # both：失败要发（没有 scene/封面 → 纯文本）
    tg = FakeTG()
    with patch_tg(tg):
        sent = run(notify.send_result(settings(SCRAPE_TG_NOTIFY="both"), TASK, {},
                                      ok=False, error="boom", scene={}))
    assert sent is True and tg.methods() == ["sendMessage"], tg.methods()

    # 未配置（token 空）→ 不发
    tg = FakeTG()
    with patch_tg(tg):
        sent = run(notify.send_result(settings(SCRAPE_TG_BOT_TOKEN=""), TASK, SUMMARY,
                                      ok=True, scene=SCENE))
    assert sent is False and tg.calls == []
    # 总开关关掉 → 不发
    assert notify.configured(settings(SCRAPE_TG_ENABLED=False)) is False
    assert notify.configured(settings()) is True


# ── 封面 / 动图 ───────────────────────────────────────────────────

@case
def test_thin_scene_from_worker_is_upgraded_by_snapshot():
    """父级若传 worker 那份快照（无 paths / 无 gender），自己补查并覆盖。"""
    thin = {"id": "29762", "title": "T", "studio": {"id": "654", "name": "Tushy"},
            "performers": [{"id": "237", "name": "Lena Paul"}],
            "files": [{"path": TASK["path"], "size": 7047086168, "duration": 2240.28}]}
    seen = {}

    class FakeStash:
        async def query(self, query, variables):
            seen["called"] = True
            return {"findScene": SCENE}

    tg = FakeTG(gets={SCENE["paths"]["preview"]: tiny_mp4()})
    with patch_tg(tg):
        sent = run(notify.send_result(settings(SCRAPE_TG_ANIMATION=True,
                                              SCRAPE_TG_ANIMATION_COVER_SECONDS=0),
                                      TASK, {"title": "T"}, ok=True, scene=thin,
                                      stash=FakeStash()))
    assert seen.get("called") is True
    assert sent is True
    assert len(tg.only("sendAnimation")) == 1, tg.methods()
    body = tg.only("sendAnimation")[0]["body"].decode("utf-8", "ignore")
    assert "#Christian_Clay" in body and "男优" in body, "补查后仍分不出男优"

    # 已经是通知快照（有 paths）→ 不再重复查
    seen.clear()

    class NoTouch:
        async def query(self, query, variables):
            seen["called"] = True
            return {}

    tg = FakeTG(gets={SCENE["paths"]["preview"]: tiny_mp4()})
    with patch_tg(tg):
        run(notify.send_result(settings(SCRAPE_TG_ANIMATION=True,
                                        SCRAPE_TG_ANIMATION_COVER_SECONDS=0),
                               TASK, {"title": "T"}, ok=True, scene=SCENE, stash=NoTouch()))
    assert not seen.get("called")


@case
def test_media_routing_keeps_stash_off_proxies():
    """Stash 自己的 URL 走直连客户端，站外封面走刮削代理客户端。"""
    media = notify._Media("DIRECT", "PROXIED", "sjp.local:9999")
    assert media.client_for("http://sjp.local:9999/scene/29762/preview") == "DIRECT"
    assert media.client_for("http://sjp.local:9999/scene/29762/screenshot?t=1") == "DIRECT"
    assert media.client_for("https://cdn.stashdb.org/images/abc.jpg") == "PROXIED"
    assert media.client_for("") == "PROXIED"


@case
def test_data_uri_cover_goes_multipart():
    assert notify._data_uri_bytes(DATA_URI) == JPEG
    assert notify._data_uri_bytes("https://a/b.jpg") is None
    assert notify._data_uri_bytes("data:image/jpeg," + "x") is None   # 非 base64

    tg = FakeTG()
    with patch_tg(tg):
        sent = run(notify.send_result(settings(), TASK, {"title": "T", "_cover": DATA_URI},
                                      ok=True, cover=DATA_URI, scene={}))
    assert sent is True
    photo = tg.only("sendPhoto")
    assert len(photo) == 1, tg.methods()
    assert "multipart/form-data" in photo[0]["content_type"]
    assert JPEG in photo[0]["body"]                # 真的把字节当文件传了
    assert DATA_URI.encode() not in photo[0]["body"]   # 不是把 data URI 当字符串塞进去
    assert b"cover.jpg" in photo[0]["body"]


@case
def test_url_cover_sent_as_url_when_download_fails():
    tg = FakeTG(gets={})          # screenshot GET 返回空
    with patch_tg(tg):
        sent = run(notify.send_result(settings(), TASK, {"title": "T"},
                                      ok=True, cover="https://cdn.example/c.jpg", scene={}))
    assert sent is True
    photo = tg.only("sendPhoto")
    assert len(photo) == 1 and "json" in photo[0]["content_type"]
    assert b"https://cdn.example/c.jpg" in photo[0]["body"]


@case
def test_animation_over_size_limit_falls_back_to_photo():
    big = b"\x00" * (2 * 1024 * 1024)
    tg = FakeTG(gets={SCENE["paths"]["preview"]: big,
                      SCENE["paths"]["screenshot"]: JPEG})
    with patch_tg(tg):
        sent = run(notify.send_result(settings(SCRAPE_TG_ANIMATION=True,
                                              SCRAPE_TG_ANIMATION_MAX_MB=1),
                                      TASK, {"title": "T"}, ok=True,
                                      cover=DATA_URI, scene=SCENE))
    assert sent is True
    assert tg.only("sendAnimation") == [], tg.methods()
    assert len(tg.only("sendPhoto")) == 1, tg.methods()


@case
def test_animation_sent_when_preview_fits():
    """预览在体积上限内且不需要封面首帧 → sendAnimation，内容是去音轨后的 mp4。"""
    mp4 = tiny_mp4()
    tg = FakeTG(gets={SCENE["paths"]["preview"]: mp4})
    with patch_tg(tg):
        sent = run(notify.send_result(settings(SCRAPE_TG_ANIMATION=True,
                                              SCRAPE_TG_ANIMATION_COVER_SECONDS=0),
                                      TASK, {"title": "T"}, ok=True,
                                      cover=DATA_URI, scene=SCENE))
    assert sent is True
    anim_calls = tg.only("sendAnimation")
    assert len(anim_calls) == 1, tg.methods()
    body = anim_calls[0]["body"]
    assert b"preview.mp4" in body
    assert b"soun" not in body and b"free" in body, "动图里还留着音轨"


@case
def test_animation_failure_falls_back_to_photo_then_text():
    tg = FakeTG(routes={"sendAnimation": [(400, {"ok": False, "description": "bad anim"})],
                        "sendPhoto": [(400, {"ok": False, "description": "bad photo"})]},
                gets={SCENE["paths"]["preview"]: tiny_mp4()})
    with patch_tg(tg):
        sent = run(notify.send_result(settings(SCRAPE_TG_ANIMATION=True,
                                              SCRAPE_TG_ANIMATION_COVER_SECONDS=0),
                                      TASK, {"title": "T"}, ok=True,
                                      cover=DATA_URI, scene=SCENE))
    assert sent is True
    assert tg.methods() == ["GET", "sendAnimation", "sendPhoto", "sendMessage"], tg.methods()
    text = tg.only("sendMessage")[0]["body"]
    assert "刮削完成" in text.decode()


@case
def test_scene_none_triggers_own_snapshot():
    """scene=None 且给到 stash + scene_id 时，自己按 SCENE_NOTIFY_QUERY 查一份。"""
    seen = {}

    class FakeStash:
        async def query(self, query, variables):
            seen["query"] = query
            seen["variables"] = variables
            return {"findScene": SCENE}

    tg = FakeTG(gets={SCENE["paths"]["preview"]: tiny_mp4()})
    with patch_tg(tg):
        sent = run(notify.send_result(settings(SCRAPE_TG_ANIMATION=True,
                                              SCRAPE_TG_ANIMATION_COVER_SECONDS=0),
                                      TASK, {"title": "T"}, ok=True, stash=FakeStash()))
    assert sent is True
    assert seen["variables"] == {"id": "29762"}, seen
    assert "paths { sprite vtt preview screenshot }" in seen["query"]
    assert len(tg.only("sendAnimation")) == 1

    # 查询炸了也不能影响发送（退回静态图/文本）
    class BoomStash:
        async def query(self, query, variables):
            raise RuntimeError("stash down")

    tg = FakeTG()
    with patch_tg(tg):
        sent = run(notify.send_result(settings(), {"id": 1, "scene_id": "9", "path": "/a.mp4"},
                                      {"title": "T"}, ok=True, stash=BoomStash()))
    assert sent is True and tg.methods() == ["sendMessage"], tg.methods()


# ── 发送重试 ──────────────────────────────────────────────────────

@case
def test_retry_429_and_5xx_then_ok():
    tg = FakeTG(routes={"sendMessage": [(429, {"ok": False,
                                               "parameters": {"retry_after": 1}}),
                                        (503, {"ok": False}),
                                        (200, {"ok": True})]})
    with patch_tg(tg):
        sent = run(notify.send_result(settings(), TASK, {"title": "T"}, ok=True, scene={}))
    assert sent is True
    assert len(tg.only("sendMessage")) == 3, tg.methods()


@case
def test_other_4xx_not_retried():
    tg = FakeTG(routes={"sendMessage": [(400, {"ok": False, "description": "chat not found"})]})
    with patch_tg(tg):
        sent = run(notify.send_result(settings(), TASK, {"title": "T"}, ok=True, scene={}))
    assert sent is False
    assert len(tg.only("sendMessage")) == 1, tg.methods()


@case
def test_send_result_never_raises():
    def boom(_settings):
        raise RuntimeError("client factory exploded")

    orig = notify._client
    notify._client = boom
    try:
        sent = run(notify.send_result(settings(), TASK, {"title": "T"}, ok=True, scene={}))
    finally:
        notify._client = orig
    assert sent is False

    # settings 本身坏掉也不能抛
    class Broken:
        def get(self, key):
            raise RuntimeError("no settings")

    assert run(notify.send_result(Broken(), TASK, {}, ok=True)) is False


@case
def test_send_test_offline():
    tg = FakeTG()
    with patch_tg(tg):
        result = run(notify.send_test(settings()))
    assert result["ok"] is True and result["error"] == "", result
    assert tg.methods() == ["sendMessage"], tg.methods()
    body = tg.only("sendMessage")[0]["body"].decode()
    assert "stashtool 通知测试" in body and "示例工作室" in body

    with patch_tg(FakeTG()):
        bad = run(notify.send_test(settings(SCRAPE_TG_BOT_TOKEN="")))
    assert bad["ok"] is False and bad["error"]


# ── mp4（纯 Python 去音轨）──────────────────────────────────────

@case
def test_mp4_strip_audio_and_dimensions():
    raw = tiny_mp4()
    assert anim.video_dimensions(raw) == (1920, 1080)
    assert anim.has_audio(raw) is True

    stripped, removed = anim.strip_audio(raw)
    assert removed == 1
    assert len(stripped) == len(raw), (len(stripped), len(raw))
    assert anim.has_audio(stripped) is False
    assert anim.video_dimensions(stripped) == (1920, 1080)
    assert b"free" in stripped

    # 已无音轨 → 原样返回（不再改动）
    again, removed2 = anim.strip_audio(stripped)
    assert removed2 == 0 and again == stripped


@case
def test_strip_audio_passthrough_on_non_mp4():
    data = b"definitely not an mp4 file, no boxes here"
    out, removed = anim.strip_audio(data)
    assert removed == 0 and out == data
    assert anim.video_dimensions(data) is None
    assert anim.has_audio(data) is False
    assert anim.strip_audio(b"") == (b"", 0)


@case
def test_handler_type_reading():
    raw = tiny_mp4()
    moov = anim.find_box(raw, 0, len(raw), b"moov")
    assert moov is not None
    m_pos, m_size, m_hdr = moov
    handlers = [anim.handler_type(raw, p, s, h)
                for p, s, t, h in anim.iter_boxes(raw, m_pos + m_hdr, m_pos + m_size) if t == b"trak"]
    assert handlers == [b"vide", b"soun"], handlers


# ── ffmpeg 封面首帧 ───────────────────────────────────────────────

@case
def test_cover_animation_returns_none_without_ffmpeg():
    orig = anim.ffmpeg_exe
    anim.ffmpeg_exe = lambda: None
    try:
        got = anim.build_cover_animation(tiny_mp4(), JPEG, 1920, 1080, 2.0)
    finally:
        anim.ffmpeg_exe = orig
    assert got is None
    # 参数不全 / cover_seconds<=0 也直接 None
    assert anim.build_cover_animation(b"", JPEG, 1920, 1080, 2.0) is None
    assert anim.build_cover_animation(tiny_mp4(), b"", 1920, 1080, 2.0) is None
    assert anim.build_cover_animation(tiny_mp4(), JPEG, 1920, 1080, 0) is None


@case
def test_cover_animation_with_real_ffmpeg_if_available():
    """有 ffmpeg 就真跑一次（lavfi 造预览 + 封面），否则断言回退口径。"""
    exe = anim.ffmpeg_exe()
    if not exe:
        assert anim.build_cover_animation(tiny_mp4(), JPEG, 1920, 1080, 2.0) is None
        return
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.mp4")
        cover = os.path.join(tmp, "cover.jpg")
        subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=0.4",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest", src], check=True, timeout=60)
        subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=orange:size=100x300:duration=1",
                        "-frames:v", "1", cover], check=True, timeout=60)
        with open(src, "rb") as f:
            preview = f.read()
        with open(cover, "rb") as f:
            cover_bytes = f.read()

    assert anim.has_audio(preview) is True
    assert anim.video_dimensions(preview) == (320, 180)
    out = anim.build_cover_animation(preview, cover_bytes, 320, 180, 1.0)
    assert out and out[4:8] == b"ftyp", out[:16] if out else None
    assert anim.has_audio(out) is False
    assert anim.video_dimensions(out) == (320, 180)
    assert len(out) > 1000


def main() -> int:
    failed = 0
    for fn in CASES:
        try:
            fn()
            print(f"ok   {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {exc!r}")
    total = len(CASES)
    print(f"{total - failed}/{total} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
