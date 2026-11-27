# -*- coding: utf-8 -*-
"""导出取消测试：写入中途取消，确认抛出并删除半成品。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from app.exporter import ExportCancelled, export_layout
from app.packer import build_layout
from app.scanner import scan_folder

BASE = Path(__file__).resolve().parent
OUT = BASE / "out"
BATCH = BASE / "test_batch" / "测试批次-9张"

scan = scan_folder(BATCH)
layout = build_layout(scan, 144, 3000, 0.3)
target = OUT / "取消测试_排版.tif"
if target.exists():
    target.unlink()

calls = [0]


def cancel():
    calls[0] += 1
    # 大约写了几百个 tile 之后取消
    return calls[0] > 40


try:
    export_layout(layout, target, compression="lzw", cancel=cancel)
except ExportCancelled:
    print("已按预期取消，调用 cancel 检查 %d 次" % calls[0])
else:
    raise SystemExit("取消未生效")

partial = list(OUT.glob("取消测试_排版*.tif"))
print("残留文件:", [p.name for p in partial])
assert not partial, "取消后应删除半成品"
print("OK")
