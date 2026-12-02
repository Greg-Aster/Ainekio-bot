#!/usr/bin/env python3
"""
Export self-contained static-web assets for Ainekio V3 (12-Servo Komatsu Option A-1 DS3225 PRO)
into apps/simulator.ainek.io/public/:

  1. public/assets/robots/ainekio-v3.glb            — Rigged 4-bar Komatsu CAD from v3-2.blend (scene 'v3')
  2. public/sim/ainekio-v3-locomotion.xml           — Authoritative closed-chain 4-bar MuJoCo XML
  3. public/sim/v3-physics-config.json              — Exact V3 kinematics, joints, linkage & DS3225 PRO specs
  4. public/sim/policies/v3-neural-gait.{json,bin}  — Production v3-microduck-p4 ONNX policy (<1e-5 parity)
  5. public/sim/policies/v3-neural-pose.{json,bin}  — Production neural_pose_v3 ONNX policy (<1e-5 parity)
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

AINEKIO_ROOT = Path("/home/greggles/Ainekio")
SIM_ROOT = Path("/home/greggles/Ainekio/apps/simulator")
BLENDER_BIN = Path("/home/greggles/blender-5.2.2-linux-x64/blender")
BLEND_FILE = AINEKIO_ROOT / "Slave/hardware/v2-12servo/v3-2.blend"
GLTF_TRANSFORM = Path("/home/greggles/Merkin/node_modules/.bin/gltf-transform")
V3_GEOMETRY_JSON = AINEKIO_ROOT / "Slave/software/models/v3-12servo/geometry.json"
V3_LEGS_ORDER = ("rear_left", "rear_right", "front_left", "front_right")

V3_GAIT_DIR = AINEKIO_ROOT / "build/neural-gait/v3-microduck-p4"
V3_POSE_DIR = AINEKIO_ROOT / "experiments/freestyle/artifacts/neural_pose_v3"
SH_Z_ROBOT_MM = 140.0  # Torso origin in MuJoCo sits at shoulder axis height z=140 mm


BLENDER_EXPORT_V3_SCRIPT = r"""
import json, math, os, sys, tempfile
from pathlib import Path
import bpy, bmesh, mathutils

raw_glb_path = Path(sys.argv[sys.argv.index("--") + 1])
geo_json_path = Path(sys.argv[sys.argv.index("--") + 2])
report_path = Path(sys.argv[sys.argv.index("--") + 3])

geo = json.loads(geo_json_path.read_text(encoding="utf-8"))
SH_Z_ROBOT_MM = 140.0
V3_LEGS_ORDER = ("rear_left", "rear_right", "front_left", "front_right")

sc = bpy.data.scenes["v3"]
if bpy.context.window is not None:
    bpy.context.window.scene = sc
vl = sc.view_layers[0]
orig = sc.objects["V3 | Robot Origin"]

# Force all 4 legs to exact CAD neutral (h_deg=0, alpha_deg=0, theta_deg=0)
# while keeping active COPY_ROTATION constraints so all 4 legs' double-parallelogram
# ankle linkages align cleanly at CAD neutral.
for leg_key in ("RL", "RR", "FL", "FR"):
    for obj_name in (f"V3 | {leg_key} | Shoulder Origin", f"V3 | {leg_key} | Linkage Calculation"):
        obj = bpy.data.objects.get(obj_name)
        if obj is not None:
            for prop in ("h_deg", "alpha_deg", "theta_deg"):
                if prop in obj:
                    obj[prop] = 0.0
            obj.update_tag()
    for cname in (
        f"V3 | {leg_key} | Ankle Axis (F)",
        f"V3 | {leg_key} | AnkleLink - S1 Pivot",
        f"V3 | {leg_key} | AnkleLink - Knee Idler Axis (D)",
        f"V3 | {leg_key} | AnkleLink - K2 Pivot",
    ):
        co = bpy.data.objects.get(cname)
        if co is not None:
            for c in co.constraints:
                c.mute = False
            co.update_tag()

sc.frame_set(sc.frame_current)
vl.update()
deps = bpy.context.evaluated_depsgraph_get()
orig_eval = orig.evaluated_get(deps)
inv_orig = orig_eval.matrix_world.inverted()

# Record exact neutral robot-frame positions of optional ankle & double-parallelogram pivots
# plus any residual ankle rest-pitch offset so neutral crawler soles sit 100% flat on z=-40.93mm.
pivots = {}
ankle_level_rad = {}
for leg_key in ("RL", "RR", "FL", "FR"):
    leg_pivots = {}
    for pkey, pname in (
        ("ankle", f"V3 | {leg_key} | Ankle Axis (F)"),
        ("ankleS1", f"V3 | {leg_key} | AnkleLink - S1 Pivot"),
        ("ankleIdler", f"V3 | {leg_key} | AnkleLink - Knee Idler Axis (D)"),
        ("ankleK2", f"V3 | {leg_key} | AnkleLink - K2 Pivot"),
    ):
        po = bpy.data.objects.get(pname)
        if po is not None:
            m_rob = inv_orig @ po.evaluated_get(deps).matrix_world
            leg_pivots[pkey] = [float(v) for v in m_rob.translation]
    pivots[leg_key] = leg_pivots

    foot_obj = bpy.data.objects.get(f"V3 | {leg_key} | Komatsu - Sloped Split-Toe Crawler Foot")
    if foot_obj is not None and "ankle" in leg_pivots:
        fe = foot_obj.evaluated_get(deps)
        fm = fe.to_mesh()
        m_rob = inv_orig @ fe.matrix_world
        best_a = 0.0
        best_n = None
        for poly in fm.polygons:
            n = (m_rob.to_3x3() @ poly.normal).normalized()
            if n.z < -0.7 and poly.area > best_a:
                best_a = poly.area
                best_n = n
        fe.to_mesh_clear()
        if best_n is not None:
            pitch = math.atan2(float(best_n.x), float(-best_n.z))
            if abs(pitch) > math.radians(0.5):
                ankle_level_rad[f"V3_{leg_key}_Ankle"] = (pitch, leg_pivots["ankle"])

def collect_col_objs(lc, under_v3=False):
    if lc.exclude or lc.hide_viewport or lc.collection.hide_viewport:
        return set()
    now_v3 = under_v3 or (lc.name == "V3 | DSSERVO Robot")
    res = set()
    if now_v3:
        for o in lc.collection.objects:
            if not o.hide_viewport and not o.hide_render:
                res.add(o)
    for ch in lc.children:
        res |= collect_col_objs(ch, now_v3)
    return res

vis_objs = collect_col_objs(vl.layer_collection, False)

SKIP_TOKENS = (
    "board -", "radxa", "pca9685", "esp32", "lsm6ds3", "cd74hc4067",
    "battery -", "power -", "mini560", "hiletgo", "flex route", "circuit island",
    "screw", "hex nut", "m2.6", "m3x", "m3 ", "m2.5", "25t spline", "shim",
    "bearing 683zz", "presep_", "preartpass_", "preclip_", "prelapjoint_",
    "premid", "preouter", "prepod", "prerear", "preisogrid", "wire grommet",
    "msp2807_pcb", "msp2807_rear", "6-pin header",
)

def should_skip(name: str) -> bool:
    low = name.lower()
    return any(tok in low for tok in SKIP_TOKENS)

