#!/usr/bin/env python3
"""
Hub-and-Spoke World Transit Portal Builders for simulator.ainek.io.

Design philosophy — Zero visual clutter in scenic worlds:
  - `v2_lab` (Robotics Lab) houses the dedicated, enclosed **World Transit Room**
    behind its South Wall (`z = -4.40 .. -12.40 m`), containing the 9 labeled
    doorways to all 9 enrichment worlds (`mars_jezero`, `observatory`, `yggdrasil`,
    `miranda`, `solitude`, `sci-fi-room`, `canyon_sunset`, `ruined_city`, `graveyard`).
  - Each of the 9 scenic destination worlds features ONLY ONE small, subtle,
    deeply integrated Transit Portal (~1.3–1.5 m wide, muted natural materials,
    low-opacity shimmer, zero sprawling plazas or stadium walls) tucked into that
    world's existing structure or natural terrain right behind spawn (`-Z`).
  - Stepping through any world's single Transit Portal transports the robot
    directly inside `v2_lab`'s World Transit Room (`arrivalPosThree = [0, 0, -5.65]`,
    `arrivalYawRad = pi`, facing all 9 world doorways, with the open north archway
    leading straight out onto the Robotics Lab Obstacle Course).
"""

from __future__ import annotations

import math
from typing import Any

from build_yggdrasil_level import _SceneBuilder

#Inside `v2_lab` World Transit Room arrival pose when returning from any world:
TRANSIT_ROOM_ARRIVAL_POS_THREE: list[float] = [0.0, 0.0, -5.65]
TRANSIT_ROOM_ARRIVAL_YAW_RAD: float = round(math.pi, 5)

PORTAL_DEST_META: dict[str, dict[str, str]] = {
    "v2_lab": {
        "label": "World Transit Room",
        "subtitle": "Portal Hub & Robotics Lab",
        "accent": "#38bdf8",
    },
    "mars_jezero": {
        "label": "Mars · Jezero Crater",
        "subtitle": "0.38g Crater & Kodiak Butte",
        "accent": "#f97316",
    },
    "observatory": {
        "label": "Observatory",
        "subtitle": "Coastal Cliff & Stone Dome",
        "accent": "#0ea5e9",
    },
    "yggdrasil": {
        "label": "Yggdrasil (Tree of Life)",
        "subtitle": "27m World Tree & Bifrost",
        "accent": "#4ade80",
    },
    "miranda": {
        "label": "Miranda Wreck",
        "subtitle": "Derelict Ship & Dying Star",
        "accent": "#f43f5e",
    },
    "solitude": {
        "label": "Solitude (Stonehenge)",
        "subtitle": "Stonehenge & Lone Firefly",
        "accent": "#fbbf24",
    },
    "sci-fi-room": {
        "label": "Sci Fi Room (Astral House)",
        "subtitle": "Chronos-Orrery & Escher Stairs",
        "accent": "#c084fc",
    },
    "canyon_sunset": {
        "label": "Sunset Mesa",
        "subtitle": "6 Trails · Gorge & Chasms",
        "accent": "#fb923c",
    },
    "ruined_city": {
        "label": "Burning Ruined City",
        "subtitle": "USAR Fire & Rescue Sector",
        "accent": "#eab308",
    },
    "graveyard": {
        "label": "Humanity's Graveyard",
        "subtitle": "Post-Human Moor & Crypt",
        "accent": "#2dd4bf",
    },
}

LAB_HUB_TARGETS: tuple[str, ...] = (
    "mars_jezero",
    "observatory",
    "yggdrasil",
    "solitude",
    "sci-fi-room",
    "miranda",
    "canyon_sunset",
    "ruined_city",
    "graveyard",
)


def _lw(
    cx: float,
    base_y: float,
    cz: float,
    yaw: float,
    lx: float,
    ly: float,
    lz: float,
) -> list[float]:
    """Transform portal-local (lx=right, ly=up, lz=outward-toward-viewer) into Three.js world XYZ."""
    cy = math.cos(yaw)
    sy = math.sin(yaw)
    return [
        cx + lx * cy + lz * sy,
        base_y + ly,
        cz - lx * sy + lz * cy,
    ]


def _make_portal_spec(
    host_id: str,
    target_id: str,
    x: float,
    base_y: float,
    z: float,
    yaw: float,
    *,
    lz_offset: float = -0.02,
    half_w: float = 0.54,
    half_d: float = 0.36,
    to_transit_room: bool = False,
) -> dict[str, Any]:
    meta = PORTAL_DEST_META[target_id]
    trig = _lw(x, base_y, z, yaw, 0.0, 0.72, lz_offset)
    spec: dict[str, Any] = {
        "id": f"portal_{host_id}_to_{target_id}",
        "targetLevelId": target_id,
        "label": meta["label"],
        "subtitle": meta["subtitle"],
        "accentHex": meta["accent"],
        "posThree": [round(v, 4) for v in trig],
        "yawRad": round(float(yaw), 5),
        "triggerHalfSizeThree": [half_w, 1.35, half_d],
    }
    if to_transit_room:
        spec["arrivalPosThree"] = list(TRANSIT_ROOM_ARRIVAL_POS_THREE)
        spec["arrivalYawRad"] = TRANSIT_ROOM_ARRIVAL_YAW_RAD
    return spec


