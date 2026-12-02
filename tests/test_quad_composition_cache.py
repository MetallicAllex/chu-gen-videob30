"""Real-compositor cache parity, ownership and full-readback A/B timings.

Run: runtime/python.exe tests/test_quad_composition_cache.py cpu --benchmark
     runtime/python.exe tests/test_quad_composition_cache.py vulkan --benchmark
No encoding. Benchmarks include uploads, kernels, readback and cache copies.
"""
import argparse
import ast
import inspect
import json
from types import SimpleNamespace
import os
from pathlib import Path
import sys
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.Quadrants import QuadAccel as QA
from utils.Quadrants import QuadRenderer as QR


class _CountCompositor:
    def __init__(self, compositor):
        self.compositor = compositor
        self.updates = 0
        self.calls = 0

    def update_bg(self, frame):
        self.updates += 1
        return self.compositor.update_bg(frame)

    def composite(self, *frames):
        self.calls += 1
        return self.compositor.composite(*frames)


def _make(mode, bg, board):
    h, w = bg.shape[:2]
    return QA.FrameCompositor(mode, bg, -.25, (w, h),
                              score_layer=board if mode == 'main' else None,
                              chart_video_pos=(2, 3) if h < 100 else (123, 81),
                              overlay_image=board if mode == 'info' else None,
                              reuse_frames=True)


def _uncached(compositor, frames):
    compositor.update_bg(frames[0])
    return compositor.composite(*frames[1:])


def disabled_correctness():
    """Disabled mode bypasses all cache state and performs every composition."""
    class Fake:
        def __init__(self):
            self.calls = 0
            self.updates = 0
        def update_bg(self, frame):
            self.updates += 1
        def composite(self, *frames):
            self.calls += 1
            return np.full((2, 2, 3), self.calls, dtype=np.uint8)
    fake = Fake()
    cache = QR._FrameCompositionCache(fake, enabled=False)
    frames = (object(), object())
    first = cache.composite(frames)
    second = cache.composite(frames)
    assert fake.calls == fake.updates == 2
    assert cache._output is None and cache._inputs is None
    assert not np.array_equal(first, second)
    return 3


def production_gate_checks():
    """Renderer source gates cache to GPU and pumps with sub-frame stepping."""
    checks = 0
    for function, main in [(QR.render_info_segment, False), (QR.render_video_segment, True)]:
        tree = ast.parse(inspect.getsource(function))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == '_FrameCompositionCache']
        assert len(calls) == 1
        gate = next(keyword.value for keyword in calls[0].keywords if keyword.arg == 'enabled')
        expression = compile(ast.Expression(gate), '<production cache gate>', 'eval')
        for backend in ('cpu', 'vulkan'):
            for bg_step in (.25, .5, .75, 1.0, 2.0):
                for chart_step in (.25, .5, .75, 1.0, 2.0):
                    env = {'bg_pump': SimpleNamespace(step=bg_step),
                           'chart_pump': SimpleNamespace(step=chart_step),
                           'QuadAccel': SimpleNamespace(quad_backend=lambda: backend)}
                    actual = eval(expression, {'__builtins__': {}}, env)
                    expected = (backend != 'cpu' and bg_step <= .5
                                and (not main or chart_step <= .5))
                    assert actual == expected, (main, backend, bg_step, chart_step)
                    checks += 1
    return checks


def correctness():
    rng = np.random.default_rng(316)
    bg = rng.integers(0, 256, (13, 19, 3), dtype=np.uint8)
    other_bg = rng.integers(0, 256, bg.shape, dtype=np.uint8)
    chart = rng.integers(0, 256, (7, 9, 3), dtype=np.uint8)
    other_chart = rng.integers(0, 256, chart.shape, dtype=np.uint8)
    board = rng.integers(0, 256, (13, 19, 4), dtype=np.uint8)
    checks = 0
    for mode, overlay in [('main', board), ('info', board), ('info', None)]:
        if mode == 'main':
            sequence = [(bg, chart), (bg, chart), (other_bg, chart),
                        (other_bg, chart), (other_bg, other_chart),
                        (other_bg.copy(), other_chart),
                        (other_bg, other_chart.copy()), (bg, chart)]
            expected_misses = 6
        else:
            sequence = [(bg,), (bg,), (other_bg,), (other_bg,),
                        (other_bg.copy(),), (bg,)]
            expected_misses = 4
        # Pool-backed compositor instances must be used serially.
        reference = _make(mode, bg, overlay)
        expected = [_uncached(reference, frames) for frames in sequence]
        counted = _CountCompositor(_make(mode, bg, overlay))
        cache = QR._FrameCompositionCache(counted)
        actual = [cache.composite(frames) for frames in sequence]
        assert counted.calls == counted.updates == expected_misses
        for index, (want, got) in enumerate(zip(expected, actual)):
            np.testing.assert_array_equal(got, want)
            for previous in actual[:index]:
                assert not np.shares_memory(previous, got)
            checks += 1
        counted = _CountCompositor(_make(mode, bg, overlay))
        disabled = QR._FrameCompositionCache(counted, enabled=False)
        disabled_outputs = [disabled.composite(frames) for frames in sequence]
        assert counted.calls == counted.updates == len(sequence)
        assert disabled._output is None and disabled._inputs is None
        for want, got in zip(expected, disabled_outputs):
            np.testing.assert_array_equal(got, want)
            checks += 1
        # Mutation of the first miss and any subsequent hit cannot poison cache.
        counted = _CountCompositor(_make(mode, bg, overlay))
        cache = QR._FrameCompositionCache(counted)
        frames = sequence[0]
        first = cache.composite(frames)
        pristine = first.copy()
        first[:] = 0
        second = cache.composite(list(frames))  # tuple/list identity is irrelevant
        np.testing.assert_array_equal(second, pristine)
        second[:] = 255
        third = cache.composite(frames)
        np.testing.assert_array_equal(third, pristine)
        assert counted.calls == counted.updates == 1
        assert not np.shares_memory(first, second)
        assert not np.shares_memory(second, third)
        checks += 2
        # Fade remains per output index even when every base input is identical.
        total = 12
        reference = _make(mode, bg, overlay)
        expected_fades = [QR._apply_fade(_uncached(reference, frames), i, total, 4, 4)
                          for i in range(total)]
        counted = _CountCompositor(_make(mode, bg, overlay))
        cache = QR._FrameCompositionCache(counted)
        retained = []
        for index in range(total):
            output = QR._apply_fade(cache.composite(frames), index, total, 4, 4)
            np.testing.assert_array_equal(output, expected_fades[index])
            retained.append(output.copy())
            output[:] = 73  # model an in-place downstream consumer
            checks += 1
        assert counted.calls == 1
        assert not np.array_equal(retained[1], retained[2])
        np.testing.assert_array_equal(retained[0], 0)
        np.testing.assert_array_equal(retained[-1], 0)
    return checks


