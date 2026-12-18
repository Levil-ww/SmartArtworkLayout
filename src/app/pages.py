# -*- coding: utf-8 -*-
"""一卷内不同长度页面的整卷候选搜索。"""
import math
from itertools import permutations, combinations
import random
import time

from .models import LayoutResult, Placement, RollLayout, cm_to_units, units_to_cm
from .packer import (ENABLE_DETERMINISTIC, _dynamic_trials, _ItemRect, _free_regions_cm,
                     _pack_dynamic_pages, _pack_roll, _pack_roll_lanes)

# 多页模式下「切割树优化」整轮候选中使用的独立预算上限（秒）。
# 每页候选最多 10 秒，整轮合计不超过该值，避免页数多时耗时过度增长。
_CPSAT_PAGE_POOL = 20.0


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


def _material_cost_cm(pages, page_cm):
    """多页模式下的真实物料消耗（cm）。

    导出时每页按 max_length_cm 落盘（见 exporter.py），而中间页的
    max_length_cm 就是满页长——只有末页在 build_fixed_pages 末尾被截成
    实际用布。所以中间页排不满等于白白浪费掉一整段料，真实消耗 =
    (页数-1)×页长 + 末页实际用布。

    注意：现有 _page_quality_key 用的是「每页自身利用率」，中间页排不满时
    它的利用率反而更高，所以利用率口径完全看不出这层浪费，必须单列。
    """
    if not pages:
        return 0.0
    return (len(pages) - 1) * page_cm + pages[-1].used_length_cm


def _page_quality_key(pages):
    """Penalize gaps on every used page; use material length as tiebreaker."""
    penalty = sum((2.0 if i == 0 else 1.0) * max(0.0, 0.98 - r.utilization_used) ** 2
                  for i, r in enumerate(pages))
    return penalty, sum(r.used_length_cm for r in pages)


def _fixed_page_key(pages, page_cm):
    """Before export, charge every non-final page at full length."""
    return (_material_cost_cm(pages, page_cm), *_page_quality_key(pages))


def _page_material_cm(pages):
    """多页最终结果的实际物料长度：中间页按满页长计，末页已截为实际用布。

    逐页利用率会把「末页只放几张图」判为很差，但物料其实更省；优劣比较
    必须先看真实用布，再比逐页利用率（见 quality_key / anytime）。
    """
    return sum(r.max_length_cm for r in pages)


def _could_fit_single_page(items, width_cm, page_cm, gap_cm):
    """Necessary area bound including the space between rectangles."""
    W, L, gap = map(cm_to_units, (width_cm, page_cm, gap_cm))
    return sum((cm_to_units(i.actual_w_cm) + gap) *
               (cm_to_units(i.actual_h_cm) + gap) for i in items) <= (W + gap) * (L + gap)


def _split_bands(bands, page_len, gap):
    """把 band 切进页桶，返回真实物料最省的一组切法。

    多页导出时中间页按满页长落盘，只有末页按实际用布截断，所以理想切法是
    「前面的页尽量排满、余量全推末页」。band 是原整体排版里 y 方向连续重叠
    聚成的块，必须整块进同一页。这里给出四种切法择优：
      1) y 序依次装满（原有行为）
      2) y 序 + 回填：当前页放不下的 band 先挂起，再用后面的小 band 填空隙
      3) 高度降序：大 band 先占位，小 band 填缝
      4) 高度降序 + 回填
    择优键为 (页数, 真实物料, 总用布高度)；页数少优先，因为每多一页就多
    付一整段满页长的料。
    """
    def band_height(band):
        return band[1] - band[0]

    def place(bucket, band):
        start, end, members = band
        height = end - start
        offset = bucket[0] + (gap if bucket[2] else 0)
        bucket[2].append((start, offset, members))
        bucket[0] = offset + height
        bucket[1] += sum(p.w * p.h for p in members)

    def build(order, allow_fill):
        buckets = []
        if not allow_fill:
            for band in order:
                if buckets and buckets[-1][0] + gap + band_height(band) <= page_len:
                    place(buckets[-1], band)
                else:
                    bucket = [0, 0, []]
                    buckets.append(bucket)
                    place(bucket, band)
            return buckets
        # 回填三段式：
        # 1) 按顺序装，当前页装不下的先挂起（不动页数，留机会回填）
        deferred = []
        for band in order:
            if buckets and buckets[-1][0] + gap + band_height(band) <= page_len:
                place(buckets[-1], band)
            elif buckets:
                deferred.append(band)
            else:
                bucket = [0, 0, []]
                buckets.append(bucket)
                place(bucket, band)
        # 2) 挂起的 band 里矮的先找有空间的页（前面的页优先排满，
        #    这样末页只剩真正塞不下的内容，末页越短越省料）
        rest = []
        for band in sorted(deferred, key=lambda b: (band_height(b), b[0])):
            target = next((bk for bk in buckets
                           if bk[0] + gap + band_height(band) <= page_len), None)
            if target is None:
                rest.append(band)
            else:
                place(target, band)
        # 3) 真的塞不下的按 y 序依次装满当前页再换页
        for band in sorted(rest, key=lambda b: b[0]):
            if buckets and buckets[-1][0] + gap + band_height(band) <= page_len:
                place(buckets[-1], band)
            else:
                bucket = [0, 0, []]
                buckets.append(bucket)
                place(bucket, band)
        return buckets

    def normalize(buckets):
        """桶内恢复 y 序并重算紧凑偏移，使页内布局贴近原始整体排版。"""
        for bucket in buckets:
            assigned = sorted(bucket[2], key=lambda t: t[0])
            offset = 0
            for idx, (start, _, members) in enumerate(assigned):
                if idx:
                    offset += gap
                assigned[idx] = (start, offset, members)
                offset += max(p.y + p.h for p in members) - start
            bucket[2] = assigned
        return buckets

    def key(buckets):
        n = len(buckets)
        last = buckets[-1][0] if buckets else 0
        return (n, (n - 1) * page_len + last, sum(b[0] for b in buckets))

    desc = sorted(bands, key=lambda b: (-band_height(b), b[0]))
    candidates = [build(bands, False), build(bands, True),
                  build(desc, False), build(desc, True)]
    return normalize(min(candidates, key=key))


