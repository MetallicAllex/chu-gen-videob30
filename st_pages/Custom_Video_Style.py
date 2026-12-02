import streamlit as st
import os, shutil, time, tempfile
from utils.PathUtils import *
from utils.ImageUtils import generate_single_image, VERSION_PANEL_IMAGE_NAME
from utils.Variables import root_path, bgclips_path, audios_path, image_root_path, thumbnails_dir


def _atomic_replace_bytes(path, data):
    """同目录短临时文件原子替换，避免上传中断损坏现有资源。"""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix='.upload-', suffix='.tmp', dir=folder)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _atomic_restore_file(source, path):
    """先完整拷贝备份再原子替换，恢复失败时保留当前资源。"""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix='.restore-', suffix='.tmp', dir=folder)
    os.close(fd)
    try:
        shutil.copy2(source, tmp_path)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

# 页面标题
st.set_page_config(
    page_title="自定义视频样式",
    page_icon="🎨"
)

G_config = read_global_config()  # 读取全局配置

st.title("🎨 自定义视频样式")

### Savefile Management - Start ###
if "username" in st.session_state:
    st.session_state.username = st.session_state.username

if "save_id" in st.session_state:
    st.session_state.save_id = st.session_state.save_id

username = st.session_state.get("username", None)
save_id = st.session_state.get("save_id", None)
# 声明成 dict 而不是 None：这是模块级变量，函数与 @st.fragment 里读到的是它的
# **声明类型**，判空守卫的窄化带不进那些作用域——保持 None 的话每处
# current_paths['x'] 都要再摊一条"None 不可下标"（实测 7 页 37 条）。
# get_data_paths 永远返回非空 dict，所以拿不到存档时它就是下面的空 dict，
# 各页的 `not current_paths` 守卫照样拦得住。
current_paths: dict = {}
data_loaded = False

if not username:
    st.error("请先获取 Best50 存档！", icon="❌")
    st.stop()
    
with st.container(border=True):
    if save_id:
        # load save data
        current_paths = get_data_paths(username, save_id)
        data_loaded = True
        # st.write(f"当前存档【用户名：{username}，存档时间：{save_id}】")
        # 方案2：指标卡片式显示
        info_col1, info_col2 = st.columns([1.15, .85])
        with info_col1:
            st.metric(
                label="👤 当前用户",
                value=username
            )
        with info_col2:
            st.metric(
                label="⏰ 存档时间", 
                value=save_id
            )
            
    else:
        st.warning("未索引到存档，请先加载存档数据！", icon="⚠️")

    with st.expander("更换 Best50 存档", icon="💾"):
        st.info("如果要更换不同用户的存档，请回到存档管理页指定其他用户名。", icon="ℹ️")
        versions = get_user_versions(username)
        if versions:
            save_col1, save_col2 = st.columns([1.25, .75])
            with save_col1:
                selected_save_id = st.selectbox(
                    "选择存档", versions, label_visibility="collapsed",
                    # format_func=lambda x: f"{x} ({datetime.strptime(x.split('_')[0], '%Y%m%d').strftime('%Y 年 %m 月 %d 日')})"
                    format_func=lambda x: f"{x} ({datetime.strptime(x.split('_')[0], '%Y%m%d').strftime('%Y 年 %m 月 %d 日')})"
                )
            with save_col2:
                if st.button("使用此存档", help="（只需要点击一次！）", width='stretch', icon="▶️"):
                    if selected_save_id:
                        st.session_state.save_id = selected_save_id
                        st.rerun()
                    else:
                        st.error("存档路径无效！", icon="❌")
        else:
            st.warning("未找到任何存档，请先在存档管理页获取！", icon="⚠️")
            st.stop()
    if not save_id or not current_paths:
        # 同页 6 / 页 4：current_paths 只在 `if save_id:` 分支里赋值，约定写进代码。
        st.stop()
### Savefile Management - End ###

# 添加悬停效果CSS（从5_Edit_OpEd_Content.py复制）
st.markdown("""
<style>
/* 基础tabs样式 */
.stTabs {
    width: 100%;
}

.stTabs [data-baseweb="tab-list"] {
    gap: 2px;
    padding: 2px;
    border-radius: 8px;
}

.stTabs [data-baseweb="tab"] {
    flex: 1;
    text-align: center;
    padding: 10px 0;
    font-weight: 600;
    background-color: transparent;
    color: #666;
    position: relative;
    border: none;
    overflow: hidden;
    z-index: 1;
    transition: color 0.3s ease;
}

/* 当前选中状态 */
.stTabs [aria-selected="true"] {
    color: #ff4b4b;
}

/* 悬停效果 - 从底部填充 */
.stTabs [data-baseweb="tab"]::before {
    content: '';
    position: absolute;
    bottom: 0;
    left: 0;
    width: 100%;
    height: 0;
    background-color: #ff4b4b;
    z-index: -1;
    transition: height 0.3s cubic-bezier(0.4, 0, 0.2, 1);
    border-radius: 4px 4px 0 0;
}

.stTabs [data-baseweb="tab"]:hover::before {
    height: 100%;
}

.stTabs [data-baseweb="tab"]:hover {
    color: white;
}
</style>
""", unsafe_allow_html=True)

custom_dir = current_paths['custom_style']
# if not os.path.exists(custom_dir):
#     st.toast("无法找到存档内的样式文件，已复制默认样式文件至存档。", icon="✅️")
#     shutil.copy2(f"{root_path}/themes/default.json", custom_dir)

# 初始化 session state
# if 'preset_style' not in st.session_state:
#     st.session_state.preset_style = "default"  # 设置默认值

# sel_preset_style = st.radio("选择预设模版", options=["default", "init"], key="preset_style",
#             horizontal=True, help="仅更改画面图像，不会修改字体等参数", captions=["由 mai-gen 官方制作的默认模版", "由哔哩哔哩 @init_ 制作的 PPT 模版"])

# ========== 预设模板 / 自定义模式 ==========
# preset_style 标记当前模式：模板名（只读预览）或 "自定义"（开放编辑）
if 'preset_style' not in st.session_state:
    st.session_state.preset_style = "default"
sel_preset_style = st.session_state.preset_style

