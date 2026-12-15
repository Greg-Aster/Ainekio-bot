#!/usr/bin/env python3
"""
Bespoke World-Specific Portal & Waypoint Builders for all 10 simulator.ainek.io levels.

Every world gets its own distinct spatial layout AND custom 3D portal architecture:
  1. `v2_lab`        — Enclosed high-tech Robotics Lab Auxiliary Room ("World Transit Annex")
                       behind the South Wall with gantry trusses & brushed-titanium test bays.
  2. `solitude`      — Open-air meadow horseshoe circle of 9 freestanding curved Stonehenge
                       stone arches on the grass (zero walls, zero concrete slab) + firefly motes.
  3. `graveyard`     — Moonlit Necropolis with a central walk-in vaulted Gothic Stone Crypt
                       (returning to Robotics Lab) flanked by 8 sunken Open Graves with askew
                       coffin lids, rising spectral tomb mist, and carved granite headstones.
  4. `yggdrasil`     — Organic mossy basalt sea-island ringed by 9 living braided World-Tree
                       root archways sprouting glowing sap veins, emerald foliage & lanterns.
  5. `mars_jezero`   — Circular NASA JPL Planetary Lander Pad with 9 cylindrical pressurized
                       rover airlock tubes wrapped in golden Kapton foil under open Martian sky.
  6. `observatory`   — Circular Coastal Limestone & Burnished-Brass Celestial Sundial Rotunda
                       with 9 semicircular Romanesque arches, brass meridian lines & armillary rings.
  7. `miranda`       — Octagonal Derelict Escape-Pod Launch Carousel with 9 wedged-open blast
                       hatches, cracked asteroid portholes, and creeping cosmic-horror tendrils.
  8. `sci-fi-room`   — Wall-less constellation of floating pearl-ivory & liquid-gold lily-pad
                       causeways leading to 9 freestanding levitating golden Stargate Halo Rings.
  9. `canyon_sunset` — Sculpted red-rock canyon amphitheater ringed by natural wind-carved
                       sandstone rock arches, desert timber mine-shaft adits, hoodoos & saguaros.
  10. `ruined_city`  — Bomb-cratered disaster roundabout ringed by half-buried broken concrete
                       storm-drain culvert pipes, sheared rebar rubble breaches & barrel fires.
"""

from __future__ import annotations

import math
from typing import Any

from build_yggdrasil_level import _SceneBuilder

ALL_SIMULATOR_LEVEL_ORDER: tuple[str, ...] = (
    "v2_lab",
    "mars_jezero",
    "observatory",
    "yggdrasil",
    "miranda",
    "solitude",
    "sci-fi-room",
    "canyon_sunset",
    "ruined_city",
    "graveyard",
)