def _global_packed_pages(packed, width_cm, page_cm, gap_cm, balanced=True):
    """Split a complete continuous layout at clear horizontal bands.

    balanced=True 时按原有逻辑均衡分配各页；balanced=False 时按 band 顺序
    依次装满当前页再换页（前面的页面尽量用满页长，最后一页放余量）。
    """
    if not packed or packed.unplaced or not packed.placements:
        return None
    W, L, gap = map(cm_to_units, (width_cm, page_cm, gap_cm))
    ordered = sorted(packed.placements, key=lambda p: (p.y, p.x))
    bands = []
    for p in ordered:
        if p.x < 0 or p.y < 0 or p.x + p.w > W:
            return None
        if not bands or p.y >= bands[-1][1]:
            bands.append([p.y, p.y + p.h, [p]])
        else:
            bands[-1][1] = max(bands[-1][1], p.y + p.h)
            bands[-1][2].append(p)
    for i, p in enumerate(ordered):
        if any(not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                    p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y)
               for q in ordered[i + 1:]):
            return None
    if any(end - start > L for start, end, _ in bands):
        return None
    best = None
    if not balanced:
        # 切页择优：让前一页尽量排满、余量全推末页（物料口径）。
        best = (None, _split_bands(bands, L, gap))
    else:
        rng = random.Random(20261201)
        trials = 1 if len(bands) <= 1 else (48 if len(bands) <= 100 else 12)
        for trial in range(trials):
            ordered_bands = list(bands)
            if trial:
                rng.shuffle(ordered_bands)
            if trial % 2 == 0:
                ordered_bands.sort(key=lambda b: b[1] - b[0], reverse=True)
            buckets = []
            for start, end, members in ordered_bands:
                height = end - start
                target = next((b for b in buckets if b[0] + gap + height <= L), None)
                if target is None:
                    target = [0, 0, []]
                    buckets.append(target)
                offset = target[0] + (gap if target[2] else 0)
                target[2].append((start, offset, members))
                target[0] = offset + height
                target[1] += sum(p.w * p.h for p in members)
            buckets.sort(key=lambda b: b[0], reverse=True)
            penalty = sum((2.0 if i == 0 else 1.0) *
                          max(0.0, 0.98 - area / (W * height)) ** 2
                          for i, (height, area, _) in enumerate(buckets))
            key = (len(buckets), penalty, sum(b[0] for b in buckets))
            if best is None or key < best[0]:
                best = (key, buckets)
    result = []
    for i, (height, _, assigned) in enumerate(best[1], 1):
        placements = [Placement(p.item, units_to_cm(p.x), units_to_cm(p.y - start + offset),
                                units_to_cm(p.w), units_to_cm(p.h), p.rotated)
                      for start, offset, members in assigned for p in members]
        result.append(RollLayout(i, width_cm, page_cm, placements,
                                 _free_regions_cm(placements, width_cm, page_cm), units_to_cm(height)))
    return result


def _stuff_tail_into_holes(pages, width_cm, page_cm, gap_cm):
    """把尾页图稿直接塞进前页现有的纯空隙（零冲突），无需移动其他图稿。

    前页贪心排满后会留下不少零散孔洞（图与图之间的狭长竖缝），这些孔洞的位置
    不一定对齐任何图稿边缘，因此基于边缘推导候选位置的插入会漏掉它们。这里直接
    用前页的自由矩形作为槽位，尾页图稿能整块放下就放进去，再重排剩余尾页。
    """
    if len(pages) < 2 or not pages[-1].placements:
        return pages
    from .packer import _pack_roll_fast, _free_regions_cm
    W, L, gap = map(cm_to_units, (width_cm, page_cm, gap_cm))
    result = list(pages)

    def free_interior(placements):
        used = max((p.bottom_cm for p in placements), default=0.0)
        return [fr for fr in _free_regions_cm(placements, width_cm, page_cm)
                if fr[1] + fr[3] <= used + 0.01]

    for target_idx in range(len(result) - 1):
        target = result[target_idx]
        tail = result[-1]
        tail_items = [p.item for p in tail.placements]
        if not tail_items:
            break
        current = list(target.placements)
        free = free_interior(current)
        placed_new = []  # (item, x, y, w, h, rotated) in cm
        remaining_items = list(tail_items)
        # 面积降序：大孔先塞大图，避免小孔被大图占住
        for item in sorted(tail_items, key=lambda i: -i.area_cm2):
            if item not in remaining_items:
                continue
            iw, ih = item.actual_w_cm, item.actual_h_cm
            fit = None
            for fx, fy, fw, fh in sorted(free, key=lambda r: -(r[2] * r[3])):
                for w, h, rot in ((iw, ih, False), (ih, iw, True)):
                    if w <= 0 or h <= 0:
                        continue
                    # 四周内缩一个间距，保证与相邻图稿不打架
                    if w > fw - 2 * gap_cm or h > fh - 2 * gap_cm:
                        continue
                    fit = (fx + gap_cm, fy + gap_cm, w, h, rot)
                    break
                if fit:
                    break
            if fit is None:
                continue
            x, y, w, h, rot = fit
            current.append(Placement(item, x, y, w, h, rot))
            placed_new.append((item, x, y, w, h, rot))
            remaining_items.remove(item)
            free = free_interior(current)
        if not placed_new:
            continue
        new_target = RollLayout(
            target.index, width_cm, page_cm, current,
            _free_regions_cm(current, width_cm, page_cm),
            max((p.bottom_cm for p in current), default=0.0))
        # 重排尾页剩余图稿；放不完则保守放弃这次改动
        if remaining_items:
            rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
                     for i in remaining_items]
            packed = _pack_roll_fast(rects, W, L, gap)
            if packed.unplaced:
                continue
            tail_placements = [Placement(p.item, units_to_cm(p.x), units_to_cm(p.y),
                                         units_to_cm(p.w), units_to_cm(p.h), p.rotated)
                               for p in packed.placements]
            new_tail = RollLayout(tail.index, width_cm, page_cm, tail_placements,
                                  _free_regions_cm(tail_placements, width_cm, page_cm),
                                  units_to_cm(packed.used_height))
            trial = [new_target, new_tail]
        else:
            new_tail = None
            trial = [new_target]
        if _fixed_page_key(trial, page_cm) < _fixed_page_key([target, tail], page_cm):
            result[target_idx] = new_target
            if new_tail is not None:
                result[-1] = new_tail
            else:
                result.pop()
            break
    return result


