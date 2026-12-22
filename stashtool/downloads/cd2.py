"""CloudDrive2 gRPC 客户端（只要离线下载 + 文件搬运这几条 RPC）。

为什么不用官方 pb2：
- 生成代码要 protoc，还得把 clouddrive.proto（约 96 KB）放进仓库；
- 这里只用到十来条消息，字段号写在本文件里更好读，也方便对着 proto 核对。

传输仍然走 grpcio：把序列化器写成「原样透传字节」，再自己用 `proto.py` 拼/拆消息，
既能拿到成熟的 HTTP/2 与错误处理，又不用引入生成代码。

调用约定：**全部阻塞**。异步侧一律 `asyncio.to_thread` 包一层（见 manager.py）。
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import proto

log = logging.getLogger("stashtool.downloads.cd2")

SERVICE = "/clouddrive.CloudDriveFileSrv/"

# 上传列表里「还在传/还在排队」的状态（0/1 预处理、3 传输中、4 暂停、7 排队）
_ACTIVE_UPLOAD_STATES = {0, 1, 3, 4, 7}

# ConflictPolicy：0=覆盖 1=重命名 2=跳过（proto 里的枚举，别记反）
CONFLICT_OVERWRITE = 0
CONFLICT_RENAME = 1
CONFLICT_SKIP = 2

# OfflineFile.status（pb2 里是 int，不是名字）
OFFLINE_NAMES = {0: "OFFLINE_INIT", 1: "OFFLINE_DOWNLOADING", 2: "OFFLINE_FINISHED",
                 3: "OFFLINE_ERROR", 4: "OFFLINE_UNKNOWN"}

# UploadFileInfo.OperatorType：Copy=1（跨云 MoveFile 在 CD2 里就是一条 Copy 上传任务）
UPLOAD_OP_COPY = 1
# UploadFileInfo.statusEnum → 人话（字段 5 的字符串是英文枚举名，界面一律走这张表）
UPLOAD_NAMES = {0: "预处理中", 1: "预处理中", 2: "已取消", 3: "传输中", 4: "已暂停",
                5: "已完成", 6: "已跳过", 7: "排队中", 8: "已忽略", 9: "出错", 10: "致命错误"}


class CD2Error(RuntimeError):
    """调用失败（连不上 / 业务拒绝 / 参数不对都归这里，消息给人看）。"""


class CD2Client:
    def __init__(self, address: str, token: str = "", timeout: float = 30.0):
        address = (address or "").strip()
        for prefix in ("http://", "https://", "grpc://"):
            if address.startswith(prefix):
                address = address[len(prefix):]
        self.address = address.rstrip("/")
        self.token = (token or "").strip()
        self.timeout = float(timeout or 30.0)
        self._channel = None
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 传输
    def _grpc(self):
        import grpc

        with self._lock:
            if self._channel is None:
                options = [
                    ("grpc.max_receive_message_length", 64 * 1024 * 1024),
                    ("grpc.keepalive_time_ms", 30_000),
                    ("grpc.keepalive_timeout_ms", 10_000),
                ]
                self._channel = grpc.insecure_channel(self.address, options=options)
            return grpc, self._channel

    def close(self) -> None:
        """关掉 gRPC channel（释放 socket/线程）；重复调用安全。"""
        with self._lock:
            channel, self._channel = self._channel, None
        if channel is not None:
            try:
                channel.close()
            except Exception:  # noqa: BLE001
                pass

    def _meta(self) -> List[Tuple[str, str]]:
        return [("authorization", "Bearer " + self.token)] if self.token else []

    def _call(self, method: str, payload: bytes, *, stream: bool = False,
              timeout: Optional[float] = None) -> Any:
        grpc, channel = self._grpc()
        path = SERVICE + method
        raw = {"request_serializer": lambda data: data,
               "response_deserializer": lambda data: data}
        try:
            if stream:
                stub = channel.unary_stream(path, **raw)
                return [bytes(chunk) for chunk in stub(payload, metadata=self._meta(),
                                                       timeout=timeout or self.timeout)]
            stub = channel.unary_unary(path, **raw)
            return bytes(stub(payload, metadata=self._meta(), timeout=timeout or self.timeout))
        except grpc.RpcError as exc:  # noqa: PERF203 —— 统一转成人话
            detail = ""
            try:
                detail = exc.details() or ""
            except Exception:  # noqa: BLE001
                detail = str(exc)
            code = getattr(exc, "code", lambda: "")()
            raise CD2Error(f"{method} 失败（{code}）：{detail or 'CD2 无响应'}") from exc

    # ---------------------------------------------------------------- 基础查询
    def system_info(self) -> Dict[str, Any]:
        fields = proto.parse(self._call("GetSystemInfo", b""))
        return {"login": proto.get_bool(fields, 1), "user": proto.get_str(fields, 2),
                "ready": proto.get_bool(fields, 3), "message": proto.get_str(fields, 4)}

    def cloud_apis(self) -> List[Dict[str, Any]]:
        """GetAllCloudApis → [{name, userName, path, readOnly, locked}]。"""
        fields = proto.parse(self._call("GetAllCloudApis", b""))
        rows = []
        for raw in proto.get_all_bytes(fields, 1):
            api = proto.parse(raw)
            rows.append({
                "name": proto.get_str(api, 1),
                "userName": proto.get_str(api, 2),
                "nickName": proto.get_str(api, 3),
                "path": proto.get_str(api, 10),
                "readOnly": proto.get_bool(api, 12),
                "locked": proto.get_bool(api, 4),
            })
        return rows

    def offline_account(self, mount_path: str = "/115") -> Dict[str, str]:
        """按挂载路径找离线下载要用的账号（cloudName + cloudAccountId）。

        `ListAllOfflineFiles` 缺这两个参数会报 `cloud account not found`，
        而且同一个 115 常挂两个账号，必须按「谁挂在这个路径上」取，不能写死。
        """
        want = (mount_path or "").rstrip("/") or "/115"
        apis = self.cloud_apis()
        for api in apis:
            if (api.get("path") or "").rstrip("/") == want:
                return {"cloudName": api.get("name") or "", "cloudAccountId": api.get("userName") or "",
                        "path": want}
        # 没精确命中时退回「前一段匹配」：/115/xxx 这类落点也能找到所属账号
        for api in apis:
            path = (api.get("path") or "").rstrip("/")
            if path and (want == path or want.startswith(path + "/")):
                return {"cloudName": api.get("name") or "", "cloudAccountId": api.get("userName") or "",
                        "path": path}
        names = ", ".join(f"{a.get('name')}@{a.get('path') or '?'}" for a in apis) or "（空）"
        raise CD2Error(f"CD2 上找不到挂载 {want}（现有：{names}）")

    def sub_files(self, path: str, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """列目录（流式 RPC，多个 reply 各自带一批 subFiles）。"""
        payload = proto.string(1, path) + proto.bool_(2, force_refresh)
        rows: List[Dict[str, Any]] = []
        for chunk in self._call("GetSubFiles", payload, stream=True):
            reply = proto.parse(chunk)
            for raw in proto.get_all_bytes(reply, 1):
                rows.append(self._file_dict(proto.parse(raw)))
        return rows

    @staticmethod
    def _file_dict(fields: Dict[int, Any]) -> Dict[str, Any]:
        return {
            "id": proto.get_str(fields, 1),
            "name": proto.get_str(fields, 2),
            "path": proto.get_str(fields, 3),
            "size": proto.get_int(fields, 4),
            "isDirectory": proto.get_bool(fields, 30),
            "hashes": proto.get_map_str(fields, 70),
        }

    # ---------------------------------------------------------------- 上传任务（跨云复制进度）
    def upload_files(self, *, operator: Optional[int] = None, status: Optional[int] = None,
                     page: int = 1, per_page: int = 200,
                     all_: bool = True) -> Dict[str, Any]:
        """GetUploadFileList：CD2 的「上传列表」，跨云复制（Copy）也在这里。

        字段号对着 `CloudDrive.proto` 的 GetUploadFileListRequest：
        1=getAll、2=itemsPerPage、3=pageNumber、5=statusFilter、6=operatorTypeFilter；
        回包 2=uploadFiles、4=totalBytes、5=finishedBytes。
        """
        payload = proto.bool_(1, all_)
        if not all_:
            payload += proto.int_(2, int(per_page)) + proto.int_(3, int(page))
        if status is not None:
            payload += proto.int_(5, int(status))
        if operator is not None:
            payload += proto.int_(6, int(operator))
        result = proto.parse(self._call("GetUploadFileList", payload, timeout=45))
        rows: List[Dict[str, Any]] = []
        for raw in proto.get_all_bytes(result, 2):
            item = proto.parse(raw)
            size = proto.get_int(item, 3)
            done = proto.get_int(item, 4)
            state = proto.get_int(item, 8)
            rows.append({
                "key": proto.get_str(item, 1),
                "destPath": proto.get_str(item, 2),
                "size": size,
                "transferred": done,
                "status": state,
                "statusName": UPLOAD_NAMES.get(state) or proto.get_str(item, 5),
                "operator": proto.get_int(item, 7),
                "error": proto.get_str(item, 6),
                "percent": round(done * 100.0 / size, 1) if size else 0.0,
            })
        return {"total": proto.get_int(result, 1), "filtered": proto.get_int(result, 6),
                "totalBytes": proto.get_int(result, 4),
                "finishedBytes": proto.get_int(result, 5),
                "bytesPerSecond": proto.get_double(result, 3), "files": rows}

    def copy_progress(self, dest_folder: str, name: str) -> Optional[Dict[str, Any]]:
        """跨云复制到 `<dest_folder>/<name>` 的上传进度（**严格按 destPath** 认人）。

        同名文件在其它目录/历史上传列表里也会出现，所以不能再按 `endswith("/" + name)`
        匹配；返回行带 `active`（是否仍在传输/排队），调用方只在 active 时当「在传」。
        回 None 表示上传列表里还没有这一条（CD2 还在排队/预处理）。
        """
        want = f"{str(dest_folder or '').rstrip('/')}/{name}"
        listing = self.upload_files(operator=UPLOAD_OP_COPY)
        for row in listing["files"]:
            dest = str(row.get("destPath") or "").rstrip("/")
            if dest != want:
                continue
            state = int(row.get("status") or 0)
            row["active"] = state in _ACTIVE_UPLOAD_STATES
            return row
        return None

    # ---------------------------------------------------------------- 离线下载
    def add_offline(self, url: str, to_folder: str, *, check_after_secs: int = 0,
                    timeout: float = 60.0) -> Dict[str, Any]:
        payload = proto.string(1, url) + proto.string(2, to_folder)
        if check_after_secs:
            payload += proto.int_(3, int(check_after_secs))
        return self._file_op(self._call("AddOfflineFiles", payload, timeout=timeout))

    def list_offline(self, cloud_name: str, account_id: str, *, page: int = 0,
                     path: str = "") -> Dict[str, Any]:
        payload = (proto.string(1, cloud_name) + proto.string(2, account_id)
                   + proto.int_(3, int(page)))
        if path:
            payload += proto.string(4, path)
        result = proto.parse(self._call("ListAllOfflineFiles", payload, timeout=45))
        files = []
        for raw in proto.get_all_bytes(result, 6):
            item = proto.parse(raw)
            status = proto.get_int(item, 4)
            files.append({
                "name": proto.get_str(item, 1),
                "size": proto.get_int(item, 2),
                "url": proto.get_str(item, 3),
                "status": status,
                "statusName": OFFLINE_NAMES.get(status, str(status)),
                "infoHash": proto.get_str(item, 5),
                "fileId": proto.get_str(item, 6),
                "addTime": proto.get_int(item, 7),
                "percent": round(proto.get_double(item, 9), 1),
            })
        return {"page": proto.get_int(result, 1), "pageCount": proto.get_int(result, 3),
                "total": proto.get_int(result, 4), "files": files}

    def remove_offline(self, cloud_name: str, account_id: str, info_hashes: Iterable[str],
                       *, delete_files: bool = True, path: str = "") -> Dict[str, Any]:
        payload = (proto.string(1, cloud_name) + proto.string(2, account_id)
                   + proto.bool_(3, delete_files)
                   + proto.repeated_string(4, [h for h in info_hashes if h]))
        if path:
            payload += proto.string(5, path)
        return self._file_op(self._call("RemoveOfflineFiles", payload, timeout=60))

    # ---------------------------------------------------------------- 文件操作
    def create_folder(self, parent: str, name: str) -> Dict[str, Any]:
        payload = proto.string(1, parent) + proto.string(2, name)
        result = proto.parse(self._call("CreateFolder", payload))
        inner = proto.get_bytes(result, 2) or result_raw(result)
        return self._file_op(inner) if inner else {"ok": True, "message": ""}

    def copy_file(self, paths: Iterable[str], dest: str, *,
                  conflict: int = CONFLICT_RENAME, timeout: float = 90.0) -> Dict[str, Any]:
        payload = (proto.repeated_string(1, [p for p in paths if p])
                   + proto.string(2, dest) + proto.int_(3, int(conflict)))
        return self._file_op(self._call("CopyFile", payload, timeout=timeout))

    def move_file(self, paths: Iterable[str], dest: str, *,
                  conflict: int = CONFLICT_RENAME, recursive: bool = True,
                  timeout: float = 120.0) -> Dict[str, Any]:
        """MoveFile：同盘搬移（中转站 → 归类桶），跨云会走 CD2 的复制+删源。

        `recursive` 对应 proto 的 `handleConflictRecursively`（目录对目录冲突时递归处理），
        搬整包目录进桶时必开，否则同名子目录会整包被跳过。
        """
        payload = (proto.repeated_string(1, [p for p in paths if p])
                   + proto.string(2, dest) + proto.int_(3, int(conflict)))
        if recursive:
            payload += proto.bool_(5, True)
        return self._file_op(self._call("MoveFile", payload, timeout=timeout))

    def delete_files(self, paths: Iterable[str]) -> Dict[str, Any]:
        payload = proto.repeated_string(1, [p for p in paths if p])
        return self._file_op(self._call("DeleteFiles", payload, timeout=90))

    def delete_file(self, path: str) -> Dict[str, Any]:
        return self._file_op(self._call("DeleteFile", proto.string(1, path), timeout=90))

    def ensure_folder(self, path: str) -> None:
        """按 `/a/b/c` 逐段建目录（已存在时 CD2 报错，忽略）。"""
        parts = [p for p in str(path or "").split("/") if p]
        current = ""
        for name in parts:
            parent = current or "/"
            try:
                self.create_folder(parent, name)
            except CD2Error as exc:
                text = str(exc)
                if "exist" not in text.lower() and "已存在" not in text:
                    raise
            current = parent.rstrip("/") + "/" + name

    # ---------------------------------------------------------------- 判定
    @staticmethod
    def _file_op(raw: bytes) -> Dict[str, Any]:
        fields = proto.parse(raw or b"")
        return {"ok": proto.get_bool(fields, 1),
                "message": proto.get_str(fields, 2),
                "paths": [p.decode("utf-8", "replace") for p in proto.get_all_bytes(fields, 3)]}

    def download_url(self, path: str, *, preview: bool = False) -> Dict[str, str]:
        """GetDownloadUrlPath：拿文件下载地址（校验码采集的 ed2k 流式读用它）。

        回 `downloadUrlPath`（CD2 转发模板，含 {SCHEME}/{HOST}/{PREVIEW} 占位符）
        与 `directUrl`（115 CDN 直链，约 1 小时有效）。**两条都可能是空串。**
        """
        payload = (proto.string(1, path) + proto.bool_(2, preview)
                   + proto.bool_(3, False) + proto.bool_(4, True))
        fields = proto.parse(self._call("GetDownloadUrlPath", payload, timeout=45))
        return {"downloadUrlPath": proto.get_str(fields, 1),
                "directUrl": proto.get_str(fields, 3),
                "userAgent": proto.get_str(fields, 4)}

    def find_child(self, folder: str, name: str) -> Optional[Dict[str, Any]]:
        for row in self.sub_files(folder):
            if row.get("name") == name:
                return row
        return None

    def landed(self, folder: str, name: str, expect_size: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """目标目录里找 `name`：存在且（给定体积时）字节数一致才算落地。"""
        row = self.find_child(folder, name)
        if not row:
            return None
        if expect_size and int(row.get("size") or 0) != int(expect_size):
            return None
        return row


def result_raw(fields: Dict[int, Any]) -> bytes:
    """CreateFolder 的 result 在 field 2；有些版本直接回 FileOperationResult。"""
    return proto.get_bytes(fields, 2)
