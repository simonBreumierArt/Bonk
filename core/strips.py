"""LOD1 where the creases of boolean slashes are covered by thin decal strips.

1. The collection is merged into one mesh (main bevels hidden, other bevels reduced),
   with the faces the slash booleans create marked on the way (see ``slash``).
2. The marked faces lying against each other (the two sides of a slash whose piece is
   still in place) are deleted, and the pieces are welded along the openings left
   behind. Those welded edges are the seams. Other creases (pieces merely touching,
   moved slash pieces) are left alone.
3. Strips: the seams are bevelled on a copy of the body (BMesh bevel, no overlap
   clamp, exactly the faces it creates are kept), so they lie on the surface on
   both sides of the seam and follow it around corners and junctions. They are then
   UVed like crevices and joined to the body.

All sizes are relative to the strip width or the object, never absolute.
"""

import bmesh
import bpy

from . import crevice, slash
from .export import build_export_mesh
from .slash import SEAM_LAYER
from .utils import collection_suffix, finalize_lod_shading, main_bevels_hidden, make_active

LIFT = 0.5  # Displace strength of the strips, relative to the bevel offset (0.01 at 0.02)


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
                            auto_uv=True, uv_scale=1.0, pivot_at_cursor=True, delete_inner=False):
    """Build ``<collection>_LOD1`` with slash creases covered by strips.

    Only the creases of boolean slashes get strips (see ``slash``): their contact faces
    are removed and the two sides welded along them. ``crease_offset`` is the strip
    half-width (bevel offset on each side of the seam). Slash contact faces are always
    removed here, so ``delete_inner`` has no extra effect; ``eps`` is kept for
    compatibility.
    """
    with main_bevels_hidden(collection), collection_suffix(collection, "_LOD1"), \
            slash.slash_faces_tagged(collection):
        lod1 = build_export_mesh(collection, triangulate=False, bevel_reduction=bevel_reduction,
                                 auto_uv=auto_uv, uv_scale=uv_scale, pivot_at_cursor=pivot_at_cursor)

    with collection_suffix(collection, "_LOD1"):
        make_active(lod1, deselect_others=True)
        bm = bmesh.new()
        try:
            bm.from_mesh(lod1.data)
            seams = slash.remove_contacts(bm)
            strip_mesh = _strip_mesh(bm, crease_offset, collection.name + "_Strips") if seams else None
            slash.clear_marks(bm)
            bm.to_mesh(lod1.data)
        finally:
            bm.free()
        lod1.data.update()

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
