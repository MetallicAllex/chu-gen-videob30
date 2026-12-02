"""Assembly metadata reuse, file replacement, owned timeout and cancellation."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from utils.Quadrants import MediaProbe as M, IslandConcat as I, RenderIO as R, SafeRender as S

info = {'streams':[{'codec_type':'video','r_frame_rate':'30/1'},
                   {'codec_type':'audio','duration':'2'}], 'format':{'duration':'2'}}
with tempfile.TemporaryDirectory() as folder:
    path = str(Path(folder)/'clip.mp4')
    Path(path).write_bytes(b'first')
    with patch.object(M,'run_owned_complete',return_value=(0,json.dumps(info),'')) as run:
        with M.probe_session():
            assert I._get_video_duration(path)==2
            assert I._has_audio_stream(path)
            assert I._audio_window_available(path,1,.5)
            assert not I._audio_window_available(path,2,.5)
            with M.probe_session():
                assert I._get_video_duration(path)==2
            assert run.call_count==1
            changed=M.probe_media(path)
            changed['streams'].clear()
            assert I._has_audio_stream(path)
            Path(path).write_bytes(b'changed')
            assert I._get_video_duration(path)==2 and run.call_count==2
        M.probe_media(path)
        assert run.call_count==3
    # Failures are never memoized.
    with M.probe_session(), patch.object(M,'run_owned_complete',side_effect=[(1,'','bad'),(0,json.dumps(info),'')]) as run:
        try:
            M.probe_media(path)
            raise AssertionError('failed probe accepted')
        except RuntimeError:
            pass
        M.probe_media(path)
        assert run.call_count==2

job=S.RenderJob('probe-timeout')
R.set_active_render_job(job)
started=time.perf_counter()
try:
    try:
        R.run_owned_complete([sys.executable,'-c','import time; time.sleep(30)'],timeout=.15)
        raise AssertionError('timeout ignored')
    except subprocess.TimeoutExpired:
        pass
    assert time.perf_counter()-started<5
finally:
    R.clear_active_render_job(job)

job=S.RenderJob('probe-cancel')
R.set_active_render_job(job)
timer=threading.Timer(.2,job.cancel)
timer.start()
started=time.perf_counter()
try:
    try:
        R.run_owned_complete([sys.executable,'-c','import time; time.sleep(30)'],timeout=5)
        raise AssertionError('cancel ignored')
    except S.RenderCancelled:
        pass
    assert time.perf_counter()-started<5
finally:
    timer.join()
    R.clear_active_render_job(job)
print('MEDIA_PROBE PASS')