def _fill_band_from_tail(pages, width_cm, page_cm, gap_cm):
    """把尾页图稿放进非末页「用布末端到页长」的空带。

    多页导出时非末页按整页长落盘，页尾这段空带即使不排图也已被消耗，所以
    往这里放图不增加物料，只会缩短尾页。单卷语义下「延长用布」必须拒绝，
    因此该阶段只在多页流程中使用，且以真实物料（(页数-1)×页长 + 末页用布）
    严格变短为唯一接受条件。
    """
    if len(pages) < 2 or not pages[-1].placements:
        return pages
    from .packer import _pack_roll_fast
    W, L = cm_to_units(width_cm), cm_to_units(page_cm)
    gap = max(0, cm_to_units(gap_cm))
    result = list(pages)
    idx = len(result) - 2
    while idx >= 0 and len(result) > 1:
        target = result[idx]
        tail = result[-1]
        used0 = target.used_length_cm
        if not tail.placements or used0 >= page_cm - 0.01:
            idx -= 1
            continue
        # 只取延伸到用布之外的自由矩形：用布以内的空档由 _stuff_tail_into_holes 处理。
        band = [fr for fr in _free_regions_cm(target.placements, width_cm, page_cm)
                if fr[1] + fr[3] > used0 + 0.01]
        if not band:
            idx -= 1
            continue
        remaining = [p.item for p in tail.placements]
        current = list(target.placements)
        moved = []
        for item in sorted(remaining, key=lambda i: -i.area_cm2):
            iw, ih = item.actual_w_cm, item.actual_h_cm
            fit = None
            for fx, fy, fw, fh in sorted(band, key=lambda r: -(r[2] * r[3])):
                for w, h, rot in ((iw, ih, False), (ih, iw, True)):
                    if w > fw - 2 * gap_cm or h > fh - 2 * gap_cm:
                        continue
                    if fy + gap_cm + h > page_cm + 1e-9:
                        continue
                    fit = (fx + gap_cm, fy + gap_cm, w, h, rot)
                    break
                if fit:
                    break
            if fit is None:
                continue
            x, y, w, h, rot = fit
            current.append(Placement(item, x, y, w, h, rot))
            moved.append(item)
            remaining.remove(item)
            band = [fr for fr in _free_regions_cm(current, width_cm, page_cm)
                    if fr[1] >= used0 - 0.01]
        if not moved:
            idx -= 1
            continue
        new_used = max((p.bottom_cm for p in current), default=0.0)
        if new_used > page_cm + 1e-6:
            idx -= 1
            continue
        new_target = RollLayout(target.index, width_cm, page_cm, current,
                                _free_regions_cm(current, width_cm, page_cm), new_used)
        if remaining:
            rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
                     for i in remaining]
            packed = _pack_roll_fast(rects, W, L, gap)
            if packed.unplaced:
                idx -= 1
                continue
            tail_placements = [Placement(p.item, units_to_cm(p.x), units_to_cm(p.y),
                                         units_to_cm(p.w), units_to_cm(p.h), p.rotated)
                               for p in packed.placements]
            new_tail = RollLayout(tail.index, width_cm, page_cm, tail_placements,
                                  _free_regions_cm(tail_placements, width_cm, page_cm),
                                  units_to_cm(packed.used_height))
        else:
            new_tail = None
        trial = list(result)
        trial[idx] = new_target
        if new_tail is None:
            trial.pop()
        else:
            trial[-1] = new_tail
        old_material = (len(result) - 1) * page_cm + result[-1].used_length_cm
        new_material = ((len(trial) - 1) * page_cm
                        + (trial[-1].used_length_cm if trial else 0.0))
        if new_material < old_material - 0.001:
            result = trial
            idx = len(result) - 2
        else:
            idx -= 1
    return result


def _polish_tail_page(tail, width_cm, page_cm, gap_cm, budget_sec):
    """Reposition and rotate a tail page; retain it only when shorter and valid."""
    from dataclasses import replace
    from .packer import (_Packed, _PackResult, _improve_cpsat_neighborhood,
                         _layout_is_valid)
    if budget_sec <= 0 or len(tail.placements) < 4:
        return tail
    W, L, gap = map(cm_to_units, (width_cm, page_cm, gap_cm))
    packed = [_Packed(p.item, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                      cm_to_units(p.w_cm), cm_to_units(p.h_cm), p.rotated)
              for p in tail.placements]
    base = _PackResult(packed, [], [], cm_to_units(tail.used_length_cm))
    improved = _improve_cpsat_neighborhood(base, W, L, gap, budget_sec)
    if (improved.used_height >= base.used_height or
            sorted(id(p.item) for p in improved.placements) != sorted(id(p.item) for p in packed) or
            not _layout_is_valid(improved, W, L, gap)):
        return tail
    for p in improved.placements:
        w, h = cm_to_units(p.item.actual_w_cm), cm_to_units(p.item.actual_h_cm)
        if (p.w, p.h) != ((h, w) if p.rotated else (w, h)):
            return tail
    placements = [Placement(p.item, units_to_cm(p.x), units_to_cm(p.y),
                            units_to_cm(p.w), units_to_cm(p.h), p.rotated)
                  for p in improved.placements]
    return replace(tail, placements=placements,
                   free_rects_cm=_free_regions_cm(placements, width_cm, page_cm),
                   used_length_cm=units_to_cm(improved.used_height))


