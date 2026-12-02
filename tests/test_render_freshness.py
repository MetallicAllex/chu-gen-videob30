"""渲染新鲜度（S2）、背景取模（S5）、码率落地（S1）的离线回归。
跑法：python tests/test_render_freshness.py

这一组断言是**先于修复写的**：对着 v1.2.6（cd322c3）的代码必须红，对着改后的代码必须绿，
否则就是恒真断言。所有用例都在沙盒目录里跑，不碰真实存档，也不要求已下载的谱面视频。
"""
import ast
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from support import REPO, check, sandbox, summary, make_media, find_ffmpeg
from utils import SegmentUtils as SU
from utils import PathUtils as PU

# 失败编码会往 videos/error_logs 写日志：这一轮多次故意中断编码，不把目录指进沙盒
# 就等于每跑一次测试往仓库的数据目录丢几份日志（实测确实丢了 3 份）。
SU.ERROR_LOG_DIR = os.path.join(sandbox(), 'error_logs')

ENCODER = {'resolution': [1280, 720], 'bitrate': 2500, 'hwaccel': False,
           'brand': None, 'codec': 'libx264'}
STYLE = {'darkness': 0.3, 'position': {'video': {'overlay': [0.1, 0.2], 'height': 300}}}
TRANS = {'enabled': False, 'duration': 0}


def resources(n_main=2, start=3.0):
    """一份最小可用的 video_configs：intro/main/ending 各带 id 与素材路径（不要求存在）。"""
    main = [{'id': 1000 + i, 'clip_id': f"{1000 + i}_MASTER", 'song_name': f'S{i}',
             'level_index': 0, 'duration': 10.0, 'start': start, 'end': start + 10,
             'main_image': f'images/background/Best_{i + 1}.png', 'full_image': '',
             'video': f'videos/downloads/{1000 + i}-MASTER.mp4', 'text': ''}
            for i in range(n_main)]
    info = {'id': 'intro_1', 'duration': 5.0, 'text': '', 'bg_page': False,
            'no_overlay': True, 'no_sound': False}
    return {'intro': [dict(info)], 'main': main, 'ending': [dict(info, id='ending_1')]}


def names_of(configs):
    """按渲染侧同一套顺序算出 {输出文件名: 配置}，避免断言里硬编码编号。"""
    out = {}
    prefix = 0
    for seg in ['intro', 'main', 'ending']:
        for cfg in configs.get(seg, []):
            out[f"{prefix}_{cfg['id']}.mp4"] = cfg
            prefix += 1
    return out


def call_check(cfgs, clips_dir, force=False, global_sig=None, clip_sigs=None):
    """统一入口：新签名不存在时返回 None（当作断言失败），而不是抛 TypeError 打断整轮。"""
    try:
        return SU.check_rendered_clips_multithreaded(
            cfgs, clips_dir, force,
            global_sig=global_sig, clip_sigs=clip_sigs)
    except TypeError as e:
        print(f"      (check_rendered_clips_multithreaded 不接受指纹参数: {e})")
        return None


# ── J. 指纹函数本身：参数变了要能算出不同的串 ─────────────────────────
gsig_exists = hasattr(SU, 'global_render_signature')
check("J1 有全局渲染指纹函数（参数→短签名）", gsig_exists)
if gsig_exists:
    g1 = SU.global_render_signature(ENCODER, STYLE, TRANS)
    g2 = SU.global_render_signature({**ENCODER, 'resolution': [1920, 1080]}, STYLE, TRANS)
    g3 = SU.global_render_signature(ENCODER, STYLE, TRANS, bake_fades=False)
    g4 = SU.global_render_signature(ENCODER, {**STYLE, 'darkness': 0.1}, TRANS)
    check("J2 换分辨率后指纹必须不同", g1 != g2, f"{g1} vs {g2}")
    check("J3 换烘焙/xfade 路线后指纹必须不同", g1 != g3, f"{g1} vs {g3}")
    check("J4 改背景亮度后指纹必须不同", g1 != g4, f"{g1} vs {g4}")
    check("J5 完全相同的参数指纹必须相同",
          g1 == SU.global_render_signature(dict(ENCODER), json.loads(json.dumps(STYLE)),
                                          dict(TRANS)))
    # 输出帧率也必须进指纹。原因不是"缺一个键"这么轻：GPU 路会探测谱面源帧率并把结果
    # **写回** encoder_param['fps']（源 30fps 就渲 30），经典路没有 fps 控件、固定
    # DEFAULT_FPS；两个按钮共用同一个片段目录。少了这一项时，30fps 渲好的片段会被
    # 60fps 那一批判"新鲜"直接复用——成片里就是每帧复制的顿挫，界面一声不响。
    g5 = SU.global_render_signature({**ENCODER, 'fps': 30}, STYLE, TRANS)
    check("J6 换输出帧率后指纹必须不同（否则两个按钮互相沿用不同帧率的旧片段）",
          g1 != g5, f"{g1} vs {g5}")
    check("J7 不写 fps 时指纹按 DEFAULT_FPS 算（与经典路真正用的那一个同源）",
          g1 == SU.global_render_signature({**ENCODER, 'fps': SU.DEFAULT_FPS}, STYLE, TRANS))

else:
    for n in ("J2 换分辨率后指纹必须不同", "J3 换烘焙/xfade 路线后指纹必须不同",
              "J4 改背景亮度后指纹必须不同", "J5 完全相同的参数指纹必须相同",
              "J6 换输出帧率后指纹必须不同（否则两个按钮互相沿用不同帧率的旧片段）",
              "J7 不写 fps 时指纹按 DEFAULT_FPS 算（与经典路真正用的那一个同源）"):
        check(n, False, "指纹函数不存在")

# 渲染侧读数与指纹必须取自同一个地方：经典路从今往后读 encoder_param['fps']，
# 这样 GPU 失败回退到 CPU 时，补渲的那几段与已渲好的 GPU 段是同一个时间基。
_g60 = SU.VideoGenerator(dict(ENCODER), dict(STYLE), 'test')
_g30 = SU.VideoGenerator({**ENCODER, 'fps': 30}, dict(STYLE), 'test')
check("J8 经典路输出帧率优先取 encoder_param['fps']，缺省才回退 DEFAULT_FPS",
      _g60.out_fps == SU.DEFAULT_FPS and _g30.out_fps == 30,
      f"缺省={_g60.out_fps} 指定={_g30.out_fps}")
_a30 = _g30._build_base_ffmpeg_args()
check("J9 -r 用的就是同一个 out_fps（不许一处读常量、一处读入参）",
      _a30[_a30.index('-r') + 1] == '30', f"-r 邻位={_a30[_a30.index('-r') + 1]}")

_su_head = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                           '8394015:utils/SegmentUtils.py'],
                          capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
_fp_head = _su_head.split('def global_render_signature', 1)[-1].split('\ndef ', 1)[0]
check("J10 反向验证（改前必红）：8394015 的指纹函数里没有 fps 这一项",
      "'fps'" not in _fp_head and "'bitrate'" in _fp_head,
      f"基线指纹函数含 fps={'fps' in _fp_head}")

# 页 6 的编码器选择：原先是一个 disabled=True 恒 False 的复选框，而【加速方案】的
# disabled 又挂在它身上 → 那个下拉框永远点不动，SegmentUtils 里「用户点名品牌」那条
# 分支根本进不去；tooltip 与指纹里的 codec 还写死 libx264（本机实探是 h264_nvenc）。
p6 = open(os.path.join(REPO, "st_pages", "6_Compostie_Videos.py"), encoding="utf-8").read()
check("J11 页 6 不再有「点不动的硬件加速复选框」，可选品牌改由实探结果给出",
      'hwaccel = st.checkbox' not in p6
      and 'disabled=button_disable_stat or not hwaccel' not in p6
      and 'probe_hw_encoders()' in p6,
      f"残留旧复选框={'hwaccel = st.checkbox' in p6}")
check("J12 「自动」档显示的编码器 = 渲染侧真用的那一个（不再写死 libx264）",
      'opt_encoder = "libx264"' not in p6
      and 'opt_encoder, _ = detect_hw_encoder()' in p6
      and "encoder_param['codec'] = opt_encoder" in p6)
check("J13 注意事项不再写「片段之间只有黑屏过渡，且无法更改」",
      '片段之间只有黑屏过渡' not in p6)

# 选项排布这段逻辑原来直接写在页面里，而页面 import 就会执行整段 UI → 测不到。
# 我第一版就在这里把 st.selectbox 的返回值当成下标用了（它回的是标签字符串），
# 那种错要到用户点开页 6 才炸。搬进 utils.Variables.encoder_choices 之后就是一条能跑的断言。
from utils.Variables import (encoder_choices as _enc_opts,      # noqa: E402
                             SOFTWARE_ENCODER)
_NV, _QSV = ('h264_nvenc', 'NVIDIA NVENC'), ('h264_qsv', 'Intel QuickSync')
_VT = ('h264_videotoolbox', 'macOS VideoToolbox')
_o2 = _enc_opts([_NV, _QSV])
_lab2 = [lab for lab, _ in _o2]
check("J14 标签唯一、第一项恒为「自动」且品牌是 None（页面按标签查回品牌）",
      len(_lab2) == len(set(_lab2)) and _lab2[0].startswith('自动')
      and dict(_o2)[_lab2[0]] is None, f"选项={_lab2}")
check("J15 每个标签查回正确的编码器（NVENC/QuickSync），且硬件档带【硬件】标记",
      dict(_o2)['[H] NVIDIA NVENC (NVIDIA)'] == 'h264_nvenc'
      and dict(_o2)['[H] Intel QuickSync (Intel)'] == 'h264_qsv'
      and all(lab.startswith('[H] ') for lab in _lab2[1:]))
_o_vt = _enc_opts([_VT])
check("J16 videotoolbox 自动标签显示它，且可单独选择硬件编码器",
      len(_o_vt) == 2 and _o_vt[0][1] is None
      and 'VideoToolbox' in _o_vt[0][0]
      and _o_vt[1][1] == 'h264_videotoolbox'
      and _o_vt[1][0].startswith('[H] '),
      f"选项={_o_vt}")
_o_none = _enc_opts([])
check("J17 一个硬件编码都探不到时仍有「自动」可选，并在标签里说要回退哪个编码器",
      len(_o_none) == 1 and SOFTWARE_ENCODER in _o_none[0][0], f"选项={_o_none}")
# 软件档：AVC 就是 H.264（libx264），H.265/HEVC 是另一档；两者都按编码器名点名，
# 不再只有硬件品牌。libx265 是否在列取决于本机 ffmpeg 实探。
from utils.Quadrants.RenderIO import probe_software_encoders as _probe_sw  # noqa: E402
_sw = _probe_sw()
_o_sw = _enc_opts([], _sw)
check("J18 软件档进入同一个下拉：libx264 始终在列，libx265 按本机构建实探",
      'libx264' in dict(_o_sw).values()
      and ('libx265' in dict(_o_sw).values()) == any(c == 'libx265' for c, _ in _sw),
      f"实探={_sw} 选项={[l for l, _ in _o_sw]}")
check("J19 软件档标签带 [S] 标记、唯一，且不会和自动档混淆",
      len([l for l, _ in _o_sw]) == len(set(l for l, _ in _o_sw))
      and dict(_o_sw)[_o_sw[0][0]] is None
      and all(lab.startswith('[S] ') for lab, codec in _o_sw[1:])
      and not any(lab.startswith('[S] ') for lab, _ in _o2))

# ── EE. 编码器判据只有一份，且"清单记的"="实际跑的" ──────────────────────
# 以前判据长在 _build_encoding_args 里，而指纹/拼接/GPU 路各读各的 encoder_param['codec']
# （那是页面写的）——页面没勾加速时写的是 libx264，渲染器却自己探测，账面值从来没进过
# ffmpeg 命令行。现在 resolve_encoder 是唯一判据，选完写回同一个字典。
from utils.Quadrants.RenderIO import resolve_encoder as _resolve, detect_hw_encoder as _detect  # noqa: E402
_d_codec = _detect()[0]
_p1 = {'hwaccel': True, 'codec': 'h264_qsv'}
check("EE1 点名（hwaccel+codec）就用点名的那个，并写回字典",
      _resolve(_p1) == 'h264_qsv' and _p1['codec'] == 'h264_qsv', str(_p1))
_p2 = {'hwaccel': False, 'codec': 'libx264'}
check("EE2 没点名就用实探结果（页面写什么都没用），并覆盖写回",
      _resolve(_p2) == _d_codec and _p2['codec'] == _d_codec,
      f"实探={_d_codec} 字典={_p2}")
_p3 = {'codec': 'h264_amf'}
check("EE3 只给 codec 不开 hwaccel → 仍按实探（判据不许有第二份）",
      _resolve(_p3) == _d_codec, str(_p3))
_g_e = SU.VideoGenerator({'resolution': [320, 240], 'bitrate': 500,
                          'hwaccel': True, 'codec': 'h264_qsv'}, dict(STYLE), 't')
_a_e = _g_e._build_encoding_args()
check("EE4 经典路的 -vcodec 就是从这一个判据来的（且带该编码器的调参）",
      _a_e[:2] == ['-vcodec', 'h264_qsv'] and _g_e.encoder_param['codec'] == 'h264_qsv',
      str(_a_e[:5]))

# 真跑一次"点了一个本机跑不动的编码器"：兜底必须把片段救回来，而且清单要改成
# 实际用的 libx264 —— 这条同时验到用户的保底与"记的=用的"，不是文本断言。
box_e = sandbox()
_src_e = make_media(box_e, seconds=2.0)
_png_e = os.path.join(box_e, 'b.png')
from PIL import Image as _Ie          # noqa: E402
_Ie.new('RGBA', (320, 240), (3, 4, 5, 255)).save(_png_e)
_cfg_e = {'intro': [], 'ending': [],
          'main': [{'id': 900, 'clip_id': '900_M', 'song_name': 'E', 'level_index': 4,
                    'level': 'MASTER', 'duration': 2.0, 'start': 0.0, 'end': 2.0,
                    'text': '', 'main_image': _png_e, 'full_image': '', 'video': _src_e}]}
_dir_e = os.path.join(box_e, 'clips')
os.makedirs(_dir_e, exist_ok=True)
# RMS 缓存是进程级的，先按渲染侧同一个 resolver 填上，别把 volumedetect 的耗时算进这段
SU.measure_audio_gain_db(SU.resolve_clip_video_path(_cfg_e['main'][0]), 0.0, 2.0)
_enc_e = {'hwaccel': True, 'brand': 'NVIDIA', 'codec': 'h264_notsuchencoder',
          'resolution': [320, 240], 'bitrate': 500, 'fps': 30}
_failed_e = SU.render_all_video_clips(_cfg_e, _dir_e, dict(TRANS), _enc_e,
                                      dict(STYLE), 'eetest', True) or []
_made_e = sorted(f for f in os.listdir(_dir_e) if f.endswith('.mp4'))
_man_e = SU.read_render_manifest(_dir_e) or {}
_sig_libx = SU.global_render_signature({**_enc_e, 'codec': 'libx264'}, dict(STYLE), dict(TRANS))
_sig_bogus = SU.global_render_signature({**_enc_e, 'codec': 'h264_notsuchencoder'},
                                        dict(STYLE), dict(TRANS))
check("EE5 点名一个跑不动的编码器：片段照样出片（软编兜底救回来，不静默丢段）",
      _made_e == ['0_900.mp4'] and not _failed_e,
      f"产物={_made_e} 失败清单={len(_failed_e)}")
check("EE6 兜底之后清单记的是 libx264（既不是一开始点名的，也不是那个跑不动的名字）",
      _man_e.get('global') == _sig_libx and _man_e.get('global') != _sig_bogus,
      f"清单={_man_e.get('global')} 期望={_sig_libx} 旧账面={_sig_bogus}")
_qr_head_e = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                             '8394015:utils/Quadrants/QuadRenderer.py'],
                            capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
_judge_call = "codec=resolve_encoder(encoder_param)"
_no_judge = 'resolve_encoder' not in _su_head and 'resolve_encoder' not in _qr_head_e
_no_writeback = _judge_call not in _qr_head_e
check("EE7 反向验证（改前必红）：8394015 既没有统一判据，GPU 路也不接这个判据",
      _no_judge and _no_writeback,
      f"基线有统一判据={not _no_judge} 基线 GPU 接判据={not _no_writeback}")
# 这一轮把两条路并到同一个判据上：GPU 路以前刻意不接页面的选择（理由是"自动时它是
# libx264，软编与 cv2 解码抢核"），而那个前提在自动档改写实探结果之后已经不成立了。
_qr_src_e = open(os.path.join(REPO, "utils", "Quadrants", "QuadRenderer.py"),
                encoding="utf-8").read()
check("EE8 两条路的编码器由同一个判据决定（GPU 路也接 resolve_encoder，不再另写一份）",
      _judge_call in _qr_src_e and "encoder_param['codec'] = ctx.codec" not in _qr_src_e,
      f"GPU 接判据={_judge_call in _qr_src_e}")
# 调参表也只剩一份（以前 SegmentUtils 与 get_ffmpeg_encoder_args 各有一份同样的内容）
from utils.Variables import HW_ENCODERS as _ROWS, codec_for_brand as _c4b   # noqa: E402
from utils.Quadrants.RenderIO import (encoder_tuning as _tune,                 # noqa: E402
                                      get_ffmpeg_encoder_args as _eargs)
