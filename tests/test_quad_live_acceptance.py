"""Opt-in real-archive GPU lifecycle acceptance; isolated output, no archive writes."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
from utils.Quadrants import QuadAccel as QA, QuadRenderer as QR, SafeRender as SR
from utils.Quadrants.RenderIO import set_active_render_job, clear_active_render_job, get_ffmpeg_binary
from utils import SegmentUtils as SU


def main():
    archive_arg = os.environ.get('QUAD_ACCEPTANCE_ARCHIVE')
    if not archive_arg:
        raise SystemExit('Set QUAD_ACCEPTANCE_ARCHIVE to a real video_configs.json (opt-in test)')
    archive = Path(archive_arg).resolve()
    if not archive.is_file():
        raise SystemExit('Real archive unavailable; this test is opt-in on the maintainer machine')
    configs = json.loads(archive.read_text(encoding='utf-8'))
    clips = copy.deepcopy(configs['main'][:2])
    for clip in clips:
        clip['duration'] = 1.5
        clip['end'] = clip['start'] + 1.5
    config = {'intro': [], 'main': clips, 'ending': []}
    encoder = {'resolution': [1280, 720], 'bitrate': 2500, 'fps': 60,
               'codec': 'libx264', 'hwaccel': True}
    style = {'darkness': -0.25, 'position': {'video': {'overlay': [0.0641, 0.075], 'height': 668}}}
    transition = {'enabled': True, 'duration': 0.3, 'name': 'fade'}
    assert QA.ensure_healthy_context(), 'No Quadrants context'
    backend = QA.quad_backend()
    expected_backend = os.environ.get('QUAD_DEVICE', 'cuda')
    assert backend == expected_backend, (backend, expected_backend)
    results = {'backend': backend, 'checks': []}
    with tempfile.TemporaryDirectory(prefix='chugen-live-') as folder:
        def batch(cfg, **kwargs):
            result = QR.render_all_clips(cfg, folder, dict(encoder), transition, style, **kwargs)
            assert result['status'] == 'success', result
            return result
        def stamps():
            return {p.name: p.stat().st_mtime_ns for p in Path(folder).glob('[0-9]_*.mp4')}
        batch(config)
        first = stamps()
        batch(config)
        assert stamps() == first, 'Reuse rewrote clips'
        results['checks'].append('initial+reuse')
        changed = copy.deepcopy(config)
        changed['main'][0]['start'] += 0.25
        changed['main'][0]['end'] += 0.25
        batch(changed)
        second = stamps()
        first_name = f"0_{clips[0]['id']}.mp4"
        second_name = f"1_{clips[1]['id']}.mp4"
        assert second[first_name] != first[first_name]
        assert second[second_name] == first[second_name]
        results['checks'].append('single-change')
        job = SR.RenderJob('live-cancel')
        def cancel_after_frames(*args):
            if args[2] >= 5:
                job.cancel()
        set_active_render_job(job)
        try:
            try:
                QR.render_all_clips(changed, folder, dict(encoder), transition, style,
                                    force_render=True, progress_callback=cancel_after_frames)
            except SR.RenderCancelled:
                pass
            else:
                raise AssertionError('Cancellation did not propagate')
        finally:
            clear_active_render_job(job)
        assert not any(t.name.startswith(('quad-decode-', 'quad-encode')) for t in threading.enumerate())
        assert not list(Path(folder).glob('*.quadtmp'))
        assert not list(Path(folder).glob('.quad-*.tmp'))
        batch(changed)
        results['checks'].append('real-frame-cancel+resume')
        reordered = copy.deepcopy(changed)
        reordered['main'].reverse()
        batch(reordered)
        reordered_names = [f"{i}_{c['id']}.mp4" for i, c in enumerate(reordered['main'])]
        assert SU.concat_clip_list(folder) == reordered_names
        shortened = copy.deepcopy(reordered)
        shortened['main'] = shortened['main'][:1]
        batch(shortened)
        assert SU.concat_clip_list(folder) == reordered_names[:1]
        results['checks'].append('reorder+shorten')
        # Cancel after a real transition encoder has been registered with the job.
        from utils.Quadrants import IslandConcat as IC
        batch(changed)
        concat_job = SR.RenderJob('live-concat-cancel')
        original_register = concat_job.register_child
        transition_seen = threading.Event()
        def register_and_cancel(process):
            original_register(process)
            if 'xfade=transition=' in ' '.join(map(str, process.args)):
                transition_seen.set()
                concat_job.cancel()
        concat_job.register_child = register_and_cancel
        set_active_render_job(concat_job)
        try:
            try:
                IC.combine_full_video_xfade_islands(folder, trans_time=0.3,
                    codec='libx264', bitrate='2500k', video_fps=60)
            except SR.RenderCancelled:
                pass
            else:
                raise AssertionError('Transition cancellation did not propagate')
        finally:
            clear_active_render_job(concat_job)
        assert transition_seen.is_set(), 'No actual xfade encoder was cancelled'
        assert not concat_job.children, 'Child process registration leaked'
        results['checks'].append('transition-process-cancel')
        # Public entry repeats in the same process, rebuilding the runtime each time.
        for iteration in range(2):
            result = SR.render_full_video_safe(changed, folder, transition, dict(encoder), style, 'live')
            expected_result = 'quadrants_cpu' if backend == 'cpu' else 'quadrants'
            assert result['status'] == 'success' and result['backend'] == expected_result, result
            final = Path(folder) / 'live_Best50.mp4'
            probe = subprocess.run([get_ffmpeg_binary('ffprobe'), '-v', 'error',
                '-show_entries', 'format=duration:stream=codec_type,duration', '-of', 'json', str(final)],
                capture_output=True, text=True, check=True)
            metadata = json.loads(probe.stdout)
            assert {s['codec_type'] for s in metadata['streams']} == {'audio', 'video'}
            assert abs(float(metadata['format']['duration']) - 2.7) < 0.3, metadata
        results['checks'].append('public-entry-repeat+final-av-duration')
    print('LIVE_ACCEPTANCE_RESULT ' + json.dumps(results))

if __name__ == '__main__':
    main()
