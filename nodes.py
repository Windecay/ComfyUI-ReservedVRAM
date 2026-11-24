from typing import Any as any_type
from comfy import model_management
import os
import random
import time
import gc
# 尝试导入 pynvml；在部分 AMD/Intel 环境里，导入阶段本身就可能因为缺少 NVML DLL 直接抛异常。
try:
    import pynvml
except Exception as e:
    pynvml_installed = False
    pynvml = None
    print("[ReservedVRAM]警告：pynvml不可用，auto选项将不可用。")
    print(f"[ReservedVRAM]pynvml导入失败: {e}")
else:
    try:
        pynvml.nvmlInit()
        pynvml_installed = True
    except Exception as e:
        pynvml_installed = False
        pynvml = None
        print("[ReservedVRAM]警告：pynvml可导入但NVML初始化失败，auto选项将不可用。")
        print(f"[ReservedVRAM]NVML初始化失败: {e}")

# 初始化随机状态
initial_random_state = random.getstate()
random.seed(time.time())
reserved_vram_random_state = random.getstate()
random.setstate(initial_random_state)

def get_current_device_index():
    """获取当前 ComfyUI 使用的 CUDA 设备索引，兼容多卡环境"""
    try:
        get_dev = getattr(model_management, "get_torch_device", None)
        if callable(get_dev):
            dev = get_dev()
            if getattr(dev, "type", None) == "cuda" and getattr(dev, "index", None) is not None:
                return int(dev.index)
    except Exception:
        pass

    try:
        import torch

        if hasattr(torch, "cuda") and torch.cuda.is_available():
            return int(torch.cuda.current_device())
    except Exception:
        pass

    return 0


def _get_nvml_handle(device_index):
    """优先按当前 CUDA 设备 UUID 获取 NVML 句柄（兼容 CUDA_VISIBLE_DEVICES），失败则按索引回退"""
    if not (pynvml_installed and pynvml is not None):
        return None

    try:
        import torch

        if (
            hasattr(pynvml, "nvmlDeviceGetHandleByUUID")
            and hasattr(torch, "cuda")
            and torch.cuda.is_available()
            and hasattr(torch.cuda, "get_device_properties")
        ):
            props = torch.cuda.get_device_properties(device_index)
            uuid = getattr(props, "uuid", None)
            if uuid:
                uuid_str = str(uuid)
                if not uuid_str.startswith("GPU-"):
                    uuid_str = f"GPU-{uuid_str}"
                return pynvml.nvmlDeviceGetHandleByUUID(uuid_str)
    except Exception:
        pass

    try:
        return pynvml.nvmlDeviceGetHandleByIndex(device_index)
    except Exception:
        return None


def get_gpu_memory_info():
    """获取当前 GPU 显存信息 (total_gb, used_gb)"""
    device_index = get_current_device_index()

    if pynvml_installed and pynvml is not None:
        try:
            handle = _get_nvml_handle(device_index)
            if handle is not None:
                memory_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
                total = memory_info.total / (1024 * 1024 * 1024)
                used = memory_info.used / (1024 * 1024 * 1024)
                return total, used
        except Exception as e:
            print(f"[ReservedVRAM]获取GPU信息出错(NVML): {e}")

    try:
        import torch

        if (
            hasattr(torch, "cuda")
            and torch.cuda.is_available()
            and hasattr(torch.cuda, "mem_get_info")
        ):
            try:
                free, total = torch.cuda.mem_get_info(device_index)
            except TypeError:
                free, total = torch.cuda.mem_get_info()
            total_gb = total / (1024 * 1024 * 1024)
            used_gb = (total - free) / (1024 * 1024 * 1024)
            return total_gb, used_gb
    except Exception as e:
        print(f"[ReservedVRAM]获取GPU信息出错(torch): {e}")

    return None, None