_TUNE = {row['codec']: row['tuning'] for row in _ROWS}
_su_src_e = open(os.path.join(REPO, "utils", "SegmentUtils.py"), encoding="utf-8").read()
_rio_src_e = open(os.path.join(REPO, "utils", "Quadrants", "RenderIO.py"),
                  encoding="utf-8").read()
check("EE9 编码器只有一张表：SegmentUtils 与 RenderIO 都不再自带清单，取用走 encoder_tuning",
      '_HW_ENCODER_TUNING = {' not in _su_src_e and 'encoder_tuning(codec)' in _su_src_e
      and '_HW_ENCODERS = [' not in _rio_src_e and 'HW_ENCODER_TUNING = {' not in _rio_src_e,
      f"SU 残留={'_HW_ENCODER_TUNING = {' in _su_src_e} RIO 残留={'HW_ENCODER_TUNING = {' in _rio_src_e}")
check("EE13 品牌可反查到该品牌编码器之一；品牌 None 的选项也正常保留",
      all(_c4b(row['brand']) in [r['codec'] for r in _ROWS
                                 if r['brand'] == row['brand']]
          for row in _ROWS if row['brand'])
      and len(_enc_opts([_VT])) == 2 and len(_enc_opts([])) == 1,
      f"品牌行={sum(1 for r in _ROWS if r['brand'])}")
# H.265/HEVC 是软件档，不能混进硬件实探（否则 detect_hw_encoder 可能把它当"最优硬件"）。
from utils.Variables import encoder_probe_order as _probe_order  # noqa: E402
from utils.Quadrants.IslandConcat import _annexb_bsf as _bsf  # noqa: E402
_p5 = {'hwaccel': True, 'codec': 'libx265'}
check("EE14 软件 H.265 能点名（走显式分支），且不参与硬件实探",
      _resolve(_p5) == 'libx265' and 'libx265' not in [c for c, _ in _probe_order()],
      f"resolve={_p5} 实探候选={_probe_order()}")
check("EE15 libx265 的 mp4 标签是 hvc1（QuickTime/苹果系可识别），参数来自唯一那张表",
      _eargs('libx265', '9k') == ['-c:v', 'libx265', '-b:v', '9k'] + _tune('libx265')
      and '-tag:v' in _tune('libx265') and 'hvc1' in _tune('libx265'),
      f"参数={_eargs('libx265', '9k')}")
check("EE16 island 直拼按编码器选 Annex B 滤镜（HEVC 不能套 H.264 的 bsf）",
      _bsf('libx265') == 'hevc_mp4toannexb' and _bsf('hevc_nvenc') == 'hevc_mp4toannexb'
      and _bsf('libx264') == 'h264_mp4toannexb' and _bsf(None) == 'h264_mp4toannexb')
# 同批片段最终按 -c copy 拼接：H.265 失败若静默换 H.264，逐段都能播但整支接不起来。
from utils.Variables import fallback_encoder_on_failure as _fallback_codec  # noqa: E402
check("EE17 编码失败只允许同族回退：H.264→libx264；H.265 不跨族退回 H.264",
      _fallback_codec('h264_nvenc') == 'libx264'
      and _fallback_codec('h264_qsv') == 'libx264'
      and _fallback_codec('libx265') is None
      and _fallback_codec('hevc_nvenc') is None
      and _fallback_codec('libx264') is None
      and _fallback_codec(None) is None,
      f"libx265→{_fallback_codec('libx265')} nvenc→{_fallback_codec('h264_nvenc')}")
import utils.Quadrants.IslandConcat as _IC_e                                  # noqa: E402
from utils.Quadrants.IslandConcat import _run_ffmpeg_encode_with_fallback as _run_fb  # noqa: E402
_calls_e = []
_orig_run_e = _IC_e._run_subprocess_checked
def _fake_run_e(cmd, stage):
    _calls_e.append(stage)
    raise RuntimeError("forced")
try:
    _IC_e._run_subprocess_checked = _fake_run_e
    try:
        _run_fb(['ffmpeg'], os.path.join(sandbox(), 'never.mp4'), 'libx265', '1k', 't')
        _hevc_tries = list(_calls_e)
    except RuntimeError:
        _hevc_tries = list(_calls_e)
    _calls_e.clear()
    try:
        _run_fb(['ffmpeg'], os.path.join(sandbox(), 'never.mp4'), 'h264_nvenc', '1k', 't')
    except RuntimeError:
        pass
    _nvenc_tries = list(_calls_e)
finally:
    _IC_e._run_subprocess_checked = _orig_run_e
check("EE18 H.265 失败只试一次；H.264 硬编失败才会再试 libx264",
      len(_hevc_tries) == 1 and 'libx265' in _hevc_tries[0]
      and len(_nvenc_tries) == 2 and 'libx264' in _nvenc_tries[1],
      f"HEVC={_hevc_tries} NVENC={_nvenc_tries}")
check("EE19 SegmentUtils 两处逐段回退都走同一条同族判据，不再无条件改 x264",
      _su_src_e.count('fallback_encoder_on_failure(') == 2
      and "cmd = _make_cmd(['-vcodec', 'libx264'" not in _su_src_e,
      f"helper 调用={_su_src_e.count('fallback_encoder_on_failure(')}")
check("EE10 每个编码器的 -c:v/-b:v 参数就是从这份表拼出来的（逐条对）",
      all(_eargs(c, "9k") == ['-c:v', c, '-b:v', "9k"] + _tune(c) for c in _TUNE),
      f"表里 {len(_TUNE)} 个编码器")
check("EE11 认不出的编码器名一律按 libx264 兜底（不把未知名字送进 ffmpeg）",
      _eargs('h264_notsuch', '9k') == ['-c:v', 'libx264', '-b:v', "9k"] + _tune('libx264')
      and _tune('h264_notsuch') == _tune('libx264'))
# GPU 路的上下文：给了 codec 就不再自己探测——配合 EE8（调用处把 resolve 的结果递进来），
# 两条路拿到的是同一个编码器；没给才实探（老行为，直接构造上下文的地方照旧可用）。
import utils.Quadrants.QuadRenderer as _QR_e        # noqa: E402
check("EE12 RenderContext 收到 codec 就用它、没给才实探（GPU 与经典同值的落点）",
      _QR_e.RenderContext((320, 240), codec='h264_qsv').codec == 'h264_qsv'
      and _QR_e.RenderContext((320, 240)).codec == _d_codec,
      f"给了=h264_qsv 没给={_QR_e.RenderContext((320, 240)).codec}")

# ── K. 跳过判据：参数不变仍复用，参数变了必须重渲 ────────────────────
box = sandbox()
clips = os.path.join(box, 'clips')
os.makedirs(clips)
cfgs = resources()
nm = names_of(cfgs)
for name in nm:                       # 造 4 个非零字节的"已渲染"片段
    with open(os.path.join(clips, name), 'wb') as f:
        f.write(b'\x00' * 2048)

csigs = ({name: SU.clip_render_signature(cfg) for name, cfg in nm.items()}
         if hasattr(SU, 'clip_render_signature') else None)
gsig = SU.global_render_signature(ENCODER, STYLE, TRANS) if gsig_exists else None

res = call_check(cfgs, clips, global_sig=gsig, clip_sigs=csigs)
check("K1 新代码要求能接受指纹参数", res is not None)
if res:
    to_render, existing = res
    check("K2 无 manifest 的旧片段必须重建，不能验证的产物不复用",
          len(to_render) == len(nm) and len(existing) == 0,
          f"to_render={[c['id'] for c in to_render]}")

    # 写出 manifest（同参数）后再查：依然全部跳过
    if hasattr(SU, 'write_render_manifest'):
        SU.write_render_manifest(clips, gsig, csigs)
        res2 = call_check(cfgs, clips, global_sig=gsig, clip_sigs=csigs)
        check("K3 同参数 + 同素材：manifest 命中，仍然全部跳过",
              res2 is not None and len(res2[0]) == 0, str(res2))

        # 换分辨率：必须全部进 to_render
        gsig_b = SU.global_render_signature({**ENCODER, 'resolution': [1920, 1080]},
                                           STYLE, TRANS)
        res3 = call_check(cfgs, clips, global_sig=gsig_b, clip_sigs=csigs)
        check("K4 换分辨率后旧片段必须判废（S2 主案）",
              res3 is not None and len(res3[0]) == len(nm),
              f"to_render={len(res3[0]) if res3 else '-'}")

        # 只改其中一首的 start：只有那一段判废（manifest 里记的仍是旧指纹）
        cfgs_c = resources()
        cfgs_c['main'][0]['start'] = 7.5
        nm_c = names_of(cfgs_c)
        csigs_c = {name: SU.clip_render_signature(cfg) for name, cfg in nm_c.items()}
        res4 = call_check(cfgs_c, clips, global_sig=gsig, clip_sigs=csigs_c)
        check("K5 参数不变时按片段粒度判定（改 start 的那段进 to_render）",
              res4 is not None and len(res4[0]) == 1
              and res4[0][0]['start'] == 7.5,
              f"to_render={[(c['id'], c.get('start')) for c in (res4[0] if res4 else [])]}")

        # 旧包没有可核验的片段指纹，首次重建后才可按签名复用
        legacy = {name: SU.LEGACY_SIGNATURE for name in nm}
        SU.write_render_manifest(clips, gsig, legacy)
        res5 = call_check(cfgs, clips, global_sig=gsig, clip_sigs=csigs)
        check("K6 legacy 条目缺少真实指纹，参数不变也必须重建",
              res5 is not None and len(res5[0]) == len(nm), str(res5))
        res6 = call_check(cfgs, clips, global_sig=gsig_b, clip_sigs=csigs)
        check("K7 参数一变，legacy 条目也必须作废",
              res6 is not None and len(res6[0]) == len(nm), str(res6))
    else:
        for n in ("K3 同参数 + 同素材：manifest 命中，仍然全部跳过",
                  "K4 换分辨率后旧片段必须判废（S2 主案）",
                  "K5 参数不变时按片段粒度判定（改 start 的那段进 to_render）",
                  "K6 legacy 条目缺少真实指纹，参数不变也必须重建",
                  "K7 参数一变，legacy 条目也必须作废"):
            check(n, False, "write_render_manifest 不存在")

# ── L. 拼接清单以本次渲染为准，不收目录里的遗留文件 ──────────────────
box2 = sandbox()
clips2 = os.path.join(box2, 'clips2')
os.makedirs(clips2)
src = make_media(box2, seconds=0.4)
cfgs2 = resources(n_main=2)                        # 本次共 3 段：0 intro、1-2 main… 见 names_of
nm2 = names_of(cfgs2)                              # 实际是 0,1,2,3 共 4 个（intro+2 main+ending）
for name in nm2:
    shutil.copyfile(src, os.path.join(clips2, name))
# 遗留：上一轮名单更长时多出来的下一号（编号不撞，旧的 listdir 口径会照收并拼到尾巴上）
leftover = f"{len(nm2)}_1999.mp4"
shutil.copyfile(src, os.path.join(clips2, leftover))
probe = SU.sort_video_files([f for f in os.listdir(clips2) if f.endswith('.mp4')])
check("L1 前提成立：遗留文件按旧的 listdir 口径确实会被收进拼接清单",
      leftover in probe and probe[-1] == leftover, str(probe))
# 编号撞车时更糟：旧文件与新文件同前缀，谁被收下来取决于 os.listdir 的顺序
clash = "0_8888.mp4"
shutil.copyfile(src, os.path.join(clips2, clash))
probe2 = SU.sort_video_files([f for f in os.listdir(clips2) if f.endswith('.mp4')])
zero_entries = [f for f in probe2 if f.startswith('0_')]
check("L1b 前提成立：同编号的新旧文件只有一份能进清单，收哪份没人管",
      len(zero_entries) == 1, str(probe2))
if hasattr(SU, 'write_render_manifest'):
    SU.write_render_manifest(clips2,
                             SU.global_render_signature(ENCODER, STYLE, TRANS),
                             {name: SU.clip_render_signature(cfg) for name, cfg in nm2.items()})
    out = SU.combine_full_video_direct(clips2, 'tester')
    listed = open(os.path.join(clips2, 'mp4_files.txt'), encoding='utf-8').read()
    check("L2 拼接清单只含本次渲染的片段，不含遗留与撞号文件",
          listed.count('.mp4') == len(nm2) and leftover not in listed
          and clash not in listed,
          listed.replace('\n', ' | '))
    check("L3 拼接产物存在且非零字节", os.path.getsize(out) > 0 if out else False, str(out))
    # L4：concat 只认 mp4_files.txt 这种清单文件，所以 txt 必须继续由代码重写；
    #     而清单本身不能少号——实测漏拦时 4 段拼成 3 段、时长 1.6s→1.22s 一声不响。
    with open(os.path.join(clips2, 'mp4_files.txt'), 'w', encoding='utf-8') as f:
        f.write("file '上一轮留下的陈旧清单.mp4'\n")
    SU.combine_full_video_direct(clips2, 'tester')
    rewritten = open(os.path.join(clips2, 'mp4_files.txt'), encoding='utf-8').read()
    check("L4 陈旧 mp4_files.txt 每次拼接都被重写（concat 只认这份 txt）",
          '陈旧' not in rewritten and rewritten.count('.mp4') == len(nm2),
          rewritten.replace('\n', ' | '))
    g2 = SU.global_render_signature(ENCODER, STYLE, TRANS)
    hole = {n: SU.clip_render_signature(cfg) for n, cfg in nm2.items()}
    hole.pop(sorted(hole)[1])            # 抽掉中间一号
    SU.write_render_manifest(clips2, g2, hole)
    try:
        SU.combine_full_video_direct(clips2, 'tester')
        check("L5 清单编号不连续必须拦住（不许静默缺段）", False, "没报错，拼出了缺段成片")
    except ValueError as e:
        check("L5 清单编号不连续必须拦住（不许静默缺段）", '不连续' in str(e), str(e)[:90])
    else:
        check("L5 清单编号不连续必须拦住（不许静默缺段）", False, "抛的不是 ValueError")
else:
    check("L2 拼接清单只含本次的 3 个片段，不含遗留文件", False, "没有 manifest 通道")
    check("L3 拼接产物存在且非零字节", False, "没有 manifest 通道")

# ── M. 背景长度探测不到时不发越界 -ss（S5）──────────────────────────
real_get = SU.get_bg_duration
try:
    gen = SU.InfoSegmentGenerator(dict(ENCODER), dict(STYLE), 'test')
    cfg = {'bg_offset': 505.0, 'duration': 10.0}     # 505 % 50 = 5.0，取模后仍要发 -ss
    SU.get_bg_duration = lambda p: 0.0          # 模拟 ffprobe 失败
    check("M1 探测不到背景长度时不发 -ss（S5）",
          gen._bg_seek_args('bg.mp4', cfg) == [],
          str(gen._bg_seek_args('bg.mp4', cfg)))
    check("M2 探测不到背景长度时 offset 归零，与 loop 兜底起点一致",
          gen._bg_offset('bg.mp4', cfg) == 0.0)
    SU.get_bg_duration = lambda p: 50.0         # 正常：60.4s 素材换过后的长度
    check("M3 正常长度下 offset 仍按一轮取模",
          gen._bg_offset('bg.mp4', cfg) == 5.0,
          str(gen._bg_offset('bg.mp4', cfg)))
    check("M4 取模后的 offset 才允许发 -ss",
          gen._bg_seek_args('bg.mp4', cfg) == ['-ss', '5.000'],
          str(gen._bg_seek_args('bg.mp4', cfg)))
finally:
    SU.get_bg_duration = real_get

# ── N. 页 6 的码率必须落到 encoder_param（S1，源码级）────────────────
p6 = open(os.path.join(REPO, 'st_pages', '6_Compostie_Videos.py'), encoding='utf-8').read()
tree6 = ast.parse(p6)
_bitrate_assigns = []
for node in ast.walk(tree6):
    if isinstance(node, ast.Assign):
        for tgt in node.targets:
            if (isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name)
                    and tgt.value.id == 'encoder_param'
                    and isinstance(tgt.slice, ast.Constant)
                    and tgt.slice.value == 'bitrate'):
                _bitrate_assigns.append(node.lineno)
# 预设分支与自定义分支各一次：要求至少两处赋值
check("N1 码率写进 encoder_param 的赋值在两条码率路线上都存在",
      len(_bitrate_assigns) >= 2, f"行 {_bitrate_assigns}")
_save_fn = next((n for n in ast.walk(tree6)
                 if isinstance(n, ast.FunctionDef) and n.name == 'save_video_render_config'),
                None)
_save_src = ast.dump(_save_fn) if _save_fn else ''
check("N2 保存配置不再引用未定义的 selected_bitrate",
      'selected_bitrate' not in _save_src,
      ' '.join(l.strip() for l in p6.splitlines()[328:335]))
# 反向对照：v1.2.6 那份页 6 必须两条都红
old6 = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                       'cd322c3:st_pages/6_Compostie_Videos.py'],
                      capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
