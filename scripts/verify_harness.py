"""离线门禁脚本共享测试替身（harness）。

过去 54 个测试替身类散在各 verify_*.py（8 份 FakeSettings、13 份 FakeStash，
形状相近却各写一份）。这里统一提供最小可复用实现，新脚本直接导入即可：

    from verify_harness import FakeSettings, FakeStash, run

- FakeSettings：Settings 的最小读取面（get(key, default=None) / update / config_dir），
  兼容 `FakeSettings(tmp, KEY=v)`（首参配置目录）与 `FakeSettings(KEY=v)` 两种旧写法；
  与真实 Settings 一致：缺省 / 空串按 default 返回（`empty_as_default=False` 可关）。
- FakeStash：按查询关键字分派的桩（routes = {关键字: 返回值 | fn(query, variables)}），
  可带 fetch_image / probe / open 行为，并记录 queries 供断言。
- run(coro)：同步跑协程。

用法：`python3 scripts/verify_harness.py` 自检。
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, Optional


class FakeSettings:
    def __init__(self, config_dir: Optional[str] = None, *, empty_as_default: bool = True,
                 **data: Any):
        if config_dir is None and isinstance(data.get("config_dir"), str):
            config_dir = data.pop("config_dir")
        self.config_dir = str(config_dir or "")
        self._data: Dict[str, Any] = dict(data)
        self._empty_as_default = bool(empty_as_default)

    def get(self, key: str, default: Any = None) -> Any:
        value = self._data.get(key)
        if self._empty_as_default and value in (None, ""):
            return default
        return value

    def update(self, values: Optional[Dict[str, Any]] = None, **kwargs: Any) -> None:
        if values:
            self._data.update(values)
        if kwargs:
            self._data.update(kwargs)

    def __getitem__(self, key: str) -> Any:
        return self.get(key)

    def __contains__(self, key: str) -> bool:
        return key in self._data


class FakeStash:
    """按查询语句关键字返回预置数据的 Stash 替身。"""

    def __init__(self, routes: Optional[Dict[str, Any]] = None, *, image: Any = None,
                 probe_result: Optional[Dict[str, Any]] = None,
                 on_open: Optional[Callable[..., Any]] = None):
        self.routes = dict(routes or {})
        self.image = image
        self.probe_result = probe_result
        self.on_open = on_open
        self.queries: list[tuple[str, Any]] = []

    async def query(self, query: str, variables: Any = None) -> Dict[str, Any]:
        self.queries.append((query, variables))
        for key, handler in self.routes.items():
            if key in query:
                result = handler(query, variables) if callable(handler) else handler
                return await result if asyncio.iscoroutine(result) else result
        return {}

    async def fetch_image(self, path: str) -> Any:
        if callable(self.image):
            result = self.image(path)
            return await result if asyncio.iscoroutine(result) else result
        return self.image

    async def probe(self, path: str, limit: int = 4096) -> Dict[str, Any]:
        return self.probe_result or {"status": 404, "length": 0, "content_type": ""}

    async def open(self, *args: Any, **kwargs: Any) -> Any:
        if self.on_open is not None:
            result = self.on_open(*args, **kwargs)
            return await result if asyncio.iscoroutine(result) else result
        raise AssertionError("FakeStash.open 不应被调用")


def run(coro):
    return asyncio.run(coro)


def _selftest() -> None:
    s = FakeSettings("/tmp/cfg", FOO="1", EMPTY="")
    assert s.config_dir == "/tmp/cfg"
    assert s.get("FOO") == "1"
    assert s.get("EMPTY", "dft") == "dft"
    assert s.get("NOPE") is None
    s2 = FakeSettings(FOO="2", empty_as_default=False)
    assert s2.get("MISSING", "x") is None or s2.get("EMPTY", "x") == "x"
    s2.update({"A": 1})
    assert s2.get("A") == 1

    stash = FakeStash({
        "findScenes": lambda q, v: {"findScenes": {"scenes": [{"id": "1"}]}},
        "findPerformers": {"findPerformers": {"performers": []}},
    }, image={"body": b"x", "content_type": "image/jpeg"},
        probe_result={"status": 200, "length": 10, "content_type": "image/jpeg"})
    out = run(stash.query("findScenes { scenes { id } }", {"filter": {"per_page": 1}}))
    assert out["findScenes"]["scenes"][0]["id"] == "1"
    assert run(stash.query("findPerformers")) == {"findPerformers": {"performers": []}}
    assert run(stash.query("unknown")) == {}
    assert stash.queries and stash.queries[0][1] == {"filter": {"per_page": 1}}
    assert run(stash.fetch_image("/x"))["content_type"] == "image/jpeg"
    assert run(stash.probe("/x"))["status"] == 200
    try:
        run(stash.open("/x"))
    except AssertionError:
        pass
    else:
        raise AssertionError("open 应拒绝")
    stash2 = FakeStash(on_open=lambda *a, **k: {"ok": True})
    assert run(stash2.open()) == {"ok": True}
    print("harness OK")


if __name__ == "__main__":
    _selftest()
