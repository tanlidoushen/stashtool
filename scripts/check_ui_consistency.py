"""UI 一致性门禁（离线，无网络、无 node 依赖，可进 CI）。

    python3 scripts/check_ui_consistency.py

为什么存在这个门禁
------------------
2026-12 用户反馈「StashDB 板块和概览 / Emby 网关视觉不统一」。核对下来不是审美问题：新页面
自己造了一整套 `.sdb-head / .sdb-state / .sdb-ghost / .sdb-tabs / .sdb-section-head / .sdb-empty`
控件，绕开了 `style.css` 的通用件（`.page-head / .pill / .btn / .tabs+.tab / .workspace-toolbar /
.empty-state / .card`），于是 h1 24 vs 25px、页签 28 vs 32px、按钮胶囊 vs 方角、圆角 14 vs 12px。
把三个板块拉到同一套件之后，这条规则写成可执行的检查，避免下一个新板块重演。

检查项
------
1. **禁止 `:root` 选择器**：本环境会把写盘内容里的该词替成占位符，导致整层 CSS 变量失效
   （现象：`getComputedStyle` 读 `--bg` 为空）。用 `html` 代替。
2. **页面组件的非 scoped `<style>` 里不许出现「裸全局选择器」**：规则的首个复合选择器必须以
   页面前缀类开头（如 `.sdb-page .xxx`、`.sdb-perf .xxx`），不许写元素选择器（`table` / `h2`）或
   共享组件类（`.card` / `.btn` / `.tab` …）。否则会改掉所有页面。
3. **不许重定义共享组件类**（scoped 与非 scoped 都查）：`.page-head / .page-actions / .btn / .tab /
   .tabs / .pill / .badge / .card / .card-head / .card-body / .empty-state / .workspace-toolbar /
   .banner / .field / .form-grid / .switch-row / .chip / .metric / .shortcut`。要局部微调用
   `.你的页面前缀 .btn { … }` 这种带前缀的写法（本检查放行带前缀的规则）。
4. **卡片类不许胶囊化**：类名含 `card` 的规则不许 `border-radius: 999px / 50%`（卡片圆角恒为 `--radius`）。
5. **每个登记在路由表里的页面必须用 `.page-head`**（标题 + 说明 + 右侧 `.page-actions`）。
   详情页允许自建 head（当前两个 StashDB 详情页），名单在 `PAGE_HEAD_EXEMPT` 里显式列出。

判据是「可执行的规则」，不是观感；观感（层级、主次、密度）仍然靠四档几何 + 视觉模型复核。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "admin-ui" / "src"

# 共享组件类：页面里只准「用」，不准「重定义」（带页面前缀的局部微调放行）
SHARED_CLASSES = (
    "page-head", "page-actions", "btn", "tab", "tabs", "pill", "badge",
    "card", "card-head", "card-body", "empty-state", "workspace-toolbar",
    "banner", "field", "form-grid", "switch-row", "chip", "metric",
    "shortcut", "status-strip",
)

# 详情页允许自建页头（必须带「返回」入口，`page-head` 的 space-between 版式装不下）
PAGE_HEAD_EXEMPT = {
    "pages/StashdbPerformer.vue": "演员详情页：自定义 head 里带返回链接 + 性别/别名/收藏",
    "pages/StashdbStudio.vue": "工作室详情页：同上",
    "pages/StashdbScene.vue": "场景详情页：同上（返回链接 + 本地播放/搜索动作）",
}

fails: list[str] = []
_STYLE_RE = re.compile(r"(?ms)^[ \t]*<style(?P<attrs>[^>]*)>(?P<body>.*?)^[ \t]*</style>")
_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_FIRST_COMPOUND_RE = re.compile(r"[^\s>+~]+")


def strip_comments(text: str) -> str:
    return _COMMENT_RE.sub("", text)


def iter_rules(css: str):
    """粗粒度遍历规则：返回 (selector_list, body)；@media / @supports 递归进去。"""
    i, n = 0, len(css)
    while i < n:
        brace = css.find("{", i)
        if brace < 0:
            break
        head = css[i:brace].strip()
        depth, j = 0, brace
        while j < n:
            if css[j] == "{":
                depth += 1
            elif css[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        body = css[brace + 1:j]
        i = j + 1
        if not head or head.startswith("@"):
            if head.lower().startswith("@media") or head.lower().startswith("@supports"):
                yield from iter_rules(body)
            continue
        yield head, body


def first_compound(selector: str) -> str:
    match = _FIRST_COMPOUND_RE.search(selector.strip())
    return match.group(0) if match else ""


THEME_PREFIXES = ("html", "body", ":where(html")


def is_theme_scoped(compound: str) -> bool:
    """`html[data-theme="dark"] …` 是深色主题覆盖的正规入口，不算裸元素选择器泄漏。"""
    return compound.startswith(THEME_PREFIXES)


def is_shared_class(compound: str) -> bool:
    if not compound.startswith("."):
        return False
    token = compound[1:]
    name = re.split(r"[.:\[]", token, maxsplit=1)[0]
    return name in SHARED_CLASSES


def check_root_selector(rel: str, css: str) -> None:
    for selector, _ in iter_rules(css):
        for part in selector.split(","):
            if part.strip().startswith(":root"):
                fails.append(f"{rel}: 用了 `:root` 选择器（本环境会把它替成占位符，整层变量失效）——改用 `html`")


_PILL_RADIUS_RE = re.compile(r"border-radius\s*:\s*(?:999|9999|50%|999px|calc\([^)]*999)", re.I)


def check_card_radius(rel: str, body: str) -> None:
    """卡片类（类名含 card）不许做胶囊/全圆：卡片圆角恒为 `--radius`（12px）。

    2026-12 的「已连接 StashDB」折叠态就是一个 `.card` 被写成 `border-radius: 999px`，
    成了全站唯一的胶囊卡，用户一眼指出「风格不一样」。
    """
    for selector, rule_body in iter_rules(body):
        if "card" not in selector.lower():
            continue
        if _PILL_RADIUS_RE.search(rule_body):
            fails.append(f"{rel}: `{selector.strip()}` 是卡片却用了胶囊圆角 —— 卡片圆角恒为 `--radius`")


def check_style_block(rel: str, body: str, scoped: bool) -> None:
    for selector, _ in iter_rules(body):
        for part in selector.split(","):
            part = part.strip()
            if not part:
                continue
            compound = first_compound(part)
            # scoped 样式带 data-v 属性，只作用于本组件，属于「局部微调」，允许
            if not scoped and is_shared_class(compound):
                fails.append(
                    f"{rel}: 非 scoped 样式里重定义了共享组件类 `{compound}`"
                    "（要么直接用通用件，要么加页面前缀，如 `.sdb-page .btn {}`）"
                )
            if not scoped and compound and not compound.startswith(".") and not is_theme_scoped(compound):
                fails.append(
                    f"{rel}: 非 scoped 样式里出现裸元素选择器 `{part}` ——"
                    " 必须加页面前缀（如 `.sdb-page table {}`），否则会改到所有页面"
                )


def routed_pages() -> dict[str, str]:
    """从 router.js 的 COMPONENTS 映射取出 路由名 → 组件相对路径。"""
    router = (SRC / "router.js").read_text(encoding="utf-8")
    mapping: dict[str, str] = {}
    for name, path in re.findall(r"'?([\w-]+)'?\s*:\s*page\(\(\)\s*=>\s*import\('\./(pages/[\w.]+\.vue)'\)\)", router):
        mapping[name] = path
    # 直接 import 的（dashboard）
    direct = re.findall(r"^import\s+(\w+)\s+from\s+'\./(pages/[\w.]+\.vue)'", router, re.M)
    for _, path in direct:
        mapping[path.split("/")[-1].replace(".vue", "").lower()] = path
    return mapping


def main() -> int:
    if not SRC.is_dir():
        print(f"找不到前端源码目录：{SRC}")
        return 2

    vue_files = sorted(SRC.rglob("*.vue"))
    css_files = sorted(SRC.rglob("*.css"))
    checked_rules = 0

    for path in vue_files:
        rel = str(path.relative_to(SRC))
        text = path.read_text(encoding="utf-8")
        blocks = list(_STYLE_RE.finditer(text))
        for match in blocks:
            scoped = "scoped" in match.group("attrs")
            body = strip_comments(match.group("body"))
            check_root_selector(rel, body)
            check_style_block(rel, body, scoped)
            check_card_radius(rel, body)
            checked_rules += sum(1 for _ in iter_rules(body))

    for path in css_files:
        rel = str(path.relative_to(SRC))
        body = strip_comments(path.read_text(encoding="utf-8"))
        check_root_selector(rel, body)
        check_card_radius(rel, body)
        # 全局 css（style.css / cards.css）允许定义共享类；只查 :root 与裸元素选择器
        if rel not in ("style.css",):
            for selector, _ in iter_rules(body):
                for part in selector.split(","):
                    compound = first_compound(part)
                    if compound and not compound.startswith(".") and not compound.startswith("@") \
                            and not is_theme_scoped(compound):
                        fails.append(f"{rel}: 出现了裸元素选择器 `{part.strip()}`（全局 css 会改到所有页面）")

    # 路由页面的页头：必须用 .page-head（详情页除外，名单显式列出）
    for route_name, rel in sorted(routed_pages().items()):
        if rel in PAGE_HEAD_EXEMPT:
            continue
        page = SRC / rel
        if not page.exists():
            fails.append(f"router.js 指向的页面不存在：{rel}")
            continue
        if 'class="page-head"' not in page.read_text(encoding="utf-8"):
            fails.append(f"{rel}: 路由页面没有用 `.page-head`（标题区必须复用通用件，别再自建 head）")

    if fails:
        print(f"UI 一致性检查未通过（{len(fails)} 条）：")
        for item in fails:
            print("  - " + item)
        return 1
    print(f"UI 一致性检查通过：扫了 {len(vue_files)} 个 .vue、{len(css_files)} 个 .css（{checked_rules} 条样式规则）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