def _list_available_themes():
    """检测可用样式模板：内置 default/init + 内部 themes 仍为 default/init 的分享样式。

    文件名只是显示名；真正决定渲染分支的是 JSON 里的 themes。渲染器只认
    default/custom_default/init/custom_init，列表里混入其他名字等于让人选一个必炸的模板。
    """
    theme_dir = f"{root_path}/themes"
    if not os.path.isdir(theme_dir):
        return ["default", "init"]
    themes = []
    for file_name in sorted(os.listdir(theme_dir)):
        if not file_name.endswith(".json"):
            continue
        name = os.path.splitext(file_name)[0]
        try:
            data = load_config(os.path.join(theme_dir, file_name))
        except Exception:
            continue
        if isinstance(data, dict) and data.get('themes') in ("default", "init"):
            themes.append(name)
    return themes or ["default", "init"]

def _apply_preset_theme(template_name: str, customize: bool):
    """复制所选模板到存档；customize=True 时改 themes 为 custom_* 并进入自定义模式"""
    if not os.path.exists(custom_dir):
        shutil.copy2(f"{root_path}/themes/{template_name}.json", custom_dir)
    if customize:
        data = load_config(custom_dir)
        # 基于存档内实际模板添加 custom_ 前缀（模板已存在时 selectbox 不可选，不能依赖 template_name）
        current = str(data.get('themes', '') or template_name)
        if not current.startswith('custom_'):
            data['themes'] = f"custom_{current}"
            save_config(custom_dir, data)
    st.session_state.preset_style = "自定义" if customize else template_name
    st.rerun()

def _delete_style_file():
    """删除存档样式文件，回到未应用模板状态"""
    if os.path.exists(custom_dir):
        os.remove(custom_dir)
    st.session_state.preset_style = "default"
    st.rerun()

available_themes = _list_available_themes()
has_style = os.path.exists(custom_dir)

# 模式以文件为准：themes 字段是唯一持久化的模式记录（custom_ 前缀 = 编辑解锁），
# session_state.preset_style 只是易失镜像，有两类失真场景：
# ① 重启/新会话后镜像丢失 → 自定义存档被误显示成「default 模板（只读预览）」，
#    且没有回到编辑模式的入口（只能删除模板，丢掉全部自定义参数）；
# ② 会话内更换存档 → 镜像还是上一个存档的模式。
# 这里每趟都从文件把模式恢复回来；读取失败维持原值，不做反向降级。
if has_style:
    try:
        _file_themes = str(load_config(custom_dir).get('themes', '') or '')
        if _file_themes.startswith('custom_'):
            _file_mode = "自定义"
        elif _file_themes in available_themes:
            _file_mode = _file_themes
        else:
            _file_mode = None
        if _file_mode and sel_preset_style != _file_mode:
            st.session_state.preset_style = _file_mode
            sel_preset_style = _file_mode
    except Exception:
        pass

if not has_style and sel_preset_style != "default":
    # 无样式文件时模式无意义，归位 default（与删除模板/清除配置的收尾一致，
    # 也修掉「上一个存档的自定义模式」残留到新存档的串档显示）
    st.session_state.preset_style = "default"
    sel_preset_style = "default"

is_custom = sel_preset_style == "自定义"

preset_col1, preset_col2, preset_col3 = st.columns([3, 2, 2])
with preset_col1:
    template_choice = st.selectbox(
        "选择要复制的预设模板", options=available_themes,
        key="preset_style_selector",
        help="""
default: 由 mai-gen 官方制作的默认模版\n
init: 由哔哩哔哩 @init_ 制作的 PPT 模版\n
其他选项: assets/themes/ 下内部 themes 为 default/init 的分享样式文件
        """ if not has_style else "❌ 当前已应用模板，无法更改（如需要，请点击「删除模板」后重新选择）",
        disabled=has_style
    )
    # 显示当前模式
    if is_custom:
        st.caption("当前：自定义模式（可编辑）")
    else:
        st.caption(f"当前：{sel_preset_style} 模板（只读预览）")

with preset_col2:
    if has_style and not is_custom:
        # 只读模式：col2 显示当前模式（应用模板，禁用），col3 变为删除模板
        st.button("应用模板", icon="✅️", use_container_width=True, type="primary", disabled=True,
                  help=f"当前已应用「{sel_preset_style}」模板（只读预览）")
    elif has_style and is_custom:
        # 自定义模式：col2 变为删除模板，col3 显示当前模式（自定义模板，禁用）
        delete_preset = st.button("删除模板", icon="🗑️", use_container_width=True,
                                  help="删除存档内的样式文件，回到未应用模板状态")
        if delete_preset:
            _delete_style_file()
    else:
        apply_preset = st.button("应用模板", icon="✅️", use_container_width=True, type="primary",
                                 help="将所选模板复制到存档（只读预览）")
        if apply_preset:
            _apply_preset_theme(template_choice, customize=False)

with preset_col3:
    if has_style and is_custom:
        st.button("自定义模板", icon="🎨", use_container_width=True, disabled=True,
                  help="当前已处于自定义模式（可编辑）")
    elif has_style and not is_custom:
        delete_preset = st.button("删除模板", icon="🗑️", use_container_width=True,
                                  help="删除存档内的样式文件，回到未应用模板状态")
        if delete_preset:
            _delete_style_file()
    else:
        apply_custom = st.button("自定义模板", icon="🎨", use_container_width=True,
                                 help="将所选模板复制到存档并开放编辑功能")
        if apply_custom:
            _apply_preset_theme(template_choice, customize=True)

