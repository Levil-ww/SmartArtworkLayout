"""列骨架模板：复用人工/已验证的多页布局，按图稿尺寸签名匹配。

模板只保存每张图的页号、x/y 和放置尺寸；不保存文件名。匹配时按
（宽,高）多重集合把当前图稿映射到模板条目，因此同一批图稿换文件名
仍可复用。模板必须通过越界、重叠和间距校验才会被采用。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .models import ImageItem, Placement, RollLayout

TEMPLATE_SUFFIX = ".json"
_TOL = 0.05


def template_dirs() -> List[Path]:
    """模板目录：项目/程序旁的 templates，以及用户模板目录。"""
    dirs: List[Path] = []
    here = Path(__file__).resolve()
    if here.parents and len(here.parents) >= 3:
        dirs.append(here.parents[2] / "templates")
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent / "templates")
    local = os.environ.get("LOCALAPPDATA") or str(Path.home())
    dirs.append(Path(local) / "AutoLayoutOffline" / "templates")
    out: List[Path] = []
    seen = set()
    for d in dirs:
        key = str(d).lower()
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _load_file(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return None
    return data


def load_templates() -> List[Tuple[Path, dict]]:
    out: List[Tuple[Path, dict]] = []
    for directory in template_dirs():
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*" + TEMPLATE_SUFFIX)):
            data = _load_file(path)
            if data is not None:
                out.append((path, data))
    return out


def _same(a: float, b: float, tol: float = _TOL) -> bool:
    return abs(float(a) - float(b)) <= tol


def _dims_match(a: Tuple[float, float], b: Tuple[float, float]) -> bool:
    return ((_same(a[0], b[0]) and _same(a[1], b[1]))
            or (_same(a[0], b[1]) and _same(a[1], b[0])))


def _map_items(items: Sequence[ImageItem], entries: Sequence[dict]) -> Optional[List[Tuple[ImageItem, dict]]]:
    """按尺寸多重集合把当前图稿映射到模板条目；尺寸不完全一致则放弃。"""
    if len(items) != len(entries):
        return None
    pool = sorted(items, key=lambda i: (round(i.actual_w_cm, 2), round(i.actual_h_cm, 2), i.index))
    used = [False] * len(pool)
    pairs: List[Tuple[ImageItem, dict]] = []
    ordered = sorted(entries, key=lambda e: (
        round(float(e.get("w_cm", 0)), 2), round(float(e.get("h_cm", 0)), 2),
        int(e.get("page", 1)), float(e.get("x_cm", 0)), float(e.get("y_cm", 0))))
    # 先按文件名精确匹配，保留人工排版的图稿位置；文件名变化时再按尺寸匹配。
    pending_entries = []
    for e in ordered:
        try:
            target = (float(e["w_cm"]), float(e["h_cm"]))
        except (KeyError, TypeError, ValueError):
            return None
        name = e.get("filename")
        found = None
        if name:
            for idx, it in enumerate(pool):
                if used[idx] or it.filename != name:
                    continue
                if _dims_match(target, (it.actual_w_cm, it.actual_h_cm)):
                    found = idx
                    break
        if found is None:
            pending_entries.append((e, target))
            continue
        used[found] = True
        pairs.append((pool[found], e))
    for e, target in pending_entries:
        found = None
        for idx, it in enumerate(pool):
            if used[idx]:
                continue
            if _dims_match(target, (it.actual_w_cm, it.actual_h_cm)):
                found = idx
                break
        if found is None:
            return None
        used[found] = True
        pairs.append((pool[found], e))
    return pairs if all(used) else None


def _placement_from_entry(item: ImageItem, entry: dict) -> Optional[Placement]:
    try:
        x = float(entry["x_cm"])
        y = float(entry["y_cm"])
        pw = float(entry.get("placed_w_cm", entry["w_cm"]))
        ph = float(entry.get("placed_h_cm", entry["h_cm"]))
    except (KeyError, TypeError, ValueError):
        return None
    if _same(pw, item.actual_w_cm) and _same(ph, item.actual_h_cm):
        rotated = False
    elif _same(pw, item.actual_h_cm) and _same(ph, item.actual_w_cm):
        rotated = True
    else:
        return None
    return Placement(item=item, x_cm=x, y_cm=y, w_cm=pw, h_cm=ph, rotated=rotated)


def _valid_page(placements: Sequence[Placement], width_cm: float, page_cm: float,
                gap_cm: float) -> bool:
    for p in placements:
        if p.x_cm < -1e-6 or p.y_cm < -1e-6:
            return False
        if p.x_cm + p.w_cm > width_cm + 1e-6:
            return False
        if p.y_cm + p.h_cm > page_cm + 1e-6:
            return False
    for i, a in enumerate(placements):
        for b in placements[i + 1:]:
            if not (a.x_cm + a.w_cm + gap_cm <= b.x_cm + 1e-6
                    or b.x_cm + b.w_cm + gap_cm <= a.x_cm + 1e-6
                    or a.y_cm + a.h_cm + gap_cm <= b.y_cm + 1e-6
                    or b.y_cm + b.h_cm + gap_cm <= a.y_cm + 1e-6):
                return False
    return True


def _free_rects_cm(placements: Sequence[Placement], width_cm: float,
                   page_cm: float, gap_cm: float) -> List[Tuple[float, float, float, float]]:
    """用现有 packer 的空档推导，保持报表/补图建议口径一致。"""
    try:
        from .packer import _Packed, _free_from_placed, cm_to_units
        packed = [_Packed(p.item, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                          cm_to_units(p.w_cm), cm_to_units(p.h_cm), p.rotated)
                  for p in placements]
        rects = _free_from_placed(packed, cm_to_units(width_cm),
                                  cm_to_units(page_cm), cm_to_units(gap_cm))
        return [(x / 100.0, y / 100.0, w / 100.0, h / 100.0)
                for x, y, w, h in rects]
    except Exception:
        return []


def build_pages(template: dict, scan, width_cm: float, page_cm: float,
                gap_cm: float) -> Optional[List[RollLayout]]:
    """把模板套到当前图稿；任一校验失败返回 None。"""
    items = [i for i in scan.items if not i.excluded]
    entries = template.get("items") or []
    if not _same(template.get("roll_width_cm", width_cm), width_cm, tol=0.01):
        return None
    if float(template.get("page_length_cm", page_cm)) > page_cm + 0.01:
        return None
    pairs = _map_items(items, entries)
    if pairs is None:
        return None

    by_page: Dict[int, List[Placement]] = {}
    for item, entry in pairs:
        p = _placement_from_entry(item, entry)
        if p is None:
            return None
        try:
            page_no = int(entry.get("page", 1))
        except (TypeError, ValueError):
            return None
        by_page.setdefault(page_no, []).append(p)

    page_numbers = sorted(by_page)
    if page_numbers != list(range(1, len(page_numbers) + 1)):
        return None
    pages: List[RollLayout] = []
    for page_no in page_numbers:
        placements = by_page[page_no]
        if not _valid_page(placements, width_cm, page_cm, gap_cm):
            return None
        used = max((p.y_cm + p.h_cm for p in placements), default=0.0)
        pages.append(RollLayout(index=page_no, width_cm=width_cm,
                                max_length_cm=page_cm,
                                placements=list(placements),
                                free_rects_cm=_free_rects_cm(placements, width_cm, page_cm, gap_cm),
                                used_length_cm=used))
    return pages


def best_template_pages(scan, width_cm: float, page_cm: float,
                        gap_cm: float) -> Optional[List[RollLayout]]:
    """返回物料最省的模板方案；没有匹配返回 None。"""
    best: Optional[List[RollLayout]] = None
    best_cost = None
    for _, data in load_templates():
        try:
            pages = build_pages(data, scan, width_cm, page_cm, gap_cm)
        except Exception:
            continue
        if pages is None:
            continue
        cost = (len(pages) - 1) * page_cm + pages[-1].used_length_cm
        if best_cost is None or cost < best_cost - 1e-6:
            best, best_cost = pages, cost
    return best
