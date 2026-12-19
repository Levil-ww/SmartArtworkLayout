"""Multi-page strip search using only the current automatic placements."""
import math
import random
import time

from .models import Placement, RollLayout, cm_to_units, units_to_cm
from .packer import _Packed, _PackResult, _free_regions_cm, _layout_is_valid


def _strip_height(order, width):
    """Height-only skyline, storing just the right edge and level of each span."""
    return _extend_height(order, [(width, 0)], 0)


def _extend_height(order, spans, height):
    for _, w, h, x, _ in order:
        end = x + w
        first = 0
        while spans[first][0] <= x:
            first += 1
        last = first
        edge, y = spans[first]
        while edge < end:
            last += 1
            edge, level = spans[last]
            if level > y:
                y = level
        top = y + h
        if top > height:
            height = top
        stop = last + 1 if edge == end else last
        if x and (not first or spans[first-1][0] != x):
            spans[first:stop] = [(x, spans[first][1]), (end, top)]
        else:
            spans[first:stop] = [(end, top)]
    return height


class _HeightCache:
    """Reuse only the unchanged prefix of the previous trial, accepted or rejected.

    The annealer copies lists and replaces immutable piece tuples. Identity thus
    guarantees equal dimensions and anchors without comparing ImageItem metadata.
    """
    def __init__(self, width):
        self.previous = []
        self.height = 0
        self.checkpoints = [([(width, 0)], 0)]

    def __call__(self, order):
        previous = self.previous
        common = 0
        for a, b in zip(previous, order):
            if a is not b:
                break
            common += 1
        if common == len(previous) == len(order):
            return self.height
        block = 12
        index = common // block
        del self.checkpoints[index+1:]
        spans, height = self.checkpoints[index]
        spans = spans.copy()
        start = index * block
        while start + block <= len(order):
            height = _extend_height(order[start:start+block], spans, height)
            self.checkpoints.append((spans.copy(), height))
            start += block
        self.previous = order
        self.height = _extend_height(order[start:], spans, height)
        return self.height


def _drop(order, width, limit=None, backfill=False, profiles=None):
    """Drop at fixed horizontal positions. Optionally defer overflow to the next page."""
    if limit is None and profiles is None:
        return _strip_height(order, width), [], []
    skyline = [(0, width, 0)]
    if profiles is not None:
        profiles.append(skyline.copy())
    height = 0
    placed, deferred = [], []
    for index, (item, w, h, x, rotated) in enumerate(order):
        right = x + w
        start = 0
        while skyline[start][1] <= x:
            start += 1
        stop, y = start, 0
        while stop < len(skyline) and skyline[stop][0] < right:
            if skyline[stop][2] > y:
                y = skyline[stop][2]
            stop += 1
        if limit is not None:
            if y + h > limit:
                if not backfill:
                    deferred = order[index:]
                    break
                deferred.append(order[index])
                continue
            placed.append((item, x, y, w, h, rotated))
        left, _, low = skyline[start]
        _, end, high = skyline[stop - 1]
        replacement = [(x, right, y + h)]
        if x > left:
            replacement.insert(0, (left, x, low))
        if end > right:
            replacement.append((right, end, high))
        skyline[start:stop] = replacement
        if profiles is not None:
            profiles.append(skyline.copy())
        if y + h > height:
            height = y + h
    return height, placed, deferred


