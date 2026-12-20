# Twelve-Joint Freestyle & NeuralPose Movement

`experiments/freestyle/` owns `< 2 ms` parameterized `PoseManifold` posture/gaze intent compilation (`neural_pose/goals.py`), one-shot natural-language 12-joint choreography generation (`generator.py`), and 50 Hz closed-loop sensorimotor execution (`neural_pose/`) for the V2 (`v2-12servo`) Ainekio body.

## Core Design Contract (Three-Part Separation)

1. **Fast `< 2 ms` parameterized intents & one-shot semantic choreography (`PoseManifold` + `127.0.0.1:8794/generate`):** Structured `requestMotion.intent` payloads (`compile_parameterized_intent` in `neural_pose/goals.py`, invoked by `bridge.py`) read fresh (`<= 1.0 s`) cached gateway RAM sensor telemetry (`GatewayService.body_sensor_observation`), skip duplicate same-epoch RPC re-sampling, and solve sit-aware 4-bar `PoseManifold` targets in `< 2 ms` without calling `:8794/generate`. Presets (`stand`, `sit`, `crouch`, `lay_down`, `rest`, `orient`, `head_tilt`, `nod`, `perk_up`, `wave`, `bow`, `stretch`, `shrug`) and torso attitude offsets (`yaw_deg`, `pitch_deg`, `roll_deg`, `dz_mm`, plus `side`, `cycles`, `hold_s`, `speed_pct`, `face`) classify live usable joint angles (`classify_posture_stance`) and preserve the body's current `sit`, `crouch`, or `stand` stance (including seated front-paw `wave`, `bow`, and `stretch`) rather than forcing an unrequested stand-up from `sit`. Free-form `requestMotion.description` choreography without a structured `intent` invokes `generator.py` (`127.0.0.1:8794/generate`) **once** and hands the resulting compact 12-joint program to `NeuralPose`. Procedural `NeuralPosePresence` (`neural_pose/presence.py`, `/api/presence`, and audio-RMS speech wobble) is retired so models own posture, gaze, and social gestures explicitly. Body events (`servo_stall`, `tipped`, `rapid_movement`, `slip`) **never** re-invoke `/generate` or run LLM movement-recalculation loops.
2. **50 Hz closed-loop neural execution (`NeuralPose`, `neural_pose/`):** `executor.py` projects compiled `PoseManifold` intents and Freestyle program operations onto the closed 4-bar manifold (`goals.py`) and streams 50 Hz `walk_target` foot offsets (`walk_nominal_v1`) from `NeuralPoseActor` (`actor.py`, `policy.onnx` via `neural-pose-active`). Reading live 4th-wire shaft angles, velocities, usability flags, and IMU orientation (`contract.py`), `NeuralPose` adapts on the fly—stepping splayed stance legs clear of carpet pile (`<= 5.0°` settle band, inside firmware's `6.5°` zero-heat zone), maintaining balance on slippery floors, rising from folded boot postures, and yielding compliantly on obstructed gesture limbs. When `NeuralPose` is active, `bridge.py` disables C-side `stand_enabled` (`stand_hold_recover`) on robot connection while preserving `jam_enabled: true`. Fix movement or standing defects in `neural_pose/` training or manifold kinematics—never via host-side post-motion clamps or LLM replanning.
3. **Independent hardware thermal protection (`ESP32-P4 jam_enabled`):** Separate from Freestyle, ESP32-P4 firmware's `I²t` thermal integrator (`ainekio_p4_feedback_thermal_step`) cuts servo PWM (`outputs_released: true`) only when a servo is genuinely mechanically bound or broken with no position progress for `~9–11 s`. `bridge.py` aborts any active job cleanly on `outputs_released: true`, and `environment_adapter` forwards that terminal `servo_stall` `body_event` over `/environment` to Ainekio OS (`environment-mode.json`, `origin: "body_event"`).

## Architecture and Module Ownership

| Module | Responsibility |
| --- | --- |
| `generator.py` & `ainekio-freestyle-api.service` | HTTP inference service (`127.0.0.1:8794/generate`) serving one-shot free-form Freestyle programs from either the shared `llama-cpp` Qwen3.5-0.8B LoRA preset or Big Brother over SSH. |
| `big_brother.py` | Remote Big Brother provider delegating `/generate` tool-call inference to an Ainekio OS host (`codex`, `claude-code`, or `gemini`) over SSH with cancellation propagation. |
| `neural_pose/` (`contract.py`, `goals.py`, `actor.py`, `executor.py`, `mdp.py`, `trainer.py`) | 50 Hz closed-loop NeuralPose observation contract, closed 4-bar `PoseManifold` projection and `< 2 ms` sit-aware `compile_parameterized_intent` solver (`goals.py`), `NeuralPoseActor` ONNX runtime policy (`actor.py`, `policy.onnx`), `walk_nominal_v1` executor, and MuJoCo Warp PPO + equivariant DAgger trainer (`presence.py` is retired). |
| `bridge.py` & `recordings.py` | Body Control `/api/freestyle` coordinator, cached RAM-sensor (`body_sensor_observation`) observation & `< 2 ms` parameterized `intent` fast path, `stand_enabled: false` connection sync, terminal `outputs_released: true` abort handling, SQLite trial/receipt recording, and operator review workflow (`awaiting_physical_trial` → approved positive examples). |
| `runtime.py`, `observations.py`, `program.py`, `compact_wire.py`, & `trajectory.py` | Sensor observation enrichment, compact wire serialization (`wire.json`), `face_contract.py` validation, and legacy `motion_plan_v2` fallback compilation when `walk_nominal_v1` is absent. |
| `motion_library.py` & `motion_library.js` / `body_control.js` | Editable reference motion library and Body Control UI controls (Freestyle prompt entry, generator endpoint setting, saved-correction live trials, and manual mode selection). |
| `freestyle_curriculum.py`, `semantic_teachers.py`, & `stand_curriculum.py` | One-shot compositional choreography and Stand curriculum builders (`training-data/`, zero event-recalculation rows). |
| `prepare.py`, `train_full.py`, `continue_training.py`, & `export_qwen.py` | Dataset tokenization/provenance verification, Unsloth Qwen3.5-0.8B LoRA/full-weight training entrypoints, and F16 GGUF LoRA export. |

## Shared Inference Deployment

Local Freestyle inference runs against the host's shared `llama-cpp.service` (`http://127.0.0.1:8080/v1`) on a CPU-only preset (`device = none`, `gpu-layers = 0`, `0 MiB` GPU VRAM) rather than launching a duplicate server or competing with Ainekio OS GPU models; see [shared `llama.cpp` hosting](https://github.com/Greg-Aster/ainekio-os/blob/main/docs/robot/SYSTEM_ARCHITECTURE.md#shared-llamacpp-hosting):

- **Current CPU preset (`freestyle-0.8b-cpu` / `environment-0.8b-base`):** Offline-merges `freestyle-v2-adapter.F16.gguf` (`motion-targets-v2` compact `~57`-token posture+tilt header, `1,482` cleaned non-locomotion rows, `0` cross-family collisions) into `Qwen3.5-0.8B` (`base.BF16.gguf`) via `llama-export-lora` and quantizes to `Q8_0` (`freestyle-v2-merged.Q8_0.gguf`, `ctx-size = 2240` matching training `max_seq_length = 2100`, `threads = 8` physical cores, `FREESTYLE_MAX_TOKENS = 768`, no `mmproj`, and no runtime `--lora-scaled` side-branch or per-request `/lora-adapters` lookup when `FREESTYLE_ADAPTER_FILE` is omitted; `Q4_K_M` degrades `0.8B` angle logits and causes repetition loops). Structured `requestMotion.intent` posture/gaze payloads compile locally on `PoseManifold` in `< 2 ms` via `compile_parameterized_intent` (using fresh `<= 1.0 s` `body_sensor_observation` RAM state), and exact canonical single-posture text requests (`bow`, `stretch`, `sit`, `stand`, `crouch`, `rest`, `lay_down`, `wave`, `nod`, `celebrate`, `shrug`, `shake`, `dance`, `pushup`, `dead`, `cute`, `point`, `upright`) resolve locally (`< 10 ms`) from verified `MotionLibrary` entries into `NeuralPose`, while free-form or compound choreography runs through CPU `:8794/generate`. (`generator.py` still supports `--adapter-file` when evaluating unmerged candidate LoRAs during curriculum development.)
- **Long-term zero-VRAM SBC target (Radxa Q6A):** Distill open-ended abstract natural-language choreography translation into an even smaller merged causal model (`135M–360M` / `0.5B` `Q4_0`) paired with a compact ~30-token positional motion DSL + compact integer posture header (replacing the 1,200-token observation JSON and 300-token verbose JSON array) so creative/unusual motion requests translate in `< 150 ms` on ARM SBC CPUs with zero VRAM.
- Inspect generated programs without dispatching physical movement:
  ```python
  import asyncio
  from experiments.freestyle.generator import async_remote_generate

  result = asyncio.run(async_remote_generate("http://127.0.0.1:8794", {"request": "Please stretch"}))
  print(result["program"])
  ```

## NeuralPose Training & Promotion

Train and qualify a `NeuralPose` policy candidate outside `neural-pose-active`, then promote only after passing the 3D MuJoCo qualification suite:

```sh
PYTHONPATH=. ./build/microduck-training-env/bin/python -m experiments.freestyle.neural_pose.trainer \
  --directory /tmp/neural-pose-candidate \
  --num-envs 512 \
  --iterations 110 \
  --device cuda:0

PYTHONPATH=.:Master:Slave/software ./build/microduck-training-env/bin/python \
  experiments/freestyle/test_neural_pose.py --qualify /tmp/neural-pose-candidate/policy.onnx
```

## Freestyle LoRA Curriculum & Live-Trial Review

- **Tracked contract (`training-data/`)**: Contains `system.txt`, `tools.json`, `wire.json`, `manifest.json`, `train.jsonl`, `evaluation.jsonl`, `regression-evaluation.jsonl`, and `reference-checks.json` (`category_balance: "none"`, pure one-shot choreography).
- **Corrected-motion review gate**: Operator-edited programs in Body Control start as `awaiting_physical_trial` and are excluded from training exports until replayed on the physical robot (**Saved motion trials → Perform selected correction**) and explicitly marked **Performed correctly** after verifying movement, timing, repetitions, and post-receipt posture stability.

## Validation

Run the Python and JavaScript Freestyle and NeuralPose test suites from the repository root:

```sh
PYTHONPATH=.:experiments/freestyle:Master:Slave/software \
  python3 -m unittest discover -s experiments/freestyle -t . -p 'test_*.py' -v

PYTHONPATH=.:Master:Slave/software \
  ./build/microduck-training-env/bin/python -m unittest discover -s experiments/freestyle -t . -p 'test_neural_pose.py' -v

node --test experiments/freestyle/test_body_control.js experiments/freestyle/test_motion_library_ui.js
```
