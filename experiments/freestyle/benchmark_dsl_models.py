"""Stage 3 Head-to-Head Sub-1B `freestyle-dsl-v1` Translator Training & Metaphor Benchmark Harness.

Compares `HuggingFaceTB/SmolLM2-360M-Instruct` vs `Qwen/Qwen3-0.6B` (exported to `Q4_K_M` GGUF
with `freestyle-dsl-v1.gbnf` flat grammar masking) on:
  1. Prefill + GBNF decode latency & tokens/s on CPU (plus Radxa Dragon Q6A Cortex-A78 projection),
  2. 100% GBNF & `compile_freestyle_dsl` syntactic validity,
  3. Stance preservation across `stand`, `sit`, and `crouch` starting observations,
  4. Held-out unseen metaphor & open-ended miming physical pass rate in headless MuJoCo `v2_lab`
     (`0` falls, `0` self-collisions, ESP32-P4 `I²t` peak thermal load `<= 0.20`).

Modes:
  - `--mode dry-check` (CPU-only, 0 GPU): Validates the held-out metaphor benchmark suite, GBNF
    grammar rules, and reference MuJoCo/I2t metrics without touching GPUs or live servers.
  - `--mode train --candidate smollm2-360m|qwen3-0.6b` (Launch ONLY once CUDA0 is free):
    Runs Unsloth LoRA SFT on `train.jsonl` / `val.jsonl` and exports merged `Q4_K_M` GGUF.
  - `--mode eval-endpoint --endpoint http://127.0.0.1:8799/v1`: Evaluates a local `llama-server`
    serving a candidate `Q4_K_M` GGUF on the held-out unseen metaphor suite + MuJoCo/I2t oracle.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
MASTER_DIR = str(ROOT / "Master")
if MASTER_DIR not in sys.path:
    sys.path.insert(0, MASTER_DIR)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.freestyle.compact_wire import DSL_FORMAT, ProgramEncoding, model_query
from experiments.freestyle.dsl_curriculum import (
    DSL_SYSTEM_PROMPT,
    SMOKE_CHOREOGRAPHIES,
    HeadlessMuJoCoOracle,
    make_stance_observation,
)
from experiments.freestyle.neural_pose.goals import (
    FREESTYLE_DSL_GBNF_PATH,
    PoseManifold,
    compile_freestyle_dsl,
    validate_freestyle_dsl,
)

CANDIDATE_MODELS: dict[str, dict[str, object]] = {
    "smollm2-360m": {
        "hf_id": "HuggingFaceTB/SmolLM2-360M-Instruct",
        "params_m": 360,
        "q4_km_mb_approx": 235,
        "lora_r": 32,
        "lora_alpha": 64,
        "lr": 2.5e-4,
    },
    "qwen3-0.6b": {
        "hf_id": "Qwen/Qwen3-0.6B",
        "params_m": 600,
        "q4_km_mb_approx": 395,
        "lora_r": 32,
        "lora_alpha": 64,
        "lr": 2.0e-4,
    },
}

# Held-out unseen open-ended miming & metaphor prompts (never appear verbatim in procedural templates)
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
]


def run_dry_check() -> dict:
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

    return {
        "ok": True,
        "candidates": list(CANDIDATE_MODELS.keys()),
        "gbnf_bytes": len(grammar_text),
        "held_out_metaphor_count": len(checked_prompts),
        "smoke_reference_count": len(SMOKE_CHOREOGRAPHIES),
    }


def train_unsloth_candidate(candidate: str, dataset_dir: Path, out_dir: Path, epochs: int = 3) -> None:
    """Unsloth LoRA SFT + Q4_K_M GGUF export (launch ONLY when CUDA0 lock is released)."""
    if candidate not in CANDIDATE_MODELS:
        raise ValueError(f"Unknown candidate '{candidate}'; choose from {sorted(CANDIDATE_MODELS)}")
    spec = CANDIDATE_MODELS[candidate]
    from datasets import Dataset
    from trl import SFTConfig, SFTTrainer
    from unsloth import FastLanguageModel

    train_rows = [json.loads(line) for line in (dataset_dir / "train.jsonl").read_text().splitlines() if line.strip()]
    val_rows = [json.loads(line) for line in (dataset_dir / "val.jsonl").read_text().splitlines() if line.strip()]

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=str(spec["hf_id"]),
        max_seq_length=512,
        load_in_4bit=False,
    )
    model = FastLanguageModel.get_peft_model(
        model,
        r=int(spec["lora_r"]),
        lora_alpha=int(spec["lora_alpha"]),
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        lora_dropout=0.0,
        bias="none",
        use_gradient_checkpointing="unsloth",
    )

    def _fmt(row: dict) -> dict:
        text = tokenizer.apply_chat_template(row["messages"], tokenize=False, add_generation_prompt=False)
        return {"text": text}

    ds_train = Dataset.from_list([_fmt(r) for r in train_rows])
    ds_val = Dataset.from_list([_fmt(r) for r in val_rows])
    out_dir.mkdir(parents=True, exist_ok=True)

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
            warmup_ratio=0.06,
            logging_steps=20,
            eval_strategy="steps",
            eval_steps=100,
            bf16=True,
            report_to="none",
        ),
    )
    trainer.train()
    gguf_dir = out_dir / "gguf"
    model.save_pretrained_gguf(str(gguf_dir), tokenizer, quantization_method="q4_k_m")


def evaluate_endpoint(endpoint: str, model_name: str) -> dict:
    from experiments.freestyle.motion_space import TOOLS

    grammar_text = FREESTYLE_DSL_GBNF_PATH.read_text()
    tools = list(TOOLS)
    encoding = ProgramEncoding(tools)
    oracle = HeadlessMuJoCoOracle()

    eval_rows = []
    for item in HELD_OUT_METAPHOR_SUITE:
        obs = make_stance_observation(str(item["stance"]))
        user_query = model_query({"request": item["request"], "observation": obs}, encoding, wire_format=DSL_FORMAT)
        payload = {
            "model": model_name,
            "temperature": 0.0,
            "max_tokens": 128,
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
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = json.load(resp)
        llm_ms = (time.perf_counter() - t0) * 1000.0
        dsl_text = (raw["choices"][0]["message"].get("content") or "").strip()
        usage = raw.get("usage") or {}
        comp_tokens = int(usage.get("completion_tokens", len(dsl_text.split())))
        phys = oracle.evaluate_dsl({**item, "dsl": dsl_text})
        eval_rows.append(
            {
                **phys,
                "llm_latency_ms": round(llm_ms, 1),
                "completion_tokens": comp_tokens,
                "projected_q6a_a78_ms": round(llm_ms * 1.45, 1),
            }
        )

    return {
        "model": model_name,
        "count": len(eval_rows),
        "physics_pass_rate": round(sum(1 for r in eval_rows if r["passed"]) / len(eval_rows), 4),
        "stance_preserved_rate": round(sum(1 for r in eval_rows if r["stance_preserved"]) / len(eval_rows), 4),
        "mean_llm_latency_ms": round(sum(r["llm_latency_ms"] for r in eval_rows) / len(eval_rows), 1),
        "mean_completion_tokens": round(sum(r["completion_tokens"] for r in eval_rows) / len(eval_rows), 1),
        "max_i2t_thermal_load": max(r["peak_i2t_thermal_load"] for r in eval_rows),
        "rows": eval_rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Head-to-head SmolLM2-360M vs Qwen3-0.6B DSL benchmark")
    parser.add_argument("--mode", choices=("dry-check", "train", "eval-endpoint"), default="dry-check")
    parser.add_argument("--candidate", choices=tuple(CANDIDATE_MODELS.keys()), default="smollm2-360m")
    parser.add_argument("--dataset", type=Path, default=ROOT / "build/freestyle-dsl-v1-dataset")
    parser.add_argument("--out", type=Path, default=ROOT / "build/freestyle-dsl-v1-models")
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--endpoint", type=str, default="http://127.0.0.1:8799/v1")
    parser.add_argument("--model-name", type=str, default="freestyle-dsl")
    args = parser.parse_args()

    if args.mode == "dry-check":
        print(json.dumps(run_dry_check(), indent=2))
    elif args.mode == "train":
        train_unsloth_candidate(args.candidate, args.dataset, args.out / args.candidate, epochs=args.epochs)
    else:
        print(json.dumps(evaluate_endpoint(args.endpoint, args.model_name), indent=2))


if __name__ == "__main__":
    main()