def _add_sign_pair(
    b: _SceneBuilder,
    host_id: str,
    target_id: str,
    x: float,
    base_y: float,
    z: float,
    yaw: float,
    *,
    door_pos_local: tuple[float, float, float] = (0.0, 1.22, 0.14),
    door_size: tuple[float, float] = (0.82, 0.27),
    eye_pos_local: tuple[float, float, float] = (0.72, 0.22, 0.18),
    eye_size: tuple[float, float] = (0.38, 0.20),
    backing_color: str = "#27303a",
    emissive_intensity: float = 0.18,
    stake_post: bool = False,
    with_door_backing: bool = True,
) -> None:
    """Attach a compact destination plaque + robot chin-camera eye-level marker."""
    dx, dy, dz = door_pos_local
    if with_door_backing:
        b.add_box(
            f"portal_door_backing_{host_id}_{target_id}",
            _lw(x, base_y, z, yaw, dx, dy, dz - 0.016),
            [door_size[0] + 0.05, door_size[1] + 0.05, 0.026],
            rot=[0.0, yaw, 0.0],
            color=backing_color,
            roughness=0.86,
            flat_shading=True,
            solid=False,
        )
    b.add_box(
        f"portal_door_sign_{host_id}__{target_id}",
        _lw(x, base_y, z, yaw, dx, dy, dz),
        [door_size[0], door_size[1], 0.008],
        rot=[0.0, yaw, 0.0],
        color="#ffffff",
        emissive="#ffffff",
        emissive_intensity=emissive_intensity,
        roughness=0.58,
        solid=False,
    )
    ex, ey, ez = eye_pos_local
    if stake_post:
        b.add_cylinder(
            f"portal_eye_stake_{host_id}_{target_id}",
            _lw(x, base_y, z, yaw, ex, ey * 0.55, ez - 0.03),
            0.024,
            0.032,
            ey + 0.06,
            segments=7,
            color=backing_color,
            roughness=0.90,
            solid=False,
        )
    b.add_box(
        f"portal_eye_backing_{host_id}_{target_id}",
        _lw(x, base_y, z, yaw, ex, ey, ez - 0.015),
        [eye_size[0] + 0.036, eye_size[1] + 0.036, 0.024],
        rot=[0.0, yaw, 0.0],
        color=backing_color,
        roughness=0.86,
        flat_shading=True,
        solid=False,
    )
    b.add_box(
        f"portal_eye_sign_{host_id}__{target_id}",
        _lw(x, base_y, z, yaw, ex, ey, ez),
        [eye_size[0], eye_size[1], 0.007],
        rot=[0.0, yaw, 0.0],
        color="#ffffff",
        emissive="#ffffff",
        emissive_intensity=emissive_intensity,
        roughness=0.58,
        solid=False,
    )


