"""存档目录 / 配置读写 / 产物判据的离线回归。跑法：python tests/test_paths_io.py"""
import ast
import json
import os
import shutil
import subprocess
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from support import REPO, check, sandbox, summary
from utils import PathUtils as PU

SAVE_ID_A, SAVE_ID_B = "20260821_042126", "20260909_205411"

# ── A. is_artifact_valid：S1#2 收口出来的唯一判据 ──────────────────────
box = sandbox()
missing = os.path.join(box, "nope.mp4")
empty = os.path.join(box, "zero.mp4")
open(empty, "wb").close()
filled = os.path.join(box, "real.mp4")
with open(filled, "wb") as f:
    f.write(b"x" * 4096)
adir = os.path.join(box, "adir.mp4")
os.makedirs(adir)

check("A1 不存在 → 无效", PU.is_artifact_valid(missing) is False)
check("A2 零字节壳子 → 无效", PU.is_artifact_valid(empty) is False, "ffmpeg/httpx 中断就长这样")
check("A3 有内容 → 有效", PU.is_artifact_valid(filled) is True)
check("A4 同名目录 → 无效", PU.is_artifact_valid(adir) is False)

# ── B. 存档目录识别：S1#3 ─────────────────────────────────────────────
import datetime

junk_names = ["backup", "2026-08-21", "新建文件夹", ".DS_Store", "20260821_04212", SAVE_ID_B]
os.chdir(box)
try:
    base = os.path.join("b30_datas", "tester")
    for name in junk_names:
        os.makedirs(os.path.join(base, name), exist_ok=True)
    with open(os.path.join(base, "loose.txt"), "w") as f:
        f.write("x")
    os.makedirs(os.path.join(base, SAVE_ID_A))

    versions = PU.get_user_versions("tester")
    check("B1 只认形状合规的存档目录", versions == [SAVE_ID_B, SAVE_ID_A], str(versions))
    check("B2 返回的都是可用的 save_id", all(
        datetime.datetime.strptime(v.split("_")[0], "%Y%m%d") for v in versions), str(versions))
    check("B3 倒序（最新在前）", versions == sorted(versions, reverse=True))
    check("B4 无存档的用户返回空表", PU.get_user_versions("ghost") == [])
    check("B5 is_save_id 拒绝杂项", not any(PU.is_save_id(n) for n in ("backup", "2026-08-21", "20260821_04212")))
finally:
    os.chdir(REPO)

# ── C. save_config：原子替换 —— 任何时刻读者都只能看到完整文档 ─────────
# 注意不变量是"永不读到半成品"，不是"写入永不失败"：Windows 上 rename 要求目标允许
# share-delete，而 CPython 的 open() 不申请，所以读者一直占着时 save_config 会在 20×0.03s
# 后退让并保住旧副本（文档里写明的行为）。这里刻意用不带喘息的读写去压它。
cfg = os.path.join(box, "b30_config.json")
big = {"clip_id": "Best_1", "song_name": "ヒュブリスの頂に聳えるのは", "payload": "x" * 200000}
other = dict(big, song_name="CRYSTAL_ACCESS")
VALID = ([], [big, other], [other])
stop = threading.Event()
errors = []
write_gave_up = []


def writer():
    while not stop.is_set():
        try:
            PU.save_config(cfg, [big, other])
            PU.save_config(cfg, [other])
        except PermissionError as exc:
            write_gave_up.append(str(exc))       # 允许：退让比写坏强


def reader():
    while not stop.is_set():
        try:
            data = PU.load_config(cfg)
            if data not in VALID:
                errors.append(f"读到不完整文档：{str(data)[:60]}")
        except FileNotFoundError:
            pass                                  # 还没写过
        except Exception as exc:                  # noqa: BLE001 - 半成品会在这里暴露
            errors.append(f"读到半成品/被拒绝：{type(exc).__name__}: {exc}")


with open(cfg, "w", encoding="utf-8") as f:
    f.write("[]")
threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
for t in threads:
    t.start()
import time

time.sleep(1.2)
stop.set()
for t in threads:
    t.join(timeout=10)

check("C1 并发读写期间任何时刻都是完整文档", not errors, "; ".join(errors[:2]))
check("C2 线程结束后文件仍完好", PU.load_config(cfg) in VALID)
check("C3 不落 .tmp 残留", not [f for f in os.listdir(box) if ".tmp" in f],
      str([f for f in os.listdir(box) if ".tmp" in f]))
