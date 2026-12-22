"""Emby 媒体/图片缓存（TTL / LRU / 负缓存统一实现）。

此前各端点各写一套 `{key: (时间戳, 值)}` 的读写、过期与容量清理；现在逻辑只在
`TTLCache`，模块底部给出共用实例（router 图片 / 兜底图、media 帧与 sprite/vtt/marker、
库封面、avdb/javdb 列表、目录树）。调用方只管 `get` / `put(ttl=…)` / `pop` / `clear`。
"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Callable, Hashable, Optional

_UNSET = object()


def approx_size(value: Any) -> int:
    """缓存值内存估算：PIL Image 按 w*h*bands，bytes/容器按 len。"""
    if hasattr(value, "size") and hasattr(value, "getbands"):
        try:
            return value.size[0] * value.size[1] * len(value.getbands())
        except Exception:  # noqa: BLE001
            pass
    try:
        return len(value)
    except Exception:  # noqa: BLE001
        return 1024


class TTLCache:
    """带 TTL 的映射；可选 LRU 条目上限与字节预算（超限时淘汰最久未用）。

    - `default_ttl`：`put` 未显式给 `ttl` 时使用；`None`/0 = 永不过期；
    - `ttl=0` 传给 `put` 同样表示「永不过期」；要「不缓存」就别 put；
    - `max_bytes` 存在时按 `sizer` 估算总量，替换同名键会先扣旧值。
    """

    def __init__(self, *, default_ttl: Optional[float] = None,
                 max_entries: Optional[int] = None, max_bytes: Optional[int] = None,
                 sizer: Optional[Callable[[Any], int]] = None,
                 clock: Callable[[], float] = time.time):
        self.default_ttl = default_ttl
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._sizer = sizer or approx_size
        self._clock = clock
        self._data: "OrderedDict[Hashable, tuple]" = OrderedDict()
        self._bytes = 0

    def __len__(self) -> int:
        return len(self._data)

    def clear(self) -> None:
        self._data.clear()
        self._bytes = 0

    def get(self, key: Hashable, default: Any = None) -> Any:
        entry = self._data.get(key)
        if entry is None:
            return default
        expires, value = entry
        if expires is not None and self._clock() >= expires:
            self.pop(key)
            return default
        self._data.move_to_end(key)
        return value

    def put(self, key: Hashable, value: Any, *, ttl: Any = _UNSET) -> None:
        eff = self.default_ttl if ttl is _UNSET else ttl
        expires = None if not eff else self._clock() + float(eff)
        if key in self._data:
            self.pop(key)
        self._data[key] = (expires, value)
        if self.max_bytes is not None:
            self._bytes += self._sizer(value)
        self._trim()

    def pop(self, key: Hashable, default: Any = None) -> Any:
        entry = self._data.pop(key, None)
        if entry is None:
            return default
        if self.max_bytes is not None:
            self._bytes -= self._sizer(entry[1])
        return entry[1]

    def prune(self) -> int:
        """清掉全部已过期条目，返回清理条数。"""
        now = self._clock()
        stale = [key for key, (expires, _value) in self._data.items()
                 if expires is not None and expires <= now]
        for key in stale:
            self.pop(key)
        return len(stale)

    def _trim(self) -> None:
        if self.max_entries is not None:
            while len(self._data) > self.max_entries:
                _key, (_expires, value) = self._data.popitem(last=False)
                if self.max_bytes is not None:
                    self._bytes -= self._sizer(value)
        if self.max_bytes is not None:
            while self._bytes > self.max_bytes and self._data:
                _key, (_expires, value) = self._data.popitem(last=False)
                self._bytes -= self._sizer(value)


# ---- 共用实例（一个概念一处 TTL / 容量口径） ----
image_cache = TTLCache()                                         # router 原图/整形图（TTL=IMAGE_CACHE_TTL_HOURS，put 时给）
fallback_cache = TTLCache(default_ttl=120, max_entries=512)     # 兜底文字卡负缓存（120s + 512 条）

frame_cache = TTLCache(default_ttl=3600, max_bytes=96 * 1024 * 1024, sizer=approx_size)
sprite_info_cache = TTLCache(default_ttl=3600)
vtt_cache = TTLCache(default_ttl=3600)
marker_cache = TTLCache(default_ttl=3600)

card_cache = TTLCache(default_ttl=24 * 60 * 60)                 # 库封面（APNG/兜底）

avdb_gallery_cache = TTLCache(max_entries=500)                  # avdb 剧照（命中/未命中不同 TTL，put 时给）
avdb_stills_cache = TTLCache(max_entries=300)                   # avdb 演员写真
stash_stills_cache = TTLCache(max_entries=300)                  # Stash 备用写真
javdb_movie_cache = TTLCache(max_entries=300)                   # scene → javdb 影片（含负缓存，put 时给）
javdb_reviews_cache = TTLCache(default_ttl=1800, max_entries=300)
javdb_lists_cache = TTLCache(default_ttl=1800, max_entries=300)

folder_cache = TTLCache(default_ttl=600, max_entries=64, clock=time.monotonic)  # 目录树扫描
theme_info_cache = TTLCache(default_ttl=600, max_entries=512)      # 详情页主题预览信息
theme_ticks_cache = TTLCache(default_ttl=6 * 3600, max_entries=512)  # 预览片时长
