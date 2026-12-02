"""Real-backend regression and isolated timing for the early chart-area branch.

Run correctness: runtime/python.exe tests/test_quad_kernel_branch.py cpu
Run warmed A/B: runtime/python.exe tests/test_quad_kernel_branch.py vulkan --benchmark
Only this test defines the former kernel; production is never patched. Timing
excludes setup, upload, compilation and readback, with sync around each batch.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.Quadrants import QuadAccel as QA

qd = QA.qd


@qd.kernel(fastcache=True)
def _old_three_layer_kernel(
    bg_video: qd.types.NDArray[qd.u8, 3],
    overlay_image: qd.types.NDArray[qd.u8, 3],
    overlay_mask: qd.types.NDArray[qd.f32, 2],
    chart_video: qd.types.NDArray[qd.u8, 3],
    out: qd.types.NDArray[qd.u8, 3],
    bg_brightness: qd.f32,
    chart_x: qd.i32, chart_y: qd.i32,
    chart_w: qd.i32, chart_h: qd.i32,
    out_h: qd.i32, out_w: qd.i32,
):
    # Frozen former math: blend lower layers before the chart hard overwrite.
    # Keep channel reversal, operation order, final clamp and truncating cast.
    for i, j in qd.ndrange(out_h, out_w):
        r = qd.cast(bg_video[i, j, 2], qd.f32) + bg_brightness
        g = qd.cast(bg_video[i, j, 1], qd.f32) + bg_brightness
        b = qd.cast(bg_video[i, j, 0], qd.f32) + bg_brightness
        sa = overlay_mask[i, j]
        inv_sa = 1.0 - sa
        r = r * inv_sa + qd.cast(overlay_image[i, j, 2], qd.f32) * sa
        g = g * inv_sa + qd.cast(overlay_image[i, j, 1], qd.f32) * sa
        b = b * inv_sa + qd.cast(overlay_image[i, j, 0], qd.f32) * sa
        ci = i - chart_y
        cj = j - chart_x
        if ci >= 0 and ci < chart_h and cj >= 0 and cj < chart_w:
            r = qd.cast(chart_video[ci, cj, 2], qd.f32)
            g = qd.cast(chart_video[ci, cj, 1], qd.f32)
            b = qd.cast(chart_video[ci, cj, 0], qd.f32)
        out[i, j, 0] = qd.cast(qd.min(qd.max(r, 0.0), 255.0), qd.u8)
        out[i, j, 1] = qd.cast(qd.min(qd.max(g, 0.0), 255.0), qd.u8)
        out[i, j, 2] = qd.cast(qd.min(qd.max(b, 0.0), 255.0), qd.u8)


def _device(array):
    dtype = qd.f32 if array.dtype == np.float32 else qd.u8
    result = qd.ndarray(dtype, array.shape)
    result.from_numpy(array)
    return result


def _numpy_oracle(bg, overlay, alpha, chart, brightness, x, y):
    # All operations remain float32; astype(uint8) truncates after clipping.
    rgb = bg[:, :, ::-1].astype(np.float32) + np.float32(brightness)
    rgb = (rgb * (np.float32(1) - alpha[:, :, None])
           + overlay[:, :, ::-1].astype(np.float32) * alpha[:, :, None])
    h, w = bg.shape[:2]
    ch, cw = chart.shape[:2]
    x0, x1 = max(0, x), min(w, x + cw)
    y0, y1 = max(0, y), min(h, y + ch)
    if x0 < x1 and y0 < y1:
        rgb[y0:y1, x0:x1] = chart[y0-y:y1-y, x0-x:x1-x, ::-1]
    return np.clip(rgb, 0, 255).astype(np.uint8)


def correctness():
    rng = np.random.default_rng(20261116)
    h, w, ch, cw = 13, 19, 7, 9
    bg = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
    overlay = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
    chart = rng.integers(0, 256, (ch, cw, 3), dtype=np.uint8)
    # Explicit half-integer blend proves truncation rather than nearest rounding.
    bg[0, 0], overlay[0, 0] = (0, 1, 2), (3, 4, 5)
    # Explicit extrema exercise negative/upper clipping outside the chart.
    bg[0, 1], overlay[0, 1] = (0, 255, 1), (255, 0, 254)
    inputs = [_device(a) for a in (bg, overlay)]
    chart_nd = _device(chart)
    old_out = qd.ndarray(qd.u8, (h, w, 3))
    new_out = qd.ndarray(qd.u8, (h, w, 3))
    positions = [(2, 3), (0, 0), (-3, -2), (w-3, h-2), (-cw+1, 1),
                 (1, -ch+1), (-cw, 0), (0, -ch), (w, 0), (0, h),
                 (w+4, h+4), (-cw-4, -ch-4)]
    masks = [np.zeros((h, w), np.float32), np.ones((h, w), np.float32),
             np.full((h, w), .5, np.float32),
             rng.integers(0, 256, (h, w)).astype(np.float32) / np.float32(255)]
    cases = 0
    for mask_index, alpha in enumerate(masks):
        alpha_nd = _device(alpha)
        for brightness in (-300.0, -63.75, -0.5, 0.0, 0.5, 300.0):
            for x, y in positions:
                tail = (brightness, x, y, cw, ch, h, w)
                args = (*inputs, alpha_nd, chart_nd)
                _old_three_layer_kernel(*args, old_out, *tail)
                QA._three_layer_fast_kernel(*args, new_out, *tail)
                qd.sync()
                old, new = old_out.to_numpy(), new_out.to_numpy()
                context = f'alpha={mask_index} brightness={brightness} position={(x, y)}'
                np.testing.assert_array_equal(new, old, err_msg=context)
                # Binary-exact alpha/brightness avoid host-vs-backend FMA drift;
                # arbitrary 8-bit alpha is checked against the old device math.
                if mask_index < 3:
                    expected = _numpy_oracle(bg, overlay, alpha, chart, brightness, x, y)
                    np.testing.assert_array_equal(old, expected, err_msg=context)
                cases += 1
    # A chart larger than the entire output must hard-overwrite every pixel.
    large = rng.integers(0, 256, (h+4, w+6, 3), dtype=np.uint8)
    args = (*inputs, _device(masks[3]), _device(large))
    tail = (-300.0, -3, -2, w+6, h+4, h, w)
    _old_three_layer_kernel(*args, old_out, *tail)
    QA._three_layer_fast_kernel(*args, new_out, *tail)
    qd.sync()
    np.testing.assert_array_equal(old_out.to_numpy(), large[2:h+2, 3:w+3, ::-1])
    np.testing.assert_array_equal(new_out.to_numpy(), old_out.to_numpy())
    return cases + 1


def benchmark(batch_frames, rounds):
    assert os.environ.get('QUAD_PROFILE', '0') != '1', 'benchmark requires QUAD_PROFILE off'
    rng = np.random.default_rng(1080)
    h, w, ch, cw = 1080, 1920, 668, 1187
    overlay = _device(rng.integers(0, 256, (h, w, 3), dtype=np.uint8))
    alpha = _device(rng.integers(0, 256, (h, w)).astype(np.float32) / np.float32(255))
    # Both functions consume these exact same resident ndarray objects, rotating
    # three representative frames. No uploads or allocations occur in a batch.
    frames = [(_device(rng.integers(0, 256, (h, w, 3), dtype=np.uint8)),
               _device(rng.integers(0, 256, (ch, cw, 3), dtype=np.uint8)))
              for _ in range(3)]
    out = qd.ndarray(qd.u8, (h, w, 3))
    tail = (-63.75, 123, 81, cw, ch, h, w)
    kernels = {'old': _old_three_layer_kernel, 'branch': QA._three_layer_fast_kernel}
    for bg, chart in frames:
        results = []
        for kernel in kernels.values():
            for _ in range(8):
                kernel(bg, overlay, alpha, chart, out, *tail)
            qd.sync()
            results.append(out.to_numpy())
        np.testing.assert_array_equal(*results)
    timings = {name: [] for name in kernels}
    for round_index in range(rounds):
        order = ('old', 'branch') if round_index % 2 == 0 else ('branch', 'old')
        for name in order:
            kernel = kernels[name]
            qd.sync()
            started = time.perf_counter()
            for index in range(batch_frames):
                bg, chart = frames[index % len(frames)]
                kernel(bg, overlay, alpha, chart, out, *tail)
            qd.sync()
            timings[name].append((time.perf_counter() - started) * 1000 / batch_frames)
    old = float(np.median(timings['old']))
    branch = float(np.median(timings['branch']))
    return {'resolution': [w, h], 'chart': [cw, ch], 'position': [123, 81],
            'chart_coverage': cw * ch / (w * h), 'profile': False,
            'batch_frames': batch_frames, 'rounds': rounds, 'frame_buffers': len(frames),
            'scope': 'resident kernel calls; sync before/after each batch; alternating order',
            'samples_ms_per_frame': timings, 'old_median_ms': old,
            'branch_median_ms': branch, 'speedup': old / branch,
            'reduction_percent': (1 - branch / old) * 100}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('arch', choices=('cpu', 'vulkan'), nargs='?', default='cpu')
    parser.add_argument('--benchmark', action='store_true')
    parser.add_argument('--batch-frames', type=int, default=60)
    parser.add_argument('--rounds', type=int, default=8)
    args = parser.parse_args()
    assert args.batch_frames > 0 and args.rounds > 0
    assert QA.init_quad(getattr(qd, args.arch)), f'{args.arch} init failed'
    assert QA.quad_backend() == args.arch, f'backend silently fell back: {QA.quad_backend()}'
    cases = correctness()
    print(f'QUAD_KERNEL_BRANCH PASS {args.arch}: {cases} exact pixel cases', flush=True)
    if args.benchmark:
        result = benchmark(args.batch_frames, args.rounds)
        print('QUAD_KERNEL_BRANCH_BENCH ' + json.dumps({'arch': args.arch, **result}), flush=True)


if __name__ == '__main__':
    main()
