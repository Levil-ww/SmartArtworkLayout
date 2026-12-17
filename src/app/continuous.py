"""Independent long-strip candidate with integer coordinates and virtual gaps."""
import random
import time
from itertools import combinations
from dataclasses import replace

from .strip_search import (_drop, _insert_column, _strip_height, _rebuild_blocks,
                           _validated_pages, refine_paths)
from .models import LayoutResult, RollLayout, cm_to_units


def candidates(pieces, W, L):
    variants = pieces + [(i, h, w, 0, not r) for i, w, h, x, r in pieces if h <= W and h != w]
    variants = [p for p in variants if p[1] <= W and p[2] <= L]
    best = {}

    def add(row, H):
        if H > L:
            return
        waste = W * H - sum((p[1] * p[2] for p in row))
        if waste * 100 > 7 * W * H:
            return
        key = tuple(sorted((p[0] for p in row)))
        if key not in best or waste < best[key][0]:
            best[key] = (waste, row)
    for a, b in combinations(variants, 2):
        i, w, h, _, r = a
        j, u, v, _, s = b
        if i == j or w + u > W:
            continue
        if (w + u) * 100 >= 93 * W:
            add((a, (j, u, v, w, s)), max(h, v))
        for k, x, y, _, t in variants:
            if k == i or k == j:
                continue
            if i < k and j < k and (93 * W <= (w + u + x) * 100 <= 100 * W):
                add((a, (j, u, v, w, s), (k, x, y, w + u, t)), max(h, v, y))
            if w + x <= W and 93 * W <= 100 * (w + max(u, x)) and (j < k):
                add((a, (j, u, v, w, s), (k, x, y, w, t)), max(h, v + y))
            if u + x <= W and 93 * W <= 100 * (u + max(w, x)) and (i < k):
                add((b, (i, w, h, u, r), (k, x, y, u, t)), max(v, h + y))
    return list(best.values())


def select_blocks(opts, n, penalty=20):
    from ortools.sat.python import cp_model
    model = cp_model.CpModel()
    by = [[] for _ in range(n)]
    terms = []
    for loss, row in opts:
        gain = sum((w * h for _, w, h, _, _ in row)) - penalty * loss
        if gain <= 0:
            continue
        var = model.new_bool_var('')
        for p in row:
            by[p[0]].append(var)
        terms.append((gain, var, (loss, row)))
    if not terms:
        return []
    for group in by:
        model.add_at_most_one(group)
    model.maximize(sum((g * v for g, v, _ in terms)))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = 1
    if solver.solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return []
    return [row for _, v, row in terms if solver.value(v)]


def cost(pages, W, L, g):
    return (len(pages) - 1) * (L - g) + _strip_height(pages[-1], W) - g


def start(args, expired):
    pieces, opts, W, L, g, penalty = args
    # For a pair, direct insertion tries both orientations without solver startup.
    blocks = select_blocks(opts, len(pieces), penalty) if len(pieces) > 2 else []
    used = {p[0] for _, row in blocks for p in row}
    rest = [p for p in pieces if p[0] not in used]
    plans = []
    for seed in range(16):
        if expired():
            break
        rng = random.Random(seed)
        rng.shuffle(blocks)
        rng.shuffle(rest)
        if seed % 2 == 0:
            rest.sort(key=lambda p: -p[1] * p[2])
        pages = [[]]
        for _, row in blocks:
            if _strip_height(pages[-1] + list(row), W) > L:
                pages.append([])
            pages[-1].extend(row)
        for p in rest:
            for j, page in enumerate(pages):
                trial = _insert_column(page, p, W, L)
                if trial:
                    pages[j] = trial
                    break
            else:
                trial = _insert_column([], p, W, L)
                if not trial:
                    raise ValueError(p)
                pages.append(trial)
        plans.append((penalty, pages))
    if not plans:
        return None
    return min(plans, key=lambda e: cost(e[1], W, L, g))


def split(seq, W, L, g):
    """Try both feed directions and shift the cut by relocating nearby pieces."""
    plans = []
    for order in (seq, seq[::-1]):
        _, rows, _ = _drop(order, W, 10 ** 10)
        by_id = {p[0]: p for p in order}
        ordered = [by_id[p[0]] for p in sorted(rows, key=lambda r: r[2])]
        for fill in (False, True):
            _, placed, tail = _drop(ordered, W, L, backfill=fill)
            front = [by_id[p[0]] for p in placed]
            if not tail:
                return [front]
            for count in (0, 2, 5, 9):
                left = front[:len(front) - count] if count < len(front) else []
                right = tail[min(count + 2, len(tail)):]
                group = front[len(left):] + tail[:count + 2]
                for p in sorted(group, key=lambda p: -p[1] * p[2]):
                    fit = _insert_column(left, p, W, L)
                    if fit:
                        left = fit
                    else:
                        right = [p] + right
                pages = [left]
                while right:
                    _, placed, right = _drop(right, W, L, backfill=True)
                    if not placed:
                        raise ValueError('piece exceeds page length')
                    pages.append([by_id[p[0]] for p in placed])
                plans.append(pages)
    return min(plans, key=lambda p: cost(p, W, L, g))


