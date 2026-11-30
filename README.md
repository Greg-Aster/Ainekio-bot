# Ainekio — 3D-Printed Quadruped Robot Companions & Browser MuJoCo Twin

**Ainekio** is a family of source-available 3D-printed quadruped robot companions—ranging from an **`~$85` BOM 8-servo V1** spider quadruped and the active **`650 g` 12-servo `ESP32-P4` V2 ("Kanzagroth")** running a `50 Hz` `107.8 KB` L2-cached neural gait with 4th-wire `MG90S` feedback, up to an **armored `DS3225 PRO` V3** carrying an onboard Linux SBC—paired with **[Ainekio OS](https://github.com/Greg-Aster/ainekio-os)** for local-first memory, voice, and autonomous agency.

[![Launch 3D Simulator](https://img.shields.io/badge/%E2%96%B6%20Launch%20Live%203D%20Simulator-simulator.ainek.io-0ea5e9?style=for-the-badge)](https://simulator.ainek.io)
[![Project Docs & Journal](https://img.shields.io/badge/Docs%20%26%2057%20Guides-ainek.io-14b8a6?style=for-the-badge)](https://ainek.io)
[![Ainekio OS Mind](https://img.shields.io/badge/Companion%20Mind-ainekio--os-8b5cf6?style=for-the-badge)](https://github.com/Greg-Aster/ainekio-os)
[![3D Engine](https://img.shields.io/badge/3D%20ECS%20Engine-ainekio--engine-f59e0b?style=for-the-badge)](https://github.com/Greg-Aster/ainekio-engine)

| Physical `650 g` Ainekio V2 Walking Untethered on Carpet | Zero-Install `500 Hz` MuJoCo WASM Simulator ([`simulator.ainek.io`](https://simulator.ainek.io)) |
| :---: | :---: |
| ![Physical 650 g Ainekio V2 walking untethered on carpet using on-chip ESP32-P4 neural gait](docs/images/ainekio-v2-carpet-walk.gif) | [![Drive Ainekio V1, V2 Kanzagroth, and V3 live in your browser at simulator.ainek.io](docs/images/simulator-v2-kanzagroth.jpg)](https://simulator.ainek.io) |
| **`650 g` V2** · 12× 4th-wire `MG90S` · `50 Hz` `ESP32-P4` L2 neural gait · `1.9"` `ST7789` LCD · `OV5647` CSI cam | **Click to drive V1 · V2 · V3 in-browser:** `500 Hz` MuJoCo WASM + compiled `ESP32-P4` C firmware + PeerJS multiplayer |

**[▶ Drive V1, V2 & V3 Live in Your Browser (`simulator.ainek.io`)](https://simulator.ainek.io)** · **[System Overview](https://ainek.io/posts/project-overview/)** · **[What Ainekio Can Do](https://ainek.io/posts/what-ainekio-can-do/)** · **[Photos & Walking Videos](https://ainek.io/gallery/)** · **[Build Journal](https://ainek.io/updates/)**

---

## Why Ainekio Exists

Most DIY quadrupeds stop at remote-controlled walking, while capable quadruped research platforms cost `$1,500–$15,000+`. Ainekio explores how far custom 3D-printed mechanisms, `~$85` hobby micro-electronics, embedded RISC-V reinforcement learning, and a local-first AI mind ([`ainekio-os`](https://github.com/Greg-Aster/ainekio-os)) can go together:

- **On-Chip `50 Hz` Neural Walking in `128 KB` L2 Cache:** Distills MuJoCo/MJX PPO locomotion (`microduck-v20-studya-p4`, `107.8 KB` `int8`) onto Core 1 of a `Waveshare ESP32-P4-WIFI6` with zero Wi-Fi step latency, paired with `50 Hz` `NeuralPose v8` whole-body choreography (`939` Freestyle motions) and `50 Hz` `NeuralPosePresence` speech nods.
- **Closed-Loop 4th-Wire Servo Sensing & Per-Joint `I²t` Thermal Fuse:** Taps internal `MG90S` potentiometer wipers (`CD74HC4067` 12-ch mux on V2; 8 direct P4 ADC pins on V1) for real shaft tracking, automated floor/free-leg servo calibration (`auto_calibration.py`), and an `8–10 s` per-channel `I²t` winding thermal cutoff.
- **Zero-Install Browser Digital Twin (`simulator.ainek.io`):** Compiles the real `ESP32-P4` C firmware and `500 Hz` MuJoCo physics into WebAssembly inside a browser Web Worker across 6 playable 3D worlds (including a `19 m` Robotics Lab obstacle course and Yggdrasil) with WebRTC PeerJS multiplayer and live WebSocket attachment to local Body Control.
- **Persistent Companion Mind (`ainekio-os`):** Connects `OV5647` camera frames (`RT-DETRv2 + OWLv2` + `MoGe-2` metric depth), `microWakeWord` + Whisper voice input, Kokoro/Piper speech, and `59` procedural LCD/OLED facial expressions to `23` durable cognitive workflows (`99.7%` `llama.cpp` KV-cache reuse in `6.56 GiB` VRAM).

---

## Three Quadruped Generations (`Unified ESP32-P4 Firmware`)

All three bodies compile from the unified `Slave/firmware/esp32p4-wifi6/` codebase (`protocol-v1`) and are playable side-by-side in **[`simulator.ainek.io`](https://simulator.ainek.io)** and inspectable at 1:1 millimeter scale on **[`ainek.io`](https://ainek.io)**:

| Generation | Actuators & Mechanics | Compute, Sensors & Display | Status |
| --- | --- | --- | --- |
| **[Ainekio V1](https://ainek.io/posts/ainekio-v1/)** (`~$85` BOM · `~376 g` est.) | 8× `MG90S` (2-DOF/leg) · stationary upper-arm knee servos (`4.5 g` reaper blades) + 4× enclosed under-arm **4-wire rotary clock-springs** | Floor build: `ESP32-S3-WROOM CAM` · Unified P4 build (`sdkconfig.v1-8servo`): `ESP32-P4-WIFI6` + **8 direct ADC channels (no mux)** + `0.96"` `SSD1306` OLED (`59` faces) + `v1-microduck-p4` (`53.7 KB`) | Active S3 floor robot; P4 CAD & RL live in [`simulator.ainek.io/#model=v1`](https://simulator.ainek.io/#model=v1) |
| **[Ainekio V2 "Kanzagroth"](https://ainek.io/posts/ainekio-v2/)** (`650 g` · Active 12-DOF) | 12× 4th-wire `MG90S` (3-DOF/leg) · reinforced **Study A (`28/16/31/37 mm`, `2.31:1`)** inverted-leverage 4-bar linkages, cogged `Part_022` boots & **Crimson Scout** carapace | `Waveshare ESP32-P4-WIFI6` + `PCA9685` + `CD74HC4067` mux + `208 Hz` `LSM6DS3` IMU + `1.9"` `ST7789` visor LCD (`59` faces) + chin `OV5647` CSI + `microWakeWord` + `MicroDuck v20` (`2.61×` E2E speed) | **Active physical floor robot** & default twin on [`simulator.ainek.io`](https://simulator.ainek.io) |
| **[Ainekio V3](https://ainek.io/posts/ainekio-v3-preview/)** (`~2.97 kg` est. · Armored 12-DOF) | 12× **`DS3225 PRO` HV coreless** (`35 kg·cm` on direct `2S`) · **Option A-1 (`54/22/46/56/135 mm`)** 4-bar + experimental **1:1 double-parallelogram rotating crawler ankles** (`±27.5°`) & PETG bow dampers | Onboard **`Radxa Dragon Q6A` Linux SBC** + `ESP32-P4-WIFI6` (`sdkconfig.v3-12servo`) + recessed `2.8"` `ILI9341` panoramic **`face_cyclops.c`** optic + `4× 21700` belly tub | Reconciled printable CAD & RL (`v3-microduck-p4`) live in [`simulator.ainek.io/#model=v3`](https://simulator.ainek.io/#model=v3) |

| **Ainekio V2** — Physical `650 g` 12-Servo Build | **Ainekio V1** — Physical `~$85` 8-Servo Build |
| :---: | :---: |
| ![Physical 650 g Ainekio V2 12-servo quadruped on carpet](docs/images/ainekio-v2-physical.jpg) | ![Physical Ainekio V1 8-servo quadruped on carpet](docs/images/ainekio-v1-physical.jpg) |

![Ainekio Body Control interface](docs/images/body-control-ui.png)

---

## Repository Layout

| Path | Responsibility |
| --- | --- |
| `apps/simulator/` | Standalone static-web `500 Hz` MuJoCo WASM + compiled `ESP32-P4` C firmware 3D simulator (`https://simulator.ainek.io`), powered by [`@ainekio/engine`](https://github.com/Greg-Aster/ainekio-engine) |
| `Master/` | Python Body Control gateway (`protocol-v1` WebSocket server), Cockpit HUD (`127.0.0.1:8791`), Virtual Simulation Manager (`:8792`), auto-calibration, `RT-DETRv2 + OWLv2` & `MoGe-2` depth perception, `MicroDuck` RL training, and `/environment` bridge ([gateway README](Master/gateway/README.md)) |
| `Slave/firmware/esp32p4-wifi6/` | Unified `ESP32-P4` ESP-IDF firmware (`v1-8servo`, `v2-12servo`, `v3-12servo`), 4th-wire ADC/mux loop, `I²t` jam fuse, IMU, CSI camera, wake-word audio, and LCD/OLED/Cyclops faces ([firmware README](Slave/firmware/esp32p4-wifi6/README.md)) |
| `Slave/firmware/esp32s3/` | Active V1 `ESP32-S3-WROOM CAM` floor firmware (`main/app_main.c`) |
| `Slave/software/` | Portable C11 `protocol-v1`, kinematics, `int8` L2 neural actors, procedural faces, and motion models ([protocol README](Slave/software/protocol/README.md)) |
| `Slave/hardware/` | Printable STLs, Blender CAD (`v3-2.blend`), and mechanical assemblies for V1, V2, and V3 ([hardware README](Slave/hardware/README.md)) |
| `experiments/freestyle/` | `0.8B` Freestyle motion generator (`:8794`), `50 Hz` `NeuralPose v8` closed-loop trajectory policy, and `50 Hz` `NeuralPosePresence` ([Freestyle README](experiments/freestyle/README.md)) |
| `docs/` & `tests/` | Hardware specifications, wiring maps, startup runbooks, gait research records, and Python/C verification suites |

---

## Quick Start

### 1. Try in Your Browser (Zero Hardware Required)
Open **[`https://simulator.ainek.io`](https://simulator.ainek.io)** to drive **V1**, **V2 Kanzagroth**, or **V3** immediately, or run the simulator locally:

```bash
cd apps/simulator
pnpm install && pnpm dev
```

### 2. Run the Physical / Local Body Control Gateway
Configure local environment variables and start the `protocol-v1` listener, Cockpit HUD (`127.0.0.1:8791`), and authenticated `/environment` bridge:

```sh
cp .env.example .env
# Configure AINEKIO_ENVIRONMENT_ADAPTER_TOKEN (matching MH_ENVIRONMENT_ADAPTER_TOKEN in Ainekio OS)
./Master/start-physical-gateway.sh
```

Stop the gateway with `./Master/stop-physical-gateway.sh` or `Ctrl+C`. See [docs/STARTUP.md](docs/STARTUP.md) for full setup and pairing with [Ainekio OS](https://github.com/Greg-Aster/ainekio-os).

---

## Documentation

- **[Project Overview & 57 Technical Guides (`ainek.io`)](https://ainek.io/posts/project-overview/)** · **[LLM-Readable Index (`ainek.io/llms.txt`)](https://ainek.io/llms.txt)**
- [Robot Design Core](https://github.com/Greg-Aster/ainekio-os/blob/main/docs/robot/ROBOT_BIBLE.md) & [Robot Software Architecture](https://github.com/Greg-Aster/ainekio-os/blob/main/docs/robot/SYSTEM_ARCHITECTURE.md) — Shared companion contracts and end-to-end execution paths
- [V1 Specifications](docs/v1-8servo/SPECIFICATIONS.md) · [V2 Specifications](docs/v2-12servo/SPECIFICATIONS.md) · [V3 Specifications](docs/v3-12servo/SPECIFICATIONS.md)
- [Documentation Authority](docs/README.md) & [Repository Map](docs/REPOSITORY_MAP.md)

---

## Citation & License

If you reference Ainekio's mechanics, embedded `ESP32-P4` neural locomotion, 4th-wire feedback stack, or browser MuJoCo digital twin in academic work, cite this repository via [`CITATION.cff`](CITATION.cff) (GitHub's **"Cite this repository"** button).

Free and source-available for **personal, hobbyist, academic, and non-commercial research builds**:

- **Software, Firmware, Protocols, Motion Models, Policies & Datasets**: [PolyForm Noncommercial License 1.0.0](LICENSE) (`PolyForm-Noncommercial-1.0.0`)
- **3D CAD/STL/STEP/GLB Models, Mechanical Assemblies & Documentation**: [Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International](LICENSE-HARDWARE) (`CC-BY-NC-SA-4.0`)
- **Shared 3D ECS Engine (`@ainekio/engine`)**: MIT ([`Greg-Aster/ainekio-engine`](https://github.com/Greg-Aster/ainekio-engine))
- **Required Attribution, Third-Party Notices & Commercial Licensing**: See [NOTICE](NOTICE).
