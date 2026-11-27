# -*- coding: utf-8 -*-
"""一卷内不同长度页面的整卷候选搜索。"""
from itertools import permutations
import time

from .models import LayoutResult, Placement, RollLayout, cm_to_units, units_to_cm
from .packer import _ItemRect, _pack_roll, _pack_roll_lanes, _free_regions_cm


def page_lengths(total_cm, specified_cm):
    total = cm_to_units(total_cm)
    values = [cm_to_units(v) for v in specified_cm]
    if total <= 0 or any(v <= 0 for v in values) or sum(values) > total:
        raise ValueError('页面长度必须大于零，且总和不能超过卷长。')
    if len(values) == 1:
        count, remainder = divmod(total, values[0])
        if count + bool(remainder) > 1000:
            raise ValueError('页面数量不能超过 1000。')
        values = values * count
        if remainder:
            values.append(remainder)
    elif sum(values) < total:
        values.append(total - sum(values))
    if len(values) > 1000:
        raise ValueError('页面数量不能超过 1000。')
    return [units_to_cm(v) for v in values]


def build_pages(scan, width_cm, total_cm, gap_cm, lengths_cm, budget_sec=3.0, progress=None, stop_event=None):
    lengths = page_lengths(total_cm, lengths_cm)
    W, gap = cm_to_units(width_cm), cm_to_units(gap_cm)
    if W <= 0 or gap < 0:
        raise ValueError('卷宽必须大于零，图间距不能为负数。')
    start = time.monotonic()
    rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm)) for i in scan.items if not i.excluded]
    # 不同页面优先次序和不同策略组成完整候选；选整卷最优。
    n = len(lengths)
    orders = [tuple(range(n)), tuple(reversed(range(n))), tuple(sorted(range(n), key=lambda i: lengths[i]))]
    if n <= 5:
        orders.extend(permutations(range(n)))
    orders = list(dict.fromkeys(orders))
    best = None
    trials = 0
    for order in orders:
        for strategy in ('lanes', 'lanes_h', 'maxrects'):
            if best is not None and ((stop_event and stop_event.is_set()) or (budget_sec <= 0 or time.monotonic() - start >= budget_sec)):
                break
            remaining = list(rects)
            pages = [None] * n
            for idx in order:
                L = cm_to_units(lengths[idx])
                if strategy == 'maxrects':
                    packed = _pack_roll(remaining, W, L, gap, idx + 1, trials, 0.5)
                else:
                    packed = _pack_roll_lanes(remaining, W, L, gap, idx + 1, prefer_count=(strategy == 'lanes'))
                pages[idx] = packed
                ids = {p.item.index for p in packed.placements}
                remaining = [r for r in remaining if r.item.index not in ids]
            trials += 1
            area = sum(p.packed_area for p in pages)
            count = sum(len(p.placements) for p in pages)
            ratios = [p.packed_area / (W * cm_to_units(lengths[i])) for i, p in enumerate(pages)]
            key = (-area, -count, -min(ratios), sum(p.used_height for p in pages))
            if best is None or key < best[0]:
                best = (key, pages)
            if progress:
                progress('整卷分页试排：已比较 %d 个方案' % trials)
        if best is not None and ((stop_event and stop_event.is_set()) or (budget_sec <= 0 or time.monotonic() - start >= budget_sec)):
            break
    rolls = []
    for index, (packed, length) in enumerate(zip(best[1], lengths), 1):
        placements = [Placement(p.item, units_to_cm(p.x), units_to_cm(p.y), units_to_cm(p.w), units_to_cm(p.h), p.rotated) for p in packed.placements]
        rolls.append(RollLayout(index, width_cm, length, placements,
                                _free_regions_cm(placements, width_cm, length), units_to_cm(packed.used_height)))
    ids = {p.item.index for page in rolls for p in page.placements}
    excluded = [i for i in scan.items if i.excluded]
    unplaced = [i for i in scan.items if not i.excluded and i.index not in ids]
    return LayoutResult(folder=scan.folder, items=scan.items, rolls=rolls, unplaced=unplaced,
                        excluded=excluded, suggestions=[], expected_count=scan.expected_count,
                        warnings=[], roll_width_cm=width_cm, roll_length_cm=total_cm, gap_cm=gap_cm,
                        elapsed_sec=time.monotonic() - start, search_trials=trials, page_mode=True)
