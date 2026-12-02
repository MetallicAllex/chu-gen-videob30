"""Copy/hash fusion retains independent destination and mutation verification."""
import builtins
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.Quadrants import IslandCache as C
from utils.Quadrants.SafeRender import RenderCancelled


class CopyDigestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / 'input.mp4'
        self.destination = self.root / 'result.mp4'
        self.source.write_bytes(b'input')
        self.builds = 0
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.object(C, '_validate_video'))
        self.patches.enter_context(patch(
            'utils.Quadrants.MediaProbe.probe_media',
            return_value={'format': {'duration': '1'}}))

    def build(self):
        self.builds += 1
        self.destination.write_bytes(b'output')

    def run_cache(self):
        cache = C.IslandCache(str(self.root), [str(self.source)], {'fps': 30})
        cache.materialize('body', [str(self.source)], [0, 1],
                          str(self.destination), self.build)
        return cache

    def assert_no_entry(self):
        self.assertFalse(list(self.root.glob('.island_cache/*')))

    def test_copy_digest_empty_and_multiple_chunks(self):
        for payload in (b'', b'a' * (4 * 1024 * 1024) + b'b'):
            self.source.write_bytes(payload)
            digest = C._copy_digest(str(self.source), str(self.destination))
            self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
            self.assertEqual(self.destination.read_bytes(), payload)

    def test_miss_removes_one_source_read_and_keeps_staged_read(self):
        reads = []
        real_open = builtins.open

        def counted_open(path, mode='r', *args, **kwargs):
            if mode == 'rb':
                reads.append(Path(path))
            return real_open(path, mode, *args, **kwargs)

        with patch('builtins.open', side_effect=counted_open):
            self.assertEqual(self.run_cache().misses, 1)
        # Initial output hash + fused post-validation hash/copy, formerly three.
        self.assertEqual(reads.count(self.destination), 2)
        staged_reads = [path for path in reads if path.name.endswith('.tmp.mp4')]
        self.assertEqual(len(staged_reads), 1)
        self.assertEqual(self.run_cache().hits, 1)
        self.assertEqual(self.builds, 1)

    def test_same_size_same_mtime_change_during_validation_rejected(self):
        def mutate(path):
            stamp = os.stat(path)
            Path(path).write_bytes(b'OUTPUT')
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        with patch.object(C, '_validate_video', side_effect=mutate):
            with self.assertRaisesRegex(RuntimeError, '验证期间变化'):
                self.run_cache()
        self.assert_no_entry()

    def test_copy_checks_ctime_even_when_size_and_mtime_match(self):
        self.destination.write_bytes(b'output')
        before = SimpleNamespace(st_ino=1, st_size=6, st_mtime_ns=2, st_ctime_ns=3)
        after = SimpleNamespace(st_ino=1, st_size=6, st_mtime_ns=2, st_ctime_ns=4)
        with patch.object(C.os, 'stat', side_effect=[before, after]):
            with self.assertRaisesRegex(RuntimeError, '计算成片指纹时文件变化'):
                C._copy_digest(str(self.destination), str(self.root / 'copy'))

    def test_staged_write_corruption_is_not_certified(self):
        real_copy = C._copy_digest

        def corrupt_copy(source, destination):
            digest = real_copy(source, destination)
            stamp = os.stat(destination)
            Path(destination).write_bytes(b'OUTPUT')
            os.utime(destination, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            return digest

        with patch.object(C, '_copy_digest', side_effect=corrupt_copy):
            with self.assertRaisesRegex(RuntimeError, '副本校验失败'):
                self.run_cache()
        self.assert_no_entry()

    def test_hit_still_hashes_actual_destination(self):
        self.run_cache()
        real_copy = C._copy

        def corrupt_copy(source, destination):
            real_copy(source, destination)
            stamp = os.stat(destination)
            Path(destination).write_bytes(b'OUTPUT')
            os.utime(destination, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        with patch.object(C, '_copy', side_effect=corrupt_copy):
            self.assertEqual(self.run_cache().misses, 1)
        self.assertEqual(self.destination.read_bytes(), b'output')
        self.assertEqual(self.builds, 2)

    def test_unavailable_cache_still_verifies_valid_output(self):
        with patch.object(C.os, 'makedirs', side_effect=PermissionError('locked')):
            self.assertEqual(self.run_cache().misses, 1)
        self.assertEqual(self.destination.read_bytes(), b'output')
        self.assert_no_entry()

    def test_unavailable_cache_does_not_skip_output_verification(self):
        def mutate_then_fail(*args, **kwargs):
            stamp = self.destination.stat()
            self.destination.write_bytes(b'OUTPUT')
            os.utime(self.destination, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            raise PermissionError('locked')

        with patch.object(C.os, 'makedirs', side_effect=mutate_then_fail):
            with self.assertRaisesRegex(RuntimeError, '验证期间变化'):
                self.run_cache()
        self.assert_no_entry()

    def test_unavailable_cache_does_not_skip_input_verification(self):
        def mutate_then_fail(*args, **kwargs):
            stamp = self.source.stat()
            self.source.write_bytes(b'INPUT')
            os.utime(self.source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            raise PermissionError('locked')

        with patch.object(C.os, 'makedirs', side_effect=mutate_then_fail):
            with self.assertRaisesRegex(RuntimeError, '缓存输入在拼接期间变化'):
                self.run_cache()
        self.assert_no_entry()

    def test_copy_cancellation_cleans_staging_and_propagates(self):
        real_copy = C._copy_digest

        def cancelled_copy(source, destination):
            with patch.object(C, 'render_checkpoint', side_effect=RenderCancelled('cancel')):
                return real_copy(source, destination)

        with patch.object(C, '_copy_digest', side_effect=cancelled_copy):
            with self.assertRaises(RenderCancelled):
                self.run_cache()
        self.assert_no_entry()


if __name__ == '__main__':
    unittest.main()
