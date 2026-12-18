"""Run the normal single-roll finish while the remaining orders are searched."""
import os
import time
from dataclasses import replace

from .parallel_pack import _preview_is_valid


def _finish(sender, seed, gap, seconds, chain):
    from .packer import polish_single_roll
    with sender:
        sender.send(polish_single_roll(seed, gap, seconds, chain_budget=chain))


class EarlyPolish:
    def __init__(self, ctx, gap, seconds, chain):
        self.ctx = ctx
        self.gap = gap
        self.seconds = seconds
        self.chain = chain
        self.seed = self.proc = self.reader = None
        # Leave the CPU-intensive opening rounds alone.
        self.ready_at = time.monotonic() + 120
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
