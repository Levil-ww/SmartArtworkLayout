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
import os
import random
import threading
import time
from dataclasses import dataclass, replace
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

# 可选候选开关：CP-SAT 切割树（两者取优）。默认关闭，验证时可用环境变量开启：
#   set AUTOLAYOUT_CPSAT_CUTTING=1
ENABLE_CPSAT_CUTTING = os.environ.get("AUTOLAYOUT_CPSAT_CUTTING", "").strip() == "1"
# 可选候选开关：长条竖放 + 小图环绕（默认关闭，验证时可用环境变量开启）：
#   set AUTOLAYOUT_SPINE_WRAP=1
# 候选只在更优时进入候选池，关闭时主路径完全不调用，保证零退化。
ENABLE_SPINE_WRAP = os.environ.get("AUTOLAYOUT_SPINE_WRAP", "").strip() == "1"
# 切割树候选的独立预算（秒）：在单卷主流程全部阶段结束后额外运行，
# 不挤占主流程预算，因此开启不会让原有结果变差。
_CPSAT_CUTTING_BUDGET = 10.0

# 归档/复现模式（默认关闭，仅用于验收与问题复现）：
#   set AUTOLAYOUT_DETERMINISTIC=1
# 开启后：
#   - 所有「按墙钟截止」的优化阶段改为按名义预算换算的固定迭代数；
#   - CP-SAT 固定 random_seed、num_search_workers=1，时限改用
#     max_deterministic_time（max_time_in_seconds 仅作安全阀）；
#   - 「剩余预算」按名义值计算，不让真实耗时参与控制流。
# 同一输入多次运行结果逐 placement 一致；代价是耗时可能高于交互模式。
ENABLE_DETERMINISTIC = os.environ.get("AUTOLAYOUT_DETERMINISTIC", "").strip() == "1"
# 归档模式的 CP-SAT 固定种子（沿用排查实验的取值）
_DET_CPSAT_SEED = 20261214
# 归档模式的 CP-SAT 确定性时限：每 1 秒名义预算折合 0.15，夹在 [1, 6] 之间
# （上限沿用 D2 实验值，避免单 worker 在大模型上耗时失控）
_DET_TIME_MIN = 1.0
_DET_TIME_MAX = 6.0


def _det_iters(budget_sec: float, count: int, per_sec: float, cap: int) -> int:
    """归档模式：把名义预算换算成固定迭代次数。

    预算按 0.5 秒量化（消除浮点尾差），再按图稿数折减（图越多单轮越慢），
    因此同一预算 + 同一输入必然得到同一个迭代数，不受机器负载影响。
    """
    q = math.floor(max(0.0, budget_sec) * 2.0 + 0.5) / 2.0
    scale = 20.0 / max(20.0, float(count)) if count > 0 else 1.0
    return max(1, min(cap, int(q * per_sec * scale)))


def _det_time(budget_sec: float) -> float:
    """归档模式：把名义预算换算成 CP-SAT 的确定性时限（按 0.5 秒量化）。"""
    q = math.floor(max(0.0, budget_sec) * 2.0 + 0.5) / 2.0
    return min(_DET_TIME_MAX, max(_DET_TIME_MIN, q * 0.15))


def _det_stop(it: int, cap: Optional[int], deadline: float,
              clock: Callable[[], float] = time.monotonic) -> bool:
    """优化循环停止判定：归档模式看固定迭代数，普通模式看墙钟截止。"""
    if cap is not None:
        return it >= cap
    return clock() >= deadline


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


def _layout_is_valid(roll: Optional["_PackResult"], W: int, L: int, gap: int) -> bool:
    """图稿在卷面内、互不重叠且满足间距。

    优化阶段偶尔会产生看似更短、实际图稿重叠的布局；若把它选为最优，
    出卷守卫只能整张剔除，造成「排了 32 张却只剩 29 张」。所有候选在入选
    前都必须先通过本检查。
    """
    if roll is None:
        return False
    ps = roll.placements
    for i, p in enumerate(ps):
        if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
            return False
        for q in ps[i + 1:]:
            if not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                    p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y):
                return False
    return True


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
               pairing: bool = False,
               spine_priority: bool = False) -> _PackResult:
    _bump_trials()
    free: List[Rect] = [(0, 0, W, L)]
    placed: List[_Packed] = []
    pending = list(order)

    def try_place(ir: _ItemRect) -> bool:
        nonlocal free
        # 长条右侧强制优先：能塞进长条右侧的图强制放那里
        if spine_priority:
            for p in placed:
                if max(p.w, p.h) > W and p.h > p.w:
                    sx = p.x + p.w + gap
                    sw = W - sx
                    sy = p.y
                    sh = p.h
                    if sw <= 0:
                        continue
                    in_strip = [q for q in placed
                                if q.x >= sx and q.y >= sy and q.y + q.h <= sy + sh and q is not p]
                    occupied = sorted([(q.y, q.y + q.h) for q in in_strip])
                    free_intervals = []
                    cur_y = sy
                    for y0, y1 in occupied:
                        if y0 > cur_y:
                            free_intervals.append((cur_y, y0 - cur_y))
                        cur_y = max(cur_y, y1)
                    if cur_y < sy + sh:
                        free_intervals.append((cur_y, sy + sh - cur_y))
                    for w, h, rot in ((ir.w, ir.h, False), (ir.h, ir.w, True)):
                        if w > sw:
                            continue
                        for fy, fh in free_intervals:
                            if h <= fh:
                                zw, zh, xoff, yoff = _zone_for(w, h, W, L, gap)
                                zx, zy = sx - xoff, fy - yoff
                                # 占位区必须仍落在空闲矩形内（按占位区口径比较），
                                # 否则说明这块位置已被别的图占走，不能重复落子。
                                if not any(fx <= zx and fy0 <= zy and
                                           zx + zw <= fx + fw and zy + zh <= fy0 + fh
                                           for fx, fy0, fw, fh in free):
                                    continue
                                # 与「所有」已放图检查间距：只查条带内会漏掉跨越条带
                                # 上下边界的图，正是图稿重叠、最后被出卷守卫剔除的来源。
                                if any(not (sx + w + gap <= q.x or q.x + q.w + gap <= sx or
                                            fy + h + gap <= q.y or q.y + q.h + gap <= fy)
                                       for q in placed):
                                    continue
                                placed.append(_Packed(ir.item, sx, fy, w, h, rot))
                                free = _split_free(free, (zx, zy, zw, zh))
                                return True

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


def _spine_fill_orders(rects: List[_ItemRect], W: int, L: int,
                       gap: int) -> List[List[_ItemRect]]:
    """柱芯-右侧叠放排序：长条图竖放占整行，右侧条带纵向叠放互补宽度的图。

    与 _column_paired_orders 的区别：精确计算每张柱芯右侧条带宽度，
    只挑能塞进该条带的 filler，且 filler 总高度尽量接近柱芯高度。
    这样 MaxRects bl 落点会自然形成「柱芯 + 右侧叠放」的紧凑结构，
    不会把 filler 挤到别处导致结构散架。
    """
    # 柱芯：长边 > 卷宽（必须竖放），短边 <= 卷宽
    spines = []
    for r in rects:
        long_side = max(r.w, r.h)
        short_side = min(r.w, r.h)
        if long_side > W and short_side <= W:
            spines.append(r)
    if not spines:
        return []
    spine_ids = {id(r) for r in spines}
    rest = [r for r in rects if id(r) not in spine_ids]
    if not rest:
        return []

    # 柱芯按高度降序：先排最高的，右侧条带空间最大
    spines.sort(key=lambda r: -max(r.w, r.h))
    orders: List[List[_ItemRect]] = []

    for mode in ("height", "width", "area"):
        remaining = list(rest)
        order: List[_ItemRect] = []
        for spine in spines:
            order.append(spine)
            strip_w = W - min(spine.w, spine.h)  # 右侧条带宽度（units）
            spine_h = max(spine.w, spine.h)       # 柱芯高度（竖放后）
            # 从 remaining 里挑能塞进条带的 filler
            # 条件：某种朝向下宽度 <= strip_w 且高度 <= spine_h
            used_h = 0
            picked = []
            for r in sorted(remaining, key=lambda r: _fill_key(r, mode)):
                if strip_w <= 0:
                    break
                # 检查两种朝向
                best_fit = None
                for w, h in ((r.w, r.h), (r.h, r.w)):
                    if w <= strip_w and h <= spine_h - used_h:
                        # 优先高度大的（填满柱芯）
                        score = h
                        if best_fit is None or score > best_fit[0]:
                            best_fit = (score, w, h)
                if best_fit is not None:
                    picked.append(r)
                    used_h += best_fit[2] + gap
                    if used_h >= spine_h:
                        break
            for r in picked:
                order.append(r)
                remaining.remove(r)
        # 剩余图按面积降序追加
        order.extend(sorted(remaining, key=lambda r: -(r.w * r.h)))
        orders.append(order)
    return orders


def _fill_key(r: _ItemRect, mode: str) -> float:
    if mode == "height":
        return -max(r.w, r.h)
    if mode == "width":
        return -min(r.w, r.h)
    return -(r.w * r.h)


def _pack_spine_pairs(rects: List[_ItemRect], W: int, L: int,
                      gap: int) -> Optional[_PackResult]:
    """长条配对排布：把长条图两两配对并排，右侧空间叠放小图。

    窄长条和宽长条配对，使每对总宽度尽量接近卷宽，右侧空间能利用。
    每对长条占一行（行高=两者最大高度），右侧条带纵向叠放小图。
    配对比率：宽+窄、次宽+次窄... 保证每对都有足够的右侧空间。
    """
    spines = []
    for r in rects:
        long_side = max(r.w, r.h)
        short_side = min(r.w, r.h)
        if long_side > W and short_side <= W:
            spines.append(r)
    if len(spines) < 2:
        return None
    spine_ids = {id(r) for r in spines}
    rest = [r for r in rects if id(r) not in spine_ids]

    # 按短边宽度排序
    spines.sort(key=lambda r: min(r.w, r.h))
    # 配对：最窄 + 最宽，次窄 + 次宽...
    pairs = []
    i, j = 0, len(spines) - 1
    while i < j:
        pairs.append((spines[i], spines[j]))
        i += 1
        j -= 1
    if i == j:
        pairs.append((spines[i], None))

    placed: List[_Packed] = []
    unplaced: List[_ItemRect] = []
    y_cursor = 0

    for a, b in pairs:
        # a 竖放
        aw, ah = min(a.w, a.h), max(a.w, a.h)
        if y_cursor + ah > L:
            unplaced.append(a)
            if b:
                unplaced.append(b)
            continue
        placed.append(_Packed(a.item, 0, y_cursor, aw, ah, a.w > a.h))

        row_h = ah
        x_next = aw + gap
        if b is not None:
            bw, bh = min(b.w, b.h), max(b.w, b.h)
            if x_next + bw <= W and y_cursor + bh <= L:
                placed.append(_Packed(b.item, x_next, y_cursor, bw, bh, b.w > b.h))
                row_h = max(row_h, bh)
                x_next += bw + gap
            else:
                unplaced.append(b)

        # 右侧条带
        strip_w = W - x_next
        strip_remaining = row_h
        fillers = []
        for r in sorted(rest, key=lambda r: -(r.w * r.h)):
            if strip_remaining <= 0:
                break
            best = None
            for w, h in ((r.w, r.h), (r.h, r.w)):
                if w <= strip_w and h <= strip_remaining:
                    score = w * h
                    if best is None or score > best[0]:
                        best = (score, w, h)
            if best is not None:
                _, w, h = best
                fillers.append((r, w, h))
                strip_remaining -= h + gap

        fy = y_cursor
        for r, w, h in fillers:
            placed.append(_Packed(r.item, x_next, fy, w, h, r.w != w))
            fy += h + gap
            rest.remove(r)

        y_cursor += row_h + gap

    # 剩余图 MaxRects 插入
    if rest:
        free = _free_from_placed(placed, W, L, gap)
        for r in sorted(rest, key=lambda r: -(r.w * r.h)):
            ok, placed, free = _insert_into(placed, free, r, W, L, gap, "bl")
            if not ok:
                unplaced.append(r)

    used = max((p.y + p.h for p in placed), default=0)
    if not placed:
        return None
    return _PackResult(placed, _free_from_placed(placed, W, L, gap),
                       unplaced, used)


def _pack_spine_fill(rects: List[_ItemRect], W: int, L: int,
                     gap: int) -> Optional[_PackResult]:
    """柱芯-右侧叠放：直接按列排布，不依赖 MaxRects 贪心落点。

    每张长条图（长边>W）竖放占一行，右侧条带纵向叠放互补宽度的图。
    柱芯按高度降序排列，每张柱芯独占一行高度，右侧条带尽量填满。
    返回 None 表示此策略不适用（无柱芯或排不下）。
    """
    spines = []
    for r in rects:
        long_side = max(r.w, r.h)
        short_side = min(r.w, r.h)
        if long_side > W and short_side <= W:
            spines.append(r)
    if not spines:
        return None
    spine_ids = {id(r) for r in spines}
    rest = [r for r in rects if id(r) not in spine_ids]
    if not rest:
        return None

    spines.sort(key=lambda r: -max(r.w, r.h))
    placed: List[_Packed] = []
    unplaced: List[_ItemRect] = []
    y_cursor = 0

    for spine in spines:
        sw = min(spine.w, spine.h)   # 竖放宽度
        sh = max(spine.w, spine.h)   # 竖放高度
        if y_cursor + sh > L:
            unplaced.append(spine)
            continue
        # 竖放 spine
        placed.append(_Packed(spine.item, 0, y_cursor, sw, sh, spine.w > spine.h))
        strip_w = W - sw - gap       # 右侧条带宽度
        strip_x = sw + gap
        strip_y = y_cursor
        strip_remaining = sh

        # 在条带里纵向叠放 filler
        fillers = []
        for r in sorted(rest, key=lambda r: -(r.w * r.h)):
            if strip_remaining <= 0:
                break
            # 两种朝向都试
            best = None
            for w, h in ((r.w, r.h), (r.h, r.w)):
                if w <= strip_w and h <= strip_remaining:
                    score = w * h  # 面积最大优先
                    if best is None or score > best[0]:
                        best = (score, w, h)
            if best is not None:
                _, w, h = best
                fillers.append((r, w, h))
                strip_remaining -= h + gap

        fy = strip_y
        for r, w, h in fillers:
            placed.append(_Packed(r.item, strip_x, fy, w, h, r.w != w))
            fy += h + gap
            rest.remove(r)

        y_cursor += sh + gap

    # 剩余图用 MaxRects 追加
    if rest:
        free = _free_from_placed(placed, W, L, gap)
        for r in sorted(rest, key=lambda r: -(r.w * r.h)):
            ok, placed, free = _insert_into(placed, free, r, W, L, gap, "bl")
            if not ok:
                unplaced.append(r)

    used = max((p.y + p.h for p in placed), default=0)
    if not placed:
        return None
    return _PackResult(placed, _free_from_placed(placed, W, L, gap),
                       unplaced, used)


def _build_spine_bands(spines: List[_ItemRect], W: int, gap: int,
                       variant: str,
                       rng: Optional[random.Random] = None
                       ) -> List[List[_ItemRect]]:
    """把必须竖放的长条分组为若干横向带，每条带的宽度尽量凑满卷宽。"""
    remaining = sorted(spines, key=lambda r: (-max(r.w, r.h), -min(r.w, r.h)))
    bands: List[List[_ItemRect]] = []
    while remaining:
        base = remaining.pop(0)          # 剩余长条中最高的作为带基准
        band_h = max(base.w, base.h)
        used_w = min(base.w, base.h)
        band = [base]
        while True:
            pick = None
            pick_score = None
            for i, r in enumerate(remaining):
                rw, rh = min(r.w, r.h), max(r.w, r.h)
                if used_w + gap + rw > W:
                    continue
                step = band_h - rh          # 矮条下方台阶高度
                new_w = used_w + gap + rw
                if variant == "width":
                    score = (-new_w, step, -rh)          # 宽度凑得最满
                elif variant == "height":
                    score = (step, -new_w, -rh)          # 高度最接近
                else:
                    score = ((W - new_w) * band_h + step * rw, step)
                if rng is not None:
                    score = (score[0] + rng.uniform(0.0, W * 0.02),) + score[1:]
                if pick_score is None or score < pick_score:
                    pick_score = score
                    pick = i
            if pick is None:
                break
            r = remaining.pop(pick)
            band.append(r)
            used_w += gap + min(r.w, r.h)
        bands.append(band)
    return bands