if old6:
    t_old = ast.parse(old6)
    old_assigns = sum(1 for node in ast.walk(t_old) if isinstance(node, ast.Assign)
                      for tgt in node.targets
                      if (isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name)
                          and tgt.value.id == 'encoder_param'
                          and isinstance(tgt.slice, ast.Constant)
                          and tgt.slice.value == 'bitrate'))
    old_fn = next((n for n in ast.walk(t_old) if isinstance(n, ast.FunctionDef)
                   and n.name == 'save_video_render_config'), None)
    check("N3 反向对照：v1.2.6 的页 6 只有预设分支赋值码率", old_assigns == 1, f"{old_assigns} 处")
    check("N4 反向对照：v1.2.6 的 save_video_render_config 引用了 selected_bitrate",
          'selected_bitrate' in ast.dump(old_fn) if old_fn else False)

# ── O. 真跑渲染：指纹失效必须体现在"重新编码"上，而不只是签名函数单测 ──
BG = os.path.join(REPO, 'assets', 'BgClips', 'bg.mp4')
if find_ffmpeg('ffmpeg') and os.path.exists(BG):
    box3 = sandbox()
    clips3 = os.path.join(box3, 'clips3')
    os.makedirs(clips3)
    info = lambda i: {'id': i, 'duration': 1.0, 'text': '', 'bg_page': False,
                      'no_overlay': True, 'no_sound': True}
    # main 段给真素材（谱面 mp4 + 成绩板 png）：现在 main 缺失/为空会直接走失败通道，
    # 拿不到 main 就没法验证"跳过 / 判废 / 补渲"这套行为在真实渲染里成立
    from PIL import Image as _Img
    o_src = make_media(box3, seconds=0.4)
    o_png = os.path.join(box3, 'board.png')
    _Img.new('RGBA', (320, 240), (10, 20, 30, 255)).save(o_png)
    main_one = {'id': 5000, 'clip_id': '5000_MASTER', 'song_name': 'M', 'level_index': 0,
                'duration': 0.4, 'start': 0.0, 'end': 0.4, 'text': '',
                'main_image': o_png, 'full_image': '', 'video': o_src}
    res3 = {'intro': [info('intro_1')], 'main': [main_one], 'ending': [info('ending_1')]}
    enc_small = {'resolution': [320, 240], 'bitrate': 500, 'hwaccel': False,
                 'brand': None, 'codec': 'libx264'}

    def mtimes(d):
        return {f: os.path.getmtime(os.path.join(d, f))
                for f in os.listdir(d) if f.endswith('.mp4')}

    def probed_size(path):
        exe = find_ffmpeg('ffprobe')
        r = subprocess.run([exe, '-v', 'error', '-select_streams', 'v:0',
                            '-show_entries', 'stream=width,height', '-of', 'csv=p=0', path],
                           capture_output=True, text=True)
        return r.stdout.strip().replace(',', 'x')

    first = SU.render_all_video_clips(res3, clips3, TRANS, enc_small, STYLE, False)
    m3 = SU.read_render_manifest(clips3)
    check("O1 真渲三段（头/主/尾）：无失败、产物非零、指纹清单记下三段",
          (first or []) == [] and m3 and len(m3['clips']) == 3
          and all(os.path.getsize(os.path.join(clips3, n)) > 0 for n in m3['clips']),
          f"failed={first} clips={sorted(m3['clips']) if m3 else None}")
    t0 = mtimes(clips3)
    SU.render_all_video_clips(res3, clips3, TRANS, enc_small, STYLE, False)
    check("O2 同参数再渲：没有重新编码（mtime 不变，缓存没被指纹打废）", mtimes(clips3) == t0,
          f"{sorted(t0)}")
    SU.render_all_video_clips(res3, clips3, TRANS, {**enc_small, 'resolution': [640, 480]},
                              STYLE, False)
    t1 = mtimes(clips3)
    check("O3 换分辨率再渲：所有片段都被重新编码（mtime 变新，S2 主案的行为证据）",
          all(t1[n] > t0[n] for n in t0), str({n: (t0[n], t1[n]) for n in t0}))
    one = sorted(t1)[0]
    check("O4 重编后的产物确实是新分辨率", probed_size(os.path.join(clips3, one)) == '640x480',
          probed_size(os.path.join(clips3, one)))
    os.remove(os.path.join(clips3, one))
    SU.render_all_video_clips(res3, clips3, TRANS, {**enc_small, 'resolution': [640, 480]},
                              STYLE, False)
    t2 = mtimes(clips3)
    check("O5 手工删掉的那段被单独补渲，其余片段不动",
          one in t2 and all(t2[n] == t1[n] for n in t1 if n != one),
          f"{sorted(t2)}")
    check("O6 补渲后指纹清单重新覆盖三段",
          len((SU.read_render_manifest(clips3) or {}).get('clips') or {}) == 3)
    # O7：把真渲染出来的三段（1.0s + 0.4s + 1.0s，带 fade/apad 链）拼一次，
    #     量出"产物时长 vs 各段之和"的真实漂移，用它给 combine 的容差定标
    o_out = SU.combine_full_video_direct(clips3, 'freshness')
    o_names = sorted((SU.read_render_manifest(clips3) or {}).get('clips') or {})
    o_in = sum(SU._probe_duration(os.path.join(clips3, n)) for n in o_names)
    o_got = SU._probe_duration(o_out)
    o_drift = abs(o_got - o_in)
    print(f"      [定标] {len(o_names)} 段真产物拼接：输入之和 {o_in:.3f}s / 产物 {o_got:.3f}s "
          f"/ 漂移 {o_drift * 1000:.1f} ms")
    check("O7 真产物拼接的漂移在容差内（容差既不是摆设也不会误报）",
          o_drift <= max(0.5, 0.03 * len(o_names)), f"漂移 {o_drift * 1000:.1f}ms")
    check("O8 拼接产物存在且非零字节、无 .part 残留",
          os.path.getsize(o_out) > 0 and not os.path.exists(o_out + '.part'), str(o_out))
    shutil.rmtree(box3, ignore_errors=True)
else:
    print("O 组未执行：本机找不到可用的 ffmpeg/ffprobe，或随包 assets/BgClips/bg.mp4 不在")

# ── P. 输入素材缺失：只干掉那一段，别干掉整场（S3）──────────────────
from PIL import Image

box4 = sandbox()
clips4 = os.path.join(box4, 'clips4')
os.makedirs(clips4)
src4 = make_media(box4, seconds=0.4)
png4 = os.path.join(box4, 'board.png')
Image.new('RGBA', (320, 240), (10, 20, 30, 255)).save(png4)


def main_clip(idx, video=src4, image=png4):
    return {'id': idx, 'clip_id': f"{idx}_MASTER", 'song_name': f'S{idx}', 'level_index': 0,
            'duration': 0.4, 'start': 0.0, 'end': 0.4, 'text': '',
            'main_image': image, 'full_image': '', 'video': video}


broken = main_clip(2001, video='')          # 配置里就是空路径（页 4「仍要生成（缺失项留空）」的产物）
g4 = SU.VideoSegmentGenerator(dict(ENCODER), dict(STYLE), 'probe')
raised = None
try:
    g4._build_ffmpeg_command(broken)
except Exception as e:                       # noqa: BLE001 - 就是要看它抛什么
    raised = e
check("P1 缺谱面视频时必须拒绝拼命令，而不是把 None 塞进 -i",
      type(raised).__name__ == 'MissingClipInputError',
      f"{type(raised).__name__}: {raised}")
check("P2 缺失原因里要点名是哪个素材", bool(raised) and 'video' in str(raised).lower(),
      str(raised)[:80])

res4 = {'intro': [], 'main': [main_clip(2000), broken], 'ending': []}
crashed = None
failed4 = None
try:
    failed4 = SU.render_all_video_clips(res4, clips4, TRANS,
                                        {**ENCODER, 'resolution': [320, 240], 'bitrate': 500},
                                        STYLE, False)
except Exception as e:                       # noqa: BLE001
    crashed = e
check("P3 一段素材缺失不再让整场渲染抛异常", crashed is None,
      f"{type(crashed).__name__}: {crashed}" if crashed else "")
check("P4 缺失那段进入失败清单并带原因，好片段照常产出",
      failed4 is not None and len(failed4) == 1 and '2001' in failed4[0]
      and os.path.exists(os.path.join(clips4, '0_2000.mp4')),
      str(failed4))
check("P5 失败的那段不写进指纹清单（下次仍会补渲）",
      '1_2001.mp4' not in ((SU.read_render_manifest(clips4) or {}).get('clips') or {}),
      str(sorted((SU.read_render_manifest(clips4) or {}).get('clips') or {})))
shutil.rmtree(box4, ignore_errors=True)

# ── Q. 配置里没有 main：不能报"零失败"（S4）────────────────────────
box5 = sandbox()
clips5 = os.path.join(box5, 'clips5')
os.makedirs(clips5)
ret5 = SU.render_all_video_clips({'intro': [], 'ending': []}, clips5, TRANS,
                                 {**ENCODER, 'resolution': [320, 240], 'bitrate': 500},
                                 STYLE, False)
check("Q1 缺 main 时返回非空失败清单（页面 `or []` 才拦得住）",
      isinstance(ret5, list) and len(ret5) > 0, repr(ret5))
check("Q2 失败原因要说清是配置缺 main", bool(isinstance(ret5, list) and ret5)
      and 'main' in str(ret5), str(ret5))
check("Q3 这种早退不留下半份指纹清单（不冒充渲过）",
      not os.path.exists(os.path.join(clips5, SU.RENDER_MANIFEST_NAME)))
shutil.rmtree(box5, ignore_errors=True)

# ── R. 拼接产物：失败不许留下"看起来成功"的东西（S6）─────────────────
box6 = sandbox()
clips6 = os.path.join(box6, 'clips6')
os.makedirs(clips6)
src6 = make_media(box6, seconds=0.4)
cfgs6 = resources(n_main=2)
nm6 = names_of(cfgs6)
for i, name in enumerate(nm6):
    shutil.copyfile(src6, os.path.join(clips6, name))
g6 = SU.global_render_signature(ENCODER, STYLE, TRANS)
SU.write_render_manifest(clips6, g6, {n: SU.clip_render_signature(c) for n, c in nm6.items()})
out6 = SU.combine_full_video_direct(clips6, 'ok')
_inputs_total = sum(SU._probe_duration(os.path.join(clips6, n)) for n in nm6)
_out_dur = SU._probe_duration(out6)
check("R1 正常拼接：产物非零、无 .part 残留、时长对得上各段之和",
      os.path.getsize(out6) > 0 and not os.path.exists(out6 + '.part')
      and abs(_out_dur - _inputs_total) <= max(0.5, 0.03 * len(nm6)),
      f"输入之和 {_inputs_total:.3f}s / 产物 {_out_dur:.3f}s")

# 把中间一段换成不是 mp4 的东西，看拼接是否留下"上一次的成片"或半成品
bad = os.path.join(clips6, sorted(nm6)[1])
with open(bad, 'wb') as f:
    f.write(b'this is definitely not an mp4 stream\n' * 8)
prev = os.path.getmtime(out6)
err6 = None
try:
    SU.combine_full_video_direct(clips6, 'ok')
except Exception as e:                       # noqa: BLE001
    err6 = e
print(f"      [探针] 坏素材拼接：{type(err6).__name__ if err6 else '没抛异常'}: {str(err6)[:120] if err6 else ''}")
check("R2 拼接失败必须抛错（不能静默返回旧成片路径）", err6 is not None, str(err6)[:80])
check("R3 失败不留 .part 半成品",
      not any(f.endswith('.part') for f in os.listdir(clips6)),
      str([f for f in os.listdir(clips6) if '.part' in f]))
check("R4 失败时上一次的成功成片不被就地破坏（时间戳未变）",
      os.path.exists(out6) and os.path.getmtime(out6) == prev, str(prev))
shutil.rmtree(box6, ignore_errors=True)

# ── S. GPU 路的拼接是否也走同一份清单判据 ────────────────────────────
try:
    from utils.Quadrants import IslandConcat as IC
    have_ic = True
except Exception as e:                       # noqa: BLE001
    have_ic = False
    print(f"      (导入 utils.Quadrants.IslandConcat 失败，S 组跳过：{type(e).__name__}: {e})")

if have_ic:
    box7 = sandbox()
    clips7 = os.path.join(box7, 'clips7')
    temp7 = os.path.join(box7, 'temp_generated')
    os.makedirs(clips7)
    os.makedirs(temp7)
    src7 = make_media(box7, seconds=0.4)
    cfgs7 = resources(n_main=2)
    nm7 = names_of(cfgs7)
    for name in nm7:
        shutil.copyfile(src7, os.path.join(clips7, name))
    g7 = SU.global_render_signature(ENCODER, STYLE, TRANS)
    SU.write_render_manifest(clips7, g7,
                             {n: SU.clip_render_signature(c) for n, c in nm7.items()})
    # 目录里再丢一个编号接在后面、但**不属于本次清单**的遗留片段
    leftover7 = f"{len(nm7)}_7777.mp4"
    shutil.copyfile(src7, os.path.join(clips7, leftover7))

    real_temp_root = IC.TEMP_ROOT
    try:
        IC.TEMP_ROOT = temp7
        out7 = IC.combine_full_video_direct(clips7)
        got7 = SU._probe_duration(out7)
        want7 = sum(SU._probe_duration(os.path.join(clips7, n)) for n in nm7)
        check("S1 GPU 路拼接也按渲染清单取段（遗留文件不进成片）",
              abs(got7 - want7) <= max(0.5, 0.03 * len(nm7)),
              f"清单之和 {want7:.3f}s / 产物 {got7:.3f}s（含遗留应为 {want7 + 0.4:.3f}s）")

        # 坏片段：旧写法 check=True 只报返回码，甚至可能拼成短的还返回 0
        bad7 = os.path.join(clips7, sorted(nm7)[1])
        with open(bad7, 'wb') as f:
            f.write(b'definitely not an mp4\n' * 6)
        err7 = None
        try:
            IC.combine_full_video_direct(clips7)
        except Exception as e:               # noqa: BLE001
            err7 = e
        check("S2 GPU 路遇到坏片段必须抛错并点名",
              err7 is not None and 'mp4' in str(err7),
              f"{type(err7).__name__ if err7 else '没抛异常'}: {str(err7)[:90]}")
    finally:
        IC.TEMP_ROOT = real_temp_root
    shutil.rmtree(box7, ignore_errors=True)

    ic_src = open(os.path.join(REPO, 'utils', 'Quadrants', 'IslandConcat.py'),
                  encoding='utf-8').read()
    check("S3 IslandConcat 两个拼接入口都取渲染清单",
          ic_src.count('concat_clip_list(') >= 2, str(ic_src.count('concat_clip_list(')))
    sr_src = open(os.path.join(REPO, 'utils', 'Quadrants', 'SafeRender.py'),
                  encoding='utf-8').read()
    check("S4 SafeRender 回退补渲接住了失败清单",
          'fb_failed = render_all_video_clips' in sr_src and 'if fb_failed:' in sr_src)
    old_sr = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                             'cd322c3:utils/Quadrants/SafeRender.py'],
                            capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
    check("S5 反向对照：v1.2.6 的 SafeRender 确实把返回值丢了",
          bool(old_sr) and 'render_all_video_clips(' in old_sr
          and 'fb_failed' not in old_sr)

# ── T. 取消：进程真的被终止，循环真的停下（S7 的前半）──────────────
try:
    from utils.Quadrants.RenderIO import (run_owned_complete, set_active_render_job,
                                          clear_active_render_job)
    from utils.Quadrants.SafeRender import RenderJob, RenderCancelled
    have_job_api = True
except Exception as e:                       # noqa: BLE001
    have_job_api = False
    print(f"      (拿不到 RenderJob/run_owned_complete，T 组跳过：{e})")

