import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'outputs' / '源码'))
from app.models import ImageItem, cm_to_units as u
from app.packer import _ItemRect, _Packed, _PackResult, _fill_remaining, _exchange_remaining


def item(index, w, h):
    return ImageItem(index, Path(str(index)), str(index), 1, 1, 150, 150, 'RGB', w, h)


class RemainingFillTests(unittest.TestCase):
    def test_duplicate_candidate_is_never_inserted_twice(self):
        a, b = item(1, 40, 40), item(2, 30, 30)
        roll = _PackResult([_Packed(a, 0, 0, u(40), u(40), False)], [], [], u(100))
        rect = _ItemRect(b, u(30), u(30))
        result = _fill_remaining(roll, [rect, rect], u(120), u(200), u(.3))
        self.assertEqual([p.item.index for p in result.placements].count(2), 1)

    def test_swap_smaller_piece_for_larger_remaining_piece(self):
        a, b, c = item(1, 60, 100), item(2, 30, 40), item(3, 50, 80)
        roll = _PackResult([_Packed(a, 0, 0, u(60), u(100), False),
                            _Packed(b, u(60.3), 0, u(30), u(40), False)], [], [], u(100))
        result = _exchange_remaining(roll, [_ItemRect(c, u(50), u(80))], u(121), u(200), u(.3), 1)
        self.assertEqual({p.item.index for p in result.placements}, {1, 3})
        self.assertGreater(result.packed_area, roll.packed_area)
        self.assertLessEqual(result.used_height, roll.used_height)

    def test_insert_remaining_without_extending_roll_and_preserve_gap(self):
        a, b, c = item(1, 60, 100), item(2, 60, 40), item(3, 40, 50)
        roll = _PackResult([_Packed(a, 0, 0, u(60), u(100), False),
                            _Packed(b, u(60.3), 0, u(60), u(40), False)], [], [], u(100))
        result = _fill_remaining(roll, [_ItemRect(c, u(40), u(50))], u(121), u(200), u(.3))
        self.assertEqual({p.item.index for p in result.placements}, {1, 2, 3})
        self.assertLessEqual(result.used_height, u(100))
        for i, p in enumerate(result.placements):
            self.assertTrue(0 <= p.x and p.x + p.w <= u(121))
            for q in result.placements[i + 1:]:
                self.assertTrue(p.x + p.w + u(.3) <= q.x or q.x + q.w + u(.3) <= p.x or
                                p.y + p.h + u(.3) <= q.y or q.y + q.h + u(.3) <= p.y)


if __name__ == '__main__':
    unittest.main()
