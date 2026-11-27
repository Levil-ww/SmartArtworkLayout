# -*- coding: utf-8 -*-
"""快速验证排布算法（不依赖界面）。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from app.models import ImageItem, ScanResult
from app.packer import build_layout
from app.naming import parse_size_from_name


def make_item(i, w, h):
    return ImageItem(
        index=i,
        path=Path("fake_%d.jpg" % i),
        filename="fake_%d_%.1fx%.1f.jpg" % (i, w, h),
        width_px=int(w * 59.0551),
        height_px=int(h * 59.0551),
        dpi_x=150,
        dpi_y=150,
        mode="RGB",
        actual_w_cm=w,
        actual_h_cm=h,
        named_w_cm=w - 1,
        named_h_cm=h - 1,
    )


def run_case(name, sizes, roll_w=144, roll_l=3000, gap=0.3):
    items = [make_item(i + 1, w, h) for i, (w, h) in enumerate(sizes)]
    scan = ScanResult(Path("."), items, None, "")
    t0 = time.time()
    layout = build_layout(scan, roll_w, roll_l, gap)
    dt = time.time() - t0
    print("== %s ==  %.2fs" % (name, dt))
    for r in layout.rolls:
        print("  卷%d: %d张 用布 %.1fcm 利用率(已用) %.2f%% 整卷 %.2f%%"
              % (r.index, len(r.placements), r.used_length_cm,
                 r.utilization_used * 100, r.utilization_full * 100))
    print("  未排 %d 张，建议 %d 条，综合利用率 %.2f%%"
          % (len(layout.unplaced), len(layout.suggestions),
             layout.overall_utilization * 100))
    for s in layout.suggestions[:4]:
        print("    补图: 卷%d %s" % (s.roll_index, s.text))


if __name__ == "__main__":
    print(parse_size_from_name("003-双面格-标准-50x60-中古大花;50x60-156678549901"))
    print(parse_size_from_name("024-双面格-标准-直径90-里芙;直径90-156686369901"))
    print(parse_size_from_name("xxx-85x133CM-123"))
    print(parse_size_from_name("yyy-59.2x200.5CM-123"))
    print(parse_size_from_name("zzz-70x120CM-999"))

    run_case("小批量均匀", [(51, 61)] * 30 + [(92, 92)] * 5 + [(86, 134)] * 3,
             roll_w=144, roll_l=3000)
    run_case("大批量混合", [(51, 61)] * 40 + [(92, 92)] * 20 + [(86, 134)] * 10
             + [(120, 51)] * 10 + [(71, 121)] * 8, roll_w=144, roll_l=3000)
    run_case("162宽40米", [(51, 61)] * 60 + [(92, 92)] * 30 + [(86, 134)] * 20
             + [(60, 201)] * 10, roll_w=162, roll_l=4000)
