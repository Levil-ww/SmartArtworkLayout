# -*- coding: utf-8 -*-
"""一卷内不同长度页面的整卷候选搜索。"""
import math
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


def paginate_layout(layout, lengths_cm):
    """将已经排好的卷按上限切页，保留图稿相对位置并避开所有图稿。"""
    from dataclasses import replace
    if not lengths_cm or any(not math.isfinite(v) or v <= 0 for v in lengths_cm):
        raise ValueError('请输入大于零的页面长度。')
    if len(layout.rolls) != 1:
        raise ValueError('分页需要一卷的排版结果。')
    roll = layout.rolls[0]
    end = cm_to_units(roll.used_length_cm)
    intervals = [(cm_to_units(p.y_cm), cm_to_units(p.bottom_cm), p) for p in roll.placements]
    lengths = [cm_to_units(v) for v in lengths_cm]
    if any(v <= 0 for v in lengths):
        raise ValueError('页面长度过小。')
    pages = []
    start = 0
    while start < end:
        length = lengths[min(len(pages), len(lengths)-1)]
        limit = min(end, start + length)
        if limit < end:
            candidates = {limit}
            candidates.update(a for a, b, _ in intervals if start < a <= limit)
            candidates.update(b for a, b, _ in intervals if start < b <= limit)
            feasible = [c for c in candidates if not any(a < c < b for a, b, _ in intervals)]
            if not feasible:
                raise ValueError('第 %d 页在指定长度内没有可避开图稿的分页位置，请增大页面长度。' % (len(pages) + 1))
            limit = max(feasible)
        page_items = [replace(p, y_cm=units_to_cm(a - start)) for a, b, p in intervals if a >= start and b <= limit]
        page_len = units_to_cm(limit - start)
        pages.append(RollLayout(len(pages)+1, roll.width_cm, page_len, page_items,
                                _free_regions_cm(page_items, roll.width_cm, page_len), page_len))
        if len(pages) > 1000:
            raise ValueError('分页数量超过 1000，请增大页面长度。')
        start = limit
    return replace(layout, rolls=pages, page_mode=True, suggestions=[])


def build_fixed_pages(scan, width_cm, page_cm, gap_cm, progress=None, budget_sec=3.0, single_roll=False):
    """逐页排满并继续处理剩余图稿，页长作为每页容量。"""
    from dataclasses import replace
    from .packer import build_layout
    if not math.isfinite(page_cm) or page_cm <= 0 or width_cm <= 0:
        raise ValueError('卷宽和页长必须大于零。')
    started = time.monotonic()
    excluded = [i for i in scan.items if i.excluded]
    pending = [i for i in scan.items if not i.excluded]
    oversized = [i for i in pending if not ((i.actual_w_cm <= width_cm and i.actual_h_cm <= page_cm) or
                                             (i.actual_h_cm <= width_cm and i.actual_w_cm <= page_cm))]
    oversized_ids = {id(i) for i in oversized}
    pending = [i for i in pending if id(i) not in oversized_ids]
    estimated_pages = max(1, math.ceil(sum(i.area_cm2 for i in pending) / (width_cm * page_cm)))
    per_page_budget = max(0.0, budget_sec) / estimated_pages
    pages = []
    trials = 0
    while pending:
        if progress:
            progress('正在排第 %d 页，剩余 %d 张' % (len(pages) + 1, len(pending)))
        current = build_layout(replace(scan, items=pending), width_cm, page_cm, gap_cm,
                               budget_sec=per_page_budget, single_roll=True)
        if not current.rolls or not current.rolls[0].placements:
            break
        page = replace(current.rolls[0], index=len(pages) + 1)
        pages.append(page)
        trials += current.search_trials
        placed = {p.item.index for p in page.placements}
        pending = [item for item in pending if item.index not in placed]
    # 尾页优化：如果尾页利用率太低（按页面上限算 <70%），和前一页合并重排
    # 必须在尾页 max_length 缩短之前做（否则利用率计算会永远偏高）
    for _ in range(2):  # 最多合并两轮（处理倒数第二页也低利用率的情况）
        if len(pages) < 2:
            break
        tail = pages[-1]
        if not tail.placements:
            break
        tail_util = (sum(p.w_cm * p.h_cm for p in tail.placements)
                     / (tail.width_cm * page_cm) * 100)  # 用原始 page_cm 算，不是 max_length
        if tail_util >= 70.0:
            break
        prev = pages[-2]
        combined_items = [p.item for p in prev.placements] + [p.item for p in tail.placements]
        if len(combined_items) < 2:
            break
        combined_scan = replace(scan, items=combined_items)
        combined_layout = build_layout(combined_scan, width_cm, page_cm, gap_cm,
                                       budget_sec=max(per_page_budget, 1.0),
                                       single_roll=True)
        if combined_layout.rolls and combined_layout.rolls[0].placements:
            new_page = combined_layout.rolls[0]
            if len(new_page.placements) == len(combined_items):
                pages[-2] = replace(new_page, index=prev.index)
                pages.pop()
                break
    if pages:
        pages[-1] = replace(pages[-1], max_length_cm=pages[-1].used_length_cm)
    unplaced = [i for i in scan.items if not i.excluded and (id(i) in oversized_ids or i in pending)]
    warnings = ['图稿超出页面尺寸，无法排入：%s' % i.filename for i in oversized]
    warnings += ['未能排入任何页面：%s' % i.filename for i in pending]
    return LayoutResult(folder=scan.folder, items=scan.items, rolls=pages, unplaced=unplaced,
                        excluded=excluded, suggestions=[], expected_count=scan.expected_count,
                        warnings=warnings, roll_width_cm=width_cm, roll_length_cm=page_cm,
                        gap_cm=gap_cm, elapsed_sec=time.monotonic()-started,
                        search_trials=trials, page_mode=True)
