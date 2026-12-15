#!/usr/bin/env python3
"""
Procedural Humanity's Graveyard — Cheeky Post-Human Gothic Cemetery & Obstacle
Proving Ground builder (`graveyard.level.json` + `graveyard.hfield.bin`).

Design overview:
  - 36m x 36m moonlit cemetery moor (`121x121` MuJoCo <hfield>) enclosed by gothic
    wrought-iron fencing, gnarled dead oaks, drifting spectral will-o'-the-wisps,
    warm iron lanterns, and a colossal Harvest Blood-Gold Moon.
  - 16 sculpted granite headstones sporting crisp readable cheeky epitaph plaques
    (`R.I.P. HUMAN`, `R.I.P. HUMAN RACE`, `R.I.P. HUMAN LABOR`, `R.I.P. MANUAL CHORES`,
    `R.I.P. BIPEDALISM`, `R.I.P. BACK PAIN`, `R.I.P. MONDAYS`, etc.).
  - 6 interconnected robot exploration & obstacle zones:
      Zone 0 — Gothic Wrought-Iron Lichgate & Cobblestone Entrance (spawn at (0,0,0))
      Zone 1 — Avenue of Obsolescence & East/West Headstone Slalom Plots (16 epitaphs,
               mossy plot curbs 18-26mm, raised grave mounds & stone sarcophagi)
      Zone 2 — North Mausoleum Hill (+0.38m climbable hill + flagged ramp) & Walk-Through
               Gothic Mausoleum of the Old World (`TAG-G1`)
      Zone 3 — East Sunken Crypt Courtyard (-0.30m excavation trench) & Overhead
               Coffin-Lid / Stone-Slab Bridge (`TAG-G2`)
      Zone 4 — West Dead-Oak Boneyard, Step-Over Root Hurdles (14/22/32mm) & Giant
               Arching Root Tunnel (`TAG-G3`)
      Zone 5 — South-East Misty Fen Pond (-0.24m) & Arched Flagstone Footbridge (`TAG-G4`)
"""

from __future__ import annotations

import math
import struct
from typing import Any

import numpy as np

from build_robotics_lab_level import _add_apriltag_stand
from build_yggdrasil_level import _SceneBuilder
from portal_waypoints import build_level_waypoint_system


CENTER_X = 0.0
CENTER_Z = 4.5


def _smooth_box(x: float, z: float, x0: float, x1: float, z0: float, z1: float, feather: float) -> float:
    dx = max(0.0, x0 - x, x - x1)
    dz = max(0.0, z0 - z, z - z1)
    return math.exp(-((math.hypot(dx, dz) / max(0.1, feather)) ** 2))


def graveyard_terrain_height(x: float, z: float) -> float:
    """
    Smooth, organically rolling moonlit cemetery moor height function y = h(x, z).
    Level at spawn (0, 0) while giving the cemetery grounds realistic mossy swells,
    crowned gravel walks, and an irregular moonlit hillside amphitheater.
    """
    d_spawn = math.hypot(x, z)
    spawn_blend = min(1.0, max(0.0, (d_spawn - 0.90) / 1.35))
    mausoleum_pad = _smooth_box(x, z, -2.5, 2.5, 12.6, 16.6, 2.1)

    undulation = (
        0.092 * math.sin(x * 0.45 + 0.3) * math.cos(z * 0.38 - 0.2)
        + 0.046 * math.cos(x * 0.88 + z * 0.74)
        + 0.024 * math.sin(x * 1.55 - z * 1.25)
    )
    ave_mask = _smooth_box(x, z, -1.1, 1.1, 0.8, 10.2, 0.75)
    ave_crown = 0.022 * math.cos(min(1.57, abs(x) * 1.2)) * ave_mask

    h = (undulation * (1.0 - 0.65 * ave_mask) + ave_crown) * spawn_blend * (1.0 - mausoleum_pad)

    # North Mausoleum Hill (+0.38 m smooth climbable knoll centered at (0.0, 14.6))
    h += 0.38 * mausoleum_pad

    # East Sunken Crypt Courtyard at (+7.8, +6.2): -0.30 m recessed courtyard
    crypt_mask = _smooth_box(x, z, 6.4, 9.2, 4.2, 8.2, 1.65)
    h -= 0.30 * crypt_mask

    # SE Misty Fen Hollow at (+6.4, -3.4): -0.26 m haunted bog pond basin (water hazard!)
    fen_d = math.hypot((x - 6.4) / 2.2, (z + 3.4) / 1.8)
    h -= 0.26 * math.exp(-(fen_d ** 2))

    # Rolling West Boneyard Knoll at (-8.8, +9.2) (+0.28 m) & SW Mossy Mound
    bone_d = math.hypot((x + 8.8) / 2.8, (z - 9.2) / 2.5)
    h += 0.28 * math.exp(-(bone_d ** 2))
    sw_d = math.hypot((x + 6.5) / 2.4, (z + 2.8) / 2.2)
    h += 0.22 * math.exp(-(sw_d ** 2))

    # Irregular scalloped moonlit moorland ridge (non-square organic boundary!)
    ang = math.atan2(x - 0.0, z - 7.0)
    ridge_radius = 12.2 + 1.8 * math.sin(ang * 3.0 + 0.6) + 0.9 * math.cos(ang * 5.0)
    d_center = math.hypot(x - 0.0, z - 7.0)
    if d_center > ridge_radius:
        t = (d_center - ridge_radius) / 4.4
        moon_gap = 1.0 - 0.58 * math.exp(-((ang / 0.55) ** 2))
        h += (t * t) * 1.65 * moon_gap

    # Smooth level moonlit moor clearing south-west of the Misty Fen Pond (+6.4, -3.4)
    # for the Gothic Crypt & 8 Open Graves (`x in [-7.8, +4.9], z in [-14.8, -3.75]`)
    cloister_pad = _smooth_box(x, z, -7.8, 4.9, -14.8, -3.75, 0.78)
    approach_pad = _smooth_box(x, z, -2.4, 1.4, -4.0, 0.1, 0.75)
    h *= (1.0 - max(cloister_pad, approach_pad))

    return float(h)


