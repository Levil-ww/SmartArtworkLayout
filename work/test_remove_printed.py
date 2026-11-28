import os, sys, tempfile
from pathlib import Path
from unittest.mock import patch
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMessageBox
from PIL import Image
from app.models import ImageItem, ScanResult, RollLayout, Placement, LayoutResult
from app.ui import MainWindow
from app.packer import build_layout
from app.exporter import export_layout

app = QApplication.instance() or QApplication([])
with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    items = [ImageItem(i, root / ('%d.png' % i), '%d.png' % i, 1, 1, 150, 150, 'RGB', 10, 10) for i in range(1, 5)]
    for item in items:
        Image.new('RGB', (10, 10)).save(item.path)
    scan = ScanResult(root, items[:3], 3, '')
    roll = RollLayout(1, 100, 100, [Placement(items[0], 0, 0, 10, 10, False), Placement(items[3], 15, 0, 10, 10, False)], used_length_cm=10)
    layout = LayoutResult(root, items, [roll], [items[1], items[2]], [], [], 3, filler_indices=[4])
    w = MainWindow(); w._load_scan(scan, str(root))
    with patch.object(QMessageBox, 'warning'):
        w._layout_done(layout)
    w.canvas.set_scale(4); w.show(); app.processEvents()
    w.btn_select_printed.click(); app.processEvents()
    rect = next(rect for rect, pl, _ in w.canvas._hits if pl.item.index == 1)
    QTest.mouseClick(w.canvas, Qt.LeftButton, pos=QPoint(int(rect.center().x()), int(rect.center().y())))
    assert w.canvas.selected_printed == {1}
    QTest.mouseClick(w.canvas, Qt.LeftButton, pos=QPoint(int(rect.center().x()), int(rect.center().y())))
    assert not w.canvas.selected_printed
    QTest.mouseClick(w.canvas, Qt.LeftButton, pos=QPoint(int(rect.center().x()), int(rect.center().y())))
    with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
        w.remove_printed()
    assert [i.index for i in w.scan_result.items] == [2, 3, 4]
    assert all(i.path.exists() for i in items)
    assert w.scan_result.expected_count is None
    assert w.layout_result is None and not w.btn_export.isEnabled()
    assert not w.canvas.selected_printed
    relayout = build_layout(w.scan_result, 25, 100, 0.3, budget_sec=0, single_roll=True)
    assert {p.item.index for r in relayout.rolls for p in r.placements} == {2, 3, 4}
    result = export_layout(relayout, root / 'reprint', compression='lzw')
    assert result.files and all(f.path.exists() for f in result.files)
    w.close()
print('remove printed UI flow OK')
