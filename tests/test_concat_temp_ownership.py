"""Concat workspace ownership and assembly lifetime; no media encodes required."""
import concurrent.futures
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import SegmentUtils as SU
from utils.Quadrants import IslandConcat as IC, SafeRender as SR, FinalCache as FC


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.addCleanup(self.box.cleanup)
        self.root = Path(self.box.name)
        self.temp = self.root / 'temporary'
        self.temp.mkdir()
        self.clips = self.root / 'clips'
        self.clips.mkdir()
        (self.clips / '0_clip.mp4').write_bytes(b'clip')
        self.sentinel = self.temp / 'unrelated'
        self.sentinel.write_bytes(b'keep')
        for target, name, value in ((IC, 'TEMP_ROOT', str(self.temp)),
                                    (SR, 'TEMP_GENERATED_DIR', str(self.temp)),
                                    (IC, 'check_ffmpeg_version', None),
                                    (SU, 'concat_clip_list', ['0_clip.mp4']),
                                    (IC, '_get_video_duration', 1.0)):
            mock = patch.object(target, name, value) if name in ('TEMP_ROOT', 'TEMP_GENERATED_DIR') else patch.object(target, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    @staticmethod
    def fake_process(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b'video')
        return 0, '', ''

    def test_defaults_and_delegation_retain_distinct_outputs(self):
        with patch.object(IC, 'run_owned_complete', side_effect=self.fake_process):
            results = [IC.combine_full_video_direct(str(self.clips), work_dir=None),
                       IC.combine_full_video_xfade_islands(str(self.clips), trans_time=0),
                       IC.combine_full_video_direct(str(self.clips), auto_add_transition=True)]
        self.assertEqual(len(set(results)), 3)
        for result in results:
            self.assertEqual(Path(result).read_bytes(), b'video')
            self.assertEqual(list(Path(result).parent.iterdir()), [Path(result)])
        self.assertEqual(self.sentinel.read_bytes(), b'keep')
        self.assertFalse((self.temp / 'final_output.mp4').exists())

    def test_xfade_defaults_isolate_scratch_and_returned_video(self):
        class Cache:
            hits = 0
            misses = 3
            def __init__(self, *args, **kwargs):
                pass
            def materialize(self, kind, sources, window, destination, build):
                Path(destination).write_bytes(b'segment')
            def unchanged(self):
                pass
        def concat(segments, listing, destination, *args, **kwargs):
            Path(listing).write_text('list')
            Path(destination).write_bytes(b'xfade')
        with patch.object(SU, 'concat_clip_list', return_value=['0_clip.mp4', '1_clip.mp4']), patch('utils.Quadrants.IslandCache.IslandCache', Cache), patch.object(IC, '_concat_island_segments', side_effect=concat), patch.object(IC, '_get_video_duration', side_effect=lambda path: 3.0 if Path(path).name == 'final_output.mp4' else 1.0):
            first = Path(IC.combine_full_video_xfade_islands(str(self.clips), trans_time=.2))
            second = Path(IC.combine_full_video_xfade_islands(str(self.clips), trans_time=.2))
        self.assertNotEqual(first.parent, second.parent)
        for result in (first, second):
            self.assertEqual(result.read_bytes(), b'xfade')
            self.assertEqual(list(result.parent.iterdir()), [result])
        self.assertTrue(self.sentinel.exists())

    def test_default_xfade_failure_removes_only_its_root(self):
        before = set(self.temp.iterdir())
        with patch.object(SU, 'concat_clip_list', return_value=['0_clip.mp4', '1_clip.mp4']), patch.object(IC, '_get_video_duration', side_effect=SR.RenderCancelled('xfade cancelled')):
            with self.assertRaisesRegex(SR.RenderCancelled, 'xfade cancelled'):
                IC.combine_full_video_xfade_islands(str(self.clips), work_dir=None)
        self.assertEqual(set(self.temp.iterdir()), before)
        self.assertEqual(self.sentinel.read_bytes(), b'keep')

    def test_concurrent_direct_failure_cannot_delete_other_call(self):
        barrier = threading.Barrier(2)
        roots = []
        def process(cmd, **kwargs):
            if cmd[-1].endswith('.ts'):
                roots.append(Path(cmd[-1]).parent.parent)
                barrier.wait(timeout=5)
                if threading.current_thread().name.endswith('_0'):
                    raise SR.RenderCancelled('cancel one')
            return self.fake_process(cmd, **kwargs)
        def run():
            try:
                return IC.combine_full_video_direct(str(self.clips))
            except SR.RenderCancelled:
                return None
        with patch.object(IC, 'run_owned_complete', side_effect=process), concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(len(set(roots)), 2)
        self.assertEqual(sum(result is None for result in results), 1)
        survivor = Path(next(result for result in results if result))
        self.assertEqual(survivor.read_bytes(), b'video')
        self.assertEqual(sum(root.exists() for root in roots), 1)
        self.assertTrue(self.sentinel.exists())

    def assemble(self):
        return SR._assemble_final(str(self.clips), 'test', {}, 'libx264', '500k', 30, False)

    def test_source_lives_through_normalization_then_owner_cleans(self):
        for normalized in (True, False):
            seen = []
            def concat(folder, **kwargs):
                self.assertNotIn('work_dir', settings_seen)
                path = Path(kwargs['work_dir']) / 'final_output.mp4'
                path.write_bytes(b'video')
                seen.append(path)
                return str(path)
            def normalize(source, destination):
                self.assertEqual(Path(source).read_bytes(), b'video')
                Path(destination).write_bytes(b'final')
                return normalized
            def cached(folder, final, settings, build, norm, force):
                settings_seen.update(settings)
                intermediate = build()
                self.assertTrue(Path(intermediate).exists())
                norm(intermediate, final)
                return final, False
            settings_seen = {}
            with patch.object(IC, 'combine_full_video_xfade_islands', side_effect=concat), patch.object(SR, '_normalize_video_audio', side_effect=normalize), patch.object(FC, 'assemble_cached', side_effect=cached):
                final = self.assemble()
            self.assertEqual(Path(final).read_bytes(), b'final')
            self.assertFalse(seen[0].parent.exists())
            self.assertTrue(self.sentinel.exists())

    def test_cancel_after_build_or_during_normalize_cleans_owned_root(self):
        for during_normalize in (False, True):
            seen = []
            def concat(folder, **kwargs):
                path = Path(kwargs['work_dir']) / 'final_output.mp4'
                path.write_bytes(b'video')
                seen.append(path)
                return str(path)
            def cancel(*args):
                raise SR.RenderCancelled('cancelled')
            def cached(folder, final, settings, build, normalize, force):
                source = build()
                if during_normalize:
                    normalize(source, final)
                cancel()
            with patch.object(IC, 'combine_full_video_xfade_islands', side_effect=concat), patch.object(SR, '_normalize_video_audio', side_effect=cancel), patch.object(FC, 'assemble_cached', side_effect=cached):
                with self.assertRaises(SR.RenderCancelled):
                    self.assemble()
            self.assertFalse(seen[0].parent.exists())
            self.assertTrue(self.sentinel.exists())

    def test_build_failure_cleans_and_cache_hit_allocates_nothing(self):
        seen = []
        def broken(folder, **kwargs):
            seen.append(Path(kwargs['work_dir']))
            raise RuntimeError('build failed')
        def cached(folder, final, settings, build, normalize, force):
            build()
        with patch.object(IC, 'combine_full_video_xfade_islands', side_effect=broken), patch.object(FC, 'assemble_cached', side_effect=cached):
            with self.assertRaisesRegex(RuntimeError, 'build failed'):
                self.assemble()
        self.assertFalse(seen[0].exists())
        with patch.object(FC, 'assemble_cached', return_value=('cached.mp4', True)), patch.object(SR.tempfile, 'mkdtemp', side_effect=AssertionError('allocated on hit')):
            self.assertEqual(self.assemble(), 'cached.mp4')

    def test_cleanup_failure_logs_owned_path_without_masking_cancel(self):
        seen = []
        def cached(folder, final, settings, build, normalize, force):
            build()
            raise SR.RenderCancelled('original cancel')
        def concat(folder, **kwargs):
            seen.append(kwargs['work_dir'])
            return os.path.join(kwargs['work_dir'], 'final_output.mp4')
        with patch.object(FC, 'assemble_cached', side_effect=cached), patch.object(IC, 'combine_full_video_xfade_islands', side_effect=concat), patch.object(SR.shutil, 'rmtree', side_effect=PermissionError('locked')), patch('builtins.print') as log:
            with self.assertRaisesRegex(SR.RenderCancelled, 'original cancel'):
                self.assemble()
        self.assertTrue(any(seen[0] in call.args[0] and 'PermissionError' in call.args[0] for call in log.call_args_list))


if __name__ == '__main__':
    unittest.main()