def get_process_vram_used_gb(device_index=None):
    """估算当前 ComfyUI 进程在当前 GPU 上自身占用的显存 (GB)，用于 auto 模式扣除自身占用"""
    if device_index is None:
        device_index = get_current_device_index()

    candidates = []

    # 1. DynamicVRAM (comfy-aimdo)：包含当前卡的 PyTorch 分配 + VBAR 模型常驻显存
    try:
        import comfy.memory_management as memory_management

        if getattr(memory_management, "aimdo_enabled", False):
            import comfy_aimdo.control as aimdo_control

            aimdo_lib = getattr(aimdo_control, "lib", None)
            if aimdo_lib is not None:
                get_devctx = getattr(aimdo_control, "get_devctx", None)
                lib_get_usage = getattr(aimdo_lib, "get_total_vram_usage", None)
                if callable(get_devctx) and callable(lib_get_usage):
                    devctx = get_devctx(device_index)
                    if devctx:
                        val = int(lib_get_usage(devctx))
                        if val >= 0:
                            candidates.append(val)
                else:
                    ctrl_get_usage = getattr(aimdo_control, "get_total_vram_usage", None)
                    if callable(ctrl_get_usage):
                        val = int(ctrl_get_usage())
                        if val >= 0:
                            candidates.append(val)
    except Exception:
        pass

    # 2. PyTorch 分配器自身保留显存（DynamicVRAM 关闭或旧版 aimdo 回退）
    try:
        import torch

        if (
            hasattr(torch, "cuda")
            and torch.cuda.is_available()
            and (not hasattr(torch.cuda, "is_initialized") or torch.cuda.is_initialized())
            and hasattr(torch.cuda, "memory_reserved")
        ):
            try:
                reserved_bytes = int(torch.cuda.memory_reserved(device_index))
            except TypeError:
                reserved_bytes = int(torch.cuda.memory_reserved())
            if reserved_bytes >= 0:
                candidates.append(reserved_bytes)
    except Exception:
        pass

    # 3. NVML 单进程显存（Linux / TCC 驱动有效；Windows WDDM 下通常返回 None，自动忽略）
    if pynvml_installed and pynvml is not None:
        try:
            handle = _get_nvml_handle(device_index)
            get_procs = getattr(pynvml, "nvmlDeviceGetComputeRunningProcesses", None)
            if handle is not None and callable(get_procs):
                my_pid = os.getpid()
                for proc in get_procs(handle):
                    if getattr(proc, "pid", None) == my_pid:
                        mem = getattr(proc, "usedGpuMemory", None)
                        if isinstance(mem, int) and 0 <= mem < (1 << 60):
                            candidates.append(mem)
                        break
        except Exception:
            pass

    if not candidates:
        return 0.0
    return max(candidates) / (1024 * 1024 * 1024)


def set_reserved_vram(reserved_gb):
    reserved_gb = max(0.0, float(reserved_gb))
    reserved_vram = int(reserved_gb * 1024 * 1024 * 1024)
    if hasattr(model_management, "set_extra_reserved_vram"):
        model_management.set_extra_reserved_vram(reserved_gb)
        reserved_vram = model_management.EXTRA_RESERVED_VRAM
    else:
        model_management.EXTRA_RESERVED_VRAM = reserved_vram
    sync_dynamic_vram_headroom(reserved_vram)

def sync_dynamic_vram_headroom(reserved_vram):
    try:
        import comfy.memory_management as memory_management

        if not getattr(memory_management, "aimdo_enabled", False):
            return

        import comfy_aimdo.control as aimdo_control

        if getattr(aimdo_control, "lib", None) is None:
            return

        # Re-running init() can reset unrelated settings such as NVML pressure.
        # Prefer the public comfy-aimdo 0.6.0+ helper when available, falling back to lib.
        setter = getattr(aimdo_control, "set_simple_vram_headroom", None)
        if not callable(setter):
            setter = getattr(aimdo_control.lib, "set_simple_vram_headroom", None)
        if callable(setter):
            setter(int(reserved_vram))
    except Exception as e:
        print(f"[ReservedVRAM]同步DynamicVRAM预留显存失败: {e}")

def new_random_seed():
    """生成一个新的随机种子"""
    global reserved_vram_random_state
    prev_random_state = random.getstate()
    random.setstate(reserved_vram_random_state)
    seed = random.randint(1, 1125899906842624)
    reserved_vram_random_state = random.getstate()
    random.setstate(prev_random_state)
    return seed

class AlwaysEqualProxy(str):
    def __eq__(self, _):
        return True

    def __ne__(self, _):
        return False
any_type = AlwaysEqualProxy("*")