if have_job_api and find_ffmpeg('ffmpeg'):
    box8 = sandbox()
    ff = find_ffmpeg('ffmpeg')
    # 一条要跑几十秒的命令：0.6 秒后取消，若登记生效它应该在 1~2 秒内就没影了。
    # 上一版用默认档，实测本机 **0.90s 就编完了**——取消落在飞行中成了抛硬币，
    # T2 会拿到 (0, '', '') 而报"编码没以非零码收场"（假失败）。改成 640x480/300s +
    # veryslow + 单线程（估 ~40s），并在取消前先证进程真的还在跑。
    long_cmd = [ff, '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                '-i', 'nullsrc=size=640x480:rate=60:duration=300',
                '-preset', 'veryslow', '-threads', '1', '-y',
                os.path.join(box8, 'long.mp4')]
    job8 = RenderJob('t1')
    set_active_render_job(job8)
    holder = {}

    def _t1():
        try:
            holder['res'] = run_owned_complete(long_cmd)
        except RenderCancelled:
            holder['cancelled'] = True

    th = threading.Thread(target=_t1, daemon=True)
    th.start()
    time.sleep(0.6)
    alive_before = th.is_alive()      # 前提：取消时编码真的还在飞行中，否则 T1/T2 都是空转
    t_cancel = time.monotonic()
    job8.cancel()
    th.join(timeout=15)
    clear_active_render_job(job8)
    alive = th.is_alive()
    waited = time.monotonic() - t_cancel
    check("T0 前提：取消时那条编码进程还在跑（夹具不空转）",
          alive_before, f"0.6s 时线程仍在跑={alive_before}")
    check("T1 取消能终止正在跑的 ffmpeg（不是等它自己编完）",
          (not alive) and waited < 4.0,
          f"取消后等待 {waited:.2f}s，线程仍在跑={alive}")
    check("T2 被终止的编码以非零返回码收场（调用方据此记失败，不是假装成功）",
          holder.get('cancelled') or (bool(holder.get('res')) and holder['res'][0] != 0), str(holder.get('res'))[:60])

    # 循环级：渲到一半取消，整场必须停，且已渲好的片段指纹不丢
    box9 = sandbox()
    clips9 = os.path.join(box9, 'clips')
    os.makedirs(clips9)
    src9 = make_media(box9, seconds=0.6)
    png9 = os.path.join(box9, 'board.png')
    from PIL import Image as _I2
    _I2.new('RGBA', (320, 240), (1, 2, 3, 255)).save(png9)
    many = {'intro': [], 'main': [
        {'id': 7000 + i, 'clip_id': f"{7000 + i}_MASTER", 'song_name': f'X{i}',
         'level_index': 0, 'duration': 0.6, 'start': 0.0, 'end': 0.6, 'text': '',
         'main_image': png9, 'full_image': '', 'video': src9} for i in range(4)],
        'ending': []}
    job9 = RenderJob('t3')
    set_active_render_job(job9)
    seen = []

    def _cb(done, total, name):
        seen.append((done, total, name))
        if done >= 2:                     # 第 3 段开跑前取消
            job9.cancel()

    err9 = None
    try:
        SU.render_all_video_clips(many, clips9, TRANS,
                                  {**ENCODER, 'resolution': [320, 240], 'bitrate': 500},
                                  STYLE, False, progress=_cb)
    except BaseException as e:            # noqa: BLE001 - 就是要看它是不是 RenderCancelled
        err9 = e
    finally:
        clear_active_render_job(job9)
    made9 = sorted(f for f in os.listdir(clips9) if f.endswith('.mp4'))
    check("T3 取消后整场停止并抛 RenderCancelled（不是把剩下几段编完）",
          isinstance(err9, RenderCancelled), f"{type(err9).__name__}: {err9}")
    check("T4 取消前已完成的片段仍在磁盘且写进了指纹清单",
          len(made9) >= 2 and len((SU.read_render_manifest(clips9) or {}).get('clips') or {}) >= 2,
          f"{made9} / 清单 {sorted((SU.read_render_manifest(clips9) or {}).get('clips') or {})}")
    check("T5 进度回调按段推进（页面才有条可走）",
          len(seen) >= 3 and seen[0][0] == 0 and seen[-1][1] == 4, str(seen))

    # T6：取消终止的编码长得和"硬件编码器失败"一模一样（都是非零返回码），
    #     不先过检查点就会再烧一遍 libx264 软编——那正是"点了取消还在跑"的成因
    box11 = sandbox()
    long_src = make_media(box11, seconds=1.0)
    long_png = os.path.join(box11, 'b.png')
    from PIL import Image as _I4
    _I4.new('RGBA', (640, 480), (0, 0, 0, 255)).save(long_png)
    long_cfg = {'id': 9000, 'clip_id': '9000_MASTER', 'song_name': 'L', 'level_index': 0,
                'duration': 30.0, 'start': 0.0, 'end': 30.0, 'text': '',
                'main_image': long_png, 'full_image': '', 'video': long_src}
    # 首选 h264_nvenc（真·硬件编码器失败与取消同形的场景）；这台机器此刻没有 CUDA 设备时
    # （实测：独显休眠后 nvidia-smi 直接 "Failed to initialize NVML: Not Found"，
    #   Win32_VideoController 只剩 Iris Xe）就换 1080p/30s 的 libx264——照样慢到取消能落在飞行中。
    _nv_probe = subprocess.run(
        [find_ffmpeg('ffmpeg'), '-y', '-hide_banner', '-loglevel', 'error',
         '-f', 'lavfi', '-i', 'nullsrc=s=256x256:d=0.04:r=25',
         '-c:v', 'h264_nvenc', '-f', 'null', '-'], capture_output=True, text=True)
    t6_codec = 'h264_nvenc' if _nv_probe.returncode == 0 else 'libx264'
    job11 = RenderJob('t6')
    set_active_render_job(job11)
    gen11 = SU.VideoSegmentGenerator({**ENCODER, 'resolution': [1920, 1080], 'bitrate': 5000,
                                      'hwaccel': t6_codec == 'h264_nvenc',
                                      'codec': t6_codec}, STYLE, 't6')
    res11 = {}

    def _t6():
        try:
            res11['ret'] = gen11.generate(long_cfg, os.path.join(box11, 'out.mp4'), 0.0, None)
        except BaseException as e:            # noqa: BLE001
            res11['err'] = e

    th11 = threading.Thread(target=_t6, daemon=True)
    th11.start()
    time.sleep(1.2)
    t6_running = th11.is_alive()          # 前提：取消时编码确实还在跑，否则这条测不到东西
    job11.cancel()
    th11.join(timeout=90)
    clear_active_render_job(job11)
    err11 = res11.get('err')
    check("T6 取消终止不被当成编码器失败：抛 RenderCancelled 而非回退软编",
          t6_running and isinstance(err11, RenderCancelled),
          f"codec={t6_codec} 取消时在跑={t6_running} "
          f"{type(err11).__name__}: {err11} / ret={res11.get('ret')}")
    left11 = [f for f in os.listdir(box11) if f.endswith('.part')]
    check("T7 被取消的这段不留 .part 半成品（旧写法只在 CalledProcessError 分支清，取消逃出去了）",
          not left11 and not os.path.exists(os.path.join(box11, 'out.mp4')),
          str(left11 or sorted(os.listdir(box11))))
    shutil.rmtree(box11, ignore_errors=True)
    shutil.rmtree(box8, ignore_errors=True)
    shutil.rmtree(box9, ignore_errors=True)

# ── U. 页 6 的经典路是否真的搬进了常驻工作线程 ──────────────────────
p6_now = open(os.path.join(REPO, 'st_pages', '6_Compostie_Videos.py'), encoding='utf-8').read()
_code_lines = [l for l in p6_now.splitlines() if not l.lstrip().startswith('#')]
_code_only = '\n'.join(_code_lines)
check("U2 按钮禁用改看任务状态，不再依赖 global_rendering 会话标记",
      'button_disable_stat = RENDER_STATUS.running' in p6_now
      and 'st.session_state.global_rendering' not in _code_only,
      "注释里提到旧写法是允许的，只看生效代码")
check("U1b 生效代码里也不再调用同步渲染/收尾函数",
      'render_all_video_clips(' not in _code_only and 'cleanup_after_render' not in _code_only)
check("U3 两条路共用一个提交口并带 prefer 参数",
      p6_now.count('_prepare_and_submit(') >= 3 and "_prepare_and_submit('classic')" in p6_now,
      str(p6_now.count('_prepare_and_submit(')))
old_p6 = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                         'cd322c3:st_pages/6_Compostie_Videos.py'],
                        capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
check("U4 反向对照：v1.2.6 的页 6 确实是同步渲染（`global_rendering` 块在跑生成器）",
      bool(old_p6) and '_render_result = render_all_video_clips(' in old_p6
      and 'cleanup_after_render()' in old_p6)

if have_job_api:
    from utils.Quadrants.SafeRender import submit_render, RENDER_STATUS
    import utils.Quadrants.SafeRender as SR_mod

    box10 = sandbox()
    clips10 = os.path.join(box10, 'clips')
    tmp10 = os.path.join(box10, 'temp_generated')
    os.makedirs(clips10)
    os.makedirs(tmp10)
    src10 = make_media(box10, seconds=0.6)
    png10 = os.path.join(box10, 'board.png')
    from PIL import Image as _I3
    _I3.new('RGBA', (320, 240), (5, 6, 7, 255)).save(png10)
    real_tg = SR_mod.TEMP_GENERATED_DIR
    SR_mod.TEMP_GENERATED_DIR = tmp10          # 别让 worker 收尾去 rmtree 仓库里的临时目录
    try:
        info10 = {'id': 'intro_1', 'duration': 0.6, 'text': '', 'bg_page': False,
                  'no_overlay': True, 'no_sound': True}
        ok10 = submit_render(
            video_configs={'intro': [dict(info10)],
                           'main': [{'id': 8000, 'clip_id': '8000_MASTER', 'song_name': 'U',
                                     'level_index': 0, 'duration': 0.6, 'start': 0.0,
                                     'end': 0.6, 'text': '', 'main_image': png10,
                                     'full_image': '', 'video': src10}],
                           'ending': []},
            video_output_path=clips10, trans_param=TRANS,
            encoder_param={**ENCODER, 'resolution': [320, 240], 'bitrate': 500},
            style_config=STYLE, username='uat', force_render=False,
            clips_only=False, prefer='classic')
        deadline = time.monotonic() + 120
        seen_phases = set()
        while time.monotonic() < deadline and (RENDER_STATUS.running
                                               or RENDER_STATUS.phase not in
                                               ('完成', '失败', '已取消')):
            seen_phases.add(RENDER_STATUS.phase)
            time.sleep(0.2)
        snap = RENDER_STATUS.snapshot()
        check("U5 经典路提交立即返回（脚本线程不被占满）", ok10 is True)
        check("U6 工作线程跑完并落到终态「完成」",
              snap['phase'] == '完成', f"phase={snap['phase']} error={snap['error']}")
        check("U7 后端标为 segmentutils，进度按段推进过",
              snap['backend'] == 'segmentutils' and snap['total_clips'] >= 1,
              f"backend={snap['backend']} clip={snap['clip_idx']}/{snap['total_clips']}")
        final10 = os.path.join(clips10, 'uat_Best50.mp4')
        check("U8 成片由 worker 产出且非零字节、时长对得上",
              os.path.getsize(final10) > 0 and SU._probe_duration(final10) >= 1.0,
              f"{SU._probe_duration(final10)}s")
        check("U9 指纹清单由 worker 写完（片段目录里没有残留 .part）",
              len((SU.read_render_manifest(clips10) or {}).get('clips') or {}) == 2
              and not [f for f in os.listdir(clips10) if f.endswith('.part')],
              str(sorted(os.listdir(clips10))))
    finally:
        SR_mod.TEMP_GENERATED_DIR = real_tg
    shutil.rmtree(box10, ignore_errors=True)

# ── V 组：收尾清理不许退回静默 ──────────────────────────────────────────────
# 页 6 的 cleanup_after_render 在 8394015 被整体删掉，清理逻辑搬进 SafeRender 的工作线程 finally，
# 搬过去时写成了 shutil.rmtree(..., ignore_errors=True) + except Exception: pass——
# 于是"temp_generated 没清掉"又变回无人知道的事实（audio_unify 的旧副本会留给下次渲染去撞）。
# 页 6 的 F7 断言只盯页 6，看不见搬到别处的那一份，所以这里按 AST 钉住 SafeRender。
def _silent_handlers(src, fname):
    """返回 fname 函数里"处理体只有 pass"的 except 行号，以及带 ignore_errors 的 rmtree 行号。"""
    tree = ast.parse(src)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == fname), None)
    if fn is None:
        return None, None
    silent, ignore = [], []
    for n in ast.walk(fn):
        if isinstance(n, ast.ExceptHandler) and len(n.body) == 1 \
                and isinstance(n.body[0], ast.Pass):
            silent.append(n.lineno)
        if isinstance(n, ast.Call) and getattr(n.func, 'attr', '') == 'rmtree' \
                and any(k.arg == 'ignore_errors'
                        and getattr(k.value, 'value', False) is True for k in n.keywords):
            ignore.append(n.lineno)
    return silent, ignore


def _fn_node(src, fname):
    return next((n for n in ast.walk(ast.parse(src))
                 if isinstance(n, ast.FunctionDef) and n.name == fname), None)


def _prints_of(src, fname):
    fn = _fn_node(src, fname)
    if fn is None:
        return []
    return [ast.unparse(n) for n in ast.walk(fn)
            if isinstance(n, ast.Call) and getattr(n.func, 'id', '') == 'print']


sr_src = open(os.path.join(REPO, 'utils', 'Quadrants', 'SafeRender.py'),
              encoding='utf-8').read()
_sil_now, _ign_now = _silent_handlers(sr_src, '_ensure_render_worker')
check("V1 SafeRender 的收尾清理没有 ignore_errors=True",
      _ign_now == [], f"rmtree(ignore_errors) 行 {_ign_now}")
check("V2 收尾路径的 except 全部有动作（不许 pass）",
      _sil_now == [], f"静默 except 行 {_sil_now}")
_pr = _prints_of(sr_src, '_assemble_final')
check("V3 任务目录清理失败带异常类型和目录",
      any('work_dir' in p and 'type(exc)' in p for p in _pr), str(_pr))
_old_sr = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                          '8394015:utils/Quadrants/SafeRender.py'],
                         capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
_sil_old, _ign_old = _silent_handlers(_old_sr, '_ensure_render_worker')
check("V4 反向验证（改前必红）：8394015 那版确实静默",
      bool(_old_sr) and _ign_old != [] and _sil_old != [],
      f"改前 ignore_errors 行 {_ign_old} / 静默 except 行 {_sil_old}")
# 「目录本来就不存在」是正常情况，不能报成清理失败（实测探针里刷过一条 FileNotFoundError 噪音）
_worker_fn = _fn_node(sr_src, '_ensure_render_worker')
check("V5 worker 不删除共享临时根目录",
      not any(isinstance(n, ast.Call) and getattr(n.func, 'attr', '') == 'rmtree'
              for n in ast.walk(_worker_fn)))
_fn = _fn_node(sr_src, '_assemble_final')
_rm = [n for n in ast.walk(_fn) if isinstance(n, ast.Call)
       and getattr(n.func, 'attr', '') == 'rmtree'] if _fn else []
_guarded = any(isinstance(p, ast.If) and any(n is _c for n in ast.walk(p) for _c in _rm)
               and 'isdir' in ast.unparse(p.test) for p in ast.walk(_fn)) if _fn and _rm else False
check("V6 任务目录 rmtree 前有 isdir 守卫：目录不存在不算失败", bool(_rm) and _guarded,
      f"rmtree 调用 {[_c.lineno for _c in _rm]}")

def _clip_short_audio_tail(box_dir, name, video=2.5, audio=2.45):
    """造一条"音频比容器短一截"的片段——真实 AAC 就是这种形状（按帧量化，尾巴比视频短几毫秒到几十毫秒）。
    IslandConcat 的转场窗口按 format=duration 取左段的尾巴，正好会越过音频尽头。"""
    os.makedirs(box_dir, exist_ok=True)
    out = os.path.join(box_dir, name)
    exe = find_ffmpeg('ffmpeg')
    subprocess.run([exe, '-y', '-v', 'error',
                    '-f', 'lavfi', '-i', f'testsrc=size=320x240:rate=30:duration={video}',
                    '-f', 'lavfi', '-i', f'sine=frequency=440:duration={audio}',
                    '-map', '0:v', '-map', '1:a',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '30',
                    '-c:a', 'aac', '-ar', '48000', out], check=True)
    return out


def _stream_durations(path):
    exe = find_ffmpeg('ffprobe')
    r = subprocess.run([exe, '-v', 'error', '-show_entries', 'stream=codec_type,duration',
                        '-of', 'csv=p=0', path], capture_output=True, text=True,
                       encoding='utf-8', errors='replace')
    out = {}
    for line in r.stdout.splitlines():
        parts = [p.strip() for p in line.split(',')]
        if len(parts) == 2 and parts[1]:
            try:
                out[parts[0]] = float(parts[1])
            except ValueError:
                pass
    return out


import utils.Quadrants.IslandConcat as IC  # noqa: E402

box13 = sandbox()
clips13 = os.path.join(box13, 'clips')
IC.TEMP_ROOT = os.path.join(box13, 'temp_root')
os.makedirs(IC.TEMP_ROOT, exist_ok=True)
for _nm in ('0_a.mp4', '1_b.mp4'):
    _clip_short_audio_tail(clips13, _nm)
_probe_a = _stream_durations(os.path.join(clips13, '0_a.mp4'))
check("W0 夹具前提：左段音频确实比容器短（否则 W1 测不到东西）",
      _probe_a.get('video', 0) > _probe_a.get('audio', 0) + 0.02, str(_probe_a))

err13, out13 = None, None
try:
    out13 = IC.combine_full_video_xfade_islands(
        clips13, trans_time=0.5, codec='libx264', bitrate='900k', video_fps=30)
except Exception as e:                                  # noqa: BLE001
    err13 = e
_final13 = out13 or os.path.join(IC.TEMP_ROOT, 'final_output.mp4')
_sd13 = _stream_durations(_final13) if os.path.exists(_final13) else {}
check("W1 尾巴音频短于容器的片段做转场拼接：不抛错", err13 is None,
      f"{type(err13).__name__ if err13 else ''}: {str(err13)[:110]}")
check("W2 拼接产物音频流不缺（音频与视频长度差 ≤60ms）",
      bool(_sd13) and abs(_sd13.get('audio', 0) - _sd13.get('video', 0)) <= 0.06,
      str(_sd13))
check("W3 总时长对得上：两段 2.5 减去 0.5 重叠 ≈ 4.5",
      bool(_sd13) and abs(_sd13.get('video', 0) - 4.5) <= 0.12, str(_sd13))

