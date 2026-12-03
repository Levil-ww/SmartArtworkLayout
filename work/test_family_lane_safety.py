import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.models import ImageItem, ScanResult, cm_to_units as u
from app.packer import _ItemRect, _Packed, _PackResult, _family_lane_layout, build_layout


def item(i, w, h):
    return ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', w, h)


class FamilyLaneSafetyTests(unittest.TestCase):
    def test_family_lane_retains_gap_between_regions(self):
        items = [item(1, 100, 40), item(2, 80, 60), item(3, 70, 60)]
        rects = [_ItemRect(x, u(x.actual_w_cm), u(x.actual_h_cm)) for x in items]
        result = _family_lane_layout(rects, u(100), u(500), u(.3), 3)
        self.assertEqual(len(result.placements), 3)
        for i, a in enumerate(result.placements):
            for b in result.placements[i + 1:]:
                self.assertTrue(a.x + a.w + u(.3) <= b.x or b.x + b.w + u(.3) <= a.x or
                                a.y + a.h + u(.3) <= b.y or b.y + b.h + u(.3) <= a.y)

    def test_family_lane_preserves_gap_and_orientation(self):
        items = [item(1, 100, 40), item(2, 80, 60), item(3, 70, 60)]
        rects = [_ItemRect(x, u(x.actual_w_cm), u(x.actual_h_cm)) for x in items]
        result = _family_lane_layout(rects, u(100), u(500), u(.3), 3)
        self.assertEqual(len(result.placements), 3)
        for i, a in enumerate(result.placements):
            expected = (u(a.item.actual_h_cm), u(a.item.actual_w_cm)) if a.rotated else (u(a.item.actual_w_cm), u(a.item.actual_h_cm))
            self.assertEqual((a.w, a.h), expected)
            for b in result.placements[i + 1:]:
                self.assertTrue(a.x + a.w + u(.3) <= b.x or b.x + b.w + u(.3) <= a.x or
                                a.y + a.h + u(.3) <= b.y or b.y + b.h + u(.3) <= a.y)

    def test_final_guard_rejects_overlapping_and_wrong_orientation(self):
        a, b, c = item(1, 40, 60), item(2, 30, 30), item(3, 20, 40)
        placements = [_Packed(a, 0, 0, u(40), u(60), False),
                      _Packed(b, u(10), u(10), u(30), u(30), False),
                      _Packed(c, u(60), 0, u(40), u(20), False)]
        invalid = _PackResult(placements, [], [], u(60))
        scan = ScanResult(Path('.'), [a, b, c], 3, '')
        with patch('app.packer._pack_single_roll', return_value=invalid), \
             patch('app.packer._improve_tail', side_effect=lambda packed, *args: packed):
            result = build_layout(scan, 120, 500, .3, budget_sec=0, single_roll=True)
        self.assertEqual([p.item.index for p in result.rolls[0].placements], [1])
        self.assertEqual({x.index for x in result.unplaced}, {2, 3})
        self.assertTrue(any('合法' in w for w in result.warnings))


if __name__ == '__main__':
    unittest.main()
