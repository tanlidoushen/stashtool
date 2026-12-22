"""下载后端适配器：CD2 / PikPak 客户端的获取与生命周期（manager 不再自持连接态）。

此前 `DownloadManager.cd2` 自己缓存 (address, token) 并 close/重建，`stop()` 再手工清理
`_cd2_client/_cd2_key`；测试只能 `type(manager).cd2 = property(...)` 覆盖类属性。
现在：
- `BackendClients(settings)` 负责 `.cd2`（配置变化自动换新并关旧 channel）与
  `.pikpak`（按 `DOWNLOAD_PIKPAK_CLI` 构造），`close()` 统一释放；
- `DownloadManager(settings, backends=...)` 可注入替身 —— 测试不再改类属性；
- `manager.cd2` / `manager.pikpak` 保留为指向 clients 的只读属性，旧调用方不变。
"""
from __future__ import annotations

from typing import Optional, Tuple

from .cd2 import CD2Client
from .pikpak import PikPakCLI


class BackendClients:
    """下载后端客户端工厂（配置驱动、可替换）。"""

    def __init__(self, settings):
        self.settings = settings
        self._cd2_client: Optional[CD2Client] = None
        self._cd2_key: Optional[Tuple[str, str]] = None

    def _setting(self, key: str, default: str = "") -> str:
        try:
            value = self.settings.get(key)
        except Exception:  # noqa: BLE001 —— 字段还没进 schema 时给默认值
            return default
        return default if value in (None, "") else str(value)

    @property
    def cd2(self) -> CD2Client:
        """进程级缓存的 CD2 客户端（配置改了自动换新并关旧 channel）。"""
        address = self._setting("CD2_GRPC", "127.0.0.1:19798")
        token = self._setting("CD2_TOKEN", "")
        key = (address, token)
        if self._cd2_client is None or self._cd2_key != key:
            self.close()
            self._cd2_client = CD2Client(address, token, timeout=30)
            self._cd2_key = key
        return self._cd2_client

    @property
    def pikpak(self) -> PikPakCLI:
        return PikPakCLI(self._setting("DOWNLOAD_PIKPAK_CLI", "pikpaktui"))

    def close(self) -> None:
        if self._cd2_client is not None:
            try:
                self._cd2_client.close()
            finally:
                self._cd2_client = None
                self._cd2_key = None