def classify_node(obj) -> str:
    chain = []
    cur = obj
    while cur is not None and cur != orig:
        chain.append(cur.name)
        cur = cur.parent
    for leg in ("RL", "RR", "FL", "FR"):
        if any(f"V3 | {leg} | Ankle Axis (F)" == n for n in chain):
            return f"V3_{leg}_Ankle"
        if obj.name == f"V3 | {leg} | Komatsu - Sloped Split-Toe Crawler Foot":
            return f"V3_{leg}_Ankle"
        if any(f"V3 | {leg} | AnkleLink - K2 Pivot" == n for n in chain):
            return f"V3_{leg}_AnkleK2"
        if any(f"V3 | {leg} | AnkleLink - Knee Idler Axis (D)" == n for n in chain):
            return f"V3_{leg}_AnkleIdler"
        if any(f"V3 | {leg} | AnkleLink - S1 Pivot" == n for n in chain):
            return f"V3_{leg}_AnkleS1"
        if any(f"V3 | {leg} | Knee Axis (D)" == n for n in chain):
            return f"V3_{leg}_Knee"
        if any(f"V3 | {leg} | Rod Input Axis (P)" == n for n in chain):
            return f"V3_{leg}_Rod"
        if any(f"V3 | {leg} | Carrier Axis (O)" == n for n in chain):
            return f"V3_{leg}_Carrier"
        if any(f"V3 | {leg} | Crank Axis (C)" == n for n in chain):
            return f"V3_{leg}_Crank"
        if any(f"V3 | {leg} | Shoulder Origin" == n for n in chain):
            return f"V3_{leg}_Shoulder"
    return "V3_RobotRoot"

M_CAD_TO_BL = mathutils.Matrix((
    ( 0.0,    0.001, 0.0,   0.0),
    (-0.001,  0.0,   0.0,   0.0),
    ( 0.0,    0.0,   0.001, 0.0),
    ( 0.0,    0.0,   0.0,   1.0),
))

def cad_pt_to_bl_m(pt_mm) -> mathutils.Vector:
    return mathutils.Vector((float(pt_mm[1]) * 1e-3, -float(pt_mm[0]) * 1e-3, float(pt_mm[2]) * 1e-3))

exp_sc = bpy.data.scenes.new("V3_GLTF_Export")
exp_col = exp_sc.collection

def make_empty(name: str, loc_bl, parent=None):
    e = bpy.data.objects.new(name, None)
    e.empty_display_type = "PLAIN_AXES"
    e.empty_display_size = 0.01
    e.location = loc_bl
    if parent is not None:
        e.parent = parent
    exp_col.objects.link(e)
    return e

robot_root = make_empty("V3_RobotRoot", mathutils.Vector((0.0, 0.0, 0.0)), None)
node_objs = {"V3_RobotRoot": robot_root}
node_origin_body_mm = {"V3_RobotRoot": mathutils.Vector((0.0, 0.0, 0.0))}

lk = geo["linkage_mm"]
L_crk = float(lk["crank"])
t0 = float(lk["theta_zero_rad"])

for phys_name in V3_LEGS_ORDER:
    lg = geo["legs"][phys_name]
    cad_leg = lg["cad_leg"]
    leg_pivots = pivots.get(cad_leg, {})
    sh_rob = lg["shoulder_in_robot_mm"]
    sh_body = mathutils.Vector((float(sh_rob[0]), float(sh_rob[1]), float(sh_rob[2]) - SH_Z_ROBOT_MM))
    car_sh = mathutils.Vector([float(x) for x in lg["carrier_in_shoulder_mm"]])
    crk_sh = mathutils.Vector([float(x) for x in lg["crank_in_shoulder_mm"]])
    knee_sh = mathutils.Vector([float(x) for x in lg["knee_neutral_in_shoulder_mm"]])
    rod_sh = mathutils.Vector((crk_sh.x + L_crk * math.cos(t0), crk_sh.y, crk_sh.z + L_crk * math.sin(t0)))

    if "ankle" in leg_pivots:
        ank_body = mathutils.Vector((float(leg_pivots["ankle"][0]), float(leg_pivots["ankle"][1]), float(leg_pivots["ankle"][2]) - SH_Z_ROBOT_MM))
        ank_in_knee_body = ank_body - (sh_body + knee_sh)
    else:
        ank_k = lg["ankle_pivot_in_knee_mm"]
        ky = math.radians(float(lg["knee_neutral_rot_y_deg"]))
        cy, sy = math.cos(ky), math.sin(ky)
        ank_in_knee_body = mathutils.Vector((cy * float(ank_k[0]) + sy * float(ank_k[2]), float(ank_k[1]), -sy * float(ank_k[0]) + cy * float(ank_k[2])))
        ank_body = sh_body + knee_sh + ank_in_knee_body

    sh_node = f"V3_{cad_leg}_Shoulder"
    car_node = f"V3_{cad_leg}_Carrier"
    crk_node = f"V3_{cad_leg}_Crank"
    knee_node = f"V3_{cad_leg}_Knee"
    rod_node = f"V3_{cad_leg}_Rod"
    ank_node = f"V3_{cad_leg}_Ankle"

    sh_empty = make_empty(sh_node, cad_pt_to_bl_m(sh_body), robot_root)
    car_empty = make_empty(car_node, cad_pt_to_bl_m(car_sh), sh_empty)
    crk_empty = make_empty(crk_node, cad_pt_to_bl_m(crk_sh), sh_empty)
    knee_empty = make_empty(knee_node, cad_pt_to_bl_m(knee_sh), sh_empty)
    rod_empty = make_empty(rod_node, cad_pt_to_bl_m(rod_sh), sh_empty)
    ank_empty = make_empty(ank_node, cad_pt_to_bl_m(ank_in_knee_body), knee_empty)

    node_objs[sh_node] = sh_empty
    node_objs[car_node] = car_empty
    node_objs[crk_node] = crk_empty
    node_objs[knee_node] = knee_empty
    node_objs[rod_node] = rod_empty
    node_objs[ank_node] = ank_empty

    node_origin_body_mm[sh_node] = sh_body
    node_origin_body_mm[car_node] = sh_body + car_sh
    node_origin_body_mm[crk_node] = sh_body + crk_sh
    node_origin_body_mm[knee_node] = sh_body + knee_sh
    node_origin_body_mm[rod_node] = sh_body + rod_sh
    node_origin_body_mm[ank_node] = ank_body

    if "ankleS1" in leg_pivots:
        s1_body = mathutils.Vector((float(leg_pivots["ankleS1"][0]), float(leg_pivots["ankleS1"][1]), float(leg_pivots["ankleS1"][2]) - SH_Z_ROBOT_MM))
        s1_node = f"V3_{cad_leg}_AnkleS1"
        node_objs[s1_node] = make_empty(s1_node, cad_pt_to_bl_m(s1_body - sh_body), sh_empty)
        node_origin_body_mm[s1_node] = s1_body
    if "ankleIdler" in leg_pivots:
        id_body = mathutils.Vector((float(leg_pivots["ankleIdler"][0]), float(leg_pivots["ankleIdler"][1]), float(leg_pivots["ankleIdler"][2]) - SH_Z_ROBOT_MM))
        id_node = f"V3_{cad_leg}_AnkleIdler"
        id_empty = make_empty(id_node, cad_pt_to_bl_m(id_body - (sh_body + knee_sh)), knee_empty)
        node_objs[id_node] = id_empty
        node_origin_body_mm[id_node] = id_body
        if "ankleK2" in leg_pivots:
            k2_body = mathutils.Vector((float(leg_pivots["ankleK2"][0]), float(leg_pivots["ankleK2"][1]), float(leg_pivots["ankleK2"][2]) - SH_Z_ROBOT_MM))
            k2_node = f"V3_{cad_leg}_AnkleK2"
            node_objs[k2_node] = make_empty(k2_node, cad_pt_to_bl_m(k2_body - id_body), id_empty)
            node_origin_body_mm[k2_node] = k2_body

