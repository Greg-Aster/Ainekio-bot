#!/usr/bin/env python3
"""
Export self-contained static-web assets for Ainekio V1 (8-Servo ESP32-P4)
into apps/simulator.ainek.io/public/:

  1. public/assets/robots/ainekio-v1.glb       — Rigged CAD hierarchy from v3-2.blend assembly.npz
  2. public/sim/ainekio-v1-locomotion.xml      — Authoritative 8-DOF MuJoCo XML (v1_environment.py)
  3. public/sim/v1-physics-config.json         — Exact V1 kinematics, joints, sensors & actuator specs
  4. public/sim/policies/v1-neural-gait.{json,bin} — Production v1-microduck-p4 ONNX policy (<1e-5 parity)
  5. public/sim/policies/v1-neural-pose.{json,bin} — Production neural_pose_v1 ONNX policy (<1e-5 parity)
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

V1_MODEL_DIR = AINEKIO_ROOT / "Slave/software/models/v1-8servo"
V1_GEOMETRY_JSON = V1_MODEL_DIR / "geometry.json"
V1_GAIT_DIR = AINEKIO_ROOT / "build/neural-gait/v1-microduck-p4"
V1_POSE_DIR = AINEKIO_ROOT / "experiments/freestyle/artifacts/neural_pose_v1"
V1_LEGS_ORDER = ("front_right", "rear_right", "front_left", "rear_left")


BLENDER_EXPORT_V1_SCRIPT = r"""
import json, math, os, sys
from pathlib import Path
import bpy, bmesh, mathutils

raw_glb_path = Path(sys.argv[sys.argv.index("--") + 1])
geo_json_path = Path(sys.argv[sys.argv.index("--") + 2])
report_path = Path(sys.argv[sys.argv.index("--") + 3])

geo = json.loads(geo_json_path.read_text(encoding="utf-8"))
V1_LEGS_ORDER = ("front_right", "rear_right", "front_left", "rear_left")

sc = bpy.data.scenes["v1"]
if bpy.context.window is not None:
    bpy.context.window.scene = sc
vl = sc.view_layers[0]

# Set all 4 hip empties to exact standing pose (hip_deg = stand_hip_deg, knee_deg = stand_knee_deg)
for jname in (
    "V1 | Joint R1 (FR Hip)",
    "V1 | Joint R2 (RR Hip)",
    "V1 | Joint L1 (FL Hip)",
    "V1 | Joint L2 (RL Hip)",
):
    jo = sc.objects[jname]
    jo.animation_data_clear()
    jo["hip_deg"] = float(jo["stand_hip_deg"])
    jo["knee_deg"] = float(jo["stand_knee_deg"])
    jo.update_tag()

sc.frame_set(1)
vl.update()
deps = bpy.context.evaluated_depsgraph_get()

root_orig = sc.objects["V1 | Robot Root"]
inv_root = root_orig.evaluated_get(deps).matrix_world.inverted()

M_CAD_TO_BL = mathutils.Matrix((
    ( 0.0,    0.001, 0.0,   0.0),
    (-0.001,  0.0,   0.0,   0.0),
    ( 0.0,    0.0,   0.001, 0.0),
    ( 0.0,    0.0,   0.0,   1.0),
))

def cad_pt_to_bl_m(pt_mm) -> mathutils.Vector:
    return mathutils.Vector((float(pt_mm[1]) * 1e-3, -float(pt_mm[0]) * 1e-3, float(pt_mm[2]) * 1e-3))

exp_sc = bpy.data.scenes.new("V1_GLTF_Export")
exp_col = exp_sc.collection

def make_empty(name: str, loc_bl, parent=None, rot_z: float = 0.0):
    e = bpy.data.objects.new(name, None)
    e.empty_display_type = "PLAIN_AXES"
    e.empty_display_size = 0.01
    e.location = loc_bl
    e.rotation_euler = (0.0, 0.0, rot_z)
    if parent is not None:
        e.parent = parent
    exp_col.objects.link(e)
    return e

robot_root = make_empty("V1_RobotRoot", mathutils.Vector((0.0, 0.0, 0.0)), None)
node_objs = {"V1_RobotRoot": robot_root}
inv_node_cad = {"V1_RobotRoot": mathutils.Matrix.Identity(4)}