class ReservedVRAMSetter:
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "reserved": ("FLOAT", {
                    "default": 0.6,
                    "min": -2.0,
                    "step": 0.1,
                    "display": "reserved (GB)"
                }),
                "mode": (["manual", "auto"], {
                    "default": "auto",
                    "display": "Mode"
                }),
                "seed": ("INT", {
                    "default": 0,
                    "min": -1,
                    "max": 1125899906842624
                }),
                "auto_max_reserved": ("FLOAT", {
                    "default": 0.0,
                    "min": 0.0,
                    "step": 0.1,
                    "display": "Auto Max Reserved (GB, 0=no limit)"
                }),
                "clean_gpu_before": ("BOOLEAN", {"default": True}),
            },
            "optional": {
                "anything": (any_type, {})
            },
            "hidden": {"unique_id": "UNIQUE_ID", "extra_pnginfo": "EXTRA_PNGINFO"}
        }


    RETURN_TYPES = (any_type, "INT", "FLOAT")
    RETURN_NAMES = ("output", "SEED", "Reserved(GB)")
    OUTPUT_NODE = True
    FUNCTION = "set_vram"
    CATEGORY = "VRAM"

    @classmethod
    def IS_CHANGED(cls, seed=0, **kwargs):
        """当使用特殊种子值时强制更新"""
        if seed == -1:
            return new_random_seed()
        return seed
    def cleanGPUUsedForce(self):
        """强制清理GPU显存"""
        gc.collect()
        model_management.unload_all_models()
        model_management.soft_empty_cache()

    def set_vram(self, reserved, mode="auto", seed=0, auto_max_reserved=0.0, clean_gpu_before=True, anything=None, unique_id=None, extra_pnginfo=None):
        # 如果启用了前置清理显存，则执行清理操作
        if clean_gpu_before:
            print("[ReservedVRAM]执行前置GPU显存清理...")
            self.cleanGPUUsedForce()
            print("[ReservedVRAM]GPU显存清理完成")

        final_reserved_vram = 0.0

        if mode == "auto":
            total, used = get_gpu_memory_info()
            if total is not None and used is not None:
                # 扣除当前 ComfyUI 进程自身已占显存，避免未清理显存时把已加载模型重复算进预留值
                self_used = min(max(0.0, get_process_vram_used_gb()), used)
                external_used = max(0.0, used - self_used)
                auto_reserved = max(0.0, external_used + reserved)
                # 如果设置了最大预留值且大于0，则应用限制
                if auto_max_reserved > 0:
                    auto_reserved = min(auto_reserved, auto_max_reserved)
                    print(
                        f'[ReservedVRAM]set EXTRA_RESERVED_VRAM={auto_reserved:.2f}GB '
                        f'(自动模式: 总显存={total:.2f}GB, 全局已用={used:.2f}GB, '
                        f'本进程已用={self_used:.2f}GB, 外部已用={external_used:.2f}GB, 最大限制值{auto_max_reserved:.2f}GB)'
                    )
                else:
                    print(
                        f'[ReservedVRAM]set EXTRA_RESERVED_VRAM={auto_reserved:.2f}GB '
                        f'(自动模式: 总显存={total:.2f}GB, 全局已用={used:.2f}GB, '
                        f'本进程已用={self_used:.2f}GB, 外部已用={external_used:.2f}GB)'
                    )
                set_reserved_vram(auto_reserved)
                final_reserved_vram = round(auto_reserved, 2)
            else:
                manual_reserved = max(0, reserved)
                set_reserved_vram(manual_reserved)
                print(f'[ReservedVRAM]set EXTRA_RESERVED_VRAM={manual_reserved}GB (自动模式不可用，使用手动值)')
                final_reserved_vram = round(manual_reserved, 2)
        else:
            # 手动模式
            reserved = max(0, reserved)
            set_reserved_vram(reserved)
            print(f'[ReservedVRAM]set EXTRA_RESERVED_VRAM={reserved}GB (手动模式)，忽略最大限制值')
            final_reserved_vram = round(reserved, 2)

        from comfy_execution.graph import ExecutionBlocker
        output_value = anything if anything is not None else ExecutionBlocker(None)

        return (output_value, seed, final_reserved_vram)

NODE_CLASS_MAPPINGS = {
    "ReservedVRAMSetter": ReservedVRAMSetter
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "ReservedVRAMSetter": "Set Reserved VRAM(GB) ⚙️"
}