# =============================================================================
# 1. ROBOTICS LAB (`v2_lab`) — Central World Transit Room (9 World Doorways!)
# =============================================================================
def build_robotics_lab_transit_annex(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "v2_lab"
    cx = 0.0
    z_entrance, z_back, half_w = -4.40, -12.40, 6.50
    wall_h = 3.60
    z_mid = 0.5 * (z_entrance + z_back)
    depth = (z_entrance - z_back) + 0.90

    # Entrance archway on the South Wall (`z = -4.40`):
    # Front (+Z) faces main Robotics Lab ("WORLD TRANSIT ANNEX");
    # Back (-Z) faces inside the Portal Room ("EXIT TO ROBOTICS LAB")!
    for side, sx in (("l", -1.50), ("r", 1.50)):
        b.add_box(
            f"portal_entrance_post_{host_id}_{side}",
            [sx, 0.92, z_entrance],
            [0.34, 1.84, 0.34],
            color="#273549",
            metalness=0.58,
            roughness=0.36,
            solid=True,
        )
        b.add_box(
            f"portal_entrance_strip_{host_id}_{side}",
            [sx, 0.50, z_entrance + 0.185],
            [0.055, 0.84, 0.025],
            color="#38bdf8",
            emissive="#38bdf8",
            emissive_intensity=0.95,
            solid=False,
        )
        # Eye-level entrance sign facing the main Lab (+Z)
        b.add_box(
            f"portal_hub_sign_{host_id}_{1 if side == 'l' else 2}",
            [sx, 0.28, z_entrance + 0.195],
            [0.62, 0.22, 0.008],
            color="#ffffff",
            emissive="#ffffff",
            emissive_intensity=0.42,
            solid=False,
        )
        # Eye-level exit sign facing inside the Transit Room (-Z) so arriving robots see the Lab exit!
        b.add_box(
            f"portal_hub_sign_{host_id}_{'l' if side == 'l' else 'r'}_back",
            [sx, 0.28, z_entrance - 0.195],
            [0.62, 0.22, 0.008],
            rot=[0.0, math.pi, 0.0],
            color="#ffffff",
            emissive="#ffffff",
            emissive_intensity=0.42,
            solid=False,
        )

    b.add_box(
        f"portal_hub_backing_{host_id}",
        [cx, 1.30, z_entrance],
        [2.96, 0.78, 0.14],
        color="#1e293b",
        roughness=0.72,
        solid=False,
    )
    b.add_box(
        f"portal_hub_sign_{host_id}",
        [cx, 1.30, z_entrance + 0.082],
        [2.84, 0.68, 0.010],
        color="#ffffff",
        emissive="#ffffff",
        emissive_intensity=0.44,
        roughness=0.38,
        solid=False,
    )
    b.add_box(
        f"portal_hub_sign_{host_id}_back",
        [cx, 1.30, z_entrance - 0.082],
        [2.84, 0.68, 0.010],
        rot=[0.0, math.pi, 0.0],
        color="#ffffff",
        emissive="#ffffff",
        emissive_intensity=0.44,
        roughness=0.38,
        solid=False,
    )

    # Enclosed lab annex walls, cyan trim, overhead steel gantry trusses & LED bars
    for side, wx in (("w", -half_w), ("e", half_w)):
        b.add_box(f"portal_side_wall_{host_id}_{side}", [wx, wall_h * 0.5, z_mid - 0.2], [0.24, wall_h, depth], color="#263345", metalness=0.38, roughness=0.58, solid=True)
        b.add_box(f"portal_side_trim_{host_id}_{side}", [wx + (0.14 if side == "w" else -0.14), 1.31, z_mid - 0.2], [0.04, 0.05, depth - 0.2], color="#38bdf8", emissive="#0284c7", emissive_intensity=0.72, solid=False)
    b.add_box(f"portal_back_wall_{host_id}", [cx, wall_h * 0.5, z_back - 0.44], [half_w * 2.0 + 0.24, wall_h, 0.26], color="#263345", metalness=0.38, roughness=0.58, solid=True)
    b.add_box(f"portal_back_trim_{host_id}", [cx, 1.31, z_back - 0.30], [half_w * 2.0, 0.05, 0.04], color="#38bdf8", emissive="#0284c7", emissive_intensity=0.72, solid=False)

    for ti, tz in enumerate((z_entrance - 1.6, z_mid, z_back + 1.1)):
        b.add_box(f"portal_truss_{host_id}_{ti}", [cx, wall_h + 0.12, tz], [half_w * 2.0 + 0.2, 0.18, 0.22], color="#334155", metalness=0.65, roughness=0.35, solid=False)
        b.add_box(f"portal_truss_led_{host_id}_{ti}", [cx, wall_h + 0.01, tz], [half_w * 1.72, 0.04, 0.10], color="#e0f2fe", emissive="#bae6fd", emissive_intensity=1.2, solid=False)

    b.add_poly("portal_compass_outer_v2_lab", "torus", [cx, 0.005, z_mid], [1.15, 0.016, 8, 32], rot=[math.pi / 2.0, 0.0, 0.0], color="#38bdf8", emissive="#0ea5e9", emissive_intensity=0.9, flat_shading=False)
    b.add_poly("holo_projection_transit_globe", "icosahedron", [cx, 0.52, z_mid], [0.22, 1], color="#7dd3fc", emissive="#0284c7", emissive_intensity=0.95, opacity=0.45)

    side_zs = (-6.16, -8.64, -11.12)
    placements = [
        (LAB_HUB_TARGETS[0], -half_w + 0.48, side_zs[0], math.pi * 0.5),
        (LAB_HUB_TARGETS[1], -half_w + 0.48, side_zs[1], math.pi * 0.5),
        (LAB_HUB_TARGETS[2], -half_w + 0.48, side_zs[2], math.pi * 0.5),
        (LAB_HUB_TARGETS[3], -3.05, z_back, 0.0),
        (LAB_HUB_TARGETS[4], 0.0, z_back, 0.0),
        (LAB_HUB_TARGETS[5], 3.05, z_back, 0.0),
        (LAB_HUB_TARGETS[6], half_w - 0.48, side_zs[2], -math.pi * 0.5),
        (LAB_HUB_TARGETS[7], half_w - 0.48, side_zs[1], -math.pi * 0.5),
        (LAB_HUB_TARGETS[8], half_w - 0.48, side_zs[0], -math.pi * 0.5),
    ]
    portals: list[dict[str, Any]] = []
    for tid, dx, dz, dyaw in placements:
        accent = PORTAL_DEST_META[tid]["accent"]
        for side, sx in (("l", -0.69), ("r", 0.69)):
            b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.73, 0.0), [0.22, 1.46, 0.28], rot=[0.0, dyaw, 0.0], color="#273549", metalness=0.58, roughness=0.36, solid=True)
            b.add_box(f"portal_jamb_glow_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx * 0.83, 0.46, 0.04), [0.024, 0.88, 0.045], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=1.05, solid=False)
        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.73, -0.32), [1.60, 1.46, 0.14], rot=[0.0, dyaw, 0.0], color="#070d19", solid=True)
        b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.46, -0.04), [1.14, 0.90, 0.026], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.95, opacity=0.32, solid=False)
        b.add_box(f"portal_lintel_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 1.19, 0.0), [1.70, 0.54, 0.32], rot=[0.0, dyaw, 0.0], color="#1e293b", metalness=0.6, roughness=0.34, solid=False)
        b.add_box(f"portal_threshold_arrow_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.004, 0.28), [0.12, 0.004, 0.34], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.95, solid=False)
        _add_sign_pair(
            b,
            host_id,
            tid,
            dx,
            0.0,
            dz,
            dyaw,
            door_pos_local=(0.0, 1.19, 0.172),
            door_size=(1.42, 0.46),
            eye_pos_local=(0.69, 0.25, 0.176),
            eye_size=(0.46, 0.25),
            backing_color="#1e293b",
            emissive_intensity=0.42,
            with_door_backing=False,
        )
        portals.append(_make_portal_spec(host_id, tid, dx, 0.0, dz, dyaw))

    b.add_light("light_portal_hub_v2_lab_c", [cx, 2.8, z_mid], "#e0f2fe", 2.6, 14.0)
    b.add_light("light_portal_hub_v2_lab_s", [cx, 2.4, z_entrance + 0.8], "#bae6fd", 2.2, 10.0)
    return portals


# =============================================================================
# 2. SOLITUDE (`solitude`) — 1 Quiet, Mossy Outlying Ancient Stone Arch
# =============================================================================
def build_solitude_single_stone_arch(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id, tid = "solitude", "v2_lab"
    dx, dy, dz, dyaw = 0.0, 0.0, -3.85, 0.0

    # Humble, weathered ancient outlying stone arch (~1.4m wide, 1.5m tall) nestled quietly in the grass
    for side, sx, lean_z in (("l", -0.62, -0.05), ("r", 0.62, 0.05)):
        b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, dy, dz, dyaw, sx, 0.50, 0.0), [0.28, 1.00, 0.32], rot=[0.0, dyaw, lean_z], color="#636d78" if side == "l" else "#5a646e", roughness=0.93, flat_shading=True, solid=True)
        b.add_poly(f"portal_sol_moss_{side}", "sphere", _lw(dx, dy, dz, dyaw, sx * 0.96, 0.05, 0.14), [0.18, 7, 6], scale=[1.2, 0.38, 1.0], color="#3b6639", roughness=0.95)
        b.add_box(f"portal_sol_rune_{side}", _lw(dx, dy, dz, dyaw, sx * 0.76, 0.48, 0.06), [0.02, 0.46, 0.03], rot=[0.0, dyaw, 0.0], color="#fde68a", emissive="#f59e0b", emissive_intensity=0.55, solid=False)

    # Semicircular 5-stone mossy arch ring crowning the twin stones
    for vi, vang in enumerate((-0.95, -0.48, 0.0, 0.48, 0.95)):
        is_key = vi == 2
        b.add_box(
            f"portal_sol_arch_stone_{tid}_{vi}",
            _lw(dx, dy, dz, dyaw, math.sin(vang) * 0.60, 0.96 + math.cos(vang) * 0.48, 0.0),
            [0.32 if is_key else 0.28, 0.28 if is_key else 0.22, 0.34],
            rot=[0.0, dyaw, -vang],
            color="#6e7884" if is_key else "#5d6772",
            roughness=0.93,
            flat_shading=True,
            solid=False,
        )

    b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.58, -0.34), [1.22, 1.16, 0.16], rot=[0.0, dyaw, 0.0], color="#19222a", roughness=0.96, flat_shading=True, solid=True, opacity=0.02, visual=False)
    b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.52, -0.02), [0.96, 0.94, 0.018], rot=[0.0, dyaw, 0.0], color="#fcd34d", emissive="#f59e0b", emissive_intensity=0.55, opacity=0.13, solid=False)

    _add_sign_pair(
        b,
        host_id,
        tid,
        dx,
        dy,
        dz,
        dyaw,
        door_pos_local=(0.0, 1.38, 0.19),
        door_size=(0.76, 0.24),
        eye_pos_local=(0.76, 0.19, 0.22),
        eye_size=(0.36, 0.18),
        backing_color="#4f5963",
        emissive_intensity=0.15,
    )
    return [_make_portal_spec(host_id, tid, dx, dy, dz, dyaw, half_w=0.48, to_transit_room=True)]