mat_cache = {}
mat_counter = 0

def material_has_image_tex(mat) -> bool:
    if mat is None or not mat.use_nodes or not mat.node_tree:
        return False
    pnode = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if pnode is None or not pnode.inputs["Base Color"].is_linked:
        return False
    return any(n.type == "TEX_IMAGE" and getattr(n, "image", None) is not None for n in mat.node_tree.nodes)

def get_export_material(m) -> bpy.types.Material:
    global mat_counter
    key = f"mat::{m.name}" if m is not None else "__none__"
    if key in mat_cache:
        return mat_cache[key]

    if material_has_image_tex(m):
        out_m = bpy.data.materials.new(name=f"v3_tex_{mat_counter:03d}")
        mat_counter += 1
        out_m.use_nodes = True
        nt = out_m.node_tree
        nt.nodes.clear()
        out_n = nt.nodes.new("ShaderNodeOutputMaterial")
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])
        src_pnode = next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        bsdf.inputs["Metallic"].default_value = float(src_pnode.inputs["Metallic"].default_value)
        bsdf.inputs["Roughness"].default_value = float(src_pnode.inputs["Roughness"].default_value)
        src_tex = next(n for n in m.node_tree.nodes if n.type == "TEX_IMAGE" and n.image is not None)
        tex_n = nt.nodes.new("ShaderNodeTexImage")
        tex_n.image = src_tex.image
        nt.links.new(tex_n.outputs["Color"], bsdf.inputs["Base Color"])
        mat_cache[key] = out_m
        return out_m

    col = [0.085, 0.095, 0.108, 1.0]
    metal = 0.35
    rough = 0.48
    emissive = None
    if m is not None:
        col = [float(c) for c in m.diffuse_color[:4]]
        metal = float(m.metallic)
        rough = float(m.roughness)
        if m.use_nodes and m.node_tree:
            for n in m.node_tree.nodes:
                if n.type == "BSDF_PRINCIPLED":
                    bc = n.inputs["Base Color"].default_value
                    col = [float(bc[0]), float(bc[1]), float(bc[2]), 1.0]
                    metal = float(n.inputs["Metallic"].default_value)
                    rough = float(n.inputs["Roughness"].default_value)
                    if "Emission Color" in n.inputs and "Emission Strength" in n.inputs:
                        es = float(n.inputs["Emission Strength"].default_value)
                        if es > 0.01:
                            ec = n.inputs["Emission Color"].default_value
                            scale = min(1.0, es)
                            emissive = [
                                min(1.0, float(ec[0]) * scale),
                                min(1.0, float(ec[1]) * scale),
                                min(1.0, float(ec[2]) * scale),
                            ]
                    break
        low_m = m.name.lower()
        if "ws2812" in low_m and "emitter" in low_m:
            emissive = [0.96, 0.88, 0.58]
        elif "amber beacon" in low_m:
            emissive = [1.0, 0.38, 0.02]
        elif "cast gunmetal" in low_m:
            col = [0.13, 0.145, 0.165, 1.0]
            metal, rough = 0.58, 0.42
        elif "dark iron" in low_m:
            col = [0.055, 0.060, 0.068, 1.0]
            metal, rough = 0.40, 0.52
        elif "hazard black" in low_m or "black housing" in low_m:
            col = [0.022, 0.024, 0.028, 1.0]
            metal, rough = 0.05, 0.58

    out_m = bpy.data.materials.new(name=f"v3_mat_{mat_counter:03d}")
    mat_counter += 1
    out_m.use_nodes = True
    nt = out_m.node_tree
    nt.nodes.clear()
    out_n = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])
    bsdf.inputs["Base Color"].default_value = (col[0], col[1], col[2], 1.0)
    bsdf.inputs["Metallic"].default_value = metal
    bsdf.inputs["Roughness"].default_value = rough
    if emissive is not None:
        bsdf.inputs["Emission Color"].default_value = (emissive[0], emissive[1], emissive[2], 1.0)
        bsdf.inputs["Emission Strength"].default_value = 1.0
    out_m.diffuse_color = (col[0], col[1], col[2], 1.0)
    out_m.metallic = metal
    out_m.roughness = rough
    mat_cache[key] = out_m
    return out_m

buckets = {}
total_polys = 0
kept_parts = 0

for obj in sorted(vis_objs, key=lambda o: o.name):
    if obj.type != "MESH" or should_skip(obj.name):
        continue
    eval_obj = obj.evaluated_get(deps)
    tmp_mesh = bpy.data.meshes.new_from_object(eval_obj, preserve_all_data_layers=True, depsgraph=deps)
    if tmp_mesh is None or len(tmp_mesh.polygons) == 0:
        if tmp_mesh is not None:
            bpy.data.meshes.remove(tmp_mesh)
        continue

    node = classify_node(obj)
    if node not in node_objs:
        node = "V3_RobotRoot"
    origin_body = node_origin_body_mm[node]

    # Build 4x4 transform from object local -> V3 | Robot Origin (mm) -> optional ankle leveling -> node local (mm) -> Blender (m)
    m_rob = inv_orig @ eval_obj.matrix_world
    if node in ankle_level_rad:
        pitch, piv = ankle_level_rad[node]
        piv_v = mathutils.Vector((float(piv[0]), float(piv[1]), float(piv[2])))
        m_lvl = mathutils.Matrix.Translation(piv_v) @ mathutils.Matrix.Rotation(pitch, 4, "Y") @ mathutils.Matrix.Translation(-piv_v)
        m_rob = m_lvl @ m_rob
    t_to_node = mathutils.Matrix.Translation(mathutils.Vector((0.0, 0.0, -SH_Z_ROBOT_MM)) - origin_body)
    m_full = M_CAD_TO_BL @ t_to_node @ m_rob
    tmp_mesh.transform(m_full)
    if m_full.determinant() < 0:
        tmp_mesh.flip_normals()

    orig_slots = [ms.material for ms in obj.material_slots]
    skip_slot_indices = {
        i for i, sm in enumerate(orig_slots)
        if sm is not None and "komatsu chest screen" in sm.name.lower()
    }
    if not orig_slots and obj.active_material and "komatsu chest screen" in obj.active_material.name.lower():
        bpy.data.meshes.remove(tmp_mesh)
        continue

    mapped_mats = (
        [get_export_material(sm) for sm in orig_slots]
        if orig_slots
        else [get_export_material(obj.active_material)]
    )
    buckets.setdefault(node, []).append((obj.name, tmp_mesh, mapped_mats, skip_slot_indices))
    kept_parts += 1

