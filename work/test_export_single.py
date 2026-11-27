# -*- coding: utf-8 -*-
"""验证单卷模式导出：tif 只包含本卷（导出文件的 roll_index 全为 1）。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "outputs" / "源码"))

from app.exporter import export_layout
from app.packer import build_layout
from app.scanner import scan_files, scan_folder

BATCH = ROOT / "work" / "test_batch" / "测试批次-9张"
OUT = ROOT / "work" / "out_single"


def main():
    scan = scan_folder(BATCH)
    paths = [i.path for i in scan.items[:4]]
    scan = scan_files(paths, "前4张")
    lay = build_layout(scan, 144.0, 3000.0, 0.3, budget_sec=0.0, single_roll=True)
    print("单卷排版：卷数=%d 排入=%d 未排=%d 用布=%.2f m"
          % (len(lay.rolls), lay.packed_count, len(lay.unplaced),
             lay.total_used_length_cm / 100.0))
    OUT.mkdir(parents=True, exist_ok=True)
    base = OUT / "单卷测试"
    res = export_layout(lay, base, compression="lzw",
                        max_file_bytes=80_000_000)
    print("导出文件数=%d" % len(res.files))
    for f in res.files:
        print("  %s  卷%d 第%d/%d段  %d×%d  %.2fMB"
              % (f.path.name, f.roll_index, f.segment_index, f.segment_count,
                 f.width_px, f.height_px, f.size_bytes / 1e6))
    bad = [f for f in res.files if f.roll_index != 1]
    print("非本卷文件数:", len(bad))
    for p in OUT.glob("*.tif"):
        p.unlink()


if __name__ == "__main__":
    main()