def _insert_tail_neighborhood(pages, width_cm, page_cm, gap_cm, budget_sec):
    """Insert a tail piece by repacking only the pieces it would overlap."""
    from .packer import _pack_roll_fast
    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return pages
    if len(pages) < 2 or budget_sec <= 0:
        return pages
    W, L, gap = map(cm_to_units, (width_cm, page_cm, gap_cm))
    deadline = time.monotonic() + budget_sec
    result = list(pages)
    first, tail = result[-2:]
    fixed_all = [(p, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                  cm_to_units(p.w_cm), cm_to_units(p.h_cm)) for p in first.placements]
    baseline = _fixed_page_key([first, tail], page_cm)
    best = None

    def sample(values, limit):
        values = sorted(set(values))
        if len(values) <= limit:
            return values
        return [values[round(i * (len(values) - 1) / (limit - 1))] for i in range(limit)]

    for incoming in sorted(tail.placements, key=lambda p: -max(p.w_cm, p.h_cm)):
        iw, ih = cm_to_units(incoming.item.actual_w_cm), cm_to_units(incoming.item.actual_h_cm)
        candidates = []
        for w, h, rotated in ((iw, ih, False), (ih, iw, True)):
            if w > W or h > L:
                continue
            xs = [0, W - w]
            ys = [0, L - h]
            for _, x, y, pw, ph in fixed_all:
                xs.extend((x, x + pw + gap, x - w - gap, x + pw - w))
                ys.extend((y, y + ph + gap, y - h - gap, y + ph - h))
            xs = sample((x for x in xs if 0 <= x <= W - w), 32)
            ys = sample((y for y in ys if 0 <= y <= L - h), 48)
            for x in xs:
                for y in ys:
                    if time.monotonic() >= deadline:
                        break
                    conflicts = [p for p, px, py, pw, ph in fixed_all
                                 if not (x + w + gap <= px or px + pw + gap <= x or
                                         y + h + gap <= py or py + ph + gap <= y)]
                    if len(conflicts) <= 12:
                        candidates.append((len(conflicts), sum(p.area_cm2 for p in conflicts),
                                           x, y, w, h, rotated, conflicts))
        candidates.sort(key=lambda c: (c[0], c[1]))
        for _, _, x, y, w, h, rotated, conflicts in candidates[:24]:
            left = deadline - time.monotonic()
            if left <= 0.05:
                break
            removed = {id(p.item) for p in conflicts}
            # The candidate scan already checked bounds and spacing. With no
            # overlaps there are no placement decisions for CP-SAT to make.
            choices = []
            if conflicts:
                model = cp_model.CpModel()
                x_intervals, y_intervals = [], []
                for p, px, py, pw, ph in fixed_all:
                    if id(p.item) not in removed:
                        x_intervals.append(model.NewFixedSizeIntervalVar(px, pw + gap, 'fixed_x'))
                        y_intervals.append(model.NewFixedSizeIntervalVar(py, ph + gap, 'fixed_y'))
                x_intervals.append(model.NewFixedSizeIntervalVar(x, w + gap, 'insert_x'))
                y_intervals.append(model.NewFixedSizeIntervalVar(y, h + gap, 'insert_y'))
                objective = []
                for i, p in enumerate(conflicts):
                    rw, rh = cm_to_units(p.item.actual_w_cm), cm_to_units(p.item.actual_h_cm)
                    options = []
                    for j, (cw, ch, cr) in enumerate(((rw, rh, False), (rh, rw, True))):
                        if cw > W or ch > L or (j and rw == rh):
                            continue
                        use = model.NewBoolVar('use_%d_%d' % (i, j))
                        vx = model.NewIntVar(0, W - cw, 'x_%d_%d' % (i, j))
                        vy = model.NewIntVar(0, L - ch, 'y_%d_%d' % (i, j))
                        x_intervals.append(model.NewOptionalFixedSizeIntervalVar(vx, cw + gap, use, 'x'))
                        y_intervals.append(model.NewOptionalFixedSizeIntervalVar(vy, ch + gap, use, 'y'))
                        options.append(use)
                        choices.append((p.item, vx, vy, cw, ch, cr, use))
                        objective.append(cw * ch * use)
                    model.AddAtMostOne(options)
                model.AddNoOverlap2D(x_intervals, y_intervals)
                model.Maximize(sum(objective))
                solver = cp_model.CpSolver()
                solver.parameters.num_search_workers = 2
                solver.parameters.max_time_in_seconds = min(1.0, left)
                status = solver.Solve(model)
                if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
                    continue
            first_placements = [p for p in first.placements if id(p.item) not in removed]
            first_placements.append(Placement(incoming.item, units_to_cm(x), units_to_cm(y),
                                              units_to_cm(w), units_to_cm(h), rotated))
            kept = set()
            for item, vx, vy, cw, ch, cr, use in choices:
                if solver.Value(use):
                    kept.add(id(item))
                    first_placements.append(Placement(item, units_to_cm(solver.Value(vx)),
                                                      units_to_cm(solver.Value(vy)),
                                                      units_to_cm(cw), units_to_cm(ch), cr))
            tail_items = [p.item for p in tail.placements if p is not incoming]
            tail_items += [p.item for p in conflicts if id(p.item) not in kept]
            if not tail_items:
                first_used = max(p.bottom_cm for p in first_placements)
                result[-2:] = [RollLayout(first.index, width_cm, page_cm, first_placements,
                                          _free_regions_cm(first_placements, width_cm, page_cm),
                                          first_used)]
                return result
            rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm)) for i in tail_items]
            packed_tail = _pack_roll_fast(rects, W, L, gap)
            if packed_tail.unplaced:
                continue
            first_used = max(p.bottom_cm for p in first_placements)
            p1 = RollLayout(first.index, width_cm, page_cm, first_placements,
                            _free_regions_cm(first_placements, width_cm, page_cm), first_used)
            tail_placements = [Placement(p.item, units_to_cm(p.x), units_to_cm(p.y),
                                         units_to_cm(p.w), units_to_cm(p.h), p.rotated)
                               for p in packed_tail.placements]
            p2 = RollLayout(tail.index, width_cm, page_cm, tail_placements,
                            _free_regions_cm(tail_placements, width_cm, page_cm),
                            units_to_cm(packed_tail.used_height))
            key = _fixed_page_key([p1, p2], page_cm)
            if key < (best[0] if best else baseline):
                best = (key, p1, p2)
        if time.monotonic() >= deadline:
            break
    if best:
        result[-2:] = [best[1], best[2]]
    return result


def _optimize_page_exchanges(pages, width_cm, page_cm, gap_cm, budget_sec):
    """在「倒数第二页 + 末页」之间换图，按真实物料取更省的一组。

    多页导出时中间页都按整页长计料，只有末页的实际用布决定物料，因此只有
    最后一对页面之间换图能省料；旧实现按两页 used 相加比较，会把预算耗在
    不改变物料的中间页换图上。这里只搜最后一对，并直接以
    「页长 + 末页用布」严格变短作为接受条件。
    """
    from .packer import _pack_roll_fast
    if len(pages) < 2 or budget_sec <= 0:
        return pages
    deadline = time.monotonic() + budget_sec
    W, L, gap = map(cm_to_units, (width_cm, page_cm, gap_cm))
    result = list(pages)

    def pack(items):
        rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm)) for i in items]
        return _pack_roll_fast(rects, W, L, gap)

    def convert(packed, index):
        placements = [Placement(p.item, units_to_cm(p.x), units_to_cm(p.y),
                                units_to_cm(p.w), units_to_cm(p.h), p.rotated)
                      for p in packed.placements]
        return RollLayout(index, width_cm, page_cm, placements,
                          _free_regions_cm(placements, width_cm, page_cm),
                          units_to_cm(packed.used_height))

    first, tail = result[-2], result[-1]
    a = [p.item for p in first.placements]
    b = [p.item for p in tail.placements]
    # 末页剩余图的打包结果决定真实物料；首屏无论排多满都按页长计料。
    baseline = page_cm + tail.used_length_cm
    best = None
    # 只挑最长的几张尾页图做换入候选：它们进入首屏最能压低末页高度。
    incoming_items = sorted(b, key=lambda i: max(i.actual_w_cm, i.actual_h_cm),
                            reverse=True)[:4]
    for incoming in incoming_items:
        if time.monotonic() >= deadline:
            break
        rest = [i for i in b if i is not incoming]
        incoming_area = incoming.area_cm2
        # 面积接近的换出组合更可能让首屏继续装得下，只取最接近的若干组。
        groups = [(x,) for x in a]
        groups += list(combinations(a, 2))
        groups.sort(key=lambda g: abs(sum(x.area_cm2 for x in g) - incoming_area))
        for group in groups[:48]:
            if time.monotonic() >= deadline:
                break
            next_tail = pack(rest + list(group))
            if next_tail.unplaced:
                continue
            new_material = page_cm + units_to_cm(next_tail.used_height)
            current_best = baseline if best is None else best[0]
            if new_material >= current_best - 0.001:
                continue
            next_first = [x for x in a if all(x is not y for y in group)] + [incoming]
            if sum(x.area_cm2 for x in next_first) > width_cm * page_cm + 1e-6:
                continue
            packed_first = pack(next_first)
            if packed_first.unplaced:
                continue
            best = (new_material, packed_first, next_tail)
    if best is not None:
        result[-2] = convert(best[1], first.index)
        result[-1] = convert(best[2], tail.index)
    return result


