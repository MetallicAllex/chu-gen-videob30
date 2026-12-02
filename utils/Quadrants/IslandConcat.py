"""
IslandConcat.py - transition-island 低内存视频拼接

节选自 utils/VideoUtils-mgv.py（上游 mai-gen-video 合成层），改为自包含：
- get_ffmpeg_binary / get_ffmpeg_encoder_args 从本包 RenderIO 导入（不再依赖 utils.AccelRenderer）
- sort_video_files 从 utils.DataUtils 导入（稳定通用工具）

核心思想（治 README 记录的 _ArrayMemoryError）：
传统做法是把所有片段塞进一条巨型 ffmpeg xfade 滤镜链，片段一多内存爆炸。
transition-island 改为**每次只处理相邻两片的转场窗口**：
  对每个片段裁出"主体"(body，去掉两端转场窗口) + 对每对相邻片段裁出"转场"(xfade)，
  最后用 concat 流拷贝拼起来。任意时刻只有一小段在 ffmpeg 内，内存恒定。

纯 ffmpeg/ffprobe 实现，不依赖任何 GPU 计算框架。
"""

import os
import math
import re
import shutil
import subprocess
import tempfile
import time
from typing import Optional
from functools import wraps

from .MediaProbe import probe_media, video_duration, probe_session


