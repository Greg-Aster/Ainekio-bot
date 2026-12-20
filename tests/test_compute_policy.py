"""Unit tests for the authoritative GPU/CPU compute policy resolver."""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from gateway.compute_policy import (
    DEFAULT_SAFETY_RESERVE_MIB,
    GpuDeviceInfo,
    configure_worker_cuda_visibility,
    onnx_providers_for_device,
    query_nvidia_smi_gpus,
    resolve_compute_device,
    resolve_llama_server_device_args,
)
from gateway.detector_backend import DetectorBackend
from experiments.freestyle.generator import build_standalone_llama_server_command


def _dndiy_gpus(
    *,
    gpu0_free_mib: float = 480.0,
    gpu1_free_mib: float = 7078.0,
) -> list[GpuDeviceInfo]:
    return [
        GpuDeviceInfo(
            physical_index=0,
            uuid="GPU-c488fae8-12f0-51ee-24af-a5c40550d2e1",
            name="NVIDIA GeForce RTX 4080",
            total_mib=16376.0,
            free_mib=gpu0_free_mib,
        ),
        GpuDeviceInfo(
            physical_index=1,
            uuid="GPU-612d596d-7372-1d62-b6f6-20b0b9567fb6",
            name="NVIDIA GeForce RTX 2070 SUPER",
            total_mib=8192.0,
            free_mib=gpu1_free_mib,
        ),
    ]