# 反向对照：把旧写法的那条音频窗口链（没有 apad 补齐）原样喂同一批素材，
# 它要么一帧不吐（GPU 实测报 Could not open encoder before EOF），要么只写出几百字节的空壳。
_a0_old = ("[0:a]atrim=start=2.022:duration=0.5,asetpts=PTS-STARTPTS,"
           "aresample=48000:async=1:first_pts=0,asetpts=N/SR/TB,"
           "aformat=sample_fmts=fltp:channel_layouts=stereo[a0]")
_a1_old = ("[1:a]atrim=start=0:duration=0.5,asetpts=PTS-STARTPTS,"
           "aresample=48000:async=1:first_pts=0,asetpts=N/SR/TB,"
           "aformat=sample_fmts=fltp:channel_layouts=stereo[a1]")
_old_af = os.path.join(box13, 'old_chain.m4a')
_r = subprocess.run([find_ffmpeg('ffmpeg'), '-y', '-v', 'error',
                     '-i', os.path.join(clips13, '0_a.mp4'),
                     '-i', os.path.join(clips13, '1_b.mp4'),
                     '-filter_complex',
                     f"{_a0_old};{_a1_old};[a0][a1]acrossfade=d=0.5:c1=tri:c2=tri,"
                     f"aresample=48000:async=1:first_pts=0,asetpts=N/SR/TB[aout]",
                     '-map', '[aout]', _old_af], capture_output=True, text=True,
                    encoding='utf-8', errors='replace')
_old_sd = _stream_durations(_old_af) if os.path.exists(_old_af) else {}
check("W4 反向对照：旧那条不补齐的音频窗口确实交不出 0.5 秒",
      (not os.path.exists(_old_af)) or os.path.getsize(_old_af) < 2000
      or _old_sd.get('audio', 0) < 0.4,
      f"rc={_r.returncode} 大小={os.path.getsize(_old_af) if os.path.exists(_old_af) else 0} "
      f"时长={_old_sd}")
ic_src = open(os.path.join(REPO, 'utils', 'Quadrants', 'IslandConcat.py'),
              encoding='utf-8').read()
check("W5 主体与过渡音频都通过共享构造器使用补齐窗口",
      "_audio_source(0, has_audio, 0, duration)" in ic_src
      and "_audio_source(0, _audio_window_available(left_path" in ic_src
      and "_audio_source(1, _audio_window_available(right_path" in ic_src,
      f"audio_source 调用数={ic_src.count('_audio_source(')}")

# ── X 组：两条渲染路共用同一份"能不能复用"判据 ────────────────────────────
# 以前 GPU 路（QuadRenderer）只认"文件在就算渲过"，经典路认指纹：换参数后一边重渲、
# 一边沿用，成片里混进上一轮的谱面。现在两边都必须走 utils.SegmentUtils.clip_is_fresh。
box14 = sandbox()
mk = os.path.join(box14, '0_1000.mp4')
sig_a = SU.global_render_signature(ENCODER, STYLE, TRANS, bake_fades=False)
sig_b = SU.global_render_signature({**ENCODER, 'bitrate': 9999}, STYLE, TRANS,
                                   bake_fades=False)
cfg_x = {'id': 1000, 'duration': 5.0, 'start': 0.0, 'end': 5.0, 'text': '',
         'main_image': mk, 'full_image': '', 'video': mk}
cs_good = {os.path.basename(mk): SU.clip_render_signature(cfg_x)}
cs_stale = {os.path.basename(mk): '不匹配的那一份'}
open(mk, 'wb').write(b'\x00' * 2048)

_f = SU.clip_is_fresh
check("X1 全局参数换过 => 判废重渲",
      not _f(mk, force_render=False, global_sig=sig_b,
              manifest={'global': sig_a, 'clips': cs_good}, clip_sigs=cs_good))
check("X2 同参数且指纹相符 => 可复用",
      _f(mk, force_render=False, global_sig=sig_a,
         manifest={'global': sig_a, 'clips': cs_good}, clip_sigs=cs_good))
check("X3 同全局但该片段的素材/参数变了 => 判废",
      not _f(mk, force_render=False, global_sig=sig_a,
              manifest={'global': sig_a, 'clips': cs_stale}, clip_sigs=cs_good))
check("X4 legacy 记录缺少真实指纹，必须判废重建",
      not _f(mk, force_render=False, global_sig=sig_a,
             manifest={'global': sig_a, 'clips': {os.path.basename(mk): SU.LEGACY_SIGNATURE}},
             clip_sigs=cs_good))
_x5_missing = not _f(mk + '.missing', force_render=False, global_sig=sig_a,
                     manifest={'global': sig_a, 'clips': cs_good}, clip_sigs=cs_good)
_x5_present = _f(mk, force_render=False, global_sig=sig_a,
                 manifest={'global': sig_a, 'clips': cs_good}, clip_sigs=cs_good)
check("X5 文件不存在判废，存在且非零字节才可复用", _x5_missing and _x5_present,
      f"缺失={_x5_missing} 在场={_x5_present}")
open(mk + '.empty', 'wb').close()
check("X5b 0 字节文件走同一条底线",
      not _f(mk + '.empty', force_render=False, global_sig=sig_a,
              manifest={'global': sig_a, 'clips': cs_good}, clip_sigs=cs_good))
check("X6 没有清单时无法核验产物，必须重建",
      not _f(mk, force_render=False, global_sig=sig_a, manifest=None, clip_sigs=cs_good))

qr_src = open(os.path.join(REPO, 'utils', 'Quadrants', 'QuadRenderer.py'),
              encoding='utf-8').read()
check("X7 GPU 路的跳过判据换成共用函数并写清单",
      'clip_is_fresh(' in qr_src and 'write_render_manifest(' in qr_src
      and 'clip_render_signature' in qr_src,
      f"clip_is_fresh x{qr_src.count('clip_is_fresh(')} / "
      f"write_render_manifest x{qr_src.count('write_render_manifest(')}")
check("X8 GPU 路不再有『文件在就算渲过』的裸判据",
      'if is_artifact_valid(output_file) and not force_render' not in qr_src)
_qr_old = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                          '8394015:utils/Quadrants/QuadRenderer.py'],
                         capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
check("X9 反向验证（改前必红）：8394015 的 GPU 路确实只认文件存在",
      bool(_qr_old) and 'clip_is_fresh' not in _qr_old
      and 'if is_artifact_valid(output_file) and not force_render' in _qr_old)
su_src = open(os.path.join(REPO, 'utils', 'SegmentUtils.py'), encoding='utf-8').read()
check("X10 经典路的 worker 也调这一个函数（判据没有第二份）",
      'fresh = clip_is_fresh(output_file' in su_src
      and su_src.count("if fresh and manifest is not None and params_changed") == 0)

# GPU 路的取消检查点：终止登记的 ffmpeg 后，写帧那边先撞 BrokenPipeError，
# 形状和"编码器失败"一样；不在失败分支先过检查点，就会烧完 3 次重试再抛
# SegmentRenderError → SafeRender 回退 CPU 把剩下的渲完（用户点了取消却停不下来）。
qr_fn = next((n for n in ast.walk(ast.parse(qr_src)) if isinstance(n, ast.FunctionDef)
              and n.name == '_render_with_retry'), None)
qr_body = ast.unparse(qr_fn) if qr_fn else ''
_first_fail = qr_body.find("if result.get('status') == 'success'")
_ckpt_pos = qr_body.find('render_checkpoint()', _first_fail)
check("X11 GPU 路失败分支在重试之前先过取消检查点",
      qr_fn is not None and _first_fail >= 0 and _ckpt_pos > _first_fail,
      f"success 判定@{_first_fail} 检查点@{_ckpt_pos}")
_qr_head = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                           '8394015:utils/Quadrants/QuadRenderer.py'],
                          capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
check("X12 反向验证（改前必红）：HEAD 的 GPU 路失败分支没有取消检查点",
      bool(_qr_head) and 'render_checkpoint()' not in _qr_head.split(
          'def _render_with_retry')[1].split('def ')[0])
shutil.rmtree(box14, ignore_errors=True)

# ── Z 组：后端名字要说真话（探针通过 ≠ 在 GPU 上跑）──────────────────────
from utils.Quadrants.QuadAccel import quad_backend  # noqa: E402

check("Z1 quad_backend() 返回值在六态内（含 vulkan/metal/amdgpu）",
      quad_backend() in ('', 'cuda', 'metal', 'vulkan', 'amdgpu', 'cpu'), repr(quad_backend()))
check("Z2 SafeRender 按实际后端命名（quadrants / quadrants_cpu 两种都写得出）",
      '"quadrants" if _on_gpu else "quadrants_cpu"' in sr_src
      and '_backend = quad_backend()' in sr_src
      and "_on_gpu = _backend in ('cuda', 'metal', 'vulkan', 'amdgpu')" in sr_src)
check("Z3 页 6 的后端名一律过展示表，不直接把内部字符串甩给人看",
      "_BACKEND_LABEL" in p6_now and 'quadrants_cpu' in p6_now
      and "渲染完成（后端 {_final['backend']}）" not in p6_now)
check("Z4 反向验证（改前必红）：8394015 无论什么后端都写着 GPU",
      '_on_gpu' not in _old_sr and '"quadrants"' in _old_sr
      and '渲染片段（GPU）' in _old_sr)

# ── AA 组：转场/拼接阶段的取消要真能终止子进程 ────────────────────────────
# IslandConcat 原先三处都用 subprocess.run：Popen 是 run() 私有的，cancel_render 手里没句柄，
# 取消只能等这一段编完（remux 是每段一次）。改成登记过的 run_owned_complete 后，
# 断言用"取消前是否真的观察到活跃子进程"来钉住——这条在对旧代码时恒为 0，必红。
ic_path = os.path.join(REPO, 'utils', 'Quadrants', 'IslandConcat.py')
ic_now = open(ic_path, encoding='utf-8').read()
_fn_ic = next((n for n in ast.walk(ast.parse(ic_now)) if isinstance(n, ast.FunctionDef)
               and n.name == '_run_subprocess_checked'), None)
_ic_body = ast.unparse(_fn_ic) if _fn_ic else ''
check("AA1 _run_subprocess_checked 走登记过的 Popen，不再用 subprocess.run",
      _fn_ic is not None and 'run_owned_complete(' in _ic_body
      and 'subprocess.run(' not in _ic_body, _ic_body[:110])
_enc_pos = _ic_body.find('encoding=None')
check("AA2 locale 解码保住了中文占用提示（乱码会漏掉 _is_lockish_text）",
      _enc_pos >= 0 and 'check_cancelled' in _ic_body)
_ic_old = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                          '8394015:utils/Quadrants/IslandConcat.py'],
                         capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
_fn_old = next((n for n in ast.walk(ast.parse(_ic_old)) if isinstance(n, ast.FunctionDef)
                and n.name == '_run_subprocess_checked'), None) if _ic_old else None
check("AA3 反向验证（改前必红）：HEAD 里这段确实是 subprocess.run",
      _fn_old is not None and 'subprocess.run(' in ast.unparse(_fn_old)
      and 'run_owned_complete' not in ast.unparse(_fn_old),
      "历史实现使用 subprocess.run")
_probe_helpers = {}
_ic_tree = ast.parse(ic_now)
_raw_runs = [n.lineno for n in ast.walk(_ic_tree)
             if isinstance(n, ast.Call) and ast.unparse(n.func).endswith('subprocess.run')]
for _node in ast.walk(_ic_tree):
    if isinstance(_node, ast.FunctionDef) and _node.name in (
            '_get_video_duration', '_has_audio_stream', '_audio_window_available'):
        _probe_helpers[_node.name] = ast.unparse(_node)
_mp_src = open(os.path.join(REPO, 'utils', 'Quadrants', 'MediaProbe.py'),
               encoding='utf-8').read()
_mp_tree = ast.parse(_mp_src)
_mp_probe_fn = next((n for n in ast.walk(_mp_tree)
                    if isinstance(n, ast.FunctionDef) and n.name == 'probe_media'), None)
_mp_probe_body = ast.unparse(_mp_probe_fn) if _mp_probe_fn else ''
check("AA4 IslandConcat 三个媒体查询统一委托 MediaProbe",
      not _raw_runs
      and set(_probe_helpers) == {'_get_video_duration', '_has_audio_stream',
                                  '_audio_window_available'}
      and all('probe_media(' in _body for _body in _probe_helpers.values()),
      f"helpers={sorted(_probe_helpers)}")
check("AA4 MediaProbe 统一走可取消的 ffprobe 且有超时",
      _mp_probe_fn is not None and 'run_owned_complete(' in _mp_probe_body
      and "'ffprobe'" in _mp_probe_body and "'-show_streams'" in _mp_probe_body
      and "'-show_format'" in _mp_probe_body and 'timeout=15' in _mp_probe_body,
      _mp_probe_body[:180])
# RenderCancelled 是 RuntimeError 的子类：那几处 except RuntimeError 会把用户的取消
# 当成"编码器失败/文件被占用"，于是回退分支再烧一遍——三处都必须先放回去。
check("AA4b 取消在三处回退/包装分支前被放回（不当成拼接失败）",
      'def _reraise_if_cancelled' in ic_now
      and ic_now.count('_reraise_if_cancelled(e)') >= 3,
      f"guard 数={ic_now.count('_reraise_if_cancelled(e)')}")
check("AA4c 反向验证（改前必红）：HEAD 里既没登记也没 cancel 保护",
      bool(_ic_old) and '_reraise_if_cancelled' not in _ic_old
      and 'run_owned_complete' not in _ic_old.split(
          'def _run_subprocess_checked')[1].split('\n\n')[0])

box15 = sandbox()
clips15 = os.path.join(box15, 'clips')
IC.TEMP_ROOT = os.path.join(box15, 'temp')
os.makedirs(clips15, exist_ok=True)
os.makedirs(IC.TEMP_ROOT, exist_ok=True)
for _i in range(4):
    _clip_short_audio_tail(clips15, f'{_i}_c{_i}.mp4', video=1.2, audio=1.1)
job15 = RenderJob('aa5') if have_job_api else None
if have_job_api:
    set_active_render_job(job15)
    seen_children = [0]
    holder15 = {}

    def _run_islands():
        try:
            holder15['out'] = IC.combine_full_video_xfade_islands(
                clips15, trans_time=0.4, codec='libx264', bitrate='600k', video_fps=30)
        except BaseException as e:                       # noqa: BLE001
            holder15['err'] = e

    th15 = threading.Thread(target=_run_islands, daemon=True)
    th15.start()
    while th15.is_alive():
        seen_children[0] = max(seen_children[0], len(job15.children))
        time.sleep(0.01)
    th15.join(timeout=1)
    clear_active_render_job(job15)
    check("AA5 拼接期间确实有『登记在 job 上』的子进程（取消拿得到句柄）",
          seen_children[0] >= 1 and 'err' not in holder15,
          f"峰值登记子进程数={seen_children[0]} err={type(holder15.get('err')).__name__}")
    shutil.rmtree(box15, ignore_errors=True)

    # AA6：取消的**延迟**要小。用 720p/8s 的素材把每一段编码拉到秒级——
    # 旧写法（subprocess.run）取消只能等当前这段编完，会稳定慢好几秒；登记过之后应当秒停。
    box16 = sandbox()
    clips16 = os.path.join(box16, 'clips')
    IC.TEMP_ROOT = os.path.join(box16, 'temp')
    os.makedirs(clips16, exist_ok=True)
    os.makedirs(IC.TEMP_ROOT, exist_ok=True)
    _big = find_ffmpeg('ffmpeg')
    for _i in range(3):
        subprocess.run([_big, '-y', '-v', 'error',
                        '-f', 'lavfi', '-i', 'testsrc=size=1280x720:rate=30:duration=8',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=7.9',
                        '-map', '0:v', '-map', '1:a', '-c:v', 'libx264', '-preset', 'ultrafast',
                        '-crf', '28', '-c:a', 'aac', os.path.join(clips16, f'{_i}_b{_i}.mp4')],
                       check=True)
    job16 = RenderJob('aa6')
    set_active_render_job(job16)
    holder16 = {}

    def _run_big_islands():
        try:
            IC.combine_full_video_xfade_islands(clips16, trans_time=1.0, codec='libx264',
                                                bitrate='1500k', video_fps=30)
        except BaseException as e:                       # noqa: BLE001
            holder16['err'] = e

    th16 = threading.Thread(target=_run_big_islands, daemon=True)
    th16.start()
    # 等到真有子进程在跑再取消：这样测的是"取消对进行中那段的影响"，不是夹具快慢
    _t0 = time.monotonic()
    while time.monotonic() - _t0 < 30 and not job16.children:
        time.sleep(0.02)
    cancelling = bool(job16.children)
    tc = time.monotonic()
    job16.cancel()
    th16.join(timeout=25)
    clear_active_render_job(job16)
    stop_latency = time.monotonic() - tc
    err16 = holder16.get('err')
    check("AA6 转场拼接进行中被取消：≤3 秒停下，且报的是 RenderCancelled",
          cancelling and not th16.is_alive() and stop_latency <= 3.0
          and isinstance(err16, RenderCancelled),
          f"取消时有子进程在跑={cancelling} 停下列耗时 {stop_latency:.2f}s "
          f"{type(err16).__name__ if err16 else '没抛异常'}")
    shutil.rmtree(box16, ignore_errors=True)

