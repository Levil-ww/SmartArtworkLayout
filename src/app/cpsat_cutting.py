# -*- coding: utf-8 -*-
"""CP-SAT 切割树候选（可选）——分层带 + 带内精确列分配。

结构：
- 卷宽切成若干列（列宽取自图稿短边，允许少量贴合余量），列内竖堆；
- 每段（band）用 CP-SAT 精确决定"哪张图进哪一列"，最大化装入面积；
- 段高取固定目标高度（不短于当前最长图），短图可在列内叠加；
- 多起点随机重启取最优，再做重力压实与尾部 CP-SAT 重排。

仅作为 `build_layout` 的可选候选参与选优，默认不启用；
ortools 缺失时返回 None，不影响主流程。
"""
from __future__ import annotations

import random
import time
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .packer import (
    _compact,
    _ItemRect,
    _Packed,
    _PackResult,
    _layout_is_valid,
)

# 入列允许的最大宽度余量（0.01cm）：列宽不得比图稿短边宽出该值
LANE_SLACK = 1200
# 带内 CP-SAT 的候选段高（0.01cm）
_H_TARGETS = (20000, 26000, 32000, 38000)
# 每段候选列宽组合数
_COMBO_RANK = 8
# 每段最多试算的带高数量（动态候选 + 随机采样）
_H_TRIES = 2
# 动态带高候选上限，避免枚举过多
_MAX_H_CANDIDATES = 12


def _lane_combos(rects: Sequence[_ItemRect], W: int, gap: int,
                 max_cols: int = 5, limit: int = 400) -> List[Tuple[int, ...]]:
    """枚举列宽组合（宽度和 + 间距 <= 卷宽）。

    列宽来源：各图稿短边；近满幅宽图（短边超过卷宽一半）额外用其长边做列宽。
    """
    dims: Set[int] = set()
    for r in rects:
        s, lo = (r.w, r.h) if r.w <= r.h else (r.h, r.w)
        if 0 < s <= W:
            dims.add(s)
        if s * 2 >= W and lo <= W:
            dims.add(lo)
    dims_sorted = sorted(dims)

    found: List[Tuple[int, Tuple[int, ...]]] = []

    def dfs(start: int, cur: Tuple[int, ...], total: int) -> None:
        if len(found) > 20000:      # 组合爆炸保护
            return
        k = len(cur)
        if k >= 1:
            used = total + gap * (k - 1)
            if used <= W:
                found.append((used, cur))
        if k >= max_cols:
            return
        for i in range(start, len(dims_sorted)):
            d = dims_sorted[i]
            if total + d + gap * k > W:
                break
            dfs(i, cur + (d,), total + d)

    dfs(0, (), 0)
    found.sort(key=lambda t: (-t[0], len(t[1])))
    out: List[Tuple[int, ...]] = []
    seen: Set[Tuple[int, ...]] = set()
    for _, combo in found:
        if combo in seen:
            continue
        seen.add(combo)
        out.append(combo)
        if len(out) >= limit:
            break
    return out


def _lane_options(item: _ItemRect, lw: int) -> List[Tuple[int, int, bool]]:
    """图稿放进宽度 lw 的列的合法朝向：(占位宽, 占位高, 是否旋转)。"""
    s, lo = (item.w, item.h) if item.w <= item.h else (item.h, item.w)
    opts: List[Tuple[int, int, bool]] = []
    if s <= lw <= s + LANE_SLACK:
        opts.append((s, lo, item.w != s))
    if s < lo and lo <= lw <= lo + LANE_SLACK:
        opts.append((lo, s, item.w == s))
    return opts


def _stats_h(rem: Sequence[_ItemRect]) -> List[Tuple[int, int]]:
    """按短边聚合剩余图稿的可堆高度（长边之和）。"""
    agg: Dict[int, int] = {}
    for r in rem:
        s = min(r.w, r.h)
        agg[s] = agg.get(s, 0) + max(r.w, r.h)
    return sorted(agg.items())


