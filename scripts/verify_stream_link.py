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


class FakeSettings:
    def __init__(self, **kw):
        self._d = kw

    def get(self, key):
        return self._d.get(key)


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

# ---------------------------------------------------------------- 8. 配置默认值
tmp = Path("/tmp/stashtool-verify-stream-link")
tmp.mkdir(exist_ok=True)
(tmp / "config.json").write_text("{}", encoding="utf-8")
store = Settings(str(tmp))
check("默认模式是 redirect", store.get("STREAM_MODE") == "redirect")
check("默认缓存 3600", store.get("STREAM_LINK_TTL") == 3600)
check("默认没有映射规则", store.get("STREAM_PATH_MAP") == [])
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