# ── BB 组：GPU 写帧端不能再被 -shortest 掐断 ─────────────────────────────
# 音频源比这段要的时长短是**合法配置**（经典路实测就这么出片：视频循环、尾段静音），
# 而 GPU 路的 FFmpegWriter 用 `-shortest` ⇒ 音频到尾就收尾容器、stdin 被关闭 ⇒
# 还在喂帧的写侧撞 BrokenPipeError（实测 1 秒源 + 8 秒请求在第 49 帧炸），
# 上层看成"编码器失败"重试 3 次再回退 CPU。修法是补齐音频、把结束条件交给管道。
import numpy as _NP                             # noqa: E402
from utils.Quadrants.RenderIO import FFmpegWriter as _FW  # noqa: E402

box17 = sandbox()
_src17 = make_media(box17, seconds=1.0)
_out17 = os.path.join(box17, 'padded.mp4')
_wr17 = _FW(_out17, 320, 240, fps=30, codec='libx264', bitrate='800k',
            audio_path=_src17, audio_duration=8.0)
_wrote17 = 0
_err17 = None
try:
    for _i in range(240):                        # 8 秒 @30fps
        _wr17.write_frame(_NP.full((240, 320, 3), _i, dtype=_NP.uint8))
        _wrote17 += 1
    _wr17.close()
except BaseException as e:                       # noqa: BLE001
    _err17 = e
_sd17 = _stream_durations(_out17) if os.path.exists(_out17) else {}
_vol17 = subprocess.run([find_ffmpeg('ffmpeg'), '-hide_banner', '-v', 'info',
                         '-ss', '4', '-t', '1', '-i', _out17,
                         '-af', 'volumedetect', '-f', 'null', '-'],
                        capture_output=True, text=True, encoding='utf-8', errors='replace')
_mean17 = [l.split(']')[-1].strip() for l in (_vol17.stderr or '').splitlines()
           if 'mean_volume' in l]
check("BB1 音频只有 1 秒、请求 8 秒：240 帧全部写得进去（不再 BrokenPipe）",
      _err17 is None and _wrote17 == 240,
      f"{type(_err17).__name__ if _err17 else ''}: {str(_err17)[:70]} 写到第 {_wrote17} 帧")
check("BB2 产物两条流都到齐（视频 8.0，音频补齐到 8.0±0.1）",
      abs(_sd17.get('video', 0) - 8.0) <= 0.1 and abs(_sd17.get('audio', 0) - 8.0) <= 0.15,
      str(_sd17))
check("BB3 补齐出来的尾段是静音（不是循环音、也不是没数据）",
      bool(_mean17) and float(_mean17[0].split()[1]) <= -80.0, str(_mean17))
ri_src = open(os.path.join(REPO, 'utils', 'Quadrants', 'RenderIO.py'),
              encoding='utf-8').read()
_ANULL = "cmd += ['-map', '0:v', '-map', '1:a', '-shortest']"
check("BB4 有明确 audio_duration 才去掉 -shortest；anullsrc 那条仍靠它收尾",
      'apad=whole_dur=' in ri_src and 'if pad_to <= 0:' in ri_src
      and ri_src.count("cmd += ['-shortest']") == 1 and _ANULL in ri_src,
      "补齐分支=" + str('if pad_to <= 0:' in ri_src)
      + " / 裸 -shortest 赋值点=" + str(ri_src.count("cmd += ['-shortest']"))
      + " / anullsrc 保留=" + str(_ANULL in ri_src))
_ri_old = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                          '8394015:utils/Quadrants/RenderIO.py'],
                         capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
check("BB5 反向验证（改前必红）：HEAD 的 writer 是有音频就无条件 -shortest",
      bool(_ri_old) and 'apad' not in _ri_old and 'pad_to' not in _ri_old
      and "cmd += ['-shortest']" in _ri_old and _ANULL in _ri_old)
shutil.rmtree(box17, ignore_errors=True)

# ── CC 组：GPU 产物不留"顶用成品名的半截文件" ────────────────────────────
box18 = sandbox()
_src18 = make_media(box18, seconds=1.0)
_fin18 = os.path.join(box18, '0_1.mp4')
_w18 = _FW(_fin18, 320, 240, fps=30, codec='libx264', bitrate='600k',
           audio_path=_src18, audio_duration=2.0)
for _i in range(40):                             # 只喂 40 帧就取消（真实取消都发生在中段）
    _w18.write_frame(_NP.full((240, 320, 3), _i, dtype=_NP.uint8))
_w18.discard()
# 刚 terminate 的 ffmpeg 句柄释放有几十毫秒的滞后（实测 WinError 32），给它最多 2 秒
_settle = time.monotonic()
while time.monotonic() - _settle < 2.0 and any(f.startswith('.quad-') and f.endswith('.tmp') for f in os.listdir(box18)):
    time.sleep(0.05)
_tmp_left18 = [f for f in os.listdir(box18) if f.startswith('.quad-') and f.endswith('.tmp')]
check("CC1 discard() 之后既没有成品也没有暂存残留（含句柄释放退让）",
      not os.path.exists(_fin18) and not _tmp_left18,
      f"成品在={os.path.exists(_fin18)} 暂存={_tmp_left18}")
import gc                          # noqa: E402
del _w18
gc.collect()
check("CC2 __del__ 不会把丢弃的半成品又换成成品名", not os.path.exists(_fin18))
_fin18b = os.path.join(box18, '0_2.mp4')
_w18b = _FW(_fin18b, 320, 240, fps=30, codec='libx264', bitrate='600k',
            audio_path=_src18, audio_duration=2.0)
for _i in range(60):
    _w18b.write_frame(_NP.full((240, 320, 3), _i, dtype=_NP.uint8))
_w18b.close()
check("CC3 正常 close() 仍然照常出片（discard 不是把成功路径也砍了）",
      os.path.exists(_fin18b) and _w18b.finalized
      and abs(_stream_durations(_fin18b).get('video', 0) - 2.0) <= 0.15,
      str(_stream_durations(_fin18b)))
qr_finally = qr_src.count('writer.discard()')
check("CC4 两处片段渲染的 finally 都改成丢弃未成品化的暂存",
      qr_finally == 2 and qr_src.count('not writer.finalized') == 2,
      f"discard 调用={qr_finally}")
_qr_head2 = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                            '8394015:utils/Quadrants/QuadRenderer.py'],
                           capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
_ri_head2 = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                            '8394015:utils/Quadrants/RenderIO.py'],
                           capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
check("CC5 反向验证（改前必红）：HEAD 的 finally 一律 close()，也没有 discard()",
      'writer.discard' not in _qr_head2 and 'def discard' not in _ri_head2
      and _qr_head2.count('writer.close()') >= 3)
shutil.rmtree(box18, ignore_errors=True)

# ── DD 组：缺素材的处置与标准路对齐（按段失败、同一段文案、不重试、不回退 CPU）──
from utils.Quadrants.QuadRenderer import render_all_clips as _rac  # noqa: E402
from utils.SegmentUtils import MissingClipInputError as _MCIE  # noqa: E402

box19 = sandbox()
_src19 = make_media(box19, seconds=2.0)
_png19 = os.path.join(box19, 'b.png')
from PIL import Image as _I9
_I9.new('RGBA', (320, 240), (5, 6, 7, 255)).save(_png19)
SU.ERROR_LOG_DIR = os.path.join(box19, 'err')
IC.TEMP_ROOT = os.path.join(box19, 'temp')
import utils.Quadrants.SafeRender as _SR19  # noqa: E402
_SR19.TEMP_GENERATED_DIR = IC.TEMP_ROOT


def _cfg19(second_video=''):
    one = lambda i, v: {'id': 100 + i, 'clip_id': f'{100 + i}_M', 'song_name': f'D{i}',
                        'level_index': 4, 'level': 'MASTER', 'duration': 2.0,
                        'start': 0.0, 'end': 2.0, 'text': '', 'main_image': _png19,
                        'full_image': '', 'video': v}
    return {'intro': [], 'ending': [], 'main': [one(0, _src19), one(1, second_video)]}


_g19 = os.path.join(box19, 'gpu')
os.makedirs(_g19, exist_ok=True)
# 预热响度测量：S3 修复后两条路共用 measure_audio_gain_db，而它的 RMS 缓存是进程级的
# ——谁先跑谁付这一发 ffmpeg volumedetect（本机实测冷启动 2.9s），后跑的白拿。
# 不先填上，DD5 量到的是"缓存归属"而不是重试成本：实测 GPU 5.6s / 经典 0.7s 的假红。
# 键必须与渲染侧完全一致，所以用同一个 resolver 生成路径，而不是手拼字符串。
SU.measure_audio_gain_db(SU.resolve_clip_video_path({'video': _src19}), 0.0, 2.0)
# 这一段判的是"有没有打出退让重试行"，不是墙上时间。原来的判据是 `GPU ≤ 经典 + 3s`，
# 可 GPU 侧光初始化就要 2~3s，机器上一有别的活动（Pylance、另一个探针）就假红——
# 本机连着两次跑出 2.9s / 4.xs。重试行才是这次修复的直接观测量：
# _render_with_retry 每退让一次就 print 一句"…后重试 (n/3)"，而缺素材走 missing 短路，
# 一次都不该有。耗时只当读数留着。
_buf19 = io.StringIO()
_t19 = time.time()
with contextlib.redirect_stdout(_buf19):
    _res19 = _rac(_cfg19(), _g19, {**ENCODER, 'resolution': [320, 240], 'bitrate': 500},
                  TRANS, STYLE, force_render=True)
_el19 = time.time() - _t19
_log19 = _buf19.getvalue()
_retries19 = _log19.count('后重试 (')
_made19 = sorted(f for f in os.listdir(_g19) if f.endswith('.mp4'))
_man19 = sorted(((SU.read_render_manifest(_g19) or {}).get('clips') or {}))
_c19 = os.path.join(box19, 'classic')
os.makedirs(_c19, exist_ok=True)
_t_c19 = time.time()
_failed_c19 = SU.render_all_video_clips(_cfg19(), _c19, TRANS,
                                        {**ENCODER, 'resolution': [320, 240], 'bitrate': 500},
                                        STYLE, 'dd', True)
_elc19 = time.time() - _t_c19
_made_c19 = sorted(f for f in os.listdir(_c19) if f.endswith('.mp4'))

check("DD1 一段缺素材：GPU 路其余段照常出片（不再整场中止）",
      _made19 == ['0_100.mp4'] and _res19.get('status') == 'error',
      f"产物={_made19} status={_res19.get('status')}")
check("DD2 GPU 路的失败清单项与标准路同格式（编号_片段ID（原因））",
      len(_res19.get('failed') or []) == 1
      and str((_res19.get('failed') or [''])[0]).startswith('1_101（'),
      str(_res19.get('failed'))[:150])
check("DD3 两条路给的原因文案同一份（都指向【搜索、检查和下载视频】页）",
      '谱面视频不可用' in str(_res19.get('info'))
      and len(_failed_c19) == 1 and '谱面视频不可用' in str(_failed_c19[0])
      and '搜索、检查和下载视频' in str(_res19.get('info')),
      f"gpu={str(_res19.get('info'))[:70]} classic={str(_failed_c19)[:70]}")
check("DD4 缺素材的段没进指纹清单，渲好的那段进了",
      _man19 == ['0_100.mp4'], f"清单={_man19}")
check("DD5 缺素材不烧 3 次重试：GPU 这一段一条退让重试行都没有",
      _retries19 == 0,
      f"重试行={_retries19} 条 GPU {_el19:.1f}s / 标准路 {_elc19:.1f}s（时间只是读数）"
      + ("" if not _retries19 else " ｜ " + _log19.replace("\n", " ")[:220]))
check("DD6 判据同源：GPU 路引用的是标准路那两个 resolver",
      'resolve_clip_video_path(clip_config)' in qr_src
      and 'resolve_clip_board_image(clip_config)' in qr_src
      and '视频文件不存在' not in qr_src, f"残留={qr_src.count('视频文件不存在')}")
check("DD7 SafeRender 对缺素材不再回退 CPU 全量重渲",
      "if res.get('failed'):" in sr_src and 'missing=True' in sr_src
      and 'if e.missing:' in sr_src,
      "缺素材走 missing 通道并提前 return（S8 之前借的是 io 通道）")
_qr_head3 = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                            '8394015:utils/Quadrants/QuadRenderer.py'],
                           capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
check("DD8 反向验证（改前必红）：HEAD 里缺素材是 ValueError + 无失败清单",
      'raise ValueError(f"视频文件不存在' in _qr_head3
      and 'failed.append' not in _qr_head3 and 'resolve_clip_video_path' not in _qr_head3)
_shortcut = "if result.get('missing'):"
check("DD5r 反向验证（改前必红）：8394015 的重试环没有 missing 短路，缺素材必然退让满 3 次",
      _shortcut not in _qr_head3 and 'while attempt < 3' in _qr_head3,
      f"基线含短路={_shortcut in _qr_head3} 重试环={_qr_head3.count('while attempt < 3')} 处")
import utils.Quadrants.QuadRenderer as _QR  # noqa: E402
check("DD9 文件结构完好：RenderContext 仍是 @dataclass，_failed_entry 在模块级",
      hasattr(_QR.RenderContext, '__dataclass_fields__')
      and callable(getattr(_QR, '_failed_entry', None))
      and isinstance(_QR._failed_entry('/x/1_101.mp4', _MCIE('原因')), str)
      and _QR._failed_entry('/x/1_101.mp4', _MCIE('原因')) == '1_101（原因）',
      f"dataclass={hasattr(_QR.RenderContext, '__dataclass_fields__')}")
shutil.rmtree(box19, ignore_errors=True)

# ── Y 组：GPU 入口由探针决定灰化，而不是硬编码写死禁用 ──────────────
from utils.Quadrants.SafeRender import gpu_preflight  # noqa: E402
import importlib  # noqa: E402
import importlib.util  # noqa: E402

_ok_now, _reason_now = gpu_preflight()
check("Y1 依赖齐时 preflight 放行", _ok_now is True, f"reason={_reason_now!r}")

# 缺依赖的场景：把 find_spec 换成"pydantic 不存在"，reason 必须点名是哪个包
import utils.Quadrants.SafeRender as _SR  # noqa: E402
_real_spec = importlib.util.find_spec


def _fake_spec(name):
    return None if name == 'pydantic' else _real_spec(name)


importlib.util.find_spec = _fake_spec
try:
    _ok_missing, _reason_missing = gpu_preflight()
finally:
    importlib.util.find_spec = _real_spec
check("Y2 缺 pydantic 时给出点名原因（不是含糊的『不可用』）",
      _ok_missing is False and 'pydantic' in _reason_missing,
      f"ok={_ok_missing} reason={_reason_missing[:70]}")

_sr_tree = ast.parse(sr_src)
_top_txt = " ".join(ast.unparse(n) for n in _sr_tree.body
                    if isinstance(n, (ast.Import, ast.ImportFrom)))
check("Y3 SafeRender 顶层不引入 QuadAccel/quadrants（CUDA 初始化只能在工作线程）",
      'QuadAccel' not in _top_txt and 'quadrants' not in _top_txt, _top_txt[:120])
check("Y4 探针失败会被记下来并回灌给页面",
      "_gpu_probe_state['ok'] = False" in sr_src and "_gpu_probe_state['ok'] = True" in sr_src)

_p6_8394015 = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                              '8394015:st_pages/6_Compostie_Videos.py'],
                             capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
_hardcoded = 'disabled=True' in _p6_8394015 and 'gpu_preflight' not in _p6_8394015
# 判之前先剥掉注释：旧复选框删掉后，唯一残留的 "disabled=True" 是解释它历史的注释。
# 不剥就会让这条断言靠注释通过——看着是"只剩一处"，其实控件早没了。
_y5_code = "\n".join(l for l in p6_now.splitlines() if not l.lstrip().startswith('#'))
check("Y5 页 6 不再写死禁用任何控件（旧 GPU 复选框已删），实验按钮改看探针",
      'disabled=True' not in _y5_code and 'disabled=not _gpu_ok' in _y5_code,
      f"代码区写死禁用 {_y5_code.count('disabled=True')} 处 / "
      f"preflight 接线={'disabled=not _gpu_ok' in _y5_code}")
check("Y6 不可用时页 6 有一行看得见的说明（不只藏在 tooltip 里）",
      'GPU 渲染暂不可用' in p6_now and 'gpu_preflight()' in p6_now)
check("Y7 反向验证（改前必红）：8394015 的页 6 确实写死 disabled=True",
      bool(_p6_8394015) and _hardcoded,
      f"改前 disabled=True={_p6_8394015.count('disabled=True')} preflight={_hardcoded}")

# ============ Z 组：quadrant 线路审计修复（kernel 下夹 / 编码器判据 / 响度口径） ============
# 三条都是先有实测复现、再落修复：Z1 用 QUAD_DEVICE=cpu 量到暗部回绕成亮块，
# Z2 用"最后一帧之后终止编码器"量到 close() 静默返回，Z3 用真实存档量到两路差 -10~+1 dB。
# 每条都配一道反向验证（对 8394015 的源码跑同一判据必须红），否则就是恒真断言。
print("\n--- Z 组：quadrant 线路审计修复 ---")
import numpy as np
from utils.Quadrants.RenderIO import FFmpegWriter
from utils.Quadrants import QuadRenderer as QR

