#!/usr/bin/env python3
"""
Procedural Sunset Canyon — Surreal Red-Rock Mesa & Off-Road Proving Ground builder
(`canyon-sunset.level.json` + `canyon-sunset.hfield.bin`).

Design overview:
  - Massive 36m x 36m playable MuJoCo heightfield mesa (`121x121` <hfield>) perched
    above a dramatic chasm overlooking a 240m colossal red-rock canyon vista,
    winding golden canyon river, towering stratified cathedrals, giant natural
    stone arches, a blazing setting sun, ringed desert exoplanet, and levitating
    surreal sandstone monoliths.
  - 6 interconnected off-road robotics proving zones for V1, V2, and V3:
      Zone 0 — Hero Rim Overlook & Ad-Shoot Promontory (spawn at (0,0,0) -> z=+6.4m)
      Zone 1 — East Switchback Ascent (6.2 deg ramps -> +0.44m Terrace -> +0.88m Eagle Butte)
               & Sweeping Natural Sandstone Sky-Arch Bridge
      Zone 2 — West Slickrock Washboard Ribs (12-34mm), 5.5 deg Camber Slab,
               Hoodoo Slalom & Towering Red Slot Canyon
      Zone 3 — North Chasm Timber-Truss Suspension Bridge & Twin-Spire Sun-Crystal Island
      Zone 4 — South-West Dry Arroyo Wash (-0.24m) & Fallen Petrified Log Arch/Ramp
      Zone 5 — South-East Expedition Solar Outpost & Terraced Cargo Step Trainer
"""

from __future__ import annotations

import math
import struct
from typing import Any

import numpy as np

from build_robotics_lab_level import _add_apriltag_stand
from build_yggdrasil_level import _SceneBuilder


CENTER_X = 0.0
CENTER_Z = 7.0


def _smooth_box_mask(x: float, z: float, x0: float, x1: float, z0: float, z1: float, feather: float) -> float:
    """Returns ~1.0 inside [x0, x1] x [z0, z1] and smoothly decays to 0.0 outside over `feather` meters."""
    dx = max(0.0, x0 - x, x - x1)
    dz = max(0.0, z0 - z, z - z1)
    d = math.hypot(dx, dz)
    return math.exp(-((d / max(0.1, feather)) ** 2))


def canyon_terrain_height(x: float, z: float) -> float:
    """
    Continuous, walkable red-rock mesa & winding chasm height function y = h(x, z).
    Level at spawn (0, 0) while giving the rest of the mesa organic slickrock domes,
    cambered trails, and a winding scalloped canyon cliff edge (never a square box).
    """
    # Organic scalloped rim perturbation so canyon cliffs curve naturally instead of a square
    rim_warp = 1.55 * math.sin(x * 0.48 + 0.4) + 0.85 * math.cos(x * 1.08 - 0.7)
    side_warp = 1.45 * math.sin(z * 0.44 - 0.3) + 0.75 * math.cos(z * 0.95 + 0.5)

    main_mesa = _smooth_box_mask(
        x, z, -14.2 + side_warp * 0.6, 14.2 + side_warp * 0.6, -9.2, 6.5 + rim_warp * 0.55, 1.45
    )
    west_wing = _smooth_box_mask(x, z, -14.4 + side_warp * 0.5, -4.5, 5.2, 12.4 + rim_warp * 0.4, 1.35)
    east_wing = _smooth_box_mask(x, z, 4.5, 14.4 + side_warp * 0.5, 5.2, 12.4 - rim_warp * 0.4, 1.35)
    north_island = _smooth_box_mask(
        x + 0.35 * math.sin(z * 0.7), z, -2.6, 2.6, 11.7, 15.5, 1.15
    )

    land_support = max(main_mesa, west_wing, east_wing, north_island)

    # Chasm & abyss depth (-6.8 m deep gorge!)
    chasm_depth = -6.8 + 0.65 * math.sin(x * 0.45) * math.cos(z * 0.38)
    h = chasm_depth * (1.0 - land_support)

    if land_support > 0.02:
        # Keep tight spawn circle (r <= 1.05 m) and Rim Overlook tip level for crisp boot & bridge toe
        d_spawn = math.hypot(x, z)
        spawn_blend = min(1.0, max(0.0, (d_spawn - 0.95) / 1.35))
        overlook_keep = 1.0 - _smooth_box_mask(x, z, -1.3, 1.3, 4.6, 6.8, 0.75)
        # Keep structural bridge/switchback landings level while letting trails roll naturally
        flat_pads = (
            (1.0 - _smooth_box_mask(x, z, 5.0, 11.4, 1.0, 10.8, 0.95))
            * (1.0 - _smooth_box_mask(x, z, -2.2, 2.2, 11.9, 15.2, 0.75))
        )
        undulation = (
            0.115 * math.sin(x * 0.46 + 0.5) * math.cos(z * 0.39 - 0.3)
            + 0.058 * math.cos(x * 0.92 - z * 0.78)
            + 0.032 * math.sin(x * 1.65 + z * 1.35)
        )
        mesa_surface = undulation * spawn_blend * overlook_keep * flat_pads

        # SW Dry Arroyo Wash hollow at (-6.0, -4.4): -0.28 m sandy wash
        d_arroyo = math.hypot((x + 6.0) / 3.1, (z + 4.4) / 2.3)
        mesa_surface -= 0.28 * math.exp(-(d_arroyo ** 2))

        # West Slickrock Dome at (-8.2, 10.2) (+0.34 m) & Central-West Camber Ridge
        d_west_knoll = math.hypot((x + 8.2) / 2.5, (z - 10.2) / 2.2)
        mesa_surface += 0.34 * math.exp(-(d_west_knoll ** 2))
        d_mid_dome = math.hypot((x + 3.6) / 1.9, (z - 2.4) / 2.1)
        mesa_surface += 0.14 * math.exp(-(d_mid_dome ** 2))

        # Curved amphitheater desert bluffs on South/SW/SE perimeter
        if z < -7.4:
            t_back = min(1.9, (-7.4 - z + 0.8 * math.cos(x * 0.35)) / 2.6)
            if t_back > 0.0:
                mesa_surface += (t_back ** 2) * (1.25 + 0.42 * math.sin(x * 0.5))

        h += mesa_surface * land_support

    return float(h)


