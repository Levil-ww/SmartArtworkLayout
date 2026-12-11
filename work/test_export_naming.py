from pathlib import Path
import sys
import pytest
from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.exporter import export_layout, ExportCancelled
from app.models import ImageItem, Placement, RollLayout, LayoutResult
from app.naming import export_batch_name


def layout_for(tmp_path, page=False, pages=1):
    source = tmp_path / 'source.png'
    Image.new('RGB', (20, 20), 'red').save(source)
    item = ImageItem(1, source, source.name, 20, 20, 150, 150, 'RGB', .3, .3)
    placement = Placement(item, 0, 0, .3, .3, False)
    rolls = [RollLayout(i, 1, 1, [placement]) for i in range(1, pages + 1)]
    return LayoutResult(tmp_path, [item], rolls, [], [], [], None, roll_width_cm=1, page_mode=page)


def test_batch_name_from_folder():
    assert export_batch_name('26121050(\u53cc\u9762\u683c-\u5355\u4ef6)34+5\u5f20') == '26121050'
    assert export_batch_name('\u666e\u901a\u6279\u6b21') == '\u666e\u901a\u6279\u6b21'


def test_single_and_multiple_pages_use_sequential_names(tmp_path):
    result = export_layout(layout_for(tmp_path, True, 2), tmp_path / '26121050', compression='none')
    assert [f.path.name for f in result.files] == ['26121050-1.tif', '26121050-2.tif']


def test_existing_files_are_not_overwritten_and_numbers_increase(tmp_path):
    for n in (1, 3):
        (tmp_path / f'result-{n}.tif').write_bytes(b'old')
    result = export_layout(layout_for(tmp_path, True, 2), tmp_path / 'result', compression='none')
    assert [f.path.name for f in result.files] == ['result-2.tif', 'result-4.tif']
    assert (tmp_path / 'result-1.tif').read_bytes() == b'old'
    assert (tmp_path / 'result-3.tif').read_bytes() == b'old'


def test_cancel_keeps_existing_output(tmp_path):
    original = tmp_path / 'result-1.tif'
    original.write_bytes(b'old')
    with pytest.raises(ExportCancelled):
        export_layout(layout_for(tmp_path), tmp_path / 'result', compression='none', cancel=lambda: True)
    assert original.read_bytes() == b'old'
    assert not (tmp_path / 'result-2.tif').exists()


def test_missing_source_file_reports_readable_error(tmp_path):
    """源文件在排版后被移动/删除或网络共享断开时，应给出可读原因而不是抛 FileNotFoundError。"""
    from app.scanner import file_sha256
    layout = layout_for(tmp_path)
    item = layout.items[0]
    item.content_sha256 = file_sha256(item.path)
    item.path.unlink()
    with pytest.raises(ValueError) as excinfo:
        export_layout(layout, tmp_path / 'result', compression='none')
    message = str(excinfo.value)
    assert '无法读取' in message
    assert item.filename in message
    assert not (tmp_path / 'result-1.tif').exists()
