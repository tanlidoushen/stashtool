"""cron 表达式（标准 5 字段：分 时 日 月 周）。

下载管理的「降级复核」和 StashDB 语料同步共用这一份口径，避免两处各写一套。
依赖 `croniter`（纯 Python、无编译依赖）；不可用时调用方自己兜底。
"""
from __future__ import annotations

import datetime
from typing import Optional

FIELDS = "分 时 日 月 周"
EXAMPLE = "0 */8 * * *"


def validate(expression: str) -> str:
    """校验并归一（去空白）；非法时 ValueError 带可直接展示的说明。"""
    text = " ".join(str(expression or "").split())
    if not text:
        raise ValueError("cron 表达式为空")
    parts = text.split(" ")
    if len(parts) != 5:
        raise ValueError(f"cron 需要 5 个字段（{FIELDS}），现在给了 {len(parts)} 个")
    try:
        from croniter import croniter
    except ImportError as exc:  # pragma: no cover —— 依赖缺失时别静默通过
        raise ValueError("服务端缺少 croniter，无法校验 cron 表达式") from exc
    if not croniter.is_valid(text):
        raise ValueError(f"cron 表达式不合法：{text}（示例 {EXAMPLE}）")
    return text


def hours_to_cron(hours: object) -> str:
    """旧「每 N 小时」配置 → 近似 5 字段 cron（迁移兼容用）。

    能整除 24 的小时数 → `0 */N * * *`（跨天也均匀）；整天数 → `0 3 */D * *`
    （按日期每 D 天，跨月小节）。失败回 `0 */8 * * *`。
    """
    try:
        value = max(1, int(hours))
    except (TypeError, ValueError):
        value = 8
    if value < 24 and 24 % value == 0:
        return "0 */%d * * *" % value
    if value >= 24:
        days = max(1, round(value / 24))
        if days <= 1:
            return "0 3 * * *"
        return "0 3 */%d * *" % min(days, 31)
    return "0 */%d * * *" % value


def next_fire(expression: str, after: Optional[float] = None) -> Optional[float]:
    """下一次触发的时间戳；表达式非法时回 None（调用方按自己的兜底走）。"""
    text = " ".join(str(expression or "").split())
    if not text:
        return None
    try:
        from croniter import croniter
        base = datetime.datetime.fromtimestamp(after if after is not None
                                               else datetime.datetime.now().timestamp())
        if not croniter.is_valid(text):
            return None
        return float(croniter(text, base).get_next(datetime.datetime).timestamp())
    except Exception:  # noqa: BLE001 —— 没装/表达式怪：由调用方兜底
        return None


def fired_between(expression: str, after: float, now: float) -> bool:
    """(after, now] 区间里是否有触发点。

    语料同调用它判断「这轮是否到了 cron 触发点」：没到就跳过，不按小时硬抓。
    """
    text = " ".join(str(expression or "").split())
    if not text:
        return True
    stamp = float(after or 0)
    if stamp <= 0:
        return True
    for _ in range(500):  # 极端表达式也最多看 500 个触发点
        nxt = next_fire(text, stamp)
        if nxt is None:
            return True
        if nxt > now:
            return False
        if nxt > stamp:
            return True
        stamp = nxt
    return True