PORTAL_DEST_META: dict[str, dict[str, str]] = {
    "v2_lab": {
        "label": "Robotics Lab",
        "subtitle": "Home Hub · Obstacle Course",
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


def ordered_targets_for_host(host_id: str) -> list[str]:
    """
    Returns the 9 destination level IDs for `host_id`.
    Index 4 (dead-center on the main south axis facing spawn) is ALWAYS `v2_lab`
    (Robotics Lab Home Hub) on every non-lab level!
    """
    if host_id == "v2_lab":
        return [
            "mars_jezero",
            "observatory",
            "yggdrasil",
            "solitude",
            "sci-fi-room",
            "miranda",
            "canyon_sunset",
            "ruined_city",
            "graveyard",
        ]
    others = [lid for lid in ALL_SIMULATOR_LEVEL_ORDER if lid not in (host_id, "v2_lab")]
    return others[:4] + ["v2_lab"] + others[4:]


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
) -> dict[str, Any]:
    meta = PORTAL_DEST_META[target_id]
    trig = _lw(x, base_y, z, yaw, 0.0, 0.72, lz_offset)
    return {
        "id": f"portal_{host_id}_to_{target_id}",
        "targetLevelId": target_id,
        "label": meta["label"],
        "subtitle": meta["subtitle"],
        "accentHex": meta["accent"],
        "posThree": [round(v, 4) for v in trig],
        "yawRad": round(float(yaw), 5),
        "triggerHalfSizeThree": [half_w, 1.35, half_d],
    }


def _horseshoe_slots(
    cx: float,
    cz_center: float,
    radius: float,
    max_deg: float = 108.0,
) -> list[tuple[float, float, float]]:
    """
    9 evenly-spaced slots around a graceful open-north horseshoe arc.
    Slot 4 sits at due South `(cx, cz_center - radius)` facing straight North (`yaw = 0`).
    """
    slots: list[tuple[float, float, float]] = []
    for i in range(9):
        alpha = math.radians(-max_deg + i * (2.0 * max_deg / 8.0))
        px = cx + radius * math.sin(alpha)
        pz = cz_center - radius * math.cos(alpha)
        yaw = -alpha
        slots.append((px, pz, yaw))
    return slots


def _add_sign_pair(
    b: _SceneBuilder,
    host_id: str,
    target_id: str,
    x: float,
    base_y: float,
    z: float,
    yaw: float,
    *,
    door_pos_local: tuple[float, float, float] = (0.0, 1.24, 0.16),
    door_size: tuple[float, float] = (1.28, 0.42),
    eye_pos_local: tuple[float, float, float] = (0.82, 0.24, 0.22),
    eye_size: tuple[float, float] = (0.46, 0.25),
    backing_color: str = "#27303a",
    stake_post: bool = False,
) -> None:
    """Attach the overhead destination sign + robot chin-camera eye-level plaque."""
    dx, dy, dz = door_pos_local
    b.add_box(
        f"portal_door_sign_{host_id}__{target_id}",
        _lw(x, base_y, z, yaw, dx, dy, dz),
        [door_size[0], door_size[1], 0.010],
        rot=[0.0, yaw, 0.0],
        color="#ffffff",
        emissive="#ffffff",
        emissive_intensity=0.45,
        roughness=0.42,
        solid=False,
    )
    ex, ey, ez = eye_pos_local
    if stake_post:
        b.add_cylinder(
            f"portal_eye_stake_{host_id}_{target_id}",
            _lw(x, base_y, z, yaw, ex, ey * 0.55, ez - 0.03),
            0.028,
            0.036,
            ey + 0.08,
            segments=7,
            color=backing_color,
            roughness=0.88,
            solid=False,
        )
    b.add_box(
        f"portal_eye_backing_{host_id}_{target_id}",
        _lw(x, base_y, z, yaw, ex, ey, ez - 0.016),
        [eye_size[0] + 0.04, eye_size[1] + 0.04, 0.026],
        rot=[0.0, yaw, 0.0],
        color=backing_color,
        roughness=0.78,
        solid=False,
    )
    b.add_box(
        f"portal_eye_sign_{host_id}__{target_id}",
        _lw(x, base_y, z, yaw, ex, ey, ez),
        [eye_size[0], eye_size[1], 0.008],
        rot=[0.0, yaw, 0.0],
        color="#ffffff",
        emissive="#ffffff",
        emissive_intensity=0.46,
        roughness=0.42,
        solid=False,
    )


def _add_hub_header_plaque(
    b: _SceneBuilder,
    host_id: str,
    x: float,
    y: float,
    z: float,
    yaw: float = 0.0,
    *,
    width: float = 2.45,
    height: float = 0.62,
    backing_color: str = "#1e293b",
) -> None:
    b.add_box(
        f"portal_hub_backing_{host_id}",
        _lw(x, 0.0, z, yaw, 0.0, y, 0.0),
        [width + 0.12, height + 0.10, 0.14],
        rot=[0.0, yaw, 0.0],
        color=backing_color,
        roughness=0.78,
        flat_shading=True,
        solid=False,
    )
    b.add_box(
        f"portal_hub_sign_{host_id}",
        _lw(x, 0.0, z, yaw, 0.0, y, 0.082),
        [width, height, 0.010],
        rot=[0.0, yaw, 0.0],
        color="#ffffff",
        emissive="#ffffff",
        emissive_intensity=0.46,
        roughness=0.38,
        solid=False,
    )
    b.add_box(
        f"portal_hub_sign_{host_id}_back",
        _lw(x, 0.0, z, yaw, 0.0, y, -0.082),
        [width, height, 0.010],
        rot=[0.0, yaw + math.pi, 0.0],
        color="#ffffff",
        emissive="#ffffff",
        emissive_intensity=0.40,
        roughness=0.38,
        solid=False,
    )


# =============================================================================
# 1. ROBOTICS LAB (`v2_lab`) — Enclosed High-Tech Laboratory World Transit Annex
# =============================================================================
def build_robotics_lab_transit_annex(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "v2_lab"
    cx, base_y = 0.0, 0.0
    z_entrance, z_back, half_w = -4.40, -12.40, 6.50
    wall_h = 3.60
    z_mid = 0.5 * (z_entrance + z_back)
    depth = (z_entrance - z_back) + 0.90

    # Entrance archway on the South Wall (`z = -4.40`)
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
            emissive_intensity=1.0,
            solid=False,
        )
        b.add_box(
            f"portal_hub_sign_{host_id}_{1 if side == 'l' else 2}",
            [sx, 0.28, z_entrance + 0.195],
            [0.62, 0.22, 0.008],
            color="#ffffff",
            emissive="#ffffff",
            emissive_intensity=0.46,
            solid=False,
        )
    _add_hub_header_plaque(b, host_id, cx, 1.30, z_entrance, width=2.84, height=0.68, backing_color="#1e293b")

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

    targets = ordered_targets_for_host(host_id)
    side_zs = (-6.16, -8.64, -11.12)
    placements = [
        (targets[0], -half_w + 0.48, side_zs[0], math.pi * 0.5),
        (targets[1], -half_w + 0.48, side_zs[1], math.pi * 0.5),
        (targets[2], -half_w + 0.48, side_zs[2], math.pi * 0.5),
        (targets[3], -3.05, z_back, 0.0),
        (targets[4], 0.0, z_back, 0.0),
        (targets[5], 3.05, z_back, 0.0),
        (targets[6], half_w - 0.48, side_zs[2], -math.pi * 0.5),
        (targets[7], half_w - 0.48, side_zs[1], -math.pi * 0.5),
        (targets[8], half_w - 0.48, side_zs[0], -math.pi * 0.5),
    ]
    portals: list[dict[str, Any]] = []
    for tid, dx, dz, dyaw in placements:
        accent = PORTAL_DEST_META[tid]["accent"]
        for side, sx in (("l", -0.69), ("r", 0.69)):
            b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.73, 0.0), [0.22, 1.46, 0.28], rot=[0.0, dyaw, 0.0], color="#273549", metalness=0.58, roughness=0.36, solid=True)
            b.add_box(f"portal_jamb_glow_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx * 0.83, 0.46, 0.04), [0.024, 0.88, 0.045], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=1.05, solid=False)
        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.73, -0.32), [1.60, 1.46, 0.14], rot=[0.0, dyaw, 0.0], color="#070d19", solid=True)
        b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.46, -0.04), [1.14, 0.90, 0.026], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.95, opacity=0.34, solid=False)
        b.add_box(f"portal_lintel_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 1.19, 0.0), [1.70, 0.54, 0.32], rot=[0.0, dyaw, 0.0], color="#1e293b", metalness=0.6, roughness=0.34, solid=False)
        b.add_box(f"portal_threshold_arrow_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.004, 0.28), [0.12, 0.004, 0.34], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.95, solid=False)
        _add_sign_pair(b, host_id, tid, dx, 0.0, dz, dyaw, door_pos_local=(0.0, 1.19, 0.172), door_size=(1.42, 0.46), eye_pos_local=(0.69, 0.25, 0.176), backing_color="#1e293b")
        portals.append(_make_portal_spec(host_id, tid, dx, 0.0, dz, dyaw))

    b.add_light("light_portal_hub_v2_lab_c", [cx, 2.8, z_mid], "#e0f2fe", 2.6, 14.0)
    b.add_light("light_portal_hub_v2_lab_s", [cx, 2.4, z_entrance + 0.8], "#bae6fd", 2.2, 10.0)
    return portals


# =============================================================================
# 2. SOLITUDE (`solitude`) — Open-Air Meadow Circle of Curved Stonehenge Arches
# =============================================================================
def build_solitude_stone_arch_circle(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "solitude"
    cx, cz_center, radius = 0.0, -8.15, 5.15

    # Entrance: Twin weathered standing-stone menhirs with a curved mossy stone arch over the grass trail (NO walls!)
    z_gate = -3.45
    for side, sx, lean in (("l", -1.36, 0.04), ("r", 1.36, -0.04)):
        b.add_box(f"portal_sol_gate_menhir_{side}", [sx, 0.78, z_gate], [0.42, 1.62, 0.38], rot=[0.0, 0.08 if side == "l" else -0.08, lean], color="#636d78", roughness=0.92, flat_shading=True, solid=True)
        b.add_poly(f"portal_sol_gate_moss_{side}", "sphere", [sx * 0.92, 0.06, z_gate + 0.14], [0.24, 8, 6], scale=[1.3, 0.42, 1.1], color="#3f6b3e", roughness=0.95)
    # Curved 5-stone arch spanning the entrance menhirs
    for vi, ang in enumerate((-0.55, -0.28, 0.0, 0.28, 0.55)):
        b.add_box(
            f"portal_sol_gate_voussoir_{vi}",
            [math.sin(ang) * 1.95, 1.36 + math.cos(ang) * 0.48, z_gate],
            [0.64, 0.28, 0.42],
            rot=[0.0, 0.0, -ang * 0.85],
            color="#6d7782" if vi % 2 == 0 else "#5d6772",
            roughness=0.92,
            flat_shading=True,
            solid=False,
        )
    _add_hub_header_plaque(b, host_id, cx, 1.36, z_gate, width=2.25, height=0.56, backing_color="#535d68")

    # Peaceful central mossy sundial hearth stone & lone warm lantern-mote in the open meadow
    b.add_poly("portal_sol_hearth_ring", "torus", [cx, 0.012, cz_center], [0.92, 0.032, 6, 24], rot=[math.pi / 2.0, 0.0, 0.0], color="#fcd34d", emissive="#f59e0b", emissive_intensity=0.45)
    b.add_poly("surreal_float_sol_center_mote", "octahedron", [cx, 0.62, cz_center], [0.075, 1], color="#fef3c7", emissive="#fbbf24", emissive_intensity=1.1)

    targets = ordered_targets_for_host(host_id)
    slots = _horseshoe_slots(cx, cz_center, radius, max_deg=106.0)
    portals: list[dict[str, Any]] = []

    for idx, ((dx, dz, dyaw), tid) in enumerate(zip(slots, targets)):
        accent = PORTAL_DEST_META[tid]["accent"]
        # Weathered flagstone stepping pads leading across the grass to each stone arch
        for step_t in (0.45, 0.72):
            fx = cx + (dx - cx) * step_t
            fz = cz_center + (dz - cz_center) * step_t
            b.add_box(f"portal_sol_step_{idx}_{int(step_t*100)}", [fx, 0.004, fz], [0.54, 0.014, 0.42], rot=[0.0, dyaw + 0.06 * ((idx % 3) - 1), 0.0], color="#68727d", roughness=0.92, flat_shading=True, solid=False)

        # Twin tapered ancient standing-stone arch pillars + mossy cushions
        for side, sx, lean_z in (("l", -0.68, -0.05), ("r", 0.68, 0.05)):
            b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.56, 0.0), [0.30, 1.12, 0.34], rot=[0.0, dyaw, lean_z], color="#656f7a" if side == "l" else "#5c6670", roughness=0.92, flat_shading=True, solid=True)
            b.add_poly(f"portal_sol_moss_{tid}_{side}", "sphere", _lw(dx, 0.0, dz, dyaw, sx * 0.95, 0.05, 0.14), [0.19, 7, 6], scale=[1.2, 0.4, 1.0], color="#3f6a3c", roughness=0.95)
            # Glowing ancient carved rune fissure down the inner stone face
            b.add_box(f"portal_sol_rune_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx * 0.77, 0.54, 0.08), [0.025, 0.62, 0.04], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.95, solid=False)

        # Semicircular 7-voussoir curved stone arch ring crowning the twin monoliths!
        arch_r = 0.68
        for vi in range(7):
            vang = -math.pi * 0.44 + vi * (math.pi * 0.88 / 6.0)
            vx_l = math.sin(vang) * arch_r
            vy_l = 1.06 + math.cos(vang) * (arch_r * 0.82)
            is_keystone = vi == 3
            b.add_box(
                f"portal_sol_arch_stone_{tid}_{vi}",
                _lw(dx, 0.0, dz, dyaw, vx_l, vy_l, 0.0),
                [0.34 if is_keystone else 0.28, 0.34 if is_keystone else 0.24, 0.38 if is_keystone else 0.34],
                rot=[0.0, dyaw, -vang],
                color="#737d88" if is_keystone else ("#616b76" if vi % 2 == 0 else "#58626d"),
                roughness=0.92,
                flat_shading=True,
                solid=False,
            )

        # Recessed standing menhir backstop behind the arch + shimmering twilight veil + hovering firefly mote
        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.68, -0.36), [1.36, 1.36, 0.18], rot=[0.0, dyaw, 0.0], color="#1c2529", roughness=0.95, flat_shading=True, solid=True)
        b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.56, -0.04), [1.08, 1.08, 0.024], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.88, opacity=0.28, solid=False)
        b.add_poly(f"surreal_float_sol_arch_{tid}", "octahedron", _lw(dx, 0.0, dz, dyaw, 0.0, 1.18, 0.08), [0.055, 0], color="#fef9c3", emissive=accent, emissive_intensity=1.15)

        # Chiseled stone tablet on the arch crown + low mossy boulder marker nestled in the grass
        _add_sign_pair(
            b,
            host_id,
            tid,
            dx,
            0.0,
            dz,
            dyaw,
            door_pos_local=(0.0, 1.56, 0.20),
            door_size=(1.18, 0.38),
            eye_pos_local=(0.88, 0.23, 0.24),
            eye_size=(0.44, 0.24),
            backing_color="#545e68",
        )
        portals.append(_make_portal_spec(host_id, tid, dx, 0.0, dz, dyaw))

    b.add_light("light_portal_hub_solitude_c", [cx, 2.6, cz_center], "#fde68a", 2.4, 14.0)
    return portals


