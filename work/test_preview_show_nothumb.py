# -*- coding: utf-8 -*-
"""显示画布但禁用缩略图，排查加载线程因素。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication

from app.packer import build_layout
from app.scanner import scan_folder
from app.ui import PreviewCanvas

PreviewCanvas._pixmap_for = lambda self, pl, w, h: None

BASE = Path(__file__).resolve().parent
scan = scan_folder(BASE / "test_batch" / "测试批次-9张")
layout = build_layout(scan, 144, 3000, 0.3)

app = QApplication(sys.argv)
canvas = PreviewCanvas()
canvas.set_layout(layout)
canvas.show()
QTimer.singleShot(1500, app.quit)
app.exec()
print("show no-thumb ok", flush=True)
canvas.shutdown()
