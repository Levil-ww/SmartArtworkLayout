import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'outputs'/'源码'))
from app.models import ImageItem,cm_to_units as u
from app.packer import _Packed,_PackResult,_improve_shift_right

def item(i,w,h):return ImageItem(i,Path(str(i)),str(i),1,1,150,150,'RGB',w,h)
class ShiftRightTests(unittest.TestCase):
 def test_blocking_strip_moves_right_to_free_space_for_lower_piece(self):
  left=item(10,30,100); blocker=item(11,30,100); lower=item(12,32,40)
  placed=[_Packed(left,u(0),u(0),u(30),u(100),False),
          _Packed(blocker,u(30.3),u(0),u(30),u(100),False),
          _Packed(lower,u(0),u(100.3),u(32),u(40),False)]
  result=_improve_shift_right(_PackResult(placed,[],[],u(140.3)),u(100),u(160),u(.3),1.0)
  self.assertGreater(next(p.x for p in result.placements if p.item.index==11),u(30.3))
  self.assertLess(result.used_height,u(140.3))
  self.assertEqual({p.item.index for p in result.placements},{10,11,12})
  for i,p in enumerate(result.placements):
   self.assertGreaterEqual(p.x,0); self.assertGreaterEqual(p.y,0); self.assertLessEqual(p.x+p.w,u(100)); self.assertLessEqual(p.y+p.h,u(160))
   for q in result.placements[i+1:]: self.assertTrue(p.x+p.w+u(.3)<=q.x or q.x+q.w+u(.3)<=p.x or p.y+p.h+u(.3)<=q.y or q.y+q.h+u(.3)<=p.y)
 def test_shift_long_image_to_make_space_and_shorten(self):
  a=item(1,30,60);b=item(2,30,100);c=item(3,32,30)
  placed=[_Packed(a,u(0),u(0),u(30),u(60),False),_Packed(b,u(62),u(0),u(30),u(100),False),_Packed(c,u(0),u(110),u(32),u(30),False)]
  result=_improve_shift_right(_PackResult(placed,[],[],u(140)),u(100),u(200),u(.3),1.0)
  self.assertLess(result.used_height,u(140));self.assertEqual({p.item.index for p in result.placements},{1,2,3})
  for i,p in enumerate(result.placements):
   self.assertGreaterEqual(p.x,0);self.assertGreaterEqual(p.y,0);self.assertLessEqual(p.x+p.w,u(100));self.assertLessEqual(p.y+p.h,u(200))
   for q in result.placements[i+1:]:self.assertTrue(p.x+p.w+u(.3)<=q.x or q.x+q.w+u(.3)<=p.x or p.y+p.h+u(.3)<=q.y or q.y+q.h+u(.3)<=p.y)
 def test_equal_length_relocation_can_seed_further_optimization(self):
  a=item(1,30,60);b=item(2,30,100);c=item(3,32,30);d=item(4,30,150)
  placed=[_Packed(a,u(0),u(0),u(30),u(60),False),_Packed(b,u(62),u(0),u(30),u(100),False),_Packed(c,u(0),u(110),u(32),u(30),False),_Packed(d,u(120),u(0),u(30),u(150),False)]
  result=_improve_shift_right(_PackResult(placed,[],[],u(150)),u(150),u(200),u(.3),1.0)
  # 右移压缩不应增加用布，能进一步压缩更好
  self.assertLessEqual(result.used_height,u(150))
  # 原布局底部的图#3应能上移（核心功能验证）
  self.assertLess(next(p.y for p in result.placements if p.item.index==3),u(110))
  self.assertEqual({p.item.index for p in result.placements},{1,2,3,4})
  for i,p in enumerate(result.placements):
   self.assertGreaterEqual(p.x,0);self.assertGreaterEqual(p.y,0);self.assertLessEqual(p.x+p.w,u(150));self.assertLessEqual(p.y+p.h,u(200))
   for q in result.placements[i+1:]:self.assertTrue(p.x+p.w+u(.3)<=q.x or q.x+q.w+u(.3)<=p.x or p.y+p.h+u(.3)<=q.y or q.y+q.h+u(.3)<=p.y)
if __name__=='__main__':unittest.main()
