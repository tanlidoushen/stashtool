"""收藏标签（`{config}/stashdb/fav-tags.json`）。

形状与 Go 侧 `favTagStore` 一致：`[{id, name, addedAt}]`，按 `id` 去重，原子写
（`Store.write_json` 内部就是 tmp + rename），文件损坏/不存在都回退空列表——
收藏只是便利功能，坏一个 JSON 不该把整页标签下拉带崩。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

log = logging.getLogger("stashtool.stashdb.favtags")


def _now() -> int:
    return int(time.time())


class FavTagStore:
    """进程级收藏标签存储。`runtime` 提供 `store`（磁盘布局）与 `settings`。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self._tags: Optional[List[Dict[str, Any]]] = None

    # ---------------------------------------------------------------- 基础
    @property
    def path(self):
        return self.runtime.store.fav_tags_path

    def _load(self) -> List[Dict[str, Any]]:
        data = self.runtime.store.read_json(self.path, [])
        out: List[Dict[str, Any]] = []
        seen = set()
        if isinstance(data, list):
            for row in data:
                if not isinstance(row, dict):
                    continue
                tid = str(row.get("id") or "").strip()
                if not tid or tid in seen:
                    continue
                seen.add(tid)
                try:
                    added_at = int(row.get("addedAt") or 0)
                except (TypeError, ValueError):
                    added_at = 0
                out.append({
                    "id": tid,
                    "name": str(row.get("name") or ""),
                    "addedAt": added_at,
                })
        elif data not in (None, [], {}):
            log.warning("[stashdb] 收藏标签文件格式异常（%s），回退空列表", self.path)
        self._tags = out
        return out

    def _ensure(self) -> List[Dict[str, Any]]:
        if self._tags is None:
            return self._load()
        return self._tags

    def _save(self, tags: List[Dict[str, Any]]) -> None:
        self.runtime.store.write_json(self.path, tags)

    # ---------------------------------------------------------------- 读写
    def all(self) -> List[Dict[str, Any]]:
        """当前收藏（返回副本，调用方改不到内部状态）。"""
        return [dict(tag) for tag in self._ensure()]

    async def add(self, tag_id: str, name: str = "") -> List[Dict[str, Any]]:
        """追加一条；同 id 已存在时原样返回（不刷新 addedAt，与 Go 一致）。"""
        tid = str(tag_id or "").strip()
        if not tid:
            return self.all()
        tags = self._ensure()
        for tag in tags:
            if tag["id"] == tid:
                return [dict(t) for t in tags]
        tags.append({"id": tid, "name": str(name or ""), "addedAt": _now()})
        self._save(tags)
        return [dict(t) for t in tags]

    async def remove(self, tag_id: str) -> List[Dict[str, Any]]:
        """按 id 移除；不存在也返回当前列表（幂等，前端重复点删除不会报错）。"""
        tid = str(tag_id or "").strip()
        tags = self._ensure()
        if not tid or not any(tag["id"] == tid for tag in tags):
            return [dict(t) for t in tags]
        tags[:] = [tag for tag in tags if tag["id"] != tid]
        self._save(tags)
        return [dict(t) for t in tags]