def improve(pages, width_cm, page_cm, gap_cm, steps, deadline=None):
    """Anneal the uncut strip, accepting only complete, shorter fixed-page layouts."""
    width, length, gap = map(cm_to_units, (width_cm, page_cm, gap_cm))
    W, L = width + gap, length + gap
    order = [(p.item, cm_to_units(p.w_cm) + gap, cm_to_units(p.h_cm) + gap,
              cm_to_units(p.x_cm), p.rotated)
             for page in pages for p in sorted(page.placements, key=lambda p: p.y_cm)]
    n = len(order)
    if not n or any(x < 0 or x + w > W or h > L for _, w, h, x, _ in order):
        return pages
    record = (len(pages) - 1) * length + cm_to_units(pages[-1].used_length_cm)
    best = None

    def consider(sequence):
        nonlocal record, best
        for backfill in (False, True):
            trial = []
            pending = sequence
            while pending and len(trial) * length < record:
                height, rows, pending = _drop(pending, W, L, backfill)
                if not rows:
                    return
                trial.append(rows)
                material = (len(trial) - 1) * length + height - gap
                if not pending and material < record:
                    record, best = material, trial

    rng = random.Random(42)
    # A small final page needs a smooth overflow cost across the last cut.
    eliminate = len(pages) == 3 and pages[-1].used_length_cm < page_cm * .25

    cached_height = _HeightCache(W) if n >= 36 and deadline is None else None

    def objective(sequence):
        if not eliminate:
            return cached_height(sequence) if cached_height else _strip_height(sequence, W)
        _, _, rest = _drop(sequence, W, L)
        return L + _drop(rest, W)[0]

    cost = objective(order)
    consider(order)
    for step in range(steps):
        if deadline is not None and step % 64 == 0 and time.monotonic() >= deadline:
            break
        trial = order.copy()
        a = rng.randrange(n)
        b = (a + rng.randint(-6, 6)) % n if rng.random() < .7 else rng.randrange(n)
        move = rng.random()
        if move < .2:
            trial[a], trial[b] = trial[b], trial[a]
        elif move < .4:
            trial.insert(a, trial.pop(b))
        else:
            item, w, h, x, rotated = trial[a]
            if h <= W and w <= L and rng.random() < .45:
                w, h, rotated = h, w, not rotated
            other_w, other_x = order[b][1], order[b][3]
            x = rng.choice([0, W-w, other_w, W-w-other_w, x, W-w-x,
                            other_x+other_w, other_x-w])
            trial[a] = item, w, h, min(max(x, 0), W-w), rotated
        # A clamped move may leave every slot unchanged. Keep the acceptance
        # and periodic page checks below, including their random sequence.
        value = cost if trial == order else objective(trial)
        temperature = (550 * (.02 ** (step / steps)) if eliminate else
                       W * .076 * (.025 ** (step / steps)))
        if value <= cost or rng.random() < math.exp((cost - value) / temperature):
            order, cost = trial, value
            if step % 30 == 0 or (eliminate and value < record):
                consider(order)
    consider(order)
    if not best:
        return pages
    return _validated_pages(best, pages, width_cm, page_cm, gap_cm)


def _validated_pages(best, pages, width_cm, page_cm, gap_cm):
    width, length, gap = map(cm_to_units, (width_cm, page_cm, gap_cm))
    result = []
    for index, rows in enumerate(best, pages[0].index):
        packed = [_Packed(i, x, y, w-gap, h-gap, r) for i, x, y, w, h, r in rows]
        used = max(p.y + p.h for p in packed)
        if not _layout_is_valid(_PackResult(packed, [], [], used), width, length, gap):
            return pages
        ps = [Placement(p.item, units_to_cm(p.x), units_to_cm(p.y),
                        units_to_cm(p.w), units_to_cm(p.h), p.rotated) for p in packed]
        result.append(RollLayout(index, width_cm, page_cm, ps,
                                 _free_regions_cm(ps, width_cm, page_cm), units_to_cm(used)))
    return result


