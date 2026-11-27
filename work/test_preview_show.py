# -*- coding: utf-8 -*-
"""直接显示画布（无滚动区），排查滚动区因素。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication

from app.packer import build_layout
from app.scanner import scan_folder
from app.ui import PreviewCanvas

BASE = Path(__file__).resolve().parent
scan = scan_folder(BASE / "test_batch" / "测试批次-9张")
layout = build_layout(scan, 144, 3000, 0.3)

app = QApplication(sys.argv)
canvas = PreviewCanvas()
canvas.set_layout(layout)
canvas.show()
QTimer.singleShot(2500, app.quit)
app.exec()
print("canvas show ok; thumbs:", len(canvas._thumbs._items), flush=True)
canvas.shutdown()
