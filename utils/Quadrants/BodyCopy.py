"""Fail-closed H.264 body copy; audio still uses the island normalization filter."""
import hashlib
import json
import os
import subprocess
import uuid
from fractions import Fraction

from .MediaProbe import probe_media
from .RenderIO import get_ffmpeg_binary, render_checkpoint, run_owned_complete

# Bound probe output and validation work. Longer/unusual clips keep the encoder path.
_MAX_FRAMES = 36000
_MAX_SECONDS = 600
_SIGNATURE_FIELDS = (
    'codec_name', 'codec_tag_string', 'profile', 'level', 'width', 'height',
    'coded_width', 'coded_height', 'pix_fmt', 'sample_aspect_ratio', 'field_order',
    'color_range', 'color_space', 'color_transfer', 'color_primaries',
    'chroma_location', 'has_b_frames', 'refs', 'is_avc', 'nal_length_size',
    'r_frame_rate', 'avg_frame_rate', 'time_base', 'extradata_size', 'extradata_hash',
)


def _identity(path):
    stat = os.stat(path)
    return (os.path.normcase(os.path.abspath(path)), stat.st_dev, stat.st_ino,
            stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _video(info):
    return next(stream for stream in info['streams'] if stream['codec_type'] == 'video')


def _basic(stream, fps):
    frames = int(stream['nb_frames'])
    if ('rotate' in stream.get('tags', {})
            or any(side.get('side_data_type') == 'Display Matrix'
                   for side in stream.get('side_data_list', []))):
        raise ValueError('video requires a display transform')
    if not (0 < frames <= _MAX_FRAMES and Fraction(frames, fps) <= _MAX_SECONDS
            and stream['codec_name'] == 'h264' and stream['codec_tag_string'] == 'avc1'
            and stream['profile'] == 'Constrained Baseline' and int(stream['has_b_frames']) == 0
            and stream['pix_fmt'] == 'yuv420p' and stream['field_order'] == 'progressive'
            and stream['sample_aspect_ratio'] == '1:1' and stream['is_avc'] == 'true'
            and int(stream['start_pts']) == 0
            and Fraction(stream['r_frame_rate']) == fps
            and Fraction(stream['avg_frame_rate']) == fps):
        raise ValueError('video requires normalization or has an unsupported timeline')


def may_copy(path, fps):
    """Cheap metadata gate, using the existing assembly probe cache."""
    try:
        _basic(_video(probe_media(path)), fps)
        return True
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, StopIteration,
            ZeroDivisionError, subprocess.TimeoutExpired) as exc:
        _cancel_or_fallback(exc)
        return False


def _run(cmd):
    rc, out, err = run_owned_complete(cmd, timeout=30)
    if rc:
        raise ValueError(f'body-copy validation failed: {(err or "")[-300:]}')
    return out


def _cancel_or_fallback(exc):
    from .SafeRender import RenderCancelled
    if isinstance(exc, RenderCancelled):
        raise exc
    render_checkpoint()