_qa_path = os.path.join(REPO, 'utils', 'Quadrants', 'QuadAccel.py')
_qa_src = open(_qa_path, encoding='utf-8').read()
_qr_src = open(os.path.join(REPO, 'utils', 'Quadrants', 'QuadRenderer.py'),
               encoding='utf-8').read()
_rio_src = open(os.path.join(REPO, 'utils', 'Quadrants', 'RenderIO.py'),
                encoding='utf-8').read()
_rio_old_src = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                               '8394015:utils/Quadrants/RenderIO.py'],
                              capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')


def _close_rc_branch(source):
    """取 FFmpegWriter.close() 里 `returncode != 0` 那个分支的源码文本。

    判据必须落在**分支体**上：整份文件里到处都有 raise 和 return，
    拿全文做包含判断等于没判（恒真）。
    """
    tree = ast.parse(source)
    cls = next((n for n in tree.body if isinstance(n, ast.ClassDef)
                and n.name == 'FFmpegWriter'), None)
    fn = next((n for n in cls.body if isinstance(n, ast.FunctionDef)
               and n.name == 'close'), None) if cls else None
    if fn is None:
        return ''
    for node in ast.walk(fn):
        if isinstance(node, ast.If) and 'returncode != 0' in ast.unparse(node.test):
            return ast.unparse(node)
    return ''


def _unclamped_out_writes(source, fname):
    """该 kernel 里"写 out 却没同时夹上下界"的语句数；-1 = kernel 不存在。"""
    tree = ast.parse(source)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == fname), None)
    if fn is None:
        return -1
    bad = 0
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign):
            continue
        for tgt in node.targets:
            if (isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name)
                    and tgt.value.id == 'out'):
                txt = ast.unparse(node)
                if 'qd.min' not in txt or 'qd.max' not in txt:
                    bad += 1
                break
    return bad


_Z_KERNELS = ('_two_layer_composite_bgonly_fast_kernel',
              '_two_layer_composite_withoverlay_fast_kernel',
              '_three_layer_fast_kernel')
check("Z1 三个合成 kernel 的 out 写入全部上下都夹（缺下夹在 x64 后端会回绕成亮块）",
      all(_unclamped_out_writes(_qa_src, k) == 0 for k in _Z_KERNELS),
      str({k: _unclamped_out_writes(_qa_src, k) for k in _Z_KERNELS}))

_qa_old = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                          '8394015:utils/Quadrants/QuadAccel.py'],
                         capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
check("Z1r 反向验证（改前必红）：8394015 的两个 info kernel 确实缺下夹",
      bool(_qa_old) and _unclamped_out_writes(_qa_old, _Z_KERNELS[0]) == 3
      and _unclamped_out_writes(_qa_old, _Z_KERNELS[1]) == 3
      and _unclamped_out_writes(_qa_old, _Z_KERNELS[2]) == 0,
      f"bgonly={_unclamped_out_writes(_qa_old, _Z_KERNELS[0])} "
      f"withov={_unclamped_out_writes(_qa_old, _Z_KERNELS[1])} "
      f"three={_unclamped_out_writes(_qa_old, _Z_KERNELS[2])}")

# —— Z2：FFmpegWriter 的收尾判据（功能验证，真起一条 ffmpeg）——
_z2box = sandbox()
_z2target = os.path.join(_z2box, '0_seg.mp4')
_z2w = FFmpegWriter(_z2target, 32, 32, 30, 'libx264', '500k', None, 0, 1.0, 0, 0, 0)
for _ in range(10):
    _z2w.write_frame(np.zeros((32, 32, 3), np.uint8))
_z2w.process.terminate()
_z2w.process.wait(timeout=10)
_z2raised = None
try:
    _z2w.close()
except Exception as _e:
    _z2raised = _e
check("Z2 编码器非零退出时 close() 必须抛（旧写法只 print，片段被记成 success）",
      _z2raised is not None and not os.path.exists(_z2target),
      f"{type(_z2raised).__name__ if _z2raised else '没抛'}")
check("Z2b 异常文本带返回码与 stderr，上层能按『占用/编码器失败』分类",
      _z2raised is not None and '返回码' in str(_z2raised),
      str(_z2raised)[:90])

_z2ok = os.path.join(_z2box, '1_ok.mp4')
_z2w2 = FFmpegWriter(_z2ok, 32, 32, 30, 'libx264', '500k', None, 0, 1.0, 0, 0, 0)
for _ in range(30):
    _z2w2.write_frame(np.zeros((32, 32, 3), np.uint8))
_z2w2.close()
check("Z2c 正常收尾不受影响：close() 不抛且成品非零字节（新判据不是误伤）",
      os.path.isfile(_z2ok) and os.path.getsize(_z2ok) > 0,
      f"size={os.path.getsize(_z2ok) if os.path.exists(_z2ok) else '无文件'}")
check("Z2r 反向验证（改前必红）：8394015 的 close() 在非零返回码分支里只 return 不抛",
      'raise' not in _close_rc_branch(_rio_old_src)
      and 'return' in _close_rc_branch(_rio_old_src),
      _close_rc_branch(_rio_old_src)[:80].replace('\n', ' '))
check("Z2d 现在的非零分支里有 raise（与 Z2 的功能验证互为两条轴）",
      'raise' in _close_rc_branch(_rio_src), _close_rc_branch(_rio_src)[:80].replace('\n', ' '))

# —— Z3：响度口径两路对齐 + 指纹收口 ——
check("Z3a 两条渲染路共用同一份增益判据（同一个函数对象，不是各抄一份）",
      QR.measure_audio_gain_db is SU.measure_audio_gain_db)
check("Z3b GPU 路不再把 main 片段的增益写死为 0",
      'volume_adjust_db = 0\n' not in _qr_src
      and _qr_src.count('measure_audio_gain_db(') >= 2,
      f"调用点 {_qr_src.count('measure_audio_gain_db(')} 处")
_gate_rio = 'abs(volume_adjust_db) > 0.01' in _rio_src
_gate_su = 'abs(gain_db) > 0.01' in open(
    os.path.join(REPO, 'utils', 'SegmentUtils.py'), encoding='utf-8').read()
check("Z3c 施加门限两路一致（都是 >0.01 dB；GPU 路旧写法是 >0.5）",
      _gate_rio and _gate_su, f"RenderIO={_gate_rio} SegmentUtils={_gate_su}")

# 修复前的指纹载荷（8394015 的 global_render_signature 里没有 loudness 这一项）
_sig_old_src = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                               '8394015:utils/SegmentUtils.py'],
                              capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
_sig_block = _sig_old_src.split('def global_render_signature')[1].split('def clip_render_signature')[0]
check("Z3r 反向验证（改前必红）：8394015 的全局指纹里没有响度口径这一项",
      bool(_sig_old_src) and 'loudness' not in _sig_block)
_old_payload = {'res': list(ENCODER['resolution']), 'bitrate': ENCODER['bitrate'],
                'codec': ENCODER['codec'], 'darkness': STYLE['darkness'],
                'overlay': STYLE['position']['video']['overlay'],
                'height': STYLE['position']['video']['height'],
                'transition': 'bake', 'trans_enabled': TRANS['enabled'],
                'trans_duration': TRANS['duration']}
_old_sig = SU._digest(_old_payload)
_now_sig = SU.global_render_signature(ENCODER, STYLE, TRANS, bake_fades=True)
check("Z3d 修复前落盘的清单指纹与现在的对不上（陈旧 GPU 片段不会被判新鲜沿用）",
      _old_sig != _now_sig, f"{_old_sig} vs {_now_sig}")
check("Z3e 带旧指纹的清单会被 clip_is_fresh 判废（真文件 + 真指纹，不是空判据）",
      SU.clip_is_fresh(_z2ok, force_render=False, global_sig=_now_sig,
                       manifest={'global': _old_sig, 'clips': {'1_ok.mp4': 'x'}},
                       clip_sigs={'1_ok.mp4': 'x'}) is False)

# ============ W 组：quadrant 线路审计修复第二批（S4 素材加载 / S5 帧率 / S6~S8 任务层） ============
print("\n--- W 组：底板加载、帧率探测、取消与并发提交 ---")
import numpy as _Wnp
import threading as _Wth
from utils.Quadrants.RenderIO import (ImageDecodeError as _WImageErr,
                                      _load_image_rgba as _Wload,
                                      set_active_render_job as _WsetJob,
                                      clear_active_render_job as _WclrJob)
from utils.Quadrants.SafeRender import RenderJob as _WJob
import utils.Quadrants.SafeRender as _WSR

_sr_src_now = open(os.path.join(REPO, 'utils', 'Quadrants', 'SafeRender.py'),
                   encoding='utf-8').read()
_qr_old_src = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                              '8394015:utils/Quadrants/QuadRenderer.py'],
                             capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')

_wbox = sandbox()
_wtmp = os.path.join(_wbox, 'temp_generated')
os.makedirs(_wtmp, exist_ok=True)
_w_real_tmp = _WSR.TEMP_GENERATED_DIR
_WSR.TEMP_GENERATED_DIR = _wtmp        # worker 收尾的 rmtree 不能落在仓库的临时目录上

_wsrc = os.path.join(_wbox, 'chart25.mp4')
subprocess.run([find_ffmpeg('ffmpeg'), '-y', '-v', 'error',
                '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=25:duration=1',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
                '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac',
                '-shortest', _wsrc], check=True, capture_output=True)
shutil.move(make_media(_wbox, seconds=1.0), os.path.join(_wbox, 'bg.mp4'))
QR.bgclips_path = _wbox
QR.audios_path = _wbox
from PIL import Image as _WIm           # noqa: E402
_wpng = os.path.join(_wbox, 'board.png')
_WIm.new('RGB', (320, 240), (40, 40, 40)).save(_wpng)
_wbad = os.path.join(_wbox, 'bad.png')
open(_wbad, 'wb').write(b'\x00\x01\x02 not a png \x00' * 30)

_WENC = {'resolution': (320, 240), 'bitrate': 500, 'hwaccel': False,
         'brand': None, 'codec': 'libx264'}
_WSTYLE = {'darkness': -0.25,
           'position': {'video': {'overlay': [0.1, 0.1], 'height': 120}}}
_WTRANS = {'enabled': False, 'duration': 0}


def _wcfg(i, vid, png):
    return {'id': 7000 + i, 'clip_id': f'w{i}', 'song_name': f'W{i}', 'level_index': 3,
            'level': 'MASTER', 'duration': 1.0, 'start': 0.0, 'end': 1.0, 'text': '',
            'main_image': png, 'full_image': '', 'video': vid}


def _fn_body(source, fname, cls=None):
    tree = ast.parse(source)
    scope = tree
    if cls:
        scope = next((n for n in tree.body if isinstance(n, ast.ClassDef)
                      and n.name == cls), None)
        if scope is None:
            return ''
    fn = next((n for n in ast.walk(scope) if isinstance(n, ast.FunctionDef)
               and n.name == fname), None)
    return ast.unparse(fn) if fn else ''


# —— W1（S4）：成绩板读不出来必须"这一段失败"，不能塞全透明占位出片 ——
try:
    _Wload_bad = None
    try:
        _Wload(_wbad, (320, 240))
    except _WImageErr as _e:
        _Wload_bad = str(_e)
    check("W1a 图片存在但解不出来 → 抛 ImageDecodeError（旧写法返回全透明占位继续渲）",
          _Wload_bad is not None, (_Wload_bad or '没抛')[:80])

    _w1dir = os.path.join(_wbox, 'w1')
    _w1 = QR.render_all_clips({'intro': [], 'ending': [],
                               'main': [_wcfg(1, _wsrc, _wbad), _wcfg(2, _wsrc, _wpng)]},
                              _w1dir, dict(_WENC), _WTRANS, _WSTYLE, force_render=True)
    _w1made = sorted(f for f in os.listdir(_w1dir) if f.endswith('.mp4'))
    check("W1b 坏图那段被点名记进失败清单，其余段照常出片（与经典路同一个结局）",
          _w1.get('status') == 'error' and len(_w1.get('failed') or []) == 1
          and '图片不可用' in str(_w1['failed'][0]) and _w1made == ['1_7002.mp4'],
          f"failed={str(_w1.get('failed'))[:60]} 产物={_w1made}")
    _rio_old_fn = _fn_body(_rio_old_src, '_load_image_rgba')
    check("W1r 反向验证（改前必红）：8394015 的 _load_image_rgba 失败时返回 np.zeros 占位",
          'np.zeros' in _rio_old_fn and 'raise' not in _rio_old_fn,
          _rio_old_fn[:60].replace('\n', ' '))
except Exception as _e:
    check("W1 坏成绩板处理（整组异常）", False, f"{type(_e).__name__}: {_e}")

# —— W2（S5）：帧率探测要扫到第一个真实存在的谱面源 ——
_w2enc = dict(_WENC)
_w2dir = os.path.join(_wbox, 'w2')
QR.render_all_clips({'intro': [], 'ending': [],
                     'main': [_wcfg(3, '', _wpng), _wcfg(4, _wsrc, _wpng)]},
                    _w2dir, _w2enc, _WTRANS, _WSTYLE, force_render=True)
check("W2 main[0] 的视频是空路径时探测继续往后扫（25fps 源 → 写回 25，旧写法整批 60fps）",
      _w2enc.get('fps') == 25, f"写回={_w2enc.get('fps')}")


def _probe_loop_has_continue(source):
    """render_all_clips 里那段帧率探测循环：有没有"这条没有就看下一条"的 continue。"""
    body = _fn_body(source, 'render_all_clips')
    tree = ast.parse(body) if body else None
    if tree is None:
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.For) and 'VideoCapture' in ast.unparse(node):
            return any(isinstance(c, ast.Continue) for c in ast.walk(node))
    return None


check("W2 now 探测循环里有『这条没有就看下一条』的 continue",
      _probe_loop_has_continue(_qr_src) is True)
check("W2r 反向验证（改前必红）：8394015 的探测循环只看 main[0]，没有 continue",
      _probe_loop_has_continue(_qr_old_src) is False)

# —— W3（S6）：loudnorm 的子进程必须登记给 job ——
_w3job = _WJob('w3')
_WsetJob(_w3job)
_w3in = make_media(_wbox, seconds=0.6)
_w3out = os.path.join(_wbox, 'w3_norm.mp4')
_w3seen = []
_w3t = _Wth.Thread(target=lambda: _WSR._normalize_video_audio(_w3in, _w3out))
_w3t.start()
while _w3t.is_alive():
    with _w3job.lock:
        if _w3job.children:
            _w3seen.append(len(_w3job.children))
    time.sleep(0.01)
_w3t.join()
_WclrJob(_w3job)
check("W3 音频均衡阶段的 ffmpeg 已登记给当前 job（取消才真的停得下来）",
      bool(_w3seen) and os.path.getsize(_w3out) > 0,
      f"登记过={bool(_w3seen)} 成片={os.path.getsize(_w3out) if os.path.exists(_w3out) else 0}B")
_sr_old = subprocess.run(['git', '-c', 'safe.directory=*', 'show',
                          '8394015:utils/Quadrants/SafeRender.py'],
                         capture_output=True, cwd=REPO).stdout.decode('utf-8', 'replace')
_w3old = _fn_body(_sr_old, '_normalize_video_audio')
check("W3r 反向验证（改前必红）：8394015 的 _normalize_video_audio 用裸 subprocess.run",
      'subprocess.run' in _w3old and 'run_owned_complete' not in _w3old)

# —— W4（S7a）：worker 不再丢弃返回结论 ——
_w4real = _WSR.render_full_video_safe
try:
    _WSR.render_full_video_safe = lambda **kw: {'status': 'error', 'backend': 'none',
                                                'info': 'W4-桩：已有渲染在进行中'}
    _w4ok = submit_render(video_configs={}, video_output_path=_wbox, trans_param={},
                          encoder_param={}, style_config={}, username='w4',
                          prefer='classic')
    _w4dl = time.time() + 30
    while time.time() < _w4dl and RENDER_STATUS.running:
        time.sleep(0.05)
    check("W4 任务正常返回但没成交片时，结论落到浮窗看得见的字段上",
          _w4ok is True and RENDER_STATUS.phase == '失败'
          and 'W4-桩' in RENDER_STATUS.error,
          f"phase={RENDER_STATUS.phase} error={RENDER_STATUS.error[:40]}")
finally:
    _WSR.render_full_video_safe = _w4real
check("W4r 反向验证（改前必红）：8394015 的 worker 把 render_full_video_safe(**job) 当独立语句（结果丢弃）",
      'render_full_video_safe(**job)' in _sr_old
      and '_res = render_full_video_safe(**job)' not in _sr_old)

# —— W5（S7b）：check-then-set 必须原子 ——
def _running_guarded_by_lock(source):
    body = _fn_body(source, 'submit_render')
    if not body:
        return None
    tree = ast.parse(body)
    for node in ast.walk(tree):
        if not isinstance(node, ast.With):
            continue
        txt = ast.unparse(node)
        if 'RENDER_STATUS.running' in txt and 'return False' in txt \
                and 'RENDER_STATUS.running = True' in txt:
            return True
    return False


