"""LOD1 generation where inner/contact faces are replaced by thin decal strips."""

import math

import bmesh
import bpy
from mathutils.bvhtree import BVHTree
from mathutils.geometry import intersect_point_line
from mathutils.kdtree import KDTree

from . import crevice
from .export import build_export_mesh
from .inner_faces import delete_inner_faces
from .utils import (
    add_modifier, collection_suffix, deselect_all_mesh_elements, finalize_lod_shading,
    main_bevels_hidden, make_active, set_mesh_select_mode, set_mode,
)

STRIPS_NAME = "Strips"
FACE_INSET_THICKNESS = 0.03


# ---------------------------------------------------------------------------
# Inner / double face detection
# ---------------------------------------------------------------------------

def _face_is_covered(bvh, bm, face, eps):
    """True if ``face`` is coincident with, or fully covered by, another face."""
    normal = face.normal
    center = face.calc_center_median()

    # 1. Exact duplicate: another coplanar face centered on the same spot.
    for _loc, _nor, index, _dist in bvh.find_nearest_range(center, eps * 0.1):
        if index != face.index and abs(bm.faces[index].normal.dot(normal)) > 0.999:
            return True

    # 2. Sample the face center and points pulled in slightly from each corner.
    samples = [center]
    for vert in face.verts:
        nearest = min(samples, key=lambda pt: (pt - vert.co).length_squared)
        samples.append(vert.co + (nearest - vert.co) * 0.1)

    # 3. Each sample must hit another, parallel face from one side or the other.
    for point in samples:
        covered = False
        for offset in (eps * 2, -eps * 2):
            direction = -normal if offset > 0 else normal
            loc, _nor, index, _dist = bvh.ray_cast(point + normal * offset, direction)
            if loc is not None and index != face.index:
                covered = abs(bm.faces[index].normal.dot(normal)) > 0.99
                break
        if not covered:
            return False
    return True


def select_inner_faces(obj, eps=1e-3):
    """Select faces of ``obj`` that are buried against other geometry.

    Only faces touching vertices that have a coincident twin are tested. Ends in
    object mode and returns the selected face indices.
    """
    set_mode('EDIT')
    set_mesh_select_mode('FACE')
    bpy.ops.mesh.select_all(action='DESELECT')

    bm = bmesh.from_edit_mesh(obj.data)
    bm.faces.ensure_lookup_table()
    bvh = BVHTree.FromBMesh(bm)

    doubles = bmesh.ops.find_doubles(bm, verts=bm.verts, dist=eps)["targetmap"]
    candidates = set()
    for vert, target in doubles.items():
        candidates.update(f.index for f in vert.link_faces)
        candidates.update(f.index for f in target.link_faces)

    inner = [i for i in candidates if _face_is_covered(bvh, bm, bm.faces[i], eps)]
    for i in inner:
        bm.faces[i].select = True

    bmesh.update_edit_mesh(obj.data)
    set_mode('OBJECT')
    return inner


# ---------------------------------------------------------------------------
# Edge helpers
# ---------------------------------------------------------------------------

def _edge_key(co_a, co_b, digits):
    a = (round(co_a.x, digits), round(co_a.y, digits), round(co_a.z, digits))
    b = (round(co_b.x, digits), round(co_b.y, digits), round(co_b.z, digits))
    return (a, b) if a <= b else (b, a)


def select_edges_by_coords(obj, edge_coords, digits=4):
    """Select the edges of ``obj`` matching ``edge_coords`` (pairs of positions).

    Only edges inside the last vertex group are considered.
    """
    set_mode('EDIT')
    if obj.vertex_groups:
        obj.vertex_groups.active_index = len(obj.vertex_groups) - 1
        bpy.ops.object.vertex_group_select()
    set_mode('OBJECT')

    verts = obj.data.vertices
    lookup = {
        _edge_key(verts[e.vertices[0]].co, verts[e.vertices[1]].co, digits): e.index
        for e in obj.data.edges if e.select
    }
    wanted = [lookup[k] for k in (_edge_key(a, b, digits) for a, b in edge_coords) if k in lookup]

    deselect_all_mesh_elements()
    for index in wanted:
        obj.data.edges[index].select = True


