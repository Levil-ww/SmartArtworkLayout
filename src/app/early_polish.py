"""Refine independent candidates while automatic layout search runs."""
import os
import time
from dataclasses import replace

from .parallel_pack import _preview_is_valid


def _finish(sender, seed, gap, seconds, chain):
    from .packer import polish_single_roll
    with sender:
        sender.send(polish_single_roll(seed, gap, seconds, chain_budget=chain))


def _finish_history(sender, seed):
    import threading
    from .strip_search import polish_page_result
    from .page_compact import refine_auto

    with sender:
        stop = threading.Event()
        for target in (True, "edge", True):
            seed = polish_page_result(seed, stop, 25, targeted=target)
            if len(seed.rolls) == 1:
                break
        sender.send(refine_auto(seed, stop))


class HistoryPolish:
    """An extra candidate for a repeated multi-page job. Never wait for it."""
    def __init__(self, ctx):
        self.ctx = ctx
        self.reader = self.proc = None

    def start(self, seed):
        from .packer import ENABLE_DETERMINISTIC
        if (ENABLE_DETERMINISTIC or (os.cpu_count() or 1) < 16
                or len(seed.rolls) < 2 or seed.packed_count > 180):
            return
        try:
            self.reader, sender = self.ctx.Pipe(duplex=False)
            with sender:
                proc = self.ctx.Process(target=_finish_history, daemon=True, args=(sender, seed))
                proc.start()
                self.proc = proc
        except (OSError, RuntimeError, TypeError, AssertionError):
            self.close()

    def compare(self, scan, winner):
        from .layout_history import _quality, _valid_complete
        try:
            if self.reader is None or not self.reader.poll(0):
                return winner
            candidate = self.reader.recv()
            if (_valid_complete(scan, candidate, winner.roll_width_cm,
                                  winner.roll_length_cm, winner.gap_cm)
                    and candidate.overall_utilization >= winner.overall_utilization
                    and _quality(candidate) < _quality(winner)):
                return replace(candidate, elapsed_sec=winner.elapsed_sec)
        except (EOFError, OSError, ValueError, TypeError, AttributeError):
            pass
        return winner

    def close(self):
        if self.proc is not None:
            if self.proc.is_alive():
                self.proc.terminate()
            self.proc.join(timeout=1)
        if self.reader is not None:
            self.reader.close()
        self.proc = self.reader = None


class EarlyPolish:
    def __init__(self, ctx, gap, seconds, chain):
        self.ctx = ctx
        self.gap = gap
        self.seconds = seconds
        self.chain = chain
        self.seed = self.proc = self.reader = None
        # Leave the CPU-intensive opening rounds alone.
        self.ready_at = time.monotonic() + 90
        self.enabled = (os.cpu_count() or 1) >= 16 and not ctx.current_process().daemon

    def offer(self, seed):
        if not self.enabled or seed is self.seed or time.monotonic() < self.ready_at:
            return
        self.close()
        if (len(seed.rolls) != 1 or not 2 <= seed.packed_count <= 60
                or seed.unplaced or seed.filler_indices):
            return
        try:
            self.reader, sender = self.ctx.Pipe(duplex=False)
            with sender:
                proc = self.ctx.Process(target=_finish, daemon=True,
                                        args=(sender, seed, self.gap, self.seconds, self.chain))
                proc.start()
                self.proc = proc
                self.seed = seed
                self.deadline = time.monotonic() + self.seconds + self.chain + 8
        except Exception:
            self.enabled = False
            self.close()

    def take(self, scan, winner, stop):
        # History or a late candidate may have changed the starting geometry.
        try:
            if (self.seed is None or winner.rolls != self.seed.rolls
                    or winner.roll_length_cm != self.seed.roll_length_cm
                    or winner.unplaced or winner.filler_indices):
                return None
            # A long main search may finish after the worker's deadline.
            # Always collect a ready result; the deadline only limits waiting.
            while not stop.is_set():
                remaining = max(0.0, self.deadline - time.monotonic())
                if not self.reader.poll(min(.1, remaining)):
                    if not remaining or not self.proc.is_alive():
                        return None
                    continue
                out = self.reader.recv()
                if not _preview_is_valid(scan, out, winner.roll_width_cm,
                                         winner.roll_length_cm, self.gap):
                    return None
                if out.total_used_length_cm >= winner.total_used_length_cm:
                    return winner
                return replace(winner, rolls=out.rolls, suggestions=out.suggestions,
                               warnings=winner.warnings + out.warnings[-1:])
        except (OSError, EOFError, ValueError):
            return None
        finally:
            self.close()

    def close(self):
        if self.proc is not None:
            if self.proc.is_alive():
                self.proc.terminate()
            self.proc.join(timeout=1)
        if self.reader is not None:
            self.reader.close()
        self.seed = self.proc = self.reader = None