# =============================================================================
# 3. GRAVEYARD (`graveyard`) — 1 Discreet Sunken Crypt / Open Tomb by the Gate
# =============================================================================
def build_graveyard_single_sunken_crypt(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id, tid = "graveyard", "v2_lab"
    dx, dy, dz, dyaw = -0.95, 0.0, -3.65, 0.18

    # Compact weathered stone tomb curbs + slid-askew stone coffin lid & descending crypt steps
    for side, sx in (("l", -0.64), ("r", 0.64)):
        b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, dy, dz, dyaw, sx, 0.20, 0.08), [0.22, 0.40, 1.24], rot=[0.0, dyaw, 0.0], color="#3c4652", roughness=0.92, flat_shading=True, solid=True)
        b.add_poly(f"portal_grave_dirt_{side}", "sphere", _lw(dx, dy, dz, dyaw, sx * 1.28, 0.04, 0.12), [0.20, 8, 6], scale=[0.85, 0.38, 1.9], rot=[0.0, dyaw, 0.0], color="#211b17", roughness=0.98)

    b.add_box(
        f"portal_grave_coffin_lid_{tid}",
        _lw(dx, dy, dz, dyaw, -0.82, 0.22, 0.08),
        [0.40, 0.08, 1.12],
        rot=[0.07, dyaw - 0.24, -0.32],
        color="#4b5563",
        roughness=0.90,
        flat_shading=True,
        solid=False,
    )
    b.add_box(f"portal_grave_pit_mouth_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.004, 0.10), [1.04, 0.008, 1.12], rot=[0.0, dyaw, 0.0], color="#05070b", roughness=0.98, solid=False)
    for st_i in range(3):
        b.add_box(f"portal_grave_step_{st_i}", _lw(dx, dy, dz, dyaw, 0.0, 0.011 - st_i * 0.003, 0.54 - st_i * 0.20), [0.98, 0.007, 0.16], rot=[0.0, dyaw, 0.0], color="#1f2937", roughness=0.9, solid=False)

    # Subtle moonlit tomb mist hovering over the crypt steps + Gothic arched headstone at head of tomb
    b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.22, 0.06), [1.00, 0.42, 0.76], rot=[0.0, dyaw, 0.0], color="#5eead4", emissive="#14b8a6", emissive_intensity=0.55, opacity=0.16, solid=False)
    b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.58, -0.50), [1.18, 1.16, 0.20], rot=[0.0, dyaw, 0.02], color="#374151", roughness=0.88, flat_shading=True, solid=True)
    b.add_poly("portal_crypt_gable_roof", "cone", _lw(dx, dy, dz, dyaw, 0.0, 1.32, -0.50), [0.58, 0.36, 4], rot=[0.0, dyaw + math.pi / 4.0, 0.0], color="#475569", roughness=0.86)

    _add_sign_pair(
        b,
        host_id,
        tid,
        dx,
        dy,
        dz,
        dyaw,
        door_pos_local=(0.0, 0.76, -0.38),
        door_size=(0.86, 0.38),
        eye_pos_local=(0.64, 0.21, 0.72),
        eye_size=(0.38, 0.19),
        backing_color="#2d3640",
        emissive_intensity=0.16,
        with_door_backing=False,
    )
    return [_make_portal_spec(host_id, tid, dx, dy, dz, dyaw, lz_offset=0.10, half_w=0.48, half_d=0.44, to_transit_room=True)]