def split_boundary_edges_at_touching_verts(obj, tolerance=1e-5):
    """Cut selected boundary edges wherever another vertex lies on them (fixes T-junctions).

    Leaves the object in edit mode.
    """
    set_mode('EDIT')
    me = obj.data
    bm = bmesh.from_edit_mesh(me)
    bm.verts.ensure_lookup_table()

    kd = KDTree(len(bm.verts))
    for v in bm.verts:
        kd.insert(v.co, v.index)
    kd.balance()

    tol_sq = tolerance * tolerance
    jobs = []  # (edge, start position, sorted target positions)
    for e in bm.edges:
        if not (e.is_boundary and e.select):
            continue
        v1, v2 = e.verts
        p1, p2 = v1.co.copy(), v2.co.copy()
        lo = [min(p1[i], p2[i]) - tolerance for i in range(3)]
        hi = [max(p1[i], p2[i]) + tolerance for i in range(3)]

        # Any vertex passing the bbox + distance tests below lies within this radius
        # of the midpoint (overshoot past an end is at most 2*sqrt(3)*tol + tol).
        radius = (p2 - p1).length / 2 + 5 * tolerance
        hits = []
        for co, index, _dist in kd.find_range((p1 + p2) / 2, radius):
            if index == v1.index or index == v2.index:
                continue
            if not all(lo[i] <= co[i] <= hi[i] for i in range(3)):
                continue
            nearest, factor = intersect_point_line(co, p1, p2)
            if -tolerance <= factor <= 1.0 + tolerance and (co - nearest).length_squared <= tol_sq:
                hits.append((factor, co.copy()))
        if hits:
            hits.sort(key=lambda h: h[0])
            jobs.append((e, p1, [co for _f, co in hits]))

    if not jobs:
        return

    for edge, start, targets in jobs:
        result = bmesh.ops.bisect_edges(bm, edges=[edge], cuts=len(targets))
        new_verts = [g for g in result["geom_split"] if isinstance(g, bmesh.types.BMVert)]
        new_verts.sort(key=lambda nv: (nv.co - start).length_squared)
        for nv, target in zip(new_verts, targets):
            nv.co = target

    bm.verts.ensure_lookup_table()
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=tolerance)
    bmesh.update_edit_mesh(me)