def _combo_fit(combo: Sequence[int], stats_h: List[Tuple[int, int]], H: int) -> float:
    """列宽组合适配度：按真实入列规则统计各列可堆高度 / 段高，取最差列。

    同一短边可能同时适配多列，优先放进当前负载更低的列，避免所有图都挤到
    最窄列、而宽列空着，导致整段高度被单一列拖长。
    """
    lanes = sorted(combo)
    loads = [0] * len(lanes)
    for short, hs in stats_h:
        feasible = [k for k, lw in enumerate(lanes) if short <= lw <= short + LANE_SLACK]
        if feasible:
            k = min(feasible, key=lambda i: (loads[i], lanes[i]))
            loads[k] += hs
    worst = 1.0
    for load in loads:
        ratio = min(1.0, load / float(max(1, H)))
        if ratio < worst:
            worst = ratio
    return worst


def _band_heights(rects: Sequence[_ItemRect], W: int, gap: int, L: int) -> List[int]:
    """根据剩余图稿生成动态带高候选。

    固定 200/260/320/380cm 的粗粒度带高经常偏离真实图高：过高会让短图在列内
    叠不满，过低会把高图推到下一段。这里综合面积下界、长边分位与短边叠加，
    生成贴合当前剩余图稿的候选；最后一个值始终不小于最长单图。
    """
    if not rects or L <= 0:
        return []
    longs = sorted(max(r.w, r.h) for r in rects)
    shorts = sorted(min(r.w, r.h) for r in rects)
    area = sum(r.w * r.h for r in rects)
    maxlong = longs[-1]
    cands = set()
    # 面积下界：按 1/2/3/4/6 段估算带高
    for k in (1, 2, 3, 4, 6):
        cands.add(int(area / float(max(1, W * k))))
    # 长边分位，覆盖真实图高分布
    for q in (0.25, 0.5, 0.75, 1.0):
        cands.add(longs[min(len(longs) - 1, int(round(q * (len(longs) - 1))))])
    # 短边叠加：模拟同宽图在列内连续堆叠后的高度
    acc = 0
    for s in shorts[:12]:
        acc += s + gap
        cands.add(acc)
    cands.update(_H_TARGETS)

    out: List[int] = []
    for h in sorted(cands):
        h = min(L, max(maxlong, h))
        if h <= 0:
            continue
        if not out or h - out[-1] > max(200, gap * 4):
            out.append(h)
    if len(out) > _MAX_H_CANDIDATES:
        idx = sorted({int(round(i * (len(out) - 1) / float(_MAX_H_CANDIDATES - 1)))
                      for i in range(_MAX_H_CANDIDATES)})
        out = [out[i] for i in idx]
    return out


def _solve_band_cpsat(items: Sequence[_ItemRect], lanes: Sequence[int], H: int,
                      gap: int, time_limit: float, must_idx: int):
    """带内精确分配：每列总高 <= H，最大化装入面积；must_idx 必须放下。"""
    from ortools.sat.python import cp_model

    model = cp_model.CpModel()
    n = len(items)
    m = len(lanes)
    var: Dict[Tuple[int, int, int, int], object] = {}
    for i, it in enumerate(items):
        for l, lw in enumerate(lanes):
            for w, h, _rot in _lane_options(it, lw):
                var[(i, l, w, h)] = model.NewBoolVar("x_%d_%d_%d" % (i, l, w))

    for i in range(n):
        vs = [v for (ii, _l, _w, _h), v in var.items() if ii == i]
        if vs:
            if i == must_idx:
                model.Add(sum(vs) == 1)
            else:
                model.Add(sum(vs) <= 1)

    for l in range(m):
        terms = [(h + gap) * v for (i, ll, _w, h), v in var.items() if ll == l]
        if terms:
            model.Add(sum(terms) - gap <= H)

    model.Maximize(sum(items[i].w * items[i].h * v
                       for (i, _l, _w, _h), v in var.items()))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(0.05, time_limit)
    solver.parameters.num_search_workers = 1
    st = solver.Solve(model)
    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None
    out = []
    for (i, l, w, h), v in var.items():
        if solver.Value(v):
            out.append((i, l, w, h, items[i].w != w))
    return out