# 先绑定：custom_data/themes 只在下面的存在性分支里赋值，却在文件末尾的编辑区
# 无条件使用（实测 10 处）——customization.json 不存在时旧写法是 UnboundLocalError。
custom_data: dict = {}
themes = ""
if os.path.exists(custom_dir):
    custom_data = load_config(custom_dir)
    themes = custom_data['themes']
    custom_col1, custom_col2 = st.columns(2)
    with custom_col1:
        # 背景素材上传区域（用于替换曲目背景图和难度框图像）
        with st.expander("前景素材", icon="🖼️"):
                tab_bg, tab_frames = st.tabs(["🎨 谱面确认框架", "🖼️ 难度框"])
                with tab_bg:
                    if themes in ("default", "custom_default"):
                        st.info("上传谱面确认框架（.png，分辨率 1920 × 1080，底图请勿包含 CN/Mate logo）")
                        
                        # 初始化状态
                        if "bg_image_upload_info" not in st.session_state:
                            st.session_state.bg_image_upload_info = None
                        
                        bg_image_name = VERSION_PANEL_IMAGE_NAME
                        bg_image_bak_name = f"{os.path.splitext(bg_image_name)[0]}-bak.png"
                        # 检查备份文件是否存在
                        bg_image_bak_path = os.path.join(
                            f"{image_root_path}/Base/content/default", bg_image_bak_name)
                        has_bg_image_backup = os.path.exists(bg_image_bak_path)
                        
                        # 显示当前图片信息
                        current_bg_image_path = os.path.join(
                            f"{image_root_path}/Base/content/default", bg_image_name)
                        if current_bg_image_path and os.path.exists(current_bg_image_path):
                            st.image(current_bg_image_path, caption="素材预览窗") # 添加窗口预览
                            bginfo_col1, bginfo_col2 = st.columns([.45, .55])
                            with bginfo_col1:
                                file_size = os.path.getsize(current_bg_image_path) / (1024 * 1024)  # MB
                                st.caption(f"当前使用 {bg_image_name} ({file_size:.2f} MB)")
                            with bginfo_col2:
                                # 显示备份文件信息（如果有）
                                if has_bg_image_backup:
                                    bak_size = os.path.getsize(bg_image_bak_path) / (1024 * 1024)  # MB
                                    st.caption(f"原始备份 {bg_image_bak_name} ({bak_size:.2f} MB)", help=f"如果自动还原失败，请手动复制 {bg_image_bak_name} 修改为 {bg_image_name} 还原")
                        
                        # 如果已经有上传信息，显示上传状态
                        if st.session_state.bg_image_upload_info:
                            bg_col1, bg_col2, bg_col3 = st.columns([1, .5, .5], vertical_alignment="center")
                            with bg_col1:
                                st.success(f"✅ 图片已更新为：{st.session_state.bg_image_upload_info['name']}")
                            with bg_col2:
                                if st.button("上传新图片", key="upload_new_bg_image", icon="📤", width='stretch'):
                                    st.session_state.bg_image_upload_info = None
                                    # 清掉上传控件残留的旧文件，避免弹回旧确认卡
                                    st.session_state.pop("bg_image_uploader", None)
                                    st.rerun()
                            with bg_col3:
                                # 只有存在备份文件时才显示还原按钮
                                if has_bg_image_backup:
                                    if st.button("还原图片", key="restore_bg_image", icon="🔄️", width='stretch'):
                                        try:
                                            # 还原操作：用备份文件替换当前文件
                                            if current_bg_image_path:
                                                # 原子恢复备份，失败时保留当前资源
                                                _atomic_restore_file(bg_image_bak_path, current_bg_image_path)
                                                st.toast("✅ 图片已还原为原始素材！", icon="✅")
                                                st.session_state.bg_image_upload_info = None
                                                st.session_state.pop("bg_image_uploader", None)
                                                st.rerun()
                                        except Exception as e:
                                            st.error(f"还原失败：{str(e)}", icon="❌")
                                else:
                                    st.button("还原背景图片", key="restore_bg_image_disabled", icon="🔄️", 
                                            width='stretch', disabled=True, 
                                            help="没有找到原始备份文件")
                        else:
                            # 显示文件上传器
                            bg_image_file = st.file_uploader(
                                "选择自定义背景图片", type="png",key="bg_image_uploader", disabled=sel_preset_style != "自定义", 
                                help="❌️ 仅自定义样式可修改" if sel_preset_style != "自定义" else f"将替换现有的 {bg_image_name} 文件（将应用到所有谱面确认）"
                            )
                            
                            # 如果选择了文件，显示文件信息和确认按钮
                            if bg_image_file is not None:
                                with st.container(border=True):
                                    st.write("**上传文件信息**")
                                    col1, col2 = st.columns(2)
                                    with col1:
                                        st.write(f"📁 文件名：{bg_image_file.name}")
                                        st.write(f"📊 大小：{bg_image_file.size / (1024 * 1024):.2f} MB")
                                    
                                    with col2:
                                        confirm_col1, confirm_col2 = st.columns(2)
                                        with confirm_col1:
                                            if st.button("确认替换", type="primary", key="confirm_bg_image", width='stretch'):
                                                if current_bg_image_path:
                                                    try:
                                                        # 备份当前文件（如果存在且没有备份）
                                                        if os.path.exists(current_bg_image_path) and not has_bg_image_backup:
                                                            shutil.copy2(current_bg_image_path, bg_image_bak_path)
                                                        
                                                        # 原子替换新文件，避免写入中断损坏旧资源
                                                        _atomic_replace_bytes(current_bg_image_path, bg_image_file.getbuffer())
                                                        
                                                        # 存储上传信息
                                                        st.session_state.bg_image_upload_info = {
                                                            "name": bg_image_file.name,
                                                            "size": bg_image_file.size
                                                        }
                                                        st.rerun()
                                                    except Exception as e:
                                                        st.error(f"替换失败：{str(e)}", icon="❌")
                                                else:
                                                    st.error("无法保存：未找到有效的图片路径", icon="❌")
                                        
                                        with confirm_col2:
                                            if st.button("取消", key="cancel_bg_image", width='stretch'):
                                                # 清除上传的文件状态
                                                st.session_state.pop("bg_image_uploader", None)
                                                st.rerun()
                    else:
                        st.error("init 样式的谱面确认框架与难度框合并，无法在此处修改。", icon="❌")
                
                with tab_frames:
                    st.info("上传难度框图像（.png，对应不同难度等级的边框）")
                    
                    # 难度等级选择
                    frame_levels = {
                        # "0": "BASIC",
                        "2": "EXPERT", 
                        "3": "MASTER",
                        "4": "ULTIMA"
                    }
                    
                    selected_level = st.selectbox(
                        "选择要替换的难度等级",
                        options=list(frame_levels.keys()),
                        format_func=lambda x: f"{frame_levels[x]} (等级 {x})",
                        help="选择要替换的难度边框图片"
                    )
                    
                    # 初始化状态
                    frame_state_key = f"frame_{selected_level}_upload_info"
                    if frame_state_key not in st.session_state:
                        st.session_state[frame_state_key] = None
                    
                    # 检查备份文件是否存在
                    # 先给空串再判：themes 是存档里的自由字段，出现没枚举的名字时
                    # 旧写法根本没绑定 frame_bak_path，下一行 os.path.exists 直接
                    # UnboundLocalError。空串=没有备份，语义与"该模板不存备份"一致。
                    frame_bak_path = ""
                    if themes in ("default", "custom_default"):
                        frame_bak_path = os.path.join(image_root_path, f"Frames/{selected_level}-bak.png")
                    elif themes in ("init", "custom_init"):
                        frame_bak_path = os.path.join(image_root_path, f"Base/content/init/{selected_level}-bak.png")
                    has_frame_backup = bool(frame_bak_path) and os.path.exists(frame_bak_path)
                    
                    # 显示当前图片信息
                    # 先绑定再分支：themes 是存档里的自由字段，出现没枚举的名字时
                    # 旧写法根本不绑定，下一行 `if current_frame_path and ...` 就崩
                    current_frame_path = ""
                    if themes in ("default", "custom_default"):
                        current_frame_path = os.path.join(image_root_path, f"Frames/{selected_level}.png")
                    elif themes in ("init", "custom_init"):
                        current_frame_path = os.path.join(image_root_path, f"Base/content/init/{selected_level}.png")
                    if current_frame_path and os.path.exists(current_frame_path):
                        st.image(current_frame_path, caption="素材预览窗")
                        frameinfo_col1, frameinfo_col2 = st.columns(2)
                        with frameinfo_col1:
                            file_size = os.path.getsize(current_frame_path) / 1024  # KB
                            st.caption(f"当前使用 {selected_level}.png ({file_size:.2f} KB)")
                        
                        with frameinfo_col2:
                            # 显示备份文件信息（如果有）
                            if has_frame_backup:
                                bak_size = os.path.getsize(frame_bak_path) / 1024  # KB
                                st.caption(f"原始备份 {selected_level}-bak.png ({bak_size:.2f} KB)", help="如果自动还原失败，请手动复制备份文件还原")
                    
                    # 如果已经有上传信息，显示上传状态
                    if st.session_state[frame_state_key]:
                        frame_col1, frame_col2, frame_col3 = st.columns([1, .5, .5], vertical_alignment="center")
                        with frame_col1:
                            st.success(f"{frame_levels[selected_level]} 边框已更新为：{st.session_state[frame_state_key]['name']}", icon="✅")
                        with frame_col2:
                            if st.button("上传新边框", key=f"upload_new_frame_{selected_level}", icon="📤", width='stretch'):
                                st.session_state[frame_state_key] = None
                                # 清掉上传控件残留的旧文件，避免弹回旧确认卡
                                st.session_state.pop(f"frame_uploader_{selected_level}", None)
                                st.rerun()
                        with frame_col3:
                            # 只有存在备份文件时才显示还原按钮
                            if has_frame_backup:
                                if st.button("还原边框图片", key=f"restore_frame_{selected_level}", icon="🔄️", width='stretch'):
                                    try:
                                        # 还原操作：用备份文件替换当前文件
                                        if current_frame_path:
                                            # 原子恢复备份，失败时保留当前资源
                                            _atomic_restore_file(frame_bak_path, current_frame_path)
                                            st.toast(f"✅ {frame_levels[selected_level]} 边框已还原为原始素材！", icon="✅")
                                            st.session_state[frame_state_key] = None
                                            st.session_state.pop(f"frame_uploader_{selected_level}", None)
                                            st.rerun()
                                    except Exception as e:
                                        st.error(f"还原失败：{str(e)}", icon="❌")
                            else:
                                st.button("还原边框图片", key=f"restore_frame_{selected_level}_disabled", icon="🔄️", 
                                        width='stretch', disabled=True, 
                                        help="没有找到原始备份文件")
                    else:
                        # 显示文件上传器
                        frame_file = st.file_uploader(
                            f"选择 {frame_levels[selected_level]} 边框", type="png",
                            key=f"frame_uploader_{selected_level}", disabled=sel_preset_style != "自定义",
                            help="❌️ 仅自定义样式可修改" if sel_preset_style != "自定义" else f"将替换现有的 {selected_level}.png 文件（{frame_levels[selected_level]} 难度边框）"
                        )
                        
                        # 如果选择了文件，显示文件信息和确认按钮
                        if frame_file is not None:
                            with st.container(border=True):
                                st.write("**上传文件信息**")
                                col1, col2 = st.columns(2)
                                with col1:
                                    st.write(f"📁 文件名：{frame_file.name}")
                                    st.write(f"📊 大小：{frame_file.size / 1024:.2f} KB")
                                
                                with col2:
                                    confirm_col1, confirm_col2 = st.columns(2)
                                    with confirm_col1:
                                        if st.button("确认替换", type="primary", key=f"confirm_frame_{selected_level}", width='stretch'):
                                            if current_frame_path:
                                                try:
                                                    # 备份当前文件（如果存在且没有备份）
                                                    if os.path.exists(current_frame_path) and not has_frame_backup:
                                                        shutil.copy2(current_frame_path, frame_bak_path)
                                                    
                                                    # 原子替换新文件，避免写入中断损坏旧资源
                                                    _atomic_replace_bytes(current_frame_path, frame_file.getbuffer())
                                                    
                                                    # 存储上传信息
                                                    st.session_state[frame_state_key] = {
                                                        "name": frame_file.name,
                                                        "size": frame_file.size
                                                    }
                                                    st.rerun()
                                                except Exception as e:
                                                    st.error(f"替换失败：{str(e)}", icon="❌")
                                            else:
                                                st.error("无法保存：未找到有效的图片路径", icon="❌")
                                    
                                    with confirm_col2:
                                        if st.button("取消", key=f"cancel_frame_{selected_level}", width='stretch'):
                                            # 清除上传的文件状态
                                            st.session_state.pop(f"frame_uploader_{selected_level}", None)
                                            st.rerun()

    with custom_col2:
        # 背景素材上传区域（用于替换）
        with st.expander("背景素材", icon="🪟"):
            tab_video, tab_audio = st.tabs(["🎬 背景视频", "🎵 背景音乐"])
            # 添加悬停效果CSS（和上面共用）
            with tab_video:
                st.info("上传视频背景素材（.mp4，分辨率推荐 1080p）", icon="ℹ️")
                st.warning("请不要上传过长过大的文件（> 1min | > 10MB），否则会导致生成时因内存不足直接失败", icon="⚠️")
                
                # 初始化状态
                if "video_upload_info" not in st.session_state:
                    st.session_state.video_upload_info = None
                
                # 检查备份文件是否存在
                # 取不到目录时给空串而不是 None：下游一律是 `if x and os.path.exists(x)`
                # 这种真值判断，"" 与 None 同为假值，行为不变，但类型收成 str
                # （实测这一处消掉 10 条静态报错）。
                video_bak_path = os.path.join(bgclips_path, "bg_bak.mp4") if bgclips_path else ""
                has_video_backup = os.path.exists(video_bak_path) if video_bak_path else False
                

                
                # 显示当前视频信息（始终显示）
                current_video_path = os.path.join(bgclips_path, "bg.mp4") if bgclips_path else ""

                # 显示背景视频的预览窗口：优先播当前使用的 bg.mp4（含替换后的版本），
                # 文件缺失时回退原始备份，两者都没有则提示而不是渲染空播放器
                if current_video_path and os.path.exists(current_video_path):
                    st.video(current_video_path, format="video/mp4", start_time=0, width=520)
                    st.caption("背景视频预览窗", text_alignment="center")
                elif has_video_backup:
                    st.video(video_bak_path, format="video/mp4", start_time=0, width=520)
                    st.caption("背景视频预览窗（当前 bg.mp4 缺失，预览的是原始备份）", text_alignment="center")
                else:
                    st.warning("未找到背景视频素材（bg.mp4 与备份均不存在），已跳过预览。", icon="⚠️")
                if current_video_path and os.path.exists(current_video_path):
                    bginfo_col1, bginfo_col2 = st.columns(2)
                    with bginfo_col1:
                        file_size = os.path.getsize(current_video_path) / (1024 * 1024)  # MB
                        st.caption(f"当前视频：bg.mp4 ({file_size:.2f} MB)")
                    
                    with bginfo_col2:
                        # 显示备份文件信息（如果有）
                        if has_video_backup:
                            bak_size = os.path.getsize(video_bak_path) / (1024 * 1024)  # MB
                            st.caption(f"原始备份：bg_bak.mp4 ({bak_size:.2f} MB)", help="如果自动还原失败，请手动复制 bg_bak.mp4 修改为 bg.mp4 还原")
                
                # 如果已经有上传信息，显示上传状态
                if st.session_state.video_upload_info:
                    bg_col1, bg_col2, bg_col3 = st.columns([1, .5, .5], vertical_alignment="center")
                    with bg_col1:
                        st.success(f"✅ 视频已更新为：{st.session_state.video_upload_info['name']}")
                    with bg_col2:
                        if st.button("上传新视频", key="upload_new_video", icon="📤", width='stretch'):
                            st.session_state.video_upload_info = None
                            # 清掉上传控件残留的旧文件，避免弹回旧确认卡
                            st.session_state.pop("bg_video_uploader", None)
                            st.rerun()
                    with bg_col3:
                        # 只有存在备份文件时才显示还原按钮
                        if has_video_backup:
                            if st.button("还原背景素材", key="restore_video", icon="🔄️", width='stretch'):
                                try:
                                    # 还原操作：用备份文件替换当前文件
                                    if current_video_path:
                                        # 原子恢复备份，失败时保留当前资源
                                        _atomic_restore_file(video_bak_path, current_video_path)
                                        st.toast("✅ 视频已还原为原始素材！", icon="✅")
                                        st.session_state.video_upload_info = None
                                        st.session_state.pop("bg_video_uploader", None)
                                        st.rerun()
                                except Exception as e:
                                    st.error(f"还原失败：{str(e)}", icon="❌")
                        else:
                            st.button("还原背景素材", key="restore_video_disabled", icon="🔄️", 
                                    width='stretch', disabled=True, 
                                    help="没有找到原始备份文件")
                else:
                    # 显示文件上传器
                    video_file = st.file_uploader(
                        "选择视频文件",
                        type="mp4", disabled=sel_preset_style != "自定义",
                        key="bg_video_uploader",
                        help="❌️ 仅自定义样式可修改" if sel_preset_style != "自定义" else "将替换现有的 bg.mp4 文件（将应用到整个分表视频）"
                    )
                    
                    # 如果选择了文件，显示文件信息和确认按钮
                    if video_file is not None:
                        with st.container(border=True):
                            st.write("**上传文件信息**")
                            col1, col2 = st.columns(2)
                            with col1:
                                st.write(f"📁 文件名：{video_file.name}")
                                st.write(f"📊 大小：{video_file.size / (1024 * 1024):.2f} MB")
                            
                            with col2:
                                confirm_col1, confirm_col2 = st.columns(2)
                                with confirm_col1:
                                    if st.button("确认替换", type="primary", key="confirm_video", width='stretch'):
                                        if bgclips_path and current_video_path:
                                            try:
                                                # 备份当前文件（如果存在且没有备份）
                                                if os.path.exists(current_video_path) and not has_video_backup:
                                                    shutil.copy2(current_video_path, video_bak_path)
                                                
                                                # 原子替换新文件，避免写入中断损坏旧资源
                                                _atomic_replace_bytes(current_video_path, video_file.getbuffer())
                                                
                                                # 存储上传信息
                                                st.session_state.video_upload_info = {
                                                    "name": video_file.name,
                                                    "size": video_file.size
                                                }
                                                st.rerun()
                                            except Exception as e:
                                                st.error(f"替换失败：{str(e)}", icon="❌")
                                        else:
                                            st.error("无法保存：未找到有效的存档路径", icon="❌")
                                
                                with confirm_col2:
                                    if st.button("取消", key="cancel_video", width='stretch'):
                                        # 清除上传的文件状态
                                        st.session_state.pop("bg_video_uploader", None)
                                        st.rerun()

            with tab_audio:
                st.info("上传背景音乐（.mp3 格式）")
                
                # 初始化状态
                if "audio_upload_info" not in st.session_state:
                    st.session_state.audio_upload_info = None
                
                # 检查备份文件是否存在
                audio_bak_path = os.path.join(audios_path, "bgm_bak.mp3") if audios_path else ""
                has_audio_backup = os.path.exists(audio_bak_path) if audio_bak_path else False
                

                
                # 显示当前音频信息（始终显示）
                current_audio_path = os.path.join(audios_path, "bgm.mp3") if audios_path else ""

                # 显示音频试听条：优先播当前使用的 bgm.mp3（含替换后的版本），
                # 文件缺失时回退原始备份，两者都没有则提示而不是渲染空播放器
                if current_audio_path and os.path.exists(current_audio_path):
                    st.audio(current_audio_path, format="audio/mp3", start_time=0)
                    st.caption("背景音乐试听", text_alignment="center")
                elif has_audio_backup:
                    st.audio(audio_bak_path, format="audio/mp3", start_time=0)
                    st.caption("背景音乐试听（当前 bgm.mp3 缺失，试听的是原始备份）", text_alignment="center")
                else:
                    st.warning("未找到背景音乐素材（bgm.mp3 与备份均不存在），已跳过试听。", icon="⚠️")
                if current_audio_path and os.path.exists(current_audio_path):
                    bgminfo_col1, bgminfo_col2 = st.columns(2)
                    with bgminfo_col1:
                        file_size = os.path.getsize(current_audio_path) / (1024 * 1024)  # MB
                        st.caption(f"当前音频：bgm.mp3 ({file_size:.2f} MB)")
                    
                    with bgminfo_col2:
                        # 显示备份文件信息（如果有）
                        if has_audio_backup:
                            bak_size = os.path.getsize(audio_bak_path) / (1024 * 1024)  # MB
                            st.caption(f"原始备份：bgm_bak.mp3 ({bak_size:.2f} MB)", help="如果自动还原失败，请手动复制 bgm_bak.mp3 修改为 bgm.mp3 还原")
                
                # 如果已经有上传信息，显示上传状态
                if st.session_state.audio_upload_info:
                    bgm_col1, bgm_col2, bgm_col3 = st.columns([1, .5, .5], vertical_alignment="center")
                    with bgm_col1:
                        st.success(f"✅ 音频已更新为：{st.session_state.audio_upload_info['name']}")
                    with bgm_col2:
                        if st.button("上传新音频", key="upload_new_audio", icon="📤", width='stretch'):
                            st.session_state.audio_upload_info = None
                            # 清掉上传控件残留的旧文件，避免弹回旧确认卡
                            st.session_state.pop("bgm_audio_uploader", None)
                            st.rerun()
                    with bgm_col3:
                        # 只有存在备份文件时才显示还原按钮
                        if has_audio_backup:
                            if st.button("还原背景音乐", key="restore_audio", icon="🔄️", width='stretch', help="如果自动还原失败，请手动复制 bgm_bak.mp4 修改为 bgm.mp4 还原"):
                                try:
                                    # 还原操作
                                    if current_audio_path:
                                        # 原子恢复备份，失败时保留当前资源
                                        _atomic_restore_file(audio_bak_path, current_audio_path)
                                        st.toast("✅ 音频已还原为原始素材！", icon="✅")
                                        st.session_state.audio_upload_info = None
                                        st.session_state.pop("bgm_audio_uploader", None)
                                        st.rerun()
                                except Exception as e:
                                    st.error(f"还原失败：{str(e)}", icon="❌")
                        else:
                            st.button("还原背景音乐", key="restore_audio_disabled", icon="🔄️", 
                                    width='stretch', disabled=True,
                                    help="没有找到原始备份文件")
                else:
                    # 显示文件上传器
                    audio_file = st.file_uploader(
                        "选择音频文件",
                        type="mp3", disabled=sel_preset_style != "自定义",
                        key="bgm_audio_uploader",
                        help="❌️ 仅自定义样式可修改" if sel_preset_style != "自定义" else "将替换现有的 bgm.mp3 文件（只影响开头结尾）"
                    )
                    
                    # 如果选择了文件，显示文件信息和确认按钮
                    if audio_file is not None:
                        with st.container(border=True):
                            st.write("**上传文件信息**")
                            col1, col2 = st.columns(2)
                            with col1:
                                st.write(f"📁 文件名：{audio_file.name}")
                                st.write(f"📊 大小：{audio_file.size / (1024 * 1024):.2f} MB")
                            
                            with col2:
                                confirm_col1, confirm_col2 = st.columns(2)
                                with confirm_col1:
                                    if st.button("确认替换", type="primary", key="confirm_audio", width='stretch'):
                                        if audios_path and current_audio_path:
                                            try:
                                                # 备份当前文件（如果存在且没有备份）
                                                if os.path.exists(current_audio_path) and not has_audio_backup:
                                                    shutil.copy2(current_audio_path, audio_bak_path)
                                                
                                                # 原子替换新文件，避免写入中断损坏旧资源
                                                _atomic_replace_bytes(current_audio_path, audio_file.getbuffer())
                                                
                                                # 存储上传信息
                                                st.session_state.audio_upload_info = {
                                                    "name": audio_file.name,
                                                    "size": audio_file.size
                                                }
                                                st.rerun()
                                            except Exception as e:
                                                st.error(f"替换失败：{str(e)}", icon="❌")
                                        else:
                                            st.error("无法保存：未找到有效的存档路径", icon="❌")
                                
                                with confirm_col2:
                                    if st.button("取消", key="cancel_audio", width='stretch'):
                                        # 清除上传的文件状态
                                        st.session_state.pop("bgm_audio_uploader", None)
                                        st.rerun()

