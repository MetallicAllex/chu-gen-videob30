"""下载合并与选流的离线回归。跑法：python tests/test_ffmpeg_merge.py

覆盖 v1.2.6 之后的三类修复：合并失败不再被伪装成成功、高分辨率不再选到封不进 mp4 的杜比流、
ffmpeg 解析不再依赖当前工作目录。素材全部 lavfi 自合成，不碰网络也不需要已下载的谱面视频。
"""
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from support import REPO, check, ffmpeg_available, find_ffmpeg, make_media, probe_streams, sandbox, summary

if not ffmpeg_available():
    print("SKIP  没找到可用的 ffmpeg（应用根目录或 PATH），合并类测试无法运行")
    sys.exit(0)

import utils.video_crawler as VC
from bilibili_api import video as bili_video

work = sandbox()

# ── A. 成功路径 ───────────────────────────────────────────────────────
make_media(work)
os.chdir(work)
out = os.path.abspath("2594-MASTER.mp4")
reason = VC.merge_streams(["video_temp.m4s", "audio_temp.m4s"], out)
check("A1 成功时返回 None", reason is None, str(reason))
check("A2 产物存在且非零", os.path.isfile(out) and os.path.getsize(out) > 0)
check("A3 没有 .part 残留", not os.path.exists(out + ".part"))
check("A4 产物有视频+音频两条轨", probe_streams(out) == ["audio", "video"], str(probe_streams(out)))

# ── B. 失败路径：把 ffmpeg 的真实原因透传出来 ──────────────────────────
bad = os.path.join(work, "garbage.m4s")
with open(bad, "wb") as f:
    f.write(b"\x00\x00\x00\x20ftypisom" + os.urandom(4096))
bad_out = os.path.join(work, "bad.mp4")
reason = VC.merge_streams([bad, bad], bad_out)
check("B1 失败时返回原因字符串", isinstance(reason, str) and len(reason) > 0, str(reason)[:70])
check("B2 原因里带 ffmpeg 的真实报错", bool(reason) and "invalid" in reason.lower(), str(reason)[:90])
check("B3 失败不留半成品 .part", not os.path.exists(bad_out + ".part"))
check("B4 失败不产出目标文件", not os.path.exists(bad_out))

# ── C. 失败时保留现场，供手工复现 ─────────────────────────────────────
open("video_temp.m4s", "wb").write(b"x")
kept = VC.stash_failed_streams(["video_temp.m4s", "missing.m4s"], "1094-MASTER")
check("C1 输入流改名保留", os.path.exists("failed_1094-MASTER_video_temp.m4s"), str(kept))
check("C2 原名不再占用", not os.path.exists("video_temp.m4s"))
check("C3 不存在的输入不报错", kept == ["failed_1094-MASTER_video_temp.m4s"], str(kept))

# 下载路径现在统一传绝对路径：现场必须留在输入同目录，不能拼成相对名跑到用户启动目录去
stash_dir = os.path.join(work, "stash_abs")
os.makedirs(stash_dir, exist_ok=True)
abs_in = os.path.join(stash_dir, "audio_temp.m4s")
open(abs_in, "wb").write(b"y")
kept_abs = VC.stash_failed_streams([abs_in], "1094-MASTER")
check("C4 绝对输入留在同目录",
      kept_abs == [os.path.join(stash_dir, "failed_1094-MASTER_audio_temp.m4s")]
      and os.path.exists(kept_abs[0]), str(kept_abs))
check("C5 绝对输入不污染当前目录", not os.path.exists("failed_1094-MASTER_audio_temp.m4s"))

# cwd 是整个进程共享的：下载期间切目录会让后台曲库线程把 ./music_datasets 写进 videos/downloads
# 只认 AST 里的真实调用 —— 函数里那句解释"以前会 chdir"的注释不该被判成仍在切目录
import ast as _ast
import inspect as _inspect
_tree = _ast.parse(_inspect.getsource(VC.bilibili_download))
_has_chdir = any(isinstance(n, _ast.Call) and isinstance(n.func, _ast.Attribute)
                 and n.func.attr == 'chdir' for n in _ast.walk(_tree))
check("C6 下载协程不再 chdir", not _has_chdir)

# ── D. 主挑路：高分辨率也要排除杜比 ──────────────────────────────────
class SpyDetecter:
    def __init__(self):
        self.kwargs = None

    def detect_best_streams(self, **kw):
        self.kwargs = kw
        return ["v", "a"]


hi, lo = SpyDetecter(), SpyDetecter()
VC._detect_bili_streams(hi, True)
VC._detect_bili_streams(lo, False)
check("D1 high_res=True 排除杜比视频/音频",
      hi.kwargs.get("no_dolby_video") and hi.kwargs.get("no_dolby_audio"), str(hi.kwargs))
check("D2 低画质档仍限 480P + 无 HDR",
      lo.kwargs.get("video_max_quality") == bili_video.VideoQuality._480P and lo.kwargs.get("no_hdr"),
      str(sorted(lo.kwargs)))

