"""LOD1 where the seams between touching pieces are covered by thin decal strips.

1. The collection is merged into one mesh (main bevels hidden, other bevels reduced).
2. Pieces are cut against each other (exact knife), so where they touch or cross,
   both sides get matching edges, even when they were tessellated differently.
3. Faces that cannot be seen from outside (contact faces, buried parts, thin channels
   next to bevels; see ``inner_faces``) are deleted, and the pieces are welded along
   the openings left behind. Those welded edges are the seams: no coordinate
   matching, no rounding.
4. Strips: the seams are bevelled on a copy of the body (BMesh bevel, no overlap
   clamp, exactly the faces it creates are kept), so they lie on the surface on
   both sides of the seam and follow it around corners and junctions. They are then
   UVed like crevices and joined to the body.

All sizes are relative to the strip width or the object, never absolute.
"""

import math

import bmesh
import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import intersect_point_line
from mathutils.kdtree import KDTree

from . import crevice
from .export import build_export_mesh
from .inner_faces import find_inner_faces
from .utils import (
    collection_suffix, finalize_lod_shading, main_bevels_hidden, make_active, set_mode,
)

SEAM_LAYER = "bonk_seam"
LIFT = 0.5  # Displace strength of the strips, relative to the bevel offset (0.01 at 0.02)


def _size(bm):
    lo = Vector((min(v.co[i] for v in bm.verts) for i in range(3)))
    hi = Vector((max(v.co[i] for v in bm.verts) for i in range(3)))
    return max((hi - lo).length, 1e-9)


def _size_of(verts):
    lo = Vector((min(v.co[i] for v in verts) for i in range(3)))
    hi = Vector((max(v.co[i] for v in verts) for i in range(3)))
    return max((hi - lo).length, 1e-9)


def _split_at_touching_verts(bm, edges, tolerance):
    """Cut open seam edges where another open vertex lies on them (T-junctions)."""
    open_verts = [v for v in bm.verts if v.is_boundary]
    if not open_verts or not edges:
        return
    kd = KDTree(len(open_verts))
    for i, v in enumerate(open_verts):
        kd.insert(v.co, i)
    kd.balance()
    # Long edges are searched along a chain of small spheres, not one sphere as big as
    # the edge (knife cuts leave edges as long as the prop, that would return
    # everything).
    step = max(_size_of(open_verts) * 2e-3, tolerance * 10.0)
    jobs = []  # (edge, a, b, positions along a -> b)
    for e in [e for e in edges if e.is_valid and e.is_boundary]:
        a, b = e.verts
        pa, pb = a.co.copy(), b.co.copy()
        length = (pb - pa).length
        count = max(1, math.ceil(length / step))
        found = {}
        for k in range(count):
            center = pa.lerp(pb, (k + 0.5) / count)
            for co, i, _ in kd.find_range(center, length / (2 * count) + tolerance):
                found[i] = co
        on_edge = []
        for i, co in found.items():
            v = open_verts[i]
            if v is a or v is b:
                continue
            closest, t = intersect_point_line(co, pa, pb)
            if 0.0 < t < 1.0 and (co - closest).length <= tolerance:
                on_edge.append((t, co.copy()))
        if on_edge:
            on_edge.sort(key=lambda item: item[0])
            jobs.append((e, a, b, [co for _t, co in on_edge]))

    # bmesh.utils.edge_split, not the bisect operator: every operator call walks the
    # whole mesh, which dominates when thousands of edges are cut on a big prop.
    for e, a, b, positions in jobs:
        start = a
        for co in positions:
            here, there = start.co, b.co
            fac = (co - here).length / max((there - here).length, 1e-12)
            _new_edge, vert = bmesh.utils.edge_split(e, start, min(max(fac, 1e-6), 1.0 - 1e-6))
            vert.co = co
            e = next(edge for edge in vert.link_edges if edge.other_vert(vert) is b)
            start = vert


def _cut_and_weld(bm):
    """Knife-cut already done: remove hidden faces, weld the pieces, tag the seams.

    Returns the seam edges (edge layer ``SEAM_LAYER`` = 1).
    """
    size = _size(bm)
    tolerance = size * 1e-5
    seam = bm.edges.layers.int.get(SEAM_LAYER) or bm.edges.layers.int.new(SEAM_LAYER)

    hidden = find_inner_faces(bm)
    if not hidden:
        return []
    # Seams are found two ways, because the knife behaves differently on contacts:
    # - touching (coplanar) pieces get merged vertices: the outline edges are shared by
    #   the hidden faces and the visible ones, and survive the deletion with faces;
    # - crossing pieces keep both sides of the cut as separate geometry: the openings
    #   left by the deletion are found by position on the removed surface.
    for f in hidden:
        for e in f.edges:
            e[seam] = 1
    bm.verts.index_update()
    removed = BVHTree.FromPolygons([v.co.copy() for v in bm.verts],
                                   [[v.index for v in f.verts] for f in hidden])
    bmesh.ops.delete(bm, geom=hidden, context='FACES')

    def on_removed(co):
        return removed.find_nearest(co)[3] is not None and removed.find_nearest(co)[3] <= tolerance

    for e in bm.edges:
        if e.is_boundary and all(on_removed(v.co) for v in e.verts) \
                and on_removed((e.verts[0].co + e.verts[1].co) * 0.5):
            e[seam] = 1

    candidates = [e for e in bm.edges if e[seam]]
    _split_at_touching_verts(bm, candidates, tolerance)
    seam_verts = list({v for e in bm.edges if e[seam] for v in e.verts})
    bmesh.ops.remove_doubles(bm, verts=seam_verts, dist=tolerance)
    return [e for e in bm.edges if e[seam] and e.link_faces]


