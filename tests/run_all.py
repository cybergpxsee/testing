# -*- coding: utf-8 -*-
"""一次跑完所有测试（无 pytest 依赖）。CI 里用：python tests/run_all.py"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUITES = ["test_parsers.py", "test_render.py", "test_sources.py", "test_offline.py"]

failed = []
for s in SUITES:
    print(f"\n===== {s} =====")
    r = subprocess.run([sys.executable, str(HERE / s)], cwd=str(HERE.parent))
    if r.returncode != 0:
        failed.append(s)

print("\n====================")
if failed:
    print("失败：" + "、".join(failed))
    sys.exit(1)
print(f"全部通过（{len(SUITES)} 个套件）")
