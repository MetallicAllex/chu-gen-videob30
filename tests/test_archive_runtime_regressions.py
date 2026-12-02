"""存档隔离与便携启动回归：runtime/python.exe tests/test_archive_runtime_regressions.py。"""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from utils import PathUtils as PU


def load_symbol(relative_path, name, namespace):
    path = REPO / relative_path
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]


class State(dict):
    __getattr__ = dict.__getitem__
    __setattr__ = dict.__setitem__


class FakeStreamlit:
    def __init__(self):
        self.session_state = State(save_id="previous-save", data_updated_step1=True)
        self.errors = []

    def spinner(self, *args, **kwargs):
        return nullcontext()

    def expander(self, *args, **kwargs):
        return nullcontext(self)

    def code(self, *args, **kwargs):
        pass

    def toast(self, *args, **kwargs):
        pass

    def error(self, message, **kwargs):
        self.errors.append(message)


class TemporaryArchiveTests(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory(prefix="chugen-archive-regression-")
        self.old_cwd = os.getcwd()
        os.chdir(self.box.name)
        self.clock = patch.object(PU, "datetime")
        self.fixed_clock = self.clock.start()
        self.fixed_clock.now.return_value = datetime(2026, 12, 2, 12, 34, 56)

    def tearDown(self):
        self.clock.stop()
        os.chdir(self.old_cwd)
        self.box.cleanup()

    def test_paths_reject_traversal_absolute_and_windows_invalid_names(self):
        invalid = ("", " ", ".", "..", "../other", "a/b", "a\\b", "/root", "\\root",
                   "C:\\tmp", "C:relative", "\\\\server\\share", "name.", "name ",
                   "CON", "NUL.txt", "COM9", "LPT1.log", "a\x00b")
        for name in invalid:
            with self.subTest(name=name), self.assertRaises(ValueError):
                PU.get_user_base_dir(name)
        self.assertFalse(Path("b30_datas").exists())

    def test_legal_unicode_display_name_is_preserved(self):
        name = "玩家 名前.测试 🌟"
        self.assertEqual(PU.validate_username(name), name)
        self.assertEqual(PU.get_user_base_dir(name), os.path.join("b30_datas", name))

    def test_resolved_user_directory_cannot_escape_root(self):
        root = str(Path("b30_datas").resolve())
        escaped = str(Path("outside").resolve())
        with patch.object(PU.os.path, "realpath", side_effect=[root, escaped]):
            with self.assertRaisesRegex(ValueError, "b30_datas"):
                PU.get_user_base_dir("linked-user")

    @unittest.skipUnless(os.name == 'nt', 'Windows extended paths')
    def test_windows_extended_paths_and_normal_paths_share_the_same_root(self):
        roots = ((r'C:\data\b30_datas', r'\\?\C:\data\b30_datas\tester'),
                 (r'\\server\share\b30_datas', r'\\?\UNC\server\share\b30_datas\tester'))
        for root, child in roots:
            with self.subTest(root=root), patch.object(PU.os.path, 'realpath', side_effect=[root, child]):
                self.assertEqual(PU.get_user_base_dir('tester'), os.path.join('b30_datas', 'tester'))

    def test_version_path_rejects_non_save_directory(self):
        for save_id in ("..", "../outside", "C:\\outside", "20261202_123456\n", None):
            if save_id is None:
                self.assertTrue(PU.get_user_version_dir("tester").endswith("20261202_123456"))
            else:
                with self.subTest(save_id=save_id), self.assertRaises(ValueError):
                    PU.get_user_version_dir("tester", save_id)

    def make_existing_save(self):
        existing_id, existing = PU.create_new_save("tester")
        PU.save_config(existing['data_file'], [{"id": 42, "text": "keep"}])
        return existing_id, existing

    def test_same_second_collision_reserves_new_directory(self):
        existing_id, existing = self.make_existing_save()
        next_id, next_paths = PU.create_new_save("tester")
        self.assertEqual(existing_id, "20261202_123456")
        self.assertEqual(next_id, "20261202_123457")
        self.assertTrue(Path(next_paths['data_file']).parent.is_dir())
        self.assertEqual(PU.load_config(existing['data_file']), [{"id": 42, "text": "keep"}])
        self.assertEqual(PU.get_user_versions("tester"), [next_id, existing_id])

    def test_concurrent_same_second_creators_do_not_share_directories(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: PU.create_new_save("tester"), range(8)))
        self.assertEqual(len({save_id for save_id, _ in results}), 8)
        self.assertEqual(len(PU.get_user_versions("tester")), 8)

    def execute_creation_button(self, label, **overrides):
        page = REPO / "st_pages" / "1_Setup_Achivments.py"
        tree = ast.parse(page.read_text(encoding="utf-8-sig"), filename=str(page))
        node = next(node for node in ast.walk(tree) if isinstance(node, ast.If)
                    and isinstance(node.test, ast.Call)
                    and isinstance(node.test.func, ast.Attribute)
                    and node.test.func.attr == "button" and node.test.args
                    and isinstance(node.test.args[0], ast.Constant)
                    and node.test.args[0].value == label)
        fake_st = FakeStreamlit()
        namespace = {"os": os, "st": fake_st, "username": "tester", "data_type": "全都要",
                     "raw_data": {"best": [{}], "new": [{}]}, "create_new_save": PU.create_new_save,
                     "save_config": PU.save_config, "traceback": __import__("traceback"),
                     "bind_archive_state": PU.bind_archive_state}
        load_symbol("st_pages/1_Setup_Achivments.py", "_discard_save_dir", namespace)
        namespace.update(overrides)
        exec(compile(ast.Module(body=node.body, type_ignores=[]), str(page), "exec"), namespace)
        return fake_st

    def test_failed_external_import_removes_only_its_new_directory(self):
        existing_id, existing = self.make_existing_save()
        def fail(*args):
            raise ValueError("invalid imported record")
        fake_st = self.execute_creation_button("解析并创建存档", _process_b50_data=fail)
        self.assertEqual(PU.get_user_versions("tester"), [existing_id])
        self.assertEqual(PU.load_config(existing['data_file']), [{"id": 42, "text": "keep"}])
        self.assertEqual(fake_st.session_state.save_id, "previous-save")

    def test_empty_filter_result_preserves_previous_active_archive(self):
        existing_id, existing = self.make_existing_save()
        _, new_paths = PU.create_new_save('tester')
        fake_st = FakeStreamlit()
        empty_filter = type('EmptyFilterResult', (Exception,), {})
        namespace = {'os': os, 'st': fake_st, 'EmptyFilterResult': empty_filter,
                     'get_user_base_dir': PU.get_user_base_dir, 'load_config': PU.load_config}
        load_symbol('st_pages/1_Setup_Achivments.py', '_discard_save_dir', namespace)
        update = load_symbol('st_pages/1_Setup_Achivments.py', 'update_b50', namespace)
        def fail(*args):
            raise empty_filter('no matches')
        self.assertIsNone(update(fail, 'tester', new_paths, {}))
        self.assertEqual(PU.get_user_versions('tester'), [existing_id])
        self.assertEqual(PU.load_config(existing['data_file']), [{'id': 42, 'text': 'keep'}])
        self.assertEqual(fake_st.session_state.save_id, 'previous-save')

    def test_failed_blank_save_write_preserves_existing_save(self):
        existing_id, existing = self.make_existing_save()
        def fail(*args):
            raise OSError("disk write failed")
        fake_st = self.execute_creation_button("新建空白存档", save_config=fail)
        self.assertEqual(PU.get_user_versions("tester"), [existing_id])
        self.assertEqual(PU.load_config(existing['data_file']), [{"id": 42, "text": "keep"}])
        self.assertEqual(fake_st.session_state.save_id, "previous-save")
        self.assertTrue(fake_st.errors)


