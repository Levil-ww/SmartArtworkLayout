# -*- coding: utf-8 -*-
"""真实 Windows 平台下启动界面并截图，检查中文、布局与真实缩略图预览。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from PyQt5.QtCore import QPoint, QPointF, Qt, QTimer
from PyQt5.QtGui import QFont, QMouseEvent, QWheelEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from app.packer import build_layout
from app.report import build_report_html
from app.scanner import scan_folder
from app.ui import MainWindow, MismatchDialog

BASE = Path(__file__).resolve().parent
OUT = BASE / "out"
OUT.mkdir(exist_ok=True)
BATCH = BASE / "test_batch" / "测试批次-9张"

app = QApplication(sys.argv)
app.setFont(QFont("Microsoft YaHei UI", 10))


def settle(canvas, seconds=8.0):
    """等缩略图加载稳定（数量连续 3 次不变）。"""
    last = -1
    stable = 0
    waited = 0.0
    while waited < seconds and stable < 3:
        QTest.qWait(200)
        waited += 0.2
        n = len(canvas._thumbs._items) + len(canvas._failed)
        stable = stable + 1 if n == last else 0
        last = n
    return last


win = MainWindow()
win.resize(1420, 920)
win.load_folder(str(BATCH))
win.show()
QTest.qWait(600)
win.grab().save(str(OUT / "ui_01_loaded.png"))

scan = scan_folder(BATCH)
layout = build_layout(scan, 144, 3000, 0.3)
win.layout_result = layout
win.scan_result = scan
win.canvas.set_layout(layout)
win._fit_preview()          # 竖向卷：整卷适配窗口
win.report_view.setHtml(build_report_html(layout, scan))
win.btn_export.setEnabled(True)
win.lbl_layout_stat.setText("共 %d 卷　综合利用率 %.1f%%　%.1f 秒"
                            % (len(layout.rolls), layout.overall_utilization * 100,
                               layout.elapsed_sec))
print("fit scale: %.2f px/cm" % win.canvas.scale)
print("visible thumbs:", settle(win.canvas), "of", len(scan.items))
print("before shot: scale=%.2f vscroll=%d canvas=%dx%d" % (
    win.canvas.scale, win.scroll.verticalScrollBar().value(),
    win.canvas.width(), win.canvas.height()))
QTest.qWait(300)
win.grab().save(str(OUT / "ui_02_layout.png"))

# 滚轮缩放 + 拖动平移
before = win.canvas.scale
anchor = QPointF(300, 300)
ev = QWheelEvent(anchor, win.canvas.mapToGlobal(anchor.toPoint()),
                 QPoint(0, 0), QPoint(0, 360), Qt.NoButton, Qt.NoModifier,
                 Qt.NoScrollPhase, False)
QApplication.sendEvent(win.canvas, ev)
print("wheel zoom: %.2f -> %.2f px/cm" % (before, win.canvas.scale))
QTest.qWait(300)

# 放大到 4px/cm 查看单张细节
win.canvas.set_scale(4.0)
settle(win.canvas)
win.scroll.ensureVisible(0, 0)
QTest.qWait(300)
v_before = win.scroll.verticalScrollBar().value()
press = QMouseEvent(QMouseEvent.MouseButtonPress, QPointF(600, 500),
                    Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
move = QMouseEvent(QMouseEvent.MouseMove, QPointF(600, 300),
                   Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
release = QMouseEvent(QMouseEvent.MouseButtonRelease, QPointF(600, 300),
                      Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
QApplication.sendEvent(win.canvas, press)
QApplication.sendEvent(win.canvas, move)
QApplication.sendEvent(win.canvas, release)
print("drag pan: vscroll %d -> %d" % (v_before, win.scroll.verticalScrollBar().value()))
print("zoomed thumbs:", len(win.canvas._thumbs._items),
      "scale=%.2f slider=%d" % (win.canvas.scale, win.slider_zoom.value()))
win.grab().save(str(OUT / "ui_03_zoom.png"))

# 恢复适应窗口（走按钮路径）
win.btn_fit.click()
QTest.qWait(400)
print("fit button: %.2f px/cm" % win.canvas.scale)
win.grab().save(str(OUT / "ui_05_fit.png"))

bad = scan.items[0]
bad.mismatch = True
bad.mismatch_detail = "测试异常"
dlg = MismatchDialog([bad], win)
dlg.show()
QTest.qWait(400)
dlg.grab().save(str(OUT / "ui_04_mismatch.png"))
dlg.close()

print("saved", sorted(p.name for p in OUT.glob("ui_*.png")))
win.canvas.shutdown()
win.close()
QTimer.singleShot(0, app.quit)
app.exec()
