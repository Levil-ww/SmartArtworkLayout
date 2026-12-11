import sys
from pathlib import Path
import pytest
import tifffile
from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.scanner import scan_files
from app.exporter import export_layout
from app.models import Placement, RollLayout, LayoutResult


def test_rgba_export_composites_on_white_and_preserves_opaque(tmp_path):
    p = tmp_path / 'rgba.png'
    im = Image.new('RGBA', (150, 150), (10, 20, 30, 255))
    im.paste((255, 0, 0, 0), (0, 0, 50, 150))
    im.paste((255, 0, 0, 128), (50, 0, 100, 150))
    im.save(p, dpi=(150, 150))
    item = scan_files([p]).items[0]
    placement = Placement(item, 0, 0, item.actual_w_cm, item.actual_h_cm, False)
    roll = RollLayout(1, 4, 4, [placement])
    layout = LayoutResult(tmp_path, [item], [roll], [], [], [], None, roll_width_cm=4)
    result = export_layout(layout, tmp_path / 'output', compression='none')
    pixels = tifffile.imread(result.files[0].path)
    assert pixels[70, 20].tolist() == [255, 255, 255]
    assert pixels[70, 70].tolist() == [255, 127, 127]
    assert pixels[70, 120].tolist() == [10, 20, 30]


@pytest.mark.parametrize('orientation', [5, 6, 7, 8])
def test_orientation_swaps_dpi_axes_and_preserves_physical_dimensions(tmp_path, orientation):
    p = tmp_path / 'rotated.jpg'
    exif = Image.Exif()
    exif[274] = orientation
    Image.new('RGB', (300, 600)).save(p, dpi=(100, 200), exif=exif)
    item = scan_files([p]).items[0]
    assert (item.width_px, item.height_px) == (600, 300)
    assert (item.dpi_x, item.dpi_y) == (200, 100)
    assert (item.actual_w_cm, item.actual_h_cm) == (7.62, 7.62)


def test_rotated_export_retains_physical_size_and_opaque_color(tmp_path):
    p = tmp_path / 'source.png'
    Image.new('RGB', (150, 300), (12, 87, 203)).save(p, dpi=(150, 150))
    item = scan_files([p]).items[0]
    placement = Placement(item, 0, 0, item.actual_h_cm, item.actual_w_cm, True)
    roll = RollLayout(1, 6, 6, [placement])
    layout = LayoutResult(tmp_path, [item], [roll], [], [], [], None, roll_width_cm=6)
    result = export_layout(layout, tmp_path / 'output', compression='lzw')
    with tifffile.TiffFile(result.files[0].path) as tif:
        assert tif.pages[0].tags['XResolution'].value == (150, 1)
        assert tif.pages[0].tags['YResolution'].value == (150, 1)
        pixels = tif.asarray()
    assert pixels.shape[0] == 150
    assert pixels[75, 150].tolist() == [12, 87, 203]


def test_palette_transparency_uses_white_background(tmp_path):
    p = tmp_path / 'palette.png'
    im = Image.new('P', (150, 150), 0)
    im.putpalette([255, 0, 0] + [0] * 765)
    im.save(p, transparency=0, dpi=(150, 150))
    item = scan_files([p]).items[0]
    placement = Placement(item, 0, 0, item.actual_w_cm, item.actual_h_cm, False)
    layout = LayoutResult(tmp_path, [item], [RollLayout(1, 4, 4, [placement])], [], [], [], None, roll_width_cm=4)
    pixels = tifffile.imread(export_layout(layout, tmp_path / 'output').files[0].path)
    assert pixels[70, 70].tolist() == [255, 255, 255]


def test_changed_source_is_rejected_before_export(tmp_path):
    p = tmp_path / 'source.png'
    Image.new('RGB', (150, 150), 'red').save(p, dpi=(150, 150))
    item = scan_files([p]).items[0]
    layout = LayoutResult(tmp_path, [item], [RollLayout(1, 4, 4, [Placement(item, 0, 0, item.actual_w_cm, item.actual_h_cm, False)])], [], [], [], None, roll_width_cm=4)
    Image.new('RGB', (150, 150), 'blue').save(p, dpi=(150, 150))
    with pytest.raises(ValueError, match='source.png'):
        export_layout(layout, tmp_path / 'output')
    assert not list(tmp_path.glob('output*.tif'))


def test_page_bottom_is_not_clipped(tmp_path):
    p = tmp_path / 'source.png'
    Image.new('RGB', (60, 60), 'red').save(p)
    from app.models import ImageItem
    item = ImageItem(1, p, p.name, 60, 60, 150, 150, 'RGB', 1.01, 1.01)
    layout = LayoutResult(tmp_path, [item], [RollLayout(1, 2, 2.02, [Placement(item, 0, 1.01, 1.01, 1.01, False)])], [], [], [], None, roll_width_cm=2, page_mode=True)
    pixels = tifffile.imread(export_layout(layout, tmp_path / 'output').files[0].path)
    assert pixels.shape[0] >= 120
    assert pixels[119, 20].tolist() == [255, 0, 0]


def test_transparent_preview_matches_export(tmp_path):
    from app.ui import ThumbnailLoader
    p = tmp_path / 'source.png'
    Image.new('RGBA', (100, 100), (255, 0, 0, 0)).save(p)
    pixel = ThumbnailLoader._load(p, False, 100).pixelColor(50, 50)
    assert pixel.getRgb()[:3] == (255, 255, 255)


def test_export_embeds_srgb_profile(tmp_path):
    p = tmp_path / 'source.png'
    Image.new('RGB', (150, 150), 'red').save(p, dpi=(150, 150))
    item = scan_files([p]).items[0]
    layout = LayoutResult(tmp_path, [item], [RollLayout(1, 4, 4, [Placement(item, 0, 0, item.actual_w_cm, item.actual_h_cm, False)])], [], [], [], None, roll_width_cm=4)
    with tifffile.TiffFile(export_layout(layout, tmp_path / 'output').files[0].path) as tif:
        assert 34675 in tif.pages[0].tags


def test_profiled_rgb_converts_to_srgb_and_rejects_invalid_profile(tmp_path):
    from PIL import ImageCms
    from app.exporter import _ImageCache
    p = tmp_path / 'profiled.png'
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
    Image.new('RGB', (20, 20), (12, 87, 203)).save(p, icc_profile=profile)
    assert _ImageCache().get(p, False).getpixel((10, 10)) == (12, 87, 203)
    Image.new('RGB', (20, 20), 'red').save(p, icc_profile=b'invalid')
    with pytest.raises(ValueError):
        _ImageCache().get(p, False)