for leg in V1_LEGS_ORDER:
    lg = geo["legs"][leg]
    hip_mm = mathutils.Vector([float(x) for x in lg["hip_in_body_mm"]])
    knee_mm = mathutils.Vector([float(x) for x in lg["knee_in_hip_mm"]])
    yaw_rad = math.radians(float(lg["neutral_yaw_deg"]))

    hip_node = f"{leg}_hip_node"
    knee_node = f"{leg}_knee_node"
    hip_empty = make_empty(hip_node, cad_pt_to_bl_m(hip_mm), robot_root, rot_z=yaw_rad)
    knee_empty = make_empty(knee_node, cad_pt_to_bl_m(knee_mm), hip_empty, rot_z=0.0)

    t_hip_cad = mathutils.Matrix.Translation(hip_mm) @ mathutils.Matrix.Rotation(yaw_rad, 4, "Z")
    t_knee_cad = t_hip_cad @ mathutils.Matrix.Translation(knee_mm)

    node_objs[hip_node] = hip_empty
    node_objs[knee_node] = knee_empty
    inv_node_cad[hip_node] = t_hip_cad.inverted()
    inv_node_cad[knee_node] = t_knee_cad.inverted()

EXCLUDED_COLLECTIONS = {
    "V1 | Pre-P4 Backup",
    "V1 | Parked Prototypes",
}

# Skip enclosed 1.3M-poly internal SMD boards & tiny hidden servo internals while keeping all exterior hardware,
# textured Unified Lower Legs, Frame7/Frame8 enclosure, clockspring caps/cups/bearings, MG90S servos/horns,
# 4-wire clockspring harnesses, battery packs, rocker switch, Arducam B0066, and SSD1306 OLED module.
SKIP_TOKENS = (
    "board - esp32",
    "board - adafruit pca9685",
    "pca9685 - 1x6",
    "imu - gy-lsm6ds3",
    "power - mini560",
    "mount - retainer clip",
    "mount - speaker bridge",
    "output spline",
    "screw head",
    "lead stubs",
    "upper gear cover",
)

def should_skip(obj) -> bool:
    for c in obj.users_collection:
        if c.name in EXCLUDED_COLLECTIONS or c.name.startswith("BACKUP |"):
            return True
    low = obj.name.lower()
    return any(tok in low for tok in SKIP_TOKENS)

KNEE_ANCESTORS = {
    "V1 | Joint R3 (FR Knee)": "front_right_knee_node",
    "V1 | Joint R4 (RR Knee)": "rear_right_knee_node",
    "V1 | Joint L3 (FL Knee)": "front_left_knee_node",
    "V1 | Joint L4 (RL Knee)": "rear_left_knee_node",
}
HIP_ANCESTORS = {
    "V1 | Joint R1 (FR Hip)": "front_right_hip_node",
    "V1 | Joint R2 (RR Hip)": "rear_right_hip_node",
    "V1 | Joint L1 (FL Hip)": "front_left_hip_node",
    "V1 | Joint L2 (RL Hip)": "rear_left_hip_node",
}

def classify_v1_node(obj) -> str:
    chain = []
    cur = obj
    while cur is not None and cur != root_orig:
        chain.append(cur.name)
        cur = cur.parent
    for kname, target in KNEE_ANCESTORS.items():
        if kname in chain:
            return target
    for hname, target in HIP_ANCESTORS.items():
        if hname in chain:
            return target
    return "V1_RobotRoot"

def material_has_image_tex(mat) -> bool:
    if mat is None or not mat.use_nodes or not mat.node_tree:
        return False
    pnode = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if pnode is None or not pnode.inputs["Base Color"].is_linked:
        return False
    return any(n.type == "TEX_IMAGE" and getattr(n, "image", None) is not None for n in mat.node_tree.nodes)

mat_cache = {}
mat_counter = 0

