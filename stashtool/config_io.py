"""配置文件落盘 adapter：读容错 / 原子写 / 备份 / 密钥掩码。

所有 JSON 配置（config.json / bridges.json / customcssjs.json）都经这里读写：
- `load_json`：文件缺失或损坏（JSON 解析失败）都回 fallback，不让进程/页面挂掉；
  `quarantine=True` 时把损坏文件另存成 `<path>.broken.<ts>` 再放弃（只给主配置用）；
- `atomic_write`：先写 `<path>.tmp` 再 `os.replace`，半个文件不会留在盘上；
  `backup=True` 时在替换前把旧文件复制成 `<path>.bak`；
- `MASK`：管理接口对密钥字段的统一掩码（读出来显示成它，收到它表示「没改」）。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any

MASK = "******"


def load_json(path: str, fallback: Any = None, *, quarantine: bool = False) -> Any:
    """读取 JSON；文件缺失或损坏返回 fallback（损坏时可选隔离副本）。"""
    value = fallback() if callable(fallback) else fallback
    if not os.path.isfile(path):
        return value
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001 —— 配置读不出来按 fallback 走，不让调用方挂掉
        if quarantine:
            try:
                shutil.copy2(path, "%s.broken.%d" % (path, int(time.time())))
            except OSError:
                pass
        return value


def atomic_write(path: str, data: Any, *, indent: int = 2, sort_keys: bool = False,
                 backup: bool = False) -> None:
    """临时文件 + os.replace 原子落盘；backup=True 时先把旧文件复制成 .bak。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=indent, sort_keys=sort_keys)
    if backup and os.path.exists(path):
        shutil.copy2(path, path + ".bak")
    os.replace(tmp, path)