def _assemble_spine_bands(bands: List[List[_ItemRect]],
                          rest_all: List[_ItemRect],
                          W: int, L: int,
                          gap: int) -> Optional[_PackResult]:
    """按带摆放长条，带内台阶/右侧条带用其余图回填，带下方排剩余图。"""
    placed: List[_Packed] = []
    unused = list(rest_all)
    y = 0
    for band in bands:
        band_h = max(max(r.w, r.h) for r in band)
        if y + band_h > L:
            return None
        local: List[_Packed] = []
        x = 0
        for r in band:
            sw, sh = min(r.w, r.h), max(r.w, r.h)
            local.append(_Packed(r.item, x, 0, sw, sh, r.w > r.h))
            x += sw + gap
        # 带内回填：以带高为卷长口径算空闲区，台阶与右侧条带都能落子
        filled = list(local)
        free = _free_from_placed(filled, W, band_h, gap)
        for ir in sorted(unused, key=lambda r: -(r.w * r.h)):
            _ok, filled, free = _insert_into(filled, free, ir, W, band_h, gap, "bssf")
        for p in filled:
            placed.append(_Packed(p.item, p.x, p.y + y, p.w, p.h, p.rotated))
        used_ids = {id(p.item) for p in filled}
        unused = [r for r in unused if id(r.item) not in used_ids]
        y += band_h + gap

    # 带下方排剩余图：换多种顺序与落点评分，取排入最多、用布最短者
    best = None
    best_key = None
    for keyf in (lambda r: -(r.w * r.h), lambda r: -max(r.w, r.h),
                 lambda r: -min(r.w, r.h)):
        for mode in ("bl", "bssf", "baf"):
            trial = list(placed)
            free = [(0, y, W, L - y)]
            left: List[_ItemRect] = []
            for ir in sorted(unused, key=keyf):
                ok, trial, free = _insert_into(trial, free, ir, W, L, gap, mode)
                if not ok:
                    left.append(ir)
            used = max((p.y + p.h for p in trial), default=0)
            key = (-len(trial), used)
            if best_key is None or key < best_key:
                best_key = key
                best = (trial, left)
    if best is None:
        return None
    trial, left = best
    trial = _compact(trial, W, L, gap)
    used = max((p.y + p.h for p in trial), default=0)
    return _PackResult(trial, _free_from_placed(trial, W, L, gap), left, used)


def _pack_spine_bands(rects: List[_ItemRect], W: int, L: int,
                      gap: int) -> Optional[_PackResult]:
    """长条「高度相近 + 宽度凑满」分组带排布。

    必须竖放的长条按高度降序、用宽度互补的长条凑成接近满卷宽的横向带，
    避免顶部只放得下一两根长条、右侧留下竖向贯穿大空洞的低效结构；
    带内矮条下方台阶与右侧剩余条带用其余图回填，带下方再排剩余图。
    """
    spines = [r for r in rects
              if max(r.w, r.h) > W and min(r.w, r.h) <= W]
    if len(spines) < 2:
        return None
    spine_ids = {id(r) for r in spines}
    rest_all = [r for r in rects if id(r) not in spine_ids]
    if not rest_all:
        return None

    best = None
    best_key = None
    rng = random.Random(20261211)
    trials = [("width", None), ("height", None), ("score", None),
              ("width", rng), ("height", rng), ("score", rng),
              ("width", rng), ("score", rng)]
    for variant, rand in trials:
        bands = _build_spine_bands(spines, W, gap, variant, rand)
        res = _assemble_spine_bands(bands, rest_all, W, L, gap)
        if res is None or not res.placements:
            continue
        key = (-len(res.placements), -res.packed_area, res.used_height)
        if best_key is None or key < best_key:
            best_key = key
            best = res
    return best


def _expand_spine_block(children, block_w: int, block_h: int,
                        x: int, y: int, rotated: bool) -> List[_Packed]:
    """Expand a block, applying the same 90-degree rotation as the exporter."""
    if rotated and any(child_rot for _, _, _, _, _, child_rot in children):
        raise ValueError("不能对已旋转图稿的组合块再次旋转")
    result = []
    for rect, bx, by, w, h, child_rot in children:
        if rotated:
            result.append(_Packed(rect.item, x + by, y + block_w - bx - w,
                                  h, w, True))
        else:
            result.append(_Packed(rect.item, x + bx, y + by, w, h, child_rot))
    return result


def _pack_spine_hybrid(rects: List[_ItemRect], W: int, L: int,
                       gap: int) -> Optional[_PackResult]:
    """混合策略：长条配对作为虚拟块参与 MaxRects，其余图自由穿插。

    1. 长条图按高度排序，高度接近的（差<30cm）两两配对
    2. 每对长条组成虚拟块：宽=w1+w2+gap，高=max(h1,h2)
    3. 虚拟块内部右侧条带预填小图（宽度<=条带宽，高度<=块高）
    4. 虚拟块和其余图一起用 MaxRects 排布
    5. 展开虚拟块得到实际排布
    """
    spines = []
    for r in rects:
        long_side = max(r.w, r.h)
        short_side = min(r.w, r.h)
        if long_side > W and short_side <= W:
            spines.append(r)
    if len(spines) < 2:
        return None
    spine_ids = {id(r) for r in spines}
    rest = [r for r in rects if id(r) not in spine_ids]

    # 按高度排序，高度接近的配对
    spines.sort(key=lambda r: max(r.w, r.h))
    pairs = []
    used = set()
    for i, a in enumerate(spines):
        if i in used:
            continue
        ah = max(a.w, a.h)
        best_j = None
        best_diff = None
        for j in range(i + 1, len(spines)):
            if j in used:
                continue
            b = spines[j]
            bh = max(b.w, b.h)
            diff = abs(ah - bh)
            # 高度差 < 30cm 且总宽度 <= W
            aw = min(a.w, a.h)
            bw = min(b.w, b.h)
            if diff <= 3000 and aw + bw + gap <= W:  # 3000 units = 30cm
                if best_diff is None or diff < best_diff:
                    best_diff = diff
                    best_j = j
        if best_j is not None:
            pairs.append((a, spines[best_j]))
            used.add(i)
            used.add(best_j)

    # 未配对的长条
    unpaired = [spines[i] for i in range(len(spines)) if i not in used]

    if not pairs:
        return None

    # 构造虚拟块：每对长条 + 右侧预填小图
    virtual_blocks = []  # (block_w, block_h, [(item, x, y, w, h, rot), ...])
    block_spine_ids = set()
    for a, b in pairs:
        aw, ah = min(a.w, a.h), max(a.w, a.h)
        bw, bh = min(b.w, b.h), max(b.w, b.h)
        block_w = aw + bw + gap
        block_h = max(ah, bh)
        block_spine_ids.add(id(a))
        block_spine_ids.add(id(b))

        # 块内排布：a 在左，b 在右
        items_in_block = [
            (a, 0, 0, aw, ah, a.w > a.h),
            (b, aw + gap, 0, bw, bh, b.w > b.h),
        ]

        # 右侧条带预填小图
        strip_w = W - block_w - gap
        if strip_w > 500:  # 条带宽 > 5cm 才填
            strip_x = block_w + gap
            strip_remaining = block_h
            # 从 rest 里挑能塞进的
            fillers = []
            for r in sorted(rest, key=lambda r: -(r.w * r.h)):
                if id(r) in block_spine_ids:
                    continue
                if strip_remaining <= 0:
                    break
                best_fit = None
                for w, h in ((r.w, r.h), (r.h, r.w)):
                    if w <= strip_w and h <= strip_remaining:
                        score = w * h
                        if best_fit is None or score > best_fit[0]:
                            best_fit = (score, w, h)
                if best_fit is not None:
                    _, w, h = best_fit
                    fillers.append((r, w, h))
                    strip_remaining -= h + gap

            fy = 0
            for r, w, h in fillers:
                items_in_block.append((r, strip_x, fy, w, h, r.w != w))
                fy += h + gap
                block_spine_ids.add(id(r))
            if fillers:
                block_w = max(block_w, strip_x + max(w for _, w, _ in fillers))

        virtual_blocks.append((block_w, block_h, items_in_block))

    # 未配对长条也作为虚拟块（单张）
    for s in unpaired:
        sw, sh = min(s.w, s.h), max(s.w, s.h)
        virtual_blocks.append((sw, sh, [(s, 0, 0, sw, sh, s.w > s.h)]))
        block_spine_ids.add(id(s))

    # 其余图（未被块占用的）
    other_rects = [r for r in rest if id(r) not in block_spine_ids]

    # 把虚拟块当作特殊 item 参与 MaxRects
    # 用一个简单的策略：虚拟块按面积降序，和其他图交替
    all_items = []
    for bw, bh, items_in_block in virtual_blocks:
        # 创建虚拟 item
        class _VirtualItem:
            def __init__(self, w, h, items):
                self.w = w
                self.h = h
                self.items = items
                self.index = -1
        vi = _VirtualItem(bw, bh, items_in_block)
        all_items.append((vi, bw, bh))

    # 按面积降序排
    all_items.sort(key=lambda x: -(x[1] * x[2]))
    other_rects.sort(key=lambda r: -(r.w * r.h))

    # 交替：虚拟块, 其他图×3, 虚拟块, ...
    order = []
    vi_idx = 0
    oi_idx = 0
    while vi_idx < len(all_items) or oi_idx < len(other_rects):
        if vi_idx < len(all_items):
            order.append(all_items[vi_idx])
            vi_idx += 1
        for _ in range(3):
            if oi_idx < len(other_rects):
                order.append(other_rects[oi_idx])
                oi_idx += 1

    # 用 MaxRects 排布
    placed: List[_Packed] = []
    free: List[Rect] = [(0, 0, W, L)]

    for item in order:
        if isinstance(item, tuple) and len(item) == 3:
            # 虚拟块
            vi, bw, bh = item
            # 找最佳落点
            best = None
            best_score = None
            orientations = [(bw, bh, False)]
            if not any(child_rot for _, _, _, _, _, child_rot in vi.items):
                orientations.append((bh, bw, True))
            for w, h, block_rotated in orientations:
                if w > W or h > L:
                    continue
                zw, zh, xoff, yoff = _zone_for(w, h, W, L, gap)
                for fr in free:
                    fx, fy, fw, fh = fr
                    if zw > fw or zh > fh:
                        continue
                    dw, dh = fw - zw, fh - zh
                    score = (fy, fx, min(dw, dh), max(dw, dh))
                    if best_score is None or score < best_score:
                        best_score = score
                        best = (fx, fy, w, h, zw, zh, xoff, yoff, block_rotated)
            if best is None:
                # 块放不下，展开为单张
                for r, _, _, _, _, _ in vi.items:
                    ok, placed, free = _insert_into(placed, free, r, W, L, gap, "bl")
                continue
            fx, fy, w, h, zw, zh, xoff, yoff, block_rotated = best
            # 展开块内图
            placed.extend(_expand_spine_block(vi.items, bw, bh,
                                              int(round(fx + xoff)),
                                              int(round(fy + yoff)), block_rotated))
            free = _split_free(free, (fx, fy, zw, zh))
        else:
            # 普通图
            ok, placed, free = _insert_into(placed, free, item, W, L, gap, "bl")

    used = max((p.y + p.h for p in placed), default=0)
    if not placed:
        return None
    placed_ids = {id(p.item) for p in placed}
    unplaced = [r for r in rects if id(r.item) not in placed_ids]
    return _PackResult(placed, _free_from_placed(placed, W, L, gap), unplaced, used)


def _improve_spine_backfill(roll: _PackResult, W: int, L: int,
                            gap: int, budget_sec: float) -> _PackResult:
    """长条右侧空档回填：把后面的图移到长条右侧空档，减少总用布。

    扫描所有竖放长条图（长边>W），计算其右侧空档矩形，尝试把
    y 坐标大于长条底部的图移入这些空档。仅接受用布严格变短的结果。
    """
    if budget_sec <= 0 or len(roll.placements) < 4:
        return roll
    deadline = time.monotonic() + budget_sec
    best = roll
    current = list(roll.placements)

    # 找出所有竖放长条图
    spines = [p for p in current if max(p.w, p.h) > W and p.h > p.w]
    if not spines:
        return roll

    rng = random.Random(777)

    while time.monotonic() < deadline:
        # 随机选一张长条图
        spine = rng.choice(spines)
        spine_bottom = spine.y + spine.h
        spine_right = spine.x + spine.w

        # 计算长条右侧空档（简化：右侧矩形区域）
        strip_x = spine_right + gap
        strip_w = W - strip_x
        strip_y = spine.y
        strip_h = spine.h

        if strip_w <= 0:
            continue

        # 找出在长条右侧条带内的已排图
        in_strip = [p for p in current
                    if p.x >= strip_x and p.y >= strip_y
                    and p.y + p.h <= strip_y + strip_h
                    and p is not spine]
        # 条带内已被占用的 y 区间
        occupied = []
        for p in in_strip:
            occupied.append((p.y, p.y + p.h))
        occupied.sort()

        # 计算条带内的空闲 y 区间
        free_intervals = []
        cur_y = strip_y
        for y0, y1 in occupied:
            if y0 > cur_y:
                free_intervals.append((cur_y, y0 - cur_y))
            cur_y = max(cur_y, y1)
        if cur_y < strip_y + strip_h:
            free_intervals.append((cur_y, strip_y + strip_h - cur_y))

        if not free_intervals:
            continue

        # 找出可以移动的图：y 坐标大于长条底部 且 能塞进某个空档
        movable = [p for p in current
                   if p.y >= spine_bottom and p is not spine
                   and p not in in_strip]
        if not movable:
            continue

        # 随机选几张尝试移动
        rng.shuffle(movable)
        moved = []
        for p in movable[:8]:
            # 尝试两种朝向
            for w, h in ((p.w, p.h), (p.h, p.w)):
                if w > strip_w:
                    continue
                # 找一个能塞进的空档
                for fy, fh in free_intervals:
                    if h <= fh:
                        # 检查是否与条带内其他图重叠
                        overlap = False
                        for q in in_strip:
                            if not (fy + h + gap <= q.y or q.y + q.h + gap <= fy):
                                overlap = True
                                break
                        if not overlap:
                            moved.append((p, strip_x, fy, w, h))
                            # 更新空档
                            free_intervals = [(y, hh) for y, hh in free_intervals
                                              if not (y == fy and hh == fh)]
                            free_intervals.append((fy + h + gap, fh - h - gap))
                            free_intervals = [(y, hh) for y, hh in free_intervals if hh > 0]
                            break
                if moved and moved[-1][0] is p:
                    break

        if not moved:
            continue

        # 构造新排布
        moved_ids = {id(p) for p, _, _, _, _ in moved}
        trial = [p for p in current if id(p) not in moved_ids]
        for p, nx, ny, nw, nh in moved:
            trial.append(_Packed(p.item, nx, ny, nw, nh, p.w != nw))

        trial = _compact(trial, W, L, gap)
        height = max((p.y + p.h for p in trial), default=0)
        if height < best.used_height:
            # 验证无重叠无越界
            valid = True
            for i, p in enumerate(trial):
                if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
                    valid = False
                    break
                for q in trial[i+1:]:
                    if not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                            p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y):
                        valid = False
                        break
                if not valid:
                    break
            if valid:
                current = trial
                best = _PackResult(trial, _free_from_placed(trial, W, L, gap),
                                   list(roll.unplaced), height)
                # 更新 spine 列表（位置可能变了）
                spines = [p for p in current if max(p.w, p.h) > W and p.h > p.w]

    return best


