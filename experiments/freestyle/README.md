# Twelve-Joint Freestyle & NeuralPose Movement

`experiments/freestyle/` owns `< 2 ms` parameterized `PoseManifold` posture/gaze intent compilation and `< 2 ms` C1-spline `freestyle-dsl-v1` compilation (`neural_pose/goals.py`), one-shot GBNF-constrained natural-language choreography generation (`generator.py` + `freestyle-dsl-v1.gbnf`), and 50 Hz closed-loop sensorimotor execution (`neural_pose/`) for the V2 (`v2-12servo`) Ainekio body.

## Core Design Contract (Three-Part Separation)

1. **Fast `< 2 ms` local compilation & one-shot `freestyle-dsl-v1` choreography (`PoseManifold` + `127.0.0.1:8794/generate`):** Structured `requestMotion.intent` payloads (`compile_parameterized_intent`) and direct `requestMotion.dsl` strings (`compile_freestyle_dsl` in `neural_pose/goals.py`, invoked by `bridge.py`) read fresh (`<= 1.0 s`) cached gateway RAM sensor telemetry (`GatewayService.body_sensor_observation`), skip duplicate same-epoch RPC re-sampling, and solve sit/crouch/stand-aware 4-bar `PoseManifold` targets and 50 Hz Fritsch-Carlson C1 cubic Hermite `via` splines in `< 2 ms` without calling `:8794/generate`. Presets (`stand`, `sit`, `crouch`, `lay_down`, `rest`, `orient`, `head_tilt`, `nod`, `perk_up`, `wave`, `bow`, `stretch`, `shrug`), torso attitude offsets (`yaw_deg`, `pitch_deg`, `roll_deg`, `dx_mm`, `dy_mm`, `dz_mm` with automatic `dx` carrier-floor avoidance, `stance_width_deg`), and `freestyle-dsl-v1` primitives (`face`, `stance`, `crouch`, `lean`, `knead`, `paw`, `stir`, `stomp|tap|wave|scratch`, `groove`, `bow|stretch|arch`, `hold`, `via`) classify live usable joint angles (`classify_posture_stance`) and preserve the body's current `sit`, `crouch`, or `stand` stance unless an explicit stance transition is requested. Exact canonical single-posture names resolve locally (`< 10 ms`) from verified `MotionLibrary` entries, while free-form `requestMotion.description` choreography invokes `generator.py` (`127.0.0.1:8794/generate`) **once** under `freestyle-dsl-v1.gbnf` and compiles the resulting `freestyle-dsl-v1` program locally onto `NeuralPose`. Procedural `NeuralPosePresence` (`neural_pose/presence.py`, `/api/presence`, and audio-RMS speech wobble) is retired so models own posture, gaze, and social gestures explicitly. Body events (`servo_stall`, `tipped`, `rapid_movement`, `slip`) **never** re-invoke `/generate` or run LLM movement-recalculation loops.
2. **50 Hz closed-loop neural execution on ESP32-P4 (`neural_pose_v1`, `Slave/software/models/v2-12servo/neural_pose.c` & `neural_pose/executor.py`):** On bodies advertising `neural_pose_v1` (ESP32-P4 firmware + `VirtualBody`), `executor.py` fits Fritsch-Carlson C1 cubic Hermite spline knots (`fit_c1_hermite_knots`) and dispatches **one compact `pose_program` WebSocket frame per gesture** (`pose`, `spline`, `osc`, `hold`) without loading ONNX Runtime on Body Control (`0` 50 Hz Wi-Fi packets). ESP32-P4 Core 1 executes the full `[1290 -> 512 -> 256 -> 128 -> 12]` `NeuralPose v10` policy (`838.5 KiB` `int8` in 200 MHz PSRAM, `batch=2` sagittal-mirror equivariant RISC-V PIE `s8×s8` SIMD kernel in `~1.05 ms/tick`, sharing one internal-SRAM scratch union with `Microduck`, `< 0.00003°` closed-loop trajectory parity with Python `QuantSimActor`). Reading local 4th-wire shaft angles, velocities, `usable_mask` flags, and 208 Hz IMU orientation directly on the MCU, `NeuralPose v10` adapts with zero Wi-Fi jitter—honoring intentional seated/bowed torso pitch (`0.22 -> 0.36 rad` partial-support tilt envelope), executing tall `-115°..+8°` crank extensions and anti-phase dual-paw `knead` cycles, stepping splayed stance legs clear of carpet pile (`<= 5.0°` settle band, inside firmware's `6.5°` zero-heat zone), supporting C1 live gesture supersession, and running a local `0.4 s` 4-leg plant (preserving `stand`/`sit`/`crouch`) if control link loss occurs with a paw lifted (`sup != 0xF`). Legacy unflashed bodies without `neural_pose_v1` automatically fall back to host 50 Hz `walk_target` streaming (`walk_nominal_v1`). Fix movement or standing defects in `neural_pose/` training or manifold kinematics—never via host-side post-motion clamps or LLM replanning.
3. **Independent hardware thermal protection (`ESP32-P4 jam_enabled`):** Separate from Freestyle, ESP32-P4 firmware's `I²t` thermal integrator (`ainekio_p4_feedback_thermal_step`) cuts servo PWM (`outputs_released: true`) only when a servo is genuinely mechanically bound or broken with no position progress for `~9–11 s`. `bridge.py` aborts any active job cleanly on `outputs_released: true`, and `environment_adapter` forwards that terminal `servo_stall` `body_event` over `/environment` to Ainekio OS (`environment-mode.json`, `origin: "body_event"`).

## Architecture and Module Ownership

| Module | Responsibility |
| --- | --- |
| `generator.py`, `freestyle-dsl-v1.gbnf`, & `ainekio-freestyle-api.service` | HTTP inference service (`127.0.0.1:8794/generate`) serving one-shot GBNF-constrained `freestyle-dsl-v1` (or legacy `motion-targets-v2`) programs from the shared `llama-cpp` preset (`Qwen3.5-0.8B` or `Granite-4.0-H-350M` `Q4_K_M`) or Big Brother over SSH. |
| `big_brother.py` | Remote Big Brother provider delegating `/generate` tool-call inference to an Ainekio OS host (`codex`, `claude-code`, or `gemini`) over SSH with cancellation propagation. |
| `neural_pose/` (`contract.py`, `goals.py`, `actor.py`, `executor.py`, `mdp.py`, `trainer.py`) | 50 Hz closed-loop NeuralPose observation contract, closed 4-bar `PoseManifold` projection, `< 2 ms` `compile_parameterized_intent` & C1-spline `compile_freestyle_dsl` compilers (`goals.py`), `NeuralPoseActor` ONNX runtime policy (`actor.py`, `policy.onnx`), `walk_nominal_v1` trajectory/pose executor, and MuJoCo Warp PPO + equivariant DAgger trainer. |
| `bridge.py` & `recordings.py` | Body Control `/api/freestyle` coordinator, cached RAM-sensor (`body_sensor_observation`) observation, `< 2 ms` parameterized `intent` and direct `dsl` fast paths, `stand_enabled: false` connection sync, terminal `outputs_released: true` abort handling, SQLite trial/receipt recording, and operator review workflow (`awaiting_physical_trial` → approved positive examples). |
| `runtime.py`, `observations.py`, `program.py`, `compact_wire.py`, & `trajectory.py` | Sensor observation enrichment, compact wire serialization (`freestyle-dsl-v1` and `motion-targets-v2` backward compatibility via `wire.json`), `face_contract.py` validation, and legacy `motion_plan_v2` fallback compilation when `walk_nominal_v1` is absent. |
| `motion_library.py` & `motion_library.js` / `body_control.js` | Editable reference motion library and Body Control UI controls (Freestyle prompt entry, generator endpoint setting, saved-correction live trials, and manual mode selection). |
| `dsl_curriculum.py`, `benchmark_dsl_models.py`, `freestyle_curriculum.py`, `semantic_teachers.py`, & `stand_curriculum.py` | Headless 500 Hz MuJoCo `v2_lab` + exact ESP32-P4 `I²t` thermal-verified 8,000-episode `freestyle-dsl-v1` curriculum builder (`dsl_curriculum.py`), sub-1B Unsloth `Q4_K_M` GGUF training & held-out metaphor benchmark harness (`benchmark_dsl_models.py`), and reference compositional curricula. |
| `prepare.py`, `train_full.py`, `continue_training.py`, & `export_qwen.py` | Dataset tokenization/provenance verification, Unsloth Qwen3.5-0.8B LoRA/full-weight training entrypoints, and F16 GGUF LoRA export. |

## Shared Inference Deployment & 3-Tier Compute Split (`freestyle-dsl-v1` Profiles)

With 50 Hz `NeuralPose v10` (`int8` PIE SIMD) and `Microduck` running locally on **Tier 3 (ESP32-P4)**, **Tier 2 (Body Control — 12 GB Radxa Dragon Q6A or workstation)** runs zero 50 Hz ONNX inference loops and owns only `< 2 ms` `PoseManifold` / `compile_freestyle_dsl` spline compilation plus on-demand `:8794/generate` translation against `llama-cpp.service` (`http://127.0.0.1:8080/v1`, `freestyle-dsl-v1.gbnf`, `FREESTYLE_MAX_TOKENS = 256`), while **Tier 1 (MetaHuman / Big Brother)** issues semantic `requestMotion` intents or natural-language choreography prompts; see [shared `llama.cpp` hosting](https://github.com/Greg-Aster/ainekio-os/blob/main/docs/robot/SYSTEM_ARCHITECTURE.md#shared-llamacpp-hosting):

- **Default Q6A Vulkan / Workstation GPU Profile (`freestyle-dsl-v1-qwen3.5-0.8b.Q4_K_M.gguf`, `504.8 MiB`):** Default in `~/.config/ainekio/freestyle.env` (`reasoning = off`, `temp = 0.0`, `ctx-size = 2240`, `wire.json` `"format": "freestyle-dsl-v1"` + `grammar.gbnf`). Because output is `~30–110` coarse integer DSL tokens compiled locally in `< 2 ms` onto `PoseManifold` rather than 400 raw float JSON angle tokens, `Q4_K_M` matches `Q8_0` (`812.6 MiB`) at `100%` GBNF/compiler validity while saving `~308 MiB` RAM/bandwidth on Q6A (Adreno 643 Vulkan or 4× Cortex-A78 CPU) and retaining `Qwen3.5-0.8B`'s strongest open-ended metaphor grounding (`~187 ms` workstation GPU / `~0.9–1.4 s` Q6A).
- **Pure-CPU SBC Edge Fallback (`[freestyle-granite-350m-cpu]`, Radxa Dragon Q6A QCS6490, `0 MiB` GPU):** Serves merged Mamba2 + Attention hybrid `freestyle-dsl-v1-granite-4.0-h-350m.Q4_K_M.gguf` (`212.3 MiB`) on 4× Cortex-A78 CPU (`device = none`, `gpu-layers = 0`, `threads = 4`, `ctx-size = 1024`, selectable in `~/.config/ainekio/freestyle.env`), delivering `~824 ms` mean 4-thread CPU generation (`83 tok/s`, `100%` GBNF/compiler validity) when reserving 100% of Adreno/NPU headroom for vision or concurrent speech.
- **Zero-LLM Fast Paths (`< 2 ms`–`< 10 ms`):** Structured `requestMotion.intent` payloads (`compile_parameterized_intent`), direct `requestMotion.dsl` programs (`compile_freestyle_dsl`), and canonical `MotionLibrary` names bypass `:8794/generate` completely (`0` LLM tokens) and dispatch a single `pose_program` frame (`neural_pose_v1`) directly to the ESP32-P4.
- Inspect generated programs without dispatching physical movement:
  ```python
  import asyncio
  from experiments.freestyle.generator import async_remote_generate

  result = asyncio.run(async_remote_generate("http://127.0.0.1:8794", {"request": "pretend like you are making biscuits and tea"}))
  print(result.get("dsl"), len(result["program"]))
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
