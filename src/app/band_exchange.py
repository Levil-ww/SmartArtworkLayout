"""Jointly assign pieces to slots and movable horizontal bands to two pages."""

import time
from dataclasses import replace
from .models import cm_to_units as unit
from .strip_search import _validated_pages


def optimize(result, seconds, delta=None, seed=1, stop=None):
    """Keep large bands anchored. Smaller bands can change the page counts."""
    rolls = result.rolls
    if (
        len(rolls) < 2
        or not result.page_mode
        or result.single_roll
        or result.unplaced
        or result.pattern_source
        or result.filler_indices
        or not all(r.placements for r in rolls)
        or seconds <= 0
    ):
        return result

    deadline = time.monotonic() + seconds

    def expired():
        return (stop is not None and stop.is_set()) or time.monotonic() >= deadline

    if expired():
        return result
    if delta is None:
        delta = max(1, round(unit(result.roll_width_cm) / 26))
    # A cheap pass can empty the last page even on very large orders.
    best = _move_tail(result, expired)
    if stop is not None and stop.is_set():
        return result
    if len(best.rolls) < 2 or expired():
        return best
    pages = best.rolls
    tail = pages[-1]
    # Bound model size per pair, not per order. Prefer pages with spare length.
    candidates = [
        i
        for i, r in enumerate(pages[:-1])
        if len(r.placements) + len(tail.placements) <= 150
    ]
    candidates.sort(key=lambda i: pages[i].used_length_cm)
    for rank, i in enumerate(candidates[:3]):
        if expired():
            break
        if len(pages[i].placements) + len(pages[-1].placements) > 150:
            continue
        pair = replace(best, rolls=[pages[i], pages[-1]])
        remaining = min(3, len(candidates)) - rank
        limit = time.monotonic() + (deadline - time.monotonic()) / remaining
        trial = _exchange(pair, delta, seed + rank, stop, limit)
        if stop is not None and stop.is_set():
            return result
        if trial is not pair:
            pages = list(pages)
            pages[i] = trial.rolls[0]
            pages[-1] = replace(trial.rolls[-1], index=pages[-1].index)
            best = replace(best, rolls=pages, suggestions=[])
    return best


def _move_tail(result, expired):
    """Move horizontal bands into earlier pages without changing their interiors."""
    rolls = result.rolls
    gap = unit(result.gap_cm)
    limit = unit(result.roll_length_cm)
    bottoms = [unit(r.used_length_cm) for r in rolls[:-1]]
    bands = []
    bottom = -gap
    for p in sorted(rolls[-1].placements, key=lambda p: p.y_cm):
        y = unit(p.y_cm)
        if y >= bottom + gap:
            bands.append([])
        bands[-1].append(p)
        bottom = max(bottom, y + unit(p.h_cm))
    if not bands or min(bottoms) + gap >= limit:
        return result

    def height(group):
        return max(unit(p.y_cm) + unit(p.h_cm) for p in group) - unit(group[0].y_cm)

    def row(p, dy):
        return (
            p.item,
            unit(p.x_cm),
            unit(p.y_cm) + dy,
            unit(p.w_cm) + gap,
            unit(p.h_cm) + gap,
            p.rotated,
        )

    changed = {}
    tail = []
    cursor = 0
    for group in sorted(bands, key=height, reverse=True):
        if expired():
            return result
        h = height(group)
        dest = max(
            (i for i, b in enumerate(bottoms) if b + gap + h <= limit),
            key=bottoms.__getitem__,
            default=None,
        )
        if dest is None:
            out = tail
            y = cursor
            cursor += h + gap
        else:
            if dest not in changed:
                changed[dest] = [row(p, 0) for p in rolls[dest].placements]
            out = changed[dest]
            y = bottoms[dest] + gap
            bottoms[dest] = y + h
        out.extend(row(p, y - unit(group[0].y_cm)) for p in group)
    if not changed:
        return result
    pages = list(rolls)
    if tail:
        changed[len(rolls) - 1] = tail
    else:
        pages.pop()
    for i, rows in changed.items():
        if expired():
            return result
        original = [pages[i]]
        checked = _validated_pages(
            [rows], original, result.roll_width_cm, result.roll_length_cm, result.gap_cm
        )
        if checked is original:
            return result
        pages[i] = checked[0]
    pages[-1] = replace(pages[-1], max_length_cm=pages[-1].used_length_cm)
    from .pages import _material_cost_cm

    if _material_cost_cm(pages, result.roll_length_cm) >= _material_cost_cm(
        rolls, result.roll_length_cm
    ):
        return result
    return replace(result, rolls=pages, suggestions=[])