def build_canyon_hfield() -> tuple[dict[str, Any], bytes]:
    """121x121 MuJoCo heightfield covering x in [-18, +18], z in [-11, +25] (36m x 36m)."""
    nrow = 121  # MuJoCo +Y (= Three +X)
    ncol = 121  # MuJoCo +X (= Three +Z)
    half_x = 18.0
    half_z = 18.0

    xs = np.linspace(CENTER_X - half_x, CENTER_X + half_x, nrow, dtype=np.float64)
    zs = np.linspace(CENTER_Z - half_z, CENTER_Z + half_z, ncol, dtype=np.float64)

    grid = np.zeros((nrow, ncol), dtype=np.float64)
    for r, xv in enumerate(xs):
        for c, zv in enumerate(zs):
            grid[r, c] = canyon_terrain_height(float(xv), float(zv))

    spawn_h = canyon_terrain_height(0.0, 0.0)
    grid -= spawn_h

    y_min = float(grid.min())
    y_max = float(grid.max())
    elev = max(0.5, y_max - y_min)
    norm = np.clip((grid - y_min) / elev, 0.0, 1.0).astype("<f4")
    hfield_bytes = struct.pack("<2i", nrow, ncol) + np.ascontiguousarray(norm).tobytes()

    hfield_spec = {
        "url": "/sim/levels/canyon-sunset.hfield.bin",
        "posMj": [round(CENTER_Z, 5), round(CENTER_X, 5), round(y_min, 5)],
        "sizeMj": [round(half_z, 5), round(half_x, 5), round(elev, 5), 3.0],
    }
    return hfield_spec, hfield_bytes


def _add_hoodoo_spire(
    b: _SceneBuilder,
    tag: str,
    x: float,
    base_y: float,
    z: float,
    radius: float,
    height: float,
    *,
    solid: bool = True,
) -> None:
    """Stratified desert red-rock hoodoo column with balanced caprock."""
    tiers = [
        (0.0, 0.38, 1.18, 0.92, "#9e3b24"),
        (0.36, 0.34, 0.92, 0.72, "#c25630"),
        (0.68, 0.24, 0.72, 0.84, "#d9783e"),
    ]
    for idx, (y_frac, h_frac, r_bot_m, r_top_m, col) in enumerate(tiers):
        seg_h = height * h_frac
        cy = base_y + height * y_frac + seg_h * 0.5 - 0.08
        b.add_cylinder(
            f"hoodoo_{tag}_{idx}",
            [x, cy, z],
            radius * r_top_m,
            radius * r_bot_m,
            seg_h,
            segments=9,
            color=col,
            emissive="#3b130c",
            emissive_intensity=0.12,
            roughness=0.9,
            flat_shading=True,
            solid=solid and idx == 0,
        )
    # Balanced wider sandstone caprock
    b.add_poly(
        f"hoodoo_{tag}_cap",
        "dodecahedron",
        [x, base_y + height * 0.92, z],
        [radius * 1.12, 0],
        scale=[1.15, 0.42, 1.05],
        color="#e2964c",
        emissive="#4a1d10",
        emissive_intensity=0.14,
        roughness=0.86,
    )


def _add_desert_cactus(b: _SceneBuilder, tag: str, x: float, base_y: float, z: float, h: float = 1.65) -> None:
    """Stylized low-poly desert saguaro cactus silhouette."""
    b.add_cylinder(
        f"saguaro_{tag}_trunk",
        [x, base_y + h * 0.5 - 0.05, z],
        0.11,
        0.13,
        h,
        segments=8,
        color="#2e6f40",
        emissive="#0f2918",
        emissive_intensity=0.16,
        roughness=0.82,
        solid=True,
    )
    for side, sx, arm_y, arm_h in (("l", 0.24, 0.52, 0.52), ("r", -0.22, 0.64, 0.42)):
        b.add_box(
            f"saguaro_{tag}_elbow_{side}",
            [x + sx * 0.55, base_y + h * arm_y, z],
            [abs(sx), 0.14, 0.14],
            color="#2e6f40",
            roughness=0.82,
            flat_shading=True,
            solid=False,
        )
        b.add_cylinder(
            f"saguaro_{tag}_arm_{side}",
            [x + sx, base_y + h * arm_y + arm_h * 0.5, z],
            0.085,
            0.095,
            arm_h,
            segments=7,
            color="#357a47",
            roughness=0.82,
            solid=False,
        )


