"""自定义媒体库的「文件路径」作用域（媒体库 = 某个目录及其子目录下的场景）。

自定义库原本只能按 Stash 标签圈定场景；这里补一条按**文件路径**圈的入口，
给「这个目录里的片单独成一个库」用（例如按题材分的目录树）。

Stash 的 `path` 条件只支持 EQUALS / INCLUDES 这类字符串匹配，直接 `INCLUDES`
会把 `/a/目录01` 顺带命中 `/a/目录010`（子串而不是前缀）。所以这里统一翻译成
**前缀锚定的正则**：

    ^(<路径1>|<路径2>)(/|$)

- 单条与多条路径都只发**一个**条件（`path: {modifier: MATCHES_REGEX}`），
  分页与排序仍由 Stash 完成 —— 改成「每条路径查一次再在 Python 侧合并」会打乱
  分页与总数；
- 尾锚 `(/|$)` 而不是 `.*`：`…/目录01` 不会吃到 `…/目录010`；
- 正则元字符自己转义（不用 `re.escape`：它连 `-`、`#` 也转，RE2 虽然认但没必要）；
- 末尾斜杠统一去掉；`/` 归一成空前缀（= 整库）。

写入口径只有一处：`settings._validate_custom_libraries()` 调 `normalise()`，
Emby 侧三个取作用域的地方都从这里拼条件，避免各写一份正则。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

# 场景作用域里路径条件用的 GraphQL 变量名
PATH_VAR = "pathre"

_REGEX_SPECIAL = set("\\.^$*+?{}[]|()")
_SPLIT_RE = re.compile(r"[,，\n\r]+")


def _escape(path: str) -> str:
    return "".join("\\" + ch if ch in _REGEX_SPECIAL else ch for ch in path)


def normalise(raw: Any) -> List[str]:
    """路径清单的唯一写入口径：去空、去尾斜杠、去重（保序）、必须以 / 开头。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        items: Iterable[Any] = _SPLIT_RE.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        items = []
        for item in raw:
            if isinstance(item, str):
                items.extend(_SPLIT_RE.split(item))
            else:
                items.append(item)
    else:
        raise ValueError("expect list or comma/newline string")
    out: List[str] = []
    for item in items:
        value = str(item).strip()
        if not value:
            continue
        if not value.startswith("/"):
            raise ValueError(f"路径必须以 / 开头：{value}")
        value = value.rstrip("/")
        if value not in out:
            out.append(value)
    return out


def regex(paths: Any) -> str:
    """路径清单 → 前缀锚定的正则；没有路径时回空串。"""
    cleaned = normalise(paths)
    if not cleaned:
        return ""
    # 长路径在前只是可读性：交替分支本身按位置尝试，互不覆盖
    branches = [_escape(p) for p in sorted(cleaned, key=len, reverse=True)]
    if "" in branches:
        # 根路径（"/"）意味着整库，其它分支再多也没有意义
        return "^(/|$)"
    return f"^({'|'.join(branches)})(/|$)"


def criterion(paths: Any) -> Optional[Dict[str, Any]]:
    """路径清单 → `scene_filter` 里的 path 条件；空清单回 None。"""
    pattern = regex(paths)
    if not pattern:
        return None
    return {"path": {"value": pattern, "modifier": "MATCHES_REGEX"}}


def library_paths(lib: Optional[Dict[str, Any]]) -> List[str]:
    """配置里的自定义库 → 规范化后的路径清单（老配置没有 paths 键时回空表）。"""
    if not isinstance(lib, dict):
        return []
    try:
        return normalise(lib.get("paths"))
    except ValueError:
        return []


# ------------------------------------------------------------------ GraphQL 变量
# 作用域子句的变量类型表：panels / similar 拼 `query(…)` 时按这里取类型，
# 别在各处硬写 `$ids: [ID!]`（加了路径条件后会出现 String 型变量）。
VAR_TYPES: Dict[str, str] = {"ids": "[ID!]", PATH_VAR: "String!",
                             # 自定义库整份筛选条件（Saved Filters 同口径）
                             "sf": "SceneFilterType"}


def var_decls(variables: Optional[Dict[str, Any]]) -> str:
    """`{'ids': …, 'pathre': …}` → `$ids: [ID!], $pathre: String`（不带头尾括号）。"""
    if not variables:
        return ""
    return ", ".join(f"${name}: {VAR_TYPES.get(name, 'String')}" for name in variables)