def refine_cut(pages, width_cm, page_cm, gap_cm, steps, deadline=None):
    """Move the last cut while exchanging pieces between adjacent columns."""
    if len(pages) < 2 or steps <= 0:
        return pages
    width, length, gap = map(cm_to_units, (width_cm, page_cm, gap_cm))
    W, L = width + gap, length + gap
    pair = pages[-2:]
    cut = len(pair[0].placements)
    order = [(p.item, cm_to_units(p.w_cm) + gap, cm_to_units(p.h_cm) + gap,
              cm_to_units(p.x_cm), p.rotated)
             for page in pair for p in sorted(page.placements, key=lambda p: p.y_cm)]
    n = len(order)
    if not 0 < cut < n or any(x < 0 or x + w > W or h > L for _, w, h, x, _ in order):
        return pages

    front = _HeightCache(W) if n >= 36 and deadline is None else None
    tail = _HeightCache(W) if front else None

    def score(seq, boundary):
        left = front(seq[:boundary]) if front else _strip_height(seq[:boundary], W)
        right = tail(seq[boundary:]) if tail else _strip_height(seq[boundary:], W)
        # Allow temporary overflow while exploring; unused first-page space
        # is cheaper than overflow but cannot be recovered after printing.
        return right + 1.3 * max(0, left-L) + .45 * max(0, L-left), left, right

    record = cm_to_units(pair[-1].used_length_cm) + gap
    short_tail = record < L / 4
    rng = random.Random(0 if short_tail else 2)
    initial = (100 if short_tail else 450) * W / 14430
    cost, current_left, current_right = score(order, cut)
    best = None
    for step in range(steps):
        if deadline is not None and step % 64 == 0 and time.monotonic() >= deadline:
            break
        trial, boundary = order.copy(), cut
        a = rng.randrange(n)
        b = rng.randrange(n) if rng.random() < .35 else (a + rng.randint(-8, 8)) % n
        move = rng.random()
        if move < .05:
            boundary = max(1, min(n-1, cut + rng.choice([-1, 1])))
        elif move < .30:
            # Swap the pieces, keeping the horizontal anchors of both slots.
            i, w, h, x, r = trial[a]
            k, v, z, y, s = trial[b]
            trial[a] = k, v, z, min(W-v, x), s
            trial[b] = i, w, h, min(W-w, y), r
        elif move < .45:
            trial.insert(a, trial.pop(b))
        elif move < .55:
            trial[a], trial[b] = trial[b], trial[a]
        else:
            item, w, h, x, rotated = trial[a]
            if h <= W and w <= L and rng.random() < .4:
                w, h, rotated = h, w, not rotated
            other_w, other_x = trial[b][1], trial[b][3]
            x = rng.choice([0, W-w, other_w, W-w-other_w, x, W-w-x,
                            other_x+other_w, other_x-w])
            trial[a] = item, w, h, min(max(x, 0), W-w), rotated
        if boundary == cut and trial == order:
            value, left, right = cost, current_left, current_right
        else:
            value, left, right = score(trial, boundary)
        if left <= L and right < record:
            record, best = right, (trial, boundary)
        temperature = initial * .025 ** (step / steps)
        if value <= cost or rng.random() < math.exp((cost-value) / temperature):
            order, cut, cost = trial, boundary, value
            current_left, current_right = left, right
    if best is None:
        return pages
    seq, boundary = best
    rows = [_drop(part, W, L)[1] for part in (seq[:boundary], seq[boundary:])]
    if sum(map(len, rows)) != n:
        return pages
    return pages[:-2] + _validated_pages(rows, pair, width_cm, page_cm, gap_cm)


def reverse_refine(pages, width_cm, page_cm, gap_cm, steps, deadline=None):
    """Search from opposite ends without rotating the artwork itself."""
    from dataclasses import replace

    if len(pages) < 2:
        return pages
    pair = pages[-2:]
    original = pair[-1].used_length_cm
    for fraction in (.75, 1, 1.25):
        if deadline is not None and time.monotonic() >= deadline:
            break
        mirrored = []
        for page in pair:
            ps = [replace(p, x_cm=round(width_cm - p.right_cm, 2),
                          y_cm=round(page.used_length_cm - p.bottom_cm, 2))
                  for p in page.placements]
            mirrored.append(replace(page, placements=ps, free_rects_cm=[]))
        pair = refine_cut(mirrored, width_cm, page_cm, gap_cm,
                          int(steps * fraction), deadline)
    if pair[-1].used_length_cm >= original - .001:
        return pages
    # The last pass may have mirrored the incumbent without improving it.
    return pages[:-2] + [replace(page, free_rects_cm=_free_regions_cm(
        page.placements, width_cm, page_cm)) for page in pair]


def _insert_column(seq, piece, width, limit):
    """Find an insertion by matching the floor and reversed ceiling at each cut."""
    item, w, h, _, rotated = piece
    floors, ceilings = [], []
    if _drop(seq, width, profiles=floors)[0] > limit:
        return None
    _drop(seq[::-1], width, profiles=ceilings)
    shortest = min(w, h)
    best = None
    for j, (low, high) in enumerate(zip(floors, reversed(ceilings))):
        # Moving left until an edge is reached cannot worsen either clearance.
        # Even the lowest floor plus the shallowest ceiling must fit.
        floor = low[0][2]
        for _, _, level in low:
            if level < floor:
                floor = level
        ceiling = high[0][2]
        for _, _, level in high:
            if level < ceiling:
                ceiling = level
        lower = floor + ceiling
        if lower + shortest > limit:
            continue
        edges = {a for a, _, _ in low + high}
        for u, v, rot in ((w, h, rotated), (h, w, not rotated)):
            if u > width or v + lower > limit:
                continue
            for x in edges:
                if x + u > width:
                    continue
                end = x + u
                y = 0
                for a, b, t in low:
                    if a < end and b > x and t > y:
                        y = t
                if y + v > limit:
                    continue
                z = 0
                for a, b, t in high:
                    if a < end and b > x and t > z:
                        z = t
                if y + v + z <= limit:
                    limit = y + v + z - 1
                    best = j, (item, u, v, x, rot)
    if best is None:
        return None
    j, placed = best
    return seq[:j] + [placed] + seq[j:]


