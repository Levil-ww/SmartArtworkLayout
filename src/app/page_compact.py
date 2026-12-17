"""多页收尾：跨页扫描排放，再固定纵坐标减少内部空白。"""
from dataclasses import replace
import math
import random
import time

from .models import cm_to_units
from .packer import _free_regions_cm
from .layout_templates import _valid_page
from .report import _roll_void
from .strip_search import _validated_pages


def compact(result, stop):
    """试不同的左右顺序。仅采用不改变页长且内部空白更小的结果。"""
    rng = random.Random(1)
    pages = list(result.rolls)
    gap = cm_to_units(result.gap_cm)
    changed = False
    for k, page in enumerate(pages):
        ps = page.placements
        if stop.is_set() or not 0 < len(ps) <= 180:
            continue
        ids = range(len(ps))
        y = [cm_to_units(p.y_cm) for p in ps]
        bottom = [cm_to_units(p.bottom_cm) for p in ps]
        widths = [cm_to_units(p.w_cm) for p in ps]
        neighbors = [[j for j in ids if i != j and y[i] < bottom[j]+gap
                      and y[j] < bottom[i]+gap] for i in ids]
        order = sorted(ids, key=lambda i: ps[i].x_cm)
        limit = cm_to_units(page.width_cm)
        best = _roll_void(page)[1]
        winner = None
        # 先保留原左右顺序，再尝试长图靠左和局部交换。
        for step in range(min(500, 12000 // len(ps))):
            if stop.is_set():
                return result
            trial = order.copy()
            if step == 1:
                trial.sort(key=lambda i: -ps[i].h_cm)
            elif step:
                i = rng.choice(trial)
                if not neighbors[i]:
                    continue
                j = rng.choice(neighbors[i])
                a, b = trial.index(i), trial.index(j)
                trial[a], trial[b] = trial[b], trial[a]
            ends = {}
            for i in trial:
                left = max((ends[j]+gap for j in neighbors[i] if j in ends), default=0)
                ends[i] = left + widths[i]
                if ends[i] > limit:
                    break
            else:
                moved = [replace(p, x_cm=(ends[i]-widths[i])/100) for i, p in enumerate(ps)]
                area = _roll_void(replace(page, placements=moved))[1]
                if area < best - 1e-6:
                    best, winner, order = area, moved, trial
        if winner and _valid_page(winner, page.width_cm, page.max_length_cm, result.gap_cm):
            pages[k] = replace(page, placements=winner, free_rects_cm=_free_regions_cm(
                winner, page.width_cm, page.max_length_cm))
            changed = True
    return replace(result, rolls=pages, suggestions=[]) if changed else result


def _place(order, width, length, gap, max_pages, rows=None, metrics=None):
    """按纵坐标扫描，只保留尚未越过底边的图稿。宽高均包含一份间距。"""
    # 扫描线右端覆盖面积减去图稿面积即内部空白（含间距）。
    envelope = 0
    active = []
    page = y = 0
    for item, w, h, rotated, right in order:
        while True:
            if y+h > length+gap:
                page += 1
                if page >= max_pages:
                    return math.inf
                if metrics is not None:
                    for _, edge, bottom in reversed(active):
                        if bottom > y:
                            envelope += edge * (bottom-y)
                            y = bottom
                active.clear()
                y = 0
                if rows is not None:
                    rows.append([])
            x = 0
            for left, end, _ in active:
                if x+w <= left:
                    break
                x = end
            else:
                left = width+gap
            if x+w <= left:
                if right:
                    x = left-w
                active.append((x, x+w, y+h))
                active.sort()
                if rows is not None:
                    rows[-1].append((item, x, y, w, h, rotated))
                break
            next_y = min(a[2] for a in active)
            if metrics is not None:
                envelope += active[-1][1] * (next_y-y)
            y = next_y
            active = [a for a in active if a[2] > y]
    if metrics is not None:
        for _, edge, bottom in reversed(active):
            if bottom > y:
                envelope += edge * (bottom-y)
                y = bottom
        metrics.append(envelope)
    return page*length + max(a[2] for a in active)-gap


def _pair_rows(order, span):
    """优先保留近满宽、等高的组合，把剩余图稿交给局部搜索。"""
    pool = sorted(order, key=lambda p: -p[1])
    fixed = []
    rest = []
    while pool:
        p = pool.pop(0)
        if p[1] >= .97*span:
            fixed.append(p)
            continue
        mate = next((q for q in pool if .985*span <= p[1]+q[1] <= span
                     and abs(p[2]-q[2]) <= 5), None)
        if mate is None:
            rest.append(p)
        else:
            fixed.extend((p, mate))
            pool.remove(mate)
    remaining = {p[0].index for p in rest}
    return fixed + [p for p in order if p[0].index in remaining], len(fixed)


def sweep(result, deadline, stop=None):
    """轮换整批重排和固定拼宽组合的局部重排，实际计料优先。"""
    width, length, gap = map(cm_to_units, (result.roll_width_cm, result.roll_length_cm, result.gap_cm))
    pages = result.rolls
    initial = [(p.item, cm_to_units(p.w_cm)+gap, cm_to_units(p.h_cm)+gap, p.rotated, False)
               for page in pages for p in sorted(page.placements, key=lambda p: (p.y_cm, p.x_cm))]
    if width <= 0 or not initial or time.monotonic() >= deadline or any(
            w > width+gap or h > length+gap for _, w, h, _, _ in initial):
        return result
    rng = random.Random(width + result.polish_passes)
    best = ((len(pages)-1)*length + cm_to_units(pages[-1].used_length_cm), math.inf)
    winner = None
    # 保留不同空白水平下最省料的候选，防止最短方案中间留下大洞。
    padded_area = sum(w*h for _, w, h, _, _ in initial)
    original_length = best[0]
    alternatives = {}
    paired, locked = _pair_rows(initial, width+gap)
    for phase in range(16):
        order, start = (paired.copy(), locked) if phase % 2 == 0 else (
            (winner or initial).copy(), 0)
        # 即使整批都能拼宽，也先评估一次拼宽结果。
        weight = (.2, .0, .55, .12)[phase % 4]
        cost = math.inf
        for step in range(16000):
            if step % 32 == 0 and (time.monotonic() >= deadline or (stop and stop.is_set())):
                break
            if step:
                if start == len(order):
                    break
                a = rng.randrange(start, len(order))
                b = rng.randrange(max(start,a-5), min(len(order),a+6)) if rng.random()<.6 else rng.randrange(start,len(order))
                u, v = order[a], order[b]
                if rng.random() < .25:
                    item, w, h, rotated, right = u
                    if rng.random() < .35:
                        order[a] = (item,w,h,rotated,not right)
                    elif h <= width+gap and w <= length+gap:
                        order[a] = (item,h,w,not rotated,right)
                    else:
                        continue
                else:
                    order[a], order[b] = v, u
            metrics = []
            height = _place(order, width, length, gap, len(pages), metrics=metrics)
            key = (height, metrics[0] if metrics else math.inf)
            if key < best:
                best, winner = key, order.copy()
            if metrics and height <= original_length:
                band = int(200*(metrics[0]-padded_area)/(width*height))
                if band <= 12 and (band not in alternatives or key < alternatives[band][0]):
                    alternatives[band] = key, order.copy()
            new = height + weight*metrics[0]/width if metrics else math.inf
            temperature = width*.055*math.exp(-5*step/16000)
            if new <= cost or rng.random() < math.exp((cost-new)/temperature):
                cost = new
            elif step:
                order[a], order[b] = u, v
        if time.monotonic() >= deadline or (stop and stop.is_set()):
            break
    if winner is None or (stop and stop.is_set()):
        return result
    def measure(rolls):
        _, inside, area = map(sum, zip(*map(_roll_void, rolls)))
        return inside/max(area, 1e-9)

    # 用带间距矩形与原图的面积差估计必要留白，避免小图拼宽被拒绝。
    spacing_ratio = 1 - sum((w-gap)*(h-gap) for _, w, h, _, _ in initial)/padded_area

    def rank(rolls):
        height = (len(rolls)-1)*length + cm_to_units(rolls[-1].used_length_cm)
        ratio = measure(rolls)
        # 优先同时改善用布和内部空白。小于正常间距的空白不限制拼宽。
        return (ratio > max(original_ratio, spacing_ratio)+1e-9, height, ratio)

    original_ratio = measure(pages)
    selected = result
    selected_key = rank(pages)
    for order in [winner] + [v[1] for v in alternatives.values()]:
        if stop and stop.is_set():
            return result
        rows = [[]]
        _place(order, width, length, gap, len(pages), rows)
        out = _validated_pages(rows, pages, result.roll_width_cm, result.roll_length_cm, result.gap_cm)
        if out is pages:
            continue
        if result.page_mode:
            out[-1] = replace(out[-1], max_length_cm=out[-1].used_length_cm)
        key = rank(out)
        if key < selected_key:
            selected_key = key
            selected = replace(result, rolls=out, suggestions=[], polish_passes=result.polish_passes+1)
    return selected


def refine_auto(result, stop, seconds=6):
    """自动排版最终候选。保留人工排布、补图和未排清单。"""
    if (stop.is_set() or result.pattern_source or result.unplaced or result.filler_indices
            or not result.rolls or (not result.page_mode and len(result.rolls)>1)):
        return result
    count = sum(len(p.placements) for p in result.rolls)
    candidate = result
    if 2 <= count <= 360 and seconds > 0:
        candidate = sweep(result, time.monotonic()+seconds, stop)
    if stop.is_set():
        return result
    return compact(candidate, stop)