class ArchiveSessionTests(unittest.TestCase):
    def test_changed_save_or_username_drops_old_data_and_widget_drafts(self):
        for next_owner in (("A", "20261202_123457"), ("B", "20261202_123456")):
            state = {"archive_state_owner": ("A", "20261202_123456"),
                     "editing_b50_data": [{"id": 1}], "viewing_b50_data": [{"id": 1}],
                     "editing_b50_data_owner": ("A", "20261202_123456"),
                     "processed_data": [{"id": 1}], "data_editor": {"edited_rows": {0: {}}},
                     "csv_preview": {"rows": [1]}, "sort_signature": "old-sort",
                     "text_1_0": "old comment", "start_sec_1_0": 15, "e_sc_0": 1000000,
                     "version_ref": "CN", "current_index": 40,
                     "editing_data_loaded": True, "editing_enabled": True, "viewing_data_loaded": True,
                     "music_data_started": True, "oauth_client_id": "keep-global-config"}
            self.assertTrue(PU.bind_archive_state(state, *next_owner))
            for stale in ("editing_b50_data", "editing_b50_data_owner", "viewing_b50_data",
                          "processed_data", "data_editor", "csv_preview", "sort_signature", "text_1_0",
                          "start_sec_1_0", "e_sc_0", "version_ref"):
                self.assertNotIn(stale, state)
            self.assertEqual(state['archive_state_owner'], next_owner)
            self.assertEqual(state['current_index'], 0)
            self.assertFalse(state['editing_data_loaded'])
            self.assertFalse(state['editing_enabled'])
            self.assertFalse(state['viewing_data_loaded'])
            self.assertTrue(state['music_data_started'])
            self.assertEqual(state['oauth_client_id'], "keep-global-config")

    def test_same_archive_preserves_unsaved_work(self):
        state = {"archive_state_owner": ("A", "same-save"), "text_1_0": "unsaved",
                 "editing_b50_data": [{"id": 1}], "current_index": 5}
        before = deepcopy(state)
        self.assertFalse(PU.bind_archive_state(state, "A", "same-save"))
        self.assertEqual(state, before)

    def test_unowned_historic_cache_is_invalidated(self):
        state = {"editing_b50_data": [{"id": 1}], "editing_enabled": True}
        PU.bind_archive_state(state, "B", "new-save")
        self.assertNotIn("editing_b50_data", state)
        self.assertFalse(state['editing_enabled'])

    def test_index_is_written_back_for_short_negative_and_empty_lists(self):
        for old_index, count, expected in ((40, 10, 9), (-3, 10, 0), (8, 0, 0), (2, 10, 2)):
            state = {"current_index": old_index}
            self.assertEqual(PU.clamp_current_index(state, count), expected)
            self.assertEqual(state['current_index'], expected)


