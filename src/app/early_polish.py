"""Refine independent candidates while automatic layout search runs."""
import os
import threading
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


# A competing finish uses several processes. Other windows keep the normal
# final pass when the slot is busy, without queuing behind this window.
_page_slot = threading.Lock()


def _page_key(seed):
    if seed is None:
        return None
    return (seed.rolls, seed.roll_width_cm, seed.roll_length_cm, seed.gap_cm,
            seed.polish_passes, seed.page_mode, seed.single_roll, seed.pattern_source)


class _PageFinish:
    def __init__(self, scan, seed, finalists):
        from .parallel_pack import _alternate, polish_competing
        self.key = (_page_key(seed), _page_key(_alternate(seed, finalists)))
        self.stop = threading.Event()
        self.output = None

        def run():
            try:
                self.output = polish_competing(scan, seed, self.stop, finalists=finalists)
            except Exception:
                # A failed speculative run falls back to the normal final pass.
                self.output = None

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join()


class EarlyPolish:
    def __init__(self, ctx, gap, seconds, chain, budget_sec=None):
        self.ctx = ctx
        self.gap = gap
        self.seconds = seconds
        self.chain = chain
        self.seed = self.proc = self.reader = None
        # Leave the CPU-intensive opening rounds alone. 整轮墙钟较短时，
        # 起跑点按预算比例前移，否则收尾阶段来不及用上预抛光结果。
        self.saved = self.pages = self._last_preview = self._preferred = None
        if budget_sec:
            self.ready_at = time.monotonic() + min(90.0, max(45.0, budget_sec * 0.4))
            self.pages_at = time.monotonic() + min(185.0, max(95.0, budget_sec * 0.65))
        else:
            self.ready_at = time.monotonic() + 90
            self.pages_at = time.monotonic() + 185
        self.enabled = (os.cpu_count() or 1) >= 16 and not ctx.current_process().daemon

    def preferred(self, preview):
        from .layout_history import _quality
        if self.saved is None:
            return preview
        if preview is not self._last_preview:
            self._last_preview = preview
            self._preferred = self.saved if _quality(self.saved) <= _quality(preview) else preview
        return self._preferred

    def offer_pool(self, scan, seed, finalists):
        from .packer import ENABLE_DETERMINISTIC
        from .parallel_pack import _alternate
        if (not self.enabled or ENABLE_DETERMINISTIC or time.monotonic() < self.pages_at
                or seed.unplaced or seed.pattern_source or seed.filler_indices or not seed.page_mode
                or seed.single_roll or len(seed.rolls) < 2 or seed.packed_count > 180):
            return
        if self.pages is not None:
            if self.pages.key == (_page_key(seed), _page_key(_alternate(seed, finalists))):
                return
            self._close_pages()
        if _page_slot.acquire(blocking=False):
            try:
                self.pages = _PageFinish(scan, seed, finalists)
            except Exception:
                _page_slot.release()
                self.pages_at = float('inf')

    def _close_pages(self):
        if self.pages is not None:
            try:
                self.pages.close()
            finally:
                self.pages = None
                _page_slot.release()

    def take_pages(self, scan, winner, stop, finalists, deadline=None):
        from .layout_history import _valid_complete, _quality
        from .parallel_pack import _alternate
        job = self.pages
        if job is None:
            return None
        try:
            if job.key != (_page_key(winner), _page_key(_alternate(winner, finalists))):
                return None
            while job.thread.is_alive() and not stop.is_set():
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                job.thread.join(.1)
            out = job.output
            if stop.is_set() or out is None or not _valid_complete(
                    scan, out, winner.roll_width_cm, winner.roll_length_cm, self.gap):
                return None
            if _quality(out) >= _quality(winner):
                if out.polish_passes > winner.polish_passes and out.rolls == winner.rolls:
                    return replace(winner, polish_passes=out.polish_passes)
                return winner
            return replace(out, elapsed_sec=winner.elapsed_sec,
                           warnings=list(dict.fromkeys(winner.warnings + out.warnings)))
        finally:
            self._close_pages()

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

    def take(self, scan, winner, stop, deadline=None):
        # History or a late candidate may have changed the starting geometry.
        try:
            if (self.seed is None or winner.rolls != self.seed.rolls
                    or winner.roll_length_cm != self.seed.roll_length_cm
                    or winner.unplaced or winner.filler_indices):
                return None
            # A long main search may finish after the worker's deadline.
            # Always collect a ready result; the deadline only limits waiting.
            limit = self.deadline if deadline is None else min(self.deadline, deadline)
            while not stop.is_set():
                remaining = max(0.0, limit - time.monotonic())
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
        self._close_pages()
        if self.proc is not None:
            if self.proc.is_alive():
                self.proc.terminate()
            self.proc.join(timeout=1)
        if self.reader is not None:
            self.reader.close()
        self.seed = self.proc = self.reader = None
