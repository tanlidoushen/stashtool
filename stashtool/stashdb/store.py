"""StashDB 本地化：磁盘布局与原子读写。

```
{config}/stashdb/
  session.json
  fav-tags.json
  quick-tags/<key>.jsonl  <key>.meta.json
  cache/windows/<md5>.json
  cache/images/<sha1>.<ext>  <sha1>.json
  cache/performer-full/<sha1>.json
```
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

log = logging.getLogger("stashtool.stashdb.store")


class Store:
    """配置目录下的 stashdb 子树。所有写入 tmp + rename，重启可安全中断。"""

    def __init__(self, settings):
        self.settings = settings
        config_dir = getattr(settings, "config_dir", None) or os.getcwd()
        self.root = Path(config_dir) / "stashdb"

    # -- 目录
    def sub(self, *parts: str) -> Path:
        path = self.root.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def session_path(self) -> Path:
        return self.root / "session.json"

    @property
    def fav_tags_path(self) -> Path:
        return self.root / "fav-tags.json"

    @property
    def quick_dir(self) -> Path:
        return self.sub("quick-tags")

    @property
    def window_dir(self) -> Path:
        return self.sub("cache", "windows")

    @property
    def image_dir(self) -> Path:
        return self.sub("cache", "images")

    # -- json
    @staticmethod
    def read_json(path: Path, default: Any = None) -> Any:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return default
        except Exception as exc:  # 损坏的文件不该让调用方崩
            log.warning("读取 %s 失败：%s", path, exc)
            return default

    @staticmethod
    def write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    # -- 二进制
    @staticmethod
    def read_bytes(path: Path) -> Optional[bytes]:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            log.warning("读取 %s 失败：%s", path, exc)
            return None

    @staticmethod
    def write_bytes(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    # -- 维护
    def cleanup_tmp(self) -> int:
        """启动清理残留 tmp（被中断的写入）。"""
        removed = 0
        if not self.root.exists():
            return 0
        for path in self.root.rglob("*.tmp"):
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def enforce_capacity(self, directory: Path, max_bytes: int,
                         suffix: Optional[str] = None) -> int:
        """按 mtime 删最旧直到低于上限。`suffix` 给定时只统计该后缀。"""
        if max_bytes <= 0 or not directory.exists():
            return 0
        files: List[tuple[float, int, Path]] = []
        total = 0
        for path in directory.iterdir():
            if not path.is_file():
                continue
            if suffix and not path.name.endswith(suffix):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, path))
            total += st.st_size
        if total <= max_bytes:
            return 0
        files.sort()
        removed = 0
        for _mtime, size, path in files:
            if total <= max_bytes:
                break
            try:
                path.unlink()
                total -= size
                removed += 1
            except OSError:
                continue
        return removed

    def clear(self, kind: str = "all") -> Dict[str, int]:
        """清理缓存/语料目录，返回各类删除条数。"""
        out: Dict[str, int] = {}
        targets = []
        if kind in ("images", "all"):
            targets.append(("images", self.root / "cache" / "images"))
        if kind in ("windows", "all"):
            targets.append(("windows", self.root / "cache" / "windows"))
        if kind in ("performer", "all"):
            targets.append(("performer", self.root / "cache" / "performer-full"))
        if kind in ("quick", "all"):
            targets.append(("quick", self.quick_dir))
        for name, directory in targets:
            count = 0
            if directory.exists():
                for path in directory.iterdir():
                    if path.is_file() or path.is_dir():
                        try:
                            if path.is_dir():
                                shutil.rmtree(path)
                            else:
                                path.unlink()
                            count += 1
                        except OSError:
                            pass
            out[name] = count
        return out


def safe_key(key: str) -> str:
    """语料文件名：只允许 [a-z0-9_-]，其余替换成 _。"""
    return "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in key.lower())


def now() -> int:
    return int(time.time())


def iter_files(directory: Path, suffixes: Iterable[str]) -> List[Path]:
    if not directory.exists():
        return []
    wanted = tuple(suffixes)
    return [p for p in directory.iterdir() if p.is_file() and p.name.endswith(wanted)]