for node, parts in sorted(buckets.items()):
    parent_obj = node_objs[node]
    bm_merged = bmesh.new()
    bm_merged.loops.layers.uv.new("UVMap")
    group_mats = []
    mat_to_slot = {}

    for orig_name, mdata, part_mats, skip_slots in parts:
        slot_remap = {}
        for i, emat in enumerate(part_mats):
            if i in skip_slots:
                continue
            if emat.name not in mat_to_slot:
                mat_to_slot[emat.name] = len(group_mats)
                group_mats.append(emat)
            slot_remap[i] = mat_to_slot[emat.name]

        bm_part = bmesh.new()
        bm_part.from_mesh(mdata)
        if skip_slots:
            del_faces = [f for f in bm_part.faces if int(f.material_index) in skip_slots]
            if del_faces:
                bmesh.ops.delete(bm_part, geom=del_faces, context="FACES")
        if len(bm_part.faces) == 0:
            bm_part.free()
            bpy.data.meshes.remove(mdata)
            continue

        uv_src = bm_part.loops.layers.uv.active
        if uv_src is None:
            uv_src = bm_part.loops.layers.uv.new("UVMap")
        elif uv_src.name != "UVMap":
            uv_dst = bm_part.loops.layers.uv.new("UVMap")
            for f in bm_part.faces:
                for l in f.loops:
                    l[uv_dst].uv = l[uv_src].uv
        for f in bm_part.faces:
            f.material_index = slot_remap.get(int(f.material_index), 0)

        tmp_part_mesh = bpy.data.meshes.new("_v3_bm_xfer")
        for gm in group_mats:
            tmp_part_mesh.materials.append(gm)
        bm_part.to_mesh(tmp_part_mesh)
        bm_part.free()
        bm_merged.from_mesh(tmp_part_mesh)
        bpy.data.meshes.remove(tmp_part_mesh)
        bpy.data.meshes.remove(mdata)

    if len(bm_merged.faces) == 0:
        bm_merged.free()
        continue
    bmesh.ops.triangulate(bm_merged, faces=bm_merged.faces[:])
    total_polys += len(bm_merged.faces)
    gname = f"geom_{node}"
    out_mesh = bpy.data.meshes.new(gname)
    for gm in group_mats:
        out_mesh.materials.append(gm)
    bm_merged.to_mesh(out_mesh)
    bm_merged.free()
    out_mesh.validate()
    out_mesh.update()

    g_obj = bpy.data.objects.new(gname, out_mesh)
    g_obj.parent = parent_obj
    exp_col.objects.link(g_obj)