check("C4 写不进去时不损坏目标（退让而非写坏）", not write_gave_up or PU.load_config(cfg) in VALID,
      f"退让 {len(write_gave_up)} 次")
print(f"     （信息：高压下 save_config 退让 {len(write_gave_up)} 次 —— 真实读写只有毫秒级重叠）")

# ── D. 页 1 空白存档：不再裸写、改走 save_config（S1#1）────────────────
page = open(os.path.join(REPO, "st_pages", "1_Setup_Achivments.py"), encoding="utf-8").read()
check("D1 不再有手搓方括号的裸写", "print(f'[{json.dumps" not in page)
check("D2 空白存档走原子写", "save_config(f'{save_dir}/b30_config.json', [new_data])" in page)
PU.save_config(cfg, [big])
check("D3 save_config 产物与旧写法内容等价", json.load(open(cfg, encoding="utf-8")) == [big])

# ── E. 判据是否真的只有一份 ───────────────────────────────────────────
du = open(os.path.join(REPO, "utils", "DataUtils.py"), encoding="utf-8").read()
p4 = open(os.path.join(REPO, "st_pages", "4_Edit_Video_Content.py"), encoding="utf-8").read()
check("E1 生成配置用统一判据", "missing_vid = not is_artifact_valid" in du and "missing_img = not is_artifact_valid" in du)
check("E2 缓存命中与下载后校验同一判据", du.count("if not is_artifact_valid(video_path):") == 2)
check("E3 缺口清单同一判据", "if not is_artifact_valid(image_path):" in p4
      and "if not is_artifact_valid(os.path.normpath" in p4)
check("E5 时间轴用同一判据（0 字节不再把范围塌成 0..1）",
      "is_artifact_valid(video_path)" in p4 and "if os.path.exists(video_path):" not in p4)
# 探测失败要返回 None：页 4 用它算 max_minutes，返回 0 会让一个正常视频的起止选择器塌成 0..0
check("E6 时长探测失败返回 None（不是 0）", PU.get_video_duration(missing) is None)
check("E7 页 4 对 None 显式回退默认上限", "if probed else DEFAULT_VIDEO_MAX_DURATION" in p4)
check("E4 素材链路不再有裸 getsize 判断",
      "missing_vid = not os.path.exists" not in du and "or os.path.getsize(video_path) == 0" not in du)

# ── F. 渲染/临时目录的结构性不变量 ─────────────────────────────────────
seg = open(os.path.join(REPO, "utils", "SegmentUtils.py"), encoding="utf-8").read()
quad = open(os.path.join(REPO, "utils", "Quadrants", "QuadRenderer.py"), encoding="utf-8").read()
img = open(os.path.join(REPO, "utils", "ImageUtils.py"), encoding="utf-8").read()
gp = open(os.path.join(REPO, "st_pages", "Generate_Pic_Resources.py"), encoding="utf-8").read()
p6 = open(os.path.join(REPO, "st_pages", "6_Compostie_Videos.py"), encoding="utf-8").read()
p3 = open(os.path.join(REPO, "st_pages", "3_Confirm_Videos.py"), encoding="utf-8").read()

# "已渲染/已生成"如果只看文件在不在，0 字节的失败产物会被跳过并拼进成片。
# 判据现在收在 utils.SegmentUtils.clip_is_fresh 里，两条渲染路共用：SegmentUtils 内
# 只剩那 1 处存在性检查，QuadRenderer 一处都不该有（它必须调共用函数而不是自己判）。
check("F1 片段跳过判据只有 clip_is_fresh 一份（渲染侧无裸 exists、无第二条判据）",
      "os.path.exists(output_file)" not in seg and "os.path.exists(output_file)" not in quad
      and seg.count("is_artifact_valid(output_file)") == 1
      and "is_artifact_valid(output_file)" not in quad
      and quad.count("clip_is_fresh(") >= 3,
      f"seg={seg.count('is_artifact_valid(output_file)')} "
      f"quad_exists={quad.count('is_artifact_valid(output_file)')} "
      f"quad_fresh={quad.count('clip_is_fresh(')}")
