import math
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
import tifffile
from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.exporter import (
    ExportCancelled,
    PX_PER_CM,
    _plan_range_segments,
    export_layout,
    export_layout_bands,
    export_roll_bands,
)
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


def manual_layout(tmp_path):
    colors = [
        (255, 0, 0), (0, 255, 0), (0, 0, 255),
        (255, 255, 0), (255, 0, 255), (0, 255, 255),
    ]
    items = []
    for i, color in enumerate(colors, start=1):
        source = tmp_path / ('manual-%d.png' % i)
        Image.new('RGB', (20, 20), color).save(source)
        items.append(
            ImageItem(i, source, source.name, 20, 20, 150, 150, 'RGB', 1, 1))
    spans = [(8, 4), (5, 4), (10, 10), (18, 8), (24, 8), (40, 5)]
    placements = [
        Placement(item, 0 if item.index == 3 else 1, y, 1, h, False)
        for item, (y, h) in zip(items, spans)
    ]
    roll = RollLayout(1, 2, 50, placements, used_length_cm=45)
    layout = LayoutResult(
        tmp_path, items, [roll], [], [], [], None, roll_width_cm=2)
    return layout


def test_manual_selection_exports_only_selected_images_and_full_length(tmp_path):
    from app.ui import MainWindow

    layout = manual_layout(tmp_path)
    window = SimpleNamespace(
        canvas=SimpleNamespace(selected_printed={3}), layout_result=layout)
    info = MainWindow._selection_group_info(window)

    # 未选图稿即使跨越上下边界，也不扩大选中图 3 的 10～20cm 范围。
    assert info == (1, [(10, 20)], 1)

    class Control:
        def setText(self, text):
            self.text = text

        def setEnabled(self, enabled):
            self.enabled = enabled

    window.btn_remove_printed = Control()
    window.btn_export_sel = Control()
    window.btn_export_rest = Control()
    window.lbl_status = Control()
    window.canvas.select_printed_mode = True
    window._selection_group_info = lambda: info
    window._remaining_group_info = lambda: None
    window._update_select_hint = lambda: None
    MainWindow._printed_selection_changed(window, 1)
    assert window.btn_export_sel.enabled
    assert '合并导出长 100 mm' in window.lbl_status.text
    assert '仅导出选中图稿' in window.lbl_status.text

    result = export_roll_bands(
        layout, info[0], info[1], tmp_path / 'manual',
        compression='none', selected_indices={3})

    assert len(result.files) == 1
    exported = result.files[0]
    assert exported.height_px == math.ceil(20 * PX_PER_CM) - round(10 * PX_PER_CM)
    assert not exported.cut_through_image
    pixels = tifffile.imread(exported.path)
    assert pixels[0, 0].tolist() == [0, 0, 255]
    assert pixels[-1, 0].tolist() == [0, 0, 255]
    # 右半卷原本有其他图稿，选中导出后必须全部留白。
    assert (pixels[:, -1] == 255).all()


def test_manual_non_contiguous_selection_merges_bands(tmp_path):
    """不连续的选中组合按顺序拼接为一张 TIFF，中间未选区域整段跳过。"""
    from app.ui import MainWindow

    layout = manual_layout(tmp_path)
    window = SimpleNamespace(
        canvas=SimpleNamespace(selected_printed={1, 6}), layout_result=layout)
    info = MainWindow._selection_group_info(window)

    # 图 1 在 8～12cm、图 6 在 40～45cm，中间 28cm 未选区域不导出。
    assert info == (1, [(8, 12), (40, 45)], 2)

    result = export_roll_bands(
        layout, 1, info[1], tmp_path / 'merged',
        compression='none', selected_indices={1, 6})

    assert len(result.files) == 1
    exported = result.files[0]
    assert exported.height_px == round(4 * PX_PER_CM) + round(5 * PX_PER_CM)
    pixels = tifffile.imread(exported.path)
    # 两段上下相接：顶部是图 1（红），底部是图 6（青）。
    assert pixels[0, 100].tolist() == [255, 0, 0]
    assert pixels[-1, 100].tolist() == [0, 255, 255]


