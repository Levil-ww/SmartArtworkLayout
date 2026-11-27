import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'outputs' / '源码'))
from app.models import ImageItem, cm_to_units as u
from app import packer
from app.packer import _ItemRect, _Packed, _PackResult


def item(index, w, h):
    return ImageItem(index, Path(str(index)), str(index), 1, 1, 150, 150, 'RGB', w, h)


def test_exchange_two_neighbors_for_larger_unplaced_piece():
    a, b, c = item(1, 40, 50), item(2, 40, 50), item(3, 100, 50)
    placed = [_Packed(a, u(0), u(0), u(40), u(50), False),
              _Packed(b, u(40), u(0), u(40), u(50), False)]
    result = packer._exchange_neighborhood(_PackResult(placed, [], [], u(50)),
                                    [_ItemRect(i, u(i.actual_w_cm), u(i.actual_h_cm)) for i in (a, b, c)],
                                    u(100), u(50), 0, 1.0)
    assert result.packed_area > u(40) * u(50) * 2
    assert [p.item.index for p in result.placements] == [3]


def test_exchange_keeps_layout_when_no_improvement():
    a, b, c = item(1, 40, 50), item(2, 40, 50), item(3, 20, 50)
    placed = [_Packed(a, 0, 0, u(40), u(50), False),
              _Packed(b, u(40), 0, u(40), u(50), False)]
    result = packer._exchange_neighborhood(_PackResult(placed, [], [], u(50)),
                                    [_ItemRect(i, u(i.actual_w_cm), u(i.actual_h_cm)) for i in (a, b, c)],
                                    u(80), u(50), 0, 1.0)
    assert {p.item.index for p in result.placements} == {1, 2}