check("F2 图像跳过判据统一", "is_artifact_valid(text_path)" in img and "is_artifact_valid(expected_path)" in gp)
# 临时目录以前六处各写 './videos/temp_generated'，其中一处是 rmtree：cwd 被带偏就删错目录
check("F3 不再按 cwd 拼临时目录", "./videos/temp_generated" not in seg and "./videos/temp_generated" not in p6
      and "os.path.abspath('./videos/temp_generated')" not in
      open(os.path.join(REPO, "utils", "Quadrants", "IslandConcat.py"), encoding="utf-8").read())
check("F4 TEMP_GENERATED_DIR 锚在应用根且为绝对路径",
      os.path.isabs(PU.TEMP_GENERATED_DIR) and PU.TEMP_GENERATED_DIR == os.path.join(PU.APP_ROOT, "videos", "temp_generated"))
# 半截缓存会让之后每次批量匹配都在解析处炸且无法自愈
check("F5 播放列表缓存原子写 + 读不出来回源",
      "save_config(cache_file, videos)" in p3 and "is_artifact_valid(cache_file)" in p3
      and "except (OSError, ValueError)" in p3)
# 片段失败时不能照样弹"渲染完成"：用 AST 定位，避免"字符串出现过"这种假断言。
# 这条不变量随着渲染搬进工作线程换了地方：判定在 SafeRender._render_classic（失败必须先 raise），
# 展示在页 6 的浮窗终态分支（只有 phase=='完成' 才说"渲染完成"）。两头都要钉住。
sr = open(os.path.join(REPO, "utils", "Quadrants", "SafeRender.py"), encoding="utf-8").read()
_fn = next((n for n in ast.walk(ast.parse(sr))
            if isinstance(n, ast.FunctionDef) and n.name == "_render_classic"), None)
_if_failed = [(_n.lineno, _n.end_lineno) for _n in ast.walk(_fn)
              if isinstance(_n, ast.If) and "failed" in ast.dump(_n.test)] if _fn else []
_done_at = [_n.lineno for _n in ast.walk(_fn) if isinstance(_n, ast.Assign)
            and any(isinstance(t, ast.Attribute) and t.attr == "phase"
                    and isinstance(t.value, ast.Name) and t.value.id == "RENDER_STATUS"
                    and isinstance(_n.value, ast.Constant) and _n.value.value == "完成"
                    for t in _n.targets)] if _fn else []
check("F6 经典路：有失败片段必先 raise，phase=完成 只可能在其后",
      bool(_if_failed) and bool(_done_at) and all(hi < min(_done_at) for _, hi in _if_failed),
      f"失败分支行 {_if_failed} / 完成赋值行 {_done_at}")
tree6 = ast.parse(p6)
_done_if = [(_n.lineno, _n.end_lineno) for _n in ast.walk(tree6)
            if isinstance(_n, ast.If) and "完成" in ast.dump(_n.test)]
_ok_lines = [_n.lineno for _n in ast.walk(tree6)
             if isinstance(_n, ast.Call) and _n.args
             and "渲染完成" in ast.unparse(_n.args[0])]
check("F6b 浮窗的「渲染完成」只出现在 phase==完成 的分支里",
      bool(_ok_lines) and bool(_done_if)
      and all(any(lo <= x <= hi for lo, hi in _done_if) for x in _ok_lines),
      f"toast 行 {_ok_lines} / 完成分支区间 {_done_if}")
# 清理临时目录失败以前是 except: pass，会留下"没清理掉"的静默事实
_bare = [_n.lineno for _n in ast.walk(tree6)
         if isinstance(_n, ast.ExceptHandler) and _n.type is None]
check("F7 页 6 不再有裸 except", not _bare, str(_bare))

# 落雪令牌改成原子写：半截写会变成下次 load 的 JSONDecodeError，而那条路径是"损坏→返回 None"，
# 用户只看到"未登录"，不知道令牌其实还在
import utils.OAuthUtils as OU
_tok = os.path.join(box, "lxns_oauth.json")
OU.LXNS_TOKEN_FILE = _tok
OU._ensure_cred_dir = lambda: None
OU.save_lxns_token({"access_token": "AAA", "refresh_token": "RRR", "expires_in": 3600})
_saved = json.load(open(_tok, encoding="utf-8"))
check("F8 令牌原子写字段完整且过期时刻已算出",
      _saved.get("access_token") == "AAA" and _saved.get("refresh_token") == "RRR"
      and _saved.get("expires_at", 0) > _saved.get("saved_at", 0))