def test_remaining_group_info_skips_selected_images(tmp_path):
    """未选图稿按纵向连续段合并，被选图稿所在的区域不进入导出段。"""
    from app.ui import MainWindow

    layout = manual_layout(tmp_path)
    window = SimpleNamespace(
        canvas=SimpleNamespace(selected_printed={3}), layout_result=layout)
    segments, count, total_mm = MainWindow._remaining_group_info(window)

    # 图 2+1 相接成 5～12cm，图 4+5 相接成 18～32cm，图 6 单独 40～45cm；
    # 选中图 3 的 10～20cm 不参与，剩余总长 26cm。
    assert segments == [(1, 5, 12), (1, 18, 32), (1, 40, 45)]
    assert count == 5
    assert total_mm == pytest.approx(260.0)


def test_remaining_export_ignores_selected_images(tmp_path):
    """已选图稿即使跨在剩余段边界上，导出剩余时也不得误报「图稿跨越」。"""
    layout = manual_layout(tmp_path)
    sel = {3}
    # 图 3（10～20cm）跨越剩余段边界 12cm，导出剩余前必须先剔除它。
    segments = [(1, 5, 12), (1, 18, 32), (1, 40, 45)]
    remaining = {p.item.index for r in layout.rolls for p in r.placements
                 if p.item.index not in sel}
    assert remaining == {1, 2, 4, 5, 6}

    result = export_layout_bands(
        layout, segments, tmp_path / 'rest', compression='none',
        selected_indices=remaining)

    assert len(result.files) == 1
    exported = result.files[0]
    assert exported.height_px == (round(7 * PX_PER_CM) + round(14 * PX_PER_CM)
                                  + round(5 * PX_PER_CM))
    pixels = tifffile.imread(exported.path)
    # 已选的图 3（蓝色）不应出现在剩余导出里。
    assert not ((pixels == [0, 0, 255]).all(axis=2)).any()


def test_layout_bands_concatenate_across_pages(tmp_path):
    """跨页导出：各页横带按页序首尾相接成一张连续 TIFF。"""
    layout = layout_for(tmp_path, True, 2)
    result = export_layout_bands(
        layout, [(1, 0, .3), (2, 0, .3)], tmp_path / 'rest', compression='none')

    assert len(result.files) == 1
    exported = result.files[0]
    assert exported.height_px == round(.3 * PX_PER_CM) * 2
    pixels = tifffile.imread(exported.path)
    assert pixels[0, 0].tolist() == [255, 0, 0]
    assert pixels[-1, 0].tolist() == [255, 0, 0]


def test_manual_slice_size_split_never_cuts_an_image(tmp_path):
    layout = manual_layout(tmp_path)
    source = layout.items[0].path
    item = ImageItem(1, source, source.name, 20, 20, 150, 150, 'RGB', 1, 100)
    roll = RollLayout(1, 2, 100, [Placement(item, 0, 0, 1, 100, False)])

    with pytest.raises(ValueError, match='不截断图稿'):
        _plan_range_segments(roll, 0, round(100 * PX_PER_CM), 100)


def test_manual_slice_size_split_can_use_an_earlier_gap(tmp_path):
    layout = manual_layout(tmp_path)
    items = layout.items[:2]
    placements = [
        Placement(items[0], 0, 0, 1, 1, False),
        Placement(items[1], 0, 1.5, 1, 2.5, False),
    ]
    roll = RollLayout(1, 2, 8, placements)
    end = round(8 * PX_PER_CM)

    segments = _plan_range_segments(roll, 0, end, 300)

    assert segments[0][0] == 0
    assert segments[-1][1] == end
    assert all(not cut_through for _, _, cut_through in segments)
    assert all(b[0] == a[1] for a, b in zip(segments, segments[1:]))
