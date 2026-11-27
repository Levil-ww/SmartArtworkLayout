from PyQt5.QtCore import QRect, QRectF
from PyQt5.QtWidgets import QApplication
import sys

app = QApplication(sys.argv)
r = QRectF(10, 10, 100, 100)
v = QRect(-4, -4, 1932, 308)
print(r.intersects(v), flush=True)
print(r.intersects(QRectF(v)), flush=True)
print("ok")
