"""Deterministic bounded island-cache lifecycle tests."""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.Quadrants import IslandCache as C


def _entry(root, key, payload, access):
    cache = Path(root, '.island_cache')
    cache.mkdir(exist_ok=True)
    media = cache / f'{key}.mp4'
    receipt = cache / f'{key}.mp4.json'
    media.write_bytes(payload)
    receipt.write_text('{"key": "' + key + '", "sha256": "' + ('0' * 64) + '"}')
    os.utime(media, (access, access))
    os.utime(receipt, (access, access))
    return media, receipt


with tempfile.TemporaryDirectory() as folder:
    old_key = 'a' * 64
    current_key = 'b' * 64
    old_media, old_receipt = _entry(folder, old_key, b'old', 1)
    current_media, current_receipt = _entry(folder, current_key, b'current', 2)
    # Receipts identify cache ownership; no full media digest is needed during GC.
    with patch.dict(os.environ, {C.ISLAND_CACHE_MAX_BYTES_ENV: '10'}, clear=False), \
         patch.object(C, '_digest', side_effect=AssertionError('GC must not hash media')):
        C._gc_cache(str(Path(folder, '.island_cache')), current_key)
    assert not old_media.exists() and not old_receipt.exists()
    assert current_media.exists() and current_receipt.exists()

with tempfile.TemporaryDirectory() as folder:
    cache = Path(folder, '.island_cache')
    cache.mkdir()
    key = 'c' * 64
    media = cache / f'{key}.mp4'
    receipt = cache / f'{key}.mp4.json'
    media.write_bytes(b'owned')
    receipt.write_text('{"key": "' + key + '", "sha256": "' + ('1' * 64) + '"}')
    outside = Path(folder, 'outside.mp4')
    outside.write_bytes(b'outside')
    link = cache / ('d' * 64 + '.mp4')
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        link = None
    with patch.dict(os.environ, {C.ISLAND_CACHE_MAX_BYTES_ENV: '0'}, clear=False):
        C._gc_cache(str(cache), key)
    assert media.exists() and receipt.exists()
    if link is not None:
        assert link.is_symlink() and outside.exists()

with tempfile.TemporaryDirectory() as folder:
    real_cache = Path(folder, 'real_cache')
    real_cache.mkdir()
    linked_cache = Path(folder, '.island_cache')
    try:
        linked_cache.symlink_to(real_cache, target_is_directory=True)
    except (OSError, NotImplementedError):
        linked_cache = None
    if linked_cache is not None:
        key = 'e' * 64
        _entry(folder, key, b'linked', 1)
        with patch.dict(os.environ, {C.ISLAND_CACHE_MAX_BYTES_ENV: '0'}, clear=False):
            C._gc_cache(str(linked_cache), None)
        assert (real_cache / f'{key}.mp4').exists()

# Hits verify the bytes actually copied, without a second full read of cache media.
with tempfile.TemporaryDirectory() as folder:
    source = Path(folder, 'input.mp4')
    destination = Path(folder, 'result.mp4')
    source.write_bytes(b'input')
    builds = []
    def build():
        builds.append(1)
        destination.write_bytes(b'output')
    def run():
        cache = C.IslandCache(folder, [str(source)], {'fps': 30})
        cache.materialize('body', [str(source)], [0, 1], str(destination), build)
        return cache
    with patch.object(C, '_validate_video'), patch(
            'utils.Quadrants.MediaProbe.probe_media', return_value={'format': {'duration': '1'}}):
        assert run().misses == 1
        original_digest = C._digest
        reads = []
        def digest(path):
            reads.append(Path(path))
            return original_digest(path)
        with patch.object(C, '_digest', side_effect=digest):
            assert run().hits == 1
        assert destination in reads
        assert not any(path.parent.name == '.island_cache' for path in reads)
        original_copy = C._copy
        def corrupt_copy(src, dst):
            original_copy(src, dst)
            if Path(src).parent.name == '.island_cache':
                # Same byte count, genuine content corruption after the copy.
                Path(dst).write_bytes(b'OUTPUT')
        with patch.object(C, '_copy', side_effect=corrupt_copy):
            assert run().misses == 1
        assert destination.read_bytes() == b'output' and len(builds) == 2

# Budget includes receipts and protected bytes; explicit mtime controls LRU.
with tempfile.TemporaryDirectory() as folder:
    old = _entry(folder, 'a' * 64, b'a' * 10, 1)
    recent = _entry(folder, 'b' * 64, b'b' * 10, 2)
    protected = _entry(folder, 'c' * 64, b'c' * 10, 3)
    size = sum(path.stat().st_size for path in recent + protected)
    with patch.dict(os.environ, {C.ISLAND_CACHE_MAX_BYTES_ENV: str(size)}):
        C._gc_cache(str(Path(folder, '.island_cache')), 'c' * 64)
    assert not old[0].exists() and all(path.exists() for path in recent + protected)
    # Invalid settings preserve the documented default; negatives request zero.
    with patch.dict(os.environ, {C.ISLAND_CACHE_MAX_BYTES_ENV: 'invalid'}):
        assert C._cache_limit() == C.ISLAND_CACHE_MAX_BYTES
    with patch.dict(os.environ, {C.ISLAND_CACHE_MAX_BYTES_ENV: '-1'}):
        assert C._cache_limit() == 0

# Cancellation and Windows root reparse rejection do not swallow job control.
with tempfile.TemporaryDirectory() as folder:
    key = 'f' * 64
    media, receipt = _entry(folder, key, b'payload', 1)
    from types import SimpleNamespace
    from utils.Quadrants.SafeRender import RenderCancelled
    root_stat = SimpleNamespace(st_mode=0o040755, st_file_attributes=0x400)
    with patch.object(C.os, 'stat', return_value=root_stat), patch.object(
            C.os, 'scandir', side_effect=AssertionError('must not traverse reparse root')):
        C._gc_cache(str(Path(folder, '.island_cache')))
    with patch.object(C, 'render_checkpoint', side_effect=RenderCancelled('gc cancel')):
        try:
            C._gc_cache(str(Path(folder, '.island_cache')))
            raise AssertionError('GC swallowed cancellation')
        except RenderCancelled:
            pass
    assert media.exists() and receipt.exists()

print('ISLAND_CACHE_GC PASS')
