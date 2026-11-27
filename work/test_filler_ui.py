import os, sys, tempfile
from pathlib import Path
from unittest.mock import patch
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'outputs' / '源码'))
from PIL import Image
from PyQt5.QtWidgets import QApplication, QFileDialog, QMessageBox
from app.models import ImageItem, ScanResult, RollLayout, Placement, LayoutResult
from app.ui import MainWindow
from app.report import build_report_text
app = QApplication.instance() or QApplication([])
with tempfile.TemporaryDirectory() as d:
    path = Path(d) / 'filler.png'
    Image.new('RGB', (1772, 2953), 'red').save(path, dpi=(150,150))
    original = ImageItem(1, Path(d)/'original.png', 'original.png', 1, 1, 150, 150, 'RGB', 60, 100)
    scan = ScanResult(Path(d), [original], 1, '')
    roll = RollLayout(1, 100, 200, [Placement(original, 0, 0, 60, 100, False)], used_length_cm=100)
    layout = LayoutResult(Path(d), [original], [roll], [], [], [], 1, roll_width_cm=100, roll_length_cm=200, gap_cm=0.3)
    window = MainWindow(); window.scan_result = scan; window._layout_done(layout)
    assert window.btn_fill.isEnabled()
    with patch.object(QFileDialog, 'getOpenFileNames', return_value=([str(path)], '')), patch.object(QMessageBox, 'information'), patch.object(QMessageBox, 'warning'):
        window.upload_fillers()
    assert window.layout_result.filler_packed_count == 1
    assert window.layout_result.packed_count == 2
    assert not window.layout_result.count_mismatch
    assert '原图排版利用率' in build_report_text(window.layout_result, scan)
    window.close()
print('UI filler flow OK')
