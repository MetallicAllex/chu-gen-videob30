"""Focused concat-manifest and CPU fallback cancellation regressions."""
import os
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from utils import SegmentUtils as SU
from utils.Quadrants import SafeRender as SR, QuadAccel as QA

with tempfile.TemporaryDirectory() as folder:
    with open(os.path.join(folder, '0_old.mp4'), 'wb') as stream:
        stream.write(b'old')
    assert SU.concat_clip_list(folder) is None
    SU.write_render_manifest(folder, 'test', {})
    try:
        SU.concat_clip_list(folder)
    except ValueError as exc:
        assert '清单为空' in str(exc)
    else:
        raise AssertionError('Empty manifest accepted stale files')

job = SR.RenderJob('fallback-cancel-test')
state = dict(vars(SR.RENDER_STATUS))
def cancel_fallback(*args, **kwargs):
    job.cancel()
    job.check_cancelled()
try:
    with patch.object(QA, 'ensure_healthy_context', return_value=False), \
         patch.object(SU, 'render_all_video_clips', side_effect=cancel_fallback):
        try:
            SR._render_full_video_safe_impl(
                {'main': [{}]}, 'unused', {}, {}, {}, 'test',
                clips_only=True, _render_job=job)
        except SR.RenderCancelled:
            assert SR.RENDER_STATUS.phase == '已取消'
            assert SR.RENDER_STATUS.cancel_requested
        else:
            raise AssertionError('CPU fallback swallowed cancellation')
finally:
    vars(SR.RENDER_STATUS).update(state)
# A consecutive prefix must not be accepted as a complete batch.
with tempfile.TemporaryDirectory() as folder:
    with open(os.path.join(folder, '0_first.mp4'), 'wb') as stream:
        stream.write(b'clip')
    SU.write_render_manifest(folder, 'test', {'0_first.mp4': 'sig'},
                             expected_clips=['0_first.mp4', '1_tail.mp4'])
    try:
        SU.concat_clip_list(folder)
    except ValueError as exc:
        assert '尚未完成' in str(exc)
    else:
        raise AssertionError('Truncated prefix accepted as complete')

# Abort releases a blocked encoder before the pipeline joins its thread.
import threading
from utils.Quadrants import QuadRenderer as QR
released = threading.Event()
writing = threading.Event()
def write_blocked(frame):
    writing.set()
    assert released.wait(3), 'abort did not release encoder'
def fail_composite(idx, frames):
    if idx == 1:
        assert writing.wait(2)
        raise ValueError('forced compositor failure')
    return frames[0]
try:
    QR._run_frame_pipeline(3, [(lambda idx: idx, 'test')],
                           fail_composite, write_blocked,
                           abort_fn=released.set)
except RuntimeError as exc:
    assert 'forced compositor failure' in str(exc)
else:
    raise AssertionError('Pipeline failure swallowed')
assert released.is_set()
assert not any(t.name == 'quad-encode' and t.is_alive() for t in threading.enumerate())
# Cancellation on an early stale clip retains a later fresh clip's signature.
from types import SimpleNamespace
with tempfile.TemporaryDirectory() as folder:
    configs = [{'id': index, 'duration': 1, 'level_index': 3, 'song_name': str(index)}
               for index in range(2)]
    encoder = {'resolution': (64, 64), 'bitrate': 500, 'fps': 30,
               'codec': 'libx264', 'hwaccel': True}
    signatures = {f'{i}_{cfg["id"]}.mp4': SU.clip_render_signature(
                      cfg, bg_offset=i, segment_type='video')
                  for i, cfg in enumerate(configs)}
    for name in signatures:
        with open(os.path.join(folder, name), 'wb') as stream:
            stream.write(b'complete')
    old = dict(signatures)
    old['0_0.mp4'] = 'stale'
    SU.write_render_manifest(folder, SU.global_render_signature(encoder, {}, {}, False), old)
    with patch.object(QR, 'RenderContext', return_value=SimpleNamespace()), \
         patch.object(QR, 'resolve_encoder', return_value='libx264'), \
         patch.object(QR, 'render_video_segment', side_effect=SR.RenderCancelled('test')):
        try:
            QR.render_all_clips({'main': configs}, folder, encoder, {}, {})
        except SR.RenderCancelled:
            pass
        else:
            raise AssertionError('Cancellation did not propagate')
    saved = SU.read_render_manifest(folder)
    assert saved['clips'] == {'1_1.mp4': signatures['1_1.mp4']}
    assert saved['expected_clips'] == list(signatures)
