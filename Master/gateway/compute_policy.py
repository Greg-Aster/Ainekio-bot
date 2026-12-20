"""Authoritative hardware capability and free-VRAM compute device resolver.

Probes visible NVIDIA GPUs via nvidia-smi before CUDA runtime initialization so
device selection never allocates an unwanted primary CUDA context (~250-300 MiB)
on a saturated primary LLM card. Supports smallest-fit sidecar placement onto
secondary GPUs and deterministic fallback to CPU when no GPU or free VRAM exists.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import math
import os
import subprocess
import sys
import tempfile
from typing import Callable, Mapping, Sequence


DEFAULT_SAFETY_RESERVE_MIB = 768.0
VALID_STRATEGIES = frozenset({"smallest_fit", "most_free"})
VALID_RUNTIMES = frozenset({"any", "onnxruntime", "torch", "llama_cpp"})

_ORT_CUDA_DLLS_PRELOADED = False


@dataclass(frozen=True)
class GpuDeviceInfo:
    physical_index: int
    uuid: str
    name: str
    total_mib: float
    free_mib: float
    logical_index: int | None = None

    def __post_init__(self) -> None:
        if self.logical_index is None:
            object.__setattr__(self, "logical_index", self.physical_index)


@dataclass(frozen=True)
class ComputeSelection:
    workload: str
    policy: str
    selected_device: str
    backend: str
    physical_index: int | None
    logical_index: int | None
    gpu_uuid: str | None
    gpu_name: str | None
    total_mib: float | None
    free_mib: float | None
    required_mib: float
    reserve_mib: float
    fallback_reason: str | None = None

    def telemetry(self) -> dict[str, object]:
        return {
            "workload": self.workload,
            "policy": self.policy,
            "selected_device": self.selected_device,
            "gpu_uuid": self.gpu_uuid,
            "free_mib": round(self.free_mib, 1) if self.free_mib is not None else None,
            "required_mib": round(self.required_mib, 1),
            "reserve_mib": round(self.reserve_mib, 1),
            "fallback_reason": self.fallback_reason,
        }


def emit_compute_telemetry(
    selection: ComputeSelection,
    *,
    logger: Callable[[dict[str, object]], None] | None = None,
) -> None:
    payload = selection.telemetry()
    if logger is not None:
        logger(payload)
        return
    print(f"[compute-policy] {json.dumps(payload, sort_keys=False)}", file=sys.stderr, flush=True)


def preload_ort_cuda_dlls(ort) -> None:
    """Resolve wheel-bundled CUDA/cuDNN shared libraries (e.g. nvidia-cudnn in venv) for ONNX Runtime."""
    global _ORT_CUDA_DLLS_PRELOADED
    if _ORT_CUDA_DLLS_PRELOADED:
        return
    _ORT_CUDA_DLLS_PRELOADED = True
    preload = getattr(ort, "preload_dlls", None)
    if callable(preload):
        try:
            preload(cuda=True, cudnn=True)
        except TypeError:
            try:
                preload()
            except Exception:
                pass
        except Exception:
            pass


def import_onnxruntime():
    """Import onnxruntime without printing spurious virtual-DRM (evdi) sysfs probe warnings."""
    existing = sys.modules.get("onnxruntime")
    if existing is not None:
        preload_ort_cuda_dlls(existing)
        return existing
    saved_fd = None
    capture_file = None
    try:
        sys.stderr.flush()
        saved_fd = os.dup(2)
        capture_file = tempfile.TemporaryFile(mode="w+b")
        os.dup2(capture_file.fileno(), 2)
    except OSError:
        if saved_fd is not None:
            try:
                os.close(saved_fd)
            except OSError:
                pass
            saved_fd = None
        if capture_file is not None:
            capture_file.close()
            capture_file = None

    try:
        import onnxruntime as ort
    finally:
        if saved_fd is not None:
            try:
                sys.stderr.flush()
                os.dup2(saved_fd, 2)
            finally:
                os.close(saved_fd)
            if capture_file is not None:
                capture_file.seek(0)
                captured = capture_file.read()
                capture_file.close()
                for line in captured.splitlines(keepends=True):
                    if b"device_discovery.cc" in line and b"/sys/class/drm/" in line and b"device/vendor" in line:
                        continue
                    os.write(2, line)

    try:
        ort.set_default_logger_severity(3)
    except Exception:
        pass
    preload_ort_cuda_dlls(ort)
    return ort


def onnx_providers_for_device(device: str) -> list[object]:
    """Build ONNX Runtime provider list enforcing kSameAsRequested CUDA arena allocation."""
    normalized = str(device or "cpu").strip().lower()
    if normalized in {"", "cpu", "none"}:
        return ["CPUExecutionProvider"]
    if normalized == "cuda" or normalized.startswith("cuda:"):
        device_id = 0
        if ":" in normalized:
            suffix = normalized.split(":", 1)[1].strip()
            if not suffix.isdigit():
                raise ValueError(f"Invalid CUDA device specification: {device!r}")
            device_id = int(suffix)
        return [
            (
                "CUDAExecutionProvider",
                {
                    "device_id": device_id,
                    "arena_extend_strategy": "kSameAsRequested",
                    "cudnn_conv_algo_search": "HEURISTIC",
                },
            ),
            "CPUExecutionProvider",
        ]
    raise ValueError(f"Invalid ONNX execution device specification: {device!r}")


def is_ort_cuda_available(ort_module=None) -> bool:
    """Check whether ONNX Runtime exposes CUDAExecutionProvider without opening a GPU context."""
    try:
        ort = import_onnxruntime() if ort_module is None else ort_module
    except ImportError:
        return False
    get_providers = getattr(ort, "get_available_providers", None)
    if not callable(get_providers):
        return False
    try:
        return "CUDAExecutionProvider" in set(get_providers())
    except Exception:
        return False


def is_torch_cuda_available(torch_module=None) -> bool:
    """Check whether PyTorch has CUDA runtime support without allocating GPU tensors."""
    try:
        if torch_module is None:
            import torch as torch_module
    except ImportError:
        return False
    cuda = getattr(torch_module, "cuda", None)
    is_avail = getattr(cuda, "is_available", None)
    if not callable(is_avail):
        return False
    try:
        return bool(is_avail())
    except Exception:
        return False


def is_cuda_oom(error: BaseException) -> bool:
    """Detect PyTorch, ONNX Runtime, or CUDA driver out-of-memory errors."""
    name = type(error).__name__.lower()
    if "outofmemory" in name:
        return True
    message = str(error).lower()
    return any(
        token in message
        for token in (
            "cuda out of memory",
            "cuda error: out of memory",
            "cudaerrormemoryallocation",
            "failed to allocate memory",
            "bfcarena",
        )
    )


def _is_cuda_hidden_value(raw_visible: str | None) -> bool:
    if raw_visible is None:
        return False
    cleaned = raw_visible.strip().lower()
    return cleaned in {"", "-1", "none", "void"}


def filter_visible_gpus(
    devices: Sequence[GpuDeviceInfo],
    raw_visible: str | None,
) -> list[GpuDeviceInfo]:
    """Filter and re-index physical GPUs according to CUDA_VISIBLE_DEVICES semantics."""
    ordered_physical = sorted(devices, key=lambda d: d.physical_index)
    if raw_visible is None:
        return [replace(dev, logical_index=pos) for pos, dev in enumerate(ordered_physical)]
    if _is_cuda_hidden_value(raw_visible):
        return []

    visible: list[GpuDeviceInfo] = []
    seen_physical: set[int] = set()
    for raw_token in raw_visible.split(","):
        token = raw_token.strip()
        if not token:
            continue
        if token in {"-1", "none", "void"}:
            # CUDA stops enumerating devices at the first invalid/-1 sentinel.
            break
        matched: GpuDeviceInfo | None = None
        if token.isdigit():
            phys_idx = int(token)
            matched = next((d for d in ordered_physical if d.physical_index == phys_idx), None)
        else:
            lowered = token.lower()
            matched = next(
                (
                    d
                    for d in ordered_physical
                    if d.uuid and (d.uuid.lower() == lowered or d.uuid.lower().startswith(lowered))
                ),
                None,
            )
        if matched is None:
            continue
        if matched.physical_index not in seen_physical:
            seen_physical.add(matched.physical_index)
            visible.append(replace(matched, logical_index=len(visible)))
    return visible


def query_nvidia_smi_gpus(
    env: Mapping[str, str] | None = None,
    *,
    apply_visibility: bool = True,
) -> list[GpuDeviceInfo]:
    """Query physical GPU inventory and free VRAM via nvidia-smi without initializing CUDA."""
    target_env = os.environ if env is None else env
    raw_visible = target_env.get("CUDA_VISIBLE_DEVICES")
    if apply_visibility and _is_cuda_hidden_value(raw_visible):
        return []
    try:
        completed = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,uuid,name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0:
        return []

    physical: list[GpuDeviceInfo] = []
    for line in completed.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            idx = int(parts[0])
            uuid = parts[1]
            name = parts[2]
            total_mib = float(parts[3])
            free_mib = float(parts[4])
        except ValueError:
            continue
        if idx >= 0 and math.isfinite(total_mib) and math.isfinite(free_mib):
            physical.append(
                GpuDeviceInfo(
                    physical_index=idx,
                    uuid=uuid,
                    name=name,
                    total_mib=total_mib,
                    free_mib=free_mib,
                    logical_index=idx,
                )
            )
    if not apply_visibility:
        return sorted(physical, key=lambda d: d.physical_index)
    return filter_visible_gpus(physical, raw_visible)


def _coerce_gpu_inventory(
    gpus: Sequence[GpuDeviceInfo | tuple],
    raw_visible: str | None,
) -> list[GpuDeviceInfo]:
    coerced: list[GpuDeviceInfo] = []
    for item in gpus:
        if isinstance(item, GpuDeviceInfo):
            coerced.append(item)
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            idx = int(item[0])
            free_mib = float(item[1])
            coerced.append(
                GpuDeviceInfo(
                    physical_index=idx,
                    uuid=f"GPU-{idx}",
                    name=f"CUDA Device {idx}",
                    total_mib=free_mib,
                    free_mib=free_mib,
                    logical_index=idx,
                )
            )
        elif isinstance(item, (tuple, list)) and len(item) >= 3:
            idx = int(item[0])
            total_mib = float(item[1])
            free_mib = float(item[2])
            uuid = str(item[3]) if len(item) >= 4 else f"GPU-{idx}"
            name = str(item[4]) if len(item) >= 5 else f"CUDA Device {idx}"
            coerced.append(
                GpuDeviceInfo(
                    physical_index=idx,
                    uuid=uuid,
                    name=name,
                    total_mib=total_mib,
                    free_mib=free_mib,
                    logical_index=idx,
                )
            )
        else:
            raise TypeError(f"Unsupported GPU descriptor: {item!r}")
    return filter_visible_gpus(coerced, raw_visible)


def _parse_policy(device_policy: str | None) -> tuple[str, str, int | None, str | None]:
    """Return (normalized_label, kind, target_index, target_uuid)."""
    raw = "auto" if device_policy is None else str(device_policy).strip()
    if not raw:
        return ("auto", "auto", None, None)
    lowered = raw.lower()
    if lowered in {"cpu", "none"}:
        return ("cpu", "cpu", None, None)
    if lowered in {"auto", "gpu", "cuda"}:
        return (lowered, "auto", None, None)
    if lowered.startswith("gpu-") or lowered.startswith("mig-"):
        return (f"cuda:{raw}", "uuid", None, raw)
    if lowered.startswith("cuda:"):
        suffix = raw.split(":", 1)[1].strip()
        if not suffix:
            raise ValueError(f"Invalid compute device policy: {device_policy!r}")
        if suffix.isdigit():
            return (f"cuda:{int(suffix)}", "index", int(suffix), None)
        lowered_suffix = suffix.lower()
        if lowered_suffix.startswith("gpu-") or lowered_suffix.startswith("mig-"):
            return (f"cuda:{suffix}", "uuid", None, suffix)
        raise ValueError(f"Invalid compute device policy: {device_policy!r}")
    raise ValueError(f"Invalid compute device policy: {device_policy!r}")


def _check_runtime_cuda(runtime: str, cuda_available: bool | Callable[[], bool] | None) -> bool:
    if cuda_available is not None:
        return bool(cuda_available() if callable(cuda_available) else cuda_available)
    if runtime in {"any", "llama_cpp"}:
        return True
    if runtime == "onnxruntime":
        return is_ort_cuda_available()
    if runtime == "torch":
        return is_torch_cuda_available()
    raise ValueError(f"Unsupported compute runtime: {runtime!r}")


def resolve_compute_device(
    device_policy: str | None = "auto",
    *,
    required_vram_mib: float = 0.0,
    min_free_vram_mib: float = DEFAULT_SAFETY_RESERVE_MIB,
    strategy: str = "smallest_fit",
    runtime: str = "any",
    cuda_available: bool | Callable[[], bool] | None = None,
    gpus: Sequence[GpuDeviceInfo | tuple] | None = None,
    env: Mapping[str, str] | None = None,
    workload: str = "compute",
    log: bool = False,
    logger: Callable[[dict[str, object]], None] | None = None,
) -> ComputeSelection:
    """Resolve the best execution device for a workload with automatic CPU fallback."""
    if strategy not in VALID_STRATEGIES:
        raise ValueError(f"Unsupported GPU selection strategy: {strategy!r}")
    if runtime not in VALID_RUNTIMES:
        raise ValueError(f"Unsupported compute runtime: {runtime!r}")
    if not math.isfinite(required_vram_mib) or required_vram_mib < 0.0:
        raise ValueError("required_vram_mib must be a finite non-negative number")
    if not math.isfinite(min_free_vram_mib) or min_free_vram_mib < 0.0:
        raise ValueError("min_free_vram_mib must be a finite non-negative number")

    normalized_policy, kind, target_index, target_uuid = _parse_policy(device_policy)
    req_mib = float(required_vram_mib)
    res_mib = float(min_free_vram_mib)
    threshold_mib = req_mib + res_mib

    def finalize(selection: ComputeSelection) -> ComputeSelection:
        if log or logger is not None:
            emit_compute_telemetry(selection, logger=logger)
        return selection

    if kind == "cpu":
        return finalize(
            ComputeSelection(
                workload=workload,
                policy=normalized_policy,
                selected_device="cpu",
                backend="cpu",
                physical_index=None,
                logical_index=None,
                gpu_uuid=None,
                gpu_name=None,
                total_mib=None,
                free_mib=None,
                required_mib=req_mib,
                reserve_mib=res_mib,
                fallback_reason=None,
            )
        )

    target_env = os.environ if env is None else env
    raw_visible = target_env.get("CUDA_VISIBLE_DEVICES")
    if _is_cuda_hidden_value(raw_visible):
        return finalize(
            ComputeSelection(
                workload=workload,
                policy=normalized_policy,
                selected_device="cpu",
                backend="cpu",
                physical_index=None,
                logical_index=None,
                gpu_uuid=None,
                gpu_name=None,
                total_mib=None,
                free_mib=None,
                required_mib=req_mib,
                reserve_mib=res_mib,
                fallback_reason="cuda_hidden_by_env",
            )
        )

    devices = (
        query_nvidia_smi_gpus(target_env, apply_visibility=True)
        if gpus is None
        else _coerce_gpu_inventory(gpus, raw_visible)
    )
    if not devices:
        return finalize(
            ComputeSelection(
                workload=workload,
                policy=normalized_policy,
                selected_device="cpu",
                backend="cpu",
                physical_index=None,
                logical_index=None,
                gpu_uuid=None,
                gpu_name=None,
                total_mib=None,
                free_mib=None,
                required_mib=req_mib,
                reserve_mib=res_mib,
                fallback_reason="no_nvidia_gpu",
            )
        )

    if not _check_runtime_cuda(runtime, cuda_available):
        best_free = max((d.free_mib for d in devices), default=None)
        return finalize(
            ComputeSelection(
                workload=workload,
                policy=normalized_policy,
                selected_device="cpu",
                backend="cpu",
                physical_index=None,
                logical_index=None,
                gpu_uuid=None,
                gpu_name=None,
                total_mib=None,
                free_mib=best_free,
                required_mib=req_mib,
                reserve_mib=res_mib,
                fallback_reason="cuda_runtime_unavailable",
            )
        )

    if kind in {"index", "uuid"}:
        matched: GpuDeviceInfo | None = None
        if kind == "uuid" and target_uuid is not None:
            lowered = target_uuid.lower()
            matched = next(
                (d for d in devices if d.uuid.lower() == lowered or d.uuid.lower().startswith(lowered)),
                None,
            )
        elif kind == "index" and target_index is not None:
            matched = next((d for d in devices if d.logical_index == target_index), None)

        if matched is None:
            best_free = max((d.free_mib for d in devices), default=None)
            return finalize(
                ComputeSelection(
                    workload=workload,
                    policy=normalized_policy,
                    selected_device="cpu",
                    backend="cpu",
                    physical_index=None,
                    logical_index=None,
                    gpu_uuid=target_uuid,
                    gpu_name=None,
                    total_mib=None,
                    free_mib=best_free,
                    required_mib=req_mib,
                    reserve_mib=res_mib,
                    fallback_reason="requested_gpu_not_found",
                )
            )
        if matched.free_mib < threshold_mib:
            return finalize(
                ComputeSelection(
                    workload=workload,
                    policy=normalized_policy,
                    selected_device="cpu",
                    backend="cpu",
                    physical_index=matched.physical_index,
                    logical_index=matched.logical_index,
                    gpu_uuid=matched.uuid,
                    gpu_name=matched.name,
                    total_mib=matched.total_mib,
                    free_mib=matched.free_mib,
                    required_mib=req_mib,
                    reserve_mib=res_mib,
                    fallback_reason="insufficient_free_vram",
                )
            )
        return finalize(
            ComputeSelection(
                workload=workload,
                policy=normalized_policy,
                selected_device=f"cuda:{matched.logical_index}",
                backend="cuda",
                physical_index=matched.physical_index,
                logical_index=matched.logical_index,
                gpu_uuid=matched.uuid,
                gpu_name=matched.name,
                total_mib=matched.total_mib,
                free_mib=matched.free_mib,
                required_mib=req_mib,
                reserve_mib=res_mib,
                fallback_reason=None,
            )
        )

    qualifying = [d for d in devices if d.free_mib >= threshold_mib]
    if not qualifying:
        best = max(devices, key=lambda d: (d.free_mib, -d.physical_index))
        return finalize(
            ComputeSelection(
                workload=workload,
                policy=normalized_policy,
                selected_device="cpu",
                backend="cpu",
                physical_index=best.physical_index,
                logical_index=best.logical_index,
                gpu_uuid=best.uuid,
                gpu_name=best.name,
                total_mib=best.total_mib,
                free_mib=best.free_mib,
                required_mib=req_mib,
                reserve_mib=res_mib,
                fallback_reason="insufficient_free_vram",
            )
        )

    if strategy == "most_free":
        chosen = max(qualifying, key=lambda d: (d.free_mib, d.total_mib, -d.physical_index))
    else:
        chosen = min(qualifying, key=lambda d: (d.total_mib, d.free_mib, -d.physical_index))

    return finalize(
        ComputeSelection(
            workload=workload,
            policy=normalized_policy,
            selected_device=f"cuda:{chosen.logical_index}",
            backend="cuda",
            physical_index=chosen.physical_index,
            logical_index=chosen.logical_index,
            gpu_uuid=chosen.uuid,
            gpu_name=chosen.name,
            total_mib=chosen.total_mib,
            free_mib=chosen.free_mib,
            required_mib=req_mib,
            reserve_mib=res_mib,
            fallback_reason=None,
        )
    )


def configure_worker_cuda_visibility(
    env=None,
    *,
    gpu_free_mib: Sequence[GpuDeviceInfo | tuple] | None = None,
    min_free_mib: float | None = None,
    default_min_free_mib: float = 700.0,
    policy_env_var: str = "AINEKIO_DEPTH_DEVICE",
    min_free_env_var: str = "AINEKIO_DEPTH_MIN_FREE_VRAM_MIB",
    strategy: str = "smallest_fit",
    workload: str = "depth-motion",
    log: bool = False,
) -> str:
    """Pin CUDA_VISIBLE_DEVICES in an isolated worker before importing PyTorch/ComfyUI."""
    target_env = os.environ if env is None else env
    raw_policy = str(target_env.get(policy_env_var) or "auto").strip()
    if raw_policy.lower() in {"cpu", "none"}:
        target_env["CUDA_VISIBLE_DEVICES"] = ""
        return "cpu"

    raw_visible = target_env.get("CUDA_VISIBLE_DEVICES")
    if raw_visible is not None and not raw_visible.strip():
        return "cpu"

    if raw_visible is not None:
        tokens = [tok.strip() for tok in raw_visible.split(",") if tok.strip()]
        if tokens and any(not tok.isdigit() for tok in tokens) and gpu_free_mib is None:
            # Preserve explicit non-numeric UUID/MIG mask if caller did not supply inventory.
            devices = query_nvidia_smi_gpus(target_env, apply_visibility=True)
            if not devices:
                return f"cuda:{raw_visible.strip()}"

    if min_free_mib is not None:
        threshold_mib = float(min_free_mib)
    else:
        raw_min = target_env.get(min_free_env_var)
        threshold_mib = default_min_free_mib
        if raw_min is not None and str(raw_min).strip():
            try:
                parsed = float(raw_min)
                if math.isfinite(parsed) and parsed >= 0.0:
                    threshold_mib = parsed
            except ValueError:
                pass

    selection = resolve_compute_device(
        raw_policy,
        required_vram_mib=threshold_mib,
        min_free_vram_mib=0.0,
        strategy=strategy,
        runtime="any",
        gpus=gpu_free_mib,
        env=target_env,
        workload=workload,
        log=log,
    )
    if selection.backend == "cuda" and selection.physical_index is not None:
        target_env["CUDA_VISIBLE_DEVICES"] = str(selection.physical_index)
        return f"cuda:{selection.physical_index}"
    target_env["CUDA_VISIBLE_DEVICES"] = ""
    return "cpu"


def resolve_llama_server_device_args(
    device_policy: str | None = "auto",
    *,
    required_vram_mib: float = 1155.0,
    min_free_vram_mib: float = DEFAULT_SAFETY_RESERVE_MIB,
    fit_target_mib: int = 1024,
    strategy: str = "smallest_fit",
    gpus: Sequence[GpuDeviceInfo | tuple] | None = None,
    env: Mapping[str, str] | None = None,
    workload: str = "freestyle-llama-server",
    log: bool = False,
) -> tuple[list[str], ComputeSelection]:
    """Resolve adaptive llama-server CLI offload flags with clean CPU fallback."""
    selection = resolve_compute_device(
        device_policy,
        required_vram_mib=required_vram_mib,
        min_free_vram_mib=min_free_vram_mib,
        strategy=strategy,
        runtime="llama_cpp",
        gpus=gpus,
        env=env,
        workload=workload,
        log=log,
    )
    if selection.backend == "cuda" and selection.logical_index is not None:
        return (
            [
                "--device",
                f"CUDA{selection.logical_index}",
                "--split-mode",
                "none",
                "-ngl",
                "auto",
                "--fit",
                "on",
                "--fit-target",
                str(int(fit_target_mib)),
                "--flash-attn",
                "on",
            ],
            selection,
        )
    return (["--device", "none", "-ngl", "0", "--fit", "off"], selection)