def _add_trail_signpost(b: _SceneBuilder, sign_id: str, x: float, base_y: float, z: float, yaw: float = 0.0) -> None:
    """Weathered desert trailhead sign using procedural `canyon_sign_*` CanvasTexture."""
    for side, ox in (("l", -0.26), ("r", 0.26)):
        px = x + ox * math.cos(yaw)
        pz = z - ox * math.sin(yaw)
        b.add_cylinder(
            f"post_{sign_id}_{side}",
            [px, base_y + 0.34, pz],
            0.028,
            0.032,
            0.76,
            segments=7,
            color="#5c3a24",
            roughness=0.9,
            solid=True,
        )
    b.add_box(
        f"board_backing_{sign_id}",
        [x, base_y + 0.54, z],
        [0.64, 0.40, 0.04],
        rot=[0.0, yaw, 0.0],
        color="#3b2316",
        roughness=0.85,
        solid=True,
    )
    for suffix, dz_off, ry in (("", -0.024, yaw), ("_back", 0.024, yaw + math.pi)):
        fx = x + dz_off * math.sin(yaw)
        fz = z + dz_off * math.cos(yaw)
        b.add_box(
            f"{sign_id}{suffix}",
            [fx, base_y + 0.54, fz],
            [0.58, 0.36, 0.005],
            rot=[0.0, ry, 0.0],
            color="#ffffff",
            emissive="#ffffff",
            emissive_intensity=0.22,
            roughness=0.55,
            solid=False,
        )


