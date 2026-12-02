import re
import streamlit as st
from datetime import datetime, timedelta
from moviepy import VideoFileClip
import os, json, yaml, subprocess, platform, threading, time, tempfile

# 应用根 = 本文件所在 utils/ 的上一级，按 __file__ 定位而不是按当前工作目录。
# 随包分发时用户未必从应用根启动（快捷方式"起始于"填错、从别处 streamlit run），那时按
# 相对路径读配置会抛 "global_config.yaml not found" —— 表现正好是"只有读配置的那几个页面
# 报错、其他页面正常"。（以前 B 站下载期间还会把整个进程的 cwd 切到 videos/downloads，
# 那条已在 video_crawler.bilibili_download 里取消。）
APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GLOBAL_CONFIG_PATH = os.path.join(APP_ROOT, "global_config.yaml")

# 渲染临时产物的统一归宿（ts_files.txt / 音频规范化副本 / island 主体段等）。以前六处各写
# 各的 './videos/temp_generated'，只在 st_app.py 启动时 chdir 过才成立；其中一处是
# shutil.rmtree —— cwd 被别的启动方式带偏就会删错目录，所以收成一条按 __file__ 锚定的常量。
TEMP_GENERATED_DIR = os.path.join(APP_ROOT, "videos", "temp_generated")

# 谱面确认素材的共享下载目录。这里刻意保持**相对**写法：README 承诺的命名约定是
# `{song_id}-{难度}.mp4`，而 video_configs.json 里存下的就是 `videos\downloads\...` 这种
# 相对路径（页 4 生成配置时按 cwd 解析）。收成一条常量是为了消灭"四个地方各写一遍"，
# 改成绝对路径会连带改动存档里的路径格式。可写性由 st_app.py 启动时的 chdir 保证。
DOWNLOADS_DIR = os.path.join("videos", "downloads")

# 所有诊断日志按功能归档；目录使用应用根路径，避免启动目录变化导致日志散落。
LOG_ROOT = os.path.join(APP_ROOT, "logs")
LOG_DIRS = {
    "startup": os.path.join(LOG_ROOT, "startup"),
    "video_generate": os.path.join(LOG_ROOT, "video_generate"),
    "image_generate": os.path.join(LOG_ROOT, "image_generate"),
    "download": os.path.join(LOG_ROOT, "download"),
    "auth": os.path.join(LOG_ROOT, "auth"),
    "data": os.path.join(LOG_ROOT, "data"),
}
STARTUP_LOG_DIR = LOG_DIRS["startup"]
ERROR_LOG_DIR = LOG_DIRS["video_generate"]
IMAGE_ERROR_LOG_DIR = LOG_DIRS["image_generate"]
DOWNLOAD_LOG_DIR = LOG_DIRS["download"]
AUTH_LOG_DIR = LOG_DIRS["auth"]
DATA_LOG_DIR = LOG_DIRS["data"]


def write_error_log(category, filename, content):
    """将功能错误写入 logs 下对应分类目录，并返回绝对路径。"""
    log_dir = LOG_DIRS.get(category)
    if log_dir is None:
        raise ValueError(f"未知日志分类：{category}")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, filename)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(content)
        if content and not content.endswith("\n"):
            f.write("\n")
    return log_path

