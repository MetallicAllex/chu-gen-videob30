"""
QuadAccel.py - Quadrants GPU 合成计算核心

由 utils/Taichi/TaichiAccel.py 移植而来（Taichi → Quadrants）。
提供逐像素并行的图像合成 kernel 与 FrameCompositor，供 QuadRenderer 调用。

与 Taichi 版的关键差异：
1. 后端初始化按 qd.gpu → Vulkan → CPU 自动回退（QUAD_DEVICE 可覆盖），不再有 Taichi 的
   _TaichiWorkerThread / _submit_to_worker；但 GPU 上下文仍有线程亲和性，由 SafeRender
   的常驻渲染线程统一承载（见下一条）。Windows 构建实测 qd.gpu 只会选 CUDA，无 CUDA
   设备时直接抛 CUDA_ERROR_NO_DEVICE，不会自动改选 Vulkan，所以 Vulkan 必须显式 init；
   macOS/Linux 上 qd.gpu 可能落到 Metal/AMDGPU（未实测）。
2. Quadrants 要求 **kernel 编译与执行在同一个线程**（参见 quad-docs/user_guide/quirks.md
   与参考实现 utils/Quadrants/score_material_generator-quad.py）。实际承载它的是
   SafeRender 的**常驻渲染线程**（不是进程主线程）：init_quad() 就在该线程里执行，并在
   其中做 _warmup_kernels() 预编译；之后解码/编码子线程只碰 cv2 与管道，不碰 kernel。
3. kernel 图像参数统一用 qd.types.NDArray[dtype, ndim] + qd.ndarray 设备缓冲
   （对应 Taichi 的 ti.types.ndarray），而非 qd.field。原因：ndarray 仅按
   dtype+ndim 绑定 kernel，**更换/新建缓冲（如每片段不同尺寸的谱面帧）不会触发
   重编译**；field 则会按 shape 重编译，多片段渲染会造成重编译风暴。
   参见 quad-docs/user_guide/tensor_types.md。

帧数据约定（与 Taichi 版一致）：
- 视频/背景/谱面帧：RGB (H, W, 3) uint8
- 叠加层（成绩板/底板）：RGBA (H, W, 4) uint8，alpha 在 host 端拆为独立 2D mask
- bg_brightness：0~1 系数，在 FrameCompositor 内换算为 0~255 的**加性偏移**
"""

# Quadrants 的两个模式在静态分析下不可建模，只按规则关闭这三族（不是整文件放行）：
#   reportPossiblyUnboundVariable —— 文件头是 `try: import quadrants as qd
#     / except ImportError: QUAD_AVAILABLE = False` 的可选依赖守卫，于是 qd 在每个用到
#     它的行都"可能未绑定"。实测本文件这 248 条**全部落在 qd 这一个名字上**，且运行时
#     由 is_available() 挡住，不会真的解引用未绑定的 qd。
#   reportCallIssue / reportGeneralTypeIssues —— `@qd.kernel(fastcache=True)` 的装饰器
#     重载，以及 `qd.types.NDArray[qd.u8, 3]` 这种"下标当类型注解"的写法，pyright 一律
#     判不合法（Expected class but received "DataTypeCxx"），本文件 33 条全是这一类。
# 标注真写错的那类（`= None` 的参数、Optional 成员访问）不在关闭范围内，照常报。
# pyright: reportPossiblyUnboundVariable=false, reportCallIssue=false, reportGeneralTypeIssues=false

import os
import time
from typing import Optional, Tuple

import cv2
import numpy as np

try:
    import quadrants as qd
    QUAD_AVAILABLE = True
except ImportError:
    QUAD_AVAILABLE = False

_quad_initialized = False
_quad_available = False
_quad_backend = ''   # 'cuda' | 'metal' | 'vulkan' | 'amdgpu' | 'cpu' | ''：init_quad 实际后端


if QUAD_AVAILABLE:
    @qd.dataclass
    class _CompositeGeometry:
        """合成几何参数（host 端结构，不改变 kernel ABI）。

        记录输出尺寸与谱面摆放位置，替代散落在 __init__ 里的多个标量属性；
        将来若要把几何打包进 kernel 参数，可直接作为一个 qd.dataclass 传入。
        """
        out_w: qd.i32
        out_h: qd.i32
        chart_x: qd.i32
        chart_y: qd.i32

    @qd.kernel(fastcache=True)
    def _blend_probe_kernel(
        out: qd.types.NDArray[qd.u8, 3],
        geometry: _CompositeGeometry,
        brightness: qd.f32,
    ):
        """几何 dataclass 作为 kernel 参数的用法演示（用极小缓冲验证）。

        证明 _CompositeGeometry 可作为 kernel 参数直接传入——字段按值展开，
        零运行时开销；这是 dataclass 相对长参数列表的实际价值。
        """
        for i, j in qd.ndrange(geometry.out_h, geometry.out_w):
            out[i, j, 0] = qd.cast(qd.min(qd.max(brightness, 0.0), 255.0), qd.u8)
            out[i, j, 1] = qd.cast(geometry.chart_x, qd.u8)
            out[i, j, 2] = qd.cast(geometry.chart_y, qd.u8)


# ============================================================================
# 初始化与可用性
# ============================================================================

def _backend_name(arch) -> str:
    """把 qd.init 的后端选择映射成可展示、可判断的名字。

    Windows 构建实测 qd.gpu 只会落到 CUDA：没有 CUDA 设备时它直接抛
    CUDA_ERROR_NO_DEVICE，不会自动改选 Vulkan。所以回退链里每个候选
    后端都必须显式调用，后端名也要分别记账——界面不能把 Metal/AMDGPU/
    Vulkan/CPU 统称 CUDA 或 GPU。qd.gpu 是包含 Metal/AMDGPU 的自适应列表，
    这两个平台后端也必须能单独识别。
    """
    if arch is qd.cpu:
        return 'cpu'
    if arch is qd.vulkan:
        return 'vulkan'
    if arch is qd.metal:
        return 'metal'
    if arch is qd.amdgpu:
        return 'amdgpu'
    return 'cuda'   # qd.gpu / qd.cuda


