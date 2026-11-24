import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
GIB = 1024 ** 3


class TestHeadroom(unittest.TestCase):
    def setUp(self):
        self.mm = types.ModuleType("comfy.model_management")
        self.mm.EXTRA_RESERVED_VRAM = GIB
        self.mm.unload_all_models = Mock()
        self.mm.soft_empty_cache = Mock()
        memory = types.ModuleType("comfy.memory_management")
        memory.aimdo_enabled = True
        self.memory = memory
        comfy = types.ModuleType("comfy")
        comfy.model_management = self.mm
        comfy.memory_management = memory
        self.control = types.ModuleType("comfy_aimdo.control")
        self.control.lib = types.SimpleNamespace(
            set_simple_vram_headroom=Mock(), set_nvml_pressure=Mock(),
        )
        self.control.init = Mock(side_effect=AssertionError("Must not reinitialize aimdo"))
        aimdo = types.ModuleType("comfy_aimdo")
        aimdo.control = self.control
        graph = types.ModuleType("comfy_execution.graph")
        graph.ExecutionBlocker = Mock()
        modules = patch.dict(sys.modules, {
            "comfy": comfy, "comfy.model_management": self.mm,
            "comfy.memory_management": memory,
            "comfy_aimdo": aimdo, "comfy_aimdo.control": self.control,
            "pynvml": types.SimpleNamespace(nvmlInit=lambda: None),
            "comfy_execution.graph": graph,
        })
        modules.start()
        self.addCleanup(modules.stop)
        spec = importlib.util.spec_from_file_location("reserved_vram_under_test", ROOT / "nodes.py")
        self.node = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.node)

    def test_preserves_nvml_policy_when_enabled_or_disabled(self):
        for enabled in (True, False):
            with self.subTest(nvml_pressure=enabled):
                lib = self.control.lib
                lib.nvml_pressure = enabled
                lib.set_nvml_pressure.side_effect = lambda value: setattr(lib, "nvml_pressure", value)
                self.node.set_reserved_vram(5)
                self.assertEqual(lib.nvml_pressure, enabled)
                lib.set_nvml_pressure.assert_not_called()
                lib.set_simple_vram_headroom.assert_called_with(5 * GIB)
        self.control.init.assert_not_called()

    def test_old_aimdo_without_nvml_api(self):
        setter = Mock()
        self.control.lib = types.SimpleNamespace(set_simple_vram_headroom=setter)
        self.node.set_reserved_vram(2.5)
        setter.assert_called_once_with(int(2.5 * GIB))
        self.assertEqual(self.mm.EXTRA_RESERVED_VRAM, int(2.5 * GIB))

    def test_older_library_without_headroom_setter(self):
        self.control.lib = types.SimpleNamespace()
        self.node.set_reserved_vram(3)
        self.assertEqual(self.mm.EXTRA_RESERVED_VRAM, 3 * GIB)
        self.control.init.assert_not_called()

    def test_disabled_dynamic_vram_does_not_touch_aimdo(self):
        self.memory.aimdo_enabled = False
        self.node.set_reserved_vram(3)
        self.control.lib.set_simple_vram_headroom.assert_not_called()
        self.control.init.assert_not_called()
        self.assertEqual(self.mm.EXTRA_RESERVED_VRAM, 3 * GIB)

    def test_uninitialized_library_is_not_started(self):
        self.control.lib = None
        self.node.set_reserved_vram(3)
        self.control.init.assert_not_called()
        self.assertEqual(self.mm.EXTRA_RESERVED_VRAM, 3 * GIB)

    def test_missing_aimdo_keeps_standard_reserved_memory(self):
        with patch.dict(sys.modules, {"comfy_aimdo": None, "comfy_aimdo.control": None}):
            with patch("builtins.print"):
                self.node.set_reserved_vram(3)
        self.assertEqual(self.mm.EXTRA_RESERVED_VRAM, 3 * GIB)

    def test_runtime_setter_effective_value_is_preserved(self):
        def runtime_setter(value):
            self.mm.EXTRA_RESERVED_VRAM = max(GIB, int(value * GIB))
        self.mm.set_extra_reserved_vram = Mock(side_effect=runtime_setter)
        self.node.set_reserved_vram(0)
        self.mm.set_extra_reserved_vram.assert_called_once_with(0)
        self.control.lib.set_simple_vram_headroom.assert_called_once_with(GIB)

    def test_runtime_setter_without_dynamic_sync_still_updates_aimdo(self):
        self.mm.set_extra_reserved_vram = lambda value: setattr(self.mm, "EXTRA_RESERVED_VRAM", int(value * GIB))
        self.node.set_reserved_vram(4)
        self.control.lib.set_simple_vram_headroom.assert_called_once_with(4 * GIB)

    def test_failed_native_update_does_not_reinitialize(self):
        self.control.lib.set_simple_vram_headroom.side_effect = RuntimeError("unavailable")
        with patch("builtins.print") as output:
            self.node.set_reserved_vram(2)
        self.assertTrue(output.called)
        self.control.init.assert_not_called()
        self.assertEqual(self.mm.EXTRA_RESERVED_VRAM, 2 * GIB)

    def test_manual_node_keeps_input_output_and_cleanup_contract(self):
        value = object()
        result = self.node.ReservedVRAMSetter().set_vram(
            3, mode="manual", seed=42, anything=value, clean_gpu_before=False,
        )
        self.assertEqual(result, (value, 42, 3))
        self.mm.unload_all_models.assert_not_called()
        self.control.lib.set_simple_vram_headroom.assert_called_once_with(3 * GIB)

    def test_auto_node_keeps_limit_and_cleanup(self):
        with patch.object(self.node, "get_gpu_memory_info", return_value=(24, 4)):
            result = self.node.ReservedVRAMSetter().set_vram(
                0.6, mode="auto", seed=42, anything="input", auto_max_reserved=4.5,
            )
        self.assertEqual(result, ("input", 42, 4.5))
        self.mm.unload_all_models.assert_called_once()
        self.mm.soft_empty_cache.assert_called_once()
        self.control.lib.set_simple_vram_headroom.assert_called_once_with(int(4.5 * GIB))

    def test_only_original_node_name_is_registered(self):
        self.assertEqual(self.node.NODE_CLASS_MAPPINGS, {
            "ReservedVRAMSetter": self.node.ReservedVRAMSetter,
        })
        self.assertEqual(set(self.node.NODE_DISPLAY_NAME_MAPPINGS), {"ReservedVRAMSetter"})
        self.assertFalse(getattr(self.node.ReservedVRAMSetter, "DEPRECATED", False))

    def test_prefers_public_aimdo_setter_in_0_6_0(self):
        public_setter = Mock()
        self.control.set_simple_vram_headroom = public_setter
        self.node.set_reserved_vram(3.5)
        public_setter.assert_called_once_with(int(3.5 * GIB))
        self.control.lib.set_simple_vram_headroom.assert_not_called()
        self.control.init.assert_not_called()

    def test_auto_mode_subtracts_aimdo_self_vram_when_not_cleaning(self):
        devctx = object()
        self.control.get_devctx = Mock(return_value=devctx)
        self.control.lib.get_total_vram_usage = Mock(return_value=18 * GIB)
        with patch.object(self.node, "get_gpu_memory_info", return_value=(24.0, 21.0)):
            result = self.node.ReservedVRAMSetter().set_vram(
                0.6, mode="auto", seed=7, anything="x", clean_gpu_before=False,
            )
        self.assertEqual(result, ("x", 7, 3.6))
        self.mm.unload_all_models.assert_not_called()
        self.control.get_devctx.assert_called_once_with(0)
        self.control.lib.get_total_vram_usage.assert_called_once_with(devctx)
        self.control.lib.set_simple_vram_headroom.assert_called_once_with(int(3.6 * GIB))

    def test_auto_mode_subtracts_torch_reserved_without_dynamic_vram(self):
        self.memory.aimdo_enabled = False
        fake_torch = types.SimpleNamespace(
            cuda=types.SimpleNamespace(
                is_available=lambda: True,
                is_initialized=lambda: True,
                current_device=lambda: 0,
                memory_reserved=lambda idx=0: 14 * GIB,
            )
        )
        with patch.dict(sys.modules, {"torch": fake_torch}):
            with patch.object(self.node, "get_gpu_memory_info", return_value=(24.0, 16.5)):
                result = self.node.ReservedVRAMSetter().set_vram(
                    0.5, mode="auto", seed=1, anything="ok", clean_gpu_before=False,
                )
        self.assertEqual(result, ("ok", 1, 3.0))
        self.assertEqual(self.mm.EXTRA_RESERVED_VRAM, int(3.0 * GIB))

    def test_auto_mode_uses_nvml_pid_memory_and_ignores_windows_none(self):
        import os
        my_pid = os.getpid()
        handle = object()
        self.node.pynvml = types.SimpleNamespace(
            nvmlDeviceGetHandleByIndex=Mock(return_value=handle),
            nvmlDeviceGetComputeRunningProcesses=Mock(return_value=[
                types.SimpleNamespace(pid=my_pid, usedGpuMemory=None),
            ]),
        )
        self.node.pynvml_installed = True
        self.memory.aimdo_enabled = False
        fake_torch = types.SimpleNamespace(
            cuda=types.SimpleNamespace(
                is_available=lambda: True,
                is_initialized=lambda: True,
                current_device=lambda: 0,
                memory_reserved=lambda idx=0: 10 * GIB,
            )
        )
        with patch.dict(sys.modules, {"torch": fake_torch}):
            self.assertAlmostEqual(self.node.get_process_vram_used_gb(0), 10.0)
            self.node.pynvml.nvmlDeviceGetComputeRunningProcesses.return_value = [
                types.SimpleNamespace(pid=my_pid, usedGpuMemory=12 * GIB),
            ]
            self.assertAlmostEqual(self.node.get_process_vram_used_gb(0), 12.0)

    def test_current_device_index_respects_model_management_device(self):
        self.mm.get_torch_device = Mock(return_value=types.SimpleNamespace(type="cuda", index=2))
        self.assertEqual(self.node.get_current_device_index(), 2)
        handle = object()
        self.node.pynvml = types.SimpleNamespace(
            nvmlDeviceGetHandleByIndex=Mock(return_value=handle),
            nvmlDeviceGetMemoryInfo=Mock(return_value=types.SimpleNamespace(total=24 * GIB, used=5 * GIB)),
        )
        self.node.pynvml_installed = True
        with patch.dict(sys.modules, {"torch": None}):
            total, used = self.node.get_gpu_memory_info()
        self.assertEqual((total, used), (24.0, 5.0))
        self.node.pynvml.nvmlDeviceGetHandleByIndex.assert_called_once_with(2)


if __name__ == "__main__":
    unittest.main()
