import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from app.models import ImageItem,cm_to_units as u
from app.packer import _Packed, _PackResult, _improve_cpsat, _improve_cpsat_neighborhood

def item(i, w, h):
    return ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', w, h)


def mixed_layout(with_obstacle=False):
    a, b, c, d = item(1, 20, 120), item(2, 50, 50), item(3, 50, 50), item(4, 40, 40)
    ps = [
        _Packed(a, 0, 0, u(20), u(120), False),
        _Packed(b, u(20.3), 0, u(50), u(50), False),
        _Packed(c, u(20.3), u(50.3), u(50), u(50), False),
        _Packed(d, u(20.3), u(100.6), u(40), u(40), False),
    ]
    if with_obstacle:
        obstacle = item(5, 9.7, 20)
        ps.append(_Packed(obstacle, u(120.3), 0, u(9.7), u(20), False))
    used = max(p.y + p.h for p in ps)
    return _PackResult(ps, [], [], used)


class ConstraintPackingTests(unittest.TestCase):
    def assert_valid(self, result, expected_ids, width=130, length=300, gap=.3):
        self.assertEqual(sorted(p.item.index for p in result.placements), sorted(expected_ids))
        for i, p in enumerate(result.placements):
            original = (u(p.item.actual_w_cm), u(p.item.actual_h_cm))
            self.assertIn((p.w, p.h), (original, original[::-1]))
            self.assertGreaterEqual(p.x, 0)
            self.assertGreaterEqual(p.y, 0)
            self.assertLessEqual(p.x + p.w, u(width))
            self.assertLessEqual(p.y + p.h, u(length))
            for q in result.placements[i + 1:]:
                self.assertTrue(
                    p.x + p.w + u(gap) <= q.x or q.x + q.w + u(gap) <= p.x or
                    p.y + p.h + u(gap) <= q.y or q.y + q.h + u(gap) <= p.y)

    def test_can_rearrange_long_and_multiple_small_images(self):
        a, b, c = item(1, 20, 120), item(2, 50, 50), item(3, 50, 50)
        ps = [_Packed(a, 0, 0, u(20), u(120), False),
              _Packed(b, 0, u(130), u(50), u(50), False),
              _Packed(c, u(50.3), u(130), u(50), u(50), False)]
        r = _improve_cpsat(_PackResult(ps, [], [], u(180)), u(120), u(300), u(.3), 2)
        self.assertLess(r.used_height, u(180))
        self.assert_valid(r, [1, 2, 3], width=120)

    def test_neighborhood_joint_rotation_and_relocation(self):
        original = mixed_layout()
        result = _improve_cpsat_neighborhood(original, u(130), u(300), u(.3), 2)
        self.assertLess(result.used_height, original.used_height)
        self.assertTrue(any(p.rotated for p in result.placements))
        self.assert_valid(result, [1, 2, 3, 4])

    def test_neighborhood_respects_fixed_obstacles(self):
        original = mixed_layout(with_obstacle=True)
        result = _improve_cpsat_neighborhood(
            original, u(130), u(300), u(.3), 2, max_active=4)
        self.assertLess(result.used_height, original.used_height)
        self.assert_valid(result, [1, 2, 3, 4, 5])

    def test_neighborhood_without_budget_keeps_layout_signature(self):
        original = mixed_layout()
        result = _improve_cpsat_neighborhood(original, u(130), u(300), u(.3), 0)
        signature = lambda r: [(p.item.index, p.x, p.y, p.w, p.h, p.rotated)
                               for p in r.placements]
        self.assertEqual(signature(result), signature(original))

    def test_neighborhood_never_drops_height_determining_items(self):
        ps = []
        for index in range(1, 6):
            current = item(index, 20, 50)
            ps.append(_Packed(current, u((index - 1) * 20.3), u(100),
                              u(20), u(50), False))
        original = _PackResult(ps, [], [], u(150))
        result = _improve_cpsat_neighborhood(
            original, u(130), u(300), u(.3), 1, max_active=4)
        self.assertIs(result, original)
        self.assertEqual(result.used_height, u(150))


if __name__ == '__main__':
    unittest.main()
