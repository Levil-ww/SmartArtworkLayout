import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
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
from app.pages import build_fixed_pages
from app.report import build_report_html, build_report_text

def test_page_report():
    # 界面已改为「多页/单页」下拉，多页模式以卷长作为每页长度上限；
    # 这里直接走排版入口验证分页与报表，不驱动 Qt 事件循环。
    # 原因：offscreen 平台下 processEvents 处理排版完成信号时（canvas
    # 预览渲染）会触发 0xC0000005 访问冲突，无法在无头环境跑完整 UI。
    item = ImageItem(1, Path('x'), 'x', 1, 1, 150, 150, 'RGB', 50, 50)
    scan = ScanResult(Path('.'), [item], None, '')
    result = build_fixed_pages(scan, 100, 2000, 0.3, budget_sec=0,
                               cpsat_cutting=False)
    assert result.page_mode
    assert len(result.rolls) == 1
    assert result.rolls[0].max_length_cm <= 2000
    html = build_report_html(result, scan)
    # 单页模式 HTML 不逐页罗列「第 N 页」，只在多页时展开
    assert '利用率' in html and '张数核对' in html
    assert '第 1 页' in build_report_text(result, scan)

test_page_report()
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


def test_report_hides_dpi_and_parallel_messages_but_keeps_other_warnings():
    item = ImageItem(1, Path('x'), 'x', 1, 1, 151, 151, 'RGB', 50, 50)
    item.warnings = ['文件 DPI 为 151×151，不是 150；实际尺寸按文件 DPI 换算，请确认原图', '图稿其他告警']
    scan = ScanResult(Path('.'), [item], None, '')
    result = build_fixed_pages(scan, 100, 2000, 0.3, budget_sec=0, cpsat_cutting=False)
    result.warnings.append('已并行比较 3 种图序，采用较优方案')
    result.warnings.append('其他排版告警')
    html = build_report_html(result, scan)
    assert '文件 DPI 为' not in html
    assert '已并行比较' not in html
    assert '图稿其他告警' in html
    assert '其他排版告警' in html
