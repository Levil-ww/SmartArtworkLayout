# -*- coding: utf-8 -*-
"""排布核心：固定卷宽、按卷填充的混合策略排布。

规则：
- 每张图按实际外接矩形占位（圆形已按正方形处理），只允许 90° 旋转，不缩放；
- 图与图之间保留 gap（默认 3mm），通过把占位矩形四周各外扩 gap/2 实现；
- 每卷内尽量排满，排不下的自动进入下一卷；
- 两种策略竞争，取总用布最短的方案：
  1) 车道 + 宽幅整带：窄图按列（车道）堆叠并均衡各列长度，宽图作为整条带
     横向铺满，右侧剩余条带用窄图回填；这种结构不会在图与图之间留下大块空洞；
  2) MaxRects 多排序多评分落点，再做重力压实（上移/左移贴紧）；
- 利用率口径：排入面积 /（卷宽 × 实际用布长度），即用户实际用掉的那段布。
"""
from __future__ import annotations

import math
import random
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

from .models import (
    UTIL_TARGET,
    FillerPlan,
    FillerSpec,
    ImageItem,
    LayoutResult,
    Placement,
    RollLayout,
    ScanResult,
    Suggestion,
    cm_to_units,
    units_to_cm,
)

Rect = Tuple[int, int, int, int]  # x, y, w, h（0.01cm）

# 试排计数（按线程隔离，多窗口同时排版互不干扰）
_tls = threading.local()

# 车道策略的「长条 + 小方形」填缝开关（性能实验可关闭对比）
_LANE_FILL = True


def _bump_trials(n: int = 1) -> None:
    _tls.trials = getattr(_tls, "trials", 0) + n


@dataclass
class _ItemRect:
    item: ImageItem
    w: int
    h: int


@dataclass
class _Packed:
    item: ImageItem
    x: int
    y: int
    w: int
    h: int
    rotated: bool


@dataclass
class _PackResult:
    placements: List[_Packed]
    free_rects: List[Rect]
    unplaced: List[_ItemRect]
    used_height: int

    @property
    def packed_area(self) -> int:
        return sum(p.w * p.h for p in self.placements)


def _zone_for(w: int, h: int, W: int, L: int, gap: int) -> Tuple[int, int, float, float]:
    """返回占位区宽高与真实图相对占位区的偏移。"""
    if w + gap <= W:
        zw, xoff = w + gap, gap / 2.0
    else:
        zw, xoff = w, 0.0
    if h + gap <= L:
        zh, yoff = h + gap, gap / 2.0
    else:
        zh, yoff = h, 0.0
    return zw, zh, xoff, yoff


def _split_free(free: List[Rect], zone: Rect) -> List[Rect]:
    zx, zy, zw, zh = zone
    out: List[Rect] = []
    for fr in free:
        fx, fy, fw, fh = fr
        if zx >= fx + fw or zx + zw <= fx or zy >= fy + fh or zy + zh <= fy:
            out.append(fr)
            continue
        if zx > fx:
            out.append((fx, fy, zx - fx, fh))
        if zx + zw < fx + fw:
            out.append((zx + zw, fy, fx + fw - (zx + zw), fh))
        if zy > fy:
            out.append((fx, fy, fw, zy - fy))
        if zy + zh < fy + fh:
            out.append((fx, zy + zh, fw, fy + fh - (zy + zh)))
    out = [r for r in out if r[2] > 0 and r[3] > 0]
    if len(out) > 160:
        out = _prune_free(out, limit=400)
    return out


def _prune_free(free: List[Rect], limit: int = 600) -> List[Rect]:
    """去掉被其他空矩形完全包含的碎块，避免空闲矩形数量爆炸。"""
    if len(free) < 2:
        return free
    keep: List[Rect] = []
    for i, a in enumerate(free):
        ax, ay, aw, ah = a
        contained = False
        for j, b in enumerate(free):
            if i == j:
                continue
            bx, by, bw, bh = b
            if bw * bh < aw * ah:
                continue
            if bx <= ax and by <= ay and bx + bw >= ax + aw and by + bh >= ay + ah:
                if bw * bh > aw * ah or j < i:
                    contained = True
                    break
        if not contained:
            keep.append(a)
    if len(keep) > limit:
        keep.sort(key=lambda r: -(r[2] * r[3]))
        keep = keep[:limit]
    return keep


def _pair_units(items: List[_ItemRect], W: int, L: int, gap: int,
                slack_fraction: float = 0.03):
    """找出能并排组成较宽图组的组合，允许剩余卷宽留给其他图稿。

    例：61 宽 + 82 宽 + 间距刚好接近 144 卷宽；101 + 61 需要 162.3cm，
    超过 162 卷宽（间距计入），不会被当成合法配对。
    返回 (pairs, singles)，pairs 中每项为
    (item_a, w_a, h_a, rot_a, item_b, w_b, h_b, rot_b)。
    """
    slack = max(250, int(W * slack_fraction))
    cands = []
    n = len(items)
    for i in range(n):
        a = items[i]
        for j in range(i + 1, n):
            b = items[j]
            for w1, h1, r1 in ((a.w, a.h, False), (a.h, a.w, True)):
                if w1 > W or h1 > L:
                    continue
                for w2, h2, r2 in ((b.w, b.h, False), (b.h, b.w, True)):
                    if w2 > W or h2 > L:
                        continue
                    fill = w1 + w2
                    if fill + 2 * gap > W or fill < W - slack:
                        continue
                    cands.append((max(h1, h2), -fill, i, j,
                                  w1, h1, r1, w2, h2, r2))
    cands.sort()
    used = set()
    pairs = []
    pair_of = {}
    for band_h, _negfill, i, j, w1, h1, r1, w2, h2, r2 in cands:
        if i in used or j in used:
            continue
        used.add(i)
        used.add(j)
        pairs.append((items[i], w1, h1, r1, items[j], w2, h2, r2))
        pair_of[i] = len(pairs) - 1
        pair_of[j] = len(pairs) - 1
    singles = [it for k, it in enumerate(items) if k not in used]
    return pairs, singles, pair_of


def _pack_once(W: int, L: int, gap: int,
               order: Sequence[_ItemRect], mode: str,
               rot_pref: Optional[bool] = None,
               pairing: bool = False) -> _PackResult:
    _bump_trials()
    free: List[Rect] = [(0, 0, W, L)]
    placed: List[_Packed] = []
    pending = list(order)

    def try_place(ir: _ItemRect) -> bool:
        nonlocal free
        best = None
        best_score = None
        # 每张图同时评估原方向与旋转 90° 两种朝向，取整体落点最优者
        for w, h, rot in ((ir.w, ir.h, False), (ir.h, ir.w, True)):
            if w > W or h > L:
                continue
            zw, zh, xoff, yoff = _zone_for(w, h, W, L, gap)
            for fr in free:
                fx, fy, fw, fh = fr
                if zw > fw or zh > fh:
                    continue
                dw, dh = fw - zw, fh - zh
                if mode == "bl":
                    score = (fy, fx, min(dw, dh), max(dw, dh))
                elif mode == "baf":
                    score = (dw * dh, min(dw, dh), fy, fx)
                else:
                    score = (min(dw, dh), max(dw, dh), fy, fx)
                # 仅在同分时用朝向偏好做区分：默认优先不旋转，随机重启时也可优先旋转
                tie = (0 if rot == rot_pref else 1) if rot_pref is not None else (1 if rot else 0)
                score = score + (tie,)
                if best_score is None or score < best_score:
                    best_score = score
                    best = (fx, fy, w, h, rot, zw, zh, xoff, yoff)
        if best is None:
            return False
        fx, fy, w, h, rot, zw, zh, xoff, yoff = best
        ax = fx + xoff
        ay = fy + yoff
        placed.append(_Packed(ir.item, int(round(ax)), int(round(ay)), w, h, rot))
        free = _split_free(free, (fx, fy, zw, zh))
        return True

    def place_pair(pair) -> bool:
        """把一对互补宽度的图作为整条横带并排放置。"""
        nonlocal free
        a, w1, h1, r1, b, w2, h2, r2 = pair
        z1w, z1h, x1o, y1o = _zone_for(w1, h1, W, L, gap)
        z2w, z2h, x2o, y2o = _zone_for(w2, h2, W, L, gap)
        bw, bh = z1w + z2w, max(z1h, z2h)
        best = None
        for fx, fy, fw, fh in free:
            if bw > fw or bh > fh:
                continue
            key = (fy, fx, (fw - bw) * (fh - bh), fw - bw)
            if best is None or key < best[0]:
                best = (key, fx, fy)
        if best is None:
            return False
        _, fx, fy = best
        placed.append(_Packed(a.item, int(round(fx + x1o)), int(round(fy + y1o)),
                              w1, h1, r1))
        placed.append(_Packed(b.item, int(round(fx + z1w + x2o)),
                              int(round(fy + y2o)), w2, h2, r2))
        free = _split_free(free, (fx, fy, z1w, z1h))
        free = _split_free(free, (fx + z1w, fy, z2w, z2h))
        return True

    if pairing:
        pairs, _singles, pair_of = _pair_units(pending, W, L, gap,
                                              0.35 if pairing == "group" else 0.03)
        done_pairs = set()
        for idx, ir in enumerate(pending):
            pi = pair_of.get(idx)
            if pi is None:
                try_place(ir)
                continue
            if pi in done_pairs:
                continue
            done_pairs.add(pi)
            if not place_pair(pairs[pi]):
                try_place(ir)
    else:
        for ir in pending:
            try_place(ir)

    # 多轮补洞：后放置的图可能腾出更适合前面图的空间
    placed_ids = {id(p.item) for p in placed}
    unplaced = [ir for ir in pending if id(ir.item) not in placed_ids]
    for _ in range(6):
        if not unplaced:
            break
        still: List[_ItemRect] = []
        for ir in unplaced:
            if not try_place(ir):
                still.append(ir)
        if len(still) == len(unplaced):
            break
        unplaced = still

    used = 0
    for p in placed:
        used = max(used, p.y + p.h)
    return _PackResult(placed, free, unplaced, used)


def _orders(items: List[_ItemRect], roll_index: int,
            seed_off: int = 0) -> List[List[_ItemRect]]:
    by_area = sorted(items, key=lambda r: (-(r.w * r.h), -max(r.w, r.h)))
    by_long = sorted(items, key=lambda r: (-max(r.w, r.h), -(r.w * r.h)))
    by_short = sorted(items, key=lambda r: (-min(r.w, r.h), -(r.w * r.h)))
    by_h = sorted(items, key=lambda r: (-r.h, -(r.w * r.h)))
    by_w = sorted(items, key=lambda r: (-r.w, -(r.w * r.h)))
    by_peri = sorted(items, key=lambda r: (-(r.w + r.h), -(r.w * r.h)))
    by_area_asc = sorted(items, key=lambda r: (r.w * r.h, -max(r.w, r.h)))

    orders = [by_area, by_long, by_short, by_h, by_w, by_peri, by_area_asc]

    # 少量确定性随机序，增加找到高利用率方案的机会
    for k in range(4):
        rng = random.Random(20261124 + (roll_index + seed_off * 97) * 17 + k)
        shuffled = list(by_area)
        # 在面积相近的图之间做局部打乱
        for i in range(0, len(shuffled) - 1, 3):
            j = min(len(shuffled) - 1, i + rng.randint(1, 2))
            shuffled[i], shuffled[j] = shuffled[j], shuffled[i]
        orders.append(shuffled)
    return orders


def _column_paired_orders(rects: List[_ItemRect], W: int, L: int,
                          gap: int) -> List[List[_ItemRect]]:
    """柱状配对排序：长图与其右侧填充图交替排列。

    贪心 MaxRects 很难自发形成「柱芯 + 右侧纵向叠放」的结构：长图（如
    60.2×201.5，旋转后仍超过卷宽）单独占位时右侧会留下整条空档。把长图
    和宽度互补的填充图交替排进顺序里，配合 bl（低位优先）落点，就能让
    每张长图后面紧跟几张能嵌进右侧条带的图，形成紧凑柱状结构。
    """
    # 柱芯 = 即使旋转也放不进卷宽的高图（这类图横放必越界，只能竖着占一整行高度）
    spines = [r for r in rects if r.w <= W and r.h > W]
    if len(spines) < 1:
        return []
    spine_ids = {id(r) for r in spines}
    rest = [r for r in rects if id(r) not in spine_ids]
    if not rest:
        return []
    spines = sorted(spines, key=lambda r: (-r.h, -r.w))
    orders: List[List[_ItemRect]] = []
    for n_fill in (3, 4, 5):
        # 填充图按宽度降序：宽的才塞得进柱芯右侧那条较宽的条带
        fillers = sorted(rest, key=lambda r: -r.w)
        order: List[_ItemRect] = []
        ti = 0
        fi = 0
        while ti < len(spines) or fi < len(fillers):
            if ti < len(spines):
                order.append(spines[ti])
                ti += 1
            for _ in range(n_fill):
                if fi < len(fillers):
                    order.append(fillers[fi])
                    fi += 1
        orders.append(order)
    return orders