def _snap_slivers(bm, seam_edges, offset):
    """Merge seam vertices into a neighbour closer than the bevel offset.

    The bevel slides along the edges leaving the seam; one shorter than the offset makes
    it overshoot and leave the surface. Done on the strip copy only (the body keeps its
    exact shape); the seam moves by less than the offset.
    """
    seam = bm.edges.layers.int[SEAM_LAYER]
    on_seam = {v for e in seam_edges for v in e.verts}
    targetmap = {}
    for e in bm.edges:
        if e[seam]:
            continue
        a, b = e.verts
        if (a in on_seam) == (b in on_seam) or e.calc_length() >= offset:
            continue
        moving, keep = (a, b) if a in on_seam else (b, a)
        if moving not in targetmap and keep not in targetmap:
            targetmap[moving] = keep
    if targetmap:
        bmesh.ops.weld_verts(bm, targetmap=targetmap)


def _strip_mesh(body_bm, offset, name):
    """Mesh of strips straddling the tagged seams of ``body_bm`` (which is left untouched)."""
    bm = body_bm.copy()
    try:
        seam = bm.edges.layers.int[SEAM_LAYER]
        _snap_slivers(bm, [e for e in bm.edges if e[seam]], offset)
        edges = [e for e in bm.edges if e[seam] and e.link_faces]
        if not edges:
            return None
        verts = list({v for e in edges for v in e.verts})
        result = bmesh.ops.bevel(bm, geom=verts + edges, offset=offset, offset_type='OFFSET',
                                 segments=1, profile=0.5, affect='EDGES', clamp_overlap=False,
                                 loop_slide=True)
        keep = set(result["faces"])
        bmesh.ops.delete(bm, geom=[f for f in bm.faces if f not in keep], context='FACES')
        if not bm.faces:
            return None
        bm.edges.layers.int.remove(seam)
        mesh = bpy.data.meshes.new(name)
        bm.to_mesh(mesh)
        return mesh
    finally:
        bm.free()


def create_lod1_with_strips(collection, eps=1e-2, crease_offset=0.15, bevel_reduction=2,
                            auto_uv=True, pivot_at_cursor=True, delete_inner=False):
    """Build ``<collection>_LOD1`` with hidden faces removed and seams covered by strips.

    ``crease_offset`` is the strip half-width (bevel offset on each side of the seam).
    Hidden faces are always removed here, so ``delete_inner`` has no extra effect;
    ``eps`` is kept for compatibility.
    """
    with main_bevels_hidden(collection), collection_suffix(collection, "_LOD1"):
        lod1 = build_export_mesh(collection, triangulate=False, bevel_reduction=bevel_reduction,
                                 auto_uv=auto_uv, pivot_at_cursor=pivot_at_cursor)

        make_active(lod1, deselect_others=True)
        set_mode('EDIT')
        bm = bmesh.from_edit_mesh(lod1.data)
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])  # visibility needs outward normals
        bmesh.update_edit_mesh(lod1.data)
        bpy.ops.mesh.select_all(action='SELECT')
        # Cut the pieces against each other so touching and crossing areas share edges.
        bpy.ops.mesh.intersect(mode='SELECT', separate_mode='CUT', solver='EXACT')

        bm = bmesh.from_edit_mesh(lod1.data)
        seams = _cut_and_weld(bm)
        strip_mesh = _strip_mesh(bm, crease_offset, collection.name + "_Strips") if seams else None
        seam = bm.edges.layers.int.get(SEAM_LAYER)
        if seam is not None:
            bm.edges.layers.int.remove(seam)
        bmesh.update_edit_mesh(lod1.data)
        set_mode('OBJECT')

        if strip_mesh is not None:
            crevice.lay_out_bevel_strips(strip_mesh, lift=LIFT * crease_offset)
            strips = bpy.data.objects.new(strip_mesh.name, strip_mesh)
            for col in lod1.users_collection:
                col.objects.link(strips)
            strips.matrix_world = lod1.matrix_world.copy()
            make_active(lod1, deselect_others=True)
            strips.select_set(True)
            bpy.ops.object.join()
        else:
            make_active(lod1, deselect_others=True)

        finalize_lod_shading(lod1)
    return lod1