def _band_from_assign(items: Sequence[_ItemRect], lanes: Sequence[int],
                      assign, y: int, gap: int):
    """把带内分配结果转成落位，按列竖堆。"""
    per_lane: List[List[tuple]] = [[] for _ in lanes]
    for i, l, w, h, rot in assign:
        per_lane[l].append((items[i], w, h, rot))
    lane_x: List[int] = []
    x = 0
    for lw in lanes:
        lane_x.append(x)
        x += lw + gap
    placements: List[tuple] = []
    heights: List[int] = []
    for li, group in enumerate(per_lane):
        group.sort(key=lambda t: -t[2])
        cy = 0
        for r, w, h, rot in group:
            placements.append((r, lane_x[li], y + cy, w, h, rot))
            cy += h + gap
        heights.append(cy - gap if group else 0)
    return placements, (max(heights) if heights else 0)


def _cutting_pass(rects: Sequence[_ItemRect], W: int, L: int, gap: int,
                  combos: Sequence[Tuple[int, ...]], rng: random.Random,
                  deadline: float) -> Optional[Tuple[int, List[tuple]]]:
    """一次完整分层带排布（带内 CP-SAT + 列组合随机采样）。"""
    items = list(rects)
    rng.shuffle(items)
    y = 0
    placements: List[tuple] = []
    done: Set[int] = set()
    total = len(items)

    while len(done) < total and y < L:
        if time.time() > deadline:
            return None
        rem = [r for r in items if id(r) not in done]
        if not rem:
            break
        maxlong = max(max(r.w, r.h) for r in rem)
        heights = _band_heights(rem, W, gap, L - y)
        if not heights:
            heights = [min(L - y, maxlong)]
        stats_h = _stats_h(rem)
        must_i = max(range(len(rem)), key=lambda k: max(rem[k].w, rem[k].h))
        must = rem[must_i]
        pool = [c for c in combos if any(_lane_options(must, lw) for lw in c)] or combos

        # 动态带高：优先试贴近当前剩余图稿的中间候选，再随机补一个不同厚度。
        # 固定 200/260/320/380cm 容易让短图在列内叠不满，或把高图推到下一段。
        hs = [heights[len(heights) // 2]]
        extra = [h for h in heights if h != hs[0]]
        if extra and _H_TRIES > 1:
            hs.append(rng.choice(extra))
        hs = sorted({min(L - y, max(maxlong, h)) for h in hs})

        best = None
        for H in hs:
            ranked = sorted(pool, key=lambda c: -_combo_fit(c, stats_h, H))[:_COMBO_RANK]
            picks = ([ranked[0]] + rng.sample(ranked[1:], 3)) if len(ranked) > 4 else ranked
            for combo in picks:
                left = deadline - time.time()
                if left <= 0:
                    return None
                assign = _solve_band_cpsat(
                    rem, combo, H, gap,
                    max(0.15, min(0.5, left / max(6, 2 * len(picks)))), must_i)
                if not assign:
                    continue
                ps, bh = _band_from_assign(rem, combo, assign, y, gap)
                if bh <= 0:
                    continue
                area = sum(p[3] * p[4] for p in ps)
                key = (area / float(bh * W), area)
                if best is None or key > best[0]:
                    best = (key, ps, bh, {id(rem[i]) for (i, _l, _w, _h, _r) in assign})
        if best is None:
            # 兜底：整幅放下最长的一张，保证一定得到完整解
            ir = max(rem, key=lambda r: max(r.w, r.h))
            w, h = min(ir.w, ir.h), max(ir.w, ir.h)
            if w > W:
                w, h = h, w
            if y + h > L:
                return None
            placements.append((ir, 0, y, w, h, ir.w != w))
            done.add(id(ir))
            y += h + gap
            continue
        _, ps, bh, ids = best
        placements.extend(ps)
        done |= ids
        y += bh + gap

    if len(done) < total:
        return None
    return max(p[2] + p[4] for p in placements), placements


def _to_result(placements: List[tuple], W: int, L: int, gap: int) -> Optional[_PackResult]:
    # 兼容两种元素：_ItemRect 或 ImageItem（尾部重排会把两者混在一起）
    pk = [_Packed(getattr(p[0], "item", p[0]), int(p[1]), int(p[2]),
                  int(p[3]), int(p[4]), bool(p[5]))
          for p in placements]
    pk = _compact(pk, W, L, gap)
    used = max((q.y + q.h for q in pk), default=0)
    if used <= 0 or used > L:
        return None
    res = _PackResult(pk, [], [], used)
    if not _layout_is_valid(res, W, L, gap):
        return None
    return res


def _repack_tail(res: _PackResult, rects: Sequence[_ItemRect], W: int, L: int,
                 gap: int, seconds: float, seed: int) -> Optional[_PackResult]:
    """保留上部布局，把尾部图稿单独重排，取更短者。"""
    ps = [(q.item, q.x, q.y, q.w, q.h, q.rotated) for q in res.placements]
    by_item = {id(r.item): r for r in rects}
    best = res
    for frac in (0.45, 0.60, 0.72):
        cut = int(best.used_height * frac)
        head = [p for p in ps if p[2] < cut]
        tail = [p for p in ps if p[2] >= cut]
        if not head or not tail:
            continue
        y0 = max(p[2] + p[4] for p in head) + gap
        tail_items = [by_item[id(p[0])] for p in tail if id(p[0]) in by_item]
        if len(tail_items) != len(tail):
            continue
        sub = pack_cutting_tree(tail_items, W, L - y0, gap,
                                budget_sec=max(0.5, seconds / 3), seed=seed + frac,
                                _allow_tail=False)
        if sub is None:
            continue
        total = y0 + sub.used_height
        if total >= best.used_height:
            continue
        merged = list(head) + [(q.item, q.x, q.y + y0, q.w, q.h, q.rotated)
                               for q in sub.placements]
        cand = _to_result(merged, W, L, gap)
        if cand is not None and cand.used_height < best.used_height:
            best = cand
            ps = [(q.item, q.x, q.y, q.w, q.h, q.rotated) for q in best.placements]
    return best


def pack_cutting_tree(rects: Sequence[_ItemRect], W: int, L: int, gap: int,
                      budget_sec: float = 20.0, seed: int = 20261203,
                      _allow_tail: bool = True) -> Optional[_PackResult]:
    """CP-SAT 切割树装箱；ortools 不可用或无法排完全部图稿时返回 None。"""
    try:
        import ortools.sat.python.cp_model  # noqa: F401
    except Exception:
        return None
    if not rects:
        return None

    t_end = time.time() + max(0.5, budget_sec)
    deadline = t_end - (budget_sec * 0.25 if _allow_tail else 0.0)
    combos = _lane_combos(rects, W, gap)
    rng = random.Random(seed)
    best: Optional[_PackResult] = None

    while time.time() < deadline:
        got = _cutting_pass(rects, W, L, gap, combos, rng, deadline)
        if got is None:
            continue
        used, ps = got
        if best is not None and used >= best.used_height:
            continue
        cand = _to_result(ps, W, L, gap)
        if cand is not None and (best is None or cand.used_height < best.used_height):
            best = cand

    if best is None:
        return None
    if _allow_tail and t_end - time.time() > 0.5:
        cand = _repack_tail(best, rects, W, L, gap, t_end - time.time(), seed)
        if cand is not None and cand.used_height < best.used_height:
            best = cand
    return best