# =============================================================================
# 3. GRAVEYARD (`graveyard`) — Gothic Walk-In Crypt & 8 Sunken Open Graves!
# =============================================================================
def build_graveyard_crypt_and_open_graves(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "graveyard"
    cx, cz_center = -1.25, -8.35

    # Entrance: Rusted Wrought-Iron Cemetery Archway & Stone Skull/Lantern Pillars (open wrought-iron cemetery!)
    z_gate = -3.65
    for side, sx in (("l", -1.42), ("r", 1.42)):
        b.add_box(f"portal_grave_gate_pier_{side}", [cx + sx, 0.88, z_gate], [0.42, 1.76, 0.42], color="#334155", roughness=0.88, flat_shading=True, solid=True)
        b.add_poly(f"portal_grave_gate_spire_{side}", "cone", [cx + sx, 1.96, z_gate], [0.28, 0.40, 4], rot=[0.0, math.pi / 4.0, 0.0], color="#475569", roughness=0.85)
        # Low spiked wrought-iron cemetery fence rail (0.58m tall — open moonlit horizon!)
        wing_x = cx + sx + (-1.35 if side == "l" else 1.35)
        b.add_box(f"portal_grave_iron_rail_{side}", [wing_x, 0.48, z_gate], [2.25, 0.05, 0.05], color="#18181b", metalness=0.78, roughness=0.38, solid=True)
        for p_i in range(6):
            px = wing_x - 1.0 + p_i * 0.40
            b.add_cylinder(f"portal_grave_picket_{side}_{p_i}", [px, 0.32, z_gate], 0.014, 0.018, 0.64, segments=6, color="#18181b", metalness=0.78, solid=False)
    _add_hub_header_plaque(b, host_id, cx, 1.42, z_gate, width=2.45, height=0.58, backing_color="#1f2937")

    targets = ordered_targets_for_host(host_id)
    slots = _horseshoe_slots(cx, cz_center, 5.05, max_deg=105.0)
    portals: list[dict[str, Any]] = []

    for idx, ((dx, dz, dyaw), tid) in enumerate(zip(slots, targets)):
        accent = PORTAL_DEST_META[tid]["accent"]
        is_central_crypt = idx == 4  # Central portal (`v2_lab` Home Hub!) is a grand Walk-In Gothic Crypt!

        if is_central_crypt:
            # --- GRAND WALK-IN GOTHIC STONE CRYPT MAUSOLEUM (Robotics Lab Return Portal!) ---
            for side, sx in (("l", -0.82), ("r", 0.82)):
                b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.92, 0.0), [0.44, 1.84, 1.15], rot=[0.0, dyaw, 0.0], color="#374151", roughness=0.88, flat_shading=True, solid=True)
                b.add_poly(f"portal_crypt_pinnacle_{side}", "cone", _lw(dx, 0.0, dz, dyaw, sx, 2.06, 0.42), [0.22, 0.44, 4], rot=[0.0, dyaw + math.pi / 4.0, 0.0], color="#4b5563", roughness=0.85)
                # Swung-open wrought-iron crypt doors flanking the threshold
                gate_yaw = dyaw + (0.55 if side == "l" else -0.55)
                b.add_box(f"portal_crypt_iron_door_{side}", _lw(dx, 0.0, dz, dyaw, sx * 0.76, 0.52, 0.64), [0.46, 1.02, 0.04], rot=[0.0, gate_yaw, 0.0], color="#18181b", metalness=0.8, roughness=0.35, solid=False)

            # Steep Gothic Pitched Stone Gable Roof & Cross Finial over the Crypt
            b.add_poly("portal_crypt_gable_roof", "cone", _lw(dx, 0.0, dz, dyaw, 0.0, 2.18, -0.05), [1.55, 0.82, 4], rot=[0.0, dyaw + math.pi / 4.0, 0.0], color="#27303d", roughness=0.88)
            b.add_box("portal_crypt_cross_v", _lw(dx, 0.0, dz, dyaw, 0.0, 2.72, 0.35), [0.09, 0.42, 0.09], rot=[0.0, dyaw, 0.0], color="#64748b", solid=False)
            b.add_box("portal_crypt_cross_h", _lw(dx, 0.0, dz, dyaw, 0.0, 2.78, 0.35), [0.28, 0.08, 0.09], rot=[0.0, dyaw, 0.0], color="#64748b", solid=False)

            b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.92, -0.52), [2.05, 1.84, 0.20], rot=[0.0, dyaw, 0.0], color="#090d14", solid=True)
            b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.56, 0.02), [1.16, 1.10, 0.04], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=1.05, opacity=0.38, solid=False)
            _add_sign_pair(b, host_id, tid, dx, 0.0, dz, dyaw, door_pos_local=(0.0, 1.52, 0.59), door_size=(1.44, 0.46), eye_pos_local=(0.84, 0.26, 0.62), backing_color="#1f2937")
            portals.append(_make_portal_spec(host_id, tid, dx, 0.0, dz, dyaw, lz_offset=0.04))
        else:
            # --- SUNKEN OPEN GRAVE / SUBTERRANEAN TOMB PORTAL (8 Sibling Worlds!) ---
            # Low mossy granite grave-curb walls & mounds flanking the open grave pit (`1.14 m` clear width)
            for side, sx in (("l", -0.68), ("r", 0.68)):
                b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.19, 0.10), [0.22, 0.38, 1.38], rot=[0.0, dyaw, 0.0], color="#3f4954", roughness=0.92, flat_shading=True, solid=True)
                # Freshly dug dark grave-dirt mound piled outside the grave curb
                b.add_poly(f"portal_grave_dirt_{tid}_{side}", "sphere", _lw(dx, 0.0, dz, dyaw, sx * 1.32, 0.05, 0.15), [0.24, 8, 6], scale=[0.85, 0.42, 2.2], rot=[0.0, dyaw, 0.0], color="#231c18", roughness=0.98)

            # Heavy stone coffin/sarcophagus lid slid askew beside the open grave!
            lid_side = -1.0 if idx % 2 == 0 else 1.0
            b.add_box(
                f"portal_grave_coffin_lid_{tid}",
                _lw(dx, 0.0, dz, dyaw, lid_side * 0.86, 0.24, 0.08),
                [0.44, 0.09, 1.24],
                rot=[0.08, dyaw + lid_side * 0.26, lid_side * 0.34],
                color="#4b5563",
                roughness=0.90,
                flat_shading=True,
                solid=False,
            )

            # Dark open grave abyss pit + descending subterranean crypt steps + rising spectral grave-mist curtain!
            b.add_box(f"portal_grave_pit_mouth_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.004, 0.12), [1.12, 0.008, 1.26], rot=[0.0, dyaw, 0.0], color="#05070b", roughness=0.98, solid=False)
            for st_i in range(3):
                b.add_box(f"portal_grave_step_{tid}_{st_i}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.012 - st_i * 0.003, 0.62 - st_i * 0.22), [1.06, 0.008, 0.18], rot=[0.0, dyaw, 0.0], color="#1f2937", roughness=0.9, solid=False)
            # Rising spectral tomb mist floating right over the open grave!
            b.add_box(
                f"portal_shimmer_{host_id}_{tid}",
                _lw(dx, 0.0, dz, dyaw, 0.0, 0.26, 0.08),
                [1.08, 0.50, 0.86],
                rot=[0.0, dyaw, 0.0],
                color=accent,
                emissive=accent,
                emissive_intensity=0.88,
                opacity=0.26,
                solid=False,
            )

            # Towering Gothic Carved Granite Headstone standing at the head of the open grave (`lz = -0.58`)!
            b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.64, -0.56), [1.26, 1.28, 0.22], rot=[0.0, dyaw, 0.02 * ((idx % 3) - 1)], color="#374151", roughness=0.88, flat_shading=True, solid=True)
            if idx % 2 == 0:
                b.add_cylinder(f"portal_grave_archcrown_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 1.28, -0.56), 0.58, 0.58, 0.22, segments=12, rot=[math.pi / 2.0, dyaw, 0.0], color="#374151", roughness=0.88, solid=False)
            else:
                b.add_poly(f"portal_grave_obelisk_{tid}", "cone", _lw(dx, 0.0, dz, dyaw, 0.0, 1.48, -0.56), [0.54, 0.42, 4], rot=[0.0, dyaw + math.pi / 4.0, 0.0], color="#4b5563", roughness=0.86)

            # Engraved Epitaph Destination Plaque on the Headstone + Low Footstone Marker at the lip of the open grave!
            _add_sign_pair(
                b,
                host_id,
                tid,
                dx,
                0.0,
                dz,
                dyaw,
                door_pos_local=(0.0, 0.86, -0.435),
                door_size=(1.12, 0.52),
                eye_pos_local=(0.68, 0.25, 0.82),
                eye_size=(0.44, 0.24),
                backing_color="#2f3842",
            )
            portals.append(_make_portal_spec(host_id, tid, dx, 0.0, dz, dyaw, lz_offset=0.12, half_d=0.48))

    b.add_light("light_portal_hub_graveyard_c", [cx, 2.8, cz_center], "#5eead4", 2.3, 15.0)
    return portals


# =============================================================================
# 4. YGGDRASIL (`yggdrasil`) — Living Braided World-Tree Root Arches on Sea-Isle
# =============================================================================
def build_yggdrasil_root_arch_island(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "yggdrasil"
    cx, cz_center, radius = 0.0, -8.30, 5.10

    # Organic round mossy basalt & turf island rising out of the mythic ocean (NO rectangular slab!)
    b.add_cylinder("portal_ygg_moss_island", [cx, -0.22, cz_center + 0.3], 6.85, 7.65, 0.44, segments=28, color="#24472c", emissive="#0d2112", emissive_intensity=0.14, roughness=0.94, flat_shading=True, solid=True)
    b.add_cylinder("portal_ygg_island_cliff", [cx, -0.68, cz_center + 0.3], 7.45, 8.85, 0.72, segments=22, color="#3b4654", roughness=0.92, flat_shading=True, solid=False)

    # Living Braided Root Entrance Arch spanning the south end of the Bifrost (`z = -3.70`)
    z_gate = -3.70
    for side, sx in (("l", -1.45), ("r", 1.45)):
        b.add_cylinder(f"portal_ygg_gate_trunk_{side}", [sx, 0.65, z_gate], 0.22, 0.34, 1.30, segments=8, color="#523728", roughness=0.92, solid=True)
        b.add_segment(f"portal_ygg_gate_bough_{side}", [sx, 1.22, z_gate], [0.0, 1.98, z_gate], 0.22, 0.14, segments=8, color="#5c3d2e", solid=False)
        b.add_poly(f"portal_ygg_gate_leaf_{side}", "dodecahedron", [sx * 0.72, 1.85, z_gate], [0.44, 0], color="#22c55e", emissive="#14532d", emissive_intensity=0.28)
    _add_hub_header_plaque(b, host_id, cx, 1.38, z_gate, width=2.35, height=0.56, backing_color="#2a3a33")

    # Central glowing Wellspring of Realms pool in the middle of the root island
    b.add_poly("portal_ygg_well_rim", "torus", [cx, 0.03, cz_center], [0.95, 0.075, 7, 22], rot=[math.pi / 2.0, 0.0, 0.0], color="#4a5568", roughness=0.9)
    b.add_cylinder("portal_ygg_well_glow", [cx, 0.015, cz_center], 0.88, 0.88, 0.02, segments=20, color="#34d399", emissive="#10b981", emissive_intensity=0.95, opacity=0.72, solid=False)

    targets = ordered_targets_for_host(host_id)
    slots = _horseshoe_slots(cx, cz_center, radius, max_deg=106.0)
    portals: list[dict[str, Any]] = []

    for ((dx, dz, dyaw), tid) in zip(slots, targets):
        accent = PORTAL_DEST_META[tid]["accent"]
        # Gnarled organic wooden root trunks + curving intertwined upper root boughs!
        for side, sx in (("l", -0.70), ("r", 0.70)):
            b.add_cylinder(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.56, 0.0), 0.17, 0.25, 1.12, segments=7, color="#55392a", roughness=0.92, solid=True)
            p1 = _lw(dx, 0.0, dz, dyaw, sx, 1.05, 0.0)
            p2 = _lw(dx, 0.0, dz, dyaw, sx * 0.48, 1.54, 0.05)
            p3 = _lw(dx, 0.0, dz, dyaw, 0.0, 1.78, 0.02)
            b.add_segment(f"portal_ygg_root_mid_{tid}_{side}", p1, p2, 0.17, 0.12, segments=7, color="#5f4130", solid=False)
            b.add_segment(f"portal_ygg_root_top_{tid}_{side}", p2, p3, 0.12, 0.08, segments=6, color="#6b4936", solid=False)
            # Glowing bioluminescent sap vein winding up the root
            b.add_box(f"portal_ygg_sap_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx * 0.84, 0.55, 0.10), [0.026, 0.72, 0.03], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=1.0, solid=False)

        # Lush faceted emerald/gold foliage canopy & hanging Norse lantern crowning each root arch
        b.add_poly(f"portal_ygg_canopy_{tid}", "dodecahedron", _lw(dx, 0.0, dz, dyaw, 0.0, 1.88, 0.0), [0.42, 0], scale=[1.45, 0.72, 0.95], color="#16a34a", emissive="#14532d", emissive_intensity=0.25)
        b.add_poly(f"surreal_float_ygg_lantern_{tid}", "octahedron", _lw(dx, 0.0, dz, dyaw, 0.0, 1.04, 0.08), [0.065, 0], color="#fde68a", emissive=accent, emissive_intensity=1.15)

        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.65, -0.36), [1.35, 1.30, 0.18], rot=[0.0, dyaw, 0.0], color="#11221b", roughness=0.95, solid=True)
        b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.54, -0.03), [1.10, 1.04, 0.024], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.92, opacity=0.30, solid=False)

        _add_sign_pair(b, host_id, tid, dx, 0.0, dz, dyaw, door_pos_local=(0.0, 1.38, 0.18), door_size=(1.18, 0.38), eye_pos_local=(0.88, 0.24, 0.22), backing_color="#2a3d35")
        portals.append(_make_portal_spec(host_id, tid, dx, 0.0, dz, dyaw))

    b.add_light("light_portal_hub_yggdrasil_c", [cx, 2.8, cz_center], "#6ee7b7", 2.5, 15.0)
    return portals


