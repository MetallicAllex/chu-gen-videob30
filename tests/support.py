"""离线测试公共件：自造素材 + 断言记账。不依赖仓库外文件，也不依赖已下载的谱面视频。"""
import os
import shutil
import subprocess
import sys
import tempfile

# 与 st_app.py 同一处置：测试直接用 python.exe 跑，控制台编码是 GBK，断言名里的 emoji
# 会在 print 时抛 UnicodeEncodeError 把整轮测试打断（现场是"跑到一半红一片 traceback"，
# 而不是"某条断言失败"）。放宽错误处理，不改编码，失败结论照常打印。
for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, 'reconfigure', None)
    if callable(_reconfigure):
        try:
            _reconfigure(errors='replace')
        except Exception:
            pass

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
results = []


def exe_name(tool):
    return f"{tool}.exe" if os.name == 'nt' else tool


def find_ffmpeg(tool='ffmpeg'):
    """按 应用根目录 → 当前目录 → PATH 找一份可用的 ffmpeg/ffprobe。"""
    for candidate in (os.path.join(REPO, exe_name(tool)), os.path.join(os.getcwd(), exe_name(tool))):
        if os.path.exists(candidate):
            return candidate
    return shutil.which(tool)


def ffmpeg_available():
    return bool(find_ffmpeg('ffmpeg'))


def check(name, cond, detail=''):
    ok = bool(cond)
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  | {detail}" if detail else ''))
    return ok


def summary():
    failed = [name for name, ok in results if not ok]
    print(f"\n合计 {len(results)} 项，失败 {len(failed)} 项" + (f"：{failed}" if failed else ''))
    return 1 if failed else 0


def sandbox():
    path = tempfile.mkdtemp(prefix='chugen-test-')
    return path


def make_media(dirpath, seconds=1.0):
    """lavfi 合成一条有声有画的 mp4，再按 B 站的形态拆成视频流 / 音频流两个 m4s。"""
    exe = find_ffmpeg('ffmpeg')
    clip = os.path.join(dirpath, 'source.mp4')
    subprocess.run([exe, '-y', '-v', 'error',
                    '-f', 'lavfi', '-i', f'testsrc=size=320x240:rate=30:duration={seconds}',
                    '-f', 'lavfi', '-i', f'sine=frequency=440:duration={seconds}',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '32',
                    '-c:a', 'aac', '-shortest', clip], check=True)
    for flag, out in (('-an', 'video_temp.m4s'), ('-vn', 'audio_temp.m4s')):
        subprocess.run([exe, '-y', '-v', 'error', '-i', clip, '-c', 'copy', flag,
                        '-f', 'mp4', os.path.join(dirpath, out)], check=True)
    return clip


def probe_streams(path, tool='ffprobe'):
    exe = find_ffmpeg(tool)
    out = subprocess.run([exe, '-v', 'error', '-show_entries', 'stream=codec_type',
                          '-of', 'csv=p=0', path], capture_output=True, text=True)
    return sorted({line.strip() for line in out.stdout.split() if line.strip()})