def _safe_reset():
    """丢弃当前半初始化的运行时；失败只记录，不打断回退链。"""
    global _quad_backend
    _quad_backend = ''
    try:
        qd.reset()
    except Exception as e:
        print(f"[QuadAccel] qd.reset() 异常（忽略，继续回退）: {e}")


def _actual_backend_name(fallback: str) -> str:
    """以 qd.cfg.arch 为准返回实际后端名；读不到时用 fallback。

    qd.init 带 adaptive arch select：请求的后端不可用时它会**静默回退 CPU**
    （实测 Vulkan loader 不可用时会打印 "falling back to CPU" 而不抛异常）。
    只看入参会把 CPU 记账成 vulkan，页面又会把按钮亮成 GPU。
    """
    try:
        cfg = qd.cfg
        if cfg is None:
            return fallback
        actual = str(cfg.arch).lower()
    except Exception:
        return fallback
    if 'vulkan' in actual:
        return 'vulkan'
    if 'cuda' in actual:
        return 'cuda'
    if 'metal' in actual:
        return 'metal'
    if 'amdgpu' in actual:
        return 'amdgpu'
    if 'x64' in actual or 'arm64' in actual or 'cpu' in actual:
        return 'cpu'
    return fallback


def _try_init_backend(arch) -> str:
    """在指定后端上完成 init + kernel 预热；返回实际后端名，失败返回 ''。

    必须由调用线程完成 init 与 warmup（Quadrants 要求编译与执行同线程），
    所以本函数只由 init_quad 在常驻渲染线程里调用。失败时复位运行时，便于
    换下一个后端。
    """
    global _quad_backend
    name = _backend_name(arch)
    try:
        qd.init(arch=arch)
    except Exception as e:
        print(f"[QuadAccel] {name} 后端初始化失败：{e}")
        _safe_reset()
        return ''
    try:
        _warmup_kernels()
    except Exception as e:
        print(f"[QuadAccel] {name} 后端 kernel 预编译失败：{e}")
        _safe_reset()
        return ''
    _quad_backend = _actual_backend_name(name)
    return _quad_backend


def init_quad(arch=None) -> bool:
    """惰性初始化 Quadrants（必须在**实际使用它的那个线程**调用，会触发 kernel 预编译）。

    SafeRender 把它放在常驻渲染线程里，所以这里的"调用线程"是渲染线程而非进程主线程；
    Streamlit 脚本线程绝不能调用（上下文会建在错误的线程上）。

    Args:
        arch: 显式指定后端（qd.gpu / qd.cuda / qd.metal / qd.vulkan / qd.amdgpu / qd.cpu ...）。
              显式指定时只尝试该后端，失败即返回 False（探针/测试用）。
              为 None 时按环境变量 QUAD_DEVICE 选择：
                auto / gpu（默认）→ qd.gpu → Vulkan → CPU
                vulkan            → Vulkan → CPU
                cuda              → 只尝试 CUDA
                cpu               → 只尝试 CPU
              qd.gpu 是 [CUDA, Metal, Vulkan, AMDGPU] 自适应列表；Windows 构建实测
              它不会自动回退到 Vulkan（无 CUDA 设备时 CUDA_ERROR_NO_DEVICE 直接抛错），
              所以链里仍显式列 Vulkan。macOS/Linux 上能否落到 Metal/AMDGPU 未实测。

    Returns:
        bool: 初始化是否成功（成功后 is_available() 为 True）。
    """
    global _quad_initialized, _quad_available, _quad_backend
    if _quad_initialized:
        return _quad_available
    if not QUAD_AVAILABLE:
        print("[QuadAccel] quadrants 未安装，GPU 加速不可用")
        _quad_available = False
        return False

    if arch is not None:
        candidates = [arch]
    else:
        device = (os.environ.get("QUAD_DEVICE") or "auto").strip().lower()
        if device == "cpu":
            candidates = [qd.cpu]
        elif device in ("vulkan", "vk"):
            candidates = [qd.vulkan, qd.cpu]
        elif device == "cuda":
            candidates = [qd.cuda]
        elif device in ("auto", "gpu", ""):
            candidates = [qd.gpu, qd.vulkan, qd.cpu]
        else:
            print(f"[QuadAccel] 未知的 QUAD_DEVICE={device!r}，按 auto（qd.gpu → Vulkan → CPU）处理")
            candidates = [qd.gpu, qd.vulkan, qd.cpu]

    for index, candidate in enumerate(candidates):
        requested = _backend_name(candidate)
        actual = _try_init_backend(candidate)
        if actual and actual == 'cpu' and requested != 'cpu':
            # qd.init 的 adaptive arch select 会把不可用的 GPU 后端静默降级到 CPU。
            # 链中间出现这种降级时不能停：继续试后面的候选，CPU 只由链尾的
            # qd.cpu 显式接手（否则 auto 链会错过实际可用的 Vulkan）。
            print(f"[QuadAccel] 请求的 {requested} 实际落在 CPU 后端，继续尝试后续候选")
            _safe_reset()
            actual = ''
        if actual:
            _quad_initialized = True
            _quad_available = True
            print(f"[QuadAccel] 初始化完成，当前后端：{_quad_backend}")
            return True
        if index + 1 < len(candidates):
            print(f"[QuadAccel] 回退到下一个后端：{_backend_name(candidates[index + 1])}")

    _quad_backend = ''
    _quad_available = False
    return False


def is_available() -> bool:
    return QUAD_AVAILABLE and _quad_initialized and _quad_available


def quad_backend() -> str:
    """Quadrants 运行时实际落在哪个后端：'cuda' / 'metal' / 'vulkan' / 'amdgpu' / 'cpu' / ''。

    qd.gpu 不可用时 init_quad 会先尝试 Vulkan，再回退 `qd.cpu`——GPU 后端和 CPU
    必须按真实值分开说，否则状态条会写着「渲染片段（GPU）」而全场在 CPU 上跑
    （实测：独显休眠后就是这个状态）。
    """
    return _quad_backend