# 递归处理坐标输入框
def render_coordinates(key_prefix, data, base_path="", name_mapping=None, use_expander=True):
    """
    递归处理坐标输入框
    Args:
        key_prefix: 基础路径前缀（如 "position"）
        data: 要处理的JSON数据
        base_path: 当前处理的路径（用于生成唯一key）
        name_mapping: 键名到显示名称的映射字典
        use_expander: 是否对当前层的字典使用expander（默认为True）
    """
    if name_mapping is None:
        name_mapping = {}
    
    idx = 0
    for key, value in data.items():
        # 构建当前路径
        current_path = f"{base_path}.{key}" if base_path else key
        # 构建唯一key（包含基础前缀）
        unique_key = f"{key_prefix}.{current_path}" if key_prefix else current_path
        
        # 获取显示名称（如果有映射则使用映射，否则使用原键名）
        display_name = name_mapping.get(key, key)
        
        if isinstance(value, list) and len(value) == 2:  # 处理坐标 [x, y]
            # 判断是否为浮点数（比例系数）
            is_ratio_x = isinstance(value[0], float) and not value[0].is_integer()
            is_ratio_y = isinstance(value[1], float) and not value[1].is_integer()
            is_ratio = is_ratio_x or is_ratio_y
            
            title, col1, col2 = st.columns(3, vertical_alignment="center")
            
            with title:
                st.header(display_name)  # 使用显示名称
            with col1:
                # 检查原始值是否为整数，或者浮点数是否等于整数
                original_x = value[0]
                is_int_x = isinstance(original_x, int) or (isinstance(original_x, float) and original_x.is_integer())
                
                # 根据数据类型设置标签
                x_label = "X 比例系数" if is_ratio else "X 坐标(px)"
                x = st.number_input(
                    x_label, disabled=sel_preset_style != "自定义",
                    value=original_x, help="❌️ 仅自定义样式可修改" if sel_preset_style != "自定义" else None,
                    step=1 if is_int_x else 0.1,
                    format="%d" if is_int_x else "%f",
                    key=f"{unique_key}_x",
                )
            with col2:
                # 检查原始值是否为整数，或者浮点数是否等于整数
                original_y = value[1]
                is_int_y = isinstance(original_y, int) or (isinstance(original_y, float) and original_y.is_integer())
                
                # 根据数据类型设置标签
                y_label = "Y 比例系数" if is_ratio else "Y 坐标(px)"
                y = st.number_input(
                    y_label, disabled=sel_preset_style != "自定义",
                    value=original_y, help="❌️ 仅自定义样式可修改" if sel_preset_style != "自定义" else None,
                    step=1 if is_int_y else 0.1,
                    format="%d" if is_int_y else "%f",
                    key=f"{unique_key}_y",
                )
            
            # 根据原始数据类型决定返回整数还是浮点数
            if is_int_x and is_int_y:
                data[key] = [int(x), int(y)]
            else:
                data[key] = [float(x), float(y)]
                
            idx += 1
        
        elif isinstance(value, dict):  # 处理嵌套字典
            # 判断是否使用expander
            if use_expander:
                with st.expander(f"{display_name}"):
                    # 对下一级决定是否使用expander
                    # level 下面的 integer、current、next 可能也需要expander？根据需求调整
                    next_use_expander = key == "level"  # 如果是level，则它的子项也使用expander
                    render_coordinates(key_prefix, value, base_path=current_path, 
                                    name_mapping=name_mapping, use_expander=next_use_expander)
            else:
                # 不使用expander，直接渲染内容
                render_coordinates(key_prefix, value, base_path=current_path, 
                                name_mapping=name_mapping, use_expander=True)  # 内层默认使用expander