# =============================================================================
# 5. MARS JEZERO (`mars_jezero`) — Circular NASA Lander Deck & Cylindrical Airlocks
# =============================================================================
def build_mars_lander_airlock_ring(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "mars_jezero"
    cx, base_y, cz_center, radius = 0.0, 0.10, -8.35, 5.15

    # Gentle titanium rover boarding ramp from Martian regolith `(0, -0.02, -2.10)` onto the `+0.10 m` Lander Deck
    b.add_ramp("portal_mars_boarding_ramp", 0.0, -0.02, -2.10, 0.0, base_y, -3.75, width=2.45, thickness=0.14, color="#3b424d")
    # Circular 16-sided NASA Titanium Touchdown Transit Deck sitting cleanly above Martian regolith (`y_top = +0.10 m`)
    b.add_cylinder("portal_mars_lander_deck", [cx, base_y - 0.14, cz_center + 0.2], 6.75, 7.15, 0.28, segments=16, color="#333942", metalness=0.65, roughness=0.42, flat_shading=True, solid=True)
    b.add_poly("portal_mars_deck_ring", "torus", [cx, base_y + 0.008, cz_center], [1.45, 0.024, 8, 28], rot=[math.pi / 2.0, 0.0, 0.0], color="#f59e0b", emissive="#d97706", emissive_intensity=0.85)
    # Central Deep-Space High-Gain Dish Antenna Beacon
    b.add_cylinder("portal_mars_dish_mast", [cx, base_y + 0.42, cz_center], 0.06, 0.09, 0.84, segments=8, color="#cbd5e1", metalness=0.75, roughness=0.3, solid=True)
    b.add_cylinder("portal_mars_dish_bowl", [cx, base_y + 0.92, cz_center], 0.52, 0.12, 0.22, segments=14, rot=[0.42, 0.0, 0.0], color="#f8fafc", metalness=0.55, roughness=0.28, solid=False)

    # Entrance Truss Arch with Golden Kapton Thermal Foil Shroud (`z = -3.85`)
    z_gate = -3.85
    for side, sx in (("l", -1.48), ("r", 1.48)):
        b.add_cylinder(f"portal_mars_truss_{side}", [sx, base_y + 0.84, z_gate], 0.12, 0.16, 1.68, segments=8, color="#e2e8f0", metalness=0.72, roughness=0.32, solid=True)
        b.add_box(f"portal_mars_kapton_wrap_{side}", [sx, base_y + 0.45, z_gate], [0.28, 0.55, 0.28], color="#eab308", emissive="#ca8a04", emissive_intensity=0.32, metalness=0.85, roughness=0.22, solid=False)
    _add_hub_header_plaque(b, host_id, cx, base_y + 1.36, z_gate, width=2.55, height=0.58, backing_color="#451a03")

    targets = ordered_targets_for_host(host_id)
    slots = _horseshoe_slots(cx, cz_center, radius, max_deg=105.0)
    portals: list[dict[str, Any]] = []

    for ((dx, dz, dyaw), tid) in zip(slots, targets):
        accent = PORTAL_DEST_META[tid]["accent"]
        # Pressurized Cylindrical Habitat Airlock Pod Barrel + Golden Kapton Collar!
        for side, sx in (("l", -0.68), ("r", 0.68)):
            b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, base_y, dz, dyaw, sx, 0.62, 0.0), [0.22, 1.24, 0.48], rot=[0.0, dyaw, 0.0], color="#cbd5e1", metalness=0.72, roughness=0.34, solid=True)
        # Outer cylindrical pressurized airlock shell & circular bulkhead hatch ring (`torus`)
        b.add_cylinder(f"portal_mars_pod_shell_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.72, -0.34), 0.84, 0.86, 0.88, segments=14, rot=[math.pi / 2.0, dyaw, 0.0], color="#e2e8f0", metalness=0.68, roughness=0.32, solid=False)
        b.add_cylinder(f"portal_mars_pod_kapton_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.72, -0.52), 0.87, 0.87, 0.34, segments=14, rot=[math.pi / 2.0, dyaw, 0.0], color="#f59e0b", emissive="#b45309", emissive_intensity=0.28, metalness=0.86, roughness=0.2, solid=False)
        b.add_poly(f"portal_mars_hatch_ring_{tid}", "torus", _lw(dx, base_y, dz, dyaw, 0.0, 0.68, 0.12), [0.76, 0.065, 8, 22], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.65, metalness=0.72, roughness=0.28)

        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.68, -0.44), [1.45, 1.36, 0.16], rot=[0.0, dyaw, 0.0], color="#170d08", solid=True)
        b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.56, 0.04), [1.10, 1.06, 0.026], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.95, opacity=0.34, solid=False)

        _add_sign_pair(b, host_id, tid, dx, base_y, dz, dyaw, door_pos_local=(0.0, 1.54, 0.14), door_size=(1.22, 0.38), eye_pos_local=(0.88, 0.25, 0.26), backing_color="#3b2316", stake_post=True)
        portals.append(_make_portal_spec(host_id, tid, dx, base_y, dz, dyaw))

    b.add_light("light_portal_hub_mars_c", [cx, base_y + 2.8, cz_center], "#fde68a", 2.5, 18.0)
    return portals


