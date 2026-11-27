import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'outputs'/'源码'))
from app.models import ImageItem,ScanResult,cm_to_units as u
from app.packer import _ItemRect,_pack_uniform_squares,build_layout

def item(i,s):return ImageItem(i,Path(str(i)),str(i),1,1,150,150,'RGB',s,s)
class UniformSquareTests(unittest.TestCase):
 def test_maximum_columns_and_gaps(self):
  items=[item(i,20) for i in range(1,16)]
  rects=[_ItemRect(i,u(20),u(20)) for i in items]
  result=_pack_uniform_squares(rects,u(144),u(3000),u(.3))
  self.assertEqual(len(result.placements),15)
  self.assertEqual(result.used_height,u(60.6))
  for i,p in enumerate(result.placements):
   self.assertGreaterEqual(p.x,0);self.assertGreaterEqual(p.y,0)
   self.assertLessEqual(p.x+p.w,u(144));self.assertLessEqual(p.y+p.h,u(3000))
   for q in result.placements[i+1:]:self.assertTrue(p.x+p.w+u(.3)<=q.x or q.x+q.w+u(.3)<=p.x or p.y+p.h+u(.3)<=q.y or q.y+q.h+u(.3)<=p.y)
 def test_single_roll_returns_overflow(self):
  items=[item(i,50) for i in range(1,11)]
  r=build_layout(ScanResult(Path('.'),items,None,''),100,100,0,budget_sec=0,single_roll=True)
  self.assertEqual(r.packed_count,4);self.assertEqual(len(r.unplaced),6)
if __name__=='__main__':unittest.main()