def _column_exchange(seqs, width, length, expired):
    """Remove a height-critical piece and try both orders of a two-piece repair."""
    tail = seqs[-1]
    height = best = _drop(tail, width)[0]
    for j, piece in enumerate(tail):
        rest = tail[:j] + tail[j+1:]
        if expired() or _drop(rest, width)[0] >= best:
            continue
        if len(seqs) > 1:
            front = seqs[-2]
            for b, other in enumerate(front):
                if expired():
                    return
                if min(other[1:3]) > min(piece[1:3]) + 500:
                    continue
                new_tail = _insert_column(rest, other, width, best-1)
                if new_tail:
                    new_front = _insert_column(front[:b]+front[b+1:], piece, width, length)
                    if new_front:
                        best = _drop(new_tail, width)[0]
                        seqs[-2:] = [new_front, new_tail]
            if best < height:
                return
        for b, other in enumerate(rest):
            if expired():
                return
            base = rest[:b] + rest[b+1:]
            for first, second in ((piece, other), (other, piece)):
                trial = _insert_column(base, first, width, best-1)
                if trial:
                    trial = _insert_column(trial, second, width, best-1)
                if trial:
                    best = _drop(trial, width)[0]
                    seqs[-1] = trial
        if best < height:
            return


def refine_columns(pages, width_cm, page_cm, gap_cm, deadline=None, rounds=6):
    """Rebuild complementary columns from automatic placements on the last two pages."""
    def expired():
        return deadline is not None and time.monotonic() >= deadline

    if not pages or expired():
        return pages
    pair = pages[-2:]
    gap = cm_to_units(gap_cm)
    width, length = cm_to_units(width_cm)+gap, cm_to_units(page_cm)+gap
    seqs = [[(p.item, cm_to_units(p.w_cm)+gap, cm_to_units(p.h_cm)+gap,
              cm_to_units(p.x_cm), p.rotated)
             for p in sorted(page.placements, key=lambda p: p.y_cm)] for page in pair]
    if any(not seq or len(seq) > 180 for seq in seqs):
        return pages
    rng = random.Random(13)
    for _ in range(rounds):
        if expired():
            break
        for seq in seqs:
            for _ in range(8):
                if expired():
                    break
                j = rng.randrange(len(seq))
                trial = _insert_column(seq[:j]+seq[j+1:], seq[j], width, _drop(seq, width)[0])
                if trial:
                    seq[:] = trial
            seq.reverse()
        if len(seqs) == 2:
            front = seqs[:1]
            _column_exchange(front, width, length, expired)
            seqs[0] = front[0]
        for k in reversed(range(len(seqs))):
            seq = seqs[k]
            for _ in range(4):
                height = _drop(seq, width)[0]
                for j in reversed(range(len(seq))):
                    if expired():
                        break
                    rest = seq[:j]+seq[j+1:]
                    if _drop(rest, width)[0] >= height:
                        continue
                    if k and rest:
                        front = _insert_column(seqs[k-1], seq[j], width, length)
                        if front:
                            seqs[k-1], seq = front, rest
                            break
                    trial = _insert_column(rest, seq[j], width, height-1)
                    if trial:
                        seq = trial
                        break
                else:
                    break
            seqs[k] = seq
        _column_exchange(seqs, width, length, expired)
    return _accept_rebuild(pages, pair, seqs, width_cm, page_cm, gap_cm)


def _edge_weights(seq, width):
    """Charge each band of right-edge waste to its rightmost rectangle."""
    _, rows, _ = _drop(seq, width, sum(p[2] for p in seq))
    weights = [0] * len(rows)
    events = []
    for i, (_, x, y, w, h, _) in enumerate(rows):
        events.extend(((y, 1, i), (y+h, 0, i)))
    active = {}
    prev = 0
    for y, opening, i in sorted(events):
        if active and y > prev:
            owner = max(active, key=active.get)
            weights[owner] += (width-active[owner]) * (y-prev)
        if opening:
            active[i] = rows[i][1] + rows[i][3]
        else:
            del active[i]
        prev = y
    return weights