# =============================================================================
# 6. OBSERVATORY (`observatory`) — Circular Limestone & Brass Sundial Rotunda
# =============================================================================
def build_observatory_sundial_rotunda(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "observatory"
    cx, base_y, cz_center, radius = 1.60, 0.58, -8.35, 5.10

    # Gentle weathered coastal limestone stairway/ramp rising smoothly from behind spawn (0,0) onto the Rotunda
    b.add_ramp("portal_obs_approach_ramp", 0.20, -0.04, -0.75, 1.35, base_y, -4.15, width=2.40, thickness=0.24, color="#576373")
    # Circular carved coastal limestone rotunda terrace (`radius = 6.65 m`, zero boxy walls!)
    b.add_cylinder("portal_obs_rotunda_plaza", [cx, base_y - 0.42, cz_center + 0.2], 6.65, 7.15, 0.84, segments=28, color="#4e5968", roughness=0.82, flat_shading=True, solid=True)
    b.add_poly("portal_obs_brass_rim", "torus", [cx, base_y + 0.012, cz_center + 0.2], [6.52, 0.035, 8, 40], rot=[math.pi / 2.0, 0.0, 0.0], color="#eab308", emissive="#ca8a04", emissive_intensity=0.45, metalness=0.78, roughness=0.25)

    # Central Brass Sundial Gnomon & Giant Overhead Rotating Triple-Ring Armillary Sphere!
    b.add_cylinder("portal_obs_gnomon_base", [cx, base_y + 0.14, cz_center], 0.42, 0.52, 0.28, segments=12, color="#3f4a59", solid=True)
    b.add_poly("portal_obs_gnomon_needle", "cone", [cx, base_y + 0.62, cz_center], [0.10, 0.72, 6], rot=[0.28, 0.0, 0.0], color="#fde047", emissive="#ca8a04", emissive_intensity=0.5, metalness=0.82, roughness=0.2)
    for arm_i, (arad, arot) in enumerate(((1.35, [0.5, 0.2, 0.1]), (1.75, [1.1, -0.3, 0.4]), (2.15, [0.2, 0.8, 0.7]))):
        b.add_poly(f"surreal_spin_obs_armillary_{arm_i}", "torus", [cx, base_y + 3.10, cz_center], [arad, 0.04, 8, 32], rot=arot, color="#fde047", emissive="#eab308", emissive_intensity=0.88, metalness=0.78, roughness=0.22)

    # Classical Round-Column Entrance Archway at top of ramp (`z = -4.15`)
    z_gate = -4.15
    for side, sx in (("l", -1.38), ("r", 1.38)):
        b.add_cylinder(f"portal_obs_gate_col_{side}", [1.35 + sx, base_y + 0.85, z_gate], 0.18, 0.22, 1.70, segments=12, color="#647080", roughness=0.78, solid=True)
    _add_hub_header_plaque(b, host_id, 1.35, base_y + 1.38, z_gate, width=2.45, height=0.58, backing_color="#283444")

    targets = ordered_targets_for_host(host_id)
    slots = _horseshoe_slots(cx, cz_center, radius, max_deg=105.0)
    portals: list[dict[str, Any]] = []

    for ((dx, dz, dyaw), tid) in zip(slots, targets):
        accent = PORTAL_DEST_META[tid]["accent"]
        # Inlaid burnished-brass meridian ray running across the stone plaza from the sundial straight to each arch!
        mx = 0.5 * (cx + dx)
        mz = 0.5 * (cz_center + dz)
        b.add_box(f"portal_obs_meridian_{tid}", [mx, base_y + 0.004, mz], [0.045, 0.005, radius - 0.9], rot=[0.0, dyaw, 0.0], color="#eab308", emissive="#ca8a04", emissive_intensity=0.65, metalness=0.8, solid=False)

        # Classical Fluted Round Limestone Columns + Semicircular Brass-Inlaid Arch Ring!
        for side, sx in (("l", -0.68), ("r", 0.68)):
            b.add_cylinder(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, base_y, dz, dyaw, sx, 0.56, 0.0), 0.15, 0.18, 1.12, segments=12, color="#687586", roughness=0.76, solid=True)
            b.add_box(f"portal_obs_capital_{tid}_{side}", _lw(dx, base_y, dz, dyaw, sx, 1.14, 0.0), [0.38, 0.10, 0.38], rot=[0.0, dyaw, 0.0], color="#eab308", metalness=0.75, roughness=0.28, solid=False)

        for vi in range(7):
            vang = -math.pi * 0.45 + vi * (math.pi * 0.90 / 6.0)
            b.add_box(
                f"portal_obs_arch_{tid}_{vi}",
                _lw(dx, base_y, dz, dyaw, math.sin(vang) * 0.68, 1.14 + math.cos(vang) * 0.62, 0.0),
                [0.26, 0.22, 0.32],
                rot=[0.0, dyaw, -vang],
                color="#eab308" if vi == 3 else "#5b6777",
                metalness=0.72 if vi == 3 else 0.22,
                roughness=0.3 if vi == 3 else 0.78,
                solid=False,
            )

        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.66, -0.34), [1.34, 1.32, 0.16], rot=[0.0, dyaw, 0.0], color="#111824", solid=True)
        b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.56, -0.02), [1.08, 1.08, 0.024], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.92, opacity=0.32, solid=False)

        _add_sign_pair(b, host_id, tid, dx, base_y, dz, dyaw, door_pos_local=(0.0, 1.56, 0.18), door_size=(1.18, 0.38), eye_pos_local=(0.86, 0.25, 0.22), backing_color="#3b3016", stake_post=True)
        portals.append(_make_portal_spec(host_id, tid, dx, base_y, dz, dyaw))

    b.add_light("light_portal_hub_observatory_c", [cx, base_y + 2.9, cz_center], "#fef3c7", 2.6, 16.0)
    return portals


