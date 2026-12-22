# Twelve-Joint Freestyle & NeuralPose Movement

`experiments/freestyle/` owns `< 2 ms` parameterized `PoseManifold` posture/gaze intent compilation and `< 2 ms` C1-spline `freestyle-dsl-v1` compilation (`neural_pose/goals.py`), one-shot GBNF-constrained natural-language choreography generation (`generator.py` + `freestyle-dsl-v1.gbnf`), and 50 Hz closed-loop sensorimotor execution (`neural_pose/`) for the V2 (`v2-12servo`) Ainekio body.

## Core Design Contract (Three-Part Separation)

1. **Fast `< 2 ms` local compilation & one-shot `freestyle-dsl-v1` choreography (`PoseManifold` + `127.0.0.1:8794/generate`):** Structured `requestMotion.intent` payloads (`compile_parameterized_intent`) and direct `requestMotion.dsl` strings (`compile_freestyle_dsl` in `neural_pose/goals.py`, invoked by `bridge.py`) read fresh (`<= 1.0 s`) cached gateway RAM sensor telemetry (`GatewayService.body_sensor_observation`), skip duplicate same-epoch RPC re-sampling, and solve sit/crouch/stand-aware 4-bar `PoseManifold` targets and 50 Hz Fritsch-Carlson C1 cubic Hermite `via` splines in `< 2 ms` without calling `:8794/generate`. Presets (`stand`, `sit`, `crouch`, `lay_down`, `rest`, `orient`, `head_tilt`, `nod`, `perk_up`, `wave`, `bow`, `stretch`, `shrug`), torso attitude offsets (`yaw_deg`, `pitch_deg`, `roll_deg`, `dx_mm`, `dy_mm`, `dz_mm` with automatic `dx` carrier-floor avoidance, `stance_width_deg`), and `freestyle-dsl-v1` primitives (`face`, `stance`, `crouch`, `lean`, `knead`, `paw`, `stir`, `stomp|tap|wave|scratch`, `groove`, `bow|stretch|arch`, `hold`, `via`) classify live usable joint angles (`classify_posture_stance`) and preserve the body's current `sit`, `crouch`, or `stand` stance unless an explicit stance transition is requested. Exact canonical single-posture names resolve locally (`< 10 ms`) from verified `MotionLibrary` entries, while free-form `requestMotion.description` choreography invokes `generator.py` (`127.0.0.1:8794/generate`) **once** under `freestyle-dsl-v1.gbnf` and compiles the resulting `freestyle-dsl-v1` program locally onto `NeuralPose`. Procedural `NeuralPosePresence` (`neural_pose/presence.py`, `/api/presence`, and audio-RMS speech wobble) is retired so models own posture, gaze, and social gestures explicitly. Body events (`servo_stall`, `tipped`, `rapid_movement`, `slip`) **never** re-invoke `/generate` or run LLM movement-recalculation loops.
2. **50 Hz closed-loop neural execution (`NeuralPose v10`, `neural_pose/`):** `executor.py` streams 50 Hz `walk_target` foot offsets (`walk_nominal_v1`) across both discrete pose goals and continuous 50 Hz `trajectory_goal` splines (with zero intermediate settle freezes on `via` chains and explicit `leg_support = 0.0` hints on `< 10 mm` skimming/kneading paws) from `NeuralPoseActor` (`actor.py`, `policy.onnx` via `neural-pose-active -> neural-pose-v10-expressive`). Reading live 4th-wire shaft angles, velocities, usability flags, and IMU orientation (`contract.py`), `NeuralPose v10` adapts on the fly—honoring intentional seated/bowed torso pitch (`0.22 -> 0.36 rad` partial-support tilt envelope), executing tall `-115°..+8°` crank extensions and anti-phase dual-paw `knead` cycles, stepping splayed stance legs clear of carpet pile (`<= 5.0°` settle band, inside firmware's `6.5°` zero-heat zone), maintaining balance on slippery floors, rising from folded boot postures, and yielding compliantly on obstructed gesture limbs. When `NeuralPose` is active, `bridge.py` disables C-side `stand_enabled` (`stand_hold_recover`) on robot connection while preserving `jam_enabled: true`. Fix movement or standing defects in `neural_pose/` training or manifold kinematics—never via host-side post-motion clamps or LLM replanning.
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

## Shared Inference Deployment (`freestyle-dsl-v1` Profiles)

Local Freestyle inference runs against the host's shared `llama-cpp.service` (`http://127.0.0.1:8080/v1`) using merged `Q4_K_M` GGUF translators constrained by the zero-recursion, zero-duplicate-key flat grammar (`freestyle-dsl-v1.gbnf`, `FREESTYLE_MAX_TOKENS = 256`), rather than launching a duplicate server; see [shared `llama.cpp` hosting](https://github.com/Greg-Aster/ainekio-os/blob/main/docs/robot/SYSTEM_ARCHITECTURE.md#shared-llamacpp-hosting):

- **Default Workstation / Tethered GPU Profile (`[environment-0.8b-base]`, `device = CUDA1` on `DNDIY`):** Serves merged text-only `freestyle-dsl-v1-qwen3.5-0.8b.Q4_K_M.gguf` (`504.8 MiB`, `reasoning = off`, `temp = 0.0`, `ctx-size = 2240`) against `artifacts/freestyle-dsl-v1-20261222/dataset` (`wire.json` `"format": "freestyle-dsl-v1"` + `grammar.gbnf`). Because output is `~30–110` coarse integer DSL tokens compiled locally in `< 2 ms` onto `PoseManifold` rather than 400 raw float JSON angle tokens, `Q4_K_M` achieves `100%` GBNF/compiler validity with `~187 ms` mean GPU generation latency (`8x–15x` faster than legacy `Q8_0` JSON) while retaining `Qwen3.5-0.8B`'s strongest open-ended metaphor grounding.
- **Pure-CPU SBC Edge Profile (`[freestyle-granite-350m-cpu]`, Radxa Dragon Q6A QCS6490, `0 MiB` VRAM):** Serves merged Mamba2 + Attention hybrid `freestyle-dsl-v1-granite-4.0-h-350m.Q4_K_M.gguf` (`212.3 MiB`) on CPU (`device = none`, `gpu-layers = 0`, `threads = 4`, `ctx-size = 1024`, selectable in `~/.config/ainekio/freestyle.env`), delivering `~824 ms` mean 4-thread CPU generation (`83 tok/s`, `100%` GBNF/compiler validity) with zero GPU VRAM.
- **Zero-LLM Fast Paths (`< 2 ms`–`< 10 ms`):** Structured `requestMotion.intent` payloads (`compile_parameterized_intent`), direct `requestMotion.dsl` programs (`compile_freestyle_dsl`), and canonical `MotionLibrary` names bypass `:8794/generate` completely (`0` LLM tokens) and stream directly through 50 Hz `NeuralPose v10`.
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
