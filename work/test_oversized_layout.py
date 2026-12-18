"""Regression checks for the UI search boundary. No files or child processes needed."""
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from app import ui
from app.models import ImageItem, LayoutResult, Placement, RollLayout, ScanResult
from app.parallel_pack import _preview_is_valid


def item(index, w, h):
    return ImageItem(index, Path(str(index)), str(index), 1, 1, 150, 150, "RGB", w, h)


class OversizedLayoutTests(unittest.TestCase):
    def setUp(self):
        w = self.window = MagicMock()
        w.layout_worker = w.layout_result = None
        self.large = item(58, 146, 146)
        self.rotated = item(59, 200, 144.1)
        w.scan_result = ScanResult(Path("."), [self.large, self.rotated], 2, "")
        w.combo_width.currentText.return_value = "1441 mm"
        w.spin_length.value.return_value = 29500
        w.spin_gap.value.return_value = 3
        w.combo_mode.currentText.return_value = "多页"
        w.combo_budget.currentText.return_value = "自动搜索"
        w._on_layout_worker_done.side_effect = lambda r: ui.MainWindow._on_layout_worker_done(w, r)
        self.enterContext(patch.object(ui, "_diag_log"))

    @patch.object(ui, "ParallelLayoutWorker")
    def test_preview_stagnation_and_final_report(self, worker):
        w = self.window
        ui.MainWindow.start_layout(w)
        scan = worker.call_args.args[0]
        self.assertEqual(scan.items, [self.rotated])
        roll = RollLayout(1, 144.1, 2950, [Placement(self.rotated, 0, 0, 144.1, 200, True)],
                          used_length_cm=200)
        result = LayoutResult(scan.folder, scan.items, [roll], [], [], [], 2,
                              page_mode=True, roll_width_cm=144.1, roll_length_cm=2950)
        build = MagicMock(return_value=result)
        best = ui.search_until_stopped(scan, 144.1, 2950, .3, False, threading.Event(),
                                       build=build, max_rounds=6)
        self.assertEqual(build.call_count, 3)
        self.assertTrue(_preview_is_valid(scan, best, 144.1, 2950, .3))
        w._on_layout_worker_done(best)
        final = w._layout_done.call_args.args[0]
        self.assertEqual(final.items, w.scan_result.items)
        self.assertEqual(final.unplaced, [self.large])
        self.assertIn("#58", ui.build_report_html(final, w.scan_result))
        self.assertFalse(best.unplaced)

    @patch.object(ui, "LayoutWorker")
    def test_all_blocked_then_wider_roll(self, worker):
        w = self.window
        w.combo_budget.currentText.return_value = "关闭"
        w.scan_result.items = [self.large, item(60, 15, 3000)]
        ui.MainWindow.start_layout(w)
        worker.assert_not_called()
        empty = w._layout_done.call_args.args[0]
        self.assertEqual(empty.unplaced, w.scan_result.items)
        self.assertIn("#60", ui.build_report_html(empty, w.scan_result))
        w.combo_width.currentText.return_value = "1460 mm"
        ui.MainWindow.start_layout(w)
        self.assertEqual(worker.call_args.args[0].items, [self.large])


if __name__ == "__main__":
    unittest.main()