def _gap_weights(seq, width):
    """Share the unused area of each horizontal band among its active pieces."""
    _, rows, _ = _drop(seq, width, sum(p[2] for p in seq))
    edges = sorted({y for _, _, y, _, _, _ in rows} |
                   {y+h for _, _, y, _, h, _ in rows})
    weights = [0.0] * len(rows)
    for y, end in zip(edges, edges[1:]):
        active = [i for i, (_, _, top, _, h, _) in enumerate(rows) if top <= y < top+h]
        if active:
            unused = width - sum(rows[i][3] for i in active)
            share = unused * (end-y) / len(active)
            for i in active:
                weights[i] += share
    return weights


def _rebuild_blocks(seq, width, attempts, seed, expired, wide=False, targeted=False):
    """Reinsert small groups across complementary floor and ceiling profiles."""
    rng = random.Random(seed)
    height = _drop(seq, width)[0]
    measure = _edge_weights if targeted == "edge" else _gap_weights
    weights = measure(seq, width) if targeted else []
    # Only contiguous, size-sorted removals can be repeated without consuming
    # random numbers. Track both traversal directions until a layout changes.
    tried = set()
    reverse = False
    for step in range(attempts):
        if expired():
            break
        if step % 2:
            seq = seq[::-1]
            weights.reverse()
            reverse = not reverse
        start = rng.randrange(len(seq))
        size = rng.randint(6, 13) if wide else rng.randint(3, 7)
        if step % 3:
            if weights and sum(weights):
                center = rng.choices(range(len(seq)), weights)[0]
                start = max(0, center - rng.randrange(size))
            if step % 4 and not targeted:
                key = reverse, start, min(size, len(seq) - start)
                if key in tried:
                    continue
                tried.add(key)
            group = seq[start:start+size]
            base = seq[:start] + seq[start+size:]
        else:
            ids = set(rng.sample(range(len(seq)), min(size, len(seq))))
            group = [p for k, p in enumerate(seq) if k in ids]
            base = [p for k, p in enumerate(seq) if k not in ids]
        if _drop(base, width)[0] >= height:
            continue
        if step % 4:
            group.sort(key=lambda p: p[1]*p[2], reverse=True)
        else:
            rng.shuffle(group)
        for piece in group:
            base = _insert_column(base, piece, width, height-1)
            if not base:
                break
        if base:
            tried.clear()
            seq = base
            if targeted:
                weights = measure(seq, width)
            height = _drop(seq, width)[0]
    return seq


def width_order(pieces, width):
    """Build a competing input order from overlapping sets of width matches."""
    pool = sorted(pieces, key=lambda p: p[1]*p[2], reverse=True)
    result = []
    while pool:
        anchor = pool.pop(0)
        def mismatch(p):
            return min((width-u-v + abs(h-k) for u, h in (anchor[1:3], anchor[2:0:-1])
                        for v, k in (p[1:3], p[2:0:-1]) if u+v <= width),
                       default=width*2)
        nearby = sorted(pool, key=mismatch)[:7]
        chosen = {id(p) for p in nearby}
        nearby.extend([p for p in reversed(pool) if id(p) not in chosen][:4])
        groups = _width_groups([anchor]+nearby, width)
        row = next(g for g in groups if any(p[0] is anchor[0] for p in g))
        taken = {id(p[0]) for p in row}
        pool = [p for p in pool if id(p[0]) not in taken]
        result.extend(p[0] for p in row)
    return result



def _width_groups(pieces, width):
    """Select disjoint two/three-piece rows by maximum net covered area."""
    from itertools import combinations, product
    from functools import lru_cache

    options = [[] for _ in pieces]
    variants = [[p, (p[0], p[2], p[1], 0, not p[4])] for p in pieces]
    for size in (2, 3):
        for ids in combinations(range(len(pieces)), size):
            best = 0
            for row in product(*(variants[i] for i in ids)):
                span = sum(p[1] for p in row)
                if span > width or span * 10 < width * 9:
                    continue
                area = sum(p[1]*p[2] for p in row)
                waste = width * max(p[2] for p in row) - area
                score = area - 5*waste
                if score > best:
                    best, chosen = score, row
            if best:
                options[ids[0]].append((sum(1 << i for i in ids), best, chosen))

    @lru_cache(None)
    def solve(mask):
        if not mask:
            return 0, ()
        bit = mask & -mask
        i = bit.bit_length()-1
        score, rest = solve(mask ^ bit)
        groups = ((pieces[i],),) + rest
        for used, gain, row in options[i]:
            if used & mask == used:
                value, rest = solve(mask ^ used)
                if gain + value > score:
                    score, groups = gain + value, (row,) + rest
        return score, groups

    return sorted(solve((1 << len(pieces))-1)[1], key=lambda g: sum(p[1]*p[2] for p in g), reverse=True)


