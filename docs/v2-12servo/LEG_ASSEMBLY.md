# V2 leg assembly, horn indexing and Home calibration (`28 / 16 / 31 / 37`)

Updated 2026-12-01 for the V2 Study A four-bar leg linkage (`28 mm` 2-way sandwich
carrier `Part_023`, `16 mm` recessed single-horn crank `Part_009`, `31 mm`
connecting rod `Part_026`, `37 mm` pickup `Part_027`, and `55 mm` lower leg with
`Part_022` treaded outer boot) in `Slave/hardware/v2-12servo/v3-2.blend` (scene `v2`).

![V2 Study A Option A Rearward Assembly Guide](Leg_Assembly_Guide.png)

[Open full-size annotated guide](Leg_Assembly_Guide.png) ·
[Close-up CAD view](Leg_Assembly_Closeup.png) ·
[3/4 robot view](Leg_Assembly_Three_Quarter.png)

For servo plug and fourth-wire multiplexer wiring, use the
[twelve-servo socket and feedback map](SERVO_SOCKET_MAP.md) ([diagram](Servo_Socket_Map.png)).
For kinematic and firmware calibration ownership, see
[`SERVO_ASSEMBLY.md`](../../Slave/software/models/v2-12servo/SERVO_ASSEMBLY.md).

## Mechanical range vs. MG90S servo window

In Body Control / firmware model degrees (`V2_ALPHA_ZERO = -148.37°`,
`V2_THETA_ZERO = +142.38°`, `11.1111 µs/°`, `1650 µs` electrical center):

| Joint | Collision-free 4-bar range (`sin γ ≥ 0.20`) | Active motion + gait library span | Coverage with Rearward Home (`2800 µs` Left / `500 µs` Right) |
| --- | --- | --- | --- |
| **Carrier (`Part_023`, `28 mm`)** | `-42°` to `+190°` (`232°` span, center `+74.0°`) | `-43.2°` (`Run`) to `+120.8°` (`Bow` / `Point`) | `Home = -30.87°` places `1650 µs` at **`+72.63°`** (`1.4°` from mechanical center); `300–2950 µs` covers `-48.9°` to `+189.6°`. |
| **Crank (`Part_009`, `16 mm`)** | `-131°` to `+122°` (`253°` span, center `-4.5°`) | `-100.0°` (`Run`) to `+80.4°` (`Dead` / `Bow` / `Point`) | `Home = -130.00°` places `1650 µs` at **`-26.50°`**; `300–2950 µs` covers `-148.0°` to `+90.5°`, keeping all active motions inside `440–2838 µs`. |
| **Shoulder (`Part_002 / 003`)** | Outward to `-100°`; rear inward chassis stop `+3.6°..+13.5°` | `-100.1°` (`Wave`) to `+10.5°` (`Crawl`) | Retain existing shoulder mounting (`~1650–1760 µs` at `0.00°`). |

## Channel, inversion and seating pulse table

Left and right are the robot's own sides looking forward through the LCD face.
Legacy CAD names (`FL/FR` vs `RL/RR`) reverse front and rear—do not swap servo plugs.

| Physical leg | CAD leg | Joint IDs (Sh / Car / Crk) | PCA9685 sockets | CD74HC4067 inputs | Carrier & crank `Invert` | Seating pulse (Car & Crk) | Rearward Home model angle |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Rear left** | `FL` | `0 / 1 / 2` | `0 / 1 / 2` | `C4 / C5 / C6` | **On (`true`)** | **`2800 µs`** | Carrier **`-30.87°`**, Crank **`-130.00°`** |
| **Rear right** | `FR` | `3 / 4 / 5` | `3 / 4 / 5` | `C7 / C8 / C9` | **Off (`false`)** | **`500 µs`** | Carrier **`-30.87°`**, Crank **`-130.00°`** |
| **Front left** | `RL` | `6 / 7 / 8` | `6 / 7 / 8` | `C10 / C11 / C12` | **On (`true`)** | **`2800 µs`** | Carrier **`-30.87°`**, Crank **`-130.00°`** |
| **Front right** | `RR` | `9 / 10 / 11` | `9 / 10 / 11` | `C13 / C14 / C15` | **Off (`false`)** | **`500 µs`** | Carrier **`-30.87°`**, Crank **`-130.00°`** |

## Step-by-step horn placement on the robot