def is_context_error(text: str) -> bool:
    """判断错误文本是否属于 GPU 上下文级故障（CUDA / Vulkan）。

    这类故障（驱动重置 / TDR / 运行时内部错误）的特征是：上下文一旦死亡，
    后续所有 GPU 调用都会原地失败到进程结束——原地重试毫无意义，必须重建运行时。
    CUDA 侧是 sticky 的 INVALID_CONTEXT；Vulkan 侧对应 VK_ERROR_DEVICE_LOST。
    """
    lowered = text.lower()
    return ('CUDA_ERROR_INVALID_CONTEXT' in text
            or 'invalid device context' in lowered
            or 'CUDA_ERROR_NOT_INITIALIZED' in text
            or 'CUDA_ERROR_ILLEGAL_ADDRESS' in text
            or 'VK_ERROR_DEVICE_LOST' in text
            or 'device lost' in lowered
            or 'devicelost' in lowered)


def ensure_healthy_context() -> bool:
    """确保当前运行时可用：惰性初始化 → 轻量探针验证上下文健康 → 失效时重建。

    探针 = 真实的小块显存分配 + 同步。GPU 上下文一旦死亡（CUDA 的 sticky
    INVALID_CONTEXT / Vulkan 的 VK_ERROR_DEVICE_LOST），探针必然失败——此时
    尝试整体重建（重建会重新走 qd.gpu → Vulkan → CPU 链）；重建成功则 GPU 路径
    继续，失败则返回 False（调用方回退 CPU 路径）。
    """
    if not init_quad():
        return False
    if not is_available():
        return False
    try:
        probe = qd.ndarray(qd.u8, (8, 8, 3))
        del probe
        qd.sync()
        return True
    except Exception as e:
        print(f"[QuadAccel] GPU 上下文探针失败（{e}），尝试重建运行时")
        return reinit_quad()


def reinit_quad() -> bool:
    """GPU 上下文失效后的恢复入口：销毁旧运行时并完整重初始化。

    kernel 重新编译走离线缓存，通常秒级。与 init_quad 一样，只能在原初始化
    线程（常驻渲染线程）调用。旧上下文分配的设备缓冲全部作废，
    缓存必须一并丢弃。
    """
    global _quad_initialized, _quad_available, _quad_backend
    print("[QuadAccel] 正在重建 GPU 运行时（reset + init + 预编译）...")
    try:
        qd.reset()
    except Exception as e:
        print(f"[QuadAccel] qd.reset() 异常（忽略，继续重建）: {e}")
    _quad_initialized = False
    _quad_available = False
    _quad_backend = ''   # 旧后端的记账随上下文一起作废，重建失败时不能留着旧名字
    # 旧上下文分配的设备缓冲全部作废：池连同 resize 缓存一并丢弃
    _BUF_POOL.clear()
    _resize_buf_cache.clear()
    try:
        return init_quad()
    except Exception as e:
        print(f"[QuadAccel] GPU 运行时重建失败: {e}")
        _quad_available = False
        return False


# ============================================================================
# Quadrants Kernels（移植自 TaichiAccel.py 的 fast 系列）
# ----------------------------------------------------------------------------
# 核心原则：每个 kernel 最外层 for 用 qd.ndrange 遍历输出像素 (i, j)，
# Quadrants 自动映射为 GPU 线程，逐像素并行。mask 作为独立 2D 数组传入，
# kernel 内不做动态 shape 分支。
# ============================================================================

