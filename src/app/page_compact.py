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


def _place(order, width, length, gap, max_pages, rows=None):
    """按纵坐标扫描，只保留尚未越过底边的图稿。宽高均包含一份间距。"""
    active = []
    page = y = 0
    for item, w, h, rotated, right in order:
        while True:
            if y+h > length+gap:
                page += 1
                if page >= max_pages:
                    return math.inf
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
            y = min(a[2] for a in active)
            active = [a for a in active if a[2] > y]
    return page*length + max(a[2] for a in active)-gap


def sweep(result, deadline):
    """在原搜索预算内尝试换序、旋转和左右贴边。"""
    width, length, gap = map(cm_to_units, (result.roll_width_cm, result.roll_length_cm, result.gap_cm))
    pages = result.rolls
    order = [(p.item, cm_to_units(p.w_cm)+gap, cm_to_units(p.h_cm)+gap, p.rotated, False)
             for page in pages for p in sorted(page.placements, key=lambda p: (p.y_cm, p.x_cm))]
    if not order or time.monotonic() >= deadline or any(
            w > width+gap or h > length+gap for _, w, h, _, _ in order):
        return result
    rng = random.Random(width + result.polish_passes)
    best = sum(cm_to_units(page.max_length_cm) for page in pages)
    winner = None
    cost = _place(order, width, length, gap, len(pages))
    if cost < best:
        best, winner = cost, order.copy()
    for step in range(400000):
        if step % 64 == 0 and time.monotonic() >= deadline:
            break
        a, b = rng.randrange(len(order)), rng.randrange(len(order))
        u, v = order[a], order[b]
        if rng.random() < .21:
            item, w, h, rotated, right = u
            if rng.random() < .4:
                order[a] = (item, w, h, rotated, not right)
            elif h <= width+gap and w <= length+gap:
                order[a] = (item, h, w, not rotated, right)
            else:
                continue
        else:
            order[a], order[b] = v, u
        new = _place(order, width, length, gap, len(pages))
        if new < best:
            best, winner = new, order.copy()
        temperature = 1100 * math.exp(-5*(step % 40000)/40000)
        if new <= cost or rng.random() < math.exp((cost-new)/temperature):
            cost = new
        else:
            order[a], order[b] = u, v
    if winner is None:
        return result
    rows = [[]]
    _place(winner, width, length, gap, len(pages), rows)
    out = _validated_pages(rows, pages, result.roll_width_cm, result.roll_length_cm, result.gap_cm)
    if out is pages:
        return result
    out[-1] = replace(out[-1], max_length_cm=out[-1].used_length_cm)
    return replace(result, rolls=out, suggestions=[], polish_passes=result.polish_passes+1)
