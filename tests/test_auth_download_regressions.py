"""授权、下载隔离及片头片尾标记的离线回归。

运行：runtime/python.exe tests/test_auth_download_regressions.py
所有令牌和下载文件都写入 TemporaryDirectory；不访问网络或真实凭据，不启动 UI。
"""
import ast
import asyncio
import contextlib
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from utils import OAuthUtils as OU
from utils import PageUtils as PU
from utils import video_crawler as VC
from utils.PathUtils import load_config, save_config


class OAuthRefreshTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        folder = self.directory.name
        self.paths = patch.multiple(
            OU, CRED_DIR=folder,
            FISH_TOKEN_FILE=os.path.join(folder, 'fish.json'),
            LXNS_TOKEN_FILE=os.path.join(folder, 'lxns.json'))
        self.paths.start()
        self.addCleanup(self.paths.stop)
        network = patch.object(OU.requests, 'post', side_effect=AssertionError('unexpected network request'))
        network.start()
        self.addCleanup(network.stop)

    def expired_fish(self):
        OU.save_fish_token({'access_token': 'old', 'refresh_token': 'keep-refresh',
                            'expires_in': -60, 'client_id': 'test-client'})

    def expired_lxns(self):
        OU.save_lxns_token({'access_token': 'old', 'refresh_token': 'keep-refresh',
                            'expires_in': -60, 'client_id': 'test-client'})

    def test_fish_transport_failures_keep_token_and_allow_retry(self):
        for error in (OU.requests.Timeout('timeout'), OU.requests.ConnectionError('offline')):
            with self.subTest(error=type(error).__name__):
                self.expired_fish()
                before = Path(OU.FISH_TOKEN_FILE).read_bytes()
                with patch.object(OU, 'refresh_fish_token', side_effect=error):
                    self.assertIsNone(OU.get_fish_access_token())
                self.assertEqual(Path(OU.FISH_TOKEN_FILE).read_bytes(), before)
                with patch.object(OU, 'refresh_fish_token', return_value={
                        'access_token': 'new', 'refresh_token': 'rotated', 'expires_in': 3600}) as refresh:
                    self.assertEqual(OU.get_fish_access_token(), 'new')
                refresh.assert_called_once_with('keep-refresh', 'test-client')
                self.assertEqual(OU.load_fish_token()['refresh_token'], 'rotated')

    def test_fish_rejected_refresh_clears_token(self):
        for status in (400, 401, 403):
            with self.subTest(status=status):
                self.expired_fish()
                response = OU.requests.Response()
                response.status_code = status
                with patch.object(OU, 'refresh_fish_token', side_effect=OU.requests.HTTPError(
                        'invalid_grant', response=response)):
                    self.assertIsNone(OU.get_fish_access_token())
                self.assertFalse(Path(OU.FISH_TOKEN_FILE).exists())

    def test_fish_temporary_http_errors_keep_refresh_token(self):
        for status in (408, 425, 429, 500, 503):
            with self.subTest(status=status):
                self.expired_fish()
                before = Path(OU.FISH_TOKEN_FILE).read_bytes()
                response = OU.requests.Response()
                response.status_code = status
                with patch.object(OU, 'refresh_fish_token', side_effect=OU.requests.HTTPError(
                        'temporary upstream error', response=response)):
                    self.assertIsNone(OU.get_fish_access_token())
                self.assertEqual(Path(OU.FISH_TOKEN_FILE).read_bytes(), before)

    def test_fish_storage_failure_is_not_treated_as_refresh_rejection(self):
        self.expired_fish()
        before = Path(OU.FISH_TOKEN_FILE).read_bytes()
        with patch.object(OU, 'refresh_fish_token', return_value={
                'access_token': 'new', 'refresh_token': 'rotated', 'expires_in': 3600}), \
                patch.object(OU, 'save_fish_token', side_effect=OSError('disk unavailable')), \
                patch.object(OU, 'clear_fish_token') as clear:
            with self.assertRaisesRegex(OSError, 'disk unavailable'):
                OU.get_fish_access_token()
        clear.assert_not_called()
        self.assertEqual(Path(OU.FISH_TOKEN_FILE).read_bytes(), before)

    def test_fish_unexpired_token_avoids_refresh(self):
        OU.save_fish_token({'access_token': 'valid', 'refresh_token': 'keep', 'expires_in': 3600})
        with patch.object(OU, 'refresh_fish_token') as refresh:
            self.assertEqual(OU.get_fish_access_token(), 'valid')
        refresh.assert_not_called()

    def test_lxns_save_does_not_mutate_flat_or_nested_response(self):
        for response in (
                {'access_token': 'new', 'expires_in': 3600},
                {'success': True, 'data': {'access_token': 'new', 'expires_in': 3600}}):
            with self.subTest(response=response):
                before = copy.deepcopy(response)
                OU.save_lxns_token(response, 'test-client')
                self.assertEqual(response, before)
                persisted = OU.load_lxns_token()
                self.assertEqual(persisted['access_token'], 'new')
                self.assertEqual(persisted['client_id'], 'test-client')
                self.assertGreater(persisted['expires_at'], persisted['saved_at'])
                self.assertNotIn('data', persisted)

    def test_lxns_nested_refresh_returns_access_and_keeps_refresh_compatibility(self):
        for refresh_fields, expected in (
                ({}, 'keep-refresh'), ({'refresh_token': None}, 'keep-refresh'),
                ({'refresh_token': ''}, 'keep-refresh'), ({'refresh_token': 'rotated'}, 'rotated')):
            with self.subTest(refresh_fields=refresh_fields):
                self.expired_lxns()
                response = {'success': True, 'data': {
                    'access_token': 'new', 'expires_in': 3600, **refresh_fields}}
                before = copy.deepcopy(response)
                with patch.object(OU, 'refresh_lxns_token', return_value=response):
                    self.assertEqual(OU.get_lxns_access_token(), 'new')
                self.assertEqual(response, before)
                persisted = OU.load_lxns_token()
                self.assertEqual(persisted['access_token'], 'new')
                self.assertEqual(persisted['refresh_token'], expected)
                self.assertEqual(persisted['client_id'], 'test-client')

    def test_lxns_loads_old_nested_token_file(self):
        Path(OU.LXNS_TOKEN_FILE).write_text(json.dumps({
            'client_id': 'test-client', 'data': {'access_token': 'old', 'refresh_token': 'keep'}}),
            encoding='utf-8')
        self.assertEqual(OU.load_lxns_token(), {
            'client_id': 'test-client', 'access_token': 'old', 'refresh_token': 'keep'})

    def test_lxns_transport_failure_still_keeps_token(self):
        self.expired_lxns()
        before = Path(OU.LXNS_TOKEN_FILE).read_bytes()
        with patch.object(OU, 'refresh_lxns_token', side_effect=OU.requests.Timeout('timeout')):
            self.assertIsNone(OU.get_lxns_access_token())
        self.assertEqual(Path(OU.LXNS_TOKEN_FILE).read_bytes(), before)


class BilibiliDownloadIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name)
        self.flv = False
        self.downloads = []

        def make_video(bvid, credential):
            return types.SimpleNamespace(get_download_url=AsyncMock(return_value={'bvid': bvid}))

        def make_detector(data):
            return types.SimpleNamespace(bvid=data['bvid'], check_flv_mp4_stream=lambda: self.flv)

        def streams(detector, high_res):
            return [types.SimpleNamespace(url=f'{detector.bvid}/video'),
                    types.SimpleNamespace(url=f'{detector.bvid}/audio')]

        for target, name, replacement in (
                (VC.video, 'Video', make_video),
                (VC.video, 'VideoDownloadURLDataDetecter', make_detector),
                (VC, '_detect_bili_streams', streams),
                (VC, 'download_url_from_bili', self.download),
                (VC, 'merge_streams', self.merge)):
            handle = patch.object(target, name, replacement)
            handle.start()
            self.addCleanup(handle.stop)

    async def download(self, url, out, info, **kwargs):
        self.assertFalse(Path(out).exists(), 'new downloads must not inherit another task partial')
        self.downloads.append((url, Path(out)))
        await asyncio.sleep(0)
        Path(out).write_bytes(url.encode())

    @staticmethod
    def merge(inputs, output):
        Path(output).write_bytes(b'|'.join(Path(source).read_bytes() for source in inputs))
        return None

    async def run_download(self, bvid, name):
        await VC.bilibili_download(bvid, None, name, str(self.output))

    async def test_old_fixed_partials_are_ignored_and_success_dirs_cleaned(self):
        fixed = ['flv_temp.flv', 'video_temp.m4s', 'audio_temp.m4s']
        for filename in fixed:
            (self.output / filename).write_bytes(b'other-video-partial')
        for flv in (False, True):
            self.flv = flv
            await self.run_download('BVnew', f'clip-{flv}')
            content = (self.output / f'clip-{flv}.mp4').read_bytes()
            self.assertEqual(content, b'BVnew/video' if flv else b'BVnew/video|BVnew/audio')
        for filename in fixed:
            self.assertEqual((self.output / filename).read_bytes(), b'other-video-partial')
        self.assertFalse(list(self.output.glob('.bili-*')))
        self.assertTrue(all(path.is_absolute() for _, path in self.downloads))

    async def test_failed_partial_is_retained_and_next_video_starts_separately(self):
        failed_paths = []

        async def fail(url, out, info, **kwargs):
            Path(out).write_bytes(b'first-video-partial')
            failed_paths.append(Path(out))
            raise VC.httpx.ReadError('interrupted')

        with patch.object(VC, 'download_url_from_bili', fail):
            with self.assertRaises(VC.UserFacingDownloadError) as raised:
                await self.run_download('BVfirst', 'first')
        partial = failed_paths[0]
        self.assertIn(str(partial.parent), str(raised.exception))
        self.assertEqual(partial.read_bytes(), b'first-video-partial')
        await self.run_download('BVsecond', 'second')
        self.assertEqual((self.output / 'second.mp4').read_bytes(), b'BVsecond/video|BVsecond/audio')
        self.assertNotEqual(partial.parent, self.downloads[0][1].parent)
        self.assertEqual(partial.read_bytes(), b'first-video-partial')

    async def test_merge_failures_keep_stashed_streams_and_their_paths(self):
        for flv in (False, True):
            with self.subTest(flv=flv):
                self.flv = flv
                with patch.object(VC, 'merge_streams', return_value='mux failed'):
                    with self.assertRaises(VC.UserFacingDownloadError) as raised:
                        await self.run_download('BVbad', f'bad-{flv}')
                self.assertIn('mux failed', str(raised.exception))
                latest_dir = self.downloads[-1][1].parent
                kept = list(latest_dir.glob(f'failed_bad-{flv}_*'))
                self.assertEqual(len(kept), 1 if flv else 2)
                for path in kept:
                    self.assertIn(str(path), str(raised.exception))
                    self.assertGreater(path.stat().st_size, 0)
                self.assertFalse((self.output / f'bad-{flv}.mp4').exists())

    async def test_concurrent_downloads_use_separate_dirs(self):
        await asyncio.gather(self.run_download('BVone', 'one'), self.run_download('BVtwo', 'two'))
        dirs = {bvid: {path.parent for url, path in self.downloads if url.startswith(bvid + '/')}
                for bvid in ('BVone', 'BVtwo')}
        self.assertEqual(len(dirs['BVone']), 1)
        self.assertEqual(len(dirs['BVtwo']), 1)
        self.assertTrue(dirs['BVone'].isdisjoint(dirs['BVtwo']))
        for name, bvid in (('one', 'BVone'), ('two', 'BVtwo')):
            self.assertEqual((self.output / f'{name}.mp4').read_bytes(),
                             f'{bvid}/video|{bvid}/audio'.encode())
        self.assertFalse(list(self.output.glob('.bili-*')))

    async def test_real_stream_downloader_keeps_partial_for_retry_range(self):
        class Response:
            def __init__(self, status, content, interrupted=False):
                self.status_code = status
                self.headers = {'content-length': '6' if status == 200 else '3'}
                self.content = content
                self.interrupted = interrupted

            def raise_for_status(self):
                pass

            async def aiter_bytes(self, chunk_size):
                yield self.content
                if self.interrupted:
                    raise VC.httpx.ReadError('interrupted after partial write')

        client = types.SimpleNamespace(get=AsyncMock(side_effect=[
            Response(200, b'abc', interrupted=True), Response(206, b'def')]))
        # Special methods must be defined on the type for async with.
        class ClientContext:
            async def __aenter__(self):
                return client

            async def __aexit__(self, *exc):
                return False

        out = self.output / 'retry.m4s'
        # Restore the real function hidden by this class's download stub.
        real_download = self.real_stream_downloader
        with patch.object(VC.httpx, 'AsyncClient', return_value=ClientContext()), \
                patch.object(VC.asyncio, 'sleep', new=AsyncMock()):
            await real_download('offline-url', str(out), 'test', max_retries=2)
        self.assertEqual(out.read_bytes(), b'abcdef')
        requests = client.get.await_args_list
        self.assertNotIn('Range', requests[0].kwargs['headers'])
        self.assertEqual(requests[1].kwargs['headers']['Range'], 'bytes=3-')

    real_stream_downloader = staticmethod(VC.download_url_from_bili)