def refine_single(plan, W, L, g, stop, deadline):
    """Use the remaining strip budget even when no page cut is necessary."""
    best = plan
    for step in range(24):
        def expired():
            return stop.is_set() or time.monotonic() >= deadline
        if expired():
            break
        seq = _rebuild_blocks(best[0], W, 450, 31+step, expired, step%2, "edge" if step%3 == 2 else True)
        if cost([seq], W, L, g) < cost(best, W, L, g):
            best = [seq]
    return best


def long_roll(scan, width, length, gap, stop, seconds=45):
    """Generate multiple starts from this scan only and keep the shortest valid cut."""
    started = time.monotonic()
    deadline = started + seconds
    g = cm_to_units(gap)
    W, L = cm_to_units(width)+g, cm_to_units(length)+g
    items = [i for i in scan.items if not i.excluded]
    pieces = [(j, cm_to_units(i.actual_w_cm)+g, cm_to_units(i.actual_h_cm)+g, 0, False)
              for j, i in enumerate(items)]
    if (stop.is_set() or seconds <= 0 or len(items) < 2 or
            any(min(w,h) > W or max(w,h) > L or min(w,h) <= g for _,w,h,_,_ in pieces)):
        return None
    if len(items) < 20:
        seconds = min(seconds, 3.0)
        deadline = started + seconds
    # Bound cubic enumeration for large batches. Each block uses local ids,
    # then all blocks share one continuous strip and a common page cut.
    chunks = []
    size = 96 if len(items) > 150 else len(items)
    for offset in range(0, len(items), size):
        if stop.is_set() or time.monotonic() >= deadline:
            return None
        local = [(j, *piece[1:]) for j, piece in enumerate(pieces[offset:offset+size])]
        chunks.append((offset, local, candidates(local, W, L)))
    plans = []
    for phase, penalty in enumerate((18, 14, 25), 1):
        until = started + seconds * phase * .20
        def expired():
            return stop.is_set() or time.monotonic() >= until
        if expired():
            continue
        seq = []
        for offset, local, opts in chunks:
            if expired():
                break
            seed = start((local, opts, W, L*len(local), g, penalty), expired)
            if not seed:
                break
            seq.extend((idx+offset, *piece) for idx, *piece in seed[1][0])
        if len(seq) != len(items) or stop.is_set():
            continue
        j = 0
        while len(seq) <= 180 and not expired():
            seq = _rebuild_blocks(seq, W, 450, 31+j, expired, j%2, True)
            j += 1
        plans.append(split(seq, W, L, g))
    # A slow block solve can consume all three seed windows. Use the
    # remaining refinement budget for direct insertion without a solver.
    if not plans and not stop.is_set() and time.monotonic() < deadline:
        fallback = [[]]
        for piece in sorted(pieces, key=lambda p: -p[1]*p[2]):
            if stop.is_set() or time.monotonic() >= deadline:
                return None
            page = _insert_column(fallback[-1], piece, W, L)
            if not page:
                page = _insert_column([], piece, W, L)
                if not page:
                    return None
                fallback.append(page)
            else:
                fallback[-1] = page
        plans.append(fallback)
    if not plans or stop.is_set():
        return None
    seqs = min(plans, key=lambda p: cost(p, W, L, g))
    if len(seqs) == 1:
        seqs = refine_single(seqs, W, L, g, stop, deadline)
    rows = []
    for page in seqs:
        _, placed, rest = _drop(page, W, L)
        if rest or not placed:
            return None
        rows.append([(items[j], x, y, w, h, rot) for j,x,y,w,h,rot in placed])
    placeholder = RollLayout(1, width, length, [], [], 0)
    rolls = _validated_pages(rows, [placeholder], width, length, gap)
    if not rolls or not rolls[0].placements:
        return None
    rolls = refine_paths(rolls, width, length, gap, stop, deadline)
    rolls[-1] = replace(rolls[-1], max_length_cm=rolls[-1].used_length_cm)
    return LayoutResult(folder=scan.folder, items=scan.items, rolls=rolls, unplaced=[],
                        excluded=[i for i in scan.items if i.excluded], suggestions=[],
                        expected_count=scan.expected_count, warnings=[], roll_width_cm=width,
                        roll_length_cm=length, gap_cm=gap, elapsed_sec=time.monotonic()-started,
                        search_trials=len(plans), page_mode=True)


def continue_roll(result, stop, rounds=4, seconds=20):
    """Yield only shorter validated cuts while the other orders are running."""
    from .pages import _material_cost_cm
    from .strip_search import polish_page_result
    for step in range(rounds):
        if stop.is_set() or len(result.rolls) < 2:
            return
        remaining = seconds
        if step == 0 and seconds >= 10:
            from .band_exchange import optimize
            started = time.monotonic()
            candidate = optimize(result, min(4, seconds / 4), seed=4, stop=stop)
            if stop.is_set():
                return
            if candidate is not result:
                result = candidate
                yield result
                if len(result.rolls) < 2:
                    return
            remaining -= time.monotonic() - started
            if remaining <= 0 or stop.is_set():
                return
        trial = polish_page_result(result, stop, remaining, targeted="edge" if step%2 else True)
        if stop.is_set():
            return
        length = result.roll_length_cm
        if _material_cost_cm(trial.rolls, length) < _material_cost_cm(result.rolls, length) - .001:
            result = trial
            yield result
        else:
            # Vary the next seed without publishing a tie.
            result = replace(result, polish_passes=result.polish_passes+3)
