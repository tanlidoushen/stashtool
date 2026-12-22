"""下载管理（磁力 → CD2/115 离线 → PikPak 兜底 → 本地复制 → 115 归档）。

模块分工：
- `torrent.py`  .torrent 字节（内存里）→ infoHash / 名称 / 体积 / magnet
- `cd2.py`      CloudDrive2 gRPC（离线下载、列目录、复制、删除）
- `pikpak.py`   pikpaktui CLI 适配（离线提交、任务列表、目录列表）
- `store.py`    SQLite 台账（任务 + 事件流水）
- `manager.py`  状态机与调度循环（30 秒轮询 / 5 分钟兜底 / 离线超时降级 / cron 复核）
- `api.py`      管理 API（`/admin/api/downloads/**`）
"""
from .store import DownloadStore, Task  # noqa: F401
from .manager import DownloadManager, bind, of  # noqa: F401
from .api import build_downloads_router  # noqa: F401

__all__ = ["DownloadStore", "Task", "DownloadManager", "bind", "of",
           "build_downloads_router"]