# =============================================================================
# 4. YGGDRASIL (`yggdrasil`) — 1 Living Root Arch at the South Tip of Bifrost
# =============================================================================
def build_yggdrasil_single_bifrost_root_arch(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id, tid = "yggdrasil", "v2_lab"
    dx, dy, dz, dyaw = 0.0, 0.0, -5.15, 0.0

    # Small rounded stone bridgehead cap widening the south tip of the existing Bifrost (`z = -5.15`)
    b.add_cylinder("portal_ygg_moss_island", [dx, -0.10, dz], 1.18, 0.92, 0.20, segments=14, color="#2b4534", roughness=0.94, flat_shading=True, solid=True)

    for side, sx in (("l", -0.62), ("r", 0.62)):
        b.add_cylinder(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, dy, dz, dyaw, sx, 0.52, 0.0), 0.14, 0.21, 1.04, segments=7, color="#55392a", roughness=0.92, solid=True)
        p1 = _lw(dx, dy, dz, dyaw, sx, 0.98, 0.0)
        p2 = _lw(dx, dy, dz, dyaw, sx * 0.45, 1.42, 0.04)
        p3 = _lw(dx, dy, dz, dyaw, 0.0, 1.62, 0.02)
        b.add_segment(f"portal_ygg_root_mid_{side}", p1, p2, 0.14, 0.10, segments=7, color="#5f4130", solid=False)
        b.add_segment(f"portal_ygg_root_top_{side}", p2, p3, 0.10, 0.07, segments=6, color="#6b4936", solid=False)
        b.add_box(f"portal_ygg_sap_{side}", _lw(dx, dy, dz, dyaw, sx * 0.84, 0.50, 0.08), [0.02, 0.56, 0.025], rot=[0.0, dyaw, 0.0], color="#6ee7b7", emissive="#10b981", emissive_intensity=0.65, solid=False)

    b.add_poly("portal_ygg_canopy", "dodecahedron", _lw(dx, dy, dz, dyaw, 0.0, 1.70, 0.0), [0.34, 0], scale=[1.35, 0.65, 0.85], color="#16a34a", emissive="#14532d", emissive_intensity=0.22)
    b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.58, -0.32), [1.18, 1.16, 0.14], rot=[0.0, dyaw, 0.0], color="#0f1f18", solid=True, opacity=0.02, visual=False)
    b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.50, -0.02), [0.98, 0.94, 0.018], rot=[0.0, dyaw, 0.0], color="#6ee7b7", emissive="#10b981", emissive_intensity=0.60, opacity=0.15, solid=False)

    _add_sign_pair(
        b,
        host_id,
        tid,
        dx,
        dy,
        dz,
        dyaw,
        door_pos_local=(0.0, 1.28, 0.14),
        door_size=(0.78, 0.25),
        eye_pos_local=(0.72, 0.20, 0.18),
        eye_size=(0.36, 0.18),
        backing_color="#2a3d35",
        emissive_intensity=0.17,
    )
    return [_make_portal_spec(host_id, tid, dx, dy, dz, dyaw, half_w=0.46, to_transit_room=True)]