def _pack_roll_top(rects: List[_ItemRect], W: int, L: int, gap: int,
                   roll_index: int, top: int = 1,
                   seed_off: int = 0, effort: float = 1.0,
                   deadline: Optional[float] = None,
                   spine_trials: bool = True) -> List[_PackResult]:
    """多排序 × 多落点评分 × 确定性随机重启，返回最优的前 top 种方案。

    排序键为（排入面积大、用布短、张数多）。前几种方案用于整批的滚动前瞻：
    同样长度下，留下的图更少/更规整，后续卷才能更短。
    deadline（time.time()）到达后停止随机重启，只保留已找到的方案，避免
    超出调用方的搜索预算；确定性的少量排序始终会试，保证有可用结果。
    """
    found: List[_PackResult] = []
    by_items = {}
    _trials = [0]

    def consider(result):
        if result is None or not result.placements:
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

    def _trial(*args, **kwargs):
        # 截止时间到达后停止启动新的试排，避免超出调用方预算；
        # 但至少跑一次确定性试排，保证有可用结果。
        if _trials[0] >= 1 and deadline is not None and time.time() > deadline:
            return None
        _trials[0] += 1
        return _pack_once(*args, **kwargs)

    # 确定性结构候选数量有限，始终完整试完，不按 deadline 截断：
    # 否则同一预算下机器越快/负载不同会漏掉固定结构，结果不可复现且变差。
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

    # 柱芯-右侧叠放候选：多卷规划阶段关闭，避免这些确定性构造挤占随机
    # 重启的探索时间、改变跨卷装法选择；单卷路径仍完整使用。
    if spine_trials:
        # 柱芯-右侧叠放：直接列排布，不依赖 MaxRects 贪心落点
        consider(_pack_spine_fill(rects, W, L, gap))
        # 长条配对：窄+宽配对并排，右侧空间叠放小图
        consider(_pack_spine_pairs(rects, W, L, gap))
        # 混合策略：长条配对作为虚拟块参与 MaxRects
        consider(_pack_spine_hybrid(rects, W, L, gap))

        # 柱芯-右侧叠放排序：精确匹配长条右侧条带宽度，filler 高度填满柱芯
        for sf_order in _spine_fill_orders(rects, W, L, gap):
            consider(_pack_once(W, L, gap, sf_order, "bl", rot_pref=False))
            consider(_pack_once(W, L, gap, sf_order, "bssf", rot_pref=False))

        # 长条右侧强制优先：仅在确定性排序里试，避免随机重启退化
        consider(_pack_once(W, L, gap, _orders(rects, roll_index, seed_off)[0], "bl", spine_priority=True))

        # 长条竖放 + 小图全局环绕候选（默认关闭）
        for wrap in _spine_wrap_candidates(rects, W, L, gap, deadline):
            consider(wrap)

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
        consider(_trial(W, L, gap, o, mode, rot_pref=pref,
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
               deadline: Optional[float] = None,
               spine_trials: bool = True) -> _PackResult:
    """取本卷最优的一种排布。"""
    return _pack_roll_top(rects, W, L, gap, roll_index, top=1,
                          seed_off=seed_off, effort=effort,
                          deadline=deadline, spine_trials=spine_trials)[0]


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


def _pack_dynamic_once(rects: List[_ItemRect], W: int, L: int, gap: int,
                       mode: str, rng: Optional[random.Random] = None,
                       top_k: int = 1) -> _PackResult:
    """每步联合选择剩余图稿、朝向和空档，而不是先固定图稿顺序。"""
    _bump_trials()
    from bisect import bisect_right
    # Pad right/bottom only so exact pairs share one gap.
    pairing = mode in ("pair", "balance", "bridge", "bottom")
    pad = gap if pairing else 0
    free: List[Rect] = [(0, 0, W + pad, L + pad)]
    placed: List[_Packed] = []
    pending = list(rects)
    used = 0
    top_k = max(1, top_k)
    while pending:
        choices = []
        if pairing:
            widths = sorted((a + gap, i) for i, r in enumerate(pending)
                            for a, b in ((r.w, r.h), (r.h, r.w)) if a <= W and b <= L)
        for rect_index, ir in enumerate(pending):
            for w, h, rotated in ((ir.w, ir.h, False), (ir.h, ir.w, True)):
                if w > W or h > L:
                    continue
                if pairing:
                    zw, zh, xoff, yoff = w + gap, h + gap, 0, 0
                else:
                    zw, zh, xoff, yoff = _zone_for(w, h, W, L, gap)
                for fx, fy, fw, fh in free:
                    if zw > fw or zh > fh:
                        continue
                    dw, dh = fw - zw, fh - zh
                    new_used = max(used, int(round(fy + yoff + h)))
                    area = w * h
                    if pairing:
                        k = bisect_right(widths, (dw, len(pending))) - 1
                        while k >= 0 and widths[k][1] == rect_index:
                            k -= 1
                        slack = dw - widths[k][0] if k >= 0 else dw
                        # Keep the original pair score alongside alternatives that
                        # favor tight pockets, wider anchors or long vertical pieces.
                        if mode == "balance":
                            score = (new_used > used, fy, slack + min(dw, dh)//8, -area, fx)
                        elif mode == "bridge":
                            score = (fy, slack + dw//12, -area, fx)
                        elif mode == "bottom":
                            score = (fy, slack, -h, dw, fx)
                        else:
                            score = (new_used > used, fy, slack, dw, -area, fx)
                    elif mode == "bssf":
                        score = (min(dw, dh), max(dw, dh), new_used, -area, fy, fx)
                    elif mode == "baf":
                        score = (dw * dh, min(dw, dh), new_used, -area, fy, fx)
                    elif mode == "height":
                        score = (new_used, dw * dh, -area, fy, fx)
                    elif mode == "fill":
                        score = (new_used > used, -area, dw * dh, new_used, fy, fx)
                    elif mode == "fill_fit":
                        score = (new_used > used, min(dw, dh), -area,
                                 new_used, max(dw, dh), fy, fx)
                    elif mode == "long":
                        score = (new_used > used, -max(w, h), -area,
                                 min(dw, dh), new_used, fy, fx)
                    elif mode == "long_fill":
                        score = (-max(w, h), new_used, min(dw, dh), -area, fy, fx)
                    else:
                        raise ValueError("未知动态排布评分：%s" % mode)
                    score += (1 if rotated else 0, ir.item.index)
                    candidate = (rect_index, ir, fx, fy, w, h, rotated,
                                 zw, zh, xoff, yoff)
                    if len(choices) < top_k:
                        choices.append((score, candidate))
                        choices.sort(key=lambda choice: choice[0])
                    elif score < choices[-1][0]:
                        choices[-1] = (score, candidate)
                        choices.sort(key=lambda choice: choice[0])
        if not choices:
            break
        pick = 0
        if rng is not None and len(choices) > 1:
            pick = rng.choices(range(len(choices)),
                               weights=[0.62, 0.25, 0.09, 0.04][:len(choices)])[0]
        (rect_index, ir, fx, fy, w, h, rotated,
         zw, zh, xoff, yoff) = choices[pick][1]
        x, y = int(round(fx + xoff)), int(round(fy + yoff))
        placed.append(_Packed(ir.item, x, y, w, h, rotated))
        free = _split_free(free, (fx, fy, zw, zh))
        used = max(used, y + h)
        pending.pop(rect_index)
    placed = _compact(placed, W, L, gap)
    used = max((p.y + p.h for p in placed), default=0)
    return _PackResult(placed, [], pending, used)


def _pack_dynamic_pages(rects: List[_ItemRect], W: int, L: int, gap: int,
                        budget_sec: float, alternatives=None) -> Optional[List[_PackResult]]:
    """动态选图的多起点整批候选，按真实分页物料而非各页高度和选优。"""
    if not rects:
        return []
    best = None
    best_key = None
    families = {}

    def run(mode: str, rng: Optional[random.Random], top_k: int):
        nonlocal best, best_key
        pending = list(rects)
        pages = []
        while pending and len(pages) < len(rects):
            page_top_k = rng.choice((2, 3, 4)) if mode == "long_fill" and rng is not None else top_k
            page = _pack_dynamic_once(pending, W, L, gap, mode, rng, page_top_k)
            if not page.placements:
                return
            pages.append(page)
            pending = page.unplaced
        if pending or not pages:
            return
        if any(not _layout_is_valid(page, W, L, gap) for page in pages):
            return
        material = (len(pages) - 1) * L + pages[-1].used_height
        key = (material, sum(page.used_height for page in pages))
        if alternatives is not None:
            family = mode in ("balance", "bridge", "bottom")
            if family not in families or key < families[family][0]:
                families[family] = key, pages
        if best_key is None or key < best_key:
            best_key = key
            best = pages

    for mode in ("bssf", "baf", "height", "fill", "fill_fit", "long", "long_fill"):
        run(mode, None, 1)
    for mode in ("pair", "balance", "bridge", "bottom"):
        run(mode, None, 1)

    # 固定试验数而非按截止时间截断，保证同输入、同预算的结果可复现。
    # 大图批按 n² 缩减试验数，避免联合选点的计算量随批大小失控。
    size_cap = max(24, min(320, 320 * 66 * 66 // max(1, len(rects) ** 2)))
    trials = min(int(max(0.0, budget_sec) * 40), size_cap)
    for trial in range(trials):
        rng = random.Random(20261209 + trial * 7919)
        mode = rng.choices(("bssf", "baf", "height", "fill_fit"),
                           weights=(0.45, 0.25, 0.15, 0.15))[0]
        run(mode, rng, rng.choice((1, 2, 2, 3, 3, 4)))
    # 在全批范围内扰动选图、位置和朝向，保留真实分页物料更省的合法方案。
    long_fill_trials = min(int(max(0.0, budget_sec) * 4), size_cap, 60)
    for trial in range(long_fill_trials):
        rng = random.Random(921211 + trial * 7919)
        run("long_fill", rng, 2)
    if alternatives is not None:
        alternatives.extend(candidate for _, candidate in families.values() if candidate is not best)
    return best


def _lane_splits(rects: List[_ItemRect], W: int, gap: int,
                 limit: int = 60) -> List[Tuple[int, ...]]:
    """生成候选车道宽度组合（1~6 列，宽度取自图稿短边实际尺寸）。

    车道的语义是「窄长条竖堆」：车道宽度 = 图稿短边，图稿短边朝宽、长边竖直
    堆列。因此候选宽度只取各图稿的短边尺寸，**绝不混入长边**——长边尺寸若出现
    在 dims 里会稀释真正有用的短边候选名额。印花图里短边常见 40~60cm，
    一条 144cm 卷宽可并排 2~3 列（59+51+gap=113、46+41+gap=90 等），
    必须枚举多列组合。
    """
    from collections import Counter
    cnt: Counter = Counter()
    for r in rects:
        cnt[min(r.w, r.h)] += 1  # 车道宽度 = 图稿短边，只统计短边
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


def _exhaustive_insert(placed: List[_Packed], ir: _ItemRect,
                       W: int, L: int, gap: int) -> Optional[_Packed]:
    """穷举边坐标兜底：_insert_into（MaxRects 切分）漏检时再找一次。

    MaxRects 的空档切分偶尔会把一个连续空档切碎，导致没有单块能容纳待补图，
    但真实位置其实存在（fuzz 验证约 0.07% 的漏检率，含 30x60 等常见尺寸）。
    补图漏检会被错误地推到卷尾/下一页。本函数枚举「已放图边沿 + 卷面边界」
    派生的候选坐标，只要 [0,L] 内存在合法落点（不越界、与已放图间距≥gap）
    就必然能找到；取最靠上、再靠左的落点，与版面重力压实方向一致。
    返回 None 表示确实放不下。
    """
    best: Optional[tuple] = None  # (score, _Packed)
    for w, h, rot in _orientations(ir.w, ir.h):
        if w > W or h > L:
            continue
        xs = {0, W - w}
        ys = {0, L - h}
        for p in placed:
            xs.update((p.x, p.x + p.w + gap))
            ys.update((p.y, p.y + p.h + gap))
        xs = sorted(x for x in xs if 0 <= x <= W - w)
        ys = sorted(y for y in ys if 0 <= y <= L - h)
        for x in xs:
            for y in ys:
                ok = True
                for q in placed:
                    if not (x + w + gap <= q.x or q.x + q.w + gap <= x or
                            y + h + gap <= q.y or q.y + q.h + gap <= y):
                        ok = False
                        break
                if not ok:
                    continue
                # 评分：最靠上(y 小)、再靠左(x 小)、优先原朝向，保证确定可复现
                score = (y, x, 1 if rot else 0)
                if best is None or score < best[0]:
                    best = (score, _Packed(ir.item, x, y, w, h, rot))
    return best[1] if best is not None else None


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
    det_cap = (_det_iters(budget_sec, len(roll.placements), 4.0, 200)
               if ENABLE_DETERMINISTIC else None)
    best = roll
    it = 0
    while not _det_stop(it, det_cap, deadline):
        it += 1
        improved = False
        for old in sorted(best.placements, key=lambda p: p.w * p.h):
            if not ENABLE_DETERMINISTIC and time.monotonic() >= deadline:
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
    det_cap = (_det_iters(budget_sec, len(roll.placements), 2.0, 100)
               if ENABLE_DETERMINISTIC else None)
    best = roll
    it = 0
    while not _det_stop(it, det_cap, deadline):
        it += 1
        placed_ids = {id(p.item) for p in best.placements}
        missing = [r for r in remaining if id(r.item) not in placed_ids]
        if not missing:
            break
        improved = False
        for anchor in sorted(best.placements, key=lambda p: p.w * p.h):
            neighbors = sorted((p for p in best.placements if p is not anchor),
                               key=lambda p: abs((p.y + p.h / 2) - (anchor.y + anchor.h / 2)))
            for count in (2, 3, 4):
                if len(neighbors) < count - 1:
                    break
                if not ENABLE_DETERMINISTIC and time.monotonic() >= deadline:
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
            if improved or (not ENABLE_DETERMINISTIC and time.monotonic() >= deadline):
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

    # 车道语义：窄图 = 短边 ≤ max_lane（短边能塞进最宽的车道），强制短边朝宽
    # 竖堆；wide = 短边 > max_lane（短边比所有车道都宽，只能当整带横铺）。
    # 这里用显式 min(ir.w, ir.h) 而非 _orientations 里的任一朝向，避免语义歧义。
    narrow: List[_ItemRect] = []
    wide: List[_ItemRect] = []
    for ir in order:
        short = min(ir.w, ir.h)
        if short <= max_lane:
            narrow.append(ir)
        else:
            wide.append(ir)

    # 窄组"提升"：有些图虽然短边 ≤ max_lane 理论能塞进车道，但放到车道里
    # 会让右侧大片空间浪费；如果它能放进整卷且右侧剩余空间足够容纳最窄的
    # 窄图，把它提升为 wide band，用右侧条带回填小图更紧凑。
    if narrow:
        # 窄图最小短边，用来判断 band 右侧够不够填
        min_narrow_w = min(min(ir.w, ir.h) for ir in narrow) if narrow else 0
        promoted: List[_ItemRect] = []
        kept: List[_ItemRect] = []
        for ir in narrow:
            # 该图作为 band 时的最佳宽度（旋转到更矮的朝向）
            opts = [(w, h) for w, h, _ in _orientations(ir.w, ir.h)
                    if w <= W and h <= L]
            if not opts:
                kept.append(ir)
                continue
            bw = min(opts, key=lambda o: o[1])[0]  # 取最矮朝向的宽度
            strip_w = W - bw
            # 条件：右侧够填最窄窄图 + gap，且 band 宽度超过卷宽一半
            if strip_w >= min_narrow_w + gap and bw >= W // 2:
                promoted.append(ir)
            else:
                kept.append(ir)
        narrow = kept
        wide.extend(promoted)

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
        strip_w = W - bw - gap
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
        # 强制短边朝宽、长边竖堆：车道里图稿只有一个合法朝向
        short = min(ir.w, ir.h)
        long = max(ir.w, ir.h)
        rot = (ir.w != short)  # 原始宽是短边就不旋转，原始宽是长边则需旋转
        best = None
        for li, lw in enumerate(lanes):
            # 短边 > 车道宽度 → 此车道放不下该图（禁止长边横进窄车道）
            if short > lw:
                continue
            y = loads[li]
            if y + long > L:
                continue
            others = loads[:li] + loads[li + 1:]
            other = max(others) if others else 0
            # 先压低整卷最长列，其次优先放进宽度刚好吻合的车道（减少横向白边）
            score = (max(y + long, other), lw - short, y + long, y)
            if best is None or score < best[0]:
                best = (score, li)
        if best is None:
            unplaced.append(ir)
            continue
        _, li = best
        y = loads[li]
        placed.append(_Packed(ir.item, lane_x[li], y, short, long, rot))
        loads[li] = y + long + gap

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
    _trials = [0]

    def record(result):
        if result is None or not result.placements:
            return
        key = frozenset(p.item.index for p in result.placements)
        old = pool.get(key)
        if old is None or result.used_height < old.used_height:
            pool[key] = result

    def _trial(*args, **kwargs):
        # 截止时间到达后停止启动新的试排，但至少保留一次确定性结果。
        if _trials[0] >= 1 and deadline is not None and time.time() > deadline:
            return None
        _trials[0] += 1
        return _pack_once(*args, **kwargs)

    # 确定性结构候选数量有限，始终完整试完，不按 deadline 截断。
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
        record(_trial(W, L, gap, o, mode,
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

    det_cap = (_det_iters(budget_sec, sum(len(s) for s in sets), 10.0, 3000)
               if ENABLE_DETERMINISTIC else None)
    _det_it = 0
    while stale < patience and not _det_stop(_det_it, det_cap, deadline, time.time):
        _det_it += 1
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
              deadline: float, seed: int = 20261125,
              budget_sec: Optional[float] = None) -> Optional[_PackResult]:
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
    # 归档模式：按名义预算换算固定轮数（budget_sec 由调用方传入）
    det_cap = (_det_iters(budget_sec or 0.0, n, 8.0, 1000)
               if ENABLE_DETERMINISTIC else None)
    it = 0
    while stale < 240 and not _det_stop(it, det_cap, deadline, time.time):
        it += 1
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


def _improve_lns_deep(roll: _PackResult, rects: List[_ItemRect], W: int, L: int,
                      gap: int, budget_sec: float,
                      progress: Optional[Callable[[str], None]] = None,
                      seed: int = 20261210) -> Optional[_PackResult]:
    """卷内分钟级大邻域搜索（破坏-修复）。

    与 _lns_roll 的区别：
      - 破坏按「区域」而不是随机图稿：顶部横带（决定用布长度的那一段）、
        纵向条带、随机子集，尽量保留其余结构，重排后仍能与原结构嵌套；
      - 修复用多种顺序 + 多种落点策略，只要全部撤出的图能放回就接受；
      - 等长布局以一定概率也接受（平台移动），否则只接受严格变短会很快停在
        局部最优；对外只返回历史最优，因此不会比入参更差。
    返回严格更短的合法布局；没有改进返回 None（调用方据此保持原结果）。
    """
    if budget_sec <= 0 or len(roll.placements) < 6:
        return None
    by_id = {id(r.item): r for r in rects}
    start_placements = list(roll.placements)
    n = len(start_placements)
    cur, cur_h = start_placements, roll.used_height
    best, best_h = cur, cur_h
    rng = random.Random(seed)
    deadline = time.time() + budget_sec
    stale = 0
    det_cap = (_det_iters(budget_sec, len(start_placements), 5.0, 1000)
               if ENABLE_DETERMINISTIC else None)
    it = 0
    while not _det_stop(it, det_cap, deadline, time.time):
        it += 1
        kind = rng.random()
        if kind < 0.45:
            # 顶部横带：撤掉压在最高处的一段，直接针对决定用布长度的结构
            band = max(600, int(cur_h * rng.uniform(0.06, 0.20)))
            cut = cur_h - band
            removed = [p for p in cur if p.y + p.h > cut]
            keep = [p for p in cur if p.y + p.h <= cut]
        elif kind < 0.80:
            # 纵向条带：撤掉一条竖带内的图，允许跨带重排相邻图稿
            sw = max(800, int(W * rng.uniform(0.12, 0.40)))
            sx = rng.randint(0, max(0, W - sw))
            removed = [p for p in cur if p.x < sx + sw and p.x + p.w > sx]
            keep = [p for p in cur if not (p.x < sx + sw and p.x + p.w > sx)]
        else:
            # 随机子集：跳出前两种区域模式覆盖不到的结构
            k = rng.randint(3, max(4, min(n // 2, 16)))
            idx = set(rng.sample(range(n), k))
            removed = [cur[i] for i in idx]
            keep = [p for i, p in enumerate(cur) if i not in idx]
        if not removed or not keep:
            stale += 1
            continue
        items = [by_id[id(p.item)] for p in removed]
        seqs = [sorted(items, key=lambda r: -(r.w * r.h)),
                sorted(items, key=lambda r: -max(r.w, r.h)),
                sorted(items, key=lambda r: -min(r.w, r.h))]
        trial_best = None
        # 每次破坏后 keep 相同，空档表只算一次；_insert_into 只读 free，
        # 各次修复都从同一份空档表出发，顺序/策略不同才产生差异。
        base_free = _free_from_placed(keep, W, L, gap)
        for seq in seqs:
            for mode in ("bssf", "bl"):
                free = base_free
                trial = list(keep)
                ok = True
                for ir in seq:
                    ok, trial, free = _insert_into(trial, free, ir, W, L, gap, mode)
                    if not ok:
                        break
                if not ok:
                    continue
                trial = _compact(trial, W, L, gap, rounds=30)
                used = max((p.y + p.h for p in trial), default=0)
                if trial_best is None or used < trial_best[0]:
                    trial_best = (used, trial)
        if trial_best is None:
            stale += 1
            continue
        used, trial = trial_best
        if used < best_h:
            if _layout_is_valid(_PackResult(list(trial), [], [], used), W, L, gap):
                best, best_h = trial, used
                cur, cur_h = trial, used
                stale = 0
                if progress:
                    progress("卷内深挖：%.2f cm → %.2f cm"
                             % (units_to_cm(roll.used_height), units_to_cm(best_h)))
                continue
        # 平台移动：等长布局按概率接受，用于跳出局部最优；更长的直接丢弃
        if used <= cur_h and rng.random() < 0.35:
            cur, cur_h = trial, used
        stale += 1
        if stale > 250:
            cur, cur_h = best, best_h
            stale = 0
    if best_h >= roll.used_height:
        return None
    best = _compact(best, W, L, gap)
    used = max((p.y + p.h for p in best), default=0)
    if used >= roll.used_height:
        return None
    return _PackResult(best, _free_from_placed(best, W, L, gap), list(roll.unplaced), used)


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
                                    seed_off, effort, spine_trials=False)
        else:
            packed = _pack_roll(rects, W, L, gap, roll_index, seed_off, effort,
                                deadline=deadline, spine_trials=False)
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
                   top: int = 3,
                   budget_sec: Optional[float] = None) -> Optional[_PackResult]:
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
        # 归档模式：剩余预算按名义值（不扣已耗时），各起点分到的轮数固定
        left = (max(0.0, budget_sec or 0.0) if ENABLE_DETERMINISTIC
                else deadline - time.time())
        if left <= 0.05:
            break
        # 每个起点限时重排；按剩余预算均分给还没轮到的起点，预算越大每个起点
        # 挖得越深。种子按布局内容派生（而非候选下标），同一布局始终走同一条
        # 随机轨迹，多给时间只会更长，避免「预算加大反而用布变长」。
        slot = max(2.5, left / max(1, len(uniq) - bi))
        slice_end = min(deadline, time.time() + slot)
        better = _lns_roll(base, rect_by_id, W, L, gap, slice_end,
                           seed=20261125 + _layout_sig_seed(sig) % 100000,
                           budget_sec=slot)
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
                cands.append((used, s, placed))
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
            out.append((id(r), 0, y, s, h, r.w != s))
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

    # 顶部区域以卷长 L 为高度上限：装不下的图稿留到未排，绝不超出卷长。
    # 原先传 Hr=None 会把全部图稿塞进一条任意长的卷，造成超布长（用布超过
    # 设定卷长），下游打印缩放进而导致图稿变形。
    region(list(rects), W, L, seed, 0)
    placements = [_Packed(rect_by_id[rid].item, x, y, w, h, rot)
                  for rid, x, y, w, h, rot in out]
    placements = _compact(placements, W, L, gap)
    # 兜底：压实取整后仍越界的图稿剔除，计入未排
    kept = []
    for p in placements:
        if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
            continue
        kept.append(p)
    placements = kept
    placed_ids = {id(p.item) for p in placements}
    unplaced = [r for r in rects if id(r.item) not in placed_ids]
    used = max((p.y + p.h for p in placements), default=0)
    return _PackResult(placements, [], unplaced, used)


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


def _spine_wrap_candidates(rects: List[_ItemRect], W: int, L: int,
                           gap: int,
                           deadline: Optional[float] = None) -> List[_PackResult]:
    """长条竖放 + 小图环绕候选：长条按多种序竖放，小图在全局空档中环绕填入。

    与柱芯候选的本质区别：小图不绑定到某根长条的固定右侧条带，
    而是用 MaxRects 空档在整卷范围自由落位，可填长条之间、右侧、下方空隙，
    从而产生现有柱芯结构上无法形成的布局。默认关闭（ENABLE_SPINE_WRAP），
    关闭时直接返回空列表，主路径不产生任何额外调用。
    """
    if not ENABLE_SPINE_WRAP:
        return []
    spines = [r for r in rects if max(r.w, r.h) > W and min(r.w, r.h) <= W]
    if not spines:
        return []
    spine_ids = {id(r) for r in spines}
    rest = [r for r in rects if id(r) not in spine_ids]
    if not rest:
        return []

    # 三种长条序：高度降序 / 短边分组 / 高度接近配对
    paired = []
    pool = sorted(spines, key=lambda r: max(r.w, r.h))
    i, j = 0, len(pool) - 1
    while i <= j:
        paired.append(pool[i])
        if i != j:
            paired.append(pool[j])
        i += 1
        j -= 1
    spine_orders = (
        sorted(spines, key=lambda r: -max(r.w, r.h)),
        sorted(spines, key=lambda r: (min(r.w, r.h), -max(r.w, r.h))),
        paired,
    )
    rest_orders = (
        sorted(rest, key=lambda r: -(r.w * r.h)),
        sorted(rest, key=lambda r: min(r.w, r.h)),
        sorted(rest, key=lambda r: -max(r.w, r.h)),
    )

    best: Optional[_PackResult] = None
    best_key = None
    for so in spine_orders:
        if deadline is not None and time.time() > deadline:
            break
        for smode in ("bl", "bssf"):
            base: List[_Packed] = []
            free: List[Rect] = [(0, 0, W, L)]
            miss_spine = []
            for r in so:
                ok, base, free = _insert_into(base, free, r, W, L, gap, smode)
                if not ok:
                    miss_spine.append(r)
            if not base:
                continue
            for ro in rest_orders:
                for fmode in ("bssf", "baf", "bl"):
                    placed = list(base)
                    fr = list(free)
                    left = list(ro)
                    for _ in range(3):
                        still = []
                        for r in left:
                            ok, placed, fr = _insert_into(placed, fr, r, W, L, gap, fmode)
                            if not ok:
                                still.append(r)
                        if not still or len(still) == len(left):
                            left = still
                            break
                        left = still
                    used = max((p.y + p.h for p in placed), default=0)
                    if used <= 0:
                        continue
                    res = _PackResult(placed, fr, left + miss_spine, used)
                    key = (-res.packed_area, -len(res.placements), res.used_height)
                    if best_key is None or key < best_key:
                        best_key, best = key, res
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
                      seed_roll: Optional[_PackResult] = None,
                      strict_budget: bool = False) -> _PackResult:
    """单卷模式：只把当前这一卷排到最满，装不下的全部留给下一卷。

    选优标准：本卷排入面积最大（＝这一卷装得最满），其次张数更多，
    最后用布更短。seed_roll 为多卷搜索得到的首卷（若有），保证单卷结果
    不会比多卷模式的第一卷更松。strict_budget 为真时，无条件确定性候选
    也在 deadline 后跳过，保证扰动轮不超支。
    """
    t_start = time.time()
    deadline = t_start + budget_sec if budget_sec > 0 else t_start

    def _out_of_time() -> bool:
        return strict_budget and budget_sec > 0 and time.time() >= deadline
    # 给卷内拆解重排（压短用布）预留约 15% 的时间，避免多起点把预算吃光。
    # 预留太多会导致起点阶段结束太早，错失分治 CP-SAT 等有潜力的候选。
    reserve = min(20.0, max(1.2, budget_sec * 0.15)) if budget_sec > 0 else 0.0
    seed_deadline = max(t_start, deadline - reserve)
    best: Optional[_PackResult] = None
    best_key = None
    cands: List[_PackResult] = []

    def consider(res: Optional[_PackResult]):
        nonlocal best, best_key
        if res is None or not res.placements:
            return
        if not _layout_is_valid(res, W, L, gap):
            return
        cands.append(res)
        key = (-res.packed_area, -len(res.placements), res.used_height)
        if best_key is None or key < best_key:
            best_key = key
            best = res

    # 多卷搜索的首卷 + 结构各试一次（车道装满优先；全装下时车道口径相同，不必重复）
    # 归档模式不传墙钟截止：这些构造候选都完整跑完，次数由集合本身决定
    lane_deadline = (None if ENABLE_DETERMINISTIC
                     else (seed_deadline if budget_sec > 0 else None))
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
    # 已有多卷方案提供的首卷时，不再单跑一次 MaxRects（多卷已试过该策略）。
    # 搜索预算为 0（关闭）时不启动这些无期限随机起点，避免卡死。
    if seed_roll is None and budget_sec > 0 and not _out_of_time():
        # benchmark 发现低 effort 的随机起点能给出远好于确定性的方案
        # （如 162cm 下 gap 从 557cm 降到 348cm），优先试这些。
        seeds = ((0, 1.0), (4, 0.5), (0, 0.5))
        for seed, effort in seeds:
            if _out_of_time():
                break
            # 起点必须跑完整：按 deadline 截断会让同一 seed 在不同预算/机器负载下
            # 停在不同进度，候选变少、用布变松，正是「预算越大反而更差」的来源。
            # 扰动轮（strict_budget）例外：用本轮 deadline 截断，避免超支。
            consider(_pack_roll(rects, W, L, gap, 1, seed, effort,
                                deadline=seed_deadline if strict_budget else None))
    # 柱状配对排序必须无条件尝试：即使已有 seed_roll（多卷首卷/车道整带），
    # 贪心也排不出「长图柱芯 + 右侧纵向叠放」结构，不补这几组会漏掉关键候选。
    # 但只在确实更短时才收进候选池，避免差结构污染后面的卷内重排（LNS）。
    # 确定性排序数量有限，完整试完，不按 deadline 截断。
    for col_order in _column_paired_orders(rects, W, L, gap):
        if _out_of_time():
            break
        for col_mode in ("bl", "bssf"):
            col = _pack_once(W, L, gap, col_order, col_mode, rot_pref=False)
            if col.placements and (best is None or col.used_height < best.used_height):
                consider(col)
    # 柱芯-右侧叠放：直接列排布（确定性构造，完整执行）
    if not _out_of_time():
        sf_direct = _pack_spine_fill(rects, W, L, gap)
        if sf_direct is not None and sf_direct.placements:
            consider(sf_direct)
    if not _out_of_time():
        sp_direct = _pack_spine_pairs(rects, W, L, gap)
        if sp_direct is not None and sp_direct.placements:
            consider(sp_direct)
    if not _out_of_time():
        sh_direct = _pack_spine_hybrid(rects, W, L, gap)
        if sh_direct is not None and sh_direct.placements:
            consider(sh_direct)
    # 长条「高度相近 + 宽度凑满」分组带：消除顶部竖条右侧的贯穿空洞
    if not _out_of_time():
        sb_direct = _pack_spine_bands(rects, W, L, gap)
        if sb_direct is not None and sb_direct.placements:
            consider(sb_direct)
    # 长条竖放 + 小图全局环绕候选（默认关闭）
    if not _out_of_time():
        for wrap in _spine_wrap_candidates(rects, W, L, gap, lane_deadline):
            consider(wrap)
    # 柱芯-右侧叠放：精确匹配 filler 到 spine 右侧条带
    if not _out_of_time():
        for sf_order in _spine_fill_orders(rects, W, L, gap):
            if _out_of_time():
                break
            for sf_mode in ("bl", "bssf"):
                sf = _pack_once(W, L, gap, sf_order, sf_mode, rot_pref=False)
                if sf.placements and (best is None or sf.used_height < best.used_height):
                    consider(sf)
    # 本卷能装下全部图稿时，再做一次首卷搜索（装满口径）把用布压短。
    if best is not None and not best.unplaced and not _out_of_time():
        consider(_search_first_roll(rects, W, L, gap, 1, 0, 1.0,
                                    fill_only=True, deadline=lane_deadline))
        consider(_search_first_roll(rects, W, L, gap, 1, 4, 0.5,
                                    fill_only=True, deadline=lane_deadline))
    # 把当前 best 解喂给 CP-SAT 做一次精修，作为额外候选。
    # CP-SAT 能跳出 MaxRects 贪心的局部最优（特别在穿插堆叠方面），
    # 但从零开始太慢；以 best 为 hint 热启动能在几秒内找到更紧凑的结构。
    if best is not None and not best.unplaced and budget_sec > 3.0 and not _out_of_time():
        cpsat_budget = min(5.0, max(0.5, budget_sec * 0.1))
        if strict_budget:
            cpsat_budget = min(cpsat_budget, max(0.3, deadline - time.time()))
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
        # 确保不把卷内重排的时间吃光
        if cpsat_deadline > seed_deadline:
            seed_deadline = max(time.time(), seed_deadline)

    # 分治 CP-SAT 候选已移至 build_layout 主流程调用，这里不再尝试。
    pass

    # 固定这一批「确定起点」作为卷内重排的候选池：预算越大，随机起点越多。
    core = list(cands)

    # 时间预算内换随机起点继续试，两种策略同时跑：
    # - _pack_roll：随机重启 + 多 mode 组合，能发现好的整体结构
    # - _search_first_roll：fill_only 口径，偏重装满
    all_fit = best is not None and not best.unplaced
    seed_off = 5
    # 归档模式：随机起点组数按名义预算换算成固定值，不用墙钟判断还能跑几组
    det_groups = (_det_iters(budget_sec, len(rects), 2.0, 120)
                  if ENABLE_DETERMINISTIC else None)
    group_i = 0
    while True:
        if det_groups is not None:
            if group_i >= det_groups:
                break
        elif not (budget_sec > 0 and time.time() < seed_deadline
                  and not _out_of_time()):
            break
        group_i += 1
        if progress:
            progress("单卷试排：第 %d 组随机起点…" % (seed_off))
        # 交替试两种策略：_pack_roll 侧重结构质量，_search_first_roll 侧重装满。
        # 每组跑完整（deadline=None）：预算只决定「跑多少组」而不是把某组截断到
        # 一半，避免同预算下机器越快反而漏掉候选、结果变差。
        # 扰动轮（strict_budget）例外：按本轮 deadline 截断，保证不超支。
        consider(_pack_roll(rects, W, L, gap, 1, seed_off, 0.5,
                            deadline=seed_deadline if strict_budget else None))
        if all_fit:
            consider(_search_first_roll(rects, W, L, gap, 1, seed_off, 0.5,
                                        fill_only=True,
                                        deadline=seed_deadline if strict_budget else None))
        seed_off += 1

    # 卷内拆解重排：张数已定，继续压低用布长度（与多卷模式同一收尾步骤，
    # 避免单卷路径比多卷路径排得更松）。保留几个不同起点分别重排后取最短，
    # 防止「预算越大、起点的局部终点反而更差」。
    if len(best.placements) >= 6 and (ENABLE_DETERMINISTIC or deadline > time.time()):
        if progress:
            progress("单卷卷内优化：拆解重排，剩余 %.1f 秒…"
                     % max(0.0, deadline - time.time()))
        rect_by_id = {id(r.item): r for r in rects}
        before = best.used_height
        better = _lns_best_roll(core, rect_by_id, W, L, gap, deadline,
                                budget_sec=budget_sec)
        if better is not None and _layout_is_valid(better, W, L, gap) and \
                (-better.packed_area, -len(better.placements), better.used_height) < \
                (-best.packed_area, -len(best.placements), best.used_height):
            if progress and better.used_height < before:
                progress("单卷卷内优化：用布 %.2f m → %.2f m"
                         % (units_to_cm(before) / 100.0,
                            units_to_cm(better.used_height) / 100.0))
            best = better

    best.placements = _compact(best.placements, W, L, gap)
    # 硬约束：剔除任何超出卷宽/卷长的图稿，避免超布长。超布长会让下游打印
    # 把整卷缩放以塞进设定卷长，造成图稿拉伸变形，因此这里绝不保留越界图稿。
    rect_by_id = {id(r.item): r for r in rects}
    unplaced_ids = {id(r.item) for r in best.unplaced}
    kept = []
    for p in best.placements:
        if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
            r = rect_by_id.get(id(p.item))
            if r is not None and id(r.item) not in unplaced_ids:
                best.unplaced.append(r)
                unplaced_ids.add(id(r.item))
            continue
        kept.append(p)
    best.placements = kept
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
    if budget_sec > 0 and not ENABLE_DETERMINISTIC:
        probe_deadline = min(deadline, time.time() + max(0.5, budget_sec * 0.2))
    quick = _pack_roll_lanes(rects_all, W, L, gap, 1, prefer_count=True,
                             deadline=probe_deadline)
    if quick.placements and not quick.unplaced:
        # 归档模式：剩余预算按名义值传入，避免真实耗时影响单卷收尾
        left = (max(1.0, budget_sec) if ENABLE_DETERMINISTIC
                else max(1.0, deadline - time.time()))
        return [_pack_single_roll(rects_all, W, L, gap, left,
                                  progress, seed_roll=quick)], None

    def collect(seed_off: int, effort: float,
                strategies=("lanes", "lanes_h", "maxrects")):
        out = []
        for i, strategy in enumerate(strategies):
            sub_deadline = None
            if budget_sec > 0 and not ENABLE_DETERMINISTIC:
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
        left = (max(1.0, budget_sec) if ENABLE_DETERMINISTIC
                else max(1.0, deadline - time.time()))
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
    # 归档模式：多起点组数按名义预算换算成固定值
    det_groups = (_det_iters(budget_sec, len(rects_all), 2.0, 120)
                  if ENABLE_DETERMINISTIC else None)
    while (seed_off <= det_groups if det_groups is not None
           else (budget_sec > 0 and time.time() + est_extra <= limit)):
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
    remain = (max(0.0, budget_sec) if ENABLE_DETERMINISTIC
              else max(0.0, deadline - time.time()) if budget_sec > 0 else 0.0)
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
        # 归档模式：按名义预算均分给各卷，轮数固定
        left = (max(0.0, budget_sec) if ENABLE_DETERMINISTIC
                else deadline - time.time())
        if left <= 0.05:
            break
        slice_end = time.time() + left / (len(packed_rolls) - idx)
        before = packed_rolls[idx].used_height
        better = _lns_roll(packed_rolls[idx], rect_by_id, W, L, gap, slice_end,
                           seed=20261125 + idx,
                           budget_sec=left / (len(packed_rolls) - idx))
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
    det_cap = (_det_iters(budget_sec, len(roll.placements), 20.0, 2000)
               if ENABLE_DETERMINISTIC else None)
    it = 0
    while not _det_stop(it, det_cap, deadline):
        it += 1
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
    det_cap = (_det_iters(budget_sec, len(roll.placements), 10.0, 1000)
               if ENABLE_DETERMINISTIC else None)
    it = 0
    while stale < 120 and not _det_stop(it, det_cap, deadline):
        it += 1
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


def _placement_legal(p: _Packed, others: List[_Packed], W: int, L: int, gap: int) -> bool:
    """单张图在给定已放图集合下是否合法（不越界、间距达标、不重叠）。"""
    if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
        return False
    for q in others:
        if not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y):
            return False
    return True


def _improve_orientation(roll: _PackResult, W: int, L: int, gap: int,
                         budget_sec: float) -> _PackResult:
    """逐张尝试把图稿翻转 90°（横放↔竖放）并重新落位，自动判断哪种朝向更合适。

    对每张非正方形图稿：先尝试在原位置翻转（不打扰邻居）；若与邻居冲突，
    则把它撤出后按「原朝向 / 翻转朝向」重新落进最佳空档（MaxRects + 穷举兜底）。
    落位后做重力压实，只有用布严格变短且布局合法的改动才被接受。
    因此只是在现有结果上做单调改良，绝不会让用布变长；也不使用随机数，
    相同输入得到相同结果。

    这张图稿的去向完全由「放进去之后整卷能不能更短」决定，而不是默认保持
    原朝向——正是对「自动判断横放还是竖放」的直接实现。
    """
    if budget_sec <= 0 or len(roll.placements) < 2:
        return roll
    deadline = time.monotonic() + budget_sec
    best = roll
    best_h = max((p.y + p.h for p in roll.placements), default=0)
    # 面积大者优先：翻大图对整卷高度影响最大，先试收益最高的
    order = sorted(roll.placements, key=lambda q: -(q.w * q.h))
    det_cap = (_det_iters(budget_sec, len(roll.placements), 10.0, 500)
               if ENABLE_DETERMINISTIC else None)
    for idx, p0 in enumerate(order):
        if (idx >= det_cap if det_cap is not None
                else time.monotonic() >= deadline):
            break
        cur = next((q for q in best.placements if q.item is p0.item), None)
        if cur is None or cur.w == cur.h:
            continue  # 正方形翻转后朝向相同，无收益
        others = [q for q in best.placements if q is not cur]
        ir = _ItemRect(cur.item, cm_to_units(cur.item.actual_w_cm),
                       cm_to_units(cur.item.actual_h_cm))
        trial: Optional[List[_Packed]] = None
        # 1) 优先在原位置翻转（w/h 互换），邻居不受影响
        flipped = _Packed(cur.item, cur.x, cur.y, cur.h, cur.w, not cur.rotated)
        if _placement_legal(flipped, others, W, L, gap):
            trial = others + [flipped]
        else:
            # 2) 否则撤出后按两种朝向重新落位：先 MaxRects，失败再穷举兜底
            free = _free_from_placed(others, W, L, gap)
            ok, proposed, _ = _insert_into(others, free, ir, W, L, gap)
            placed = proposed[-1] if ok else None
            if placed is not None and not _placement_legal(placed, others, W, L, gap):
                placed = None
            if placed is None:
                placed = _exhaustive_insert(others, ir, W, L, gap)
            if placed is not None:
                trial = others + [placed]
        if trial is None:
            continue
        trial = _compact(trial, W, L, gap)
        if not _layout_is_valid(_PackResult(trial, [], [], best_h), W, L, gap):
            continue
        h_new = max((q.y + q.h for q in trial), default=0)
        if h_new < best_h:
            best_h = h_new
            best = _PackResult(trial, _free_from_placed(trial, W, L, gap),
                               list(best.unplaced), h_new)
    return best


def _improve_cpsat(roll: _PackResult, W: int, L: int, gap: int,
                   budget_sec: float, allow_rotation: bool = True,
                   workers: int = 4,
                   locked_groups: Optional[List[List[int]]] = None) -> _PackResult:
    """整体组合搜索：不重叠且不长于当前方案；可锁定整组相对位置后回填。"""
    if budget_sec <= 0 or not roll.placements:
        return roll
    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return roll
    limit = min(L, roll.used_height)
    model = cp_model.CpModel()
    xs, ys, choices = [], [], []
    locked_choices = []
    grouped_ids = set()
    height = model.NewIntVar(0, limit, "used_height")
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
    if ENABLE_DETERMINISTIC:
        # 归档模式：固定种子 + 单 worker + 确定性时限（墙钟只作安全阀），
        # 使同一模型的搜索轨迹与机器负载无关。
        solver.parameters.random_seed = _DET_CPSAT_SEED
        solver.parameters.num_search_workers = 1
        solver.parameters.max_time_in_seconds = 600.0
        solver.parameters.max_deterministic_time = _det_time(budget_sec)
    else:
        solver.parameters.max_time_in_seconds = budget_sec
        solver.parameters.num_search_workers = workers
    status = solver.Solve(model)
    if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        return roll
    placed = [_Packed(item, solver.Value(x), solver.Value(y), w, h, rotated)
              for item, x, y, w, h, rotated, selected in choices if solver.Value(selected)]
    placed.extend(_Packed(pl.item, solver.Value(gx) + dx, solver.Value(gy) + dy,
                          pl.w, pl.h, pl.rotated)
                  for pl, gx, gy, dx, dy in locked_choices)
    if len(placed) != len(roll.placements):
        return roll
    used = max((p.y + p.h for p in placed), default=0)
    if used >= roll.used_height:
        return roll
    for i, p in enumerate(placed):
        if p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L:
            return roll
        if any(not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                    p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y)
               for q in placed[i + 1:]):
            return roll
    return _PackResult(placed, _free_from_placed(placed, W, L, gap),
                       list(roll.unplaced), used)


def _neighborhood_groups(placements: List[_Packed], W: int, L: int, gap: int,
                         used: int, count: int,
                         rng: random.Random) -> List[Tuple[Tuple[int, ...],
                                                           List[_Packed]]]:
    """构造多个「固定外围、放开内部」的邻域候选，按预期收益排序。

    邻域不只依赖底边图，还覆盖：
    - 最大空档周围的图（消除局部空洞）；
    - 相邻两条横向带（允许带间互锁）；
    - 纵向条带（消除左右贯穿空白）；
    - 随机矩形窗口与随机抽样（补充规则遗漏的结构）。
    每个候选都包含所有底边图，避免模型无法降低整卷用布。
    """
    mandatory = [p for p in placements if p.y + p.h >= used]
    mandatory_ids = {id(p) for p in mandatory}
    groups: List[Tuple[Tuple[int, ...], List[_Packed]]] = []
    seen = set()

    def add(ranked):
        chosen = list(mandatory)
        chosen_ids = set(mandatory_ids)
        for p in ranked:
            if id(p) in chosen_ids:
                continue
            chosen.append(p)
            chosen_ids.add(id(p))
            if len(chosen) >= count:
                break
        if len(chosen) < 4:
            return
        key = tuple(sorted(p.item.index for p in chosen))
        if key in seen:
            return
        seen.add(key)
        groups.append((key, chosen))

    by_bottom = sorted(placements, key=lambda p: (-(p.y + p.h), -p.w * p.h,
                                                  p.item.index))
    anchor = by_bottom[0]
    ax, ay = anchor.x + anchor.w / 2.0, anchor.y + anchor.h / 2.0

    def distance(p):
        cx, cy = p.x + p.w / 2.0, p.y + p.h / 2.0
        return ((cx - ax) ** 2 + (cy - ay) ** 2,
                -(p.y + p.h), p.item.index)

    # 连续空间邻域比在全卷挑若干 deepest 图更容易形成可行的大幅换位。
    add(sorted(placements, key=distance))

    free = _free_from_placed(placements, W, used, gap)
    holes = sorted(free, key=lambda r: (-(r[2] * r[3]), r[1], r[0]))[:3]
    for hx, hy, hw, hh in holes:
        def overlap_key(p, rect=(hx, hy, hw, hh)):
            rx, ry, rw, rh = rect
            ox = max(0.0, min(p.x + p.w, rx + rw) - max(p.x, rx))
            oy = max(0.0, min(p.y + p.h, ry + rh) - max(p.y, ry))
            cx, cy = p.x + p.w / 2.0, p.y + p.h / 2.0
            dx = max(rx - cx, 0.0, cx - (rx + rw))
            dy = max(ry - cy, 0.0, cy - (ry + rh))
            return (-(ox * oy), dx * dx + dy * dy, p.item.index)

        add(sorted(placements, key=overlap_key))

    # 相邻横向带：整对带一起放开，专门消除带间贯穿空洞。
    bands = []
    for p in sorted(placements, key=lambda p: (p.y, p.x)):
        if not bands or p.y >= bands[-1][1]:
            bands.append([p.y, p.y + p.h, [p]])
        else:
            bands[-1][1] = max(bands[-1][1], p.y + p.h)
            bands[-1][2].append(p)
    band_pairs = []
    for i in range(len(bands) - 1):
        lo, hi = bands[i][0], bands[i + 1][1]
        members = bands[i][2] + bands[i + 1][2]
        if len(members) < 4:
            continue
        waste = (hi - lo) * W - sum(p.w * p.h for p in members)
        band_pairs.append((waste, members))
    for _, members in sorted(band_pairs, key=lambda t: -t[0])[:2]:
        add(sorted(members, key=lambda p: (-p.y, p.x, p.item.index)))

    # 纵向条带：放开一条约半卷宽的竖带，针对左右贯穿的大块空白。
    strip_w = max(1, int(W * 0.55))
    strips = []
    for p in placements:
        for x0 in (max(0, p.x - gap), min(W - strip_w, p.x)):
            x1 = min(W, x0 + strip_w)
            members = [q for q in placements if q.x < x1 and q.x + q.w > x0]
            if len(members) < 4:
                continue
            waste = (x1 - x0) * used - sum(q.w * q.h for q in members)
            strips.append((waste, x0, members))
    for _, _x0, members in sorted(strips, key=lambda t: -t[0])[:1]:
        add(sorted(members, key=lambda p: (p.x, p.y, p.item.index)))

    # 随机窗口 + 随机抽样，补充几何规则遗漏的局部结构。
    for _ in range(3):
        win_w = int(W * rng.uniform(0.45, 0.95))
        win_h = int(max(1, used - 1) * rng.uniform(0.25, 0.65))
        x0 = rng.randint(0, max(0, W - win_w))
        y0 = rng.randint(0, max(0, used - win_h))
        members = [p for p in placements
                   if p.x < x0 + win_w and p.x + p.w > x0 and
                   p.y < y0 + win_h and p.y + p.h > y0]
        if len(members) >= 4:
            add(sorted(members, key=lambda p: (-(p.w * p.h), p.item.index)))

    shuffled = list(placements)
    rng.shuffle(shuffled)
    add(shuffled)
    return groups


def _improve_cpsat_neighborhood(roll: _PackResult, W: int, L: int, gap: int,
                                budget_sec: float, seed: int = 20261201,
                                max_active: int = 16) -> _PackResult:
    """用小型 CP-SAT 子问题联合重排邻域，其余图稿作为固定障碍。

    每次只撤出少量图，但这些图可以在整卷内换位并自由旋转；固定图也参与
    NoOverlap2D，避免子集内部合法、整卷却重叠。模型直接要求用布至少缩短一个
    单位，因此任何可行解都是严格改进；一次改进后会重新计算邻域继续搜索，
    直到预算耗尽。超时或无解则返回当前最优布局。
    """
    if budget_sec <= 0 or len(roll.placements) < 4 or roll.used_height <= 1:
        return roll
    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return roll

    deadline = time.monotonic() + budget_sec
    rng = random.Random(seed)
    current = roll
    attempted = set()
    solve_seq = 0
    active_cap = max(4, min(28, int(max_active)))

    det_cap = (_det_iters(budget_sec, len(roll.placements), 1.5, 8)
               if ENABLE_DETERMINISTIC else None)
    it = 0
    while not _det_stop(it, det_cap, deadline):
        it += 1
        # 归档模式：每次子问题的时限按名义预算固定，不用墙钟剩余
        remaining = budget_sec if ENABLE_DETERMINISTIC else deadline - time.monotonic()
        if remaining <= 0.05:
            break
        placements = list(current.placements)
        count = min(len(placements), active_cap)
        mandatory = [p for p in placements if p.y + p.h >= current.used_height]
        if len(mandatory) > count:
            break
        groups = _neighborhood_groups(placements, W, L, gap,
                                      current.used_height, count, rng)
        if not groups:
            break
        progressed = False
        for key, active in groups:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                break
            if key in attempted:
                continue
            solve_seq += 1
            active_ids = {id(p) for p in active}
            fixed = [p for p in placements if id(p) not in active_ids]
            fixed_height = max((p.y + p.h for p in fixed), default=0)
            limit = min(L, current.used_height - 1)
            # 固定图若已经顶住当前底边，这个子集不可能缩短整卷。
            if fixed_height > limit:
                attempted.add(key)
                continue

            model = cp_model.CpModel()
            height = model.NewIntVar(fixed_height, limit, "neighborhood_height")
            xs, ys, choices = [], [], []
            for index, p in enumerate(fixed):
                xs.append(model.NewFixedSizeIntervalVar(p.x, p.w + gap,
                                                        "fixed_x_%d" % index))
                ys.append(model.NewFixedSizeIntervalVar(p.y, p.h + gap,
                                                        "fixed_y_%d" % index))
            built = True
            for index, p in enumerate(active):
                original_w = cm_to_units(p.item.actual_w_cm)
                original_h = cm_to_units(p.item.actual_h_cm)
                orientations = [(original_w, original_h, False)]
                if original_w != original_h:
                    orientations.append((original_h, original_w, True))
                present = []
                for oi, (w, h, rotated) in enumerate(orientations):
                    if w > W or h > limit:
                        continue
                    selected = model.NewBoolVar("n_selected_%d_%d" % (index, oi))
                    x = model.NewIntVar(0, W - w, "n_x_%d_%d" % (index, oi))
                    y = model.NewIntVar(0, limit - h, "n_y_%d_%d" % (index, oi))
                    xs.append(model.NewOptionalFixedSizeIntervalVar(
                        x, w + gap, selected, "n_xi_%d_%d" % (index, oi)))
                    ys.append(model.NewOptionalFixedSizeIntervalVar(
                        y, h + gap, selected, "n_yi_%d_%d" % (index, oi)))
                    model.Add(height >= y + h).OnlyEnforceIf(selected)
                    chosen = w == p.w and h == p.h
                    model.AddHint(selected, int(chosen))
                    model.AddHint(x, p.x if chosen else 0)
                    model.AddHint(y, p.y if chosen and p.y + p.h <= limit else 0)
                    present.append(selected)
                    choices.append((p.item, x, y, w, h, rotated, selected))
                if not present:
                    built = False
                    break
                model.AddExactlyOne(present)
            if not built:
                attempted.add(key)
                continue

            model.AddNoOverlap2D(xs, ys)
            model.Minimize(height)
            model.AddHint(height, limit)
            solver = cp_model.CpSolver()
            if ENABLE_DETERMINISTIC:
                # 归档模式：子问题用固定确定性时限 + 单 worker
                solver.parameters.max_time_in_seconds = 600.0
                solver.parameters.max_deterministic_time = _det_time(remaining)
                solver.parameters.num_search_workers = 1
            else:
                solver.parameters.max_time_in_seconds = max(0.4, min(3.0, remaining * 0.7))
                solver.parameters.num_search_workers = 4
            solver.parameters.random_seed = (seed + solve_seq * 7919) % 100000
            try:
                status = solver.Solve(model)
            except Exception:
                attempted.add(key)
                continue
            if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
                attempted.add(key)
                continue
            moved = [_Packed(item, solver.Value(x), solver.Value(y), w, h, rotated)
                     for item, x, y, w, h, rotated, selected in choices
                     if solver.Value(selected)]
            trial = _compact(fixed + moved, W, L, gap)
            used = max((p.y + p.h for p in trial), default=0)
            if used >= current.used_height:
                attempted.add(key)
                continue
            if sorted(p.item.index for p in trial) != sorted(p.item.index for p in placements):
                attempted.add(key)
                continue
            valid = True
            for i, p in enumerate(trial):
                original_w = cm_to_units(p.item.actual_w_cm)
                original_h = cm_to_units(p.item.actual_h_cm)
                if (p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L or
                        (p.w, p.h) not in ((original_w, original_h),
                                           (original_h, original_w))):
                    valid = False
                    break
                if any(not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                            p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y)
                       for q in trial[i + 1:]):
                    valid = False
                    break
            if not valid:
                attempted.add(key)
                continue
            current = _PackResult(trial, _free_from_placed(trial, W, L, gap),
                                  list(current.unplaced), used)
            attempted.clear()
            progressed = True
            break
        if not progressed:
            break
    return current


def _refine_adjacent_bands(roll: _PackResult, W: int, L: int, gap: int,
                           budget_sec: float) -> _PackResult:
    """Join neighbouring horizontal bands and allow their pieces to interleave."""
    if budget_sec <= 0 or roll.unplaced or len(roll.placements) < 2:
        return roll
    deadline = time.monotonic() + budget_sec
    current = roll
    attempted = set()
    while time.monotonic() < deadline:
        bands = []
        for p in sorted(current.placements, key=lambda p: (p.y, p.x)):
            if not bands or p.y >= bands[-1][1]:
                bands.append([p.y, p.y + p.h, [p]])
            else:
                bands[-1][1] = max(bands[-1][1], p.y + p.h)
                bands[-1][2].append(p)
        candidates = []
        for i in range(len(bands) - 1):
            lo, hi = bands[i][0], bands[i + 1][1]
            members = bands[i][2] + bands[i + 1][2]
            key = frozenset(id(p.item) for p in members)
            if key in attempted or len(members) > 30:
                continue
            waste = (hi - lo) * W - sum(p.w * p.h for p in members)
            candidates.append((waste, lo, hi, members, key))
        if not candidates:
            break
        candidates.sort(key=lambda c: -c[0])
        _, lo, hi, members, key = candidates[0]
        attempted.add(key)
        local = [_Packed(p.item, p.x, p.y - lo, p.w, p.h, p.rotated) for p in members]
        initial = _PackResult(local, [], [], hi - lo)
        left = max(0.0, deadline - time.monotonic())
        slot = min(6.0, left / min(3, len(candidates)))
        improved = _improve_cpsat(initial, W, hi - lo, gap, slot, workers=4)
        delta = initial.used_height - improved.used_height
        if delta <= 0:
            continue
        picked = {id(p.item) for p in members}
        updated = [_Packed(p.item, p.x, p.y + lo, p.w, p.h, p.rotated)
                   for p in improved.placements]
        updated += [_Packed(p.item, p.x, p.y - delta if p.y >= hi else p.y,
                            p.w, p.h, p.rotated)
                    for p in current.placements if id(p.item) not in picked]
        if any(p.x < 0 or p.y < 0 or p.x + p.w > W or p.y + p.h > L or
               any(not (p.x + p.w + gap <= q.x or q.x + q.w + gap <= p.x or
                        p.y + p.h + gap <= q.y or q.y + q.h + gap <= p.y)
                   for q in updated[i + 1:]) for i, p in enumerate(updated)):
            continue
        current = _PackResult(updated, [], [], max(p.y + p.h for p in updated))
    return current


def _improve_cpsat_divide_from_rects(rects: List[_ItemRect], W: int, L: int, gap: int,
                                      budget_sec: float) -> Optional[_PackResult]:
    """分治 CP-SAT：从原始 rects 列表出发（不受贪心旋转方向影响），
    按长边降序 + 面积平衡拆成 6 组，每组单独 CP-SAT 求最优后纵向堆叠。

    实测 66 张图从零开始：3088cm（差参考 140cm），
    比 build_layout 120s 的 3113cm 好 25cm。

    关键：必须从原始 rects 出发（不是贪心已旋转的 placements），
    这样 CP-SAT 可以为每张图自由选择最优旋转方向。
    """
    if budget_sec <= 0 or len(rects) < 10:
        return None
    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return None

    n_groups = 6 if len(rects) >= 18 else 5
    sorted_r = sorted(rects, key=lambda r: -max(r.w, r.h))
    groups = [[] for _ in range(n_groups)]
    areas = [0] * n_groups
    for r in sorted_r:
        g = min(range(n_groups), key=lambda i: areas[i])
        groups[g].append(r)
        areas[g] += r.w * r.h
    if not all(groups):
        return None

    group_budget = budget_sec / n_groups
    group_pls = []
    group_hs = []
    for gi, grects in enumerate(groups):
        h_guess = int(sum(r.w * r.h for r in grects) / W)
        model = cp_model.CpModel()
        xs, ys = [], []
        h_var = model.NewIntVar(h_guess, L, 'h')
        choices = []
        for idx, r in enumerate(grects):
            present = []
            orients = []
            if r.w <= W and r.h <= L:
                orients.append((r.w, r.h, False))
            if r.h <= W and r.w <= L and r.w != r.h:
                orients.append((r.h, r.w, True))
            for oi, (w, h, rot) in enumerate(orients):
                if w > W or h > L: continue
                sel = model.NewBoolVar(f's_{idx}_{oi}')
                x = model.NewIntVar(0, W - w, f'x_{idx}_{oi}')
                y = model.NewIntVar(0, L - h, f'y_{idx}_{oi}')
                xs.append(model.NewOptionalFixedSizeIntervalVar(x, w + gap, sel, 'xi'))
                ys.append(model.NewOptionalFixedSizeIntervalVar(y, h + gap, sel, 'yi'))
                model.Add(h_var >= y + h).OnlyEnforceIf(sel)
                present.append(sel)
                choices.append((idx, r.item, x, y, w, h, rot, sel))
            model.AddExactlyOne(present)
        model.AddNoOverlap2D(xs, ys)
        model.Minimize(h_var)
        solver = cp_model.CpSolver()
        if ENABLE_DETERMINISTIC:
            # 归档模式：分组子问题同样用固定种子、单 worker、确定性时限
            solver.parameters.random_seed = _DET_CPSAT_SEED
            solver.parameters.num_search_workers = 1
            solver.parameters.max_time_in_seconds = 600.0
            solver.parameters.max_deterministic_time = _det_time(group_budget)
        else:
            solver.parameters.max_time_in_seconds = group_budget
            solver.parameters.num_search_workers = 8
        status = solver.Solve(model)
        cur_pls = None
        cur_h = None
        if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            cur_h = solver.Value(h_var)
            cur_pls = [_Packed(item, solver.Value(x), solver.Value(y), w, h, rot)
                       for idx, item, x, y, w, h, rot, sel in choices
                       if solver.Value(sel)]
        if cur_pls is None or len(cur_pls) != len(grects):
            # 求解超时或未放完：回退到贪心快速排版，保留这一组的可行候选，
            # 避免整批分组方案因单组超时被整体丢弃。
            greedy = _pack_roll_fast(grects, W, L, gap)
            if len(greedy.placements) != len(grects):
                return None
            cur_pls = greedy.placements
            cur_h = greedy.used_height
        group_pls.append(cur_pls)
        group_hs.append(cur_h)

    all_pls = []
    cur_y = 0
    for gpl, gh in zip(group_pls, group_hs):
        for p in gpl:
            all_pls.append(_Packed(p.item, p.x, p.y + cur_y, p.w, p.h, p.rotated))
        cur_y += gh + gap

    total_h = max((p.y + p.h for p in all_pls), default=0)
    return _PackResult(all_pls, [], [], total_h)


def _improve_long_small(roll: _PackResult, W: int, L: int, gap: int,
                        budget_sec: float) -> _PackResult:
    """同时撤出长条和后部小图再落位，仅接受完整、合法且更短的排版。"""
    if budget_sec <= 0 or len(roll.placements) < 2:
        return roll
    deadline = time.monotonic() + budget_sec
    rng = random.Random(603)
    best = roll
    current = list(roll.placements)
    det_cap = (_det_iters(budget_sec, len(roll.placements), 5.0, 1000)
               if ENABLE_DETERMINISTIC else None)
    it = 0
    while not _det_stop(it, det_cap, deadline):
        it += 1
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


def _compact_locked_groups(roll: _PackResult, W: int, gap: int) -> List[List[int]]:
    """从试排结果中识别已经咬合紧密的图组，供整体重排时锁定。

    图组必须实际贴边，且成员面积占组外接矩形至少 90%；每组最多 8 张，
    至少保留三分之一图稿不锁定，让松散部分仍可自由换位和旋转。
    """
    placements = list(roll.placements)
    n = len(placements)
    if n < 4:
        return []
    lock_cap = n - max(2, (n + 2) // 3)
    if lock_cap < 2:
        return []

    def touching(a: _Packed, b: _Packed) -> bool:
        overlap_x = min(a.x + a.w, b.x + b.w) - max(a.x, b.x)
        overlap_y = min(a.y + a.h, b.y + b.h) - max(a.y, b.y)
        sep_x = max(a.x - (b.x + b.w), b.x - (a.x + a.w), 0)
        sep_y = max(a.y - (b.y + b.h), b.y - (a.y + a.h), 0)
        return ((sep_x <= gap + 1 and overlap_y > 0) or
                (sep_y <= gap + 1 and overlap_x > 0))

    def measure(members: List[_Packed]):
        x0 = min(p.x for p in members)
        y0 = min(p.y for p in members)
        x1 = max(p.x + p.w for p in members)
        y1 = max(p.y + p.h for p in members)
        area = sum(p.w * p.h for p in members)
        box_area = max(1, (x1 - x0) * (y1 - y0))
        return area / float(box_area), x1 - x0, area

    candidates = []
    seen = set()
    for seed in placements:
        group = [seed]
        while len(group) < min(8, lock_cap):
            best_next = None
            for q in placements:
                if q in group or not any(touching(p, q) for p in group):
                    continue
                density, group_w, area = measure(group + [q])
                score = (density, group_w / float(W), area, -q.item.index)
                if best_next is None or score > best_next[0]:
                    best_next = (score, q)
            if best_next is None:
                break
            group.append(best_next[1])
            density, group_w, area = measure(group)
            if density < 0.90:
                continue
            ids = tuple(sorted(p.item.index for p in group))
            if ids in seen:
                continue
            seen.add(ids)
            score = (density + 0.015 * min(len(group), 6),
                     group_w / float(W), area, len(group))
            candidates.append((score, ids))

    candidates.sort(key=lambda entry: (entry[0], tuple(-i for i in entry[1])),
                    reverse=True)
    claimed = set()
    groups: List[List[int]] = []
    for _score, ids in candidates:
        if claimed.intersection(ids) or len(claimed) + len(ids) > lock_cap:
            continue
        groups.append(list(ids))
        claimed.update(ids)
    return groups


def _improve_compact_groups(roll: _PackResult, W: int, L: int, gap: int,
                            budget_sec: float) -> _PackResult:
    """锁定已紧凑的局部组合，只重排剩余松散图稿并允许其重新选择朝向。"""
    if budget_sec <= 0 or len(roll.placements) < 4:
        return roll
    groups = _compact_locked_groups(roll, W, gap)
    if not groups:
        return roll
    return _improve_cpsat(roll, W, L, gap, budget_sec,
                          allow_rotation=True, workers=8,
                          locked_groups=groups)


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
    det_cap = (_det_iters(budget_sec, len(roll.placements), 10.0, 500)
               if ENABLE_DETERMINISTIC else None)
    it = 0
    while stale < 10 and not _det_stop(it, det_cap, deadline):
        it += 1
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
            if not ENABLE_DETERMINISTIC and time.monotonic() >= deadline:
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
                         budget_sec: float,
                         candidate_limit: Optional[int] = None) -> _PackResult:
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
                if not ENABLE_DETERMINISTIC and time.monotonic() >= deadline:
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
    det_cap = (_det_iters(budget_sec, len(roll.placements), 4.0, 200)
               if ENABLE_DETERMINISTIC else None)
    it = 0
    while stale < 12 and not _det_stop(it, det_cap, deadline):
        it += 1
        # 从当前布局中选择 blocker：优先选「挡路型」
        # 候选不再限于最高的 8 张：矮图右移贴边后同样能给下方图腾出上移空间。
        # 实测（66 张批次）放宽到全部候选可多缩短约 15cm 用布。
        # budget_sec 与内部 stale 计数共同约束耗时，候选变多不会无限跑。
        candidates = sorted(
            current,
            key=lambda p: (-p.h * (1 + 0.5 * (1 if p.y < best.used_height * 0.4 else 0)),
                           p.y)
        )
        if candidate_limit is not None:
            candidates = candidates[:candidate_limit]

        improved = False
        for blocker in candidates:
            if not ENABLE_DETERMINISTIC and time.monotonic() >= deadline:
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
                 budget_sec: float = 10.0,
                 single_roll: bool = False,
                 cpsat_cutting: Optional[bool] = None,
                 cpsat_budget: Optional[float] = None,
                 use_patterns: bool = True,
                 deep_lns: bool = True,
                 strict_budget: bool = False) -> LayoutResult:
    """排版入口。

    cpsat_cutting：是否尝试 CP-SAT 切割树候选。None 时回落到环境变量开关
    AUTOLAYOUT_CPSAT_CUTTING（默认关闭）。候选在主流程全部阶段结束后以独立
    预算运行，只在结果更优时替换，因此开启不会比关闭更差。
    cpsat_budget：单次候选的独立预算（秒）。None 时按外层预算的 15% 缩放，
    上限仍为 _CPSAT_CUTTING_BUDGET；显式传值（多页按整轮池分配）优先。
    use_patterns：单卷模式下是否尝试列骨架模式候选。多页模式内部逐页调用时
    关闭，由 build_fixed_pages 统一做骨架匹配；顶层单卷调用默认开启。
    deep_lns：单卷长预算档（≥60s）是否在全部阶段之后追加卷内分钟级大邻域
    搜索。它使用独立预算，不挤占既有阶段，只接受严格更短的布局；多页模式
    由 pages 显式关闭（非末页按满页长落盘，缩短用布没有物料收益）。
    """
    cpsat_enabled = (ENABLE_CPSAT_CUTTING if cpsat_cutting is None
                     else bool(cpsat_cutting))
    if cpsat_budget is None:
        # 固定预算档（如 8s）不能再给 CP-SAT 独立的 10s，否则即使主流程
        # 按时结束，总耗时也会被这个候选单独拉长到十几秒。自动搜索档
        # （≥67s）仍取 10s 上限，行为与缩放前完全一致。
        cpsat_budget = min(_CPSAT_CUTTING_BUDGET, max(0.0, budget_sec) * 0.15)
    t0 = time.time()
    deadline_time = t0 + budget_sec if budget_sec > 0 else None

    def _left() -> float:
        """本轮剩余预算；预算关闭时返回 0（各阶段按 0 跳过时间限制）。

        归档模式下返回名义预算（不扣已耗时），使各阶段分到的预算只由配置决定，
        同一输入每次运行完全一致。
        """
        if deadline_time is None:
            return 0.0
        if ENABLE_DETERMINISTIC:
            return budget_sec
        return max(0.0, deadline_time - time.time())

    baseline_result = None
    # 基线试排保持固定 5s（2026-12-08 消融实测：缩到 1.2s 会让 45 张利用率
    # 从 89.942% 掉到 88.5%，恢复 5s 耗时几乎不变，因为只在更优时被采纳）。
    # 自动搜索的扰动轮（strict_budget）跳过：5s 基线几乎不可能优于首轮深挖
    # 结果，却会让 15/20 秒的轮次额外超支。
    # baseline_result 嵌套调用：小预算（≤60s）场景下跳过，避免吃掉宝贵的 5s+
    # 让给起排和后处理阶段。实测 43 张 60s 批次跳过 baseline 后，后处理链能多拿
    # 到 interior/long_small 的预算，直接省 50cm+。
    baseline_budget = 5.0
    if single_roll and not strict_budget and budget_sec > 60.0 and baseline_budget >= 0.5:
        baseline_result = build_layout(scan, roll_width_cm, roll_length_cm, gap_cm,
                                       progress=progress, budget_sec=baseline_budget,
                                       single_roll=True, cpsat_cutting=False,
                                       use_patterns=False)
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
    pattern_note = ""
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
            packed = _pack_single_roll(rects, W, L, gap, seed_budget, progress,
                                       strict_budget=strict_budget)
        # 列骨架模式（单卷）：只重排本卷已放入的图稿集合，装不下的图仍留在
        # unplaced，不改变「本卷排入面积优先」的选优口径。候选只在物料严格
        # 更省时替换，异常静默回退，保证不劣于原算法。放在分治 CP-SAT 之前，
        # 用独立小预算，避免后面的 CP-SAT 把剩余时间吃光导致骨架从不生效。
        if (use_patterns and not uniform_fast and budget_sec >= 10
                and packed.placements):
            try:
                from .skeleton_patterns import best_pattern_match
                from . import skeleton_stats
                placed_items = [p.item for p in packed.placements]
                pattern_budget = min(3.0, max(0.8, budget_sec * 0.08))
                match = best_pattern_match(replace(scan, items=placed_items),
                                           roll_width_cm, roll_length_cm, gap_cm,
                                           pattern_budget, max_pages=1)
                if match is not None:
                    pg = match["pages"][0]
                    cand = _PackResult(
                        [_Packed(p.item, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                                 cm_to_units(p.w_cm), cm_to_units(p.h_cm), p.rotated)
                         for p in pg.placements],
                        [], list(packed.unplaced), cm_to_units(pg.used_length_cm))
                    batch = getattr(getattr(scan, "folder", None), "name", "未知批次")
                    try:
                        skeleton_stats.record_attempt(
                            match["name"], batch, match["utilization"],
                            match["added"], match["removed"])
                    except Exception:
                        pass
                    if (_layout_is_valid(cand, W, L, gap)
                            and (-cand.packed_area, -len(cand.placements),
                                 cand.used_height) <
                                (-packed.packed_area, -len(packed.placements),
                                 packed.used_height)):
                        packed = cand
                        pattern_note = "列骨架模式（%s）" % (
                            match.get("name") or "自动模式")
                        try:
                            skeleton_stats.record_adoption(
                                match["name"], batch, match["utilization"],
                                match["added"], match["removed"])
                        except Exception:
                            pass
                        if progress:
                            progress("采用列骨架模式（单卷）：%s，用布 %.1fcm"
                                     % (match.get("name") or "自动模式",
                                        units_to_cm(packed.used_height)))
            except Exception:
                pass
        # 分治 CP-SAT 起点：用原始 rects 从零构造（不受贪心旋转影响），
        # 按长边降序 + 面积平衡拆成 6 组，每组 CP-SAT 求最优后纵向堆叠。
        # 必须在第一次 _pack_single_roll 之后立刻调用（不要放在里面），
        # 因为 quick fast path 会在 25s 就返回结果，后续递归调用把预算分走了。
        # 实测 66 张图：从 rects 出发能到 3127cm，比贪心/LNS 的 3133cm 好。
        if packed.placements and not packed.unplaced and _left() > 12.0:
            try:
                from ortools.sat.python import cp_model as _cp  # noqa: F401
                divide_budget = _left()  # 用完剩余预算，只跑一次
                cand = _improve_cpsat_divide_from_rects(rects, W, L, gap,
                                                       budget_sec=divide_budget)
                if cand is not None and cand.used_height > 0:
                    if cand.used_height < packed.used_height:
                        packed = cand
                        pattern_note = ""
                        if progress:
                            progress("分治 CP-SAT 起点: %.2f cm → %.2f cm" %
                                     (units_to_cm(packed.used_height),
                                      units_to_cm(cand.used_height)))
            except Exception:
                pass
        if baseline_result is not None and len(baseline_result.rolls) == 1:
            base_roll = baseline_result.rolls[0]
            base_placements = [_Packed(p.item, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                                       cm_to_units(p.w_cm), cm_to_units(p.h_cm), p.rotated)
                               for p in base_roll.placements]
            base_packed = _PackResult(base_placements, [], [], cm_to_units(base_roll.used_length_cm))
            if (-base_packed.packed_area, -len(base_packed.placements), base_packed.used_height) < \
                    (-packed.packed_area, -len(packed.placements), packed.used_height):
                packed = base_packed
                pattern_note = ""
        # 可选候选：CP-SAT 切割树（分层带 + 带内精确列分配）。
        # 独立预算：在主流程全部阶段跑完后才执行，额外最多占用
        # cpsat_budget 秒，不占用、也不改变主流程任何阶段的预算分配，
        # 因此关闭时的结果与原来完全一致。候选只在比较键更优时替换，
        # 所以开启后的结果绝不会比关闭更差（最差等于关闭）。
        # 多页模式下每页 packed.unplaced 非空（溢出到下一页），此时只对
        # 「本页已放置的图稿」跑候选，并保留原溢出列表不变。
        if (cpsat_enabled and packed.placements and not uniform_fast
                and cpsat_budget > 0
                and (not strict_budget or _left() > 0.5)):
            if strict_budget:
                # 扰动轮：候选只能吃本轮剩余时间，不能占用下一轮预算。
                cpsat_budget = min(cpsat_budget, _left())
            try:
                from .cpsat_cutting import pack_cutting_tree
                if packed.unplaced:
                    placed_idx = {p.item.index for p in packed.placements}
                    sub_rects = [r for r in rects
                                 if r.item.index in placed_idx]
                else:
                    sub_rects = rects
                cand = pack_cutting_tree(sub_rects, W, L, gap,
                                         budget_sec=cpsat_budget)
                if (cand is not None and cand.placements
                        and len(cand.placements) == len(sub_rects)
                        and _layout_is_valid(cand, W, L, gap)):
                    key_cur = (-packed.packed_area, -len(packed.placements),
                               packed.used_height)
                    key_new = (-cand.packed_area, -len(cand.placements),
                               cand.used_height)
                    if key_new < key_cur:
                        if progress:
                            progress("CP-SAT 切割树候选: %.2f cm → %.2f cm" %
                                     (units_to_cm(packed.used_height),
                                      units_to_cm(cand.used_height)))
                        if packed.unplaced:
                            packed = _PackResult(cand.placements, [],
                                                 list(packed.unplaced),
                                                 cand.used_height)
                        else:
                            packed = cand
                        pattern_note = ""
            except Exception:
                pass  # CP-SAT 切割树异常不影响主流程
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

    accepted_item_ids = set()
    for roll_i, packed in enumerate(packed_rolls):
        # 多卷装法定稿后，每卷图组再做多起点重排取最短：跨卷规划给出的卷内
        # 排布来自贪心模拟，同一图组换起点结果差异大（实测 67 张卷
        # 2919~2956cm），补几轮多起点试排可直接缩短用布。只接受完整且更短
        # 的结果，绝不退化。CP-SAT 适用（预算充足且 ≤60 张）的卷不做：
        # 这里的耗时会把整体组合搜索的预留预算吃掉，得不偿失。
        if (not uniform_fast and not single_roll and packed.placements
                and not (budget_sec >= 20
                         and 2 <= len(packed.placements) <= 60)):
            roll_rects = [_ItemRect(p.item, cm_to_units(p.item.actual_w_cm),
                                    cm_to_units(p.item.actual_h_cm))
                          for p in packed.placements]
            slice_deadline = (time.time() + min(20.0, max(6.0, budget_sec * 0.3))
                              if budget_sec > 0 and not ENABLE_DETERMINISTIC
                              else None)
            base_used = packed.used_height
            for seed_off in range(8):
                if (seed_off > 0 and slice_deadline is not None
                        and time.time() > slice_deadline):
                    break
                # 首轮不限时跑完整：随机重启是多起点重排的价值所在，截断后
                # 结果不比贪心模拟好（实测 6s slice 内 67 张卷无改进）；
                # 后续轮次按 slice 门控，避免无限膨胀。
                cand = _pack_roll(roll_rects, W, L, gap, roll_i + 1,
                                  seed_off=seed_off,
                                  deadline=slice_deadline if seed_off > 0 else None)
                if (cand.placements and not cand.unplaced
                        and len(cand.placements) == len(roll_rects)
                        and cand.used_height < packed.used_height):
                    packed = cand
            if packed.used_height < base_used and progress:
                progress("卷内多起点重排：第 %d 卷 %.1fcm → %.1fcm"
                         % (roll_i + 1, units_to_cm(base_used),
                            units_to_cm(packed.used_height)))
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
        # 前置阶段预算：不做 reserved 截断，按正常预算跑（_pre 仅在扰动轮收口）。
        # reserved 只通过 reserve_group 作用于末尾的 CP-SAT / 整组交换，确保前置
        # 阶段（interior、long_small、combine_long_gap 等处理内部空洞的关键阶段）
        # 不会因为预留 CP-SAT 预算而被截成 0s。实测 43 张 60s 批次：旧 reserved
        # 15s 导致前置阶段全零改进，interior/long_small 拿到时间后单独能省 46cm。
        if cpsat_eligible:
            reserve_group = min(6.0, budget_sec * 0.03)  # 整组交换预留（仅 3%）
        else:
            reserve_group = 0.0

        def _pre(phase_budget: float) -> float:
            """前置阶段：最多吃到剩余时间（扰动轮收口）。"""
            if strict_budget:
                return min(phase_budget, max(0.0, _left()))
            return phase_budget

        if not uniform_fast and packed.used_height > 0 and budget_sec > 0:
            packed = _improve_shift_right(packed, W, L, gap,
                                          _pre(min(2.0, budget_sec * 0.3)))
            phase_budget = _interior_search_budget(budget_sec)
            packed = _improve_interior(packed, W, L, gap, _pre(phase_budget))
            packed = _improve_fill(packed, W, L, gap, _pre(phase_budget))
            if cpsat_eligible:
                long_small_budget = _pre(min(4.0, budget_sec * 0.12))
            else:
                long_small_budget = min(10.0, budget_sec * 0.5)
            packed = _improve_long_small(packed, W, L, gap, long_small_budget)
            packed = _improve_combine_long_gap(
                packed, W, L, gap,
                _pre(min(1.5, max(0.15, budget_sec * 0.2))))
            # 朝向优化：逐张尝试横放↔竖放并重新落位，只接受用布严格变短。
            # CP-SAT 适用（≤60 张）时它已能自由选择每张图的朝向，这里不再
            # 重复占用其预算；>60 张批次 CP-SAT 被跳过，本阶段就是唯一的
            # 逐张朝向决策入口（正好覆盖大批次「横放还是竖放」的需求）。
            if not cpsat_eligible:
                packed = _improve_orientation(
                    packed, W, L, gap,
                    _pre(min(5.0, max(0.8, budget_sec * 0.12))))
            # 长条右侧空档回填已并入 CP-SAT 整体重排，独立阶段会挤占其预算。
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
                    # 不从这里给邻域模型预留预算：≤60 张时整卷模型更强，
                    # 邻域模型只使用随后真正剩余的时间，避免削弱主优化器。
                    packed = _improve_cpsat(packed, W, L, gap,
                                            min(60.0, max(0.0, _left() - reserve_group)))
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
        # 分钟级卷内深挖：长预算档才启用，使用独立预算（在既有阶段全部结束
        # 之后运行），只接受严格更短且合法的布局，所以不会让结果退化。
        # 实测（66 张 60s 档）：既有阶段从 60s 加到 120s 用布基本不变
        # （2455.8 → 2458.8cm），而追加 60s 深挖可到 2437.8cm，说明额外
        # 一分钟交给区域级破坏-修复比继续跑既有阶段更有效。
        if (single_roll and deep_lns and not uniform_fast and budget_sec >= 60
                and not strict_budget and packed.placements):
            deep_budget = min(60.0, budget_sec * 0.5)
            deep = _improve_lns_deep(packed, rects, W, L, gap, deep_budget, progress)
            if deep is not None and deep.used_height < packed.used_height:
                packed = deep
                pattern_note = ""
        # 层 2：固定外围图稿、只放开一个局部窗口（≤28 张），用自由 2D
        # CP-SAT 消除贯穿空洞。放在所有既有阶段之后，只使用真正剩余的时间，
        # 不挤占主优化器；规模远小于整卷模型，可覆盖 >60 张的大批次。
        # 只接受严格变短且合法的结果，因此不会让当前布局退化。
        if (not uniform_fast and packed.used_height > 0 and budget_sec > 0
                and len(packed.placements) >= 6 and _left() > 0.5):
            neigh_budget = min(8.0, max(0.0, _left() - reserve_group))
            if neigh_budget > 0.5:
                try:
                    packed = _improve_cpsat_neighborhood(
                        packed, W, L, gap, neigh_budget, max_active=24)
                except Exception:
                    pass
        # 人工排布式收尾：保留试排中已经咬合紧密的图组，只把剩余松散图稿
        # 重新组合并联合决定朝向。使用独立小预算，不影响既有阶段；底层
        # _improve_cpsat 只接受完整、合法且用布严格缩短的结果。
        if (single_roll and not strict_budget and cpsat_eligible
                and packed.used_height > 0):
            compact_budget = min(8.0, max(1.5, budget_sec * 0.05))
            if progress:
                progress("紧凑组合定稿：保留已咬合图组，重排剩余图稿…")
            packed = _improve_compact_groups(packed, W, L, gap, compact_budget)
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
        # 硬约束（出卷前最终守卫）：图稿不得超出卷宽/卷长。越界图稿从本卷
        # 剔除并计入未排，杜绝超布长——用布超过设定卷长时，下游打印会把整卷
        # 缩放塞进卷长，导致图稿拉伸变形。
        kept_placements = []
        overflow_names = []
        invalid_names = []
        for p in placements:
            if (p.x_cm < -1e-6 or p.y_cm < -1e-6 or
                    p.x_cm + p.w_cm > roll_width_cm + 1e-6 or
                    p.y_cm + p.h_cm > roll_length_cm + 1e-6):
                overflow_names.append(p.item.filename)
                continue
            actual_w = cm_to_units(p.item.actual_w_cm)
            actual_h = cm_to_units(p.item.actual_h_cm)
            expected = (actual_h, actual_w) if p.rotated else (actual_w, actual_h)
            x, y = cm_to_units(p.x_cm), cm_to_units(p.y_cm)
            w, h = cm_to_units(p.w_cm), cm_to_units(p.h_cm)
            if ((w, h) != expected or id(p.item) in accepted_item_ids or
                    any(not (x + w + gap <= cm_to_units(q.x_cm) or
                             cm_to_units(q.x_cm) + cm_to_units(q.w_cm) + gap <= x or
                             y + h + gap <= cm_to_units(q.y_cm) or
                             cm_to_units(q.y_cm) + cm_to_units(q.h_cm) + gap <= y)
                        for q in kept_placements)):
                invalid_names.append(p.item.filename)
                continue
            kept_placements.append(p)
            accepted_item_ids.add(id(p.item))
        if overflow_names:
            warnings.append("第 %d 卷剔除 %d 张超出卷长的图稿（未排入）：%s"
                            % (len(rolls) + 1, len(overflow_names),
                               "、".join(overflow_names[:8])))
        if invalid_names:
            warnings.append("第 %d 卷剔除 %d 张不符合排版合法性（尺寸、间距或重复）的图稿：%s"
                            % (len(rolls) + 1, len(invalid_names),
                               "、".join(invalid_names[:8])))
        placements = kept_placements
        used_cm = round(max((p.bottom_cm for p in placements), default=0.0), 2)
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
        pattern_source=pattern_note,
    )
    if baseline_result is not None:
        baseline_key = (-baseline_result.packed_area_cm2, -baseline_result.packed_count,
                        baseline_result.total_used_length_cm)
        result_key = (-result.packed_area_cm2, -result.packed_count, result.total_used_length_cm)
        if baseline_key < result_key:
            baseline_result.elapsed_sec = time.time() - t0
            return baseline_result
    return result


def _polish_compact_chain(packed: _PackResult, W: int, L: int, gap: int,
                          budget_sec: float) -> _PackResult:
    """收尾局部压实链：整列右移、长条配对、空档重排、回填，逐段只接受更短。

    build_layout 内部这些阶段的预算是按比例摊薄的（≤60 张时整列右移只有约
    2 秒、长条配对约 4 秒），在最终布局上往往一个都撞不到；收尾单独给一段
    预算重跑，能继续把整列右移 + 上方回压、长条与小图重新配对这类改动找出来。
    实测 26121136(37 张/144cm)：截图那版 1968.68cm 可再省 3~7cm（端到端
    约 1963cm），收益随 CP-SAT 求解的逐次随机性浮动。
    每段都只接受张数不变、合法且用布严格变短的结果，因此不会让结果退化。
    """
    if budget_sec <= 0 or len(packed.placements) < 3:
        return packed
    deadline = time.monotonic() + budget_sec
    count = len(packed.placements)
    best = packed

    def _left() -> float:
        return max(0.0, deadline - time.monotonic())

    stages = (
        (_improve_shift_right, 0.30),
        (_improve_long_small, 0.35),
        (_improve_interior, 0.25),
        (_improve_fill, 0.10),
    )
    for fn, share in stages:
        budget = min(_left(), budget_sec * share)
        if budget <= 0.05:
            break
        try:
            out = fn(best, W, L, gap, budget)
        except Exception:
            continue
        if (out.used_height < best.used_height
                and len(out.placements) == count
                and _layout_is_valid(out, W, L, gap)):
            best = out
    if _left() > 0.1:
        try:
            out = _improve_combine_long_gap(best, W, L, gap,
                                            min(_left(), 1.5), long_only=False)
            if (out.used_height < best.used_height
                    and len(out.placements) == count
                    and _layout_is_valid(out, W, L, gap)):
                best = out
        except Exception:
            pass
    return best


def polish_single_roll(result: LayoutResult, gap_cm: float, budget_sec: float,
                       progress: Optional[Callable[[str], None]] = None,
                       chain_budget: float = 0.0) -> LayoutResult:
    """自动搜索收尾抛光：对单页/单卷的最终布局先做局部压实，再跑整卷 CP-SAT。

    build_layout 内部的整卷 CP-SAT 在起排与前置局部改良之后执行，起点还不是
    最终方案；这里改用「空档压实 / LNS / 整组交换都跑完」的最终布局作为提示，
    在剩余预算内（实测 60 秒即可收敛）再求一次最短用布。chain_budget>0 时先用
    这段预算跑一轮局部压实链（整列右移 / 长条配对 / 空档重排），把 CP-SAT 之前
    还没榨干的整列错位与条带短余量吃掉，再让 CP-SAT 在更紧凑的布局上求解。
    只接受图稿集合不变、合法且严格更短的结果，异常或没有变短时原样返回，
    因此不会让结果退化。
    多页结果（rolls 多于 1 页）直接跳过：非末页按页长落盘，缩短没有物料收益。
    """
    if budget_sec <= 0 or not result.rolls or len(result.rolls) != 1:
        return result
    roll = result.rolls[0]
    count = len(roll.placements)
    if not (2 <= count <= 60) or roll.used_length_cm <= 0 or roll.width_cm <= 0:
        return result
    W = cm_to_units(roll.width_cm)
    L = cm_to_units(result.roll_length_cm or roll.max_length_cm)
    gap = max(0, cm_to_units(gap_cm))
    packed = _PackResult(
        [_Packed(p.item, cm_to_units(p.x_cm), cm_to_units(p.y_cm),
                 cm_to_units(p.w_cm), cm_to_units(p.h_cm), p.rotated)
         for p in roll.placements], [], [], cm_to_units(roll.used_length_cm))
    original = packed
    if chain_budget > 0 and progress:
        progress('收尾压实：整列右移 / 长条配对 / 空档重排…')
    packed = _polish_compact_chain(packed, W, L, gap, chain_budget)
    try:
        out = _improve_cpsat(packed, W, L, gap, budget_sec)
    except Exception:
        out = packed
    if (not out.placements or len(out.placements) != count
            or not _layout_is_valid(out, W, L, gap)
            or out.used_height >= packed.used_height):
        out = packed
    # 最终只和「进入收尾前的原始布局」比：局部压实链已经变短、CP-SAT 没再改进时
    # 也要保留链的结果，不能退回原布局。
    if not out.placements or out.used_height >= original.used_height:
        return result
    placements = [
        Placement(item=p.item, x_cm=round(units_to_cm(p.x), 2),
                  y_cm=round(units_to_cm(p.y), 2),
                  w_cm=round(units_to_cm(p.w), 2),
                  h_cm=round(units_to_cm(p.h), 2), rotated=p.rotated)
        for p in out.placements
    ]
    used_cm = round(max((p.bottom_cm for p in placements), default=0.0), 2)
    if used_cm >= roll.used_length_cm:
        return result
    new_roll = RollLayout(
        index=roll.index,
        width_cm=roll.width_cm,
        max_length_cm=roll.max_length_cm,
        placements=placements,
        free_rects_cm=_free_regions_cm(placements, roll.width_cm, roll.max_length_cm),
        used_length_cm=used_cm,
    )
    suggestions: List[Suggestion] = []
    if new_roll.interior_free_ratio >= 0.03:
        try:
            suggestions = _make_suggestions(new_roll, gap_cm)
        except Exception:
            suggestions = []
    suggestions.sort(key=lambda s: -s.area_cm2)
    warnings = list(result.warnings)
    warnings.append("收尾抛光（局部压实 + CP-SAT）：用布 %.2fcm → %.2fcm，利用率 %.2f%% → %.2f%%"
                    % (roll.used_length_cm, used_cm,
                       roll.utilization_used * 100, new_roll.utilization_used * 100))
    if progress:
        progress(warnings[-1])
    return replace(result, rolls=[new_roll], suggestions=suggestions[:8],
                   warnings=warnings)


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
        p = None
        ok, proposed, _ = _insert_into(packed, free, ir, W, L, gap)
        if ok:
            cand = proposed[-1]
            # 再按真实矩形检查，避免边界裁剪或整数取整造成碰撞。
            if not (cand.x < 0 or cand.y < 0 or cand.x + cand.w > W or cand.y + cand.h > L) \
                    and not any(not (cand.x + cand.w + gap <= q.x or q.x + q.w + gap <= cand.x or
                                     cand.y + cand.h + gap <= q.y or q.y + q.h + gap <= cand.y)
                                for q in packed):
                p = cand
        if p is None:
            # 兜底：MaxRects 切分偶尔漏检真实可放位置，穷举边坐标再找一次，
            # 避免补图被错误推到卷尾/下一页。兜底结果已在构造时校验合法性。
            p = _exhaustive_insert(packed, ir, W, L, gap)
        if p is None:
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
            # 卷尾补图最多延长到设定卷长，不得超出（否则超布长，下游打印缩放变形）。
            inserted = _try_place(tail_roll, item, layout.roll_length_cm, True)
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


def plan_fillers(layout: LayoutResult, target: Optional[float] = None,
                 chunk_cm: float = 200.0, margin_cm: float = 0.3,
                 max_fillers: int = 48) -> Optional[FillerPlan]:
    """计算补图建议尺寸与数量。

    target=None（默认）时自动补到当前用布内可达到的最优利用率：把卷内空档尽量
    填满，而不是停在 95%。传入具体目标（如 0.95）则补到该目标即停止。
    只在「实际用布长度内」的空档里补图：不增加用布长度，可真实抬高利用率；
    卷尾剩余不计入（往卷尾补图会拉长用布，反而拉低利用率）。
    每给出一个尺寸都先用 add_fillers 实际插入验证，保证按建议尺寸补图放得进去。
    """
    W = layout.roll_width_cm
    H = layout.total_used_length_cm
    if not layout.rolls or W <= 0 or H <= 0:
        return None
    if target is not None and target <= 0:
        return None
    gap = layout.gap_cm
    min_side = 5.0
    base_area = layout.packed_area_cm2
    eff_target = 1.0 if target is None else target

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
    complete = False
    next_index = max((i.index for i in layout.items), default=0) + 1
    for _ in range(max_fillers):
        if target is not None and cur.overall_utilization + 1e-9 >= eff_target:
            complete = True
            break
        holes = usable_holes(cur)
        if not holes:
            complete = True
            break
        w, h = max(holes, key=lambda t: t[0] * t[1])
        w = math.floor(w * 10) / 10.0
        h = math.floor(min(h, chunk_cm) * 10) / 10.0
        if w < min_side or h < min_side:
            complete = True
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

    planned_area = sum(s.area_cm2 for s in specs)
    projected = cur.overall_utilization
    max_util = min(1.0, max(projected, (base_area + hole_area) / (W * H)))
    eff = eff_target if target is not None else max_util
    # 自动模式：补图面积即“需要的面积”；目标模式：算到目标的差额
    needed = planned_area if target is None else max(0.0, target * W * H - base_area)
    if target is None:
        reaches = complete
    else:
        reaches = complete or projected + 1e-9 >= eff_target
    return FillerPlan(
        target=eff,
        utilization=layout.overall_utilization,
        used_length_cm=H,
        target_length_cm=(base_area / (W * eff)) if eff > 0 else H,
        needed_area_cm2=needed,
        hole_area_cm2=hole_area,
        narrow_hole_cm2=narrow,
        specs=specs,
        planned_area_cm2=planned_area,
        projected_utilization=projected,
        max_utilization=max_util,
        reaches_target=reaches,
        batch_can_fill=layout.fillable_hole_area_cm2 > 0,
        min_artwork_side_cm=layout.min_artwork_side_cm,
    )
