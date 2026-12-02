"""Content-verified final-video cache; segment freshness remains the renderer's job."""
import hashlib
import json
import math
import os
import re
import tempfile

from .RenderIO import render_checkpoint, retry_on_lock, SegmentRenderError

# Bump when assembly or audio semantics change.
FINAL_PIPELINE_VERSION = 3


def _digest(path):
    render_checkpoint()
    before = os.stat(path)
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        while chunk := stream.read(4 * 1024 * 1024):
            render_checkpoint()
            digest.update(chunk)
    after = os.stat(path)
    if ((before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        raise RuntimeError(f'计算成片指纹时文件变化：{path}')
    return digest.hexdigest()


def _signature(folder, settings):
    from utils.SegmentUtils import concat_clip_list, sort_video_files, resolve_render_asset
    from utils.Variables import bgclips_path, audios_path

    # An incomplete manifest is an error, including on a prospective cache hit.
    names = concat_clip_list(folder)
    if names is None:
        names = sort_video_files([name for name in os.listdir(folder)
                                  if name.endswith('.mp4') and re.match(r'^\d+_', name)])
    if not names:
        raise ValueError('没有有效的视频片段文件')
    clips = [(name, _digest(os.path.join(folder, name))) for name in names]
    assets = []
    for asset in (f'{bgclips_path}/bg.mp4', f'{audios_path}/bgm.mp3'):
        path = resolve_render_asset(asset)
        assets.append((asset, _digest(path) if path and os.path.isfile(path) else None))
    payload = {'version': FINAL_PIPELINE_VERSION, 'clips': clips,
               'settings': settings, 'assets': assets}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode('utf-8')).hexdigest()


def _validate_video(path):
    """Probe once before committing a successful output, never on a cache hit."""
    render_checkpoint()
    from .MediaProbe import probe_media
    info = probe_media(path)
    kinds = {stream.get('codec_type') for stream in info.get('streams', [])}
    duration = float(info.get('format', {}).get('duration', 0))
    if not {'video', 'audio'} <= kinds or not math.isfinite(duration) or duration <= 0:
        raise RuntimeError('成片媒体验证失败：缺少视频/音频轨道或有效时长')


def assemble_cached(folder, final_path, settings, build, normalize, force=False):
    """Return (path, reused). Only successfully normalized, verified output is cached.

    A sidecar failure must not discard a completed video. Old receipts cannot match
    a changed output because every hit checks its full content digest as well.
    """
    sidecar = final_path + '.cache.json'
    signature = _signature(folder, settings)
    render_checkpoint()
    if not force:
        try:
            with open(sidecar, encoding='utf-8') as stream:
                receipt = json.load(stream)
            if (receipt.get('signature') == signature
                    and os.path.getsize(final_path) > 0
                    and receipt.get('output_sha256') == _digest(final_path)
                    and signature == _signature(folder, settings)):
                render_checkpoint()
                return final_path, True
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    render_checkpoint()
    # A failed/forced rebuild must not leave a receipt certifying its result.
    try:
        retry_on_lock(lambda: os.remove(sidecar), what='清除旧成片缓存记录')
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise SegmentRenderError(f'无法清除旧成片缓存记录：{exc}', io=True) from exc
    intermediate = build()
    render_checkpoint()
    normalized = normalize(intermediate, final_path)
    render_checkpoint()
    if not os.path.isfile(final_path) or os.path.getsize(final_path) <= 0:
        raise RuntimeError(f'成片未落盘：{final_path}')
    if normalized is not True:
        return final_path, False
    before = os.stat(final_path)
    _validate_video(final_path)
    # Do not certify a video against inputs modified during assembly.
    if signature != _signature(folder, settings):
        print('[FinalCache] 输入在拼接期间变化，未记录成片缓存')
        return final_path, False
    receipt = {'signature': signature, 'output_sha256': _digest(final_path)}
    after = os.stat(final_path)
    if ((before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        print('[FinalCache] 成片在验证期间变化，未记录缓存')
        return final_path, False
    folder = os.path.dirname(os.path.abspath(sidecar))
    fd, temporary = tempfile.mkstemp(prefix='.final-cache-', suffix='.tmp', dir=folder)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(receipt, stream, ensure_ascii=False)
        render_checkpoint()
        os.replace(temporary, sidecar)
        try:
            render_checkpoint()
        except BaseException:
            try:
                os.remove(sidecar)
            except OSError as exc:
                print(f'[FinalCache] 撤销缓存记录失败：{exc}')
            raise
    except OSError as exc:
        print(f'[FinalCache] 成片已完成，但缓存记录写入失败：{exc}')
    finally:
        try:
            if os.path.exists(temporary):
                os.remove(temporary)
        except OSError as exc:
            print(f'[FinalCache] 清理缓存临时文件失败：{exc}')
    return final_path, False
