"""P1 列骨架模式：保存已验证布局的 x/页骨架，用 CP-SAT 重新解 y。

与完整模板的区别：模式只要求 x 和页号，y 由 CP-SAT 在当前图稿上重新求解，
因此可以在同尺寸批次上压缩页高；尺寸完全匹配时才套用，避免错误迁移。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import List, Optional

from .models import Placement, RollLayout

PATTERN_SUFFIX = ".json"


def extract_pattern(layout, name: str, note: str = "") -> dict:
    """从已验证 LayoutResult 提取 x/页骨架（不含业务依赖，可离线调用）。"""
    entries = []
    longs = set()
    columns: dict[tuple, list] = {}
    for roll in layout.rolls:
        for p in roll.placements:
            it = p.item
            entries.append({
                "filename": it.filename,
                "w_cm": round(it.actual_w_cm, 2),
                "h_cm": round(it.actual_h_cm, 2),
                "page": int(roll.index),
                "x_cm": round(p.x_cm, 2),
                "y_cm": round(p.y_cm, 2),
                "placed_w_cm": round(p.w_cm, 2),
                "placed_h_cm": round(p.h_cm, 2),
            })
            if max(it.actual_w_cm, it.actual_h_cm) > 1.5 * layout.roll_width_cm:
                longs.add(round(min(it.actual_w_cm, it.actual_h_cm), 1))
            key = (int(roll.index), round(p.x_cm))
            columns.setdefault(key, []).append(round(p.w_cm, 1))
    entries.sort(key=lambda e: (e["page"], e["y_cm"], e["x_cm"]))
    return {
        "name": name,
        "note": note,
        "roll_width_cm": layout.roll_width_cm,
        "page_length_cm": layout.roll_length_cm,
        "gap_cm": layout.gap_cm,
        "long_bar_widths": sorted(longs),
        "columns": [{"page": k[0], "x_cm": k[1], "width_cm": max(v)}
                    for k, v in sorted(columns.items())],
        "items": entries,
    }


def pattern_dirs() -> List[Path]:
    dirs: List[Path] = []
    here = Path(__file__).resolve()
    if len(here.parents) >= 3:
        dirs.append(here.parents[2] / "patterns")
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent / "patterns")
    local = os.environ.get("LOCALAPPDATA") or str(Path.home())
    dirs.append(Path(local) / "AutoLayoutOffline" / "patterns")
    out: List[Path] = []
    seen = set()
    for d in dirs:
        key = str(d).lower()
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def load_patterns() -> List[dict]:
    out: List[dict] = []
    for directory in pattern_dirs():
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*" + PATTERN_SUFFIX)):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                out.append(data)
    return out


def _solve_y(pages: List[List[Placement]], width_cm: float, page_cm: float,
             gap_cm: float, time_limit: float) -> Optional[List[List[Placement]]]:
    """固定每个 placement 的 x/方向，用 CP-SAT 最小化各页高度。"""
    if time_limit <= 0:
        return None
    try:
        from ortools.sat.python import cp_model
        from .packer import cm_to_units
    except Exception:
        return None
    model = cp_model.CpModel()
    xints: List[list] = [[] for _ in pages]
    yints: List[list] = [[] for _ in pages]
    heights = []
    yvars: List[tuple] = []
    gap = cm_to_units(gap_cm)
    for pi, placements in enumerate(pages):
        hp = model.NewIntVar(0, cm_to_units(page_cm), f"h{pi}")
        heights.append(hp)
        for p in placements:
            w = cm_to_units(p.w_cm)
            h = cm_to_units(p.h_cm)
            x = cm_to_units(p.x_cm)
            y = model.NewIntVar(0, cm_to_units(page_cm) - h, f"y{pi}_{p.item.index}")
            xints[pi].append(model.NewFixedSizeIntervalVar(x, w + gap, f"x{pi}_{p.item.index}"))
            yints[pi].append(model.NewFixedSizeIntervalVar(y, h + gap, f"yint{pi}_{p.item.index}"))
            model.Add(hp >= y + h)
            model.AddHint(y, cm_to_units(p.y_cm))
            yvars.append((pi, p, y))
        model.AddNoOverlap2D(xints[pi], yints[pi])
    model.Minimize(sum(heights))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(0.5, time_limit)
    solver.parameters.num_search_workers = 4
    solver.parameters.random_seed = 20261209
    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None
    out: List[List[Placement]] = [[] for _ in pages]
    for pi, p, y in yvars:
        out[pi].append(Placement(item=p.item, x_cm=p.x_cm,
                                 y_cm=solver.Value(y) / 100.0,
                                 w_cm=p.w_cm, h_cm=p.h_cm,
                                 rotated=p.rotated))
    return out


def _valid_pages(pages: List[List[Placement]], width_cm: float, page_cm: float,
                 gap_cm: float) -> bool:
    for placements in pages:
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


def _current_long_widths(items, width_cm: float) -> List[float]:
    return sorted({round(min(i.actual_w_cm, i.actual_h_cm), 1)
                   for i in items if max(i.actual_w_cm, i.actual_h_cm) > 1.5 * width_cm})


def _pattern_columns(pattern: dict, width_cm: float) -> List[dict]:
    columns = pattern.get("columns")
    if isinstance(columns, list) and columns:
        out = []
        for c in columns:
            try:
                x = float(c["x_cm"])
                page = int(c["page"])
                cw = float(c.get("width_cm", width_cm - x))
            except (KeyError, TypeError, ValueError):
                continue
            cw = min(cw, width_cm - x)
            if cw > 0 and x + cw <= width_cm + 0.01:
                out.append({"page": page, "x_cm": x, "width_cm": cw})
        if out:
            return sorted(out, key=lambda c: (c["page"], c["x_cm"]))
    # 兼容旧模式：从条目聚类列
    groups: dict[tuple, list] = {}
    for e in pattern.get("items") or []:
        try:
            page = int(e["page"])
            x = round(float(e["x_cm"]))
            w = float(e.get("placed_w_cm", e["w_cm"]))
        except (KeyError, TypeError, ValueError):
            continue
        groups.setdefault((page, x), []).append(w)
    return [{"page": k[0], "x_cm": float(k[1]), "width_cm": min(width_cm - k[1], max(v))}
            for k, v in sorted(groups.items()) if max(v) > 0 and k[1] < width_cm]


def _map_by_columns(pattern: dict, items, width_cm: float, page_cm: float,
                    gap_cm: float) -> Optional[dict[int, List[Placement]]]:
    """P2：长条短边匹配 + 列宽匹配，把小图分配到列；y 交给 CP-SAT。"""
    def dbg(msg):
        if os.environ.get("SKELETON_DEBUG"):
            print("[skeleton]", msg)

    tpl_longs = sorted(float(x) for x in (pattern.get("long_bar_widths") or []))
    cur_longs = _current_long_widths(items, width_cm)
    if len(tpl_longs) != len(cur_longs):
        dbg("long count mismatch %s %s" % (tpl_longs, cur_longs))
        return None
    if any(abs(a - b) > 2.0 for a, b in zip(tpl_longs, cur_longs)):
        dbg("long width mismatch %s %s" % (tpl_longs, cur_longs))
        return None
    columns = _pattern_columns(pattern, width_cm)
    if not columns:
        dbg("no columns")
        return None
    dbg("longs ok columns=%d" % len(columns))
    columns.sort(key=lambda c: (c["width_cm"], c["page"], c["x_cm"]))
    col_height = {(c["page"], i): 0.0 for i, c in enumerate(columns)}
    used_cols = set()
    by_page: dict[int, List[Placement]] = {}
    used_ids = set()

    def add(item, page, x, w, h, rotated, y=0.0):
        by_page.setdefault(page, []).append(
            Placement(item=item, x_cm=x, y_cm=y, w_cm=w, h_cm=h, rotated=rotated))
        used_ids.add(item.index)

    def fit_orientations(item, cw):
        a, b = item.actual_w_cm, item.actual_h_cm
        out = []
        if a <= cw + 1e-9:
            out.append((a, b, False))
        if abs(a - b) > 1e-9 and b <= cw + 1e-9:
            out.append((b, a, True))
        return out

    def choose_column(item, prefer_long=False):
        best = None
        for ci, c in enumerate(columns):
            key = (c["page"], ci)
            if prefer_long and key in used_cols:
                continue
            for w, h, rot in fit_orientations(item, c["width_cm"]):
                if c["x_cm"] + w > width_cm + 1e-9:
                    continue
                new_h = col_height[key] + h + gap_cm
                if new_h > page_cm + 1e-9:
                    continue
                slack = c["width_cm"] - w
                score = (new_h, slack, c["page"], c["x_cm"])
                if best is None or score < best[0]:
                    best = (score, ci, c, w, h, rot)
        return best

    # 1) 精确条目优先：保持已验证布局的 x/页
    from .layout_templates import _dims_match
    entries = list(pattern.get("items") or [])
    used_entries = set()
    for it in items:
        if it.index in used_ids:
            continue
        found = None
        dims_fallback = None
        for ei, e in enumerate(entries):
            if ei in used_entries:
                continue
            try:
                target = (float(e["w_cm"]), float(e["h_cm"]))
            except (KeyError, TypeError, ValueError):
                continue
            if not _dims_match(target, (it.actual_w_cm, it.actual_h_cm)):
                continue
            name = e.get("filename")
            if name and name == it.filename:
                found = (ei, e)
                break
            if dims_fallback is None:
                dims_fallback = (ei, e)
        if found is None:
            found = dims_fallback
        if found is None:
            continue
        ei, e = found
        try:
            x = float(e["x_cm"])
            y = float(e.get("y_cm", 0.0))
            page = int(e["page"])
            w = float(e.get("placed_w_cm", e["w_cm"]))
            h = float(e.get("placed_h_cm", e["h_cm"]))
        except (KeyError, TypeError, ValueError):
            continue
        used_entries.add(ei)
        add(it, page, x, w, h,
            not (_dims_match((w, h), (it.actual_w_cm, it.actual_h_cm))), y)
        if max(it.actual_w_cm, it.actual_h_cm) > 1.5 * width_cm:
            for ci, c in enumerate(columns):
                if c["page"] == page and abs(c["x_cm"] - x) <= 1.5:
                    used_cols.add((page, ci))
                    break

    # 2) 没有精确条目的长条，按短边匹配列宽
    longs = [it for it in items if it.index not in used_ids
             and max(it.actual_w_cm, it.actual_h_cm) > 1.5 * width_cm]
    for it in sorted(longs, key=lambda i: -min(i.actual_w_cm, i.actual_h_cm)):
        short = min(it.actual_w_cm, it.actual_h_cm)
        cand = None
        for ci, c in enumerate(columns):
            key = (c["page"], ci)
            if key in used_cols:
                continue
            if abs(c["width_cm"] - short) <= 2.0 or c["width_cm"] + 1e-9 >= short:
                slack = abs(c["width_cm"] - short)
                score = (slack, c["page"], c["x_cm"], ci)
                if cand is None or score < cand[0]:
                    cand = (score, ci, c)
        if cand is None:
            dbg("no column for long %s" % short)
            return None
        _, ci, c = cand
        used_cols.add((c["page"], ci))
        w, h = short, max(it.actual_w_cm, it.actual_h_cm)
        if h > page_cm + 1e-9:
            return None
        add(it, c["page"], c["x_cm"], w, h, abs(it.actual_w_cm - short) > 1e-9)
        col_height[(c["page"], ci)] += h + gap_cm

    # 3) 其余图按列宽 best-fit 分配
    for it in sorted((i for i in items if i.index not in used_ids),
                     key=lambda i: -(i.actual_w_cm * i.actual_h_cm)):
        best = choose_column(it)
        if best is None:
            dbg("no column for item %s %.1fx%.1f" % (
                it.index, it.actual_w_cm, it.actual_h_cm))
            return None
        _, ci, c, w, h, rot = best
        add(it, c["page"], c["x_cm"], w, h, rot)
        col_height[(c["page"], ci)] += h + gap_cm

    # 页号规整
    pages = sorted(by_page)
    if not pages:
        return None
    remap = {p: i + 1 for i, p in enumerate(pages)}
    return {remap[p]: by_page[p] for p in pages}


def build_pages(pattern: dict, scan, width_cm: float, page_cm: float,
                gap_cm: float, time_limit: float) -> Optional[List[RollLayout]]:
    items = [i for i in scan.items if not i.excluded]
    entries = pattern.get("items") or []
    try:
        if abs(float(pattern.get("roll_width_cm", width_cm)) - width_cm) > 0.01:
            return None
        if float(pattern.get("page_length_cm", page_cm)) > page_cm + 0.01:
            return None
    except (TypeError, ValueError):
        return None

    # 先走精确匹配；尺寸/数量不一致时走 P2 长条+列宽匹配
    from .layout_templates import _map_items, _placement_from_entry, _free_rects_cm
    pairs = _map_items(items, entries)
    exact = pairs is not None
    if exact:
        by_page: dict[int, List[Placement]] = {}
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
        pages = [by_page[k] for k in page_numbers]
    else:
        by_page = _map_by_columns(pattern, items, width_cm, page_cm, gap_cm)
        if by_page is None:
            return None
        pages = [by_page[k] for k in sorted(by_page)]

    if exact:
        # 精确模式 y 必须合法；合法时作为 CP-SAT 的 hint，也作为兜底结果
        if not _valid_pages(pages, width_cm, page_cm, gap_cm):
            return None
    solved = _solve_y(pages, width_cm, page_cm, gap_cm, time_limit)
    if solved is not None and _valid_pages(solved, width_cm, page_cm, gap_cm):
        pages = solved
    elif not exact:
        # 迁移模式没有可靠的原始 y，必须由 CP-SAT 给出合法布局
        return None
    if not _valid_pages(pages, width_cm, page_cm, gap_cm):
        return None

    rolls: List[RollLayout] = []
    for pi, placements in enumerate(pages):
        used = max((p.y_cm + p.h_cm for p in placements), default=0.0)
        rolls.append(RollLayout(index=pi + 1, width_cm=width_cm,
                                max_length_cm=page_cm,
                                placements=placements,
                                free_rects_cm=_free_rects_cm(placements, width_cm, page_cm, gap_cm),
                                used_length_cm=used))
    return rolls


def best_pattern_pages(scan, width_cm: float, page_cm: float,
                       gap_cm: float, time_limit: float) -> Optional[List[RollLayout]]:
    best: Optional[List[RollLayout]] = None
    best_cost = None
    for data in load_patterns():
        try:
            pages = build_pages(data, scan, width_cm, page_cm, gap_cm, time_limit)
        except Exception:
            continue
        if pages is None:
            continue
        cost = (len(pages) - 1) * page_cm + pages[-1].used_length_cm
        if best_cost is None or cost < best_cost - 1e-6:
            best, best_cost = pages, cost
    return best
