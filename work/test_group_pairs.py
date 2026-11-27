import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'outputs'/'源码'))
from app.models import ImageItem,cm_to_units as u
from app.packer import _ItemRect,_pair_units

def item(i,w,h):return ImageItem(i,Path(str(i)),str(i),1,1,150,150,'RGB',w,h)
class PairTests(unittest.TestCase):
 def test_small_can_pair_with_long_even_without_filling_whole_roll(self):
  a=item(1,31,51);b=item(2,61,141)
  rects=[_ItemRect(a,u(31),u(51)),_ItemRect(b,u(61),u(141))]
  pairs,singles,_=_pair_units(rects,u(162),u(3000),u(.3),0.35)
  self.assertEqual(len(pairs),1)
  self.assertEqual(len(singles),0)
  p=pairs[0]
  self.assertLessEqual(p[1]+p[5]+u(.6),u(162))
if __name__=='__main__':unittest.main()