def _polish_starts(starts, page_cm, polish, deadline):
    """Compare complete layouts after refinement, retaining the original incumbent."""
    def inventory(layout):
        return sorted((p.item.index, *sorted((cm_to_units(p.w_cm), cm_to_units(p.h_cm))))
                      for page in layout for p in page.placements)

    best = starts[0]
    expected = inventory(best)
    seen = set()
    for seed in starts:
        if deadline is not None and time.monotonic() >= deadline:
            break
        signature = tuple(tuple(sorted((p.item.index, p.x_cm, p.y_cm, p.w_cm, p.h_cm)
                                       for p in page.placements)) for page in seed)
        if signature in seen:
            continue
        seen.add(signature)
        candidate = polish(seed)
        if inventory(candidate) != expected:
            continue
        if _fixed_page_key(candidate, page_cm) < _fixed_page_key(best, page_cm):
            best = candidate
    return best


def _dynamic_pages(packed_seed, width_cm, page_cm):
    dynamic_pages = []
    for page_index, packed_page in enumerate(packed_seed, 1):
        placements = [Placement(
            item=p.item, x_cm=units_to_cm(p.x), y_cm=units_to_cm(p.y),
            w_cm=units_to_cm(p.w), h_cm=units_to_cm(p.h), rotated=p.rotated)
            for p in packed_page.placements]
        dynamic_pages.append(RollLayout(
            index=page_index, width_cm=width_cm, max_length_cm=page_cm,
            placements=placements,
            free_rects_cm=_free_regions_cm(placements, width_cm, page_cm),
            used_length_cm=units_to_cm(packed_page.used_height)))
    return dynamic_pages


