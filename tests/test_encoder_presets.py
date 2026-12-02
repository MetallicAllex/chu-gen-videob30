"""Preset validation, propagation and unchanged default/cache contracts (no render)."""
import os
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from utils import Variables as V
from utils import SegmentUtils as SU
from utils.Quadrants import RenderIO as R, IslandConcat as I, SafeRender as S


class PresetTests(unittest.TestCase):
    def test_default_table_is_unchanged_and_copied(self):
        for row in V.HW_ENCODERS:
            for value in (None, '', 'bogus', [], 4):
                with self.subTest(codec=row['codec'], preset=value):
                    self.assertEqual(V.encoder_tuning(row['codec'], value), row['tuning'])
            args = V.encoder_tuning(row['codec'])
            args.append('mutation')
            self.assertEqual(V.encoder_tuning(row['codec']), row['tuning'])

    def test_all_whitelisted_presets_preserve_other_flags(self):
        for codec, presets in V.ENCODER_PRESETS.items():
            flag = '-quality' if codec.endswith('_amf') else '-preset'
            expected = V.encoder_tuning(codec)
            index = expected.index(flag) + 1
            for preset in presets:
                args = V.encoder_tuning(codec, preset)
                self.assertEqual(args[index], preset)
                args[index] = expected[index]
                self.assertEqual(args, expected)
        self.assertIsNone(V.normalize_encoder_preset('unknown', 'medium'))
        self.assertIsNone(V.normalize_encoder_preset('h264_nvenc', 'veryfast'))
        self.assertIsNone(V.normalize_encoder_preset('libx264', 'p1'))

    def test_nvenc_is_fixed_to_p4(self):
        for codec in ('h264_nvenc', 'hevc_nvenc'):
            self.assertEqual(V.ENCODER_PRESETS[codec], ('p4',))
            for value in (None, 'p1', 'p4', 'p7'):
                args = R.get_ffmpeg_encoder_args(codec, preset=value)
                self.assertEqual(args[args.index('-preset') + 1], 'p4')

    def test_renderio_args(self):
        self.assertEqual(R.get_ffmpeg_encoder_args('hevc_nvenc', '8000k', 'p1'),
                         ['-c:v', 'hevc_nvenc', '-b:v', '8000k', '-preset', 'p4',
                          '-tune', 'hq', '-tag:v', 'hvc1'])
        self.assertEqual(R.get_ffmpeg_encoder_args('libx264', preset='p1'),
                         R.get_ffmpeg_encoder_args('libx264'))

    def test_only_valid_explicit_preset_changes_signature(self):
        enc = {'codec': 'h264_nvenc', 'resolution': [1920, 1080], 'bitrate': 5000}
        baseline = SU.global_render_signature(enc, {})
        for preset in (None, '', 'veryfast', 'p1', 'p7', [], 1):
            self.assertEqual(baseline, SU.global_render_signature(dict(enc, preset=preset), {}))
        self.assertNotEqual(baseline, SU.global_render_signature(dict(enc, preset='p4'), {}))
        self.assertEqual(baseline, SU.global_render_signature(dict(enc, preset='p1'), {}))

    def test_island_default_fast_and_explicit_override(self):
        self.assertEqual(I._get_libx264_encoder_args()[3], 'fast')
        self.assertEqual(I._get_libx264_encoder_args(preset='veryfast')[3], 'veryfast')
        self.assertEqual(I._get_encoder_args_with_fallback('h264_nvenc', '5000k',
                         force_software=True, preset='p1')[3], 'fast')
        args = I._get_encoder_args_with_fallback('h264_nvenc', '5000k', preset='veryfast')
        self.assertEqual(args[args.index('-preset') + 1], 'p4')

    def test_shared_word_dropped_on_codec_change(self):
        args = I._get_encoder_args_with_fallback('h264_qsv', '5000k',
                                                 force_software=True, preset='veryfast')
        self.assertEqual(args[args.index('-preset') + 1], 'fast')
        with patch.object(I, 'get_ffmpeg_encoder_args', side_effect=RuntimeError('unavailable')):
            args = I._get_encoder_args_with_fallback('h264_qsv', '5000k', preset='veryfast')
        self.assertEqual(args[args.index('-preset') + 1], 'fast')
        self.assertEqual(R.get_ffmpeg_encoder_args('unknown', preset='veryfast'),
                         R.get_ffmpeg_encoder_args('unknown'))

    def test_hardware_failure_does_not_forward_foreign_preset(self):
        calls = []
        def run(cmd, stage):
            calls.append(cmd)
            if len(calls) == 1:
                raise RuntimeError('hardware unavailable')
        with patch.object(I, '_run_subprocess_checked', side_effect=run), \
             patch.object(I.os.path, 'exists', return_value=False):
            I._run_ffmpeg_encode_with_fallback([], 'unused.mp4', 'h264_nvenc',
                                               '5000k', 'test', 'p1')
        self.assertEqual(calls[0][calls[0].index('-preset') + 1], 'p4')
        self.assertEqual(calls[1][calls[1].index('-preset') + 1], 'fast')

    def test_hardware_retry_drops_shared_qsv_preset(self):
        calls = []
        def run(cmd, stage):
            calls.append(cmd)
            if len(calls) == 1:
                raise RuntimeError('hardware unavailable')
        with patch.object(I, '_run_subprocess_checked', side_effect=run), \
             patch.object(I.os.path, 'exists', return_value=False):
            I._run_ffmpeg_encode_with_fallback([], 'unused.mp4', 'h264_qsv',
                                               '5000k', 'test', 'veryfast')
        self.assertEqual(calls[0][calls[0].index('-preset') + 1], 'veryfast')
        self.assertEqual(calls[1][calls[1].index('-preset') + 1], 'fast')

    def test_final_settings_only_valid_explicit_preset(self):
        import utils.Quadrants.FinalCache as F
        def assemble(folder, output, settings, build, normalize, force):
            captured.append(dict(settings))
            build()
            return output, False
        for preset, expected in [(None, False), ('veryfast', False), ('p1', False), ('p4', True)]:
            captured = []
            with patch.object(F, 'assemble_cached', side_effect=assemble), \
                 patch.object(I, 'combine_full_video_xfade_islands', return_value='unused') as combine:
                S._assemble_final('unused', 'user', {}, 'h264_nvenc', '5000k', 60, False, preset)
            self.assertEqual('preset' in captured[0], expected)
            self.assertEqual('preset' in combine.call_args.kwargs, expected)


if __name__ == '__main__':
    unittest.main()