def _insert_row(seq, row, width, limit):
    """Find the best common cut using prefix and suffix skylines."""
    floors, ceilings = [], []
    if _drop(seq, width, profiles=floors)[0] > limit:
        return None
    _drop(seq[::-1], width, profiles=ceilings)
    best = None
    for i, (low, high) in enumerate(zip(floors, reversed(ceilings))):
        peak = 0
        for _, w, h, x, _ in row:
            y = max(t for a, b, t in low if a < x+w and b > x)
            z = max(t for a, b, t in high if a < x+w and b > x)
            peak = max(peak, y+h+z)
            if peak > limit:
                break
        else:
            best, limit = i, peak-1
    if best is not None:
        return seq[:best]+row+seq[best:]
    return None



def _joint_regions(front, tail, width, length, expired, seed, attempts):
    """Rebuild two windows together, keeping only complete shorter layouts."""
    rng = random.Random(seed)
    height = _strip_height(tail, width)
    for step in range(attempts):
        if expired() or not tail:
            break
        a = min(len(tail), rng.randint(3, 6))
        b = min(len(front), 12-a)
        j = rng.randrange(len(tail)-a+1)
        k = rng.randrange(len(front)-b+1)
        left = front[:k] + front[k+b:]
        right = tail[:j] + tail[j+a:]
        if _strip_height(right, width) >= height:
            continue
        groups = _width_groups(front[k:k+b]+tail[j:j+a], width)
        if step % 2:
            rng.shuffle(groups)
        for group in groups:
            if expired():
                return front, tail
            if len(group) > 1:
                row = []
                x = 0
                for item, w, h, _, rot in group:
                    row.append((item, w, h, x, rot))
                    x += w
                trial = _insert_row(left, row, width, length)
                if trial:
                    left = trial
                    continue
                trial = _insert_row(right, row, width, height-1)
                if trial:
                    right = trial
                    continue
            for piece in group:
                trial = _insert_column(left, piece, width, length)
                if trial:
                    left = trial
                else:
                    right = _insert_column(right, piece, width, height-1)
                    if not right:
                        break
            if right is None:
                break
        if right is not None and left:
            front, tail = left, right
            height = _strip_height(tail, width)
    return front, tail


def _dense_order(group, width):
    """Pair the largest remaining rectangle with a complementary width."""
    pool = sorted(group, key=lambda p: p[1]*p[2], reverse=True)
    ordered = []
    while pool:
        anchor = pool.pop(0)
        ordered.append(anchor)
        room = width - anchor[1]
        options = [(room-w, abs(anchor[2]-h), i, turn)
                   for i, (_, a, b, _, _) in enumerate(pool)
                   for turn, w, h in ((False, a, b), (True, b, a)) if w <= room]
        if options:
            _, _, i, turn = min(options)
            item, w, h, x, rot = pool.pop(i)
            ordered.append((item, h, w, x, not rot) if turn else (item, w, h, x, rot))
    return ordered


def _exchange_blocks(front, tail, width, length, attempts, expired, wide=False, seed_offset=0, allow_ties=False, dense=False):
    """Fill first-page slack with a mixed group, optionally exploring ties."""
    rng = random.Random(17 + seed_offset)
    height = _drop(tail, width)[0]
    for step in range(attempts):
        if expired():
            break
        if step % 2:
            front, tail = front[::-1], tail[::-1]
        j, k = rng.randrange(len(tail)), rng.randrange(len(front))
        if wide:
            a, b = rng.randint(2, 6), rng.randint(3, 9)
        else:
            a, b = rng.randint(1, 3), rng.randint(1, 5)
        right = tail[:j] + tail[j+a:]
        limit = height if allow_ties else height - 1
        if _drop(right, width)[0] > limit:
            continue
        left = front[:k] + front[k+b:]
        group = front[k:k+b] + tail[j:j+a]
        if step % 3:
            group.sort(key=lambda p: p[1]*p[2], reverse=True)
        else:
            rng.shuffle(group)
        if dense and step % 4 == 1:
            group = _dense_order(group, width)
        for piece in group:
            # Reserve first-page room when the tail can absorb a piece for free.
            if dense and step % 4 == 1 and right:
                fit = _insert_column(right, piece, width, _drop(right, width)[0])
                if fit:
                    right = fit
                    continue
            trial = _insert_column(left, piece, width, length)
            if trial:
                left = trial
            else:
                right = _insert_column(right, piece, width, limit)
                if not right:
                    break
        if right is not None and left:
            front, tail = left, right
            if not tail:
                break
            height = _drop(tail, width)[0]
    return front, tail


