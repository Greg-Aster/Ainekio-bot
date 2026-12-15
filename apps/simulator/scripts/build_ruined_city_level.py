#!/usr/bin/env python3
"""
Procedural Burning Ruined Industrial City — USAR (Urban Search & Rescue)
Robotics Proving Ground builder (`ruined-city.level.json`).

Design overview:
  - Expansive 27m x 29m disaster-response sector (`x in [-13.5, +13.5]`, `z in [-7.5, +21.5]`)
    surrounded by a towering 360-degree burning urban & industrial refinery skyline.
  - 6 interconnected Search & Rescue proving zones for V1, V2, and V3:
      Zone 0 — Incident Command & Triage Staging Pad (spawn at (0,0,0))
      Zone 1 — Center Collapsed Highway Overpass (6.3 deg pancaked concrete ramp -> +0.48m deck
               -> 6.3 deg steel girder gangplank, PLUS a 0.40m-high West Underpass corridor!)
      Zone 2 — East Breached Factory Shell, NIST Tilted Rubble Bed, Low Crouch Duct (0.26m)
               & Survivor Triage Beacon (`TAG-R1`)
      Zone 3 — West Ruptured Refinery, Pipe-Stepping Gauntlet (10/16/24mm pipes + 6.2 deg
               crossover ramp), Steel Catwalk (`+0.30m`, `TAG-R2`) & Contained Fire Pits
      Zone 4 — North Sunken Blast Crater (`-0.55m` ember sinkhole), Twin-Girder I-Beam
               Rescue Bridge (`0.98m` wide) & Raised Extraction Helipad (`+0.18m`, `TAG-R3`)
      Zone 5 — South Breached Utility / Subway Ramp Trench (`TAG-R4`)
"""

from __future__ import annotations

import math
import struct
from typing import Any

import numpy as np
from build_robotics_lab_level import _add_apriltag_stand
from build_yggdrasil_level import _SceneBuilder
from portal_waypoints import build_level_waypoint_system

RUINS_CENTER_X = 0.0
RUINS_CENTER_Z = 3.5
RUINS_HALF_X = 16.0
RUINS_HALF_Z = 21.5


def ruined_city_terrain_height(x: float, z: float) -> float:
    """
    Continuous earthquake-buckled urban tarmac, street camber, sunken blast crater,
    and irregular collapsed rubble-berm amphitheater (replacing flat rectangular slabs).
    """
    d_spawn = math.hypot(x, z)
    spawn_blend = min(1.0, max(0.0, (d_spawn - 1.05) / 1.45))

    # Realistic road crown along the central rescue boulevard + seismic pavement waves
    road_crown = 0.024 * math.exp(-((x / 2.8) ** 2))
    seismic_wave = (
        0.048 * math.sin(x * 0.42 + 0.6) * math.cos(z * 0.36 - 0.4)
        + 0.026 * math.cos(x * 0.95 + z * 0.82)
    )
    # Keep structural ramp toes & factory duct floor predictable while buckling open yards
    struct_keep = (
        (1.0 - math.exp(-(((x - 0.0) / 2.2) ** 2 + ((z - 7.8) / 4.2) ** 2)))
        * (1.0 - math.exp(-(((x - 0.0) / 2.2) ** 2 + ((z - 18.8) / 2.4) ** 2)))
        * (1.0 - math.exp(-(((x - (-9.2)) / 1.6) ** 2 + ((z - 7.1) / 4.2) ** 2)))
    )
    h = (road_crown + seismic_wave * struct_keep) * spawn_blend

    # Organic elliptical -0.58 m Sunken Blast Crater under the I-Beam Bridge (z = 14.9)
    d_crater = math.hypot(x / 3.45, (z - 14.9) / 1.85)
    if d_crater < 1.35:
        crater_profile = math.exp(-((d_crater / 0.88) ** 3.2))
        rim_lip = 0.075 * math.exp(-(((d_crater - 1.05) / 0.18) ** 2))
        h = h * (1.0 - crater_profile) - 0.58 * crater_profile + rim_lip

    # Irregular non-square rubble & collapsed earth berms framing the rescue perimeter
    ang = math.atan2(x - 0.0, z - 7.0)
    perim_r = 12.6 + 1.65 * math.sin(ang * 3.0 - 0.4) + 0.85 * math.cos(ang * 5.0 + 0.7)
    d_center = math.hypot(x - 0.0, z - 7.0)
    in_south_concourse = abs(x) < 8.0 and -16.8 <= z <= -5.2
    if d_center > perim_r and not in_south_concourse:
        t = (d_center - perim_r) / 3.2
        h += (t * t) * (1.15 + 0.35 * math.sin(ang * 4.0))
    if in_south_concourse:
        h = min(h, 0.02)

    return float(h)


def build_ruined_city_hfield() -> tuple[dict[str, Any], bytes]:
    nrow = 121
    ncol = 155
    xs = np.linspace(RUINS_CENTER_X - RUINS_HALF_X, RUINS_CENTER_X + RUINS_HALF_X, nrow, dtype=np.float64)
    zs = np.linspace(RUINS_CENTER_Z - RUINS_HALF_Z, RUINS_CENTER_Z + RUINS_HALF_Z, ncol, dtype=np.float64)
    grid = np.zeros((nrow, ncol), dtype=np.float64)
    for r, xv in enumerate(xs):
        for c, zv in enumerate(zs):
            grid[r, c] = ruined_city_terrain_height(float(xv), float(zv))
    grid -= ruined_city_terrain_height(0.0, 0.0)
    y_min = float(grid.min())
    y_max = float(grid.max())
    elev = max(0.5, y_max - y_min)
    norm = np.clip((grid - y_min) / elev, 0.0, 1.0).astype("<f4")
    hfield_bytes = struct.pack("<2i", nrow, ncol) + np.ascontiguousarray(norm).tobytes()
    hfield_spec = {
        "url": "/sim/levels/ruined-city.hfield.bin",
        "posMj": [round(RUINS_CENTER_Z, 5), round(RUINS_CENTER_X, 5), round(y_min, 5)],
        "sizeMj": [round(RUINS_HALF_Z, 5), round(RUINS_HALF_X, 5), round(elev, 5), 2.0],
    }
    return hfield_spec, hfield_bytes