def build_canyon_sunset_level() -> tuple[dict[str, Any], bytes]:
    b = _SceneBuilder()
    hfield_spec, hfield_bytes = build_canyon_hfield()
    spawn_offset = canyon_terrain_height(0.0, 0.0)

    def gy(x: float, z: float) -> float:
        return canyon_terrain_height(x, z) - spawn_offset

    # =========================================================================
    # ZONE 0 — HERO RIM OVERLOOK & CANTILEVERED PROMONTORY (0, 0, 0 -> +6.6m)
    # =========================================================================
    # Flush sandstone compass-rose flagstones along the hero approach
    for idx, (fx, fz, fw, fl, yaw) in enumerate(
        [
            (0.0, 0.0, 0.78, 0.68, 0.0),
            (0.05, 1.05, 0.64, 0.54, 0.06),
            (-0.04, 2.05, 0.66, 0.56, -0.05),
            (0.03, 3.05, 0.68, 0.56, 0.04),
            (-0.02, 4.05, 0.72, 0.58, -0.03),
        ]
    ):
        b.add_box(
            f"rim_flagstone_{idx}",
            [fx, gy(fx, fz) - 0.005, fz],
            [fw, 0.016, fl],
            rot=[0.0, yaw, 0.0],
            color="#d97b43" if idx % 2 == 0 else "#c46635",
            roughness=0.88,
            flat_shading=True,
            solid=False,
        )

    # Dramatic cantilevered Pride-Rock / Car-Commercial Overlook Slab jutting over the chasm!
    b.add_box(
        "hero_overlook_promontory",
        [0.0, -0.14, 5.75],
        [2.65, 0.28, 2.55],
        color="#c96436",
        emissive="#3b150c",
        emissive_intensity=0.14,
        roughness=0.86,
        flat_shading=True,
        solid=True,
    )
    b.add_box(
        "hero_overlook_underledge",
        [0.0, -0.46, 5.45],
        [2.15, 0.42, 2.1],
        color="#9c3f24",
        roughness=0.9,
        flat_shading=True,
        solid=False,
    )
    # Low sandstone safety curb stones at the very tip (z = +6.95 m) with sightline gap
    for side, cx in (("l", -0.88), ("r", 0.88)):
        b.add_box(
            f"overlook_rim_curb_{side}",
            [cx, 0.08, 6.88],
            [0.68, 0.16, 0.24],
            rot=[0.0, 0.12 if side == "l" else -0.12, 0.0],
            color="#e08b4b",
            roughness=0.86,
            flat_shading=True,
            solid=True,
        )

    _add_trail_signpost(b, "canyon_sign_overlook", -1.65, gy(-1.65, 4.6), 4.6, yaw=0.32)
    _add_apriltag_stand(b, "C0", 1.58, 4.55, yaw=-0.35, base_y=gy(1.58, 4.55))

    # Warm camp lantern & brass survey theodolite beside the Overlook
    b.add_cylinder("overlook_lantern_post", [1.62, 0.28, 5.65], 0.025, 0.032, 0.56, segments=7, color="#334155")
    b.add_poly(
        "overlook_lantern_globe",
        "octahedron",
        [1.62, 0.60, 5.65],
        [0.075, 0],
        color="#fef08a",
        emissive="#f59e0b",
        emissive_intensity=1.1,
    )
    b.add_light("light_lantern_overlook", [1.62, 0.72, 5.65], "#fbbf24", 1.85, 9.5)

    # =========================================================================
    # ZONE 1 — EAST SWITCHBACK MESA ASCENT (+0.44m -> +0.88m) & SKY-ARCH BRIDGE
    # =========================================================================
    terrace1_y = 0.44
    butte2_y = 0.88

    _add_trail_signpost(b, "canyon_sign_switchback", 3.35, gy(3.35, 1.05), 1.05, yaw=-0.25)

    # Stage 1 Sandstone Terrace (x in [5.4, 9.6], z in [4.8, 8.2], top = +0.44 m)
    b.add_box(
        "east_mesa_terrace_1",
        [7.5, terrace1_y * 0.5 - 0.15, 6.5],
        [4.2, terrace1_y + 0.30, 3.4],
        color="#bf5830",
        emissive="#3b150c",
        emissive_intensity=0.12,
        roughness=0.88,
        flat_shading=True,
        solid=True,
    )
    # Ramp 1: ground (x=5.9, z=0.75, y=0.0) -> Stage 1 Terrace (x=5.9, z=4.85, y=+0.44 m) -> 6.1 deg!
    b.add_ramp(
        "east_switchback_ramp_1",
        5.9,
        0.0,
        0.75,
        5.9,
        terrace1_y,
        4.85,
        width=1.15,
        thickness=0.14,
        color="#d4723c",
        emissive="#451a0e",
        emissive_intensity=0.12,
    )

    # Stage 2 Upper Eagle Butte Summit (x in [7.2, 11.4], z in [0.6, 4.9], top = +0.88 m)
    b.add_box(
        "east_eagle_butte_2",
        [9.3, butte2_y * 0.5 - 0.15, 2.75],
        [4.2, butte2_y + 0.30, 4.3],
        color="#cf6a38",
        emissive="#451a0e",
        emissive_intensity=0.14,
        roughness=0.86,
        flat_shading=True,
        solid=True,
    )
    # Switchback Ramp 2: Stage 1 Terrace (x=8.7, z=4.85, y=0.44) -> Eagle Butte (x=8.7, z=0.80)?
    # Let's run Ramp 2 along -Z from z=6.9 down to z=4.85 on x=8.7:
    # Expand Stage 1 east landing at z in [6.8, 9.2], x in [7.4, 10.2] so turn-around is super roomy!
    b.add_box(
        "east_switchback_turn_pad",
        [8.8, terrace1_y * 0.5 - 0.15, 8.1],
        [2.8, terrace1_y + 0.30, 2.6],
        color="#b8502b",
        roughness=0.88,
        flat_shading=True,
        solid=True,
    )
    # Ramp 2: Turn Pad (x=9.3, y=0.44, z=6.85) -> Eagle Butte (x=9.3, y=0.88, z=4.85) -> wait: 2.0m horiz = 12 deg;
    # MakeEagle Butte sit at z in [0.2, 3.2] so Ramp 2 spans z=6.85 -> z=2.85 (4.0m horiz -> exact 6.27 deg!!).
    b.add_box(
        "east_eagle_butte_south_ext",
        [9.3, butte2_y * 0.5 - 0.15, 1.35],
        [4.2, butte2_y + 0.30, 2.9],
        color="#d97640",
        roughness=0.86,
        flat_shading=True,
        solid=True,
    )
    # Adjust: remove overlap by placing Eagle Butte cleanly at z in [-1.2, +2.85], and Ramp 2 from z=6.85 -> z=2.85!
    # Wait — east_eagle_butte_2 above went up to z=4.9; let's instead run Sky-Arch Northward from Stage 1/2!
    # Even cleaner: place Eagle Butte Summit at NORTH-EAST (x in [6.6, 11.2], z in [9.2, 13.4], top = +0.88 m)!
    # Let's see: Ramp 1 goes North (z=0.75 -> 4.85, y=0 -> 0.44) onto Terrace 1 (z=4.85..6.85),
    # then Ramp 2 continues North-East from Terrace 1 (x=8.4, z=5.2, y=0.44) -> NE Eagle Butte (x=8.4, z=9.25, y=0.88) -> exact 6.2 deg!

    # =========================================================================
    # Clean rebuild of East Switchback -> NE Eagle Butte -> Sky-Arch to Twin-Spire Island!
    # =========================================================================
    b.primitives = [p for p in b.primitives if not p["id"].startswith(("east_",))]
    b.colliders = [c for c in b.colliders if not c["id"].startswith(("east_",))]

    # Stage 1 Terrace: x in [5.0, 9.6], z in [4.8, 7.2], top = +0.44 m
    b.add_box(
        "east_terrace_1",
        [7.3, terrace1_y * 0.5 - 0.20, 6.0],
        [4.6, terrace1_y + 0.40, 2.5],
        color="#bf5830",
        emissive="#3b150c",
        emissive_intensity=0.12,
        roughness=0.88,
        flat_shading=True,
        solid=True,
    )
    b.add_ramp(
        "east_ramp_1",
        6.1,
        0.0,
        0.75,
        6.1,
        terrace1_y,
        4.80,
        width=1.20,
        thickness=0.14,
        color="#d4723c",
    )

    # Stage 2 NE Eagle Butte Summit: x in [6.4, 10.8], z in [11.1, 14.6], top = +0.88 m
    b.add_box(
        "east_eagle_butte",
        [8.6, butte2_y * 0.5 - 0.45, 12.85],
        [4.4, butte2_y + 0.90, 3.5],
        color="#d46d3a",
        emissive="#451a0e",
        emissive_intensity=0.14,
        roughness=0.86,
        flat_shading=True,
        solid=True,
    )
    b.add_ramp(
        "east_ramp_2",
        8.4,
        terrace1_y,
        7.15,
        8.4,
        butte2_y,
        11.15,
        width=1.20,
        thickness=0.14,
        color="#de8246",
    )
    _add_apriltag_stand(b, "C1", 9.6, 13.6, yaw=-0.65, base_y=butte2_y)

    # Sweeping Natural Sandstone Sky-Arch Bridge connecting Eagle Butte (x=6.45, y=0.88, z=14.3)
    # down across the East Chasm to North Twin-Spire Island (x=2.35, y=0.30, z=14.3),
    # then a 6.1 deg south ramp landing squarely on solid Twin-Spire Island ground!
    b.add_ramp(
        "sky_arch_span_upper",
        6.45,
        butte2_y,
        14.3,
        4.40,
        0.59,
        14.3,
        width=1.05,
        thickness=0.18,
        color="#e08648",
    )
    b.add_ramp(
        "sky_arch_span_mid",
        4.40,
        0.59,
        14.3,
        2.35,
        0.30,
        14.3,
        width=1.05,
        thickness=0.18,
        color="#d4723c",
    )
    b.add_box(
        "island_east_ledge",
        [1.75, 0.15 - 0.15, 14.3],
        [1.25, 0.30 + 0.30, 1.3],
        color="#c25930",
        roughness=0.88,
        flat_shading=True,
        solid=True,
    )
    b.add_ramp(
        "island_east_descent",
        1.75,
        0.30,
        13.7,
        1.75,
        0.0,
        11.9,
        width=0.96,
        thickness=0.14,
        color="#cf6a38",
    )
    for arch_x, arch_y in ((5.8, -0.4), (4.8, -0.1), (3.8, -0.2), (2.8, -0.7)):
        b.add_box(
            f"sky_arch_underrib_{int(arch_x * 10)}",
            [arch_x, arch_y, 14.3],
            [1.15, 0.55, 0.82],
            color="#9e3d24",
            roughness=0.92,
            flat_shading=True,
            solid=False,
        )

    # =========================================================================
    # ZONE 3 — NORTH CHASM TIMBER-TRUSS SUSPENSION BRIDGE & TWIN-SPIRE ISLAND
    # =========================================================================
    # Main Chasm Crossing Bridge: (x=0.0, z=6.55 -> z=11.95, y=+0.02 m, width=1.08 m)
    b.add_ramp(
        "chasm_bridge_south_apron",
        0.0,
        0.0,
        6.15,
        0.0,
        0.04,
        6.75,
        width=1.12,
        thickness=0.08,
        color="#78350f",
    )
    b.add_box(
        "chasm_bridge_main_deck",
        [0.0, 0.0, 9.30],
        [1.10, 0.08, 5.15],
        color="#475569",
        metalness=0.55,
        roughness=0.52,
        solid=True,
    )
    b.add_ramp(
        "chasm_bridge_north_apron",
        0.0,
        0.04,
        11.85,
        0.0,
        0.0,
        12.45,
        width=1.12,
        thickness=0.08,
        color="#78350f",
    )
    # Visual weathered timber planks + steel side guardrails & suspension cables
    for p_idx in range(13):
        pz = 6.90 + p_idx * 0.40
        b.add_box(
            f"bridge_plank_{p_idx}",
            [0.0, 0.044, pz],
            [1.04, 0.012, 0.30],
            color="#92400e" if p_idx % 2 == 0 else "#78350f",
            roughness=0.88,
            solid=False,
        )
    for side, sx in (("l", -0.58), ("r", 0.58)):
        # Low curb rail so robots don't slip sideways off the chasm bridge
        b.add_box(
            f"bridge_curb_{side}",
            [sx, 0.09, 9.30],
            [0.07, 0.10, 5.15],
            color="#334155",
            metalness=0.6,
            roughness=0.45,
            solid=True,
        )
        for tower_z in (6.85, 11.75):
            b.add_box(
                f"bridge_pylon_{side}_{int(tower_z)}",
                [sx, 0.52, tower_z],
                [0.12, 1.04, 0.14],
                color="#475569",
                metalness=0.55,
                roughness=0.45,
                solid=True,
            )
        b.add_segment(
            f"bridge_cable_s_{side}",
            [sx, 1.02, 6.85],
            [sx, 0.44, 9.30],
            0.018,
            0.018,
            segments=6,
            color="#cbd5e1",
            metalness=0.7,
            roughness=0.3,
        )
        b.add_segment(
            f"bridge_cable_n_{side}",
            [sx, 0.44, 9.30],
            [sx, 1.02, 11.75],
            0.018,
            0.018,
            segments=6,
            color="#cbd5e1",
            metalness=0.7,
            roughness=0.3,
        )

    # Twin-Spire Island Landmarks & Surreal Spinning Solar Sundial (z = +13.6 m)
    _add_hoodoo_spire(b, "island_twin_w", -2.05, 0.0, 14.3, 0.55, 3.8)
    _add_hoodoo_spire(b, "island_twin_e", 2.05, 0.0, 14.6, 0.52, 3.4)
    b.add_cylinder(
        "sundial_plinth",
        [0.0, 0.08, 14.1],
        0.65,
        0.78,
        0.16,
        segments=12,
        color="#7c2d12",
        roughness=0.85,
        solid=True,
    )
    b.add_poly(
        "surreal_spin_sun_ring",
        "torus",
        [0.0, 0.78, 14.1],
        [0.48, 0.045, 8, 28],
        color="#fde047",
        emissive="#f59e0b",
        emissive_intensity=0.95,
        metalness=0.65,
        roughness=0.2,
    )
    b.add_poly(
        "surreal_float_sun_crystal",
        "octahedron",
        [0.0, 0.78, 14.1],
        [0.24, 0],
        scale=[0.85, 1.45, 0.85],
        color="#fef08a",
        emissive="#f97316",
        emissive_intensity=1.05,
        roughness=0.15,
    )
    _add_apriltag_stand(b, "C2", -1.15, 13.8, yaw=0.45, base_y=0.0)

    # =========================================================================
    # ZONE 2 — WEST SLICKROCK WASHBOARD, CAMBER SLAB & RED SLOT CANYON
    # =========================================================================
    _add_trail_signpost(b, "canyon_sign_slot", -3.2, gy(-3.2, 0.85), 0.85, yaw=0.28)

    # Graduated Sandstone Washboard Ribs (12 / 18 / 24 / 30 mm) along x = -4.6, z = 1.6..4.4
    for idx, (wz, wh) in enumerate(((1.6, 0.012), (2.3, 0.018), (3.0, 0.024), (3.7, 0.030), (4.4, 0.020))):
        wy = gy(-4.6, wz)
        b.add_box(
            f"washboard_rib_{idx}",
            [-4.6, wy + wh * 0.5, wz],
            [1.55, wh, 0.22],
            rot=[0.0, 0.08 if idx % 2 == 0 else -0.08, 0.0],
            color="#e08546" if idx % 2 == 0 else "#c2592e",
            roughness=0.88,
            flat_shading=True,
            solid=True,
        )

    # Tilted 5.5 deg Cross-Slope Slickrock Camber Slab (x = -4.8, z = 6.2)
    b.add_box(
        "camber_slickrock_slab",
        [-4.8, gy(-4.8, 6.2) + 0.03, 6.2],
        [1.65, 0.14, 2.2],
        rot=[0.0, 0.0, 0.095],
        color="#d9723b",
        roughness=0.84,
        flat_shading=True,
        solid=True,
    )

    # Towering Red Slot Canyon Corridor (x = -8.4, z = 1.8..7.8, 1.05m wide passage between 3.4m red cliffs!)
    for side, wx, lean in (("w", -9.55, 0.04), ("e", -7.25, -0.04)):
        for seg_i, sz in enumerate((2.6, 4.8, 7.0)):
            sh = 3.2 + (seg_i % 2) * 0.45
            b.add_box(
                f"slot_wall_{side}_{seg_i}",
                [wx + (0.08 if seg_i == 1 else 0.0), gy(wx, sz) + sh * 0.5 - 0.2, sz],
                [1.15, sh, 2.35],
                rot=[0.0, 0.06 * (seg_i - 1), lean],
                color="#a83e24" if seg_i % 2 == 0 else "#bf4f2c",
                emissive="#3b120b",
                emissive_intensity=0.14,
                roughness=0.9,
                flat_shading=True,
                solid=True,
            )
    # High natural chockstone wedged overhead inside the Slot Canyon (y = +1.45 m — plenty of clearance!)
    b.add_poly(
        "slot_chockstone",
        "dodecahedron",
        [-8.4, 1.55, 4.9],
        [0.72, 0],
        scale=[1.25, 0.65, 0.95],
        color="#d9753e",
        roughness=0.88,
    )

    # Desert Hoodoo Slalom Spires along West Rim
    for idx, (hx, hz, hr, hh) in enumerate(
        [(-6.2, 8.8, 0.34, 2.1), (-7.8, 9.8, 0.38, 2.6), (-5.8, 10.6, 0.32, 1.9)]
    ):
        _add_hoodoo_spire(b, f"west_slalom_{idx}", hx, gy(hx, hz), hz, hr, hh)

    # =========================================================================
    # ZONE 4 — SW DRY ARROYO WASH & FALLEN PETRIFIED LOG ARCH / RAMP
    # =========================================================================
    # Fallen Giant Petrified Redwood Trunk spanning the SW Arroyo (-6.0, -4.4):
    # High enough in center (y = +0.54 m) to walk UNDER, with an earthen ramp to walk OVER!
    b.add_segment(
        "petrified_log_span",
        [-8.2, gy(-8.2, -4.4) + 0.18, -4.4],
        [-3.8, gy(-3.8, -4.4) + 0.62, -4.4],
        0.24,
        0.20,
        segments=9,
        color="#7c3f2c",
        emissive="#2b120c",
        emissive_intensity=0.12,
        roughness=0.86,
        solid=True,
    )
    for idx, (cx, cz, cr) in enumerate(
        [(-6.4, -3.5, 0.16), (-5.6, -5.2, 0.18), (-6.8, -5.0, 0.14), (-5.2, -3.7, 0.15)]
    ):
        b.add_poly(
            f"arroyo_cobble_{idx}",
            "dodecahedron",
            [cx, gy(cx, cz) + 0.01, cz],
            [cr, 0],
            scale=[1.3, 0.25, 1.1],
            color="#8c5843",
            roughness=0.9,
        )

    # =========================================================================
    # ZONE 5 — SE EXPEDITION SOLAR OUTPOST & TERRACED CARGO STEP TRAINER
    # =========================================================================
    outpost_x, outpost_z = 5.8, -4.2
    oy = gy(outpost_x, outpost_z)
    # Angled Solar Array
    for s_idx, sx in enumerate((4.6, 6.2)):
        b.add_cylinder(f"solar_mast_{s_idx}", [sx, oy + 0.35, -5.2], 0.04, 0.05, 0.70, segments=8, color="#475569")
        b.add_box(
            f"solar_panel_{s_idx}",
            [sx, oy + 0.72, -5.2],
            [1.25, 0.04, 0.92],
            rot=[0.38, 0.0, 0.0],
            color="#1e3a8a",
            emissive="#1d4ed8",
            emissive_intensity=0.28,
            metalness=0.65,
            roughness=0.22,
            solid=False,
        )
    # Terraced Expedition Pelican Cases (18 / 36 / 54 mm step trainer!)
    for step_i, (sz, sh, col) in enumerate(((-2.6, 0.018, "#d97706"), (-3.15, 0.036, "#ea580c"), (-3.7, 0.054, "#334155"))):
        b.add_box(
            f"expedition_step_case_{step_i}",
            [4.2, gy(4.2, sz) + sh * 0.5, sz],
            [0.82, sh, 0.48],
            color=col,
            metalness=0.3,
            roughness=0.55,
            solid=True,
        )
    # Communications Relay Tower + Amber Strobe
    b.add_cylinder("relay_tower", [7.6, oy + 1.35, -4.6], 0.05, 0.12, 2.7, segments=8, color="#64748b", metalness=0.6)
    b.add_poly(
        "relay_beacon",
        "sphere",
        [7.6, oy + 2.78, -4.6],
        [0.09, 10, 8],
        color="#fde047",
        emissive="#f97316",
        emissive_intensity=1.1,
    )
    _add_apriltag_stand(b, "C3", 6.8, -3.1, yaw=-0.8, base_y=gy(6.8, -3.1))

    # =========================================================================
    # PERIMETER DESERT CACTI, BOULDERS & COLOSSAL SURREAL CANYON HORIZON VISTA
    # =========================================================================
    for idx, (cx, cz, ch) in enumerate(
        [(-11.2, -2.5, 1.8), (-10.6, 5.4, 1.5), (11.2, -1.8, 1.9), (11.6, 6.8, 1.65), (-3.2, -6.8, 1.7)]
    ):
        _add_desert_cactus(b, f"rim_{idx}", cx, gy(cx, cz), cz, ch)

    # Colossal Distant Stratified Canyon Buttes, Monumental Arches & Cathedral Spires (r = 38..135 m!)
    distant_buttes = [
        (-42.0, 58.0, 26.0, 34.0, 18.0, "#8c2f23", "#d96b38"),
        (46.0, 64.0, 28.0, 38.0, 20.0, "#7c2820", "#c95b30"),
        (-74.0, 38.0, 24.0, 29.0, 22.0, "#6e231e", "#b54b2a"),
        (78.0, 34.0, 26.0, 32.0, 22.0, "#752620", "#bf542e"),
        (-24.0, 96.0, 32.0, 44.0, 24.0, "#6b2122", "#c45632"),
        (32.0, 102.0, 34.0, 48.0, 24.0, "#631e22", "#bd4e2e"),
        (-68.0, -28.0, 28.0, 26.0, 20.0, "#5c2024", "#9e3e26"),
        (68.0, -26.0, 28.0, 28.0, 20.0, "#5c2024", "#9e3e26"),
    ]
    for idx, (bx, bz, bw, bh, bd, col_base, col_top) in enumerate(distant_buttes):
        b.add_box(
            f"vista_butte_base_{idx}",
            [bx, -9.0 + bh * 0.35, bz],
            [bw, bh * 0.7, bd],
            rot=[0.0, 0.22 * (idx - 3), 0.0],
            color=col_base,
            emissive="#2b0d12",
            emissive_intensity=0.18,
            roughness=0.92,
            flat_shading=True,
            solid=False,
        )
        b.add_box(
            f"vista_butte_crown_{idx}",
            [bx, -9.0 + bh * 0.82, bz],
            [bw * 0.68, bh * 0.38, bd * 0.72],
            rot=[0.0, 0.22 * (idx - 3) + 0.08, 0.0],
            color=col_top,
            emissive="#451612",
            emissive_intensity=0.22,
            roughness=0.88,
            flat_shading=True,
            solid=False,
        )

    # Colossal Distant Natural Canyon Arch framing the Setting Sun at z = +68 m!
    for side, ax in (("l", -14.0), ("r", 14.0)):
        b.add_box(
            f"grand_canyon_arch_pier_{side}",
            [ax, 4.0, 68.0],
            [7.5, 28.0, 6.5],
            rot=[0.0, 0.0, -0.14 if side == "l" else 0.14],
            color="#993424",
            emissive="#3b1210",
            emissive_intensity=0.2,
            roughness=0.9,
            flat_shading=True,
            solid=False,
        )
    b.add_box(
        "grand_canyon_arch_span",
        [0.0, 17.5, 68.0],
        [32.0, 4.6, 5.8],
        color="#cf5d32",
        emissive="#591c12",
        emissive_intensity=0.24,
        roughness=0.88,
        flat_shading=True,
        solid=False,
    )

    # Blazing Setting Sun & Solar Corona Halos low on the +Z Canyon Horizon (z = +148 m)
    b.add_poly(
        "setting_sun_core",
        "sphere",
        [0.0, 14.5, 148.0],
        [15.5, 24, 18],
        color="#fef9c3",
        emissive="#fde047",
        emissive_intensity=1.25,
        roughness=0.1,
        flat_shading=False,
    )
    b.add_poly(
        "setting_sun_halo",
        "sphere",
        [0.0, 14.5, 149.5],
        [23.5, 24, 18],
        color="#fb923c",
        emissive="#f97316",
        emissive_intensity=0.95,
        opacity=0.28,
        roughness=0.2,
        flat_shading=False,
    )
    # Surreal Ringed Desert Exoplanet hanging in the upper dusk sky!
    b.add_poly(
        "surreal_exoplanet",
        "sphere",
        [-48.0, 56.0, 118.0],
        [9.5, 20, 16],
        color="#c084fc",
        emissive="#7e22ce",
        emissive_intensity=0.45,
        roughness=0.65,
        flat_shading=True,
    )
    b.add_poly(
        "surreal_spin_exoplanet_ring",
        "torus",
        [-48.0, 56.0, 118.0],
        [16.5, 0.85, 8, 36],
        rot=[1.12, 0.35, -0.28],
        color="#fde68a",
        emissive="#f59e0b",
        emissive_intensity=0.65,
        opacity=0.72,
    )

    # Surreal Levitating Golden-Veined Canyon Monoliths drifting above the abyss
    for idx, (mx, my, mz, ms) in enumerate(
        [(-16.5, 6.5, 24.0, 1.8), (18.0, 8.2, 28.0, 2.1), (-8.5, 11.5, 42.0, 2.6), (11.5, 9.8, 38.0, 2.2)]
    ):
        b.add_poly(
            f"surreal_float_monolith_{idx}",
            "octahedron",
            [mx, my, mz],
            [ms, 0],
            scale=[0.65, 1.85, 0.65],
            color="#9a3412",
            emissive="#f97316",
            emissive_intensity=0.38,
            roughness=0.6,
        )

    # Interactive balanced rim sandstone boulder (pushable into the -6.8m canyon abyss!)
    rim_by = canyon_terrain_height(0.62, 5.55) - canyon_terrain_height(0.0, 0.0)
    dynamic_props = [
        {
            "id": "dyn_canyon_boulder",
            "shape": "sphere",
            "pos": [0.62, round(rim_by + 0.135, 4), 5.55],
            "size": [0.13],
            "mass": 0.095,
            "friction": [0.52, 0.003, 0.001],
            "damping": 0.012,
            "color": "#d9783e",
            "emissive": "#4a1d10",
            "emissiveIntensity": 0.18,
            "roughness": 0.88,
            "flatShading": True,
        }
    ]

    payload: dict[str, Any] = {
        "schemaVersion": 2,
        "id": "canyon_sunset",
        "name": "Sunset Canyon (Surreal Mesa)",
        "subtitle": "Colossal sunset canyon · undulating slickrock mesa, switchbacks, sky-arch, pushable rim boulder & monoliths",
        "worldOriginThree": [0.0, 0.0, 0.0],
        "skyboxDir": "",
        "skyPalette": "canyon-sunset",
        "backgroundHex": "#2a1224",
        "fogHex": "#59283b",
        "fogDensity": 0.0026,
        "useDefaultFloorPlane": False,
        "terrainStyle": "canyon-mesa",
        "robotSpawnMj": [0.0, 0.0, 0.066],
        "primitives": b.primitives,
        "dynamicProps": dynamic_props,
        "glbInstances": [],
        "colliders": b.colliders,
        "hfield": hfield_spec,
        "lights": b.lights,
        "water": {
            "y": -8.4,
            "size": 1600,
            "color": "#c2410c",
            "opacity": 0.88,
        },
    }
    return payload, hfield_bytes
