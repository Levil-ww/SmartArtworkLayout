# -*- coding: utf-8 -*-
"""检查缩放滑条与画布比例是否同步。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from app.packer import build_layout
from app.scanner import scan_folder
from app.ui import MainWindow

BASE = Path(__file__).resolve().parent
app = QApplication(sys.argv)
win = MainWindow()
win.resize(1420, 920)
win.show()
QTest.qWait(200)
scan = scan_folder(BASE / "test_batch" / "测试批次-9张")
layout = build_layout(scan, 144, 3000, 0.3)
win.canvas.set_layout(layout)
print("after layout: scale=%.3f slider=%d label=%s"
      % (win.canvas.scale, win.slider_zoom.value(), win.lbl_zoom.text()), flush=True)
win.canvas.set_scale(6.0)
print("after set 6: scale=%.3f slider=%d label=%s"
      % (win.canvas.scale, win.slider_zoom.value(), win.lbl_zoom.text()), flush=True)
win.scroll.horizontalScrollBar().setValue(0)
win.scroll.verticalScrollBar().setValue(0)
QTest.qWait(300)
print("after scroll: scale=%.3f slider=%d label=%s"
      % (win.canvas.scale, win.slider_zoom.value(), win.lbl_zoom.text()), flush=True)
win.canvas.shutdown()
win.close()