def _strip_pass(pages, width_cm, page_cm, gap_cm, steps, budget_sec, stop_at):
    from .strip_search import improve, refine_cut, reverse_refine
    pages = improve(pages, width_cm, page_cm, gap_cm, steps, stop_at)
    if len(pages) > 1 and budget_sec >= 10:
        pages = refine_cut(pages, width_cm, page_cm, gap_cm, steps * 4 // 5, stop_at)
        if budget_sec >= 20:
            pages = reverse_refine(pages, width_cm, page_cm, gap_cm,
                                   steps * 2 // 5, stop_at)
    return pages


def _prepare_dynamic(queues, items, width, length, gap):
    """与逐页搜索并行，只预做固定步数的部分，限时列交换留给原进程。"""
    rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
             for i in items]
    dims = (cm_to_units(width), cm_to_units(length), cm_to_units(gap))
    starts = _dynamic_starts(rects, *dims, 20, None)
    refined = []
    for seed in starts:
        pages = _dynamic_pages(seed, width, length)
        steps = _strip_steps(len(items), 20)
        refined.append(_strip_pass(pages, width, length, gap,
                                   min(steps, 20000) if len(pages) == 1 else steps, 20, None))
    for channel in queues:
        channel.put((dims, starts, refined))


def _receive_preparation(channel, rects, dims, budget, cache):
    from queue import Empty
    try:
        source_dims, seeds, refined = channel.get_nowait()
    except (Empty, EOFError, OSError, ValueError):
        return None
    by_index = {r.item.index: r.item for r in rects}
    if (source_dims != dims or _dynamic_trials(len(rects), budget) != _dynamic_trials(len(rects), 20)
            or len(by_index) != len(rects) or not seeds
            or len(seeds) != len(refined)):
        return None
    # 进程间传递会复制图稿对象。核对全部属性，再换回当前图序的原对象。
    for group in (seeds, refined):
        for layout in group:
            placements = [p for page in layout for p in page.placements]
            if (len(placements) != len(by_index)
                    or {p.item.index for p in placements} != by_index.keys()
                    or any(by_index[p.item.index] != p.item for p in placements)):
                return None
            for p in placements:
                p.item = by_index[p.item.index]
    cache[_dynamic_key(rects, *dims, budget)] = seeds
    return refined


def _strip_steps(count, budget):
    return min(100000, int(600000 * min(budget, 20) / max(1, count)))


def _dynamic_key(rects, width, length, gap, budget):
    return (width, length, gap, _dynamic_trials(len(rects), budget),
            frozenset((id(r.item), r.item.index, r.w, r.h) for r in rects))


def _dynamic_starts(rects, width, length, gap, budget, cache):
    # 动态打分以方向和图稿编号打破平局，随机种子只取决于试验序号。
    # 编号唯一时，打乱输入不会改变落位。只缓存同一进程本次搜索的只读种子。
    key = None
    if cache is not None and budget > 0 and len({r.item.index for r in rects}) == len(rects):
        key = _dynamic_key(rects, width, length, gap, budget)
        if key in cache:
            return cache[key]
    alternatives = []
    best = _pack_dynamic_pages(rects, width, length, gap, budget, alternatives)
    starts = ([best] if best else []) + alternatives
    if key is not None:
        cache[key] = starts
    return starts


def build_fixed_pages(scan, width_cm, page_cm, gap_cm, progress=None, budget_sec=3.0,
                      single_roll=False, cpsat_cutting=False,
                      strict_budget=False, dynamic_cache=None, preparation=None):
    """逐页排满并继续处理剩余图稿，页长作为每页容量。

    cpsat_cutting：为每一页额外尝试 CP-SAT 切割树候选（独立预算）。
    整轮候选总预算封顶 _CPSAT_PAGE_POOL 秒，避免页数多时耗时过度增长；
    候选只在结果更优时替换，因此开启不会比关闭更差。
    strict_budget：自动搜索扰动轮使用。内部各次 build_layout 都按本轮
    deadline 硬收口，避免 15/20 秒的轮次因独立预算池实际跑到 85~110 秒。
    """
    from dataclasses import replace
    from .packer import build_layout
    if not math.isfinite(page_cm) or page_cm <= 0 or width_cm <= 0:
        raise ValueError('卷宽和页长必须大于零。')
    started = time.monotonic()
    excluded = [i for i in scan.items if i.excluded]
    pending = [i for i in scan.items if not i.excluded]
    oversized = [i for i in pending if not i.fits_sheet(width_cm, page_cm)]
    oversized_ids = {id(i) for i in oversized}
    pending = [i for i in pending if id(i) not in oversized_ids]
    estimated_pages = max(1, math.ceil(sum(i.area_cm2 for i in pending) / (width_cm * page_cm)))
    # Share a single budget across all pages, reserving time for global search.
    page_pool = max(0.0, budget_sec) * 0.35
    # 面积下界可能低估实际页数：留出一页的预算，避免尾页仅获得 0.001 秒。
    per_page_budget = page_pool / (estimated_pages + 1)
    allocated = 0.0
    deadline = started + budget_sec if budget_sec > 0 else None
    # 切割树候选的整轮独立预算池：每页最多 10 秒，整轮合计不超过上限。
    # 小预算档按外层预算缩放（8s→1.2s）；自动搜索档（≥130s）仍是 20s，
    # 与原来一致，不改变大预算的结果。
    cpsat_pool = (min(_CPSAT_PAGE_POOL, max(0.0, budget_sec) * 0.15)
                  if cpsat_cutting and budget_sec > 0 else
                  (_CPSAT_PAGE_POOL if cpsat_cutting else 0.0))

    def remaining():
        # 归档模式：剩余预算按名义值（总预算减已分配页预算），不扣真实耗时，
        # 保证逐页预算只由配置决定，同一输入每次得到同样的页划分。
        if deadline is None:
            return 0.0
        if ENABLE_DETERMINISTIC:
            return max(0.0, budget_sec - allocated)
        return max(0.0, deadline - time.monotonic())
    pages = []
    global_pages = None
    # 多页「先全局排再切页」候选：默认启用（不再要求勾选切割树），
    # 先把整批图稿按一条长卷整体排，再按页长切成页；逐页流程照常执行，
    # 最后按真实物料取更短者，保证不会比逐页结果差。
    if len(pending) > 1:
        from .packer import _PackResult, _Packed, _fast_used
        area_all = sum(i.area_cm2 for i in pending)
        n_est = max(1, math.ceil(area_all / (width_cm * page_cm)))
        # 面积下界（按 5% 余量）只说明「理论上一页可能装下」；贪心实际排不下时
        # 逐页流程仍会落成两页，且容易把长条图挤到尾页造成整页物料浪费。
        # 这里再做一次 0.1s 级快速试排核验：装不进当前页长同样启用全局路径。
        need_h = area_all / max(1e-9, width_cm) / 0.95
        fast_fits = _fast_used(
            [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
             for i in pending],
            cm_to_units(width_cm), cm_to_units(page_cm), cm_to_units(gap_cm)) is not None
        need_global = need_h > page_cm or not fast_fits
        # 默认启用时只取一小段预算（10%，上限 4s），把大部分时间留给逐页深度
        # 排布；手动勾选切割树时沿用原来的 55% 深挖预算。
        if need_global and (cpsat_cutting or budget_sec >= 25):
            mult = min(n_est + 1, 8)
            L_global = page_cm * mult
            # 全局切页候选内部会触发多次 build_layout（各自又含基线与 CP-SAT
            # 候选），小预算档若给它接近整轮预算，逐页阶段就没时间了。
            # 手动勾选切割树时沿用原来测试过的 55%；默认启用时只取 10%（上限
            # 4s），把大部分时间留给逐页深度排布。
            if cpsat_cutting:
                global_budget = (min(budget_sec * 0.55, max(1.0, budget_sec * 0.8))
                                 if budget_sec > 0 else 60.0)
            else:
                global_budget = min(4.0, budget_sec * 0.10) if budget_sec > 0 else 3.0
            if progress:
                progress('正在整体排版后切页（全局卷长 %.0f mm）…' % (L_global * 10))
            gl = build_layout(replace(scan, items=pending), width_cm, L_global, gap_cm,
                              budget_sec=global_budget, single_roll=True,
                              cpsat_cutting=cpsat_cutting, progress=progress,
                              use_patterns=False, deep_lns=False,
                              strict_budget=strict_budget)
            placed = [p for r in gl.rolls for p in r.placements]
            if len(placed) == len(pending) and not gl.unplaced:
                packed_global = _PackResult(
                    [_Packed(p.item, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                             cm_to_units(p.w_cm), cm_to_units(p.h_cm), p.rotated)
                     for p in placed], [], [], cm_to_units(gl.total_used_length_cm))
                gp = _global_packed_pages(packed_global, width_cm, page_cm, gap_cm,
                                          balanced=False)
                if gp is not None and len(gp) <= mult:
                    global_pages = gp
                    if progress:
                        progress('全局排版切页候选：%d 页，物料 %.0f mm' % (
                            len(gp), _material_cost_cm(gp, page_cm) * 10))
    trials = 0
    while pending:
        if progress:
            progress('正在排第 %d 页，剩余 %d 张' % (len(pages) + 1, len(pending)))
        page_budget = 0.0
        if deadline is not None:
            # 再为可能继续出现的页面保留一半剩余时间，而非一次耗尽。
            page_budget = max(0.001, min(per_page_budget,
                                        max(0.0, page_pool - allocated) / 2,
                                        remaining()))
            if estimated_pages <= 1:
                # 整批只需一页（如 32 张只占 9 米）：多页模式的「35% 再平分」
                # 会让这一页只拿到约 17.5% 预算，用布明显变松。这里给几乎全部
                # 剩余时间（1 页没有后续页需要预留）。
                page_budget = max(page_budget, remaining() * 0.95)
            allocated += page_budget
        page_cpsat = min(10.0, max(0.0, cpsat_pool))
        cpsat_pool -= page_cpsat
        current = build_layout(replace(scan, items=pending), width_cm, page_cm, gap_cm,
                               budget_sec=page_budget, single_roll=True,
                               cpsat_cutting=page_cpsat > 0,
                               cpsat_budget=page_cpsat,
                               use_patterns=False, deep_lns=False,
                               strict_budget=strict_budget)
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
        if not _could_fit_single_page(combined_items, width_cm, page_cm, gap_cm):
            break
        if deadline is not None and remaining() <= 0.05:
            break
        combined_scan = replace(scan, items=combined_items)
        merge_cpsat = min(10.0, max(0.0, cpsat_pool))
        cpsat_pool -= merge_cpsat
        combined_layout = build_layout(combined_scan, width_cm, page_cm, gap_cm,
                                       budget_sec=min(per_page_budget, remaining()) if deadline else 0.0,
                                       single_roll=True,
                                       cpsat_cutting=merge_cpsat > 0,
                                       cpsat_budget=merge_cpsat,
                                       use_patterns=False, deep_lns=False,
                                       strict_budget=strict_budget)
        if combined_layout.rolls and combined_layout.rolls[0].placements:
            new_page = combined_layout.rolls[0]
            if len(new_page.placements) == len(combined_items):
                pages[-2] = replace(new_page, index=prev.index)
                pages.pop()
                break
    if global_pages is not None and (
            not pages or len(global_pages) < len(pages) or
            (len(global_pages) == len(pages) and
             _material_cost_cm(global_pages, page_cm) <
             _material_cost_cm(pages, page_cm) - 0.001)):
        if progress:
            progress('采用全局排版切页方案：%d 页' % len(global_pages))
        pages = global_pages

    if len(pages) > 1 and not pending and budget_sec >= 15 and remaining() > 0.5:
        if progress:
            progress('正在尝试将尾页图稿插入前页并重排邻近图稿…')
        pages = _insert_tail_neighborhood(pages, width_cm, page_cm, gap_cm,
                                          min(6.0, budget_sec * 0.12, remaining() * 0.25))
    if len(pages) > 1 and not pending and budget_sec >= 20 and remaining() > 0.05:
        from .packer import _improve_cpsat_divide_from_rects, _pack_roll, _refine_adjacent_bands
        if progress:
            progress('正在整体组合图稿并比较分页方案…')
        candidates = [i for i in scan.items if not i.excluded and id(i) not in oversized_ids]
        rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
                 for i in candidates]
        W, L, G = map(cm_to_units, (width_cm, page_cm * len(pages), gap_cm))
        global_budget = min(60.0, budget_sec * 0.62, remaining() * 0.95)
        global_started = time.monotonic()

        best_refine = None

        def consider_global(packed, label, can_refine=False):
            nonlocal best_refine
            nonlocal pages
            global_pages = _global_packed_pages(packed, width_cm, page_cm, gap_cm)
            if global_pages is not None and progress:
                progress('%s：%s，物料 %.0f mm' %
                         (label, ' / '.join('%.1f%%' % (r.utilization_used * 100)
                                            for r in global_pages),
                          _material_cost_cm(global_pages, page_cm) * 10))
            if (can_refine and global_pages is not None and len(global_pages) <= len(pages)
                    and sorted(p.item.index for r in global_pages for p in r.placements)
                    == sorted(i.index for i in candidates)):
                candidate_key = _fixed_page_key(global_pages, page_cm)
                if best_refine is None or candidate_key < best_refine[0]:
                    best_refine = (candidate_key, packed)
            if (global_pages is not None and len(global_pages) <= len(pages)
                    and sorted(p.item.index for r in global_pages for p in r.placements)
                    == sorted(i.index for i in candidates)
                    and _fixed_page_key(global_pages, page_cm) < _fixed_page_key(pages, page_cm)):
                pages = global_pages

        fast_budget = min(4.0, global_budget * 0.1)
        consider_global(_pack_roll(rects, W, L, G, 1, 0, 1.0,
                                   deadline=time.time() + fast_budget), '整体试排')
        divide_budget = min(remaining(), max(0.0, global_budget - (time.monotonic() - global_started)))
        if divide_budget > 0.05:
            position = {id(p.item): (i, p.y_cm, p.x_cm)
                        for i, page in enumerate(pages) for p in page.placements}
            layout_order = sorted(rects, key=lambda r: position.get(id(r.item), (len(pages), 0, 0)))
            alternatives = [layout_order, rects] if divide_budget >= 18.0 else [layout_order]
            divide_deadline = time.monotonic() + divide_budget
            refine_reserve = min(20.0, divide_budget * 0.35) if divide_budget >= 12 else 0.0
            generation_deadline = divide_deadline - refine_reserve
            for i, alternative in enumerate(alternatives):
                slice_budget = min(remaining(), max(0.0, generation_deadline - time.monotonic()))
                slice_budget /= len(alternatives) - i
                if slice_budget <= 0.05:
                    break
                consider_global(_improve_cpsat_divide_from_rects(alternative, W, L, G, slice_budget),
                                '分组试排 %d' % (i + 1), can_refine=True)
            refine_budget = min(remaining(), max(0.0, divide_deadline - time.monotonic()))
            if best_refine is not None and refine_budget > 0.2:
                consider_global(_refine_adjacent_bands(best_refine[1], W, L, G, refine_budget),
                                '跨组压实')
    if len(pages) > 1 and not pending and budget_sec > 0 and remaining() > 0.05:
        if progress:
            progress('正在比较跨页换图方案…')
        pages = _optimize_page_exchanges(pages, width_cm, page_cm, gap_cm,
                                         min(15.0, budget_sec * 0.2, remaining()))
    if len(pages) > 1 and not pending and budget_sec >= 10:
        # 最终收尾：把尾页图稿塞进前页已有的纯空隙（零冲突），放在所有候选
        # 生成之后，避免提前改页面数而屏蔽全局/跨页候选。
        pages = _stuff_tail_into_holes(pages, width_cm, page_cm, gap_cm)
        # 再把尾页图放进非末页「用布末端到页长」的空带：这段空带本来就随整页
        # 落盘，已被消耗；填上不增加物料，只缩短尾页。
        before = pages[-1].used_length_cm
        pages = _fill_band_from_tail(pages, width_cm, page_cm, gap_cm)
        if progress and pages and pages[-1].used_length_cm < before - 0.001:
            progress('页尾空带回填：末页 %.1fcm → %.1fcm' % (
                before, pages[-1].used_length_cm))

    # 独立候选放在原有优化之后，不挤占任何既有阶段的时间预算。
    # 多页直接优化真实物料；单页只试少量确定性构造，避免无效随机搜索开销。
    dynamic_items = [i for i in scan.items
                     if not i.excluded and id(i) not in oversized_ids]
    multi = not single_roll and budget_sec >= 10
    starts = [pages] if multi and pages and not pending else []
    prepolished = {}
    prepared = None
    if dynamic_items:
        dynamic_rects = [_ItemRect(i, cm_to_units(i.actual_w_cm),
                                   cm_to_units(i.actual_h_cm)) for i in dynamic_items]
        dynamic_budget = budget_sec if len(pages) > 1 or pending else 0.0
        dims = (cm_to_units(width_cm), cm_to_units(page_cm), max(0, cm_to_units(gap_cm)))
        if (multi and preparation is not None and not strict_budget
                and dynamic_budget >= 20 and dynamic_cache is not None):
            prepared = _receive_preparation(preparation, dynamic_rects, dims, dynamic_budget,
                                            dynamic_cache)
        if multi:
            packed_starts = _dynamic_starts(dynamic_rects, *dims, dynamic_budget, dynamic_cache)
        else:
            best = _pack_dynamic_pages(dynamic_rects, *dims, dynamic_budget, None)
            packed_starts = [best] if best else []
        for seed_index, packed_seed in enumerate(packed_starts):
            dynamic_pages = _dynamic_pages(packed_seed, width_cm, page_cm)
            if prepared:
                prepolished[id(dynamic_pages)] = prepared[seed_index]
            if multi:
                starts.append(dynamic_pages)
            if (pending or not pages or _material_cost_cm(dynamic_pages, page_cm) <
                    _material_cost_cm(pages, page_cm) - 0.001):
                if progress:
                    progress('采用动态联合排布：%d 页，物料 %.0f mm' % (
                        len(dynamic_pages), _material_cost_cm(dynamic_pages, page_cm) * 10))
                pages = dynamic_pages
                pending = []
    if not single_roll and pages and not pending and budget_sec >= 2:
        from .strip_search import refine_columns
        # Cap the work for large orders. Reuse only this run's automatic layout.
        base_steps = _strip_steps(len(dynamic_items), budget_sec)
        stop_at = deadline if strict_budget and not ENABLE_DETERMINISTIC else None

        def polish(pages):
            steps = min(base_steps, 20000) if len(pages) == 1 else base_steps
            if progress:
                progress("正在联合调整图稿顺序、旋转与落位…")
            if id(pages) in prepolished:
                pages = prepolished[id(pages)]
            else:
                pages = _strip_pass(pages, width_cm, page_cm, gap_cm, steps, budget_sec, stop_at)
            if budget_sec >= 10:
                if progress:
                    progress("正在匹配列间空隙并交换图稿…")
                column_stop = time.monotonic() + min(8.0, budget_sec * .4)
                if stop_at is not None:
                    column_stop = min(column_stop, stop_at)
                pages = refine_columns(pages, width_cm, page_cm, gap_cm,
                                       None if ENABLE_DETERMINISTIC else column_stop)
            return pages

        pages = _polish_starts([pages] + starts, page_cm, polish, stop_at)
    source_note = ""
    if not single_roll and pages:
        # P1 列骨架模式：只复用 x/页骨架，y 用 CP-SAT 重解。
        # 尺寸完全匹配才套用；失败或无提升时保持原结果。
        try:
            from .skeleton_patterns import best_pattern_match
            from . import skeleton_stats
            pattern_budget = min(5.0, max(1.0, budget_sec * 0.2)) if budget_sec > 0 else 0.0
            match = best_pattern_match(scan, width_cm, page_cm, gap_cm, pattern_budget)
            if match is not None:
                batch = getattr(getattr(scan, "folder", None), "name", "未知批次")
                try:
                    skeleton_stats.record_attempt(
                        match["name"], batch, match["utilization"],
                        match["added"], match["removed"])
                except Exception:
                    pass
                pattern_pages = match["pages"]
                if (_material_cost_cm(pattern_pages, page_cm) <
                        _material_cost_cm(pages, page_cm) - 0.001):
                    pages = pattern_pages
                    pending = []
                    source_note = "列骨架模式（%s）" % (match.get("name") or "自动模式")
                    try:
                        skeleton_stats.record_adoption(
                            match["name"], batch, match["utilization"],
                            match["added"], match["removed"])
                    except Exception:
                        pass
                    if progress:
                        progress('采用列骨架模式：%d 页' % len(pages))
        except Exception:
            pass
    if not single_roll and pages:
        # 列骨架模板：人工/已验证的多页布局按图稿尺寸签名复用。
        # 只接受物料严格更省的方案，模板校验失败时保持原结果。
        try:
            from .layout_templates import best_template_pages
            tpl_pages = best_template_pages(scan, width_cm, page_cm, gap_cm)
            if tpl_pages is not None and (
                    _material_cost_cm(tpl_pages, page_cm) <
                    _material_cost_cm(pages, page_cm) - 0.001):
                pages = tpl_pages
                pending = []
                source_note = "列骨架模板"
                if progress:
                    progress('采用列骨架模板：%d 页' % len(pages))
        except Exception:
            pass
    # 末页专项重排：多页模式下中间页按整页长计料，只有末页的实际用布决定真实
    # 耗料，因此末页最值得投入预算。逐页流程里末页只分到很少的预算（约 15 秒，
    # 低于 CP-SAT 的 20 秒门槛），20 张左右的末页往往没被充分优化——实测同一批
    # 末页单独重排 30 秒可从 1146.18cm 压到 1123.01cm。这里给末页一个独立预算，
    # 只接受「全部排入且用布严格更短」的结果，绝不会让物料变差。
    if len(pages) > 1 and not pending and pages[-1].placements:
        tail = pages[-1]
        tail_items = [p.item for p in tail.placements]
        if 2 <= len(tail_items) <= 60:
            tail_cap = min(30.0, max(0.0, budget_sec) * 0.22)
            if strict_budget:
                tail_budget = min(tail_cap, remaining())
            else:
                tail_budget = tail_cap
            if tail_budget >= 1.0:
                if progress:
                    progress('正在单独重排末页 %d 张（末页决定真实耗料）…' % len(tail_items))
                try:
                    tail_scan = replace(scan, items=tail_items)
                    tail_layout = build_layout(tail_scan, width_cm, page_cm, gap_cm,
                                               budget_sec=tail_budget, single_roll=True,
                                               use_patterns=False, deep_lns=False,
                                               strict_budget=strict_budget)
                    if (tail_layout.rolls and not tail_layout.unplaced
                            and len(tail_layout.rolls[0].placements) == len(tail_items)
                            and tail_layout.rolls[0].used_length_cm < tail.used_length_cm - 0.001):
                        if progress:
                            progress('末页重排: %.1fcm → %.1fcm' % (
                                tail.used_length_cm, tail_layout.rolls[0].used_length_cm))
                        pages[-1] = replace(tail_layout.rolls[0], index=tail.index)
                except Exception:
                    pass  # 末页重排异常不影响已有多页结果
                polish_budget = min(15.0, tail_budget)
                if strict_budget:
                    polish_budget = min(polish_budget, remaining())
                if polish_budget >= 0.5:
                    try:
                        pages[-1] = _polish_tail_page(pages[-1], width_cm, page_cm,
                                                      gap_cm, polish_budget)
                    except Exception:
                        pass  # 保留此前已验证的结果
    if multi and pages and not pending and not source_note:
        from .strip_search import refine_blocks
        if progress:
            progress("正在重组相邻图稿并回填末页…")
        pages = refine_blocks(pages, width_cm, page_cm, gap_cm,
                              deadline if strict_budget and not ENABLE_DETERMINISTIC else None,
                              rounds=4 if budget_sec >= 20 else 1)
        # wide 轮只在预算富余时执行：strict_budget 下若剩余时间不足以支撑
        # 至少一轮 wide 重组（约 5 秒），跳过以守住本轮 deadline；非 strict 的
        # 深挖首轮（deadline 为 None）不受此限制。wide 轮只接受严格更短的结果，
        # 跳过它不会让结果变差，只是放弃可能的额外收益。
        use_deadline = strict_budget and not ENABLE_DETERMINISTIC and deadline is not None
        wide_ok = (not use_deadline) or (deadline - time.monotonic() >= 5.0)
        if budget_sec >= 20 and len(dynamic_items) >= 6 and wide_ok:
            if progress:
                progress("正在扩大重排范围并比较实际用布…")
            pages = refine_blocks(pages, width_cm, page_cm, gap_cm,
                                  deadline if strict_budget and not ENABLE_DETERMINISTIC else None,
                                  rounds=2, wide=True)
    if pages:
        pages[-1] = replace(pages[-1], max_length_cm=pages[-1].used_length_cm)
    unplaced = [i for i in scan.items if not i.excluded and (id(i) in oversized_ids or i in pending)]
    warnings = ['图稿超出页面尺寸，无法排入：%s（%.0f×%.0f mm，卷宽 %.0f mm、页长 %.0f mm）'
                % (i.filename, i.actual_w_cm * 10, i.actual_h_cm * 10,
                   width_cm * 10, page_cm * 10) for i in oversized]
    warnings += ['未能排入任何页面：%s' % i.filename for i in pending]
    return LayoutResult(folder=scan.folder, items=scan.items, rolls=pages, unplaced=unplaced,
                        excluded=excluded, suggestions=[], expected_count=scan.expected_count,
                        warnings=warnings, roll_width_cm=width_cm, roll_length_cm=page_cm,
                        gap_cm=gap_cm, elapsed_sec=time.monotonic()-started,
                        search_trials=trials, page_mode=True,
                        pattern_source=source_note)