def _with_probe_session(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with probe_session():
            return function(*args, **kwargs)
    return wrapped

from utils.DataUtils import sort_video_files
from utils.PathUtils import TEMP_GENERATED_DIR
from utils.Variables import (SOFTWARE_ENCODER, XFADE_TRANSITIONS,
                             fallback_encoder_on_failure, is_hevc_codec,
                             normalize_encoder_preset)

from .RenderIO import (get_ffmpeg_binary, get_ffmpeg_encoder_args, get_active_render_job,
                       run_owned_complete, check_ffmpeg_version)


# ============================================================================
# 基础辅助
# ============================================================================

# 每次拼接在此根目录下创建独立工作目录，不清理其他调用的文件。
# 默认调用返回的成片及其父目录归调用者所有，消费完成后由调用者删除。
# 用 PathUtils 锚定到应用根，不在导入期按 os.getcwd() 冻结 —— 否则启动方式一变，
# 这里算出的目录就和 worker 清理的目录不是同一个。
TEMP_ROOT = TEMP_GENERATED_DIR


def _with_concat_workspace(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        if kwargs.get('work_dir') is not None:
            return function(*args, **kwargs)
        os.makedirs(TEMP_ROOT, exist_ok=True)
        work_dir = tempfile.mkdtemp(prefix='concat-', dir=TEMP_ROOT)
        kwargs['work_dir'] = work_dir
        try:
            return function(*args, **kwargs)
        except BaseException:
            try:
                shutil.rmtree(work_dir)
            except OSError as exc:
                print(f'[Island] 清理拼接目录失败：{type(exc).__name__}: {exc}｜目录：{work_dir}')
            raise
    return wrapped


def _render_checkpoint() -> None:
    job = get_active_render_job()
    if job is not None:
        job.check_cancelled()


def _get_video_duration(filepath: str) -> float:
    """用 ffprobe 获取视频时长；取消时立即退出重试。"""
    # One structured probe supplies duration, streams and audio windows.

    for attempt in range(5):
        _render_checkpoint()
        try:
            duration = video_duration(probe_media(filepath))
            if duration > 0:
                return duration
        except (ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            _reraise_if_cancelled(exc)
        if attempt == 4:
            print(f"[Warning] 读取视频时长失败: {filepath}")
            return 0.0
        time.sleep(0.25 * (attempt + 1))
        _render_checkpoint()
    # 签名标的是 -> float，缺这条兜底就是"某条路径返回 None"。当前 range(5) 的
    # 最后一轮必然 return，走不到这里；但调用方一律用 `duration <= 0` 判失败，
    # 真返回 None 时那是 TypeError 而不是"读不出时长"的可操作报错。
    return 0.0


def _format_seconds(value: float) -> str:
    return f"{max(0.0, float(value)):.6f}"


def _reraise_if_cancelled(exc: BaseException) -> None:
    """取消既不是"编码器失败"也不是"文件被占用"。

    `RenderCancelled` 是 `RuntimeError` 的子类，所以下面那几处 `except RuntimeError`
    会把用户的取消一起吞掉：编码回退分支会**再用 libx264 把同一段烧一遍**，concat 回退分支会
    **再起一次整段重编码**——用户点了取消，任务却继续跑。这三处都必须先把它放回去。
    """
    from .SafeRender import RenderCancelled
    if isinstance(exc, RenderCancelled):
        raise exc


def _run_subprocess_checked(cmd: list, stage: str):
    """跑一条 ffmpeg 并要求返回码为 0。

    用登记过的 Popen（`RenderIO.run_owned_complete`）而不是 `subprocess.run`：后者的进程对象
    是 run() 私有的，`cancel_render` 手里没有句柄，取消只能等**这一段自己编完**——转场阶段几十段
    就是几十次"点了取消还在跑"。`encoding=None` 是刻意的：走本机 locale 解码，
    Windows 那条"另一个程序正在使用此文件"的中文提示才不会变成乱码而漏掉 `_is_lockish_text`。
    """
    returncode, out, err = run_owned_complete(cmd, encoding=None)
    job = get_active_render_job()
    if job is not None:
        job.check_cancelled()
    if returncode != 0:
        stderr = ((err or '') + (out or '')).strip()
        if len(stderr) > 2000:
            stderr = stderr[-2000:]
        raise RuntimeError(f"{stage} 失败，返回码 {returncode}: {stderr}")
    return returncode, out, err


def _annexb_bsf(codec: Optional[str]) -> str:
    """MPEG-TS remux 用的 Annex B 转换滤镜：H.264 与 HEVC 的 bsf 名字不同。

    旧写法写死 h264_mp4toannexb：选 H.265 时每段 remux 都在第一步失败，而且错误
    只报滤镜名，看起来像素材坏了。
    """
    return 'hevc_mp4toannexb' if is_hevc_codec(codec) else 'h264_mp4toannexb'


def _mp4_codec_tag_args(codec: Optional[str]) -> list:
    """流拷贝到 mp4 时把 HEVC 标成 hvc1（TS remux 会把源片段的 hvc1 丢掉，
    mp4 muxer 默认写 hev1；苹果系播放器认 hvc1）。"""
    return ['-tag:v', 'hvc1'] if is_hevc_codec(codec) else []


def _double_bitrate(bitrate: str) -> str:
    """'2500k' → '5000k'，用作 bufsize；解析不了就原样返回（至少不会更小）。"""
    match = re.match(r'^\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*$', str(bitrate or ''))
    if not match:
        return str(bitrate or '5000k')
    return f"{float(match.group(1)) * 2:g}{match.group(2) or ''}"


def _get_libx264_encoder_args(bitrate: str = "5000k", preset=None) -> list:
    """软编兜底参数：目标码率跟随用户选择。

    旧写法写死 `-crf 18`，完全无视 bitrate：用户选 8 Mbps、硬件编码器失败后，
    回退出来的主体/转场段是另一档画质与体积，而指纹与进度条仍写着 8 Mbps。
    用 ABR + maxrate 让回退产物与目标码率同一个量级。
    """
    return ['-c:v', 'libx264', '-preset', normalize_encoder_preset('libx264', preset) or 'fast',
            '-b:v', bitrate, '-maxrate', bitrate,
            '-bufsize', _double_bitrate(bitrate)]


def _get_encoder_args_with_fallback(codec: Optional[str], bitrate: str, force_software: bool = False, preset=None) -> list:
    preset = normalize_encoder_preset(codec, preset)
    if force_software:
        return _get_libx264_encoder_args(bitrate, preset if codec == 'libx264' else None)
    if not codec or codec == 'libx264':
        return _get_libx264_encoder_args(bitrate, preset)
    try:
        return get_ffmpeg_encoder_args(codec, bitrate) if preset is None else get_ffmpeg_encoder_args(codec, bitrate, preset)
    except Exception:
        return _get_libx264_encoder_args(bitrate)


def _run_ffmpeg_encode_with_fallback(cmd_prefix: list, output_path: str,
                                     codec: Optional[str], bitrate: str, stage: str, preset=None):
    """先尝试本批选定的编码器；仅同族时才回退 libx264。

    H.265 失败不能退回 H.264：这些阶段产物最后按 `-c copy` concat，跨编码族
    直接接不起来（逐段都能播，拼完整支坏）。没有同族兜底就让这一阶段失败，
    由上层明确报错，而不是静默交出混合编码的成片。
    """
    preset = normalize_encoder_preset(codec, preset)
    attempts = []
    if codec and codec != SOFTWARE_ENCODER:
        attempts.append((codec, _get_encoder_args_with_fallback(codec, bitrate, preset=preset)))
        fallback = fallback_encoder_on_failure(codec)
        if fallback:
            attempts.append((fallback, _get_libx264_encoder_args(bitrate)))
    else:
        attempts.append((SOFTWARE_ENCODER, _get_libx264_encoder_args(bitrate, preset)))

    last_error = None
    used_codecs = set()
    for codec_name, encoder_args in attempts:
        if codec_name in used_codecs:
            continue
        used_codecs.add(codec_name)
        if os.path.exists(output_path):
            os.remove(output_path)
        cmd = cmd_prefix + encoder_args + [
            '-c:a', 'aac', '-b:a', '192k', '-ar', '48000',
            output_path
        ]
        try:
            _run_subprocess_checked(cmd, f"{stage} ({codec_name})")
            if codec_name != codec and codec and codec != SOFTWARE_ENCODER:
                print(f"[Info] {stage}: 首选编码器失败后已回退 {SOFTWARE_ENCODER}")
            return
        except RuntimeError as e:
            _reraise_if_cancelled(e)
            last_error = e
            if codec_name != SOFTWARE_ENCODER:
                print(f"[Warning] {stage}: {codec_name} 编码失败，尝试回退 {SOFTWARE_ENCODER}")
                continue
            raise
    if last_error:
        raise last_error


# ============================================================================
# transition-island 各阶段
# ============================================================================

def _has_audio_stream(filepath: str) -> bool:
    """Return whether an input contains an audio stream for island filters."""
    return any(stream.get('codec_type') == 'audio'
               for stream in probe_media(filepath)['streams'])


def _audio_window_available(filepath: str, start: float, duration: float) -> bool:
    """Return whether an input has audio for the requested original-time window."""
    streams = [stream for stream in probe_media(filepath)['streams']
               if stream.get('codec_type') == 'audio']
    values = []
    for stream in streams[:1]:
        try:
            values.append(float(stream.get('duration', 'nan')))
        except (ValueError, TypeError):
            pass
    values = [value for value in values if math.isfinite(value)]
    if not values:
        return bool(streams)
    return max(values) >= float(start) + float(duration) - 0.05


def _audio_window(start: float, duration: float) -> str:
    """精确交出一条 duration 秒的音频窗口。

    各段的音频流常比容器时长短一截（AAC 按 1024 样本帧量化；静音轨由 anullsrc 补齐时
    也更短），而 `atrim=start=S:duration=D` 只会给到 `min(D, 流尾 - S)`。转场用的
    `acrossfade=d=D` 要求**两侧都不少于 D**，短了就一帧都不吐——实测表现为
    `Could not open encoder before EOF`（h264_nvenc 与 libx264 两档一起失败），
    整条 transition-island 拼接报废；只出音频的那条路上则是静默写出一个几百字节的空壳。
    所以先 `apad` 补静默，再 `atrim=0:D` 收回精确长度，让窗口长度与素材尾巴无关。
    """
    d = _format_seconds(duration)
    return (f"atrim=start={_format_seconds(start)}:duration={d},"
            f"asetpts=PTS-STARTPTS,apad,atrim=0:{d},"
            f"aresample=48000:async=1:first_pts=0,asetpts=N/SR/TB,"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo")


def _audio_source(index: int, has_audio: bool, start: float, duration: float) -> str:
    """Build an audio window from the input, or a matching silent fallback."""
    if has_audio:
        return f"[{index}:a]{_audio_window(start, duration)}"
    d = _format_seconds(duration)
    return (f"anullsrc=channel_layout=stereo:sample_rate=48000,"
            f"atrim=duration={d},asetpts=N/SR/TB")


def _render_xfade_body_segment(input_path: str, start: float, duration: float,
                               output_path: str, codec: Optional[str], bitrate: str,
                               video_fps: int, stage: str, preset=None, copy_plan=None):
    """裁出一个片段的"主体"（去掉两端转场窗口），统一格式。

    裁剪用**输入侧 -ss**：旧写法只靠 filter 里的 trim=start=...，ffmpeg 必须先把
    每个片段从第 0 秒解码到起点再丢掉——50 段素材意味着每条都白解了前面几秒到几十秒
    （1080p60 软解约 9ms/帧，起点 20s 就是白烧 ~11 万帧）。-ss 放在 -i 前由 ffmpeg
    定位到关键帧后再精确解码到目标时刻，重编码下仍是帧级准确。
    """
    has_audio = _has_audio_stream(input_path)
    audio_filter = _audio_source(0, has_audio, 0, duration)
    if copy_plan is not None and copy_plan.try_copy(
            input_path, start, duration, output_path, audio_filter):
        return True
    filter_complex = (
        f"[0:v]trim=duration={_format_seconds(duration)},"
        f"setpts=PTS-STARTPTS,fps={video_fps},format=yuv420p,settb=AVTB[v];"
        f"{audio_filter}[a]"
    )
    cmd_prefix = [
        get_ffmpeg_binary('ffmpeg'), '-y', '-hide_banner', '-loglevel', 'warning',
        '-ss', _format_seconds(start),
        '-i', input_path,
        '-filter_complex', filter_complex,
        '-map', '[v]', '-map', '[a]'
    ]
    _run_ffmpeg_encode_with_fallback(cmd_prefix, output_path, codec, bitrate, stage, preset)


def _render_xfade_transition_segment(left_path: str, right_path: str,
                                     left_start: float, duration: float,
                                     output_path: str, codec: Optional[str], bitrate: str,
                                     video_fps: int, stage: str,
                                     transition_name: str = "fade", preset=None):
    """对相邻两片的重叠窗口做 xfade（视频）+ 音频交叉淡化。

    音频使用精确窗口上的显式 afade + amix，避免真实 AAC 尾部触发
    acrossfade 的 EOF 判定，同时保留左片淡出、右片淡入的曲线。

    左片的窗口起点同样走输入侧 -ss（理由见 _render_xfade_body_segment）：转场窗口
    位于每段尾部，旧写法要从头解码整段才能拿到最后 1 秒。
    """
    if transition_name not in XFADE_TRANSITIONS:
        raise ValueError(f"不支持的 xfade 转场: {transition_name!r}")
    duration_s = _format_seconds(duration)
    print(f"[Island] xfade transition={transition_name!r}, duration={duration_s}s")
    left_audio = _audio_source(0, _audio_window_available(left_path, left_start, duration), 0, duration)
    right_audio = _audio_source(1, _audio_window_available(right_path, 0, duration), 0, duration)
    filter_complex = (
        f"[0:v]trim=duration={duration_s},"
        f"setpts=PTS-STARTPTS,fps={video_fps},format=yuv420p,settb=AVTB[v0];"
        f"[1:v]trim=start=0:duration={duration_s},"
        f"setpts=PTS-STARTPTS,fps={video_fps},format=yuv420p,settb=AVTB[v1];"
        f"{left_audio}[a0];"
        f"{right_audio}[a1];"
        f"[v0][v1]xfade=transition={transition_name}:duration={duration_s}:offset=0,"
        f"format=yuv420p,settb=AVTB[vout];"
        # acrossfade 在真实 AAC 尾部仍可能因时间戳/编码器延迟提前 EOF；窗口已经
        # 被 _audio_source 精确补齐到 D 秒，因此用等价的显式曲线替代它：左路全段
        # 淡出、右路全段淡入，再混音。这样保留交叉淡化，同时不依赖 acrossfade 的
        # 双输入 EOF 判定。
        f"[a0]afade=t=out:st=0:d={duration_s}:curve=tri[a0f];"
        f"[a1]afade=t=in:st=0:d={duration_s}:curve=tri[a1f];"
        f"[a0f][a1f]amix=inputs=2:duration=longest:dropout_transition=0,"
        f"atrim=duration={duration_s},"
        f"aresample=48000:async=1:first_pts=0,asetpts=N/SR/TB[aout]"
    )
    cmd_prefix = [
        get_ffmpeg_binary('ffmpeg'), '-y', '-hide_banner', '-loglevel', 'warning',
        '-ss', _format_seconds(left_start),
        '-i', left_path, '-i', right_path,
        '-filter_complex', filter_complex,
        '-map', '[vout]', '-map', '[aout]'
    ]
    _run_ffmpeg_encode_with_fallback(cmd_prefix, output_path, codec, bitrate, stage, preset)


def _is_lockish_text(e: Exception) -> bool:
    """判断子进程报错文本是否指向文件占用（ffmpeg 打不开被锁定的输出时在此显形）。"""
    text = str(e)
    return ('Permission' in text or 'denied' in text
            or 'WinError' in text or '被占用' in text)


def _concat_island_segments(segment_paths: list, list_file: str, output_path: str,
                            video_fps: int, bitrate: str = "5000k",
                            codec: Optional[str] = None, preset=None, copy_plan=None):
    """concat 流拷贝拼接所有 body/transition 段。

    成品被其他程序占用（旧成片还在播放器里开着等）时先退让重试；流拷贝失败
    再回退重编码（沿用本批选定的编码器与目标码率，别在最后一步偷偷换成 x264）。"""
    with open(list_file, 'w', encoding='utf-8') as f:
        for path in segment_paths:
            safe_path = os.path.abspath(path).replace('\\', '/').replace("'", "'\\''")
            f.write(f"file '{safe_path}'\n")

    copy_cmd = [
        get_ffmpeg_binary('ffmpeg'), '-y', '-hide_banner', '-loglevel', 'warning',
        '-f', 'concat', '-safe', '0',
        *(['-auto_convert', '0'] if copy_plan is not None else []),
        '-i', list_file,
        '-c', 'copy',
        *_mp4_codec_tag_args(codec),
        output_path
    ]
    reencode_prefix = [
        get_ffmpeg_binary('ffmpeg'), '-y', '-hide_banner', '-loglevel', 'warning',
        '-f', 'concat', '-safe', '0',
        '-i', list_file,
        '-vf', f'fps={video_fps},format=yuv420p',
    ]
    for attempt in range(3):
        try:
            _run_subprocess_checked(copy_cmd, "transition island 最终 concat")
            return
        except RuntimeError as e:
            _reraise_if_cancelled(e)
            if _is_lockish_text(e) and attempt < 2:
                delay = 0.5 * (attempt + 1)
                print(f"[Warning] 成品疑似被其他程序占用，{delay:.1f}s 后重试 concat "
                      f"({attempt + 2}/3): {e}")
                time.sleep(delay)
                continue
            print(f"[Warning] 最终 concat 流拷贝失败，将回退重编码: {e}")
            break
    _run_ffmpeg_encode_with_fallback(reencode_prefix, output_path, codec,
                                     bitrate, "transition island 最终 concat 重编码", preset)


@_with_probe_session
@_with_concat_workspace
def combine_full_video_xfade_islands(video_clip_path: str, trans_time: float = 1,
                                     codec: Optional[str] = None,
                                     bitrate: str = "5000k",
                                     video_fps: int = 60,
                                     temp_dir_name: str = "xfade_islands_tmp",
                                     transition_name: str = "fade",
                                     force_render: bool = False, preset=None, *, work_dir=None):
    """低内存 xfade 拼接：每次只处理相邻两片的转场窗口，再 concat。

    仅调用 FFmpeg/FFprobe，不依赖 MoviePy 或 GPU 计算框架。
    片段需命名为 {数字前缀}_{...}.mp4 以便 sort_video_files 正确排序。
    未提供 work_dir 时，返回文件的父目录由调用者在消费完成后删除。
    """
    _render_checkpoint()
    # 这道检查以前定义了却没有调用点；xfade/apad 等滤镜都有最低版本要求，
    # 低版本应在拼接开始前就给出可操作报错，而不是跑到一半才失败。
    if transition_name not in XFADE_TRANSITIONS:
        raise ValueError(f"不支持的 xfade 转场: {transition_name!r}")
    check_ffmpeg_version()
    print("[Info] --------------------开始 transition island 低内存拼接-------------------")
    t_concat_start = time.perf_counter()

    # 与 CPU 路共用同一份"拼哪些段"判据：渲染侧留下的清单说了算，
    # 不再从目录里捞——换名单后遗留的下一号、撞号的旧文件都会被那边拦住。
    from utils.SegmentUtils import concat_clip_list
    listed = concat_clip_list(video_clip_path)
    if listed:
        sorted_files = listed
        print(f"[Island] 按渲染清单取 {len(sorted_files)} 段（目录里的其他 mp4 不参与）")
    else:
        video_files = [f for f in os.listdir(video_clip_path)
                       if f.endswith(".mp4") and re.match(r'^\d+_', f)]
        sorted_files = sort_video_files(video_files)
    if not sorted_files:
        raise ValueError("Error: 没有有效的视频片段文件！")
    if len(sorted_files) == 1 or trans_time <= 0:
        return combine_full_video_direct(video_clip_path, auto_add_transition=False,
                                         trans_time=trans_time, codec=codec,
                                         video_fps=video_fps, bitrate=bitrate, preset=preset,
                                         work_dir=work_dir)

    file_paths = [os.path.join(video_clip_path, f) for f in sorted_files]
    durations = []
    for fp in file_paths:
        _render_checkpoint()
        duration = _get_video_duration(fp)
        _render_checkpoint()
        if duration <= 0:
            raise ValueError(f"无法获取视频时长: {fp}")
        # Keep every cut on the output frame grid; container duration can
        # include AAC padding and nonzero stream offsets.
        durations.append(round(duration * video_fps) / video_fps)

    frame_epsilon = 1 / max(video_fps, 1)
    transition_times = []
    for i in range(len(file_paths) - 1):
        max_duration = min(
            float(trans_time),
            durations[i] / 2 - frame_epsilon,
            durations[i + 1] / 2 - frame_epsilon
        )
        frames = max(0, math.floor(max_duration * video_fps + 1e-6))
        transition_times.append(frames / video_fps)

    assert work_dir is not None  # Guaranteed by _with_concat_workspace.
    os.makedirs(work_dir, exist_ok=True)
    output_path = os.path.join(work_dir, "final_output.mp4")
    temp_dir = tempfile.mkdtemp(prefix=os.path.basename(temp_dir_name) + '-', dir=work_dir)

    from .IslandCache import IslandCache
    settings = {'codec': codec, 'bitrate': bitrate, 'fps': video_fps}
    preset = normalize_encoder_preset(codec, preset)
    if preset is not None:
        settings['preset'] = preset
    cache = IslandCache(video_clip_path, file_paths, settings, force=force_render)
    generated_segments = []
    success = False
    try:
        # Only the tested no-B software preset can enter this path. The actual
        # transitions, including encoder fallback, define the copy format.
        copy_plan = None
        prepared_transitions = {}
        if codec == 'libx264' and preset == 'ultrafast':
            from .BodyCopy import BodyCopyPlan, may_copy
            if all(may_copy(path, video_fps) for path in file_paths):
                for i, duration in enumerate(transition_times):
                    if duration <= frame_epsilon:
                        continue
                    path = os.path.join(temp_dir, f'copy_reference_{i:04d}.mp4')
                    left_start = durations[i] - duration
                    cache.materialize(
                        'transition', [file_paths[i], file_paths[i + 1]],
                        [left_start, duration, transition_name], path,
                        lambda i=i, duration=duration, path=path, left_start=left_start:
                            _render_xfade_transition_segment(
                                file_paths[i], file_paths[i + 1], left_start, duration,
                                path, codec, bitrate, video_fps, f'转场 {i + 1}->{i + 2}',
                                transition_name, preset))
                    prepared_transitions[i] = path
                candidate = BodyCopyPlan(list(prepared_transitions.values()), video_fps)
                if candidate.signature is not None:
                    copy_plan = candidate
        body_windows = []
        segment_index = 0
        for i, file_path in enumerate(file_paths):
            _render_checkpoint()
            left_transition = transition_times[i - 1] if i > 0 else 0.0
            right_transition = transition_times[i] if i < len(transition_times) else 0.0
            body_start = left_transition
            body_end = durations[i] - right_transition
            body_duration = body_end - body_start

            if body_duration > frame_epsilon:
                body_path = os.path.join(temp_dir, f"{segment_index:04d}_body_{i:04d}.mp4")
                print(f"[Island] 生成主体片段 {i + 1}/{len(file_paths)}: "
                      f"start={body_start:.3f}, duration={body_duration:.3f}")
                window = [body_start, body_duration]
                if copy_plan is not None:
                    window.append(copy_plan.cache_key)
                cache.materialize(
                    'body', [file_path], window, body_path,
                    lambda: _render_xfade_body_segment(
                        file_path, body_start, body_duration, body_path,
                        codec, bitrate, video_fps, f"主体片段 {i + 1}", preset,
                        **({'copy_plan': copy_plan} if copy_plan is not None else {})))
                body_windows.append((file_path, body_start, body_duration, body_path))
                generated_segments.append(body_path)
                segment_index += 1
            else:
                print(f"[Island] 跳过过短主体片段 {i + 1}: duration={body_duration:.3f}")

            if i < len(file_paths) - 1:
                transition_duration = transition_times[i]
                if transition_duration > frame_epsilon:
                    transition_path = os.path.join(
                        temp_dir, f"{segment_index:04d}_transition_{i:04d}_{i + 1:04d}.mp4")
                    left_start = durations[i] - transition_duration
                    print(f"[Island] 生成转场 {i + 1}->{i + 2}: duration={transition_duration:.3f}")
                    if i in prepared_transitions:
                        transition_path = prepared_transitions[i]
                    else:
                        cache.materialize(
                            'transition', [file_path, file_paths[i + 1]],
                            [left_start, transition_duration, transition_name], transition_path,
                            lambda: _render_xfade_transition_segment(
                                file_path, file_paths[i + 1], left_start, transition_duration,
                                transition_path, codec, bitrate, video_fps, f"转场 {i + 1}->{i + 2}",
                                transition_name, preset))
                    generated_segments.append(transition_path)
                    segment_index += 1
                else:
                    print(f"[Island] 片段 {i + 1}->{i + 2} 太短，退化为无转场拼接")

        if not generated_segments:
            raise RuntimeError("transition island 未生成任何有效临时片段")

        def reencode_bodies():
            # A failed copy plan must not leave copied fragments in the old
            # concat path. The original cache keys still describe encoded bodies.
            for source, start, duration, destination in body_windows:
                _render_checkpoint()
                cache.materialize(
                    'body', [source], [start, duration], destination,
                    lambda source=source, start=start, duration=duration, destination=destination:
                        _render_xfade_body_segment(
                            source, start, duration, destination, codec, bitrate,
                            video_fps, '主体直拷回退', preset))

        if copy_plan is not None and not copy_plan.compatible(generated_segments):
            reencode_bodies()
            copy_plan = None
        cache.unchanged()
        list_file = os.path.join(temp_dir, "concat_list.txt")
        _concat_island_segments(generated_segments, list_file, output_path,
                                video_fps, bitrate, codec, preset,
                                **({'copy_plan': copy_plan} if copy_plan is not None else {}))
        if copy_plan is not None and not copy_plan.compatible(generated_segments, output_path):
            print('[Island] 直拷成片视频验证失败，回退主体重编码与原 concat')
            reencode_bodies()
            cache.unchanged()
            _concat_island_segments(generated_segments, list_file, output_path,
                                    video_fps, bitrate, codec, preset)
        print(f'[IslandCache] 复用 {cache.hits} 段，新生成 {cache.misses} 段')
        # -f concat 对打不开的输入是"跳过它继续拼并返回 0"（实测 4 段只剩 0.42s），
        # 返回码不足以说明成片完整。期望值直接取"进清单的每一段实测时长之和"，
        # 不用 sum(durations) - sum(transition_times) 那个公式——过短的 body/transition
        # 会被跳过（上面有 continue 分支），公式会把没生成的那段也算进期望值。
        expect_total = sum(_get_video_duration(p) for p in generated_segments)
        _render_checkpoint()
        got = _get_video_duration(output_path)
        # 容差按实测定标：TS remux 这条每段漂 24~28ms（0.4s/2s/10s 段长都一样，只随段数线性增），
        # 取 60ms/段留一倍多余量。少一整段是秒级量级，不会被这个容差放过。
        tolerance = max(0.5, 0.06 * len(generated_segments))
        if got <= 0 or abs(got - expect_total) > tolerance:
            raise RuntimeError(
                f"island 拼接产物时长对不上：期望 {expect_total:.2f}s"
                f"（清单里 {len(generated_segments)} 段之和），实际 {got:.2f}s，"
                f"容差 {tolerance:.2f}s —— 有段落没进成片")
        success = True
        print(f"[Timer] transition island 拼接总耗时: {time.perf_counter() - t_concat_start:.2f}s"
              f"（{len(file_paths)} 段 / {got:.2f}s）")
        return output_path
    except Exception as e:
        _reraise_if_cancelled(e)
        print(f"[Error] transition island 拼接失败，临时文件保留在: {temp_dir}")
        raise RuntimeError(f"transition island 拼接失败: {e}。临时文件保留在: {temp_dir}") from e
    finally:
        if success and os.path.exists(temp_dir):
            try:
                shutil.rmtree(temp_dir)
            except OSError as exc:
                print(f'[Island] 清理拼接目录失败：{type(exc).__name__}: {exc}｜目录：{temp_dir}')


# ============================================================================
# 无转场直接拼接（island 在单片段/零转场时的回退）
# ============================================================================

@_with_probe_session
@_with_concat_workspace
def combine_full_video_direct(video_clip_path: str, auto_add_transition: bool = False,
                              trans_time: float = 1, codec: Optional[str] = None,
                              bitrate: str = "5000k", video_fps: int = 60,
                              transition_name: str = "fade", preset=None, *, work_dir=None):
    """拼接文件夹下所有 {数字前缀}_*.mp4 片段。

    - auto_add_transition=False：TS remux + concat 流拷贝（无转场，最快、最低内存）。
    - auto_add_transition=True ：转交 combine_full_video_xfade_islands（低内存 xfade）。
    - 未提供 work_dir 时，返回文件的父目录由调用者在消费完成后删除。
    """
    check_ffmpeg_version()
    if auto_add_transition and trans_time > 0:
        return combine_full_video_xfade_islands(
            video_clip_path, trans_time=trans_time, codec=codec,
            bitrate=bitrate, video_fps=video_fps,
            transition_name=transition_name, preset=preset, work_dir=work_dir)

    print("[Info] --------------------开始拼接视频-------------------")
    t_concat_start = time.perf_counter()

    # 同上：清单优先，没有清单才退回按目录捞
    from utils.SegmentUtils import concat_clip_list
    listed = concat_clip_list(video_clip_path)
    if listed:
        sorted_files = listed
        print(f"[Timer] 拼接: 按渲染清单取 {len(sorted_files)} 个片段")
    else:
        video_files = [f for f in os.listdir(video_clip_path)
                       if f.endswith(".mp4") and re.match(r'^\d+_', f)]
        sorted_files = sort_video_files(video_files)
        print(f"[Timer] 拼接: 找到 {len(sorted_files)} 个片段")
    if not sorted_files:
        raise ValueError("Error: 没有有效的视频片段文件！")

    assert work_dir is not None  # Guaranteed by _with_concat_workspace.
    os.makedirs(work_dir, exist_ok=True)
    output_path = os.path.join(work_dir, "final_output.mp4")
    temp_dir = tempfile.mkdtemp(prefix='temp_ts-', dir=work_dir)

    try:
        t_remux = time.perf_counter()
        ts_list_file = os.path.join(temp_dir, "ts_files.txt")
        expect_total = 0.0
        with open(ts_list_file, 'w', encoding='utf-8') as f:
            for i, file in enumerate(sorted_files):
                ts_name = f"{i:04d}.ts"
                ts_path = os.path.join(temp_dir, ts_name)
                src_path = os.path.join(video_clip_path, file)
                one_dur = _get_video_duration(src_path)
                if one_dur <= 0:
                    raise ValueError(f"片段 {file} 读不出时长（多半已损坏或不是有效 mp4），"
                                     "拼接中止以免悄悄少段落")
                expect_total += one_dur
                cmd = [
                    get_ffmpeg_binary('ffmpeg'), '-y', '-hide_banner', '-loglevel', 'error',
                    '-i', src_path,
                    '-c', 'copy',
                    '-bsf:v', _annexb_bsf(codec),
                    '-f', 'mpegts',
                    ts_path
                ]
                # 不捕获就拿不到"是哪个片段坏了"，check=True 只会报返回码。
                # 另外必须登记给 job：这段 remux 每段都要跑一次，不登记的话取消得等它编完。
                remux_rc, _rout, rerr = run_owned_complete(cmd, encoding=None)
                _job = get_active_render_job()
                if _job is not None:
                    # 被取消终止的 remux 返回码非零，形状和"这个片段坏了"一样：
                    # 先过检查点，别把用户的取消报成素材故障（同 SegmentUtils 那条）。
                    _job.check_cancelled()
                if remux_rc != 0 or not os.path.isfile(ts_path):
                    raise RuntimeError(
                        f"片段 {file} 转 MPEG-TS 失败（返回码 {remux_rc}）："
                        f"{(rerr or '').strip()[-200:]}")
                # concat 列表用绝对路径，不再依赖子进程 cwd 的相对解析
                f.write(f"file '{ts_path.replace(os.sep, '/')}'\n")
        print(f"[Timer] 拼接: TS remux 耗时: {time.perf_counter() - t_remux:.2f}s")

        t_merge = time.perf_counter()
        cmd = [
            get_ffmpeg_binary('ffmpeg'), '-y', '-hide_banner', '-loglevel', 'error',
            '-f', 'concat', '-safe', '0',
            '-i', ts_list_file,
            '-c', 'copy',
            *_mp4_codec_tag_args(codec),
            output_path
        ]
        merge_rc, _mout, merr = run_owned_complete(cmd, encoding=None)
        _job = get_active_render_job()
        if _job is not None:
            _job.check_cancelled()      # 取消终止 ≠ concat 失败
        if merge_rc != 0 or os.path.getsize(output_path) <= 0:
            raise RuntimeError(
                f"concat 失败（返回码 {merge_rc}）："
                f"{(merr or '').strip()[-300:] or '没有产出文件'}")
        # -f concat 对打不开的输入是"跳过它继续拼并返回 0"（实测 4 段只剩 0.42s），
        # 所以返回码不够，必须再比一次时长
        got = _get_video_duration(output_path)
        # 容差按实测定标：TS remux 每条每段漂 24~28ms（段长 0.4s/2s/10s 都一样，只随段数线性涨），
        # 取 60ms/段留一倍余量；真少一段是秒级量级，不会被这个容差放过。
        tolerance = max(0.5, 0.06 * len(sorted_files))
        if got <= 0 or abs(got - expect_total) > tolerance:
            raise RuntimeError(
                f"拼接产物时长对不上：期望 {expect_total:.2f}s（{len(sorted_files)} 段之和），"
                f"实际 {got:.2f}s，容差 {tolerance:.2f}s —— 有段落没进成片")
        print(f"[Timer] 拼接: concat merge 耗时: {time.perf_counter() - t_merge:.2f}s")
        print(f"视频拼接完成（{len(sorted_files)} 段 / {got:.2f}s）")
    finally:
        if os.path.exists(temp_dir):
            try:
                shutil.rmtree(temp_dir)
            except OSError as exc:
                print(f'[Island] 清理拼接目录失败：{type(exc).__name__}: {exc}｜目录：{temp_dir}')

    print(f"[Timer] 拼接(concat)总耗时: {time.perf_counter() - t_concat_start:.2f}s")
    return output_path
