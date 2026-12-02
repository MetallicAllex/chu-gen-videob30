"""真实页面的存档切换/索引回归；仅使用系统临时存档，不读写用户成绩。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from streamlit.testing.v1 import AppTest
from utils import PathUtils as PU

SAVE_A = "20261203_000001"
SAVE_B = "20261203_000002"


def record(label):
    return {
        "clip_id": "Best_1", "id": 1, "song_name": label, "artist": "test",
        "level_cn": 8.0, "level_jp": 8.0, "level_int": None,
        "level": 8.0, "level_next": 8.0, "level_index": 3,
        "score": 1000000, "rating": 8.0, "full_combo": None,
        "full_chain": None, "play_count": 1,
    }


class ArchivePageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chugen-archive-ui-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.old_cwd = os.getcwd()
        self.addCleanup(os.chdir, self.old_cwd)
        os.chdir(self.root)
        music_dir = self.root / "music_datasets"
        music_dir.mkdir()
        for name in ("all_music_infos.json", "jp_songs_info.json", "intl_songs_info.json"):
            (music_dir / name).write_text("[]", encoding="utf-8")
        for user, save_id, label in (("alice", SAVE_A, "A"),
                                     ("alice", SAVE_B, "B"),
                                     ("bob", SAVE_A, "Bob")):
            paths = PU.get_data_paths(user, save_id)
            Path(paths["data_file"]).parent.mkdir(parents=True)
            for key in ("data_file", "config_bi", "config_yt"):
                Path(paths[key]).write_text(json.dumps([record(label)]), encoding="utf-8")

    def app(self, page, user="alice", save_id=SAVE_A):
        app = AppTest.from_file(str(REPO / "st_pages" / page), default_timeout=45)
        app.session_state["username"] = user
        app.session_state["save_id"] = save_id
        app.session_state["downloader_type"] = "bilibili"
        return app

    def run_page(self, app):
        app.run()
        self.assertFalse(app.exception, [e.value for e in app.exception])

    def click(self, app, label):
        next(button for button in app.button if button.label == label).click()
        self.run_page(app)

    def test_edit_page_rebinds_after_management_page_changes_archive(self):
        for user, save_id, expected in (("alice", SAVE_B, "B"),
                                        ("bob", SAVE_A, "Bob")):
            with self.subTest(user=user, save_id=save_id):
                app = self.app("Make_Custom_Save.py")
                self.run_page(app)
                self.click(app, "加载数据")
                self.assertEqual(app.session_state["editing_b50_data"][0]["song_name"], "A")
                self.click(app, "解锁")
                app.session_state["editing_b50_data"][0]["song_name"] = "UNSAVED A"
                # 模拟从管理页或其它页面切档，编辑页自己的切档按钮不会执行。
                app.session_state["username"] = user
                app.session_state["save_id"] = save_id
                self.run_page(app)
                self.assertFalse(app.session_state["editing_data_loaded"])
                self.assertFalse(app.session_state["editing_enabled"])
                self.click(app, "加载数据")
                self.assertEqual(app.session_state["editing_b50_data"][0]["song_name"], expected)
                self.assertFalse(any("加载数据失败" in e.value for e in app.error),
                                 [e.value for e in app.error])
                self.click(app, "解锁")
                self.click(app, "保存修改")
                for name, archive, label in (("alice", SAVE_A, "A"),
                                             (user, save_id, expected)):
                    stored = PU.load_config(PU.get_data_paths(name, archive)["data_file"])
                    self.assertEqual(stored[0]["song_name"], label)

    def video_config(self, count):
        paths = PU.get_data_paths("alice", SAVE_A)
        clips = []
        for index in range(count):
            clips.append({**record(f"Clip {index}"), "clip_id": f"Best_{index + 1}",
                          "main_image": "", "video": "", "text": "",
                          "start": 0, "end": 3, "duration": 3})
        PU.save_config(paths["video_config"], {"intro": [], "main": clips, "ending": []})

    def test_video_page_clamps_stale_and_negative_indexes(self):
        self.video_config(2)
        app = self.app("4_Edit_Video_Content.py")
        self.run_page(app)
        for index, expected in ((40, 1), (-4, 0)):
            app.session_state["current_index"] = index
            self.run_page(app)
            self.assertEqual(app.session_state["current_index"], expected)
        self.video_config(1)
        app.session_state["current_index"] = 40
        self.run_page(app)
        self.assertEqual(app.session_state["current_index"], 0)

    def test_video_page_handles_empty_main_without_indexing_first_clip(self):
        self.video_config(0)
        app = self.app("4_Edit_Video_Content.py")
        app.session_state["current_index"] = 40
        self.run_page(app)


if __name__ == "__main__":
    unittest.main(verbosity=2)
