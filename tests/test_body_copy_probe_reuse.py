"""CPU-only real ffprobe field equivalence and owned publication cache tests.

Run: runtime/python.exe -B tests/test_body_copy_probe_reuse.py
"""
import importlib
import importlib.machinery
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PACKAGE = '_body_copy_probe_reuse_cpu'
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT / 'utils' / 'Quadrants')]
package.__spec__ = importlib.machinery.ModuleSpec(PACKAGE, loader=None, is_package=True)
sys.modules[PACKAGE] = package
BC = importlib.import_module(PACKAGE + '.BodyCopy')
MP = importlib.import_module(PACKAGE + '.MediaProbe')
SR = importlib.import_module(PACKAGE + '.SafeRender')


class BodyCopyProbeReuse(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='body-copy-probe-reuse-')
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.source = cls.root / 'source.mp4'
        cls.ffprobe = BC.get_ffmpeg_binary('ffprobe')
        subprocess.run([
            BC.get_ffmpeg_binary('ffmpeg'), '-n', '-hide_banner', '-v', 'error',
            '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=30:duration=1',
            '-f', 'lavfi', '-i', 'sine=sample_rate=48000:duration=1',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-b:v', '500k',
            '-pix_fmt', 'yuv420p', '-g', '15', '-keyint_min', '15',
            '-sc_threshold', '0', '-bf', '0', '-x264-params', 'open-gop=0',
            '-c:a', 'aac', '-ar', '48000', '-ac', '2', str(cls.source)],
            check=True, capture_output=True, timeout=30)

    def probe(self, path, *options):
        result = subprocess.run([
            self.ffprobe, '-v', 'error', '-select_streams', 'v:0', *options,
            '-show_data_hash', 'sha256', '-of', 'json', str(path)],
            check=True, capture_output=True, timeout=30)
        return json.loads(result.stdout)

    def fresh(self, name):
        path = self.root / (name + '.mp4')
        shutil.copyfile(self.source, path)
        return str(path)

    def test_combined_probe_matches_original_full_stream_and_bounded_packets(self):
        for path in (str(self.source), self.fresh('second_fixture')):
            old_streams = self.probe(path, '-show_streams')['streams']
            old_packets = self.probe(
                path, '-read_intervals', f'%+#{BC._MAX_FRAMES + 1}', '-show_packets',
                '-show_entries', 'packet=pts,dts,duration,pos,size,flags,data_hash')['packets']
            results = []
            original = BC._run

            def capture(cmd):
                out = original(cmd)
                results.append((cmd, json.loads(out)))
                return out

            with patch.object(BC, '_run', side_effect=capture), \
                 patch.object(MP, 'run_owned_complete', wraps=MP.run_owned_complete) as cheap:
                plan = BC.BodyCopyPlan([path], 30)
                self.assertIsNotNone(plan.signature)
                self.assertIs(plan._inspect(path), plan._inspect(path))
            self.assertEqual(cheap.call_count, 1)
            self.assertEqual(len(results), 1)
            cmd, combined = results[0]
            self.assertEqual(cmd[cmd.index('-read_intervals') + 1], '%+#36001')
            self.assertEqual(cmd[cmd.index('-show_entries') + 1],
                             'stream:packet=pts,dts,duration,pos,size,flags,data_hash')
            # Reading packets adds query bookkeeping; preserve all original fields.
            self.assertEqual([{key: stream[key] for key in old_streams[0]}
                              for stream in combined['streams']], old_streams)
            self.assertEqual(combined['packets'], old_packets)
            self.assertEqual(plan._inspect(path)['packets'], old_packets)

    def test_generic_gate_still_refuses_before_packet_probe(self):
        with patch.object(BC, 'probe_media', return_value={'format': {'format_name': 'avi'}}), \
             patch.object(BC, '_run', side_effect=AssertionError('packet probe attempted')):
            self.assertIsNone(BC.BodyCopyPlan([str(self.source)], 30).signature)

    def test_real_copy_reuses_published_validation_and_retires_candidate(self):
        plan = BC.BodyCopyPlan([str(self.source)], 30)
        output = str(self.root / 'copied.mp4')
        with patch.object(BC, '_run', wraps=BC._run) as commands:
            self.assertTrue(plan.try_copy(
                str(self.source), 0, .5, output,
                '[0:a:0]atrim=duration=0.5,asetpts=PTS-STARTPTS,'
                'aresample=48000,aformat=channel_layouts=stereo'))
            before = commands.call_count
            self.assertTrue(plan.compatible([output]))
            self.assertEqual(commands.call_count, before)
        packet_probes = [call.args[0] for call in commands.call_args_list
                         if '-show_packets' in call.args[0]]
        self.assertEqual(len(packet_probes), 1)
        self.assertTrue(any('-xerror' in call.args[0] for call in commands.call_args_list))
        self.assertTrue(plan._inspect(str(self.source))['avcc_checked'])
        self.assertFalse(any(key[0][0].endswith('.copy.mp4') for key in plan._cache))
        self.assertEqual(plan._cached_frames,
                         sum(len(info['packets']) for info in plan._cache.values()))
        self.assertEqual(plan._inspect(output)['identity'], BC._identity(output))

    def test_candidate_mutation_refuses_publication(self):
        candidate = self.fresh('mutated_candidate')
        output = self.root / 'unchanged_output.mp4'
        output.write_bytes(b'previous output')
        plan = BC.BodyCopyPlan([candidate], 30)
        inspected = plan._inspect(candidate)
        with open(candidate, 'ab') as stream:
            stream.write(b'changed')
        with self.assertRaisesRegex(ValueError, 'candidate changed'):
            plan._publish_copy(candidate, str(output), inspected)
        self.assertEqual(output.read_bytes(), b'previous output')

    def test_post_replace_identity_change_refuses_cache_transfer(self):
        candidate = self.fresh('post_replace_candidate')
        output = str(self.root / 'post_replace_output.mp4')
        plan = BC.BodyCopyPlan([candidate], 30)
        inspected = plan._inspect(candidate)
        original_replace = os.replace

        def replace_and_change(source, destination):
            original_replace(source, destination)
            with open(destination, 'ab') as stream:
                stream.write(b'changed')

        with patch.object(BC.os, 'replace', side_effect=replace_and_change):
            plan._publish_copy(candidate, output, inspected)
        self.assertEqual(plan._cache, {})
        self.assertEqual(plan._cached_frames, 0)
        with patch.object(BC, '_run', wraps=BC._run) as commands:
            plan._inspect(output)
        self.assertEqual(commands.call_count, 1)

    def test_external_rename_and_later_mutation_require_new_probe(self):
        source = self.fresh('external_source')
        output = str(self.root / 'external_output.mp4')
        plan = BC.BodyCopyPlan([source], 30)
        os.replace(source, output)
        with patch.object(BC, '_run', wraps=BC._run) as commands:
            plan._inspect(output)
            self.assertEqual(commands.call_count, 1)
            with open(output, 'ab') as stream:
                stream.write(b'changed')
            plan._inspect(output)
            self.assertEqual(commands.call_count, 2)

    def test_mutation_during_combined_probe_is_not_cached(self):
        source = self.fresh('probe_mutation')
        plan = BC.BodyCopyPlan([], 30)
        original = BC._run

        def mutate_after_probe(cmd):
            out = original(cmd)
            with open(source, 'ab') as stream:
                stream.write(b'changed')
            return out

        with patch.object(BC, '_run', side_effect=mutate_after_probe):
            with self.assertRaisesRegex(ValueError, 'input changed during packet probe'):
                plan._inspect(source)
        self.assertEqual(plan._cache, {})
        self.assertEqual(plan._cached_frames, 0)

    def test_frame_budget_still_evicts_and_publication_keeps_accounting(self):
        first = self.fresh('budget_first')
        second = self.fresh('budget_second')
        candidate = self.fresh('budget_candidate')
        with patch.object(BC, '_MAX_FRAMES', 30):
            plan = BC.BodyCopyPlan([first, second], 30)
            self.assertEqual(plan._cached_frames, 60)
            inspected = plan._inspect(candidate)
            self.assertEqual(plan._cached_frames, 30)
            self.assertEqual(len(plan._cache), 1)
            output = str(self.root / 'budget_output.mp4')
            plan._publish_copy(candidate, output, inspected)
            self.assertEqual(plan._cached_frames, 30)
            self.assertEqual(list(plan._cache), [(BC._identity(output), False)])

    def test_cancel_during_candidate_validation_cleans_cache_and_file(self):
        plan = BC.BodyCopyPlan([str(self.source)], 30)
        output = str(self.root / 'cancelled_output.mp4')
        original = BC._run

        def cancel_decode(cmd):
            if '-xerror' in cmd:
                raise SR.RenderCancelled('cancel strict decode')
            return original(cmd)

        with patch.object(BC, '_run', side_effect=cancel_decode):
            with self.assertRaisesRegex(SR.RenderCancelled, 'cancel strict decode'):
                plan.try_copy(str(self.source), 0, .5, output,
                              '[0:a:0]atrim=duration=0.5,asetpts=PTS-STARTPTS,'
                              'aresample=48000,aformat=channel_layouts=stereo')
        self.assertFalse(Path(output).exists())
        self.assertFalse(list(self.root.glob('cancelled_output.mp4.*.copy.mp4')))
        self.assertFalse(any(key[0][0].endswith('.copy.mp4') for key in plan._cache))
        self.assertEqual(plan._cached_frames, 30)


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    unittest.main(verbosity=2)
