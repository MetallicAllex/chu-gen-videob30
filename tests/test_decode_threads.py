"""Optional OpenCV decode thread cap default/fallback contract; no render."""
import os
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import cv2
from utils.Quadrants.RenderIO import _open_video_capture


class FakeCapture:
    def __init__(self, opened=True, threads=2):
        self.opened, self.threads, self.released = opened, threads, False
    def isOpened(self):
        return self.opened
    def get(self, prop):
        return self.threads
    def release(self):
        self.released = True


class ProposalTests(unittest.TestCase):
    def check_default(self, value):
        with patch.dict(os.environ, {'QUAD_DECODE_THREADS': value}), patch.object(
                cv2, 'VideoCapture', return_value=FakeCapture()) as factory:
            _open_video_capture('input.mp4')
            factory.assert_called_once_with('input.mp4')

    def test_disabled_and_invalid_preserve_default(self):
        for value in ['0', '', 'auto', '-1', '999999999', '2.5']:
            with self.subTest(value=value):
                self.check_default(value)

    def test_missing_env_preserves_default(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
                cv2, 'VideoCapture', return_value=FakeCapture()) as factory:
            _open_video_capture('input.mp4')
            factory.assert_called_once_with('input.mp4')

    def test_opt_in_accepted(self):
        cap = FakeCapture()
        with patch.dict(os.environ, {'QUAD_DECODE_THREADS': '2'}), patch.object(
                cv2, 'VideoCapture', return_value=cap) as factory:
            self.assertIs(_open_video_capture('input.mp4'), cap)
            factory.assert_called_once_with('input.mp4', cv2.CAP_FFMPEG,
                                            [cv2.CAP_PROP_N_THREADS, 2])
            self.assertFalse(cap.released)

    def test_unsupported_property_preserves_default(self):
        with patch.dict(os.environ, {'QUAD_DECODE_THREADS': '2'}), patch.object(
                cv2, 'CAP_PROP_N_THREADS', None), patch.object(
                cv2, 'VideoCapture', return_value=FakeCapture()) as factory:
            _open_video_capture('input.mp4')
            factory.assert_called_once_with('input.mp4')

    def test_rejected_or_ignored_option_releases_and_falls_back(self):
        for opened, threads in [(False, 2), (True, 0), (True, 16)]:
            with self.subTest(opened=opened, threads=threads):
                bad, fallback = FakeCapture(opened, threads), FakeCapture()
                with patch.dict(os.environ, {'QUAD_DECODE_THREADS': '2'}), patch.object(
                        cv2, 'VideoCapture', side_effect=[bad, fallback]) as factory:
                    self.assertIs(_open_video_capture('input.mp4'), fallback)
                    self.assertTrue(bad.released)
                    self.assertEqual(factory.call_args_list[-1].args, ('input.mp4',))

    def test_old_binding_or_cv_error_falls_back(self):
        for exc in [TypeError('old binding'), cv2.error('option unsupported')]:
            with self.subTest(exception=type(exc).__name__):
                fallback = FakeCapture()
                with patch.dict(os.environ, {'QUAD_DECODE_THREADS': '2'}), patch.object(
                        cv2, 'VideoCapture', side_effect=[exc, fallback]) as factory:
                    self.assertIs(_open_video_capture('input.mp4'), fallback)
                    self.assertEqual(factory.call_args_list[-1].args, ('input.mp4',))


if __name__ == '__main__':
    unittest.main()
