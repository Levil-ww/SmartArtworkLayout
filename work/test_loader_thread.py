# -*- coding: utf-8 -*-
"""只测试缩略图后台线程 + 信号，不画布。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from PyQt5.QtCore import QTimer
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import QApplication

from app.ui import ThumbnailLoader

app = QApplication(sys.argv)
BASE = Path(__file__).resolve().parent
scan_dir = BASE / "test_batch" / "测试批次-9张"
files = sorted([p for p in scan_dir.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png")])

loader = ThumbnailLoader()
n = [0]


def on_loaded(key, img):
    n[0] += 1
    if img is None:
        print("FAILED", key[0], flush=True)
        return
    pix = QPixmap.fromImage(img)
    print("loaded", key[2], pix.width(), pix.height(), flush=True)


loader.loaded.connect(on_loaded)
loader.start()
for i, p in enumerate(files):
    loader.request((str(p), False, 256), p, False, 256)
    loader.request((str(p), True, 256), p, True, 256)

QTimer.singleShot(6000, app.quit)
app.exec()
print("total", n[0], "of", len(files) * 2, flush=True)
loader.stop()
loader.wait(3000)
print("thread stop ok", flush=True)