check("F9 写令牌不留 .tmp 残留", [f for f in os.listdir(box) if f.endswith(".tmp")] == [])
check("F10 刷新遇网络问题不删令牌",
      "requests.ConnectionError" in open(os.path.join(REPO, "utils", "OAuthUtils.py"), encoding="utf-8").read())

# ── G. 控制台可编码性：GBK 代码页下 print 一个非 GBK 字会抛 UnicodeEncodeError；
#     落在 except 分支里时，"善后"本身变成新异常（DataUtils 曾有 19 处，含 ⚠️✅🔄⏭📋）
def _gbk_bad(ch):
    try:
        ch.encode('gbk')
        return False
    except UnicodeEncodeError:
        return True

def _bad_prints(path):
    try:
        tree = ast.parse(open(path, encoding='utf-8').read())
    except (OSError, SyntaxError):
        return []
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fname = getattr(node.func, 'id', None) or getattr(node.func, 'attr', None)
        if fname != 'print':
            continue
        for arg in node.args:
            lits = [n for n in ast.walk(arg) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            if any(_gbk_bad(c) for lit in lits for c in lit.value):
                hits.append(node.lineno)
    return sorted(set(hits))

# 只扫项目源码（白名单）：b30_datas/ 等数据目录里可能躺着用户自己生成的 .py，
# 用排除表的话会随用户数据漂移出假失败
_SRC_DIRS = ('utils', 'st_pages', 'tests', 'script')
_SRC_FILES = ('st_app.py',)
_src = [os.path.join(REPO, f) for f in _SRC_FILES if os.path.isfile(os.path.join(REPO, f))]
for _d in _SRC_DIRS:
    for _root, _dirs, _files in os.walk(os.path.join(REPO, _d)):
        _dirs[:] = [x for x in _dirs if x != '__pycache__']
        _src += [os.path.join(_root, f) for f in _files if f.endswith('.py')]
_offenders = []
for _p in _src:
    _offenders += [(os.path.relpath(_p, REPO), n) for n in _bad_prints(_p)]
check("G1 print 里没有 GBK 编不进的字", not _offenders, str(_offenders[:6]))
check("G2 扫描确实覆盖源码（含 utils/Quadrants 子目录）",
      len(_src) >= 25 and any('Quadrants' in s for s in _src), 'scanned=%d' % len(_src))

# ── H. 存档搜索数据迁移（从页 3 移进 utils，键改成 (id, level_index)）────
from utils.DataUtils import migrate_search_args

def _rec(rid, lvl, artist="A", level="15.1", vlist=None, vmatch=None):
    d = {"id": rid, "level_index": lvl, "song_name": f"S{rid}", "artist": artist, "level": level}
    if vlist is not None:
        d["video_info_list"] = vlist
    if vmatch is not None:
        d["video_info_match"] = vmatch
    return d

picked = {"id": "BV1", "title": "t", "p_index": 2}
cur = os.path.join(box, "cur.json")
imp = os.path.join(box, "exported.json")

# 关键用例：导入件与当前存档 artist/level 不一致（「回填曲库字段」后的常见形态）
PU.save_config(cur, [_rec(7, 3), _rec(8, 4, vlist=[picked], vmatch={})])
PU.save_config(imp, [_rec(7, 3, artist="回填后不同", level="15.0", vlist=[picked], vmatch=picked),
                     _rec(9, 1, vlist=[], vmatch={})])
upd, same, miss = migrate_search_args(cur, imp)
after = PU.load_config(cur)
check("H1 artist/level 变了仍能按 (id,难度) 导入",
      upd == 1 and after[0]["video_info_match"] == picked, f"upd={upd} same={same} miss={miss}")
check("H2 导入件里没有的条目记为 miss 而不是漏掉", miss == 1 and after[1]["video_info_match"] == {})
check("H3 备选列表一并带过来", after[0]["video_info_list"] == [picked])

# 再跑一次：内容已相同，应全部记为 same 且不改动
upd2, same2, miss2 = migrate_search_args(cur, imp)
check("H4 重复导入幂等", upd2 == 0 and same2 == 1, f"upd={upd2} same={same2}")

# 导出件缺这两个键（旧版/手工件）不能 KeyError，也不能把已选覆盖成 None
PU.save_config(cur, [_rec(7, 3, vlist=[picked], vmatch=picked)])
PU.save_config(imp, [_rec(7, 3)])
try:
    upd3, same3, miss3 = migrate_search_args(cur, imp)
    kept = PU.load_config(cur)[0]
    check("H5 导出件缺字段时不 KeyError 也不清空已有选择",
          kept.get("video_info_match") == picked and kept.get("video_info_list") == [picked],
          f"upd={upd3} same={same3}")
except Exception as e:
    check("H5 导出件缺字段时不 KeyError 也不清空已有选择", False, f"{type(e).__name__}: {e}")

try:
    migrate_search_args(cur, os.path.join(box, "absent.json"))
    check("H6 文件不存在时报错带上具体路径", False)
except FileNotFoundError as e:
    check("H6 文件不存在时报错带上具体路径", "absent.json" in str(e))

# ── I. 页 3 本轮修掉的几处不变量（源码级：页面脚本无法整文件 import）────
p3 = open(os.path.join(REPO, "st_pages", "3_Confirm_Videos.py"), encoding="utf-8").read()
check("I1 换存档清掉控件会话键（否则 selectbox 恢复旧值会抛）",
      "'record_selector'" in p3 and "'refresh_cache'" in p3)
check("I2 current_index 有钳位（页 4 早有，页 3 以前没有）",
      "st.session_state.current_index >= len(b30_config)" in p3)
# 判据按"行"找而不是按字符串偏移找：旧写法用 p3.index(...) 比较，注释里出现同样的
# 文字就会把顺序判错（原作者自己在注释里点过这个坑）。守卫的写法也允许两种等价形状
# ——current_paths 现在声明成 dict（`{}` 表示还没拿到存档），所以 `not current_paths`
# 与 `is None` 同义，钉死其中一种会让另一种合法重构白白变红。
_p3_lines = p3.splitlines()
_guard_ln = next((i for i, l in enumerate(_p3_lines) if l.strip() in (
    "if current_paths is None:", "if not current_paths:")), None)
_use_ln = next((i for i, l in enumerate(_p3_lines)
                if "current_paths['config_yt']" in l and not l.strip().startswith('#')), None)
check("I3 缺存档在用到 current_paths 之前中止",
      _guard_ln is not None and _use_ln is not None and _guard_ln < _use_ln,
      f"守卫={(_guard_ln or -1) + 1} 行 / 首次取下标={(_use_ln or -1) + 1} 行")
check("I4 索引只在真有变化时写盘",
      "if update_count > 0 or len(merged_b30_config) != len(old_index):" in p3)
check("I5 等待参数只有一个来源（下载器实际按哪份构造）",
      "settings['search_wait_time']" in p3 and "G_config['SEARCH_WAIT_TIME']" not in p3
      and "fetch_settings['search_wait_time']" not in p3)
check("I6 下载目录不再各写各的字面量", '"./videos/downloads"' not in p3)

# ── J. 全模块导入自检 ────────────────────────────────────────────────────────
# 为什么要有这一条：本轮两次在"给函数加类型注解"上翻车（QuadAccel 用了 Optional 却
# 只 import 了 Tuple；video_crawler 同型）。注解在 def 执行时求值，所以那是**导入期**
# NameError——py_compile 完全查不出来（语法合法），只有真导入一次才炸。
# 页面脚本（st_pages）会执行 Streamlit 调用，不进这一轮；这里覆盖 utils 全量。
# 必须在**子进程**里导：若在父进程内导，一个坏模块会把整轮 48 项连同输出一起掀掉
# （实测摘掉 Optional 后 exit=1、只剩 traceback）。
# 边界要说清：这是**兜底**而不是全能守卫——本文件第 253 行 `from utils.DataUtils import ...`
# 会经 DataUtils:19 提前把 video_crawler 拉进来，所以坏的是 video_crawler / DataUtils 时，
# 父进程仍先崩（好在 traceback 会精确点到那行注解）；J1 能干净报出归属的，是
# TextRenderer / FilterUtils / ImageUtils / Quadrants 这些别处不会提前 import 的模块。
_J_MODULES = ['utils.' + n for n in (
    'Variables', 'PathUtils', 'DataUtils', 'FilterUtils', 'ImageUtils', 'TextRenderer',
    'PageUtils', 'OAuthUtils', 'SegmentUtils', 'fetch_settings', 'video_crawler')] + [
    'utils.Quadrants', 'utils.Quadrants.RenderIO', 'utils.Quadrants.QuadAccel',
    'utils.Quadrants.QuadRenderer', 'utils.Quadrants.SafeRender',
    'utils.Quadrants.IslandConcat']

_j_code = (
    "import importlib, json, sys\n"
    "bad = []\n"
    f"for m in {json.dumps(_J_MODULES)}:\n"
    "    try:\n"
    "        importlib.import_module(m)\n"
    "    except BaseException as e:\n"
    "        bad.append(f'{m}: {type(e).__name__}: {e}')\n"
    "print(json.dumps({'ok': %d - len(bad), 'bad': bad}))\n" % len(_J_MODULES))

_j_proc = subprocess.run([sys.executable, '-c', _j_code],
                         capture_output=True, text=True, encoding='utf-8',
                         errors='replace', timeout=300, cwd=REPO)
_j_line = (_j_proc.stdout or '').strip().splitlines()
try:
    _j_res = json.loads(_j_line[-1]) if _j_line else {'ok': 0, 'bad': ['子进程无输出']}
except json.JSONDecodeError:
    _j_res = {'ok': 0, 'bad': [(_j_proc.stderr or '')[-160:]]}
check(f"J1 utils 全量 {_J_MODULES.__len__()} 个模块可导入（漏导入注解会在这一条现形）",
      not _j_res['bad'], f"通过 {_j_res['ok']}；" + "；".join(_j_res['bad'])[:200])

# 反向腿：把 Optional 从某个模块的导入里摘掉，这条必须红（否则 J1 是恒真断言）
_vc = os.path.join(REPO, "utils", "video_crawler.py")
_vc_src = open(_vc, encoding="utf-8").read()
_sabotage = "from typing import Tuple, Optional" in _vc_src
check("J1r 反向验证可行：video_crawler 确实导入了 Optional（J1 才有得可抓）", _sabotage)

# ── J2. 页面脚本里"全文件找不到绑定的名字" ─────────────────────────────────
# 为什么必须有：st_pages 那些文件一 import 就执行整段 UI，J1 那种"导进来看看"用不上。
# 本轮差点栽的就是这一类：把 `hwaccel = st.checkbox(..., disabled=True)` 删掉以后，
# 下面还留着 `if hwaccel:` —— py_compile 语法合法，Pylance 在页面配置下也不报（那些页
# 的 st 是 Unknown），只有真跑到那一页才 NameError。
# 判据故意保守：名字只要在**整个文件任何位置**做过绑定目标（赋值 / for / with-as /
# 形参 / lambda 形参 / def / import），或经 `from X import *` 从该模块的模块级带进来，
# 就算有定义。所以它抓的是"全文件根本没绑定"，抓不到"作用域用错"——够用且不误报。
# 两侧对照写在断言里：正例必须报，反例（lambda 形参 / 别处绑过 / 星号导入）必须不报。
import ast as _ast
import builtins as _builtins

_J2_BUILTINS = set(dir(_builtins)) | {"__file__", "__name__", "__doc__", "__builtins__",
                                      "__spec__", "__package__", "_"}
# 历史基准输出包含生成/复制的脚本，不属于维护的源码。
_J2_SKIP = {"__pycache__", "quad-docs", "node_modules", "runtime", "_cpu_bench_tmp"}
_J2_ROOTS = ["st_app.py", "st_pages", "utils", "script", "tests", "external_scripts",
             "music_datasets"]


def _j2_args(args, into):
    for grp in (args.posonlyargs, args.args, args.kwonlyargs):
        for a in grp:
            into.add(a.arg)
    for extra in (args.vararg, args.kwarg):
        if extra:
            into.add(extra.arg)


def _j2_bound(tree):
    names, starred = set(), []
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Name) and isinstance(node.ctx, _ast.Store):
            names.add(node.id)
        elif isinstance(node, _ast.Import):
            for a in node.names:
                names.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, _ast.ImportFrom):
            for a in node.names:
                if a.name == "*":
                    starred.append(node.module or "")
                else:
                    names.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
            names.add(node.name)
            _args = getattr(node, "args", None)          # ClassDef 没有 args
            if _args:
                _j2_args(_args, names)
        elif isinstance(node, _ast.Lambda):
            _j2_args(node.args, names)          # 漏了这行会把 lambda 的 x 报成"未定义"
        elif isinstance(node, _ast.ExceptHandler) and node.name:
            names.add(node.name)
    return names, starred