class ComputePolicyTests(unittest.TestCase):
    def test_smallest_fit_selects_secondary_2070_whether_primary_4080_is_saturated_or_idle(self):
        # 1. RTX 4080 saturated by qwen4-35b-a3b (480 MiB free), RTX 2070 SUPER free (7078 MiB).
        events: list[dict[str, object]] = []
        saturated = resolve_compute_device(
            "auto",
            required_vram_mib=440.0,
            min_free_vram_mib=768.0,
            gpus=_dndiy_gpus(gpu0_free_mib=480.0, gpu1_free_mib=7078.0),
            env={},
            workload="vision-detector",
            logger=events.append,
        )
        self.assertEqual(saturated.selected_device, "cuda:1")
        self.assertEqual(saturated.backend, "cuda")
        self.assertEqual(saturated.physical_index, 1)
        self.assertEqual(saturated.gpu_uuid, "GPU-612d596d-7372-1d62-b6f6-20b0b9567fb6")
        self.assertIsNone(saturated.fallback_reason)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["selected_device"], "cuda:1")
        self.assertEqual(events[0]["policy"], "auto")

        # 2. Both GPUs completely idle: smallest_fit still selects GPU 1 (8 GiB 2070 SUPER)
        # so GPU 0 (16 GiB 4080) stays unfragmented for qwen4-35b-a3b wake-ups.
        both_idle = resolve_compute_device(
            "auto",
            required_vram_mib=440.0,
            min_free_vram_mib=768.0,
            gpus=_dndiy_gpus(gpu0_free_mib=15928.0, gpu1_free_mib=7078.0),
            env={},
            workload="vision-detector",
        )
        self.assertEqual(both_idle.selected_device, "cuda:1")
        self.assertEqual(both_idle.physical_index, 1)

        # 3. most_free strategy (for heavy RL training) selects the 16 GiB card when idle,
        # and shifts to GPU 1 when GPU 0 is occupied by the 35B LLM.
        train_idle = resolve_compute_device(
            "auto",
            required_vram_mib=2048.0,
            min_free_vram_mib=768.0,
            strategy="most_free",
            gpus=_dndiy_gpus(gpu0_free_mib=15928.0, gpu1_free_mib=7078.0),
            env={},
        )
        self.assertEqual(train_idle.selected_device, "cuda:0")

        train_llm_loaded = resolve_compute_device(
            "auto",
            required_vram_mib=2048.0,
            min_free_vram_mib=768.0,
            strategy="most_free",
            gpus=_dndiy_gpus(gpu0_free_mib=612.0, gpu1_free_mib=7078.0),
            env={},
        )
        self.assertEqual(train_llm_loaded.selected_device, "cuda:1")

    def test_single_gpu_laptop_selects_cuda0(self):
        laptop_gpu = [
            GpuDeviceInfo(
                physical_index=0,
                uuid="GPU-laptop-rtx4060",
                name="NVIDIA GeForce RTX 4060 Laptop GPU",
                total_mib=8188.0,
                free_mib=6400.0,
            )
        ]
        sel = resolve_compute_device(
            "auto",
            required_vram_mib=1150.0,
            min_free_vram_mib=DEFAULT_SAFETY_RESERVE_MIB,
            gpus=laptop_gpu,
            env={},
        )
        self.assertEqual(sel.selected_device, "cuda:0")
        self.assertEqual(sel.backend, "cuda")
        self.assertEqual(sel.gpu_uuid, "GPU-laptop-rtx4060")
        self.assertIsNone(sel.fallback_reason)

    def test_insufficient_vram_falls_back_cleanly_to_cpu_with_telemetry(self):
        sel = resolve_compute_device(
            "auto",
            required_vram_mib=1150.0,
            min_free_vram_mib=768.0,
            gpus=_dndiy_gpus(gpu0_free_mib=410.0, gpu1_free_mib=1400.0),
            env={},
            workload="depth-motion",
        )
        self.assertEqual(sel.selected_device, "cpu")
        self.assertEqual(sel.backend, "cpu")
        self.assertEqual(sel.fallback_reason, "insufficient_free_vram")
        self.assertEqual(sel.free_mib, 1400.0)

    def test_zero_gpu_missing_nvidia_smi_and_missing_cuda_runtime_fall_back_to_cpu(self):
        with patch("gateway.compute_policy.subprocess.run", side_effect=FileNotFoundError("nvidia-smi")):
            self.assertEqual(query_nvidia_smi_gpus(env={}), [])
            no_smi = resolve_compute_device("auto", required_vram_mib=440.0, env={})
            self.assertEqual(no_smi.selected_device, "cpu")
            self.assertEqual(no_smi.fallback_reason, "no_nvidia_gpu")

        hidden = resolve_compute_device(
            "auto",
            required_vram_mib=440.0,
            gpus=_dndiy_gpus(),
            env={"CUDA_VISIBLE_DEVICES": ""},
        )
        self.assertEqual(hidden.selected_device, "cpu")
        self.assertEqual(hidden.fallback_reason, "cuda_hidden_by_env")

        no_runtime = resolve_compute_device(
            "auto",
            required_vram_mib=440.0,
            runtime="onnxruntime",
            cuda_available=False,
            gpus=_dndiy_gpus(),
            env={},
        )
        self.assertEqual(no_runtime.selected_device, "cpu")
        self.assertEqual(no_runtime.fallback_reason, "cuda_runtime_unavailable")

    def test_explicit_cpu_cuda_index_uuid_and_visible_devices_reindexing(self):
        with patch("gateway.compute_policy.subprocess.run") as mock_run:
            cpu_sel = resolve_compute_device("cpu", required_vram_mib=500.0, env={})
            self.assertEqual(cpu_sel.selected_device, "cpu")
            self.assertIsNone(cpu_sel.fallback_reason)
            mock_run.assert_not_called()

        # Explicit index override
        idx_sel = resolve_compute_device(
            "cuda:1",
            required_vram_mib=440.0,
            min_free_vram_mib=500.0,
            gpus=_dndiy_gpus(),
            env={},
        )
        self.assertEqual(idx_sel.selected_device, "cuda:1")
        self.assertEqual(idx_sel.physical_index, 1)

        # Explicit UUID override (both cuda:GPU-... and bare GPU-...)
        for raw_policy in (
            "cuda:GPU-612d596d-7372-1d62-b6f6-20b0b9567fb6",
            "GPU-612d596d-7372-1d62-b6f6-20b0b9567fb6",
        ):
            uuid_sel = resolve_compute_device(
                raw_policy,
                required_vram_mib=440.0,
                min_free_vram_mib=500.0,
                gpus=_dndiy_gpus(),
                env={},
            )
            self.assertEqual(uuid_sel.selected_device, "cuda:1")
            self.assertEqual(uuid_sel.gpu_uuid, "GPU-612d596d-7372-1d62-b6f6-20b0b9567fb6")

        # When CUDA_VISIBLE_DEVICES="1", physical GPU 1 becomes logical cuda:0!
        masked_sel = resolve_compute_device(
            "auto",
            required_vram_mib=440.0,
            min_free_vram_mib=500.0,
            gpus=_dndiy_gpus(),
            env={"CUDA_VISIBLE_DEVICES": "1"},
        )
        self.assertEqual(masked_sel.selected_device, "cuda:0")
        self.assertEqual(masked_sel.physical_index, 1)
        self.assertEqual(masked_sel.logical_index, 0)

        # Missing target ordinal falls back cleanly
        missing_idx = resolve_compute_device(
            "cuda:3",
            required_vram_mib=440.0,
            gpus=_dndiy_gpus(),
            env={},
        )
        self.assertEqual(missing_idx.selected_device, "cpu")
        self.assertEqual(missing_idx.fallback_reason, "requested_gpu_not_found")

        # Malformed policy rejected immediately
        with self.assertRaises(ValueError):
            resolve_compute_device("cuda:bad", gpus=_dndiy_gpus(), env={})
        with self.assertRaises(ValueError):
            onnx_providers_for_device("cuda:bad")

    def test_worker_visibility_and_standalone_freestyle_llama_server_flags(self):
        env_worker: dict[str, str] = {}
        worker_dev = configure_worker_cuda_visibility(
            env_worker,
            gpu_free_mib=_dndiy_gpus(gpu0_free_mib=15000.0, gpu1_free_mib=7000.0),
        )
        self.assertEqual(worker_dev, "cuda:1")
        self.assertEqual(env_worker["CUDA_VISIBLE_DEVICES"], "1")

        gpu_args, gpu_sel = resolve_llama_server_device_args(
            "auto",
            required_vram_mib=1155.0,
            min_free_vram_mib=768.0,
            gpus=_dndiy_gpus(gpu0_free_mib=500.0, gpu1_free_mib=7078.0),
            env={},
        )
        self.assertEqual(gpu_sel.selected_device, "cuda:1")
        self.assertIn("CUDA1", gpu_args)
        self.assertIn("--flash-attn", gpu_args)

        cpu_args, cpu_sel = resolve_llama_server_device_args(
            "auto",
            required_vram_mib=1155.0,
            min_free_vram_mib=768.0,
            gpus=[],
            env={},
        )
        self.assertEqual(cpu_sel.selected_device, "cpu")
        self.assertEqual(cpu_args, ["--device", "none", "-ngl", "0", "--fit", "off"])

        with TemporaryDirectory() as tmp:
            bin_path = Path(tmp) / "llama-server"
            model_path = Path(tmp) / "freestyle.gguf"
            bin_path.write_text("#!/bin/sh\n")
            model_path.write_bytes(b"gguf")
            cmd, telemetry = build_standalone_llama_server_command(
                bin_path,
                model_file=model_path,
                alias="environment-0.8b-base",
                port=18080,
                device_policy="auto",
                gpus=_dndiy_gpus(),
                env={},
                log=False,
            )
            self.assertIn("CUDA1", cmd)
            self.assertEqual(telemetry["selected_device"], "cuda:1")

    def test_detector_backend_auto_resolves_smallest_fit_and_falls_back_on_session_init_error(self):
        session = SimpleNamespace(
            get_inputs=lambda: [SimpleNamespace(name="pixel_values")],
            get_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
            run=Mock(
                return_value=[
                    np.zeros((1, 1, 4), dtype=np.float32),
                    np.zeros((1, 1), dtype=np.float32),
                    np.zeros((1, 1), dtype=np.int64),
                ]
            ),
        )
        fake_ort = SimpleNamespace(
            SessionOptions=lambda: SimpleNamespace(intra_op_num_threads=1, inter_op_num_threads=1),
            InferenceSession=Mock(return_value=session),
            get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
        )
        with (
            TemporaryDirectory() as tmp,
            patch.dict("sys.modules", {"onnxruntime": fake_ort}),
            patch("gateway.compute_policy.query_nvidia_smi_gpus", return_value=_dndiy_gpus()),
        ):
            onnx_file = Path(tmp) / "det.onnx"
            onnx_file.write_bytes(b"onnx")
            (Path(tmp) / "det.json").write_text(
                '{"schema":"ainekio-onnx-detector-v1","image_size":640,"classes":{"0":"person"}}'
            )
            backend = DetectorBackend(str(onnx_file), device="auto", image_size=640)
            self.assertEqual(backend.device, "cuda:1")
            called_providers = fake_ort.InferenceSession.call_args.kwargs["providers"]
            self.assertEqual(called_providers[0][0], "CUDAExecutionProvider")
            self.assertEqual(called_providers[0][1]["device_id"], 1)
            self.assertEqual(called_providers[0][1]["arena_extend_strategy"], "kSameAsRequested")

            # Simulate broken cuDNN / runtime CUDA init error -> clean CPU fallback
            cpu_session = SimpleNamespace(
                get_inputs=lambda: [SimpleNamespace(name="pixel_values")],
                get_providers=lambda: ["CPUExecutionProvider"],
                run=session.run,
            )
            fake_ort.InferenceSession = Mock(side_effect=[RuntimeError("libcudnn.so missing"), cpu_session])
            fallback_backend = DetectorBackend(str(onnx_file), device="auto", image_size=640)
            self.assertEqual(fallback_backend.device, "cpu")
            self.assertEqual(fake_ort.InferenceSession.call_count, 2)


if __name__ == "__main__":
    unittest.main()