def refine_blocks(pages, width_cm, page_cm, gap_cm, deadline=None, rounds=4, *, wide=False, targeted=False, stop_event=None, seed_offset=0):
    """Rebuild the winning layout once, after all starting plans compete."""
    def expired():
        return ((stop_event is not None and stop_event.is_set()) or
                (deadline is not None and time.monotonic() >= deadline))

    if not pages or expired():
        return pages
    pair = pages[-2:]
    gap = cm_to_units(gap_cm)
    width, length = cm_to_units(width_cm)+gap, cm_to_units(page_cm)+gap
    seqs = [[(p.item, cm_to_units(p.w_cm)+gap, cm_to_units(p.h_cm)+gap,
              cm_to_units(p.x_cm), p.rotated)
             for p in sorted(page.placements, key=lambda p: p.y_cm)] for page in pair]
    if any(not seq or len(seq) > 180 for seq in seqs):
        return pages
    for cycle in range(rounds):
        if expired():
            break
        seqs = [_rebuild_blocks(s, width, 800, 31+cycle+seed_offset, expired, wide, targeted) for s in seqs]
        if len(seqs) == 2:
            left, right = _exchange_blocks(*seqs, width, length, 1000, expired, wide, seed_offset)
            seqs = [left, right] if right else [left]
    return _accept_rebuild(pages, pair, seqs, width_cm, page_cm, gap_cm)


def _accept_rebuild(pages, pair, seqs, width_cm, page_cm, gap_cm):
    gap = cm_to_units(gap_cm)
    width, length = cm_to_units(width_cm)+gap, cm_to_units(page_cm)+gap
    packed = [_drop(seq, width, length) for seq in seqs]
    if any(rest for _, _, rest in packed):
        return pages
    if len(seqs) == len(pair) and packed[-1][0]-gap >= cm_to_units(pair[-1].used_length_cm):
        return pages
    rows = [row for _, row, _ in packed]
    if sorted(id(p.item) for page in pair for p in page.placements) != sorted(
            id(p[0]) for row in rows for p in row):
        return pages
    return pages[:-2] + _validated_pages(rows, pair, width_cm, page_cm, gap_cm)


def escape_plateau(pages, width_cm, page_cm, gap_cm, stop_event, deadline=None,
                   cycles=20, seed=2, *, dense=False, targeted=True, try_stacks=False):
    """Keep equal-cost rearrangements private until a strictly shorter tail exists."""
    def expired():
        return stop_event.is_set() or (deadline is not None and time.monotonic() >= deadline)

    if len(pages) < 2 or expired():
        return pages
    pair = pages[-2:]
    gap = cm_to_units(gap_cm)
    width, length = cm_to_units(width_cm)+gap, cm_to_units(page_cm)+gap
    front, tail = [[(p.item, cm_to_units(p.w_cm)+gap, cm_to_units(p.h_cm)+gap,
                     cm_to_units(p.x_cm), p.rotated)
                    for p in sorted(page.placements, key=lambda p: p.y_cm)] for page in pair]
    if not front or not tail or len(front) > 180:
        return pages
    rng = random.Random(seed)
    if try_stacks and not expired():
        from .hybrid_groups import rebuild
        cutoff = time.monotonic() + 0.75
        original = [front, tail]
        trial = rebuild(original, width, length, gap,
                        lambda: expired() or time.monotonic() >= cutoff)
        if trial is not original:
            return _accept_rebuild(pages, pair, trial, width_cm, page_cm, gap_cm)
    if dense:
        front, tail = _joint_regions(front, tail, width, length, expired, seed, 240)
        if not tail:
            return _accept_rebuild(pages, pair, [front], width_cm, page_cm, gap_cm)
    for cycle in range(cycles):
        if expired():
            break
        for _ in range(25):
            if expired():
                break
            j = rng.randrange(len(front))
            trial = _insert_column(front[:j]+front[j+1:], front[j], width, length)
            if trial:
                front = trial
            if rng.random() < .5 and len(tail) > 1:
                k = rng.randrange(len(tail))
                trial = _insert_column(tail[:k]+tail[k+1:], tail[k], width, _drop(tail, width)[0])
                if trial:
                    tail = trial
            if rng.random() < .4:
                front.reverse()
        front = _rebuild_blocks(front, width, 150, seed+cycle, expired, targeted=targeted)
        front, tail = _exchange_blocks(front, tail, width, length, 250, expired,
                                       seed_offset=seed+cycle, allow_ties=True, dense=dense)
        if not tail:
            break
    seqs = [front, tail] if tail else [front]
    return _accept_rebuild(pages, pair, seqs, width_cm, page_cm, gap_cm)


