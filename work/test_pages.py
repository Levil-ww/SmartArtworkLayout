import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'outputs' / '源码'))
from app.pages import page_lengths, build_pages
from app.models import ImageItem, ScanResult


def test_lengths():
    assert page_lengths(3000, [2000]) == [2000, 1000]
    assert page_lengths(2500, [1000, 1000]) == [1000, 1000, 500]
    for values in ([0], [3001], [-1]):
        try:
            page_lengths(3000, values)
        except ValueError:
            pass
        else:
            raise AssertionError(values)


def test_pages():
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', 50, 50) for i in range(5)]
    scan = ScanResult(Path('.'), items, None, '')
    result = build_pages(scan, 100, 300, 0, [200, 100], budget_sec=0)
    assert [p.max_length_cm for p in result.rolls] == [200, 100]
    ids = [p.item.index for page in result.rolls for p in page.placements]
    assert len(ids) == len(set(ids)) == 5
    assert all(p.right_cm <= page.width_cm and p.bottom_cm <= page.max_length_cm for page in result.rolls for p in page.placements)
    assert result.page_mode

if __name__ == '__main__':
    test_lengths()
    test_pages()
    print('page tests passed')
from tempfile import TemporaryDirectory
from PIL import Image
import tifffile
from app.exporter import export_layout, PX_PER_CM

def test_export_full_page():
    with TemporaryDirectory() as directory:
        d = Path(directory)
        image = d / 'source.png'
        Image.new('RGB', (10, 10), 'red').save(image)
        item = ImageItem(1, image, image.name, 10, 10, 150, 150, 'RGB', 1, 1)
        scan = ScanResult(d, [item], None, '')
        result = build_pages(scan, 2, 4, 0, [3], budget_sec=0)
        exported = export_layout(result, d / 'output', compression='none')
        assert len(exported.files) == 1
        with tifffile.TiffFile(exported.files[0].path) as tif:
            assert tif.pages[0].shape[0] == round(3 * PX_PER_CM)

test_export_full_page()
import os
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PyQt5.QtWidgets import QApplication
from app.ui import MainWindow
from app.report import build_report_html, build_report_text

def test_ui_and_report():
    app = QApplication.instance() or QApplication([])
    item = ImageItem(1, Path('x'), 'x', 1, 1, 150, 150, 'RGB', 50, 50)
    scan = ScanResult(Path('.'), [item], None, '')
    window = MainWindow()
    window.scan_result = scan
    window.chk_pages.setChecked(True)
    window.spin_length.setValue(30000)
    window.edit_pages.setText('20000')
    window.combo_budget.setCurrentText('关闭')
    window.start_layout()
    assert window.layout_worker.wait(30000)
    app.processEvents()
    result = window.layout_result
    assert result is not None
    assert [p.max_length_cm for p in result.rolls] == [2000, 1000]
    html = build_report_html(result, scan)
    assert '第 1 页' in html and '页面利用率' in html
    assert '第 2 页' in build_report_text(result, scan)
    assert '共 2 页' in window.lbl_layout_stat.text()
    window.close()

test_ui_and_report()
def test_geometry_and_unplaced():
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', w, h)
             for i, (w, h) in enumerate([(60, 60), (40, 30), (50, 40), (20, 20), (200, 200)], 1)]
    scan = ScanResult(Path('.'), items, None, '')
    result = build_pages(scan, 100, 150, 1, [100], budget_sec=0)
    assert len(result.rolls) == 2 and result.unplaced[-1].index == 5
    placed = [p.item.index for page in result.rolls for p in page.placements]
    assert len(placed) == len(set(placed))
    assert set(placed).isdisjoint({i.index for i in result.unplaced})
    assert set(placed) | {i.index for i in result.unplaced} == {1, 2, 3, 4, 5}
    for page in result.rolls:
        for p in page.placements:
            assert p.x_cm >= 0 and p.y_cm >= 0 and p.right_cm <= page.width_cm and p.bottom_cm <= page.max_length_cm
        for i, a in enumerate(page.placements):
            for b in page.placements[i+1:]:
                assert (a.right_cm + 1 <= b.x_cm + .001 or b.right_cm + 1 <= a.x_cm + .001 or
                        a.bottom_cm + 1 <= b.y_cm + .001 or b.bottom_cm + 1 <= a.y_cm + .001)

test_geometry_and_unplaced()

def test_repeated_page_length():
    assert page_lengths(3000, [1000]) == [1000, 1000, 1000]
    assert page_lengths(2500, [1000]) == [1000, 1000, 500]

test_repeated_page_length()
def test_disabled_search_has_one_candidate():
    result = build_pages(ScanResult(Path('.'), [], None, ''), 100, 500, 0, [100], budget_sec=0)
    assert result.search_trials == 1

test_disabled_search_has_one_candidate()
