"""Stage 3 Head-to-Head Sub-1B `freestyle-dsl-v1` Translator Training & Metaphor Benchmark Harness.

Primary head-to-head Apache 2.0 candidates (`DEFAULT_BENCHMARK_PAIR`):
  1. `qwen3.5-0.8b` (`unsloth/Qwen3.5-0.8B`, text-only `Qwen3_5ForCausalLM` merged `Q4_K_M` GGUF,
     `enable_thinking=False`) — retains our strongest metaphor & open-ended miming semantics while
     cutting output from ~400 JSON float tokens to ~15–32 coarse integer DSL tokens.
  2. `granite-4.0-h-350m` (`ibm-granite/granite-4.0-h-350m`, `GraniteMoeHybridForCausalLM` Mamba2 +
     Attention hybrid merged `Q4_K_M` GGUF) — ultra-light ~350M Apache 2.0 edge challenger verified
     end-to-end with local Unsloth 2026.12 + `convert_hf_to_gguf.py` + `llama-quantize Q4_K_M`.
  (Optional fallback challengers `granite-4.0-350m` and `smollm2-360m` remain selectable via `--candidate`.)

Evaluates candidates on:
  1. Prefill + flat-GBNF decode latency & tokens/s on CPU (plus Radxa Dragon Q6A Cortex-A78 projection),
  2. 100% GBNF & `compile_freestyle_dsl` syntactic validity (`< 2 ms` compile time),
  3. Stance preservation across `stand`, `sit`, and `crouch` starting observations,
  4. Held-out unseen metaphor & open-ended miming physical pass rate in headless MuJoCo `v2_lab`
     (`0` falls, `0` self-collisions, ESP32-P4 `I²t` peak thermal load `<= 0.20`).

Modes:
  - `--mode dry-check [--verify-gguf-export]` (CPU-only, 0 GPU): Validates the held-out metaphor
    suite, GBNF grammar, and (with `--verify-gguf-export`) runs a 2-layer CPU Unsloth LoRA merge ->
    `convert_hf_to_gguf.py` -> `llama-quantize Q4_K_M` -> `llama-cli` GBNF decode + `compile_freestyle_dsl`
    verification for both `qwen3.5-0.8b` and `granite-4.0-h-350m`.
  - `--mode train --candidate qwen3.5-0.8b|granite-4.0-h-350m` (Launch ONLY once CUDA0 is free):
    Runs Unsloth LoRA SFT on `train.jsonl` / `val.jsonl` and exports merged text-only `Q4_K_M` GGUF.
  - `--mode eval-endpoint --endpoint http://127.0.0.1:8799/v1`: Evaluates a local `llama-server`
    serving a candidate `Q4_K_M` GGUF on the held-out unseen metaphor suite + MuJoCo/I2t oracle.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
MASTER_DIR = str(ROOT / "Master")
if MASTER_DIR not in sys.path:
    sys.path.insert(0, MASTER_DIR)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.freestyle.compact_wire import DSL_FORMAT, ProgramEncoding, model_query
from experiments.freestyle.continue_training import align_qwen_mlp
from experiments.freestyle.dsl_curriculum import (
    DSL_SYSTEM_PROMPT,
    EVAL_NOVEL_60_SUITE,
    SMOKE_CHOREOGRAPHIES,
    HeadlessMuJoCoOracle,
    evaluate_novel_benchmark_assertions,
    make_stance_observation,
)
from experiments.freestyle.neural_pose.goals import (
    FREESTYLE_DSL_GBNF_PATH,
    PoseManifold,
    compile_freestyle_dsl,
    validate_freestyle_dsl,
)

LLAMA_CPP_DIR = Path.home() / ".unsloth/llama.cpp"
CONVERT_HF_TO_GGUF = LLAMA_CPP_DIR / "convert_hf_to_gguf.py"
LLAMA_QUANTIZE = LLAMA_CPP_DIR / "llama-quantize"
LLAMA_COMPLETION = LLAMA_CPP_DIR / "llama-completion"

DEFAULT_BENCHMARK_PAIR = ("qwen3.5-0.8b", "granite-4.0-h-350m")

CANDIDATE_MODELS: dict[str, dict[str, object]] = {
    "qwen3.5-0.8b": {
        "hf_id": "unsloth/Qwen3.5-0.8B",
        "upstream_id": "Qwen/Qwen3.5-0.8B",
        "license": "Apache-2.0",
        "params_m": 800,
        "q4_km_mb_approx": 495,
        "text_only_qwen35": True,
        "enable_thinking": False,
        "target_modules": [
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "in_proj_qkv",
            "in_proj_z",
            "out_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ],
        "lora_r": 64,
        "lora_alpha": 128,
        "lora_dropout": 0.05,
        "lr": 1.6e-4,
    },
    "granite-4.0-h-350m": {
        "hf_id": "ibm-granite/granite-4.0-h-350m",
        "upstream_id": "ibm-granite/granite-4.0-h-350m",
        "license": "Apache-2.0",
        "params_m": 350,
        "q4_km_mb_approx": 230,
        "text_only_qwen35": False,
        "enable_thinking": None,
        "target_modules": [
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "in_proj",
            "out_proj",
            "input_linear",
            "output_linear",
        ],
        "lora_r": 32,
        "lora_alpha": 64,
        "lr": 2.4e-4,
    },
    "granite-4.0-350m": {
        "hf_id": "ibm-granite/granite-4.0-350m",
        "upstream_id": "ibm-granite/granite-4.0-350m",
        "license": "Apache-2.0",
        "params_m": 350,
        "q4_km_mb_approx": 235,
        "text_only_qwen35": False,
        "enable_thinking": None,
        "target_modules": [
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "input_linear",
            "output_linear",
        ],
        "lora_r": 32,
        "lora_alpha": 64,
        "lr": 2.4e-4,
    },
    "smollm2-360m": {
        "hf_id": "HuggingFaceTB/SmolLM2-360M-Instruct",
        "upstream_id": "HuggingFaceTB/SmolLM2-360M-Instruct",
        "license": "Apache-2.0",
        "params_m": 360,
        "q4_km_mb_approx": 235,
        "text_only_qwen35": False,
        "enable_thinking": None,
        "target_modules": [
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ],
        "lora_r": 32,
        "lora_alpha": 64,
        "lr": 2.5e-4,
    },
}

# Held-out unseen open-ended miming & metaphor prompts (strictly disjoint from procedural SFT templates)
HELD_OUT_METAPHOR_SUITE: list[dict[str, object]] = [
    {"id": "ho_biscuits_tea_stand", "stance": "stand", "preserve_stance": True, "request": "pretend like you are making biscuits and tea"},
    {"id": "ho_biscuits_tea_sit", "stance": "sit", "preserve_stance": True, "request": "pretend like you are making biscuits and tea"},
    {"id": "ho_cat_stalk_crouch", "stance": "crouch", "preserve_stance": True, "request": "stalk like a cat"},
    {"id": "ho_demon_stomp", "stance": "stand", "preserve_stance": True, "request": "stomp fiercely like an ancient demon"},
    {"id": "ho_shy_peek_sit", "stance": "sit", "preserve_stance": True, "request": "act shy and peek around from behind your paws"},
    {"id": "ho_orchestra_sit", "stance": "sit", "preserve_stance": True, "request": "conduct a tiny symphony orchestra"},
    {"id": "ho_cauldron_witch", "stance": "stand", "preserve_stance": True, "request": "stir a bubbling witch cauldron and cackle with delight"},
    {"id": "ho_window_washer", "stance": "sit", "preserve_stance": True, "request": "pretend to scrub a window clean in little circles"},
    {"id": "ho_royal_knight_bow", "stance": "stand", "preserve_stance": True, "request": "kneel and bow like a loyal knight before the queen"},
    {"id": "ho_earthquake_balance", "stance": "stand", "preserve_stance": True, "request": "brace wide like you are surfing through a small earthquake"},
    {"id": "ho_cold_shiver", "stance": "crouch", "preserve_stance": True, "request": "huddle low and shiver like you are out in the snow"},
    {"id": "ho_dj_groove", "stance": "stand", "preserve_stance": True, "request": "drop the bass and bounce like a club DJ"},
    {"id": "ho_truffle_pig", "stance": "stand", "preserve_stance": True, "request": "sniff around for truffles like a little pig and dig them up"},
    {"id": "ho_sleepy_lion", "stance": "stand", "preserve_stance": True, "request": "stretch out like a sleepy lion greeting the sunrise"},
    {"id": "ho_butterfly_reach", "stance": "sit", "preserve_stance": True, "request": "look up at a butterfly hovering above your nose and reach for it"},
    {"id": "ho_rock_drummer", "stance": "stand", "preserve_stance": True, "request": "drum an energetic rock solo with both front paws"},
    {"id": "ho_curious_owl", "stance": "sit", "preserve_stance": True, "request": "tilt your head like a curious owl listening intently"},
    {"id": "ho_startled_cucumber", "stance": "stand", "preserve_stance": True, "request": "recoil in shock like a cat seeing a cucumber"},
    {"id": "ho_impatient_customer", "stance": "stand", "preserve_stance": True, "request": "tap one paw impatiently while waiting in line"},
    {"id": "ho_championship_win", "stance": "stand", "preserve_stance": True, "request": "celebrate winning the world cup championship"},
    {"id": "ho_polite_no", "stance": "sit", "preserve_stance": True, "request": "shake your head no to decline broccoli"},
    {"id": "ho_sit_and_wave", "stance": "stand", "preserve_stance": False, "expected_target_stance": "sit", "request": "sit down politely and wave hello"},
    {"id": "ho_crouch_and_scan", "stance": "stand", "preserve_stance": False, "expected_target_stance": "crouch", "request": "drop low into a tactical crouch and scan the room"},
    {"id": "ho_stand_from_sit", "stance": "sit", "preserve_stance": False, "expected_target_stance": "stand", "request": "stand back up tall and take a calm breath"},
]


def _resolve_local_qwen35_snapshot() -> Path | None:
    snaps_root = Path.home() / ".cache/huggingface/hub/models--unsloth--Qwen3.5-0.8B/snapshots"
    if not snaps_root.is_dir():
        return None
    snaps = sorted(p for p in snaps_root.iterdir() if (p / "config.json").is_file())
    return snaps[-1] if snaps else None


def _normalize_checkpoint_config_for_gguf(merged_hf_dir: Path) -> bool:
    """Restore upstream Granite `attention`/`mamba` layer_types and return True if `--no-mtp` is needed (`qwen3_5`)."""
    cfg_path = merged_hf_dir / "config.json"
    if not cfg_path.is_file():
        return False
    raw = json.loads(cfg_path.read_text())
    if raw.get("model_type") == "granitemoehybrid" and isinstance(raw.get("layer_types"), list):
        raw["layer_types"] = [
            "attention" if t == "full_attention" else ("mamba" if t == "linear_attention" else t)
            for t in raw["layer_types"]
        ]
        cfg_path.write_text(json.dumps(raw, indent=2) + "\n")
    return str(raw.get("model_type", "")).startswith("qwen3_5")


def _export_merged_hf_to_q4_km_gguf(merged_hf_dir: Path, gguf_out_path: Path, python_exe: str | None = None) -> dict:
    """Convert merged HuggingFace text checkpoint to F16 GGUF and quantize to `Q4_K_M` via llama.cpp."""
    if not CONVERT_HF_TO_GGUF.is_file():
        raise FileNotFoundError(f"Missing convert_hf_to_gguf.py at {CONVERT_HF_TO_GGUF}")
    if not LLAMA_QUANTIZE.is_file():
        raise FileNotFoundError(f"Missing llama-quantize at {LLAMA_QUANTIZE}")

    use_no_mtp = _normalize_checkpoint_config_for_gguf(merged_hf_dir)
    py_bin = python_exe or sys.executable
    gguf_out_path.parent.mkdir(parents=True, exist_ok=True)
    f16_tmp = gguf_out_path.with_suffix(".f16.tmp.gguf")
    conv_cmd = [
        py_bin,
        str(CONVERT_HF_TO_GGUF),
        str(merged_hf_dir),
        "--outfile",
        str(f16_tmp),
        "--outtype",
        "f16",
    ]
    if use_no_mtp:
        conv_cmd.append("--no-mtp")
    try:
        subprocess.run(
            conv_cmd,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [str(LLAMA_QUANTIZE), str(f16_tmp), str(gguf_out_path), "Q4_K_M"],
            check=True,
            capture_output=True,
            text=True,
        )
    finally:
        if f16_tmp.exists():
            f16_tmp.unlink()
    return {
        "gguf_path": str(gguf_out_path),
        "size_bytes": gguf_out_path.stat().st_size,
    }


def _extract_qwen35_text_only_checkpoint(source_model_or_path: str, dest_dir: Path) -> Path:
    """Materialize a pure text-only `Qwen3_5ForCausalLM` checkpoint (dropping unused vision weights)."""
    from safetensors.torch import load_file, save_file
    from transformers import AutoTokenizer, Qwen3_5TextConfig

    snap = Path(source_model_or_path)
    if not snap.is_dir():
        local_snap = _resolve_local_qwen35_snapshot()
        if local_snap is None:
            raise FileNotFoundError(f"Local snapshot for {source_model_or_path} not found")
        snap = local_snap

    raw_cfg = json.loads((snap / "config.json").read_text())
    if "text_config" not in raw_cfg:
        return snap

    dest_dir.mkdir(parents=True, exist_ok=True)
    tcfg = Qwen3_5TextConfig(**raw_cfg["text_config"])
    tcfg.architectures = ["Qwen3_5ForCausalLM"]
    tcfg.save_pretrained(dest_dir)
    tok = AutoTokenizer.from_pretrained(str(snap))
    tok.save_pretrained(dest_dir)

    text_tensors = {}
    for sf_path in sorted(snap.glob("*.safetensors")):
        shard = load_file(str(sf_path), device="cpu")
        for k, v in shard.items():
            if k.startswith("model.visual") or k.startswith("visual"):
                continue
            if k.startswith("model.language_model."):
                new_k = "model." + k[len("model.language_model.") :]
            else:
                new_k = k
            text_tensors[new_k] = v
    if not text_tensors:
        raise RuntimeError(f"No language_model weights found in {snap}")
    save_file(text_tensors, str(dest_dir / "model.safetensors"), metadata={"format": "pt"})
    return dest_dir


def _verify_cpu_gguf_export_and_gbnf_decode(manifold: PoseManifold) -> dict:
    """2-layer CPU Unsloth LoRA merge -> Q4_K_M GGUF -> llama-cli GBNF decode smoke test (0 GPU)."""
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    from unsloth import FastLanguageModel
    from transformers import AutoConfig, AutoModelForCausalLM, AutoTokenizer, Qwen3_5ForCausalLM, Qwen3_5TextConfig

    results: dict[str, dict[str, object]] = {}
    obs_stand = make_stance_observation("stand")

    for cand in DEFAULT_BENCHMARK_PAIR:
        spec = CANDIDATE_MODELS[cand]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            base_dir = td_path / "base"
            if spec.get("text_only_qwen35"):
                q_snap = _resolve_local_qwen35_snapshot()
                if q_snap is None:
                    raise FileNotFoundError("Cached unsloth/Qwen3.5-0.8B snapshot not found")
                raw_q = json.loads((q_snap / "config.json").read_text())
                tcfg = Qwen3_5TextConfig(**raw_q["text_config"])
                tcfg.num_hidden_layers = 4
                tcfg.layer_types = ["linear_attention", "linear_attention", "linear_attention", "full_attention"]
                m_base = Qwen3_5ForCausalLM(tcfg)
                m_base.save_pretrained(base_dir)
                AutoTokenizer.from_pretrained(str(q_snap)).save_pretrained(base_dir)
            else:
                cfg = AutoConfig.from_pretrained(str(spec["hf_id"]), token=False)
                cfg.num_hidden_layers = 4
                cfg.layer_types = ["linear_attention", "linear_attention", "linear_attention", "full_attention"]
                m_base = AutoModelForCausalLM.from_config(cfg)
                m_base.save_pretrained(base_dir)
                AutoTokenizer.from_pretrained(str(spec["hf_id"]), token=False).save_pretrained(base_dir)

            model_u, tok_u = FastLanguageModel.from_pretrained(str(base_dir), max_seq_length=256, load_in_4bit=False)
            model_u = FastLanguageModel.get_peft_model(
                model_u,
                r=8,
                lora_alpha=16,
                target_modules=list(spec["target_modules"]),
                lora_dropout=0.0,
                bias="none",
                use_gradient_checkpointing="unsloth",
            )
            trainable_params = sum(p.numel() for p in model_u.parameters() if p.requires_grad)
            merged_dir = td_path / "merged"
            merged_m = model_u.merge_and_unload()
            merged_m.save_pretrained(merged_dir)
            tok_u.save_pretrained(merged_dir)

            q4_path = td_path / f"{cand}.Q4_K_M.gguf"
            gguf_info = _export_merged_hf_to_q4_km_gguf(merged_dir, q4_path)

            gbnf_raw = None
            gbnf_loaded_ok = False
            compiled_ops = 0
            if LLAMA_COMPLETION.is_file():
                cli_proc = subprocess.run(
                    [
                        str(LLAMA_COMPLETION),
                        "-m",
                        str(q4_path),
                        "-ngl",
                        "0",
                        "--device",
                        "none",
                        "-t",
                        "2",
                        "-c",
                        "256",
                        "-n",
                        "16",
                        "--temp",
                        "0.0",
                        "--no-display-prompt",
                        "--no-conversation",
                        "--grammar-file",
                        str(FREESTYLE_DSL_GBNF_PATH),
                        "-p",
                        "stance=stand roll=0 pitch=0\nrequest: knead biscuits\n",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                gbnf_loaded_ok = cli_proc.returncode == 0
                raw_out = cli_proc.stdout.replace("[end of text]", "").strip()
                if gbnf_loaded_ok and raw_out:
                    gbnf_raw = raw_out
                    clauses = [c.strip() for line in raw_out.splitlines() for c in line.split(";") if c.strip()]
                    for k_keep in range(len(clauses), 0, -1):
                        try:
                            valid_prefix = validate_freestyle_dsl("\n".join(clauses[:k_keep]))
                            compiled_ops = len(compile_freestyle_dsl(valid_prefix, obs_stand, manifold)["program"])
                            break
                        except ValueError:
                            continue

            if LLAMA_COMPLETION.is_file() and not gbnf_loaded_ok:
                raise RuntimeError(f"llama-completion GBNF runtime load failed for {cand}: {cli_proc.stderr[-400:]}")

            results[cand] = {
                "hf_id": spec["hf_id"],
                "trainable_lora_params_4layer": trainable_params,
                "q4_km_bytes_4layer": gguf_info["size_bytes"],
                "llama_cpp_gbnf_runtime_ok": gbnf_loaded_ok,
                "llama_cpp_gbnf_sample": gbnf_raw,
                "compiled_program_ops": compiled_ops,
            }
    return results


def run_dry_check(*, verify_gguf_export: bool = False) -> dict:
    from experiments.freestyle.motion_space import TOOLS

    grammar_text = FREESTYLE_DSL_GBNF_PATH.read_text()
    assert "root" in grammar_text and "knead-cmd" in grammar_text and "stir-cmd" in grammar_text
    manifold = PoseManifold()
    tools = list(TOOLS)
    encoding = ProgramEncoding(tools)

    checked_prompts = []
    for item in HELD_OUT_METAPHOR_SUITE:
        obs = make_stance_observation(str(item["stance"]))
        q = model_query({"request": item["request"], "observation": obs}, encoding, wire_format=DSL_FORMAT)
        checked_prompts.append({"id": item["id"], "stance": item["stance"], "query_chars": len(q)})

    for item in SMOKE_CHOREOGRAPHIES:
        canonical = validate_freestyle_dsl(item["dsl"])
        compiled = compile_freestyle_dsl(canonical, make_stance_observation(item["stance"]), manifold)
        assert compiled["program"], f"Empty program for {item['id']}"

    qwen_snap = _resolve_local_qwen35_snapshot()
    out: dict[str, object] = {
        "ok": True,
        "default_benchmark_pair": list(DEFAULT_BENCHMARK_PAIR),
        "all_candidates": list(CANDIDATE_MODELS.keys()),
        "qwen35_08b_cached_locally": qwen_snap is not None,
        "convert_hf_to_gguf_present": CONVERT_HF_TO_GGUF.is_file(),
        "llama_quantize_present": LLAMA_QUANTIZE.is_file(),
        "gbnf_bytes": len(grammar_text),
        "held_out_metaphor_count": len(checked_prompts),
        "smoke_reference_count": len(SMOKE_CHOREOGRAPHIES),
    }
    if verify_gguf_export:
        out["gguf_export_verification"] = _verify_cpu_gguf_export_and_gbnf_decode(manifold)
    return out


def _apply_chat_template_for_spec(tokenizer, messages: list[dict], spec: dict[str, object], *, add_generation_prompt: bool) -> str:
    kwargs: dict[str, object] = {
        "tokenize": False,
        "add_generation_prompt": add_generation_prompt,
    }
    if spec.get("enable_thinking") is False:
        kwargs["enable_thinking"] = False
    try:
        return tokenizer.apply_chat_template(messages, **kwargs)
    except TypeError:
        kwargs.pop("enable_thinking", None)
        return tokenizer.apply_chat_template(messages, **kwargs)


def train_unsloth_candidate(
    candidate: str,
    dataset_dir: Path,
    out_dir: Path,
    epochs: int = 2,
    *,
    gguf_out_path: Path | None = None,
) -> dict:
    """Unsloth 16-bit (`bf16`) LoRA SFT + merged text-only Q4_K_M GGUF export."""
    if candidate not in CANDIDATE_MODELS:
        raise ValueError(f"Unknown candidate '{candidate}'; choose from {sorted(CANDIDATE_MODELS)}")
    spec = CANDIDATE_MODELS[candidate]
    os.environ.setdefault("CUDA_DEVICE_ORDER", "PCI_BUS_ID")
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")

    import torch
    from unsloth import FastLanguageModel
    from datasets import Dataset
    from trl import SFTConfig, SFTTrainer

    train_rows = [json.loads(line) for line in (dataset_dir / "train.jsonl").read_text().splitlines() if line.strip()]
    val_rows = [json.loads(line) for line in (dataset_dir / "val.jsonl").read_text().splitlines() if line.strip()]

    out_dir.mkdir(parents=True, exist_ok=True)
    load_target = str(spec["hf_id"])
    temp_text_base: Path | None = None
    if spec.get("text_only_qwen35"):
        temp_text_base = out_dir / "_qwen35_text_base"
        if not (temp_text_base / "model.safetensors").is_file():
            _extract_qwen35_text_only_checkpoint(load_target, temp_text_base)
        load_target = str(temp_text_base)

    use_bf16 = bool(torch.cuda.is_available() and torch.cuda.is_bf16_supported())
    dtype_load = torch.bfloat16 if use_bf16 else (torch.float16 if torch.cuda.is_available() else torch.float32)

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=load_target,
        max_seq_length=512,
        dtype=dtype_load,
        load_in_4bit=False,
        token=False,
    )
    lora_dropout = float(spec.get("lora_dropout", 0.0))
    model = FastLanguageModel.get_peft_model(
        model,
        r=int(spec["lora_r"]),
        lora_alpha=int(spec["lora_alpha"]),
        target_modules=list(spec["target_modules"]),
        lora_dropout=lora_dropout,
        bias="none",
        use_gradient_checkpointing="unsloth",
    )
    runtime_adj = align_qwen_mlp(model, torch) if spec.get("text_only_qwen35") else {}

    def _fmt(row: dict) -> dict:
        text = _apply_chat_template_for_spec(tokenizer, row["messages"], spec, add_generation_prompt=False)
        return {"text": text}

    ds_train = Dataset.from_list([_fmt(r) for r in train_rows])
    ds_val = Dataset.from_list([_fmt(r) for r in val_rows])

    total_steps_est = max(1, (len(train_rows) // 32) * epochs)
    warmup_steps = max(10, int(round(0.06 * total_steps_est)))
    t_train0 = time.perf_counter()
    trainer = SFTTrainer(
        model=model,
        processing_class=tokenizer,
        train_dataset=ds_train,
        eval_dataset=ds_val,
        args=SFTConfig(
            output_dir=str(out_dir / "checkpoints"),
            dataset_text_field="text",
            max_length=512,
            per_device_train_batch_size=16,
            gradient_accumulation_steps=2,
            num_train_epochs=epochs,
            learning_rate=float(spec["lr"]),
            lr_scheduler_type="cosine",
            warmup_steps=warmup_steps,
            logging_steps=25,
            eval_strategy="steps",
            eval_steps=150,
            bf16=use_bf16,
            fp16=bool(torch.cuda.is_available() and not use_bf16),
            report_to="none",
        ),
    )
    train_res = trainer.train()
    eval_res = trainer.evaluate()
    train_wall_s = round(time.perf_counter() - t_train0, 2)

    adapter_dir = out_dir / "adapter"
    model.save_pretrained(adapter_dir)
    tokenizer.save_pretrained(adapter_dir)

    merged_dir = out_dir / "merged_hf"
    merged_model = model.merge_and_unload()
    merged_model.save_pretrained(merged_dir)
    tokenizer.save_pretrained(merged_dir)

    final_gguf = gguf_out_path or (out_dir / "gguf" / f"freestyle-dsl-v1-{candidate}.Q4_K_M.gguf")
    gguf_meta = _export_merged_hf_to_q4_km_gguf(merged_dir, final_gguf)
    if temp_text_base is not None and temp_text_base.is_dir():
        shutil.rmtree(temp_text_base, ignore_errors=True)

    summary = {
        "candidate": candidate,
        "hf_id": spec["hf_id"],
        "train_rows": len(train_rows),
        "val_rows": len(val_rows),
        "lora_r": int(spec["lora_r"]),
        "lora_alpha": int(spec["lora_alpha"]),
        "lora_dropout": lora_dropout,
        "lr": float(spec["lr"]),
        "epochs": epochs,
        "precision": "bf16" if use_bf16 else "fp16",
        "train_wall_s": train_wall_s,
        "train_loss": round(float(train_res.training_loss), 4),
        "eval_loss": round(float(eval_res.get("eval_loss", 0.0)), 4),
        "runtime_adjustments": runtime_adj,
        "size_mib": round(gguf_meta["size_bytes"] / (1024 * 1024), 2),
        **gguf_meta,
    }
    (out_dir / "export_manifest.json").write_text(json.dumps(summary, indent=2) + "\n")
    if gguf_out_path is not None:
        (gguf_out_path.parent / f"export_manifest_{candidate}.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def evaluate_suite_against_endpoint(
    endpoint: str,
    model_name: str,
    suite: list[dict],
    oracle: HeadlessMuJoCoOracle,
    *,
    grammar_path: Path = FREESTYLE_DSL_GBNF_PATH,
    check_novel_assertions: bool = False,
) -> dict:
    from experiments.freestyle.face_contract import face_tool
    from experiments.freestyle.motion_space import TOOLS

    grammar_text = grammar_path.read_text()
    tools = list(TOOLS)
    if not any(t.get("name") == "face" for t in tools):
        tools.append(face_tool())
    encoding = ProgramEncoding(tools)

    warm_obs = make_stance_observation("stand")
    warm_q = model_query({"request": "wave hello", "observation": warm_obs}, encoding, wire_format=DSL_FORMAT)
    warm_req = urllib.request.Request(
        endpoint.rstrip("/") + "/chat/completions",
        data=json.dumps(
            {
                "model": model_name,
                "temperature": 0.0,
                "max_tokens": 64,
                "chat_template_kwargs": {"enable_thinking": False},
                "grammar": grammar_text,
                "messages": [
                    {"role": "system", "content": DSL_SYSTEM_PROMPT},
                    {"role": "user", "content": warm_q},
                ],
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(warm_req, timeout=45) as resp:
        _ = json.load(resp)

    eval_rows = []
    syntax_valid_cnt = 0
    semantic_pass_cnt = 0
    full_pass_cnt = 0

    for item in suite:
        obs = make_stance_observation(str(item["stance"]))
        user_query = model_query({"request": item["request"], "observation": obs}, encoding, wire_format=DSL_FORMAT)
        payload = {
            "model": model_name,
            "temperature": 0.0,
            "max_tokens": 256,
            "chat_template_kwargs": {"enable_thinking": False},
            "grammar": grammar_text,
            "messages": [
                {"role": "system", "content": DSL_SYSTEM_PROMPT},
                {"role": "user", "content": user_query},
            ],
        }
        req = urllib.request.Request(
            endpoint.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=45) as resp:
            raw = json.load(resp)
        llm_ms = (time.perf_counter() - t0) * 1000.0
        dsl_text = (raw["choices"][0]["message"].get("content") or "").strip()
        usage = raw.get("usage") or {}
        timings = raw.get("timings") or {}
        comp_tokens = int(usage.get("completion_tokens", timings.get("predicted_n", len(dsl_text.split()))))
        prompt_tokens = int(usage.get("prompt_tokens", timings.get("prompt_n", 0)))
        tok_per_s = float(timings.get("predicted_per_second") or (comp_tokens / max(1e-3, llm_ms / 1000.0)))
        try:
            _ = validate_freestyle_dsl(dsl_text)
            syntax_ok = True
            syntax_valid_cnt += 1
            phys = oracle.evaluate_dsl({**item, "dsl": dsl_text})
        except Exception as exc:
            syntax_ok = False
            phys = {
                "id": item["id"],
                "request": item["request"],
                "initial_stance": item["stance"],
                "stance_preserved": False,
                "compile_dsl_ms": 999.0,
                "fell": True,
                "self_collision": False,
                "carrier_floor_ok": False,
                "peak_i2t_thermal_load": 1.0,
                "torso_z_span_mm": 0.0,
                "pitch_span_deg": 0.0,
                "roll_span_deg": 0.0,
                "max_paw_z_mm": 0.0,
                "max_joint_delta_deg": 0.0,
                "passed": False,
                "reject_reason": f"syntax_error: {exc}",
                "dsl": dsl_text,
            }

        row_out = {
            **phys,
            "syntax_valid": syntax_ok,
            "llm_latency_ms": round(llm_ms, 1),
            "prompt_ms": round(float(timings.get("prompt_ms", 0.0)), 1),
            "predicted_ms": round(float(timings.get("predicted_ms", 0.0)), 1),
            "tokens_per_s": round(tok_per_s, 1),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": comp_tokens,
            "projected_q6a_a78_ms": round(llm_ms * 1.45, 1),
        }
        if check_novel_assertions:
            asrt = evaluate_novel_benchmark_assertions(item, dsl_text, phys)
            row_out.update(asrt)
            if asrt["semantic_pass"]:
                semantic_pass_cnt += 1
            if asrt["full_pass"]:
                full_pass_cnt += 1
        eval_rows.append(row_out)

    n = max(1, len(eval_rows))
    latencies_sorted = sorted(r["llm_latency_ms"] for r in eval_rows)
    p95_idx = min(len(latencies_sorted) - 1, int(round(0.95 * (len(latencies_sorted) - 1))))
    summary = {
        "model": model_name,
        "count": len(eval_rows),
        "syntax_valid_rate": round(syntax_valid_cnt / n, 4),
        "compile_lt_2ms_rate": round(sum(1 for r in eval_rows if r["compile_dsl_ms"] < 2.0) / n, 4),
        "physics_pass_rate": round(sum(1 for r in eval_rows if r["passed"]) / n, 4),
        "stance_preserved_rate": round(sum(1 for r in eval_rows if r["stance_preserved"]) / n, 4),
        "zero_falls_rate": round(sum(1 for r in eval_rows if not r["fell"]) / n, 4),
        "zero_self_collision_rate": round(sum(1 for r in eval_rows if not r["self_collision"]) / n, 4),
        "i2t_safe_rate": round(sum(1 for r in eval_rows if r["peak_i2t_thermal_load"] <= 0.20) / n, 4),
        "mean_llm_latency_ms": round(sum(r["llm_latency_ms"] for r in eval_rows) / n, 1),
        "p95_llm_latency_ms": latencies_sorted[p95_idx],
        "mean_projected_q6a_a78_ms": round(sum(r["projected_q6a_a78_ms"] for r in eval_rows) / n, 1),
        "mean_tokens_per_s": round(sum(r["tokens_per_s"] for r in eval_rows) / n, 1),
        "mean_completion_tokens": round(sum(r["completion_tokens"] for r in eval_rows) / n, 1),
        "max_compile_dsl_ms": max(r["compile_dsl_ms"] for r in eval_rows),
        "max_i2t_thermal_load": max(r["peak_i2t_thermal_load"] for r in eval_rows),
        "mean_paw_z_mm": round(sum(float(r.get("max_paw_z_mm", 0.0)) for r in eval_rows) / n, 1),
        "mean_max_joint_delta_deg": round(sum(float(r.get("max_joint_delta_deg", 0.0)) for r in eval_rows) / n, 1),
        "mean_torso_z_span_mm": round(sum(float(r.get("torso_z_span_mm", 0.0)) for r in eval_rows) / n, 1),
        "mean_pitch_span_deg": round(sum(float(r.get("pitch_span_deg", 0.0)) for r in eval_rows) / n, 1),
    }
    if check_novel_assertions:
        audit_rows = [r for r in eval_rows if str(r.get("id", "")).startswith("audit_")]
        n_aud = max(1, len(audit_rows))
        summary.update(
            {
                "semantic_assertion_pass_rate": round(semantic_pass_cnt / n, 4),
                "full_physics_and_semantic_pass_rate": round(full_pass_cnt / n, 4),
                "audit_10_physics_pass_rate": round(sum(1 for r in audit_rows if r["passed"]) / n_aud, 4),
                "audit_10_full_pass_rate": round(sum(1 for r in audit_rows if r.get("full_pass")) / n_aud, 4),
            }
        )
    summary["rows"] = eval_rows
    return summary


def evaluate_endpoint(endpoint: str, model_name: str) -> dict:
    oracle = HeadlessMuJoCoOracle()
    return evaluate_suite_against_endpoint(endpoint, model_name, HELD_OUT_METAPHOR_SUITE, oracle)


def compare_gguf_models(
    old_gguf: Path,
    new_gguf: Path,
    *,
    old_grammar: Path | None = None,
    new_grammar: Path = FREESTYLE_DSL_GBNF_PATH,
    device: str = "CUDA1",
    port: int = 8799,
    out_json: Path | None = None,
) -> dict:
    """Run old (Dec 22) vs. new (Dec 25) Q4_K_M GGUF side-by-side on both 24-metaphor and 60-novel benchmarks."""
    import socket

    server_candidates = [
        Path("/home/greggles/metahuman/external/llama.cpp/qwen4-cuda/bin/llama-server"),
        LLAMA_CPP_DIR / "llama-server",
    ]
    server_bin = next((p for p in server_candidates if p.is_file()), None)
    if server_bin is None:
        raise FileNotFoundError(f"llama-server binary not found in {server_candidates}")

    oracle = HeadlessMuJoCoOracle()
    results: dict[str, dict] = {}

    for label, gguf_p, gbnf_p in (
        ("dec22_baseline", old_gguf, old_grammar or new_grammar),
        ("dec25_expanded", new_gguf, new_grammar),
    ):
        cmd = [
            str(server_bin),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--model",
            str(gguf_p),
            "--alias",
            label,
            "--ctx-size",
            "2240",
            "--parallel",
            "1",
            "--jinja",
            "--reasoning",
            "off",
            "--temp",
            "0.0",
            "--top-k",
            "1",
            "--threads",
            "6",
        ]
        if device.lower() == "none" or device.lower() == "cpu":
            cmd.extend(["--device", "none", "--n-gpu-layers", "0"])
        else:
            cmd.extend(["--device", device, "--n-gpu-layers", "all", "--flash-attn", "on", "--split-mode", "none"])

        env = {**os.environ, "CUDA_DEVICE_ORDER": "PCI_BUS_ID"}
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env)
        try:
            deadline = time.monotonic() + 45.0
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    err_tail = (proc.stderr.read() if proc.stderr else "")[-600:]
                    raise RuntimeError(f"llama-server exited early for {label}: {err_tail}")
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.0) as r:
                        if r.status == 200:
                            ready = True
                            break
                except Exception:
                    time.sleep(0.25)
            if not ready:
                raise TimeoutError(f"llama-server failed to become healthy on :{port} for {label}")

            ep = f"http://127.0.0.1:{port}/v1"
            metaphor_24 = evaluate_suite_against_endpoint(
                ep, label, HELD_OUT_METAPHOR_SUITE, oracle, grammar_path=gbnf_p, check_novel_assertions=False
            )
            novel_60 = evaluate_suite_against_endpoint(
                ep, label, EVAL_NOVEL_60_SUITE, oracle, grammar_path=gbnf_p, check_novel_assertions=True
            )
            results[label] = {
                "gguf_path": str(gguf_p),
                "size_mib": round(gguf_p.stat().st_size / (1024 * 1024), 2),
                "grammar_path": str(gbnf_p),
                "device": device,
                "metaphor_24": metaphor_24,
                "novel_60": novel_60,
            }
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            # Wait briefly for TCP port release
            for _ in range(20):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    if s.connect_ex(("127.0.0.1", port)) != 0:
                        break
                time.sleep(0.1)

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(results, indent=2) + "\n")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Qwen3.5-0.8B freestyle-dsl-v1 SFT, GGUF export & side-by-side benchmark")
    parser.add_argument("--mode", choices=("dry-check", "train", "eval-endpoint", "compare-ggufs"), default="dry-check")
    parser.add_argument("--verify-gguf-export", action="store_true", help="Run 2-layer CPU LoRA->Q4_K_M GGUF + llama-cli GBNF decode check")
    parser.add_argument("--candidate", choices=tuple(CANDIDATE_MODELS.keys()), default="qwen3.5-0.8b")
    parser.add_argument("--dataset", type=Path, default=ROOT / "build/freestyle-dsl-v1-dataset")
    parser.add_argument("--out", type=Path, default=ROOT / "build/freestyle-dsl-v1-models-20261225")
    parser.add_argument("--gguf-out", type=Path, default=None)
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--endpoint", type=str, default="http://127.0.0.1:8799/v1")
    parser.add_argument("--model-name", type=str, default="freestyle-dsl")
    parser.add_argument(
        "--old-gguf",
        type=Path,
        default=ROOT / "experiments/freestyle/artifacts/freestyle-dsl-v1-20261222/freestyle-dsl-v1-qwen3.5-0.8b.Q4_K_M.gguf",
    )
    parser.add_argument(
        "--old-grammar",
        type=Path,
        default=ROOT / "experiments/freestyle/artifacts/freestyle-dsl-v1-20261222/dataset/grammar.gbnf",
    )
    parser.add_argument(
        "--new-gguf",
        type=Path,
        default=ROOT / "experiments/freestyle/artifacts/freestyle-dsl-v1-20261225/freestyle-dsl-v1-qwen3.5-0.8b.Q4_K_M.gguf",
    )
    parser.add_argument("--device", type=str, default="CUDA1")
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument("--compare-out", type=Path, default=None)
    args = parser.parse_args()

    if args.mode == "dry-check":
        print(json.dumps(run_dry_check(verify_gguf_export=args.verify_gguf_export), indent=2))
    elif args.mode == "train":
        print(
            json.dumps(
                train_unsloth_candidate(
                    args.candidate,
                    args.dataset,
                    args.out / args.candidate,
                    epochs=args.epochs,
                    gguf_out_path=args.gguf_out,
                ),
                indent=2,
            )
        )
    elif args.mode == "compare-ggufs":
        res = compare_gguf_models(
            args.old_gguf,
            args.new_gguf,
            old_grammar=args.old_grammar if args.old_grammar and args.old_grammar.is_file() else None,
            new_grammar=FREESTYLE_DSL_GBNF_PATH,
            device=args.device,
            port=args.port,
            out_json=args.compare_out,
        )
        summary_view = {
            k: {
                "size_mib": v["size_mib"],
                "device": v["device"],
                "metaphor_24": {mk: mv for mk, mv in v["metaphor_24"].items() if mk != "rows"},
                "novel_60": {nk: nv for nk, nv in v["novel_60"].items() if nk != "rows"},
            }
            for k, v in res.items()
        }
        print(json.dumps(summary_view, indent=2))
    else:
        print(json.dumps(evaluate_endpoint(args.endpoint, args.model_name), indent=2))


if __name__ == "__main__":
    main()