def polish_page_result(result, stop_event, seconds=35, *, targeted=True):
    """Continue a complete automatic page layout without modifying its saved copy."""
    from dataclasses import replace
    from .pages import _material_cost_cm

    if (not result.page_mode or result.single_roll or result.unplaced or
            result.pattern_source or result.filler_indices or len(result.rolls) < 2):
        return result
    length = result.roll_length_cm
    pages = result.rolls
    deadline = time.monotonic() + seconds
    passes = result.polish_passes
    if len(pages[-1].placements) <= 180:
        pages = escape_plateau(pages, result.roll_width_cm, length, result.gap_cm,
                               stop_event, min(deadline, time.monotonic()+5),
                               cycles=0, seed=passes+1, dense=True)
    for step, wide in enumerate((False, True, False)):
        # The first two passes explore different group sizes. A third narrow
        # pass on unchanged geometry needs a different random sequence.
        offset = result.polish_passes * 7919
        if step == 2 and pages is result.rolls:
            offset += 1
        if stop_event.is_set() or time.monotonic() >= deadline:
            break
        candidate = refine_blocks(pages, result.roll_width_cm, length, result.gap_cm,
                                  deadline, rounds=1, wide=wide, targeted=targeted,
                                  stop_event=stop_event, seed_offset=offset)
        passes += 1
        if _material_cost_cm(candidate, length) < _material_cost_cm(pages, length) - .001:
            pages = candidate
    if len(pages) > 1 and len(pages[-1].placements) <= 180:
        pages = escape_plateau(pages, result.roll_width_cm, length, result.gap_cm,
                               stop_event, deadline, seed=2 + result.polish_passes, targeted=targeted)
    # Spend only the unused part of the original budget on a second trajectory.
    if len(pages) > 1 and len(pages[-1].placements) <= 180 and time.monotonic() < deadline:
        pages = escape_plateau(pages, result.roll_width_cm, length, result.gap_cm,
                               stop_event, deadline, seed=passes + 1, dense=True, targeted=targeted)
    if pages is result.rolls:
        if passes == result.polish_passes or stop_event.is_set():
            return result
        return replace(result, polish_passes=passes)
    pages[-1] = replace(pages[-1], max_length_cm=pages[-1].used_length_cm)
    return replace(result, rolls=pages, suggestions=[], polish_passes=passes)


def refine_paths(pages, width_cm, page_cm, gap_cm, stop_event, deadline):
    """Search equal-cost rearrangements, restarting each phase at the best cut."""
    start = time.monotonic()
    if len(pages) < 2 or stop_event.is_set() or deadline <= start:
        return pages
    pair = pages[-2:]
    if any(not page.placements or len(page.placements) > 180 for page in pair):
        return pages
    gap = cm_to_units(gap_cm)
    width = cm_to_units(width_cm) + gap
    length = cm_to_units(page_cm) + gap
    best = [[(p.item, cm_to_units(p.w_cm)+gap, cm_to_units(p.h_cm)+gap,
              cm_to_units(p.x_cm), p.rotated)
             for p in sorted(page.placements, key=lambda p: p.y_cm)] for page in pair]
    height = _strip_height(best[-1], width)
    for phase, seed in enumerate((2, 5, 3), 1):
        until = start + (deadline-start)*phase/3

        def expired():
            return stop_event.is_set() or time.monotonic() >= until

        front, tail = best
        step = 0
        while not expired():
            offset = seed*7919 + step
            front = _rebuild_blocks(front, width, 250, offset, expired, step%3 == 0, True)
            tail = _rebuild_blocks(tail, width, 250, offset+1, expired, step%3 == 0, True)
            front, tail = _exchange_blocks(front, tail, width, length, 500, expired,
                                           step%4 == 0, offset, allow_ties=True, dense=True)
            if not tail:
                return _accept_rebuild(pages, pair, [front], width_cm, page_cm, gap_cm)
            current = _strip_height(tail, width)
            if current < height:
                best, height = [front, tail], current
            step += 1
    return _accept_rebuild(pages, pair, best, width_cm, page_cm, gap_cm)
