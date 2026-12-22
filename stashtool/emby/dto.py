"""Stash 对象 → Emby 形状的小工具。

历史的 scene_dto / folder_dto 已无调用方（当前映射统一走 mapping/*、compat.py），
这里只保留仍在使用的 `stable_guid`（同步/注入场景下库 id → GUID）。
"""
from __future__ import annotations

import hashlib


def stable_guid(raw: str) -> str:
    return hashlib.md5(raw.encode("utf-8")).hexdigest()