# =============================================================================
# 5. MARS JEZERO (`mars_jezero`) — 1 Compact Rover Airlock Pod by Touchdown Pad
# =============================================================================
def build_mars_single_rover_airlock(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id, tid = "mars_jezero", "v2_lab"
    dx, dy, dz, dyaw = -2.10, 0.0, -4.20, 0.44

    # Compact 1.9m titanium threshold pad sitting flush on `y = 0.000 m` Martian regolith
    b.add_cylinder("portal_mars_lander_deck", [dx, -0.04, dz], 1.12, 1.24, 0.088, segments=12, color="#3b424d", metalness=0.62, roughness=0.45, flat_shading=True, solid=True)

    for side, sx in (("l", -0.62), ("r", 0.62)):
        b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, dy, dz, dyaw, sx, 0.56, 0.0), [0.20, 1.12, 0.42], rot=[0.0, dyaw, 0.0], color="#cbd5e1", metalness=0.70, roughness=0.35, solid=True)

    b.add_cylinder("portal_mars_pod_shell", _lw(dx, dy, dz, dyaw, 0.0, 0.64, -0.32), 0.76, 0.78, 0.78, segments=14, rot=[math.pi / 2.0, dyaw, 0.0], color="#e2e8f0", metalness=0.66, roughness=0.34, solid=False)
    b.add_cylinder("portal_mars_pod_kapton", _lw(dx, dy, dz, dyaw, 0.0, 0.64, -0.48), 0.79, 0.79, 0.30, segments=14, rot=[math.pi / 2.0, dyaw, 0.0], color="#eab308", emissive="#b45309", emissive_intensity=0.22, metalness=0.84, roughness=0.22, solid=False)
    b.add_poly("portal_mars_hatch_ring", "torus", _lw(dx, dy, dz, dyaw, 0.0, 0.62, 0.10), [0.68, 0.055, 8, 22], rot=[0.0, dyaw, 0.0], color="#94a3b8", metalness=0.72, roughness=0.30)

    # Note: mars_jezero contract requires every solid collider to have an opaque visible primitive nearby!
    b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.60, -0.42), [1.30, 1.20, 0.14], rot=[0.0, dyaw, 0.0], color="#1c120c", solid=True)
    b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.52, 0.03), [0.98, 0.96, 0.020], rot=[0.0, dyaw, 0.0], color="#38bdf8", emissive="#0284c7", emissive_intensity=0.62, opacity=0.18, solid=False)

    _add_sign_pair(
        b,
        host_id,
        tid,
        dx,
        dy,
        dz,
        dyaw,
        door_pos_local=(0.0, 1.38, 0.12),
        door_size=(0.82, 0.26),
        eye_pos_local=(0.78, 0.21, 0.22),
        eye_size=(0.38, 0.19),
        backing_color="#3b2316",
        emissive_intensity=0.20,
        stake_post=True,
    )
    return [_make_portal_spec(host_id, tid, dx, dy, dz, dyaw, half_w=0.48, to_transit_room=True)]


# =============================================================================
# 6. OBSERVATORY (`observatory`) — 1 Weathered Coastal Stone Archway on Bedrock
# =============================================================================
def build_observatory_single_coastal_arch(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id, tid = "observatory", "v2_lab"
    dx, base_y, dz, dyaw = 0.80, 0.10, -3.85, -0.16

    # Discreet 2.1m weathered flagstone footing flush with the natural `+0.084 m` coastal rock behind spawn
    b.add_ramp("portal_obs_threshold_ramp", 0.42, -0.02, -2.35, 0.68, base_y, -3.15, width=1.45, thickness=0.14, color="#556070")
    b.add_cylinder("portal_obs_rotunda_plaza", [dx, base_y - 0.14, dz + 0.15], 1.22, 1.36, 0.28, segments=14, color="#4e5968", roughness=0.84, flat_shading=True, solid=True)

    for side, sx in (("l", -0.62), ("r", 0.62)):
        b.add_cylinder(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, base_y, dz, dyaw, sx, 0.52, 0.0), 0.14, 0.17, 1.04, segments=12, color="#647080", roughness=0.78, solid=True)
        b.add_box(f"portal_obs_capital_{side}", _lw(dx, base_y, dz, dyaw, sx, 1.06, 0.0), [0.34, 0.08, 0.34], rot=[0.0, dyaw, 0.0], color="#ca8a04", metalness=0.68, roughness=0.32, solid=False)

    for vi in range(7):
        vang = -math.pi * 0.45 + vi * (math.pi * 0.90 / 6.0)
        b.add_box(
            f"portal_obs_arch_{vi}",
            _lw(dx, base_y, dz, dyaw, math.sin(vang) * 0.62, 1.04 + math.cos(vang) * 0.54, 0.0),
            [0.24, 0.20, 0.28],
            rot=[0.0, dyaw, -vang],
            color="#ca8a04" if vi == 3 else "#5b6777",
            metalness=0.68 if vi == 3 else 0.18,
            roughness=0.35 if vi == 3 else 0.82,
            flat_shading=True,
            solid=False,
        )

    b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.60, -0.34), [1.22, 1.20, 0.14], rot=[0.0, dyaw, 0.0], color="#141c28", solid=True, opacity=0.02, visual=False)
    b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.52, -0.02), [0.98, 0.98, 0.018], rot=[0.0, dyaw, 0.0], color="#7dd3fc", emissive="#0284c7", emissive_intensity=0.58, opacity=0.15, solid=False)

    _add_sign_pair(
        b,
        host_id,
        tid,
        dx,
        base_y,
        dz,
        dyaw,
        door_pos_local=(0.0, 1.48, 0.16),
        door_size=(0.80, 0.26),
        eye_pos_local=(0.76, 0.20, 0.18),
        eye_size=(0.36, 0.18),
        backing_color="#283444",
        emissive_intensity=0.18,
    )
    return [_make_portal_spec(host_id, tid, dx, base_y, dz, dyaw, half_w=0.48, to_transit_room=True)]