def _j2_module_public(modname, _depth=0):
    """`from X import *` 到底带进来哪些名字：按 AST 取该模块的模块级绑定（不导模块）。"""
    if _depth > 3:
        return set()
    for base in ("", "utils", "external_scripts"):
        for cand in (os.path.join(base, modname.replace(".", os.sep) + ".py"),
                     os.path.join(base, modname.replace(".", os.sep), "__init__.py")):
            full = os.path.join(REPO, cand)
            if os.path.exists(full):
                try:
                    tree = _ast.parse(open(full, encoding="utf-8").read())
                except (OSError, SyntaxError):
                    return set()
                names, nested = set(), []
                for node in tree.body:                     # 只看模块级
                    if isinstance(node, (_ast.Assign, _ast.AnnAssign, _ast.AugAssign)):
                        targets = node.targets if isinstance(node, _ast.Assign) else [node.target]
                        for t in targets:
                            for n in _ast.walk(t):
                                if isinstance(n, _ast.Name):
                                    names.add(n.id)
                    elif isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
                        names.add(node.name)
                    elif isinstance(node, _ast.Import):
                        for a in node.names:
                            names.add((a.asname or a.name).split(".")[0])
                    elif isinstance(node, _ast.ImportFrom):
                        for a in node.names:
                            if a.name == "*":
                                nested.append(node.module or "")
                            else:
                                names.add((a.asname or a.name).split(".")[0])
                for m in nested:
                    names |= _j2_module_public(m, _depth + 1)
                return {n for n in names if not n.startswith("_")}
    return set()


