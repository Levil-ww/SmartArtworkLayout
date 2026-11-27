import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'outputs'/'源码'))
from app.models import ImageItem, ScanResult, cm_to_units as u
from app.packer import _Packed, _compact, _PackResult, _improve_interior, build_layout, _interior_search_budget

def item(i):return ImageItem(i,Path(str(i)),str(i),1,1,150,150,'RGB',20,20)
class CompactTests(unittest.TestCase):
 def test_items_above_a_later_item_can_move_up(self):
  a,b=item(1),item(2)
  result=_compact([_Packed(a,u(.15),u(10.15),u(20),u(20),False),_Packed(b,u(.15),u(40.45),u(20),u(20),False)],u(100),u(200),u(.3))
  self.assertEqual(result[0].y,u(.15))
  self.assertEqual(result[1].y-result[0].y-result[0].h,u(.3))
 def test_items_left_of_a_later_item_can_move_left(self):
  a,b=item(1),item(2)
  result=_compact([_Packed(a,u(10.15),u(.15),u(20),u(20),False),_Packed(b,u(40.45),u(.15),u(20),u(20),False)],u(100),u(200),u(.3))
  self.assertEqual(result[0].x,u(.15))
  self.assertEqual(result[1].x-result[0].x-result[0].w,u(.3))
 def test_local_search_keeps_all_items_and_shrinks_used_length(self):
  a,b=item(1),item(2)
  ps=[_Packed(a,u(.15),u(10.15),u(20),u(20),False),_Packed(b,u(.15),u(40.45),u(20),u(20),False)]
  before=_PackResult(ps,[],[],u(60.45))
  result=_improve_interior(before,u(100),u(200),u(.3),0.2)
  self.assertLess(result.used_height,before.used_height)
  self.assertEqual({p.item.index for p in result.placements},{1,2})
  p,q=result.placements
  self.assertTrue(p.x+p.w+u(.3)<=q.x or q.x+q.w+u(.3)<=p.x or p.y+p.h+u(.3)<=q.y or q.y+q.h+u(.3)<=p.y)
 def test_local_search_not_disabled_at_95_percent(self):
  from unittest.mock import patch
  import app.packer as packer
  a=ImageItem(1,Path('1'),'1',1,1,150,150,'RGB',100,99)
  with patch.object(packer,'_improve_interior', wraps=packer._improve_interior) as search:
   layout=build_layout(ScanResult(Path('.'),[a],None,''),100,200,0,budget_sec=.1,single_roll=True)
  self.assertEqual(layout.packed_count,1)
  self.assertGreaterEqual(layout.overall_utilization,.95)
  self.assertTrue(search.called)
 def test_longer_search_budget_allows_deeper_local_optimization(self):
  self.assertGreater(_interior_search_budget(20), _interior_search_budget(5))
  self.assertEqual(_interior_search_budget(0), 0)
 def test_local_search_cannot_replace_a_better_seed_with_worse_result(self):
  from unittest.mock import patch
  import app.packer as pk
  items=[item(i) for i in range(1,7)]
  def candidate(height):
   ps=[_Packed(it,u(i*21),u(height-20),u(20),u(20),False) for i,it in enumerate(items)]
   return _PackResult(ps,[],[],u(height))
  best=candidate(30); worse=candidate(40)
  rects=[pk._ItemRect(it,u(20),u(20)) for it in items]
  with patch.object(pk,'_pack_roll_lanes',return_value=worse), patch.object(pk,'_pack_roll',return_value=best), patch.object(pk,'_search_first_roll',return_value=worse), patch.object(pk,'_lns_best_roll',return_value=worse), patch.object(pk,'_compact',side_effect=lambda ps,*args,**kwargs:ps), patch.object(pk,'_free_from_placed',return_value=[]):
   result=pk._pack_single_roll(rects,u(200),u(300),u(.3),1)
  self.assertEqual(result.used_height,u(30))
 def test_long_budget_keeps_short_budget_baseline_when_better(self):
  from unittest.mock import patch
  import app.packer as pk
  a=ImageItem(1,Path('1'),'1',1,1,150,150,'RGB',100,99)
  short=_PackResult([_Packed(a,0,0,u(100),u(99),False)],[],[],u(99))
  long=_PackResult([_Packed(a,0,u(50),u(100),u(99),False)],[],[],u(149))
  with patch.object(pk,'_pack_single_roll',side_effect=[short,long]) as search, patch.object(pk,'_improve_tail',side_effect=lambda r,*args:r), patch.object(pk,'_improve_interior',side_effect=lambda r,*args:r):
   layout=build_layout(ScanResult(Path('.'),[a],None,''),100,200,0,budget_sec=20,single_roll=True)
  self.assertEqual(search.call_count,2)
  self.assertEqual(layout.total_used_length_cm,99)
if __name__=='__main__':unittest.main()

