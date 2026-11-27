# -*- coding: utf-8 -*-
"""变体：禁用缩略图，检查是否为画布其他绘制逻辑问题。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication, QMainWindow, QScrollArea

from app.packer import build_layout
from app.scanner import scan_folder
from app.ui import PreviewCanvas

BASE = Path(__file__).resolve().parent
scan = scan_folder(BASE / "test_batch" / "测试批次-9张")
layout = build_layout(scan, 144, 3000, 0.3)

PreviewCanvas._pixmap_for = lambda self, pl, w, h: None

app = QApplication(sys.argv)
win = QMainWindow()
scroll = QScrollArea()
win.setCentralWidget(scroll)
canvas = PreviewCanvas()
scroll.setWidget(canvas)
win.resize(1200, 800)
win.show()
canvas.set_layout(layout)
canvas.set_scale(2.0)
QTimer.singleShot(2000, app.quit)
app.exec()
print("no-thumb paint ok", flush=True)
canvas.shutdown()