def _exchange(result, delta, seed, stop, deadline):
    from ortools.sat.python import cp_model

    rolls = result.rolls

    def expired():
        return (stop is not None and stop.is_set()) or time.monotonic() >= deadline

    # Every cut needs one full gap. Include the trailing gap in both capacities.
    W, L, g = map(unit, (result.roll_width_cm, result.roll_length_cm, result.gap_cm))
    m = cp_model.CpModel()
    bands = []
    ps = []
    for page, r in enumerate(rolls):
        bottom = -g
        for p in sorted(r.placements, key=lambda p: p.y_cm):
            if unit(p.y_cm) >= bottom + g:
                bands.append((page, []))
            bands[-1][1].append(len(ps))
            ps.append(p)
            bottom = max(bottom, unit(p.y_cm + p.h_cm))
    X, Y, A, B = ([unit(getattr(p, k + "_cm")) for p in ps] for k in "xywh")
    choices = []
    used = [[] for p in ps]
    slots = []
    for i in range(len(ps)):
        if expired():
            return result
        x, y, w, h = [m.new_int_var(0, u, "") for u in (W, L, W, L)]
        slots.append((x, y, w, h))
        row = []
        for j in range(len(ps)):
            for flip, (a, b) in enumerate(((A[j], B[j]), (B[j], A[j]))):
                if a > W or abs(a - A[i]) > delta or abs(b - B[i]) > delta * 3:
                    continue
                z = m.new_bool_var("")
                row.append((z, j, flip, a, b))
                used[j].append(z)
                m.add_hint(z, int(i == j and not flip))
        choices.append(row)
        m.add_exactly_one(t[0] for t in row)
        m.add(w == sum(z * a for z, j, f, a, b in row))
        m.add(h == sum(z * b for z, j, f, a, b in row))
        m.add(x + w <= W)
    for col in used:
        m.add_exactly_one(col)
    loads = [[] for r in rolls]
    groups = []
    for page, ids in bands:
        height = m.new_int_var(1, L + g, "")
        dest = m.new_bool_var("")
        if expired():
            return result
        if len(ids) > 20:
            m.add(dest == page)
        m.add_hint(dest, page)
        groups.append((dest, ids, height))
        for n, load in enumerate(loads):
            part = m.new_int_var(0, L + g, "")
            m.add(part == height).only_enforce_if(dest if n else dest.Not())
            m.add(part == 0).only_enforce_if(dest.Not() if n else dest)
            load.append(part)
        for i in ids:
            x, y, w, h = slots[i]
            m.add(y + h + g <= height)
            m.add_hint(y, Y[i] - Y[ids[0]])
            m.add_hint(x, X[i])
        # Skip vertical relations implied by a chain of mandatory edges.
        ancestors = {i: set() for i in ids}
        for j in ids:
            u, v, a, b = slots[j]
            for i in reversed(ids[: ids.index(j)]):
                if i in ancestors[j]:
                    continue
                x, y, w, h = slots[i]
                left = x + w + g <= u if X[i] < X[j] else u + a + g <= x
                if Y[i] + B[i] + g > Y[j]:
                    m.add(left)
                elif Y[j] - Y[i] - B[i] > round(W * 0.21) or min(X[i] + A[i], X[j] + A[j]) > max(
                    X[i], X[j]
                ):
                    m.add(y + h + g <= v)
                    ancestors[j].update(ancestors[i], {i})
                else:
                    z = m.new_bool_var("")
                    m.add(y + h + g <= v).only_enforce_if(z)
                    m.add(left).only_enforce_if(z.Not())
    for load in loads:
        m.add(sum(load) <= L + g)
    for load in loads:
        m.add(sum(load) > 0)
    end = sum(loads[-1])
    m.add(end < unit(rolls[-1].used_length_cm) + g)
    m.minimize(end)
    s = cp_model.CpSolver()
    if expired():
        return result
    s.parameters.max_time_in_seconds = max(0.001, deadline - time.monotonic())
    s.parameters.num_workers = 6
    s.parameters.random_seed = seed
    status = s.solve(m)
    if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        return result
    if stop is not None and stop.is_set():
        return result
    rows = []
    for n in range(2):
        out = []
        offset = 0
        for dest, ids, height in groups:
            if s.value(dest) != n:
                continue
            for i in ids:
                _, j, f, _, _ = next(t for t in choices[i] if s.value(t[0]))
                x, y, w, h = map(s.value, slots[i])
                out.append(
                    (ps[j].item, x, offset + y, w + g, h + g, bool(ps[j].rotated ^ f))
                )
            offset = max(row[2] + row[4] for row in out)
        rows.append(out)
    pages = _validated_pages(
        rows, rolls, result.roll_width_cm, result.roll_length_cm, result.gap_cm
    )
    if pages is rolls or pages[-1].used_length_cm >= rolls[-1].used_length_cm:
        return result
    pages[-1] = replace(pages[-1], max_length_cm=pages[-1].used_length_cm)
    return replace(result, rolls=pages, suggestions=[])
