#!/usr/bin/env python3
"""文档索引门禁：`docs/README.md` 与仓库文档/ADR/术语表保持一致。

把「新增文档要登记到索引、ADR 编号要规范、术语表要在」这几条纯文字纪律变成检查：
- `GLOSSARY.md` 存在且非空；
- `docs/*.md`（除 README 自身）每个文件名都在 `docs/README.md` 里出现（登记）；
- README 里列出的 `NN-*.md` 文档条目都能匹配到实际文件（无死链；`92` 空号行允许）；
- `docs/adr/*.md` 按 `0001-slug.md` 顺序编号、无跳号/重号、非空，README 提到 adr 目录。
跑法：`python3 scripts/verify_docs_index.py`
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
README = DOCS / "README.md"

FAILS: list[str] = []
CHECKS = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    print(("  ok   " if ok else "  FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main() -> int:
    check("docs/README.md 存在", README.is_file())
    check("GLOSSARY.md 存在且非空", (ROOT / "GLOSSARY.md").is_file()
          and (ROOT / "GLOSSARY.md").read_text(encoding="utf-8").strip() != "")
    if not README.is_file():
        return 1
    text = README.read_text(encoding="utf-8")

    # 1) 每份 docs/*.md 都必须登记在 README（按文件名出现即可）
    docs = sorted(p.name for p in DOCS.glob("*.md") if p.name != "README.md")
    check("docs 目录有文档", len(docs) > 0, f"{len(docs)} 份")
    missing = [name for name in docs if name not in text]
    check("docs/*.md 全部登记在 README", not missing, "未登记：" + ", ".join(missing))

    # 2) README 里提到的 `NN-名字.md` 都必须对应实际文件（无死链）
    mentioned = sorted(set(re.findall(r"`(\d{2}-[^`]+\.md)`", text)))
    dead = [name for name in mentioned if not (DOCS / name).is_file()]
    check("README 文档表没有死链", not dead, "不存在：" + ", ".join(dead))
    check("README 文档表覆盖全部 docs", set(mentioned) == set(docs),
          "表里缺：" + ", ".join(sorted(set(docs) - set(mentioned))))

    # 3) ADR：编号连续、命名合规、非空，README 有索引说明
    adr_dir = DOCS / "adr"
    check("docs/adr 目录存在", adr_dir.is_dir())
    check("README 提到 docs/adr 索引", "docs/adr" in text)
    adrs = sorted(adr_dir.glob("*.md")) if adr_dir.is_dir() else []
    check("docs/adr 至少一份 ADR", bool(adrs), f"{len(adrs)} 份")
    names = [p.name for p in adrs]
    bad_names = [n for n in names if not re.match(r"^\d{4}-[a-z0-9-]+\.md$", n)]
    check("ADR 命名格式 NNNN-slug.md", not bad_names, ", ".join(bad_names))
    nums = [int(n[:4]) for n in names if re.match(r"^\d{4}-", n)]
    check("ADR 编号从 0001 起连续无重号", nums == list(range(1, len(nums) + 1)), str(nums))
    empty = [p.name for p in adrs if not p.read_text(encoding="utf-8").strip()]
    check("ADR 内容非空", not empty, ", ".join(empty))

    print(f"\n{CHECKS - len(FAILS)}/{CHECKS} 通过")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