def get_export_material(m) -> bpy.types.Material:
    global mat_counter
    key = f"mat::{m.name}" if m is not None else "__none__"
    if key in mat_cache:
        return mat_cache[key]

    if material_has_image_tex(m):
        out_m = bpy.data.materials.new(name=f"v1_tex_{mat_counter:03d}")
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
        if not src_tex.image.packed_file and src_tex.image.filepath:
            try:
                src_tex.image.pack()
            except RuntimeError:
                pass
        tex_n = nt.nodes.new("ShaderNodeTexImage")
        tex_n.image = src_tex.image
        nt.links.new(tex_n.outputs["Color"], bsdf.inputs["Base Color"])
        mat_cache[key] = out_m
        return out_m

    col = [0.14, 0.16, 0.20, 1.0]
    metal = 0.14
    rough = 0.52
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
        # Lift matte charcoal printed PLA slightly so bevels read crisply under WebGL studio lights
        if m.name.startswith("0.101961_0.101961_0.101961"):
            col = [0.13, 0.145, 0.175, 1.0]
            metal, rough = 0.12, 0.48
        elif m.name.startswith("1.000000_0.000000_1.000000"):
            # Replace STEP placeholder magenta on MG90S middle housing with realistic MG90S royal blue
            col = [0.08, 0.36, 0.78, 1.0]
            metal, rough = 0.08, 0.36

    out_m = bpy.data.materials.new(name=f"v1_mat_{mat_counter:03d}")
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
kept_parts = 0
total_polys = 0

for obj in sorted(sc.objects, key=lambda o: o.name):
    if obj.type != "MESH" or not obj.visible_get(view_layer=vl) or obj.hide_render:
        continue
    if should_skip(obj):
        continue

    eval_obj = obj.evaluated_get(deps)
    tmp_mesh = bpy.data.meshes.new_from_object(eval_obj, preserve_all_data_layers=True, depsgraph=deps)
    if tmp_mesh is None or len(tmp_mesh.polygons) == 0:
        if tmp_mesh is not None:
            bpy.data.meshes.remove(tmp_mesh)
        continue

    node = classify_v1_node(obj)
    m_body_cad = inv_root @ eval_obj.matrix_world
    m_node_cad = inv_node_cad[node] @ m_body_cad
    m_full = M_CAD_TO_BL @ m_node_cad
    tmp_mesh.transform(m_full)
    if m_full.determinant() < 0:
        tmp_mesh.flip_normals()

    orig_slots = [ms.material for ms in obj.material_slots]
    skip_slot_indices = {
        i for i, sm in enumerate(orig_slots)
        if sm is not None and "v1_oled_cyan_glow" in sm.name.lower()
    }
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

        tmp_part_mesh = bpy.data.meshes.new("_v1_bm_xfer")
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

# Add dedicated V1_FaceDisplay textured quad flush on the front tilted 0.96in SSD1306 OLED glass!
oled = sc.objects["V1 | Display - 0.96in SSD1306 OLED"].evaluated_get(deps)
m_oled_body = inv_root @ oled.matrix_world
oled_xs = [v.co.x for v in oled.data.vertices]
oled_zs = [v.co.z for v in oled.data.vertices]
local_x_front = max(oled_xs) + 0.5
local_z_mid = 0.5 * (min(oled_zs) + max(oled_zs))
hw_y = 11.2
hh_z = 5.8
corners_local = [
    mathutils.Vector((local_x_front, -hw_y, local_z_mid + hh_z)),  # top-left (glTF u=0, v=0 -> Blender v=1)
    mathutils.Vector((local_x_front, +hw_y, local_z_mid + hh_z)),  # top-right (glTF u=1, v=0 -> Blender v=1)
    mathutils.Vector((local_x_front, +hw_y, local_z_mid - hh_z)),  # bot-right (glTF u=1, v=1 -> Blender v=0)
    mathutils.Vector((local_x_front, -hw_y, local_z_mid - hh_z)),  # bot-left (glTF u=0, v=1 -> Blender v=0)
]
f_verts_bl = [tuple(cad_pt_to_bl_m(m_oled_body @ c)) for c in corners_local]
f_faces = [(0, 3, 2), (0, 2, 1)]
f_uvs = {0: (0.0, 1.0), 1: (1.0, 1.0), 2: (1.0, 0.0), 3: (0.0, 0.0)}