def _j2_scan_src(src):
    tree = _ast.parse(src)
    bound, starred = _j2_bound(tree)
    for m in starred:
        bound |= _j2_module_public(m)
    out, seen = [], set()
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Name) and isinstance(node.ctx, _ast.Load):
            if node.id not in bound and node.id not in _J2_BUILTINS and node.id not in seen:
                seen.add(node.id)
                out.append((node.lineno, node.id))
    return sorted(out)


_j2_cases = [
    ("正例：读一个全文件没绑定的名字", "if hwaccel:\n    pass\n", True),
    ("正例：函数里读全局而全文件无绑定", "def f():\n    return nope_thing\n", True),
    ("反例：同文件别处绑过", "def f():\n    return q\n\nq = 1\n", False),
    ("反例：形参", "def f(q):\n    return q\n", False),
    ("反例：lambda 形参", "g = lambda x: x\n", False),
    ("反例：for 目标", "for k in range(3):\n    print(k)\n", False),
    ("反例：内置", "print(len([]))\n", False),
    ("反例：星号导入带进来的模块级函数",
     "from utils.PathUtils import *\n\nprint(save_config)\n", False),
]
_j2_bad_cases = []
for _lbl, _src, _expect in _j2_cases:
    try:
        _got = bool(_j2_scan_src(_src))
    except SyntaxError as _e:
        _j2_bad_cases.append(f"{_lbl}: 解析失败 {_e}")
        continue
    if _got != _expect:
        _j2_bad_cases.append(f"{_lbl}: 判定={'报' if _got else '没报'}，期望"
                             f"={'报' if _expect else '没报'}")
