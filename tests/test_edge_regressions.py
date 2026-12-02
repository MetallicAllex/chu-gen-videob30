import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from typing import Optional
from unittest.mock import patch

from utils.FilterUtils import _in_range, _loose_eq, _num


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_ast_symbol(relative_path, name, namespace):
    path = os.path.join(REPO, relative_path)
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    node = next(item for item in tree.body
                if isinstance(item, (ast.FunctionDef, ast.ClassDef)) and item.name == name)
    module = ast.Module(body=[node], type_ignores=[])
    exec(compile(module, path, "exec"), namespace)
    return namespace[name]


class FilterNumericEdgeTests(unittest.TestCase):
    def test_bool_is_not_treated_as_number(self):
        self.assertIsNone(_num(True))
        self.assertIsNone(_num(False))
        self.assertIsNone(_in_range(True, (0, 2)))
        self.assertFalse(_loose_eq(True, 1))

    def test_numeric_strings_still_work(self):
        self.assertEqual(_num("12.5"), 12.5)
        self.assertTrue(_in_range("12.5", (10, 20)))
        self.assertTrue(_loose_eq("23000", 23000))


class ConfigAtomicWriteTests(unittest.TestCase):
    def test_save_config_round_trip_and_temp_cleanup(self):
        streamlit_stub = types.ModuleType("streamlit")
        streamlit_stub.cache_data = lambda *args, **kwargs: (lambda fn: fn)
        moviepy_stub = types.ModuleType("moviepy")
        moviepy_stub.VideoFileClip = object
        yaml_stub = types.ModuleType("yaml")

        with patch.dict(sys.modules, {
            "streamlit": streamlit_stub,
            "moviepy": moviepy_stub,
            "yaml": yaml_stub,
        }):
            from utils.PathUtils import save_config

        with tempfile.TemporaryDirectory() as directory:
            config_path = os.path.join(directory, "config.json")
            payload = {"name": "测试", "items": [1, 2, 3]}
            save_config(config_path, payload)

            with open(config_path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), payload)
            self.assertFalse(any(name.startswith(".config-") for name in os.listdir(directory)))


class CacheBoundTests(unittest.TestCase):
    def test_cache_put_evicts_oldest_and_refreshes_key(self):
        cache_put = _load_ast_symbol(
            os.path.join("utils", "Quadrants", "RenderIO.py"), "_cache_put", {})
        cache = {}
        for index in range(600):
            cache_put(cache, index, index, limit=512)
        self.assertEqual(len(cache), 512)
        self.assertNotIn(0, cache)
        self.assertIn(599, cache)
        cache_put(cache, 100, "fresh", limit=512)
        cache_put(cache, 600, 600, limit=512)
        self.assertIn(100, cache)
        self.assertNotIn(1, cache)


class AtomicRestoreTests(unittest.TestCase):
    def test_restore_copies_then_replaces_and_cleans_temp(self):
        restore = _load_ast_symbol(
            os.path.join("st_pages", "Custom_Video_Style.py"),
            "_atomic_restore_file",
            {"os": os, "shutil": shutil, "tempfile": tempfile},
        )
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "backup.bin")
            target = os.path.join(directory, "current.bin")
            with open(source, "wb") as handle:
                handle.write(b"new")
            with open(target, "wb") as handle:
                handle.write(b"old")
            restore(source, target)
            with open(target, "rb") as handle:
                self.assertEqual(handle.read(), b"new")
            self.assertFalse(any(name.startswith(".restore-") for name in os.listdir(directory)))


class _FakeStdin:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeProcess:
    def __init__(self):
        self.stdin = _FakeStdin()
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode


class FFmpegWriterFinalizationTests(unittest.TestCase):
    def _writer(self, directory):
        namespace = {
            "os": os,
            "subprocess": subprocess,
            "threading": threading,
            "Optional": Optional,
            "np": types.SimpleNamespace(ndarray=object),
            "retry_on_lock": lambda action, **kwargs: action(),
        }
        writer_type = _load_ast_symbol(
            os.path.join("utils", "Quadrants", "RenderIO.py"), "FFmpegWriter", namespace)
        writer = writer_type.__new__(writer_type)
        writer._finalize_lock = threading.Lock()
        writer._finalized = False
        writer._discarded = False
        writer.process = _FakeProcess()
        writer._tmp_output_path = os.path.join(directory, "clip.quadtmp")
        writer._final_output_path = os.path.join(directory, "clip.mp4")
        writer._stderr_tail = []
        return writer

    def test_close_then_discard_keeps_final_output(self):
        with tempfile.TemporaryDirectory() as directory:
            writer = self._writer(directory)
            with open(writer._tmp_output_path, "wb") as handle:
                handle.write(b"complete")
            writer.process.returncode = 0
            writer.close()
            writer.discard()
            with open(writer._final_output_path, "rb") as handle:
                self.assertEqual(handle.read(), b"complete")
            self.assertFalse(os.path.exists(writer._tmp_output_path))
            self.assertFalse(writer._discarded)

    def test_discard_then_close_raises_and_removes_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            writer = self._writer(directory)
            with open(writer._tmp_output_path, "wb") as handle:
                handle.write(b"partial")
            writer.discard()
            self.assertTrue(writer.process.terminated)
            self.assertFalse(os.path.exists(writer._tmp_output_path))
            with self.assertRaises(RuntimeError):
                writer.close()


if __name__ == "__main__":
    unittest.main()