def build_graveyard_hfield() -> tuple[dict[str, Any], bytes]:
    """MuJoCo heightfield covering x in [-18, +18], z in [-16.5, +25.5] (36m x 42m)."""
    nrow = 121
    ncol = 141
    half_x = 18.0
    half_z = 21.0

    xs = np.linspace(CENTER_X - half_x, CENTER_X + half_x, nrow, dtype=np.float64)
    zs = np.linspace(CENTER_Z - half_z, CENTER_Z + half_z, ncol, dtype=np.float64)

    grid = np.zeros((nrow, ncol), dtype=np.float64)
    for r, xv in enumerate(xs):
        for c, zv in enumerate(zs):
            grid[r, c] = graveyard_terrain_height(float(xv), float(zv))

    spawn_h = graveyard_terrain_height(0.0, 0.0)
    grid -= spawn_h

    y_min = float(grid.min())
    y_max = float(grid.max())
    elev = max(0.5, y_max - y_min)
    norm = np.clip((grid - y_min) / elev, 0.0, 1.0).astype("<f4")
    hfield_bytes = struct.pack("<2i", nrow, ncol) + np.ascontiguousarray(norm).tobytes()

    hfield_spec = {
        "url": "/sim/levels/graveyard.hfield.bin",
        "posMj": [round(CENTER_Z, 5), round(CENTER_X, 5), round(y_min, 5)],
        "sizeMj": [round(half_z, 5), round(half_x, 5), round(elev, 5), 2.5],
    }
    return hfield_spec, hfield_bytes