def _pack_roll_top(rects: List[_ItemRect], W: int, L: int, gap: int,
                   roll_index: int, top: int = 1,
                   seed_off: int = 0, effort: float = 1.0,
                   deadline: Optional[float] = None) -> List[_PackResult]:
    """多排序 × 多落点评分 × 确定性随机重启，返回最优的前 top 种方案。

    排序键为（排入面积大、用布短、张数多）。前几种方案用于整批的滚动前瞻：
    同样长度下，留下的图更少/更规整，后续卷才能更短。
    deadline（time.time()）到达后停止随机重启，只保留已找到的方案，避免
    超出调用方的搜索预算；确定性的少量排序始终会试，保证有可用结果。
    """
    found: List[_PackResult] = []
    by_items = {}

    def consider(result: _PackResult):
        if not result.placements:
            return
        key = frozenset(p.item.index for p in result.placements)
        result.placements = _compact(result.placements, W, L, gap)
        result.used_height = max(p.y + p.h for p in result.placements)
        old = by_items.get(key)
        if old is None:
            by_items[key] = len(found)
            found.append(result)
        elif result.used_height < found[old].used_height:
            found[old] = result

    for order in _orders(rects, roll_index, seed_off):
        for mode in ("bssf", "baf", "bl"):
            consider(_pack_once(W, L, gap, order, mode))

    # 横向配对候选：优先把两张宽度互补的图并排填满卷宽
    for order in _orders(rects, roll_index, seed_off)[:5]:
        consider(_pack_once(W, L, gap, order, "bssf", pairing=True))
        consider(_pack_once(W, L, gap, order, "bssf", pairing="group"))

    # 柱状配对排序：长图与右侧填充图交替 + bl 低位落点（贪心难以自发形成）
    for col_order in _column_paired_orders(rects, W, L, gap):
        consider(_pack_once(W, L, gap, col_order, "bl", rot_pref=False))
        consider(_pack_once(W, L, gap, col_order, "bssf", rot_pref=False))

    # 随机重启：随机序 + 随机朝向偏好，扩大搜索面（种子固定，结果可复现）。
    # 抖动幅度分四档（0.6~1.5 / 0.3~2.5 / 0.1~4.0 / 0.05~8）与四种排序键交叉组合：
    # 窄抖动能守住好结构，宽抖动能跳到完全不同的排序、摆脱贪心局部停滞；
    # 加入「高度降序」键可让贪心更多地沿纵向堆叠，贴合长图并排的柱状结构。
    # 实测对 54 张批次的两档卷宽未带来可见收益（effort 加到 8 倍也停在同一点），
    # 但扩大了搜索面、对其余尺寸组合更稳，且不增加耗时。
    n = len(rects)
    restarts = int((520 if n <= 80 else (160 if n <= 120 else 24))
                   * max(0.0, effort))
    rng = random.Random(44017 + seed_off * 7919 + roll_index * 101)
    jitters = ((0.6, 1.5), (0.3, 2.5), (0.1, 4.0), (0.05, 8.0))
    keyfs = (
        lambda r: -(r.w * r.h),
        lambda r: -max(r.w, r.h),
        lambda r: -min(r.w, r.h),
        lambda r: -r.h,
    )
    for k in range(restarts):
        if deadline is not None and time.time() > deadline:
            break
        if k % 8 == 7:
            o = list(rects)
            rng.shuffle(o)
        else:
            keyf = keyfs[k % 4]
            lo, hi = jitters[(k // 4) % 4]
            o = sorted(rects, key=lambda r: keyf(r) * rng.uniform(lo, hi))
        mode = ("bssf", "baf", "bl")[k % 3]
        pref = (True, None, False)[(k // 3) % 3]
        consider(_pack_once(W, L, gap, o, mode, rot_pref=pref,
                            pairing=(k % 6 == 0)))

    if not found:
        return [_PackResult([], [], list(rects), 0)]
    found.sort(key=lambda r: (-r.packed_area, r.used_height, -len(r.placements)))
    out = found[:max(1, top)]
    for r in out:
        r.placements = _compact(r.placements, W, L, gap)
        r.used_height = max(p.y + p.h for p in r.placements)
    out.sort(key=lambda r: (-r.packed_area, r.used_height, -len(r.placements)))
    return out


def _pack_roll(rects: List[_ItemRect], W: int, L: int, gap: int,
               roll_index: int, seed_off: int = 0,
               effort: float = 1.0,
               deadline: Optional[float] = None) -> _PackResult:
    """取本卷最优的一种排布。"""
    return _pack_roll_top(rects, W, L, gap, roll_index, top=1,
                          seed_off=seed_off, effort=effort,
                          deadline=deadline)[0]


def _pack_roll_fast(rects: List[_ItemRect], W: int, L: int, gap: int) -> _PackResult:
    """轻量试排：少量排序 × 一种落点评分，不做随机重启。

    只用于估算「剩余图稿还要占多长」，避免在大批次上为候选评估反复做完整搜索。
    """
    best = None
    best_key = None
    for order in _orders(rects, 1)[:3]:
        r = _pack_once(W, L, gap, order, "bssf")
        if not r.placements:
            continue
        key = (len(r.unplaced), r.used_height, -r.packed_area)
        if best_key is None or key < best_key:
            best_key = key
            best = r
    if best is None:
        return _PackResult([], [], list(rects), 0)
    return best


def _rest_length(rects: List[_ItemRect], W: int, L: int, gap: int,
                 roll_index: int, fast: bool,
                 seed_off: int = 0, effort: float = 1.0,
                 deadline: Optional[float] = None) -> int:
    """估算剩余图稿在后续卷占用的总长度。"""
    total = 0
    rest = list(rects)
    guard = 0
    while rest and guard < 30:
        guard += 1
        if deadline is not None and time.time() > deadline:
            break
        if fast:
            p = _pack_roll_fast(rest, W, L, gap)
        else:
            p = _pack_roll(rest, W, L, gap, roll_index, seed_off, effort,
                           deadline=deadline)
        if not p.placements:
            break
        total += p.used_height
        rest = p.unplaced
        roll_index += 1
    return total


def _orientations(w: int, h: int) -> List[Tuple[int, int, bool]]:
    out = [(w, h, False)]
    if w != h:
        out.append((h, w, True))
    return out


def _compact(placements: List[_Packed], W: int, L: int, gap: int,
             rounds: int = 24) -> List[_Packed]:
    """重力压实：反复把每张图向上、向左贴紧，直到不再变化。"""
    if not placements:
        return []
    ps = [[p.item, float(p.x), float(p.y), p.w, p.h, p.rotated] for p in placements]

    def zone(p):
        _, x, y, w, h, _ = p
        zw = w + gap if w + gap <= W else w
        zh = h + gap if h + gap <= L else h
        xo = gap / 2.0 if zw == w + gap else 0.0
        yo = gap / 2.0 if zh == h + gap else 0.0
        return x - xo, y - yo, zw, zh

    for _ in range(rounds):
        changed = False
        for i in range(len(ps)):
            zx, zy, zw, zh = zone(ps[i])
            ny = 0.0
            for j, q in enumerate(ps):
                if j == i:
                    continue
                qx, qy, qw, qh = zone(q)
                if qx + qw <= zx + 1e-6 or qx >= zx + zw - 1e-6:
                    continue
                if qy + qh > zy + 1e-6:
                    continue
                ny = max(ny, qy + qh)
            if ny < zy - 1e-6:
                ps[i][2] -= zy - ny
                changed = True
        for i in range(len(ps)):
            zx, zy, zw, zh = zone(ps[i])
            nx = 0.0
            for j, q in enumerate(ps):
                if j == i:
                    continue
                qx, qy, qw, qh = zone(q)
                if qy + qh <= zy + 1e-6 or qy >= zy + zh - 1e-6:
                    continue
                if qx + qw > zx + 1e-6:
                    continue
                nx = max(nx, qx + qw)
            if nx < zx - 1e-6:
                ps[i][1] -= zx - nx
                changed = True
        if not changed:
            break
    return [_Packed(p[0], int(round(p[1])), int(round(p[2])), p[3], p[4], p[5])
            for p in ps]


def _lane_splits(rects: List[_ItemRect], W: int, gap: int,
                 limit: int = 60) -> List[Tuple[int, ...]]:
    """生成候选车道宽度组合（1~6 列，宽度取自图稿实际尺寸）。

    印花图里常见「长条图」：长度远超卷宽、宽度只有 30~45cm，一条卷宽可并排
    4~5 列，因此必须枚举多列组合，不能只试 1~3 列。
    """
    from collections import Counter
    cnt: Counter = Counter()
    for r in rects:
        cnt[min(r.w, r.h)] += 1
        cnt[max(r.w, r.h)] += 1
    dims = sorted({d for d in cnt if 0 < d <= W}, key=lambda d: (-cnt[d], -d))[:16]
    dims.sort()
    if not dims:
        return [(W,)]

    min_dim = min(dims)
    max_lanes = max(2, min(6, (W + gap) // max(1, min_dim + gap)))

    found: List[Tuple[int, Tuple[int, ...]]] = []

    def dfs(start: int, cur: Tuple[int, ...], total: int):
        k = len(cur)
        if k >= 1:
            used = total + gap * (k - 1)
            if used <= W:
                found.append((used, cur))
        if k >= max_lanes:
            return
        for i in range(start, len(dims)):
            d = dims[i]
            if total + d + gap * k > W:
                break
            dfs(i, cur + (d,), total + d)

    dfs(0, (), 0)
    # 优先用满卷宽的组合（宽度利用率最高）
    found.sort(key=lambda t: (-t[0], len(t[1])))

    out: List[Tuple[int, ...]] = [(W,)]
    seen = {out[0]}
    for _, s in found:
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _pack_roll_lanes(rects: List[_ItemRect], W: int, L: int, gap: int,
                     roll_index: int, prefer_count: bool = True,
                     deadline: Optional[float] = None) -> _PackResult:
    """车道 + 宽幅整带策略：窄图按列堆叠，宽图整带铺满，条带空余回填。

    搜索：多排序 × 多车道组合，取优后再做局部交换爬山改良。
    prefer_count=True 时优先把更多图装进本卷（减少卷数）；否则优先压低本卷用布。
    deadline 为 time.time() 时间点（与调用方的预算口径一致）；到达后停止枚举并
    返回已找到的最好结果，保证搜索预算不被这一确定性枚举阶段吃光（至少试一组车道）。
    """
    base_orders = [
        sorted(rects, key=lambda r: -(r.w * r.h)),
        sorted(rects, key=lambda r: -max(r.w, r.h)),
        sorted(rects, key=lambda r: -min(r.w, r.h)),
    ]
    orders = list(base_orders)
    n = len(rects)
    shuffles = 14 if n <= 60 else (10 if n <= 80 else (6 if n <= 120 else 3))
    for k in range(shuffles):
        rng = random.Random(9173 + roll_index * 31 + k)
        o = list(base_orders[0])
        rng.shuffle(o)
        orders.append(o)

    def key_of(res: _PackResult):
        if prefer_count:
            return (len(res.placements), -res.used_height, res.packed_area)
        return (-res.used_height, len(res.placements), res.packed_area)

    best: Optional[_PackResult] = None
    best_pair = None
    limit = 200 if n <= 60 else (100 if n <= 120 else 25)
    evaluated = 0
    for lanes in _lane_splits(rects, W, gap, limit=limit):
        if deadline is not None and evaluated and time.time() > deadline:
            break
        for order in orders:
            if deadline is not None and evaluated and time.time() > deadline:
                break
            evaluated += 1
            res = _pack_lanes_once(order, W, L, gap, lanes)
            if res is None or not res.placements:
                continue
            if best is None or key_of(res) > key_of(best):
                best = res
                best_pair = (list(order), lanes)

    # 局部交换改良：对最优的车道组合做随机两两换位爬山
    if best is not None and best_pair is not None and len(best_pair[0]) >= 2:
        trials = 90 if n <= 60 else (40 if n <= 120 else 15)
        rng = random.Random(70249 + roll_index * 53)
        cur_order, lanes = best_pair
        cur = best
        for _ in range(trials):
            if deadline is not None and time.time() > deadline:
                break
            i = rng.randrange(len(cur_order))
            j = rng.randrange(len(cur_order))
            if i == j:
                continue
            cand = list(cur_order)
            cand[i], cand[j] = cand[j], cand[i]
            res = _pack_lanes_once(cand, W, L, gap, lanes)
            if res is None or not res.placements:
                continue
            if key_of(res) > key_of(cur):
                cur, cur_order = res, cand
        if key_of(cur) > key_of(best):
            best = cur
    if best is None:
        return _PackResult([], [], list(rects), 0)
    # 重力压实：把图往上/左贴紧，缩短实际用布
    best.placements = _compact(best.placements, W, L, gap)
    best.used_height = max((p.y + p.h for p in best.placements), default=0)

    # 填缝：长条旁边、整带端头常留下窄空档，用小方形/小图逐个塞进去
    # （按面积从小到大试，小块专填边角，塞不下就留给下一卷）
    if _LANE_FILL and best.unplaced:
        free = _free_from_placed(best.placements, W, L, gap)
        still: List[_ItemRect] = []
        for ir in sorted(best.unplaced, key=lambda r: (r.w * r.h, -max(r.w, r.h))):
            ok, placed2, free = _insert_into(best.placements, free, ir, W, L, gap, "bssf")
            if ok:
                best.placements = placed2
            else:
                still.append(ir)
        best.unplaced = still
        best.used_height = max((p.y + p.h for p in best.placements), default=0)
    best.free_rects = _free_from_placed(best.placements, W, L, gap)
    return best


def _free_from_placed(placed: List[_Packed], W: int, L: int,
                      gap: int) -> List[Rect]:
    """按已落位图稿的占位区反推卷面空闲矩形。"""
    free: List[Rect] = [(0, 0, W, L)]
    for p in sorted(placed, key=lambda q: (q.y, q.x)):
        zw, zh, xo, yo = _zone_for(p.w, p.h, W, L, gap)
        free = _split_free(free, (p.x - xo, p.y - yo, zw, zh))
    return _prune_free(free)


def _insert_into(placed: List[_Packed], free: List[Rect], ir: _ItemRect,
                 W: int, L: int, gap: int, mode: str = "bssf"):
    """把一张图放进现有空档的最优落点。返回 (成功, 新落位表, 新空档表)。"""
    best = None
    best_score = None
    for w, h, rot in _orientations(ir.w, ir.h):
        if w > W or h > L:
            continue
        zw, zh, xoff, yoff = _zone_for(w, h, W, L, gap)
        for fr in free:
            fx, fy, fw, fh = fr
            if zw > fw or zh > fh:
                continue
            dw, dh = fw - zw, fh - zh
            if mode == "bl":
                score = (fy, fx, min(dw, dh), max(dw, dh))
            elif mode == "baf":
                score = (dw * dh, min(dw, dh), fy, fx)
            else:
                score = (min(dw, dh), max(dw, dh), fy, fx)
            score = score + (1 if rot else 0,)
            if best_score is None or score < best_score:
                best_score = score
                best = (fx, fy, w, h, rot, zw, zh, xoff, yoff)
    if best is None:
        return False, placed, free
    fx, fy, w, h, rot, zw, zh, xoff, yoff = best
    out = list(placed)
    out.append(_Packed(ir.item, int(round(fx + xoff)), int(round(fy + yoff)),
                       w, h, rot))
    return True, out, _split_free(free, (fx, fy, zw, zh))


def _fill_remaining(roll: _PackResult, remaining: List[_ItemRect],
                    W: int, L: int, gap: int) -> _PackResult:
    """将未排图填入现有用布范围，比较多种顺序，绝不延长用布。"""
    if not remaining or not roll.placements or roll.used_height <= 0:
        return roll
    placed_ids = {id(p.item) for p in roll.placements}
    candidates = []
    for r in remaining:
        if id(r.item) not in placed_ids:
            candidates.append(r)
            placed_ids.add(id(r.item))
    orders = [sorted(candidates, key=lambda r: -(r.w * r.h)),
              sorted(candidates, key=lambda r: -max(r.w, r.h)),
              sorted(candidates, key=lambda r: -min(r.w, r.h))]
    best = roll
    for order in orders:
        for mode in ("bssf", "baf", "bl"):
            placed = list(roll.placements)
            free = _free_from_placed(placed, W, roll.used_height, gap)
            for rect in order:
                ok, placed, free = _insert_into(placed, free, rect, W, roll.used_height, gap, mode)
            result = _PackResult(placed, free, [], roll.used_height)
            if (result.packed_area, len(result.placements)) > (best.packed_area, len(best.placements)):
                best = result
    return best


def _exchange_remaining(roll: _PackResult, remaining: List[_ItemRect],
                        W: int, L: int, gap: int, budget_sec: float) -> _PackResult:
    """移除一张已排图后，把剩余图和移除图重新放入空档，保留面积更大的方案。"""
    deadline = time.monotonic() + max(0.0, budget_sec)
    best = roll
    while time.monotonic() < deadline:
        improved = False
        for old in sorted(best.placements, key=lambda p: p.w * p.h):
            if time.monotonic() >= deadline:
                break
            fixed = [p for p in best.placements if p is not old]
            pool = list(remaining) + [_ItemRect(old.item, cm_to_units(old.item.actual_w_cm),
                                                cm_to_units(old.item.actual_h_cm))]
            trial = _fill_remaining(_PackResult(fixed, [], [], best.used_height), pool, W, L, gap)
            if (trial.packed_area, len(trial.placements)) > (best.packed_area, len(best.placements)):
                best = trial
                improved = True
                break
        if not improved:
            break
    return best


def _exchange_neighborhood(roll: _PackResult, remaining: List[_ItemRect],
                           W: int, L: int, gap: int, budget_sec: float) -> _PackResult:
    """拆出相邻图稿，与未排图一起试排；只接受面积或张数的提升。"""
    deadline = time.monotonic() + max(0.0, budget_sec)
    best = roll
    while time.monotonic() < deadline:
        placed_ids = {id(p.item) for p in best.placements}
        missing = [r for r in remaining if id(r.item) not in placed_ids]
        if not missing:
            break
        improved = False
        for anchor in sorted(best.placements, key=lambda p: p.w * p.h):
            neighbors = sorted((p for p in best.placements if p is not anchor),
                               key=lambda p: abs((p.y + p.h / 2) - (anchor.y + anchor.h / 2)))
            for count in (2, 3, 4):
                if time.monotonic() >= deadline or len(neighbors) < count - 1:
                    break
                removed = [anchor] + neighbors[:count - 1]
                ids = {id(p) for p in removed}
                fixed = [p for p in best.placements if id(p) not in ids]
                pool = missing + [_ItemRect(p.item, cm_to_units(p.item.actual_w_cm),
                                            cm_to_units(p.item.actual_h_cm)) for p in removed]
                if fixed:
                    trial = _fill_remaining(_PackResult(fixed, [], [], best.used_height), pool, W, L, gap)
                else:
                    trial = _pack_once(W, best.used_height, gap,
                                       sorted(pool, key=lambda r: -(r.w * r.h)), "bssf")
                if (trial.packed_area, len(trial.placements)) > (best.packed_area, len(best.placements)):
                    best = trial
                    improved = True
                    break
            if improved or time.monotonic() >= deadline:
                break
        if not improved:
            break
    return best


def _pack_lanes_once(order: List[_ItemRect], W: int, L: int, gap: int,
                     lanes: Sequence[int]) -> Optional[_PackResult]:
    lane_x: List[int] = []
    x = 0
    for lw in lanes:
        lane_x.append(x)
        x += lw + gap
    if x - gap > W:
        return None
    max_lane = max(lanes)

    narrow: List[_ItemRect] = []
    wide: List[_ItemRect] = []
    for ir in order:
        if any(w <= max_lane for w, _, _ in _orientations(ir.w, ir.h)):
            narrow.append(ir)
        else:
            wide.append(ir)

    # 宽幅整带：旋转到更矮的朝向
    bands = []
    for ir in wide:
        opts = [(h, w, r) for w, h, r in _orientations(ir.w, ir.h) if w <= W and h <= L]
        if not opts:
            return None
        h, w, r = min(opts)
        bands.append([ir, w, h, r, []])

    # 用窄图回填整带右侧条带（大图优先，避免小图占位）
    pool = list(narrow)
    for band in bands:
        _, bw, bh, _, fill = band
        strip_w = W - bw
        if strip_w <= 0:
            continue
        cur = 0
        for j in sorted(pool, key=lambda q: -(q.w * q.h)):
            opts = [(a, b, rr) for a, b, rr in _orientations(j.w, j.h)
                    if a <= strip_w and cur + b <= bh]
            if not opts:
                continue
            a, b, rr = max(opts, key=lambda o: o[0] * o[1])
            fill.append((j, bw + gap, cur, a, b, rr))
            pool.remove(j)
            cur += b + gap

    placed: List[_Packed] = []
    loads = [0] * len(lanes)
    unplaced: List[_ItemRect] = []
    for ir in pool:
        best = None
        for li, lw in enumerate(lanes):
            for w, h, rot in _orientations(ir.w, ir.h):
                if w > lw:
                    continue
                y = loads[li]
                if y + h > L:
                    continue
                others = loads[:li] + loads[li + 1:]
                other = max(others) if others else 0
                # 先压低整卷最长列，其次优先放进宽度刚好吻合的车道（减少横向白边）
                score = (max(y + h, other), lw - w, y + h, y)
                if best is None or score < best[0]:
                    best = (score, li, w, h, rot)
        if best is None:
            unplaced.append(ir)
            continue
        _, li, w, h, rot = best
        y = loads[li]
        placed.append(_Packed(ir.item, lane_x[li], y, w, h, rot))
        loads[li] = y + h + gap

    top = max(loads) if loads else 0
    for ir, w, h, rot, fill in bands:
        y0 = top
        if y0 + h > L:
            unplaced.append(ir)
            unplaced.extend(f[0] for f in fill)
            continue
        placed.append(_Packed(ir.item, 0, y0, w, h, rot))
        for j, fx, fy, a, b, rr in fill:
            placed.append(_Packed(j.item, fx, y0 + fy, a, b, rr))
        top = y0 + h + gap

    used = max((p.y + p.h for p in placed), default=0)
    return _PackResult(placed, [], unplaced, used)


def _free_regions_cm(placements: List[Placement], W_cm: float,
                     L_cm: float) -> List[Tuple[float, float, float, float]]:
    """把卷面剩余空间分解为互不重叠的矩形空档（含卷尾未用部分）。

    以所有图稿的上下边为横带切分，每个横带内求未被占用的 x 区间，再把
    上下相邻且 x 区间一致的带合并成大空档。用于生成不重复的补图建议。
    """
    if not placements:
        return [(0.0, 0.0, W_cm, L_cm)]
    W = cm_to_units(W_cm)
    L = cm_to_units(L_cm)
    rects = []
    ys = {0, L}
    for p in placements:
        y0 = max(0, cm_to_units(p.y_cm))
        y1 = min(L, cm_to_units(p.bottom_cm))
        x0 = max(0, cm_to_units(p.x_cm))
        x1 = min(W, cm_to_units(p.right_cm))
        rects.append((x0, y0, x1, y1))
        ys.add(y0)
        ys.add(y1)
    bands = sorted(ys)
    raw: List[Tuple[int, int, int, int]] = []
    for a, b in zip(bands, bands[1:]):
        if b <= a:
            continue
        occ = []
        for x0, y0, x1, y1 in rects:
            if y0 < b and y1 > a:
                occ.append((x0, x1))
        occ.sort()
        merged = []
        for s, e in occ:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        cursor = 0
        for s, e in merged:
            if s > cursor:
                raw.append((cursor, a, s - cursor, b - a))
            cursor = max(cursor, e)
        if cursor < W:
            raw.append((cursor, a, W - cursor, b - a))

    # 上下合并相同 x 区间
    groups = {}
    for x, a, w, h in raw:
        groups.setdefault((x, w), []).append((a, a + h))
    merged_rects = []
    for (x, w), spans in groups.items():
        spans.sort()
        cur_a, cur_b = spans[0]
        for a, b in spans[1:]:
            if a <= cur_b:
                cur_b = max(cur_b, b)
            else:
                merged_rects.append((x, cur_a, w, cur_b - cur_a))
                cur_a, cur_b = a, b
        merged_rects.append((x, cur_a, w, cur_b - cur_a))

    return [(round(units_to_cm(x), 2), round(units_to_cm(y), 2),
             round(units_to_cm(w), 2), round(units_to_cm(h), 2))
            for x, y, w, h in merged_rects]


def _make_suggestions(roll: RollLayout, gap_cm: float, limit: int = 8) -> List[Suggestion]:
    out: List[Suggestion] = []
    # 只统计卷内空档；卷尾剩余不是图与图之间的空洞，不能按整段切成补图尺寸
    edge = roll.used_length_cm + 0.01
    for fx, fy, fw, fh in roll.free_rects_cm:
        if fy + fh > edge:
            continue
        w = fw - gap_cm
        h = fh - gap_cm
        if w < 10.0 or h < 10.0:
            continue
        w = int(w * 10) / 10.0
        h = int(h * 10) / 10.0
        if h > 250.0:
            # 大空档按约 200cm 一段均分，给出可直接补的实用尺寸
            n = int(math.ceil(h / 200.0))
            each = (h - (n - 1) * gap_cm) / n
            each = int(each * 10) / 10.0
            if each >= 10.0:
                out.append(Suggestion(roll.index, w, each, w * h, count=n,
                                      note="大空档，建议均分 %d 张；也可整张使用" % n))
                continue
        out.append(Suggestion(roll.index, w, h, w * h))
    out.sort(key=lambda s: -s.area_cm2)
    return out[:limit]


def _length_bounds(rects: List[_ItemRect], W: int, gap: int) -> Tuple[float, float, float]:
    """返回 (面积下界, 宽图必然叠放下界, 几何下界)，单位 0.01cm。

    - 面积下界：总面积 / 卷宽，即 100% 理想利用率所需长度；
    - 宽图下界：两个朝向都超过半卷宽的图，任意两张都无法并排，只能上下叠放，
      因此长度至少是这些图短边之和（含间距）；
    - 几何下界：两者取大。注意它是松弛后的下界，没有考虑图宽组合与列宽限制，
      通常不可达，只能用来衡量差距，不能当作 100% 目标。
    """
    if not rects:
        return 0.0, 0.0, 0.0
    area = sum(r.w * r.h for r in rects)
    area_bound = area / W if W else 0.0
    wide = [r for r in rects if min(r.w, r.h) * 2 > W]
    stack_bound = sum(min(r.w, r.h) for r in wide) + gap * max(0, len(wide) - 1)
    min_heights = [min(h for w, h in ((r.w, r.h), (r.h, r.w)) if w <= W)
                   for r in rects if min(r.w, r.h) <= W]
    single_bound = max(min_heights, default=0)
    return area_bound, float(stack_bound), max(area_bound, float(stack_bound), float(single_bound))


def _search_first_roll(rects: List[_ItemRect], W: int, L: int, gap: int,
                       roll_index: int, seed_off: int = 0,
                       effort: float = 1.0,
                       fill_only: bool = False,
                       deadline: Optional[float] = None) -> _PackResult:
    """搜索第一卷的装法：不仅看本卷排入面积，还看剩余图在后续卷要占多长。

    这是本批图「多开一整卷」的关键：同样接近满卷的两种装法，留下的图可能
    是长条（下一卷被迫很长）或方块（下一卷很短）。因此先按后续卷估算总长度
    筛出候选，再对少量候选做精确试排，取总用布最短者。

    fill_only=True 用于单卷模式：只关心这一卷装得最满（面积最大、其次张数多、
    再用布短），不做后续卷前瞻。
    """
    n = len(rects)
    # 首卷分区质量直接决定两卷总长，批次越大越值得多花时间搜索
    if n <= 40:
        attempts = 360
    elif n <= 80:
        attempts = 1200
    elif n <= 120:
        attempts = 200
    else:
        attempts = 40
    attempts = max(20, int(attempts * max(0.0, effort)))
    rng = random.Random(44017 + seed_off * 7919 + roll_index * 101)
    pool = {}

    def record(result: _PackResult):
        if not result.placements:
            return
        key = frozenset(p.item.index for p in result.placements)
        old = pool.get(key)
        if old is None or result.used_height < old.used_height:
            pool[key] = result

    for order in _orders(rects, roll_index, seed_off):
        for mode in ("bssf", "baf", "bl"):
            record(_pack_once(W, L, gap, order, mode))

    # 横向配对候选：优先把两张宽度互补的图并排填满卷宽
    for order in _orders(rects, roll_index, seed_off)[:5]:
        record(_pack_once(W, L, gap, order, "bssf", pairing=True))
        record(_pack_once(W, L, gap, order, "bssf", pairing="group"))

    for k in range(attempts):
        if deadline is not None and time.time() > deadline:
            break
        kind = k % 4
        if kind == 0:
            o = sorted(rects, key=lambda r: -(r.w * r.h) * rng.uniform(0.6, 1.5))
        elif kind == 1:
            o = sorted(rects, key=lambda r: -max(r.w, r.h) * rng.uniform(0.6, 1.5))
        elif kind == 2:
            o = sorted(rects, key=lambda r: -min(r.w, r.h) * rng.uniform(0.6, 1.5))
        else:
            o = list(rects)
            rng.shuffle(o)
        mode = ("bssf", "baf", "bl")[k % 3]
        record(_pack_once(W, L, gap, o, mode,
                          rot_pref=(True, None, False)[(k // 3) % 3],
                          pairing=(k % 6 == 0)))

    if not pool:
        return _PackResult([], [], list(rects), 0)

    if fill_only:
        chosen = max(pool.values(),
                     key=lambda r: (r.packed_area, len(r.placements), -r.used_height))
        chosen.placements = _compact(chosen.placements, W, L, gap)
        chosen.used_height = max((p.y + p.h for p in chosen.placements), default=0)
        chosen.free_rects = _free_from_placed(chosen.placements, W, L, gap)
        return chosen

    # 候选筛选：本卷装得越满，后续卷通常越短，但「装得最满」未必总长最短，
    # 所以取面积接近最优的一批候选（≥ 最优面积 × 0.97），按「本卷 + 后续卷」总长评分。
    best_area = max(res.packed_area for res in pool.values())
    cands = [res for res in pool.values() if res.packed_area >= best_area * 0.97]
    cands.sort(key=lambda r: (-r.packed_area, r.used_height))
    cands = cands[:24]

    # 先用轻量试排估算「本卷 + 后续卷」总长度，再对最靠前的少量候选做完整搜索复算
    scored = []
    for res in cands:
        used = res.used_height + _rest_length(res.unplaced, W, L, gap,
                                              roll_index + 1, fast=True,
                                              deadline=deadline)
        scored.append((used, res))
    scored.sort(key=lambda t: t[0])

    refine = 6 if n <= 80 else (2 if n <= 120 else 1)
    best = None
    for _, res in scored[:refine]:
        used = res.used_height + _rest_length(res.unplaced, W, L, gap,
                                              roll_index + 1, fast=False,
                                              seed_off=seed_off, effort=effort,
                                              deadline=deadline)
        if best is None or used < best[0]:
            best = (used, res)
    if best is None:
        best = (scored[0][0], scored[0][1])
    chosen = best[1]
    chosen.placements = _compact(chosen.placements, W, L, gap)
    chosen.used_height = max(p.y + p.h for p in chosen.placements)
    return chosen


def _fast_used(rects: List[_ItemRect], W: int, L: int, gap: int) -> Optional[int]:
    """快速试排并返回所需用布长度（不做纵向长度限制）；装不进本卷长度则返回 None。

    纵向先当作足够长来排，能直接得到「这一组图最少要多长」，
    避免局部搜索时因 30m 上限被卡住而误判为不可行。
    落点试排后再做一次重力压实，估值才不会系统性偏高，否则回溯搜索看不到改进。
    """
    big_l = max(L, 10000000)
    results: List[_PackResult] = []
    for order in _orders(rects, 1):
        p = _pack_once(W, big_l, gap, order, "bssf")
        if p.unplaced:
            continue
        results.append(p)
    if not results:
        return None
    results.sort(key=lambda p: p.used_height)
    best = None
    for p in results[:2]:
        p.placements = _compact(p.placements, W, big_l, gap)
        used = max(q.y + q.h for q in p.placements)
        if best is None or used < best:
            best = used
    if best is None or best > L:
        return None
    return best


def _lns_improve(packed_rolls: List[_PackResult], rect_by_id: dict,
                 W: int, L: int, gap: int, budget_sec: float,
                 progress: Optional[Callable[[str], None]],
                 seed: int = 20261124):
    """回溯式拆解重排（大邻域搜索）。

    反复把某一卷里的少数图撤出来交给下一卷，再重排这两卷，
    用快速试排评估总用布；连续多轮无改进或超出时间预算即停。
    返回 (更优的分卷结果或 None, 本轮试排次数)。
    """
    deadline = time.time() + max(0.0, budget_sec)
    sets: List[List[_ItemRect]] = []
    for r in packed_rolls:
        s = [rect_by_id[id(p.item)] for p in r.placements]
        if s:
            sets.append(s)
    if len(sets) < 2:
        return None, 0

    lens = [r.used_height for r in packed_rolls]
    while len(lens) < len(sets):
        lens.append(0)
    best = sum(lens)
    best_sets = [list(s) for s in sets]
    rng = random.Random(seed)
    trials = 0
    stale = 0
    patience = 60

    while stale < patience and time.time() < deadline:
        trials += 1
        ss = [list(s) for s in best_sets]
        r = rng.randrange(len(ss))
        src = ss[r]
        if not src:
            stale += 1
            continue
        # 两种邻域：把图搬到下一卷，或与下一卷交换（交换能直接让偏高的卷变矮）
        use_swap = r + 1 < len(ss) and bool(ss[r + 1]) and rng.random() < 0.45
        nxt = r + 1
        if not use_swap and nxt >= len(ss):
            ss.append([])     # 搬出最后一张卷时新增一卷承接

        def _pick_pool(seq, k):
            # 偏向长边较大的图：它们最容易在卷内留下窄条空白
            if rng.random() < 0.6:
                order = sorted(range(len(seq)), key=lambda i: -max(seq[i].w, seq[i].h))
                pool = order[:max(3, len(order) // 2)]
                rng.shuffle(pool)
                return pool[:k]
            return rng.sample(range(len(seq)), k)

        if use_swap:
            dst = ss[nxt]
            k = rng.randint(1, min(2, len(src), len(dst)))
            take_src = [src[i] for i in _pick_pool(src, k)]
            take_dst = [dst[i] for i in _pick_pool(dst, k)]
            for it in take_src:
                src.remove(it)
            for it in take_dst:
                dst.remove(it)
            src.extend(take_dst)
            dst.extend(take_src)
        else:
            k = rng.randint(1, min(3, len(src)))
            moved = [src[i] for i in _pick_pool(src, k)]
            for it in moved:
                src.remove(it)
            if nxt < len(ss):
                ss[nxt].extend(moved)
            else:
                ss.append(list(moved))

        v_src = _fast_used(src, W, L, gap) if src else 0
        v_dst = _fast_used(ss[nxt], W, L, gap) if ss[nxt] else 0
        if v_src is None or v_dst is None:
            stale += 1
            continue
        total = best - lens[r] - (lens[nxt] if nxt < len(lens) else 0) + v_src + v_dst
        if total < best:
            best = total
            best_sets = [list(s) for s in ss]
            lens = list(lens)
            while len(lens) < len(ss):
                lens.append(0)
            lens[r] = v_src
            lens[nxt] = v_dst
            stale = 0
        else:
            stale += 1
        if progress and trials % 15 == 0:
            progress("回溯搜索：已试 %d 种，当前最优 %.2f m，剩余 %.0f 秒"
                     % (trials, units_to_cm(best) / 100.0,
                        max(0.0, deadline - time.time())))

    # 用完整搜索复算最优分区，确认总用布确实更短才采用
    packed_new: List[_PackResult] = []
    for s in best_sets:
        p = _pack_roll(s, W, L, gap, 1)
        if p.unplaced or not p.placements:
            return None, trials
        packed_new.append(p)
    old_total = sum(r.used_height for r in packed_rolls)
    new_total = sum(p.used_height for p in packed_new)
    # 多出一卷却只省几厘米，不值得增加换卷与裁切次数
    if len(packed_new) > len(packed_rolls) and new_total > old_total - 100:
        return None, trials
    if new_total >= old_total:
        return None, trials
    return packed_new, trials


def _lns_roll(roll: _PackResult, rect_by_id: dict, W: int, L: int, gap: int,
              deadline: float, seed: int = 20261125) -> Optional[_PackResult]:
    """卷内拆解重排：撤出少量图再用最优落点放回，接受更短的用布长度。

    单卷批次没有跨卷可搬，靠这一步做「卷内腾挪」：把压在下方的图撤出来，
    利用腾出的空档重新落位并重力压实，逐步压低整卷最长的列。
    """
    n = len(roll.placements)
    if n < 6:
        return None
    rng = random.Random(seed)
    cur = roll
    best_used = roll.used_height
    stale = 0
    while time.time() < deadline and stale < 240:
        ps = cur.placements
        k = rng.randint(2, min(6, max(2, n // 3)))
        if rng.random() < 0.65:
            order = sorted(range(len(ps)), key=lambda i: -(ps[i].y + ps[i].h))
            pool = order[:max(3, len(ps) * 2 // 3)]
            pick = rng.sample(pool, min(k, len(pool)))
        else:
            pick = rng.sample(range(len(ps)), k)
        removed = [ps[i] for i in pick]
        rem_ids = {id(p) for p in removed}
        keep = [p for p in ps if id(p) not in rem_ids]
        items = [rect_by_id[id(p.item)] for p in removed]
        seqs = [sorted(items, key=lambda r: -(r.w * r.h)),
                sorted(items, key=lambda r: -max(r.w, r.h)),
                sorted(items, key=lambda r: -min(r.w, r.h))]
        accepted = False
        for mode in ("bssf", "bl"):
            for seq in seqs:
                trial = list(keep)
                free = _free_from_placed(trial, W, L, gap)
                ok = True
                for ir in seq:
                    ok, trial, free = _insert_into(trial, free, ir,
                                                   W, L, gap, mode)
                    if not ok:
                        break
                if not ok:
                    continue
                trial = _compact(trial, W, L, gap, rounds=16)
                used = max((p.y + p.h for p in trial), default=0)
                if used < best_used:
                    cur = _PackResult(trial, _free_from_placed(trial, W, L, gap),
                                      [], used)
                    best_used = used
                    accepted = True
                    break
            if accepted:
                break
        if not accepted:
            stale += 1
    if best_used >= roll.used_height:
        return None
    cur.placements = _compact(cur.placements, W, L, gap)
    cur.used_height = max((p.y + p.h for p in cur.placements), default=0)
    return cur


def _simulate_rects(rects: List[_ItemRect], W: int, L: int, gap: int,
                    strategy: str, roll_index: int = 1,
                    depth: int = 0, seed_off: int = 0,
                    effort: float = 1.0,
                    deadline: Optional[float] = None) -> Tuple[List[_PackResult], List[_ItemRect]]:
    results: List[_PackResult] = []
    safety = 0
    prefer_count = (strategy == "lanes")
    while rects:
        safety += 1
        if safety > 500:
            break
        # 第一卷做一次整批前瞻：选后续卷更短的那种装法
        if depth > 0 and not results and strategy == "maxrects":
            packed = _search_first_roll(rects, W, L, gap, roll_index,
                                        seed_off, effort, deadline=deadline)
            if not packed.placements:
                break
            results.append(packed)
            rects = list(packed.unplaced)
            roll_index += 1
            depth = 0
            continue

        packed = None
        if strategy.startswith("lanes"):
            packed = _pack_roll_lanes(rects, W, L, gap, roll_index,
                                      prefer_count=prefer_count,
                                      deadline=deadline)
            if not packed.placements:
                packed = _pack_roll(rects, W, L, gap, roll_index,
                                    seed_off, effort)
        else:
            packed = _pack_roll(rects, W, L, gap, roll_index, seed_off, effort,
                                deadline=deadline)
        if not packed.placements:
            break
        results.append(packed)
        rects = packed.unplaced
        roll_index += 1
    return results, rects


def _simulate(candidates: List[ImageItem], W: int, L: int, gap: int,
              strategy: str, seed_off: int = 0, effort: float = 1.0,
              deadline: Optional[float] = None):
    """按指定策略逐卷模拟排布，返回 (每卷结果, 最终未排占位)。"""
    rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
             for i in candidates]
    depth = 1 if strategy == "maxrects" else 0
    return _simulate_rects(rects, W, L, gap, strategy, 1, depth,
                           seed_off, effort, deadline)


def _layout_sig_seed(sig) -> int:
    """由布局签名派生稳定的随机种子（不用 Python 随机化 hash）。

    同一布局无论出现在候选列表的第几位、无论预算多大，都得到同一个种子，
    从而保证卷内重排的随机轨迹可复现、可随预算增大只增不减。
    """
    n, pts = sig
    acc = n * 7919
    for idx, x, y, rot in pts:
        acc = (acc * 1000003 + idx * 131 + x * 17 + y * 7
               + (1 if rot else 0)) % 1000000007
    return acc


def _lns_best_roll(bases: List[_PackResult], rect_by_id: dict,
                   W: int, L: int, gap: int, deadline: float,
                   top: int = 3) -> Optional[_PackResult]:
    """对若干个候选首卷分别做卷内拆解重排，取用布最短者。

    只看一个起点时，卷内局部搜索容易停在不同终点：起点稍短不代表结果更短，
    会导致「预算加大反而用布变长」。这里保留几个布局互不相同的起点分时重排，
    再把所有起点与重排结果一起比较，保证结果不劣于任一候选。
    """
    uniq = []
    seen = set()
    for r in bases:
        if r is None or not r.placements:
            continue
        sig = (len(r.placements),
               tuple(sorted((p.item.index, p.x, p.y, p.rotated)
                            for p in r.placements)))
        if sig in seen:
            continue
        seen.add(sig)
        uniq.append((sig, r))
    if not uniq:
        return None
    uniq.sort(key=lambda t: (-t[1].packed_area, -len(t[1].placements),
                             t[1].used_height))
    uniq = uniq[:max(1, top)]
    for _sig, r in uniq:
        r.placements = _compact(r.placements, W, L, gap)
        r.used_height = max((p.y + p.h for p in r.placements), default=0)
        r.free_rects = _free_from_placed(r.placements, W, L, gap)
    best = min((r for _sig, r in uniq),
               key=lambda r: (-r.packed_area, -len(r.placements),
                              r.used_height))
    for bi, (sig, base) in enumerate(uniq):
        left = deadline - time.time()
        if left <= 0.05:
            break
        # 每个起点限时重排；按剩余预算均分给还没轮到的起点，预算越大每个起点
        # 挖得越深。种子按布局内容派生（而非候选下标），同一布局始终走同一条
        # 随机轨迹，多给时间只会更长，避免「预算加大反而用布变长」。
        slot = max(2.5, left / max(1, len(uniq) - bi))
        slice_end = min(deadline, time.time() + slot)
        better = _lns_roll(base, rect_by_id, W, L, gap, slice_end,
                           seed=20261125 + _layout_sig_seed(sig) % 100000)
        if better is None:
            continue
        if (-better.packed_area, -len(better.placements), better.used_height) < \
                (-best.packed_area, -len(best.placements), best.used_height):
            best = better
    return best


def _family_lane_layout(rects: List[_ItemRect], W: int, L: int, gap: int,
                        seed: int,
                        deadline: Optional[float] = None) -> Optional[_PackResult]:
    """单卷构造候选：先把窄长条按短边是否相同分组，同宽图纵向堆成一列。

    每个区域在左上角放一条「宽度家族」竖列（同宽的窄长条自上而下堆叠），
    右侧剩余宽度在同样高度内继续递归（"第二长/其他图"填入），放不下的图落到
    该列下方的整宽区域继续递归。贴合常见印花批次：同类窄长条宽度一致，可堆成
    一条长列，其余图负责填满剩余宽度。
    """
    out: List[Tuple[int, int, int, int, int, bool]] = []  # id(item),x,y,w,h,rot
    rect_by_id = {id(r): r for r in rects}

    def region(rem: List[_ItemRect], Wr: int, Hr: Optional[int],
               seed: int, depth: int) -> int:
        if not rem or Wr <= 0 or (Hr is not None and Hr <= 0) or depth > 64:
            return 0
        if deadline is not None and time.time() > deadline:
            return 0
        rng = random.Random(seed * 31 + depth * 7)
        fam = {}
        for r in rem:
            fam.setdefault(min(r.w, r.h), []).append(r)
        cands = []
        for s, lst in fam.items():
            if s > Wr:
                continue
            lst.sort(key=lambda r: -max(r.w, r.h))
            used = 0
            placed = []
            for r in lst:
                h = max(r.w, r.h)
                need = h + (gap if placed else 0)
                if Hr is not None and used + need > Hr:
                    break
                used += need
                placed.append(r)
            if placed:
                cands.append((used - gap, s, placed))
        if not cands:
            return 0
        cands.sort(key=lambda t: (-t[0], -t[1]))
        if rng.random() < 0.3 and len(cands) > 1:
            pick = cands[rng.randrange(min(3, len(cands)))]
        else:
            pick = cands[0]
        used, s, placed = pick

        y = 0
        ids = set()
        for r in placed:
            h = max(r.w, r.h)
            out.append((id(r), 0, y, s, h, False))
            ids.add(id(r))
            y += h + gap
        rest = [r for r in rem if id(r) not in ids]

        Wr_r = Wr - s - gap
        if Wr_r > 0 and rest:
            start = len(out)
            region(rest, Wr_r, used, seed * 7 + 1, depth + 1)
            used_ids = set()
            for k in range(start, len(out)):
                rid, x, yy, w, h, rot = out[k]
                out[k] = (rid, x + s + gap, yy, w, h, rot)
                used_ids.add(rid)
            rest = [r for r in rest if id(r) not in used_ids]

        Hr_b = None if Hr is None else Hr - used - gap
        if rest and (Hr_b is None or Hr_b > 0):
            start = len(out)
            region(rest, Wr, Hr_b, seed * 13 + 2, depth + 1)
            used_ids = set()
            for k in range(start, len(out)):
                rid, x, yy, w, h, rot = out[k]
                out[k] = (rid, x, yy + used + gap, w, h, rot)
                used_ids.add(rid)
            rest = [r for r in rest if id(r) not in used_ids]
        return used

    region(list(rects), W, None, seed, 0)
    if len({p[0] for p in out}) < len(rects):
        return None
    placements = [_Packed(rect_by_id[rid].item, x, y, w, h, rot)
                  for rid, x, y, w, h, rot in out]
    placements = _compact(placements, W, L, gap)
    used = max((p.y + p.h for p in placements), default=0)
    return _PackResult(placements, [], [], used)


def _family_lane_candidates(rects: List[_ItemRect], W: int, L: int, gap: int,
                            effort: float, deadline: Optional[float]) -> List[_PackResult]:
    """多次随机生成「窄长条骨架 + 横向穿插」候选，返回用布最短的一两个。"""
    if not rects:
        return []
    best: Optional[_PackResult] = None
    count = max(8, min(200, int(60 * max(0.2, effort))))
    # 用不同 seed 生成多个变体：seed 范围足够大，避免重复轨迹
    for k in range(count):
        if deadline is not None and time.time() > deadline:
            break
        r = _family_lane_layout(rects, W, L, gap, k * 17 + 3, deadline)
        if r is None or not r.placements:
            continue
        if best is None or r.used_height < best.used_height:
            best = r
    return [best] if best is not None else []


def _pack_uniform_squares(rects: List[_ItemRect], W: int, L: int, gap: int) -> _PackResult:
    """等尺寸正方形按最大列数排列，间距及边界均按实际图稿计算。"""
    if not rects:
        return _PackResult([], [], [], 0)
    side = rects[0].w
    if side <= 0 or side > W or side > L:
        return _PackResult([], [], list(rects), 0)
    cols = (W + gap) // (side + gap)
    rows = (L + gap) // (side + gap)
    count = min(len(rects), cols * rows)
    placements = [_Packed(r.item, (i % cols) * (side + gap),
                          (i // cols) * (side + gap), side, side, False)
                  for i, r in enumerate(rects[:count])]
    used = (count - 1) // cols * (side + gap) + side if count else 0
    return _PackResult(placements, [], list(rects[count:]), used)


def _pack_single_roll(rects: List[_ItemRect], W: int, L: int, gap: int,
                      budget_sec: float,
                      progress: Optional[Callable[[str], None]] = None,
                      seed_roll: Optional[_PackResult] = None) -> _PackResult:
    """单卷模式：只把当前这一卷排到最满，装不下的全部留给下一卷。

    选优标准：本卷排入面积最大（＝这一卷装得最满），其次张数更多，
    最后用布更短。seed_roll 为多卷搜索得到的首卷（若有），保证单卷结果
    不会比多卷模式的第一卷更松。
    """
    t_start = time.time()
    deadline = t_start + budget_sec if budget_sec > 0 else t_start
    # 给卷内拆解重排（压短用布）预留约 1/4 的时间，避免多起点把预算吃光。
    reserve = min(20.0, max(1.2, budget_sec * 0.25)) if budget_sec > 0 else 0.0
    seed_deadline = max(t_start, deadline - reserve)
    best: Optional[_PackResult] = None
    best_key = None
    cands: List[_PackResult] = []

    def consider(res: Optional[_PackResult]):
        nonlocal best, best_key
        if res is None or not res.placements:
            return
        cands.append(res)
        key = (-res.packed_area, -len(res.placements), res.used_height)
        if best_key is None or key < best_key:
            best_key = key
            best = res

    # 多卷搜索的首卷 + 结构各试一次（车道装满优先；全装下时车道口径相同，不必重复）
    lane_deadline = seed_deadline if budget_sec > 0 else None
    consider(seed_roll)
    consider(_pack_roll_lanes(rects, W, L, gap, 1, prefer_count=True,
                              deadline=lane_deadline))
    if best is not None and best.unplaced:
        consider(_pack_roll_lanes(rects, W, L, gap, 1, prefer_count=False,
                                  deadline=lane_deadline))
    # 同宽长条竖列 + 剩余宽度递归：先用窄长条堆出长列，再用其余图补齐宽度。
    # 这类结构贪心 MaxRects 很难自发形成，作为独立候选参与选优与卷内重排。
    for fam in _family_lane_candidates(rects, W, L, gap, 1.0, lane_deadline):
        consider(fam)
    # 已有多卷方案提供的首卷时，不再单跑一次 MaxRects（多卷已试过该策略）
    if seed_roll is None:
        # benchmark 发现低 effort 的随机起点能给出远好于确定性的方案
        # （如 162cm 下 gap 从 557cm 降到 348cm），优先试这些。
        # 这些起点必须跑完整：给 deadline 会让同一 seed 在不同预算/机器负载下
        # 被截断到不同进度，结果不可复现、且预算加大可能变松。
        consider(_pack_roll(rects, W, L, gap, 1, 0, 1.0, deadline=None))
        consider(_pack_roll(rects, W, L, gap, 1, 4, 0.5, deadline=None))
        consider(_pack_roll(rects, W, L, gap, 1, 0, 0.5, deadline=None))
    # 柱状配对排序必须无条件尝试：即使已有 seed_roll（多卷首卷/车道整带），
    # 贪心也排不出「长图柱芯 + 右侧纵向叠放」结构，不补这几组会漏掉关键候选。
    # 但只在确实更短时才收进候选池，避免差结构污染后面的卷内重排（LNS）。
    for col_order in _column_paired_orders(rects, W, L, gap):
        for col_mode in ("bl", "bssf"):
            col = _pack_once(W, L, gap, col_order, col_mode, rot_pref=False)
            if col.placements and (best is None or col.used_height < best.used_height):
                consider(col)
    # 本卷能装下全部图稿时，再做一次首卷搜索（装满口径）把用布压短。
    if best is not None and not best.unplaced:
        consider(_search_first_roll(rects, W, L, gap, 1, 0, 1.0,
                                    fill_only=True, deadline=lane_deadline))
        consider(_search_first_roll(rects, W, L, gap, 1, 4, 0.5,
                                    fill_only=True, deadline=lane_deadline))
    # 把当前 best 解喂给 CP-SAT 做一次精修，作为额外候选。
    # CP-SAT 能跳出 MaxRects 贪心的局部最优（特别在穿插堆叠方面），
    # 但从零开始太慢；以 best 为 hint 热启动能在几秒内找到更紧凑的结构。
    # 短预算（<10s）跳过——CP-SAT 冷启动就要几秒，得不偿失。
    if best is not None and not best.unplaced and budget_sec >= 10:
        cpsat_budget = min(3.0, max(1.5, budget_sec * 0.08))
        cpsat_deadline = time.time() + cpsat_budget
        try:
            cpsat_better = _improve_cpsat(best, W, L, gap, budget_sec=cpsat_budget,
                                          allow_rotation=True, workers=4)
            if cpsat_better is not None and cpsat_better.used_height < best.used_height:
                consider(cpsat_better)
                if progress:
                    progress("CP-SAT 候选: %.2f cm → %.2f cm"
                             % (units_to_cm(best.used_height),
                                units_to_cm(cpsat_better.used_height)))
        except Exception:
            pass  # CP-SAT 任何异常都不影响主流程

    # 固定这一批「确定起点」作为卷内重排的候选池：预算越大，随机起点越多。
    core = list(cands)

    # 时间预算内换随机起点继续试，两种策略同时跑：
    # - _pack_roll：随机重启 + 多 mode 组合，能发现好的整体结构
    # - _search_first_roll：fill_only 口径，偏重装满
    all_fit = best is not None and not best.unplaced
    seed_off = 5
    while budget_sec > 0 and time.time() < seed_deadline:
        if progress:
            progress("单卷试排：第 %d 组随机起点…" % (seed_off))
        # 交替试两种策略：_pack_roll 侧重结构质量，_search_first_roll 侧重装满。
        # 每次调用跑完整（deadline=None），预算只决定「跑多少组」而不是把某组
        # 截断到一半：这样预算加大是在原有起点序列上追加，结果单调不劣。
        consider(_pack_roll(rects, W, L, gap, 1, seed_off, 0.5,
                            deadline=None))
        if all_fit:
            consider(_search_first_roll(rects, W, L, gap, 1, seed_off, 0.5,
                                        fill_only=True, deadline=None))
        seed_off += 1

    # 卷内拆解重排：张数已定，继续压低用布长度（与多卷模式同一收尾步骤，
    # 避免单卷路径比多卷路径排得更松）。保留几个不同起点分别重排后取最短，
    # 防止「预算越大、起点的局部终点反而更差」。
    if len(best.placements) >= 6 and deadline > time.time():
        if progress:
            progress("单卷卷内优化：拆解重排，剩余 %.1f 秒…"
                     % max(0.0, deadline - time.time()))
        rect_by_id = {id(r.item): r for r in rects}
        before = best.used_height
        better = _lns_best_roll(core, rect_by_id, W, L, gap, deadline)
        if better is not None and (-better.packed_area, -len(better.placements), better.used_height) < \
                (-best.packed_area, -len(best.placements), best.used_height):
            if progress and better.used_height < before:
                progress("单卷卷内优化：用布 %.2f m → %.2f m"
                         % (units_to_cm(before) / 100.0,
                            units_to_cm(better.used_height) / 100.0))
            best = better

    best.placements = _compact(best.placements, W, L, gap)
    best.used_height = max((p.y + p.h for p in best.placements), default=0)
    best.free_rects = _free_from_placed(best.placements, W, L, gap)
    return best


def _choose_multi_rolls(candidates: List[ImageItem], W: int, L: int, gap: int,
                        budget_sec: float,
                        progress: Optional[Callable[[str], None]],
                        names: dict, t0: float):
    """多卷模式：多策略 + 多起点 + 跨卷回溯，取总用布最短的整批方案。

    返回 (每卷结果, 提示信息或 None)。
    """
    deadline = t0 + budget_sec if budget_sec > 0 else t0
    plans: list = []

    rect_by_id = {id(i): _ItemRect(i, cm_to_units(i.actual_w_cm),
                                   cm_to_units(i.actual_h_cm))
                  for i in candidates}
    rects_all = [rect_by_id[id(i)] for i in candidates]

    # 先用车道整带试一次：能一卷装下全部图稿的批次，多卷的跨卷搜索没有意义，
    # 直接交给单卷路径（同一套起点与卷内重排），两条路径结果才对得上，
    # 也不会把预算浪费在多卷试排上。
    # 探测阶段只占预算的一小部分：即使排不下全部图稿，后面的多策略试排仍要跑。
    probe_deadline = None
    if budget_sec > 0:
        probe_deadline = min(deadline, time.time() + max(0.5, budget_sec * 0.2))
    quick = _pack_roll_lanes(rects_all, W, L, gap, 1, prefer_count=True,
                             deadline=probe_deadline)
    if quick.placements and not quick.unplaced:
        left = max(1.0, deadline - time.time())
        return [_pack_single_roll(rects_all, W, L, gap, left,
                                  progress, seed_roll=quick)], None

    def collect(seed_off: int, effort: float,
                strategies=("lanes", "lanes_h", "maxrects")):
        out = []
        for i, strategy in enumerate(strategies):
            sub_deadline = None
            if budget_sec > 0:
                # 各策略平分剩余预算，避免第一个策略把时间用完、其余策略直接跳过。
                left = max(0.0, deadline - time.time())
                sub_deadline = time.time() + max(0.5, left / (len(strategies) - i))
            packed_rolls, rest = _simulate(candidates, W, L, gap, strategy,
                                           seed_off, effort, sub_deadline)
            if not packed_rolls:
                continue
            used = sum(r.used_height for r in packed_rolls)
            count = sum(len(r.placements) for r in packed_rolls)
            out.append((-count, used, len(packed_rolls), strategy, packed_rolls))
        return out

    plans = collect(0, 1.0)

    # 全批能装进一卷（车道口径没装下、其它结构装下了）：同样交给单卷路径收尾，
    # 让「单卷模式」与「多卷模式」对同一批图得到同一水平的结果。
    one_roll_plans = [p for p in plans if len(p[4]) == 1]
    if (one_roll_plans
            and max(len(p[4][0].placements) for p in one_roll_plans) == len(candidates)):
        left = max(1.0, deadline - time.time())
        best_seed = min((p[4][0] for p in one_roll_plans),
                        key=lambda r: (-len(r.placements), r.used_height))
        merged = _pack_single_roll(rects_all, W, L, gap, left,
                                   progress, seed_roll=best_seed)
        if (merged.placements
                and (len(merged.placements) > len(best_seed.placements)
                     or (len(merged.placements) == len(best_seed.placements)
                         and merged.used_height < best_seed.used_height))):
            best_seed = merged
        return [best_seed], None

    # 多起点：预算仍有剩余时，换一组随机起点与排序再整批试排，取用布最短者。
    # 多卷批次留出约 30% 给回溯拆解。
    first_dt = time.time() - t0
    est_extra = max(0.5, first_dt * 0.6)
    single = min(p[2] for p in plans) == 1 if plans else True
    reserve = min(4.0, max(1.2, budget_sec * 0.6)) if budget_sec > 0 else 0.0
    phase1 = max(t0, deadline - reserve)
    limit = phase1 if single else min(phase1, t0 + budget_sec * 0.7)
    seed_off = 1
    while budget_sec > 0 and time.time() + est_extra <= limit:
        if progress:
            progress("多起点试排：第 %d 组随机起点…" % (seed_off + 1))
        plans.extend(collect(seed_off, 0.5, ("maxrects",)))
        seed_off += 1

    if not plans:
        return [], "没有可排入的图稿，请检查尺寸与卷宽设置。"

    _, _, _, strategy, packed_rolls = min(plans, key=lambda p: p[:3])
    if progress:
        progress("已选定 %s 策略，共 %d 卷" % (names.get(strategy, strategy), len(packed_rolls)))

    # 回溯式拆解重排：在已选方案上继续做局部交换，时间预算内取更短者
    remain = max(0.0, deadline - time.time()) if budget_sec > 0 else 0.0
    if packed_rolls and len(packed_rolls) >= 2 and remain > 0:
        if progress:
            progress("回溯搜索：拆解重排，剩余 %.1f 秒…" % remain)
        improved, _lns_trials = _lns_improve(packed_rolls, rect_by_id, W, L, gap,
                                             remain * 0.6, progress)
        if improved:
            packed_rolls = improved
            if progress:
                progress("回溯搜索：找到更短方案，总用布 %.2f m"
                         % (units_to_cm(sum(r.used_height for r in improved)) / 100.0))
        elif progress:
            progress("回溯搜索：未找到更短方案，保留原排布")

    # 卷内 LNS：撤出少量图再重放，逐卷压低最长列（多卷批次的主要提升手段）
    for idx in range(len(packed_rolls)):
        left = deadline - time.time()
        if left <= 0.05:
            break
        slice_end = time.time() + left / (len(packed_rolls) - idx)
        before = packed_rolls[idx].used_height
        better = _lns_roll(packed_rolls[idx], rect_by_id, W, L, gap, slice_end,
                           seed=20261125 + idx)
        if better is not None:
            packed_rolls[idx] = better
            if progress:
                progress("卷内优化：第 %d 卷 %.2f m → %.2f m"
                         % (idx + 1, units_to_cm(before) / 100.0,
                            units_to_cm(better.used_height) / 100.0))
    return packed_rolls, None


def _interior_search_budget(budget_sec: float) -> float:
    return min(10.0, max(0.0, budget_sec) * 0.5)


def _improve_interior(roll: _PackResult, W: int, L: int, gap: int,
                      budget_sec: float) -> _PackResult:
    """围绕空档拆解并重排邻近图稿，仅保留更短且合法的布局。"""
    if budget_sec <= 0 or len(roll.placements) < 2:
        return roll
    deadline = time.monotonic() + budget_sec
    rng = random.Random(321)
    best = roll
    current = list(roll.placements)

    def accept(trial):
        nonlocal best, current
        if len(trial) != len(roll.placements):
            return
        height = max((p.y + p.h for p in trial), default=0)
        if height >= best.used_height:
            return
        for i, p in enumerate(trial):
            if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
                return
            if any(not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                        p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y)
                   for q in trial[i + 1:]):
                return
        current = trial
        best = _PackResult(trial, _free_from_placed(trial, W, L, gap),
                           list(roll.unplaced), height)

    accept(_compact(current, W, L, gap))
    while time.monotonic() < deadline:
        placements = [Placement(p.item, units_to_cm(p.x), units_to_cm(p.y),
                                units_to_cm(p.w), units_to_cm(p.h), p.rotated)
                      for p in current]
        gaps = _free_regions_cm(placements, units_to_cm(W), units_to_cm(best.used_height))
        gaps = sorted((g for g in gaps if g[2] * g[3] > 80),
                      key=lambda g: -g[2] * g[3])[:20]
        if not gaps:
            break
        hole = rng.choice(gaps)
        cy = cm_to_units(hole[1] + hole[3] / 2)
        count = min(len(current), rng.randrange(4, 17))
        removed = sorted(current, key=lambda p: abs(p.y + p.h / 2 - cy))[:count]
        removed_ids = {id(p) for p in removed}
        trial = [p for p in current if id(p) not in removed_ids]
        rects = [_ItemRect(p.item, cm_to_units(p.item.actual_w_cm),
                           cm_to_units(p.item.actual_h_cm)) for p in removed]
        if rng.random() < 0.5:
            rng.shuffle(rects)
        else:
            rects.sort(key=rng.choice((lambda r: -r.w * r.h,
                                       lambda r: -max(r.w, r.h),
                                       lambda r: -min(r.w, r.h))))
        free = _free_from_placed(trial, W, L, gap)
        for ir in rects:
            ok, trial, free = _insert_into(trial, free, ir, W, L, gap,
                                           rng.choice(("bl", "bssf", "baf")))
            if not ok:
                break
        else:
            accept(_compact(trial, W, L, gap))
    return best


def _improve_fill(roll: _PackResult, W: int, L: int, gap: int,
                  budget_sec: float) -> _PackResult:
    """柱顶整组搬进矮列空档：把贴着卷面顶边、决定卷长的一组图强制搬进卷内
    最大空档（可旋转、可在空档内竖向堆叠），压实后只保留更短的完整布局。

    与 _improve_interior 的「撤出一批图再贪心重插」互补：贪心重插总把图放回
    最低落点，矮列中部/侧边的大空档永远轮不到它；而只搬一张图几乎不能让卷长
    变短。按「顶部图 → 空档内堆叠」成组搬移，才可能把整卷压短。
    """
    if budget_sec <= 0 or len(roll.placements) < 3:
        return roll
    deadline = time.monotonic() + budget_sec
    rng = random.Random(9137)
    best = roll
    best_h = max((p.y + p.h for p in roll.placements), default=0)
    current = list(roll.placements)
    min_hole = min(p.w * p.h for p in current) // 2

    def legal(ps: List[_Packed]) -> Optional[int]:
        height = max((p.y + p.h for p in ps), default=0)
        if height > L:
            return None
        for i, p in enumerate(ps):
            if p.x < 0 or p.y < 0 or p.x + p.w > W:
                return None
            for q in ps[i + 1:]:
                if not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                        p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y):
                    return None
        return height

    def fits_in(p: _Packed, max_w: int, max_h: int):
        """返回能放进 max_w×max_h 的占位朝向，优先占高小的（便于多叠几张）。"""
        out = []
        for w, h, rot in _orientations(p.w, p.h):
            zw, zh, xo, yo = _zone_for(w, h, W, L, gap)
            if zw <= max_w and zh <= max_h:
                out.append((zh, zw, w, h, rot, xo, yo))
        out.sort()
        return out

    stale = 0
    no_fit = 0
    while time.monotonic() < deadline and stale < 120:
        h_cur = max((p.y + p.h for p in current), default=0)
        if h_cur <= 0:
            break
        free = _free_from_placed(current, W, h_cur, gap)
        holes = sorted((r for r in free if r[2] * r[3] >= min_hole),
                       key=lambda r: -(r[2] * r[3]))[:6]
        if not holes:
            break
        hx, hy, hw, hh = holes[min(len(holes) - 1, int(rng.random() ** 2 * len(holes)))]
        # 顶部带：越靠近卷面顶边越可能决定卷长，搬走它们才可能把整卷压短
        band = max(cm_to_units(20.0), h_cur // 25)
        tops = [p for p in current if p.y + p.h >= h_cur - band]
        tops.sort(key=lambda p: -(p.y + p.h))
        tops = tops[:12]
        rng.shuffle(tops)
        # 在空档内自下而上堆叠顶部图（张数尽量多，但不超过 4 张）
        chosen = []
        room = hh
        for p in tops:
            opts = fits_in(p, hw, room)
            if not opts:
                continue
            zh, zw, w, h, rot, xo, yo = opts[0]
            chosen.append((p, w, h, rot, xo, yo, zh))
            room -= zh
            if len(chosen) >= 4 or room <= 0:
                break
        if not chosen:
            no_fit += 1
            stale += 1
            # 连续多次挑到的空档都装不下任何顶部图（如只剩 10~30cm 的窄条），
            # 再试也是白跑，直接结束这一阶段，避免白耗预算。
            if no_fit >= 24:
                break
            continue
        no_fit = 0
        if len(chosen) > 1 and rng.random() < 0.35:
            chosen = chosen[:rng.randrange(1, len(chosen) + 1)]
        moved_ids = {id(c[0]) for c in chosen}
        trial = [q for q in current if id(q) not in moved_ids]
        y_cursor = hy
        for p, w, h, rot, xo, yo, zh in chosen:
            trial.append(_Packed(p.item, int(round(hx + xo)), int(round(y_cursor + yo)),
                                 w, h, rot))
            y_cursor += zh
        trial = _compact(trial, W, L, gap)
        h_new = legal(trial)
        if h_new is None:
            stale += 1
            continue
        if h_new < best_h:
            best_h = h_new
            best = _PackResult(trial, _free_from_placed(trial, W, L, gap),
                               list(roll.unplaced), h_new)
            current = trial
            stale = 0
        elif h_new == best_h and rng.random() < 0.25:
            current = trial
            stale += 1
        else:
            stale += 1
        if stale and stale % 40 == 0:
            current = list(best.placements)
    return best


def _improve_cpsat(roll: _PackResult, W: int, L: int, gap: int,
                   budget_sec: float, allow_rotation: bool = True,
                   workers: int = 4,
                   locked_groups: Optional[List[List[int]]] = None) -> _PackResult:
    """整体组合搜索：不重叠且不长于当前方案；可锁定整组相对位置后回填。

    改进点：
    - 给 height 设 area/W 作为下界（而不是 0），大幅缩小搜索空间。
    - 多 seed 重启：不同 random_seed 让 CP-SAT 的 subsolver 从不同轨迹出发，
      合并拿最优解。通常 2-3 次重启能在同样总预算下多缩短 5-15cm。
    """
    if budget_sec <= 0 or not roll.placements:
        return roll
    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return roll

    # 高度下界：用面积/卷宽，至少保证 solver 有 500cm 的空间来尝试改进
    area = sum(p.w * p.h for p in roll.placements)
    lb_area = int(area / W)
    # 给 solver 宽松的搜索空间：从 area/W 到当前用布
    # 不要硬压缩（之前试过用 roll.used_height - 30% 但没效果）
    lb = lb_area
    limit = min(L, roll.used_height)

    # 多次重启：预算够大才跑多 seed，小预算只跑一次
    if budget_sec >= 8.0:
        n_restarts = min(3, int(budget_sec / 2.0))
    else:
        n_restarts = 1
    each_budget = budget_sec / n_restarts

    best_result = roll
    for restart in range(n_restarts):
        model = cp_model.CpModel()
        xs, ys, choices = [], [], []
        locked_choices = []
        grouped_ids = set()
        height = model.NewIntVar(lb, limit, "used_height")
        by_index = {p.item.index: p for p in roll.placements}

        for ids in locked_groups or []:
            members = [by_index[i] for i in ids if i in by_index and i not in grouped_ids]
            if len(members) < 2 or len(members) != len(ids):
                continue
            min_x = min(p.x for p in members)
            min_y = min(p.y for p in members)
            group_w = max(p.x + p.w for p in members) - min_x
            group_h = max(p.y + p.h for p in members) - min_y
            if group_w > W or group_h > limit:
                continue
            gx = model.NewIntVar(0, W - group_w, "group_x_%d" % len(locked_choices))
            gy = model.NewIntVar(0, limit - group_h, "group_y_%d" % len(locked_choices))
            model.AddHint(gx, min_x)
            model.AddHint(gy, min_y)
            for pl in members:
                dx, dy = pl.x - min_x, pl.y - min_y
                xs.append(model.NewFixedSizeIntervalVar(gx + dx, pl.w + gap, "gxi"))
                ys.append(model.NewFixedSizeIntervalVar(gy + dy, pl.h + gap, "gyi"))
                model.Add(height >= gy + dy + pl.h)
                locked_choices.append((pl, gx, gy, dx, dy))
            grouped_ids.update(ids)

        for index, pl in enumerate(roll.placements):
            if pl.item.index in grouped_ids:
                continue
            original_w = cm_to_units(pl.item.actual_w_cm)
            original_h = cm_to_units(pl.item.actual_h_cm)
            if allow_rotation:
                orientations = [(original_w, original_h, False)]
                if original_w != original_h:
                    orientations.append((original_h, original_w, True))
            else:
                orientations = [(pl.w, pl.h, pl.rotated)]
            present = []
            for oi, (w, h, rotated) in enumerate(orientations):
                if w > W or h > limit:
                    continue
                selected = model.NewBoolVar("selected_%d_%d" % (index, oi))
                x = model.NewIntVar(0, W - w, "x_%d_%d" % (index, oi))
                y = model.NewIntVar(0, limit - h, "y_%d_%d" % (index, oi))
                xs.append(model.NewOptionalFixedSizeIntervalVar(x, w + gap, selected, "xi"))
                ys.append(model.NewOptionalFixedSizeIntervalVar(y, h + gap, selected, "yi"))
                model.Add(height >= y + h).OnlyEnforceIf(selected)
                chosen = w == pl.w and h == pl.h
                model.AddHint(selected, int(chosen))
                model.AddHint(x, pl.x if chosen else 0)
                model.AddHint(y, pl.y if chosen else 0)
                present.append(selected)
                choices.append((pl.item, x, y, w, h, rotated, selected))
            if not present:
                return roll
            model.AddExactlyOne(present)

        model.AddNoOverlap2D(xs, ys)
        model.Minimize(height)
        model.AddHint(height, limit)

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = each_budget
        solver.parameters.num_search_workers = workers
        if n_restarts > 1:
            solver.parameters.random_seed = 20261201 + restart * 7
        status = solver.Solve(model)
        if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            continue
        placed = [_Packed(item, solver.Value(x), solver.Value(y), w, h, rotated)
                  for item, x, y, w, h, rotated, selected in choices if solver.Value(selected)]
        placed.extend(_Packed(pl.item, solver.Value(gx) + dx, solver.Value(gy) + dy,
                              pl.w, pl.h, pl.rotated)
                      for pl, gx, gy, dx, dy in locked_choices)
        if len(placed) != len(roll.placements):
            continue
        used = max((p.y + p.h for p in placed), default=0)
        if used >= best_result.used_height:
            continue
        for i, p in enumerate(placed):
            if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
                continue
        if any(not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                    p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y)
               for q in placed[i + 1:]):
            continue
        # 这次重启的结果合法且更短
        best_result = _PackResult(placed, _free_from_placed(placed, W, L, gap),
                                  list(roll.unplaced), used)
    return best_result


def _improve_sa(roll: _PackResult, W: int, L: int, gap: int,
                budget_sec: float) -> _PackResult:
    """模拟退火：从当前解出发做随机扰动，用 Metropolis 准则接受短暂变差的解。

    打包问题的贪心起点通常卡在局部最优（比如 3100-3200cm 区间），SA 靠接受
    暂时变差的跳步能穿越能量壁垒，找到 MaxRects/CP-SAT 都发现不了的结构。

    扰动类型：交换两张图的位置、挪一张图到随机空位、旋转单张图 90°。
    每种扰动 O(n²) 检查合法性（不重叠、不越界），66 张图 < 1ms/扰动。
    温度从"允许 10cm 变差"指数衰减到"只允许 0.5cm 变差"。
    """
    if budget_sec <= 0 or len(roll.placements) < 4:
        return roll

    deadline = time.monotonic() + budget_sec
    rng = random.Random(4242)
    best_list = list(roll.placements)
    best_h = roll.used_height
    current = list(best_list)
    current_h = best_h

    def _orient_options(p: _Packed):
        """一张图的所有可行朝向（旋转后宽≤W）"""
        opts = []
        aw = cm_to_units(p.item.actual_w_cm)
        ah = cm_to_units(p.item.actual_h_cm)
        if aw <= W:
            opts.append((aw, ah, False))
        if ah <= W and aw != ah:
            opts.append((ah, aw, True))
        return opts or [(p.w, p.h, p.rotated)]

    def _no_overlap(trial_list, gap):
        """O(n²) 检查不重叠。返回 True 如果全部合法。"""
        n = len(trial_list)
        for i in range(n):
            p = trial_list[i]
            if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
                return False
            for j in range(i + 1, n):
                q = trial_list[j]
                if not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                        p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y):
                    return False
        return True

    def _height(trial_list):
        return max((p.y + p.h for p in trial_list), default=0)

    def _compact(trial_list):
        """把整组图往下挪，让 y=min(y) 对齐 0，减少浪费高度。"""
        min_y = min(p.y for p in trial_list)
        if min_y > 0:
            return [_Packed(p.item, p.x, p.y - min_y, p.w, p.h, p.rotated)
                    for p in trial_list]
        return trial_list

    def _swap_and_move(trial_list):
        """随机扰动：交换两张、挪一张、旋转一张，返回新列表或 None。"""
        n = len(trial_list)
        mode = rng.random()
        new = list(trial_list)
        if mode < 0.4:  # 交换两张的位置（不交换朝向）
            i, j = rng.sample(range(n), 2)
            pi, pj = new[i], new[j]
            new[i] = _Packed(pi.item, pj.x, pj.y, pi.w, pi.h, pi.rotated)
            new[j] = _Packed(pj.item, pi.x, pi.y, pj.w, pj.h, pj.rotated)
        elif mode < 0.7:  # 挪一张到随机位置
            i = rng.randrange(n)
            pi = new[i]
            new[i] = _Packed(pi.item, rng.randint(0, W - pi.w),
                            rng.randint(0, max(0, best_h - pi.h)),
                            pi.w, pi.h, pi.rotated)
        elif mode < 0.9:  # 旋转一张 90°
            i = rng.randrange(n)
            pi = new[i]
            opts = _orient_options(pi)
            if len(opts) > 1:
                ow, oh, rot = opts[1] if opts[0] == (pi.w, pi.h, pi.rotated) else opts[0]
                if pi.x + ow <= W and pi.y + oh <= L:
                    new[i] = _Packed(pi.item, pi.x, pi.y, ow, oh, rot)
                else:
                    return None  # 旋转后越界，跳过
            else:
                return None
        else:  # 把一张挪到随机位置 + 可能旋转
            i = rng.randrange(n)
            pi = new[i]
            opts = _orient_options(pi)
            ow, oh, rot = rng.choice(opts)
            new[i] = _Packed(pi.item, rng.randint(0, max(0, W - ow)),
                            rng.randint(0, max(0, best_h - oh)),
                            ow, oh, rot)
        return new

    # 温度调度：T 从 10cm（1000 units）指数衰减到 0.5cm（50 units）
    T_start = 1000.0  # units ≈ 10cm
    T_end = 50.0      # units ≈ 0.5cm
    # 每个温度做 N 次扰动，温度衰减步长
    iter_per_temp = max(20, min(200, len(roll.placements) * 3))
    total_iters = max(200, int(budget_sec * 200))  # 粗略估算
    decay = (T_end / T_start) ** (1.0 / max(1, total_iters // iter_per_temp))

    T = T_start
    iters = 0
    accepted = 0
    improved = 0

    while time.monotonic() < deadline:
        for _ in range(iter_per_temp):
            if time.monotonic() >= deadline:
                break
            iters += 1
            trial = _swap_and_move(current)
            if trial is None:
                continue
            trial = _compact(trial)
            if not _no_overlap(trial, gap):
                continue
            h_new = _height(trial)
            dh = h_new - current_h
            if dh <= 0 or rng.random() < math.exp(-dh / max(T, 1e-6)):
                current = trial
                current_h = h_new
                accepted += 1
                if h_new < best_h:
                    best_h = h_new
                    best_list = list(trial)
                    improved += 1
        T *= decay
        if T < T_end:
            T = T_end

    if best_h >= roll.used_height:
        return roll
    return _PackResult(best_list, _free_from_placed(best_list, W, L, gap),
                       list(roll.unplaced), best_h)


def _improve_long_small(roll: _PackResult, W: int, L: int, gap: int,
                        budget_sec: float) -> _PackResult:
    """同时撤出长条和后部小图再落位，仅接受完整、合法且更短的排版。"""
    if budget_sec <= 0 or len(roll.placements) < 2:
        return roll
    deadline = time.monotonic() + budget_sec
    rng = random.Random(603)
    best = roll
    current = list(roll.placements)
    while time.monotonic() < deadline:
        longs = [p for p in current if max(p.w, p.h) >= 2 * min(p.w, p.h)
                 and max(p.w, p.h) >= W * 0.65]
        smalls = sorted((p for p in current if p not in longs), key=lambda p: -p.y)
        if not longs or not smalls:
            break
        pick = rng.sample(longs, min(len(longs), rng.randint(1, 3)))
        pool = smalls[:min(len(smalls), 12)]
        pick += rng.sample(pool, min(len(pool), rng.randint(1, 5)))
        selected = {id(p) for p in pick}
        trial = [p for p in current if id(p) not in selected]
        rects = [_ItemRect(p.item, cm_to_units(p.item.actual_w_cm),
                           cm_to_units(p.item.actual_h_cm)) for p in pick]
        if rng.random() < 0.5:
            rng.shuffle(rects)
        else:
            rects.sort(key=lambda r: -(r.w * r.h) * rng.uniform(0.6, 1.4))
        free = _free_from_placed(trial, W, L, gap)
        for ir in rects:
            ok, trial, free = _insert_into(trial, free, ir, W, L, gap,
                                          rng.choice(("bl", "bssf", "baf")))
            if not ok:
                break
        else:
            trial = _compact(trial, W, L, gap)
            height = max(p.y + p.h for p in trial)
            if height >= best.used_height:
                continue
            valid = True
            for i, p in enumerate(trial):
                if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
                    valid = False
                    break
                if any(not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                            p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y)
                       for q in trial[i + 1:]):
                    valid = False
                    break
            if valid:
                current = trial
                best = _PackResult(trial, _free_from_placed(trial, W, L, gap),
                                   list(roll.unplaced), height)
    return best


def _improve_group_exchange(roll: _PackResult, W: int, L: int, gap: int,
                            budget_sec: float) -> _PackResult:
    """把窄长条及一侧贴合的 1~3 张图锁成组，整组换位并全局回填。

    组内相对位置与朝向保持不变，组的位置和其他图的落点同时求解；不会像
    逐张重插那样先拆散组合，也不会把腾出的位置留成碎片。仅接受完整、合法
    且用布严格变短的结果。固定朝向是为了把预算用于整组位置交换，后面的
    整体组合搜索仍可自由旋转所有未锁组图稿。
    """
    if budget_sec <= 0 or len(roll.placements) < 4:
        return roll
    strips = [p for p in roll.placements
              if p.w * 4 <= W and p.h >= 2 * p.w and _is_long_strip(p.w, p.h, W)]
    strips.sort(key=lambda p: (p.w, -p.h, p.item.index))
    claimed = set()
    groups: List[List[int]] = []
    for strip in strips:
        if strip.item.index in claimed:
            continue
        sides = []
        for side in ("left", "right"):
            neighbors = []
            for q in roll.placements:
                if q is strip or q.item.index in claimed:
                    continue
                if side == "left":
                    adjacent = abs(q.x + q.w + gap - strip.x) <= 1
                else:
                    adjacent = abs(strip.x + strip.w + gap - q.x) <= 1
                if adjacent and strip.y <= q.y + q.h / 2 <= strip.y + strip.h:
                    neighbors.append(q)
            neighbors.sort(key=lambda q: (q.y, q.x, q.item.index))
            neighbors = neighbors[:3]
            if neighbors:
                sides.append((sum(q.w * q.h for q in neighbors), neighbors))
        if not sides:
            continue
        # 只锁贴合更充实的一侧；两侧同时锁定会把窄长条变成过宽的刚性块。
        neighbors = max(sides, key=lambda entry: entry[0])[1]
        group = [strip.item.index] + [q.item.index for q in neighbors]
        groups.append(group)
        claimed.update(group)
    if not groups:
        return roll
    return _improve_cpsat(roll, W, L, gap, budget_sec,
                          allow_rotation=False, workers=8,
                          locked_groups=groups)


def _is_long_strip(w: int, h: int, W: int) -> bool:
    mx, mn = max(w, h), min(w, h)
    return mn > 0 and mx >= 2 * mn and mx >= W * 0.65


def _improve_combine_long_gap(roll: _PackResult, W: int, L: int, gap: int,
                              budget_sec: float,
                              long_only: bool = True) -> _PackResult:
    """把已放置的图挪到内部空档中（长条竖放 / 任意图旋转放入），压实后若用布
    严格变短则保留。

    与随机改良（interior/fill/long_small）互补：它们靠大量试排撞组合，低预算
    （如多页模式每页预算被摊薄）下几乎撞不到；本步确定性地挑最大的内部空档，
    把已放置他处的合适图挪进去，若能让本卷用布变短则接受。

    只接受用布严格变短的改动：已放置图集合不变时，用布高度不变则总空白
    （宽×高−已排面积）恒定，挪动空白不省布料，故不做等长挪动，避免无意义
    地重排且绝不会让结果退化。不挪动未排图、不改变页/卷间的图稿分配，因此
    不会影响后续页或后续填充。

    参数 long_only：True 只考虑长条（改良链，专做方块旁塞长条）；False 考虑
    任何已放置图（收尾抛光，捕捉更多缩短机会）。
    """
    if budget_sec <= 0 or len(roll.placements) < 2:
        return roll
    deadline = time.monotonic() + budget_sec
    best = roll
    current = list(roll.placements)
    best_h = max((q.y + q.h for q in current), default=0)

    def legal(ps: List[_Packed]) -> Optional[int]:
        h = max((q.y + q.h for q in ps), default=0)
        if h > L:
            return None
        for i, a in enumerate(ps):
            if a.x < 0 or a.y < 0 or a.x + a.w > W:
                return None
            for b in ps[i + 1:]:
                if not (a.x + a.w + gap <= b.x or b.x + b.w + gap <= a.x or
                        a.y + a.h + gap <= b.y or b.y + b.h + gap <= a.y):
                    return None
        return h

    def is_right_margin(fx: int, fw: int) -> bool:
        return (units_to_cm(fx) + units_to_cm(fw) >= units_to_cm(W) - 0.5
                and units_to_cm(fw) < 6)

    stale = 0
    while time.monotonic() < deadline and stale < 10:
        h_cur = max((q.y + q.h for q in current), default=0)
        if h_cur <= 0:
            break
        free = _free_from_placed(current, W, h_cur, gap)
        gaps = [f for f in free
                if (units_to_cm(f[2]) * units_to_cm(f[3]) >= 500
                    and units_to_cm(f[2]) >= 15 and units_to_cm(f[3]) >= 15
                    and not is_right_margin(f[0], f[2]))]
        gaps.sort(key=lambda f: -(f[2] * f[3]))
        if not gaps:
            break
        improved = False
        for gx, gy, gw, gh in gaps[:12]:
            if time.monotonic() >= deadline:
                break
            cands = []
            for q in current:
                if long_only and not _is_long_strip(q.w, q.h, W):
                    continue
                for w, h, rot in ((q.w, q.h, False), (q.h, q.w, True)):
                    zw, zh, xo, yo = _zone_for(w, h, W, L, gap)
                    if zw <= gw and zh <= gh:
                        cands.append((-(w * h), q, w, h, rot, zw, zh, xo, yo))
                        break
            # 显式按面积排序：元组里含 _Packed 对象，面积相同时若直接 sort()
            # 会退回比较 _Packed，触发 TypeError（同尺寸图批次必现）。
            cands.sort(key=lambda t: t[0])
            for _, obj, w, h, rot, zw, zh, xo, yo in cands[:8]:
                trial = [q for q in current if q is not obj]
                trial.append(_Packed(obj.item, int(round(gx + xo)),
                                     int(round(gy + yo)), w, h, rot))
                trial = _compact(trial, W, L, gap)
                nh = legal(trial)
                if nh is None or nh >= best_h:  # 只接受严格变短，绝不退化
                    continue
                current = trial
                best_h = nh
                improved = True
                break
            if improved:
                break
        if improved:
            best = _PackResult(current, _free_from_placed(current, W, L, gap),
                               list(roll.unplaced), best_h)
            stale = 0
        else:
            stale += 1
    return best


def _improve_shift_right(roll: _PackResult, W: int, L: int, gap: int,
                         budget_sec: float) -> _PackResult:
    """右移长图腾出空档；把周围相关图一起撤出来重排，反复迭代直到无改进。

    核心逻辑：
    1. 找到「挡路型」长图（高度大、位置靠上、y 范围内有其他图跨越）
    2. 将其右移到最大合法位置（不越过右侧同层图）
    3. 把 blocker 周围所有与其 y 重叠或在 blocker 下方且 x 接近的图一起撤出
    4. 对撤出的图做随机序多模式重插，再整体重力压实
    5. 接受改进后继续在新布局上尝试，直到超时或连续无改进
    """
    if budget_sec <= 0 or len(roll.placements) < 2:
        return roll
    deadline = time.monotonic() + budget_sec
    rng = random.Random(557)
    best = roll

    def _safe_shift_right(blocker: _Packed, all_placed: List[_Packed]) -> Optional[int]:
        """返回 blocker 能右移到的最大 x 坐标，移不动返回 None。"""
        right = W - blocker.w
        for q in all_placed:
            if q is blocker:
                continue
            # y 不重叠的不影响水平移动
            if blocker.y + blocker.h + gap <= q.y or q.y + q.h + gap <= blocker.y:
                continue
            # q 在 blocker 右边 → blocker 不能越过它
            if q.x >= blocker.x + blocker.w + gap:
                right = min(right, q.x - gap - blocker.w)
        if right <= blocker.x:
            return None
        return right

    def _find_neighbors(blocker: _Packed, all_placed: List[_Packed],
                        max_remove: int = 14) -> List[_Packed]:
        """找出 blocker 周围应一起重排的图。

        包含：与 blocker y 范围有重叠的所有图、以及 blocker 下方且 x 距离
        blocker 新位置（含右移）较近的图。目的是让腾出的空间被充分利用。
        """
        neighbors = []
        bx0, bx1 = blocker.x, blocker.x + blocker.w
        by0, by1 = blocker.y, blocker.y + blocker.h
        for p in all_placed:
            if p is blocker:
                continue
            px0, px1 = p.x, p.x + p.w
            py0, py1 = p.y, p.y + p.h
            # y 有重叠 → 直接相关（水平方向互相限制）
            y_overlap = py0 < by1 + gap and py1 > by0 - gap
            if y_overlap:
                neighbors.append(p)
                continue
            # 在 blocker 下方且 x 方向距离 blocker 中心不远 → 可能利用腾出的空间上移
            if py0 >= by1 - gap:
                cx = (px0 + px1) / 2
                bcx = (bx0 + bx1) / 2
                if abs(cx - bcx) < max(blocker.w, p.w) * 1.2:
                    neighbors.append(p)
        # 限制数量，优先保留 y 重叠的
        y_overlap_set = set()
        for p in all_placed:
            if p is blocker:
                continue
            py0, py1 = p.y, p.y + p.h
            if py0 < by1 + gap and py1 > by0 - gap:
                y_overlap_set.add(id(p))
        neighbors.sort(key=lambda p: (0 if id(p) in y_overlap_set else 1, p.y))
        return neighbors[:max_remove]

    def _try_variant(current_placed: List[_Packed],
                     shifted_x_map: dict,
                     removed_ids: set,
                     removed_rects: List[_ItemRect]) -> Optional[List[_Packed]]:
        """尝试一种重排变体：blocker 按 shifted_x_map 右移，removed 图按随机序重插。"""
        keep = []
        for p in current_placed:
            if id(p) in removed_ids:
                continue
            new_x = shifted_x_map.get(id(p))
            if new_x is not None:
                keep.append(_Packed(p.item, new_x, p.y, p.w, p.h, p.rotated))
            else:
                keep.append(p)

        # 尝试多种插入序和模式
        trials = [
            sorted(removed_rects, key=lambda r: -(r.w * r.h)),
            sorted(removed_rects, key=lambda r: -max(r.w, r.h)),
            sorted(removed_rects, key=lambda r: -min(r.w, r.h)),
            sorted(removed_rects, key=lambda r: (r.w * r.h, -max(r.w, r.h))),
        ]
        if len(removed_rects) <= 8:
            shuffled = list(removed_rects)
            rng.shuffle(shuffled)
            trials.append(shuffled)

        best_trial = None
        best_trial_height = None
        for seq in trials:
            for mode in ("bssf", "bl", "baf"):
                if time.monotonic() >= deadline:
                    return None
                trial = list(keep)
                free = _free_from_placed(trial, W, L, gap)
                all_ok = True
                for ir in seq:
                    ok, trial, free = _insert_into(trial, free, ir, W, L, gap, mode)
                    if not ok:
                        all_ok = False
                        break
                if not all_ok:
                    continue
                trial = _compact(trial, W, L, gap, rounds=12)
                height = max((p.y + p.h for p in trial), default=0)
                if best_trial is None or height < best_trial_height:
                    best_trial = trial
                    best_trial_height = height
        return best_trial

    def _validate(placements: List[_Packed]) -> bool:
        for i, p in enumerate(placements):
            if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
                return False
            for q in placements[i + 1:]:
                if not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                        p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y):
                    return False
        return True

    stale = 0
    current = list(best.placements)
    while time.monotonic() < deadline and stale < 12:
        # 从当前布局中选择 blocker：优先选「挡路型」
        candidates = sorted(
            current,
            key=lambda p: (-p.h * (1 + 0.5 * (1 if p.y < best.used_height * 0.4 else 0)),
                           p.y)
        )[:8]

        improved = False
        for blocker in candidates:
            if time.monotonic() >= deadline:
                break
            new_x = _safe_shift_right(blocker, current)
            if new_x is None:
                continue

            neighbors = _find_neighbors(blocker, current)
            if not neighbors:
                # 没有邻居要一起重排，单 blocker 右移不会产生新空间
                continue

            removed_ids = {id(p) for p in neighbors}
            removed_rects = [
                _ItemRect(p.item, cm_to_units(p.item.actual_w_cm),
                          cm_to_units(p.item.actual_h_cm))
                for p in neighbors
            ]
            shifted_x_map = {id(blocker): new_x}

            trial = _try_variant(current, shifted_x_map, removed_ids, removed_rects)
            if trial is None or not _validate(trial):
                continue

            height = max(p.y + p.h for p in trial)
            trial_sum = sum(p.y for p in trial)
            best_sum = sum(p.y for p in best.placements)
            if height < best.used_height or (height == best.used_height and trial_sum < best_sum):
                # 接受改进
                best = _PackResult(trial, _free_from_placed(trial, W, L, gap),
                                   list(roll.unplaced), height)
                current = trial
                improved = True
                break

        if improved:
            stale = 0
        else:
            stale += 1

    return best


def _improve_tail(roll: _PackResult, W: int, L: int, gap: int) -> _PackResult:
    """尝试旋转并重排末端少量图稿，仅接受完整且更短的合法结果。"""
    if len(roll.placements) < 2:
        return roll
    original = roll.placements
    tail = sorted(original, key=lambda p: p.y + p.h, reverse=True)
    best = roll
    for count in (2, 3, 4, 6, 8, 10):
        if count > len(tail):
            continue
        removed = tail[:count]
        removed_ids = {id(p) for p in removed}
        keep = [p for p in original if id(p) not in removed_ids]
        rects = [_ItemRect(p.item, cm_to_units(p.item.actual_w_cm),
                           cm_to_units(p.item.actual_h_cm)) for p in removed]
        for order_key in (lambda r: -r.w * r.h,
                          lambda r: -max(r.w, r.h),
                          lambda r: -min(r.w, r.h)):
            for mode in ("bl", "bssf", "baf"):
                trial = list(keep)
                limit = min(L, best.used_height - 1)
                if any(p.y + p.h > limit for p in trial):
                    continue
                free = _free_from_placed(trial, W, limit, gap)
                for ir in sorted(rects, key=order_key):
                    ok, trial, free = _insert_into(trial, free, ir, W, limit, gap, mode)
                    if not ok:
                        break
                else:
                    height = max(p.y + p.h for p in trial)
                    if height >= best.used_height:
                        continue
                    valid = True
                    for i, p in enumerate(trial):
                        if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
                            valid = False
                            break
                        if any(not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                                    p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y)
                               for q in trial[i + 1:]):
                            valid = False
                            break
                    if valid:
                        best = _PackResult(trial, _free_from_placed(trial, W, L, gap),
                                           list(roll.unplaced), height)
    return best


def build_layout(scan: ScanResult, roll_width_cm: float, roll_length_cm: float,
                 gap_cm: float,
                 progress: Optional[Callable[[str], None]] = None,
                 budget_sec: float = 3.0,
                 single_roll: bool = False) -> LayoutResult:
    t0 = time.time()
    deadline_time = t0 + budget_sec if budget_sec > 0 else None

    def _left() -> float:
        """本轮剩余预算；预算关闭时返回 0（各阶段按 0 跳过时间限制）。"""
        if deadline_time is None:
            return 0.0
        return max(0.0, deadline_time - time.time())

    baseline_result = None
    if single_roll and budget_sec > 5.0:
        baseline_result = build_layout(scan, roll_width_cm, roll_length_cm, gap_cm,
                                       progress=progress, budget_sec=5.0, single_roll=True)
    _tls.trials = 0
    W = cm_to_units(roll_width_cm)
    L = cm_to_units(roll_length_cm)
    gap = max(0, cm_to_units(gap_cm))

    excluded = [i for i in scan.items if i.excluded]
    remaining = [i for i in scan.items if not i.excluded]

    warnings: List[str] = []
    for item in excluded:
        warnings.append("已排除：%s（%s）" % (item.filename, item.exclude_reason))

    # 单图超过卷面的直接列为未排
    oversized: List[ImageItem] = []
    candidates: List[ImageItem] = []
    for item in remaining:
        iw, ih = cm_to_units(item.actual_w_cm), cm_to_units(item.actual_h_cm)
        fits = (iw <= W and ih <= L) or (ih <= W and iw <= L)
        if fits:
            candidates.append(item)
        else:
            oversized.append(item)
            warnings.append(
                "单图过大，无法排入：%s（%.2f×%.2fcm，卷宽 %.0fcm）"
                % (item.filename, item.actual_w_cm, item.actual_h_cm, roll_width_cm)
            )

    rolls: List[RollLayout] = []
    names = {"lanes": "车道整带（装满优先）", "lanes_h": "车道整带（压短优先）",
             "maxrects": "填充压实"}

    uniform_fast = False
    if single_roll:
        # 单卷模式：只在当前这一卷内排满，其余全部留给下一卷
        if progress:
            progress("单卷模式：在 %.0f×%.0fcm 内把这一卷排到最满（%d 张）…"
                     % (roll_width_cm, roll_length_cm, len(candidates)))
        rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
                 for i in candidates]
        uniform_fast = bool(rects) and all(r.w == r.h == rects[0].w for r in rects)
        if uniform_fast:
            packed = _pack_uniform_squares(rects, W, L, gap)
        else:
            # 只把约 2/3 预算交给起排/拆解，剩下约 1/3 留给下面的空档压实阶段
            # （只接受更短的布局），否则起排阶段会用光预算、压实阶段没有时间。
            seed_budget = (_left() * 0.68) if budget_sec > 0 else 0.0
            packed = _pack_single_roll(rects, W, L, gap, seed_budget, progress)
        if baseline_result is not None and len(baseline_result.rolls) == 1:
            base_roll = baseline_result.rolls[0]
            base_placements = [_Packed(p.item, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                                       cm_to_units(p.w_cm), cm_to_units(p.h_cm), p.rotated)
                               for p in base_roll.placements]
            base_packed = _PackResult(base_placements, [], [], cm_to_units(base_roll.used_length_cm))
            if (-base_packed.packed_area, -len(base_packed.placements), base_packed.used_height) < \
                    (-packed.packed_area, -len(packed.placements), packed.used_height):
                packed = base_packed
        packed_rolls = [packed] if packed.placements else []
        if not packed_rolls:
            warnings.append("没有可排入的图稿，请检查尺寸与卷宽设置。")
    else:
        if progress:
            progress("正在计算最佳排布（%d 张，多策略比较）…" % len(candidates))
        packed_rolls, no_plan_warn = _choose_multi_rolls(
            candidates, W, L, gap, budget_sec, progress, names, t0)
        if no_plan_warn:
            warnings.append(no_plan_warn)

    for packed in packed_rolls:
        if not uniform_fast:
            packed = _improve_tail(packed, W, L, gap)
        # 为高价值的全局优化（CP-SAT / 整组交换）预留预算，前置的局部改良再按
        # 「剩余时间 − 预留量」封顶。否则 interior / long_small 等会按固定预算
        # 吃满时间，把最强的全局优化器挤到完全没预算——实测一轮 90s 里 CP-SAT
        # 拿不到时间，导致优化后利用率反而低于旧版。
        # 预留只封顶不挪后：给 CP-SAT 一个有意义的下限（约 20% 预算、上限 30s），
        # 给整组交换留少量（约 5%、上限 6s），其余让前置局部改良共享。这样
        # interior / fill / long_small 仍有约 15-25% 预算做暖启动与自身改良，
        # CP-SAT 又不会被饿死；前置阶段提前结束省下的时间会继续让给 CP-SAT。
        # 各阶段都只接受用布严格变短的结果，绝不会退化。
        # 后处理预算分两套：CP-SAT 适用（≤60 张）时启用预留/封顶（防止局部改良
        # 把 CP-SAT 饿死）；>60 张时 CP-SAT 被跳过（>60 项 CP-SAT 扩展性差），
        # 保持原始预算分配，避免大批次利用率回退。
        cpsat_eligible = (not uniform_fast and budget_sec >= 20
                          and 2 <= len(packed.placements) <= 60)
        if cpsat_eligible:
            reserve_group = min(6.0, budget_sec * 0.05)
            reserved = min(30.0, budget_sec * 0.20) + reserve_group

            def _cap(phase_budget: float) -> float:
                return min(phase_budget, max(0.0, _left() - reserved))
        else:
            reserve_group = 0.0

            def _cap(phase_budget: float) -> float:
                return phase_budget

        if not uniform_fast and packed.used_height > 0 and budget_sec > 0:
            packed = _improve_shift_right(packed, W, L, gap,
                                          _cap(min(2.0, budget_sec * 0.3)))
            phase_budget = _interior_search_budget(budget_sec)
            packed = _improve_interior(packed, W, L, gap, _cap(phase_budget))
            packed = _improve_fill(packed, W, L, gap, _cap(phase_budget))
            if cpsat_eligible:
                # long_small 实测常吃满预算却零改进，硬上限压低，把时间让给 CP-SAT
                long_small_budget = _cap(min(4.0, budget_sec * 0.12))
            else:
                long_small_budget = min(10.0, budget_sec * 0.5)
            packed = _improve_long_small(packed, W, L, gap, long_small_budget)
            packed = _improve_combine_long_gap(
                packed, W, L, gap,
                _cap(min(1.5, max(0.15, budget_sec * 0.2))))
            if cpsat_eligible and _left() > 1.0:
                try:
                    from ortools.sat.python import cp_model as _constraint_solver  # noqa: F401
                except ImportError:
                    warnings.append("整体组合搜索不可用：缺少 OR-Tools，已保留其他策略的结果。")
                else:
                    if progress:
                        progress("正在整体组合搜索：图稿可自由组合和旋转…")
                    # 至少拿到预留量；前置阶段若提前结束，剩余时间也让给 CP-SAT
                    # （上限 60s），但始终给整组交换留出 reserve_group。
                    packed = _improve_cpsat(packed, W, L, gap,
                                            min(60.0, max(0.0, _left() - reserve_group)))
            # SA 抛光：在 CP-SAT 精修之后跑，接受短暂变差的跳步来穿越局部最优壁垒。
            # 打包问题的贪心起点（3100-3200cm 区间）靠 CP-SAT 已无法再缩，
            # SA 靠随机扰动+Metropolis 准则常能找到更紧凑的穿插结构。
            if budget_sec >= 3.0 and _left() > 0.5:
                packed = _improve_sa(packed, W, L, gap,
                                     min(15.0, max(0.5, _left() * 0.4)))
        if single_roll:
            remaining_rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
                               for i in candidates]
            packed = _fill_remaining(packed, remaining_rects, W, L, gap)
            if budget_sec > 0:
                packed = _exchange_remaining(packed, remaining_rects, W, L, gap,
                                             min(3.0, _left() * 0.5))
                packed = _exchange_neighborhood(packed, remaining_rects, W, L, gap,
                                                min(3.0, _left() * 0.5))
            # 收尾抛光：此时卷内图稿集合已定，再用任意图确定性找一次能缩短用布的
            # 挪空组合（只接受严格变短，绝不退化）。不超过剩余时间，避免吃掉整组
            # 交换的预留预算。
            packed = _improve_combine_long_gap(packed, W, L, gap,
                                               min(1.0, budget_sec * 0.15, _left()),
                                               long_only=False)
        # 整组交换：CP-SAT 批次用为它预留的量；>60 张用剩余时间。只接受严格缩短。
        if not uniform_fast and packed.used_height > 0 and budget_sec > 0 and _left() > 0.05:
            if cpsat_eligible:
                ge_budget = min(reserve_group, _left())
            else:
                ge_budget = min(15.0, _left())
            packed = _improve_group_exchange(packed, W, L, gap, ge_budget)
        placements = [
            Placement(
                item=p.item,
                x_cm=round(units_to_cm(p.x), 2),
                y_cm=round(units_to_cm(p.y), 2),
                w_cm=round(units_to_cm(p.w), 2),
                h_cm=round(units_to_cm(p.h), 2),
                rotated=p.rotated,
            )
            for p in packed.placements
        ]
        used_cm = round(units_to_cm(packed.used_height), 2)
        free_cm = _free_regions_cm(placements, roll_width_cm, roll_length_cm)
        roll = RollLayout(
            index=len(rolls) + 1,
            width_cm=roll_width_cm,
            max_length_cm=roll_length_cm,
            placements=placements,
            free_rects_cm=free_cm,
            used_length_cm=used_cm,
        )
        rolls.append(roll)
        if progress:
            progress("第 %d 卷：%d 张，用布 %.1fcm，利用率 %.1f%%"
                     % (roll.index, len(placements), used_cm, roll.utilization_used * 100))

    placed_ids = {p.item.index for r in rolls for p in r.placements}
    oversized_ids = {id(i) for i in oversized}
    unplaced: List[ImageItem] = list(oversized)
    unplaced += [i for i in candidates if i.index not in placed_ids]
    for item in unplaced:
        if id(item) not in oversized_ids:
            if single_roll:
                warnings.append("未排入：%s（%.2f×%.2fcm），本卷已排满，留待下一卷"
                                % (item.filename, item.actual_w_cm, item.actual_h_cm))
            else:
                warnings.append("未排入：%s（%.2f×%.2fcm），本批卷面已无合适空档"
                                % (item.filename, item.actual_w_cm, item.actual_h_cm))

    suggestions: List[Suggestion] = []
    for roll in rolls:
        if roll.interior_free_ratio >= 0.03:
            suggestions.extend(_make_suggestions(roll, gap_cm))
    suggestions.sort(key=lambda s: -s.area_cm2)
    suggestions = suggestions[:8]

    for roll in rolls:
        if roll.interior_free_ratio < 0.05:
            continue
        gaps = [g for g in roll.interior_free_rects_cm if min(g[2], g[3]) >= 5.0]
        min_gap = min((min(w, h) for _, _, w, h in gaps), default=0.0)
        min_item = roll.min_placed_side_cm
        msg = ("第 %d 卷卷内空档 %.1f%%（约 %.2f㎡），最窄处约 %.1fcm"
               % (roll.index, roll.interior_free_ratio * 100,
                  roll.interior_free_area_cm2 / 10000.0, min_gap))
        if min_item > 0 and min_gap < min_item - 0.5:
            msg += "；本批最窄图 %.1fcm，窄于它的空档无法用本批图回填" % min_item
        if roll.remaining_length_cm > 1:
            msg += "；卷尾另剩 %.2f m（不计入利用率）" % (roll.remaining_length_cm / 100.0)
        warnings.append(msg)

    # 下界：按已排入图稿计算面积下界与几何下界（仅用于衡量差距，不是可达目标）
    placed_items = [p.item for r in rolls for p in r.placements]
    placed_rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
                    for i in placed_items]
    area_bound, stack_bound, geom_bound = _length_bounds(placed_rects, W, gap)
    if progress and geom_bound > 0:
        progress("面积下界 %.2f m（100%% 理想值，实际不可达；宽图叠放下界 %.2f m）"
                 % (units_to_cm(area_bound) / 100.0, units_to_cm(stack_bound) / 100.0))

    result = LayoutResult(
        folder=scan.folder,
        items=scan.items,
        rolls=rolls,
        unplaced=unplaced,
        excluded=excluded,
        suggestions=suggestions,
        expected_count=scan.expected_count,
        warnings=warnings,
        roll_width_cm=roll_width_cm,
        roll_length_cm=roll_length_cm,
        gap_cm=gap_cm,
        elapsed_sec=time.time() - t0,
        area_bound_length_cm=units_to_cm(area_bound),
        geom_bound_length_cm=units_to_cm(geom_bound),
        search_trials=getattr(_tls, "trials", 0),
        single_roll=single_roll,
    )
    if baseline_result is not None:
        baseline_key = (-baseline_result.packed_area_cm2, -baseline_result.packed_count,
                        baseline_result.total_used_length_cm)
        result_key = (-result.packed_area_cm2, -result.packed_count, result.total_used_length_cm)
        if baseline_key < result_key:
            baseline_result.elapsed_sec = time.time() - t0
            return baseline_result
    return result


def add_fillers(layout: LayoutResult, items: List[ImageItem],
                allow_tail: bool = False) -> LayoutResult:
    """在已用卷面插入补图；原图和原用布长度保持不变。

    allow_tail=True 时，卷内空档放不下的补图可继续排到卷尾剩余，
    并按补图底部延长实际用布（不超过设定卷长）。
    """
    from dataclasses import replace

    rolls = [replace(r, placements=list(r.placements), free_rects_cm=list(r.free_rects_cm))
             for r in layout.rolls]
    gap = max(0, cm_to_units(layout.gap_cm))
    tail_roll = rolls[-1] if (allow_tail and rolls) else None

    def _try_place(roll: RollLayout, item: ImageItem, limit_cm: float,
                   extend: bool) -> bool:
        W = cm_to_units(roll.width_cm)
        L = cm_to_units(limit_cm)
        packed = [_Packed(p.item, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                          cm_to_units(p.w_cm), cm_to_units(p.h_cm), p.rotated)
                  for p in roll.placements]
        free = _free_from_placed(packed, W, L, gap)
        ir = _ItemRect(item, cm_to_units(item.actual_w_cm), cm_to_units(item.actual_h_cm))
        ok, proposed, _ = _insert_into(packed, free, ir, W, L, gap)
        if not ok:
            return False
        p = proposed[-1]
        # 再按真实矩形检查，避免边界裁剪或整数取整造成碰撞。
        if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
            return False
        if any(not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                    p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y)
               for q in packed):
            return False
        roll.placements.append(Placement(item, units_to_cm(p.x), units_to_cm(p.y),
                                         units_to_cm(p.w), units_to_cm(p.h), p.rotated))
        if extend:
            bottom = round(units_to_cm(p.y + p.h), 2)
            if bottom > roll.used_length_cm:
                roll.used_length_cm = bottom
                if layout.page_mode:
                    roll.max_length_cm = bottom
        return True

    unplaced = list(layout.unplaced)
    for item in items:
        inserted = any(_try_place(roll, item, roll.used_length_cm, False) for roll in rolls)
        if not inserted and tail_roll is not None:
            limit = (layout.roll_length_cm if layout.page_mode
                     else max(tail_roll.max_length_cm, tail_roll.used_length_cm))
            inserted = _try_place(tail_roll, item, limit, True)
        if not inserted:
            unplaced.append(item)
    for roll in rolls:
        roll.free_rects_cm = _free_regions_cm(roll.placements, roll.width_cm, roll.max_length_cm)
    suggestions = []
    for roll in rolls:
        if roll.interior_free_ratio >= 0.03:
            suggestions.extend(_make_suggestions(roll, layout.gap_cm))
    suggestions.sort(key=lambda s: -s.area_cm2)
    placed_items = [p.item for r in rolls for p in r.placements]
    placed_rects = [_ItemRect(i, cm_to_units(i.actual_w_cm), cm_to_units(i.actual_h_cm))
                    for i in placed_items]
    area_bound, _, geom_bound = _length_bounds(placed_rects, cm_to_units(layout.roll_width_cm),
                                                cm_to_units(layout.gap_cm))
    return replace(layout, items=list(layout.items) + list(items), rolls=rolls,
                   area_bound_length_cm=units_to_cm(area_bound),
                   geom_bound_length_cm=units_to_cm(geom_bound),
                   unplaced=unplaced, suggestions=suggestions[:8],
                   filler_indices=layout.filler_indices + [i.index for i in items],
                   original_utilization=(layout.original_utilization if layout.original_utilization
                                         is not None else layout.overall_utilization))


def remove_fillers(layout: LayoutResult, indices: List[int]) -> LayoutResult:
    """从当前排版中移除指定补图；原图位置与用布长度保持不变。"""
    from dataclasses import replace

    drop = set(indices)
    if not drop:
        return layout
    rolls = []
    for r in layout.rolls:
        placements = [p for p in r.placements if p.item.index not in drop]
        used = round(max((p.bottom_cm for p in placements), default=0.0), 2)
        # 多页模式只有最后一页按实际用布截断；删掉卷尾补图后同步收回用布长度。
        last_roll = layout.rolls and r.index == layout.rolls[-1].index
        max_len = used if layout.page_mode and last_roll else r.max_length_cm
        rolls.append(replace(r, placements=placements, used_length_cm=used,
                             max_length_cm=max_len,
                             free_rects_cm=_free_regions_cm(
                                 placements, r.width_cm, max_len)))
    filler_indices = [i for i in layout.filler_indices if i not in drop]
    suggestions = []
    for roll in rolls:
        if roll.interior_free_ratio >= 0.03:
            suggestions.extend(_make_suggestions(roll, layout.gap_cm))
    suggestions.sort(key=lambda s: -s.area_cm2)
    placed_rects = [_ItemRect(p.item, cm_to_units(p.item.actual_w_cm),
                              cm_to_units(p.item.actual_h_cm))
                    for r in rolls for p in r.placements]
    area_bound, _, geom_bound = _length_bounds(placed_rects, cm_to_units(layout.roll_width_cm),
                                                cm_to_units(layout.gap_cm))
    return replace(layout,
                   items=[i for i in layout.items if i.index not in drop],
                   rolls=rolls,
                   unplaced=[i for i in layout.unplaced if i.index not in drop],
                   excluded=[i for i in layout.excluded if i.index not in drop],
                   suggestions=suggestions[:8],
                   area_bound_length_cm=units_to_cm(area_bound),
                   geom_bound_length_cm=units_to_cm(geom_bound),
                   filler_indices=filler_indices,
                   original_utilization=(layout.original_utilization if filler_indices else None))


def plan_fillers(layout: LayoutResult, target: float = UTIL_TARGET,
                 chunk_cm: float = 200.0, margin_cm: float = 0.3,
                 max_fillers: int = 12) -> Optional[FillerPlan]:
    """计算补到目标利用率所需的补图尺寸与数量。

    只在「实际用布长度内」的空档里补图：不增加用布长度，可真实抬高利用率；
    卷尾剩余不计入（往卷尾补图会拉长用布，反而拉低利用率）。
    每给出一个尺寸都先用 add_fillers 实际插入验证，保证按建议尺寸补图放得进去。
    """
    W = layout.roll_width_cm
    H = layout.total_used_length_cm
    if not layout.rolls or W <= 0 or H <= 0 or target <= 0:
        return None
    gap = layout.gap_cm
    min_side = 5.0
    base_area = layout.packed_area_cm2
    needed = max(0.0, target * W * H - base_area)
    target_length = base_area / (W * target) if target > 0 else H

    def usable_holes(lay: LayoutResult) -> List[Tuple[float, float]]:
        """按补图实际使用的空闲矩形口径取空档，保证建议尺寸真的能放进。"""
        out: List[Tuple[float, float]] = []
        for roll in lay.rolls:
            wu = cm_to_units(roll.width_cm)
            lu = cm_to_units(roll.used_length_cm)
            gu = max(0, cm_to_units(gap))
            packed = [_Packed(p.item, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                              cm_to_units(p.w_cm), cm_to_units(p.h_cm), p.rotated)
                      for p in roll.placements]
            for (_fx, _fy, fw, fh) in _free_from_placed(packed, wu, lu, gu):
                w = units_to_cm(fw) - gap - margin_cm
                h = units_to_cm(fh) - gap - margin_cm
                if w >= min_side and h >= min_side:
                    out.append((w, h))
        return out

    hole_area = 0.0
    narrow = 0.0
    for r in layout.rolls:
        for (_x, _y, fw, fh) in r.interior_free_rects_cm:
            w, h = fw - gap - margin_cm, fh - gap - margin_cm
            if w >= min_side and h >= min_side:
                hole_area += w * h
            else:
                narrow += max(0.0, w * h)

    specs: List[FillerSpec] = []
    cur = layout
    next_index = max((i.index for i in layout.items), default=0) + 1
    for _ in range(max_fillers):
        if cur.overall_utilization + 1e-9 >= target:
            break
        holes = usable_holes(cur)
        if not holes:
            break
        w, h = max(holes, key=lambda t: t[0] * t[1])
        w = math.floor(w * 10) / 10.0
        h = math.floor(min(h, chunk_cm) * 10) / 10.0
        if w < min_side or h < min_side:
            break
        item = ImageItem(index=next_index, path=layout.folder / ("_filler_%d" % next_index),
                         filename="补图建议 %d" % next_index, width_px=1, height_px=1,
                         dpi_x=150, dpi_y=150, mode="RGB",
                         actual_w_cm=w, actual_h_cm=h)
        nxt = add_fillers(cur, [item])
        if nxt.filler_packed_count <= cur.filler_packed_count:
            break
        specs.append(FillerSpec(w, h, 1, round(w + gap + margin_cm, 2),
                                round(h + gap + margin_cm, 2)))
        cur = nxt
        next_index += 1

    projected = cur.overall_utilization
    max_util = min(1.0, max(projected, (base_area + hole_area) / (W * H)))
    return FillerPlan(
        target=target,
        utilization=layout.overall_utilization,
        used_length_cm=H,
        target_length_cm=target_length,
        needed_area_cm2=needed,
        hole_area_cm2=hole_area,
        narrow_hole_cm2=narrow,
        specs=specs,
        planned_area_cm2=sum(s.area_cm2 for s in specs),
        projected_utilization=projected,
        max_utilization=max_util,
        reaches_target=(needed <= 0 or projected + 1e-9 >= target),
        batch_can_fill=layout.fillable_hole_area_cm2 > 0,
        min_artwork_side_cm=layout.min_artwork_side_cm,
    )