class OpedMarkerSaveTests(unittest.TestCase):
    def test_parser_keeps_legacy_none_semantics(self):
        for text in ('', 'ordinary text', '[Chorus] text'):
            self.assertEqual(PU.parse_oped_text_markers(text), (text, None))

    def test_last_marker_removal_clears_controlled_flags(self):
        for previous in ('[静音]旧文本', '[无底图]旧文本', '[静音,无底图]旧文本', '【静音、无底图】'):
            with self.subTest(previous=previous):
                item = {'text': 'new text', 'no_sound': True, 'no_overlay': True}
                PU.apply_oped_text_markers(item, previous)
                self.assertFalse(item['no_sound'])
                self.assertFalse(item['no_overlay'])
                self.assertEqual(item['text'], 'new text')

    def test_remaining_marker_and_legacy_explicit_flags(self):
        item = {'text': '[无底图]new text', 'no_sound': True, 'no_overlay': False}
        PU.apply_oped_text_markers(item, '[静音,无底图]old')
        self.assertFalse(item['no_sound'])
        self.assertTrue(item['no_overlay'])
        legacy = {'text': 'new text', 'no_sound': True, 'no_overlay': True}
        PU.apply_oped_text_markers(legacy, 'old text without markers')
        self.assertTrue(legacy['no_sound'])
        self.assertTrue(legacy['no_overlay'])

    def test_widget_multiple_fragment_reruns_compare_persisted_text(self):
        source = REPO / 'st_pages' / '5_Edit_OpEd_Content.py'
        tree = ast.parse(source.read_text(encoding='utf-8'), filename=str(source))
        node = next(it for it in tree.body if isinstance(it, ast.FunctionDef)
                    and it.name == 'edit_context_widget')
        node.decorator_list = []
        module = ast.Module(body=[node], type_ignores=[])
        for previous, expected in (('[静音,无底图]old', False), ('legacy text', True)):
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'config.json'
                save_config(str(path), {'intro': [{'id': 'intro_1', 'text': previous,
                    'duration': 10, 'no_sound': True, 'no_overlay': True}]})
                config = load_config(str(path))
                st = types.SimpleNamespace(session_state={}, save_pressed=False, text='edit 1')
                st.container = st.expander = lambda *a, **k: contextlib.nullcontext()
                st.columns = lambda n, **k: [contextlib.nullcontext() for _ in range(n)]
                st.text_area = lambda *a, **k: st.text
                st.number_input = lambda *a, **k: k['value']
                st.button = lambda *a, **k: st.save_pressed and k.get('key') == 'save_intro'
                st.subheader = st.divider = st.toast = Mock()
                st.error = Mock()
                namespace = {'st': st, 'load_config': load_config, 'save_config': save_config,
                             'apply_oped_text_markers': PU.apply_oped_text_markers}
                exec(compile(module, str(source), 'exec'), namespace)
                widget = namespace['edit_context_widget']
                for text in ('edit 1', 'edit 2', 'final edit'):
                    st.text = text
                    widget('intro', config, str(path))
                    self.assertEqual(load_config(str(path))['intro'][0]['text'], previous)
                self.assertEqual(config['intro'][0]['text'], 'final edit')
                st.save_pressed = True
                widget('intro', config, str(path))
                st.error.assert_not_called()
                saved = load_config(str(path))['intro'][0]
                self.assertEqual(saved['text'], 'final edit')
                self.assertEqual(saved['no_sound'], expected)
                self.assertEqual(saved['no_overlay'], expected)


if __name__ == '__main__':
    unittest.main(verbosity=2)