# Image/video fingerprints use the same root fallback as actual decoding.
with tempfile.TemporaryDirectory() as folder:
    root_before, cwd_before = SU.APP_ROOT, os.getcwd()
    os.mkdir(os.path.join(folder, 'child'))
    with open(os.path.join(folder, 'board.png'), 'wb') as stream:
        stream.write(b'fixture')
    cfg = {'main_image': 'board.png', 'video': 'board.png'}
    try:
        SU.APP_ROOT = folder
        os.chdir(folder)
        root_sig = SU.clip_render_signature(cfg, segment_type='video')
        os.chdir(os.path.join(folder, 'child'))
        assert SU.clip_render_signature(cfg, segment_type='video') == root_sig
        assert SU.resolve_clip_board_image(cfg) == SU.resolve_clip_video_path(cfg)
    finally:
        SU.APP_ROOT = root_before
        os.chdir(cwd_before)

# A normal-completion encoder stall must also trigger abort after bounded join.
real_join = threading.Thread.join
stall = threading.Event()
def bounded_join(thread, timeout=None):
    return real_join(thread, 0.01 if timeout == 10.0 else timeout)
with patch.object(threading.Thread, 'join', bounded_join):
    try:
        QR._run_frame_pipeline(1, [(lambda idx: idx, 'test')],
                               lambda idx, frames: frames[0],
                               lambda frame: stall.wait(), abort_fn=stall.set)
    except RuntimeError as exc:
        assert '收尾期限' in str(exc)
    else:
        raise AssertionError('Stalled encoder accepted')
assert stall.is_set()
assert not any(t.name == 'quad-encode' and t.is_alive() for t in threading.enumerate())

# Opt-in telemetry separates slow decode, slow composition and slow encoding.
import time
for profile in ('0', '1'):
    written = []
    with patch.dict(os.environ, {'QUAD_PROFILE': profile}):
        stats = QR._run_frame_pipeline(
            12, [(lambda idx: idx, 'decode_test')],
            lambda idx, frames: frames[0], written.append, queue_size=2)
    assert written == list(range(12)), 'Profiling changed output order/count'
    assert bool(stats['queue_profile']) == (profile == '1')
    if profile == '1':
        assert all(q['produced'] == 12 for q in stats['queue_profile'].values())
        assert all(0 <= q['peak_depth'] <= 2 for q in stats['queue_profile'].values())

with patch.dict(os.environ, {'QUAD_PROFILE': '1'}):
    starved = QR._run_frame_pipeline(
        12, [(lambda idx: (time.sleep(0.01), idx)[1], 'decode_test')],
        lambda idx, frames: frames[0], lambda frame: None, queue_size=2)
assert starved['stage_ms']['wait_decode_test'] > 50
assert starved['stage_ms']['wait_decode_test'] > starved['stage_ms']['wait_output']

with patch.dict(os.environ, {'QUAD_PROFILE': '1'}):
    decode_stats = QR._run_frame_pipeline(
        12, [(lambda idx: idx, 'decode_test')],
        lambda idx, frames: (time.sleep(0.01), frames[0])[1], lambda frame: None,
        queue_size=2)
assert decode_stats['queue_profile']['decode_test']['produced'] == 12
assert decode_stats['queue_profile']['decode_test']['put_block_count'] > 0
assert decode_stats['queue_profile']['decode_test']['put_block_ms'] > 0

with patch.dict(os.environ, {'QUAD_PROFILE': '1'}):
    output_stats = QR._run_frame_pipeline(
        12, [(lambda idx: idx, 'decode_test')], lambda idx, frames: frames[0],
        lambda frame: time.sleep(0.01), queue_size=1)
assert output_stats['queue_profile']['output']['produced'] == 12
assert output_stats['queue_profile']['output']['put_block_count'] > 0
assert output_stats['queue_profile']['output']['put_block_ms'] > 0

# A full output queue must still poll encoder errors, with profiling on or off.
for profile in ('0', '1'):
    writer_started = threading.Event()
    output_full = threading.Event()
    def fail_writer(frame):
        writer_started.set()
        assert output_full.wait(2), 'Output queue did not fill'
        raise ValueError('forced encoder failure')
    def composite_until_full(idx, frames):
        if idx == 1:
            assert writer_started.wait(2)
        if idx == 2:
            output_full.set()
        return frames[0]
    with patch.dict(os.environ, {'QUAD_PROFILE': profile}):
        try:
            QR._run_frame_pipeline(6, [(lambda idx: idx, 'test')],
                                   composite_until_full, fail_writer, queue_size=1)
        except RuntimeError as exc:
            assert 'forced encoder failure' in str(exc)
        else:
            raise AssertionError('Pipeline swallowed encoder failure')
    assert not any(t.name.startswith(('quad-encode', 'quad-decode-'))
                   and t.is_alive() for t in threading.enumerate())

