"""Quadrants 后端回退链的离线回归（CUDA → Vulkan → CPU）。

跑法：runtime/python.exe tests/test_quad_backend_chain.py

不初始化真实 GPU：monkeypatch qd.init / qd.reset / _warmup_kernels，只验证
选择顺序、失败回退、后端记账与上下文错误判定。真实 GPU 的三条链（CUDA 可用 /
只有 Vulkan / 全不可用）在 tests/_quad_fallback_live.py 里用独立进程验证。
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from support import check, summary
from utils.Quadrants import QuadAccel as QA
from utils.Quadrants.SafeRender import gpu_preflight, _gpu_probe_state

def _arch_key(arch):
    """把 init_quad 传入的 arch 记成可读名。

    qd.gpu 是一个候选列表（[cuda, metal, vulkan, amdgpu]），不能当 dict key；
    qd.cpu/qd.cuda/qd.vulkan 是 Arch 单值。
    """
    if arch == QA.qd.gpu:
        return 'gpu'
    if arch is QA.qd.cuda or arch == QA.qd.cuda:
        return 'cuda'
    if arch is QA.qd.vulkan or arch == QA.qd.vulkan:
        return 'vulkan'
    if arch is QA.qd.metal or arch == QA.qd.metal:
        return 'metal'
    if arch is QA.qd.amdgpu or arch == QA.qd.amdgpu:
        return 'amdgpu'
    if arch is QA.qd.cpu or arch == QA.qd.cpu:
        return 'cpu'
    return str(arch)


def _reset_state():
    QA._quad_initialized = False
    QA._quad_available = False
    QA._quad_backend = ''


def run_chain(fail=(), device=None, warmup_fail_at=(), arch=None, silent_cpu_at=(),
              gpu_lands=None):
    """跑一次 init_quad()，返回 (ok, 后端调用序列, 最终 backend, reset 次数)。

    silent_cpu_at 模拟 Quadrants 的 adaptive arch select：请求的 GPU 后端不可用时不抛
    异常，只打印 "falling back to CPU" 并把运行时建在 x64 上（真实链实测）。
    """
    _reset_state()
    calls = []
    resets = []
    _arch_obj = {'gpu': QA.qd.cuda, 'cuda': QA.qd.cuda,
                 'vulkan': QA.qd.vulkan, 'metal': QA.qd.metal,
                 'amdgpu': QA.qd.amdgpu, 'cpu': QA.qd.cpu}

    def fake_init(arch=None):
        name = _arch_key(arch)
        calls.append(name)
        if name in fail:
            raise RuntimeError(f'{name} unavailable')
        # 成功 init 后 qd.cfg.arch 反映真实后端；silent_cpu_at 里的候选强制记成 CPU。
        target = QA.qd.cpu if name in silent_cpu_at else _arch_obj.get(name, QA.qd.cpu)
        if name == 'gpu' and gpu_lands is not None:
            target = gpu_lands
        QA.qd.cfg = SimpleNamespace(arch=target)

    def fake_reset():
        resets.append(1)

    warmup_calls = []

    def fake_warmup():
        warmup_calls.append(1)
        if len(warmup_calls) in warmup_fail_at:
            raise RuntimeError('warmup failed')

    old_init, old_reset, old_warmup = QA.qd.init, QA.qd.reset, QA._warmup_kernels
    old_cfg = QA.qd.cfg
    old_env = os.environ.get('QUAD_DEVICE')
    QA.qd.init, QA.qd.reset, QA._warmup_kernels = fake_init, fake_reset, fake_warmup
    if device is None:
        os.environ.pop('QUAD_DEVICE', None)
    else:
        os.environ['QUAD_DEVICE'] = device
    try:
        ok = QA.init_quad(arch=arch)
    finally:
        QA.qd.init, QA.qd.reset, QA._warmup_kernels = old_init, old_reset, old_warmup
        QA.qd.cfg = old_cfg
        if old_env is None:
            os.environ.pop('QUAD_DEVICE', None)
        else:
            os.environ['QUAD_DEVICE'] = old_env
    return ok, calls, QA.quad_backend(), len(resets)


# ---- 回退顺序 ----
ok, calls, backend, resets = run_chain()
check('默认链：CUDA 可用即停在 cuda',
      ok and calls == ['gpu'] and backend == 'cuda', f'{ok} {calls} {backend}')
check('CUDA 成功时不做任何 reset', ok and resets == 0, f'resets={resets}')

ok, calls, backend, resets = run_chain(fail=('gpu',))
check('无 CUDA 时回退 Vulkan 并按 vulkan 记账',
      ok and calls == ['gpu', 'vulkan'] and backend == 'vulkan', f'{ok} {calls} {backend}')
check('CUDA 失败后先 reset 再试 Vulkan', resets == 1, f'resets={resets}')

ok, calls, backend, resets = run_chain(fail=('gpu', 'vulkan'))
check('CUDA/Vulkan 都不可用时回退 CPU',
      ok and calls == ['gpu', 'vulkan', 'cpu'] and backend == 'cpu', f'{ok} {calls} {backend}')
check('两次 GPU 失败各复位一次', resets == 2, f'resets={resets}')

ok, calls, backend, _ = run_chain(device='cpu')
check('QUAD_DEVICE=cpu 只走 CPU',
      ok and calls == ['cpu'] and backend == 'cpu', f'{ok} {calls} {backend}')

ok, calls, backend, _ = run_chain(device='vulkan')
check('QUAD_DEVICE=vulkan 优先 Vulkan',
      ok and calls == ['vulkan'] and backend == 'vulkan', f'{ok} {calls} {backend}')

ok, calls, backend, _ = run_chain(device='vulkan', fail=('vulkan',))
check('QUAD_DEVICE=vulkan 失败后仍回退 CPU',
      ok and calls == ['vulkan', 'cpu'] and backend == 'cpu', f'{ok} {calls} {backend}')

# ---- 预热失败也要换后端 ----
ok, calls, backend, resets = run_chain(warmup_fail_at=(1,))
check('CUDA 预热失败后回退 Vulkan',
      ok and calls == ['gpu', 'vulkan'] and backend == 'vulkan', f'{ok} {calls} {backend}')
check('预热失败计入 reset', resets == 1, f'resets={resets}')

ok, calls, backend, resets = run_chain(fail=('gpu',), warmup_fail_at=(1,))
check('GPU init/预热连续失败仍能落到 CPU',
      ok and calls == ['gpu', 'vulkan', 'cpu'] and backend == 'cpu', f'{ok} {calls} {backend}')

# ---- qd.init 静默降级 CPU：必须按 qd.cfg.arch 识破，不能按入参记账 ----
ok, calls, backend, resets = run_chain(silent_cpu_at=('gpu',))
check('CUDA 静默降级 CPU 时继续试 Vulkan 并按 vulkan 记账',
      ok and calls == ['gpu', 'vulkan'] and backend == 'vulkan' and resets == 1,
      f'{ok} {calls} {backend} resets={resets}')

ok, calls, backend, _ = run_chain(fail=('gpu',), silent_cpu_at=('vulkan',))
check('Vulkan 静默降级 CPU 时继续落到显式 CPU，不把 x64 记成 vulkan',
      ok and calls == ['gpu', 'vulkan', 'cpu'] and backend == 'cpu',
      f'{ok} {calls} {backend}')

# ---- 显式 arch 不回退（探针/测试语义） ----
ok, calls, backend, _ = run_chain(arch=QA.qd.cpu)
check('显式 arch=cpu 只尝试该后端',
      ok and calls == ['cpu'] and backend == 'cpu', f'{ok} {calls} {backend}')

ok, calls, backend, _ = run_chain(fail=('vulkan',), arch=QA.qd.vulkan)
check('显式 arch=vulkan 失败时不自动换后端',
      not ok and calls == ['vulkan'] and backend == '', f'{ok} {calls} {backend}')

ok, calls, backend, _ = run_chain(arch=QA.qd.vulkan, silent_cpu_at=('vulkan',))
check('显式 arch=vulkan 静默降级 CPU 时按失败返回（不擅自换后端）',
      not ok and calls == ['vulkan'] and backend == '', f'{ok} {calls} {backend}')

# ---- 平台后端记账：Metal / AMDGPU ----
ok, calls, backend, _ = run_chain(gpu_lands=QA.qd.metal)
check('qd.gpu 自适应落到 Metal 时按 metal 记账（不误记 cuda）',
      ok and calls == ['gpu'] and backend == 'metal', f'{ok} {calls} {backend}')

ok, calls, backend, _ = run_chain(gpu_lands=QA.qd.amdgpu)
check('qd.gpu 自适应落到 AMDGPU 时按 amdgpu 记账（不误记 cuda）',
      ok and calls == ['gpu'] and backend == 'amdgpu', f'{ok} {calls} {backend}')

ok, calls, backend, _ = run_chain(arch=QA.qd.metal)
check('显式 arch=metal 只尝试该后端并按 metal 记账',
      ok and calls == ['metal'] and backend == 'metal', f'{ok} {calls} {backend}')

ok, calls, backend, _ = run_chain(arch=QA.qd.amdgpu)
check('显式 arch=amdgpu 只尝试该后端并按 amdgpu 记账',
      ok and calls == ['amdgpu'] and backend == 'amdgpu', f'{ok} {calls} {backend}')

# ---- 上下文错误判定 ----
for text in ('CUDA_ERROR_INVALID_CONTEXT',
             'invalid device context',
             'CUDA_ERROR_NOT_INITIALIZED',
             'CUDA_ERROR_ILLEGAL_ADDRESS',
             'VK_ERROR_DEVICE_LOST',
             'Vulkan device lost',
             'vk::DeviceLostError'):
    check(f'识别上下文故障：{text}', QA.is_context_error(text))
for text in ('VK_ERROR_OUT_OF_DEVICE_MEMORY', 'CUDA_ERROR_NO_DEVICE', 'ordinary failure'):
    check(f'不误判为上下文故障：{text}', not QA.is_context_error(text))

# ---- 页面预检把 Vulkan 视为 GPU，把 CPU 后端视为不可用 ----
_reset_state()
old_probe = dict(_gpu_probe_state)
try:
    _gpu_probe_state.update(ok=True, reason='', on_gpu=True)
    ok, reason = gpu_preflight()
    check('gpu_preflight：Vulkan/CUDA 后端保持按钮可用', ok and not reason, reason)
    _gpu_probe_state.update(ok=True, reason='', on_gpu=False)
    ok, reason = gpu_preflight()
    check('gpu_preflight：CPU 后端灰化并给出原因',
          (not ok) and 'CPU 后端' in reason, reason)
    _gpu_probe_state.update(ok=None, reason='', on_gpu=None)
    ok, reason = gpu_preflight()
    check('gpu_preflight：首次渲染前不拦', ok and not reason, reason)
finally:
    _gpu_probe_state.clear()
    _gpu_probe_state.update(old_probe)
    _reset_state()

sys.exit(summary())