def benchmark(rounds, unique_only=False):
    assert os.environ.get('QUAD_PROFILE', '0') != '1', 'benchmark requires profiling off'
    rng = np.random.default_rng(108060)
    h, w = 1080, 1920
    board = rng.integers(0, 256, (h, w, 4), dtype=np.uint8)
    # Pre-created unique immutable arrays exclude frame generation from timing.
    sources = [(rng.integers(0, 256, (h, w, 3), dtype=np.uint8),
                rng.integers(0, 256, (668, 1187, 3), dtype=np.uint8))
               for _ in range(60)]
    rows = []
    for pattern in (('unique60',) if unique_only else ('repeated30to60', 'unique60')):
        sequence = ([sources[i // 2] for i in range(60)]
                    if pattern == 'repeated30to60' else sources)
        kinds = ('uncached', 'cached') if pattern == 'repeated30to60' else ('uncached', 'cached', 'bypass')
        timings = {kind: [] for kind in kinds}
        counts = {}

        def run(kind):
            counted = _CountCompositor(_make('main', sources[0][0], board))
            if kind == 'uncached':
                render = lambda frames: _uncached(counted, frames)
            else:
                render = QR._FrameCompositionCache(
                    counted, enabled=(kind == 'cached')).composite
            # Shape/kernel warmup and readback outside the measured batch.
            counted.compositor.composite(sources[0][1])
            counted.calls = counted.updates = 0
            QA.qd.sync()
            started = time.perf_counter()
            checksum = 0
            for frames in sequence:
                output = render(frames)
                checksum += int(output[0, 0, 0])
            QA.qd.sync()
            elapsed = (time.perf_counter() - started) * 1000 / len(sequence)
            counts[kind] = counted.calls
            return elapsed, checksum

        # Warm all paths with full sequences, then alternate batch order.
        _, expected = run('uncached')
        for kind in kinds[1:]:
            _, actual = run(kind)
            assert actual == expected
        for index in range(rounds):
            order = list(kinds) if index % 2 == 0 else list(reversed(kinds))
            for kind in order:
                elapsed, checksum = run(kind)
                assert checksum == expected
                timings[kind].append(elapsed)
        uncached = float(np.median(timings['uncached']))
        cached = float(np.median(timings['cached']))
        expected_count = 30 if pattern == 'repeated30to60' else 60
        assert counts['uncached'] == 60
        if 'bypass' in counts:
            assert counts['bypass'] == 60
        assert counts['cached'] == expected_count
        row = {'pattern': pattern, 'samples_ms_per_frame': timings,
               'uncached_median_ms': uncached, 'cached_median_ms': cached,
               'reduction_percent': (1-cached/uncached)*100,
               'speedup': uncached/cached, 'compositor_calls_per_batch': counts}
        if 'bypass' in timings:
            bypass = float(np.median(timings['bypass']))
            row.update({'bypass_median_ms': bypass,
                        'bypass_vs_uncached_percent': (bypass/uncached-1)*100})
        rows.append(row)
    return {'resolution': [w, h], 'frames': 60, 'rounds': rounds,
            'profile': False, 'scope': 'uploads + kernel + full readback + cache copies; no encode',
            'rows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('arch', choices=('cpu', 'vulkan'), nargs='?', default='cpu')
    parser.add_argument('--benchmark', action='store_true')
    parser.add_argument('--rounds', type=int, default=8)
    parser.add_argument('--unique-only', action='store_true')
    args = parser.parse_args()
    assert args.rounds > 0
    assert QA.init_quad(getattr(QA.qd, args.arch))
    assert QA.quad_backend() == args.arch
    checks = correctness() + disabled_correctness() + production_gate_checks()
    print(f'QUAD_COMPOSITION_CACHE PASS {args.arch}: {checks} pixel/ownership/fade/gate checks', flush=True)
    if args.benchmark:
        print('QUAD_COMPOSITION_CACHE_BENCH ' + json.dumps(
            {'arch': args.arch, **benchmark(args.rounds, args.unique_only)}), flush=True)


if __name__ == '__main__':
    main()
