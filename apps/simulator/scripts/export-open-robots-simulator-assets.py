#!/usr/bin/env python3
"""
Export optimized, true-to-scale static web assets (.glb + MuJoCo .xml + .json)
for all 13 open-source / public-domain / CC0 production robots in simulator.ainek.io:

  1. soccer_omni     — Rhoban Robot Soccer Kit (MIT, 0.18 m, 0.95 kg, 3-omniwheel + kicker)
  2. turtlebot3      — ROBOTIS TurtleBot3 Burger (Apache-2.0, 0.19 m, 1.00 kg, diff-drive + LiDAR)
  3. mini_tank       — Quaternius Tracked UGV Tank (CC0, 1.65 m, 340 kg, skid-steer + turret/gun)
  4. perseverance    — NASA/JPL Mars 2020 Perseverance (US PD, 3.05 m, 1,025 kg, 6x6 + mast + arm)
  5. ingenuity       — NASA/JPL Ingenuity Mars Helicopter (US PD, 1.20 m span, 1.80 kg, coaxial)
  6. crazyflie2      — Bitcraze Crazyflie 2.1 Nano (MIT, 0.092 m, 0.027 kg, micro-quadrotor)
  7. barkour_vb      — Google DeepMind Barkour vB (Apache-2.0, 0.66 m, 14.5 kg, 12-DOF quadruped)
  8. solo12          — ODRI Solo-12 Quadruped (BSD-3-Clause, 0.48 m, 2.50 kg, 12-DOF quadruped)
  9. toddlerbot      — Stanford ToddlerBot 2XC (MIT, 0.54 m, 3.45 kg, 20-DOF miniature humanoid)
 10. berkeley_biped  — UC Berkeley Humanoid (BSD-3-Clause, 0.87 m, 16.1 kg, 12-DOF biped)
 11. robotis_op3     — ROBOTIS OP3 Humanoid (Apache-2.0, 0.51 m, 3.50 kg, 20-DOF humanoid)
 12. mecha_george    — Heavy Reverse-Knee Mecha George (CC0, 6.26 m, 6,400 kg, 16-DOF giant mech)
 13. mecha_leela     — Scout Walker Mecha Leela (CC0, 4.99 m, 3,800 kg, 12-DOF giant scout mech)
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

AINEKIO_ROOT = Path("/home/greggles/Ainekio")
SIM_ROOT = AINEKIO_ROOT / "apps/simulator"
SRC_DIR = AINEKIO_ROOT / "third_party/simulator-open-robots/sources"
OUT_GLB_DIR = SIM_ROOT / "public/assets/robots"
OUT_SIM_DIR = SIM_ROOT / "public/sim/robots"

BLENDER_BIN = Path("/home/greggles/blender-5.2.2-linux-x64/blender")
GLTF_TRANSFORM = Path("/home/greggles/Merkin/node_modules/.bin/gltf-transform")


BLENDER_WORKER_CODE = r'''
import json
import math
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import bmesh
import bpy
import mathutils

argv = sys.argv[sys.argv.index("--") + 1 :]
SRC_DIR = Path(argv[0])
RAW_OUT_DIR = Path(argv[1])
META_OUT_PATH = Path(argv[2])
ONLY_IDS = set(argv[3].split(",")) if len(argv) > 3 and argv[3] else set()

# Exact orthogonal basis isomorphism P = R_z(-90 deg):
# MuJoCo (+X fwd, +Y left, +Z up) -> Blender (+X left, -Y fwd, +Z up) -> glTF/Three (+X left, +Y up, +Z fwd)
P_MJ_TO_BL = mathutils.Matrix((
    ( 0.0, 1.0, 0.0, 0.0),
    (-1.0, 0.0, 0.0, 0.0),
    ( 0.0, 0.0, 1.0, 0.0),
    ( 0.0, 0.0, 0.0, 1.0),
))
P_BL_TO_MJ = P_MJ_TO_BL.inverted()


def vec_mj_to_bl(v) -> mathutils.Vector:
    return mathutils.Vector((float(v[1]), -float(v[0]), float(v[2])))


def vec_bl_to_mj(v) -> tuple[float, float, float]:
    return (round(-float(v[1]), 6), round(float(v[0]), 6), round(float(v[2]), 6))


def vec_mj_to_three(v) -> list[float]:
    return [round(float(v[1]), 6), round(float(v[2]), 6), round(float(v[0]), 6)]


def mat_mj_to_bl(pos_mj, quat_wxyz_mj) -> mathutils.Matrix:
    q = mathutils.Quaternion([float(x) for x in quat_wxyz_mj])
    if q.magnitude > 1e-8:
        q.normalize()
    t_mj = mathutils.Matrix.Translation([float(x) for x in pos_mj]) @ q.to_matrix().to_4x4()
    return P_MJ_TO_BL @ t_mj @ P_BL_TO_MJ


def parse_vec(s: str | None, default: tuple[float, ...]) -> tuple[float, ...]:
    if not s:
        return default
    return tuple(float(x) for x in s.split())


def elem_pose_mj(elem: ET.Element) -> tuple[tuple[float, float, float], mathutils.Quaternion]:
    pos = parse_vec(elem.attrib.get("pos"), (0.0, 0.0, 0.0))
    if "quat" in elem.attrib:
        w, x, y, z = parse_vec(elem.attrib["quat"], (1.0, 0.0, 0.0, 0.0))
        q = mathutils.Quaternion((w, x, y, z))
        if q.magnitude > 1e-8:
            q.normalize()
    elif "euler" in elem.attrib:
        rx, ry, rz = parse_vec(elem.attrib["euler"], (0.0, 0.0, 0.0))
        q = mathutils.Euler((rx, ry, rz), "XYZ").to_quaternion()
    else:
        q = mathutils.Quaternion((1.0, 0.0, 0.0, 0.0))
    return (pos[0], pos[1], pos[2]), q


def reset_clean_scene() -> bpy.types.Scene:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.unit_settings.system = "METRIC"
    sc.unit_settings.scale_length = 1.0
    return sc


def make_pbr_mat(
    name: str,
    rgba: tuple[float, float, float, float],
    metallic: float = 0.24,
    roughness: float = 0.40,
) -> bpy.types.Material:
    m = bpy.data.materials.get(name)
    if m is not None:
        return m
    m = bpy.data.materials.new(name=name)
    m.use_nodes = True
    m.diffuse_color = rgba
    m.metallic = metallic
    m.roughness = roughness
    bsdf = m.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = rgba
        bsdf.inputs["Metallic"].default_value = metallic
        bsdf.inputs["Roughness"].default_value = roughness
    return m


def fix_unlit_materials(objs: list[bpy.types.Object]) -> None:
    seen = set()
    for obj in objs:
        if obj.type != "MESH":
            continue
        for slot in obj.material_slots:
            mat = slot.material
            if mat is None or mat in seen:
                continue
            seen.add(mat)
            if not mat.use_nodes or mat.node_tree is None:
                continue
            nt = mat.node_tree
            bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
            tex_node = next((n for n in nt.nodes if n.type == "TEX_IMAGE" and n.image is not None), None)
            out_node = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None)
            if bsdf is None and out_node is not None:
                img = tex_node.image if tex_node is not None else None
                nt.nodes.clear()
                out_node = nt.nodes.new("ShaderNodeOutputMaterial")
                bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
                bsdf.inputs["Metallic"].default_value = 0.25
                bsdf.inputs["Roughness"].default_value = 0.46
                nt.links.new(bsdf.outputs["BSDF"], out_node.inputs["Surface"])
                if img is not None:
                    tn = nt.nodes.new("ShaderNodeTexImage")
                    tn.image = img
                    nt.links.new(tn.outputs["Color"], bsdf.inputs["Base Color"])
                    mat.diffuse_color = (0.76, 0.78, 0.76, 1.0)
                else:
                    bsdf.inputs["Base Color"].default_value = (0.72, 0.74, 0.78, 1.0)


def import_stl_datablock(filepath: Path, name: str) -> bpy.types.Mesh:
    before = set(bpy.data.objects)
    bpy.ops.wm.stl_import(filepath=str(filepath))
    created = [o for o in bpy.data.objects if o not in before]
    obj = created[0]
    mesh = obj.data
    mesh.name = name
    bpy.data.objects.remove(obj, do_unlink=True)
    bm = bmesh.new()
    bm.from_mesh(mesh)
    # Weld duplicate STL triangle vertices WITHOUT splitting sharp edges yet,
    # so subsequent mesh simplification stays 100% watertight with zero holes!
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-6)
    bmesh.ops.triangulate(bm, faces=bm.faces)
    for f in bm.faces:
        f.smooth = True
    bm.to_mesh(mesh)
    bm.free()
    mesh.update()
    return mesh


def import_obj_datablocks(filepath: Path, prefix: str) -> list[bpy.types.Mesh]:
    before = set(bpy.data.objects)
    bpy.ops.wm.obj_import(filepath=str(filepath), forward_axis="Y", up_axis="Z")
    created = [o for o in bpy.data.objects if o not in before and o.type == "MESH"]
    out = []
    for idx, o in enumerate(created):
        m = o.data
        m.name = f"{prefix}_{idx}"
        bpy.data.objects.remove(o, do_unlink=True)
        for p in m.polygons:
            p.use_smooth = True
        out.append(m)
    return out


def join_and_decimate_children(
    parent_node: bpy.types.Object,
    max_tris: int,
    label: str,
    preserve_normals: bool = False,
) -> int:
    direct_meshes = [c for c in parent_node.children if c.type == "MESH"]
    if not direct_meshes:
        return 0
    bpy.context.view_layer.update()
    if len(direct_meshes) > 1:
        bpy.ops.object.select_all(action="DESELECT")
        for m in direct_meshes:
            m.select_set(True)
        bpy.context.view_layer.objects.active = direct_meshes[0]
        bpy.ops.object.join()
        merged = bpy.context.active_object
    else:
        merged = direct_meshes[0]

    merged.name = f"{label}_Mesh"
    # Bake any local scale into mesh vertices cleanly while keeping parent_node pivot intact!
    local_mat = merged.matrix_local.copy()
    merged.data = merged.data.copy()
    merged.data.transform(local_mat)
    merged.matrix_local = mathutils.Matrix.Identity(4)

    bm = bmesh.new()
    bm.from_mesh(merged.data)
    if not preserve_normals:
        bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-6)
    bmesh.ops.triangulate(bm, faces=bm.faces)
    bm.to_mesh(merged.data)
    bm.free()
    merged.data.update()

    cur_tris = len(merged.data.polygons)
    decimated = False
    if max_tris > 0 and cur_tris > max_tris and max_tris >= 120:
        ratio = max(0.04, min(0.96, max_tris / float(cur_tris)))
        bpy.ops.object.select_all(action="DESELECT")
        merged.select_set(True)
        bpy.context.view_layer.objects.active = merged
        mod = merged.modifiers.new(name="Decimate", type="DECIMATE")
        mod.decimate_type = "COLLAPSE"
        mod.ratio = ratio
        mod.use_collapse_triangulate = True
        bpy.ops.object.modifier_apply(modifier=mod.name)
        decimated = True

    if not preserve_normals or decimated:
        # Split sharp >38 deg CAD edges ONLY AFTER simplification so surfaces stay crisp & watertight!
        bm = bmesh.new()
        bm.from_mesh(merged.data)
        bmesh.ops.triangulate(bm, faces=bm.faces)
        sharp = [e for e in bm.edges if len(e.link_faces) == 2 and e.calc_face_angle(0.0) > math.radians(38.0)]
        if sharp:
            bmesh.ops.split_edges(bm, edges=sharp)
        for f in bm.faces:
            f.smooth = True
        bm.to_mesh(merged.data)
        bm.free()
        merged.data.update()

    return len(merged.data.polygons)


def world_bounds_bl(root_obj: bpy.types.Object) -> tuple[mathutils.Vector, mathutils.Vector, int]:
    bpy.context.view_layer.update()
    deps = bpy.context.evaluated_depsgraph_get()
    mn = mathutils.Vector((1e9, 1e9, 1e9))
    mx = mathutils.Vector((-1e9, -1e9, -1e9))
    tris = 0
    stack = [root_obj]
    while stack:
        o = stack.pop()
        stack.extend(o.children)
        if o.type != "MESH":
            continue
        ev = o.evaluated_get(deps)
        me = ev.to_mesh()
        if me and len(me.vertices) > 0:
            tris += len(me.polygons)
            mw = ev.matrix_world
            for v in me.vertices:
                wv = mw @ v.co
                mn.x = min(mn.x, wv.x)
                mn.y = min(mn.y, wv.y)
                mn.z = min(mn.z, wv.z)
                mx.x = max(mx.x, wv.x)
                mx.y = max(mx.y, wv.y)
                mx.z = max(mx.z, wv.z)
        ev.to_mesh_clear()
    return mn, mx, tris


def export_robot_glb(
    robot_id: str,
    robot_root: bpy.types.Object,
    rig_joints_three: list[dict],
    chin_cam_three: list[float],
    chin_cam_pitch: float,
    label_height_m: float,
    extra_rig_spec: dict | None = None,
) -> dict:
    # Attach compact rig metadata directly into RobotRoot.userData via glTF extras!
    spec_payload = {
        "joints": rig_joints_three,
        "chinCamPos": [round(x, 5) for x in chin_cam_three],
        "chinCamPitch": round(chin_cam_pitch, 4),
        "labelHeight": round(label_height_m, 3),
    }
    if extra_rig_spec:
        spec_payload.update(extra_rig_spec)
    robot_root["rigSpecJson"] = json.dumps(spec_payload, separators=(",", ":"))

    mn, mx, total_tris = world_bounds_bl(robot_root)
    out_glb = RAW_OUT_DIR / f"{robot_id}.glb"
    bpy.ops.export_scene.gltf(
        filepath=str(out_glb),
        export_format="GLB",
        export_yup=True,
        export_apply=False,
        export_extras=True,
        export_animations=False,
        export_skins=False,
        export_lights=False,
        export_cameras=False,
    )
    dims_bl = mx - mn
    # Dimensions [length_X_mj, width_Y_mj, height_Z_mj]
    dims_m = [round(float(dims_bl.y), 4), round(float(dims_bl.x), 4), round(float(dims_bl.z), 4)]
    min_z_rel_root = round(float(mn.z - robot_root.matrix_world.translation.z), 5)
    print(f"[Exported Raw GLB] {robot_id}: tris={total_tris:,}, dims={dims_m} m, min_z_rel_root={min_z_rel_root} m")
    return {
        "id": robot_id,
        "triangles": total_tris,
        "dimensionsM": dims_m,
        "minZRelRootM": min_z_rel_root,
        "rigJointCount": len(rig_joints_three),
    }


def make_empty_bl(name: str, parent: bpy.types.Object | None, mat_bl: mathutils.Matrix) -> bpy.types.Object:
    e = bpy.data.objects.new(name, None)
    e.empty_display_type = "PLAIN_AXES"
    e.empty_display_size = 0.02
    bpy.context.scene.collection.objects.link(e)
    if parent is not None:
        e.parent = parent
    e.rotation_mode = "QUATERNION"
    e.matrix_local = mat_bl
    return e


# ---------------------------------------------------------------------------
# Generic MJCF Importer & Hierarchy Builder
# ---------------------------------------------------------------------------
def build_mjcf_robot(
    robot_id: str,
    xml_path: Path,
    active_joint_names: list[str],
    baked_joint_rad: dict[str, float],
    root_yaw_mj_rad: float,
    skip_mesh_substrings: tuple[str, ...],
    total_tri_budget: int,
    chin_cam_mj: tuple[float, float, float],
    chin_cam_pitch: float,
    label_height_m: float,
) -> dict:
    reset_clean_scene()
    tree = ET.parse(xml_path)
    mj_root = tree.getroot()
    base_dir = xml_path.parent
    compiler = mj_root.find("compiler")
    meshdir = compiler.attrib.get("meshdir", "") if compiler is not None else ""
    mesh_root = base_dir / meshdir if meshdir else base_dir

    default_geom: dict[str, dict[str, str]] = {}
    default_joint: dict[str, dict[str, str]] = {}
    global_scale = (1.0, 1.0, 1.0)

    def walk_def(el: ET.Element, inh_g: dict[str, str], inh_j: dict[str, str]) -> None:
        nonlocal global_scale
        cls = el.attrib.get("class", "__root__")
        cg = dict(inh_g)
        cj = dict(inh_j)
        mel = el.find("mesh")
        if mel is not None and "scale" in mel.attrib and cls == "__root__":
            global_scale = parse_vec(mel.attrib["scale"], (1.0, 1.0, 1.0))
        gel = el.find("geom")
        if gel is not None:
            cg.update(gel.attrib)
        jel = el.find("joint")
        if jel is not None:
            cj.update(jel.attrib)
        default_geom[cls] = cg
        default_joint[cls] = cj
        for ch in el.findall("default"):
            walk_def(ch, cg, cj)

    for td in mj_root.findall("default"):
        walk_def(td, {}, {})

    mesh_files: dict[str, tuple[Path, tuple[float, float, float]]] = {}
    mj_mats: dict[str, bpy.types.Material] = {}
    asset_el = mj_root.find("asset")
    if asset_el is not None:
        for mat_el in asset_el.findall("material"):
            mn = mat_el.attrib.get("name", "mat")
            rgba = parse_vec(mat_el.attrib.get("rgba"), (0.72, 0.75, 0.80, 1.0))
            mj_mats[mn] = make_pbr_mat(f"{robot_id}_{mn}", rgba)
        for m_el in asset_el.findall("mesh"):
            f_rel = m_el.attrib.get("file", "")
            if not f_rel:
                continue
            fp = mesh_root / f_rel
            if not fp.exists():
                fp = base_dir / f_rel
            mname = m_el.attrib.get("name") or Path(f_rel).stem
            msc = parse_vec(m_el.attrib.get("scale"), global_scale)
            mesh_files[mname] = (fp, msc)

    fallback_mat = make_pbr_mat(f"{robot_id}_cad", (0.74, 0.77, 0.82, 1.0))
    db_cache: dict[Path, list[bpy.types.Mesh]] = {}

    def get_dbs(fp: Path, key: str) -> list[bpy.types.Mesh]:
        if fp in db_cache:
            return db_cache[fp]
        if fp.suffix.lower() == ".stl":
            dbs = [import_stl_datablock(fp, key)]
        elif fp.suffix.lower() == ".obj":
            dbs = import_obj_datablocks(fp, key)
        else:
            dbs = []
        db_cache[fp] = dbs
        return dbs

    robot_root = make_empty_bl("RobotRoot", None, mathutils.Matrix.Identity(4))
    active_index_map = {jn: idx for idx, jn in enumerate(active_joint_names)}
    joint_nodes_bl: dict[int, bpy.types.Object] = {}
    joint_info_out: dict[int, dict] = {}
    extracted_tree_bodies: list[dict] = []

    wb = mj_root.find("worldbody")
    top_body = wb.findall("body")[0]

    q_root_yaw = mathutils.Quaternion((0.0, 0.0, 1.0), root_yaw_mj_rad)
    t_root_yaw_mj = q_root_yaw.to_matrix().to_4x4()

    def attach_geoms(body_el: ET.Element, target_pivot: bpy.types.Object, rel_mj: mathutils.Matrix, childclass: str) -> None:
        for g_el in body_el.findall("geom"):
            gcls = g_el.attrib.get("class", childclass)
            props = dict(default_geom.get("__root__", {}))
            if childclass in default_geom:
                props.update(default_geom[childclass])
            if gcls in default_geom:
                props.update(default_geom[gcls])
            props.update(g_el.attrib)
            if "collision" in gcls or props.get("group") == "3":
                continue
            mkey = props.get("mesh")
            if not mkey or mkey not in mesh_files:
                continue
            if any(sub in mkey.lower() for sub in skip_mesh_substrings):
                continue
            fp, msc = mesh_files[mkey]
            if not fp.exists() or "collision" in fp.stem.lower():
                continue
            mat = fallback_mat
            if "material" in props and props["material"] in mj_mats:
                mat = mj_mats[props["material"]]
            elif "rgba" in props:
                rgba = parse_vec(props["rgba"], (0.74, 0.77, 0.82, 1.0))
                mat = make_pbr_mat(f"{robot_id}_c_{rgba[0]:.2f}_{rgba[1]:.2f}_{rgba[2]:.2f}", rgba)

            gpos, gquat = elem_pose_mj(g_el)
            t_geom_mj = (
                rel_mj
                @ mathutils.Matrix.Translation(gpos)
                @ gquat.to_matrix().to_4x4()
                @ mathutils.Matrix.Diagonal((msc[0], msc[1], msc[2], 1.0))
            )
            # Raw STL/OBJ vertices are in MJCF local coords, so map v_mj -> target_pivot_bl via P_MJ_TO_BL @ t_geom_mj!
            t_geom_bl = P_MJ_TO_BL @ t_geom_mj
            for db in get_dbs(fp, mkey):
                inst = bpy.data.objects.new(f"{robot_id}_{mkey}", db.copy())
                bpy.context.scene.collection.objects.link(inst)
                inst.parent = target_pivot
                inst.matrix_local = t_geom_bl
                inst.data.materials.clear()
                inst.data.materials.append(mat)

    def walk_mj_body(
        body_el: ET.Element,
        cur_pivot: bpy.types.Object,
        cur_pivot_idx: int | None,
        accum_mj: mathutils.Matrix,
        inh_class: str,
    ) -> float:
        """Walk MJCF bodies; returns total mass folded into cur_pivot."""
        ccls = body_el.attrib.get("childclass", inh_class)
        bpos, bquat = elem_pose_mj(body_el)
        t_local_mj = accum_mj @ mathutils.Matrix.Translation(bpos) @ bquat.to_matrix().to_4x4()

        # Check joints on this body
        body_joints = body_el.findall("joint")
        matched_active: tuple[int, ET.Element, dict[str, str]] | None = None
        for j_el in body_joints:
            jn = j_el.attrib.get("name", "")
            jcls = j_el.attrib.get("class", ccls)
            jprops = dict(default_joint.get("__root__", {}))
            if ccls in default_joint:
                jprops.update(default_joint[ccls])
            if jcls in default_joint:
                jprops.update(default_joint[jcls])
            jprops.update(j_el.attrib)
            if jn in active_index_map:
                matched_active = (active_index_map[jn], j_el, jprops)
            elif jn in baked_joint_rad:
                jtype = jprops.get("type", "hinge")
                axis = mathutils.Vector(parse_vec(jprops.get("axis"), (0.0, 0.0, 1.0))).normalized()
                val = baked_joint_rad[jn]
                if jtype == "hinge":
                    t_local_mj = t_local_mj @ mathutils.Quaternion(axis, val).to_matrix().to_4x4()

        iner = body_el.find("inertial")
        own_mass = float(iner.attrib.get("mass", 0.02)) if iner is not None else 0.02

        if matched_active is not None:
            j_idx, j_el, jprops = matched_active
            jn = j_el.attrib["name"]
            jtype = jprops.get("type", "hinge")
            axis_mj = mathutils.Vector(parse_vec(jprops.get("axis"), (0.0, 0.0, 1.0))).normalized()
            jpos_mj = parse_vec(jprops.get("pos"), (0.0, 0.0, 0.0))
            if any(abs(v) > 1e-7 for v in jpos_mj):
                t_local_mj = t_local_mj @ mathutils.Matrix.Translation(jpos_mj)

            t_pivot_bl = P_MJ_TO_BL @ t_local_mj @ P_BL_TO_MJ
            new_pivot = make_empty_bl(f"Joint_{j_idx}", cur_pivot, t_pivot_bl)
            joint_nodes_bl[j_idx] = new_pivot

            pos_mj_out = tuple(round(float(v), 6) for v in t_local_mj.to_translation())
            quat_mj_out = tuple(round(float(v), 6) for v in t_local_mj.to_quaternion())
            if "range" in jprops and jprops.get("limited") != "false":
                rng = parse_vec(jprops.get("range"), (-3.14159, 3.14159))
            else:
                rng = (-1e6, 1e6)

            attach_geoms(body_el, new_pivot, mathutils.Matrix.Identity(4), ccls)
            sub_mass = own_mass
            for sb in body_el.findall("body"):
                sub_mass += walk_mj_body(sb, new_pivot, j_idx, mathutils.Matrix.Identity(4), ccls)

            joint_info_out[j_idx] = {
                "index": j_idx,
                "name": jn,
                "parentIndex": cur_pivot_idx,
                "kind": "slide" if jtype == "slide" else "hinge",
                "posMj": list(pos_mj_out),
                "quatMj": list(quat_mj_out),
                "axisMj": [round(float(axis_mj.x), 6), round(float(axis_mj.y), 6), round(float(axis_mj.z), 6)],
                "axisThree": vec_mj_to_three(axis_mj),
                "range": [round(float(rng[0]), 5), round(float(rng[1]), 5)],
                "massKg": round(max(0.015, sub_mass), 5),
            }
            return 0.0
        else:
            attach_geoms(body_el, cur_pivot, t_local_mj, ccls)
            folded_mass = own_mass
            for sb in body_el.findall("body"):
                folded_mass += walk_mj_body(sb, cur_pivot, cur_pivot_idx, t_local_mj, ccls)
            return folded_mass

    # Top torso body: attach geoms relative to RobotRoot (with optional root_yaw_mj_rad)
    top_ccls = top_body.attrib.get("childclass", "")
    top_iner = top_body.find("inertial")
    root_mass = float(top_iner.attrib.get("mass", 0.5)) if top_iner is not None else 0.5
    attach_geoms(top_body, robot_root, t_root_yaw_mj, top_ccls)
    for sb in top_body.findall("body"):
        root_mass += walk_mj_body(sb, robot_root, None, t_root_yaw_mj, top_ccls)

    # Join (& optionally simplify ultra-dense CAD links) on RobotRoot and every Joint_k cleanly!
    n_links = 1 + len(joint_nodes_bl)
    if total_tri_budget <= 0:
        join_and_decimate_children(robot_root, 0, f"{robot_id}_Root")
        for j_idx, j_piv in sorted(joint_nodes_bl.items()):
            join_and_decimate_children(j_piv, 0, f"{robot_id}_J{j_idx}")
    else:
        per_link_budget = max(1800, int(total_tri_budget / max(1.0, n_links + 1.5)))
        join_and_decimate_children(robot_root, int(per_link_budget * 2.5), f"{robot_id}_Root")
        for j_idx, j_piv in sorted(joint_nodes_bl.items()):
            join_and_decimate_children(j_piv, per_link_budget, f"{robot_id}_J{j_idx}")

    rig_joints_three = []
    ordered_joints = []
    for j_idx in range(len(active_joint_names)):
        info = joint_info_out[j_idx]
        ordered_joints.append(info)
        rig_joints_three.append({
            "node": f"Joint_{j_idx}",
            "kind": info["kind"],
            "axis": info["axisThree"],
        })

    exp = export_robot_glb(
        robot_id,
        robot_root,
        rig_joints_three,
        vec_mj_to_three(chin_cam_mj),
        chin_cam_pitch,
        label_height_m,
    )
    exp["rootMassKg"] = round(max(0.05, root_mass), 5)
    exp["joints"] = ordered_joints
    return exp


# ---------------------------------------------------------------------------
# Custom Builders for URDF / GLB / Mecha Robots
# ---------------------------------------------------------------------------
def build_turtlebot3() -> dict:
    robot_id = "turtlebot3"
    reset_clean_scene()
    mesh_dir = SRC_DIR / "turtlebot3_apache2/meshes"
    chassis_mat = make_pbr_mat("tb3_chassis", (0.20, 0.23, 0.28, 1.0), metallic=0.22, roughness=0.42)
    tire_mat = make_pbr_mat("tb3_tire", (0.10, 0.11, 0.13, 1.0), metallic=0.06, roughness=0.75)
    lidar_mat = make_pbr_mat("tb3_lidar", (0.10, 0.56, 0.86, 1.0), metallic=0.42, roughness=0.28)

    robot_root = make_empty_bl("RobotRoot", None, mathutils.Matrix.Identity(4))

    def place_tb3_stl(stl_name: str, parent: bpy.types.Object, pos_mj, mat):
        db = import_stl_datablock(mesh_dir / stl_name, stl_name)
        o = bpy.data.objects.new(stl_name, db)
        bpy.context.scene.collection.objects.link(o)
        o.parent = parent
        t_mj = mathutils.Matrix.Translation(pos_mj) @ mathutils.Matrix.Diagonal((0.001, 0.001, 0.001, 1.0))
        o.matrix_local = P_MJ_TO_BL @ t_mj
        o.data.materials.append(mat)

    # RobotRoot at wheel axle center z=0.033 m above floor -> base_link is at z=-0.023 m
    place_tb3_stl("burger_base.stl", robot_root, (-0.032, 0.0, -0.023), chassis_mat)

    j0 = make_empty_bl("Joint_0", robot_root, mat_mj_to_bl((0.0, 0.080, 0.0), (1, 0, 0, 0)))
    place_tb3_stl("left_tire.stl", j0, (0.0, 0.0, 0.0), tire_mat)

    j1 = make_empty_bl("Joint_1", robot_root, mat_mj_to_bl((0.0, -0.080, 0.0), (1, 0, 0, 0)))
    place_tb3_stl("right_tire.stl", j1, (0.0, 0.0, 0.0), tire_mat)

    j2 = make_empty_bl("Joint_2", robot_root, mat_mj_to_bl((-0.032, 0.0, 0.149), (1, 0, 0, 0)))
    place_tb3_stl("lds.stl", j2, (0.0, 0.0, 0.0), lidar_mat)

    join_and_decimate_children(robot_root, 0, "tb3_root")
    join_and_decimate_children(j0, 0, "tb3_wl")
    join_and_decimate_children(j1, 0, "tb3_wr")
    join_and_decimate_children(j2, 0, "tb3_lds")

    joints = [
        {"index": 0, "name": "left_wheel", "parentIndex": None, "kind": "hinge", "posMj": [0.0, 0.080, 0.0], "quatMj": [1, 0, 0, 0], "axisMj": [0, 1, 0], "axisThree": vec_mj_to_three((0, 1, 0)), "range": [-1e6, 1e6], "massKg": 0.06},
        {"index": 1, "name": "right_wheel", "parentIndex": None, "kind": "hinge", "posMj": [0.0, -0.080, 0.0], "quatMj": [1, 0, 0, 0], "axisMj": [0, 1, 0], "axisThree": vec_mj_to_three((0, 1, 0)), "range": [-1e6, 1e6], "massKg": 0.06},
        {"index": 2, "name": "lidar_spin", "parentIndex": None, "kind": "hinge", "posMj": [-0.032, 0.0, 0.149], "quatMj": [1, 0, 0, 0], "axisMj": [0, 0, 1], "axisThree": vec_mj_to_three((0, 0, 1)), "range": [-1e6, 1e6], "massKg": 0.08},
    ]
    rig_three = [{"node": f"Joint_{j['index']}", "kind": "hinge", "axis": j["axisThree"]} for j in joints]
    exp = export_robot_glb(robot_id, robot_root, rig_three, vec_mj_to_three((0.045, 0.0, 0.105)), -0.06, 0.25)
    exp["rootMassKg"] = 0.80
    exp["joints"] = joints
    return exp


def build_solo12() -> dict:
    robot_id = "solo12"
    reset_clean_scene()
    mesh_dir = SRC_DIR / "solo12_bsd/meshes"
    shell_mat = make_pbr_mat("solo_ivory", (0.86, 0.88, 0.92, 1.0), metallic=0.08, roughness=0.36)
    dark_mat = make_pbr_mat("solo_carbon", (0.15, 0.17, 0.21, 1.0), metallic=0.25, roughness=0.42)
    accent_mat = make_pbr_mat("solo_cyan", (0.12, 0.58, 0.86, 1.0), metallic=0.35, roughness=0.32)

    db_cache = {}
    def place_stl(stl_name: str, parent: bpy.types.Object, pos_mj, mat):
        if stl_name not in db_cache:
            db_cache[stl_name] = import_stl_datablock(mesh_dir / stl_name, stl_name)
        o = bpy.data.objects.new(stl_name, db_cache[stl_name].copy())
        bpy.context.scene.collection.objects.link(o)
        o.parent = parent
        o.matrix_local = P_MJ_TO_BL @ mathutils.Matrix.Translation(pos_mj)
        o.data.materials.append(mat)

    robot_root = make_empty_bl("RobotRoot", None, mathutils.Matrix.Identity(4))
    place_stl("solo_12_base.stl", robot_root, (0, 0, 0), shell_mat)

    legs = [
        ("fl", True, False, "solo12_hip_fe_fl.stl"),
        ("fr", True, True, "solo12_hip_fe_fr.stl"),
        ("hl", False, False, "solo12_hip_fe_hl.stl"),
        ("hr", False, True, "solo12_hip_fe_hr.stl"),
    ]
    joints = []
    pivots = []
    for leg_idx, (tag, is_front, is_right, hip_stl) in enumerate(legs):
        sx = 1.0 if is_front else -1.0
        sy = -1.0 if is_right else 1.0
        b = leg_idx * 3

        p_haa = (sx * 0.21410, sy * 0.08750, 0.0)
        j_haa = make_empty_bl(f"Joint_{b}", robot_root, mat_mj_to_bl(p_haa, (1, 0, 0, 0)))
        place_stl(hip_stl, j_haa, (sx * 0.01950, 0.0, 0.0), accent_mat)

        p_hfe = (-sx * 0.01950, sy * 0.01400, 0.0)
        j_hfe = make_empty_bl(f"Joint_{b+1}", j_haa, mat_mj_to_bl(p_hfe, (1, 0, 0, 0)))
        upper_stl = "without_foot_solo_upper_leg_right_side.stl" if is_right else "without_foot_solo_upper_leg_left_side.stl"
        place_stl(upper_stl, j_hfe, (0, 0, 0), shell_mat)

        p_kfe = (0.0, sy * 0.03745, -0.16000)
        j_kfe = make_empty_bl(f"Joint_{b+2}", j_hfe, mat_mj_to_bl(p_kfe, (1, 0, 0, 0)))
        lower_stl = "with_foot_solo_lower_leg_right_side.stl" if is_right else "with_foot_solo_lower_leg_left_side.stl"
        place_stl(lower_stl, j_kfe, (0, 0, 0), dark_mat)
        place_stl("solo_foot.stl", j_kfe, (0.0, sy * 0.009, -0.160), accent_mat)

        pivots.extend([j_haa, j_hfe, j_kfe])
        joints.extend([
            {"index": b, "name": f"{tag}_haa", "parentIndex": None, "kind": "hinge", "posMj": list(p_haa), "quatMj": [1, 0, 0, 0], "axisMj": [1, 0, 0], "axisThree": vec_mj_to_three((1, 0, 0)), "range": [-0.9, 0.9], "massKg": 0.14},
            {"index": b+1, "name": f"{tag}_hfe", "parentIndex": b, "kind": "hinge", "posMj": list(p_hfe), "quatMj": [1, 0, 0, 0], "axisMj": [0, 1, 0], "axisThree": vec_mj_to_three((0, 1, 0)), "range": [-1.9, 1.9], "massKg": 0.15},
            {"index": b+2, "name": f"{tag}_kfe", "parentIndex": b+1, "kind": "hinge", "posMj": list(p_kfe), "quatMj": [1, 0, 0, 0], "axisMj": [0, 1, 0], "axisThree": vec_mj_to_three((0, 1, 0)), "range": [-2.6, 2.6], "massKg": 0.12},
        ])

    join_and_decimate_children(robot_root, 0, "solo_base")
    for idx, pv in enumerate(pivots):
        join_and_decimate_children(pv, 0, f"solo_j{idx}")

    rig_three = [{"node": f"Joint_{j['index']}", "kind": "hinge", "axis": j["axisThree"]} for j in joints]
    exp = export_robot_glb(robot_id, robot_root, rig_three, vec_mj_to_three((0.235, 0.0, 0.035)), -0.08, 0.34)
    exp["rootMassKg"] = 1.16
    exp["joints"] = joints
    return exp


def build_crazyflie2() -> dict:
    robot_id = "crazyflie2"
    reset_clean_scene()
    asset_dir = SRC_DIR / "crazyflie2_mit/assets"
    mats = {
        "cf2_0": make_pbr_mat("cf2_prop", (0.78, 0.84, 0.96, 1.0), metallic=0.1, roughness=0.3),
        "cf2_1": make_pbr_mat("cf2_pcb", (0.09, 0.22, 0.11, 1.0), metallic=0.15, roughness=0.38),
        "cf2_2": make_pbr_mat("cf2_gold", (0.96, 0.84, 0.42, 1.0), metallic=0.85, roughness=0.22),
        "cf2_3": make_pbr_mat("cf2_plastic", (0.63, 0.66, 0.69, 1.0), metallic=0.15, roughness=0.4),
        "cf2_4": make_pbr_mat("cf2_chrome", (0.88, 0.90, 0.92, 1.0), metallic=0.82, roughness=0.20),
        "cf2_5": make_pbr_mat("cf2_frame", (0.14, 0.15, 0.18, 1.0), metallic=0.2, roughness=0.45),
        "cf2_6": make_pbr_mat("cf2_white", (0.94, 0.95, 0.97, 1.0), metallic=0.05, roughness=0.35),
    }

    robot_root = make_empty_bl("RobotRoot", None, mathutils.Matrix.Identity(4))
    prop_objs: list[bpy.types.Object] = []

    for idx in range(7):
        key = f"cf2_{idx}"
        dbs = import_obj_datablocks(asset_dir / f"{key}.obj", key)
        for db in dbs:
            o = bpy.data.objects.new(key, db)
            bpy.context.scene.collection.objects.link(o)
            o.parent = robot_root
            o.matrix_local = P_MJ_TO_BL
            o.data.materials.append(mats[key])
            if idx == 0:
                bpy.ops.object.select_all(action="DESELECT")
                o.select_set(True)
                bpy.context.view_layer.objects.active = o
                bpy.ops.mesh.separate(type="LOOSE")
                prop_objs.extend(list(bpy.context.selected_objects))

    # Shift vertically so bottom of Crazyflie motor mounts is at z = -0.015 m (standingRootHeightM = 0.015 m)
    mn, mx, _ = world_bounds_bl(robot_root)
    z_shift = -0.015 - mn.z
    for ch in list(robot_root.children):
        ch.matrix_local = mathutils.Matrix.Translation((0, 0, z_shift)) @ ch.matrix_local

    bpy.context.view_layer.update()
    # Cluster loose cf2_0 islands by (x, y) into the exact 4 propellers!
    clusters: list[list[tuple[bpy.types.Object, mathutils.Vector]]] = []
    for po in prop_objs:
        bb = [po.matrix_world @ mathutils.Vector(c) for c in po.bound_box]
        c_bl = sum(bb, mathutils.Vector((0, 0, 0))) / 8.0
        placed = False
        for cl in clusters:
            ref = cl[0][1]
            if math.hypot(c_bl.x - ref.x, c_bl.y - ref.y) < 0.035:
                cl.append((po, c_bl))
                placed = True
                break
        if not placed:
            clusters.append([(po, c_bl)])

    prop_centers: list[tuple[bpy.types.Object, mathutils.Vector]] = []
    for cl in clusters:
        bpy.ops.object.select_all(action="DESELECT")
        for po, _ in cl:
            po.select_set(True)
        bpy.context.view_layer.objects.active = cl[0][0]
        if len(cl) > 1:
            bpy.ops.object.join()
        merged_p = bpy.context.active_object
        bb = [merged_p.matrix_world @ mathutils.Vector(c) for c in merged_p.bound_box]
        c_bl = sum(bb, mathutils.Vector((0, 0, 0))) / 8.0
        prop_centers.append((merged_p, c_bl))
    prop_centers.sort(key=lambda item: (round(item[1].y, 3), -round(item[1].x, 3)))
    prop_centers = prop_centers[:4]

    joints = []
    for p_idx, (po, c_bl) in enumerate(prop_centers):
        pos_mj = vec_bl_to_mj(c_bl)
        piv = make_empty_bl(f"Joint_{p_idx}", robot_root, mathutils.Matrix.Translation(c_bl))
        bpy.context.view_layer.update()
        mw = po.matrix_world.copy()
        po.parent = piv
        po.matrix_world = mw
        bpy.context.view_layer.update()
        join_and_decimate_children(piv, 0, f"cf2_prop_{p_idx}")
        spin_dir = 1.0 if p_idx in (0, 3) else -1.0
        axis_mj = [0.0, 0.0, spin_dir]
        joints.append({
            "index": p_idx,
            "name": f"prop_{p_idx}",
            "parentIndex": None,
            "kind": "hinge",
            "posMj": list(pos_mj),
            "quatMj": [1, 0, 0, 0],
            "axisMj": axis_mj,
            "axisThree": vec_mj_to_three(axis_mj),
            "range": [-1e6, 1e6],
            "massKg": 0.001,
        })

    join_and_decimate_children(robot_root, 0, "cf2_body")
    rig_three = [{"node": f"Joint_{j['index']}", "kind": "hinge", "axis": j["axisThree"]} for j in joints]
    exp = export_robot_glb(robot_id, robot_root, rig_three, vec_mj_to_three((0.032, 0.0, 0.008)), -0.05, 0.14)
    exp["rootMassKg"] = 0.023
    exp["joints"] = joints
    return exp


def build_ingenuity() -> dict:
    robot_id = "ingenuity"
    reset_clean_scene()
    bpy.ops.import_scene.gltf(filepath=str(SRC_DIR / "nasa_public_domain/Ingenuity_Helicopter.glb"))
    raw_meshes = [o for o in bpy.data.objects if o.type == "MESH" and not o.name.startswith("Icosphere")]
    fix_unlit_materials(raw_meshes)

    # Rotate -90 deg around +Z_bl so front camera (+X_bl) faces -Y_bl (+Z_three / +X_mj)
    rot_z = mathutils.Matrix.Rotation(math.radians(-90.0), 4, "Z")
    deps = bpy.context.evaluated_depsgraph_get()
    baked_objs: dict[str, bpy.types.Object] = {}
    for o in raw_meshes:
        ev = o.evaluated_get(deps)
        me = bpy.data.meshes.new_from_object(ev)
        mw = rot_z @ o.matrix_world
        me.transform(mw)
        no = bpy.data.objects.new(f"ing_{o.name}", me)
        bpy.context.scene.collection.objects.link(no)
        baked_objs[o.name] = no
    for o in list(bpy.data.objects):
        if not o.name.startswith("ing_"):
            bpy.data.objects.remove(o, do_unlink=True)

    # Shift so lowest landing foot touches z=0, then place RobotRoot at fuselage z=0.22 m
    all_pts = [v.co for o in baked_objs.values() for v in o.data.vertices]
    min_z = min(v.z for v in all_pts)
    cx = 0.5 * (min(v.x for v in all_pts) + max(v.x for v in all_pts))
    cy = 0.5 * (min(v.y for v in all_pts) + max(v.y for v in all_pts))
    root_z = 0.22

    robot_root = make_empty_bl("RobotRoot", None, mathutils.Matrix.Identity(4))
    shift = mathutils.Matrix.Translation((-cx, -cy, -min_z - root_z))
    for o in baked_objs.values():
        o.data.transform(shift)
        o.parent = robot_root

    def extract_rotor(obj_names: list[str], j_idx: int, spin_sign: float) -> dict:
        parts = [baked_objs[n] for n in obj_names if n in baked_objs]
        verts = [v.co for p in parts for v in p.data.vertices]
        hub_z = 0.5 * (min(v.z for v in verts) + max(v.z for v in verts))
        hub_bl = mathutils.Vector((0.0, 0.0, hub_z))
        piv = make_empty_bl(f"Joint_{j_idx}", robot_root, mathutils.Matrix.Translation(hub_bl))
        for p in parts:
            p.data.transform(mathutils.Matrix.Translation(-hub_bl))
            p.parent = piv
        join_and_decimate_children(piv, 0, f"ing_rotor_{j_idx}", preserve_normals=True)
        axis_mj = [0.0, 0.0, spin_sign]
        return {
            "index": j_idx,
            "name": f"rotor_{j_idx}",
            "parentIndex": None,
            "kind": "hinge",
            "posMj": list(vec_bl_to_mj(hub_bl)),
            "quatMj": [1, 0, 0, 0],
            "axisMj": axis_mj,
            "axisThree": vec_mj_to_three(axis_mj),
            "range": [-1e6, 1e6],
            "massKg": 0.16,
        }

    j0 = extract_rotor(["rotors_01", "parts_01"], 0, 1.0)
    j1 = extract_rotor(["rotors_02", "parts_02"], 1, -1.0)
    join_and_decimate_children(robot_root, 0, "ing_fuselage", preserve_normals=True)

    joints = [j0, j1]
    rig_three = [{"node": f"Joint_{j['index']}", "kind": "hinge", "axis": j["axisThree"]} for j in joints]
    exp = export_robot_glb(robot_id, robot_root, rig_three, vec_mj_to_three((0.10, 0.0, -0.06)), -0.14, 0.58)
    exp["rootMassKg"] = 1.48
    exp["joints"] = joints
    return exp


def build_mini_tank() -> dict:
    robot_id = "mini_tank"
    reset_clean_scene()
    bpy.ops.import_scene.gltf(filepath=str(SRC_DIR / "quaternius_cc0/Mini_Tank.glb"), bone_heuristic="TEMPERANCE")
    sc = bpy.context.scene
    arm_obj = next(o for o in bpy.data.objects if o.type == "ARMATURE")
    fwd_action = bpy.data.actions.get("TankArmature|Tank_Forward")
    if fwd_action is not None:
        if arm_obj.animation_data is None:
            arm_obj.animation_data_create()
        arm_obj.animation_data.action = fwd_action
    sc.frame_set(0)
    bpy.context.view_layer.update()

    raw_meshes = [o for o in bpy.data.objects if o.type == "MESH" and not o.name.startswith("Icosphere")]
    fix_unlit_materials(raw_meshes)

    # Record per-polygon track-pad assignments (0..21) for TrackMesh.L and TrackMesh.R before baking
    def poly_groups_for_track(track_obj: bpy.types.Object, side_suffix: str) -> dict[int, set[int]]:
        vg_names = {vg.index: vg.name for vg in track_obj.vertex_groups}
        v_pad: dict[int, int] = {}
        for v in track_obj.data.vertices:
            best_g = max(v.groups, key=lambda g: g.weight)
            gname = vg_names[best_g.group]
            # TankTrack{1..22}.L / .R -> 0..21
            num_str = gname.replace("TankTrack", "").replace(side_suffix, "")
            v_pad[v.index] = max(0, min(21, int(num_str) - 1))
        pad_polys: dict[int, set[int]] = {k: set() for k in range(22)}
        for poly in track_obj.data.polygons:
            counts: dict[int, int] = {}
            for vi in poly.vertices:
                pk = v_pad[vi]
                counts[pk] = counts.get(pk, 0) + 1
            best_pk = max(counts.items(), key=lambda kv: kv[1])[0]
            pad_polys[best_pk].add(poly.index)
        return pad_polys

    left_pad_polys = poly_groups_for_track(bpy.data.objects["TrackMesh.L"], ".L")
    right_pad_polys = poly_groups_for_track(bpy.data.objects["TrackMesh.R"], ".R")

    # Scale to 1.65 m length (0.09584) and rotate +90 deg around +Z_bl so gun (-X_bl) faces -Y_bl (+Z_three / +X_mj)
    scale_s = 1.65 / 17.2161
    xform = mathutils.Matrix.Rotation(math.radians(90.0), 4, "Z") @ mathutils.Matrix.Scale(scale_s, 4)
    deps = bpy.context.evaluated_depsgraph_get()
    baked: dict[str, bpy.types.Object] = {}
    for o in raw_meshes:
        ev = o.evaluated_get(deps)
        me = bpy.data.meshes.new_from_object(ev)
        me.transform(xform @ o.matrix_world)
        no = bpy.data.objects.new(f"tnk_{o.name}", me)
        sc.collection.objects.link(no)
        baked[o.name] = no

    hull_pts = [v.co for k, o in baked.items() if k != "Tank_Gun" for v in o.data.vertices]
    min_z = min(v.z for v in hull_pts)
    cx = 0.5 * (min(v.x for v in hull_pts) + max(v.x for v in hull_pts))
    cy = 0.5 * (min(v.y for v in hull_pts) + max(v.y for v in hull_pts))
    root_z = 0.24
    shift_vec = mathutils.Vector((-cx, -cy, -min_z - root_z))
    shift = mathutils.Matrix.Translation(shift_vec)

    # Sample 7 loop keyframes [0..6] across frames 0..19 of TankArmature|Tank_Forward for all 22 L & 22 R track pads!
    sample_frames = [19.0 * i / 6.0 for i in range(7)]
    bone_samples: dict[str, list[tuple[mathutils.Vector, mathutils.Matrix]]] = {
        f"TankTrack{k}.{s}": [] for s in ("L", "R") for k in range(1, 23)
    }
    for fr in sample_frames:
        idx_int = int(fr)
        subf = fr - idx_int
        sc.frame_set(idx_int, subframe=subf)
        bpy.context.view_layer.update()
        arm_mw = shift @ xform @ arm_obj.matrix_world
        for bname, arr in bone_samples.items():
            bm_w = arm_mw @ arm_obj.pose.bones[bname].matrix
            p_bl = bm_w.to_translation().copy()
            r_bl = bm_w.to_3x3().normalized()
            arr.append((p_bl, r_bl))

    for o in list(bpy.data.objects):
        if not o.name.startswith("tnk_"):
            bpy.data.objects.remove(o, do_unlink=True)

    robot_root = make_empty_bl("RobotRoot", None, mathutils.Matrix.Identity(4))
    for o in baked.values():
        o.data.transform(shift)

    # Separate TrackMesh.L and TrackMesh.R before parenting Tank_body to RobotRoot
    track_l_master = baked.pop("TrackMesh.L")
    track_r_master = baked.pop("TrackMesh.R")
    baked["Tank_body"].parent = robot_root

    turret = baked["Tank_Turret"]
    t_verts = [v.co for v in turret.data.vertices]
    turret_piv_bl = mathutils.Vector((
        0.5 * (min(v.x for v in t_verts) + max(v.x for v in t_verts)),
        0.5 * (min(v.y for v in t_verts) + max(v.y for v in t_verts)),
        min(v.z for v in t_verts) + 0.04,
    ))
    j0 = make_empty_bl("Joint_0", robot_root, mathutils.Matrix.Translation(turret_piv_bl))
    turret.data.transform(mathutils.Matrix.Translation(-turret_piv_bl))
    turret.parent = j0

    gun = baked["Tank_Gun"]
    g_verts = [v.co for v in gun.data.vertices]
    gun_piv_world_bl = mathutils.Vector((
        0.5 * (min(v.x for v in g_verts) + max(v.x for v in g_verts)),
        max(v.y for v in g_verts) - 0.03,
        0.5 * (min(v.z for v in g_verts) + max(v.z for v in g_verts)),
    ))
    gun_rel_bl = gun_piv_world_bl - turret_piv_bl
    j1 = make_empty_bl("Joint_1", j0, mathutils.Matrix.Translation(gun_rel_bl))
    gun.data.transform(mathutils.Matrix.Translation(-gun_piv_world_bl))
    gun.parent = j1

    # Active road-wheel joints Joint_2 (left_track) & Joint_3 (right_track) to drive visual caterpillar treads!
    j2 = make_empty_bl("Joint_2", robot_root, mat_mj_to_bl((0.0, 0.38, -0.10), (1, 0, 0, 0)))
    j3 = make_empty_bl("Joint_3", robot_root, mat_mj_to_bl((0.0, -0.38, -0.10), (1, 0, 0, 0)))

    join_and_decimate_children(robot_root, 0, "tank_hull", preserve_normals=True)
    join_and_decimate_children(j0, 0, "tank_turret", preserve_normals=True)
    join_and_decimate_children(j1, 0, "tank_gun", preserve_normals=True)

    # Build 22 TrackL_0..21 and 22 TrackR_0..21 child meshes + compact 7-keyframe loop tables!
    def build_track_side(master_obj: bpy.types.Object, pad_polys: dict[int, set[int]], side_char: str, node_prefix: str) -> list[list[list[float]]]:
        side_keyframes: list[list[list[float]]] = []
        for k in range(22):
            keep_set = pad_polys[k]
            mcopy = master_obj.data.copy()
            bm = bmesh.new()
            bm.from_mesh(mcopy)
            bm.faces.ensure_lookup_table()
            del_f = [f for idx, f in enumerate(bm.faces) if idx not in keep_set]
            if del_f:
                bmesh.ops.delete(bm, geom=del_f, context="FACES")
            loose_v = [v for v in bm.verts if not v.link_faces]
            if loose_v:
                bmesh.ops.delete(bm, geom=loose_v, context="VERTS")
            bm.to_mesh(mcopy)
            bm.free()
            mcopy.update()

            samples = bone_samples[f"TankTrack{k+1}.{side_char}"]
            p0_bl, r0_bl = samples[0]
            mcopy.transform(mathutils.Matrix.Translation(-p0_bl))
            pad_obj = bpy.data.objects.new(f"{node_prefix}_{k}", mcopy)
            sc.collection.objects.link(pad_obj)
            pad_obj.parent = robot_root
            pad_obj.rotation_mode = "QUATERNION"
            pad_obj.matrix_local = mathutils.Matrix.Translation(p0_bl)

            r0_inv = r0_bl.transposed()
            kf_list: list[list[float]] = []
            for p_bl, r_bl in samples:
                dq_bl = (r_bl @ r0_inv).to_quaternion()
                if dq_bl.w < 0:
                    dq_bl.negate()
                # Compact 7-float pose in Three.js RobotRoot space: [px, py, pz, qx, qy, qz, qw]
                kf_list.append([
                    round(float(p_bl.x), 4),
                    round(float(p_bl.z), 4),
                    round(float(-p_bl.y), 4),
                    round(float(dq_bl.x), 4),
                    round(float(dq_bl.z), 4),
                    round(float(-dq_bl.y), 4),
                    round(float(dq_bl.w), 4),
                ])
            side_keyframes.append(kf_list)
        bpy.data.objects.remove(master_obj, do_unlink=True)
        return side_keyframes

    left_kfs = build_track_side(track_l_master, left_pad_polys, "L", "TrackL")
    right_kfs = build_track_side(track_r_master, right_pad_polys, "R", "TrackR")

    joints = [
        {"index": 0, "name": "turret_yaw", "parentIndex": None, "kind": "hinge", "posMj": list(vec_bl_to_mj(turret_piv_bl)), "quatMj": [1, 0, 0, 0], "axisMj": [0, 0, 1], "axisThree": vec_mj_to_three((0, 0, 1)), "range": [-3.14159, 3.14159], "massKg": 48.0},
        {"index": 1, "name": "gun_pitch", "parentIndex": 0, "kind": "hinge", "posMj": list(vec_bl_to_mj(gun_rel_bl)), "quatMj": [1, 0, 0, 0], "axisMj": [0, -1, 0], "axisThree": vec_mj_to_three((0, -1, 0)), "range": [-0.18, 0.55], "massKg": 16.0},
        {"index": 2, "name": "left_track", "parentIndex": None, "kind": "hinge", "posMj": [0.0, 0.38, -0.10], "quatMj": [1, 0, 0, 0], "axisMj": [0, 1, 0], "axisThree": vec_mj_to_three((0, 1, 0)), "range": [-1e6, 1e6], "massKg": 4.0},
        {"index": 3, "name": "right_track", "parentIndex": None, "kind": "hinge", "posMj": [0.0, -0.38, -0.10], "quatMj": [1, 0, 0, 0], "axisMj": [0, 1, 0], "axisThree": vec_mj_to_three((0, 1, 0)), "range": [-1e6, 1e6], "massKg": 4.0},
    ]
    rig_three = [{"node": f"Joint_{j['index']}", "kind": "hinge", "axis": j["axisThree"]} for j in joints]
    extra_rig = {
        "tankTracks": {
            "leftJoint": 2,
            "rightJoint": 3,
            "pitchDeg": 54.914,
            "left": left_kfs,
            "right": right_kfs,
        }
    }
    exp = export_robot_glb(
        robot_id,
        robot_root,
        rig_three,
        vec_mj_to_three((0.55, 0.0, 0.34)),
        -0.04,
        0.72,
        extra_rig_spec=extra_rig,
    )
    exp["rootMassKg"] = 252.0
    exp["joints"] = joints
    return exp


def build_perseverance() -> dict:
    robot_id = "perseverance"
    reset_clean_scene()
    bpy.ops.import_scene.gltf(filepath=str(SRC_DIR / "nasa_public_domain/Perseverance_Rover.glb"))
    sc = bpy.context.scene
    # Frame 120 deploys the SuperCam Mastcam-Z head upright to 2.15 m!
    sc.frame_set(120)
    bpy.context.view_layer.update()
    deps = bpy.context.evaluated_depsgraph_get()

    raw_meshes = [o for o in bpy.data.objects if o.type == "MESH" and not o.name.startswith("Icosphere")]
    fix_unlit_materials(raw_meshes)

    baked: dict[str, bpy.types.Object] = {}
    for o in raw_meshes:
        ev = o.evaluated_get(deps)
        me = bpy.data.meshes.new_from_object(ev)
        me.transform(o.matrix_world)
        no = bpy.data.objects.new(f"psv_{o.name}", me)
        sc.collection.objects.link(no)
        baked[o.name] = no
    for o in list(bpy.data.objects):
        if not o.name.startswith("psv_"):
            bpy.data.objects.remove(o, do_unlink=True)

    all_pts = [v.co for o in baked.values() for v in o.data.vertices]
    min_z = min(v.z for v in all_pts)
    cx = 0.5 * (min(v.x for v in all_pts) + max(v.x for v in all_pts))
    cy = 0.5 * (min(v.y for v in all_pts) + max(v.y for v in all_pts))
    root_z = 0.72

    robot_root = make_empty_bl("RobotRoot", None, mathutils.Matrix.Identity(4))
    shift = mathutils.Matrix.Translation((-cx, -cy, -min_z - root_z))
    for o in baked.values():
        o.data.transform(shift)
        o.parent = robot_root

    # Split Wheels_objs into 6 physical wheels clustered by (x, y)
    wheels_master = baked.pop("Wheels_objs")
    bpy.ops.object.select_all(action="DESELECT")
    wheels_master.select_set(True)
    bpy.context.view_layer.objects.active = wheels_master
    bpy.ops.mesh.separate(type="LOOSE")
    loose = list(bpy.context.selected_objects)

    clusters: list[list[tuple[bpy.types.Object, mathutils.Vector]]] = []
    for lw in loose:
        verts = [v.co for v in lw.data.vertices]
        c = sum(verts, mathutils.Vector((0, 0, 0))) / max(1, len(verts))
        placed = False
        for cl in clusters:
            ref = cl[0][1]
            if math.hypot(c.x - ref.x, c.y - ref.y) < 0.36:
                cl.append((lw, c))
                placed = True
                break
        if not placed:
            clusters.append([(lw, c)])

    wheel_map: dict[str, tuple[bpy.types.Object, mathutils.Vector]] = {}
    joined_ws: list[tuple[bpy.types.Object, mathutils.Vector]] = []
    for cl in clusters:
        bpy.ops.object.select_all(action="DESELECT")
        for lw, _ in cl:
            lw.select_set(True)
        bpy.context.view_layer.objects.active = cl[0][0]
        if len(cl) > 1:
            bpy.ops.object.join()
        wo = bpy.context.active_object
        vs = [v.co for v in wo.data.vertices]
        hub = mathutils.Vector((
            0.5 * (min(v.x for v in vs) + max(v.x for v in vs)),
            0.5 * (min(v.y for v in vs) + max(v.y for v in vs)),
            0.5 * (min(v.z for v in vs) + max(v.z for v in vs)),
        ))
        joined_ws.append((wo, hub))

    # Left = +X_bl, Right = -X_bl; Front = most negative Y_bl, Rear = most positive Y_bl!
    left_ws = sorted([item for item in joined_ws if item[1].x > 0], key=lambda item: item[1].y)
    right_ws = sorted([item for item in joined_ws if item[1].x <= 0], key=lambda item: item[1].y)
    for tag, item in zip(("fl", "ml", "rl"), left_ws):
        wheel_map[tag] = item
    for tag, item in zip(("fr", "mr", "rr"), right_ws):
        wheel_map[tag] = item

    joints: list[dict] = []
    # Joints 0..3: 4 corner steering knuckles (fl, fr, rl, rr)
    steer_pivots: dict[str, bpy.types.Object] = {}
    for s_idx, tag in enumerate(("fl", "fr", "rl", "rr")):
        wo, hub = wheel_map[tag]
        piv = make_empty_bl(f"Joint_{s_idx}", robot_root, mathutils.Matrix.Translation(hub))
        steer_pivots[tag] = piv
        joints.append({
            "index": s_idx,
            "name": f"steer_{tag}",
            "parentIndex": None,
            "kind": "hinge",
            "posMj": list(vec_bl_to_mj(hub)),
            "quatMj": [1, 0, 0, 0],
            "axisMj": [0, 0, 1],
            "axisThree": vec_mj_to_three((0, 0, 1)),
            "range": [-0.95, 0.95],
            "massKg": 8.0,
        })

    # Joints 4..9: 6 wheel drive axles (fl, fr, ml, mr, rl, rr)
    for w_offset, tag in enumerate(("fl", "fr", "ml", "mr", "rl", "rr")):
        j_idx = 4 + w_offset
        wo, hub = wheel_map[tag]
        if tag in steer_pivots:
            parent_piv = steer_pivots[tag]
            rel_bl = mathutils.Vector((0.0, 0.0, 0.0))
            parent_idx = ("fl", "fr", "rl", "rr").index(tag)
        else:
            parent_piv = robot_root
            rel_bl = hub
            parent_idx = None
        w_piv = make_empty_bl(f"Joint_{j_idx}", parent_piv, mathutils.Matrix.Translation(rel_bl))
        wo.data.transform(mathutils.Matrix.Translation(-hub))
        wo.parent = w_piv
        join_and_decimate_children(w_piv, 6000, f"psv_wheel_{tag}", preserve_normals=True)
        joints.append({
            "index": j_idx,
            "name": f"wheel_{tag}",
            "parentIndex": parent_idx,
            "kind": "hinge",
            "posMj": list(vec_bl_to_mj(rel_bl)),
            "quatMj": [1, 0, 0, 0],
            "axisMj": [0, 1, 0],
            "axisThree": vec_mj_to_three((0, 1, 0)),
            "range": [-1e6, 1e6],
            "massKg": 19.5,
        })

    # Joint 10 & 11: SuperCam Mastcam-Z pan & tilt head!
    mast_head_names = ("head", "Mastcam_Z_cams", "NavCams", "lens", "microphones.001")
    mast_parts = [baked[n] for n in mast_head_names if n in baked]
    mh_verts = [v.co for p in mast_parts for v in p.data.vertices]
    mh_piv_bl = mathutils.Vector((
        0.5 * (min(v.x for v in mh_verts) + max(v.x for v in mh_verts)),
        0.5 * (min(v.y for v in mh_verts) + max(v.y for v in mh_verts)),
        min(v.z for v in mh_verts) + 0.04,
    ))
    j10 = make_empty_bl("Joint_10", robot_root, mathutils.Matrix.Translation(mh_piv_bl))
    j11 = make_empty_bl("Joint_11", j10, mathutils.Matrix.Identity(4))
    for p in mast_parts:
        p.data.transform(mathutils.Matrix.Translation(-mh_piv_bl))
        p.parent = j11
    join_and_decimate_children(j11, 7500, "psv_mast_head", preserve_normals=True)
    joints.extend([
        {"index": 10, "name": "mast_yaw", "parentIndex": None, "kind": "hinge", "posMj": list(vec_bl_to_mj(mh_piv_bl)), "quatMj": [1, 0, 0, 0], "axisMj": [0, 0, 1], "axisThree": vec_mj_to_three((0, 0, 1)), "range": [-2.8, 2.8], "massKg": 4.5},
        {"index": 11, "name": "mast_pitch", "parentIndex": 10, "kind": "hinge", "posMj": [0, 0, 0], "quatMj": [1, 0, 0, 0], "axisMj": [0, 1, 0], "axisThree": vec_mj_to_three((0, 1, 0)), "range": [-0.8, 0.8], "massKg": 5.5},
    ])

    # Joint 12: Front Robotic Sample-Caching Arm & Coring Drill Turret!
    arm_names = (
        "arm", "arm.002", "arm.004", "turret_obj", "turret_obj.002",
        "turret_obj.004", "turret_obj.006", "turret_parts", "corring_drill",
        "WATSON", "PIXL", "PIXL_cover_01", "hinge", "cover_02", "cover_03",
    )
    arm_parts = [baked[n] for n in arm_names if n in baked]
    sh_ref = baked.get("arm.003")
    if sh_ref is not None:
        sv = [v.co for v in sh_ref.data.vertices]
        arm_piv_bl = sum(sv, mathutils.Vector((0, 0, 0))) / max(1, len(sv))
    else:
        arm_piv_bl = mathutils.Vector((0.36, -1.10, 0.15))
    j12 = make_empty_bl("Joint_12", robot_root, mathutils.Matrix.Translation(arm_piv_bl))
    for p in arm_parts:
        p.data.transform(mathutils.Matrix.Translation(-arm_piv_bl))
        p.parent = j12
    join_and_decimate_children(j12, 11000, "psv_robot_arm", preserve_normals=True)
    joints.append({
        "index": 12,
        "name": "arm_pitch",
        "parentIndex": None,
        "kind": "hinge",
        "posMj": list(vec_bl_to_mj(arm_piv_bl)),
        "quatMj": [1, 0, 0, 0],
        "axisMj": [0, -1, 0],
        "axisThree": vec_mj_to_three((0, -1, 0)),
        "range": [-0.65, 1.15],
        "massKg": 36.0,
    })

    # Remaining rover chassis, RTG, rocker-bogie struts, hazcams & antennas -> gentle simplification
    join_and_decimate_children(robot_root, 50000, "psv_chassis", preserve_normals=True)

    chin_cam_mj = vec_bl_to_mj(mh_piv_bl + mathutils.Vector((0.0, -0.18, 0.12)))
    rig_three = [{"node": f"Joint_{j['index']}", "kind": "hinge", "axis": j["axisThree"]} for j in joints]
    exp = export_robot_glb(robot_id, robot_root, rig_three, vec_mj_to_three(chin_cam_mj), -0.12, 1.75)
    exp["rootMassKg"] = 820.0
    exp["joints"] = joints
    return exp


def build_giant_mecha(robot_id: str, glb_rel: str, has_arms: bool, total_mass_kg: float, label_h: float) -> dict:
    reset_clean_scene()
    bpy.ops.import_scene.gltf(filepath=str(SRC_DIR / glb_rel), bone_heuristic="TEMPERANCE")
    arm_obj = next(o for o in bpy.data.objects if o.type == "ARMATURE")
    mesh_obj = next(o for o in bpy.data.objects if o.type == "MESH" and not o.name.startswith("Icosphere"))
    fix_unlit_materials([mesh_obj])

    # Clear animation action so we capture clean symmetric rest posture
    if arm_obj.animation_data:
        arm_obj.animation_data_clear()
    bpy.context.view_layer.update()

    # Map every vertex to its clean rigid mech armor segment
    vg_names = [vg.name for vg in mesh_obj.vertex_groups]
    def classify_vg(vg: str) -> str:
        if vg in ("Head",):
            return "Head"
        if vg in ("Torso", "Chest", "Neck"):
            return "UpperTorso"
        if has_arms:
            for s in (".L", ".R"):
                if vg.endswith(s):
                    stem = vg[: -len(s)]
                    if stem in ("Shoulder", "UpperArm"):
                        return f"UpperArm{s}"
                    if any(k in stem for k in ("LowerArm", "Palm", "Thumb", "Index", "Middle", "Ring", "Pinky", "Hand")):
                        return f"LowerArm{s}"
        for s in (".L", ".R"):
            if vg.endswith(s):
                stem = vg[: -len(s)]
                if stem == "UpperLeg":
                    return f"UpperLeg{s}"
                if stem == "MidLeg":
                    return f"MidLeg{s}"
                if stem == "LowerLeg":
                    return f"LowerLeg{s}"
                if "Foot" in stem or "Toe" in stem:
                    return f"Foot{s}"
        return "Pelvis"

    v_seg = {}
    for v in mesh_obj.data.vertices:
        if v.groups:
            best = max(v.groups, key=lambda g: g.weight)
            v_seg[v.index] = classify_vg(vg_names[best.group])
        else:
            v_seg[v.index] = "Pelvis"

    seg_polys: dict[str, set[int]] = {}
    for poly in mesh_obj.data.polygons:
        counts: dict[str, int] = {}
        for vi in poly.vertices:
            s = v_seg[vi]
            counts[s] = counts.get(s, 0) + 1
        best_s = max(counts.items(), key=lambda kv: kv[1])[0]
        seg_polys.setdefault(best_s, set()).add(poly.index)

    # Extract bone head positions in world space, then shift so lowest foot sole sits at z_world = 0
    bone_heads: dict[str, mathutils.Vector] = {
        b.name: (arm_obj.matrix_world @ b.head_local).copy() for b in arm_obj.data.bones
    }
    deps = bpy.context.evaluated_depsgraph_get()
    ev_mesh = bpy.data.meshes.new_from_object(mesh_obj.evaluated_get(deps))
    ev_mesh.transform(mesh_obj.matrix_world)

    min_z = min(v.co.z for v in ev_mesh.vertices)
    pelvis_head = bone_heads["Body"]
    cx = pelvis_head.x
    cy = pelvis_head.y
    root_z = round(float(pelvis_head.z - min_z), 5)

    shift_vec = mathutils.Vector((-cx, -cy, -min_z - root_z))
    ev_mesh.transform(mathutils.Matrix.Translation(shift_vec))
    for k in bone_heads:
        bone_heads[k] = bone_heads[k] + shift_vec
    # Enforce exact left-right symmetry on leg & arm joint pivots so resting roll is 0.00 deg!
    for k in list(bone_heads.keys()):
        if k.endswith(".L"):
            rk = k[:-2] + ".R"
            if rk in bone_heads:
                lh = bone_heads[k]
                bone_heads[rk] = mathutils.Vector((-lh.x, lh.y, lh.z))

    # Remove imported objects before building clean export hierarchy
    for o in list(bpy.data.objects):
        bpy.data.objects.remove(o, do_unlink=True)

    seg_objs: dict[str, bpy.types.Object] = {}
    for seg_name, keep_set in seg_polys.items():
        mcopy = ev_mesh.copy()
        bm = bmesh.new()
        bm.from_mesh(mcopy)
        bm.faces.ensure_lookup_table()
        del_f = [f for idx, f in enumerate(bm.faces) if idx not in keep_set]
        bmesh.ops.delete(bm, geom=del_f, context="FACES")
        loose_v = [v for v in bm.verts if not v.link_faces]
        if loose_v:
            bmesh.ops.delete(bm, geom=loose_v, context="VERTS")
        bm.to_mesh(mcopy)
        bm.free()
        mcopy.update()
        so = bpy.data.objects.new(f"{robot_id}_{seg_name}", mcopy)
        bpy.context.scene.collection.objects.link(so)
        seg_objs[seg_name] = so

    robot_root = make_empty_bl("RobotRoot", None, mathutils.Matrix.Identity(4))
    if "Pelvis" in seg_objs:
        seg_objs["Pelvis"].parent = robot_root

    joints: list[dict] = []

    def add_mech_joint(
        name: str,
        parent_piv: bpy.types.Object,
        parent_idx: int | None,
        world_piv_bl: mathutils.Vector,
        parent_world_bl: mathutils.Vector,
        axis_mj: tuple[float, float, float],
        rng: tuple[float, float],
        mass_frac: float,
        seg_key: str | None,
    ) -> tuple[int, bpy.types.Object, mathutils.Vector]:
        j_idx = len(joints)
        rel_bl = world_piv_bl - parent_world_bl
        piv = make_empty_bl(f"Joint_{j_idx}", parent_piv, mathutils.Matrix.Translation(rel_bl))
        if seg_key and seg_key in seg_objs:
            so = seg_objs[seg_key]
            so.data.transform(mathutils.Matrix.Translation(-world_piv_bl))
            so.parent = piv
        joints.append({
            "index": j_idx,
            "name": name,
            "parentIndex": parent_idx,
            "kind": "hinge",
            "posMj": list(vec_bl_to_mj(rel_bl)),
            "quatMj": [1, 0, 0, 0],
            "axisMj": list(axis_mj),
            "axisThree": vec_mj_to_three(axis_mj),
            "range": [rng[0], rng[1]],
            "massKg": round(total_mass_kg * mass_frac, 2),
        })
        return j_idx, piv, world_piv_bl

    zero_bl = mathutils.Vector((0.0, 0.0, 0.0))
    torso_idx, torso_piv, torso_w = add_mech_joint(
        "torso_yaw", robot_root, None, bone_heads["Torso"], zero_bl, (0, 0, 1), (-1.2, 1.2), 0.28, "UpperTorso"
    )
    head_idx, head_piv, head_w = add_mech_joint(
        "head_pitch", torso_piv, torso_idx, bone_heads["Head"], torso_w, (0, 1, 0), (-0.55, 0.55), 0.05, "Head"
    )

    if has_arms:
        for side, s_tag, roll_sign in ((".L", "l", 1.0), (".R", "r", -1.0)):
            sh_idx, sh_piv, sh_w = add_mech_joint(
                f"{s_tag}_shoulder_pitch", torso_piv, torso_idx, bone_heads[f"Shoulder{side}"], torso_w,
                (0, 1, 0), (-1.8, 1.8), 0.055, f"UpperArm{side}"
            )
            add_mech_joint(
                f"{s_tag}_elbow_yaw", sh_piv, sh_idx, bone_heads[f"LowerArm{side}"], sh_w,
                (0, 0, roll_sign), (-1.6, 1.6), 0.045, f"LowerArm{side}"
            )

    for side, s_tag in ((".L", "l"), (".R", "r")):
        hr_idx, hr_piv, hr_w = add_mech_joint(
            f"{s_tag}_hip_roll", robot_root, None, bone_heads[f"UpperLeg{side}"], zero_bl,
            (1, 0, 0), (-0.55, 0.55), 0.03, None
        )
        hp_idx, hp_piv, hp_w = add_mech_joint(
            f"{s_tag}_hip_pitch", hr_piv, hr_idx, hr_w, hr_w,
            (0, 1, 0), (-1.3, 1.3), 0.08, f"UpperLeg{side}"
        )
        mk_idx, mk_piv, mk_w = add_mech_joint(
            f"{s_tag}_mid_knee", hp_piv, hp_idx, bone_heads[f"MidLeg{side}"], hp_w,
            (0, 1, 0), (-1.5, 1.5), 0.055, f"MidLeg{side}"
        )
        ap_idx, ap_piv, ap_w = add_mech_joint(
            f"{s_tag}_shin_pitch", mk_piv, mk_idx, bone_heads[f"LowerLeg{side}"], mk_w,
            (0, 1, 0), (-1.5, 1.5), 0.045, f"LowerLeg{side}"
        )
        add_mech_joint(
            f"{s_tag}_foot_pitch", ap_piv, ap_idx, bone_heads[f"FootBack{side}"], ap_w,
            (0, 1, 0), (-0.9, 0.9), 0.035, f"Foot{side}"
        )

    # Measure exact Foot.L sole bounds in Joint_foot local MuJoCo frame!
    fl_mesh = seg_objs["Foot.L"].data
    fl_mj_pts = [vec_bl_to_mj(v.co) for v in fl_mesh.vertices]
    f_min_x = min(p[0] for p in fl_mj_pts)
    f_max_x = max(p[0] for p in fl_mj_pts)
    f_min_y = min(p[1] for p in fl_mj_pts)
    f_max_y = max(p[1] for p in fl_mj_pts)
    f_min_z = min(p[2] for p in fl_mj_pts)

    chin_bl = head_w + mathutils.Vector((0.0, -0.55, 0.22))
    rig_three = [{"node": f"Joint_{j['index']}", "kind": "hinge", "axis": j["axisThree"]} for j in joints]
    exp = export_robot_glb(robot_id, robot_root, rig_three, vec_mj_to_three(vec_bl_to_mj(chin_bl)), -0.10, label_h)
    exp["rootMassKg"] = round(total_mass_kg * 0.14, 2)
    exp["standingRootHeightM"] = root_z
    exp["footBoundsMj"] = [round(f_min_x, 4), round(f_max_x, 4), round(f_min_y, 4), round(f_max_y, 4), round(f_min_z, 4)]
    exp["joints"] = joints
    return exp


# ---------------------------------------------------------------------------
# Run All 13 Production Exports
# ---------------------------------------------------------------------------
results: dict[str, dict] = {}

def should_run(rid: str) -> bool:
    return not ONLY_IDS or rid in ONLY_IDS

if should_run("soccer_omni"):
    results["soccer_omni"] = build_mjcf_robot(
        robot_id="soccer_omni",
        xml_path=SRC_DIR / "soccer_omni_mit/robot_soccer_kit.xml",
        active_joint_names=["wheel1_speed", "wheel2_speed", "wheel3_speed", "kicker"],
        baked_joint_rad={},
        root_yaw_mj_rad=math.pi / 2.0,  # puts kicker_front (0, -0.0405) at (+0.0405, 0) +X_mj forward!
        skip_mesh_substrings=("hex_socket_head_cap_screw", "bearing"),
        total_tri_budget=85000,
        chin_cam_mj=(0.068, 0.0, 0.052),
        chin_cam_pitch=-0.08,
        label_height_m=0.22,
    )

if should_run("turtlebot3"):
    results["turtlebot3"] = build_turtlebot3()

if should_run("mini_tank"):
    results["mini_tank"] = build_mini_tank()

if should_run("perseverance"):
    results["perseverance"] = build_perseverance()

if should_run("ingenuity"):
    results["ingenuity"] = build_ingenuity()

if should_run("crazyflie2"):
    results["crazyflie2"] = build_crazyflie2()

if should_run("barkour_vb"):
    results["barkour_vb"] = build_mjcf_robot(
        robot_id="barkour_vb",
        xml_path=SRC_DIR / "barkour_vb_apache2/barkour_vb.xml",
        active_joint_names=[
            "abduction_front_left", "hip_front_left", "knee_front_left",
            "abduction_hind_left", "hip_hind_left", "knee_hind_left",
            "abduction_front_right", "hip_front_right", "knee_front_right",
            "abduction_hind_right", "hip_hind_right", "knee_hind_right",
        ],
        baked_joint_rad={},
        root_yaw_mj_rad=0.0,
        skip_mesh_substrings=(),
        total_tri_budget=0,
        chin_cam_mj=(0.33, 0.0, 0.08),
        chin_cam_pitch=-0.10,
        label_height_m=0.38,
    )

if should_run("solo12"):
    results["solo12"] = build_solo12()

if should_run("toddlerbot"):
    results["toddlerbot"] = build_mjcf_robot(
        robot_id="toddlerbot",
        xml_path=SRC_DIR / "toddlerbot_mit/toddlerbot_2xc.xml",
        active_joint_names=[
            "neck_yaw_driven", "neck_pitch",
            "waist_yaw", "waist_roll",
            "left_hip_pitch", "left_hip_roll", "left_hip_yaw_driven", "left_knee", "left_ankle_pitch", "left_ankle_roll",
            "right_hip_pitch", "right_hip_roll", "right_hip_yaw_driven", "right_knee", "right_ankle_pitch", "right_ankle_roll",
            "left_shoulder_pitch", "left_shoulder_roll", "left_elbow_roll",
            "right_shoulder_pitch", "right_shoulder_roll", "right_elbow_roll",
        ],
        baked_joint_rad={
            "left_shoulder_yaw_driven": -1.570796,
            "left_elbow_yaw_driven": 1.570796,
            "left_wrist_pitch_driven": -1.22173,
            "right_shoulder_yaw_driven": 1.570796,
            "right_elbow_yaw_driven": -1.570796,
            "right_wrist_pitch_driven": 1.22173,
        },
        root_yaw_mj_rad=0.0,
        skip_mesh_substrings=("gear",),
        total_tri_budget=92000,
        chin_cam_mj=(0.048, 0.0, 0.165),
        chin_cam_pitch=-0.08,
        label_height_m=0.36,
    )

if should_run("berkeley_biped"):
    results["berkeley_biped"] = build_mjcf_robot(
        robot_id="berkeley_biped",
        xml_path=SRC_DIR / "berkeley_humanoid_bsd/berkeley_humanoid.xml",
        active_joint_names=[
            "LL_HR", "LL_HAA", "LL_HFE", "LL_KFE", "LL_FFE", "LL_FAA",
            "LR_HR", "LR_HAA", "LR_HFE", "LR_KFE", "LR_FFE", "LR_FAA",
        ],
        baked_joint_rad={},
        root_yaw_mj_rad=0.0,
        skip_mesh_substrings=(),
        total_tri_budget=85000,
        chin_cam_mj=(0.13, 0.0, 0.14),
        chin_cam_pitch=-0.10,
        label_height_m=0.45,
    )

if should_run("robotis_op3"):
    results["robotis_op3"] = build_mjcf_robot(
        robot_id="robotis_op3",
        xml_path=SRC_DIR / "robotis_op3_apache2/op3.xml",
        active_joint_names=[
            "head_pan", "head_tilt",
            "l_sho_pitch", "l_sho_roll", "l_el",
            "r_sho_pitch", "r_sho_roll", "r_el",
            "l_hip_yaw", "l_hip_roll", "l_hip_pitch", "l_knee", "l_ank_pitch", "l_ank_roll",
            "r_hip_yaw", "r_hip_roll", "r_hip_pitch", "r_knee", "r_ank_pitch", "r_ank_roll",
        ],
        baked_joint_rad={},
        root_yaw_mj_rad=0.0,
        skip_mesh_substrings=(),
        total_tri_budget=85000,
        chin_cam_mj=(0.045, 0.0, 0.185),
        chin_cam_pitch=-0.08,
        label_height_m=0.35,
    )

if should_run("mecha_george"):
    results["mecha_george"] = build_giant_mecha(
        robot_id="mecha_george",
        glb_rel="quaternius_cc0/Mech_George.glb",
        has_arms=True,
        total_mass_kg=6400.0,
        label_h=3.85,
    )

if should_run("mecha_leela"):
    results["mecha_leela"] = build_giant_mecha(
        robot_id="mecha_leela",
        glb_rel="quaternius_cc0/Mech_Leela.glb",
        has_arms=False,
        total_mass_kg=3800.0,
        label_h=2.55,
    )

META_OUT_PATH.write_text(json.dumps(results, indent=2), encoding="utf-8")
print(f"Wrote metadata for {len(results)} robots to {META_OUT_PATH}")
'''


# ---------------------------------------------------------------------------
# MuJoCo XML + Runtime Physics Config Generator for All 13 Robots
# ---------------------------------------------------------------------------
def diag_box_inertia(mass: float, lx: float, ly: float, lz: float) -> str:
    ixx = max(1e-6, (mass / 12.0) * (ly * ly + lz * lz))
    iyy = max(1e-6, (mass / 12.0) * (lx * lx + lz * lz))
    izz = max(1e-6, (mass / 12.0) * (lx * lx + ly * ly))
    return f"{ixx:.6g} {iyy:.6g} {izz:.6g}"


def quat_rot_vec(q: list[float] | tuple[float, ...], v: tuple[float, float, float]) -> tuple[float, float, float]:
    w, x, y, z = float(q[0]), float(q[1]), float(q[2]), float(q[3])
    n = math.sqrt(w * w + x * x + y * y + z * z)
    if n > 1e-9:
        w, x, y, z = w / n, x / n, y / n, z / n
    vx, vy, vz = v
    # v' = v + 2 * q_xyz x (q_xyz x v + w * v)
    tx = 2.0 * (y * vz - z * vy)
    ty = 2.0 * (z * vx - x * vz)
    tz = 2.0 * (x * vy - y * vx)
    return (
        vx + w * tx + (y * tz - z * ty),
        vy + w * ty + (z * tx - x * tz),
        vz + w * tz + (x * ty - y * tx),
    )


def generate_xml_and_config(robot_id: str, meta: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    joints: list[dict[str, Any]] = meta["joints"]
    root_mass: float = float(meta["rootMassKg"])
    dims: list[float] = meta["dimensionsM"]
    lx, ly, lz = max(0.05, dims[0]), max(0.05, dims[1]), max(0.03, dims[2])

    # Organize joint tree children by parentIndex
    children_map: dict[int | None, list[dict[str, Any]]] = {}
    for j in joints:
        children_map.setdefault(j["parentIndex"], []).append(j)

    # Robot-specific physics parameters, standing reference angles (deg), collision geoms, and controller tuning
    extra_root_geoms: list[str] = []
    extra_child_bodies_on_joint: dict[int, list[tuple[str, int, float]]] = {}
    extra_bodies_after_joints: list[tuple[str, int, float]] = []
    extra_actuators: list[str] = []
    foot_geom_specs_on_joint: dict[int, list[str]] = {}
    ref_deg = [0.0] * len(joints)
    kp_list = [25.0] * len(joints)
    kv_list = [1.5] * len(joints)
    force_lim = [30.0] * len(joints)
    damping_list = [0.15] * len(joints)
    armature_list = [0.008] * len(joints)

    archetype = "wheeled-diff"
    standing_z = max(0.02, -float(meta["minZRelRootM"]))
    ctrl_spec: dict[str, Any] = {}
    postures: dict[str, dict[str, float]] = {}
    clips = ["stand", "neutral", "sit", "wave", "bow", "dance"]

    if robot_id == "soccer_omni":
        archetype = "omni-3wheel"
        standing_z = 0.0185
        # True 3-omniwheel chassis: NO fake torso skids! Rides 100% on 3x20 free-spinning rim rollers!
        extra_root_geoms = [
            '<geom name="chassis_col" type="cylinder" pos="0 0 0.030" size="0.084 0.022" contype="0" conaffinity="1" friction="0.35 0.005 0.001"/>',
            '<geom name="kicker_bumper" type="box" pos="0.078 0 0.015" size="0.012 0.032 0.009" contype="0" conaffinity="1" friction="0.40 0.005 0.001"/>',
        ]
        n_rollers = 20
        r_ring = 0.0285
        r_roller = 0.0062
        wheel_kinematics: list[dict[str, float]] = []
        for w_idx in range(3):
            wj = joints[w_idx]
            px, py, pz = wj["posMj"]
            q_w = wj["quatMj"]
            ux, uy, uz = quat_rot_vec(q_w, (0.0, 0.0, 1.0))
            # Sample rim ring to find exact bottom contact point and locked tangent vector in chassis frame!
            lowest_pt = (0.0, 0.0, 1e9)
            for deg_i in range(360):
                ang = math.radians(deg_i)
                rx, ry, rz = quat_rot_vec(q_w, (r_ring * math.cos(ang), r_ring * math.sin(ang), -0.010))
                cand = (px + rx, py + ry, pz + rz)
                if cand[2] < lowest_pt[2]:
                    lowest_pt = cand
            cx, cy, cz = lowest_pt[0], lowest_pt[1], lowest_pt[2] - r_roller
            dx, dy, dz = cx - px, cy - py, cz - pz
            # v_rim = u x (c - p)
            vx_rim = uy * dz - uz * dy
            vy_rim = uz * dx - ux * dz
            r_eff = max(0.01, math.hypot(vx_rim, vy_rim))
            wheel_kinematics.append({
                "cx": round(cx, 5),
                "cy": round(cy, 5),
                "tx": round(vx_rim / r_eff, 5),
                "ty": round(vy_rim / r_eff, 5),
                "rEff": round(r_eff, 5),
            })
            roller_specs: list[tuple[str, int, float]] = []
            for rk in range(n_rollers):
                th = 2.0 * math.pi * rk / float(n_rollers)
                rpx = r_ring * math.cos(th)
                rpy = r_ring * math.sin(th)
                tax = -math.sin(th)
                tay = math.cos(th)
                r_body = (
                    f'<body name="r_{w_idx}_{rk}" pos="{rpx:.5f} {rpy:.5f} -0.010">'
                    f'<inertial pos="0 0 0" mass="0.002" diaginertia="2e-7 2e-7 2e-7"/>'
                    f'<joint name="rj_{w_idx}_{rk}" type="hinge" axis="{tax:.5f} {tay:.5f} 0" damping="0.00008" armature="0.00002"/>'
                    f'<geom name="rg_{w_idx}_{rk}" type="sphere" pos="0 0 0" size="{r_roller}" contype="0" conaffinity="1" friction="1.15 0.004 0.0005"/>'
                    f'</body>'
                )
                roller_specs.append((r_body, 1, 0.002))
            extra_child_bodies_on_joint[w_idx] = roller_specs

        kp_list = [0.0, 0.0, 0.0, 180.0]
        kv_list = [0.12, 0.12, 0.12, 6.0]
        force_lim = [1.8, 1.8, 1.8, 18.0]
        damping_list = [0.001, 0.001, 0.001, 0.8]
        armature_list = [0.0005, 0.0005, 0.0005, 0.005]
        ctrl_spec = {
            "wheelKinematics": wheel_kinematics,
            "maxLinearMS": 1.45,
            "maxYawRadS": 6.5,
            "kickerJointIndex": 3,
        }
        clips = ["stand", "wave", "shake", "dance"]

    elif robot_id == "turtlebot3":
        archetype = "wheeled-diff"
        standing_z = 0.033
        extra_root_geoms = [
            '<geom name="chassis_col" type="box" pos="-0.032 0 0.058" size="0.068 0.070 0.068" contype="1" conaffinity="1" friction="0.4 0.005 0.001"/>',
            '<geom name="foot_2" type="sphere" pos="0.030 0 -0.024" size="0.009" contype="1" conaffinity="1" priority="2" friction="0.025 0.0005 0.0002"/>',
            '<geom name="foot_3" type="sphere" pos="-0.082 0 -0.024" size="0.009" contype="1" conaffinity="1" priority="2" friction="0.025 0.0005 0.0002"/>',
        ]
        foot_geom_specs_on_joint[0] = [
            '<geom name="foot_0" type="cylinder" pos="0 0 0" euler="1.570796 0 0" size="0.033 0.009" contype="1" conaffinity="1" friction="1.25 0.01 0.002"/>'
        ]
        foot_geom_specs_on_joint[1] = [
            '<geom name="foot_1" type="cylinder" pos="0 0 0" euler="1.570796 0 0" size="0.033 0.009" contype="1" conaffinity="1" friction="1.25 0.01 0.002"/>'
        ]
        kp_list = [0.0, 0.0, 0.0]
        kv_list = [0.65, 0.65, 0.05]
        force_lim = [3.5, 3.5, 0.4]
        damping_list = [0.005, 0.005, 0.002]
        armature_list = [0.0015, 0.0015, 0.0005]
        ctrl_spec = {
            "wheelRadiusM": 0.033,
            "trackWidthM": 0.160,
            "leftWheelJoint": 0,
            "rightWheelJoint": 1,
            "lidarSpinJoint": 2,
            "lidarSpinRadS": 18.85,
            "maxLinearMS": 0.78,
            "maxYawRadS": 3.6,
        }
        clips = ["stand", "wave", "shake", "dance"]

    elif robot_id == "mini_tank":
        archetype = "tracked-tank"
        standing_z = 0.240
        extra_root_geoms = [
            '<geom name="hull_col" type="box" pos="0 0 0.06" size="0.72 0.44 0.16" contype="1" conaffinity="1" friction="0.45 0.005 0.001"/>',
        ]
        # Middle Left & Right road-wheels are active Joint_2 & Joint_3 so their qpos drives visual caterpillar treads!
        foot_geom_specs_on_joint[2] = [
            '<geom name="track_mid_l" type="sphere" pos="0 0 0" size="0.140" contype="1" conaffinity="1" friction="1.05 0.004 0.001"/>'
        ]
        foot_geom_specs_on_joint[3] = [
            '<geom name="track_mid_r" type="sphere" pos="0 0 0" size="0.140" contype="1" conaffinity="1" friction="1.05 0.004 0.001"/>'
        ]
        # Front & Rear physical road-wheels inside L/R armored tracks (ctrl 4,5 = Left f/r; ctrl 6,7 = Right f/r)
        for side_idx, (stag, y_off) in enumerate((("l", 0.38), ("r", -0.38))):
            for wx_idx, (wtag, x_off) in enumerate((("f", 0.50), ("r", -0.50))):
                foot_attr = f'name="foot_{side_idx * 2 + wx_idx}"'
                eb_xml = (
                    f'<body name="rw_{stag}_{wtag}" pos="{x_off} {y_off} -0.10">'
                    f'<inertial pos="0 0 0" mass="4.0" diaginertia="0.04 0.06 0.04"/>'
                    f'<joint name="rw_{stag}_{wtag}_j" type="hinge" axis="0 1 0" damping="1.8" armature="0.08"/>'
                    f'<geom {foot_attr} type="sphere" pos="0 0 0" size="0.140" contype="1" conaffinity="1" friction="1.05 0.004 0.001"/>'
                    f'</body>'
                )
                extra_bodies_after_joints.append((eb_xml, 1, 4.0))
                extra_actuators.append(
                    f'<velocity name="rw_{stag}_{wtag}_vel" joint="rw_{stag}_{wtag}_j" kv="85.0" ctrlrange="-35 35" forcerange="-650 650"/>'
                )
        kp_list = [420.0, 260.0, 0.0, 0.0]
        kv_list = [48.0, 28.0, 85.0, 85.0]
        force_lim = [550.0, 320.0, 650.0, 650.0]
        damping_list = [18.0, 12.0, 1.8, 1.8]
        armature_list = [0.6, 0.3, 0.08, 0.08]
        ctrl_spec = {
            "wheelRadiusM": 0.140,
            "trackWidthM": 0.76,
            "maxLinearMS": 3.4,
            "maxYawRadS": 2.4,
            "turretJoint": 0,
            "gunJoint": 1,
            "leftWheelCtrlIndices": [2, 4, 5],
            "rightWheelCtrlIndices": [3, 6, 7],
        }
        postures = {
            "stand": {"0": 0.0, "1": 0.05},
            "neutral": {"0": 0.0, "1": 0.0},
            "sit": {"0": 0.0, "1": -0.08},
            "bow": {"0": 0.0, "1": -0.15},
            "stretch": {"0": 0.0, "1": 0.45},
        }
        clips = ["stand", "sit", "bow", "stretch", "wave", "dance"]

    elif robot_id == "perseverance":
        archetype = "rover-6x6"
        standing_z = 0.722
        extra_root_geoms = [
            '<geom name="rover_chassis" type="box" pos="-0.08 0 0.38" size="1.05 0.72 0.36" contype="1" conaffinity="1" friction="0.5 0.005 0.001"/>',
        ]
        # Attach 52.5 cm diameter wheel collision spheres/cylinders to wheel joints 4..9
        for w_idx, f_name in ((4, "foot_2"), (5, "foot_3"), (6, "wheel_col_ml"), (7, "wheel_col_mr"), (8, "foot_0"), (9, "foot_1")):
            foot_geom_specs_on_joint[w_idx] = [
                f'<geom name="{f_name}" type="cylinder" pos="0 0 0" euler="1.570796 0 0" size="0.2625 0.095" contype="1" conaffinity="1" friction="1.25 0.015 0.003"/>'
            ]
        # 0..3 steer, 4..9 wheels, 10..11 mast, 12 arm
        kp_list = [1600.0] * 4 + [0.0] * 6 + [140.0, 140.0, 680.0]
        kv_list = [180.0] * 4 + [165.0] * 6 + [18.0, 18.0, 95.0]
        force_lim = [900.0] * 4 + [850.0] * 6 + [90.0, 90.0, 600.0]
        damping_list = [35.0] * 4 + [6.0] * 6 + [4.0, 4.0, 28.0]
        armature_list = [1.2] * 4 + [0.85] * 6 + [0.15, 0.15, 1.5]
        ctrl_spec = {
            "wheelRadiusM": 0.2625,
            "wheelbaseHalfM": 1.13,
            "trackHalfM": 1.06,
            "steerJoints": [0, 1, 2, 3],   # fl, fr, rl, rr
            "wheelJoints": [4, 5, 6, 7, 8, 9],  # fl, fr, ml, mr, rl, rr
            "mastYawJoint": 10,
            "mastPitchJoint": 11,
            "armPitchJoint": 12,
            "maxLinearMS": 1.85,
            "maxYawRadS": 1.15,
        }
        postures = {
            "stand": {"10": 0.0, "11": 0.0, "12": 0.0},
            "sit": {"10": 0.0, "11": 18.0, "12": -12.0},
            "bow": {"10": 0.0, "11": 28.0, "12": 32.0},
            "stretch": {"10": 0.0, "11": -18.0, "12": 48.0},
        }
        clips = ["stand", "sit", "bow", "stretch", "wave", "dance"]

    elif robot_id == "ingenuity":
        archetype = "rotorcraft"
        standing_z = 0.225
        extra_root_geoms = [
            '<geom name="bus_col" type="box" pos="0 0 -0.02" size="0.095 0.095 0.075" contype="1" conaffinity="1" friction="0.6 0.005 0.001"/>',
            '<geom name="foot_0" type="sphere" pos="-0.22 0.22 -0.205" size="0.018" contype="1" conaffinity="1" friction="0.85 0.01 0.002"/>',
            '<geom name="foot_1" type="sphere" pos="-0.22 -0.22 -0.205" size="0.018" contype="1" conaffinity="1" friction="0.85 0.01 0.002"/>',
            '<geom name="foot_2" type="sphere" pos="0.22 0.22 -0.205" size="0.018" contype="1" conaffinity="1" friction="0.85 0.01 0.002"/>',
            '<geom name="foot_3" type="sphere" pos="0.22 -0.22 -0.205" size="0.018" contype="1" conaffinity="1" friction="0.85 0.01 0.002"/>',
        ]
        kp_list = [0.0, 0.0]
        kv_list = [0.08, 0.08]
        force_lim = [2.5, 2.5]
        damping_list = [0.003, 0.003]
        armature_list = [0.002, 0.002]
        ctrl_spec = {
            "hoverHeightM": 1.15,
            "boostHeightM": 1.85,
            "maxHorizontalMS": 3.4,
            "maxYawRadS": 2.6,
            "maxTiltRad": 0.34,
            "rotorJoints": [0, 1],
            "rotorSpinRadS": 28.0,
            "altKp": 22.0,
            "altKd": 11.5,
            "attKp": 8.5,
            "attKd": 2.2,
            "dragCoeff": 0.55,
        }
        clips = ["stand", "sit", "lay", "wave", "bow", "dance"]

    elif robot_id == "crazyflie2":
        archetype = "rotorcraft"
        standing_z = 0.016
        extra_root_geoms = [
            '<geom name="pcb_col" type="box" pos="0 0 0" size="0.032 0.032 0.008" contype="1" conaffinity="1" friction="0.6 0.005 0.001"/>',
            '<geom name="foot_0" type="sphere" pos="-0.032 0.032 -0.011" size="0.005" contype="1" conaffinity="1" friction="0.85 0.01 0.002"/>',
            '<geom name="foot_1" type="sphere" pos="-0.032 -0.032 -0.011" size="0.005" contype="1" conaffinity="1" friction="0.85 0.01 0.002"/>',
            '<geom name="foot_2" type="sphere" pos="0.032 0.032 -0.011" size="0.005" contype="1" conaffinity="1" friction="0.85 0.01 0.002"/>',
            '<geom name="foot_3" type="sphere" pos="0.032 -0.032 -0.011" size="0.005" contype="1" conaffinity="1" friction="0.85 0.01 0.002"/>',
        ]
        kp_list = [0.0] * 4
        kv_list = [0.002] * 4
        force_lim = [0.05] * 4
        damping_list = [0.0001] * 4
        armature_list = [0.00002] * 4
        ctrl_spec = {
            "hoverHeightM": 0.36,
            "boostHeightM": 0.72,
            "maxHorizontalMS": 2.2,
            "maxYawRadS": 4.2,
            "maxTiltRad": 0.42,
            "rotorJoints": [0, 1, 2, 3],
            "rotorSpinRadS": 42.0,
            "altKp": 0.65,
            "altKd": 0.24,
            "attKp": 0.018,
            "attKd": 0.0032,
            "dragCoeff": 0.012,
        }
        clips = ["stand", "sit", "lay", "wave", "bow", "dance"]

    elif robot_id == "barkour_vb":
        archetype = "quadruped"
        standing_z = 0.285
        # home pose: hip = 0.50 rad (28.65 deg), knee = 1.00 rad (57.30 deg)
        ref_deg = [
            0.0, 28.65, 57.30,   # FL (0,1,2)
            0.0, 28.65, 57.30,   # HL (3,4,5)
            0.0, 28.65, 57.30,   # FR (6,7,8)
            0.0, 28.65, 57.30,   # HR (9,10,11)
        ]
        extra_root_geoms = [
            '<geom name="torso_col" type="box" pos="0.02 0 0.02" size="0.21 0.095 0.055" contype="1" conaffinity="1" friction="0.6 0.005 0.001"/>',
        ]
        # Barkour lower_leg foot hook sits at (-0.21425, -0.07798, 0) in lower_leg local frame (from barkour_vb.xml)!
        for j_knee, f_name in ((2, "foot_2"), (5, "foot_0"), (8, "foot_3"), (11, "foot_1")):
            foot_geom_specs_on_joint[j_knee] = [
                f'<geom name="shank_{j_knee}" type="capsule" fromto="-0.02 0 0 -0.195 -0.065 0" size="0.015" contype="1" conaffinity="1"/>',
                f'<geom name="{f_name}" type="sphere" pos="-0.21425 -0.07798 0" size="0.022" contype="1" conaffinity="1" friction="1.15 0.015 0.002"/>',
            ]
        kp_list = [120.0] * 12
        kv_list = [4.8] * 12
        force_lim = [58.0] * 12
        damping_list = [0.35] * 12
        armature_list = [0.012] * 12
        ctrl_spec = {
            "cadenceHz": 2.45,
            # Legs ordered [FL, FR, RL, RR]: -hip sweeps foot backward during stance (+X propulsion), -knee lifts foot up!
            "legs": [
                {"abd": 0, "hip": 1, "knee": 2, "abdSign": 1.0, "hipSign": -1.0, "kneeLiftDeg": -28.0, "hipSwingDeg": 20.0},
                {"abd": 6, "hip": 7, "knee": 8, "abdSign": 1.0, "hipSign": -1.0, "kneeLiftDeg": -28.0, "hipSwingDeg": 20.0},
                {"abd": 3, "hip": 4, "knee": 5, "abdSign": -1.0, "hipSign": -1.0, "kneeLiftDeg": -28.0, "hipSwingDeg": 20.0},
                {"abd": 9, "hip": 10, "knee": 11, "abdSign": -1.0, "hipSign": -1.0, "kneeLiftDeg": -28.0, "hipSwingDeg": 20.0},
            ],
            "maxLinearMS": 1.35,
        }
        postures = {
            "stand": {},
            "neutral": {},
            "sit": {"1": 12.0, "2": 28.0, "7": 12.0, "8": 28.0, "4": 62.0, "5": 112.0, "10": 62.0, "11": 112.0},
            "lay": {"1": 65.0, "2": 122.0, "7": 65.0, "8": 122.0, "4": 65.0, "5": 122.0, "10": 65.0, "11": 122.0},
            "bow": {"1": 58.0, "2": 108.0, "7": 58.0, "8": 108.0, "4": 18.0, "5": 38.0, "10": 18.0, "11": 38.0},
            "stretch": {"1": 8.0, "2": 32.0, "7": 8.0, "8": 32.0, "4": 46.0, "5": 75.0, "10": 46.0, "11": 75.0},
        }
        clips = ["stand", "sit", "lay", "bow", "stretch", "wave", "dance"]

    elif robot_id == "solo12":
        archetype = "quadruped"
        standing_z = 0.242
        # Front HFE = -38 deg, KFE = +76 deg; Hind HFE = +38 deg, KFE = -76 deg (symmetric X-knee!)
        ref_deg = [
            0.0, -38.0, 76.0,    # FL (0,1,2)
            0.0, -38.0, 76.0,    # FR (3,4,5)
            0.0,  38.0, -76.0,   # HL (6,7,8)
            0.0,  38.0, -76.0,   # HR (9,10,11)
        ]
        extra_root_geoms = [
            '<geom name="torso_col" type="box" pos="0 0 0" size="0.19 0.085 0.032" contype="1" conaffinity="1" friction="0.6 0.005 0.001"/>',
        ]
        for j_knee, f_name, sy in ((2, "foot_2", 1.0), (5, "foot_3", -1.0), (8, "foot_0", 1.0), (11, "foot_1", -1.0)):
            foot_geom_specs_on_joint[j_knee] = [
                f'<geom name="shank_{j_knee}" type="capsule" fromto="0 {0.009*sy:.4f} -0.02 0 {0.009*sy:.4f} -0.145" size="0.011" contype="1" conaffinity="1"/>',
                f'<geom name="{f_name}" type="sphere" pos="0 {0.009*sy:.4f} -0.160" size="0.016" contype="1" conaffinity="1" friction="1.05 0.015 0.002"/>',
            ]
        kp_list = [18.0] * 12
        kv_list = [0.75] * 12
        force_lim = [9.5] * 12
        damping_list = [0.06] * 12
        armature_list = [0.003] * 12
        ctrl_spec = {
            "cadenceHz": 2.95,
            "legs": [
                {"abd": 0, "hip": 1, "knee": 2, "abdSign": 1.0, "hipSign": 1.0, "kneeLiftDeg": 28.0, "hipSwingDeg": 20.0},
                {"abd": 3, "hip": 4, "knee": 5, "abdSign": 1.0, "hipSign": 1.0, "kneeLiftDeg": 28.0, "hipSwingDeg": 20.0},
                {"abd": 6, "hip": 7, "knee": 8, "abdSign": 1.0, "hipSign": 1.0, "kneeLiftDeg": -28.0, "hipSwingDeg": 20.0},
                {"abd": 9, "hip": 10, "knee": 11, "abdSign": 1.0, "hipSign": 1.0, "kneeLiftDeg": -28.0, "hipSwingDeg": 20.0},
            ],
            "maxLinearMS": 1.25,
        }
        postures = {
            "stand": {},
            "sit": {"1": -20.0, "2": 42.0, "4": -20.0, "5": 42.0, "7": 66.0, "8": -125.0, "10": 66.0, "11": -125.0},
            "lay": {"1": -68.0, "2": 132.0, "4": -68.0, "5": 132.0, "7": 68.0, "8": -132.0, "10": 68.0, "11": -132.0},
            "bow": {"1": -62.0, "2": 118.0, "4": -62.0, "5": 118.0, "7": 26.0, "8": -52.0, "10": 26.0, "11": -52.0},
            "stretch": {"1": -24.0, "2": 50.0, "4": -24.0, "5": 50.0, "7": 50.0, "8": -92.0, "10": 50.0, "11": -92.0},
        }
        clips = ["stand", "sit", "lay", "bow", "stretch", "wave", "dance"]

    elif robot_id == "toddlerbot":
        archetype = "biped"
        standing_z = 0.312
        # Active 22 joints:
        # 0:neck_yaw, 1:neck_pitch, 2:waist_yaw, 3:waist_roll,
        # 4..9: L leg (hip_p, hip_r, hip_y, knee, ank_p, ank_r)
        # 10..15: R leg (hip_p, hip_r, hip_y, knee, ank_p, ank_r)
        # 16..18: L arm (sho_p, sho_r, el_r), 19..21: R arm (sho_p, sho_r, el_r)
        ref_deg = [
            0.0, 0.0, 0.0, 0.0,
            -8.20, 0.0, 0.0, -21.82, -13.62, 0.0,
             8.20, 0.0, 0.0,  21.82,  13.62, 0.0,
            10.0, 8.0, -30.0,
            -10.0, 8.0, -30.0,
        ]
        extra_root_geoms = [
            '<geom name="torso_col" type="box" pos="-0.01 0 0.05" size="0.048 0.055 0.075" contype="1" conaffinity="1"/>',
        ]
        # Exact sole center pos="0.0358 0 -0.0267" from toddlerbot_2xc.xml!
        foot_geom_specs_on_joint[9] = [
            '<geom name="foot_0" type="box" pos="0.0358 0 -0.026" size="0.054 0.029 0.008" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
            '<geom name="foot_2" type="sphere" pos="0.072 0 -0.026" size="0.008" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
        ]
        foot_geom_specs_on_joint[15] = [
            '<geom name="foot_1" type="box" pos="0.0358 0 -0.026" size="0.054 0.029 0.008" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
            '<geom name="foot_3" type="sphere" pos="0.072 0 -0.026" size="0.008" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
        ]
        kp_list = [26.0] * len(joints)
        kv_list = [1.15] * len(joints)
        force_lim = [14.0] * len(joints)
        damping_list = [0.10] * len(joints)
        armature_list = [0.005] * len(joints)
        ctrl_spec = {
            "cadenceHz": 2.15,
            "leftLeg": {
                "hipPitch": 4, "hipRoll": 5, "hipYaw": 6, "knee": 7, "anklePitch": 8, "ankleRoll": 9,
                "sweepBackSign": 1.0, "kneeLiftSign": -1.0, "soleLevelHipSign": -1.0, "soleLevelKneeSign": 1.0,
                "ankBalPitchSign": 1.0, "ankBalRollSign": 1.0, "hipSwayRollSign": 0.0, "hipYawTurnSign": 1.0,
            },
            "rightLeg": {
                "hipPitch": 10, "hipRoll": 11, "hipYaw": 12, "knee": 13, "anklePitch": 14, "ankleRoll": 15,
                "sweepBackSign": -1.0, "kneeLiftSign": 1.0, "soleLevelHipSign": -1.0, "soleLevelKneeSign": 1.0,
                "ankBalPitchSign": -1.0, "ankBalRollSign": 1.0, "hipSwayRollSign": 0.0, "hipYawTurnSign": 1.0,
            },
            "arms": {"lPitch": 16, "rPitch": 19, "lSign": -1.0, "rSign": 1.0, "swingDeg": 16.0},
            "torsoYawJoint": 2,
            "waistRollJoint": 3,
            "waistRollDeg": 8.5,
            "ankleSwayDeg": 4.5,
            "headYawJoint": 0,
            "headPitchJoint": 1,
            "hipSwingDeg": 9.0,
            "kneeLiftDeg": 18.0,
            "swayRollDeg": 0.0,
            "ankKp": 0.70,
            "ankKd": 0.10,
            "ankRollKp": 0.55,
            "ankRollKd": 0.08,
            "captureGain": 0.55,
            "velCaptureGain": 16.0,
            "forwardLeanRad": 0.030,
            "maxLinearMS": 0.28,
        }
        postures = {
            "stand": {},
            "sit": {"4": -42.0, "7": -76.0, "8": -34.0, "10": 42.0, "13": 76.0, "14": 34.0},
            "bow": {"1": 24.0, "4": -32.0, "10": 32.0, "16": -25.0, "19": 25.0},
            "wave": {"0": -18.0, "19": 95.0, "20": 55.0, "21": -55.0},
        }
        clips = ["stand", "sit", "bow", "wave", "dance"]

    elif robot_id == "berkeley_biped":
        archetype = "biped"
        standing_z = 0.514
        # CoM-centered standing pose (sole 100% flat on floor: HFE + KFE + FFE = +9.74 deg)
        ref_deg = [
            -4.07, 5.90, -20.00, 56.32, -26.58, 7.22,
             4.07, -5.90, -20.00, 56.32, -26.58, -7.22,
        ]
        extra_root_geoms = [
            '<geom name="torso_col" type="box" pos="0 0 0.08" size="0.095 0.11 0.14" contype="1" conaffinity="1"/>',
        ]
        # Exact flat-sole foot1 orientation & dimensions from berkeley_humanoid.xml!
        foot_geom_specs_on_joint[5] = [
            '<geom name="foot_0" type="box" pos="0 -0.0429 0.0133" quat="0.45452 -0.541675 -0.541675 -0.45452" size="0.082 0.032 0.007" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
            '<geom name="foot_2" type="sphere" pos="0 -0.038 0.072" size="0.005" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
        ]
        foot_geom_specs_on_joint[11] = [
            '<geom name="foot_1" type="box" pos="0 -0.0429 0.0133" quat="-0.45452 0.541675 0.541675 0.45452" size="0.082 0.032 0.007" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
            '<geom name="foot_3" type="sphere" pos="0 -0.038 0.072" size="0.005" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
        ]
        kp_list = [145.0] * 12
        kv_list = [8.5] * 12
        force_lim = [85.0] * 12
        damping_list = [0.85] * 12
        armature_list = [0.015] * 12
        ctrl_spec = {
            "cadenceHz": 1.95,
            "leftLeg": {
                "hipYaw": 0, "hipRoll": 1, "hipPitch": 2, "knee": 3, "anklePitch": 4, "ankleRoll": 5,
                "sweepBackSign": 1.0, "kneeLiftSign": 1.0, "soleLevelHipSign": -1.0, "soleLevelKneeSign": -1.0,
                "ankBalPitchSign": 1.0, "ankBalRollSign": -1.0, "hipSwayRollSign": 1.0, "hipYawTurnSign": 1.0,
            },
            "rightLeg": {
                "hipYaw": 6, "hipRoll": 7, "hipPitch": 8, "knee": 9, "anklePitch": 10, "ankleRoll": 11,
                "sweepBackSign": 1.0, "kneeLiftSign": 1.0, "soleLevelHipSign": -1.0, "soleLevelKneeSign": -1.0,
                "ankBalPitchSign": 1.0, "ankBalRollSign": -1.0, "hipSwayRollSign": 1.0, "hipYawTurnSign": 1.0,
            },
            "hipSwingDeg": 7.5,
            "kneeLiftDeg": 13.0,
            "swayRollDeg": 3.5,
            "ankKp": 0.70,
            "ankKd": 0.10,
            "ankRollKp": 0.50,
            "ankRollKd": 0.07,
            "captureGain": 0.55,
            "velCaptureGain": 16.0,
            "forwardLeanRad": 0.025,
            "maxLinearMS": 0.30,
        }
        postures = {
            "stand": {},
            "sit": {"2": -56.0, "3": 108.0, "4": -42.0, "8": -56.0, "9": 108.0, "10": -42.0},
            "bow": {"2": -45.0, "3": 68.0, "4": -18.0, "8": -45.0, "9": 68.0, "10": -18.0},
        }
        clips = ["stand", "sit", "bow", "wave", "dance"]

    elif robot_id == "robotis_op3":
        archetype = "biped"
        standing_z = 0.286
        # 0:head_pan, 1:head_tilt, 2..4:L arm, 5..7:R arm, 8..13:L leg, 14..19:R leg
        ref_deg = [
            0.0, 5.0,
            12.0, 68.0, -35.0,
            -12.0, -68.0, 35.0,
            0.0, 0.0, -18.0, 36.0, 17.3, 0.0,
            0.0, 0.0,  18.0, -36.0, -17.3, 0.0,
        ]
        extra_root_geoms = [
            '<geom name="torso_col" type="box" pos="-0.01 0 0.065" size="0.055 0.065 0.075" contype="1" conaffinity="1"/>',
        ]
        foot_geom_specs_on_joint[13] = [
            '<geom name="foot_0" type="box" pos="0.024 0.013 -0.0265" size="0.0635 0.039 0.005" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
            '<geom name="foot_2" type="sphere" pos="0.068 0.013 -0.0265" size="0.006" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
        ]
        foot_geom_specs_on_joint[19] = [
            '<geom name="foot_1" type="box" pos="0.024 -0.013 -0.0265" size="0.0635 0.039 0.005" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
            '<geom name="foot_3" type="sphere" pos="0.068 -0.013 -0.0265" size="0.006" contype="1" conaffinity="1" friction="1.15 0.02 0.003"/>',
        ]
        kp_list = [28.0] * 20
        kv_list = [1.25] * 20
        force_lim = [16.0] * 20
        damping_list = [0.15] * 20
        armature_list = [0.006] * 20
        ctrl_spec = {
            "cadenceHz": 2.20,
            "leftLeg": {
                "hipYaw": 8, "hipRoll": 9, "hipPitch": 10, "knee": 11, "anklePitch": 12, "ankleRoll": 13,
                "sweepBackSign": 1.0, "kneeLiftSign": 1.0, "soleLevelHipSign": 1.0, "soleLevelKneeSign": 1.0,
                "ankBalPitchSign": -1.0, "ankBalRollSign": 1.0, "hipSwayRollSign": 1.0, "hipYawTurnSign": 1.0,
            },
            "rightLeg": {
                "hipYaw": 14, "hipRoll": 15, "hipPitch": 16, "knee": 17, "anklePitch": 18, "ankleRoll": 19,
                "sweepBackSign": -1.0, "kneeLiftSign": -1.0, "soleLevelHipSign": 1.0, "soleLevelKneeSign": 1.0,
                "ankBalPitchSign": 1.0, "ankBalRollSign": 1.0, "hipSwayRollSign": 1.0, "hipYawTurnSign": 1.0,
            },
            "arms": {"lPitch": 2, "rPitch": 5, "lSign": -1.0, "rSign": 1.0, "swingDeg": 20.0},
            "headYawJoint": 0,
            "headPitchJoint": 1,
            "hipSwingDeg": 9.5,
            "kneeLiftDeg": 15.0,
            "swayRollDeg": 4.2,
            "ankKp": 0.70,
            "ankKd": 0.10,
            "ankRollKp": 0.55,
            "ankRollKd": 0.08,
            "captureGain": 0.55,
            "velCaptureGain": 16.0,
            "forwardLeanRad": 0.025,
            "maxLinearMS": 0.34,
        }
        postures = {
            "stand": {},
            "sit": {"10": -52.0, "11": 98.0, "12": 46.0, "16": 52.0, "17": -98.0, "18": -46.0},
            "bow": {"1": 25.0, "10": -34.0, "16": 34.0, "2": -30.0, "5": 30.0},
            "wave": {"0": -20.0, "5": 110.0, "6": 45.0, "7": 65.0},
        }
        clips = ["stand", "sit", "bow", "wave", "dance"]

    elif robot_id == "mecha_george":
        archetype = "biped"
        standing_z = float(meta["standingRootHeightM"]) - 0.06
        # CoM-balanced reverse-knee BattleMech stance (sole stays 100% level: 12 + 6 - 6 - 12 = 0 deg)
        ref_deg = [
            0.0, 0.0,
            0.0, 0.0, 0.0, 0.0,
            0.0, 12.0, 6.0, -6.0, -12.0,
            0.0, 12.0, 6.0, -6.0, -12.0,
        ]
        extra_root_geoms = [
            '<geom name="pelvis_col" type="box" pos="-0.2 0 0.8" size="0.95 1.10 1.35" contype="1" conaffinity="1"/>',
        ]
        fb = meta.get("footBoundsMj", [-0.45, 0.95, -0.45, 0.45, -0.35])
        fcx = 0.5 * (fb[0] + fb[1])
        fhx = max(0.55, 0.5 * (fb[1] - fb[0]))
        fhy = max(0.42, 0.5 * (fb[3] - fb[2]))
        fcz = fb[4] + 0.12
        foot_geom_specs_on_joint[10] = [
            f'<geom name="foot_0" type="box" pos="{fcx:.3f} 0 {fcz:.3f}" size="{fhx:.3f} {fhy:.3f} 0.12" contype="1" conaffinity="1" friction="1.25 0.03 0.005"/>',
            f'<geom name="foot_2" type="sphere" pos="{fcx + fhx - 0.12:.3f} 0 {fcz:.3f}" size="0.13" contype="1" conaffinity="1" friction="1.25 0.03 0.005"/>',
        ]
        foot_geom_specs_on_joint[15] = [
            f'<geom name="foot_1" type="box" pos="{fcx:.3f} 0 {fcz:.3f}" size="{fhx:.3f} {fhy:.3f} 0.12" contype="1" conaffinity="1" friction="1.25 0.03 0.005"/>',
            f'<geom name="foot_3" type="sphere" pos="{fcx + fhx - 0.12:.3f} 0 {fcz:.3f}" size="0.13" contype="1" conaffinity="1" friction="1.25 0.03 0.005"/>',
        ]
        kp_list = [850000.0] * 16
        kv_list = [95000.0] * 16
        force_lim = [480000.0] * 16
        damping_list = [12000.0] * 16
        armature_list = [85.0] * 16
        ctrl_spec = {
            "cadenceHz": 0.92,
            "leftLeg": {
                "hipRoll": 6, "hipPitch": 7, "knee": 8, "anklePitch": 9, "footPitch": 10,
                "sweepBackSign": 1.0, "kneeLiftSign": 1.0, "soleLevelHipSign": -0.5, "soleLevelKneeSign": -0.5,
                "ankBalPitchSign": 1.0, "ankBalRollSign": 1.0, "hipSwayRollSign": -1.0, "hipYawTurnSign": 1.0,
            },
            "rightLeg": {
                "hipRoll": 11, "hipPitch": 12, "knee": 13, "anklePitch": 14, "footPitch": 15,
                "sweepBackSign": 1.0, "kneeLiftSign": 1.0, "soleLevelHipSign": -0.5, "soleLevelKneeSign": -0.5,
                "ankBalPitchSign": 1.0, "ankBalRollSign": 1.0, "hipSwayRollSign": -1.0, "hipYawTurnSign": 1.0,
            },
            "arms": {"lPitch": 2, "rPitch": 4, "lSign": -1.0, "rSign": -1.0, "swingDeg": 14.0},
            "torsoYawJoint": 0,
            "headPitchJoint": 1,
            "hipSwingDeg": 11.0,
            "kneeLiftDeg": 18.0,
            "swayRollDeg": 3.2,
            "ankKp": 0.65,
            "ankKd": 0.12,
            "ankRollKp": 0.50,
            "ankRollKd": 0.10,
            "captureGain": 0.55,
            "velCaptureGain": 16.0,
            "forwardLeanRad": 0.025,
            "maxLinearMS": 1.8,
        }
        postures = {
            "stand": {},
            "sit": {"7": -26.0, "8": 46.0, "9": -22.0, "12": -26.0, "13": 46.0, "14": -22.0},
            "bow": {"1": 22.0, "7": -18.0, "12": -18.0, "2": 25.0, "4": 25.0},
            "wave": {"0": -18.0, "4": -55.0, "5": 42.0},
        }
        clips = ["stand", "sit", "bow", "wave", "dance"]

    elif robot_id == "mecha_leela":
        archetype = "biped"
        standing_z = float(meta["standingRootHeightM"]) - 0.05
        # CoM-balanced scout walker stance (sole stays 100% level: 11 + 5 - 5 - 11 = 0 deg)
        ref_deg = [
            0.0, 0.0,
            0.0, 11.0, 5.0, -5.0, -11.0,
            0.0, 11.0, 5.0, -5.0, -11.0,
        ]
        extra_root_geoms = [
            '<geom name="pelvis_col" type="box" pos="-0.2 0 0.65" size="0.85 0.95 1.05" contype="1" conaffinity="1"/>',
        ]
        fb = meta.get("footBoundsMj", [-0.45, 0.90, -0.44, 0.44, -0.35])
        fcx = 0.5 * (fb[0] + fb[1])
        fhx = max(0.52, 0.5 * (fb[1] - fb[0]))
        fhy = max(0.40, 0.5 * (fb[3] - fb[2]))
        fcz = fb[4] + 0.12
        foot_geom_specs_on_joint[6] = [
            f'<geom name="foot_0" type="box" pos="{fcx:.3f} 0 {fcz:.3f}" size="{fhx:.3f} {fhy:.3f} 0.12" contype="1" conaffinity="1" friction="1.25 0.03 0.005"/>',
            f'<geom name="foot_2" type="sphere" pos="{fcx + fhx - 0.12:.3f} 0 {fcz:.3f}" size="0.13" contype="1" conaffinity="1" friction="1.25 0.03 0.005"/>',
        ]
        foot_geom_specs_on_joint[11] = [
            f'<geom name="foot_1" type="box" pos="{fcx:.3f} 0 {fcz:.3f}" size="{fhx:.3f} {fhy:.3f} 0.12" contype="1" conaffinity="1" friction="1.25 0.03 0.005"/>',
            f'<geom name="foot_3" type="sphere" pos="{fcx + fhx - 0.12:.3f} 0 {fcz:.3f}" size="0.13" contype="1" conaffinity="1" friction="1.25 0.03 0.005"/>',
        ]
        kp_list = [480000.0] * 12
        kv_list = [55000.0] * 12
        force_lim = [280000.0] * 12
        damping_list = [7500.0] * 12
        armature_list = [48.0] * 12
        ctrl_spec = {
            "cadenceHz": 1.08,
            "leftLeg": {
                "hipRoll": 2, "hipPitch": 3, "knee": 4, "anklePitch": 5, "footPitch": 6,
                "sweepBackSign": 1.0, "kneeLiftSign": 1.0, "soleLevelHipSign": -0.5, "soleLevelKneeSign": -0.5,
                "ankBalPitchSign": 1.0, "ankBalRollSign": 1.0, "hipSwayRollSign": -1.0, "hipYawTurnSign": 1.0,
            },
            "rightLeg": {
                "hipRoll": 7, "hipPitch": 8, "knee": 9, "anklePitch": 10, "footPitch": 11,
                "sweepBackSign": 1.0, "kneeLiftSign": 1.0, "soleLevelHipSign": -0.5, "soleLevelKneeSign": -0.5,
                "ankBalPitchSign": 1.0, "ankBalRollSign": 1.0, "hipSwayRollSign": -1.0, "hipYawTurnSign": 1.0,
            },
            "torsoYawJoint": 0,
            "headPitchJoint": 1,
            "hipSwingDeg": 11.5,
            "kneeLiftDeg": 18.0,
            "swayRollDeg": 3.4,
            "ankKp": 0.65,
            "ankKd": 0.12,
            "ankRollKp": 0.50,
            "ankRollKd": 0.10,
            "captureGain": 0.55,
            "velCaptureGain": 16.0,
            "forwardLeanRad": 0.025,
            "maxLinearMS": 2.0,
        }
        postures = {
            "stand": {},
            "sit": {"3": -28.0, "4": 48.0, "5": -22.0, "8": -28.0, "9": 48.0, "10": -22.0},
            "bow": {"1": 24.0, "3": -18.0, "8": -18.0},
            "wave": {"0": 28.0, "1": -14.0},
        }
        clips = ["stand", "sit", "bow", "wave", "dance"]

    # Track exact DFS 1-DOF joint offset, extra mass, & geom IDs!
    qadr = [0] * len(joints)
    vadr = [0] * len(joints)
    dfs_dof_counter = 0
    extra_mass_total = 0.0
    geom_names_dfs: list[str] = ["floor"]

    def register_geoms_in_xml_snippet(snippet: str) -> None:
        parts = snippet.split('<geom ')
        for pt in parts[1:]:
            if 'name="' in pt:
                geom_names_dfs.append(pt.split('name="')[1].split('"')[0])
            else:
                geom_names_dfs.append("__unnamed__")

    for rg in extra_root_geoms:
        register_geoms_in_xml_snippet(rg)

    def render_joint_body(j: dict[str, Any], indent: int) -> str:
        nonlocal dfs_dof_counter, extra_mass_total
        j_idx = int(j["index"])
        qadr[j_idx] = 7 + dfs_dof_counter
        vadr[j_idx] = 6 + dfs_dof_counter
        dfs_dof_counter += 1
        pad = "  " * indent
        px, py, pz = j["posMj"]
        qw, qx, qy, qz = j["quatMj"]
        ax, ay, az = j["axisMj"]
        r0, r1 = j["range"]
        jtype = j["kind"]
        mass = max(0.001, float(j["massKg"]))
        inertia = diag_box_inertia(mass, max(0.03, lx * 0.25), max(0.03, ly * 0.25), max(0.03, lz * 0.25))
        lim_attr = f'range="{r0} {r1}"' if (r1 - r0) < 100.0 else 'limited="false"'
        lines = [
            f'{pad}<body name="b_{j_idx}_{j["name"]}" pos="{px} {py} {pz}" quat="{qw} {qx} {qy} {qz}">',
            f'{pad}  <inertial pos="0 0 0" mass="{mass}" diaginertia="{inertia}"/>',
            f'{pad}  <joint name="j_{j_idx}" type="{jtype}" axis="{ax} {ay} {az}" {lim_attr} damping="{damping_list[j_idx]}" armature="{armature_list[j_idx]}"/>',
        ]
        for fg in foot_geom_specs_on_joint.get(j_idx, []):
            register_geoms_in_xml_snippet(fg)
            lines.append(f"{pad}  {fg}")
        for cb_xml, cb_dofs, cb_mass in extra_child_bodies_on_joint.get(j_idx, []):
            register_geoms_in_xml_snippet(cb_xml)
            dfs_dof_counter += cb_dofs
            extra_mass_total += cb_mass
            lines.append(f"{pad}  {cb_xml}")
        for ch in children_map.get(j_idx, []):
            lines.append(render_joint_body(ch, indent + 1))
        lines.append(f"{pad}</body>")
        return "\n".join(lines)

    body_blocks = [render_joint_body(j, 3) for j in children_map.get(None, [])]
    for eb_xml, eb_dofs, eb_mass in extra_bodies_after_joints:
        register_geoms_in_xml_snippet(eb_xml)
        dfs_dof_counter += eb_dofs
        extra_mass_total += eb_mass
        body_blocks.append(f"      {eb_xml}")

    # Build actuators in exact Joint_0 .. Joint_{N-1} order!
    actuator_lines: list[str] = []
    for j_idx, j in enumerate(joints):
        kp = kp_list[j_idx]
        kv = kv_list[j_idx]
        fl = force_lim[j_idx]
        r0, r1 = j["range"]
        if kp <= 0.0:
            # Velocity / spin motor!
            actuator_lines.append(
                f'    <velocity name="act_{j_idx}" joint="j_{j_idx}" kv="{kv}" ctrlrange="-80 80" forcerange="{-fl} {fl}"/>'
            )
        else:
            cr = f'ctrlrange="{r0} {r1}"' if (r1 - r0) < 100.0 else ""
            actuator_lines.append(
                f'    <position name="act_{j_idx}" joint="j_{j_idx}" kp="{kp}" kv="{kv}" {cr} forcerange="{-fl} {fl}"/>'
            )
    for ea in extra_actuators:
        actuator_lines.append(f"    {ea}")

    root_inertia = diag_box_inertia(root_mass, lx * 0.7, ly * 0.7, lz * 0.5)
    xml_text = "\n".join([
        f'<mujoco model="{robot_id}">',
        '  <compiler angle="radian" coordinate="local" autolimits="true"/>',
        '  <option timestep="0.002" integrator="implicitfast" iterations="25" solver="Newton"/>',
        '  <default>',
        '    <geom condim="3" friction="0.95 0.015 0.002" margin="0"/>',
        '  </default>',
        '  <worldbody>',
        '    <geom name="floor" type="plane" size="40 40 0.05" contype="1" conaffinity="3" friction="0.95 0.015 0.002" solref="0.014 1.0" rgba="0.78 0.80 0.84 1"/>',
        f'    <body name="torso" pos="0 0 {standing_z:.5f}">',
        '      <freejoint name="root"/>',
        f'      <inertial pos="0 0 0" mass="{root_mass}" diaginertia="{root_inertia}"/>',
        '      <site name="imu" pos="0 0 0" size="0.01"/>',
        *[f"      {rg}" for rg in extra_root_geoms],
        *body_blocks,
        '    </body>',
        '  </worldbody>',
        '  <actuator>',
        *actuator_lines,
        '  </actuator>',
        '  <sensor>',
        '    <framequat name="imu_quat" objtype="site" objname="imu"/>',
        '    <gyro name="imu_gyro" site="imu"/>',
        '    <accelerometer name="imu_accel" site="imu"/>',
        '  </sensor>',
        '</mujoco>',
        '',
    ])

    init_qpos = [0.0] * (7 + dfs_dof_counter)
    init_qpos[2] = round(standing_z, 5)
    init_qpos[3] = 1.0
    for j_idx, rdeg in enumerate(ref_deg):
        val = rdeg * 0.001 if joints[j_idx]["kind"] == "slide" else math.radians(rdeg)
        init_qpos[qadr[j_idx]] = round(val, 6)

    foot_geom_ids: list[int] = []
    for f_i in range(4):
        target_name = f"foot_{f_i}"
        if target_name in geom_names_dfs:
            foot_geom_ids.append(geom_names_dfs.index(target_name))

    total_mass = round(root_mass + sum(float(j["massKg"]) for j in joints) + extra_mass_total, 3)

    cfg = {
        "schemaVersion": 1,
        "id": robot_id,
        "archetype": archetype,
        "physicsHz": 500,
        "controlHz": 50,
        "standingRootHeightM": round(standing_z, 5),
        "massKg": total_mass,
        "dimensionsM": dims,
        "triangles": meta["triangles"],
        "jointNames": [j["name"] for j in joints],
        "jointKinds": [j["kind"] for j in joints],
        "actuatorModes": ["velocity" if kp_list[i] <= 0 else "position" for i in range(len(joints))],
        "referenceJointDeg": ref_deg,
        "qadr": qadr,
        "vadr": vadr,
        "initQpos": init_qpos,
        "torsoBodyId": 1,
        "floorGeomId": 0,
        "footGeomIds": foot_geom_ids,
        "quatSensorAdr": 0,
        "gyroSensorAdr": 4,
        "accelSensorAdr": 7,
        "controller": ctrl_spec,
        "postures": postures,
        "availableClips": clips,
    }
    return xml_text, cfg


def optimize_glb(raw_glb: Path, final_glb: Path) -> None:
    final_glb.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        step1 = Path(td) / "resized.glb"
        step2 = Path(td) / "webp.glb"
        subprocess.run(
            [str(GLTF_TRANSFORM), "resize", str(raw_glb), str(step1), "--width", "1024", "--height", "1024"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [str(GLTF_TRANSFORM), "webp", str(step1), str(step2), "--quality", "86"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [str(GLTF_TRANSFORM), "meshopt", str(step2), str(final_glb), "--level", "medium"],
            check=True,
            stdout=subprocess.DEVNULL,
        )


def main() -> None:
    only_arg = sys.argv[1] if len(sys.argv) > 1 else ""
    skip_blender = only_arg == "--xml-only"
    if skip_blender:
        only_arg = ""
    OUT_GLB_DIR.mkdir(parents=True, exist_ok=True)
    OUT_SIM_DIR.mkdir(parents=True, exist_ok=True)
    meta_cache_path = Path("/tmp/ainekio-open-robots-meta-cache.json")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        raw_dir = tmp_dir / "raw"
        raw_dir.mkdir()
        meta_json = tmp_dir / "meta.json"
        worker_py = tmp_dir / "blender_worker.py"
        worker_py.write_text(BLENDER_WORKER_CODE, encoding="utf-8")

        if skip_blender and meta_cache_path.exists():
            all_meta = json.loads(meta_cache_path.read_text(encoding="utf-8"))
        else:
            print("=== Running Blender 5.2.2 True-Scale Mesh Decimation & GLB Export ===")
            subprocess.run(
                [
                    str(BLENDER_BIN),
                    "--background",
                    "--python",
                    str(worker_py),
                    "--",
                    str(SRC_DIR),
                    str(raw_dir),
                    str(meta_json),
                    only_arg,
                ],
                check=True,
            )
            all_meta = json.loads(meta_json.read_text(encoding="utf-8"))
            cached = json.loads(meta_cache_path.read_text(encoding="utf-8")) if meta_cache_path.exists() else {}
            cached.update(all_meta)
            meta_cache_path.write_text(json.dumps(cached, indent=2), encoding="utf-8")

        print("\n=== Compressing GLBs (WebP <=512 + Meshopt) & Writing MuJoCo XML/JSON ===")
        summary_rows = []
        for robot_id, meta in all_meta.items():
            raw_glb = raw_dir / f"{robot_id}.glb"
            final_glb = OUT_GLB_DIR / f"{robot_id}.glb"
            if not skip_blender and raw_glb.exists():
                optimize_glb(raw_glb, final_glb)

            xml_text, cfg = generate_xml_and_config(robot_id, meta)
            (OUT_SIM_DIR / f"{robot_id}.xml").write_text(xml_text, encoding="utf-8")
            (OUT_SIM_DIR / f"{robot_id}.json").write_text(
                json.dumps(cfg, separators=(",", ":")) + "\n", encoding="utf-8"
            )
            kb = final_glb.stat().st_size / 1024.0
            summary_rows.append((robot_id, cfg["archetype"], cfg["massKg"], cfg["dimensionsM"], meta["triangles"], kb))
            print(
                f"  [OK] {robot_id:15s} | {cfg['archetype']:12s} | mass={cfg['massKg']:8.3f} kg "
                f"| dims={cfg['dimensionsM']} m | tris={meta['triangles']:6,d} | glb={kb:6.1f} KB"
            )

        print(f"\nExported {len(summary_rows)} production robots cleanly!")


if __name__ == "__main__":
    main()