# 在文件开头添加通用配置渲染函数
def render_simple_config(data, config_type, display_names, columns_per_row=4, sel_preset_style=None):
    """
    渲染配置项（支持颜色、大小、宽度、对齐等）
    
    Args:
        data: 配置数据字典（支持嵌套结构）
        config_type: 配置类型 ('color', 'size', 'maxWidth', 'align')
        display_names: 键名到显示名称的映射字典
        columns_per_row: 每行显示的列数
        sel_preset_style: 当前选中的样式（用于判断是否可编辑）
    """
    # 配置类型信息
    config_info = {
        'color': {
            "name": "颜色配置",
            'info': "调整字体颜色",
            'help': "❌️ 仅自定义样式可修改",
            'widget': 'color_picker',
            'params': {}
        },
        'size': {
            "name": "字体大小配置",
            'info': "调整字体大小（单位：像素）",
            'help': "❌️ 仅自定义样式可修改",
            'widget': 'number_input',
            'params': {'min_value': 1, 'step': 1}
        },
        'maxWidth': {
            "name": "最大宽度配置",
            'info': "调整最大宽度（单位：像素）",
            'help': "❌️ 仅自定义样式可修改",
            'widget': 'number_input',
            'params': {'min_value': 1, 'step': 1}
        },
        'align': {
            "name": "对齐方式配置",
            'info': "调整文本对齐方式",
            'help': "❌️ 仅自定义样式可修改",
            'widget': 'selectbox',
            'params': {'options': ["left", "center", "right"]}
        }
    }
    
    info = config_info[config_type]
    is_color_config = config_type == 'color'
    
    # 收集所有配置项（支持嵌套结构）
    def collect_items(data, prefix="", items=None):
        """递归收集配置项"""
        if items is None:
            items = []
        
        for key, value in data.items():
            if isinstance(value, dict) and is_color_config:
                # 只有颜色配置需要递归处理嵌套字典
                collect_items(value, f"{prefix}{key}.", items)
            elif not isinstance(value, dict):  # 非字典类型作为配置项
                display_name = display_names.get(key, key)
                items.append({
                    'path': prefix + key,
                    'display': display_name,
                    'value': value,
                    'key_parts': key  # 用于非嵌套结构
                })
            elif not is_color_config:
                # 非颜色配置但遇到字典（不应该发生，但做个保护）
                collect_items(value, f"{prefix}{key}.", items)
        
        return items
    
    # 收集配置项
    config_items = collect_items(data)
    
    if not config_items:
        return
    
    # 使用expander和列布局
    with st.expander(f"{info['name']}"):
        st.info(info['info'])
        
        # 计算行数和列布局
        rows = (len(config_items) + columns_per_row - 1) // columns_per_row
        
        for row_idx in range(rows):
            cols = st.columns(columns_per_row)
            start_idx = row_idx * columns_per_row
            end_idx = min(start_idx + columns_per_row, len(config_items))
            
            for col_idx, item in enumerate(config_items[start_idx:end_idx]):
                with cols[col_idx]:
                    # 根据配置类型渲染不同的控件
                    if info['widget'] == 'color_picker':
                        # 颜色选择器
                        hex_color = f"#{item['value'][0]:02x}{item['value'][1]:02x}{item['value'][2]:02x}"
                        new_value_hex = st.color_picker(
                            item['display'],
                            hex_color,
                            key=f"color_{item['path'].replace('.', '_')}",
                            disabled=sel_preset_style != "自定义",
                            help=info['help']
                        )
                        
                        if new_value_hex:
                            # 转换回RGB
                            new_value = [
                                int(new_value_hex[1:3], 16),
                                int(new_value_hex[3:5], 16),
                                int(new_value_hex[5:7], 16)
                            ]
                            
                            # 更新原始数据（支持嵌套路径）
                            if '.' in item['path']:
                                parts = item['path'].split('.')
                                target = data
                                for part in parts[:-1]:
                                    target = target[part]
                                target[parts[-1]] = new_value
                            else:
                                data[item['path']] = new_value
                    
                    elif info['widget'] == 'number_input':
                        # 数字输入框
                        new_value = st.number_input(
                            item['display'],
                            value=item['value'],
                            key=f"{config_type}_{item['key_parts']}",
                            disabled=sel_preset_style != "自定义",
                            help=info['help'],
                            **info['params']
                        )
                        # 更新数据
                        data[item['key_parts']] = new_value
                    
                    elif info['widget'] == 'selectbox':
                        # 下拉选择框
                        options = info['params']['options']
                        current_index = options.index(item['value']) if item['value'] in options else 0
                        new_value = st.selectbox(
                            item['display'],
                            options,
                            index=current_index,
                            key=f"{config_type}_{item['key_parts']}",
                            disabled=sel_preset_style != "自定义",
                            help=info['help']
                        )
                        # 更新数据
                        data[item['key_parts']] = new_value

