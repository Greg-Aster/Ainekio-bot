#!/usr/bin/env python3
"""
Procedural Sunset Mesa — Non-Square Multi-Canyon & Sinkhole Extreme Proving Ground
(`canyon-sunset.level.json` + `canyon-sunset.hfield.bin`).

Design overview:
  - Sprawling, 100% non-square organic red-rock badlands peninsula & island network
    sculpted from curved polyline splines on a 54m x 54m (`161x161`) MuJoCo <hfield>
    (outer abyssal skirt drops below -9.2m and is triangle-culled in Three.js so
    there is zero square boundary from any camera angle).
  - Extreme vertical relief & hazards:
      * High Points: Sun-Spire Apex (+2.55 m), Faultline Needle (+1.62 m),
        Redwatch Crag (+1.38 m), Whispering Hoodoo Point (+0.82 m), Sun-Dial Butte (+0.68 m)
      * Walkable Low Point: Winding Serpent Wash Gorge (-1.48 m deep canyon belly)
      * Holes & Chasms to Fall In (-7.5 m to -9.5 m):
          - Devil's Kettle Sinkhole (-3.1, +3.8)
          - Sarlacc Funnel Pit (-6.8, -1.6)
          - Scorpion Crevasse & 24cm Open Gap (+7.9, +3.8)
          - Abyssal Eye Sinkhole (+5.6, +10.6)
          - Window Rim Sinkhole (-9.4, +13.4)
          - Twin-Abyss Canyon Chasms flanking Devil's Backbone
  - 6 Named Extreme Proving Ground Trails (completing any trail unlocks the
    achievement bearing that trail's name; Tier III-IV trails are intentionally
    brutal benchmarks for future high-clearance / dynamic-jump / RL robots):
      1. Serpent Wash Trail      (Tier I   · -1.48m Canyon Gorge Descent & Climb-Out)
      2. Sinkhole Rim Trail      (Tier II  · Open Sinkholes & Winding Slot Canyon)
      3. Devil's Backbone Trail  (Tier II  · Unfenced Narrow Chasm Fin Traverse)
      4. Talus Breaker Trail     (Tier III · Stepped Sandstone Ledges & Scree Climb)
      5. Scorpion Gap Trail      (Tier IV  · Crevasse & 24cm Open-Air Chasm Leap)
      6. Sun-Spire Summit Trail  (Tier IV  · +2.55m Steep Corkscrew Peak Ascent)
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
CENTER_Z = 8.0
HALF_X = 27.0
HALF_Z = 27.0
ABYSS_FLOOR_Y = -9.5

# Each node is (x, z, half_width_m, target_height_m)
BADLANDS_SPLINES: list[list[tuple[float, float, float, float]]] = [
    # Central organic hub & South Natural Sandstone Arch / Mine Amphitheater around (0, 0) -> (0, -15.4)
    [
        (0.0, -15.4, 7.6, 0.0),
        (0.0, -9.2, 7.8, 0.0),
        (0.0, -3.4, 4.8, 0.0),
        (0.0, 0.0, 4.4, 0.0),
        (0.3, 3.8, 3.5, 0.04),
    ],
    # Trail 1 — Serpent Wash Peninsula & Deep Sunken Gorge (-1.48 m low point!)
    [
        (-1.4, -1.0, 3.1, -0.05),
        (-3.2, -2.6, 2.9, -0.45),
        (-5.8, -5.2, 3.0, -1.08),
        (-8.6, -7.2, 3.3, -1.48),
        (-11.6, -4.4, 2.9, -0.78),
        (-13.4, -0.6, 2.8, -0.10),
    ],
    # Serpent Wash outer canyon walls (curving high red-rock bluffs flanking the wash!)
    [
        (-5.4, -8.8, 1.5, 1.35),
        (-9.2, -10.4, 1.7, 1.75),
        (-13.2, -7.8, 1.6, 1.45),
        (-16.0, -3.2, 1.5, 1.15),
    ],
    # Trail 2 — Sinkhole Rim & Winding Red Slot Canyon Peninsula (+0.82 m overlook)
    [
        (-1.6, 1.6, 3.0, 0.04),
        (-4.6, 4.8, 2.9, 0.28),
        (-7.6, 7.8, 2.8, 0.48),
        (-9.6, 10.6, 3.0, 0.66),
        (-11.4, 12.8, 2.9, 0.82),
    ],
    # Trail 3 — Devil's Backbone Narrow Knife-Edge Fin -> Sun-Dial Island (+0.68 m)
    # Note narrow 0.44m half-width across z = 6..14 so cliffs plunge steeply on both sides!
    [
        (0.2, 4.4, 1.55, 0.05),
        (0.42, 7.2, 0.48, 0.14),
        (-0.36, 10.2, 0.46, 0.26),
        (0.38, 13.2, 0.50, 0.44),
        (0.4, 16.8, 2.85, 0.68),
    ],
    # Trail 4 — SE Talus Breaker Finger (+1.38 m Redwatch Crag)
    [
        (1.8, -1.2, 2.8, 0.02),
        (5.6, -3.8, 2.6, 0.48),
        (8.8, -5.8, 2.5, 0.92),
        (11.8, -7.4, 2.7, 1.38),
    ],
    # Trail 5 — Scorpion Gap West Approach & East Faultline Needle (+1.62 m)
    # Deliberately split into TWO separate peninsulas separated by Scorpion Crevasse at x ~ 7.9!
    [
        (2.0, 1.8, 2.6, 0.08),
        (4.6, 2.95, 2.2, 0.42),
        (6.15, 3.62, 1.35, 0.72),
    ],
    [
        (9.65, 4.15, 1.35, 0.88),
        (11.4, 4.5, 2.2, 1.28),
        (13.2, 4.8, 2.6, 1.62),
    ],
    # Trail 6 — Sun-Spire Summit Corkscrew Ridge (+2.55 m Extreme High Point!)
    [
        (2.4, 4.8, 2.5, 0.14),
        (5.4, 7.4, 2.3, 0.58),
        (8.8, 9.2, 2.1, 1.08),
        (12.4, 13.4, 1.95, 1.82),
        (9.6, 17.8, 2.55, 2.55),
    ],
]

# Open Sinkholes & Funnel Pits: (cx, cz, radius_m, depth_drop_m, rim_steepness)
SINKHOLES: list[tuple[float, float, float, float, float]] = [
    (-3.05, 3.85, 1.22, 8.4, 3.6),   # Devil's Kettle Sinkhole (sheer hole near crossroads!)
    (-6.75, -1.55, 1.55, 7.8, 2.1),  # Sarlacc Funnel Pit (treacherous sloped funnel!)
    (5.55, 10.65, 1.30, 8.6, 3.4),   # Abyssal Eye Sinkhole (inside Sun-Spire loop!)
    (-9.45, 13.45, 1.08, 8.2, 3.8),  # Window Rim Sinkhole (beside Hoodoo Point!)
]


def _seg_projection(
    px: float,
    pz: float,
    ax: float,
    az: float,
    bx: float,
    bz: float,
) -> tuple[float, float]:
    """Returns (distance_to_segment, t_param_0_to_1)."""
    vx, vz = bx - ax, bz - az
    len_sq = vx * vx + vz * vz
    if len_sq < 1e-9:
        return math.hypot(px - ax, pz - az), 0.0
    t = max(0.0, min(1.0, ((px - ax) * vx + (pz - az) * vz) / len_sq))
    proj_x = ax + t * vx
    proj_z = az + t * vz
    return math.hypot(px - proj_x, pz - proj_z), t


def canyon_terrain_height(x: float, z: float) -> float:
    """
    Continuous, 100% non-square red-rock badlands heightfield y = h(x, z)
    with branching peninsulas, winding -1.48m canyon wash, +2.55m mountain spire,
    and sheer open sinkholes & crevasses to fall into.
    """
    # Organic multi-harmonic cliff-edge warp so NO cliff ever forms a straight line
    warp = (
        0.52 * math.sin(x * 0.63 + z * 0.41)
        + 0.31 * math.cos(x * 1.17 - z * 0.89)
        + 0.16 * math.sin(x * 2.1 - z * 1.7)
    )

    best_support = 0.0
    weighted_h = 0.0
    weight_sum = 0.0

    for poly in BADLANDS_SPLINES:
        for i in range(len(poly) - 1):
            ax, az, aw, ah = poly[i]
            bx, bz, bw, bh = poly[i + 1]
            dist, t = _seg_projection(x, z, ax, az, bx, bz)
            local_w = aw + t * (bw - aw)
            local_h = ah + t * (bh - ah)
            # Keep narrow Devil's Backbone fin crisp while warping broader cliffs organically
            w_eff = local_w + (0.09 if local_w < 0.7 else 0.42) * warp
            feather = 0.55 if local_w < 0.7 else 1.28
            over = max(0.0, dist - max(0.28, w_eff))
            sup = math.exp(-((over / feather) ** 2.4))
            if sup > best_support:
                best_support = sup
            if sup > 1e-4:
                w_k = sup ** 3
                weighted_h += local_h * w_k
                weight_sum += w_k

    if best_support < 0.003:
        return ABYSS_FLOOR_Y

    surface_h = weighted_h / max(1e-6, weight_sum)

    # Keep spawn circle (0, 0), south sandstone waypoint amphitheater (0, -9.15), and boulder rest pad (-1.85, 2.35) crisp & level
    d_spawn = math.hypot(x, z)
    spawn_keep = min(1.0, max(0.0, (d_spawn - 1.15) / 1.15))
    d_wp_amp = math.hypot(x - 0.0, z - (-9.15))
    wp_amp_flat = math.exp(-((max(0.0, d_wp_amp - 5.65) / 0.85) ** 2)) if z < -3.3 else 0.0
    surface_h *= 1.0 - wp_amp_flat
    wp_dx = max(0.0, abs(x) - 7.0)
    wp_dz = max(0.0, -15.4 - z, z - (-3.2))
    wp_keep = min(1.0, math.hypot(wp_dx, wp_dz) / 1.1)
    d_boulder_pad = math.hypot(x - (-1.85), z - 2.35)
    boulder_keep = min(1.0, max(0.0, (d_boulder_pad - 0.52) / 0.35))

    # Natural slickrock strata undulation & erosion ripples across the trails
    rock_ripple = (
        0.075 * math.sin(x * 0.72 + 0.4) * math.cos(z * 0.64 - 0.3)
        + 0.038 * math.cos(x * 1.55 - z * 1.32)
    ) * spawn_keep * boulder_keep * wp_keep

    surface_h += rock_ripple

    # Blend smoothly into the -9.5m canyon abyss off every cliff rim
    h = ABYSS_FLOOR_Y * (1.0 - best_support) + surface_h * best_support

    # Punch open Sinkholes & Funnel Pits straight down into the earth!
    for sx, sz, srad, sdrop, steep in SINKHOLES:
        # Organic non-circular sinkhole rim perturbation
        ang = math.atan2(z - sz, x - sx)
        rad_warped = srad * (1.0 + 0.14 * math.sin(ang * 3.0 + sx) + 0.08 * math.cos(ang * 5.0 - sz))
        r_norm = math.hypot(x - sx, z - sz) / max(0.2, rad_warped)
        if r_norm < 1.35:
            pit = math.exp(-(r_norm ** steep))
            # Subtle raised sandstone lip around sinkhole rim (except Sarlacc funnel which slopes inward!)
            lip = (0.06 * math.exp(-(((r_norm - 1.08) / 0.14) ** 2)) if steep > 2.5 else 0.0) * boulder_keep
            h = h - sdrop * pit + lip

    # Carve the deep diagonal Scorpion Crevasse chasm across (7.90, 3.88) underneath the 24cm jump lips!
    crev_dx = x - 7.90
    crev_dz = z - 3.88
    crev_along = crev_dx * 0.988 + crev_dz * 0.154
    crev_perp = -crev_dx * 0.154 + crev_dz * 0.988
    if abs(crev_along) < 0.95 and abs(crev_perp) < 3.4:
        crev_profile = math.exp(-((abs(crev_along) / 0.62) ** 4.0)) * math.exp(-((abs(crev_perp) / 2.8) ** 3.0))
        h -= 9.4 * crev_profile

    return float(max(ABYSS_FLOOR_Y, h))


def build_canyon_hfield() -> tuple[dict[str, Any], bytes]:
    """161x161 high-res MuJoCo heightfield covering 54m x 54m non-square badlands."""
    nrow = 161  # MuJoCo +Y (= Three +X)
    ncol = 161  # MuJoCo +X (= Three +Z)

    xs = np.linspace(CENTER_X - HALF_X, CENTER_X + HALF_X, nrow, dtype=np.float64)
    zs = np.linspace(CENTER_Z - HALF_Z, CENTER_Z + HALF_Z, ncol, dtype=np.float64)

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
        "sizeMj": [round(HALF_Z, 5), round(HALF_X, 5), round(elev, 5), 3.0],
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
        cy = base_y + height * y_frac + seg_h * 0.5 - 0.12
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
    b.add_poly(
        f"hoodoo_{tag}_cap",
        "dodecahedron",
        [x, base_y + height * 0.90, z],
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
        [x, base_y + h * 0.5 - 0.08, z],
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
            [px, base_y + 0.30, pz],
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
        [x, base_y + 0.50, z],
        [0.66, 0.40, 0.04],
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
            [fx, base_y + 0.50, fz],
            [0.60, 0.36, 0.005],
            rot=[0.0, ry, 0.0],
            color="#ffffff",
            emissive="#ffffff",
            emissive_intensity=0.22,
            roughness=0.55,
            solid=False,
        )


def _add_trail_cairn(
    b: _SceneBuilder,
    tag: str,
    x: float,
    base_y: float,
    z: float,
    beacon_color: str,
    *,
    is_summit: bool = False,
) -> None:
    """Stacked sandstone trail cairn + glowing crystal marker for trail waypoints & summits."""
    scale_m = 1.45 if is_summit else 1.0
    for idx, (ry_off, rad, col) in enumerate(
        [(0.06, 0.17, "#9e3f26"), (0.19, 0.13, "#c45a31"), (0.30, 0.095, "#de8146")]
    ):
        b.add_poly(
            f"cairn_stone_{tag}_{idx}",
            "dodecahedron",
            [x, base_y + ry_off * scale_m, z],
            [rad * scale_m, 0],
            scale=[1.15, 0.62, 1.05],
            color=col,
            roughness=0.88,
            flat_shading=True,
        )
    b.add_poly(
        f"surreal_float_cairn_{tag}",
        "octahedron",
        [x, base_y + (0.48 if not is_summit else 0.72), z],
        [0.08 if not is_summit else 0.15, 0],
        scale=[0.85, 1.45, 0.85],
        color=beacon_color,
        emissive=beacon_color,
        emissive_intensity=1.05,
        roughness=0.2,
    )
    if is_summit:
        b.add_poly(
            f"cairn_ring_{tag}",
            "torus",
            [x, base_y + 0.03, z],
            [0.62, 0.025, 6, 24],
            rot=[math.pi / 2.0, 0.0, 0.0],
            color=beacon_color,
            emissive=beacon_color,
            emissive_intensity=0.85,
        )


def _add_organic_rock_outcrop(
    b: _SceneBuilder,
    tag: str,
    x: float,
    base_y: float,
    z: float,
    rx: float,
    ry: float,
    rz: float,
    yaw: float = 0.0,
    color: str = "#b5492a",
    *,
    solid: bool = True,
) -> None:
    """Faceted non-rectangular sandstone boulder / cliff buttress."""
    b.add_poly(
        f"outcrop_{tag}",
        "dodecahedron",
        [x, base_y + ry * 0.35, z],
        [1.0, 0],
        rot=[0.08, yaw, -0.05],
        scale=[rx, ry, rz],
        color=color,
        emissive="#3b130c",
        emissive_intensity=0.12,
        roughness=0.9,
        flat_shading=True,
    )
    if solid:
        b.add_cylinder(
            f"outcrop_col_{tag}",
            [x, base_y + ry * 0.38, z],
            min(rx, rz) * 0.78,
            min(rx, rz) * 0.85,
            ry * 0.85,
            segments=8,
            solid=True,
            visual=False,
        )


def build_canyon_sunset_level() -> tuple[dict[str, Any], bytes]:
    b = _SceneBuilder()
    hfield_spec, hfield_bytes = build_canyon_hfield()
    spawn_offset = canyon_terrain_height(0.0, 0.0)

    def gy(x: float, z: float) -> float:
        return canyon_terrain_height(x, z) - spawn_offset

    # =========================================================================
    # STAGING SADDLE (0, 0, 0) & TRAILHEAD CROSSROADS
    # =========================================================================
    for idx, ang in enumerate([0.0, 1.05, 2.1, 3.14, 4.2, 5.25]):
        rx = math.cos(ang) * 0.85
        rz = math.sin(ang) * 0.85
        b.add_poly(
            f"spawn_compass_stone_{idx}",
            "dodecahedron",
            [rx, gy(rx, rz) - 0.01, rz],
            [0.24, 0],
            scale=[1.2, 0.12, 1.0],
            color="#d97b43" if idx % 2 == 0 else "#b8522d",
            roughness=0.88,
            flat_shading=True,
        )
    b.add_cylinder("overlook_lantern_post", [1.35, gy(1.35, 1.15) + 0.28, 1.15], 0.025, 0.032, 0.56, segments=7, color="#334155")
    b.add_poly(
        "overlook_lantern_globe",
        "octahedron",
        [1.35, gy(1.35, 1.15) + 0.60, 1.15],
        [0.075, 0],
        color="#fef08a",
        emissive="#f59e0b",
        emissive_intensity=1.1,
    )
    b.add_light("light_lantern_overlook", [1.35, 0.85, 1.15], "#fbbf24", 1.85, 11.0)
    _add_apriltag_stand(b, "C0", -1.35, 0.65, yaw=0.45, base_y=gy(-1.35, 0.65))

    # =========================================================================
    # TRAIL 1 — SERPENT WASH TRAIL (Tier I · -1.48 m Deep Canyon Gorge & Climb-Out)
    # =========================================================================
    _add_trail_signpost(b, "canyon_sign_serpent", -2.15, gy(-2.15, -1.25), -1.25, yaw=2.35)
    _add_trail_cairn(b, "serpent_wp1", -3.4, gy(-3.4, -2.8), -2.8, "#38bdf8")
    _add_trail_cairn(b, "serpent_lowpoint", -8.6, gy(-8.6, -7.2), -7.2, "#38bdf8")
    _add_trail_cairn(b, "serpent_finish", -13.4, gy(-13.4, -0.6), -0.6, "#38bdf8", is_summit=True)

    # River-smoothed boulders & fallen petrified trunk archway spanning the -1.48m wash belly
    for idx, (cx, cz, cr) in enumerate(
        [(-4.6, -4.1, 0.18), (-6.8, -6.1, 0.22), (-9.8, -6.6, 0.20), (-11.2, -4.9, 0.17)]
    ):
        b.add_poly(
            f"wash_cobble_{idx}",
            "dodecahedron",
            [cx, gy(cx, cz) + 0.02, cz],
            [cr, 0],
            scale=[1.35, 0.32, 1.1],
            color="#8c5843",
            roughness=0.9,
        )
    b.add_segment(
        "petrified_wash_arch",
        [-7.2, gy(-7.2, -8.8) + 0.35, -8.8],
        [-10.2, gy(-10.2, -5.6) + 1.15, -5.6],
        0.26,
        0.21,
        segments=9,
        color="#7c3f2c",
        emissive="#2b120c",
        emissive_intensity=0.12,
        roughness=0.86,
        solid=False,
    )
    # Organic canyon wall buttresses framing the deep wash
    for idx, (wx, wz, rx, ry_s, rz, yaw) in enumerate(
        [
            (-6.6, -8.6, 1.4, 2.8, 1.2, 0.4),
            (-9.6, -9.8, 1.6, 3.4, 1.3, -0.2),
            (-12.8, -7.4, 1.5, 2.9, 1.2, 0.7),
        ]
    ):
        _add_organic_rock_outcrop(b, f"serpent_bluff_{idx}", wx, gy(wx, wz), wz, rx, ry_s, rz, yaw, "#9e3b24")

    # =========================================================================
    # TRAIL 2 — SINKHOLE RIM TRAIL (Tier II · Devil's Kettle & Winding Slot Canyon)
    # =========================================================================
    _add_trail_signpost(b, "canyon_sign_sinkhole", -1.95, gy(-1.95, 1.85), 1.85, yaw=0.65)
    _add_trail_cairn(b, "sinkhole_wp1", -4.8, gy(-4.8, 5.0), 5.0, "#facc15")
    _add_trail_cairn(b, "sinkhole_wp2", -8.2, gy(-8.2, 8.6), 8.6, "#facc15")
    _add_trail_cairn(b, "sinkhole_finish", -11.4, gy(-11.4, 12.6), 12.6, "#facc15", is_summit=True)

    # Curved organic Red Slot Canyon walls flanking (-6.8.. -10.2, 6.8.. 10.8) — NO straight boxes!
    slot_buttresses = [
        (-6.2, 7.9, 0.85, 3.1, 1.05, 0.55),
        (-7.4, 9.5, 0.90, 3.5, 1.10, 0.72),
        (-8.9, 10.9, 0.85, 3.2, 1.00, 0.62),
        (-8.6, 6.5, 0.92, 3.3, 1.08, 0.58),
        (-9.9, 8.1, 0.88, 3.6, 1.12, 0.76),
        (-11.1, 9.7, 0.86, 3.0, 1.02, 0.64),
    ]
    for idx, (bx, bz, rx, ry_s, rz, yaw) in enumerate(slot_buttresses):
        _add_organic_rock_outcrop(
            b,
            f"slot_buttress_{idx}",
            bx,
            gy(bx, bz),
            bz,
            rx,
            ry_s,
            rz,
            yaw,
            "#a83e24" if idx % 2 == 0 else "#c2522e",
        )
    # High natural chockstone wedged between the slot canyon walls
    b.add_poly(
        "slot_chockstone",
        "dodecahedron",
        [-8.5, gy(-8.2, 8.6) + 1.65, 8.7],
        [0.85, 0],
        scale=[1.35, 0.55, 0.95],
        color="#d9753e",
        roughness=0.88,
    )
    _add_hoodoo_spire(b, "whispering_hoodoo_w", -12.6, gy(-12.6, 13.4), 13.4, 0.48, 3.2)

    # =========================================================================
    # TRAIL 3 — DEVIL'S BACKBONE TRAIL (Tier II-III · Unfenced Narrow Chasm Fin)
    # =========================================================================
    _add_trail_signpost(b, "canyon_sign_backbone", 0.95, gy(0.95, 3.65), 3.65, yaw=-0.18)
    _add_trail_cairn(b, "backbone_wp1", 0.25, gy(0.25, 6.6), 6.6, "#2dd4bf")
    _add_trail_cairn(b, "backbone_finish", 0.4, gy(0.4, 16.8), 16.8, "#2dd4bf", is_summit=True)

    # Twin-Spire Sun-Dial Island Sanctuary at the far end of Devil's Backbone (0.4, 16.8)
    island_y = gy(0.4, 16.8)
    _add_hoodoo_spire(b, "island_twin_w", -1.45, gy(-1.45, 17.6), 17.6, 0.52, 3.6)
    _add_hoodoo_spire(b, "island_twin_e", 2.15, gy(2.15, 17.4), 17.4, 0.48, 3.3)
    b.add_poly(
        "surreal_spin_sun_ring",
        "torus",
        [0.4, island_y + 1.05, 17.6],
        [0.52, 0.045, 8, 28],
        color="#fde047",
        emissive="#f59e0b",
        emissive_intensity=0.95,
        metalness=0.65,
        roughness=0.2,
    )
    _add_apriltag_stand(b, "C2", -0.85, 16.2, yaw=0.35, base_y=gy(-0.85, 16.2))

    # =========================================================================
    # TRAIL 4 — TALUS BREAKER TRAIL (Tier III · Extreme Stepped Rock & Scree)
    # =========================================================================
    _add_trail_signpost(b, "canyon_sign_talus", 2.55, gy(2.55, -1.55), -1.55, yaw=-2.15)
    _add_trail_cairn(b, "talus_wp1", 5.6, gy(5.6, -3.8), -3.8, "#fb923c")
    _add_trail_cairn(b, "talus_finish", 11.8, gy(11.8, -7.4), -7.4, "#fb923c", is_summit=True)

    # Brutal stepped sandstone rock ledges (55mm -> 85mm -> 115mm) & angled boulder obstacles
    talus_steps = [
        (4.2, -2.85, 1.35, 0.055, 0.65, -0.56),
        (6.4, -4.35, 1.30, 0.085, 0.68, -0.52),
        (8.2, -5.45, 1.25, 0.105, 0.70, -0.60),
        (10.1, -6.50, 1.20, 0.118, 0.68, -0.54),
    ]
    for idx, (sx, sz, sw, sh, sd, syaw) in enumerate(talus_steps):
        sy0 = gy(sx, sz)
        b.add_box(
            f"talus_rock_ledge_{idx}",
            [sx, sy0 + sh * 0.5, sz],
            [sw, sh, sd],
            rot=[0.04, syaw, -0.05 if idx % 2 == 0 else 0.05],
            color="#c95b30" if idx % 2 == 0 else "#a84224",
            roughness=0.92,
            flat_shading=True,
            solid=True,
        )
    _add_hoodoo_spire(b, "redwatch_crag_spire", 13.1, gy(13.1, -8.1), -8.1, 0.55, 3.8)

    # =========================================================================
    # TRAIL 5 — SCORPION GAP TRAIL (Tier IV · Crevasse & 24cm Open Chasm Leap)
    # =========================================================================
    _add_trail_signpost(b, "canyon_sign_scorpion", 2.65, gy(2.65, 2.05), 2.05, yaw=-1.15)
    _add_trail_cairn(b, "scorpion_wp1", 6.2, gy(6.2, 3.55), 3.55, "#f43f5e")
    _add_trail_cairn(b, "scorpion_finish", 13.2, gy(13.2, 4.8), 4.8, "#f43f5e", is_summit=True)

    # Broken natural sandstone jump-ledges jutting toward each other across Scorpion Crevasse
    # West takeoff lip ends at x = 7.78 (y = +0.74m); East landing lip starts at x = 8.02 (y = +0.80m)
    # -> Exact 24 cm open-air chasm leap over the -8.5m Scorpion Crevasse!
    b.add_ramp(
        "scorpion_west_takeoff",
        5.85,
        gy(5.85, 3.55),
        3.55,
        7.48,
        0.74,
        3.82,
        width=0.92,
        thickness=0.16,
        color="#d96b38",
    )
    b.add_box(
        "scorpion_west_lip",
        [7.63, 0.66, 3.84],
        [0.30, 0.16, 0.88],
        rot=[0.0, -0.14, 0.0],
        color="#e08346",
        roughness=0.86,
        flat_shading=True,
        solid=True,
    )
    b.add_box(
        "scorpion_east_lip",
        [8.17, 0.72, 3.92],
        [0.30, 0.16, 0.90],
        rot=[0.0, -0.14, 0.0],
        color="#e08346",
        roughness=0.86,
        flat_shading=True,
        solid=True,
    )
    b.add_ramp(
        "scorpion_east_runout",
        8.32,
        0.80,
        3.95,
        9.85,
        gy(9.85, 4.18),
        4.18,
        width=0.95,
        thickness=0.16,
        color="#cf6032",
    )
    _add_hoodoo_spire(b, "faultline_needle", 14.5, gy(14.5, 5.1), 5.1, 0.58, 4.6)

    # =========================================================================
    # TRAIL 6 — SUN-SPIRE SUMMIT TRAIL (Tier IV · +2.55m Steep Corkscrew Peak)
    # =========================================================================
    _add_trail_signpost(b, "canyon_sign_sunspire", 3.45, gy(3.45, 5.55), 5.55, yaw=-0.75)
    _add_trail_cairn(b, "sunspire_wp1", 8.8, gy(8.8, 9.2), 9.2, "#c084fc")
    _add_trail_cairn(b, "sunspire_wp2", 12.4, gy(12.4, 13.4), 13.4, "#c084fc")
    _add_trail_cairn(b, "sunspire_finish", 9.6, gy(9.6, 17.8), 17.8, "#fde047", is_summit=True)

    # Towering Sun-Spire Crown Monolith & Golden Halo atop the +2.55m High Point
    apex_y = gy(9.6, 17.8)
    b.add_poly(
        "surreal_float_apex_crystal",
        "octahedron",
        [9.6, apex_y + 1.45, 18.6],
        [0.42, 0],
        scale=[0.75, 1.85, 0.75],
        color="#fef08a",
        emissive="#f59e0b",
        emissive_intensity=1.15,
        roughness=0.15,
    )
    b.add_poly(
        "surreal_spin_apex_halo",
        "torus",
        [9.6, apex_y + 1.45, 18.6],
        [0.92, 0.055, 8, 32],
        rot=[0.35, 0.2, 0.0],
        color="#fde047",
        emissive="#f97316",
        emissive_intensity=0.95,
    )
    _add_apriltag_stand(b, "C1", 10.4, 18.2, yaw=-0.65, base_y=gy(10.4, 18.2))

    # =========================================================================
    # SINKHOLE WARNING MARKERS, DESERT CACTI & COLOSSAL SURREAL CANYON VISTA
    # =========================================================================
    # Subtle weathered skull/rock markers beside Devil's Kettle & Sarlacc Funnel
    for idx, (mx, mz) in enumerate([(-2.05, 2.95), (-4.1, 4.4), (-5.3, -0.7), (4.6, 9.4)]):
        b.add_poly(
            f"hazard_marker_rock_{idx}",
            "octahedron",
            [mx, gy(mx, mz) + 0.14, mz],
            [0.14, 0],
            scale=[0.9, 1.35, 0.9],
            color="#ef4444",
            emissive="#991b1b",
            emissive_intensity=0.45,
            flat_shading=True,
        )

    for idx, (cx, cz, ch) in enumerate(
        [(-12.8, 1.8, 1.75), (-6.2, 3.8, 1.5), (4.4, -2.2, 1.85), (7.2, 8.2, 1.6), (-2.6, -2.4, 1.65)]
    ):
        _add_desert_cactus(b, f"badlands_{idx}", cx, gy(cx, cz), cz, ch)

    # Organic Faceted Distant Canyon Cathedrals, Arches & Spires around 360-degree horizon
    distant_cathedrals = [
        (-46.0, 64.0, 16.0, 36.0, 13.0, "#8c2f23", "#d96b38"),
        (50.0, 68.0, 18.0, 40.0, 14.0, "#7c2820", "#c95b30"),
        (-78.0, 36.0, 15.0, 30.0, 14.0, "#6e231e", "#b54b2a"),
        (82.0, 32.0, 16.0, 34.0, 14.0, "#752620", "#bf542e"),
        (-28.0, 104.0, 20.0, 46.0, 16.0, "#6b2122", "#c45632"),
        (34.0, 108.0, 22.0, 50.0, 16.0, "#631e22", "#bd4e2e"),
        (-70.0, -32.0, 18.0, 28.0, 14.0, "#5c2024", "#9e3e26"),
        (72.0, -30.0, 18.0, 30.0, 14.0, "#5c2024", "#9e3e26"),
    ]
    for idx, (bx, bz, rx, ry_s, rz, col_base, col_top) in enumerate(distant_cathedrals):
        b.add_poly(
            f"vista_cathedral_base_{idx}",
            "dodecahedron",
            [bx, -9.0 + ry_s * 0.36, bz],
            [1.0, 0],
            rot=[0.04, 0.35 * idx, -0.03],
            scale=[rx, ry_s * 0.65, rz],
            color=col_base,
            emissive="#2b0d12",
            emissive_intensity=0.18,
            roughness=0.92,
            flat_shading=True,
        )
        b.add_poly(
            f"vista_cathedral_crown_{idx}",
            "dodecahedron",
            [bx + 1.8 * math.sin(idx), -9.0 + ry_s * 0.80, bz],
            [1.0, 0],
            rot=[-0.03, 0.35 * idx + 0.4, 0.04],
            scale=[rx * 0.62, ry_s * 0.36, rz * 0.65],
            color=col_top,
            emissive="#451612",
            emissive_intensity=0.22,
            roughness=0.88,
            flat_shading=True,
        )

    # Colossal Distant Natural Canyon Arch framing the Setting Sun at z = +74 m
    for side, ax in (("l", -15.0), ("r", 15.0)):
        b.add_poly(
            f"grand_canyon_arch_pier_{side}",
            "dodecahedron",
            [ax, 4.5, 74.0],
            [1.0, 0],
            rot=[0.0, 0.2, -0.16 if side == "l" else 0.16],
            scale=[4.8, 16.0, 4.2],
            color="#993424",
            emissive="#3b1210",
            emissive_intensity=0.2,
            roughness=0.9,
            flat_shading=True,
        )
    b.add_poly(
        "grand_canyon_arch_span",
        "dodecahedron",
        [0.0, 18.2, 74.0],
        [1.0, 0],
        scale=[18.5, 2.8, 3.6],
        color="#cf5d32",
        emissive="#591c12",
        emissive_intensity=0.24,
        roughness=0.88,
        flat_shading=True,
    )

    # Blazing Setting Sun, Ringed Exoplanet & Levitating Canyon Monoliths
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
    for idx, (mx, my, mz, ms) in enumerate(
        [(-18.5, 6.8, 26.0, 1.8), (19.5, 8.5, 30.0, 2.1), (-9.5, 12.0, 44.0, 2.6), (13.5, 10.2, 40.0, 2.2)]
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

    # Interactive balanced sandstone boulder perched on a natural flat sandstone lip
    # beside Devil's Kettle Sinkhole (-1.85, 2.35 -> nudges NW into -3.05, 3.85!)
    rim_by = gy(-1.85, 2.35)
    b.add_cylinder(
        "boulder_perch_stone",
        [-1.85, rim_by + 0.015, 2.35],
        0.24,
        0.28,
        0.04,
        segments=7,
        color="#c25630",
        roughness=0.92,
        flat_shading=True,
        solid=True,
    )
    dynamic_props = [
        {
            "id": "dyn_canyon_boulder",
            "shape": "sphere",
            "pos": [-1.85, round(rim_by + 0.035 + 0.132, 4), 2.35],
            "size": [0.13],
            "mass": 0.095,
            "friction": [0.58, 0.004, 0.001],
            "damping": 0.018,
            "color": "#d9783e",
            "emissive": "#4a1d10",
            "emissiveIntensity": 0.18,
            "roughness": 0.88,
            "flatShading": True,
        }
    ]

    # South Canyon Natural Red-Rock Arches & Old West Mine-Shaft Adits (directly on sandstone behind spawn!)
    portals = build_level_waypoint_system(b, "canyon_sunset")

    payload: dict[str, Any] = {
        "schemaVersion": 2,
        "id": "canyon_sunset",
        "name": "Sunset Mesa (Extreme Proving Ground)",
        "subtitle": "Non-square badlands proving ground · 6 named trails, -1.5m canyon gorge, sinkholes, chasms & +2.55m Sun-Spire",
        "worldOriginThree": [0.0, 0.0, 0.0],
        "skyboxDir": "",
        "skyPalette": "canyon-sunset",
        "backgroundHex": "#2a1224",
        "fogHex": "#59283b",
        "fogDensity": 0.0024,
        "useDefaultFloorPlane": False,
        "terrainStyle": "canyon-mesa",
        "robotSpawnMj": [0.0, 0.0, 0.066],
        "primitives": b.primitives,
        "dynamicProps": dynamic_props,
        "glbInstances": [],
        "colliders": b.colliders,
        "hfield": hfield_spec,
        "lights": b.lights,
        "portals": portals,
        "water": {
            "y": -9.15,
            "size": 1600,
            "color": "#9a3412",
            "opacity": 0.86,
        },
    }
    return payload, hfield_bytes
