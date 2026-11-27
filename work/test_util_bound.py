import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'outputs'/'源码'))
from app.models import ImageItem,ScanResult,cm_to_units as u
from app.packer import _ItemRect,_length_bounds,build_layout
from app.report import build_report_text,build_report_html

def item(i,w,h):return ImageItem(i,Path(str(i)),str(i),1,1,150,150,'RGB',w,h)
class BoundTests(unittest.TestCase):
 def test_single_square_has_real_geometric_upper_bound(self):
  a=item(1,10,10);r=_ItemRect(a,u(10),u(10));area,wide,geom=_length_bounds([r],u(144),u(.3))
  self.assertEqual(geom,u(10))
  self.assertAlmostEqual(area/geom,10/144)
 def test_rotation_must_fit_the_roll_width(self):
  a=item(1,100,180);r=_ItemRect(a,u(100),u(180));area,wide,geom=_length_bounds([r],u(144),u(.3))
  self.assertEqual(geom,u(180))
  self.assertAlmostEqual(area/geom,100/144)
 def test_wide_squares_need_separate_rows(self):
  rects=[_ItemRect(item(i,85,85),u(85),u(85)) for i in range(1,7)]
  area,wide,geom=_length_bounds(rects,u(144),u(.3))
  self.assertEqual(geom,6*u(85)+5*u(.3))
  self.assertLess(area/geom,.95)
 def test_report_explains_bound_for_small_single_image(self):
  a=item(1,10,10);r=build_layout(ScanResult(Path('.'),[a],None,''),144,3000,.3,budget_sec=0,single_roll=True)
  self.assertAlmostEqual(r.reachable_utilization,10/144)
  self.assertIn('有效排布宽度',build_report_text(r))
  self.assertIn('参考有效宽度占比',build_report_text(r))
  self.assertIn('参考有效宽度占比',build_report_html(r))
if __name__=='__main__':unittest.main()
