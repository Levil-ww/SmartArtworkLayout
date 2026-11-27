# -*- coding: utf-8 -*-
"""不显示窗口，只设置布局并运行事件循环，验证线程/析构是否稳定。"""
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
print("size", canvas.size().width(), canvas.size().height(), flush=True)
QTimer.singleShot(800, app.quit)
app.exec()
print("noshow ok", flush=True)
canvas.shutdown()
