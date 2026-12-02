"""Offline regressions for render cache identity and Writer failure cleanup.

Run: runtime\\python.exe tests\\test_render_audit_regressions.py
No UI, GPU, downloads, real saves, or installed pytest are required.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from utils import SegmentUtils as SU
from utils.Quadrants import RenderIO as RIO


def probe_result(duration, returncode=0):
    return types.SimpleNamespace(stdout=str(duration), returncode=returncode)


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="render-audit-")).resolve()
        self.addCleanup(self._remove_sandbox)

    def path(self, name):
        target = self.root / name
        self.assertEqual(os.path.commonpath((str(self.root), str(target.resolve()))),
                         str(self.root))
        return target

    def _remove_sandbox(self):
        # Verify the absolute target before every recursive test cleanup.
        temp_root = Path(tempfile.gettempdir()).resolve()
        self.assertTrue(self.root.is_absolute())
        self.assertEqual(self.root.parent, temp_root)
        self.assertTrue(self.root.name.startswith("render-audit-"))
        shutil.rmtree(self.root)


class BackgroundDurationTests(SandboxTest):
    def setUp(self):
        super().setUp()
        cache_patch = patch.dict(SU._bg_duration_cache, {}, clear=True)
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        self.background = self.path("background.mp4")
        self.background.write_bytes(b"old-video")

    def test_unchanged_file_uses_cache(self):
        with patch.object(SU.subprocess, "run", return_value=probe_result(60)) as run:
            self.assertEqual(SU.get_bg_duration(str(self.background)), 60)
            self.assertEqual(SU.get_bg_duration(str(self.background)), 60)
        self.assertEqual(run.call_count, 1)

    def test_replacement_same_size_and_mtime_invalidates_identity(self):
        with patch.object(SU.subprocess, "run", side_effect=[probe_result(60), probe_result(5)]) as run:
            self.assertEqual(SU.get_bg_duration(str(self.background)), 60)
            before = self.background.stat()
            replacement = self.path("replacement.mp4")
            replacement.write_bytes(b"new-video")
            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
            # Both absolute paths above are verified children of this test's sandbox.
            os.replace(replacement, self.background)
            self.assertEqual(SU.get_bg_duration(str(self.background)), 5)
            self.assertEqual(SU.get_bg_duration(str(self.background)), 5)
        self.assertEqual(run.call_count, 2)

    def test_failure_is_retried_instead_of_cached(self):
        failures = [subprocess.TimeoutExpired("ffprobe", 30), probe_result(60, 1),
                    probe_result("not-a-number"), probe_result(0),
                    probe_result(-1), probe_result("nan"), probe_result("inf")]
        for failure in failures:
            with self.subTest(failure=str(failure)):
                SU._bg_duration_cache.clear()
                with patch.object(SU.subprocess, "run", side_effect=[failure, probe_result(5)]) as run:
                    self.assertEqual(SU.get_bg_duration(str(self.background)), 0)
                    self.assertFalse(SU._bg_duration_cache)
                    self.assertEqual(SU.get_bg_duration(str(self.background)), 5)
                self.assertEqual(run.call_count, 2)

    def test_change_during_probe_does_not_store_stale_duration(self):
        before = SU._file_stamp(str(self.background))

        def replace_while_probing(*args, **kwargs):
            self.background.write_bytes(b"changed-during-probe")
            return probe_result(60)

        with patch.object(SU.subprocess, "run", side_effect=replace_while_probing):
            self.assertEqual(SU.get_bg_duration(str(self.background)), 60)
        self.assertNotIn(before, SU._bg_duration_cache)
        with patch.object(SU.subprocess, "run", return_value=probe_result(5)) as run:
            self.assertEqual(SU.get_bg_duration(str(self.background)), 5)
            self.assertEqual(SU.get_bg_duration(str(self.background)), 5)
        self.assertEqual(run.call_count, 1)

    def test_missing_file_does_not_create_shared_failure_entry(self):
        missing = self.path("not-created-yet.mp4")
        with patch.object(SU.subprocess, "run", side_effect=[probe_result(0, 1), probe_result(5)]):
            self.assertEqual(SU.get_bg_duration(str(missing)), 0)
            self.assertFalse(SU._bg_duration_cache)
            missing.write_bytes(b"created")
            self.assertEqual(SU.get_bg_duration(str(missing)), 5)


class LegacyFreshnessTests(SandboxTest):
    def setUp(self):
        super().setUp()
        self.output = self.path("0_clip.mp4")
        self.output.write_bytes(b"valid-existing-artifact")
        self.name = self.output.name

    def fresh(self, recorded=None, expected="new", manifest=True):
        return SU.clip_is_fresh(
            str(self.output), force_render=False, global_sig="global",
            manifest={"global": "global", "clips": {self.name: recorded}} if manifest else None,
            clip_sigs={self.name: expected} if expected is not None else {})

    def test_legacy_and_missing_manifest_are_not_reused(self):
        self.assertFalse(self.fresh(manifest=False))
        self.assertFalse(self.fresh(recorded=SU.LEGACY_SIGNATURE))
        self.assertFalse(self.fresh(recorded=None))

    def test_real_signature_after_rerender_tracks_next_edit(self):
        self.assertFalse(self.fresh(recorded=SU.LEGACY_SIGNATURE, expected="first"))
        self.assertTrue(self.fresh(recorded="first", expected="first"))
        self.assertFalse(self.fresh(recorded="first", expected="changed"))
        self.assertFalse(self.fresh(recorded="first", expected=None))

    def test_explicit_unsigned_api_keeps_original_behavior(self):
        self.assertTrue(SU.clip_is_fresh(str(self.output), force_render=False,
                                        global_sig=None, manifest=None, clip_sigs=None))
        self.assertFalse(SU.clip_is_fresh(str(self.output), force_render=True,
                                         global_sig=None, manifest=None, clip_sigs=None))
        self.assertFalse(SU.clip_is_fresh(
            str(self.output), force_render=False, global_sig="global",
            manifest={"global": "global", "clips": {self.name: SU.LEGACY_SIGNATURE}},
            clip_sigs=None))


class FakeStdin:
    def __init__(self, fail=False):
        self.closed = False
        self.fail = fail

    def close(self):
        self.closed = True
        if self.fail:
            self.fail = False
            raise BrokenPipeError("simulated stdin failure")


class FakeProcess:
    def __init__(self, returncode=0, stdin_failure=False, wait_failure=False):
        self.returncode = returncode
        self.stdin = FakeStdin(stdin_failure)
        self.wait_failure = wait_failure
        self.waits = 0
        self.terminated = False
        self.drain_joins = 0
        self._stderr_drain_thread = types.SimpleNamespace(join=self._join)

    def _join(self, timeout=None):
        self.drain_joins += 1

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.waits += 1
        if self.wait_failure:
            self.wait_failure = False
            raise OSError("simulated wait failure")
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.returncode = -9


class WriterCleanupTests(SandboxTest):
    def writer(self, process=None, start=None):
        process = process or FakeProcess()
        start = start or (lambda *args, **kwargs: (process, ["simulated encoder error"]))
        with patch.object(RIO, "check_ffmpeg_version"), \
                patch.object(RIO, "get_ffmpeg_encoder_args", return_value=[]), \
                patch.object(RIO, "get_ffmpeg_binary", return_value="ffmpeg"), \
                patch.object(RIO, "_start_ffmpeg", side_effect=start):
            writer = RIO.FFmpegWriter(str(self.path("0_clip.mp4")), 16, 16, codec="libx264")
        self.addCleanup(writer.discard)
        self.assertTrue(Path(writer._tmp_output_path).name.startswith(".quad-"))
        self.assertTrue(writer._tmp_output_path.endswith(".tmp"))
        self.assertEqual(Path(writer._tmp_output_path).resolve().parent, self.root)
        return writer

    def assert_released(self, writer):
        self.assertTrue(writer.finalized)
        self.assertTrue(writer._discarded)
        self.assertFalse(os.path.exists(writer._tmp_output_path))
        with writer._active_outputs_lock:
            self.assertNotIn(os.path.normcase(os.path.abspath(writer._tmp_output_path)),
                             writer._active_outputs)
        self.assertTrue(writer.process.stdin.closed)
        self.assertGreater(writer.process.waits, 0)
        self.assertGreater(writer.process.drain_joins, 0)

    def test_failed_encode_removes_own_partial_and_keeps_old_output(self):
        writer = self.writer(FakeProcess(returncode=1))
        Path(writer._tmp_output_path).write_bytes(b"partial")
        self.path("0_clip.mp4").write_bytes(b"previous-good-output")
        with self.assertRaisesRegex(RuntimeError, "返回码 1.*simulated encoder error"):
            writer.close()
        self.assert_released(writer)
        self.assertEqual(self.path("0_clip.mp4").read_bytes(), b"previous-good-output")
        with self.assertRaisesRegex(RuntimeError, "已丢弃"):
            writer.close()

    def test_replace_failure_removes_temp_but_preserves_final(self):
        writer = self.writer()
        Path(writer._tmp_output_path).write_bytes(b"new-output")
        self.path("0_clip.mp4").write_bytes(b"old-output")
        with patch.object(RIO, "retry_on_lock", side_effect=lambda action, **kwargs: action()), \
                patch.object(RIO.os, "replace", side_effect=PermissionError("target locked")):
            with self.assertRaisesRegex(PermissionError, "target locked"):
                writer.close()
        self.assert_released(writer)
        self.assertEqual(self.path("0_clip.mp4").read_bytes(), b"old-output")

    def test_empty_output_never_replaces_valid_final(self):
        writer = self.writer()
        self.path("0_clip.mp4").write_bytes(b"old-output")
        with self.assertRaisesRegex(RuntimeError, "0 字节"):
            writer.close()
        self.assert_released(writer)
        self.assertEqual(self.path("0_clip.mp4").read_bytes(), b"old-output")

    def test_stdin_or_wait_failure_still_discards_owned_temp(self):
        for kwargs in ({"stdin_failure": True, "returncode": None},
                       {"wait_failure": True, "returncode": None}):
            with self.subTest(kwargs=kwargs):
                writer = self.writer(FakeProcess(**kwargs))
                Path(writer._tmp_output_path).write_bytes(b"partial")
                with self.assertRaises(OSError):
                    writer.close()
                self.assert_released(writer)
                self.assertTrue(writer.process.terminated)
                self.assertFalse(self.path("0_clip.mp4").exists())

    def test_successful_close_then_discard_keeps_complete_output(self):
        writer = self.writer()
        Path(writer._tmp_output_path).write_bytes(b"complete")
        writer.close()
        writer.discard()
        self.assertEqual(self.path("0_clip.mp4").read_bytes(), b"complete")
        self.assertFalse(writer._discarded)
        self.assertFalse(os.path.exists(writer._tmp_output_path))

    def test_start_failure_leaves_no_temp_or_active_registration(self):
        with patch.object(RIO, "check_ffmpeg_version"), \
                patch.object(RIO, "get_ffmpeg_encoder_args", return_value=[]), \
                patch.object(RIO, "get_ffmpeg_binary", return_value="ffmpeg"), \
                patch.object(RIO, "_start_ffmpeg", side_effect=OSError("cannot start encoder")):
            with self.assertRaisesRegex(OSError, "cannot start encoder"):
                RIO.FFmpegWriter(str(self.path("0_clip.mp4")), 16, 16, codec="libx264")
        self.assertFalse(list(self.root.glob(".quad-*.tmp")))
        with RIO.FFmpegWriter._active_outputs_lock:
            self.assertFalse(any(Path(path).parent == self.root
                                 for path in RIO.FFmpegWriter._active_outputs))

    def test_stale_cleanup_keeps_new_files_and_active_long_writer(self):
        writer = self.writer(FakeProcess(returncode=None))
        old_time = time.time() - 1900
        stale = [self.path(".quad-orphan.tmp"), self.path("old.quadtmp")]
        keep = [self.path(".quad-other-task.tmp"), self.path("unrelated.tmp"),
                self.path("2_done.mp4"), Path(writer._tmp_output_path)]
        for path in stale + keep:
            path.write_bytes(b"data")
            if path.name != ".quad-other-task.tmp":
                os.utime(path, (old_time, old_time))
        RIO.FFmpegWriter.cleanup_stale_outputs(str(self.root))
        self.assertTrue(all(not path.exists() for path in stale))
        self.assertTrue(all(path.exists() for path in keep))

    def test_real_ffmpeg_writer_closes_tracks_and_releases_resources(self):
        children = set()
        job = types.SimpleNamespace(register_child=children.add, unregister_child=children.discard,
                                    check_cancelled=lambda: None)
        target = self.path("real_writer.mp4")
        with patch.object(RIO, "_ACTIVE_RENDER_JOB", job):
            writer = RIO.FFmpegWriter(str(target), 128, 72, 30, "libx264", "500k")
            self.addCleanup(writer.discard)
            frame = RIO.np.zeros((72, 128, 3), dtype=RIO.np.uint8)
            for _ in range(15):
                writer.write_frame(frame)
            writer.close()
        self.assertTrue(target.is_file())
        self.assertGreater(target.stat().st_size, 0)
        self.assertFalse(os.path.exists(writer._tmp_output_path))
        self.assertFalse(writer._discarded)
        self.assertTrue(writer.process.stdin.closed)
        self.assertTrue(writer.process.stderr.closed)
        self.assertFalse(writer.process._stderr_drain_thread.is_alive())
        self.assertFalse(children)
        self.assertEqual(writer.process.poll(), 0)
        with writer._active_outputs_lock:
            self.assertNotIn(os.path.normcase(os.path.abspath(writer._tmp_output_path)),
                             writer._active_outputs)
        probe = subprocess.run(
            [RIO.get_ffmpeg_binary("ffprobe"), "-v", "error", "-show_entries",
             "stream=codec_type", "-of", "json", str(target)],
            capture_output=True, text=True, encoding="utf-8", timeout=15, check=True)
        self.assertCountEqual([stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]],
                              ["video", "audio"])

    def test_real_failed_child_is_waited_drained_and_unregistered(self):
        children = set()
        job = types.SimpleNamespace(register_child=children.add, unregister_child=children.discard)
        real_start = RIO._start_ffmpeg

        def start_child(*args, **kwargs):
            return real_start([sys.executable, "-c",
                               "import sys; sys.stdin.buffer.read(); "
                               "sys.stderr.write('simulated child failure\\n'); sys.exit(1)"],
                              render_job=job)

        writer = self.writer(start=start_child)
        Path(writer._tmp_output_path).write_bytes(b"partial")
        with self.assertRaisesRegex(RuntimeError, "simulated child failure"):
            writer.close()
        self.assertFalse(os.path.exists(writer._tmp_output_path))
        self.assertTrue(writer.process.stdin.closed)
        self.assertTrue(writer.process.stderr.closed)
        self.assertFalse(writer.process._stderr_drain_thread.is_alive())
        self.assertFalse(children)
        self.assertEqual(writer.process.poll(), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
