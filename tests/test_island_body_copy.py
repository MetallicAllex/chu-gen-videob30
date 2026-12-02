"""CPU-only, real FFmpeg regressions for guarded island body copy.

Run: runtime/python.exe -B tests/test_island_body_copy.py
Every real command is logged with its return code; all media lives in a new
TemporaryDirectory. No existing diagnostic scripts or media are used.
"""
import hashlib
import importlib
import importlib.machinery
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from fractions import Fraction
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Load the real CPU modules without executing Quadrants/__init__.py, which
# imports the GPU renderer. Relative imports, including RenderCancelled, still
# resolve to the real production files and share one RenderIO job registry.
CPU_PACKAGE = '_island_body_copy_cpu'
package = types.ModuleType(CPU_PACKAGE)
package.__path__ = [str(ROOT / 'utils' / 'Quadrants')]
package.__spec__ = importlib.machinery.ModuleSpec(CPU_PACKAGE, loader=None, is_package=True)
sys.modules[CPU_PACKAGE] = package
BC = importlib.import_module(CPU_PACKAGE + '.BodyCopy')
IC = importlib.import_module(CPU_PACKAGE + '.IslandConcat')
MP = importlib.import_module(CPU_PACKAGE + '.MediaProbe')
RIO = importlib.import_module(CPU_PACKAGE + '.RenderIO')
SR = importlib.import_module(CPU_PACKAGE + '.SafeRender')

FPS = 30
BITRATE = '500k'
COMMANDS = []


def record(label, cmd, started, rc, stderr=''):
    item = {'label': label, 'argv': list(map(str, cmd)), 'returncode': rc,
            'seconds': round(time.perf_counter() - started, 3)}
    if rc:
        item['stderr'] = stderr
    COMMANDS.append(item)
    print('BODY_COPY_COMMAND ' + json.dumps(item, ensure_ascii=False), flush=True)


def run(label, cmd, binary=False):
    started = time.perf_counter()
    result = subprocess.run(list(map(str, cmd)), capture_output=True, timeout=90)
    stderr = result.stderr.decode('utf-8', errors='replace')
    record(label, cmd, started, result.returncode, stderr)
    if result.returncode:
        raise AssertionError(f'{label}: rc={result.returncode}: {stderr[-3000:]}')
    return result.stdout if binary else result.stdout.decode('utf-8', errors='replace')


class BodyCopyRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='island-body-copy-')
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.ffmpeg = RIO.get_ffmpeg_binary('ffmpeg')
        cls.ffprobe = RIO.get_ffmpeg_binary('ffprobe')
        original = RIO.run_owned_complete

        def owned(label):
            def checked(cmd, *args, **kwargs):
                started = time.perf_counter()
                try:
                    rc, out, err = original(cmd, *args, **kwargs)
                except Exception as exc:
                    record(label, cmd, started, type(exc).__name__, str(exc))
                    raise
                record(label, cmd, started, rc, err or '')
                return rc, out, err
            return checked

        for module in (BC, IC, MP):
            wrapper = patch.object(module, 'run_owned_complete', owned(module.__name__))
            wrapper.start()
            cls.addClassCleanup(wrapper.stop)
        print(run('ffmpeg_version', [cls.ffmpeg, '-version']).splitlines()[0], flush=True)
        print(run('ffprobe_version', [cls.ffprobe, '-version']).splitlines()[0], flush=True)
        original_run = subprocess.run

        def checked_version(cmd, *args, **kwargs):
            started = time.perf_counter()
            result = original_run(cmd, *args, **kwargs)
            record('RenderIO_version_check', cmd, started, result.returncode, result.stderr)
            return result

        with patch.object(RIO.subprocess, 'run', side_effect=checked_version):
            RIO.check_ffmpeg_version()
        cls.a = cls.source('source_a', 440)
        cls.b = cls.source('source_b', 880, video_suffix=',hflip,hue=h=80')
        cls.references = []
        for left, right, name in ((cls.a, cls.b, 'transition_ab'),
                                  (cls.b, cls.a, 'transition_ba')):
            path = cls.root / (name + '.mp4')
            IC._render_xfade_transition_segment(
                str(left), str(right), 3.5, .5, str(path), 'libx264', BITRATE,
                FPS, name, 'fade', 'ultrafast')
            cls.references.append(path)
        cls.plan = BC.BodyCopyPlan(list(map(str, cls.references)), FPS)
        if cls.plan.signature is None:
            raise AssertionError('actual ultrafast transitions did not create an eligible BodyCopyPlan')
        cls.source_frames = {path: cls.frames(path) for path in (cls.a, cls.b)}
        cls.windows = ((cls.a, 0, 3.5, 'start_zero'),
                       (cls.b, .5, 3, 'middle_idr'),
                       (cls.a, .5, 3.5, 'to_eof'))

    @classmethod
    def source(cls, name, frequency, video_suffix='', fps=FPS, preset='ultrafast',
               bframes=0, timebase=None, extra=()):
        path = cls.root / (name + '.mp4')
        cmd = [cls.ffmpeg, '-n', '-hide_banner', '-v', 'error', '-f', 'lavfi',
               '-i', f'testsrc2=size=160x90:rate={fps}:duration=4' + video_suffix,
               '-f', 'lavfi', '-i',
               f'sine=frequency={frequency}:sample_rate=44100:duration=4',
               '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'libx264',
               '-preset', preset, '-b:v', BITRATE, '-maxrate', BITRATE,
               '-bufsize', '1000k', '-pix_fmt', 'yuv420p', '-g', '15',
               '-keyint_min', '15', '-sc_threshold', '0', '-bf', str(bframes),
               '-x264-params', 'open-gop=0', '-c:a', 'aac', '-b:a', '128k',
               '-ar', '44100']
        if timebase is not None:
            cmd += ['-video_track_timescale', str(timebase)]
        run('fixture_' + name, cmd + list(extra) + [path])
        return path

    @classmethod
    def probe(cls, path):
        return json.loads(run('probe_' + Path(path).stem, [
            cls.ffprobe, '-v', 'error', '-show_streams', '-show_format',
            '-show_data_hash', 'sha256', '-of', 'json', path]))

    @staticmethod
    def stream(info, kind):
        return next(stream for stream in info['streams'] if stream['codec_type'] == kind)

    @classmethod
    def frames(cls, path):
        text = run('framemd5_' + Path(path).stem, [
            cls.ffmpeg, '-hide_banner', '-v', 'error', '-i', path,
            '-map', '0:v:0', '-an', '-pix_fmt', 'yuv420p',
            '-fps_mode', 'passthrough', '-f', 'framemd5', '-'])
        return [line.rsplit(',', 1)[-1].strip() for line in text.splitlines()
                if line and not line.startswith('#')]

    @classmethod
    def pcm(cls, path):
        # Do not resample/downmix here: the probed output must itself be 48k stereo.
        raw = run('pcm_' + Path(path).stem, [
            cls.ffmpeg, '-hide_banner', '-v', 'error', '-i', path,
            '-map', '0:a:0', '-vn', '-c:a', 'pcm_f32le', '-f', 'f32le', '-'], binary=True)
        return len(raw), hashlib.sha256(raw).hexdigest()

    def assert_clean(self, output, sentinel=None):
        self.assertEqual(list(output.parent.glob(output.name + '.*.copy.mp4')), [])
        if sentinel is None:
            self.assertFalse(output.exists(), str(output))
        else:
            self.assertEqual(output.read_bytes(), sentinel)

    def assert_audio(self, path, duration):
        audio = self.stream(self.probe(path), 'audio')
        self.assertEqual((audio['codec_name'], int(audio['sample_rate']),
                          audio['channels'], audio['channel_layout']),
                         ('aac', 48000, 2, 'stereo'))
        self.assertEqual(int(audio['start_pts']), 0)
        self.assertLessEqual(abs(Fraction(audio['duration_ts']) * Fraction(audio['time_base'])
                                 - Fraction(str(duration))), Fraction(1, 48000))

    def body(self, path, start, duration, output, copy_plan=None):
        return IC._render_xfade_body_segment(
            str(path), start, duration, str(output), 'libx264', BITRATE,
            FPS, output.stem, 'ultrafast', copy_plan=copy_plan)

    def test_01_real_windows_audio_and_concat(self):
        copies = []
        for source, start, duration, name in self.windows:
            with self.subTest(window=name):
                output = self.root / (name + '_copied.mp4')
                result = self.plan.try_copy(str(source), start, duration, str(output),
                                           IC._audio_source(0, True, 0, duration))
                self.assertIs(result, True, f'eligible body rejected: {name}')
                self.assertEqual(list(self.root.glob(output.name + '.*.copy.mp4')), [])
                expected = self.source_frames[source][round(start * FPS):round((start + duration) * FPS)]
                self.assertEqual(self.frames(output), expected)
                self.assertEqual(len(expected), round(duration * FPS))
                self.assert_audio(output, duration)
                reencoded = self.root / (name + '_reencoded.mp4')
                self.body(source, start, duration, reencoded)
                self.assert_audio(reencoded, duration)
                copied_pcm = self.pcm(output)
                self.assertEqual(copied_pcm, self.pcm(reencoded))
                copies.append(output)
                print(f'BODY_COPY_CHECK {name}: source framemd5={len(expected)} frames, '
                      f'48k stereo PCM bytes={copied_pcm[0]} sha256={copied_pcm[1]} '
                      'equals real reencoded body PASS', flush=True)
        paths = [copies[0], self.references[0], copies[1], self.references[1], copies[2]]
        joined = self.root / 'joined.mp4'
        IC._concat_island_segments(list(map(str, paths)), str(self.root / 'concat.txt'),
                                   str(joined), FPS, BITRATE, 'libx264', 'ultrafast',
                                   copy_plan=self.plan)
        accepted = self.plan.compatible(list(map(str, paths)), str(joined))
        if not accepted:
            try:
                inspected = self.plan._inspect(str(joined), shifted=True)
                signature_diff = {key: [self.plan.signature[key], value]
                                  for key, value in inspected['signature'].items()
                                  if self.plan.signature[key] != value}
                print('BODY_COPY_DIAGNOSTIC signature_diff=' + json.dumps(signature_diff), flush=True)
            except Exception as exc:
                print('BODY_COPY_DIAGNOSTIC direct_inspect=' + repr(exc), flush=True)
            packets = json.loads(run('diagnose_concat_packets', [
                self.ffprobe, '-v', 'error', '-select_streams', 'v:0',
                '-show_packets', '-show_entries', 'packet=pts,dts,duration,data_hash',
                '-show_data_hash', 'sha256', '-of', 'json', joined]))['packets']
            stream = self.stream(self.probe(joined), 'video')
            tick = Fraction(1, FPS) / Fraction(stream['time_base'])
            origin = int(packets[0]['pts'])
            bad_grid = [(index, packet) for index, packet in enumerate(packets)
                        if int(packet['pts']) != origin + index * tick
                        or packet['dts'] != packet['pts'] or int(packet['duration']) != tick]
            expected_hashes = [packet['data_hash'] for path in paths
                               for packet in self.plan._inspect(str(path))['packets']]
            actual_hashes = [packet['data_hash'] for packet in packets]
            first_hash_diff = next(((index, expected, actual)
                                    for index, (expected, actual) in enumerate(zip(expected_hashes, actual_hashes))
                                    if expected != actual), None)
            print('BODY_COPY_DIAGNOSTIC ' + json.dumps({
                'stream': stream, 'packet_counts': [len(expected_hashes), len(actual_hashes)],
                'origin': origin, 'tick': str(tick), 'bad_grid_first': bad_grid[:6],
                'first_hash_diff': first_hash_diff}), flush=True)
        self.assertIs(accepted, True)
        self.assertEqual(self.frames(joined), [frame for path in paths for frame in self.frames(path)])
        run('joined_full_decode', [self.ffmpeg, '-hide_banner', '-v', 'error', '-xerror',
                                  '-err_detect', 'explode', '-i', joined,
                                  '-map', '0:v:0', '-map', '0:a:0', '-f', 'null', '-'])
        self.assertIs(self.plan.compatible(list(map(str, paths)), str(copies[0])), False)
        print('BODY_COPY_CHECK compatible(paths, actual concat) and decoded frame sequence PASS', flush=True)

    def test_02_real_rejections_never_publish(self):
        video = lambda path: self.stream(self.probe(path), 'video')
        baseline = video(self.a)
        self.assertEqual((baseline['width'], baseline['height'], baseline['has_b_frames']), (160, 90, 0))
        self.assertEqual(self.stream(self.probe(self.a), 'audio')['sample_rate'], '44100')
        with_b = self.source('with_bframes', 600, preset='fast', bframes=2)
        other_fps = self.source('other_fps', 600, fps=24)
        other_extra = self.source('other_extradata', 600,
                                  extra=('-x264-params', 'open-gop=0:sps-id=1'))
        other_timebase = self.source('other_timebase', 600, timebase=90000)
        self.assertGreater(video(with_b)['has_b_frames'], 0)
        self.assertNotEqual(Fraction(video(other_fps)['avg_frame_rate']), FPS)
        self.assertNotEqual(video(other_extra)['extradata_hash'], baseline['extradata_hash'])
        self.assertNotEqual(video(other_timebase)['time_base'], baseline['time_base'])
        cases = ((self.a, .6, 2.9, 'non_idr_start'),
                 (self.a, .5, 2.9, 'non_idr_end'),
                 (with_b, .5, 3, 'has_bframes'),
                 (other_fps, .5, 3, 'fps_mismatch'),
                 (other_extra, .5, 3, 'extradata_mismatch'),
                 (other_timebase, .5, 3, 'timebase_mismatch'))
        for source, start, duration, name in cases:
            with self.subTest(rejection=name):
                output = self.root / ('rejected_' + name + '.mp4')
                self.assertIs(self.plan.try_copy(str(source), start, duration, str(output),
                                                IC._audio_source(0, True, 0, duration)), False)
                self.assert_clean(output)
                print('BODY_COPY_CHECK rejected without publication: ' + name + ' PASS', flush=True)
        self.assertIs(BC.may_copy(str(with_b), FPS), False)
        self.assertIs(BC.may_copy(str(other_fps), FPS), False)
        self.assertIs(BC.BodyCopyPlan([str(self.references[0]), str(other_extra)], FPS).signature, None)
        self.assertIs(self.plan.compatible([str(self.references[0]), str(other_timebase)]), False)

    def test_03_failed_copy_and_validation_allow_real_encoder_fallback(self):
        original = BC.run_owned_complete
        baseline = self.root / 'fallback_reference.mp4'
        self.body(self.a, .5, 1, baseline)
        expected_pcm = self.pcm(baseline)
        expected_frames = self.frames(baseline)
        for mode in ('command_failed', 'candidate_rejected'):
            with self.subTest(failure=mode):
                output = self.root / (mode + '.mp4')
                sentinel = b'previous completed output'
                output.write_bytes(sentinel)
                injected = []

                def fail_once(cmd, *args, **kwargs):
                    if str(cmd[-1]).endswith('.copy.mp4') and not injected:
                        injected.append(str(cmd[-1]))
                        if mode == 'command_failed':
                            Path(cmd[-1]).write_bytes(b'partial candidate')
                            return 1, '', 'injected copy command failure'
                        # A real, decodable but wrong-length candidate must fail validation.
                        shorter = list(cmd)
                        shorter[shorter.index('-t') + 1] = '0.500000'
                        return original(shorter, *args, **kwargs)
                    return original(cmd, *args, **kwargs)

                with patch.object(BC, 'run_owned_complete', side_effect=fail_once):
                    self.assertIs(self.plan.try_copy(str(self.a), .5, 1, str(output),
                                                    IC._audio_source(0, True, 0, 1)), False)
                self.assertEqual(len(injected), 1)
                self.assert_clean(output, sentinel)
                # Then exercise the caller's real reencoding fallback with the same injection.
                injected.clear()
                with patch.object(BC, 'run_owned_complete', side_effect=fail_once):
                    self.assertIsNot(self.body(self.a, .5, 1, output, self.plan), True)
                self.assertEqual(len(injected), 1)
                self.assertEqual(self.frames(output), expected_frames)
                self.assertEqual(self.pcm(output), expected_pcm)
                self.assert_audio(output, 1)
                self.assertEqual(list(self.root.glob(output.name + '.*.copy.mp4')), [])
                print('BODY_COPY_CHECK ' + mode + ': prior output preserved, candidate cleaned, '
                      'real encoder fallback equals baseline PASS', flush=True)

    def test_04_cancel_after_real_candidate_propagates_and_cleans(self):
        output = self.root / 'cancelled.mp4'
        sentinel = b'previous completed output'
        output.write_bytes(sentinel)
        original = BC.run_owned_complete
        candidates = []

        def cancel_after_copy(cmd, *args, **kwargs):
            result = original(cmd, *args, **kwargs)
            if str(cmd[-1]).endswith('.copy.mp4'):
                candidates.append(Path(cmd[-1]))
                self.assertEqual(result[0], 0)
                self.assertTrue(candidates[-1].exists())
                raise SR.RenderCancelled('cancel after real copy candidate')
            return result

        with patch.object(BC, 'run_owned_complete', side_effect=cancel_after_copy):
            with self.assertRaisesRegex(SR.RenderCancelled, 'cancel after real copy candidate'):
                self.body(self.a, .5, 1, output, self.plan)
        self.assertEqual(len(candidates), 1)
        self.assertFalse(candidates[0].exists())
        self.assert_clean(output, sentinel)
        print('BODY_COPY_CHECK RenderCancelled propagated, candidate cleaned, prior output preserved PASS', flush=True)

    def test_05_combine_warm_cache_and_final_validation_fallback(self):
        clips = self.root / 'combine_clips'
        clips.mkdir()
        temporary = self.root / 'combine_temporary'
        temporary.mkdir()
        for index, source in enumerate((self.a, self.b, self.a)):
            shutil.copyfile(source, clips / f'{index}_clip.mp4')
        real_copy = BC.BodyCopyPlan.try_copy
        copy_results = []

        def tracked_copy(plan, *args, **kwargs):
            result = real_copy(plan, *args, **kwargs)
            copy_results.append(result)
            return result

        def assemble(**kwargs):
            return Path(IC.combine_full_video_xfade_islands(
                str(clips), trans_time=.5, codec='libx264', bitrate=BITRATE,
                video_fps=FPS, preset='ultrafast', **kwargs))

        with patch.object(IC, 'TEMP_ROOT', str(temporary)), \
             patch.object(BC.BodyCopyPlan, 'try_copy', tracked_copy), \
             patch.object(IC, '_render_xfade_body_segment', wraps=IC._render_xfade_body_segment) as bodies, \
             patch.object(IC, '_render_xfade_transition_segment', wraps=IC._render_xfade_transition_segment) as edges:
            cold = assemble()
            self.assertEqual((bodies.call_count, edges.call_count), (3, 2))
            self.assertEqual(copy_results, [True, True, True])
            cold_frames, cold_pcm = self.frames(cold), self.pcm(cold)
            expected = (self.source_frames[self.a][:105] + self.frames(self.references[0])
                        + self.source_frames[self.b][15:105] + self.frames(self.references[1])
                        + self.source_frames[self.a][15:])
            self.assertEqual(cold_frames, expected)
            self.assertEqual(len(cold_frames), 330)
            before_warm = len(COMMANDS)
            warm = assemble()
            self.assertEqual((bodies.call_count, edges.call_count), (3, 2))
            self.assertEqual(copy_results, [True, True, True])
            self.assertEqual(self.frames(warm), cold_frames)
            self.assertEqual(self.pcm(warm), cold_pcm)
            self.assertFalse(any('-c:v' in item['argv'] for item in COMMANDS[before_warm:]))
            print('BODY_COPY_CHECK combine cold=3 copied bodies/2 transitions, '
                  'warm=0 encodes and identical 330 frames/PCM PASS', flush=True)

            real_compatible = BC.BodyCopyPlan.compatible
            rejected = []

            def reject_one_final(plan, paths, output=None):
                accepted = real_compatible(plan, paths, output)
                if output is not None and not rejected:
                    self.assertIs(accepted, True)
                    rejected.append(str(output))
                    return False
                return accepted

            before_fallback = len(COMMANDS)
            with patch.object(BC.BodyCopyPlan, 'compatible', reject_one_final):
                fallback = assemble(force_render=True)
            self.assertEqual(len(rejected), 1)
            self.assertEqual((bodies.call_count, edges.call_count), (9, 4))
            self.assertEqual(copy_results, [True] * 6)
            fallback_calls = bodies.call_args_list[-3:]
            self.assertTrue(all(call.kwargs.get('copy_plan') is None for call in fallback_calls))
            joins = [item['argv'] for item in COMMANDS[before_fallback:]
                     if '-f' in item['argv'] and 'concat' in item['argv']]
            self.assertEqual(len(joins), 2)
            self.assertIn('-auto_convert', joins[0])
            self.assertNotIn('-auto_convert', joins[1])
            fallback_frames, fallback_pcm = self.frames(fallback), self.pcm(fallback)

        # Independent original-path reference: three real encoded bodies and the
        # same real transition filters, concatenated with the original defaults.
        encoded = []
        for source, start, duration, name in self.windows:
            path = self.root / ('combine_reference_' + name + '.mp4')
            self.body(source, start, duration, path)
            encoded.append(path)
        original_paths = [encoded[0], self.references[0], encoded[1], self.references[1], encoded[2]]
        reference = self.root / 'combine_original_reference.mp4'
        IC._concat_island_segments(list(map(str, original_paths)),
                                   str(self.root / 'original_concat.txt'), str(reference),
                                   FPS, BITRATE, 'libx264', 'ultrafast')
        self.assertEqual(fallback_frames, self.frames(reference))
        self.assertEqual(fallback_pcm, self.pcm(reference))
        self.assertFalse(list(clips.glob('*.copy.mp4')))
        self.assertFalse(list(temporary.rglob('*.copy.mp4')))
        print('BODY_COPY_CHECK final validation rejection: all 3 bodies reencoded, '
              'original concat output framemd5/PCM parity PASS', flush=True)

    def test_06_default_fast_and_bframe_combine_keep_encoder_path(self):
        with_b = self.source('combine_bframes', 660, preset='fast', bframes=2)
        cases = (('default_fast', (self.a, self.b), None),
                 ('bframe_source', (self.a, with_b), 'ultrafast'))
        for name, sources, preset in cases:
            with self.subTest(case=name):
                clips = self.root / name
                clips.mkdir()
                temporary = self.root / (name + '_temporary')
                temporary.mkdir()
                for index, source in enumerate(sources):
                    shutil.copyfile(source, clips / f'{index}_clip.mp4')
                with patch.object(IC, 'TEMP_ROOT', str(temporary)), \
                     patch.object(BC.BodyCopyPlan, 'try_copy', side_effect=AssertionError('ineligible copy attempted')), \
                     patch.object(IC, '_render_xfade_body_segment', wraps=IC._render_xfade_body_segment) as bodies:
                    output = IC.combine_full_video_xfade_islands(
                        str(clips), trans_time=.5, codec='libx264', bitrate=BITRATE,
                        video_fps=FPS, preset=preset)
                self.assertEqual(bodies.call_count, 2)
                self.assertTrue(all(call.kwargs.get('copy_plan') is None for call in bodies.call_args_list))
                self.assertEqual(len(self.frames(output)), 225)
                run('full_decode_' + name, [self.ffmpeg, '-hide_banner', '-v', 'error',
                                            '-xerror', '-err_detect', 'explode', '-i', output,
                                            '-map', '0:v:0', '-map', '0:a:0', '-f', 'null', '-'])
                print('BODY_COPY_CHECK combine ' + name + ': real encoder path PASS', flush=True)

    def test_07_final_mux_tail_accepts_only_exact_adjustment(self):
        paths = list(map(str, self.references))
        joined = self.root / 'tail_validation.mp4'
        IC._concat_island_segments(paths, str(self.root / 'tail_concat.txt'),
                                   str(joined), FPS, BITRATE, 'libx264', 'ultrafast',
                                   copy_plan=self.plan)
        self.assertIs(self.plan.compatible(paths, str(joined)), True)
        original = BC.run_owned_complete
        for position in ('last', 'middle'):
            with self.subTest(packet=position):
                # A fresh plan avoids reusing the successful final-output probe.
                plan = BC.BodyCopyPlan(paths, FPS)
                changed = []

                def wrong_duration(cmd, *args, **kwargs):
                    rc, out, err = original(cmd, *args, **kwargs)
                    if '-show_packets' in cmd and str(cmd[-1]) == str(joined):
                        data = json.loads(out)
                        index = -1 if position == 'last' else len(data['packets']) // 2
                        packet = data['packets'][index]
                        changed.append((index, packet['duration']))
                        packet['duration'] = int(packet['duration']) + 1
                        out = json.dumps(data)
                    return rc, out, err

                with patch.object(BC, 'run_owned_complete', side_effect=wrong_duration):
                    self.assertIs(plan.compatible(paths, str(joined)), False)
                self.assertEqual(len(changed), 1)
        print('BODY_COPY_CHECK real mux tail accepted; last/middle packet duration '
              'off by one tick rejected PASS', flush=True)


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    try:
        unittest.main(verbosity=2)
    finally:
        counts = {}
        for item in COMMANDS:
            counts[item['label']] = counts.get(item['label'], 0) + 1
        failed = [item for item in COMMANDS if item['returncode'] != 0]
        print('BODY_COPY_COMMAND_SUMMARY ' + json.dumps(
            {'real_commands': len(COMMANDS), 'failed_commands': failed,
             'counts_by_label': counts}, ensure_ascii=False), flush=True)