def merge_all_verts():
    set_mode('EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    set_mesh_select_mode('VERT')
    bpy.ops.mesh.remove_doubles()
    bpy.ops.mesh.select_all(action='DESELECT')
    set_mesh_select_mode('EDGE')
    set_mode('OBJECT')


# ---------------------------------------------------------------------------
# Strip construction
# ---------------------------------------------------------------------------

def _create_face_inset(strips):
    """Separate the remaining selected faces into an inset ring object, if any."""
    set_mode('EDIT')
    set_mesh_select_mode('FACE')
    set_mode('OBJECT')
    if not any(p.select for p in strips.data.polygons):
        return None

    set_mode('EDIT')
    bpy.ops.mesh.separate(type='SELECTED')
    set_mode('OBJECT')
    inset = next(o for o in bpy.context.selected_objects if o != strips)
    make_active(inset, deselect_others=True)

    set_mode('EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.mesh.inset(thickness=FACE_INSET_THICKNESS, depth=0)
    bpy.ops.mesh.delete(type='FACE')
    set_mode('OBJECT')
    bpy.ops.object.select_all(action='DESELECT')
    return inset


def _connected_edge_count(face):
    return sum(1 for e in face.edges if not e.is_boundary)


def _dmnop(m, n, o, p):
    return (m[0] - n[0]) * (o[0] - p[0]) + (m[1] - n[1]) * (o[1] - p[1]) + (m[2] - n[2]) * (o[2] - p[2])


def _clean_strip_intersections(obj, eps):
    """Collapse strip faces connected on 3+ sides onto the crossing point of their neighbors."""
    changed = True
    while changed:
        changed = False
        set_mode('EDIT')
        bm = bmesh.from_edit_mesh(obj.data)
        for face in bm.faces:
            if _connected_edge_count(face) <= 2:
                continue

            split = bmesh.ops.split_edges(bm, edges=[face.edges[0]])
            bm.edges.ensure_lookup_table()
            first_edge = face.edges[0]  # re-read: the split may rebind the face's edge

            side_edges = [e.index for v in first_edge.verts for e in v.link_edges
                          if face not in e.link_faces]
            v1, v2 = (v.co for v in bm.edges[side_edges[0]].verts)
            v3, v4 = (v.co for v in bm.edges[side_edges[1]].verts)

            # Closest point between lines (v1, v2) and (v3, v4).
            mua = _dmnop(v1, v3, v4, v3) * _dmnop(v4, v3, v2, v1) - _dmnop(v1, v3, v2, v1) * _dmnop(v4, v3, v4, v3)
            det = _dmnop(v2, v1, v2, v1) * _dmnop(v4, v3, v4, v3) - _dmnop(v4, v3, v2, v1) ** 2
            if det < eps:
                point = (first_edge.verts[0].co + first_edge.verts[1].co) / 2
            else:
                point = v1 + (mua / det) * (v2 - v1)

            dir_ab = (v2 - v1) / max((v2 - v1).length, 1e-6)
            dir_cd = (v4 - v3) / max((v4 - v3).length, 1e-6)
            if not (dir_ab == dir_cd or dir_ab == -dir_cd):
                for e in split["edges"]:
                    if e.index != first_edge.index:
                        a, b = e.verts
                        target = a if math.dist(a.co, point) < math.dist(b.co, point) else b
                        target.co = point

            bmesh.ops.pointmerge(bm, verts=first_edge.verts, merge_co=point)
            changed = True

        set_mode('OBJECT')


def _build_strips(strips, edge_coords, inset, crease_offset, eps):
    """Bevel the stored contact edges into strips and keep only the bevel faces."""
    select_edges_by_coords(strips, edge_coords)
    set_mode('EDIT')
    bpy.ops.mesh.bevel(offset=crease_offset, offset_pct=0, affect='EDGES')
    set_mesh_select_mode('FACE')
    bpy.ops.mesh.select_all(action='INVERT')
    bpy.ops.mesh.delete(type='FACE')
    set_mode('OBJECT')
    if inset is not None:
        inset.select_set(True)
        bpy.ops.object.join()
    _clean_strip_intersections(strips, eps)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _apply_triangulate(obj):
    mod = add_modifier(obj, 'TRIANGULATE', keep_custom_normals=True)
    bpy.ops.object.modifier_apply(modifier=mod.name, report=True)


def create_lod1_with_strips(collection, eps=1e-2, crease_offset=0.15, bevel_reduction=2,
                            auto_uv=True, pivot_at_cursor=True, delete_inner=False):
    """Build ``<collection>_LOD1`` with inner faces removed and replaced by decal strips."""
    # Instance empties and curves can't enter mesh edit mode: use the first real mesh.
    first = next((o for o in collection.objects if o.type == 'MESH'), None)
    if first is None:
        first = next((o for o in collection.all_objects if o.type == 'MESH'), None)
    bpy.ops.object.select_all(action='DESELECT')
    if first is not None:
        make_active(first)
        set_mode('EDIT')
        set_mesh_select_mode('FACE')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.mesh.normals_make_consistent(inside=False)
        bpy.ops.mesh.select_all(action='DESELECT')
        set_mode('OBJECT')

    with main_bevels_hidden(collection), collection_suffix(collection, "_LOD1"):
        # Inner faces are needed to find where the strips go: they are only cleaned up
        # at the end (see below), never before detection.
        lod1 = build_export_mesh(collection, triangulate=False, bevel_reduction=bevel_reduction,
                                 auto_uv=auto_uv, pivot_at_cursor=pivot_at_cursor)
        _apply_triangulate(lod1)

        # Work on a copy to find inner faces and turn their outline into strips.
        make_active(lod1)
        bpy.ops.object.duplicate()
        strips = bpy.context.active_object
        strips.name = STRIPS_NAME
        deselect_all_mesh_elements()

        inner_faces = select_inner_faces(strips, eps)

        verts = strips.data.vertices
        edge_coords = [(verts[a].co.copy(), verts[b].co.copy())
                       for p in strips.data.polygons if p.select for a, b in p.edge_keys]

        set_mode('EDIT')
        bpy.ops.object.vertex_group_add()
        strips.vertex_groups.active_index = len(strips.vertex_groups) - 1
        bpy.ops.object.vertex_group_assign()
        bpy.ops.mesh.delete(type='FACE')
        merge_all_verts()
        select_edges_by_coords(strips, edge_coords)
        split_boundary_edges_at_touching_verts(strips)

        inset = _create_face_inset(strips)
        make_active(strips)
        _build_strips(strips, edge_coords, inset, crease_offset, eps)

        if strips.data.polygons:
            strips = crevice.multi_auto_crevice_uv(use_id=False)
            strips.name = STRIPS_NAME
            strips.select_set(False)
        else:
            bpy.data.objects.remove(strips)
            strips = None

        # Remove the inner faces from the LOD itself, then merge the strips in.
        make_active(lod1)
        set_mode('EDIT')
        bpy.ops.mesh.select_all(action='DESELECT')
        set_mesh_select_mode('FACE')
        set_mode('OBJECT')
        for i in inner_faces:
            lod1.data.polygons[i].select = True
        set_mode('EDIT')
        bpy.ops.mesh.delete(type='FACE')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.mesh.remove_doubles()
        set_mode('OBJECT')

        # Hidden faces the strip detection left (e.g. thin channels next to bevels), on
        # the LOD body only: the strips are joined afterwards and never tested.
        if delete_inner:
            delete_inner_faces(lod1)

        if strips is not None:
            strips.select_set(True)
        bpy.ops.object.join()

        finalize_lod_shading(lod1)

    return lod1