# Shared public assets and sub-second mtime changes invalidate only affected clip kinds.
with tempfile.TemporaryDirectory() as folder:
    root_before, cwd_before = SU.APP_ROOT, os.getcwd()
    assets = os.path.join(folder, 'assets')
    os.makedirs(os.path.join(assets, 'BgClips'))
    os.makedirs(os.path.join(assets, 'images'))
    os.mkdir(os.path.join(folder, 'child'))
    bg_path = os.path.join(assets, 'BgClips', 'bg.mp4')
    bgm_path = os.path.join(assets, 'bgm.mp3')
    with open(bg_path, 'wb') as stream:
        stream.write(b'bg-a')
    with open(bgm_path, 'wb') as stream:
        stream.write(b'music-a')
    os.utime(bg_path, ns=(1_700_000_000_010_000_000,
                          1_700_000_000_010_000_000))
    os.utime(bgm_path, ns=(1_700_000_000_020_000_000,
                           1_700_000_000_020_000_000))
    cfg = {'id': 1, 'duration': 2, 'main_image': 'images/board.png'}
    try:
        SU.APP_ROOT = folder
        os.chdir(os.path.join(folder, 'child'))
        silent_cfg = {**cfg, 'no_sound': True}
        info_before = SU.clip_render_signature(cfg, segment_type='info')
        video_before = SU.clip_render_signature(cfg, segment_type='video')
        silent_before = SU.clip_render_signature(silent_cfg, segment_type='info')
        bg_stat = os.stat(bg_path)
        with open(bg_path, 'wb') as stream:
            stream.write(b'bg-b')
        os.utime(bg_path, ns=(bg_stat.st_atime_ns, 1_700_000_000_100_000_000))
        assert int(os.stat(bg_path).st_mtime) == int(bg_stat.st_mtime)
        assert os.stat(bg_path).st_size == bg_stat.st_size
        bg_changed = SU.clip_render_signature(cfg, segment_type='video')
        assert bg_changed != video_before
        assert SU.clip_render_signature(cfg, segment_type='info') != info_before
        assert SU.clip_render_signature(silent_cfg, segment_type='info') != silent_before
        info_before = SU.clip_render_signature(cfg, segment_type='info')
        silent_before = SU.clip_render_signature(silent_cfg, segment_type='info')
        bgm_stat = os.stat(bgm_path)
        with open(bgm_path, 'wb') as stream:
            stream.write(b'music-b')
        os.utime(bgm_path, ns=(bgm_stat.st_atime_ns, 1_700_000_000_200_000_000))
        assert int(os.stat(bgm_path).st_mtime) == int(bgm_stat.st_mtime)
        assert os.stat(bgm_path).st_size == bgm_stat.st_size
        assert SU.clip_render_signature(cfg, segment_type='info') != info_before
        assert SU.clip_render_signature(cfg, segment_type='video') == bg_changed
        assert SU.clip_render_signature(silent_cfg, segment_type='info') == silent_before
    finally:
        SU.APP_ROOT = root_before
        os.chdir(cwd_before)

# Segment kinds and source paths remain distinct even with identical file metadata.
with tempfile.TemporaryDirectory() as folder:
    first = os.path.join(folder, 'first.mp4')
    second = os.path.join(folder, 'second.mp4')
    for path in (first, second):
        with open(path, 'wb') as stream:
            stream.write(b'same')
        os.utime(path, ns=(1_700_000_000_000_000_000,) * 2)
    assert SU._file_stamp(first) != SU._file_stamp(second)
    cfg = {'id': 1, 'duration': 1, 'no_sound': True}
    assert (SU.clip_render_signature(cfg, segment_type='info') !=
            SU.clip_render_signature(cfg, segment_type='video'))