check("W5 submit_render 的「查 running → 置 running → 入队」在同一把锁里",
      _running_guarded_by_lock(_sr_src_now) is True)
check("W5r 反向验证（改前必红）：8394015 的 submit_render 里这三步不在任何 with 块内",
      _running_guarded_by_lock(_sr_old) is False)

# —— W6（S8）：缺素材的结论不该说"关闭占用该文件的程序" ——
_w6enc = dict(_WENC)
_w6 = _WSR._render_full_video_safe_impl(
    {'intro': [], 'ending': [], 'main': [_wcfg(5, '', _wpng)]},
    os.path.join(_wbox, 'w6'), _WTRANS, _w6enc, _WSTYLE, 'w6',
    force_render=True, clips_only=True)
_w6info = str(_w6.get('info'))
check("W6 缺素材给的是「按点名的页面补齐」，不再复用占用文案",
      _w6.get('status') == 'error' and '占用' not in _w6info
      and ('补齐' in _w6info or '重新生成' in _w6info), _w6info[:90])
check("W6b 缺素材走独立的 missing 通道（不再借用 io 那条占用文案）",
      'missing=True' in _sr_src_now and 'if e.missing:' in _sr_src_now
      and 'def __init__(self, message: str, io: bool = False, missing: bool = False)'
      in _rio_src,
      f"missing raise={'missing=True' in _sr_src_now} 分支={'if e.missing:' in _sr_src_now}")
# SegmentRenderError 的家挪到了 RenderIO（零依赖的 I/O 层）：SafeRender 在 except 子句里
# 引用它，而它原先是"在同一个 try 内部才 from .QuadRenderer 导入"的——那次导入本身若失败，
# Python 评估 except 子句时会抛 NameError，把原始错误整个盖掉（pyright 报的
# "SegmentRenderError is possibly unbound" 就是这个形状）。
_sr_top_import = re.search(r'from \.RenderIO import \(([^)]*)\)', _sr_src_now)
check("W7 协议异常类型不再依赖 try 内部导入（except 子句用的名字必须早已绑定）",
      'class SegmentRenderError' in _rio_src
      and _sr_top_import is not None
      and 'SegmentRenderError' in _sr_top_import.group(1)
      and 'from .QuadRenderer import render_all_clips, SegmentRenderError' not in _sr_src_now,
      f"类在 RenderIO={'class SegmentRenderError' in _rio_src} "
      f"顶层导入={bool(_sr_top_import and 'SegmentRenderError' in _sr_top_import.group(1))}")
check("W7r 反向验证（改前必红）：8394015 的 except 用的类是在 try 内部导入的",
      'from .QuadRenderer import render_all_clips, SegmentRenderError' in _sr_old)
# 反向腿说明：那句误导文案（缺素材 → 「关闭占用该文件的程序」）只存在于**未提交**的
# 工作树状态里，git 基线取不到，所以这里不能拿它做"改前必红"。改用已提交基线能证明的
# 那部分：8394015 连失败清单/独立通道都没有，缺素材是 raise RuntimeError → 直接落 CPU
# 全量回退。W6 的功能腿才是本轮文案修复的正证。
check("W6r 反向验证（改前必红）：8394015 对缺素材既无失败清单也无独立通道",
      "res.get('failed')" not in _sr_old and 'missing' not in _sr_old
      and "raise RuntimeError(res.get('info'))" in _sr_old)

_WSR.TEMP_GENERATED_DIR = _w_real_tmp
shutil.rmtree(_wbox, ignore_errors=True)

# ============ DD 组：2026-10-18 第三批（时间基重采样 / 最高帧率 / 空 main / 音频） ============
print("\n--- DD 组：时间基重采样、全源帧率、空 main、无音轨素材 ---")
from utils.Quadrants.RenderIO import (VideoFrameReader as _VR, FramePump as _FP,
                                      has_audio_stream as _HAS)

_dd_box = sandbox()


def _dd_media(name, fps, seconds=1.0, audio=True, size='160x120'):
    path = os.path.join(_dd_box, name)
    cmd = [find_ffmpeg('ffmpeg'), '-y', '-v', 'error',
           '-f', 'lavfi', '-i', f'testsrc=size={size}:rate={fps}:duration={seconds}']
    if audio:
        cmd += ['-f', 'lavfi', '-i', f'sine=frequency=440:duration={seconds}',
                '-map', '0:v', '-map', '1:a', '-c:a', 'aac', '-shortest']
    cmd += ['-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '32', path]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


_dd30 = _dd_media('dd30.mp4', 30)
_dd60 = _dd_media('dd60.mp4', 60)
_dd25 = _dd_media('dd25.mp4', 25)
_dd30h = _dd_media('dd30h.mp4', 30, seconds=0.5)
_dd_silent = _dd_media('dd_silent.mp4', 30, audio=False)
_dd_a2 = _dd_media('dd_a2.mp4', 30, seconds=2.0)

# DD1：30fps 源 → 60fps 输出：每个源帧连续用两次，源位置按时长前进
_rd = _VR(_dd30)
_pp = _FP(_rd, 60)
_pp.seek_to(0)
_seq = [_pp.read() for _ in range(60)]
_pairs = sum(1 for a, b in zip(_seq, _seq[1:]) if a is b)
check("DD1 30fps 源配 60fps 输出：每源帧用两次、30 帧正好覆盖 1 秒（旧写法只覆盖 0.5 秒）",
      all(f is not None for f in _seq) and _pairs == 30 and _rd.current_pos == 30,
      f"重复对={_pairs} 源位置={_rd.current_pos}")
_rd.close()

# DD2：60fps 源 → 30fps 输出：用 grab 跳过奇数帧，解码 30 次覆盖 60 帧
_rd = _VR(_dd60)
_pp = _FP(_rd, 30)
_pp.seek_to(0)
_seq = [_pp.read() for _ in range(30)]
check("DD2 60fps 源配 30fps 输出：30 次输出消费 60 个源帧（中间帧只 grab 不解码）",
      all(f is not None for f in _seq) and _rd.current_pos == 59,
      f"输出 30 帧后源位置={_rd.current_pos}（期望 59=已读 0,2,…,58）")
_rd.close()

# DD3：25fps → 60fps：同一源帧最多重复 3 次，不出现"卡住"
_rd = _VR(_dd25)
_pp = _FP(_rd, 60)
_pp.seek_to(0)
_seq = [_pp.read() for _ in range(60)]
_runs, _cur = [], 1
for _a, _b in zip(_seq, _seq[1:]):
    if _a is _b:
        _cur += 1
    else:
        _runs.append(_cur)
        _cur = 1
_runs.append(_cur)
check("DD3 25fps → 60fps：最长连续重复 3 帧，60 次输出正好覆盖 1 秒",
      max(_runs) == 3 and _rd.current_pos == 25, f"重复段={_runs} 源位置={_rd.current_pos}")
_rd.close()

# DD4：loop 背景读完回到开头（不是停在尾帧）
_rd = _VR(_dd30h)
_pp = _FP(_rd, 30, loop=True)
_pp.seek_to(0)
_seq = [_pp.read() for _ in range(20)]          # 0.5s 源 = 15 帧，后 5 帧应回绕
check("DD4 循环背景到结尾自动回到第 0 帧（20 次输出后源位置 5）",
      all(f is not None for f in _seq) and _rd.current_pos == 5,
      f"源位置={_rd.current_pos}")
_rd.close()


class _EmptyReader:
    """能打开、但一帧都读不出来的源（空文件/容器损坏）的替身。"""
    fps = 30.0
    current_pos = 0

    def seek_to(self, time_sec):
        self.current_pos = 0

    def grab(self):
        return False

    def read_next(self):
        return None


_pp = _FP(_EmptyReader(), 30, loop=True)
_pp.seek_to(0)
check("DD4b 空/损坏的循环背景不会原地打转（返回 None，由调用方补黑帧）",
      _pp.read() is None)

# DD5：非循环谱面源耗尽后保持最后一帧
_rd = _VR(_dd30h)
_pp = _FP(_rd, 30, loop=False)
_pp.seek_to(0)
_seq = [_pp.read() for _ in range(20)]
check("DD5 非循环源耗尽后保持最后一帧（后 5 帧是同一对象，不是黑屏）",
      _seq[19] is _seq[14] and _seq[14] is not None)
_rd.close()

check("DD6 无音轨文件能被 has_audio_stream 认出来（有音轨的返回 True）",
      _HAS(_dd30) is True and _HAS(_dd_silent) is False)

# DD7：本批全部 main 源取最高帧率；一条都探测不到才回退 60
_dd_enc = dict(_WENC)
_dd_probe_dir = os.path.join(_dd_box, 'probe')
_dd_res = QR.render_all_clips(
    {'intro': [], 'ending': [],
     'main': [_wcfg(21, _dd30, _wbad), _wcfg(22, _dd60, _wbad)]},
    _dd_probe_dir, _dd_enc, _WTRANS, _WSTYLE, force_render=True)
check("DD7 30fps 与 60fps 混批：输出帧率取最高值 60（不是第一条/最小值）",
      _dd_enc.get('fps') == 60 and _dd_res.get('status') == 'error'
      and len(_dd_res.get('failed') or []) == 2,
      f"fps={_dd_enc.get('fps')} failed={len(_dd_res.get('failed') or [])}")
# 相对素材路径从项目子目录启动时仍须参与整批 FPS 决策，不能因 CWD 错位被跳过。
_dd_enc_cwd = dict(_WENC)
_dd_cwd_before = os.getcwd()
_dd_root_before = SU.APP_ROOT
os.makedirs(os.path.join(_dd_box, 'subdir'), exist_ok=True)
try:
    SU.APP_ROOT = _dd_box
    os.chdir(os.path.join(_dd_box, 'subdir'))
    _dd_res_cwd = QR.render_all_clips(
        {'intro': [], 'ending': [],
         'main': [_wcfg(24, os.path.relpath(_dd30, _dd_box), _wbad)]},
        os.path.join(_dd_box, 'probe_cwd'), _dd_enc_cwd, _WTRANS, _WSTYLE,
        force_render=True)
finally:
    SU.APP_ROOT = _dd_root_before
    os.chdir(_dd_cwd_before)
check("DD7c CWD 位于子目录时，相对路径30fps素材仍参与探测而非回退60fps",
      _dd_enc_cwd.get('fps') == 30 and _dd_res_cwd.get('status') == 'error',
      f"fps={_dd_enc_cwd.get('fps')} status={_dd_res_cwd.get('status')}")
_dd_enc2 = dict(_WENC)
QR.render_all_clips({'intro': [], 'ending': [], 'main': [_wcfg(23, '', _wbad)]},
                   os.path.join(_dd_box, 'probe2'), _dd_enc2, _WTRANS, _WSTYLE, True)
check("DD7b 所有源都探测不到时回退 60fps（空路径/缺文件不参与）",
      _dd_enc2.get('fps') == 60, f"fps={_dd_enc2.get('fps')}")

# DD8：GPU 路缺 main 必须早退，不留下目录/清单
_dd_empty_dir = os.path.join(_dd_box, 'empty_main')
_dd_empty = QR.render_all_clips({'intro': [], 'ending': [], 'main': []},
                                _dd_empty_dir, dict(_WENC), _WTRANS, _WSTYLE, True)
check("DD8 GPU 路缺 main：报错并点名 main，不建目录、不冒充渲过",
      _dd_empty.get('status') == 'error' and _dd_empty.get('failed')
      and 'main' in str(_dd_empty.get('info'))
      and not os.path.exists(_dd_empty_dir),
      str(_dd_empty)[:100])

# DD9：无音轨谱面素材 → 静音轨，不再让 -map 1:a 把整段编死
_dd_silent_out = os.path.join(_dd_box, 'silent_out.mp4')
_w = _FW(_dd_silent_out, 320, 240, fps=30, codec='libx264', bitrate='600k',
         audio_path=_dd_silent, audio_duration=1.0)
for _i in range(30):
    _w.write_frame(_NP.full((240, 320, 3), _i, dtype=_NP.uint8))
_w.close()
_sd = _stream_durations(_dd_silent_out)
check("DD9 无音轨素材照常出片，产物含静音音轨且与视频同长",
      set(_sd) == {'video', 'audio'} and abs(_sd['audio'] - 1.0) <= 0.1,
      str(_sd))

# DD10：apad 之后必须精确收回——2 秒音频配 1 秒片段，产物音频不能留 2 秒
_dd_trim_out = os.path.join(_dd_box, 'trim_out.mp4')
_w = _FW(_dd_trim_out, 320, 240, fps=30, codec='libx264', bitrate='600k',
         audio_path=_dd_a2, audio_duration=1.0)
for _i in range(30):
    _w.write_frame(_NP.full((240, 320, 3), _i, dtype=_NP.uint8))
_w.close()
_sd = _stream_durations(_dd_trim_out)
check("DD10 音频源比片段长：apad 后按精确终点收回（1.0s，不是源文件的 2.0s）",
      abs(_sd.get('audio', 0) - 1.0) <= 0.1, str(_sd))

# DD11：指纹收口——bg_offset 变则片段判废；转场禁用时 duration 不参与全局指纹
_cfg_sig = {'id': 1, 'duration': 10.0, 'start': 0.0, 'end': 10.0,
            'text': '', 'bg_page': False, 'no_overlay': False, 'no_sound': False,
            'main_image': _dd30, 'full_image': '', 'video': _dd30}
_sig0 = SU.clip_render_signature(_cfg_sig, bg_offset=0.0)
_sig20 = SU.clip_render_signature(_cfg_sig, bg_offset=20.0)
check("DD11 前序片段时长变化（bg_offset 变）必须改变本段片段指纹",
      _sig0 != _sig20 and _sig0 == SU.clip_render_signature(_cfg_sig, bg_offset=0.0))
_g_off1 = SU.global_render_signature(ENCODER, STYLE, {'enabled': False, 'duration': 1})
_g_off5 = SU.global_render_signature(ENCODER, STYLE, {'enabled': False, 'duration': 5})
_g_on1 = SU.global_render_signature(ENCODER, STYLE, {'enabled': True, 'duration': 1})
_g_on5 = SU.global_render_signature(ENCODER, STYLE, {'enabled': True, 'duration': 5})
check("DD12 转场禁用时 duration 不进全局指纹；启用时必须进",
      _g_off1 == _g_off5 and _g_on1 != _g_on5)

# DD13：拼接与 worker 的结构性收口（功能腿已在 W/AA 组跑过）
check("DD13 island 主体/转场都改成输入侧 -ss（不再从头解码到裁剪点）",
      ic_src.count("'-ss', _format_seconds(start)") >= 1
      and ic_src.count("'-ss', _format_seconds(left_start)") >= 1,
      f"主体={ic_src.count(chr(39) + '-ss' + chr(39) + ', _format_seconds(start)')} "
      f"转场={ic_src.count(chr(39) + '-ss' + chr(39) + ', _format_seconds(left_start)')}")
check("DD14 libx264 兜底带上目标码率（不再是写死的 -crf 18）",
      "'-b:v', bitrate" in ic_src and "'-crf', '18'" not in ic_src)
check("DD15 版本检查有真实调用点（writer 与两个拼接入口）",
      ri_src.count('check_ffmpeg_version()') >= 1
      and ic_src.count('check_ffmpeg_version()') >= 2,
      f"RenderIO={ri_src.count('check_ffmpeg_version()')} "
      f"IslandConcat={ic_src.count('check_ffmpeg_version()')}")
_wfn = _fn_body(_sr_src_now, '_ensure_render_worker')
_fin_txt = _wfn.split('finally:')[-1] if 'finally:' in _wfn else ''
check("DD16 worker 不删共享目录、在提交锁内按 job 身份复位（迟到收尾不抹新任务）",
      'shutil.rmtree' not in _fin_txt
      and 'with _submit_lock:' in _fin_txt
      and "RENDER_STATUS.job is job.get('_render_job')" in _fin_txt)
_saved_probe = dict(_WSR._gpu_probe_state)
try:
    _WSR._gpu_probe_state = {'ok': True, 'reason': '', 'on_gpu': False}
    _ok_cpu, _why_cpu = gpu_preflight()
finally:
    _WSR._gpu_probe_state = _saved_probe
check("DD17 上次渲染落在 CPU 后端时，GPU 按钮不再谎报可用",
      _ok_cpu is False and 'CPU 后端' in _why_cpu, str(_why_cpu)[:90])
_p6_src = open(os.path.join(REPO, 'st_pages', '6_Compostie_Videos.py'),
               encoding='utf-8').read()
check("DD18 页 6 不再把未探测的帧率写死成 60fps（改为说明取源最高值）",
      "{encoder_param.get('fps') or 60}fps" not in _p6_src and '最高' in _p6_src)
check("DD19 RenderIO/QuadRenderer 不再有按输出帧读一次源帧的旧解码路径",
      'bg_reader.read_next()' not in _qr_src and 'video_reader.read_next()' not in _qr_src
      and _qr_src.count('FramePump(') == 3)

shutil.rmtree(_dd_box, ignore_errors=True)

shutil.rmtree(box13, ignore_errors=True)
shutil.rmtree(box, ignore_errors=True)
shutil.rmtree(box2, ignore_errors=True)
shutil.rmtree(_z2box, ignore_errors=True)
sys.exit(summary())