# ── E. 兼容挑路：喂进杜比/HDR 也不该选中 ─────────────────────────────
VQ, AQ = bili_video.VideoQuality, bili_video.AudioQuality


class VStream:
    def __init__(self, quality):
        self.video_quality = quality


class AStream:
    def __init__(self, quality):
        self.audio_quality = quality


class FakeNS:
    VideoStreamDownloadURL, AudioStreamDownloadURL = VStream, AStream
    VideoQuality, AudioQuality = VQ, AQ


class FakeDetecter:
    def detect_all(self):
        return [VStream(VQ._1080P_60), VStream(VQ.DOLBY), VStream(VQ.HDR),
                AStream(AQ._192K), AStream(AQ.DOLBY), AStream(AQ.HI_RES)]


real_ns = VC.video
VC.video = FakeNS()
try:
    bv, ba = VC._pick_bili_streams_compat(FakeDetecter(), True)
    check("E1 高分辨率不选杜比视界", getattr(bv, "video_quality", None) != VQ.DOLBY, str(bv.video_quality))
    check("E2 高分辨率不选杜比音频", getattr(ba, "audio_quality", None) != AQ.DOLBY, str(ba.audio_quality))
    _, ba2 = VC._pick_bili_streams_compat(FakeDetecter(), False)
    check("E3 低画质档不选 HI_RES", getattr(ba2, "audio_quality", None) != AQ.HI_RES, str(ba2.audio_quality))
finally:
    VC.video = real_ns

# ── F. 静态回归：吞错的三件套不再存在 ────────────────────────────────
src = open(os.path.join(REPO, "utils", "video_crawler.py"), encoding="utf-8").read()
check("F1 不再有 os.system 调用", "os.system(" not in src)
check("F2 不再有裸 FFMPEG_PATH 常量", "FFMPEG_PATH" not in src)
check("F3 不再有按平台写的 REDIRECT", "REDIRECT" not in src)

# ── G. 用户包场景：CWD 在 videos/downloads 且 PATH 上没有 ffmpeg ──────
# 包里 ffmpeg.exe 在应用根目录，start.bat 不改 PATH，而下载合并前会 chdir 走。
downloads = os.path.join(work, "videos_downloads")
os.makedirs(downloads, exist_ok=True)
make_media(downloads)
saved_path = os.environ["PATH"]
os.environ["PATH"] = r"C:\Windows\System32;C:\Windows" if os.name == "nt" else "/usr/bin:/bin"
os.chdir(downloads)
try:
    legacy_out = os.path.abspath("legacy.mp4")
    rc = os.system('ffmpeg -y -i video_temp.m4s -i audio_temp.m4s -vcodec copy -acodec copy '
                   f'"{legacy_out}" > ' + ('NUL' if os.name == 'nt' else '/dev/null') + ' 2>&1')
    check("G1 旧的裸 ffmpeg 调用在该场景下静默失败", rc != 0 and not os.path.exists(legacy_out), f"rc={rc}")

    fixed = os.path.abspath("fixed.mp4")
    reason = VC.merge_streams(["video_temp.m4s", "audio_temp.m4s"], fixed)
    bundled = os.path.join(REPO, "ffmpeg.exe" if os.name == 'nt' else "ffmpeg")
    if not os.path.exists(bundled):
        # ffmpeg.exe 是随包件、不入库；干净 clone 里没有这份，只能跳过"应用根目录"这一段
        print("SKIP  G2-G4 需要应用根目录那份 ffmpeg.exe（随包件，不在 git 里）")
    else:
        check("G2 修复后同场景合并成功", reason is None and os.path.getsize(fixed) > 0, str(reason)[:70])
        check("G3 解析到的是应用根目录那份", VC._ffmpeg_bin() == bundled, VC._ffmpeg_bin())

    # 只覆盖 utils/video_crawler.py 一个文件的"部分更新安装"也要能跑
    import utils.Quadrants.RenderIO as RIO
    saved_resolver = RIO.get_ffmpeg_binary

    def legacy_resolver(tool_name='ffmpeg'):
        cand = os.path.join(os.getcwd(), tool_name + ('.exe' if os.name == 'nt' else ''))
        found = cand if os.path.exists(cand) else shutil.which(tool_name)
        if found:
            return found
        raise FileNotFoundError(f"未找到 {tool_name}")

    RIO.get_ffmpeg_binary = legacy_resolver
    try:
        hotfix = os.path.abspath("hotfix.mp4")
        reason = VC.merge_streams(["video_temp.m4s", "audio_temp.m4s"], hotfix)
        if os.path.exists(bundled):
            check("G4 只换 video_crawler.py 也能修好（旧 RenderIO 共存）",
                  reason is None and os.path.getsize(hotfix) > 0, str(reason)[:70])
    finally:
        RIO.get_ffmpeg_binary = saved_resolver
finally:
    os.environ["PATH"] = saved_path
    os.chdir(REPO)

shutil.rmtree(work, ignore_errors=True)
sys.exit(summary())