# Equal configs at different positions must not preserve a stale signature on cancel.
with tempfile.TemporaryDirectory() as folder:
    configs = [dict(id=1, duration=1, song_name='same') for _ in range(2)]
    encoder = {'resolution': (64, 64), 'bitrate': 500, 'fps': 30,
               'codec': 'libx264', 'hwaccel': True}
    signatures = {f'{i}_1.mp4': SU.clip_render_signature(
                      cfg, bg_offset=i, segment_type='video')
                  for i, cfg in enumerate(configs)}
    for name in signatures:
        with open(os.path.join(folder, name), 'wb') as stream:
            stream.write(b'complete')
    old = {**signatures, '0_1.mp4': 'stale'}
    SU.write_render_manifest(folder, SU.global_render_signature(encoder, {}, {}, False), old)
    with patch.object(SU, '_render_checkpoint', side_effect=SR.RenderCancelled('test')), \
         patch.object(SU, 'gen_black_video'), \
         patch('utils.Quadrants.RenderIO.resolve_encoder', return_value='libx264'):
        try:
            SU.render_all_video_clips({'main': configs}, folder, {}, encoder, {},
                                      bake_fades=False)
        except SR.RenderCancelled:
            pass
        else:
            raise AssertionError('Classic cancellation did not propagate')
    saved = SU.read_render_manifest(folder)
    assert saved['clips'] == {'1_1.mp4': signatures['1_1.mp4']}
    assert saved['expected_clips'] == list(signatures)

    # The same config object can also appear twice: only the stale filename renders.
    configs = [configs[0], configs[0]]
    SU.write_render_manifest(folder, SU.global_render_signature(encoder, {}, {}, False),
                             {**signatures, '1_1.mp4': 'stale'})
    generator = SimpleNamespace(get_audio_source=lambda config: (None, 0), last_error='')
    with patch.object(SU, '_render_checkpoint'), patch.object(SU, 'gen_black_video'), \
         patch('utils.Quadrants.RenderIO.resolve_encoder', return_value='libx264'), \
         patch.object(SU, 'VideoSegmentGenerator', return_value=generator), \
         patch.object(SU, 'measure_audio_gain_db', return_value=0), \
         patch.object(generator, 'generate', create=True, return_value=False) as generate:
        SU.render_all_video_clips({'main': configs}, folder, {}, encoder, {}, bake_fades=False)
    assert generate.call_count == 1
    assert os.path.basename(generate.call_args.args[1]) == '1_1.mp4'
    assert SU.read_render_manifest(folder)['clips'] == {'0_1.mp4': signatures['0_1.mp4']}

# Replacing audio at the same path invalidates RMS; unstable/failed results are not cached.
from utils.Quadrants import RenderIO as RIO
with tempfile.TemporaryDirectory() as folder:
    path = os.path.join(folder, 'bgm.mp3')
    with open(path, 'wb') as stream:
        stream.write(b'music-a')
    os.utime(path, ns=(1_700_000_000_010_000_000,) * 2)
    cache_before = dict(RIO._audio_rms_cache)
    try:
        RIO._audio_rms_cache.clear()
        result = SimpleNamespace(returncode=0, stderr='mean_volume: -12.0 dB')
        with patch.object(RIO, 'get_ffmpeg_binary', return_value='ffmpeg'), \
             patch.object(RIO.subprocess, 'run', return_value=result) as run:
            assert RIO._measure_audio_rms(path, 1, 2) == -12.0
            assert RIO._measure_audio_rms(path, 1, 2) == -12.0
            assert run.call_count == 1
            before = os.stat(path)
            with open(path, 'wb') as stream:
                stream.write(b'music-b')
            os.utime(path, ns=(before.st_atime_ns, 1_700_000_000_020_000_000))
            result.stderr = 'mean_volume: -6.0 dB'
            assert RIO._measure_audio_rms(path, 1, 2) == -6.0
            assert run.call_count == 2
        RIO._audio_rms_cache.clear()
        def replace_during_measurement(*args, **kwargs):
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            return result
        with patch.object(RIO, 'get_ffmpeg_binary', return_value='ffmpeg'), \
             patch.object(RIO.subprocess, 'run', side_effect=replace_during_measurement) as run:
            RIO._measure_audio_rms(path)
            RIO._measure_audio_rms(path)
            assert run.call_count == 2 and not RIO._audio_rms_cache
        result.returncode = 1
        with patch.object(RIO, 'get_ffmpeg_binary', return_value='ffmpeg'), \
             patch.object(RIO.subprocess, 'run', return_value=result) as run:
            assert RIO._measure_audio_rms(path) == -20.0
            assert RIO._measure_audio_rms(path) == -20.0
            assert run.call_count == 2 and not RIO._audio_rms_cache
    finally:
        RIO._audio_rms_cache.clear()
        RIO._audio_rms_cache.update(cache_before)

# Island concat checks cancellation before probing and before starting each segment.
from utils.Quadrants import IslandConcat as IC
cancel_job = SR.RenderJob('island-checkpoint')
cancel_job.cancel()
with patch.object(IC, 'get_active_render_job', return_value=cancel_job), \
     patch.object(IC.subprocess, 'run', side_effect=AssertionError('probe should not start')):
    try:
        IC.combine_full_video_xfade_islands('unused')
    except SR.RenderCancelled:
        pass
    else:
        raise AssertionError('Island cancellation checkpoint missing')
print('QUAD_REMAINING_EDGES PASS')