class BodyCopyPlan:
    """All actual transitions must share the same independently decodable format."""

    def __init__(self, references, fps):
        self.fps = fps
        self._cache = {}
        self._cached_frames = 0
        self.signature = None
        self.cache_key = None
        try:
            for path in references:
                info = self._inspect(path)
                if self.signature is None:
                    self.signature = info['signature']
                if info['signature'] != self.signature:
                    raise ValueError('transition formats differ')
            if self.signature is not None:
                self.cache_key = hashlib.sha256(json.dumps(
                    ['body-copy-v1', self.signature], sort_keys=True).encode()).hexdigest()
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, StopIteration,
                ZeroDivisionError, subprocess.TimeoutExpired) as exc:
            _cancel_or_fallback(exc)
            self.signature = self.cache_key = None

    def _inspect(self, path, shifted=False):
        render_checkpoint()
        identity = _identity(path)
        key = (identity, shifted)
        if key in self._cache:
            return self._cache[key]
        # Reject large or ineligible inputs before asking ffprobe for packet JSON.
        metadata = probe_media(path)
        if 'mp4' not in metadata['format']['format_name'].split(','):
            raise ValueError('only MP4 AVC is supported')
        basic = _video(metadata)
        if not shifted:
            _basic(basic, self.fps)
        elif not 0 < int(basic['nb_frames']) <= _MAX_FRAMES:
            raise ValueError('concat validation is too large')
        meta = json.loads(_run([
            get_ffmpeg_binary('ffprobe'), '-v', 'error', '-select_streams', 'v:0',
            '-read_intervals', f'%+#{_MAX_FRAMES + 1}', '-show_streams', '-show_packets',
            '-show_entries', 'stream:packet=pts,dts,duration,pos,size,flags,data_hash',
            '-show_data_hash', 'sha256', '-of', 'json', path]))
        stream = _video(meta)
        if not shifted:
            _basic(stream, self.fps)
        signature = {field: stream.get(field) for field in _SIGNATURE_FIELDS}
        if not stream.get('extradata_hash', '').startswith('SHA256:'):
            raise ValueError('missing codec configuration hash')
        packets = meta['packets']
        if not packets or len(packets) != int(stream['nb_frames']):
            raise ValueError('packet count differs from frame count')
        tick = Fraction(1, self.fps) / Fraction(stream['time_base'])
        if tick.denominator != 1:
            raise ValueError('frame rate is not exactly representable')
        offset = int(packets[0]['pts']) if shifted else 0
        if offset < 0:
            raise ValueError('negative initial video timestamp')
        for index, packet in enumerate(packets):
            if index % 128 == 0:
                render_checkpoint()
            duration = int(packet['duration'])
            # MP4 concat may shift video by AAC priming and shorten only the
            # final sample by that offset. Preserve this existing mux timeline.
            final_mux_tail = (shifted and index == len(packets) - 1
                              and 0 < offset < tick and duration == tick - offset)
            if (int(packet['pts']) != offset + index * tick
                    or int(packet['dts']) != int(packet['pts'])
                    or (duration != tick and not final_mux_tail)
                    or not packet.get('data_hash', '').startswith('SHA256:')):
                raise ValueError('packets are not on a strict no-B CFR grid')
        if _identity(path) != identity:
            raise ValueError('input changed during packet probe')
        result = {'signature': signature, 'packets': packets, 'identity': identity,
                  'nal_size': int(stream['nal_length_size']), 'tick': tick}
        self._remember(key, result)
        return result

    def _remember(self, key, result):
        frames = len(result['packets'])
        if self._cached_frames + frames > 2 * _MAX_FRAMES:
            self._cache.clear()
            self._cached_frames = 0
        self._cache[key] = result
        self._cached_frames += frames

    def _forget_path(self, path):
        name = os.path.normcase(os.path.abspath(path))
        for key in list(self._cache):
            if key[0][0] == name:
                self._cached_frames -= len(self._cache.pop(key)['packets'])

    def _publish_copy(self, candidate, output, copied):
        # Only this owned rename can transfer validation to a new path. An
        # arbitrary external rename must still pass the normal inspection path.
        if _identity(candidate) != copied['identity']:
            raise ValueError('candidate changed after body-copy validation')
        self._forget_path(candidate)
        os.replace(candidate, output)
        self._forget_path(output)
        identity = _identity(output)
        if identity[1:] == copied['identity'][1:]:
            result = dict(copied, identity=identity)
            self._remember((identity, False), result)

    @staticmethod
    def _check_avcc(stream, packet, nal_size):
        if nal_size not in (1, 2, 4) or not 0 < int(packet['size']) <= 32 * 1024 * 1024:
            raise ValueError('unsupported AVC packet')
        stream.seek(int(packet['pos']))
        data = stream.read(int(packet['size']))
        if 'SHA256:' + hashlib.sha256(data).hexdigest() != packet['data_hash']:
            raise ValueError('packet bytes changed')
        cursor, idr, vcl = 0, False, False
        while cursor < len(data):
            if cursor + nal_size > len(data):
                raise ValueError('truncated AVC length')
            size = int.from_bytes(data[cursor:cursor + nal_size], 'big')
            cursor += nal_size
            if not size or cursor + size > len(data):
                raise ValueError('truncated AVC NAL')
            kind = data[cursor] & 31
            # In-band parameter-set changes cannot leak into the following transition.
            if kind not in (1, 5, 6, 9, 12):
                raise ValueError('in-band configuration or unsupported AVC NAL')
            vcl |= kind in (1, 5)
            idr |= kind == 5
            cursor += size
        if not vcl or ('K' in packet.get('flags', '')) != idr:
            raise ValueError('key packet is not an IDR access unit')
        return idr

    def try_copy(self, source, start, duration, output, audio_filter):
        if self.signature is None:
            return False
        candidate = output + '.' + uuid.uuid4().hex + '.copy.mp4'
        try:
            info = self._inspect(source)
            first, count = round(start * self.fps), round(duration * self.fps)
            packets = info['packets']
            end = first + count
            if (info['signature'] != self.signature or count <= 0 or first < 0
                    or end > len(packets) or abs(first / self.fps - start) > 1e-7
                    or abs(count / self.fps - duration) > 1e-7):
                return False
            if not info.get('avcc_checked'):
                # A parameter-set update before the cut could change decoding
                # despite matching container extradata. Reject it anywhere in the source.
                with open(source, 'rb') as stream:
                    for packet in packets:
                        render_checkpoint()
                        self._check_avcc(stream, packet, info['nal_size'])
                info['avcc_checked'] = True
            if ('K' not in packets[first].get('flags', '')
                    or (end < len(packets) and 'K' not in packets[end].get('flags', ''))):
                return False
            expected = [packet['data_hash'] for packet in packets[first:end]]
            _run([
                get_ffmpeg_binary('ffmpeg'), '-y', '-hide_banner', '-v', 'error',
                '-ss', f'{start:.6f}', '-i', source,
                '-filter_complex', audio_filter + '[a]', '-map', '0:v:0', '-map', '[a]',
                '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-ar', '48000',
                '-t', f'{duration:.6f}', candidate])
            copied = self._inspect(candidate)
            if (copied['signature'] != self.signature
                    or [packet['data_hash'] for packet in copied['packets']] != expected):
                raise ValueError('copied video differs from the requested packet window')
            audio = next(s for s in probe_media(candidate)['streams'] if s['codec_type'] == 'audio')
            if (audio['codec_name'] != 'aac' or int(audio['sample_rate']) != 48000
                    or int(audio['channels']) != 2 or audio['channel_layout'] != 'stereo'
                    or int(audio['start_pts']) != 0
                    or abs(Fraction(audio['duration_ts']) * Fraction(audio['time_base'])
                           - Fraction(count, self.fps)) > Fraction(1, 48000)):
                raise ValueError('copied body audio requires normalization')
            _run([get_ffmpeg_binary('ffmpeg'), '-hide_banner', '-v', 'error', '-xerror',
                  '-err_detect', 'explode', '-i', candidate, '-map', '0:v:0', '-map', '0:a:0',
                  '-f', 'null', '-'])
            if _identity(source) != info['identity']:
                raise ValueError('source changed during body copy')
            self._publish_copy(candidate, output, copied)
            print(f'[Island] 主体视频直拷并验证: {start:.3f}s + {duration:.3f}s')
            return True
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, StopIteration,
                ZeroDivisionError, subprocess.TimeoutExpired) as exc:
            _cancel_or_fallback(exc)
            print(f'[Island] 主体直拷未通过验证，回退重编码: {exc}')
            return False
        finally:
            self._forget_path(candidate)
            try:
                os.remove(candidate)
            except FileNotFoundError:
                pass
            except OSError as exc:
                print(f'[Island] 清理主体直拷临时文件失败: {exc}')

    def compatible(self, paths, output=None):
        """Verify every component, and the actual concat packet sequence if supplied."""
        try:
            expected = []
            for path in paths:
                render_checkpoint()
                info = self._inspect(path)
                if (info['signature'] != self.signature
                        or len(expected) + len(info['packets']) > _MAX_FRAMES):
                    return False
                expected.extend(packet['data_hash'] for packet in info['packets'])
            if output is not None:
                actual = self._inspect(output, shifted=True)
                if (actual['signature'] != self.signature
                        or [p['data_hash'] for p in actual['packets']] != expected):
                    return False
            return True
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, StopIteration,
                ZeroDivisionError, subprocess.TimeoutExpired) as exc:
            _cancel_or_fallback(exc)
            return False