# =============================================================================
# 7. MIRANDA WRECK (`miranda`) — Octagonal Escape-Pod Launch Carousel & Blast Hatches
# =============================================================================
def build_miranda_escape_pod_carousel(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "miranda"
    cx, cz_center, radius = 0.0, -8.55, 5.10

    # Octagonal gunmetal starship Escape-Pod Carousel Deck (`y_top = 0.000 m`)
    b.add_cylinder("portal_mir_carousel_deck", [cx, -0.11, cz_center + 0.2], 6.75, 6.85, 0.22, segments=12, color="#212834", metalness=0.58, roughness=0.62, flat_shading=True, solid=True)
    # Central flickering crimson Holographic Evacuation Ship-Core & creeping cosmic-horror anomaly tendrils!
    b.add_cylinder("portal_mir_holo_plinth", [cx, 0.14, cz_center], 0.65, 0.78, 0.28, segments=10, color="#1e2633", metalness=0.6, solid=True)
    b.add_poly("holo_projection_mir_evac", "octahedron", [cx, 0.66, cz_center], [0.24, 0], color="#fda4af", emissive="#e11d48", emissive_intensity=1.1, opacity=0.72)
    for t_i, ang in enumerate((0.4, 2.1, 4.3)):
        b.add_segment(f"portal_mir_tendril_{t_i}", [cx + math.cos(ang) * 0.6, 0.22, cz_center + math.sin(ang) * 0.6], [cx + math.cos(ang) * 1.6, 0.03, cz_center + math.sin(ang) * 1.6], 0.055, 0.015, segments=6, color="#2e1065", emissive="#6b21a8", emissive_intensity=0.48, solid=False)

    # Radial overhead curved hull ribs converging above the escape-pod carousel (open top for Orbit view!)
    for rib_ang in (-1.8, -0.9, 0.0, 0.9, 1.8):
        rx = cx + math.sin(rib_ang) * 6.3
        rz = cz_center - math.cos(rib_ang) * 6.3
        b.add_segment(f"portal_mir_rib_{int(rib_ang*10)}", [rx, 2.25, rz], [cx, 2.85, cz_center], 0.12, 0.09, segments=6, color="#2b3544", metalness=0.6, solid=False)

    # Aft Bulkhead Blast-Frame Entrance (`z = -4.45`)
    z_gate = -4.45
    for side, sx in (("l", -1.42), ("r", 1.42)):
        b.add_box(f"portal_mir_gate_jaw_{side}", [sx, 0.95, z_gate], [0.42, 1.90, 0.36], color="#2c3545", metalness=0.65, roughness=0.45, solid=True)
        b.add_box(f"portal_mir_gate_beacon_{side}", [sx * 0.85, 0.85, z_gate + 0.19], [0.04, 0.95, 0.04], color="#f43f5e", emissive="#e11d48", emissive_intensity=1.1, solid=False)
    _add_hub_header_plaque(b, host_id, cx, 1.38, z_gate, width=2.50, height=0.58, backing_color="#1f0b14")

    targets = ordered_targets_for_host(host_id)
    slots = _horseshoe_slots(cx, cz_center, radius, max_deg=104.0)
    portals: list[dict[str, Any]] = []

    for ((dx, dz, dyaw), tid) in zip(slots, targets):
        accent = PORTAL_DEST_META[tid]["accent"]
        # Chamfered Starship Escape-Pod Docking Collar + Wedged-Open Blast Door Jaws!
        for side, sx, tilt in (("l", -0.68, -0.10), ("r", 0.68, 0.10)):
            b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.68, 0.0), [0.26, 1.36, 0.36], rot=[0.0, dyaw, tilt], color="#2c3545", metalness=0.68, roughness=0.42, solid=True)
            b.add_box(f"portal_mir_clamp_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx * 0.82, 0.56, 0.18), [0.04, 0.78, 0.05], rot=[0.0, dyaw, tilt], color=accent, emissive=accent, emissive_intensity=1.05, solid=False)

        b.add_poly(f"portal_mir_collar_{tid}", "torus", _lw(dx, 0.0, dz, dyaw, 0.0, 0.72, 0.08), [0.80, 0.075, 8, 8], rot=[0.0, dyaw, math.pi / 8.0], color="#475569", metalness=0.72, roughness=0.38)
        b.add_cylinder(f"portal_mir_capsule_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.72, -0.45), 0.74, 0.52, 0.85, segments=10, rot=[math.pi / 2.0, dyaw, 0.0], color="#151c28", metalness=0.62, solid=False)
        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.68, -0.42), [1.45, 1.36, 0.16], rot=[0.0, dyaw, 0.0], color="#07050c", solid=True)
        b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.56, 0.02), [1.10, 1.06, 0.026], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.98, opacity=0.36, solid=False)

        _add_sign_pair(b, host_id, tid, dx, 0.0, dz, dyaw, door_pos_local=(0.0, 1.54, 0.14), door_size=(1.20, 0.38), eye_pos_local=(0.86, 0.25, 0.24), backing_color="#1f0d16", stake_post=True)
        portals.append(_make_portal_spec(host_id, tid, dx, 0.0, dz, dyaw))

    b.add_light("light_portal_hub_miranda_c", [cx, 2.5, cz_center], "#fda4af", 2.6, 15.0)
    return portals


