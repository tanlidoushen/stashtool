"""直链加速（原 stash2Alist 并入）的离线门禁。

    PYTHONPATH=. python3 scripts/verify_stream_link.py

不碰网络、不碰 Stash：只校验「路径映射 / 直链拼装 / 缓存 / 协议守卫 / 配置写入口径」
这些最容易回归的纯逻辑。活体验收走 `verify_smoke.py` 与设置页的「试算」按钮。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from stashtool.emby import stream_link  # noqa: E402
from stashtool.settings import Settings, _validate_stream_path_map  # noqa: E402
from verify_harness import FakeSettings  # noqa: E402

FAILS: list[str] = []
CHECKS = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    print(("  ok   " if ok else "  FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


class FakeRequest:
    """只带这几种属性的假请求（scheme / headers / base_url）。"""

    def __init__(self, scheme: str = "http", headers: dict | None = None,
                 base: str = "http://host:18098/"):
        self.url = type("U", (), {"scheme": scheme})()
        self.headers = headers or {}
        self.base_url = base


# ---------------------------------------------------------------- 1. 路径映射
RULES = [
    {"local": "/netdisk/CloudDrive", "alist": "/115", "cd2": ""},
    {"local": "/netdisk/CloudDrive/115/特别", "alist": "/vip"},
    {"local": "/mnt/local", "cd2": "/local"},
    {"local": "/no-target", "alist": ""},          # 只有 alist：cd2 应该查不到
]
path = "/netdisk/CloudDrive/115/新式毛片/目录019/a b#1.mp4"
check("最长前缀优先", stream_link.map_path("/netdisk/CloudDrive/115/特别/目录/a b#1.mp4",
                                        RULES, "alist") == "/vip/目录/a b#1.mp4")
check("普通前缀映射", stream_link.map_path("/netdisk/CloudDrive/x/y.mp4", RULES, "alist")
      == "/115/x/y.mp4")
check("空目标=去掉前缀", stream_link.map_path("/netdisk/CloudDrive/x/y.mp4", RULES, "cd2")
      == "/x/y.mp4")
check("只有其他模式的映射不串用",
      stream_link.map_path("/no-target/a.mp4", RULES, "cd2") is None)
check("没有命中返回 None", stream_link.map_path("/elsewhere/a.mp4", RULES, "alist") is None)
check("前缀不会误匹配同名前缀", stream_link.map_path("/netdisk/CloudDriveX/a.mp4", RULES, "alist")
      is None)
check("路径归一（补前导斜杠）", stream_link.map_path("netdisk/CloudDrive/x.mp4", RULES, "alist")
      == "/115/x.mp4")

# ---------------------------------------------------------------- 2. CD2 直链
url = stream_link.build_cd2_url("https://cd2.example.com:8081",
                                "/115/新 式/a b#1.mp4")
check("CD2 直链格式与 CD2 自己生成的一致",
      url == "https://cd2.example.com:8081/static/http/cd2.example.com:8081"
             "/False/%2F115%2F%E6%96%B0%20%E5%BC%8F%2Fa%20b%231.mp4", url)
check("CD2 直链去掉端口也能用",
      stream_link.build_cd2_url("http://cd2.local", "/x/y.mp4")
      == "http://cd2.local/static/http/cd2.local/False/%2Fx%2Fy.mp4")
check("Alist 路径编码保留斜杠",
      stream_link.encode_path("/115/新 式/a.mp4") == "/115/%E6%96%B0%20%E5%BC%8F/a.mp4",
      stream_link.encode_path("/115/新 式/a.mp4"))

# ---------------------------------------------------------------- 3. 签名 TTL
now = 1_800_000_000
signed = "https://cdn.example.com/a.mp4?sign=x&t=1800000900"
check("签名直链按 ?t= 缩短缓存", stream_link.dynamic_ttl(signed, now=now) == 900 - 300)
check("过期的时间戳压到 1 秒", stream_link.dynamic_ttl(
    "https://cdn/a?t=1800000100", now=now) == 1)
check("没有 t= 返回 0（用默认 TTL）",
      stream_link.dynamic_ttl("https://cdn/a.mp4?sign=x", now=now) == 0)

# ---------------------------------------------------------------- 4. 缓存
stream_link.clear_cache()
key = stream_link.cache_key("http://alist", "/115/a.mp4", "UA/1")
stream_link.cache_set(key, "https://cdn/a.mp4", 60)
check("缓存命中", stream_link.cache_get(key) == "https://cdn/a.mp4")
check("缓存按 UA 区分", stream_link.cache_get(
    stream_link.cache_key("http://alist", "/115/a.mp4", "UA/2")) == "")
check("换 Alist 地址立刻失效", stream_link.cache_get(
    stream_link.cache_key("http://alist2", "/115/a.mp4", "UA/1")) == "")
stream_link.cache_set(key, "https://cdn/a.mp4", 1)
time.sleep(1.1)
check("过期即失效", stream_link.cache_get(key) == "")
stream_link.cache_set("k", "https://cdn/b.mp4", 0)
check("TTL=0 不写缓存", stream_link.cache_get("k") == "")
stream_link.cache_set("k", "https://cdn/b.mp4", 60)
check("清空缓存返回条数", stream_link.clear_cache() == 1
      and stream_link.cache_stats()["entries"] == 0)

# ---------------------------------------------------------------- 5. 协议守卫
check("https 页面 + http 直链 = 不一致",
      stream_link.scheme_mismatch(FakeRequest("https"), "http://cdn/a.mp4"))
check("https 页面 + https 直链放行",
      not stream_link.scheme_mismatch(FakeRequest("https"), "https://cdn/a.mp4"))
check("http 页面 + https 直链放行（升级不算混合内容）",
      not stream_link.scheme_mismatch(FakeRequest("http"), "https://cdn/a.mp4"))
check("http 页面 + http 直链放行",
      not stream_link.scheme_mismatch(FakeRequest("http"), "http://cdn/a.mp4"))
check("反代后的 X-Forwarded-Proto 生效",
      stream_link.scheme_mismatch(FakeRequest("http", {"x-forwarded-proto": "https"}),
                                  "http://cdn/a.mp4"))
check("Forwarded 带逗号只取第一段",
      stream_link.page_scheme(FakeRequest("http", {"x-forwarded-proto": "https, http"}))
      == "https")
check("非 http(s) 协议按 http 处理",
      stream_link.page_scheme(FakeRequest("ftp")) == "http")

# ---------------------------------------------------------------- 5b. 基址选择
S = FakeSettings(CD2_URL="https://cd2.example.com:8081",
                 CD2_URL_HTTP="http://sjp.local:19798")
bases = stream_link.cd2_bases(S)
check("两条基址都列出（主地址在前）",
      [b["url"] for b in bases] == ["https://cd2.example.com:8081", "http://sjp.local:19798"],
      str(bases))
check("基址各自带 scheme", [b["scheme"] for b in bases] == ["https", "http"])
check("重复地址只留一条",
      len(stream_link.cd2_bases(FakeSettings(
          CD2_URL="http://cd2.local:19798/", CD2_URL_HTTP="http://cd2.local:19798"))) == 1)
base, info = stream_link.choose_base(S, "http")
check("http 访问挑 http 基址",
      (base or {}).get("url") == "http://sjp.local:19798"
      and info["scheme_match"] is True, str(info))
base, info = stream_link.choose_base(S, "https")
check("https 访问挑 https 基址",
      (base or {}).get("url") == "https://cd2.example.com:8081"
      and info["scheme_match"] is True, str(info))
base, info = stream_link.choose_base(FakeSettings(CD2_URL="https://cdn.example.com:8081"), "http")
check("只有 https 基址时 http 访问退回它（升级不算混合内容）",
      (base or {}).get("url") == "https://cdn.example.com:8081" and info["scheme_match"] is False
      and "改用 https" in info["reason"], str(info))
base, info = stream_link.choose_base(FakeSettings(), "https")
check("没配基址返回 None + 原因", base is None and "还没配" in info["reason"])
targets = stream_link.cd2_targets(S, "/115/a.mp4")
check("两种协议各自按自己的基址拼直链",
      targets["http"]["url"] == "http://sjp.local:19798/static/http/sjp.local:19798"
                                 "/False/%2F115%2Fa.mp4"
      and targets["https"]["url"] == "https://cd2.example.com:8081/static/http"
                                     "/cd2.example.com:8081/False/%2F115%2Fa.mp4",
      str(targets.get("http", {}).get("url")))

# ---------------------------------------------------------------- 5c. 混合内容策略
check("默认策略 = 照样给直链", stream_link.mixed_policy(FakeSettings()) == "direct")
check("策略可切回落转发",
      not stream_link.allow_mixed(FakeSettings(STREAM_MIXED_CONTENT="proxy")))
check("非法策略回落 direct",
      stream_link.mixed_policy(FakeSettings(STREAM_MIXED_CONTENT="nope")) == "direct")
check("https 页面 + http 直链：direct 仍 302",
      stream_link.should_redirect(FakeRequest("https"),
                                  FakeSettings(STREAM_MIXED_CONTENT="direct"), "http://cdn/a.mp4"))
check("https 页面 + http 直链：proxy 回落",
      not stream_link.should_redirect(FakeRequest("https"),
                                      FakeSettings(STREAM_MIXED_CONTENT="proxy"), "http://cdn/a.mp4"))
check("https 页面 + https 直链照旧 302",
      stream_link.should_redirect(FakeRequest("https"), FakeSettings(), "https://cdn/a.mp4"))
check("http 页面 + http 直链照旧 302",
      stream_link.should_redirect(FakeRequest("http"), FakeSettings(), "http://cdn/a.mp4"))
check("空直链不给 302", not stream_link.should_redirect(FakeRequest("http"), FakeSettings(), ""))

# ---------------------------------------------------------------- 5d. 动态主机（同机部署）
DYN = FakeSettings(CD2_URL="https://cd2.example.com:8081", CD2_URL_HTTP="http://{host}:19798")
check("Host 头里的端口被剥掉",
      stream_link.request_host(FakeRequest("http", {"host": "sjp.local:18098"})) == "sjp.local")
check("IPv6 Host 保留方括号",
      stream_link.request_host(FakeRequest("http", {"host": "[fe80::1]:18098"})) == "[fe80::1]")
check("X-Forwarded-Host 优先于 Host",
      stream_link.request_host(FakeRequest("http", {"host": "127.0.0.1:18098",
                                                    "x-forwarded-host": "nas.lan:18098"})) == "nas.lan")
check("没有 Host 头时取 base_url",
      stream_link.request_host(type("R", (), {"headers": {}, "base_url": "http://10.0.0.5:18098/"})())
      == "10.0.0.5")
check("没有 request 时主机为空", stream_link.request_host(None) == "")
check("只填端口展开成 http://<请求主机>:<端口>",
      stream_link.expand_base("19798", "sjp.local") == "http://sjp.local:19798")
check("带冒号的端口写法也认",
      stream_link.expand_base(":19798", "nas.lan") == "http://nas.lan:19798")
check("{host} 占位符按请求主机替换",
      stream_link.expand_base("http://{host}:19798", "10.0.0.5") == "http://10.0.0.5:19798")
check("完整地址不做替换",
      stream_link.expand_base("http://cdn.local:19798", "10.0.0.5") == "http://cdn.local:19798")
check("拿不到主机时动态基址视为不可用",
      stream_link.expand_base("http://{host}:19798", "") == ""
      and stream_link.expand_base("19798", "") == "")
dyn_bases = stream_link.cd2_bases(DYN, FakeRequest("http", {"host": "sjp.local:18098"}))
check("动态基址按请求主机展开",
      [b["url"] for b in dyn_bases] == ["https://cd2.example.com:8081",
                                        "http://sjp.local:19798"], str(dyn_bases))
check("展开后的基址标记 dynamic + 保留模板",
      dyn_bases[1]["dynamic"] is True and dyn_bases[1]["template"] == "http://{host}:19798")
check("换个主机就是另一条直链",
      stream_link.cd2_bases(DYN, FakeRequest("http", {"host": "nas.lan:18098"}))[1]["url"]
      == "http://nas.lan:19798")
check("拿不到主机时只剩静态那一条",
      [b["key"] for b in stream_link.cd2_bases(DYN)] == ["CD2_URL"])
base, info = stream_link.choose_base(DYN, "http", FakeRequest("http", {"host": "nas.lan:18098"}))
check("动态基址参与协议选择",
      (base or {}).get("url") == "http://nas.lan:19798" and info["scheme_match"] is True)
dyn_targets = stream_link.cd2_targets(DYN, "/115/a.mp4",
                                     FakeRequest("http", {"host": "10.0.0.5:18098"}))
check("试算的 http 直链跟着主机走",
      dyn_targets["http"]["url"] == "http://10.0.0.5:19798/static/http/10.0.0.5:19798/False/%2F115%2Fa.mp4",
      str(dyn_targets.get("http", {}).get("url")))

# ---------------------------------------------------------------- 6. 模式解析
for raw, want in [("cd2", "cd2"), ("ALIST", "alist"), ("proxy", "proxy"),
                  ("redirect", "redirect"), ("", "redirect"), ("bogus", "redirect")]:
    check(f"模式 {raw or '（空）'} → {want}", stream_link.mode_of(FakeSettings(STREAM_MODE=raw)) == want)

# ---------------------------------------------------------------- 7. 配置写入口径
cleaned = _validate_stream_path_map([
    {"local": "/a/", "alist": "/x/", "cd2": "", "junk": "drop"},
    {"local": "/a/b", "cd2": "/y"},
])
check("写入口径只保留 local/alist/cd2",
      cleaned == [{"local": "/a/b", "cd2": "/y"},
                  {"local": "/a", "alist": "/x", "cd2": ""}], str(cleaned))
check("写入口径按前缀长度降序", [r["local"] for r in cleaned] == ["/a/b", "/a"])
for bad, label in [([{"local": "a", "cd2": ""}], "local 不以 / 开头"),
                   ([{"local": "/a"}], "没有任何目标路径"),
                   ([{"local": "/a", "cd2": "/y"}, {"local": "/a", "alist": "/z"}], "local 重复")]:
    try:
        _validate_stream_path_map(bad)
        check(f"写入口径拒绝：{label}", False, "没有抛错")
    except ValueError:
        check(f"写入口径拒绝：{label}", True)
check("写入口径接受 JSON 文本",
      _validate_stream_path_map('[{"local": "/a", "cd2": ""}]') == [{"local": "/a", "cd2": ""}])

# -------- 7b. CD2 基址写入口径（协议/主机决定直链，漏了就拼出相对地址）
from stashtool.settings import _validate_stream_base  # noqa: E402
check("基址去尾斜杠",
      _validate_stream_base("CD2_URL", "https://cd2.example.com:8081/")
      == "https://cd2.example.com:8081")
check("空基址允许（等于「没配」）", _validate_stream_base("CD2_URL_HTTP", "  ") == "")
check("http 基址允许 http://",
      _validate_stream_base("CD2_URL_HTTP", "http://sjp.local:19798")
      == "http://sjp.local:19798")
for bad, label in [("cd2.example.com:8081", "漏协议"),
                   ("https:///x", "缺主机"),
                   ("https://cd2.example.com/sub", "带路径"),
                   ("https://cd2.example.com?x=1", "带查询串")]:
    try:
        _validate_stream_base("CD2_URL", bad)
        check(f"基址拒绝：{label}", False, "没有抛错")
    except ValueError:
        check(f"基址拒绝：{label}", True)
try:
    _validate_stream_base("CD2_URL_HTTP", "https://cd2.example.com:8081")
    check("http 栏拒绝 https 地址（该填到主地址）", False, "没有抛错")
except ValueError:
    check("http 栏拒绝 https 地址（该填到主地址）", True)
check("局域网栏只填端口归一成 http://{host}:<端口>",
      _validate_stream_base("CD2_URL_HTTP", "19798") == "http://{host}:19798")
check("局域网栏认 :端口 写法",
      _validate_stream_base("CD2_URL_HTTP", ":19798") == "http://{host}:19798")
try:
    _validate_stream_base("CD2_URL_HTTP", "70000")
    check("端口越界被拒绝", False, "没有抛错")
except ValueError:
    check("端口越界被拒绝", True)
check("{host} 占位符可以写进基址",
      _validate_stream_base("CD2_URL_HTTP", "http://{host}:19798") == "http://{host}:19798"
      and _validate_stream_base("CD2_URL", "https://{host}:8081") == "https://{host}:8081")



# ---------------------------------------------------------------- 8. 配置默认值
tmp = Path("/tmp/stashtool-verify-stream-link")
tmp.mkdir(exist_ok=True)
(tmp / "config.json").write_text("{}", encoding="utf-8")
store = Settings(str(tmp))
check("默认模式是 redirect", store.get("STREAM_MODE") == "redirect")
check("默认缓存 3600", store.get("STREAM_LINK_TTL") == 3600)
check("默认没有映射规则", store.get("STREAM_PATH_MAP") == [])
check("默认没有 http 基址", store.get("CD2_URL_HTTP") == "")
check("默认混合内容策略 = direct", store.get("STREAM_MIXED_CONTENT") == "direct")
store.update({"STREAM_PATH_MAP": [{"local": "/netdisk/CloudDrive", "cd2": ""}],
              "STREAM_MODE": "cd2"})
check("保存后读回", store.get("STREAM_MODE") == "cd2"
      and store.get("STREAM_PATH_MAP") == [{"local": "/netdisk/CloudDrive", "cd2": ""}])
try:
    store.update({"STREAM_MODE": "nope"})
    check("非法模式被拒绝", False, "没有抛错")
except ValueError:
    check("非法模式被拒绝", True)

print()
if FAILS:
    print(f"== {CHECKS - len(FAILS)}/{CHECKS} 通过，{len(FAILS)} 条失败")
    for name in FAILS:
        print("   -", name)
    sys.exit(1)
print(f"== {CHECKS}/{CHECKS} 通过")
