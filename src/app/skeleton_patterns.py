"""P1 列骨架模式：保存已验证布局的 x/页骨架，用 CP-SAT 重新解 y。

与完整模板的区别：模式只要求 x 和页号，y 由 CP-SAT 在当前图稿上重新求解，
因此可以在同尺寸批次上压缩页高；尺寸完全匹配时才套用，避免错误迁移。
注意：目前仅在多页模式（build_fixed_pages）中启用，单页模式不套用骨架。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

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
    # 测试/A-B 验证可指定单一快照目录，避免并发刷新导致结果漂移。
    override = os.environ.get("AUTOLAYOUT_PATTERN_DIR")
    if override:
        return [Path(override)]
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


def _pattern_identity(data: dict):
    """同几何结构的模式只保留一份，避免人工参考与自动聚类重复求解。"""
    try:
        width = round(float(data.get("roll_width_cm", 0.0)), 2)
        page = round(float(data.get("page_length_cm", 0.0)), 2)
    except (TypeError, ValueError):
        width, page = 0.0, 0.0
    longs = tuple(sorted(round(float(v), 1)
                         for v in (data.get("long_bar_widths") or [])))
    geometry = []
    for e in data.get("items") or []:
        try:
            geometry.append((int(e.get("page", 1)),
                             round(float(e["x_cm"]), 2),
                             round(float(e["y_cm"]), 2),
                             round(float(e.get("placed_w_cm", e["w_cm"])), 2),
                             round(float(e.get("placed_h_cm", e["h_cm"])), 2)))
        except (KeyError, TypeError, ValueError):
            return None
    return width, page, longs, tuple(sorted(geometry))


def load_patterns() -> List[dict]:
    out: List[dict] = []
    seen = set()
    for directory in pattern_dirs():
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*" + PATTERN_SUFFIX)):
            if path.name.startswith(".") or path.name.startswith("_"):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not (isinstance(data, dict) and isinstance(data.get("items"), list)):
                continue
            key = _pattern_identity(data)
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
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
    # 固定种子 + 交织并行 + 确定性时间：同一输入/时限下结果可复现，
    # 避免「预算更大反而用布更长」。确定性时间按本机约 5 倍折算墙钟，
    # 墙钟上限仅作兜底，防止极慢机器卡住。
    solver.parameters.max_time_in_seconds = max(2.0, time_limit * 1.5)
    solver.parameters.max_deterministic_time = max(0.1, time_limit * 0.2)
    solver.parameters.interleave_search = True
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
                    gap_cm: float,
                    extra_specs: Optional[List[Tuple[int, float]]] = None,
                    remove_missing: bool = True,
                    removed_keys: Optional[List[Tuple[int, float]]] = None,
                    assign_mode: int = 0
                    ) -> Optional[dict[int, List[Placement]]]:
    """P2/P6/P7：长条短边匹配 + 列宽匹配；可指定新增列的 (页, x) 候选。"""
    extra_specs = list(extra_specs or [])
    def dbg(msg):
        if os.environ.get("SKELETON_DEBUG"):
            print("[skeleton]", msg)

    tpl_longs = sorted(float(x) for x in (pattern.get("long_bar_widths") or []))
    cur_longs = _current_long_widths(items, width_cm)
    # P6 允许增删 1-2 根长条；差异过大说明不是同一类结构，直接跳过。
    if abs(len(cur_longs) - len(tpl_longs)) > 2:
        dbg("long count too different %s %s" % (tpl_longs, cur_longs))
        return None
    columns = _pattern_columns(pattern, width_cm)
    if not columns:
        dbg("no columns")
        return None
    dbg("longs=%s pattern=%s columns=%d" % (cur_longs, tpl_longs, len(columns)))
    columns.sort(key=lambda c: (c["width_cm"], c["page"], c["x_cm"]))
    entries = list(pattern.get("items") or [])
    provided = ({(int(p), round(float(x), 3)) for p, x in removed_keys}
                if removed_keys is not None else None)
    removed_keys = set()
    # P8：优先使用外部给出的候选列组合；否则走 P7-2 默认匹配。
    if provided is not None:
        removed_idx = {i for i, c in enumerate(columns)
                       if (c["page"], round(float(c["x_cm"]), 3)) in provided}
        if removed_idx:
            removed_keys = {(columns[i]["page"], columns[i]["x_cm"])
                            for i in removed_idx}
            columns = [c for i, c in enumerate(columns) if i not in removed_idx]
            dbg("removed %d columns %s" % (len(removed_idx), removed_keys))
    elif remove_missing and len(cur_longs) < len(tpl_longs):
        pat_longs = []
        for e in entries:
            try:
                w = float(e.get("w_cm"))
                h = float(e.get("h_cm"))
                page = int(e.get("page", 1))
                x = float(e["x_cm"])
            except (KeyError, TypeError, ValueError):
                continue
            if max(w, h) > 1.5 * width_cm:
                pat_longs.append((min(w, h), page, x))
        removed_idx = set()
        # 按唯一短边找“当前完全没有”的长条；重复长条（同一宽度多张）不误删。
        missing = [w for w in tpl_longs
                   if not any(abs(w - v) <= 0.3 for v in cur_longs)]
        for short in sorted(missing, reverse=True):
            candidates = [t for t in pat_longs if abs(t[0] - short) <= 2.0]
            if not candidates:
                continue
            # 优先删除宽度最接近、且未被其他缺失长条占用的列。
            for _, page, x in sorted(candidates,
                                     key=lambda t: (abs(t[0] - short), -t[0])):
                ci = next((i for i, c in enumerate(columns)
                           if i not in removed_idx
                           and c["page"] == page and abs(c["x_cm"] - x) <= 1.5), None)
                if ci is not None:
                    removed_idx.add(ci)
                    break
        if removed_idx:
            removed_keys = {(columns[i]["page"], columns[i]["x_cm"])
                            for i in removed_idx}
            columns = [c for i, c in enumerate(columns) if i not in removed_idx]
            dbg("removed %d columns %s" % (len(removed_idx), removed_keys))
    if not columns:
        dbg("all columns removed")
        return None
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
                if assign_mode == 1:
                    score = (slack, new_h, c["page"], c["x_cm"])
                elif assign_mode == 2:
                    score = (new_h, c["page"], c["x_cm"], slack)
                elif assign_mode == 3:
                    score = (c["page"], new_h, slack, c["x_cm"])
                else:
                    score = (new_h, slack, c["page"], c["x_cm"])
                if best is None or score < best[0]:
                    best = (score, ci, c, w, h, rot)
        return best

    # 1) 精确条目优先：保持已验证布局的 x/页
    from .layout_templates import _dims_match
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
        if any(page == rp and abs(x - rx) <= 1.5 for rp, rx in removed_keys):
            # 该列已移除：图稿不保留原 x，交给后续列宽 best-fit 重新分配。
            used_entries.add(ei)
            dbg("reassign item %s from removed column page=%d x=%.1f" % (
                it.index, page, x))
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
        # 未精确匹配的长条视为新增列，不复用旧列，避免宽度/结构错配。
        cand = None
        if cand is None:
            if extra_specs:
                page, x_new = extra_specs.pop(0)
                if (x_new < -1e-9 or x_new + short > width_cm + 1e-9
                        or page < 1):
                    dbg("bad extra spec page=%s x=%s width=%s" % (page, x_new, short))
                    return None
            else:
                # P6 默认：加到列最少的页，x 优先右边缘。
                pages_available = sorted({c["page"] for c in columns}) or [1]
                page = min(pages_available,
                           key=lambda p: (sum(1 for c in columns if c["page"] == p), p))
                xs = [width_cm - short]
                xs.extend(c["x_cm"] for c in columns
                          if c["page"] == page and c["x_cm"] + short <= width_cm + 1e-9)
                xs.append(0.0)
                x_new = next((x for x in xs
                              if x >= -1e-9 and x + short <= width_cm + 1e-9), None)
                if x_new is None:
                    dbg("no slot for extra long %s" % short)
                    return None
            ci = len(columns)
            c = {"page": page, "x_cm": x_new, "width_cm": short, "added": True}
            columns.append(c)
            col_height[(page, ci)] = 0.0
            cand = (None, ci, c)
            dbg("added column page=%d x=%.1f width=%.1f" % (page, x_new, short))
        _, ci, c = cand
        used_cols.add((c["page"], ci))
        w, h = short, max(it.actual_w_cm, it.actual_h_cm)
        if h > page_cm + 1e-9:
            return None
        add(it, c["page"], c["x_cm"], w, h, abs(it.actual_w_cm - short) > 1e-9)
        col_height[(c["page"], ci)] += h + gap_cm

    # 3) 其余图按列宽 best-fit 分配
    def order_key(it):
        if assign_mode == 1:
            return (-max(it.actual_w_cm, it.actual_h_cm),
                    -(it.actual_w_cm * it.actual_h_cm))
        if assign_mode == 2:
            return (-max(it.actual_w_cm, it.actual_h_cm),
                    -min(it.actual_w_cm, it.actual_h_cm))
        if assign_mode == 3:
            return (-min(it.actual_w_cm, it.actual_h_cm),
                    -(it.actual_w_cm * it.actual_h_cm))
        return (-(it.actual_w_cm * it.actual_h_cm),)

    for it in sorted((i for i in items if i.index not in used_ids),
                     key=order_key):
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


def _removal_variants(pattern: dict, cur_longs: List[float],
                      tpl_longs: List[float], width_cm: float,
                      limit: int = 6) -> List[List[Tuple[int, float]]]:
    """P8：为缺失长条生成多个候选列组合，供 CP-SAT 择优。"""
    missing = [w for w in tpl_longs
               if not any(abs(w - v) <= 0.3 for v in cur_longs)]
    if not missing:
        return []
    columns = _pattern_columns(pattern, width_cm)
    if not columns:
        return []
    entries = list(pattern.get("items") or [])
    pat_longs = []
    for e in entries:
        try:
            w = float(e.get("w_cm"))
            h = float(e.get("h_cm"))
            page = int(e.get("page", 1))
            x = float(e["x_cm"])
        except (KeyError, TypeError, ValueError):
            continue
        if max(w, h) > 1.5 * width_cm:
            pat_longs.append((min(w, h), page, x))

    def find_col(page, x):
        return next((c for c in columns
                     if c["page"] == page and abs(c["x_cm"] - x) <= 1.5), None)

    per_missing = []
    for short in sorted(missing, reverse=True):
        cands = []
        for pshort, page, x in pat_longs:
            if abs(pshort - short) > 6.0:
                continue
            col = find_col(page, x)
            if col is not None:
                cands.append((abs(pshort - short), abs(col["width_cm"] - short), col))
        for col in columns:
            if abs(col["width_cm"] - short) <= 6.0:
                cands.append((6.0, abs(col["width_cm"] - short), col))
        unique = {}
        for score, width_score, col in sorted(
                cands, key=lambda t: (t[0], t[1], t[2]["page"], t[2]["x_cm"])):
            key = (col["page"], round(float(col["x_cm"]), 3))
            if key not in unique:
                unique[key] = col
        top = list(unique.items())[:3]
        if not top:
            continue
        per_missing.append([key for key, _ in top])

    variants = []
    seen = set()

    def build(idx, keys):
        if len(variants) >= limit:
            return
        if idx >= len(per_missing):
            key = tuple(sorted(keys))
            if key not in seen:
                seen.add(key)
                variants.append(list(keys))
            return
        for key in per_missing[idx]:
            build(idx + 1, keys + [key])

    build(0, [])
    return variants


def _extra_spec_variants(pattern: dict, cur_longs: List[float],
                         tpl_longs: List[float], width_cm: float,
                         limit: int = 8) -> List[List[Tuple[int, float]]]:
    """P7：为多出的长条生成多个 (页, x) 候选，交给 CP-SAT 择优。"""
    n = max(0, len(cur_longs) - len(tpl_longs))
    if n <= 0:
        return [[]]
    columns = _pattern_columns(pattern, width_cm)
    pages = sorted({c["page"] for c in columns},
                   key=lambda p: (sum(1 for c in columns if c["page"] == p), p)) or [1]
    pages = pages + [max(pages) + 1]
    choices = {0.0}
    choices.update(round(width_cm - w, 3) for w in cur_longs)
    choices.update(round(c["x_cm"], 3) for c in columns
                   if 0.0 <= c["x_cm"] <= width_cm)
    xs = sorted(x for x in choices if 0.0 <= x <= width_cm)
    # 右边缘优先，其次 0，再其次现有列 x；末尾补一个靠左位置。
    xs.sort(key=lambda x: (0 if x > 0 else 1, -x))
    variants: List[List[Tuple[int, float]]] = []
    seen = set()

    def push(specs):
        key = tuple((int(p), round(float(x), 3)) for p, x in specs)
        if key not in seen:
            seen.add(key)
            variants.append([(int(p), float(x)) for p, x in specs])

    extra_widths = cur_longs[-n:]
    for page in pages:
        push([(page, width_cm - w) for w in extra_widths])
        for x in xs:
            push([(page, x)] * n)
        if len(variants) >= limit:
            return variants[:limit]
    return variants[:limit]


_MIN_MIGRATION_UTIL = 0.85


def _greedy_pages(mapping, width_cm: float, page_cm: float, gap_cm: float):
    """按 x 分列、确定性地自上而下叠放，得到迁移模式的快速可行解。"""
    pages = []
    for page in sorted(mapping):
        groups: dict[float, list] = {}
        for p in mapping[page]:
            groups.setdefault(round(p.x_cm, 2), []).append(p)
        out: List[Placement] = []
        for x in sorted(groups):
            y = 0.0
            for p in sorted(groups[x], key=lambda q: (-q.h_cm, -q.w_cm, q.item.index)):
                out.append(Placement(item=p.item, x_cm=x, y_cm=y,
                                     w_cm=p.w_cm, h_cm=p.h_cm, rotated=p.rotated))
                y += p.h_cm + gap_cm
        if not _valid_pages([out], width_cm, page_cm, gap_cm):
            return None
        pages.append(out)
    return pages


def _material_cm(pages, page_cm: float) -> float:
    if not pages:
        return 0.0
    return (len(pages) - 1) * page_cm + max(
        (p.y_cm + p.h_cm for p in pages[-1]), default=0.0)


def _worth_solving(mapping, width_cm: float, page_cm: float, gap_cm: float):
    """迁移前用确定性叠放估算；横向大量空缺时 CP-SAT 无法弥补，直接跳过。

    返回 (是否继续求解, 贪心合法布局或 None)。
    """
    area = sum(p.w_cm * p.h_cm for page in mapping.values() for p in page)
    capacity = width_cm * page_cm * max(1, len(mapping))
    # 面积极限：即使完美铺满也达不到阈值，说明模式页数与图量不匹配。
    if capacity > 0 and area / capacity < _MIN_MIGRATION_UTIL:
        return False, None
    greedy = _greedy_pages(mapping, width_cm, page_cm, gap_cm)
    if greedy is None:
        return True, None
    material = _material_cm(greedy, page_cm)
    util = area / (width_cm * material) if material > 0 and width_cm > 0 else 0.0
    return util >= _MIN_MIGRATION_UTIL, greedy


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
    by_page: dict[int, List[Placement]] = {}
    if exact:
        for item, entry in pairs:
            p = _placement_from_entry(item, entry)
            if p is None:
                return None
            try:
                page_no = int(entry.get("page", 1))
            except (TypeError, ValueError):
                return None
            by_page.setdefault(page_no, []).append(p)
    else:
        by_page = _map_by_columns(pattern, items, width_cm, page_cm, gap_cm)
        if by_page is None:
            return None

    def to_rolls(pages: List[List[Placement]]) -> List[RollLayout]:
        rolls: List[RollLayout] = []
        for pi, placements in enumerate(pages):
            used = max((p.y_cm + p.h_cm for p in placements), default=0.0)
            rolls.append(RollLayout(index=pi + 1, width_cm=width_cm,
                                    max_length_cm=page_cm,
                                    placements=placements,
                                    free_rects_cm=_free_rects_cm(
                                        placements, width_cm, page_cm, gap_cm),
                                    used_length_cm=used))
        return rolls

    def solve_mapping(mapping: dict[int, List[Placement]], budget: float,
                      must_be_valid: bool) -> Optional[List[RollLayout]]:
        page_numbers = sorted(mapping)
        if page_numbers != list(range(1, len(page_numbers) + 1)):
            return None
        pages = [mapping[k] for k in page_numbers]
        if must_be_valid and not _valid_pages(pages, width_cm, page_cm, gap_cm):
            return None
        solved = _solve_y(pages, width_cm, page_cm, gap_cm, budget)
        if solved is not None and _valid_pages(solved, width_cm, page_cm, gap_cm):
            pages = solved
        elif not must_be_valid:
            # 迁移模式没有可靠的原始 y，必须由 CP-SAT 给出合法布局
            return None
        if not _valid_pages(pages, width_cm, page_cm, gap_cm):
            return None
        return to_rolls(pages)

    if exact:
        # 精确模式 y 必须合法；合法时作为 CP-SAT 的 hint，也作为兜底结果
        return solve_mapping(by_page, time_limit, True)

    # P7：新增列尝试多个 (页, x) 候选，用 CP-SAT 择优
    tpl_longs = sorted(float(x) for x in (pattern.get("long_bar_widths") or []))
    cur_longs = _current_long_widths(items, width_cm)
    variants = _extra_spec_variants(pattern, cur_longs, tpl_longs, width_cm)
    removal_sets = (_removal_variants(pattern, cur_longs, tpl_longs, width_cm)
                    if len(cur_longs) < len(tpl_longs) else [])
    keeps = []
    removals = []
    for specs in variants:
        # 先跑所有候选列的默认策略，保证不劣于 P8 基线。
        for keys in removal_sets:
            removals.append((specs, True, keys, 0))
        # P8-2：被移除列的小图再用 3 种顺序/落列策略局部搜索。
        for mode in (1, 2, 3):
            for keys in removal_sets:
                removals.append((specs, True, keys, mode))
        # 保留列容量作为兜底。
        keeps.append((specs, False, None, 0))
    # 先保留列容量作为基线，确保 P8-2 不会劣于原 P6/P7 结果。
    combos = keeps[:1] + removals[:max(0, 12 - len(keeps[:1]))]
    if not combos:
        combos = keeps
    deadline = time.monotonic() + max(0.5, time_limit)
    best: Optional[List[RollLayout]] = None
    best_cost = None
    for idx, (specs, remove_missing, keys, assign_mode) in enumerate(combos):
        remaining = len(combos) - idx
        mapping = _map_by_columns(pattern, items, width_cm, page_cm, gap_cm,
                                  extra_specs=specs,
                                  remove_missing=remove_missing,
                                  removed_keys=keys,
                                  assign_mode=assign_mode)
        if mapping is None:
            continue
        worth, greedy = _worth_solving(mapping, width_cm, page_cm, gap_cm)
        if not worth:
            continue
        # 每个组合用固定预算（不随墙钟变化），保证相同输入可复现。
        budget = max(1.0, time_limit / max(1, len(combos)))
        rolls = solve_mapping(mapping, budget, False)
        if rolls is None and greedy is not None:
            rolls = to_rolls(greedy)
        if rolls is None:
            continue
        cost = (len(rolls) - 1) * page_cm + rolls[-1].used_length_cm
        if best_cost is None or cost < best_cost - 1e-6:
            best, best_cost = rolls, cost
        if time.monotonic() >= deadline:
            break
    return best


def _column_delta(pattern: dict, pages: List[RollLayout],
                  width_cm: float) -> Tuple[int, int]:
    """统计实际布局相对模式新增/减少的列数。"""
    tpl = _pattern_columns(pattern, width_cm)
    actual = {}
    for page in pages:
        for p in page.placements:
            actual.setdefault(page.index, set()).add(round(p.x_cm))
    added = 0
    for page, xs in actual.items():
        pat_xs = {c["x_cm"] for c in tpl if c["page"] == page}
        for x in xs:
            if not any(abs(x - px) <= 1.5 for px in pat_xs):
                added += 1
    removed = 0
    for c in tpl:
        xs = actual.get(c["page"], set())
        if not any(abs(c["x_cm"] - x) <= 1.5 for x in xs):
            removed += 1
    return added, removed


def _pages_utilization(pages: List[RollLayout], width_cm: float,
                       page_cm: float) -> float:
    area = sum(p.w_cm * p.h_cm for page in pages for p in page.placements)
    used = ((len(pages) - 1) * page_cm + pages[-1].used_length_cm
            if pages else 0.0)
    return area / (width_cm * used) if width_cm > 0 and used > 0 else 0.0


def best_pattern_match(scan, width_cm: float, page_cm: float,
                       gap_cm: float, time_limit: float) -> Optional[dict]:
    best: Optional[List[RollLayout]] = None
    best_cost = None
    best_data = None
    patterns = load_patterns()
    deadline = time.monotonic() + max(0.1, time_limit)
    for idx, data in enumerate(patterns):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        per_pattern = max(0.25, remaining / max(1, len(patterns) - idx))
        try:
            pages = build_pages(data, scan, width_cm, page_cm, gap_cm, per_pattern)
        except Exception:
            continue
        if pages is None:
            continue
        cost = (len(pages) - 1) * page_cm + pages[-1].used_length_cm
        if best_cost is None or cost < best_cost - 1e-6:
            best, best_cost, best_data = pages, cost, data
    if best is None or best_data is None:
        return None
    added, removed = _column_delta(best_data, best, width_cm)
    # 加/删列统计优先按长条数量差修正，避免小图占用被删列时漏计。
    tpl_longs = len(best_data.get("long_bar_widths") or [])
    cur_longs = len(_current_long_widths(
        [i for i in scan.items if not i.excluded], width_cm))
    added = max(added, max(0, cur_longs - tpl_longs))
    removed = max(removed, max(0, tpl_longs - cur_longs))
    return {
        "pages": best,
        "name": best_data.get("name") or best_data.get("source_file") or "未命名",
        "added": added,
        "removed": removed,
        "cost_cm": best_cost,
        "utilization": _pages_utilization(best, width_cm, page_cm),
    }


def best_pattern_pages(scan, width_cm: float, page_cm: float,
                       gap_cm: float, time_limit: float) -> Optional[List[RollLayout]]:
    match = best_pattern_match(scan, width_cm, page_cm, gap_cm, time_limit)
    return match["pages"] if match else None