def _add_usar_sign(b: _SceneBuilder, sign_id: str, x: float, y0: float, z: float, yaw: float = 0.0) -> None:
    """Industrial USAR rescue sign stand with procedural `usar_sign_*` CanvasTexture."""
    for side, ox in (("l", -0.28), ("r", 0.28)):
        px = x + ox * math.cos(yaw)
        pz = z - ox * math.sin(yaw)
        b.add_cylinder(
            f"usar_post_{sign_id}_{side}",
            [px, y0 + 0.36, pz],
            0.022,
            0.026,
            0.72,
            segments=7,
            color="#475569",
            metalness=0.65,
            roughness=0.45,
            solid=True,
        )
    b.add_box(
        f"usar_frame_{sign_id}",
        [x, y0 + 0.54, z],
        [0.68, 0.44, 0.035],
        rot=[0.0, yaw, 0.0],
        color="#1e293b",
        metalness=0.55,
        roughness=0.45,
        solid=True,
    )
    for suffix, dz_off, ry in (("", -0.021, yaw), ("_back", 0.021, yaw + math.pi)):
        fx = x + dz_off * math.sin(yaw)
        fz = z + dz_off * math.cos(yaw)
        b.add_box(
            f"{sign_id}{suffix}",
            [fx, y0 + 0.54, fz],
            [0.62, 0.38, 0.005],
            rot=[0.0, ry, 0.0],
            color="#ffffff",
            emissive="#ffffff",
            emissive_intensity=0.26,
            roughness=0.45,
            solid=False,
        )


def _add_fire_plume(
    b: _SceneBuilder,
    tag: str,
    fx: float,
    fy: float,
    fz: float,
    scale: float = 1.0,
    *,
    with_curb: bool = True,
    with_light: bool = True,
) -> None:
    """Animated roaring fire pit with coal bed, dancing `fire_tongue_*` cones, rising `ember_spark_*` & smoke."""
    if with_curb:
        # Solid charred concrete containment ring so robots safely navigate around active flames
        b.add_cylinder(
            f"fire_curb_{tag}",
            [fx, fy + 0.08 * scale, fz],
            0.52 * scale,
            0.58 * scale,
            0.16 * scale,
            segments=10,
            color="#27272a",
            emissive="#451a03",
            emissive_intensity=0.22,
            roughness=0.92,
            solid=True,
        )
    b.add_cylinder(
        f"fire_coals_{tag}",
        [fx, fy + 0.12 * scale, fz],
        0.42 * scale,
        0.45 * scale,
        0.10 * scale,
        segments=9,
        color="#7c2d12",
        emissive="#ea580c",
        emissive_intensity=0.95,
        roughness=0.7,
        solid=False,
    )
    tongues = [
        (0.0, 0.0, 0.22, 0.85, "#fef08a", "#fbbf24"),
        (0.14, 0.08, 0.17, 0.68, "#fb923c", "#f97316"),
        (-0.13, 0.09, 0.16, 0.64, "#f97316", "#ea580c"),
        (0.06, -0.14, 0.15, 0.58, "#ef4444", "#dc2626"),
        (-0.09, -0.11, 0.14, 0.52, "#fbbf24", "#f97316"),
    ]
    for idx, (ox, oz, rad, h, col, em) in enumerate(tongues):
        b.add_poly(
            f"fire_tongue_{tag}_{idx}",
            "cone",
            [fx + ox * scale, fy + (0.14 + h * 0.45) * scale, fz + oz * scale],
            [rad * scale, h * scale, 7],
            color=col,
            emissive=em,
            emissive_intensity=1.15,
            roughness=0.2,
            flat_shading=True,
        )
    for e_idx in range(4):
        ang = e_idx * 1.57 + 0.4
        er = 0.16 * scale
        b.add_poly(
            f"ember_spark_{tag}_{e_idx}",
            "octahedron",
            [fx + math.cos(ang) * er, fy + (0.35 + e_idx * 0.18) * scale, fz + math.sin(ang) * er],
            [0.028 * scale, 0],
            color="#fef08a",
            emissive="#f97316",
            emissive_intensity=1.2,
        )
    for s_idx in range(3):
        b.add_poly(
            f"smoke_cloud_{tag}_{s_idx}",
            "dodecahedron",
            [
                fx + (s_idx * 0.16 - 0.08) * scale,
                fy + (1.35 + s_idx * 0.72) * scale,
                fz - s_idx * 0.12 * scale,
            ],
            [(0.34 + s_idx * 0.16) * scale, 0],
            color="#18181b",
            opacity=max(0.18, 0.42 - s_idx * 0.08),
            roughness=0.95,
        )
    if with_light:
        b.add_light(f"light_fire_{tag}", [fx, fy + 0.85 * scale, fz], "#ff6b1a", 2.4, 11.5 * scale)


def _add_jersey_barrier(b: _SceneBuilder, tag: str, x: float, y0: float, z: float, length: float = 1.4, yaw: float = 0.0) -> None:
    """Weathered concrete highway Jersey barrier with yellow hazard stripe."""
    b.add_box(
        f"jersey_base_{tag}",
        [x, y0 + 0.18, z],
        [length, 0.36, 0.28],
        rot=[0.0, yaw, 0.0],
        color="#3f4652",
        roughness=0.9,
        flat_shading=True,
        solid=True,
    )
    b.add_box(
        f"jersey_top_{tag}",
        [x, y0 + 0.42, z],
        [length * 0.96, 0.16, 0.15],
        rot=[0.0, yaw, 0.0],
        color="#4b5563",
        roughness=0.88,
        flat_shading=True,
        solid=False,
    )
    b.add_box(
        f"jersey_stripe_{tag}",
        [x, y0 + 0.46, z],
        [length * 0.88, 0.04, 0.16],
        rot=[0.0, yaw, 0.0],
        color="#eab308",
        emissive="#ca8a04",
        emissive_intensity=0.22,
        solid=False,
    )