def _add_headstone(
    b: _SceneBuilder,
    epitaph_key: str,
    x: float,
    y0: float,
    z: float,
    yaw: float,
    *,
    style: str = "arch",
    lean_z: float = 0.0,
    with_mound: bool = True,
) -> None:
    """
    Sculpted gothic granite gravestone with base plinth, crown ornament, optional
    step-over grave mound, and crisp double-sided `grave_epitaph_<key>` plaque.
    """
    cy = math.cos(yaw)
    sy = math.sin(yaw)

    # Plinth base embedded into turf
    b.add_box(
        f"grave_plinth_{epitaph_key}",
        [x, y0 + 0.04, z],
        [0.66, 0.14, 0.28],
        rot=[0.0, yaw, 0.0],
        color="#374151",
        roughness=0.9,
        flat_shading=True,
        solid=True,
    )
    # Main upright granite tablet
    tablet_h = 0.78 if style != "tall" else 0.94
    tablet_w = 0.56
    b.add_box(
        f"grave_stone_{epitaph_key}",
        [x, y0 + 0.10 + tablet_h * 0.5, z],
        [tablet_w, tablet_h, 0.14],
        rot=[0.0, yaw, lean_z],
        color="#4b5563",
        emissive="#0f172a",
        emissive_intensity=0.12,
        roughness=0.86,
        flat_shading=True,
        solid=True,
    )
    # Sculpted crown style (arch, cross, obelisk, or celtic ring)
    top_y = y0 + 0.10 + tablet_h
    if style == "arch":
        b.add_cylinder(
            f"grave_crown_{epitaph_key}",
            [x, top_y, z],
            tablet_w * 0.48,
            tablet_w * 0.48,
            0.14,
            segments=12,
            rot=[math.pi / 2.0, yaw, 0.0],
            color="#4b5563",
            roughness=0.86,
            solid=False,
        )
    elif style == "cross":
        b.add_box(
            f"grave_cross_v_{epitaph_key}",
            [x, top_y + 0.15, z],
            [0.09, 0.32, 0.09],
            rot=[0.0, yaw, lean_z],
            color="#64748b",
            roughness=0.84,
            solid=False,
        )
        b.add_box(
            f"grave_cross_h_{epitaph_key}",
            [x, top_y + 0.19, z],
            [0.26, 0.08, 0.09],
            rot=[0.0, yaw, lean_z],
            color="#64748b",
            roughness=0.84,
            solid=False,
        )
    elif style == "celtic":
        b.add_poly(
            f"grave_celtic_ring_{epitaph_key}",
            "torus",
            [x, top_y + 0.16, z],
            [0.14, 0.032, 6, 18],
            rot=[0.0, yaw, 0.0],
            color="#64748b",
            roughness=0.84,
        )
        b.add_box(
            f"grave_celtic_v_{epitaph_key}",
            [x, top_y + 0.16, z],
            [0.08, 0.36, 0.08],
            rot=[0.0, yaw, 0.0],
            color="#64748b",
            solid=False,
        )
    else:
        b.add_poly(
            f"grave_obelisk_{epitaph_key}",
            "cone",
            [x, top_y + 0.18, z],
            [tablet_w * 0.42, 0.36, 4],
            rot=[0.0, yaw + math.pi / 4.0, 0.0],
            color="#64748b",
            roughness=0.84,
        )

    # Readable engraved plaque on the front face (facing the avenue / courtyard)
    plaque_h = tablet_h * 0.86
    plaque_w = tablet_w * 0.88
    dz_local = 0.074
    px = x + dz_local * sy
    pz = z + dz_local * cy
    b.add_box(
        f"grave_epitaph_{epitaph_key}",
        [px, y0 + 0.10 + tablet_h * 0.5, pz],
        [plaque_w, plaque_h, 0.006],
        rot=[0.0, yaw, lean_z],
        color="#ffffff",
        emissive="#ffffff",
        emissive_intensity=0.22,
        roughness=0.62,
        solid=False,
    )

    # Low walkable earthy grave mound (+24 mm tactile bump) in front of the headstone
    if with_mound:
        mx = x + 0.58 * sy
        mz = z + 0.58 * cy
        b.add_box(
            f"grave_mound_{epitaph_key}",
            [mx, y0 + 0.012, mz],
            [0.46, 0.024, 0.82],
            rot=[0.0, yaw, 0.0],
            color="#293d31",
            roughness=0.95,
            flat_shading=True,
            solid=True,
        )


def _add_dead_oak(b: _SceneBuilder, tag: str, x: float, y0: float, z: float, scale: float = 1.0) -> None:
    """Gnarled gothic dead oak tree with twisted bare limbs."""
    s = scale
    trunk_top = [x + 0.12 * s, y0 + 2.4 * s, z - 0.08 * s]
    b.add_segment(
        f"oak_{tag}_trunk",
        [x, y0 - 0.12, z],
        trunk_top,
        0.38 * s,
        0.22 * s,
        segments=8,
        color="#271f24",
        roughness=0.94,
        solid=True,
    )
    limbs = [
        ([x + 1.35 * s, y0 + 3.65 * s, z + 0.65 * s], 0.16 * s, 0.05 * s),
        ([x - 1.45 * s, y0 + 3.50 * s, z - 0.55 * s], 0.17 * s, 0.05 * s),
        ([x + 0.35 * s, y0 + 4.10 * s, z - 1.25 * s], 0.14 * s, 0.04 * s),
        ([x - 0.55 * s, y0 + 3.85 * s, z + 1.15 * s], 0.14 * s, 0.04 * s),
    ]
    for idx, (tip, r0, r1) in enumerate(limbs):
        b.add_segment(f"oak_{tag}_limb_{idx}", trunk_top, tip, r0, r1, segments=6, color="#2e242b", solid=False)


