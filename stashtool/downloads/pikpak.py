"""PikPak 适配：调 pikpaktui 的命令行（CLI 是它的一等公民）。

- 提交离线：`offline -J --to <目录> <磁力>` → `[{"ok":true,"task":{...}}]`
- 看任务：`tasks -J`（0.0.71 起是单个 JSON 数组，字段 id/name/phase/progress/file_size）
- 列目录：`ls -J <目录>`（同上；`kind` 是 `Folder`/`File`，`size` 是字节数）

登录态由 `login.toml` 决定（默认 `~/.config/pikpaktui/`）。stashtool 里要么把那份
配置目录挂进容器，要么用 `PIKPAK_CLI=docker exec pikpaktui pikpaktui` 转给别的容器。

所有调用都是阻塞子进程，异步侧用 `asyncio.to_thread` 包（manager.py）。
"""
from __future__ import annotations

import json
import logging
import re
import shlex
import subprocess
from typing import Any, Dict, List, Optional

log = logging.getLogger("stashtool.downloads.pikpak")

DONE = {"PHASE_TYPE_COMPLETE"}
FAILED = {"PHASE_TYPE_ERROR", "PHASE_TYPE_FAILED"}


class PikPakError(RuntimeError):
    """CLI 不存在 / 未登录 / 上游报错。"""


class PikPakCLI:
    def __init__(self, cli: str = "pikpaktui", timeout: float = 120.0):
        self.argv = shlex.split(cli or "pikpaktui")
        self.timeout = float(timeout or 120.0)

    # ---------------------------------------------------------------- 执行
    def _run(self, args: List[str], timeout: Optional[float] = None) -> str:
        cmd = [*self.argv, *args]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=timeout or self.timeout)
        except FileNotFoundError as exc:
            raise PikPakError(f"找不到 pikpaktui（{self.argv[0]}）：请把二进制装进容器或用 "
                              f"PIKPAK_CLI=docker exec <容器> pikpaktui 转发") from exc
        except subprocess.TimeoutExpired as exc:
            raise PikPakError(f"pikpaktui {' '.join(args)} 超时") from exc
        output = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            text = output.strip()[:400] or f"退出码 {proc.returncode}"
            if "AccessProhibited" in text or "signin failed" in text:
                raise PikPakError("PikPak 登录失效（AccessProhibited）：请带代理重新 login")
            raise PikPakError(text)
        return output

    def _json(self, args: List[str], timeout: Optional[float] = None) -> Any:
        output = self._run(args, timeout=timeout)
        text = output.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # 0.0.58 那种「多页拼接对象」：逐个 raw_decode
            decoder = json.JSONDecoder()
            rows, pos = [], 0
            while pos < len(text):
                try:
                    value, pos = decoder.raw_decode(text, pos)
                except json.JSONDecodeError:
                    break
                rows.extend(value if isinstance(value, list) else [value])
                while pos < len(text) and text[pos] in " \r\n\t":
                    pos += 1
            if rows:
                return rows
            raise PikPakError(f"pikpaktui 输出不是 JSON：{text[:200]}")

    # ---------------------------------------------------------------- 查询
    def quota(self) -> Dict[str, Any]:
        """当登录态探针用：能读到配额 = 登录有效。"""
        data = self._json(["quota", "-J"])
        return data if isinstance(data, dict) else {}

    def tasks(self, limit: int = 50) -> List[Dict[str, Any]]:
        data = self._json(["tasks", "list", str(int(limit)), "-J"], timeout=90)
        if isinstance(data, dict):
            data = [data]
        return [row for row in (data or []) if isinstance(row, dict)]

    def task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """单任务新鲜状态：`tasks show -J`。

        别用 `tasks list` 找：它只回最近 N 条，老任务会被挤掉（实测 100 条里没有
        一个月前的任务），拿来判「任务不存在」会误伤。
        """
        if not task_id:
            return None
        try:
            data = self._json(["tasks", "show", str(task_id), "-J"], timeout=60)
        except PikPakError as exc:
            text = str(exc).lower()
            if "not found" in text or "不存在" in text or "invalid" in text:
                return None
            raise
        if isinstance(data, list):
            data = data[0] if data else None
        return data if isinstance(data, dict) else None

    def ls(self, path: str) -> List[Dict[str, Any]]:
        data = self._json(["ls", "-J", path], timeout=90)
        if isinstance(data, dict):
            data = [data]
        return [row for row in (data or []) if isinstance(row, dict)]

    # ---------------------------------------------------------------- 写入
    def offline(self, url: str, folder: str = "") -> Dict[str, Any]:
        args = ["offline", "-J"]
        if folder:
            args += ["--to", folder]
        args.append(url)
        data = self._json(args, timeout=180)
        if isinstance(data, dict):
            data = [data]
        row = (data or [{}])[0] if data else {}
        if not row:
            raise PikPakError("offline 没有返回结果")
        if not row.get("ok"):
            raise PikPakError(str(row.get("error") or row.get("message") or "提交失败"))
        task = row.get("task") or {}
        return task if isinstance(task, dict) else {}

    def delete_task(self, task_id: str) -> None:
        if not task_id:
            return
        self._run(["tasks", "delete", str(task_id)], timeout=90)

    def ensure_folder(self, path: str) -> None:
        """`mkdir -p` 语义：已存在时 CLI 报错，忽略即可。"""
        if not path or path == "/":
            return
        try:
            self._run(["mkdir", "-p", path], timeout=60)
        except PikPakError as exc:
            text = str(exc).lower()
            if "exist" not in text and "already" not in text:
                log.debug("pikpak mkdir %s: %s", path, exc)

    # ---------------------------------------------------------------- 判定
    @staticmethod
    def phase_of(task: Optional[Dict[str, Any]]) -> str:
        return str((task or {}).get("phase") or "")

    @staticmethod
    def progress_of(task: Optional[Dict[str, Any]]) -> float:
        try:
            return float((task or {}).get("progress") or 0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def size_of(row: Optional[Dict[str, Any]]) -> int:
        """`file_size` 在 tasks 里是字符串，在 ls 里是数字——统一转 int。"""
        value = (row or {}).get("file_size", (row or {}).get("size"))
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0


def name_from_url(url: str) -> str:
    match = re.search(r"[?&]dn=([^&]+)", str(url or ""))
    if not match:
        return ""
    from urllib.parse import unquote_plus
    return unquote_plus(match.group(1))