# =============================================================================
# 8. SCI-FI ROOM (`sci-fi-room`) — Floating Lily-Pad Bridges & Levitating Stargate Rings
# =============================================================================
def build_scifi_floating_stargate_rings(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "sci-fi-room"
    cx, cz_center, radius = 0.0, -7.95, 5.05

    # Central Floating Octagonal Pearl-Ivory Nexus Island (`y_top = 0.000 m`) — ZERO walls, floating over the astral sea!
    b.add_cylinder("portal_scifi_nexus_pad", [cx, -0.14, cz_center + 1.2], 3.75, 2.25, 0.28, segments=8, rot=[0.0, math.pi / 8.0, 0.0], color="#e2e8f0", emissive="#1e1b4b", emissive_intensity=0.14, metalness=0.26, roughness=0.35, flat_shading=True, solid=True)
    b.add_box("portal_scifi_entry_bridge", [cx, -0.10, -3.95], [2.40, 0.20, 2.20], color="#d8dee9", metalness=0.25, roughness=0.38, solid=True)
    b.add_poly("surreal_spin_scifi_nexus_ring", "torus", [cx, 0.012, cz_center], [1.35, 0.022, 6, 32], rot=[math.pi / 2.0, 0.0, 0.0], color="#fde68a", emissive="#f59e0b", emissive_intensity=0.95)
    b.add_poly("surreal_float_scifi_nexus_prism", "octahedron", [cx, 0.72, cz_center], [0.22, 0], color="#a5f3fc", emissive="#06b6d4", emissive_intensity=1.05)

    # Cantilevered Liquid-Gold Halo Entrance Arch (`z = -3.35`)
    z_gate = -3.35
    b.add_poly("portal_scifi_entry_halo", "torus", [cx, 1.15, z_gate], [1.45, 0.055, 8, 36], color="#fde68a", emissive="#f59e0b", emissive_intensity=0.92, metalness=0.72, roughness=0.2)
    for side, sx in (("l", -1.35), ("r", 1.35)):
        b.add_cylinder(f"portal_scifi_entry_ped_{side}", [sx, 0.42, z_gate], 0.14, 0.22, 0.84, segments=8, color="#e2e8f0", metalness=0.3, roughness=0.3, solid=True)
    _add_hub_header_plaque(b, host_id, cx, 1.48, z_gate, width=2.35, height=0.56, backing_color="#1e1b4b")

    targets = ordered_targets_for_host(host_id)
    slots = _horseshoe_slots(cx, cz_center, radius, max_deg=104.0)
    portals: list[dict[str, Any]] = []

    for ((dx, dz, dyaw), tid) in zip(slots, targets):
        accent = PORTAL_DEST_META[tid]["accent"]
        # Radiating Floating Pearl-Ivory Causeway + Individual Octagonal Portal Lily-Pad (`y_top = 0.000 m`)!
        mx, mz = 0.5 * (cx + dx), 0.5 * (cz_center + dz)
        b.add_box(f"portal_scifi_causeway_{tid}", [mx, -0.08, mz], [1.55, 0.16, radius - 1.2], rot=[0.0, dyaw, 0.0], color="#d8dee9", metalness=0.25, roughness=0.36, solid=True)
        b.add_cylinder(f"portal_scifi_lilypad_{tid}", [dx, -0.11, dz], 1.35, 0.68, 0.22, segments=8, color="#f1f5f9", emissive="#312e81", emissive_intensity=0.14, metalness=0.3, roughness=0.32, flat_shading=True, solid=True)

        # Freestanding Levitating Golden Stargate Halo Ring (`torus`) — ZERO boxy walls or lintels!
        for side, sx in (("l", -0.72), ("r", 0.72)):
            b.add_cylinder(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.28, 0.0), 0.10, 0.16, 0.56, segments=8, color="#fde68a", emissive="#f59e0b", emissive_intensity=0.45, metalness=0.72, roughness=0.22, solid=True)
        b.add_poly(f"portal_scifi_stargate_{tid}", "torus", _lw(dx, 0.0, dz, dyaw, 0.0, 0.84, 0.0), [0.80, 0.055, 8, 36], rot=[0.0, dyaw, 0.0], color="#fde68a", emissive=accent, emissive_intensity=0.95, metalness=0.75, roughness=0.18)
        b.add_poly(f"surreal_float_scifi_shard_{tid}", "octahedron", _lw(dx, 0.0, dz, dyaw, -0.88, 1.22, 0.10), [0.09, 0], color=accent, emissive=accent, emissive_intensity=1.05)

        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.70, -0.40), [1.32, 1.40, 0.14], rot=[0.0, dyaw, 0.0], color="#17133a", opacity=0.02, solid=True, visual=False)
        b.add_cylinder(f"portal_shimmer_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.84, -0.01), 0.74, 0.74, 0.024, segments=24, rot=[math.pi / 2.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.96, opacity=0.35, solid=False)

        _add_sign_pair(b, host_id, tid, dx, 0.0, dz, dyaw, door_pos_local=(0.0, 1.72, 0.08), door_size=(1.18, 0.38), eye_pos_local=(0.86, 0.25, 0.22), backing_color="#1e1b4b", stake_post=True)
        portals.append(_make_portal_spec(host_id, tid, dx, 0.0, dz, dyaw))

    b.add_light("light_portal_hub_scifi_c", [cx, 2.8, cz_center], "#f5d0fe", 2.6, 16.0)
    return portals


# =============================================================================
# 9. SUNSET MESA (`canyon_sunset`) — Natural Sandstone Rock Arches & Mine Adits
# =============================================================================
def build_canyon_rock_arches_and_mines(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "canyon_sunset"
    cx, cz_center, radius = 0.0, -9.15, 4.95

    # Rustic Charred Desert Timber Trailhead Gateway (`z = -3.65`) + Central Desert Campfire Cairn!
    z_gate = -3.65
    for side, sx in (("l", -1.42), ("r", 1.42)):
        b.add_cylinder(f"portal_cyn_gate_log_{side}", [sx, 0.86, z_gate], 0.15, 0.19, 1.72, segments=7, color="#4a2515", roughness=0.92, solid=True)
    b.add_cylinder("portal_cyn_gate_crosslog", [0.0, 1.66, z_gate], 0.14, 0.14, 3.35, segments=7, rot=[0.0, 0.0, math.pi / 2.0], color="#3d1e10", roughness=0.92, solid=False)
    _add_hub_header_plaque(b, host_id, cx, 1.36, z_gate, width=2.40, height=0.56, backing_color="#3b1b0e")

    # Central Sandstone Compass Cairn & Desert Lantern
    b.add_poly("portal_cyn_cairn_base", "dodecahedron", [cx, 0.16, cz_center], [0.42, 0], scale=[1.3, 0.55, 1.2], color="#b84b2c", roughness=0.92)
    b.add_poly("portal_cyn_cairn_flame", "octahedron", [cx, 0.52, cz_center], [0.09, 0], color="#fde047", emissive="#f97316", emissive_intensity=1.15)

    targets = ordered_targets_for_host(host_id)
    slots = _horseshoe_slots(cx, cz_center, radius, max_deg=105.0)
    portals: list[dict[str, Any]] = []

    for idx, ((dx, dz, dyaw), tid) in enumerate(zip(slots, targets)):
        accent = PORTAL_DEST_META[tid]["accent"]
        if idx % 2 == 0 and idx != 4:
            # --- NATURAL WIND-CARVED RED-ROCK SANDSTONE ARCH (Arches National Park style!) ---
            for side, sx in (("l", -0.72), ("r", 0.72)):
                b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.56, 0.0), [0.34, 1.12, 0.44], rot=[0.0, dyaw, 0.0], color="#b84b2c", roughness=0.92, flat_shading=True, solid=True)
                b.add_poly(f"portal_cyn_buttress_{tid}_{side}", "dodecahedron", _lw(dx, 0.0, dz, dyaw, sx * 1.15, 0.36, 0.05), [0.38, 0], scale=[0.9, 1.4, 1.0], color="#9c3d22", roughness=0.92)
            for vi, ang in enumerate((-0.78, -0.39, 0.0, 0.39, 0.78)):
                b.add_poly(
                    f"portal_cyn_rockspan_{tid}_{vi}",
                    "dodecahedron",
                    _lw(dx, 0.0, dz, dyaw, math.sin(ang) * 0.72, 1.08 + math.cos(ang) * 0.54, 0.0),
                    [0.32, 0],
                    scale=[1.15, 0.68, 0.95],
                    rot=[0.0, dyaw, -ang],
                    color="#d96f38" if vi == 2 else "#b84b2c",
                    roughness=0.90,
                )
        else:
            # --- OLD WEST DESERT TIMBER MINE-SHAFT ADIT (with pine cribbing, knee-braces & rock hood!) ---
            for side, sx in (("l", -0.68), ("r", 0.68)):
                b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx, 0.62, 0.0), [0.22, 1.24, 0.26], rot=[0.0, dyaw, 0.0], color="#4a2515", roughness=0.92, flat_shading=True, solid=True)
                b.add_segment(f"portal_cyn_brace_{tid}_{side}", _lw(dx, 0.0, dz, dyaw, sx * 0.85, 0.86, 0.0), _lw(dx, 0.0, dz, dyaw, sx * 0.48, 1.18, 0.0), 0.065, 0.065, segments=6, color="#5c2f1b", solid=False)
            b.add_box(f"portal_cyn_header_beam_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 1.26, 0.0), [1.74, 0.22, 0.32], rot=[0.0, dyaw, 0.0], color="#3d1e10", roughness=0.92, solid=False)
            b.add_poly(f"portal_cyn_mine_rock_{tid}", "dodecahedron", _lw(dx, 0.0, dz, dyaw, 0.0, 0.85, -0.38), [0.92, 0], scale=[1.05, 0.95, 0.55], rot=[0.0, dyaw, 0.0], color="#8f3920", roughness=0.94)

        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.64, -0.40), [1.38, 1.28, 0.18], rot=[0.0, dyaw, 0.0], color="#1c0b07", solid=True)
        b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, 0.0, dz, dyaw, 0.0, 0.56, -0.03), [1.10, 1.06, 0.026], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.92, opacity=0.30, solid=False)

        _add_sign_pair(b, host_id, tid, dx, 0.0, dz, dyaw, door_pos_local=(0.0, 1.54, 0.18), door_size=(1.18, 0.38), eye_pos_local=(0.88, 0.24, 0.24), backing_color="#4a2515", stake_post=True)
        portals.append(_make_portal_spec(host_id, tid, dx, 0.0, dz, dyaw))

    b.add_light("light_portal_hub_canyon_c", [cx, 2.8, cz_center], "#fed7aa", 2.5, 16.0)
    return portals