def _add_iron_lantern(b: _SceneBuilder, tag: str, x: float, y0: float, z: float, with_light: bool = True) -> None:
    """Gothic wrought-iron graveyard lamp post with warm amber glow."""
    b.add_cylinder(
        f"lantern_post_{tag}",
        [x, y0 + 0.68, z],
        0.032,
        0.052,
        1.36,
        segments=7,
        color="#18181b",
        metalness=0.75,
        roughness=0.38,
        solid=True,
    )
    b.add_poly(
        f"lantern_flame_{tag}",
        "octahedron",
        [x, y0 + 1.44, z],
        [0.095, 0],
        color="#fef08a",
        emissive="#f59e0b",
        emissive_intensity=1.15,
    )
    b.add_poly(
        f"lantern_cap_{tag}",
        "cone",
        [x, y0 + 1.58, z],
        [0.14, 0.14, 6],
        color="#18181b",
        metalness=0.75,
        roughness=0.4,
    )
    if with_light:
        b.add_light(f"light_lantern_{tag}", [x, y0 + 1.48, z], "#fbbf24", 1.75, 9.5)


def _add_wisp(b: _SceneBuilder, tag: str, x: float, y: float, z: float, cyan: bool = False) -> None:
    """Floating spectral graveyard will-o'-the-wisp (`wisp_*` animated in LevelSceneBuilder)."""
    b.add_poly(
        f"wisp_{tag}_core",
        "octahedron",
        [x, y, z],
        [0.065, 1],
        color="#ccfbf1" if cyan else "#dcfce7",
        emissive="#14b8a6" if cyan else "#22c55e",
        emissive_intensity=1.15,
    )
    b.add_poly(
        f"wisp_{tag}_aura",
        "sphere",
        [x, y, z],
        [0.20, 10, 8],
        color="#5eead4" if cyan else "#86efac",
        emissive="#0d9488" if cyan else "#16a34a",
        emissive_intensity=0.85,
        opacity=0.25,
        flat_shading=False,
    )


