import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'outputs'/'源码'))
from app.models import ImageItem,cm_to_units as u
from app.packer import _Packed,_PackResult,_improve_fill

def item(i,w,h):return ImageItem(i,Path(str(i)),str(i),1,1,150,150,'RGB',w,h)

def check(tc,ps,W,L):
 tc.assertEqual(len({p.item.index for p in ps}),len(ps))
 for i,p in enumerate(ps):
  tc.assertGreaterEqual(p.x,0);tc.assertGreaterEqual(p.y,0)
  tc.assertLessEqual(p.x+p.w,u(W));tc.assertLessEqual(p.y+p.h,u(L))
  for q in ps[i+1:]:tc.assertTrue(p.x+p.w+u(.3)<=q.x or q.x+q.w+u(.3)<=p.x or p.y+p.h+u(.3)<=q.y or q.y+q.h+u(.3)<=p.y)

class FillHoleTests(unittest.TestCase):
 def test_top_piece_moved_into_short_column_hole(self):
  # 第1列两张 60x100 叠到 200cm，第2列只有 60x60，上方留出 140cm 高的大空档；
  # 把第1列顶部那张搬进空档即可把整卷压短。
  a=item(1,60,100);b=item(2,60,100);c=item(3,60,60);d=item(4,35,100)
  placed=[_Packed(a,u(0),u(0),u(60),u(100),False),
          _Packed(b,u(0),u(100.3),u(60),u(100),False),
          _Packed(c,u(60.3),u(0),u(60),u(60),False),
          _Packed(d,u(123.3),u(0),u(35),u(100),False)]
  result=_improve_fill(_PackResult(placed,[],[],u(200.3)),u(162),u(300),u(.3),1.0)
  self.assertLess(result.used_height,u(200.3))
  check(self,result.placements,162,300)
 def test_never_returns_longer_or_broken_layout(self):
  # 空档都太窄、装不下任何图时，应原样返回，不能变长也不能破坏几何
  a=item(1,80,80);b=item(2,60,80);c=item(3,20,80)
  placed=[_Packed(a,u(0),u(0),u(80),u(80),False),
          _Packed(b,u(80.3),u(0),u(60),u(80),False),
          _Packed(c,u(140.6),u(0),u(20),u(80),False)]
  result=_improve_fill(_PackResult(placed,[],[],u(80)),u(162),u(300),u(.3),1.0)
  self.assertLessEqual(result.used_height,u(80))
  check(self,result.placements,162,300)

if __name__=='__main__':unittest.main()