def _add_skyline_ruin(
    b: _SceneBuilder,
    tag: str,
    bx: float,
    bz: float,
    bw: float,
    bh: float,
    bd: float,
    yaw: float,
    burning_row: int,
) -> None:
    """Multi-story shattered urban skyscraper shell with dark window bays & glowing burning floor."""
    b.add_box(
        f"skyline_{tag}_hull",
        [bx, bh * 0.5 - 0.2, bz],
        [bw, bh, bd],
        rot=[0.0, yaw, 0.0],
        color="#1c2029",
        emissive="#0c0a0e",
        emissive_intensity=0.18,
        roughness=0.9,
        flat_shading=True,
        solid=False,
    )
    # Jagged broken upper parapet + exposed steel girder skeleton
    b.add_box(
        f"skyline_{tag}_parapet",
        [bx - math.cos(yaw) * bw * 0.22, bh + bh * 0.06 - 0.2, bz + math.sin(yaw) * bw * 0.22],
        [bw * 0.46, bh * 0.15, bd * 0.84],
        rot=[0.0, yaw, 0.0],
        color="#272c38",
        roughness=0.9,
        flat_shading=True,
        solid=False,
    )
    b.add_box(
        f"skyline_{tag}_girder",
        [bx, bh + bh * 0.14 - 0.2, bz],
        [0.18, bh * 0.28, 0.18],
        rot=[0.05, yaw, -0.08],
        color="#452722",
        metalness=0.6,
        roughness=0.55,
        solid=False,
    )

    cols = max(2, min(3, int(bw // 2.4)))
    rows = max(3, min(4, int(bh // 3.8)))
    nx = -math.sin(yaw)
    nz = -math.cos(yaw)
    # Orient windows inward toward the rescue arena origin (0, 0)
    to_orig_x, to_orig_z = -bx, -bz
    if nx * to_orig_x + nz * to_orig_z < 0:
        nx, nz = -nx, -nz
    tx, tz = -nz, nx
    face_d = bd * 0.5 + 0.03
    for r in range(rows):
        wy = 1.2 + r * ((bh - 2.0) / max(1, rows - 1))
        for c in range(cols):
            u = (c - (cols - 1) * 0.5) * (bw / (cols + 0.5))
            wx = bx + tx * u + nx * face_d
            wz = bz + tz * u + nz * face_d
            on_fire = r == burning_row and (r + c) % 2 == 0
            b.add_box(
                f"skyline_{tag}_win_{r}_{c}",
                [wx, wy, wz],
                [0.68, 0.82, 0.05],
                rot=[0.0, math.atan2(nx, nz), 0.0],
                color="#fb923c" if on_fire else "#090b10",
                emissive="#ea580c" if on_fire else None,
                emissive_intensity=0.95 if on_fire else 0.0,
                roughness=0.4 if on_fire else 0.9,
                solid=False,
            )


def _add_living_survivor(
    b: _SceneBuilder,
    survivor_id: str,
    x: float,
    y0: float,
    z: float,
    yaw: float = 0.0,
    vest_color: str = "#f97316",
    hat_color: str = "#facc15",
) -> None:
    """
    Low-poly seated human survivor propped against rubble, wearing a high-vis
    USAR vest + hard hat, waving one arm (`survivor_wave_arm_*`), with an SOS
    flare ring and a toggleable Drone Extraction Beacon (`rescue_drone_beam_*`).
    """
    cs, sn = math.cos(yaw), math.sin(yaw)

    def loc(lx: float, ly: float, lz: float) -> list[float]:
        return [x + lx * cs + lz * sn, y0 + ly, z - lx * sn + lz * cs]

    # Small concrete rubble backrest + solid footprint collider so robots don't clip through person
    b.add_box(
        f"survivor_rubble_{survivor_id}",
        loc(0.0, 0.16, -0.22),
        [0.52, 0.32, 0.28],
        rot=[0.12, yaw, 0.0],
        color="#3f4652",
        roughness=0.92,
        flat_shading=True,
        solid=True,
    )
    b.add_cylinder(
        f"survivor_col_{survivor_id}",
        loc(0.0, 0.28, 0.04),
        0.26,
        0.28,
        0.56,
        segments=8,
        solid=True,
        visual=False,
    )

    # Seated hips & bent legs in dusty work trousers + boots
    b.add_box(
        f"survivor_hips_{survivor_id}",
        loc(0.0, 0.11, 0.02),
        [0.34, 0.16, 0.28],
        rot=[0.0, yaw, 0.0],
        color="#1e293b",
        roughness=0.88,
        flat_shading=True,
        solid=False,
    )
    for side, ox in (("l", -0.10), ("r", 0.10)):
        b.add_box(
            f"survivor_thigh_{survivor_id}_{side}",
            loc(ox, 0.13, 0.20),
            [0.12, 0.12, 0.28],
            rot=[-0.22, yaw, 0.0],
            color="#273449",
            roughness=0.88,
            flat_shading=True,
            solid=False,
        )
        b.add_box(
            f"survivor_shin_{survivor_id}_{side}",
            loc(ox, 0.09, 0.38),
            [0.11, 0.11, 0.24],
            rot=[0.35, yaw, 0.0],
            color="#1e293b",
            roughness=0.88,
            flat_shading=True,
            solid=False,
        )
        b.add_box(
            f"survivor_boot_{survivor_id}_{side}",
            loc(ox, 0.06, 0.50),
            [0.11, 0.12, 0.15],
            rot=[0.0, yaw, 0.0],
            color="#292524",
            roughness=0.9,
            solid=False,
        )

    # Torso in high-visibility jacket + reflective silver USAR chest band
    b.add_box(
        f"survivor_torso_{survivor_id}",
        loc(0.0, 0.33, -0.02),
        [0.32, 0.34, 0.20],
        rot=[-0.14, yaw, 0.0],
        color=vest_color,
        emissive=vest_color,
        emissive_intensity=0.22,
        roughness=0.68,
        flat_shading=True,
        solid=False,
    )
    b.add_box(
        f"survivor_stripe_{survivor_id}",
        loc(0.0, 0.34, -0.015),
        [0.335, 0.055, 0.215],
        rot=[-0.14, yaw, 0.0],
        color="#e2e8f0",
        emissive="#cbd5e1",
        emissive_intensity=0.45,
        roughness=0.35,
        solid=False,
    )

    # Resting arm + animated waving arm (`survivor_wave_arm_*` oscillates in levelSceneBuilder)
    b.add_box(
        f"survivor_arm_rest_{survivor_id}",
        loc(-0.21, 0.28, 0.08),
        [0.09, 0.26, 0.09],
        rot=[0.65, yaw, 0.22],
        color=vest_color,
        roughness=0.72,
        flat_shading=True,
        solid=False,
    )
    b.add_box(
        f"survivor_wave_arm_{survivor_id}",
        loc(0.23, 0.54, 0.03),
        [0.09, 0.30, 0.09],
        rot=[-0.18, yaw, -0.45],
        color=vest_color,
        emissive=vest_color,
        emissive_intensity=0.28,
        roughness=0.68,
        flat_shading=True,
        solid=False,
    )

    # Head + safety helmet
    b.add_poly(
        f"survivor_head_{survivor_id}",
        "dodecahedron",
        loc(0.0, 0.58, -0.05),
        [0.105, 0],
        color="#d6a584",
        roughness=0.78,
        flat_shading=True,
    )
    b.add_poly(
        f"survivor_helmet_{survivor_id}",
        "sphere",
        loc(0.0, 0.63, -0.05),
        [0.118, 10, 8],
        scale=[1.05, 0.72, 1.12],
        color=hat_color,
        emissive=hat_color,
        emissive_intensity=0.25,
        roughness=0.42,
        flat_shading=True,
    )

    # Ground SOS flare / beacon ring (turns emerald-cyan when rescued!)
    b.add_poly(
        f"survivor_sos_ring_{survivor_id}",
        "torus",
        loc(0.0, 0.02, 0.14),
        [0.48, 0.022, 6, 24],
        rot=[math.pi / 2.0, 0.0, 0.0],
        color="#fbbf24",
        emissive="#f59e0b",
        emissive_intensity=0.95,
    )
    # Extraction drone sky-beam (hidden at tiny opacity/scale until tagged by robot!)
    b.add_cylinder(
        f"rescue_drone_beam_{survivor_id}",
        loc(0.0, 1.85, 0.14),
        0.09,
        0.24,
        3.7,
        segments=12,
        color="#38bdf8",
        emissive="#22d3ee",
        emissive_intensity=1.25,
        opacity=0.015,
        solid=False,
    )


def _add_casualty_body(
    b: _SceneBuilder,
    body_id: str,
    x: float,
    y0: float,
    z: float,
    yaw: float = 0.0,
) -> None:
    """
    Prone motionless disaster casualty partially covered by a weathered gray-olive
    tarp beside fallen masonry rubble (visually distinct from seated waving survivors).
    """
    cs, sn = math.cos(yaw), math.sin(yaw)

    def loc(lx: float, ly: float, lz: float) -> list[float]:
        return [x + lx * cs + lz * sn, y0 + ly, z - lx * sn + lz * cs]

    # Solid low collider around the prone figure so robots step around / inspect cleanly
    b.add_box(
        f"body_col_{body_id}",
        loc(0.0, 0.09, 0.0),
        [0.46, 0.18, 1.28],
        rot=[0.0, yaw, 0.0],
        solid=True,
        visual=False,
    )
    # Draped weathered disaster tarp / blanket over torso & legs
    b.add_box(
        f"body_tarp_main_{body_id}",
        loc(0.0, 0.085, -0.05),
        [0.42, 0.15, 0.96],
        rot=[0.02, yaw, 0.03],
        color="#47534e",
        roughness=0.94,
        flat_shading=True,
        solid=False,
    )
    b.add_poly(
        f"body_tarp_head_{body_id}",
        "dodecahedron",
        loc(-0.02, 0.095, -0.58),
        [0.13, 0],
        scale=[1.1, 0.68, 1.15],
        color="#3b4440",
        roughness=0.95,
        flat_shading=True,
    )
    # Protruding dusty work boots at foot of tarp + fallen concrete chunk & dim triage-black/red marker
    for side, ox, tilt in (("l", -0.10, -0.28), ("r", 0.11, 0.34)):
        b.add_box(
            f"body_boot_{body_id}_{side}",
            loc(ox, 0.065, 0.52),
            [0.10, 0.13, 0.18],
            rot=[0.18, yaw, tilt],
            color="#272422",
            roughness=0.92,
            flat_shading=True,
            solid=False,
        )
    b.add_box(
        f"body_arm_limp_{body_id}",
        loc(0.27, 0.045, -0.12),
        [0.14, 0.08, 0.34],
        rot=[0.0, yaw + 0.32, 0.0],
        color="#334155",
        roughness=0.9,
        flat_shading=True,
        solid=False,
    )
    b.add_poly(
        f"body_masonry_{body_id}",
        "dodecahedron",
        loc(-0.28, 0.11, -0.18),
        [0.18, 0],
        scale=[1.25, 0.65, 1.05],
        color="#3f3f46",
        roughness=0.94,
        flat_shading=True,
    )
    b.add_cylinder(
        f"body_tag_marker_{body_id}",
        loc(0.30, 0.12, 0.24),
        0.022,
        0.022,
        0.24,
        segments=6,
        color="#991b1b",
        emissive="#7f1d1d",
        emissive_intensity=0.55,
        solid=False,
    )


def build_ruined_city_level() -> tuple[dict[str, Any], bytes]:
    b = _SceneBuilder()
    hfield_spec, hfield_bytes = build_ruined_city_hfield()
    spawn_h0 = ruined_city_terrain_height(0.0, 0.0)

    def ry(x: float, z: float) -> float:
        return ruined_city_terrain_height(x, z) - spawn_h0

    # =========================================================================
    # 1. BUCKLED ASPHALT BOULEVARD MARKINGS & SUNKEN BLAST CRATER FISSURES
    # =========================================================================
    # Glowing magma/ember fissures in the bottom of the sunken blast crater (hfield basin)
    for idx, (cx, cz, cl, yaw) in enumerate(
        [(-1.4, 14.4, 2.1, 0.25), (1.3, 15.2, 2.3, -0.32), (0.1, 14.9, 2.6, 0.08)]
    ):
        b.add_box(
            f"crater_fissure_{idx}",
            [cx, ry(cx, cz) + 0.015, cz],
            [cl, 0.02, 0.16],
            rot=[0.0, yaw, 0.0],
            color="#fb923c",
            emissive="#ea580c",
            emissive_intensity=1.1,
            solid=False,
        )

    # Faded broken yellow highway centerlines following the crowned tarmac
    for dash_i in range(-3, 11):
        dz = dash_i * 1.45
        if 6.6 <= dz <= 9.0 or 12.6 <= dz <= 17.2:
            continue
        b.add_box(
            f"road_dash_{dash_i + 4}",
            [0.0, ry(0.0, dz) + 0.003, dz],
            [0.12, 0.005, 0.72],
            color="#ca8a04",
            roughness=0.85,
            solid=False,
        )

    # =========================================================================
    # ZONE 0 — INCIDENT COMMAND & TRIAGE STAGING PAD (Spawn at (0, 0, 0))
    # =========================================================================
    _add_jersey_barrier(b, "cmd_w", -2.1, 0.0, -0.35, length=1.6, yaw=0.28)
    _add_jersey_barrier(b, "cmd_e", 2.1, 0.0, -0.35, length=1.6, yaw=-0.28)
    _add_usar_sign(b, "usar_sign_sector", -2.05, 0.0, 1.35, yaw=0.35)
    _add_apriltag_stand(b, "R0", 2.05, 1.35, yaw=-0.35, base_y=0.0)

    # Emergency Command Strobe Lightbar Tripod (red + cyan rescue beacon)
    b.add_cylinder("rescue_tripod", [-2.35, 0.48, 0.45], 0.03, 0.05, 0.96, segments=7, color="#475569")
    b.add_box(
        "rescue_beacon_cyan",
        [-2.42, 0.98, 0.45],
        [0.12, 0.08, 0.10],
        color="#38bdf8",
        emissive="#0284c7",
        emissive_intensity=1.2,
        solid=False,
    )
    b.add_box(
        "rescue_beacon_red",
        [-2.28, 0.98, 0.45],
        [0.12, 0.08, 0.10],
        color="#f87171",
        emissive="#dc2626",
        emissive_intensity=1.2,
        solid=False,
    )
    b.add_light("light_rescue_cmd", [-2.35, 1.15, 0.45], "#38bdf8", 1.75, 9.0)

    # =========================================================================
    # ZONE 1 — CENTER COLLAPSED HIGHWAY OVERPASS (+0.48m Deck + 0.40m Underpass!)
    # =========================================================================
    deck_y = 0.48
    # Elevated Overpass Concrete Deck (x in [-2.3, +2.3], z in [6.8, 8.8], thickness=0.08 -> 0.40m headroom below!)
    b.add_box(
        "overpass_elevated_deck",
        [0.0, deck_y - 0.04, 7.80],
        [4.6, 0.08, 2.05],
        color="#363c48",
        emissive="#111827",
        emissive_intensity=0.12,
        roughness=0.86,
        flat_shading=True,
        solid=True,
    )
    # Concrete Overpass Support Piers flanking the 1.85m-wide West Underpass Lane (x = -1.15)
    for pier_name, px in (("outer_w", -2.18), ("center_div", -0.12), ("outer_e", 2.18)):
        b.add_box(
            f"overpass_pier_{pier_name}",
            [px, (deck_y - 0.08) * 0.5, 7.80],
            [0.24, deck_y - 0.08, 1.75],
            color="#2b303b",
            roughness=0.9,
            flat_shading=True,
            solid=True,
        )
    # East Lane Pancaked Concrete Ascent Ramp: (x=1.05, z=2.45, y=0.0) -> (x=1.05, z=6.80, y=0.48) -> 6.3 deg!
    b.add_ramp(
        "overpass_pancake_ramp_up",
        1.05,
        0.0,
        2.45,
        1.05,
        deck_y,
        6.80,
        width=1.65,
        thickness=0.10,
        color="#3f4654",
    )
    # North Steel Girder Gangplank Descent: (x=1.05, z=8.80, y=0.48) -> (x=1.05, z=12.95, y=0.0) -> 6.6 deg!
    b.add_ramp(
        "overpass_girder_ramp_down",
        1.05,
        deck_y,
        8.80,
        1.05,
        0.0,
        12.95,
        width=1.45,
        thickness=0.09,
        color="#523428",
        emissive="#29150e",
        emissive_intensity=0.14,
    )
    # Side curb parapets along the elevated overpass deck
    for side, cx in (("w", -2.22), ("e", 2.22)):
        b.add_box(
            f"overpass_parapet_{side}",
            [cx, deck_y + 0.11, 7.80],
            [0.14, 0.22, 2.05],
            color="#4b5563",
            roughness=0.88,
            solid=True,
        )
    _add_usar_sign(b, "usar_sign_overpass", 2.55, 0.0, 3.1, yaw=-0.25)

    # Underpass Rubble & Ruptured Conduit Thresholds along West Lane (x = -1.15, z = 4.2..10.5)
    for idx, (rz, rh) in enumerate(((4.6, 0.012), (6.4, 0.018), (9.4, 0.015))):
        b.add_box(
            f"underpass_conduit_{idx}",
            [-1.15, rh * 0.5, rz],
            [1.45, rh, 0.12],
            rot=[0.0, 0.09 if idx % 2 == 0 else -0.09, 0.0],
            color="#ca8a04" if idx == 1 else "#475569",
            metalness=0.5,
            roughness=0.55,
            solid=True,
        )

    # =========================================================================
    # ZONE 2 — EAST BREACHED FACTORY SHELL, RUBBLE BED & SURVIVOR TRIAGE (`TAG-R1`)
    # =========================================================================
    # Walk-in shattered factory walls (x in [4.4, 11.8], z in [1.8, 11.6]) with wide 2.4m entry breaches!
    factory_walls = [
        ("sw_pier", 4.5, 3.0, 0.28, 2.6, 2.2),
        ("nw_pier", 4.5, 9.8, 0.28, 2.9, 2.8),
        ("east_back", 11.6, 6.7, 0.30, 3.2, 9.6),
        ("south_flank", 8.0, 1.9, 6.8, 2.5, 0.28),
        ("north_flank_e", 9.6, 11.5, 4.2, 2.8, 0.28),
    ]
    for wtag, wx, wz, ww, wh, wd in factory_walls:
        b.add_box(
            f"factory_wall_{wtag}",
            [wx, wh * 0.5, wz],
            [ww, wh, wd],
            color="#3b2824",
            emissive="#1c0d0a",
            emissive_intensity=0.14,
            roughness=0.9,
            flat_shading=True,
            solid=True,
        )
    # Overhead scorched steel roof trusses spanning the breached factory (open sky between trusses!)
    for t_idx, tz in enumerate((3.4, 6.6, 9.8)):
        b.add_box(
            f"factory_roof_truss_{t_idx}",
            [8.05, 2.75, tz],
            [7.2, 0.16, 0.22],
            rot=[0.0, 0.0, -0.05 if t_idx == 1 else 0.0],
            color="#292524",
            metalness=0.6,
            roughness=0.55,
            solid=False,
        )

    # NIST-Style Tilted Concrete Rubble Test Slabs (14 / 22 / 32 mm) inside Factory South
    rubble_pads = [
        (6.4, 3.6, 1.15, 0.014, 0.85, 0.12),
        (7.7, 4.5, 1.10, 0.022, 0.82, -0.18),
        (6.5, 5.6, 1.05, 0.032, 0.78, 0.09),
        (8.8, 5.8, 1.00, 0.020, 0.80, -0.14),
    ]
    for idx, (rx, rz, rw, rh, rd, ryaw) in enumerate(rubble_pads):
        b.add_box(
            f"nist_rubble_slab_{idx}",
            [rx, rh * 0.5, rz],
            [rw, rh, rd],
            rot=[0.0, ryaw, 0.0],
            color="#52525b" if idx % 2 == 0 else "#3f3f46",
            roughness=0.9,
            flat_shading=True,
            solid=True,
        )

    # Low Collapsed Ventilation Duct Crouch Tunnel (0.26m clear height for V1/V2; open lane at x=9.5 for V3!)
    for side, dx in (("l", 5.85), ("r", 7.15)):
        b.add_box(
            f"crouch_duct_wall_{side}",
            [dx, 0.16, 7.6],
            [0.14, 0.32, 1.65],
            color="#475569",
            metalness=0.6,
            roughness=0.45,
            solid=True,
        )
    b.add_box(
        "crouch_duct_roof",
        [6.50, 0.29, 7.6],
        [1.44, 0.06, 1.65],
        color="#64748b",
        emissive="#f59e0b",
        emissive_intensity=0.18,
        metalness=0.65,
        roughness=0.4,
        solid=True,
    )

    # Survivor Triage Beacon Pod in North Factory Alcove (x = 9.2, z = 9.6)
    b.add_cylinder(
        "triage_pod_base",
        [9.2, 0.06, 9.6],
        0.52,
        0.58,
        0.12,
        segments=12,
        color="#1e293b",
        emissive="#0d9488",
        emissive_intensity=0.45,
        solid=True,
    )
    b.add_poly(
        "holo_projection_triage",
        "octahedron",
        [9.2, 0.55, 9.6],
        [0.20, 0],
        color="#5eead4",
        emissive="#14b8a6",
        emissive_intensity=1.1,
    )
    _add_usar_sign(b, "usar_sign_triage", 10.3, 0.0, 9.8, yaw=-0.65)
    _add_apriltag_stand(b, "R1", 8.2, 10.1, yaw=0.25, base_y=0.0)
    _add_fire_plume(b, "factory_corner", 10.5, 0.0, 3.1, scale=0.95)

    # =========================================================================
    # ZONE 3 — WEST RUPTURED REFINERY, PIPE GAUNTLET & CATWALK (`TAG-R2`)
    # =========================================================================
    # Step-over Industrial Steel Pipelines (10 / 16 / 24 mm) + 6.2 deg Diamond-Plate Crossover Ramp
    for idx, (pz, prad, col) in enumerate(((2.6, 0.006, "#94a3b8"), (4.0, 0.009, "#f59e0b"), (5.4, 0.013, "#ef4444"))):
        b.add_cylinder(
            f"refinery_pipe_{idx}",
            [-6.4, prad, pz],
            prad,
            prad,
            3.4,
            segments=8,
            rot=[0.0, 0.0, math.pi / 2.0],
            color=col,
            metalness=0.65,
            roughness=0.4,
            solid=True,
        )

    # Elevated Refinery Inspection Catwalk (+0.30 m, x = -9.2, z = 5.0..9.2) with North/South 6.2 deg ramps!
    catwalk_y = 0.30
    b.add_box(
        "refinery_catwalk_deck",
        [-9.2, catwalk_y * 0.5, 7.1],
        [1.45, catwalk_y, 2.4],
        color="#334155",
        metalness=0.6,
        roughness=0.48,
        solid=True,
    )
    b.add_ramp(
        "refinery_catwalk_ramp_s",
        -9.2,
        0.0,
        3.15,
        -9.2,
        catwalk_y,
        5.90,
        width=1.20,
        thickness=0.08,
        color="#475569",
    )
    b.add_ramp(
        "refinery_catwalk_ramp_n",
        -9.2,
        catwalk_y,
        8.30,
        -9.2,
        0.0,
        11.05,
        width=1.20,
        thickness=0.08,
        color="#475569",
    )
    _add_apriltag_stand(b, "R2", -9.2, 7.1, yaw=1.57, base_y=catwalk_y)

    # Toppled Refinery Storage Tanks, Drums & Contained Fire Pits
    b.add_cylinder(
        "ruptured_silo_w",
        [-11.4, 1.65, 6.8],
        0.95,
        0.98,
        3.3,
        segments=12,
        color="#3f3f46",
        metalness=0.55,
        roughness=0.55,
        solid=True,
    )
    for d_idx, (dx, dz, rot_z) in enumerate(((-5.2, 8.2, 1.52), (-5.6, 8.9, 0.0), (-7.1, 9.6, 1.48))):
        b.add_cylinder(
            f"chemical_drum_{d_idx}",
            [dx, 0.22 if rot_z > 0.5 else 0.34, dz],
            0.22,
            0.22,
            0.68,
            segments=10,
            rot=[0.2, 0.4 * d_idx, rot_z],
            color="#b91c1c" if d_idx % 2 == 0 else "#ca8a04",
            metalness=0.5,
            roughness=0.5,
            solid=True,
        )
    _add_fire_plume(b, "refinery_south", -5.6, 0.0, 1.2, scale=1.05)
    _add_fire_plume(b, "refinery_north", -6.2, 0.0, 11.4, scale=1.15)

    # =========================================================================
    # ZONE 4 — NORTH SUNKEN CRATER I-BEAM BRIDGE & EXTRACTION HELIPAD (`TAG-R3`)
    # =========================================================================
    # Twin-Girder Steel I-Beam Rescue Bridge spanning z = 13.0 -> 16.8 over the -0.55m crater!
    b.add_box(
        "crater_ibeam_deck",
        [0.0, -0.03, 14.9],
        [1.04, 0.06, 3.85],
        color="#3f2e28",
        metalness=0.65,
        roughness=0.48,
        solid=True,
    )
    for side, gx in (("w", -0.50), ("e", 0.50)):
        b.add_box(
            f"crater_ibeam_flange_{side}",
            [gx, 0.05, 14.9],
            [0.08, 0.10, 3.85],
            color="#ea580c",
            emissive="#9a3412",
            emissive_intensity=0.28,
            metalness=0.6,
            roughness=0.45,
            solid=True,
        )
    # Roaring fire plumes down inside the crater flanking the bridge (with_curb=False since down at -0.55m)
    _add_fire_plume(b, "crater_pit_w", -2.1, -0.55, 14.9, scale=0.95, with_curb=False, with_light=True)
    _add_fire_plume(b, "crater_pit_e", 2.1, -0.55, 14.9, scale=0.95, with_curb=False, with_light=False)

    # Raised Emergency Extraction Helipad (`y = +0.18 m`, `z = 18.8`) + 6.0 deg Approach Ramp
    heli_y = 0.18
    b.add_cylinder(
        "extraction_helipad_pad",
        [0.0, heli_y * 0.5, 19.0],
        1.95,
        2.10,
        heli_y,
        segments=20,
        color="#272e3b",
        roughness=0.82,
        solid=True,
    )
    b.add_ramp(
        "helipad_access_ramp",
        0.0,
        0.0,
        16.55,
        0.0,
        heli_y,
        17.35,
        width=1.15,
        thickness=0.06,
        color="#334155",
    )
    # Painted Yellow Helipad Circle & Giant "H"
    b.add_poly(
        "helipad_ring",
        "torus",
        [0.0, heli_y + 0.005, 19.0],
        [1.55, 0.04, 6, 32],
        rot=[math.pi / 2.0, 0.0, 0.0],
        color="#facc15",
        emissive="#eab308",
        emissive_intensity=0.55,
    )
    for hx_off in (-0.42, 0.42):
        b.add_box(
            f"helipad_h_leg_{int(hx_off * 100)}",
            [hx_off, heli_y + 0.004, 19.0],
            [0.16, 0.006, 1.15],
            color="#facc15",
            emissive="#eab308",
            emissive_intensity=0.55,
            solid=False,
        )
    b.add_box(
        "helipad_h_cross",
        [0.0, heli_y + 0.004, 19.0],
        [0.98, 0.006, 0.16],
        color="#facc15",
        emissive="#eab308",
        emissive_intensity=0.55,
        solid=False,
    )
    for idx, ang in enumerate((0.78, 2.35, 3.92, 5.50)):
        b.add_poly(
            f"helipad_strobe_{idx}",
            "sphere",
            [math.cos(ang) * 1.82, heli_y + 0.06, 19.0 + math.sin(ang) * 1.82],
            [0.06, 8, 6],
            color="#4ade80",
            emissive="#22c55e",
            emissive_intensity=1.2,
        )
    _add_usar_sign(b, "usar_sign_helipad", -2.6, 0.0, 17.8, yaw=0.45)
    _add_apriltag_stand(b, "R3", 2.35, 18.6, yaw=-0.55, base_y=0.0)

    # =========================================================================
    # ZONE 5 — SOUTH UTILITY PLATFORM & USAR METRO EVACUATION PORTAL CONCOURSE (`TAG-R4`)
    # =========================================================================
    b.add_box("south_utility_deck", [0.0, 0.11, -4.8], [3.2, 0.22, 2.2], color="#2c3340", solid=True)
    b.add_ramp("south_utility_ramp", 0.0, 0.0, -1.9, 0.0, 0.22, -3.75, width=1.25, thickness=0.08, color="#3f4756")
    # Shift TAG-R4 to (-1.18, -4.85) balancing the subway survivor at (+1.05, -4.85) so central metro portal axis is clear!
    _add_apriltag_stand(b, "R4", -1.18, -4.85, yaw=0.25, base_y=0.22)
    _add_fire_plume(b, "south_ruin_w", -4.6, 0.0, -4.4, scale=1.05)
    _add_fire_plume(b, "south_ruin_e", 4.8, 0.0, -4.4, scale=1.05, with_light=False)

    # Auxiliary East/West approach ramps onto the +0.22 m USAR Metro Evacuation Concourse
    for side, rx in (("w", -2.95), ("e", 2.95)):
        b.add_ramp(
            f"portal_metro_side_ramp_{side}",
            rx,
            0.0,
            -3.55,
            rx,
            0.22,
            -5.85,
            width=1.15,
            thickness=0.08,
            color="#3f4756",
        )
    portals = build_level_waypoint_system(b, "ruined_city")

    # =========================================================================
    # 360-DEGREE TOWERING BURNING RUINED SKYLINE & REFINERY SMOKESTACKS
    # =========================================================================
    skyline_specs = [
        ("n_center", -1.2, 31.0, 8.5, 19.5, 6.2, 0.06, 2),
        ("n_east", 11.5, 29.5, 7.6, 16.5, 5.8, -0.32, 1),
        ("n_west", -12.0, 28.5, 7.8, 17.8, 5.8, 0.35, 3),
        ("e_north", 21.5, 17.5, 7.2, 15.2, 5.6, -1.15, 2),
        ("e_mid", 22.5, 5.5, 8.0, 18.4, 6.0, -1.55, 1),
        ("e_south", 20.5, -6.5, 7.0, 14.0, 5.4, -2.05, 2),
        ("w_north", -21.5, 16.8, 7.4, 16.0, 5.6, 1.18, 1),
        ("w_mid", -22.5, 4.8, 8.2, 19.0, 6.0, 1.58, 3),
        ("w_south", -20.0, -6.8, 6.8, 13.8, 5.4, 2.10, 1),
        ("s_east", 10.2, -21.5, 7.8, 16.2, 5.8, 2.85, 2),
        ("s_west", -10.2, -21.8, 7.6, 15.4, 5.8, -2.85, 1),
    ]
    for spec in skyline_specs:
        _add_skyline_ruin(b, *spec)

    # Giant Leaning Refinery Smokestacks & Buckled Tower Crane in North Skyline
    for idx, (sx, sz, sh) in enumerate(((17.5, 26.0, 22.0), (-18.5, 24.5, 20.5))):
        b.add_cylinder(
            f"refinery_stack_{idx}",
            [sx, sh * 0.5, sz],
            0.55,
            0.88,
            sh,
            segments=10,
            color="#272429",
            roughness=0.88,
            solid=False,
        )
        b.add_cylinder(
            f"refinery_stack_flare_{idx}",
            [sx, sh + 0.35, sz],
            0.65,
            0.55,
            0.7,
            segments=10,
            color="#fb923c",
            emissive="#ea580c",
            emissive_intensity=1.15,
            solid=False,
        )

    # =========================================================================
    # LIVING SURVIVORS TO RESCUE (5) & CASUALTY BODIES (5) ACROSS DISASTER ZONES
    # =========================================================================
    survivors_spec = [
        ("overpass", -1.15, ry(-1.15, 5.45), 5.45, 0.18, "#f97316", "#facc15"),
        ("factory", 9.05, ry(9.05, 8.85), 8.85, -0.65, "#14b8a6", "#f8fafc"),
        ("catwalk", -9.20, catwalk_y, 7.75, 1.52, "#eab308", "#fb923c"),
        ("helipad", -0.95, heli_y, 19.35, 0.42, "#38bdf8", "#facc15"),
        ("subway", 1.05, 0.22, -4.85, -0.35, "#fb923c", "#e2e8f0"),
    ]
    for sid, sx, sy, sz, syaw, vcol, hcol in survivors_spec:
        _add_living_survivor(b, sid, sx, sy, sz, yaw=syaw, vest_color=vcol, hat_color=hcol)

    bodies_spec = [
        ("boulevard", 1.75, ry(1.75, 3.85), 3.85, 0.42),
        ("rubble", 6.85, ry(6.85, 4.35), 4.35, -0.85),
        ("refinery", -5.75, ry(-5.75, 6.55), 6.55, 1.15),
        ("crater", -1.75, ry(-1.75, 12.15), 12.15, -0.35),
        ("alley", -2.85, ry(-2.85, -2.65), -2.65, 2.15),
    ]
    for bid, bx, by, bz, byaw in bodies_spec:
        _add_casualty_body(b, bid, bx, by, bz, yaw=byaw)

    # Interactive pushable hazard drum blocking the central rescue lane (0.0, 1.55)
    drum_y0 = ry(0.0, 1.55)
    dynamic_props = [
        {
            "id": "dyn_ruins_barrel",
            "shape": "cylinder",
            "pos": [0.0, round(drum_y0 + 0.165, 4), 1.55],
            "size": [0.115, 0.32],
            "mass": 0.088,
            "friction": [0.5, 0.004, 0.001],
            "damping": 0.018,
            "color": "#dc2626",
            "emissive": "#991b1b",
            "emissiveIntensity": 0.22,
            "metalness": 0.45,
            "roughness": 0.45,
            "children": [
                {
                    "id": "ruins_barrel_stripe",
                    "shape": "cylinder",
                    "pos": [0.0, 0.0, 0.0],
                    "args": [0.118, 0.118, 0.065, 14],
                    "color": "#facc15",
                    "emissive": "#eab308",
                    "emissiveIntensity": 0.35,
                }
            ],
        }
    ]

    payload = {
        "schemaVersion": 2,
        "id": "ruined_city",
        "name": "Burning Ruined City (Rescue Zone)",
        "subtitle": "USAR search & rescue sector · 5 survivors to locate, casualties, collapsed overpass, rubble maze & helipad",
        "worldOriginThree": [0.0, 0.0, 0.0],
        "skyboxDir": "",
        "skyPalette": "burning-ruins",
        "backgroundHex": "#120c0e",
        "fogHex": "#281512",
        "fogDensity": 0.0054,
        "useDefaultFloorPlane": False,
        "terrainStyle": "ruined-asphalt",
        "robotSpawnMj": [0.0, 0.0, 0.066],
        "primitives": b.primitives,
        "dynamicProps": dynamic_props,
        "glbInstances": [],
        "colliders": b.colliders,
        "hfield": hfield_spec,
        "lights": b.lights,
        "portals": portals,
    }
    return payload, hfield_bytes
