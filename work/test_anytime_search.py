import sys
import threading
import unittest
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'outputs' / '源码'))
from app.anytime import search_until_stopped
from app.models import ScanResult


@dataclass
class Result:
    packed_area_cm2: float
    packed_count: int
    total_used_length_cm: float
    unplaced: list
    rolls: list
    elapsed_sec: float = 0


class AnytimeTests(unittest.TestCase):
    def test_default_time_limit_is_150_seconds(self):
        clock = [0]
        calls = []
        def build(*args, **kwargs):
            calls.append(1)
            clock[0] += 30
            return Result(10, 1, 10, [], [1])
        result = search_until_stopped(ScanResult(Path('.'), [1], None, ''),
                                      144, 3000, .3, True, threading.Event(),
                                      build=build, stagnant_rounds=20,
                                      clock=lambda: clock[0])
        self.assertEqual(len(calls), 5)
        self.assertEqual(result.elapsed_sec, 150)

    def test_stops_automatically_after_stagnation_and_keeps_best(self):
        calls, messages = [], []
        def build(*args, **kwargs):
            calls.append(1)
            return Result(20 if len(calls) == 2 else 10, 1, 10, [], [1])
        result = search_until_stopped(ScanResult(Path('.'), [1], None, ''),
                                      144, 3000, .3, True, threading.Event(),
                                      build=build, on_progress=messages.append,
                                      stagnant_rounds=3, max_search_sec=120)
        self.assertEqual(len(calls), 5)
        self.assertEqual(result.packed_area_cm2, 20)
        self.assertTrue(any('自动结束' in m for m in messages))

    def test_time_limit_checked_after_current_round(self):
        clock = [0]
        calls = []
        def build(*args, **kwargs):
            calls.append(1)
            clock[0] += 15
            return Result(10, 1, 10, [], [1])
        result = search_until_stopped(ScanResult(Path('.'), [1], None, ''),
                                      144, 3000, .3, True, threading.Event(),
                                      build=build, stagnant_rounds=5,
                                      max_search_sec=20, clock=lambda: clock[0])
        self.assertEqual(len(calls), 2)
        self.assertEqual(result.elapsed_sec, 30)

    def test_keeps_best_and_runs_until_stop(self):
        stop = threading.Event()
        seen, previews = [], []
        results = [Result(10, 1, 10, [1], [1]), Result(20, 2, 10, [], [1]),
                   Result(15, 1, 10, [1], [1])]
        def build(scan, *args, **kwargs):
            seen.append([x for x in scan.items])
            result = results[len(seen) - 1]
            if len(seen) == 3:
                stop.set()
            return result
        scan = ScanResult(Path('.'), list(range(10)), None, '')
        result = search_until_stopped(scan, 144, 3000, .3, True, stop,
                                      build=build, on_best=previews.append)
        self.assertEqual(result.packed_area_cm2, 20)
        self.assertEqual(len(previews), 2)
        self.assertEqual(len(seen), 3)
        self.assertNotEqual(seen[0], seen[1])
        self.assertEqual(scan.items, list(range(10)))

    def test_failed_later_round_preserves_best(self):
        stop = threading.Event()
        calls, errors = [], []
        def build(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError('failure')
            return Result(10, 1, 10, [], [1])
        result = search_until_stopped(ScanResult(Path('.'), [1], None, ''),
                                      144, 3000, .3, True, stop,
                                      build=build, on_error=errors.append)
        self.assertEqual(result.packed_area_cm2, 10)
        self.assertEqual(len(errors), 1)

    def test_first_failure_is_not_hidden(self):
        def build(*args, **kwargs):
            raise RuntimeError('failure')
        with self.assertRaises(RuntimeError):
            search_until_stopped(ScanResult(Path('.'), [], None, ''),
                                 144, 3000, .3, True, threading.Event(), build=build)


if __name__ == '__main__':
    unittest.main()
