import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'outputs' / '源码'))
from app.models import ImageItem, cm_to_units
from app.packer import _Packed, _PackResult, _improve_tail

def item(i,w,h):
    return ImageItem(i,Path(str(i)),str(i),1,1,150,150,'RGB',w,h)

class TailTests(unittest.TestCase):
    def test_rotates_long_tail_and_preserves_all_images_and_spacing(self):
        u=cm_to_units; gap=u(.3); W=u(100); L=u(200)
        a=item(1,100,50); b=item(2,10,60); c=item(3,10,60)
        placements=[_Packed(a,u(0),u(.15),u(100),u(50),False),
                    _Packed(b,u(.15),u(50.45),u(10),u(60),False),
                    _Packed(c,u(40.45),u(50.45),u(10),u(60),False)]
        before=_PackResult(placements,[],[],u(110.45))
        result=_improve_tail(before,W,L,gap)
        self.assertLess(result.used_height,before.used_height)
        self.assertEqual({p.item.index for p in result.placements},{1,2,3})
        self.assertTrue(any(p.rotated for p in result.placements))
        for i,p in enumerate(result.placements):
            self.assertGreaterEqual(p.x,0); self.assertGreaterEqual(p.y,0)
            self.assertLessEqual(p.x+p.w,W); self.assertLessEqual(p.y+p.h,L)
            for q in result.placements[i+1:]:
                self.assertTrue(p.x+p.w+gap<=q.x or q.x+q.w+gap<=p.x or p.y+p.h+gap<=q.y or q.y+q.h+gap<=p.y)

if __name__=='__main__': unittest.main()

