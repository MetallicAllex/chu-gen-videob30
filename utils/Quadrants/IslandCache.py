"""Verified persistent island encodes, independent of the pixel backend."""
import hashlib
import json
import math
import os
import stat
import time
import uuid

from .FinalCache import _digest, _validate_video
from .RenderIO import render_checkpoint

ISLAND_PIPELINE_VERSION = 2
# Persistent verified encodes are bounded to 10 GiB by default.
ISLAND_CACHE_MAX_BYTES = 10 * 1024 * 1024 * 1024
ISLAND_CACHE_MAX_BYTES_ENV = 'ISLAND_CACHE_MAX_BYTES'


def _cache_limit():
    try:
        return max(0, int(os.environ.get(ISLAND_CACHE_MAX_BYTES_ENV, ISLAND_CACHE_MAX_BYTES)))
    except (TypeError, ValueError):
        return ISLAND_CACHE_MAX_BYTES


def _gc_cache(folder, protected_key=None):
    """Best-effort LRU cleanup of complete, cache-owned sha256 entries."""
    limit = _cache_limit()
    try:
        root_stat = os.stat(folder, follow_symlinks=False)
        if not stat.S_ISDIR(root_stat.st_mode) or getattr(root_stat, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            return
        entries = os.scandir(folder)
    except OSError:
        return
    with entries:
        candidates = []
        for entry in entries:
            render_checkpoint()
            name = entry.name
            if len(name) != 68 or not name.endswith('.mp4'):
                continue
            key = name[:-4]
            if any(ch not in '0123456789abcdef' for ch in key):
                continue
            media = os.path.join(folder, name)
            receipt = media + '.json'
            try:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                media_stat = entry.stat(follow_symlinks=False)
                receipt_stat = os.stat(receipt, follow_symlinks=False)
                if (getattr(media_stat, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400) or
                        getattr(receipt_stat, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
                    continue
                if not stat.S_ISREG(receipt_stat.st_mode):
                    continue
                with open(receipt, encoding='utf-8') as stream:
                    record = json.load(stream)
                if record.get('key') != key or not isinstance(record.get('sha256'), str) or len(record['sha256']) != 64:
                    continue
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            candidates.append((max(media_stat.st_mtime, receipt_stat.st_mtime), key,
                               media, receipt, media_stat.st_size + receipt_stat.st_size))
    total = sum(item[4] for item in candidates)
    for _, key, media, receipt, size in sorted(candidates):
        render_checkpoint()
        if key == protected_key:
            continue
        if total <= limit:
            break
        try:
            os.remove(media)
            os.remove(receipt)
            total -= size
        except OSError as exc:
            print(f'[IslandCache] 缓存清理失败：{exc}')


def _copy(source, destination):
    with open(source, 'rb') as src, open(destination, 'wb') as dst:
        while chunk := src.read(4 * 1024 * 1024):
            render_checkpoint()
            dst.write(chunk)
    render_checkpoint()


def _copy_digest(source, destination):
    before = os.stat(source)
    digest = hashlib.sha256()
    with open(source, 'rb') as src, open(destination, 'wb') as dst:
        while chunk := src.read(4 * 1024 * 1024):
            render_checkpoint()
            dst.write(chunk)
            digest.update(chunk)
    after = os.stat(source)
    if ((before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        raise RuntimeError(f'计算成片指纹时文件变化：{source}')
    render_checkpoint()
    # This certifies the bytes read, not the bytes persisted by the destination.
    return digest.hexdigest()


class IslandCache:
    def __init__(self, folder, inputs, settings, force=False):
        self.folder = os.path.join(folder, '.island_cache')
        self.inputs = {path: _digest(path) for path in inputs}
        self.settings = settings
        self.force = force
        self.hits = 0
        self.misses = 0

    def unchanged(self, paths=None):
        for path in self.inputs if paths is None else paths:
            if _digest(path) != self.inputs[path]:
                raise RuntimeError(f'island 缓存输入在拼接期间变化：{path}')

    def materialize(self, kind, paths, window, destination, build):
        render_checkpoint()
        self.unchanged(paths)
        payload = {'version': ISLAND_PIPELINE_VERSION, 'kind': kind,
                   'inputs': [self.inputs[path] for path in paths],
                   'window': window, 'settings': self.settings}
        key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        media = os.path.join(self.folder, key + '.mp4')
        receipt = media + '.json'
        if not self.force:
            try:
                with open(receipt, encoding='utf-8') as stream:
                    record = json.load(stream)
                if record.get('key') == key and isinstance(record.get('sha256'), str) and len(record['sha256']) == 64:
                    _copy(media, destination)
                    if _digest(destination) == record['sha256']:
                        try:
                            now = time.time()
                            os.utime(media, (now, now))
                            os.utime(receipt, (now, now))
                        except OSError:
                            pass
                        self.unchanged(paths)
                        render_checkpoint()
                        _gc_cache(self.folder, key)
                        self.hits += 1
                        return
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        self.misses += 1
        build()
        render_checkpoint()
        before = _digest(destination)
        _validate_video(destination)
        from .MediaProbe import probe_media, media_duration
        actual = media_duration(probe_media(destination))
        expected = float(window[1])
        tolerance = max(0.1, 2 / max(float(self.settings['fps']), 1))
        if not math.isfinite(actual) or abs(actual - expected) > tolerance:
            raise RuntimeError(f'island 片段时长异常：{actual} / {expected}')
        token = uuid.uuid4().hex
        staged = os.path.join(self.folder, token + '.tmp.mp4')
        staged_receipt = staged + '.json'
        media_published = False
        receipt_published = False
        try:
            os.makedirs(self.folder, exist_ok=True)
            # Fuse the post-validation source scan with copying; the staged file
            # still needs an independent read to detect write corruption.
            if _copy_digest(destination, staged) != before:
                raise RuntimeError('island 片段在验证期间变化')
            self.unchanged(paths)
            if _digest(staged) != before:
                raise RuntimeError('island 缓存副本校验失败')
            with open(staged_receipt, 'w', encoding='utf-8') as stream:
                json.dump({'key': key, 'sha256': before}, stream)
            render_checkpoint()
            os.replace(staged, media)
            media_published = True
            render_checkpoint()
            os.replace(staged_receipt, receipt)
            receipt_published = True
            # A complete validated island remains reusable if a later stage cancels.
            render_checkpoint()
            _gc_cache(self.folder, key)
        except OSError as exc:
            # Cache I/O is optional, but output/input verification is not.
            if _digest(destination) != before:
                raise RuntimeError('island 片段在验证期间变化')
            self.unchanged(paths)
            print(f'[IslandCache] 片段已完成，但缓存写入失败：{exc}')
        finally:
            for path in (staged, staged_receipt):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    print(f'[IslandCache] 清理缓存临时文件失败：{exc}')
            if media_published and not receipt_published:
                try:
                    os.remove(media)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    print(f'[IslandCache] 清理未配对缓存媒体失败：{exc}')
