import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'outputs'/'源码'))
from app.models import ImageItem,cm_to_units as u
from app.packer import _Packed,_PackResult,_improve_long_small

def item(i,w,h):return ImageItem(i,Path(str(i)),str(i),1,1,150,150,'RGB',w,h)
class LongSmallTests(unittest.TestCase):
 def test_long_and_multiple_smalls_can_be_rearranged_together(self):
  a=item(1,20,120);b=item(2,50,50);c=item(3,50,50)
  ps=[_Packed(a,0,0,u(20),u(120),False),_Packed(b,0,u(130),u(50),u(50),False),_Packed(c,u(50.3),u(130),u(50),u(50),False)]
  r=_improve_long_small(_PackResult(ps,[],[],u(180)),u(120),u(300),u(.3),1)
  self.assertLess(r.used_height,u(180));self.assertEqual({p.item.index for p in r.placements},{1,2,3})
  for i,p in enumerate(r.placements):
   self.assertGreaterEqual(p.x,0);self.assertGreaterEqual(p.y,0);self.assertLessEqual(p.x+p.w,u(120));self.assertLessEqual(p.y+p.h,u(300))
   for q in r.placements[i+1:]:self.assertTrue(p.x+p.w+u(.3)<=q.x or q.x+q.w+u(.3)<=p.x or p.y+p.h+u(.3)<=q.y or q.y+q.h+u(.3)<=p.y)
if __name__=='__main__':unittest.main()
