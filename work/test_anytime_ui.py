import os
import sys
import unittest
from pathlib import Path

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'outputs' / '源码'))
from ortools.sat.python import cp_model  # load native dependencies before Qt
from PyQt5.QtCore import QEventLoop, QTimer
from PyQt5.QtWidgets import QApplication
from app.models import ImageItem, ScanResult
from app.packer import build_layout
import app.ui as ui


class AnytimeUiTests(unittest.TestCase):
    def test_automatic_completion_enables_export(self):
        app = QApplication.instance() or QApplication([])
        item = ImageItem(1, Path('x.jpg'), 'x.jpg', 1, 1, 150, 150, 'RGB', 60, 60)
        scan = ScanResult(Path('.'), [item], None, '')
        layout = build_layout(scan, 144, 3000, .3, budget_sec=0, single_roll=True)
        original = ui.search_until_stopped
        def fake_search(scan, width, length, gap, single, stop, **kw):
            kw['on_best'](layout)
            return layout
        ui.search_until_stopped = fake_search
        window = ui.MainWindow()
        try:
            window.scan_result = scan
            window.start_layout()
            self.assertTrue(window.layout_worker.wait(3000))
            app.processEvents()
            self.assertIs(window.layout_result, layout)
            self.assertTrue(window.btn_export.isEnabled())
        finally:
            ui.search_until_stopped = original
            window.close()

    def test_preview_stop_and_result(self):
        app = QApplication.instance() or QApplication([])
        item = ImageItem(1, Path('x.jpg'), 'x.jpg', 1, 1, 150, 150, 'RGB', 60, 60)
        scan = ScanResult(Path('.'), [item], None, '')
        layout = build_layout(scan, 144, 3000, .3, budget_sec=0, single_roll=True)
        original = ui.search_until_stopped
        def fake_search(scan, width, length, gap, single, stop, **kw):
            kw['on_best'](layout)
            stop.wait(5)
            return layout
        ui.search_until_stopped = fake_search
        window = ui.MainWindow()
        try:
            window.scan_result = scan
            self.assertEqual(window.combo_budget.currentText(), '自动搜索')
            window.start_layout()
            loop = QEventLoop()
            def poll():
                if window.layout_result is not None:
                    self.assertTrue(window.layout_worker.isRunning())
                    window.stop_layout()
                    loop.quit()
            timer = QTimer()
            timer.timeout.connect(poll)
            timer.start(10)
            QTimer.singleShot(3000, loop.quit)
            loop.exec_()
            timer.stop()
            self.assertIsNotNone(window.layout_result)
            self.assertTrue(window.layout_worker.stop_event.is_set())
            self.assertTrue(window.layout_worker.wait(3000))
            app.processEvents()
            self.assertTrue(window.btn_export.isEnabled())
            self.assertFalse(window.btn_stop_layout.isVisible())
        finally:
            ui.search_until_stopped = original
            window.close()


if __name__ == '__main__':
    unittest.main()
