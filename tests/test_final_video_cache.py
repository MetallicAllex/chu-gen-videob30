"""Final cache invalidation, cancellation and real-media smoke tests (standalone)."""
import json
import os
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from utils import SegmentUtils as SU
from utils.Quadrants import FinalCache as FC, SafeRender as SR, IslandConcat as IC
from utils.Quadrants.RenderIO import (set_active_render_job, clear_active_render_job,
                                      run_owned_complete, get_ffmpeg_binary)


def put(path, content):
    with open(path, 'wb') as stream:
        stream.write(content)


with tempfile.TemporaryDirectory() as folder:
    clip = os.path.join(folder, '0_one.mp4')
    final = os.path.join(folder, 'test_Best50.mp4')
    put(clip, b'clip')
    SU.write_render_manifest(folder, 'test', {'0_one.mp4': 'one'})
    calls = []
    def build():
        calls.append('build')
        return clip
    def normalize(source, destination):
        calls.append('normalize')
        put(destination, b'final')
        return True
    settings = {'video_fps': 60, 'codec': 'libx264', 'trans_time': .3,
                'transition_name': 'fade', 'bitrate': '500k'}
    def run(force=False):
        return FC.assemble_cached(folder, final, settings, build, normalize, force)
    with patch.object(FC, '_validate_video') as probe:
        assert run()[1] is False
        assert run()[1] is True
        assert calls == ['build', 'normalize'] and probe.call_count == 1
        # Content changes invalidate even with identical size and timestamp.
        stamp = os.stat(clip)
        put(clip, b'CLIP')
        os.utime(clip, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert not run()[1]
        for key, value in [('video_fps', 30), ('codec', 'h264_nvenc'),
                           ('trans_time', .5), ('transition_name', 'wipeleft'),
                           ('bitrate', '900k')]:
            settings[key] = value
            assert not run()[1], key
        put(final, b'FINAL')
        assert not run()[1]
        assert not run(force=True)[1]
        put(final + '.cache.json', b'{broken')
        assert not run()[1]
        # written_at and manifest hashes are not the actual media content.
        SU.write_render_manifest(folder, 'other', {'0_one.mp4': 'new'})
        assert run()[1]
        SU.write_render_manifest(folder, 'other', {'0_one.mp4': 'new'},
                                 expected_clips=['0_one.mp4', '1_missing.mp4'])
        try:
            run()
            raise AssertionError('Incomplete manifest reused final')
        except ValueError:
            pass
        SU.write_render_manifest(folder, 'other', {'0_one.mp4': 'new'})
        with patch.object(FC, '_validate_video', side_effect=RuntimeError('invalid')):
            try:
                run(force=True)
                raise AssertionError('Invalid video cached')
            except RuntimeError:
                pass
        job = SR.RenderJob('cache-cancel')
        set_active_render_job(job)
        job.cancel()
        try:
            try:
                run()
                raise AssertionError('Cancellation swallowed')
            except SR.RenderCancelled:
                pass
        finally:
            clear_active_render_job(job)
        # Fallback audio output must be retried rather than certified.
        with patch.object(FC, '_validate_video') as validation:
            def degraded(source, destination):
                put(destination, b'raw')
                return False
            FC.assemble_cached(folder, final, settings, build, degraded, True)
            assert not validation.called
            assert not run()[1]
        # Public assets, actual order and shrink invalidate independently.
        asset = os.path.join(folder, 'public.bin')
        put(asset, b'one')
        original_resolve = SU.resolve_render_asset
        with patch.object(SU, 'resolve_render_asset', return_value=asset):
            assert not run()[1]
            assert run()[1]
            put(asset, b'two')
            assert not run()[1]
        second_clip = os.path.join(folder, '1_two.mp4')
        put(second_clip, b'next')
        SU.write_render_manifest(folder, 'test', {'0_one.mp4': 'a', '1_two.mp4': 'b'})
        assert not run()[1]
        put(clip, b'next')
        put(second_clip, b'CLIP')
        assert not run()[1]
        SU.write_render_manifest(folder, 'test', {'0_one.mp4': 'a'})
        assert not run()[1]
        # A replacement during validation must never be certified.
        def replace_during_probe(path):
            put(path, b'unvalidated replacement')
        with patch.object(FC, '_validate_video', side_effect=replace_during_probe):
            run(force=True)
        assert not os.path.exists(final + '.cache.json')
        # Both failed and cancelled assembly never writes a receipt.
        if os.path.exists(final + '.cache.json'):
            os.remove(final + '.cache.json')
        def cancel_normalize(*args):
            raise SR.RenderCancelled('cancelled')
        try:
            FC.assemble_cached(folder, final, settings, build, cancel_normalize)
            raise AssertionError('Cancelled normalization succeeded')
        except SR.RenderCancelled:
            pass
        assert not os.path.exists(final + '.cache.json')
        job = SR.RenderJob('cancel-publish')
        real_replace = os.replace
        def cancel_after_publish(source, destination):
            real_replace(source, destination)
            job.cancel()
        set_active_render_job(job)
        try:
            with patch.object(FC.os, 'replace', side_effect=cancel_after_publish):
                try:
                    run(force=True)
                    raise AssertionError('Publish cancellation swallowed')
                except SR.RenderCancelled:
                    pass
            assert not os.path.exists(final + '.cache.json')
        finally:
            clear_active_render_job(job)

# All three SafeRender paths consult the cache AFTER rendering/checking clips.
from utils.Quadrants import QuadAccel as QA, QuadRenderer as QR
for mode in ('classic', 'quad', 'fallback'):
    with tempfile.TemporaryDirectory() as folder:
        clip = os.path.join(folder, '0_one.mp4')
        put(clip, b'clip')
        SU.write_render_manifest(folder, 'test', {'0_one.mp4': 'sig'})
        def normalize(source, destination):
            put(destination, b'final')
            return True
        encoder = {'fps': 60, 'codec': 'libx264', 'bitrate': 500}
        job = SR.RenderJob(mode)
        with patch.object(SU, 'render_all_video_clips', return_value=[]) as classic, \
             patch.object(QR, 'render_all_clips', return_value={'status': 'success'}) as quad, \
             patch.object(QA, 'ensure_healthy_context', return_value=mode == 'quad'), \
             patch.object(QA, 'quad_backend', return_value='cpu'), \
             patch.object(QA, 'reinit_quad'), \
             patch.object(IC, 'combine_full_video_xfade_islands', return_value=clip) as concat, \
             patch.object(SR, '_normalize_video_audio', side_effect=normalize) as norm, \
             patch.object(FC, '_validate_video'):
            for _ in range(2):
                if mode == 'classic':
                    result = SR._render_classic({}, folder, {}, encoder, {}, 'test',
                                                False, False, job)
                else:
                    result = SR._render_full_video_safe_impl(
                        {}, folder, {}, encoder, {}, 'test', _render_job=job)
                assert result['status'] == 'success', result
            assert concat.call_count == norm.call_count == 1, mode
            assert (quad if mode == 'quad' else classic).call_count == 2
            assert concat.call_args.kwargs['trans_time'] == 0

# Validate real media, actual concat + normalization, then prove zero build work.
with tempfile.TemporaryDirectory() as folder:
    for index, color in enumerate(('red', 'blue')):
        path = os.path.join(folder, f'{index}_clip.mp4')
        rc, _, err = run_owned_complete([
            get_ffmpeg_binary('ffmpeg'), '-y', '-v', 'error',
            '-f', 'lavfi', '-i', f'color=c={color}:s=128x72:r=30:d=1',
            '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1',
            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', path])
        assert rc == 0, err
    SU.write_render_manifest(folder, 'real', {'0_clip.mp4': 'a', '1_clip.mp4': 'b'})
    with patch.object(IC, 'TEMP_ROOT', folder):
        start = time.perf_counter()
        path = SR._assemble_final(folder, 'real', {'enabled': True, 'duration': .2},
                                  'libx264', '500k', 30, False)
        first = time.perf_counter() - start
        FC._validate_video(path)
        with patch.object(IC, 'combine_full_video_xfade_islands',
                          side_effect=AssertionError('Cache miss')), \
             patch.object(SR, '_normalize_video_audio',
                          side_effect=AssertionError('Unexpected audio processing')):
            start = time.perf_counter()
            assert SR._assemble_final(folder, 'real', {'enabled': True, 'duration': .2},
                                      'libx264', '500k', 30, False) == path
            second = time.perf_counter() - start
        print(f'FINAL_CACHE_REAL first={first:.3f}s hit={second:.3f}s')
print('FINAL_VIDEO_CACHE PASS')
