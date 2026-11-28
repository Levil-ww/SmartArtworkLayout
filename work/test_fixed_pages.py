import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.models import ImageItem, ScanResult
from app.pages import build_fixed_pages


def make_item(index, w, h):
    return ImageItem(index, Path(str(index)), str(index), 1, 1, 150, 150, 'RGB', w, h)


def test_fixed_pages():
    items = [make_item(i, 100, 100) for i in range(1, 4)] + [make_item(4, 300, 300)]
    result = build_fixed_pages(ScanResult(Path('.'), items, None, ''), 100, 200, 0, budget_sec=0)
    assert result.page_mode
    assert len(result.rolls) == 2
    assert [len(r.placements) for r in result.rolls] == [2, 1]
    assert [r.max_length_cm for r in result.rolls] == [200, 100]
    assert [i.index for i in result.unplaced] == [4]
    assert sorted(p.item.index for r in result.rolls for p in r.placements) == [1, 2, 3]
    assert all(p.right_cm <= r.width_cm and p.bottom_cm <= r.max_length_cm for r in result.rolls for p in r.placements)

if __name__ == '__main__':
    test_fixed_pages()
    print('fixed page tests passed')


def test_ui_uses_roll_length_as_page_length():
    import os
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    from PyQt5.QtWidgets import QApplication
    from app.ui import MainWindow
    app = QApplication.instance() or QApplication([])
    items = [make_item(i, 100, 100) for i in range(1, 4)]
    win = MainWindow()
    try:
        win.scan_result = ScanResult(Path('.'), items, None, '')
        win.combo_width.setEditText('1000 mm')
        win.spin_length.setValue(2000)
        win.spin_gap.setValue(0)
        win.combo_budget.setCurrentText('关闭')
        assert win.combo_mode.currentText() == '多页'
        win.combo_mode.setCurrentText('多页')
        win.start_layout()
        assert win.layout_worker.wait(30000)
        app.processEvents()
        assert win.layout_result is not None
        assert [len(p.placements) for p in win.layout_result.rolls] == [2, 1]
        assert [p.max_length_cm for p in win.layout_result.rolls] == [200, 100]
    finally:
        win.close()

test_ui_uses_roll_length_as_page_length()

def test_page_export_lengths():
    import tempfile
    from PIL import Image
    from app.exporter import export_layout, PX_PER_CM
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / 'source.png'
        Image.new('RGB', (16, 16), 'red').save(path)
        items = [make_item(i, 1, 1) for i in range(1, 4)]
        for item in items:
            item.path = path
        result = build_fixed_pages(ScanResult(Path(d), items, None, ''), 1, 2, 0, budget_sec=0)
        exports = export_layout(result, Path(d) / 'out', compression='none')
        assert [f.height_px for f in exports.files] == [round(2 * PX_PER_CM), round(PX_PER_CM)]

test_page_export_lengths()

def test_automatic_search_uses_all_pages():
    import threading
    from app.anytime import search_until_stopped
    items = [make_item(i, 100, 100) for i in range(1, 4)]
    result = search_until_stopped(ScanResult(Path('.'), items, None, ''), 100, 200, 0,
                                  False, threading.Event(), build=build_fixed_pages,
                                  stagnant_rounds=1, max_search_sec=3)
    assert result.page_mode and [len(r.placements) for r in result.rolls] == [2, 1]
    assert not result.unplaced

test_automatic_search_uses_all_pages()

def test_page_report_shows_page_lengths():
    from app.report import build_report_text
    items = [make_item(i, 100, 100) for i in range(1, 4)]
    result = build_fixed_pages(ScanResult(Path('.'), items, None, ''), 100, 200, 0, budget_sec=0)
    text = build_report_text(result)
    assert '第 1 页' in text and '第 2 页' in text
    assert '2000 mm' in text and '1000 mm' in text

test_page_report_shows_page_lengths()