def validate_username(username):
    """用户名同时是目录名；保留合法显示字符，拒绝路径和 Windows 非法文件名。"""
    if not isinstance(username, str) or not username.strip():
        raise ValueError("用户名不能为空。")
    if (username in (".", "..") or username != username.rstrip(" .") or
            any(char in '/\\:*?"<>|' or ord(char) < 32 for char in username)):
        raise ValueError("用户名不能是路径，不能含 /、\\、: 等文件名非法字符或以空格、点结尾。")
    if username.split(".", 1)[0].upper() in {
            "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10))}:
        raise ValueError("此用户名是系统保留的文件名，请换一个名称。")
    return username


def _canonical_data_path(path):
    resolved = os.path.realpath(os.path.abspath(path))
    if os.name == 'nt':
        # Windows 在目录正被创建时 realpath 可能保留扩展前缀，先统一再比较盘符。
        if resolved.startswith('\\\\?\\UNC\\'):
            resolved = '\\\\' + resolved[8:]
        elif resolved.startswith('\\\\?\\'):
            resolved = resolved[4:]
    return os.path.normcase(resolved)


def get_user_base_dir(username):
    """返回数据根内的用户目录，连已有符号链接也不能绕过根目录约束。"""
    username = validate_username(username)
    base_dir = os.path.join("b30_datas", username)
    root = _canonical_data_path("b30_datas")
    if os.path.commonpath((root, _canonical_data_path(base_dir))) != root:
        raise ValueError("用户目录必须位于 b30_datas 内。")
    return base_dir


def get_user_version_dir(username, timestamp=None):
    """Get versioned directory for user data"""
    if timestamp is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if not is_save_id(timestamp):
        raise ValueError("存档号必须是 YYYYmmdd_HHMMSS 格式。")
    return os.path.join(get_user_base_dir(username), timestamp)


def create_new_save(username):
    """原子占用一个新存档目录；同秒碰撞顺延一秒，绝不复用已有目录。"""
    os.makedirs(get_user_base_dir(username), exist_ok=True)
    stamp = datetime.now().replace(microsecond=0)
    while True:
        save_id = stamp.strftime("%Y%m%d_%H%M%S")
        paths = get_data_paths(username, save_id)
        try:
            os.mkdir(os.path.dirname(paths['data_file']))
        except FileExistsError:
            stamp += timedelta(seconds=1)
            continue
        return save_id, paths


def bind_archive_state(state, username, save_id):
    """将会话缓存绑定到存档身份；从任何入口切档都要丢弃旧数据和编辑控件值。"""
    owner = (username, save_id)
    if state.get("archive_state_owner") == owner:
        return False
    keys = {
        'editing_b50_data', 'editing_b50_data_owner', 'viewing_b50_data',
        'viewing_b50_data_owner', 'processed_data', 'data_editor',
        'sortable_items', 'sort_signature', 'sort_method', 'sort_field',
        'sort_direction', 'group_prefix', 'selected_song_idx',
        'edit_song_select', 'delete_song_select', 'record_selector',
        'vc_missing_report', 'vc_pending_scan', 'intro_items', 'ending_items',
        'version_ref', 'version_cmp1', 'version_cmp2', 'version_merge_equal',
        'version_badge_delta', 'force_regen_b30_images',
    }
    prefixes = ('csv_', 'qal_', 'e_li_', 'e_sc_', 'e_lv_', 'e_clip_',
                'e_combo_', 'e_chain_', 'add_song_', 'text_', 'start_min_',
                'start_sec_', 'end_min_', 'end_sec_', 'video_selector_',
                'intro_', 'ending_')
    for key in list(state):
        if key in keys or (isinstance(key, str) and key.startswith(prefixes)):
            state.pop(key, None)
    state['editing_data_loaded'] = False
    state['editing_enabled'] = False
    state['viewing_data_loaded'] = False
    state['current_index'] = 0
    state['archive_state_owner'] = owner
    return True


def clamp_current_index(state, item_count):
    """把共享片段下标写回有效范围；空列表保留 0，由页面跳过编辑器。"""
    index = max(0, min(state.get('current_index', 0), max(0, item_count - 1)))
    state['current_index'] = index
    return index

def get_data_paths(username, timestamp=None):
    """Get all data file paths for a specific version"""
    version_dir = get_user_version_dir(username, timestamp)
    return {
        'raw_file': os.path.join(version_dir, "b30_raw.json"),
        'data_file': os.path.join(version_dir, "b30_config.json"),
        # 存档元数据（来源/区域）。sidecar 而不是塞进 b30_config.json：后者是裸 list，
        # 全仓按 list 消费；加头部字段会让 load_config_with_types 与所有 for rec in data 失效。
        'meta_file': os.path.join(version_dir, "save_meta.json"),
        'config_yt': os.path.join(version_dir, "b30_config_youtube.json"),
        'config_bi': os.path.join(version_dir, "b30_config_bilibili.json"),
        'custom_style': os.path.join(version_dir, "customization.json"),
        'video_config': os.path.join(version_dir, "video_configs.json"),
        'old_video_config': os.path.join(version_dir, "old_video_configs.json"),
        'exported_b30_search_config': os.path.join(version_dir, "exported_b30_search_config.json"),
        'image_dir': os.path.join(version_dir, "images"),
        'output_video_dir': os.path.join(version_dir, "videos"),
    }

SAVE_ID_PATTERN = re.compile(r"^\d{8}_\d{6}$")


def is_save_id(name):
    """存档目录名的形状（YYYYmmdd_HHMMSS）。用户手动放进 b30_datas 里的杂项目录不是存档。"""
    return isinstance(name, str) and bool(SAVE_ID_PATTERN.fullmatch(name))


def is_artifact_valid(path):
    """产物是否真的可用：是个文件，而且非零字节。

    判据必须只有一份：下载/渲染都把"文件存在"当成"已生成"，而 ffmpeg 或 httpx 中断很可能
    留下 0 字节壳子。两处口径不一致时会出现"下载页要重下、生成配置却当它已就绪"互相打架。
    """
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def get_user_versions(username):
    """列出一个用户的全部存档版本；名字不合形状的目录一律不当存档看待

    各页面都拿 `datetime.strptime(save_id.split("_")[0], "%Y%m%d")` 显示日期，混进来一个
    `backup` 之类的目录会让这些页面一起 ValueError。
    """
    base_dir = get_user_base_dir(username)
    if not os.path.exists(base_dir):
        return []
    versions = [d for d in os.listdir(base_dir)
               if is_save_id(d) and os.path.isdir(os.path.join(base_dir, d))]
    return sorted(versions, reverse=True)

def _read_config(file_path):
    def read():
        with open(file_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    try:
        return read()
    except PermissionError:
        # Windows 上 os.replace 的目标有一个极短的"删除待定"窗口，此时新开读句柄会被
        # 拒绝（WinError 13），文件本身完好。后台在刷曲库就会撞上，退让重试，
        # 别把它读成"曲库缺失"。只退让一次 50ms 不够（并发压测里会偶发穿透），
        # 改成与 save_config 同一口径的多次短退让；真读不到才抛原始错误。
        for _ in range(20):
            time.sleep(0.03)
            try:
                return read()
            except PermissionError:
                continue
        raise


# 缓存键必须带上文件版本：只按路径缓存时，save_config 写完再读仍然拿到旧内容
# （实测覆盖第二版后 60 秒内返回的还是第一版），读后写就永远看不到自己刚存的东西。
# mtime + size 每次写入必然变化，拿它当版本号就不需要显式失效，也不会因为一次保存
# 把整套曲库的缓存连带清掉。参数名不能带下划线 —— 下划线开头的参数不参与缓存键计算。
@st.cache_data(ttl=60)
def _cached_read_config(file_path, file_version):
    return _read_config(file_path)


def load_config(file_path, use_cache=False):
    """加载JSON配置文件，use_cache 时 60 秒内复用同版本文件的解析结果"""

    if use_cache and 'st' in globals():
        try:
            file_version = (os.path.getmtime(file_path), os.path.getsize(file_path))
        except OSError:
            # 连版本都取不到（文件不存在／被占用），别拿缓存猜，让 _read_config 抛原始错误
            return _read_config(file_path)
        return _cached_read_config(file_path, file_version)
    return _read_config(file_path)

def save_config(config_file, config_data):
    """
    原子替换：曲库在后台线程里自动刷新，前台不能读到只写了一半的 JSON。

    Windows 上 os.replace 会被"目标正被另一个句柄读着"挡下（WinError 5），而读者只持有
    文件毫秒级，所以退让着重试几次。始终失败时让异常抛出去 —— 此时目标里是完整的上一份，
    宁可不更新这次，也不能原地写坏。临时名由 mkstemp 随机生成，同进程两个写者不互相覆盖。
    """
    # 临时文件必须与目标同目录（os.replace 不能跨卷），但名字保持短，
    # 避免在深层存档路径上再拼 pid/线程 id 后超过 Windows 路径长度限制。
    directory = os.path.dirname(os.path.abspath(config_file))
    fd, tmp_file = tempfile.mkstemp(prefix='.config-', suffix='.tmp', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(config_data, f, ensure_ascii=False, indent=4)
        for attempt in range(20):
            try:
                os.replace(tmp_file, config_file)
                return
            except PermissionError:
                time.sleep(0.03)
        raise PermissionError(f"{config_file} 一直被占用，本次未更新（旧副本保持完整）")
    finally:
        if os.path.exists(tmp_file):
            os.remove(tmp_file)

def read_global_config() -> dict:
    """读全局配置。**返回类型必须标出来**：随包的便携 Python 里 PyYAML 没有 py.typed、
    `yaml.load` 也没有注解，pyright 只能从库源码里猜它的返回（实测猜成 `list | None`），
    于是每个页面里 `G_config['VIDEO_RES']` 这样的下标都摊成 3 条静态错误——
    实测这一处缺标注在全库 standard 档下摊出 70 条。
    """
    if os.path.exists(GLOBAL_CONFIG_PATH):
        with open(GLOBAL_CONFIG_PATH, "r", encoding='utf-8') as f:
            data = yaml.load(f, Loader=yaml.FullLoader)
        if not isinstance(data, dict):
            # 不静默兜成 {}：那会让页面在几十行之后拿一个 KeyError，
            # 看不出是配置文件本身坏了。
            raise ValueError(
                f"global_config.yaml 的内容不是一个映射（读到 {type(data).__name__}）："
                f"{GLOBAL_CONFIG_PATH}")
        return data
    raise FileNotFoundError(
        f"未找到 global_config.yaml（查找位置：{GLOBAL_CONFIG_PATH}）。"
        f"请确认应用是否完整解压，且该文件位于应用根目录")

def write_global_config(config) -> None:
    """写回全局配置。失败必须让调用方知道：旧实现只 print 后返回 None，
    页 6 紧接着就 toast「配置已保存！」，磁盘没写进去也报成功。
    """
    directory = os.path.dirname(os.path.abspath(GLOBAL_CONFIG_PATH))
    fd, tmp_file = tempfile.mkstemp(prefix='.global-', suffix='.tmp', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            yaml.dump(config, f)
        for attempt in range(20):
            try:
                os.replace(tmp_file, GLOBAL_CONFIG_PATH)
                return
            except PermissionError:
                time.sleep(0.03)
        raise PermissionError(f"{GLOBAL_CONFIG_PATH} 一直被占用，本次未更新（旧副本保持完整）")
    finally:
        if os.path.exists(tmp_file):
            os.remove(tmp_file)

def get_video_duration(video_path):
    """返回时长（秒），探测失败返回 None。

    不能返回 0：页 4 用它算时间轴上界（`max_minutes = duration // 60`），文件本身正常、
    只是 moviepy 那一刻被占用/读不动时，0 会把起止选择器塌成 0..0 —— 用户对着一个能播的
    视频填不进任何区间，而且界面看不出是探测失败。调用方必须显式判 None 再回退默认值。
    """
    try:
        with VideoFileClip(video_path, audio=False) as clip:
            return clip.duration
    except Exception as e:
        print(f"Error getting video duration: {e}")
        return None

def open_file_explorer(path):
    try:
        # Windows
        if platform.system() == "Windows":
            subprocess.run(['explorer', path], check=True, timeout=10)
        # macOS
        elif platform.system() == "Darwin":
            subprocess.run(['open', path], check=True, timeout=10)
        # Linux
        elif platform.system() == "Linux":
            subprocess.run(['xdg-open', path], check=True, timeout=10)
        return True
    except Exception as e:
        return False