# Add dedicated V3_FaceDisplay textured quad cleanly framed inside the Display Bezel aperture!
face_mat = bpy.data.materials.new(name="V3_FaceDisplay_Mat")
face_mat.use_nodes = True
face_mat.use_backface_culling = False
f_bsdf = next(n for n in face_mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
f_bsdf.inputs["Base Color"].default_value = (0.04, 0.06, 0.10, 1.0)
f_bsdf.inputs["Metallic"].default_value = 0.0
f_bsdf.inputs["Roughness"].default_value = 0.22

x_front = 195.0
hw_y = 26.0
z_mid = 133.7 - SH_Z_ROBOT_MM
hh_z = 13.9
f_verts_bl = [
    tuple(cad_pt_to_bl_m((x_front, -hw_y, z_mid + hh_z))),  # top-left (glTF u=0, v=0 -> Blender v=1)
    tuple(cad_pt_to_bl_m((x_front, +hw_y, z_mid + hh_z))),  # top-right (glTF u=1, v=0 -> Blender v=1)
    tuple(cad_pt_to_bl_m((x_front, +hw_y, z_mid - hh_z))),  # bot-right (glTF u=1, v=1 -> Blender v=0)
    tuple(cad_pt_to_bl_m((x_front, -hw_y, z_mid - hh_z))),  # bot-left (glTF u=0, v=1 -> Blender v=0)
]
f_faces = [(0, 3, 2), (0, 2, 1)]
f_uvs = {0: (0.0, 1.0), 1: (1.0, 1.0), 2: (1.0, 0.0), 3: (0.0, 0.0)}

f_mesh = bpy.data.meshes.new("V3_FaceDisplay")
f_mesh.from_pydata(f_verts_bl, [], f_faces)
f_mesh.materials.append(face_mat)
uv_layer = f_mesh.uv_layers.new(name="UVMap")
for poly in f_mesh.polygons:
    for li in poly.loop_indices:
        vi = f_mesh.loops[li].vertex_index
        uv_layer.data[li].uv = f_uvs[vi]
f_mesh.update()
f_obj = bpy.data.objects.new("V3_FaceDisplay", f_mesh)
f_obj.parent = robot_root
exp_col.objects.link(f_obj)

for other_sc in list(bpy.data.scenes):
    if other_sc != exp_sc:
        bpy.data.scenes.remove(other_sc)
exp_sc.view_layers[0].update()

raw_glb_path.parent.mkdir(parents=True, exist_ok=True)
bpy.ops.export_scene.gltf(
    filepath=str(raw_glb_path),
    export_format="GLB",
    export_yup=True,
    export_apply=False,
    export_texcoords=True,
    export_normals=True,
    export_materials="EXPORT",
)

report_path.write_text(json.dumps({
    "parts_count": kept_parts,
    "nodes": sorted(node_objs.keys()),
    "materials_count": len(mat_cache) + 1,
    "total_tris": total_polys,
}, indent=2), encoding="utf-8")
print(f"Exported raw V3 GLB ({kept_parts} CAD parts across {len(buckets)} nodes, {total_polys:,} tris)")
"""


def export_v3_glb(out_glb: Path, geo: dict[str, Any], blend_file: Path = BLEND_FILE) -> None:
    if not BLENDER_BIN.exists():
        raise FileNotFoundError(f"Missing Blender CLI: {BLENDER_BIN}")
    if not blend_file.exists():
        raise FileNotFoundError(f"Missing .blend file: {blend_file}")
    if not GLTF_TRANSFORM.exists():
        raise FileNotFoundError(f"Missing gltf-transform CLI: {GLTF_TRANSFORM}")

    with tempfile.TemporaryDirectory(prefix="v3-export-") as td:
        td_path = Path(td)
        export_script = td_path / "export_v3.py"
        geo_json = td_path / "v3_geo.json"
        raw_glb = td_path / "ainekio-v3-raw.glb"
        webp_glb = td_path / "ainekio-v3-webp.glb"
        report_json = td_path / "v3_report.json"
        export_script.write_text(BLENDER_EXPORT_V3_SCRIPT, encoding="utf-8")
        geo_json.write_text(json.dumps(geo), encoding="utf-8")

        print(f"Running read-only Blender background export for Scene 'v3' ({blend_file})...")
        res = subprocess.run(
            [
                str(BLENDER_BIN),
                "--background",
                "--python-exit-code",
                "1",
                "-y",
                str(blend_file),
                "-S",
                "v3",
                "--python",
                str(export_script),
                "--",
                str(raw_glb),
                str(geo_json),
                str(report_json),
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            print("=== BLENDER STDOUT ===\n", res.stdout[-4000:])
            print("=== BLENDER STDERR ===\n", res.stderr[-4000:])
            raise RuntimeError(f"Blender V3 export failed with exit code {res.returncode}")

        for line in res.stdout.splitlines():
            if "Exported raw V3 GLB" in line:
                print(f"  {line}")

        report = json.loads(report_json.read_text(encoding="utf-8"))
        print(f"  Raw GLB size: {raw_glb.stat().st_size / (1024 * 1024):.2f} MB; nodes: {len(report['nodes'])}")

        subprocess.run(
            [str(GLTF_TRANSFORM), "webp", str(raw_glb), str(webp_glb)],
            check=True,
        )
        out_glb.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [str(GLTF_TRANSFORM), "meshopt", str(webp_glb), str(out_glb)],
            check=True,
        )
        final_mb = out_glb.stat().st_size / (1024 * 1024)
        print(f"Exported Meshopt-compressed {out_glb} ({final_mb:.2f} MB)")


def _load_v3_ml_deps():
    if str(AINEKIO_ROOT) not in sys.path:
        sys.path.insert(0, str(AINEKIO_ROOT))
    if str(AINEKIO_ROOT / "Master") not in sys.path:
        sys.path.insert(0, str(AINEKIO_ROOT / "Master"))
    import mujoco
    import numpy as np
    import onnx
    from onnx import numpy_helper
    import onnxruntime as ort
    from gateway.neural_gait.v3_environment import (
        V3_JOINTS,
        V3_LEGS,
        V3_SERVO_EFFORT_NM,
        V3_SERVO_NO_LOAD_RAD_S,
        build_v3_xml,
    )
    from experiments.freestyle.neural_pose.v3_contract import (
        SLICE_GOAL,
        V3_CANONICAL_POSTURES_DEG,
        V3_CANONICAL_SUPPORT,
        V3_JOINT_HALF_DEG,
        V3_JOINT_HI_DEG,
        V3_JOINT_LO_DEG,
        V3_JOINT_MID_DEG,
        V3_POSE_FEATURES,
        V3_POSE_SAMPLES,
        V3_POSE_SCHEMA,
    )
    globals().update(locals())


def export_v3_mujoco_and_config(sim_dir: Path, geo: dict[str, Any]) -> None:
    _load_v3_ml_deps()
    xml = build_v3_xml(geo, floor=True)
    model = mujoco.MjModel.from_xml_string(xml)
    data = mujoco.MjData(model)
    mujoco.mj_forward(model, data)

    # Verify V3 stands cleanly in MuJoCo for 200 steps!
    for _ in range(200):
        mujoco.mj_step(model, data)
    settled_z = float(data.qpos[2])
    stand_z = float(geo["standing_shoulder_height_mm"]) * 1e-3
    print(f"  [MuJoCo V3 Stand Check] settled torso z = {settled_z:.4f} m (stand_z={stand_z:.4f} m, ncon={data.ncon})")
    if not (0.14 < settled_z < 0.22):
        raise RuntimeError(f"V3 failed MuJoCo stand check: z={settled_z:.4f} m")

    mujoco.mj_resetData(model, data)
    mujoco.mj_forward(model, data)

    qadr = [int(model.jnt_qposadr[model.joint(name).id]) for name in V3_JOINTS]
    vadr = [int(model.jnt_dofadr[model.joint(name).id]) for name in V3_JOINTS]
    foot_geoms = [f"{leg}_foot" for leg in V3_LEGS]
    foot_geom_ids = [int(model.geom(name).id) for name in foot_geoms]

    xml_path = sim_dir / "ainekio-v3-locomotion.xml"
    xml_path.write_text(xml, encoding="utf-8")

    cfg = {
        "schemaVersion": 1,
        "model": "v3-12servo",
        "geometryId": geo["geometry_id"],
        "physicsHz": 500,
        "controlHz": 50,
        "standingRootHeightM": round(stand_z, 6),
        "torqueNm": V3_SERVO_EFFORT_NM,
        "motorNoLoadSpeedRadS": V3_SERVO_NO_LOAD_RAD_S,
        "jointNames": list(V3_JOINTS),
        "referenceJointDeg": [0.0] * 12,
        "jointLimitsMinDeg": list(V3_JOINT_LO_DEG),
        "jointLimitsMaxDeg": list(V3_JOINT_HI_DEG),
        "initQpos": [round(float(v), 6) for v in data.qpos],
        "qadr": qadr,
        "vadr": vadr,
        "torsoBodyId": int(model.body("torso").id),
        "floorGeomId": int(model.geom("floor").id),
        "footGeoms": foot_geoms,
        "footGeomIds": foot_geom_ids,
        "gyroSensorAdr": int(model.sensor_adr[model.sensor("imu_gyro").id]),
        "accelSensorAdr": int(model.sensor_adr[model.sensor("imu_accel").id]),
        "linkageMm": geo["linkage_mm"],
        "legMechanics": geo.get("leg_mechanics"),
        "legs": {
            leg: {
                "cadLeg": geo["legs"][leg]["cad_leg"],
                "jointIds": geo["legs"][leg]["joint_ids"],
                "shoulderRollSign": geo["legs"][leg]["shoulder_roll_sign"],
                "shoulderInRobotMm": geo["legs"][leg]["shoulder_in_robot_mm"],
                "carrierInShoulderMm": geo["legs"][leg]["carrier_in_shoulder_mm"],
                "crankInShoulderMm": geo["legs"][leg]["crank_in_shoulder_mm"],
                "kneeNeutralInShoulderMm": geo["legs"][leg]["knee_neutral_in_shoulder_mm"],
                "kneeNeutralRotYDeg": geo["legs"][leg]["knee_neutral_rot_y_deg"],
                "betaZeroRad": geo["legs"][leg]["beta_zero_rad"],
                "gammaZeroRad": geo["legs"][leg]["gamma_zero_rad"],
                "soleCenterInKneeMm": geo["legs"][leg]["sole_center_in_knee_mm"],
                "soleCenterInRobotMm": geo["legs"][leg]["sole_center_in_robot_mm"],
                "anklePivotInKneeMm": geo["legs"][leg].get("ankle_pivot_in_knee_mm"),
            }
            for leg in V3_LEGS
        },
    }
    cfg_path = sim_dir / "v3-physics-config.json"
    cfg_path.write_text(json.dumps(cfg, separators=(",", ":")), encoding="utf-8")
    print(f"Exported {xml_path} ({len(xml)} B) and {cfg_path} ({cfg_path.stat().st_size} B)")


def _pack_tensors(tensors: dict[str, np.ndarray]) -> tuple[bytes, dict[str, Any]]:
    chunks: list[np.ndarray] = []
    layout: dict[str, Any] = {}
    offset = 0
    for name, arr in tensors.items():
        flat = np.ascontiguousarray(arr, dtype=np.float32).reshape(-1)
        layout[name] = {
            "offset": offset,
            "length": int(flat.size),
            "shape": [int(d) for d in arr.shape],
        }
        chunks.append(flat)
        offset += int(flat.size)
    packed = np.concatenate(chunks).astype("<f4").tobytes()
    return packed, layout


def _elu(x: np.ndarray) -> np.ndarray:
    return np.where(x > 0.0, x, np.expm1(x))


def _decode_v3_foot_offsets_deg(
    action: np.ndarray,
    geo: dict[str, Any],
    foot_scale_mm: list[float],
) -> np.ndarray:
    """Exact closed-form Option A-1 4-bar IK + 13-step binary-fraction backoff (matches V3TensorBody.decode)."""
    lk = geo["linkage_mm"]
    L_car = float(lk["carrier"])
    L_crk = float(lk["crank"])
    L_pk = float(lk["pickup"])
    L_rod = float(lk["rod"])
    a0 = float(lk["alpha_zero_rad"])
    t0 = float(lk["theta_zero_rad"])
    b_off = float(lk["beta_offset_rad"])

    def wrap_pi(r: float) -> float:
        return math.atan2(math.sin(r), math.cos(r))

    def fk_leg(lg: dict[str, Any], h_deg: float, alpha_deg: float, theta_deg: float):
        a = a0 + math.radians(alpha_deg)
        t = t0 + math.radians(theta_deg)
        ox, oy, oz = [float(v) for v in lg["carrier_in_shoulder_mm"]]
        cx, _, cz = [float(v) for v in lg["crank_in_shoulder_mm"]]
        dx = ox + L_car * math.cos(a)
        dz = oz + L_car * math.sin(a)
        px = cx + L_crk * math.cos(t)
        pz = cz + L_crk * math.sin(t)
        wx, wz = px - dx, pz - dz
        d = math.hypot(wx, wz)
        if d <= 10.5 or d >= 101.5:
            return None
        along = (L_pk * L_pk - L_rod * L_rod + d * d) / (2.0 * d)
        h2 = L_pk * L_pk - along * along
        if h2 <= 0.0:
            return None
        hh = math.sqrt(h2)
        ex = dx + (along * wx - hh * wz) / d
        ez = dz + (along * wz + hh * wx) / d
        ux, uz = (ex - dx) / L_pk, (ez - dz) / L_pk
        vx_r, vz_r = (ex - px) / L_rod, (ez - pz) / L_rod
        sin_mu = abs(ux * vz_r - uz * vx_r)
        beta = math.atan2(ez - dz, ex - dx)
        knee_rot_y = -wrap_pi(beta - b_off)
        cy, sy = math.cos(knee_rot_y), math.sin(knee_rot_y)
        sx, sy_lat, sz = [float(v) for v in lg["sole_center_in_knee_mm"]]
        fx_sh = dx + cy * sx + sy * sz
        fy_sh = oy + sy_lat
        fz_sh = dz - sy * sx + cy * sz
        rx = float(lg["shoulder_roll_sign"]) * math.radians(h_deg)
        cr, sr = math.cos(rx), math.sin(rx)
        shx, shy, shz = [float(v) for v in lg["shoulder_in_robot_mm"]]
        return (shx + fx_sh, shy + cr * fy_sh - sr * fz_sh, shz + sr * fy_sh + cr * fz_sh), sin_mu

    def ik_offset(lg: dict[str, Any], dx_mm: float, dy_mm: float, dz_mm: float):
        fk0 = fk_leg(lg, 0.0, 0.0, 0.0)
        ns = list(fk0[0]) if fk0 is not None else [float(v) for v in lg["sole_center_in_robot_mm"]]
        sh = [float(v) for v in lg["shoulder_in_robot_mm"]]
        ox, oy, oz = [float(v) for v in lg["carrier_in_shoulder_mm"]]
        cx, _, cz = [float(v) for v in lg["crank_in_shoulder_mm"]]
        sx, sy_lat, sz = [float(v) for v in lg["sole_center_in_knee_mm"]]
        roll_sign = float(lg["shoulder_roll_sign"])

        tx = ns[0] + dx_mm - sh[0]
        ty = ns[1] + dy_mm - sh[1]
        tz = ns[2] + dz_mm - sh[2]
        yc = oy + sy_lat
        r2 = ty * ty + tz * tz
        if r2 <= yc * yc + 1e-4:
            return None
        z_sh = -math.sqrt(r2 - yc * yc)
        cr = (yc * ty + z_sh * tz) / r2
        sr = (yc * tz - z_sh * ty) / r2
        h_deg = max(-30.0, min(30.0, math.degrees(math.atan2(sr, cr)) / roll_sign))

        L_foot = math.hypot(sx, sz)
        vx, vz = tx - ox, z_sh - oz
        dist = math.hypot(vx, vz)
        if dist < abs(L_car - L_foot) + 1e-3 or dist > L_car + L_foot - 1e-3:
            return None
        f2 = L_foot * L_foot
        along = (L_car * L_car - f2 + dist * dist) / (2.0 * dist)
        h2 = L_car * L_car - along * along
        if h2 < 0.0:
            return None
        hh = math.sqrt(h2)
        ax, az = ox + (along * vx - hh * vz) / dist, oz + (along * vz + hh * vx) / dist
        bx, bz = ox + (along * vx + hh * vz) / dist, oz + (along * vz - hh * vx) / dist
        nkx, nkz = ox + L_car * math.cos(a0), oz + L_car * math.sin(a0)
        da = (ax - nkx) ** 2 + (az - nkz) ** 2
        db = (bx - nkx) ** 2 + (bz - nkz) ** 2
        kx, kz = (ax, az) if da <= db else (bx, bz)
        alpha_deg = max(-40.0, min(50.0, math.degrees(wrap_pi(math.atan2(kz - oz, kx - ox) - a0))))

        lx, lz = tx - kx, z_sh - kz
        cy = (lx * sx + lz * sz) / f2
        sy = (lx * sz - lz * sx) / f2
        beta = b_off - math.atan2(sy, cy)
        ex, ez = kx + L_pk * math.cos(beta), kz + L_pk * math.sin(beta)

        ex_c, ez_c = ex - cx, ez - cz
        dc = math.hypot(ex_c, ez_c)
        if dc < abs(L_crk - L_rod) + 1e-3 or dc > L_crk + L_rod - 1e-3:
            return None
        ca = (L_crk * L_crk - L_rod * L_rod + dc * dc) / (2.0 * dc)
        ch2 = L_crk * L_crk - ca * ca
        if ch2 < 0.0:
            return None
        ch = math.sqrt(ch2)

        best_theta = 0.0
        best_score = 1e9
        found = False
        for s in (-1.0, 1.0):
            px = cx + (ca * ex_c - s * ch * ez_c) / dc
            pz = cz + (ca * ez_c + s * ch * ex_c) / dc
            td = math.degrees(wrap_pi(math.atan2(pz - cz, px - cx) - t0))
            if td < -51.0 or td > 51.0:
                continue
            tc = max(-50.0, min(50.0, td))
            fk_res = fk_leg(lg, h_deg, alpha_deg, tc)
            if fk_res is None:
                continue
            fk_pos, sin_mu = fk_res
            if sin_mu < 0.15:
                continue
            err = math.hypot(fk_pos[0] - (ns[0] + dx_mm), fk_pos[2] - (ns[2] + dz_mm))
            if err > 5.0:
                continue
            score = err + 0.005 * abs(tc)
            if score < best_score:
                best_score = score
                best_theta = tc
                found = True
        if not found:
            return None
        return (h_deg, alpha_deg, best_theta)

    out = np.zeros(12, dtype=np.float64)
    for li, leg_name in enumerate(V3_LEGS):
        lg = geo["legs"][leg_name]
        dx = float(np.clip(action[li * 3 + 0], -1.0, 1.0)) * float(foot_scale_mm[0])
        dy = float(np.clip(action[li * 3 + 1], -1.0, 1.0)) * float(foot_scale_mm[1])
        dz = float(np.clip(action[li * 3 + 2], -1.0, 1.0)) * float(foot_scale_mm[2])
        solved = ik_offset(lg, dx, dy, dz)
        if solved is None:
            z_ref = max(0.0, min(14.0, dz))
            ref_sol = ik_offset(lg, dx, dy, z_ref)
            if ref_sol is not None:
                lo, hi = 0.0, 1.0
                solved = ref_sol
                for _ in range(6):
                    mid = 0.5 * (lo + hi)
                    zm = z_ref + (dz - z_ref) * mid
                    cand = ik_offset(lg, dx, dy, zm)
                    if cand is not None:
                        lo = mid
                        solved = cand
                    else:
                        hi = mid
            else:
                lo, hi = 0.0, 1.0
                solved = (0.0, 0.0, 0.0)
                for _ in range(7):
                    mid = 0.5 * (lo + hi)
                    cand = ik_offset(lg, dx * mid, dy * mid, dz * mid)
                    if cand is not None:
                        lo = mid
                        solved = cand
                    else:
                        hi = mid
        if solved is not None:
            out[li * 3 + 0] = solved[0]
            out[li * 3 + 1] = solved[1]
            out[li * 3 + 2] = solved[2]
    return out


def export_v3_gait_policy(policies_dir: Path, geo: dict[str, Any]) -> None:
    gait_dir = V3_GAIT_DIR
    if not (gait_dir / "policy.onnx").exists():
        # While a resumed training pass is actively running in v3-microduck-p4/,
        # export the latest completed baseline checkpoint.
        backups = sorted(
            V3_GAIT_DIR.parent.glob("v3-microduck-p4-*"),
            key=lambda p: (p / "policy.onnx").stat().st_mtime if (p / "policy.onnx").exists() else 0.0,
            reverse=True,
        )
        gait_dir = next((b for b in backups if (b / "policy.onnx").exists()), V3_GAIT_DIR)
        print(f"  [V3 Gait] Active training in {V3_GAIT_DIR.name}; using completed checkpoint {gait_dir.name}")
    onnx_path = gait_dir / "policy.onnx"
    manifest_src = json.loads((gait_dir / "manifest.json").read_text())
    model = onnx.load(str(onnx_path))
    onnx_meta = {p.key: p.value for p in model.metadata_props}
    inits = {t.name: numpy_helper.to_array(t) for t in model.graph.initializer}

    obs_dim = int(manifest_src.get("obs_size", 600))
    feature_dim = int(manifest_src.get("features", 50))
    history_samples = int(manifest_src.get("samples", obs_dim // feature_dim))
    action_space = str(onnx_meta.get("ainekio_action", manifest_src.get("action_space", "normalized-foot-offsets-v3-ik")))
    foot_scale_mm = list(
        json.loads(onnx_meta["ainekio_foot_action_scale_mm"])
        if "ainekio_foot_action_scale_mm" in onnx_meta
        else manifest_src.get("foot_action_scale_mm", [55.0, 22.0, 32.0])
    )
    gait_hz = float(manifest_src.get("gait_hz", 1.65))
    # Pass 14+ ([78, 28, 36] mm) uses speed-adaptive 1.30..2.00 Hz cadence matching v3_microduck.c
    is_adaptive_hz = "gait_hz_min" in manifest_src or (len(foot_scale_mm) == 3 and float(foot_scale_mm[0]) >= 70.0)
    gait_hz_min = float(manifest_src.get("gait_hz_min", 1.30)) if is_adaptive_hz else None
    gait_hz_max = float(manifest_src.get("gait_hz_max", 2.00)) if is_adaptive_hz else None

    mean = inits["obs_normalizer._mean"].reshape(-1).astype(np.float32)
    div_key = next(k for k in inits if "Div" in k or "_std" in k)
    std = inits[div_key].reshape(-1).astype(np.float32)
    w0 = inits["mlp.0.weight"].astype(np.float32)
    b0 = inits["mlp.0.bias"].astype(np.float32)
    w1 = inits["mlp.2.weight"].astype(np.float32)
    b1 = inits["mlp.2.bias"].astype(np.float32)
    w2 = inits["mlp.4.weight"].astype(np.float32)
    b2 = inits["mlp.4.bias"].astype(np.float32)
    w3 = inits["mlp.6.weight"].astype(np.float32)
    b3 = inits["mlp.6.bias"].astype(np.float32)

    if mean.size != obs_dim:
        raise RuntimeError(f"Expected V3 gait obs_dim={obs_dim}, got mean.size={mean.size}")

    packed, layout = _pack_tensors(
        {
            "mean": mean,
            "std": std,
            "w0": w0,
            "b0": b0,
            "w1": w1,
            "b1": b1,
            "w2": w2,
            "b2": b2,
            "w3": w3,
            "b3": b3,
        }
    )

    sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    in_name = sess.get_inputs()[0].name
    golden = []
    max_err = 0.0
    for seed in range(4):
        rng = np.random.default_rng(300 + seed)
        obs = (
            np.zeros((1, obs_dim), dtype=np.float32)
            if seed == 0
            else rng.normal(0.0, 0.35, size=(1, obs_dim)).astype(np.float32)
        )
        ort_out = sess.run(None, {in_name: obs})[0][0]
        x = (obs[0] - mean) / std
        x = _elu(w0 @ x + b0)
        x = _elu(w1 @ x + b1)
        x = _elu(w2 @ x + b2)
        y = np.tanh(w3 @ x + b3)
        err = float(np.max(np.abs(y - ort_out)))
        max_err = max(max_err, err)
        clipped = np.clip(ort_out, -1.0, 1.0).astype(np.float32)
        decoded_deg = _decode_v3_foot_offsets_deg(clipped, geo, foot_scale_mm)
        golden.append(
            {
                "seed": seed,
                "obs": [round(float(v), 6) for v in obs[0]],
                "action": [round(float(v), 7) for v in clipped],
                "decodedJointDeg": [round(float(v), 5) for v in decoded_deg],
            }
        )
    if max_err > 1e-5:
        raise RuntimeError(f"V3 Neural Gait ONNX parity error too large: {max_err}")

    out_bin = policies_dir / "v3-neural-gait.bin"
    out_json = policies_dir / "v3-neural-gait.json"
    out_bin.write_bytes(packed)
    manifest = {
        "schemaVersion": 2,
        "kind": "v3-microduck-mjlab",
        "modelId": "v3-microduck-p4",
        "observationSchema": manifest_src["schema"],
        "geometryId": manifest_src["geometry_id"],
        "controlHz": 50,
        "gaitHz": gait_hz,
        **(
            {"gaitHzMin": gait_hz_min, "gaitHzMax": gait_hz_max}
            if gait_hz_min is not None and gait_hz_max is not None
            else {}
        ),
        "obsDim": obs_dim,
        "featureDim": feature_dim,
        "historySamples": history_samples,
        "actionSpace": action_space,
        "footActionScaleMm": [float(v) for v in foot_scale_mm],
        "actionScaleDeg": [30.0, 45.0, 50.0],
        "actuatorDelaySubsteps": 15,
        "jointMinDeg": list(V3_JOINT_LO_DEG),
        "jointMaxDeg": list(V3_JOINT_HI_DEG),
        "defaultProfile": {
            "forwardMS": 0.35,
            "lateralMS": 0.20,
            "yawRadS": 1.30,
        },
        "weightsFile": "/sim/policies/v3-neural-gait.bin",
        "layers": [
            {"weight": "w0", "bias": "b0", "inDim": int(w0.shape[1]), "outDim": int(w0.shape[0]), "activation": "elu"},
            {"weight": "w1", "bias": "b1", "inDim": int(w1.shape[1]), "outDim": int(w1.shape[0]), "activation": "elu"},
            {"weight": "w2", "bias": "b2", "inDim": int(w2.shape[1]), "outDim": int(w2.shape[0]), "activation": "elu"},
            {"weight": "w3", "bias": "b3", "inDim": int(w3.shape[1]), "outDim": int(w3.shape[0]), "activation": "tanh"},
        ],
        "tensors": layout,
        "onnxMaxAbsError": max_err,
        "goldenTests": golden,
    }
    out_json.write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")
    print(f"Exported V3 Neural Gait ({len(packed) / 1024:.1f} KB, obs={obs_dim}, scale_mm={foot_scale_mm}, ONNX max_err={max_err:.2e})")


def export_v3_pose_policy(policies_dir: Path) -> None:
    onnx_path = V3_POSE_DIR / "policy.onnx"
    manifest_src = json.loads((V3_POSE_DIR / "manifest.json").read_text())
    model = onnx.load(str(onnx_path))
    inits = {t.name: numpy_helper.to_array(t) for t in model.graph.initializer}

    mean = inits["obs_normalizer._mean"].reshape(-1).astype(np.float32)
    div_key = next(k for k in inits if "Div" in k or "_std" in k)
    std = inits[div_key].reshape(-1).astype(np.float32)
    obs_mirror_perm = inits["obs_mirror_perm"].reshape(-1).astype(np.int32)
    obs_mirror_sign = inits["obs_mirror_sign"].reshape(-1).astype(np.float32)
    act_mirror_perm = inits["act_mirror_perm"].reshape(-1).astype(np.int32)
    act_mirror_sign = inits["act_mirror_sign"].reshape(-1).astype(np.float32)
    w0 = inits["mlp.0.weight"].astype(np.float32)
    b0 = inits["mlp.0.bias"].astype(np.float32)
    w1 = inits["mlp.2.weight"].astype(np.float32)
    b1 = inits["mlp.2.bias"].astype(np.float32)
    w2 = inits["mlp.4.weight"].astype(np.float32)
    b2 = inits["mlp.4.bias"].astype(np.float32)
    w3 = inits["mlp.6.weight"].astype(np.float32)
    b3 = inits["mlp.6.bias"].astype(np.float32)

    residual_scale = float(manifest_src.get("residual_scale", 0.35))
    goal_start = int(SLICE_GOAL.start)
    goal_end = int(SLICE_GOAL.stop)

    packed, layout = _pack_tensors(
        {
            "mean": mean,
            "std": std,
            "obsMirrorSign": obs_mirror_sign,
            "actMirrorSign": act_mirror_sign,
            "w0": w0,
            "b0": b0,
            "w1": w1,
            "b1": b1,
            "w2": w2,
            "b2": b2,
            "w3": w3,
            "b3": b3,
        }
    )

    def run_mlp(obs_vec: np.ndarray) -> np.ndarray:
        x = (obs_vec - mean) / std
        x = _elu(w0 @ x + b0)
        x = _elu(w1 @ x + b1)
        x = _elu(w2 @ x + b2)
        return np.tanh(w3 @ x + b3)

    sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    in_name = sess.get_inputs()[0].name
    golden = []
    max_err = 0.0
    for seed in range(3):
        rng = np.random.default_rng(400 + seed)
        obs = np.zeros((1, 1290), dtype=np.float32) if seed == 0 else rng.normal(0.0, 0.35, size=(1, 1290)).astype(np.float32)
        ort_out = sess.run(None, {in_name: obs})[0][0]
        y1 = run_mlp(obs[0])
        m_obs = obs[0][obs_mirror_perm] * obs_mirror_sign
        y2 = run_mlp(m_obs)[act_mirror_perm] * act_mirror_sign
        sym = 0.5 * (y1 + y2) * residual_scale
        pred = np.clip(obs[0][goal_start:goal_end] + sym, -1.0, 1.0)
        err = float(np.max(np.abs(pred - ort_out)))
        max_err = max(max_err, err)
        golden.append(
            {
                "seed": seed,
                "obs": [round(float(v), 6) for v in obs[0]],
                "action": [round(float(v), 7) for v in ort_out],
            }
        )
    if max_err > 1e-5:
        raise RuntimeError(f"V3 Neural Pose ONNX parity error too large: {max_err}")

    motions = [
        {
            "id": mid,
            "label": label,
            "face": face,
            "goalDeg": [float(v) for v in V3_CANONICAL_POSTURES_DEG[mid]],
            "support": [float(v) for v in V3_CANONICAL_SUPPORT[mid]],
        }
        for mid, label, face in [
            ("stand", "Stand", "default"),
            ("sit", "Sit", "happy"),
            ("lay_down", "Lay Down", "sleep"),
            ("crouch", "Crouch", "curious"),
            ("bow", "Bow", "happy"),
            ("stretch", "Stretch", "excited"),
            ("wave_fr", "Wave Right", "wave"),
            ("wave_fl", "Wave Left", "wave"),
        ]
    ]

    out_bin = policies_dir / "v3-neural-pose.bin"
    out_json = policies_dir / "v3-neural-pose.json"
    out_bin.write_bytes(packed)
    manifest = {
        "schemaVersion": 1,
        "kind": "v3-neural-pose-mjlab",
        "modelId": "neural_pose_v3",
        "observationSchema": V3_POSE_SCHEMA,
        "geometryId": manifest_src["geometry_id"],
        "controlHz": 50,
        "obsDim": V3_POSE_FEATURES * V3_POSE_SAMPLES,
        "featureDim": V3_POSE_FEATURES,
        "historySamples": V3_POSE_SAMPLES,
        "goalSliceStart": goal_start,
        "goalSliceEnd": goal_end,
        "residualScale": residual_scale,
        "jointCenterDeg": [float(v) for v in V3_JOINT_MID_DEG],
        "jointHalfSpanDeg": [float(v) for v in V3_JOINT_HALF_DEG],
        "jointMinDeg": [float(v) for v in V3_JOINT_LO_DEG],
        "jointMaxDeg": [float(v) for v in V3_JOINT_HI_DEG],
        "obsMirrorPerm": [int(v) for v in obs_mirror_perm],
        "actMirrorPerm": [int(v) for v in act_mirror_perm],
        "weightsFile": "/sim/policies/v3-neural-pose.bin",
        "layers": [
            {"weight": "w0", "bias": "b0", "inDim": int(w0.shape[1]), "outDim": int(w0.shape[0]), "activation": "elu"},
            {"weight": "w1", "bias": "b1", "inDim": int(w1.shape[1]), "outDim": int(w1.shape[0]), "activation": "elu"},
            {"weight": "w2", "bias": "b2", "inDim": int(w2.shape[1]), "outDim": int(w2.shape[0]), "activation": "elu"},
            {"weight": "w3", "bias": "b3", "inDim": int(w3.shape[1]), "outDim": int(w3.shape[0]), "activation": "tanh"},
        ],
        "tensors": layout,
        "motions": motions,
        "onnxMaxAbsError": max_err,
        "goldenTests": golden,
    }
    out_json.write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")
    print(f"Exported V3 Neural Pose ({len(packed) / 1024:.1f} KB, ONNX max_err={max_err:.2e}, {len(motions)} motions)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Export Ainekio V3 static-web simulator assets")
    parser.add_argument("--blend-file", type=Path, default=BLEND_FILE, help="Path to source .blend file")
    parser.add_argument("--glb-only", action="store_true", help="Export only public/assets/robots/ainekio-v3.glb")
    parser.add_argument("--policies-only", action="store_true", help="Export only neural gait & pose policies")
    args = parser.parse_args()

    geo = json.loads(V3_GEOMETRY_JSON.read_text(encoding="utf-8"))
    if args.glb_only:
        export_v3_glb(SIM_ROOT / "public/assets/robots/ainekio-v3.glb", geo, blend_file=args.blend_file)
        return

    _load_v3_ml_deps()
    if not args.policies_only:
        export_v3_glb(SIM_ROOT / "public/assets/robots/ainekio-v3.glb", geo, blend_file=args.blend_file)
        export_v3_mujoco_and_config(SIM_ROOT / "public/sim", geo)
    policies_dir = SIM_ROOT / "public/sim/policies"
    policies_dir.mkdir(parents=True, exist_ok=True)
    export_v3_gait_policy(policies_dir, geo)
    export_v3_pose_policy(policies_dir)
    print("All Ainekio V3 static-web simulator assets exported & verified!")


if __name__ == "__main__":
    main()
