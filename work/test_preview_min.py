# -*- coding: utf-8 -*-
"""最小复现：只显示预览画布，检查缩略图线程是否稳定。"""
import faulthandler
import sys
from pathlib import Path

faulthandler.enable()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication, QMainWindow, QScrollArea

from app.packer import build_layout
from app.scanner import scan_folder
from app.ui import PreviewCanvas

BASE = Path(__file__).resolve().parent
scan = scan_folder(BASE / "test_batch" / "测试批次-9张")
layout = build_layout(scan, 144, 3000, 0.3)

app = QApplication(sys.argv)
win = QMainWindow()
scroll = QScrollArea()
win.setCentralWidget(scroll)
canvas = PreviewCanvas()
scroll.setWidget(canvas)
win.resize(1200, 800)
win.show()
canvas.set_layout(layout)

seen = {"n": 0}


def on_thumb(key, img):
    seen["n"] += 1


canvas._ensure_loader().loaded.connect(on_thumb)
QTimer.singleShot(4000, app.quit)
app.exec()
print("thumbs loaded:", seen["n"], "cached:", len(canvas._thumbs._items))
canvas.shutdown()
print("shutdown ok")