if os.path.exists(current_paths['custom_style']):
    # 在调用时指定要解析的标签和名称映射
    with st.expander("画面参数", icon="📝"):
        # 定义名称映射
        image_name_mapping = {
            "frame": "难度边框",
            "level": "等级信息",
            "integer": "整数等级",
            "current": "当前等级",
            "next": "下版本等级",
            "score": "分数",
            "rating": "定数",
            "combo": "连击数",
            "chain": "Chain 数",
            "title": "曲名",
            "artist": "艺术家",
            "bestNum": "Best 序号",
            "playCount": "游玩次数",
            "base": "背景位置",
            "text": "文本位置",
            "combined": "角标位置"  # init 模板特有
        }
        
        image_data = custom_data["position"]["image"]
        # 设置 use_expander=False 让 image 本身不使用 expander
        with st.expander("坐标设置"):
            render_coordinates("image", custom_data["position"]["image"], name_mapping=image_name_mapping, use_expander=False)
        
        display_names = {
            "title": "曲名",
            "artist": "曲师",
            "bestNum": "Best 序号",
            "playCount": "游玩次数",
            "level": "等级",
            "integer": "等级（整数）",
            "current": "当前版本等级",
            "next": "下版本等级",
            "rating": "Rating",
            "score": "得分",
            "number": "序号",
            "prefix": "前缀（角标）",
            "badgeWidth": "徽章宽度",
            "badgeHeight": "徽章高度"
        }
        
        size_data = custom_data['size']
        render_simple_config(size_data, 'size', display_names, columns_per_row=len(size_data), sel_preset_style=sel_preset_style)

        # 颜色配置：两种模板均支持（早期版本 default 模板同样显示颜色编辑）
        color_data = custom_data['color']
        render_simple_config(color_data, 'color', display_names, columns_per_row=len(color_data), sel_preset_style=sel_preset_style)

        # maxWidth 仅 default 系列模板包含（init 模板无此配置项）
        if themes in ("default", "custom_default"):
            width_data = custom_data['maxWidth']
            render_simple_config(width_data, 'maxWidth', display_names, columns_per_row=len(width_data), sel_preset_style=sel_preset_style)
        else:
            st.error("init 模版中未使用 maxWidth 配置项，已跳过", icon="❌️")

        align_data = custom_data["align"]
        render_simple_config(align_data, 'align', display_names, columns_per_row=len(align_data), sel_preset_style=sel_preset_style)
        
    col1, col2, col3, col4 = st.columns(4, vertical_alignment="center")
    with col1:
        if st.button("保存所有修改", icon="💾", width='stretch', disabled=sel_preset_style != "自定义"):
            try:
                # 保存新配置
                save_config(custom_dir, custom_data)
                
                st.toast("配置保存成功！", icon="✅")
                st.balloons()
                
            except Exception as e:
                st.error(f"保存失败：{str(e)}", icon="❌")

    with col2:
        if st.button("清除配置数据", icon="🔄", width='stretch', help="将删除您的 customization.json 文件"):
            if os.path.exists(current_paths['custom_style']):
                os.remove(current_paths['custom_style'])
            # 重置模式标记，避免下次进入仍停留在"自定义"状态
            st.session_state.preset_style = "default"
            st.toast("样式配置文件已删除，正在重载页面", icon="❗")
            time.sleep(3)
            st.rerun()
    with col3:
        if st.button("刷新坐标数据", width='stretch', icon="🔄"):
            try:
                # 1. 清理所有相关的 session_state 键（这些是输入框存储的值）
                keys_to_clear = []
                for key in st.session_state.keys():
                    # 找出所有坐标相关的输入框键
                    # str(...) 是因为 streamlit 把 keys() 的返回写成 Key 而不是 str，
                    # Pylance 自带的引擎会在 `x in key` 上报"str 不在 Key 里"；运行时
                    # 这些键本来就是字符串（今天这句能跑就说明没有非 str 的键），包一层
                    # str 是空操作，只为把类型说清。
                    if any(x in str(key) for x in ['_x', '_y', 'image.']):
                        keys_to_clear.append(key)
                
                # 删除这些键
                for key in keys_to_clear:
                    del st.session_state[key]
                
                # 2. 重新读取配置文件
                fresh_data = load_config(current_paths['custom_style'])
                
                # 3. 清空并更新 custom_data
                custom_data.clear()
                if fresh_data and 'position' in fresh_data:
                    custom_data.update(fresh_data)
                    st.toast("坐标数据已刷新！", icon="✅")
                else:
                    st.toast("配置文件格式错误", icon="❌")
                
                time.sleep(3)
                # 4. 强制重新渲染页面
                st.rerun()
                
            except Exception as e:
                st.error(f"刷新失败：{str(e)}", icon="❌")
        
    with col4:
        preview_btn = st.button("生成预览图", type="primary", help="⚠️ 修改配置后，需要先保存，再重新生成 Best50 图像才能看到效果", width='stretch', icon="🖼️")

        # test_str = """
        # 啊🤪～啊🤪～啊咦😬啊咦😬啊→啊↑啊↓😨啊😰～嗯💥哎哎🤗哎哦哎嗯😋～哦哎🥳爱爱爱爱爱😍
        # 啊🤪～啊🤪～啊咦😬啊咦😬啊→啊↑啊↓😨啊😰～嗯💥嗯嗯👿滴嘚滴嘚😈唔😱嘟⬅️嘟↖️嘟⬆️嘟↗️嘟➡️嘟↘️嘟⬇️
        # """
    def update_preview_image(placeholder):
        b50_datas = load_config(current_paths['data_file'])
        # generate_single_image(b50_datas[0], custom_data, thumbnails_dir, "BEST", 1)
        try:
            generate_single_image(b50_datas[0], custom_data, thumbnails_dir)
        except Exception as e:
            # 失败时不落盘，此时不能再 st.image —— 目录里可能还留着上一次的预览图
            with placeholder:
                st.error(f"预览图生成失败：{e}", icon="❌")
            return
        with placeholder:
            st.image(f"{thumbnails_dir}/BEST_1.png")

    if preview_btn:
        preview_image_placeholder = st.expander("预览图", expanded=True)
        update_preview_image(preview_image_placeholder)

else:
    st.error("未找到自定义样式文件", icon="❌️")

# 使用说明
st.divider()
st.info("""
**使用说明**:
1. 当前页面显示已应用的视频样式效果
2. 点击"编辑样式配置"可以修改样式设置
3. 使用"刷新预览"更新预览图像
4. 样式更改后需要在视频生成页面重新生成才能生效
""")

# 页面导航
# st.divider()
col_nav1, col_nav2 = st.columns(2)
with col_nav1:
    if st.button("⬅️ 返回首页", width='stretch'):
        st.switch_page("st_pages/0_homepage.py")

with col_nav2:
    if st.button("🎬 继续视频生成", width='stretch'):
        # 根据当前流程决定跳转到哪个页面
        if st.session_state.get('data_updated_step1', False):
            st.switch_page("st_pages/Generate_Pic_Resources.py")
        else:
            st.switch_page("st_pages/1_Setup_Achivments.py")