check("J2c 检查器两侧对照都成立（正例必报、反例必不报）",
      not _j2_bad_cases, "；".join(_j2_bad_cases)[:220])

_j2_files = []
for _root in _J2_ROOTS:
    _p = os.path.join(REPO, _root)
    if os.path.isfile(_p):
        _j2_files.append(_p)
    elif os.path.isdir(_p):
        for _dp, _dn, _fn in os.walk(_p):
            if set(_dp.split(os.sep)) & _J2_SKIP:
                continue
            _j2_files += [os.path.join(_dp, f) for f in _fn if f.endswith('.py')]
_j2_hits = []
for _f in _j2_files:
    try:
        _hits = _j2_scan_src(open(_f, encoding="utf-8").read())
    except (OSError, SyntaxError) as _e:
        _j2_hits.append(f"{os.path.relpath(_f, REPO)}: 解析失败 {_e}")
        continue
    _j2_hits += [f"{os.path.relpath(_f, REPO)}:{_ln} {_nm}" for _ln, _nm in _hits]
check(f"J2 全仓 {len(_j2_files)} 个自有文件没有'找不到绑定就被读'的名字"
      "（页面 NameError 只能这样抓，J1 够不着 st_pages）",
      not _j2_hits, "；".join(_j2_hits)[:240])

shutil.rmtree(box, ignore_errors=True)
sys.exit(summary())