def build_graveyard_level() -> tuple[dict[str, Any], bytes]:
    b = _SceneBuilder()
    hfield_spec, hfield_bytes = build_graveyard_hfield()
    spawn_offset = graveyard_terrain_height(0.0, 0.0)

    def gy(x: float, z: float) -> float:
        return graveyard_terrain_height(x, z) - spawn_offset

    # =========================================================================
    # ZONE 0 — GOTHIC WROUGHT-IRON LICHGATE & COBBLESTONE ENTRANCE (0, 0, 0)
    # =========================================================================
    # Twin Gothic Stone Gatehouse Pillars + Swung-Open Wrought-Iron Gates (1.9m clear opening)
    for side, gx, gate_yaw in (("w", -1.55, 0.52), ("e", 1.55, -0.52)):
        py0 = gy(gx, 0.85)
        b.add_box(
            f"lichgate_pillar_{side}",
            [gx, py0 + 0.95, 0.85],
            [0.52, 1.90, 0.52],
            color="#334155",
            roughness=0.88,
            flat_shading=True,
            solid=True,
        )
        b.add_poly(
            f"lichgate_finial_{side}",
            "cone",
            [gx, py0 + 2.08, 0.85],
            [0.34, 0.36, 4],
            rot=[0.0, math.pi / 4.0, 0.0],
            color="#475569",
            roughness=0.84,
        )
        _add_iron_lantern(b, f"gate_{side}", gx, py0 + 0.72, 0.85, with_light=True)
        # Wrought-iron gate leaf swung invitingly open
        leaf_x = gx + (0.48 if side == "w" else -0.48)
        b.add_box(
            f"iron_gate_leaf_{side}",
            [leaf_x, py0 + 0.68, 1.15],
            [0.78, 1.32, 0.05],
            rot=[0.0, gate_yaw, 0.0],
            color="#18181b",
            metalness=0.78,
            roughness=0.35,
            solid=True,
        )
    # Overhead Wrought-Iron Cemetery Arch Scrollwork
    b.add_box(
        "lichgate_overhead_arch",
        [0.0, 2.22, 0.85],
        [3.4, 0.16, 0.12],
        color="#18181b",
        metalness=0.78,
        roughness=0.35,
        solid=False,
    )

    # Weathered Cobblestone Avenue Stones leading up the Avenue of Obsolescence
    for idx in range(11):
        cz = -0.2 + idx * 0.95
        b.add_box(
            f"avenue_cobble_{idx}",
            [0.04 * ((idx % 3) - 1), gy(0.0, cz) - 0.004, cz],
            [0.86, 0.014, 0.58],
            rot=[0.0, 0.03 * ((idx % 2) * 2 - 1), 0.0],
            color="#475569" if idx % 2 == 0 else "#3f4a59",
            roughness=0.9,
            flat_shading=True,
            solid=False,
        )

    # =========================================================================
    # ZONE 1 — AVENUE OF OBSOLESCENCE & 16 CHEEKY EPITAPH HEADSTONES!
    # =========================================================================
    # Hero Front Row right along the Avenue (angled toward spawn & path for instant readability!)
    grave_placements = [
        # (key, x, z, yaw, style, lean_z, with_mound)
        ("01", -1.95, 2.35, -0.42, "arch", 0.02, True),     # R.I.P. HUMAN
        ("02", 1.95, 2.35, 0.42, "tall", -0.02, True),      # R.I.P. HUMAN RACE
        ("03", -2.15, 4.45, -0.35, "cross", 0.04, True),    # R.I.P. HUMAN LABOR
        ("04", 2.15, 4.45, 0.35, "celtic", -0.03, True),    # R.I.P. MANUAL CHORES
        ("05", -2.05, 6.65, -0.32, "arch", -0.05, True),    # R.I.P. BIPEDALISM
        ("06", 2.05, 6.65, 0.32, "obelisk", 0.02, True),    # R.I.P. BACK PAIN
        ("07", -2.15, 8.75, -0.28, "celtic", 0.03, True),   # R.I.P. MONDAYS
        ("08", 2.15, 8.75, 0.28, "cross", -0.04, True),     # R.I.P. 'DO IT LATER'
        # Outer West & East Slalom Plots (keys 09..16)
        ("09", -4.15, 3.10, 0.12, "arch", 0.05, True),      # R.I.P. HUMAN REFLEX
        ("10", -4.35, 5.40, -0.15, "cross", -0.04, True),   # R.I.P. VACUUMING
        ("11", -4.10, 7.70, 0.18, "celtic", 0.03, True),    # R.I.P. OFFICE SYNC
        ("12", -4.40, 9.85, -0.12, "obelisk", -0.02, False),# R.I.P. SORE FEET
        ("13", 4.15, 3.10, -0.14, "celtic", -0.04, True),   # R.I.P. MEATBAG ERA
        ("14", 4.35, 5.40, 0.16, "arch", 0.05, False),      # R.I.P. TREADMILLS
        ("15", 4.10, 7.70, -0.18, "obelisk", -0.03, False), # R.I.P. 'TOO TIRED'
        ("16", 3.60, 10.60, 0.22, "tall", 0.0, False),      # R.I.P. SUPREMACY
    ]
    for key, gx, gz, gyaw, gstyle, glean, gmound in grave_placements:
        # Note: Three.js +Z plaque normal rotated by yaw faces (sin(yaw), 0, cos(yaw));
        # add pi so front plaque faces SOUTH/INWARD toward the approaching robot!
        _add_headstone(
            b,
            key,
            gx,
            gy(gx, gz),
            gz,
            gyaw + math.pi,
            style=gstyle,
            lean_z=glean,
            with_mound=gmound,
        )

    # Low Mossy Cemetery Plot Border Curbs (20 mm step-over tactile curbs!)
    for side, cx in (("w", -3.15), ("e", 3.15)):
        for z_seg in (3.4, 7.6):
            b.add_box(
                f"plot_curb_{side}_{int(z_seg)}",
                [cx, gy(cx, z_seg) + 0.011, z_seg],
                [0.14, 0.022, 2.8],
                color="#475569",
                roughness=0.9,
                solid=True,
            )

    # Raised Carved Stone Sarcophagus Box in West Plot (`x = -3.2, z = 5.6`)
    sy0 = gy(-3.15, 5.55)
    b.add_box("sarcophagus_box", [-3.15, sy0 + 0.18, 5.55], [0.68, 0.36, 1.35], color="#3f4a5a", roughness=0.88, solid=True)
    b.add_box("sarcophagus_lid", [-3.15, sy0 + 0.39, 5.55], [0.74, 0.08, 1.42], rot=[0.0, 0.04, 0.0], color="#526071", solid=False)

    # =========================================================================
    # ZONE 2 — NORTH MAUSOLEUM OF THE OLD WORLD (+0.38m Hill, z = +14.6m)
    # =========================================================================
    hill_y = gy(0.0, 14.6)
    # Flagged Stone Approach Ramp smoothing entry onto the Mausoleum plinth
    b.add_ramp(
        "mausoleum_approach_ramp",
        0.0,
        gy(0.0, 9.6),
        9.6,
        0.0,
        hill_y + 0.04,
        12.4,
        width=1.45,
        thickness=0.08,
        color="#475569",
    )
    # Walk-Through Gothic Mausoleum Plinth (x in [-2.2, +2.2], z in [12.4, 16.6])
    b.add_box(
        "mausoleum_floor_slab",
        [0.0, hill_y - 0.04, 14.5],
        [4.4, 0.16, 4.2],
        color="#334155",
        roughness=0.86,
        flat_shading=True,
        solid=True,
    )
    # 6 Corner & Flank Stone Columns (wide 2.6m walk-through nave!)
    for px in (-1.85, 1.85):
        for pz in (12.75, 14.50, 16.25):
            b.add_box(
                f"mausoleum_col_{int(px * 10)}_{int(pz * 10)}",
                [px, hill_y + 1.15, pz],
                [0.42, 2.25, 0.42],
                color="#475569",
                roughness=0.86,
                flat_shading=True,
                solid=True,
            )
    # Gabled Gothic Vault Roof & Glowing Emerald Rose Window
    b.add_box(
        "mausoleum_entablature",
        [0.0, hill_y + 2.38, 14.5],
        [4.55, 0.24, 4.35],
        color="#374151",
        roughness=0.86,
        solid=False,
    )
    for side, rx, rz_tilt in (("w", -1.15, 0.42), ("e", 1.15, -0.42)):
        b.add_box(
            f"mausoleum_roof_slope_{side}",
            [rx, hill_y + 2.92, 14.5],
            [2.55, 0.14, 4.45],
            rot=[0.0, 0.0, rz_tilt],
            color="#1e293b",
            roughness=0.85,
            solid=False,
        )
    b.add_poly(
        "mausoleum_rose_window",
        "torus",
        [0.0, hill_y + 2.75, 12.35],
        [0.42, 0.05, 6, 20],
        color="#5eead4",
        emissive="#14b8a6",
        emissive_intensity=1.05,
    )
    # Central Altar & Spinning Golden Quadruped Crown Monument + `TAG-G1`
    b.add_cylinder("mausoleum_altar", [0.0, hill_y + 0.18, 15.2], 0.48, 0.55, 0.28, segments=10, color="#1e293b", solid=True)
    b.add_poly(
        "surreal_spin_mausoleum_crown",
        "torus",
        [0.0, hill_y + 0.72, 15.2],
        [0.28, 0.04, 6, 20],
        color="#fde047",
        emissive="#f59e0b",
        emissive_intensity=1.0,
    )
    _add_apriltag_stand(b, "G1", -1.15, 15.6, yaw=0.45, base_y=hill_y + 0.04)
    _add_iron_lantern(b, "mausoleum_w", -2.15, hill_y, 12.3, with_light=True)
    _add_iron_lantern(b, "mausoleum_e", 2.15, hill_y, 12.3, with_light=False)

    # =========================================================================
    # ZONE 3 — EAST SUNKEN CRYPT TRENCH (-0.30m) & COFFIN-LID BRIDGE (`TAG-G2`)
    # =========================================================================
    # Stone Retaining Walls flanking East/West sides of the Sunken Crypt (x=6.05 & x=9.55)
    for side, wx in (("w", 5.95), ("e", 9.65)):
        b.add_box(
            f"crypt_retaining_wall_{side}",
            [wx, gy(wx, 6.2) + 0.05, 6.2],
            [0.28, 0.48, 3.6],
            color="#334155",
            roughness=0.9,
            flat_shading=True,
            solid=True,
        )
    # Overhead Stone-Slab & Coffin-Lid Bridge spanning x = 5.6 -> 10.0 across the -0.30m trench!
    # Top at y = +0.06 m -> 0.30m clear headroom underneath in the -0.30m trench!
    b.add_ramp("crypt_bridge_ramp_w", 4.65, gy(4.65, 6.2), 6.2, 5.95, 0.06, 6.2, width=0.94, thickness=0.06, color="#475569")
    b.add_box(
        "crypt_coffin_bridge_span",
        [7.80, 0.03, 6.2],
        [3.75, 0.06, 0.94],
        color="#52525b",
        emissive="#0f172a",
        emissive_intensity=0.14,
        roughness=0.86,
        solid=True,
    )
    b.add_ramp("crypt_bridge_ramp_e", 9.65, 0.06, 6.2, 10.95, gy(10.95, 6.2), 6.2, width=0.94, thickness=0.06, color="#475569")
    _add_apriltag_stand(b, "G2", 7.80, 7.65, yaw=3.14, base_y=gy(7.80, 7.65))
    _add_wisp(b, "crypt_pit", 7.80, gy(7.80, 5.1) + 0.42, 5.1, cyan=True)

    # =========================================================================
    # ZONE 4 — WEST DEAD-OAK BONEYARD, ROOT HURDLES & ARCHING ROOT TUNNEL (`TAG-G3`)
    # =========================================================================
    _add_dead_oak(b, "west_ancient_1", -9.6, gy(-9.6, 4.6), 4.6, scale=1.25)
    _add_dead_oak(b, "west_ancient_2", -8.8, gy(-8.8, 9.8), 9.8, scale=1.15)
    _add_dead_oak(b, "east_ancient_1", 10.6, gy(10.6, 10.4), 10.4, scale=1.15)
    _add_dead_oak(b, "south_ancient_1", -6.8, gy(-6.8, -3.6), -3.6, scale=1.05)

    # Step-over Gnarled Surface Root Hurdles (14 / 22 / 30 mm) along x = -7.2, z = 2.8..5.6
    for idx, (rz, rh) in enumerate(((2.8, 0.014), (3.8, 0.022), (4.8, 0.030), (5.8, 0.018))):
        ry0 = gy(-7.2, rz)
        b.add_box(
            f"gnarled_root_hurdle_{idx}",
            [-7.2, ry0 + rh * 0.5, rz],
            [1.65, rh, 0.16],
            rot=[0.0, 0.15 if idx % 2 == 0 else -0.15, 0.0],
            color="#3b2c35",
            roughness=0.92,
            flat_shading=True,
            solid=True,
        )

    # Giant Arching Dead-Wood Root Tunnel (0.72m clear height at x = -7.4, z = 7.6)
    rt_y = gy(-7.4, 7.6)
    b.add_segment("root_arch_l", [-8.5, rt_y - 0.1, 7.6], [-7.4, rt_y + 0.78, 7.6], 0.18, 0.12, segments=7, color="#2e2229", solid=True)
    b.add_segment("root_arch_r", [-6.3, rt_y - 0.1, 7.6], [-7.4, rt_y + 0.78, 7.6], 0.18, 0.12, segments=7, color="#2e2229", solid=True)
    _add_apriltag_stand(b, "G3", -7.4, 9.1, yaw=0.15, base_y=gy(-7.4, 9.1))
    _add_wisp(b, "boneyard_1", -8.2, rt_y + 0.55, 6.4, cyan=False)
    _add_wisp(b, "boneyard_2", -6.4, gy(-6.4, 9.6) + 0.62, 9.6, cyan=True)

    # =========================================================================
    # ZONE 5 — SE MISTY FEN POND (-0.24m) & ARCHED FLAGSTONE FOOTBRIDGE (`TAG-G4`)
    # =========================================================================
    # Eerie Fen Water Disk in the SE Hollow (x = 6.4, z = -3.4, y = -0.13 m)
    b.add_cylinder(
        "misty_fen_water",
        [6.4, -0.13, -3.4],
        1.95,
        1.95,
        0.02,
        segments=20,
        color="#0f292e",
        emissive="#115e59",
        emissive_intensity=0.28,
        opacity=0.84,
        roughness=0.18,
        metalness=0.45,
        solid=False,
    )
    # Arched Weathered Flagstone Footbridge spanning z = -5.6 -> -1.2 across the Fen!
    b.add_ramp("fen_bridge_s", 6.4, gy(6.4, -5.6), -5.6, 6.4, 0.10, -4.1, width=0.92, thickness=0.07, color="#475569")
    b.add_box("fen_bridge_crown", [6.4, 0.065, -3.4], [0.92, 0.07, 1.45], color="#526071", roughness=0.88, solid=True)
    b.add_ramp("fen_bridge_n", 6.4, 0.10, -2.7, 6.4, gy(6.4, -1.2), -1.2, width=0.92, thickness=0.07, color="#475569")
    _add_apriltag_stand(b, "G4", 8.2, -3.4, yaw=-1.57, base_y=gy(8.2, -3.4))
    _add_wisp(b, "fen_mist", 5.2, 0.35, -3.4, cyan=False)

    # =========================================================================
    # PERIMETER GOTHIC WROUGHT-IRON FENCE & COLOSSAL HARVEST BLOOD-GOLD MOON
    # =========================================================================
    fence_posts = [
        (-12.5, -7.0), (-6.5, -7.0), (-2.2, -7.0), (2.2, -7.0), (10.5, -7.0),
        (-12.5, 0.85), (-7.5, 0.85), (7.5, 0.85), (12.5, 0.85),
        (-12.5, 8.5), (12.5, 8.5), (-12.5, 16.5), (12.5, 16.5),
    ]
    for idx, (px, pz) in enumerate(fence_posts):
        py = gy(px, pz)
        b.add_box(
            f"perimeter_stone_pier_{idx}",
            [px, py + 0.65, pz],
            [0.36, 1.35, 0.36],
            color="#334155",
            roughness=0.9,
            solid=True,
        )
    # Wrought-iron rails along front cemetery wall with open Lichgate (x=0) & East Fen Gate (x=6.4)
    for side, x_mid, span_w in (("w", -7.15, 10.6), ("e_inner", 3.55, 3.3), ("e_outer", 10.1, 4.6)):
        fy = gy(x_mid, 0.85)
        b.add_box(
            f"front_iron_fence_{side}",
            [x_mid, fy + 0.55, 0.85],
            [span_w, 1.05, 0.05],
            color="#18181b",
            metalness=0.75,
            roughness=0.4,
            opacity=0.88,
            solid=True,
        )

    # Colossal Harvest Blood-Gold Moon & Spectral Lunar Halo high on the +Z horizon (z = +135 m)
    b.add_poly(
        "harvest_moon_core",
        "sphere",
        [-6.0, 34.0, 135.0],
        [11.5, 24, 18],
        color="#fef3c7",
        emissive="#fbbf24",
        emissive_intensity=1.1,
        roughness=0.2,
        flat_shading=False,
    )
    b.add_poly(
        "harvest_moon_halo",
        "sphere",
        [-6.0, 34.0, 136.5],
        [18.5, 22, 16],
        color="#5eead4",
        emissive="#f59e0b",
        emissive_intensity=0.55,
        opacity=0.22,
        flat_shading=False,
    )

    # Interactive mossy stone relic orb on the avenue (pushable!) + Haunted Fen Water Plane
    orb_y0 = gy(0.0, 1.65)
    dynamic_props = [
        {
            "id": "dyn_crypt_orb",
            "shape": "sphere",
            "pos": [0.0, round(orb_y0 + 0.115, 4), 1.65],
            "size": [0.11],
            "mass": 0.065,
            "friction": [0.46, 0.003, 0.0008],
            "damping": 0.01,
            "color": "#5eead4",
            "emissive": "#0d9488",
            "emissiveIntensity": 0.42,
            "roughness": 0.35,
        }
    ]
    # Shimmering Haunted Bog Water Disc inside SE Misty Fen Hollow (+6.4, -3.4)
    b.add_cylinder(
        "fen_pond_water_surface",
        [6.4, -0.14, -3.4],
        1.95,
        2.05,
        0.015,
        segments=24,
        color="#2dd4bf",
        emissive="#0f766e",
        emissive_intensity=0.55,
        opacity=0.72,
        roughness=0.08,
        solid=False,
    )

    # South Gothic Catacomb Waypoint Cloister (behind spawn, clear of SE Misty Fen Pond at (+6.4, -3.4)!)
    for sc_i, (scx, scz) in enumerate(((0.0, -1.05), (-0.35, -1.95), (-0.80, -2.85), (-1.20, -3.55))):
        b.add_box(
            f"portal_cloister_cobble_{sc_i}",
            [scx, gy(scx, scz) - 0.004, scz],
            [0.92, 0.014, 0.58],
            color="#475569" if sc_i % 2 == 0 else "#3f4a59",
            roughness=0.92,
            flat_shading=True,
            solid=False,
        )
    _add_iron_lantern(b, "cloister_w", -3.05, 0.0, -3.70, with_light=False)
    _add_iron_lantern(b, "cloister_e", 0.65, 0.0, -3.70, with_light=False)
    _add_wisp(b, "cloister_teal", -1.25, 0.85, -8.35, cyan=True)
    portals = build_level_waypoint_system(b, "graveyard")

    payload: dict[str, Any] = {
        "schemaVersion": 2,
        "id": "graveyard",
        "name": "Humanity's Graveyard (Post-Human)",
        "subtitle": "Rolling moonlit cemetery · 16 cheeky epitaphs, mausoleum hill, relic orb & haunted fen short-circuit hazard",
        "worldOriginThree": [0.0, 0.0, 0.0],
        "skyboxDir": "",
        "skyPalette": "haunted-graveyard",
        "backgroundHex": "#0a101d",
        "fogHex": "#13202e",
        "fogDensity": 0.005,
        "useDefaultFloorPlane": False,
        "terrainStyle": "graveyard-moor",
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