face_mat = bpy.data.materials.new(name="V1_FaceDisplay_Mat")
face_mat.use_nodes = True
face_mat.use_backface_culling = False
f_bsdf = next(n for n in face_mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
f_bsdf.inputs["Base Color"].default_value = (0.05, 0.08, 0.12, 1.0)
f_bsdf.inputs["Metallic"].default_value = 0.0
f_bsdf.inputs["Roughness"].default_value = 0.25

f_mesh = bpy.data.meshes.new("V1_FaceDisplay")
f_mesh.from_pydata(f_verts_bl, [], f_faces)
f_mesh.materials.append(face_mat)
uv_layer = f_mesh.uv_layers.new(name="UVMap")
for poly in f_mesh.polygons:
    for li in poly.loop_indices:
        vi = f_mesh.loops[li].vertex_index
        uv_layer.data[li].uv = f_uvs[vi]
f_mesh.update()
f_obj = bpy.data.objects.new("V1_FaceDisplay", f_mesh)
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
print(f"Exported raw V1 GLB ({kept_parts} CAD parts across {len(buckets)} nodes, {total_polys:,} tris)")
"""


def export_v1_glb(out_glb: Path, blend_file: Path = BLEND_FILE) -> None:
    if not BLENDER_BIN.exists():
        raise FileNotFoundError(f"Missing Blender CLI: {BLENDER_BIN}")
    if not blend_file.exists():
        raise FileNotFoundError(f"Missing .blend file: {blend_file}")
    if not GLTF_TRANSFORM.exists():
        raise FileNotFoundError(f"Missing gltf-transform CLI: {GLTF_TRANSFORM}")

    geo = json.loads(V1_GEOMETRY_JSON.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="v1-export-") as td:
        td_path = Path(td)
        export_script = td_path / "export_v1.py"
        geo_json = td_path / "v1_geo.json"
        raw_glb = td_path / "ainekio-v1-raw.glb"
        webp_glb = td_path / "ainekio-v1-webp.glb"
        report_json = td_path / "v1_report.json"
        export_script.write_text(BLENDER_EXPORT_V1_SCRIPT, encoding="utf-8")
        geo_json.write_text(json.dumps(geo), encoding="utf-8")

        print(f"Running read-only Blender background export for Scene 'v1' ({blend_file})...")
        res = subprocess.run(
            [
                str(BLENDER_BIN),
                "--background",
                "--python-exit-code",
                "1",
                "-y",
                str(blend_file),
                "-S",
                "v1",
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
            raise RuntimeError(f"Blender V1 export failed with exit code {res.returncode}")

        for line in res.stdout.splitlines():
            if "Exported raw V1 GLB" in line:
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


def _load_v1_ml_deps():
    if str(AINEKIO_ROOT) not in sys.path:
        sys.path.insert(0, str(AINEKIO_ROOT))
    if str(AINEKIO_ROOT / "Master") not in sys.path:
        sys.path.insert(0, str(AINEKIO_ROOT / "Master"))
    import mujoco
    import numpy as np
    import onnx
    from onnx import numpy_helper
    from onnx.reference import ReferenceEvaluator
    from gateway.neural_gait.v1_environment import (
        V1_JOINT_CODES,
        V1_JOINTS,
        V1_LEGS,
        build_v1_xml,
        load_v1_geometry,
    )
    from experiments.freestyle.neural_pose.v1_contract import (
        V1_CANONICAL_POSTURES_DEG,
        V1_CANONICAL_SUPPORT,
        V1_JOINT_CENTER_DEG,
        V1_JOINT_HALF_SPAN_DEG,
        V1_JOINT_MAX_DEG,
        V1_JOINT_MIN_DEG,
        V1_POSE_FEATURES,
        V1_POSE_SAMPLES,
        V1_POSE_SCHEMA,
    )
    globals().update(locals())


def export_v1_mujoco_and_config(sim_dir: Path) -> None:
    geo = load_v1_geometry()
    xml = build_v1_xml(geo, include_floor=True)
    model = mujoco.MjModel.from_xml_string(xml)
    data = mujoco.MjData(model)
    mujoco.mj_forward(model, data)

    # Verify V1 stands cleanly in MuJoCo for 200 steps!
    for _ in range(200):
        mujoco.mj_step(model, data)
    settled_z = float(data.qpos[2])
    print(f"  [MuJoCo V1 Stand Check] settled torso z = {settled_z:.4f} m (stand_z={geo['standing_root_height_mm']*1e-3:.4f} m)")
    if not (0.04 < settled_z < 0.08):
        raise RuntimeError(f"V1 failed MuJoCo stand check: z={settled_z:.4f} m")

    # Reset to clean initial pose for config extraction
    mujoco.mj_resetData(model, data)
    mujoco.mj_forward(model, data)

    qadr = [int(model.jnt_qposadr[model.joint(name).id]) for name in V1_JOINTS]
    vadr = [int(model.jnt_dofadr[model.joint(name).id]) for name in V1_JOINTS]
    foot_geoms = [f"{leg}_foot_geom" for leg in V1_LEGS]
    foot_geom_ids = [int(model.geom(name).id) for name in foot_geoms]

    xml_path = sim_dir / "ainekio-v1-locomotion.xml"
    xml_path.write_text(xml, encoding="utf-8")

    cfg = {
        "schemaVersion": 1,
        "model": "v1-8servo",
        "geometryId": geo["geometry_id"],
        "physicsHz": 500,
        "controlHz": 50,
        "standingRootHeightM": round(float(geo["standing_root_height_mm"]) * 1e-3, 6),
        "jointNames": list(V1_JOINTS),
        "jointCodes": list(V1_JOINT_CODES),
        "referenceJointDeg": [0.0] * 8,
        "jointLimitsMinDeg": list(V1_JOINT_MIN_DEG),
        "jointLimitsMaxDeg": list(V1_JOINT_MAX_DEG),
        "initQpos": [float(v) for v in data.qpos],
        "qadr": qadr,
        "vadr": vadr,
        "torsoBodyId": int(model.body("torso").id),
        "floorGeomId": int(model.geom("floor").id),
        "footGeoms": foot_geoms,
        "footGeomIds": foot_geom_ids,
        "gyroSensorAdr": int(model.sensor_adr[model.sensor("imu_gyro").id]),
        "accelSensorAdr": int(model.sensor_adr[model.sensor("imu_accel").id]),
        "quatSensorAdr": int(model.sensor_adr[model.sensor("imu_quat").id]),
        "cameraSiteBodyMm": list(geo["camera_site"]["position_body_mm"]),
        "legs": {
            leg: {
                "hipJointId": int(geo["legs"][leg]["hip_joint_id"]),
                "kneeJointId": int(geo["legs"][leg]["knee_joint_id"]),
                "neutralYawDeg": float(geo["legs"][leg]["neutral_yaw_deg"]),
                "hipSign": float(geo["legs"][leg]["hip_sign"]),
                "kneeSign": float(geo["legs"][leg]["knee_sign"]),
            }
            for leg in V1_LEGS
        },
    }
    cfg_path = sim_dir / "v1-physics-config.json"
    cfg_path.write_text(json.dumps(cfg, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"Exported {xml_path} ({xml_path.stat().st_size} B) and {cfg_path} ({cfg_path.stat().st_size} B)")


def _elu(x: np.ndarray) -> np.ndarray:
    return np.where(x > 0.0, x, np.expm1(x))


def _eval_mlp(obs: np.ndarray, mean: np.ndarray, std: np.ndarray, layers: list[tuple[np.ndarray, np.ndarray, str]]) -> np.ndarray:
    h = (obs.astype(np.float32) - mean) / std
    for w, b, act in layers:
        h = h @ w.T + b
        if act == "elu":
            h = _elu(h)
        elif act == "tanh":
            h = np.tanh(h)
    return h


def _pack_tensors(tensors: list[tuple[str, np.ndarray]]) -> tuple[bytes, dict[str, dict[str, Any]]]:
    chunks: list[bytes] = []
    layout: dict[str, dict[str, Any]] = {}
    off = 0
    for name, arr in tensors:
        f32 = np.ascontiguousarray(arr, dtype="<f4")
        layout[name] = {"offset": off, "length": int(f32.size), "shape": [int(d) for d in f32.shape]}
        chunks.append(f32.tobytes())
        off += int(f32.size)
    return b"".join(chunks), layout


def _find_div_std(inits: dict[str, np.ndarray], width: int) -> np.ndarray:
    for name, arr in inits.items():
        if name != "obs_normalizer._mean" and arr.size == width and arr.dtype == np.float32:
            if "Div" in name or "std" in name.lower():
                return arr.reshape(-1).astype(np.float32)
    raise RuntimeError(f"Could not locate normalizer std tensor of width {width}")


def export_v1_neural_policies(policies_dir: Path) -> None:
    policies_dir.mkdir(parents=True, exist_ok=True)

    # 1. V1 Neural Gait (v1-microduck-p4)
    gait_onnx = V1_GAIT_DIR / "policy.onnx"
    gait_meta_file = json.loads((V1_GAIT_DIR / "manifest.json").read_text())
    m_g = onnx.load(str(gait_onnx))
    inits_g = {i.name: numpy_helper.to_array(i) for i in m_g.graph.initializer}
    meta_g = {p.key: p.value for p in m_g.metadata_props}

    mean_g = inits_g["obs_normalizer._mean"].reshape(-1).astype(np.float32)
    std_g = _find_div_std(inits_g, mean_g.size)
    layer_specs = [
        ("mlp.0.weight", "mlp.0.bias", "elu"),
        ("mlp.2.weight", "mlp.2.bias", "elu"),
        ("mlp.4.weight", "mlp.4.bias", "elu"),
        ("mlp.6.weight", "mlp.6.bias", "tanh"),
    ]
    layers_g = [(inits_g[w].astype(np.float32), inits_g[b].astype(np.float32), act) for w, b, act in layer_specs]

    sess_g = ReferenceEvaluator(m_g)
    in_g, out_g = m_g.graph.input[0].name, m_g.graph.output[0].name
    rng = np.random.default_rng(20261121)
    golden_g = []
    max_err_g = 0.0
    for idx in range(3):
        x = np.zeros(mean_g.size, dtype=np.float32) if idx == 0 else rng.normal(0.0, 0.35, size=mean_g.size).astype(np.float32)
        ref = np.clip(sess_g.run([out_g], {in_g: x[None, :]})[0][0], -1.0, 1.0)
        got = np.clip(_eval_mlp(x, mean_g, std_g, layers_g), -1.0, 1.0)
        max_err_g = max(max_err_g, float(np.max(np.abs(ref - got))))
        golden_g.append({"seed": idx, "obs": [round(float(v), 6) for v in x], "action": [round(float(v), 7) for v in ref]})
    if max_err_g > 1e-5:
        raise RuntimeError(f"V1 Neural Gait parity failed: {max_err_g}")

    packed_g = [("mean", mean_g), ("std", std_g)]
    lmeta_g = []
    for i, (w, b, act) in enumerate(layers_g):
        packed_g.extend([(f"w{i}", w), (f"b{i}", b)])
        lmeta_g.append({"weight": f"w{i}", "bias": f"b{i}", "inDim": int(w.shape[1]), "outDim": int(w.shape[0]), "activation": act})
    blob_g, layout_g = _pack_tensors(packed_g)
    (policies_dir / "v1-neural-gait.bin").write_bytes(blob_g)
    gait_hz = float(meta_g.get("ainekio_gait_hz", gait_meta_file.get("gait_hz", 1.8)))
    gait_manifest = {
        "schemaVersion": 1,
        "kind": "v1-microduck-mjlab",
        "modelId": V1_GAIT_DIR.name,
        "observationSchema": meta_g.get("ainekio_schema", gait_meta_file["schema"]),
        "checkpointSha256": meta_g.get("checkpoint_sha256", ""),
        "geometryId": gait_meta_file["geometry_id"],
        "controlHz": 50,
        "gaitHz": gait_hz,
        "obsDim": int(mean_g.size),
        "featureDim": 38,
        "historySamples": 8,
        "actionScaleDeg": [float(v) for v in gait_meta_file["action_scale_deg"]],
        "jointMinDeg": list(V1_JOINT_MIN_DEG),
        "jointMaxDeg": list(V1_JOINT_MAX_DEG),
        "defaultProfile": {"forwardMS": 0.20, "lateralMS": 0.12, "yawRadS": 1.5},
        "weightsFile": "/sim/policies/v1-neural-gait.bin",
        "layers": lmeta_g,
        "tensors": layout_g,
        "onnxMaxAbsError": max_err_g,
        "goldenTests": golden_g,
    }
    (policies_dir / "v1-neural-gait.json").write_text(json.dumps(gait_manifest, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"Exported V1 Neural Gait ({len(blob_g)/1024:.1f} KB, ONNX max_err={max_err_g:.2e})")

    # 2. V1 Neural Pose (neural_pose_v1 — reflection-equivariant residual MLP)
    pose_onnx = V1_POSE_DIR / "policy.onnx"
    pose_meta_file = json.loads((V1_POSE_DIR / "manifest.json").read_text())
    m_p = onnx.load(str(pose_onnx))
    inits_p = {i.name: numpy_helper.to_array(i) for i in m_p.graph.initializer}
    meta_p = {p.key: p.value for p in m_p.metadata_props}

    mean_p = inits_p["obs_normalizer._mean"].reshape(-1).astype(np.float32)
    std_p = _find_div_std(inits_p, mean_p.size)
    obs_perm = inits_p["obs_mirror_perm"].astype(np.int64)
    obs_sign = inits_p["obs_mirror_sign"].astype(np.float32)
    act_perm = inits_p["act_mirror_perm"].astype(np.int64)
    act_sign = inits_p["act_mirror_sign"].astype(np.float32)
    residual_scale = float(pose_meta_file.get("residual_scale", 0.35))
    layers_p = [(inits_p[w].astype(np.float32), inits_p[b].astype(np.float32), act) for w, b, act in layer_specs]

    def eval_equivariant_pose(obs: np.ndarray) -> np.ndarray:
        goal_norm = obs[33:41].astype(np.float32)
        obs_m = obs[obs_perm] * obs_sign
        r1 = _eval_mlp(obs, mean_p, std_p, layers_p)
        r2 = _eval_mlp(obs_m, mean_p, std_p, layers_p)[act_perm] * act_sign
        residual = 0.5 * (r1 + r2)
        return np.clip(goal_norm + residual_scale * residual, -1.0, 1.0)

    sess_p = ReferenceEvaluator(m_p)
    in_p, out_p = m_p.graph.input[0].name, m_p.graph.output[0].name
    golden_p = []
    max_err_p = 0.0
    for idx in range(3):
        x = np.zeros(mean_p.size, dtype=np.float32) if idx == 0 else rng.normal(0.0, 0.35, size=mean_p.size).astype(np.float32)
        ref = sess_p.run([out_p], {in_p: x[None, :]})[0][0]
        got = eval_equivariant_pose(x)
        max_err_p = max(max_err_p, float(np.max(np.abs(ref - got))))
        golden_p.append({"seed": idx, "obs": [round(float(v), 6) for v in x], "action": [round(float(v), 7) for v in ref]})
    if max_err_p > 1e-5:
        raise RuntimeError(f"V1 Neural Pose parity failed: {max_err_p}")

    packed_p = [("mean", mean_p), ("std", std_p), ("obsMirrorSign", obs_sign), ("actMirrorSign", act_sign)]
    lmeta_p = []
    for i, (w, b, act) in enumerate(layers_p):
        packed_p.extend([(f"w{i}", w), (f"b{i}", b)])
        lmeta_p.append({"weight": f"w{i}", "bias": f"b{i}", "inDim": int(w.shape[1]), "outDim": int(w.shape[0]), "activation": act})
    blob_p, layout_p = _pack_tensors(packed_p)
    (policies_dir / "v1-neural-pose.bin").write_bytes(blob_p)

    v1_motions = [
        {"id": "stand", "label": "Stand", "face": "default", "goalDeg": list(V1_CANONICAL_POSTURES_DEG["stand"]), "support": list(V1_CANONICAL_SUPPORT["stand"])},
        {"id": "sit", "label": "Sit", "face": "happy", "goalDeg": list(V1_CANONICAL_POSTURES_DEG["sit"]), "support": list(V1_CANONICAL_SUPPORT["sit"])},
        {"id": "lay_down", "label": "Lay Down", "face": "sleep", "goalDeg": list(V1_CANONICAL_POSTURES_DEG["lay_down"]), "support": list(V1_CANONICAL_SUPPORT["lay_down"])},
        {"id": "crouch", "label": "Crouch", "face": "curious", "goalDeg": list(V1_CANONICAL_POSTURES_DEG["crouch"]), "support": list(V1_CANONICAL_SUPPORT["crouch"])},
        {"id": "bow", "label": "Bow", "face": "happy", "goalDeg": list(V1_CANONICAL_POSTURES_DEG["bow"]), "support": list(V1_CANONICAL_SUPPORT["bow"])},
        {"id": "stretch", "label": "Stretch", "face": "excited", "goalDeg": list(V1_CANONICAL_POSTURES_DEG["stretch"]), "support": list(V1_CANONICAL_SUPPORT["stretch"])},
        {"id": "wave_fr", "label": "Wave Right", "face": "wave", "goalDeg": list(V1_CANONICAL_POSTURES_DEG["wave_fr"]), "support": list(V1_CANONICAL_SUPPORT["wave_fr"])},
        {"id": "wave_fl", "label": "Wave Left", "face": "wave", "goalDeg": list(V1_CANONICAL_POSTURES_DEG["wave_fl"]), "support": list(V1_CANONICAL_SUPPORT["wave_fl"])},
    ]
    pose_manifest = {
        "schemaVersion": 1,
        "kind": "v1-neural-pose-mjlab",
        "modelId": V1_POSE_DIR.name,
        "observationSchema": meta_p.get("ainekio_schema", V1_POSE_SCHEMA),
        "checkpointSha256": meta_p.get("checkpoint_sha256", ""),
        "geometryId": pose_meta_file["geometry_id"],
        "controlHz": 50,
        "obsDim": int(mean_p.size),
        "featureDim": V1_POSE_FEATURES,
        "historySamples": V1_POSE_SAMPLES,
        "goalSliceStart": 33,
        "goalSliceEnd": 41,
        "residualScale": residual_scale,
        "jointCenterDeg": list(V1_JOINT_CENTER_DEG),
        "jointHalfSpanDeg": list(V1_JOINT_HALF_SPAN_DEG),
        "jointMinDeg": list(V1_JOINT_MIN_DEG),
        "jointMaxDeg": list(V1_JOINT_MAX_DEG),
        "obsMirrorPerm": [int(v) for v in obs_perm],
        "actMirrorPerm": [int(v) for v in act_perm],
        "weightsFile": "/sim/policies/v1-neural-pose.bin",
        "layers": lmeta_p,
        "tensors": layout_p,
        "motions": v1_motions,
        "onnxMaxAbsError": max_err_p,
        "goldenTests": golden_p,
    }
    (policies_dir / "v1-neural-pose.json").write_text(json.dumps(pose_manifest, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"Exported V1 Neural Pose ({len(blob_p)/1024:.1f} KB, ONNX max_err={max_err_p:.2e}, {len(v1_motions)} motions)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Export Ainekio V1 static-web simulator assets")
    parser.add_argument("--blend-file", type=Path, default=BLEND_FILE, help="Path to source .blend file")
    parser.add_argument("--glb-only", action="store_true", help="Export only public/assets/robots/ainekio-v1.glb")
    parser.add_argument("--policies-only", action="store_true", help="Export only V1 MuJoCo XML/config and neural policy bundles")
    args = parser.parse_args()

    if not args.policies_only:
        export_v1_glb(SIM_ROOT / "public/assets/robots/ainekio-v1.glb", blend_file=args.blend_file)
    if args.glb_only:
        return 0

    _load_v1_ml_deps()
    export_v1_mujoco_and_config(SIM_ROOT / "public/sim")
    export_v1_neural_policies(SIM_ROOT / "public/sim/policies")
    print("All Ainekio V1 static-web simulator assets exported & verified!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