class VideoSelectionMergeTests(unittest.TestCase):
    def test_additions_and_removals_preserve_matching_song_difficulty(self):
        merge = load_symbol("utils/DataUtils.py", "merge_b50_data", {})
        selected = {"video_id": "selected-video"}
        old = [{"id": 1, "level_index": 3, "video_info_list": [selected], "video_info_match": selected},
               {"id": 2, "level_index": 3}, {"id": 1, "level_index": 4}]
        for new in ([{"id": 1, "level_index": 3}],
                    [{"id": 1, "level_index": 3}, {"id": 3, "level_index": 4},
                     {"id": 4, "level_index": 3}, {"id": 5, "level_index": 3}]):
            merged, _ = merge(deepcopy(new), deepcopy(old))
            self.assertEqual(merged[0]['video_info_match'], selected)
            self.assertEqual(merged[0]['video_info_list'], [selected])
            for row in merged[1:]:
                self.assertEqual(row['video_info_list'], [])
                self.assertEqual(row['video_info_match'], {})


class PortableRuntimeTests(unittest.TestCase):
    def test_preflight_selects_pth_from_interpreter_major_and_minor(self):
        spec = importlib.util.spec_from_file_location("archive_test_bootstrap", REPO / "runtime_bootstrap.py")
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        with tempfile.TemporaryDirectory(prefix="chugen-runtime-regression-") as directory:
            root = Path(directory)
            runtime = root / "runtime"
            runtime.mkdir()
            executable = runtime / "python.exe"
            executable.touch()
            (root / "st_app.py").touch()
            # Fake minor verifies filename selection only, without claiming support for that Python version.
            with patch.object(bootstrap.sys, "executable", str(executable)), patch.object(
                    bootstrap.sys, "version_info", types.SimpleNamespace(major=3, minor=99)):
                (runtime / "python312._pth").write_text(".\n", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "_pth"):
                    bootstrap.preflight(root)
                (runtime / "python399._pth").write_text(".\nimport site\n", encoding="utf-8")
                modules = {name: types.ModuleType(name) for name in
                           ("_distutils_hack", "setuptools", "streamlit", "openpyxl")}
                with patch.dict(sys.modules, modules), patch.object(
                        importlib.util, "find_spec", return_value=types.SimpleNamespace(
                            origin=str(runtime / "fake-module.py"))):
                    bootstrap.preflight(root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
