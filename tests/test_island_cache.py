"""Persistent islands: content invalidation, cancellation, and real concat parity."""
import hashlib
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.Quadrants import IslandCache as C, IslandConcat as IC, SafeRender as SR, MediaProbe as MP
from utils.Quadrants.RenderIO import set_active_render_job, clear_active_render_job

with tempfile.TemporaryDirectory() as folder:
    source = os.path.join(folder, 'source')
    dest = os.path.join(folder, 'result.mp4')
    Path(source).write_bytes(b'input')
    settings = {'fps':30, 'codec':'libx264', 'bitrate':'300k'}
    calls = []
    def build():
        calls.append(1)
        Path(dest).write_bytes(b'video')
    def run(force=False, window=None):
        cache = C.IslandCache(folder,[source],settings,force)
        cache.materialize('body',[source],window or [0,1],dest,build)
        return cache
    with patch.object(C,'_validate_video'), patch('utils.Quadrants.MediaProbe.probe_media',return_value={'format':{'duration':'1'}}):
        assert run().misses == 1
        assert run().hits == 1 and len(calls)==1
        assert run(True).misses == 1
        stamp = os.stat(source)
        Path(source).write_bytes(b'INPUT')
        os.utime(source, ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
        assert run().misses == 1
        assert run(window=[.1,1]).misses == 1
        settings['bitrate']='400k'
        assert run().misses == 1
        settings['fps']=60
        assert run().misses == 1
        with patch.object(C,'ISLAND_PIPELINE_VERSION',C.ISLAND_PIPELINE_VERSION + 1):
            assert run().misses == 1
        # Every corrupt receipt/media must rebuild.
        for receipt in Path(folder,'.island_cache').glob('*.json'):
            receipt.write_text('{bad')
        assert run().misses == 1
        for media in Path(folder,'.island_cache').glob('*.mp4'):
            media.write_bytes(b'bad')
        assert run().misses == 1
        with patch.object(C.os,'makedirs',side_effect=PermissionError('locked')):
            assert run(True).misses == 1 and Path(dest).read_bytes()==b'video'
        # Cache copy checkpoints propagate cancellation rather than rebuilding.
        with patch.object(C,'_copy',side_effect=SR.RenderCancelled('copy cancel')):
            try:
                run()
                raise AssertionError('copy cancel swallowed')
            except SR.RenderCancelled:
                pass
        # Cancellation after publishing media cannot certify a partial entry.
        real_replace = C.os.replace
        job = SR.RenderJob('island-publish-cancel')
        def cancelled_replace(src,dst):
            real_replace(src,dst)
            if str(dst).endswith('.mp4'):
                job.cancel()
        set_active_render_job(job)
        try:
            with patch.object(C.os,'replace',side_effect=cancelled_replace):
                try:
                    run(True)
                    raise AssertionError('publish cancellation swallowed')
                except SR.RenderCancelled:
                    pass
        finally:
            clear_active_render_job(job)
        assert not list(Path(folder,'.island_cache').glob('*.tmp*'))
        # A valid but truncated mux must never be committed.
        with patch('utils.Quadrants.MediaProbe.probe_media',return_value={'format':{'duration':'.2'}}):
            try:
                run(True)
                raise AssertionError('short media certified')
            except RuntimeError as exc:
                assert '时长' in str(exc)
        job = SR.RenderJob('island-cancel')
        set_active_render_job(job)
        job.cancel()
        try:
            try:
                run()
                raise AssertionError('cancel swallowed')
            except SR.RenderCancelled:
                pass
        finally:
            clear_active_render_job(job)

# Real tiny clips: five encodes -> zero -> three after middle-source change.
with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    clips = root/'clips'
    clips.mkdir()
    temp = root/'temporary'
    temp.mkdir()
    ffmpeg = IC.get_ffmpeg_binary('ffmpeg')
    def make(index,color):
        IC._run_subprocess_checked([ffmpeg,'-y','-v','error','-f','lavfi','-i',
            f'color=c={color}:s=128x72:r=30:d=1','-f','lavfi','-i',
            f'sine=frequency={400+index*100}:duration=1','-c:v','libx264',
            '-pix_fmt','yuv420p','-c:a','aac','-shortest',str(clips/f'{index}_clip.mp4')], 'fixture')
    for i,color in enumerate(('red','green','blue')):
        make(i,color)
    def decoded(path,kind):
        import subprocess
        args = ['-map','0:v:0','-f','rawvideo','-pix_fmt','rgb24'] if kind=='v' else ['-map','0:a:0','-f','s16le']
        data = subprocess.check_output([ffmpeg,'-v','error','-i',str(path),*args,'pipe:1'],timeout=30)
        return hashlib.sha256(data).hexdigest()
    with patch.object(IC,'TEMP_ROOT',str(temp)), \
         patch.object(IC,'_render_xfade_body_segment',wraps=IC._render_xfade_body_segment) as body, \
         patch.object(IC,'_render_xfade_transition_segment',wraps=IC._render_xfade_transition_segment) as trans:
        def assemble(**kwargs):
            return IC.combine_full_video_xfade_islands(str(clips),trans_time=.2,codec='libx264',bitrate='300k',video_fps=30,**kwargs)
        with patch.object(MP,'run_owned_complete',wraps=MP.run_owned_complete) as probes:
            first = assemble()
            assert probes.call_count == 9, probes.call_count
            print(f'ISLAND_PROBES cold={probes.call_count}')
        hashes = [decoded(first,k) for k in ('v','a')]
        assert (body.call_count,trans.call_count)==(3,2)
        second = assemble()
        assert (body.call_count,trans.call_count)==(3,2)
        assert [decoded(second,k) for k in ('v','a')]==hashes
        make(1,'yellow')
        assemble()
        assert (body.call_count,trans.call_count)==(4,4)
        # Transition name affects edges only, not body keys.
        assemble(transition_name='wipeleft')
        assert (body.call_count,trans.call_count)==(4,6)
        latest = assemble(force_render=True)
        assert (body.call_count,trans.call_count)==(7,8)
        assert (clips/'.island_cache').is_dir()
        expected_hashes = [decoded(latest,k) for k in ('v','a')]
        from contextlib import nullcontext
        with patch.object(IC,'probe_session',nullcontext), \
             patch.object(MP,'run_owned_complete',wraps=MP.run_owned_complete) as probes:
            uncached = assemble(force_render=True)
            assert probes.call_count == 26, probes.call_count
            print(f'ISLAND_PROBES without_session={probes.call_count}')
            assert [decoded(uncached,k) for k in ('v','a')] == expected_hashes
        # Shrinking changes the new endpoint's body window, not the first body/edge.
        (clips/'2_clip.mp4').unlink()
        assemble()
        assert (body.call_count,trans.call_count)==(11,10)
print('ISLAND_CACHE PASS')
