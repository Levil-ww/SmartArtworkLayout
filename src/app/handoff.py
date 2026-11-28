# -*- coding: utf-8 -*-
"""剩余图稿清单：一卷排完后把没排进的图导出成清单，下一卷可直接导入。"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import List

from .models import LayoutResult
from .report import unplaced_reason

EXT_SUFFIXES = {".jpg", ".jpeg", ".png"}
HEADER = ["编号", "文件名", "实际宽cm", "实际高cm", "未排原因", "文件路径"]


def write_remaining_list(layout: LayoutResult, path: Path) -> int:
    """把本卷未排入的图稿写成清单文件（utf-8-sig，可直接用 Excel 打开）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        fh.write("# 自动排版·剩余图稿清单\n")
        fh.write("# 批次：%s　卷宽：%.0fcm　卷长：%.2fm　未排：%d 张\n"
                 % (layout.folder.name, layout.roll_width_cm,
                    layout.roll_length_cm / 100.0, len(layout.unplaced)))
        fh.write("# 下一卷：在本程序「导入剩余清单」选择本文件即可接着排\n")
        writer = csv.writer(fh)
        writer.writerow(HEADER)
        for it in layout.unplaced:
            writer.writerow([it.index, it.filename,
                             "%.2f" % it.actual_w_cm, "%.2f" % it.actual_h_cm,
                             unplaced_reason(it, layout), str(it.path)])
    return len(layout.unplaced)


def read_remaining_list(path: Path) -> List[Path]:
    """读取剩余清单，返回其中的图稿路径（保持清单顺序）。"""
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    body = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    paths: List[Path] = []
    for row in csv.reader(body):
        if not row:
            continue
        if row[0].strip() == "编号":
            continue
        cand = row[-1].strip()
        if Path(cand).suffix.lower() in EXT_SUFFIXES:
            paths.append(Path(cand))
    return paths
