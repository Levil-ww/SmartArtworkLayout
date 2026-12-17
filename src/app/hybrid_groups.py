"""Generate full-width blocks in integer units, including virtual trailing gaps."""
from itertools import combinations


def stacks(dims, width, length, gap, columns=1, expired=None):
    """Place one or two long uprights beside a stack of horizontal pieces."""
    if columns not in (1, 2):
        raise ValueError("expected one or two uprights")
    span = width + gap
    uprights = [(i, min(a,b)+gap, max(a,b)+gap, a>b)
                for i,(a,b) in enumerate(dims) if min(a,b)<width<max(a,b)<=length]
    for anchors in combinations(uprights, columns):
        if expired and expired():
            return
        height = max(p[2] for p in anchors)
        if min(p[2] for p in anchors)*100 < 93*height:
            continue
        x = 0
        base = []
        for i,w,h,rot in anchors:
            base.append((i,w,h,x,rot))
            x += w
        room = span-x
        if room <= gap:
            continue
        pool = [(i,max(a,b)+gap,min(a,b)+gap,x,a<b)
                for i,(a,b) in enumerate(dims)
                if a!=b and 87*room <= 100*(max(a,b)+gap) <= 100*room]
        for n in range(2,6):
            for step, group in enumerate(combinations(pool,n)):
                if expired and step%256 == 0 and expired():
                    return
                stacked = sum(p[2] for p in group)
                if abs(stacked-height)*100 > 6*height or stacked > length+gap:
                    continue
                row = tuple(base)+group
                box = span*max(height,stacked)
                waste = box-sum(p[1]*p[2] for p in row)
                if waste*100 <= 6*box:
                    yield waste,row


def rebuild(pair, width, length, gap, expired):
    """Move a complete stack across the page cut, preserving source rotations."""
    from .strip_search import _strip_height

    if expired():
        return pair
    front, tail = pair
    pieces = front + tail
    dims = [(p[1]-gap, p[2]-gap) for p in pieces]
    best = pair
    height = _strip_height(tail, width)
    for columns in (1, 2):
        for _, block in stacks(dims, width-gap, length-gap, gap, columns, expired):
            if expired():
                return best
            ids = {p[0] for p in block}
            if max(ids) < len(front):
                continue
            right = [p for i,p in enumerate(tail, len(front)) if i not in ids]
            new_height = _strip_height(right, width)
            if new_height >= height:
                continue
            left = [p for i,p in enumerate(front) if i not in ids]
            row = [(pieces[i][0], w, h, x, pieces[i][4] != turn)
                   for i,w,h,x,turn in block]
            for j in range(len(left)+1):
                if expired():
                    return best
                trial = left[:j]+row+left[j:]
                if _strip_height(trial, width) <= length:
                    if not right:
                        return [trial]
                    best, height = [trial, right], new_height
                    break
    return best