# =============================================================================
# 10. RUINED CITY (`ruined_city`) — Broken Concrete Culvert Pipes & Rebar Breaches
# =============================================================================
def build_ruined_city_breaches_and_culverts(b: _SceneBuilder) -> list[dict[str, Any]]:
    host_id = "ruined_city"
    cx, base_y, cz_center, radius = 0.0, 0.22, -10.15, 5.10

    # Irregular 14-sided buckled tarmac disaster evacuation roundabout behind South Subway Deck (`y_top = +0.22 m`)
    b.add_cylinder("portal_ruins_tarmac_hub", [cx, base_y - 0.20, cz_center + 0.35], 6.85, 7.25, 0.40, segments=14, color="#232730", roughness=0.90, flat_shading=True, solid=True)

    # Buckled Steel Overpass I-Beam Girder Gateway (`z = -5.90`)
    z_gate = -5.90
    for side, sx, lean in (("l", -1.45, 0.06), ("r", 1.45, -0.05)):
        b.add_box(f"portal_ruins_gate_col_{side}", [sx, base_y + 0.88, z_gate], [0.42, 1.76, 0.38], rot=[0.0, 0.0, lean], color="#3f434c", roughness=0.90, flat_shading=True, solid=True)
    b.add_box("portal_ruins_gate_girder", [0.0, base_y + 1.66, z_gate], [3.55, 0.24, 0.30], rot=[0.0, 0.0, -0.03], color="#9a3412", metalness=0.62, roughness=0.48, solid=False)
    _add_hub_header_plaque(b, host_id, cx, base_y + 1.34, z_gate, width=2.45, height=0.56, backing_color="#18181b")

    # Central burning 55-gallon steel oil-drum brazier warming the evacuation roundabout!
    b.add_cylinder("portal_ruins_brazier_drum", [cx, base_y + 0.32, cz_center], 0.26, 0.27, 0.64, segments=12, color="#3f2e28", metalness=0.55, roughness=0.62, solid=True)
    b.add_poly("fire_tongue_portal_brazier_0", "cone", [cx, base_y + 0.82, cz_center], [0.22, 0.56, 7], color="#fb923c", emissive="#f97316", emissive_intensity=1.15)

    targets = ordered_targets_for_host(host_id)
    slots = _horseshoe_slots(cx, cz_center, radius, max_deg=105.0)
    portals: list[dict[str, Any]] = []

    for idx, ((dx, dz, dyaw), tid) in enumerate(zip(slots, targets)):
        accent = PORTAL_DEST_META[tid]["accent"]
        if idx % 2 == 0 and idx != 4:
            # --- GIANT BROKEN PRECAST CONCRETE STORM-DRAIN CULVERT PIPE! ---
            for side, sx in (("l", -0.69), ("r", 0.69)):
                b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, base_y, dz, dyaw, sx, 0.56, 0.0), [0.24, 1.12, 0.52], rot=[0.0, dyaw, 0.0], color="#4b5059", roughness=0.92, flat_shading=True, solid=True)
            b.add_cylinder(f"portal_ruins_culvert_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.66, -0.28), 0.84, 0.84, 1.05, segments=14, rot=[math.pi / 2.0, dyaw, 0.0], color="#525864", roughness=0.90, flat_shading=True, solid=False)
            b.add_poly(f"portal_ruins_culvert_lip_{tid}", "torus", _lw(dx, base_y, dz, dyaw, 0.0, 0.66, 0.22), [0.78, 0.07, 7, 18], rot=[0.0, dyaw, 0.0], color="#646b78", roughness=0.88)
        else:
            # --- SHEARED CONCRETE RUBBLE WALL BREACH + EXPOSED REBAR & TILTED I-BEAM! ---
            for side, sx, tilt in (("l", -0.70, 0.11), ("r", 0.70, -0.09)):
                b.add_box(f"portal_jamb_{host_id}_{tid}_{side}", _lw(dx, base_y, dz, dyaw, sx, 0.64, 0.0), [0.28, 1.28, 0.36], rot=[0.0, dyaw, tilt], color="#3a3f47", roughness=0.92, flat_shading=True, solid=True)
                # Protruding bent rusted steel rebar rod
                b.add_cylinder(f"portal_ruins_rebar_{tid}_{side}", _lw(dx, base_y, dz, dyaw, sx * 0.78, 1.34, 0.05), 0.014, 0.014, 0.38, segments=6, rot=[0.18, dyaw, -tilt * 2.4], color="#9a3412", metalness=0.7, solid=False)
            b.add_box(f"portal_ruins_breach_ibeam_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 1.28, 0.04), [1.82, 0.18, 0.24], rot=[0.0, dyaw, 0.04], color="#b45309", metalness=0.62, roughness=0.48, solid=False)

        b.add_box(f"portal_backstop_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.64, -0.44), [1.44, 1.28, 0.18], rot=[0.0, dyaw, 0.0], color="#0e0c0d", solid=True)
        b.add_box(f"portal_shimmer_{host_id}_{tid}", _lw(dx, base_y, dz, dyaw, 0.0, 0.56, -0.02), [1.10, 1.06, 0.026], rot=[0.0, dyaw, 0.0], color=accent, emissive=accent, emissive_intensity=0.92, opacity=0.32, solid=False)

        _add_sign_pair(b, host_id, tid, dx, base_y, dz, dyaw, door_pos_local=(0.0, 1.54, 0.18), door_size=(1.20, 0.38), eye_pos_local=(0.88, 0.25, 0.26), backing_color="#18181b", stake_post=True)
        portals.append(_make_portal_spec(host_id, tid, dx, base_y, dz, dyaw))

    b.add_light("light_portal_hub_ruins_c", [cx, base_y + 2.6, cz_center], "#fdba74", 2.6, 16.0)
    return portals


def build_level_waypoint_system(b: _SceneBuilder, host_id: str) -> list[dict[str, Any]]:
    """Dispatch to the bespoke, world-authentic portal architecture for `host_id`."""
    builders = {
        "v2_lab": build_robotics_lab_transit_annex,
        "solitude": build_solitude_stone_arch_circle,
        "graveyard": build_graveyard_crypt_and_open_graves,
        "yggdrasil": build_yggdrasil_root_arch_island,
        "mars_jezero": build_mars_lander_airlock_ring,
        "observatory": build_observatory_sundial_rotunda,
        "miranda": build_miranda_escape_pod_carousel,
        "sci-fi-room": build_scifi_floating_stargate_rings,
        "canyon_sunset": build_canyon_rock_arches_and_mines,
        "ruined_city": build_ruined_city_breaches_and_culverts,
    }
    return builders[host_id](b)
