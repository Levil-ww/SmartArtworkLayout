# -*- coding: utf-8 -*-
"""大批次预览响应测试：首屏加载量、首帧耗时、滚动后按需补载与缓存占用。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from app.packer import build_layout
from app.scanner import scan_folder
from app.ui import MainWindow

BASE = Path(__file__).resolve().parent
BATCH = BASE / "test_batch" / "测试大批次-54张"

app = QApplication(sys.argv)
win = MainWindow()
win.resize(1420, 920)
win.show()
QTest.qWait(300)
win.load_folder(str(BATCH))
QTest.qWait(200)

t0 = time.perf_counter()
scan = scan_folder(BATCH)
t_scan = time.perf_counter()
layout = build_layout(scan, 144, 3000, 0.3)
t_layout = time.perf_counter()

win.layout_result = layout
win.scan_result = scan
win.canvas.set_scale(0.8)
win.canvas.set_layout(layout)
win.scroll.verticalScrollBar().setValue(0)
win.scroll.horizontalScrollBar().setValue(0)
t_set = time.perf_counter()
win.grab()  # 触发首帧绘制
t_first = time.perf_counter()

QTest.qWait(2500)
n_first = len(win.canvas._thumbs._items) + len(win.canvas._failed)
cache_mb = win.canvas._thumbs._bytes / 1e6

# 滚到卷尾，观察是否只补载新可见区域
QTest.qWait(500)
bar = win.scroll.verticalScrollBar()
bar.setValue(bar.maximum())
QTest.qWait(1500)
n_tail = len(win.canvas._thumbs._items) + len(win.canvas._failed)
cache_mb2 = win.canvas._thumbs._bytes / 1e6

print("图片张数: %d，卷数: %d" % (len(scan.items), len(layout.rolls)))
print("扫描: %.0f ms  排版: %.0f ms  设置首帧: %.0f ms  首帧绘制: %.0f ms"
      % ((t_scan - t0) * 1000, (t_layout - t_scan) * 1000,
         (t_set - t_layout) * 1000, (t_first - t_set) * 1000))
print("首屏缩略图: %d 张，缓存 %.1f MB" % (n_first, cache_mb))
print("滚到卷尾后: %d 张，缓存 %.1f MB" % (n_tail, cache_mb2))

win.canvas.set_scale(6.0)
QTest.qWait(1500)
win.scroll.horizontalScrollBar().setValue(0)
win.scroll.verticalScrollBar().setValue(0)
QTest.qWait(1500)
n_zoom = len(win.canvas._thumbs._items)
print("放大到 6px/cm 后: %d 张，缓存 %.1f MB（scale=%.2f, 滑条=%d）"
      % (n_zoom, win.canvas._thumbs._bytes / 1e6,
         win.canvas.scale, win.slider_zoom.value()))
win.grab().save(str(BASE / "out" / "ui_06_bigbatch_zoom.png"))

win.canvas.shutdown()
win.close()
QTest.qWait(100)