if QUAD_AVAILABLE:

    @qd.kernel(fastcache=True)
    def _resize_bilinear_kernel(
        src: qd.types.NDArray[qd.f32, 3],
        out: qd.types.NDArray[qd.f32, 3],
        src_h: qd.i32, src_w: qd.i32,
        dst_h: qd.i32, dst_w: qd.i32,
    ):
        """逐像素并行双线性插值缩放（固定 3 通道）"""
        for i, j in qd.ndrange(dst_h, dst_w):
            src_y = qd.cast(i, qd.f32) * qd.cast(src_h, qd.f32) / qd.cast(dst_h, qd.f32)
            src_x = qd.cast(j, qd.f32) * qd.cast(src_w, qd.f32) / qd.cast(dst_w, qd.f32)

            y0 = qd.cast(qd.floor(src_y), qd.i32)
            x0 = qd.cast(qd.floor(src_x), qd.i32)
            y1 = qd.min(y0 + 1, src_h - 1)
            x1 = qd.min(x0 + 1, src_w - 1)

            fy = src_y - qd.cast(y0, qd.f32)
            fx = src_x - qd.cast(x0, qd.f32)

            w00 = (1.0 - fx) * (1.0 - fy)
            w01 = fx * (1.0 - fy)
            w10 = (1.0 - fx) * fy
            w11 = fx * fy

            for c in qd.static(range(3)):
                out[i, j, c] = (src[y0, x0, c] * w00 +
                                src[y0, x1, c] * w01 +
                                src[y1, x0, c] * w10 +
                                src[y1, x1, c] * w11)

    @qd.kernel(fastcache=True)
    def _resize_bilinear_4ch_kernel(
        src: qd.types.NDArray[qd.f32, 3],
        out: qd.types.NDArray[qd.f32, 3],
        src_h: qd.i32, src_w: qd.i32,
        dst_h: qd.i32, dst_w: qd.i32,
    ):
        """逐像素并行双线性插值缩放（固定 4 通道 RGBA）

        注意：Quadrants 的 NDArray 标注按 (dtype, ndim) 绑定，4 通道与 3 通道
        同为 (f32, 3)，故这里用独立的 4 通道循环体但相同的类型标注；运行时按
        传入缓冲的实际通道数访问第 4 通道。
        """
        for i, j in qd.ndrange(dst_h, dst_w):
            src_y = qd.cast(i, qd.f32) * qd.cast(src_h, qd.f32) / qd.cast(dst_h, qd.f32)
            src_x = qd.cast(j, qd.f32) * qd.cast(src_w, qd.f32) / qd.cast(dst_w, qd.f32)

            y0 = qd.cast(qd.floor(src_y), qd.i32)
            x0 = qd.cast(qd.floor(src_x), qd.i32)
            y1 = qd.min(y0 + 1, src_h - 1)
            x1 = qd.min(x0 + 1, src_w - 1)

            fy = src_y - qd.cast(y0, qd.f32)
            fx = src_x - qd.cast(x0, qd.f32)

            w00 = (1.0 - fx) * (1.0 - fy)
            w01 = fx * (1.0 - fy)
            w10 = (1.0 - fx) * fy
            w11 = fx * fy

            for c in qd.static(range(4)):
                out[i, j, c] = (src[y0, x0, c] * w00 +
                                src[y0, x1, c] * w01 +
                                src[y1, x0, c] * w10 +
                                src[y1, x1, c] * w11)

    @qd.kernel(fastcache=True)
    def _two_layer_composite_bgonly_fast_kernel(
        bg_video: qd.types.NDArray[qd.u8, 3],
        bg_brightness: qd.f32,
        out_h: qd.i32, out_w: qd.i32,
        out: qd.types.NDArray[qd.u8, 3],
    ):
        """Info 片段：纯背景（u8 加性亮度偏移）

        输出必须上下都夹：darkness<0（页面语义"变暗"，发行包默认 -0.25）时
        bg + darkness*255 是负数，而 f32→u8 的负值落点**按后端不同**——CUDA 饱和到 0
        （所以 GPU 上看不出问题），x64 后端按 256 取模回绕（实测输入 0 → 输出 193、
        输入 55 → 248：暗部整片翻成亮块）。缺下夹的这段在 quadrants_cpu 状态下才显形。
        """
        for i, j in qd.ndrange(out_h, out_w):
            # 输入为 BGR（cv2 原生），反序读取使输出仍为 RGB（免每帧 BGR→RGB 转换）
            r = qd.cast(bg_video[i, j, 2], qd.f32) + bg_brightness
            g = qd.cast(bg_video[i, j, 1], qd.f32) + bg_brightness
            b = qd.cast(bg_video[i, j, 0], qd.f32) + bg_brightness

            out[i, j, 0] = qd.cast(qd.min(qd.max(r, 0.0), 255.0), qd.u8)
            out[i, j, 1] = qd.cast(qd.min(qd.max(g, 0.0), 255.0), qd.u8)
            out[i, j, 2] = qd.cast(qd.min(qd.max(b, 0.0), 255.0), qd.u8)

    @qd.kernel(fastcache=True)
    def _two_layer_composite_withoverlay_fast_kernel(
        bg_video: qd.types.NDArray[qd.u8, 3],
        overlay_image: qd.types.NDArray[qd.u8, 3],
        overlay_mask: qd.types.NDArray[qd.f32, 2],
        bg_brightness: qd.f32,
        out_h: qd.i32, out_w: qd.i32,
        out: qd.types.NDArray[qd.u8, 3],
    ):
        """Info 片段：背景 + 全幅叠加层（alpha 混合）

        下界夹取同 bgonly kernel，不可省：叠加层 alpha=0 的区域原样透传背景，
        darkness<0 时那里同样是负数（x64 后端会回绕成亮块）。
        """
        for i, j in qd.ndrange(out_h, out_w):
            # 输入为 BGR/BGRA（cv2 原生），反序读取使输出仍为 RGB
            r = qd.cast(bg_video[i, j, 2], qd.f32) + bg_brightness
            g = qd.cast(bg_video[i, j, 1], qd.f32) + bg_brightness
            b = qd.cast(bg_video[i, j, 0], qd.f32) + bg_brightness

            sa = overlay_mask[i, j]
            inv_sa = 1.0 - sa
            r = r * inv_sa + qd.cast(overlay_image[i, j, 2], qd.f32) * sa
            g = g * inv_sa + qd.cast(overlay_image[i, j, 1], qd.f32) * sa
            b = b * inv_sa + qd.cast(overlay_image[i, j, 0], qd.f32) * sa

            out[i, j, 0] = qd.cast(qd.min(qd.max(r, 0.0), 255.0), qd.u8)
            out[i, j, 1] = qd.cast(qd.min(qd.max(g, 0.0), 255.0), qd.u8)
            out[i, j, 2] = qd.cast(qd.min(qd.max(b, 0.0), 255.0), qd.u8)

    @qd.kernel(fastcache=True)
    def _three_layer_fast_kernel(
        bg_video: qd.types.NDArray[qd.u8, 3],
        overlay_image: qd.types.NDArray[qd.u8, 3],   # 成绩板 BGR（未预乘，cv2 原生序）
        overlay_mask: qd.types.NDArray[qd.f32, 2],   # 成绩板 alpha [0,1]
        chart_video: qd.types.NDArray[qd.u8, 3],     # 谱面视频帧（BGR）
        out: qd.types.NDArray[qd.u8, 3],
        bg_brightness: qd.f32,
        chart_x: qd.i32, chart_y: qd.i32,
        chart_w: qd.i32, chart_h: qd.i32,
        out_h: qd.i32, out_w: qd.i32,
    ):
        """Main 片段三层合成：背景(+亮度) → 成绩板(alpha 混合) → 谱面视频(硬覆盖)

        输入缓冲为 BGR / BGRA（cv2 原生顺序，省掉每帧 BGR→RGB 转换），
        kernel 内反序读取通道，输出仍为 RGB——与 FFmpegWriter 的 rgb24 输入一致。
        """
        for i, j in qd.ndrange(out_h, out_w):
            # 谱面硬覆盖区域不读取和混合下层像素。
            ci = i - chart_y
            cj = j - chart_x
            r, g, b = 0.0, 0.0, 0.0
            if ci >= 0 and ci < chart_h and cj >= 0 and cj < chart_w:
                r = qd.cast(chart_video[ci, cj, 2], qd.f32)
                g = qd.cast(chart_video[ci, cj, 1], qd.f32)
                b = qd.cast(chart_video[ci, cj, 0], qd.f32)
            else:
                r = qd.cast(bg_video[i, j, 2], qd.f32) + bg_brightness
                g = qd.cast(bg_video[i, j, 1], qd.f32) + bg_brightness
                b = qd.cast(bg_video[i, j, 0], qd.f32) + bg_brightness
                sa = overlay_mask[i, j]
                inv_sa = 1.0 - sa
                r = r * inv_sa + qd.cast(overlay_image[i, j, 2], qd.f32) * sa
                g = g * inv_sa + qd.cast(overlay_image[i, j, 1], qd.f32) * sa
                b = b * inv_sa + qd.cast(overlay_image[i, j, 0], qd.f32) * sa

            out[i, j, 0] = qd.cast(qd.min(qd.max(r, 0.0), 255.0), qd.u8)
            out[i, j, 1] = qd.cast(qd.min(qd.max(g, 0.0), 255.0), qd.u8)
            out[i, j, 2] = qd.cast(qd.min(qd.max(b, 0.0), 255.0), qd.u8)


