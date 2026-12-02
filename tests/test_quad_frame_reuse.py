"""Real-backend pixel equivalence for immutable frame reuse and mutable callers.

Run: runtime/python.exe tests/test_quad_frame_reuse.py [cpu|vulkan]
"""
import os
import sys
from unittest.mock import patch

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from utils.Quadrants import QuadAccel as QA


def main():
    arch = sys.argv[1] if len(sys.argv) > 1 else 'cpu'
    assert QA.init_quad(getattr(QA.qd, arch))
    rng = np.random.default_rng(42)
    bg1 = rng.integers(0, 256, (12, 16, 3), dtype=np.uint8)
    bg2 = rng.integers(0, 256, (12, 16, 3), dtype=np.uint8)
    # Noncontiguous RGBA input exercises conversion without losing source identity.
    chart1 = rng.integers(0, 256, (6, 16, 4), dtype=np.uint8)[:, ::2]
    chart2 = rng.integers(0, 256, (4, 5, 3), dtype=np.uint8)
    board = rng.integers(0, 256, (12, 16, 4), dtype=np.uint8)
    sequence = [(bg1, chart1), (bg1, chart1), (bg2, chart1),
                (bg2, chart2), (bg2, chart2), (bg1, chart1)]

    def render(reuse):
        compositor = QA.FrameCompositor('main', bg1, -0.25, (16, 12),
                                        board, (2, 3), reuse_frames=reuse)
        calls = []
        original = compositor._profile_call
        def count(stage, fn, *args):
            calls.append(stage)
            return original(stage, fn, *args)
        compositor._profile_call = count
        frames = []
        for bg, chart in sequence:
            compositor.update_bg(bg)
            frames.append(compositor.composite(chart))
        return frames, calls

    expected, _ = render(False)
    actual, calls = render(True)
    for a, b in zip(actual, expected):
        np.testing.assert_array_equal(a, b)
    assert calls.count('upload_bg') == 2, calls
    assert calls.count('upload_chart') == 3, calls
    assert calls.count('kernel') == len(sequence), calls
    assert all(not np.shares_memory(a, b) for a, b in zip(actual, actual[1:]))

    # Default callers may mutate the same array in place.
    chart = np.zeros((3, 4, 3), np.uint8)
    bg = np.zeros_like(bg1)
    clear = np.zeros_like(board)
    compositor = QA.FrameCompositor('main', bg, 0, (16, 12), clear, (0, 0))
    before = compositor.composite(chart)
    chart[:] = 123
    after = compositor.composite(chart)
    assert not np.array_equal(before, after)
    bg[:] = 44
    compositor.update_bg(bg)
    assert not np.array_equal(after, compositor.composite(chart))

    # Shape changes on the same object must upload to the replacement buffer.
    chart = np.arange(36, dtype=np.uint8).reshape(3, 4, 3).copy()
    compositor = QA.FrameCompositor('main', bg, 0, (16, 12), clear,
                                    (0, 0), reuse_frames=True)
    compositor.composite(chart)
    chart.shape = (2, 6, 3)
    resized = compositor.composite(chart)
    reference = QA.FrameCompositor('main', bg, 0, (16, 12), clear, (0, 0))
    np.testing.assert_array_equal(resized, reference.composite(chart))

    # Info modes and profiling must preserve pixels too.
    for overlay in (None, board):
        for reuse in (False, True):
            c = QA.FrameCompositor('info', bg1, -0.25, (16, 12),
                                   overlay_image=overlay, reuse_frames=reuse)
            first = c.composite()
            c.update_bg(bg1)
            np.testing.assert_array_equal(first, c.composite())
    # Compare direct host destinations against the former device-output path,
    # retaining earlier arrays across later composites to catch queue corruption.
    for mode, overlay in [('main', board), ('info', board), ('info', None)]:
        c = QA.FrameCompositor(mode, bg1, -.25, (16, 12), board, (2, 3),
                               overlay_image=overlay)
        c._direct_host_output = False
        baseline = c.composite(chart1 if mode == 'main' else None)
        c._direct_host_output = True
        direct = c.composite(chart1 if mode == 'main' else None)
        retained = direct.copy()
        np.testing.assert_array_equal(baseline, direct)
        c.update_bg(bg2)
        later = c.composite(chart2 if mode == 'main' else None)
        assert not np.shares_memory(direct, later)
        np.testing.assert_array_equal(direct, retained)

    # The opt-in host-input path keeps dynamic inputs alive through synchronous
    # kernel completion and returns an independent output on both backends.
    for mode, overlay in [('main', board), ('info', board), ('info', None)]:
        c = QA.FrameCompositor(mode, bg1, -.25, (16, 12), board, (2, 3),
                               overlay_image=overlay, host_inputs=True)
        reference = QA.FrameCompositor(mode, bg1, -.25, (16, 12), board, (2, 3),
                                       overlay_image=overlay)
        first = c.composite(chart1 if mode == 'main' else None)
        np.testing.assert_array_equal(first, reference.composite(chart1 if mode == 'main' else None))
        retained = first.copy()
        c.update_bg(bg2)
        later = c.composite(chart2 if mode == 'main' else None)
        np.testing.assert_array_equal(first, retained)
        assert not np.shares_memory(first, later)

    # Kernel exceptions propagate without returning a partially initialized frame.
    c = QA.FrameCompositor('main', bg1, 0, (16, 12), board, (0, 0), host_inputs=True)
    original_kernel = QA._three_layer_fast_kernel
    try:
        def fail_kernel(*args):
            raise RuntimeError('injected host kernel failure')
        QA._three_layer_fast_kernel = fail_kernel
        try:
            c.composite(chart1)
        except RuntimeError as exc:
            assert str(exc) == 'injected host kernel failure'
        else:
            raise AssertionError('host kernel failure was swallowed')
    finally:
        QA._three_layer_fast_kernel = original_kernel

    with patch.dict(os.environ, {'QUAD_PROFILE': '1'}):
        c = QA.FrameCompositor('main', bg1, -0.25, (16, 12),
                               board, (2, 3), reuse_frames=True)
        profiled = c.composite(chart1)
        np.testing.assert_array_equal(profiled, expected[0])
        assert c._profile_counts['kernel'] == 1
        assert c._profile_counts['output_sync' if arch == 'cpu' else 'readback'] == 1
        c.print_profile(1)
    print(f'QUAD_FRAME_REUSE PASS {arch}: pixel equality, upload counts, mutation, shape, info, profile')


if __name__ == '__main__':
    main()