1. **Leave one end of the `31 mm` connecting rod (`Part_026`) unbolted** while
   pressing horns onto the servo splines so the closed 4-bar cannot pull either
   shaft away from its commanded electrical position.
2. **Command the seating pulses** in **Body Control → Joint Calibration**:
   - **Left carriers & cranks (`1, 2, 7, 8`)**: command **`2800 µs`**.
   - **Right carriers & cranks (`4, 5, 10, 11`)**: command **`500 µs`**.
3. **Seat the Carrier (`Part_023`, `-30.87°`)**:
   - Both arms of the trimmed 2-way horn align collinear (`0.0°`) with the `28 mm`
     shaft-to-knee centerline.
   - Press `Part_023` onto the carrier spline pointing **straight horizontally
     backward toward the tail** (`-179.24°` world, `0.8°` below horizontal).
   - **21-tooth spline half-tooth trick:** an MG90S spline has 21 teeth (`17.14°`
     per tooth). Because the 2-way horn is `180°` symmetric (`10.5` teeth),
     flipping the 2-way horn `180°` inside the `Part_023` sandwich shifts spline
     engagement by half a tooth (`8.57°`), allowing alignment within `±4.3°` of
     horizontal.
4. **Seat the Crank (`Part_009`, `-130.00°`)**:
   - The single trimmed horn arm aligns collinear (`0.0°`) with the `16 mm`
     shaft-to-rod-bearing centerline.
   - Press `Part_009` onto the crank spline pointing **forward and slightly upward
     (`+12.38°` above forward horizontal)**, right where the underside of `Part_009`
     **just kisses / barely clears** (`~0.2 mm` / `1.0°`) the top bevel of `Part_023`'s
     snout (mesh contact starts at `-131.0°`).
5. **Install shaft screws and bolt the `31 mm` connecting rod (`Part_026`)**:
   - Install the `M2` (`4 × 1.5 mm` head) shaft screws on both servos, then bolt
     `Part_026` to the `37 mm` pickup (`Part_027`) (commanding `1650 µs` on both
     servos opens the linkage to `+72.63° / -26.50°` for easy screw access if needed).
   - **Visual check:** when returned to the Rearward Assembly Pose (`-30.87°, -130.00°`)
     with the rod bolted, the `55 mm` lower leg / shin hangs **straight vertical**
     (`2.1°` from plumb).

## Capturing and saving Home in Body Control

Home (`home_us`, `home_cd`) is the per-joint reference pair used to map model
angles to pulses; normal startup rises to solved **Stand (`0.00°, -5.46°, -62.08°`)**
rather than holding the rearward assembly pose.

1. Detach servo outputs in **Body Control → Joint Calibration** and place all four
   legs into the matching physical **Rearward Assembly Pose** (carriers horizontal
   backward; cranks resting just at the carrier snout touch-off; shins vertical).
2. For each carrier (`1, 4, 7, 10`) and crank (`2, 5, 8, 11`):
   - Verify **Invert** (`On` for Left `1, 2, 7, 8`; `Off` for Right `4, 5, 10, 11`)
     and scale **`11.1111 µs/°`**.
   - Select **`Rearward assembly pose`** (`-30.87°` carrier, `-130.00°` crank).
   - Click **Capture Home** (records the live fourth-wire `measured_us` for that
     spline tooth), then click **Apply & save to robot**.
3. Place the robot on its stand (feet clear) and test **Stand** (`0°, -5.46°, -62.08°`)
   to confirm level, symmetric travel on all four legs.
4. Optionally run **Calibrate servos** ([`auto_calibration.py`](../../Master/gateway/auto_calibration.py))
   unloaded (to refresh 3-point fourth-wire curves if servos were swapped) and on
   flat hard ground to let IMU + fourth-wire load balancing fine-trim carrier and
   shoulder `home_us`.

## Blender interactive preview (`N → Ainekio → Leg posing`)

In `Slave/hardware/v2-12servo/v3-2.blend` (scenes `v2` and `v2 - Concept Shell`),
open the right-hand sidebar (`N` → **Ainekio** → **Leg posing**):

- **Assembly Pose — All 4 (Option A)**: sets all four legs to `(0.00°, -30.87°, -130.00°)`.
- **Stand all 4**: sets all four legs to Study A Stand `(0.00°, -5.46°, -62.08°)`.
- **1650 us Midpoint**: sets all four legs to `(0.00°, +72.63°, -26.50°)`.
- **Restore all 4**: restores pre-posing scene angles.
