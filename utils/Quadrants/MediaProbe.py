"""Assembly-scoped metadata, with owned cancellable bounded probes."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import json
import math
import os

from .RenderIO import get_ffmpeg_binary, render_checkpoint, run_owned_complete

_SESSION: ContextVar[dict | None] = ContextVar('assembly_media_probe', default=None)


@contextmanager
def probe_session():
    if _SESSION.get() is not None:
        yield
        return
    token = _SESSION.set({})
    try:
        yield
    finally:
        _SESSION.reset(token)


def _identity(path):
    stat = os.stat(path)
    return (os.path.normcase(os.path.abspath(path)), stat.st_ino, stat.st_size,
            stat.st_mtime_ns, stat.st_ctime_ns)


def probe_media(path):
    render_checkpoint()
    key = _identity(path)
    cache = _SESSION.get()
    if cache is not None and key in cache:
        return deepcopy(cache[key])
    rc, out, err = run_owned_complete([
        get_ffmpeg_binary('ffprobe'), '-v', 'error', '-show_streams',
        '-show_format', '-of', 'json', path], timeout=15)
    render_checkpoint()
    if rc:
        raise RuntimeError(f'媒体探测失败：{path}：{(err or "")[-300:]}')
    info = json.loads(out)
    if not isinstance(info, dict) or not isinstance(info.get('streams'), list):
        raise ValueError(f'媒体探测结果无效：{path}')
    if key != _identity(path):
        raise RuntimeError(f'媒体探测期间文件变化：{path}')
    if cache is not None:
        cache[key] = info
    return deepcopy(info)


def video_duration(info):
    """Video timeline length, excluding mux offsets and AAC tail padding."""
    for stream in info.get('streams', []):
        if stream.get('codec_type') != 'video':
            continue
        try:
            duration = float(stream.get('duration', 0))
            if math.isfinite(duration) and duration > 0:
                return duration
        except (TypeError, ValueError):
            pass
        for rate in ('avg_frame_rate', 'r_frame_rate'):
            try:
                frames = int(stream.get('nb_frames', 0))
                numerator, denominator = stream.get(rate, '0/1').split('/')
                fps = float(numerator) / float(denominator)
                if frames > 0 and math.isfinite(fps) and fps > 0:
                    return frames / fps
            except (TypeError, ValueError, ZeroDivisionError):
                pass
        break
    return media_duration(info)


def media_duration(info):
    value = float(info.get('format', {}).get('duration', 0))
    return value if math.isfinite(value) and value > 0 else 0.0
