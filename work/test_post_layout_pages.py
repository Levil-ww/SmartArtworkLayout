import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'outputs' / '源码'))
from app.models import ImageItem, Placement, RollLayout, LayoutResult
from app.pages import paginate_layout


def layout_for(intervals, length):
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', 20, b-a)
             for i, (a, b) in enumerate(intervals, 1)]
    placements = [Placement(item, 0, a, 20, b-a, False) for item, (a, b) in zip(items, intervals)]
    roll = RollLayout(1, 100, 3000, placements, [], length)
    return LayoutResult(Path('.'), items, [roll], [], [], [], None, roll_width_cm=100, roll_length_cm=3000, single_roll=True)


def test_exact_and_tail():
    original = layout_for([(0, 1000), (1000, 1275.8)], 1275.8)
    result = paginate_layout(original, [1000])
    assert [r.max_length_cm for r in result.rolls] == [1000, 275.8]
    assert [p.item.index for r in result.rolls for p in r.placements] == [1, 2]
    assert result.rolls[1].placements[0].y_cm == 0


def test_avoid_cut():
    original = layout_for([(0, 900), (900, 1100), (1100, 1275.8)], 1275.8)
    result = paginate_layout(original, [1000])
    assert [r.max_length_cm for r in result.rolls] == [900, 375.8]
    assert [p.item.index for r in result.rolls for p in r.placements] == [1, 2, 3]


def test_no_cut():
    original = layout_for([(0, 1100)], 1100)
    try:
        paginate_layout(original, [1000])
    except ValueError:
        pass
    else:
        raise AssertionError('无安全切点必须提示')

if __name__ == '__main__':
    test_exact_and_tail(); test_avoid_cut(); test_no_cut()
    print('post-layout pagination tests passed')

def test_ui_paginates_after_layout():
    import os
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    from PyQt5.QtWidgets import QApplication
    from app.models import ScanResult
    from app.ui import MainWindow
    app = QApplication.instance() or QApplication([])
    original = layout_for([(0, 1000), (1000, 1275.8)], 1275.8)
    window = MainWindow()
    window.scan_result = ScanResult(Path('.'), original.items, None, '')
    window._layout_done(original)
    window.edit_pages.setText('10000')
    window.chk_pages.setChecked(True)
    window.apply_pagination()
    assert [r.max_length_cm for r in window.layout_result.rolls] == [1000, 275.8]
    window.chk_pages.setChecked(False)
    window.apply_pagination()
    assert window.layout_result is original
    window.close()

test_ui_paginates_after_layout()

def test_empty_page_exported():
    from tempfile import TemporaryDirectory
    from PIL import Image
    from app.exporter import export_layout
    with TemporaryDirectory() as d:
        path = Path(d) / 'source.png'
        Image.new('RGB', (10, 10), 'red').save(path)
        original = layout_for([(3, 4)], 4)
        original.items[0].path = path
        result = paginate_layout(original, [2])
        exported = export_layout(result, Path(d) / 'out', compression='none')
        assert len(exported.files) == 2

test_empty_page_exported()

def test_large_file_segmentation_never_splits_artwork():
    from app.exporter import _plan_segments, PX_PER_CM
    page = layout_for([(0, 3)], 3).rolls[0]
    try:
        _plan_segments(page, round(3 * PX_PER_CM), round(2 * PX_PER_CM), avoid_cut=True)
    except ValueError:
        pass
    else:
        raise AssertionError('文件分段不能切开图稿')

test_large_file_segmentation_never_splits_artwork()

def test_window_starts_without_original_layout():
    from PyQt5.QtWidgets import QApplication
    from app.ui import MainWindow
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    assert window._unpaged_layout is None
    window.close()

test_window_starts_without_original_layout()

def test_export_preserves_each_page_length_and_artwork():
    from tempfile import TemporaryDirectory
    from PIL import Image
    import tifffile
    from app.exporter import export_layout, PX_PER_CM
    with TemporaryDirectory() as d:
        source = Path(d) / 'source.png'
        Image.new('RGB', (10, 10), (200, 0, 0)).save(source)
        original = layout_for([(0, 1), (1, 1.5)], 1.5)
        for item in original.items:
            item.path = source
        pages = paginate_layout(original, [1])
        output = export_layout(pages, Path(d) / 'out', compression='none')
        assert len(output.files) == 2
        assert [f.height_px for f in output.files] == [round(PX_PER_CM), round(.5 * PX_PER_CM)]
        for f in output.files:
            with tifffile.TiffFile(f.path) as tif:
                assert (tif.asarray()[:, :, 0] == 200).any()

test_export_preserves_each_page_length_and_artwork()
