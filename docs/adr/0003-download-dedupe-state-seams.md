# 下载后端与重复检测各自收口到状态入口

CD2 / PikPak 客户端的生命周期（配置变化自动重建并关闭旧连接）归 `downloads/backends.py` 的 `BackendClients`，`DownloadManager` 构造时可注入替身；重复检测的缓存、忽略清单与重扫统一从 `DuplicateScanner` 的 `report / ignore / stats_for / find_group / refresh_after_delete` 进入，API 层不再拼自由函数与模块级状态。

**Consequences**：测试不再用 `type(manager).cd2 = property(...)` 改类属性，也不需要理解自由函数的调用顺序；新增后台或重复检测动作时先扩这个 interface。下载状态机的步骤分派与阶段判定也收口到 `downloads/pipeline.py`：`STAGES` 显式映射状态→阶段处理函数，阶段路由（`after_copy_route` / `poll_copy_route` / `poll_classify_route` / `download_winner` / `copy_expect`）为纯函数可独立单测。