# ============================================================================
# Host 辅助
# ============================================================================

def _split_rgba(image: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """RGBA(H,W,4) → rgb(H,W,3) float32(0~255) + mask(H,W) float32[0,1]。
    RGB 输入则返回 rgb + 全 1 mask。"""
    if image.ndim == 3 and image.shape[2] == 4:
        rgb = image[:, :, :3].astype(np.float32)
        mask = image[:, :, 3].astype(np.float32) / 255.0
    elif image.ndim == 3 and image.shape[2] == 3:
        rgb = image.astype(np.float32)
        mask = np.ones((image.shape[0], image.shape[1]), dtype=np.float32)
    else:
        raise ValueError(f"Unsupported image shape: {image.shape}")
    return rgb, mask


# resize 的设备缓冲按 (src_h, src_w, dst_h, dst_w, ch) 缓存复用，
# 避免每帧重复分配 GPU 内存。
_resize_buf_cache = {}


def _get_resize_bufs(src_h, src_w, dst_h, dst_w, ch):
    key = (src_h, src_w, dst_h, dst_w, ch)
    bufs = _resize_buf_cache.get(key)
    if bufs is None:
        bufs = (qd.ndarray(qd.f32, (src_h, src_w, ch)),
                qd.ndarray(qd.f32, (dst_h, dst_w, ch)))
        _resize_buf_cache[key] = bufs
    return bufs


def resize_bilinear(image: np.ndarray, target_size: tuple) -> np.ndarray:
    """GPU 双线性插值缩放。

    ⚠ 性能警示（实测）：对 host 整帧缩放时，本函数远慢于 cv2 host 缩放——它需把
    整帧转 f32 上传 GPU 再下载结果（1080p 实测 qd~63ms vs cv2~4ms）。逐帧热路径
    应改用 resize_host()。本函数保留用于：源数据已驻留 GPU 的管线，或与 Taichi
    版保持 API parity。

    Args:
        image: (H, W, 3|4) uint8
        target_size: (target_width, target_height)
    Returns:
        缩放后 uint8，通道数与输入一致。
    """
    if not is_available():
        raise RuntimeError("Quadrants 未初始化")

    dst_w, dst_h = int(target_size[0]), int(target_size[1])
    src_h, src_w = image.shape[:2]
    channels = image.shape[2] if image.ndim == 3 else 3

    src = image.astype(np.float32)
    if src.ndim == 2:
        src = np.stack([src, src, src], axis=-1)
        channels = 3

    if channels == 4:
        src = np.ascontiguousarray(src)
        src_nd, out_nd = _get_resize_bufs(src_h, src_w, dst_h, dst_w, 4)
        src_nd.from_numpy(src)
        _resize_bilinear_4ch_kernel(src_nd, out_nd, src_h, src_w, dst_h, dst_w)
        out = out_nd.to_numpy()
    else:
        src = np.ascontiguousarray(src[:, :, :3])
        src_nd, out_nd = _get_resize_bufs(src_h, src_w, dst_h, dst_w, 3)
        src_nd.from_numpy(src)
        _resize_bilinear_kernel(src_nd, out_nd, src_h, src_w, dst_h, dst_w)
        out = out_nd.to_numpy()

    return np.clip(out, 0, 255).astype(np.uint8)


def resize_host(image: np.ndarray, target_size: tuple) -> np.ndarray:
    """Host 端 cv2 双线性缩放——逐帧热路径用这个，而非 GPU 的 resize_bilinear。

    profiling 结论：整帧缩放时 cv2 host 远快于 GPU 往返（1080p bg 实测 cv2~4.3ms
    vs qd~63ms；chart cv2~1.4ms vs qd~47ms）。GPU 只负责合成。
    若 image 已是目标尺寸则直接返回连续视图（跳过无谓缩放，如 1080p 输出下的
    1080p 背景）。支持 u8/f32、1/3/4 通道。target_size=(width, height)。
    """
    dst_w, dst_h = int(target_size[0]), int(target_size[1])
    h, w = image.shape[:2]
    if h == dst_h and w == dst_w:
        return np.ascontiguousarray(image)
    return cv2.resize(image, (dst_w, dst_h), interpolation=cv2.INTER_LINEAR)


# ============================================================================
# 设备缓冲池（跨片段复用）
# ============================================================================

# 实测问题：CUDA 上下文在渲染 ~4-5 个片段后失效（两次复现，均发生在新
# FrameCompositor 的第一次 qd.ndarray 分配处，即上一片段的设备缓冲刚被 GC
# 释放之后）。高嫌疑触发点是反复的「分配→释放」循环打崩了 stream-ordered
# 分配器的生命周期。池化后整个渲染周期只在首次用到某形状时分配一次，
# 之后零分配零释放——无论是否命中根因，都消除了这个触发模式，
# 顺带省掉每片段的分配开销。
_BUF_POOL: dict = {}


def _pooled_nd(dtype, shape, role: str = ""):
    """从设备缓冲池取（或创建）一个 (role, dtype, shape) 对应的 ndarray。

    池内缓冲被多个 FrameCompositor 实例先后复用——要求实例**串行**使用
    （当前渲染流程满足：每片段一个实例，用完才建下一个）。
    role 必须区分不同用途的缓冲（如 "bg" / "ov_rgb"）：相同 dtype+shape 但
    用途不同的缓冲绝不能共享，否则上传 overlay 会覆盖 bg。跨片段复用同一
    role 的缓冲则是安全的（每次使用前都会重新 from_numpy 上传内容）。
    reinit_quad 会清空整个池（旧上下文的缓冲随运行时一起作废）。

    防御：池内旧缓冲若来自已失效的运行时（如外部直接复位过 flags 而没走
    reinit），其内部 shape 读出来是 None——取出时校验，坏对象丢弃重建。
    """
    key = (role, dtype, tuple(shape))
    buf = _BUF_POOL.get(key)
    if buf is not None:
        try:
            if tuple(buf.shape) != tuple(shape):
                buf = None  # 形状不符（不可能，除非内部状态坏了）→ 重建
        except Exception:
            buf = None  # 连 shape 都读不出：旧运行时的死对象 → 重建
    if buf is None:
        buf = qd.ndarray(dtype, shape)
        _BUF_POOL[key] = buf
    return buf


def _pooled_tensor(dtype, shape, role: str = ""):
    """返回 qd.Tensor 包装的池化 ndarray，保持底层缓冲 ABI 不变。"""
    if not QUAD_AVAILABLE:
        raise RuntimeError("Quadrants 未安装")
    return qd.Tensor(_pooled_nd(dtype, shape, role))


# ============================================================================
# FrameCompositor（Quadrants 版）
# ============================================================================

class FrameCompositor:
    """统一帧合成器：2 层（Info 页）/ 3 层（Main 页）。

    图层结构：
    - info: 背景(+亮度) → 可选静态叠加层(alpha)
    - main: 背景(+亮度) → 成绩板(alpha) → 谱面视频(硬覆盖)

    性能要点（相对 Taichi 版的改进）：静态叠加层（成绩板/底板）作为设备缓冲
    **每片段只上传一次**；reuse_frames=True 时，同一输入帧对象复用设备缓冲，
    调用方必须保证不原地修改输入。默认关闭以支持可变数组；输出每帧返回独立 host 数组。
    CPU 后端直接写入独立 host 输出，省掉 to_numpy 的中转拷贝；GPU 保持设备缓冲读回。

    生命周期（重要）：设备缓冲全部来自类级 _BUF_POOL，跨实例复用——因此实例
    必须**串行**使用（渲染流程天然满足）；叠加层/谱面内容变化时用 from_numpy
    重新上传到池内缓冲，不重新分配。
    """

    def __init__(
        self,
        mode: str = "main",                 # "main" 或 "info"
        # 三个图层参数都允许不传（下面按 mode 校验并给出明确报错），标注必须是
        # Optional：写成 `np.ndarray = None` 时静态上"None 不是 ndarray"，而调用方
        # 恰恰在 info 模式下不传 score_layer、无底板时不传 overlay_image。
        bg_video: Optional[np.ndarray] = None,      # 背景帧 (H, W, 3) uint8（占位/首帧）
        bg_brightness: float = 0.8,
        output_size: tuple = (1920, 1080),
        score_layer: Optional[np.ndarray] = None,   # main: 成绩板 RGBA (H, W, 4)
        chart_video_pos: tuple = (0, 0),            # main: 谱面视频位置 (x, y)
        overlay_image: Optional[np.ndarray] = None,  # info: 静态叠加层 RGBA，可选
        reuse_frames: bool = False,         # 仅当输入帧不会原地修改时启用
        host_inputs: bool = False,          # 显式启用 host 数组作为动态 kernel 输入
    ):
        if not is_available():
            raise RuntimeError("Quadrants 未初始化")

        self.mode = mode
        self._reuse_frames = reuse_frames
        self._host_inputs = host_inputs
        # CPU kernel 可直接写独立 host 数组，省掉设备输出缓冲的二次拷贝。
        self._direct_host_output = quad_backend() == 'cpu'
        # 同步仅用于诊断；默认路径不增加设备同步。
        self._profile_enabled = os.environ.get('QUAD_PROFILE', '0') == '1'
        self._profile_ms = {}
        self._profile_counts = {}
        self.out_w, self.out_h = int(output_size[0]), int(output_size[1])
        # 0~1 系数 → 0~255 加性偏移（与 Taichi fast kernel 语义一致）
        self.bg_brightness = float(bg_brightness * 255.0)

        if mode == "main":
            if score_layer is None:
                raise ValueError("main 模式需要 score_layer 参数")
            if bg_video is None:
                raise ValueError("main 模式需要 bg_video 参数")
        elif mode == "info":
            if bg_video is None:
                raise ValueError("info 模式需要 bg_video 参数")
        else:
            raise ValueError(f"未知模式: {mode}，支持 'main' 或 'info'")

        self._geometry = _CompositeGeometry(
            out_w=self.out_w,
            out_h=self.out_h,
            chart_x=int(chart_video_pos[0]) if mode == "main" else 0,
            chart_y=int(chart_video_pos[1]) if mode == "main" else 0,
        )

        # qd.Tensor 包装池化 ndarray，保留底层缓冲 ABI 与跨片段生命周期。
        self._out_tensor = _pooled_tensor(qd.u8, (self.out_h, self.out_w, 3), "out")
        self._bg_tensor = _pooled_tensor(qd.u8, (self.out_h, self.out_w, 3), "bg")
        self._out_nd = self._out_tensor._unwrap()
        self._bg_nd = self._bg_tensor._unwrap()
        self._last_bg_source = None
        self._last_chart_source = None

        bg_u8 = self._prepare_bg(bg_video)
        self._bg_host = bg_u8 if self._host_inputs else None
        if not self._host_inputs:
            self._bg_nd.from_numpy(bg_u8)
        self._last_bg_source = bg_video

        # ---- 谱面缓冲（main，懒创建：尺寸随源视频而变）----
        self._chart_nd = None
        self._chart_host = None
        self._chart_shape = None

        if mode == "main":
            self.chart_x, self.chart_y = int(chart_video_pos[0]), int(chart_video_pos[1])
            # 这里再判一次不是冗余：上面那次校验在**另一个** `if mode == "main"` 块里，
            # 静态窄化跨不过块边界（运行时确实到不了 None，因为上面已经 raise 过）。
            if score_layer is None:
                raise ValueError("main 模式需要 score_layer 参数")
            rgb_u8, mask_f32 = self._prepare_overlay(score_layer)
            self._overlay_rgb_nd = _pooled_nd(qd.u8, (self.out_h, self.out_w, 3), "ov_rgb")
            self._overlay_mask_nd = _pooled_nd(qd.f32, (self.out_h, self.out_w), "ov_mask")
            self._overlay_rgb_nd.from_numpy(rgb_u8)
            self._overlay_mask_nd.from_numpy(mask_f32)
        else:  # info
            # 判变量本身而不是判 self.has_overlay：后者是另一个名字，窄化传不过去
            self.has_overlay = overlay_image is not None
            if overlay_image is not None:
                rgb_u8, mask_f32 = self._prepare_overlay(overlay_image)
                self._overlay_rgb_nd = _pooled_nd(qd.u8, (self.out_h, self.out_w, 3), "ov_rgb")
                self._overlay_mask_nd = _pooled_nd(qd.f32, (self.out_h, self.out_w), "ov_mask")
                self._overlay_rgb_nd.from_numpy(rgb_u8)
                self._overlay_mask_nd.from_numpy(mask_f32)
            else:
                self._overlay_rgb_nd = None
                self._overlay_mask_nd = None

    def _profile_call(self, stage, fn, *args):
        if not self._profile_enabled:
            return fn(*args)
        qd.sync()
        started = time.perf_counter()
        result = fn(*args)
        qd.sync()
        self._profile_ms[stage] = self._profile_ms.get(stage, 0.0) + (time.perf_counter() - started) * 1000.0
        self._profile_counts[stage] = self._profile_counts.get(stage, 0) + 1
        return result

    def print_profile(self, frames):
        """同步诊断值按输出帧数归一化，不能当作正常运行吞吐。"""
        if self._profile_enabled:
            n = max(frames, 1)
            parts = [f'{stage}={elapsed / n:.3f}ms/frame({self._profile_counts[stage]} calls)'
                     for stage, elapsed in self._profile_ms.items()]
            print('[QuadProfile] synchronized | ' + ' | '.join(parts))

    # ---- host 端预处理 ----

    def _prepare_bg(self, bg_frame: np.ndarray) -> np.ndarray:
        """背景帧 → 输出尺寸的连续 u8 数组（host 端 cv2 缩放）。"""
        bg_u8 = bg_frame[:, :, :3]
        bg_u8 = resize_host(bg_u8, (self.out_w, self.out_h))
        return np.ascontiguousarray(bg_u8, dtype=np.uint8)

    def _prepare_overlay(self, layer: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        """叠加层 RGBA → (rgb u8 连续, mask f32 连续)，必要时缩放到输出尺寸。

        缩放走 host cv2；mask 直接以 f32 缩放，避免 u8 量化损失 alpha 精度。
        """
        rgb, mask = _split_rgba(layer)  # rgb: f32(0~255), mask: f32[0,1]
        if rgb.shape[0] != self.out_h or rgb.shape[1] != self.out_w:
            rgb = resize_host(rgb, (self.out_w, self.out_h))      # f32 直接缩放
            mask = resize_host(mask, (self.out_w, self.out_h))    # f32，无量化
        rgb_u8 = np.ascontiguousarray(np.clip(rgb, 0, 255).astype(np.uint8))
        mask_f32 = np.ascontiguousarray(mask.astype(np.float32))
        return rgb_u8, mask_f32

    # ---- 每帧更新 ----

    def update_bg(self, bg_frame: np.ndarray):
        """更新背景帧（所有模式通用）。bg_frame 应已是输出尺寸。"""
        if self._reuse_frames and bg_frame is self._last_bg_source:
            return
        bg_u8 = self._profile_call('prepare_bg', self._prepare_bg, bg_frame)
        if self._host_inputs:
            self._bg_host = bg_u8
        else:
            self._profile_call('upload_bg', self._bg_nd.from_numpy, bg_u8)
        self._last_bg_source = bg_frame

    def _overlay_bufs(self):
        """取叠加层的两路设备缓冲；没建立就直接报错。

        main 模式在 __init__ 里必然建好，无叠加层的 info 实例则是 None——这两种情形
        以前靠"调用方自己保证"，于是 `self._overlay_rgb_nd.from_numpy(...)` 在静态上
        是"往 None 上调方法"。把它变成一个显式的、有结论的检查：调用方拿到的一定是缓冲。
        """
        if self._overlay_rgb_nd is None or self._overlay_mask_nd is None:
            raise RuntimeError("叠加层设备缓冲未建立（该实例没有叠加层）")
        return self._overlay_rgb_nd, self._overlay_mask_nd

    def update_score_layer(self, score_layer: np.ndarray):
        """更新成绩板（仅 main）。一般整段静态，无需每帧调用。"""
        if self.mode != "main":
            raise RuntimeError("update_score_layer 仅支持 main 模式")
        rgb_u8, mask_f32 = self._prepare_overlay(score_layer)
        ov_rgb, ov_mask = self._overlay_bufs()
        ov_rgb.from_numpy(rgb_u8)
        ov_mask.from_numpy(mask_f32)

    def update_overlay(self, overlay_image: np.ndarray):
        """更新叠加层（仅 info）。"""
        if self.mode != "info":
            raise RuntimeError("update_overlay 仅支持 info 模式")
        self.has_overlay = overlay_image is not None
        if self.has_overlay:
            rgb_u8, mask_f32 = self._prepare_overlay(overlay_image)
            if self._overlay_rgb_nd is None:
                self._overlay_rgb_nd = _pooled_nd(qd.u8, (self.out_h, self.out_w, 3), "ov_rgb")
                self._overlay_mask_nd = _pooled_nd(qd.f32, (self.out_h, self.out_w), "ov_mask")
            ov_rgb, ov_mask = self._overlay_bufs()
            ov_rgb.from_numpy(rgb_u8)
            ov_mask.from_numpy(mask_f32)

    def _ensure_chart_buf(self, chart_u8: np.ndarray):
        """按当前谱面尺寸取（或换）设备缓冲，并**把它交回去**——调用方要用的就是这个
        对象，靠 self._chart_nd 再读一次只会让静态分析重新看到 None。"""
        shape = chart_u8.shape
        if self._chart_nd is None or self._chart_shape != shape:
            self._chart_nd = _pooled_nd(qd.u8, shape, "chart")
            self._chart_shape = shape
        return self._chart_nd

    def composite(self, chart_frame: Optional[np.ndarray] = None) -> np.ndarray:
        """合成一帧，返回 (H, W, 3) uint8 host 数组（独立副本，可安全持有）。"""
        if self.mode == "main":
            return self._composite_main(chart_frame)
        return self._composite_info()

    def _output_buffer(self):
        # 每帧独占；编码线程消费期间不会被后续帧覆盖。
        if self._direct_host_output:
            return np.empty((self.out_h, self.out_w, 3), dtype=np.uint8)
        return self._out_nd

    def _finish_output(self, output):
        if self._direct_host_output:
            # 外部数组写入完成后才交给编码线程。
            self._profile_call('output_sync', qd.sync)
            return output
        return self._profile_call('readback', output.to_numpy)

    def _composite_main(self, chart_frame: Optional[np.ndarray]) -> np.ndarray:
        if chart_frame is None:
            raise ValueError("main 模式需要 chart_frame 参数")
        chart_shape = (*chart_frame.shape[:2], 3)
        if (not self._reuse_frames or chart_frame is not self._last_chart_source
                or self._chart_shape != chart_shape):
            chart_u8 = np.ascontiguousarray(chart_frame[:, :, :3], dtype=np.uint8)
            if self._host_inputs:
                self._chart_host = chart_u8
                self._chart_shape = chart_shape
                chart_nd = self._chart_host
            else:
                chart_nd = self._ensure_chart_buf(chart_u8)
                self._profile_call('upload_chart', chart_nd.from_numpy, chart_u8)
            self._last_chart_source = chart_frame
        else:
            chart_nd = self._chart_host if self._host_inputs else self._chart_nd
        chart_h, chart_w = chart_frame.shape[:2]

        ov_rgb, ov_mask = self._overlay_bufs()
        output = self._output_buffer()
        self._profile_call('kernel', _three_layer_fast_kernel,
            self._bg_host if self._host_inputs else self._bg_nd,
            ov_rgb,
            ov_mask,
            chart_nd,
            output,
            self.bg_brightness,
            self.chart_x, self.chart_y,
            chart_w, chart_h,
            self.out_h, self.out_w,
        )
        return self._finish_output(output)

    def _composite_info(self) -> np.ndarray:
        output = self._output_buffer()
        if self.has_overlay:
            ov_rgb, ov_mask = self._overlay_bufs()
            self._profile_call('kernel', _two_layer_composite_withoverlay_fast_kernel,
                self._bg_host if self._host_inputs else self._bg_nd,
                ov_rgb,
                ov_mask,
                self.bg_brightness,
                self.out_h, self.out_w,
                output,
            )
        else:
            self._profile_call('kernel', _two_layer_composite_bgonly_fast_kernel,
                self._bg_host if self._host_inputs else self._bg_nd,
                self.bg_brightness,
                self.out_h, self.out_w,
                output,
            )
        return self._finish_output(output)


# ============================================================================
# Kernel 预编译（调用 init_quad 的线程）
# ============================================================================

def _warmup_kernels():
    """用极小 dummy 数据触发所有 kernel 编译（必须在调用 init_quad 的线程）。

    Quadrants 的 kernel 编译与执行必须同线程；预编译后同一线程只执行。
    参考 utils/Quadrants/score_material_generator-quad.py 的 _warmup_kernels。
    """
    print("[QuadAccel] 预编译 kernels...")
    sh, sw = 4, 4
    dh, dw = 2, 2

    # resize（3ch / 4ch）
    src3 = qd.ndarray(qd.f32, (sh, sw, 3)); src3.from_numpy(np.zeros((sh, sw, 3), np.float32))
    dst3 = qd.ndarray(qd.f32, (dh, dw, 3))
    _resize_bilinear_kernel(src3, dst3, sh, sw, dh, dw)
    src4 = qd.ndarray(qd.f32, (sh, sw, 4)); src4.from_numpy(np.zeros((sh, sw, 4), np.float32))
    dst4 = qd.ndarray(qd.f32, (dh, dw, 4))
    _resize_bilinear_4ch_kernel(src4, dst4, sh, sw, dh, dw)

    # 合成 kernel
    bg = qd.ndarray(qd.u8, (dh, dw, 3)); bg.from_numpy(np.zeros((dh, dw, 3), np.uint8))
    ov = qd.ndarray(qd.u8, (dh, dw, 3)); ov.from_numpy(np.zeros((dh, dw, 3), np.uint8))
    mk = qd.ndarray(qd.f32, (dh, dw)); mk.from_numpy(np.zeros((dh, dw), np.float32))
    chart = qd.ndarray(qd.u8, (2, 2, 3)); chart.from_numpy(np.zeros((2, 2, 3), np.uint8))
    out = qd.ndarray(qd.u8, (dh, dw, 3))

    _two_layer_composite_bgonly_fast_kernel(bg, 0.0, dh, dw, out)
    _two_layer_composite_withoverlay_fast_kernel(bg, ov, mk, 0.0, dh, dw, out)
    _three_layer_fast_kernel(bg, ov, mk, chart, out, 0.0, 0, 0, 2, 2, dh, dw)

    qd.sync()
    print("[QuadAccel] kernel 预编译完成 [OK]")