# =============================================================================
# 7. MIRANDA WRECK (`miranda`) — 1 Aft Bulkhead Airlock Hatch on Existing Spine
# =============================================================================
def build_miranda_single_aft_airlock(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id, tid = "miranda", "v2_lab"
    # Built directly onto the existing aft edge of `miranda_main_deck` (`z = -4.50 m`) — zero extra room!
    dx, dy, dz, dyaw = 0.0, 0.0, -4.22, 0.0

    b.add_box("portal_mir_carousel_deck", [dx, 0.003, dz + 0.18], [1.46, 0.006, 0.72], color="#2c3545", metalness=0.62, roughness=0.48, solid=False)
    for side, sx, tilt in (("l", -0.64, -0.08), ("r", 0.64, 0.08)):
        b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, dy, dz, dyaw, sx, 0.64, 0.0), [0.24, 1.28, 0.32], rot=[0.0, dyaw, tilt], color="#2c3545", metalness=0.68, roughness=0.44, solid=True)
        b.add_box(f"portal_mir_clamp_{side}", _lw(dx, dy, dz, dyaw, sx * 0.82, 0.52, 0.16), [0.03, 0.68, 0.04], rot=[0.0, dyaw, tilt], color="#38bdf8", emissive="#0284c7", emissive_intensity=0.80, solid=False)

    b.add_poly("portal_mir_collar", "torus", _lw(dx, dy, dz, dyaw, 0.0, 0.68, 0.06), [0.74, 0.065, 8, 8], rot=[0.0, dyaw, math.pi / 8.0], color="#475569", metalness=0.72, roughness=0.38)
    b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.64, -0.26), [1.42, 1.28, 0.14], rot=[0.0, dyaw, 0.0], color="#07050c", solid=True)
    b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.54, 0.01), [1.00, 0.98, 0.020], rot=[0.0, dyaw, 0.0], color="#38bdf8", emissive="#0284c7", emissive_intensity=0.72, opacity=0.18, solid=False)

    _add_sign_pair(
        b,
        host_id,
        tid,
        dx,
        dy,
        dz,
        dyaw,
        door_pos_local=(0.0, 1.42, 0.12),
        door_size=(0.84, 0.27),
        eye_pos_local=(0.76, 0.22, 0.18),
        eye_size=(0.38, 0.19),
        backing_color="#1f0d16",
        emissive_intensity=0.22,
    )
    return [_make_portal_spec(host_id, tid, dx, dy, dz, dyaw, half_w=0.48, to_transit_room=True)]


# =============================================================================
# 8. SCI-FI ROOM (`sci-fi-room`) — 1 Delicate Floating Halo on South Entry Porch
# =============================================================================
def build_scifi_single_porch_halo(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id, tid = "sci-fi-room", "v2_lab"
    # Sits right at the south threshold of the existing `pavilion_entry_porch` (`z = -3.20 m`)!
    dx, dy, dz, dyaw = 0.0, 0.0, -3.55, 0.0

    b.add_cylinder("portal_scifi_porch_pad", [dx, -0.11, dz + 0.15], 1.28, 0.72, 0.22, segments=8, rot=[0.0, math.pi / 8.0, 0.0], color="#e2e8f0", emissive="#1e1b4b", emissive_intensity=0.12, metalness=0.26, roughness=0.35, flat_shading=True, solid=True)
    for side, sx in (("l", -0.66), ("r", 0.66)):
        b.add_cylinder(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, dy, dz, dyaw, sx, 0.24, 0.0), 0.085, 0.14, 0.48, segments=8, color="#fde68a", emissive="#f59e0b", emissive_intensity=0.35, metalness=0.72, roughness=0.22, solid=True)

    b.add_poly(f"portal_scifi_stargate_{tid}", "torus", _lw(dx, dy, dz, dyaw, 0.0, 0.76, 0.0), [0.72, 0.045, 8, 36], rot=[0.0, dyaw, 0.0], color="#fde68a", emissive="#f59e0b", emissive_intensity=0.72, metalness=0.75, roughness=0.18)
    b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.64, -0.34), [1.18, 1.28, 0.12], rot=[0.0, dyaw, 0.0], color="#17133a", opacity=0.02, solid=True, visual=False)
    b.add_cylinder(f"portal_shimmer_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.76, -0.01), 0.67, 0.67, 0.018, segments=24, rot=[math.pi / 2.0, dyaw, 0.0], color="#7dd3fc", emissive="#38bdf8", emissive_intensity=0.68, opacity=0.16, solid=False)

    _add_sign_pair(
        b,
        host_id,
        tid,
        dx,
        dy,
        dz,
        dyaw,
        door_pos_local=(0.0, 1.56, 0.06),
        door_size=(0.78, 0.25),
        eye_pos_local=(0.78, 0.21, 0.18),
        eye_size=(0.36, 0.18),
        backing_color="#1e1b4b",
        emissive_intensity=0.20,
    )
    return [_make_portal_spec(host_id, tid, dx, dy, dz, dyaw, half_w=0.48, to_transit_room=True)]


# =============================================================================
# 9. SUNSET MESA (`canyon_sunset`) — 1 Natural Wind-Carved Red-Rock Arch
# =============================================================================
def build_canyon_single_sandstone_arch(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id, tid = "canyon_sunset", "v2_lab"
    dx, dy, dz, dyaw = 0.0, 0.0, -3.85, 0.0

    for side, sx in (("l", -0.66), ("r", 0.66)):
        b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, dy, dz, dyaw, sx, 0.52, 0.0), [0.30, 1.04, 0.38], rot=[0.0, dyaw, 0.0], color="#b84b2c", roughness=0.92, flat_shading=True, solid=True)
        b.add_poly(f"portal_cyn_buttress_{side}", "dodecahedron", _lw(dx, dy, dz, dyaw, sx * 1.15, 0.32, 0.04), [0.34, 0], scale=[0.9, 1.35, 1.0], color="#9c3d22", roughness=0.92)

    for vi, ang in enumerate((-0.78, -0.39, 0.0, 0.39, 0.78)):
        b.add_poly(
            f"portal_cyn_rockspan_{tid}_{vi}",
            "dodecahedron",
            _lw(dx, dy, dz, dyaw, math.sin(ang) * 0.66, 0.98 + math.cos(ang) * 0.48, 0.0),
            [0.28, 0],
            scale=[1.15, 0.66, 0.92],
            rot=[0.0, dyaw, -ang],
            color="#d96f38" if vi == 2 else "#b84b2c",
            roughness=0.90,
        )

    b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.58, -0.34), [1.22, 1.16, 0.14], rot=[0.0, dyaw, 0.0], color="#1c0b07", solid=True, opacity=0.02, visual=False)
    b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, dy, dz, dyaw, 0.0, 0.50, -0.02), [0.98, 0.94, 0.018], rot=[0.0, dyaw, 0.0], color="#fed7aa", emissive="#fb923c", emissive_intensity=0.58, opacity=0.14, solid=False)

    _add_sign_pair(
        b,
        host_id,
        tid,
        dx,
        dy,
        dz,
        dyaw,
        door_pos_local=(0.0, 1.38, 0.18),
        door_size=(0.80, 0.26),
        eye_pos_local=(0.80, 0.20, 0.22),
        eye_size=(0.38, 0.19),
        backing_color="#4a2515",
        emissive_intensity=0.18,
        stake_post=True,
    )
    return [_make_portal_spec(host_id, tid, dx, dy, dz, dyaw, half_w=0.48, to_transit_room=True)]


