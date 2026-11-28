import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.models import ImageItem, ScanResult, Placement, RollLayout, LayoutResult
from app.packer import build_layout, add_fillers, plan_fillers

def item(i, w, h):
    return ImageItem(i, Path(f'{i}.png'), f'{i}.png', 100, 100, 150, 150, 'RGB', w, h)

class FillerTests(unittest.TestCase):
    def test_fill_preserves_original_and_does_not_extend_roll(self):
        original_item = item(1, 60, 100)
        roll = RollLayout(1, 100, 200, [Placement(original_item, 0, 0, 60, 100, False)], used_length_cm=100)
        base = LayoutResult(Path('.'), [original_item], [roll], [], [], [], None, roll_width_cm=100, roll_length_cm=200, gap_cm=0.3)
        original = base.rolls[0].placements[0]
        result = add_fillers(base, [item(2, 30, 50), item(3, 90, 190)])
        self.assertEqual(result.rolls[0].placements[0], original)
        self.assertEqual(result.rolls[0].used_length_cm, base.rolls[0].used_length_cm)
        self.assertEqual([p.item.index for p in result.rolls[0].placements], [1, 2])
        self.assertEqual([i.index for i in result.unplaced], [3])
        self.assertGreater(result.overall_utilization, base.overall_utilization)
        a, b = result.rolls[0].placements
        self.assertTrue(a.right_cm + base.gap_cm <= b.x_cm or b.right_cm + base.gap_cm <= a.x_cm or a.bottom_cm + base.gap_cm <= b.y_cm or b.bottom_cm + base.gap_cm <= a.y_cm)
        self.assertLessEqual(b.right_cm, 100)
        self.assertLessEqual(b.bottom_cm, 100)
        self.assertEqual(base.packed_count, 1)
        self.assertEqual(result.filler_count, 2)
        self.assertEqual(result.filler_packed_count, 1)
        self.assertAlmostEqual(result.original_utilization, base.overall_utilization)


class PlanTests(unittest.TestCase):
    def test_plan_sizes_fit_and_reach_95(self):
        scan = ScanResult(Path('.'), [item(1, 60, 100)], None, '')
        lay = build_layout(scan, 150, 1000, 0.3, budget_sec=0, single_roll=True)
        plan = plan_fillers(lay)
        self.assertIsNotNone(plan)
        self.assertGreater(plan.needed_area_cm2, 0)
        self.assertTrue(plan.reaches_target)
        self.assertTrue(plan.specs)
        fillers = [item(100 + k, s.w_cm, s.h_cm) for k, s in enumerate(plan.specs)]
        filled = add_fillers(lay, fillers)
        self.assertEqual(filled.filler_packed_count, len(fillers))
        self.assertEqual(filled.rolls[0].used_length_cm, lay.rolls[0].used_length_cm)
        self.assertAlmostEqual(filled.overall_utilization, plan.projected_utilization, places=6)
        self.assertGreaterEqual(filled.overall_utilization, 0.95)


if __name__ == '__main__': unittest.main()




class SearchTests(unittest.TestCase):
    def test_single_roll_keeps_best_layout_for_same_images(self):
        from app.packer import _ItemRect, _pack_roll_top, _orders, _pack_once, _compact
        from app.models import cm_to_units
        dims = [(60, 95), (50, 65), (70, 80), (40, 100), (35, 55), (55, 90)]
        rects = [_ItemRect(item(i + 1, w, h), cm_to_units(w), cm_to_units(h)) for i, (w, h) in enumerate(dims)]
        W, L, gap = cm_to_units(144), cm_to_units(1000), cm_to_units(0.3)
        candidates = [_pack_once(W, L, gap, order, mode) for order in _orders(rects, 1, 0) for mode in ('bssf', 'baf', 'bl')]
        candidates = [r for r in candidates if len(r.placements) == len(rects)]
        optimum = min(max(p.y + p.h for p in _compact(r.placements, W, L, gap)) for r in candidates)
        result = _pack_roll_top(rects, W, L, gap, 1, top=1, effort=0)[0]
        self.assertLessEqual(result.used_height, optimum)

