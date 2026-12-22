#!/usr/bin/env python3
"""一条命令跑完所有离线门禁（不发外网、不依赖运行实例）。

    python3 scripts/verify_all.py            # 全跑；失败列出脚本名并以 1 退出
    python3 scripts/verify_all.py --list     # 只列出会跑的脚本

不含需要运行实例的门禁：verify_smoke.py、verify_sorting.py、verify_stashdb_live.py、
compare_sjp.py（这些在容器跑起来后手动跑一次即可）。

新加离线门禁脚本请加进 OFFLINE_SCRIPTS（或命名 verify_*.py 会自动发现：
本文件按文件名白名单排除 live 脚本，新脚本默认纳入，除外列表见 LIVE_ONLY）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"

# 需要活实例/外网，默认跳过
LIVE_ONLY = {
    "verify_smoke.py",
    "verify_sorting.py",
    "verify_stashdb_live.py",
    "compare_sjp.py",
}


def discover() -> list[Path]:
    return sorted(p for p in SCRIPTS.glob("verify_*.py")
                  if p.name not in LIVE_ONLY and p.name != "verify_all.py")


def main() -> int:
    scripts = discover()
    if "--list" in sys.argv:
        for path in scripts:
            print(path.relative_to(ROOT))
        return 0

    failures: list[str] = []
    total_t0 = time.time()

    def run(label: str, cmd: list[str]) -> None:
        t0 = time.time()
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        try:
            proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                                  env=env, timeout=180)
            ok = proc.returncode == 0
            tail = (proc.stdout.strip().splitlines() or [""])[-1]
        except subprocess.TimeoutExpired:
            ok = False
            tail = "超时（180s）"
            proc = SimpleNamespace(stderr="", stdout="")
        elapsed = time.time() - t0
        print(f"{'OK  ' if ok else 'FAIL'} {label:<42} {elapsed:5.1f}s  {tail[:60]}")
        if not ok:
            failures.append(label)
            out = (proc.stderr or proc.stdout).strip()
            if out:
                print("     " + out.splitlines()[-1][:200])

    run("compileall", [sys.executable, "-m", "compileall", "-q", "stashtool", "scripts"])
    run("check_ui_coverage.py", [sys.executable, str(SCRIPTS / "check_ui_coverage.py")])
    consistency = SCRIPTS / "check_ui_consistency.py"
    if consistency.exists():
        run("check_ui_consistency.py", [sys.executable, str(consistency)])
    for path in scripts:
        run(path.name, [sys.executable, str(path)])

    print(f"\n{'全部通过' if not failures else '失败 %d 个' % len(failures)}"
          f"（{time.time() - total_t0:.1f}s）")
    if failures:
        print("失败脚本：" + "、".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
