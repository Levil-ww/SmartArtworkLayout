import os
import sys
from pathlib import Path
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from PyQt5.QtCore import QSettings
from PyQt5.QtWidgets import QApplication
from app.ui import MainWindow


def test_roll_dimensions_persist_for_new_window_and_later_restart(tmp_path):
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    app = QApplication.instance() or QApplication([])
    first = MainWindow()
    first.combo_width.setCurrentText('1625 mm')
    first.combo_width.lineEdit().editingFinished.emit()
    first.spin_length.setValue(29500)
    second = first.open_new_window()
    assert second.combo_width.currentText() == '1625 mm'
    assert second.spin_length.value() == 29500
    second.close()
    first.close()
    third = MainWindow()
    assert third.combo_width.currentText() == '1625 mm'
    assert third.spin_length.value() == 29500
    third.close()