# =============================================================================
# 10. RUINED CITY (`ruined_city`) — 1 Metro Tunnel Breach on South Subway Deck
# =============================================================================
def build_ruined_city_single_metro_breach(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id, tid = "ruined_city", "v2_lab"
    # Sits directly on the south edge of the existing `south_utility_deck` (`y = +0.22 m, z = -4.8`)!
    dx, base_y, dz, dyaw = 0.0, 0.22, -5.75, 0.0

    # Small 0.5m concrete deck apron extending `south_utility_deck` cleanly beneath the culvert mouth
    b.add_box("portal_ruins_subway_apron", [dx, base_y * 0.5, -5.85], [2.40, base_y, 0.95], color="#2c3340", solid=True)

    for side, sx in (("l", -0.64), ("r", 0.64)):
        b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, base_y, dz, dyaw, sx, 0.54, 0.0), [0.24, 1.08, 0.44], rot=[0.0, dyaw, 0.0], color="#434852", roughness=0.92, flat_shading=True, solid=True)
        b.add_cylinder(f"portal_ruins_rebar_{side}", _lw(dx, base_y, dz, dyaw, sx * 0.85, 1.18, 0.04), 0.013, 0.013, 0.30, segments=6, rot=[0.15, dyaw, -0.22 if side == "l" else 0.20], color="#9a3412", metalness=0.7, solid=False)

    b.add_cylinder(f"portal_ruins_culvert_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.60, -0.26), 0.78, 0.78, 0.86, segments=14, rot=[math.pi / 2.0, dyaw, 0.0], color="#4e5460", roughness=0.90, flat_shading=True, solid=False)
    b.add_poly("portal_ruins_culvert_lip", "torus", _lw(dx, base_y, dz, dyaw, 0.0, 0.60, 0.16), [0.72, 0.06, 7, 18], rot=[0.0, dyaw, 0.0], color="#646b78", roughness=0.88)
    b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.58, -0.40), [1.32, 1.16, 0.16], rot=[0.0, dyaw, 0.0], color="#0c0b0c", solid=True)
    b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.50, -0.02), [0.98, 0.94, 0.020], rot=[0.0, dyaw, 0.0], color="#fde047", emissive="#eab308", emissive_intensity=0.60, opacity=0.16, solid=False)

    _add_sign_pair(
        b,
        host_id,
        tid,
        dx,
        base_y,
        dz,
        dyaw,
        door_pos_local=(0.0, 1.38, 0.16),
        door_size=(0.84, 0.27),
        eye_pos_local=(0.76, 0.21, 0.22),
        eye_size=(0.38, 0.19),
        backing_color="#18181b",
        emissive_intensity=0.20,
    )
    return [_make_portal_spec(host_id, tid, dx, base_y, dz, dyaw, half_w=0.48, to_transit_room=True)]


def build_level_waypoint_system(b: _SceneBuilder, host_id: str) -> list[dict[str, Any]]:
    """
    Dispatch to the World Transit Room (`v2_lab`, 9 portals) or the single
    discreet, deeply integrated return Transit Portal (all 9 scenic worlds).
    """
    builders = {
        "v2_lab": build_robotics_lab_transit_annex,
        "solitude": build_solitude_single_stone_arch,
        "graveyard": build_graveyard_single_sunken_crypt,
        "yggdrasil": build_yggdrasil_single_bifrost_root_arch,
        "mars_jezero": build_mars_single_rover_airlock,
        "observatory": build_observatory_single_coastal_arch,
        "miranda": build_miranda_single_aft_airlock,
        "sci-fi-room": build_scifi_single_porch_halo,
        "canyon_sunset": build_canyon_single_sandstone_arch,
        "ruined_city": build_ruined_city_single_metro_breach,
    }
    return builders[host_id](b)
