"""Find the faces a boolean *slash* leaves in contact, from the modifier stack.

A slash cuts a piece out of an object with one cutter used twice: as a Difference on
the object (which keeps a cavity) and as an Intersect on a copy (the piece that fills
it). The faces both booleans create lie on the cutter's surface; where the piece is
still in place, they lie on each other with opposite normals and are never seen. The
crease around them is what LOD1 strips replace.

1. ``slash_cutters``: cutters used both ways in the collection.
2. ``slash_faces_tagged``: while active, a Geometry Nodes modifier right after each of
   those booleans marks the faces lying on the cutter (face attribute ``CUT_ATTRIBUTE``).
   The mark follows the geometry through the rest of the stack, the conversion and the
   join into the LOD mesh.
3. ``contact_faces``: in the merged mesh, the marked faces covered by another marked
   face facing the other way. Pieces moved out of place keep their cut faces visible.
"""

import math
from contextlib import contextmanager

import bmesh
import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import intersect_point_line
from mathutils.kdtree import KDTree

from .utils import DECAL_ATTRIBUTE, iter_objects_deep

CUT_ATTRIBUTE = "bonk_cut"
SEAM_LAYER = "bonk_seam"  # edge layer: welded slash seams
TAG_GROUP = ".Bonk Slash Tag"
TAG_MODIFIER = "BonkSlashTag"
TAG_TOLERANCE = 1e-4  # on the cutter, relative to the cutter size
CONTACT_TOLERANCE = 1e-4  # covered, relative to the mesh size
OPPOSITE = -0.95  # normals dot product of the two sides of a cut
SHARP_ANGLE = math.radians(30.0)  # welded seams sharper than this stay sharp
CORNER_PULL = 0.01  # outline samples are moved this far towards the face centre


def _live_booleans(obj):
    for index, mod in enumerate(obj.modifiers):
        if mod.type == 'BOOLEAN' and mod.show_viewport and mod.operand_type == 'OBJECT' \
                and mod.object is not None:
            yield index, mod


def slash_cutters(objects):
    """Cutter objects used as a Difference by one object and an Intersect by another."""
    operations = {}
    for obj in objects:
        for _index, mod in _live_booleans(obj):
            operations.setdefault(mod.object, set()).add(mod.operation)
    return {cutter for cutter, ops in operations.items() if {'DIFFERENCE', 'INTERSECT'} <= ops}


def _tag_group():
    """Node group: OR into ``CUT_ATTRIBUTE`` the faces lying on the ``Cutter`` object."""
    group = bpy.data.node_groups.get(TAG_GROUP)
    if group is not None:
        return group
    group = bpy.data.node_groups.new(TAG_GROUP, 'GeometryNodeTree')
    interface = group.interface
    interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    interface.new_socket("Cutter", in_out='INPUT', socket_type='NodeSocketObject')
    interface.new_socket("Tolerance", in_out='INPUT', socket_type='NodeSocketFloat')
    interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')

    nodes, links = group.nodes, group.links
    inputs = nodes.new('NodeGroupInput')
    outputs = nodes.new('NodeGroupOutput')
    info = nodes.new('GeometryNodeObjectInfo')
    info.transform_space = 'RELATIVE'  # cutter in the modified object's space
    proximity = nodes.new('GeometryNodeProximity')
    proximity.target_element = 'FACES'
    near = nodes.new('FunctionNodeCompare')
    near.data_type, near.operation = 'FLOAT', 'LESS_EQUAL'
    valid = nodes.new('FunctionNodeBooleanMath')
    valid.operation = 'AND'  # no cutter geometry: distance 0 but not valid
    previous = nodes.new('GeometryNodeInputNamedAttribute')
    previous.data_type = 'INT'
    previous.inputs["Name"].default_value = CUT_ATTRIBUTE
    either = nodes.new('FunctionNodeBooleanMath')
    either.operation = 'OR'  # earlier slashes of the same object stay marked
    store = nodes.new('GeometryNodeStoreNamedAttribute')
    store.data_type, store.domain = 'INT', 'FACE'
    store.inputs["Name"].default_value = CUT_ATTRIBUTE

    links.new(inputs.outputs["Cutter"], info.inputs["Object"])
    links.new(info.outputs["Geometry"], proximity.inputs["Geometry"])
    links.new(proximity.outputs["Distance"], near.inputs["A"])
    links.new(inputs.outputs["Tolerance"], near.inputs["B"])
    links.new(near.outputs["Result"], valid.inputs[0])
    links.new(proximity.outputs["Is Valid"], valid.inputs[1])
    links.new(previous.outputs["Attribute"], either.inputs[0])
    links.new(valid.outputs[0], either.inputs[1])
    links.new(inputs.outputs["Geometry"], store.inputs["Geometry"])
    links.new(either.outputs[0], store.inputs["Value"])
    links.new(store.outputs["Geometry"], outputs.inputs["Geometry"])
    return group


def _tolerance(obj, cutter):
    """``TAG_TOLERANCE`` of the cutter size, in ``obj``'s local space."""
    to_local = obj.matrix_world.inverted_safe() @ cutter.matrix_world
    corners = [to_local @ Vector(c) for c in cutter.bound_box]
    lo = Vector((min(c[i] for c in corners) for i in range(3)))
    hi = Vector((max(c[i] for c in corners) for i in range(3)))
    return max((hi - lo).length, 1e-9) * TAG_TOLERANCE


@contextmanager
def slash_faces_tagged(collection):
    """Mark the faces left by slash booleans in ``collection`` while the context is active.

    Yields the number of tagged booleans. Linked (library) objects are left alone.
    """
    objects = list(iter_objects_deep(collection))
    cutters = slash_cutters(objects)
    added = []
    group = _tag_group() if cutters else None
    try:
        for obj in objects:
            if obj.library is not None:
                continue
            # Highest index first, so the indices of the booleans still to do are kept.
            for index, mod in reversed(list(_live_booleans(obj))):
                if mod.object not in cutters:
                    continue
                tag = obj.modifiers.new(TAG_MODIFIER, 'NODES')
                tag.node_group = group
                for item in group.interface.items_tree:
                    if item.item_type != 'SOCKET' or item.in_out != 'INPUT':
                        continue
                    if item.name == "Cutter":
                        tag[item.identifier] = mod.object
                    elif item.name == "Tolerance":
                        tag[item.identifier] = _tolerance(obj, mod.object)
                obj.modifiers.move(len(obj.modifiers) - 1, index + 1)
                added.append((obj, tag.name))
        yield len(added)
    finally:
        for obj, name in added:
            tag = obj.modifiers.get(name)
            if tag is not None:
                obj.modifiers.remove(tag)
        if group is not None and group.users == 0:
            bpy.data.node_groups.remove(group)


def contact_faces(bm):
    """Faces of ``bm`` marked by ``slash_faces_tagged`` and covered by another marked face.

    Covered: the centre and points just inside each corner and edge middle lie on a
    marked face facing the other way (the other side of the same cut). Testing the
    outline matters when the two sides were bevelled differently: a band of the cut
    face then stays visible at the bottom of the crease.
    """
    layer = bm.faces.layers.int.get(CUT_ATTRIBUTE)
    if layer is None:
        return []
    marked = [f for f in bm.faces if f[layer]]
    if len(marked) < 2:
        return []
    tolerance = _size_of(_body_verts(bm)) * CONTACT_TOLERANCE

    bm.normal_update()
    bm.verts.index_update()
    tree = BVHTree.FromPolygons([v.co.copy() for v in bm.verts],
                                [[v.index for v in f.verts] for f in marked])

    def covered(face, point):
        for _co, _normal, index, _dist in tree.find_nearest_range(point, tolerance):
            other = marked[index]
            if other is not face and other.normal.dot(face.normal) < OPPOSITE:
                return True
        return False

    contact = []
    for f in marked:
        if f.normal.length_squared < 1e-20:
            continue
        center = f.calc_center_median()
        outline = [v.co for v in f.verts] + [(e.verts[0].co + e.verts[1].co) * 0.5 for e in f.edges]
        points = [center] + [center.lerp(p, 1.0 - CORNER_PULL) for p in outline]
        if all(covered(f, p) for p in points):
            contact.append(f)
    return contact


def _body_verts(bm):
    """Vertices of ``bm`` not only used by decal faces (``DECAL_ATTRIBUTE``).

    Decals are open, floating geometry: they must not count in the tolerances nor offer
    open vertices to the welding, or adding a decal would change how the body is welded.
    """
    layer = bm.faces.layers.int.get(DECAL_ATTRIBUTE)
    if layer is None:
        return list(bm.verts)
    return [v for v in bm.verts if not v.link_faces or any(not f[layer] for f in v.link_faces)]


def _size(bm):
    return _size_of(_body_verts(bm))


def _size_of(verts):
    if not verts:
        return 1e-9
    lo = Vector((min(v.co[i] for v in verts) for i in range(3)))
    hi = Vector((max(v.co[i] for v in verts) for i in range(3)))
    return max((hi - lo).length, 1e-9)


def _split_at_touching_verts(bm, edges, tolerance):
    """Cut open seam edges where another open vertex lies on them (T-junctions)."""
    open_verts = [v for v in _body_verts(bm) if v.is_boundary]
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


def remove_and_weld(bm, hidden):
    """Delete the ``hidden`` contact faces, weld the pieces along them, tag the seams.

    Returns the seam edges (edge layer ``SEAM_LAYER`` = 1).
    """
    size = _size(bm)
    tolerance = size * 1e-5
    seam = bm.edges.layers.int.get(SEAM_LAYER) or bm.edges.layers.int.new(SEAM_LAYER)
    if not hidden:
        return []
    # Seams are found two ways:
    # - edges shared by a removed face and a kept one survive the deletion with faces;
    # - the rims of the two sides of a cut are separate geometry: the openings left by
    #   the deletion are found by position on the removed surface.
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


def remove_contacts(bm):
    """Delete the slash contact faces of ``bm`` and weld the two sides of each cut.

    Returns the welded seam edges (edge layer ``SEAM_LAYER`` = 1).
    """
    seams = remove_and_weld(bm, contact_faces(bm))
    loose = [v for v in bm.verts if not v.link_faces]
    if loose:
        bmesh.ops.delete(bm, geom=loose, context='VERTS')
    return [e for e in seams if e.is_valid]


def clear_marks(bm):
    """Remove the slash face marks and seam tags from ``bm``."""
    layer = bm.faces.layers.int.get(CUT_ATTRIBUTE)
    if layer is not None:
        bm.faces.layers.int.remove(layer)
    seam = bm.edges.layers.int.get(SEAM_LAYER)
    if seam is not None:
        bm.edges.layers.int.remove(seam)


def delete_contact_faces(obj):
    """Remove the slash contact faces of mesh ``obj`` (marked by ``slash_faces_tagged``).

    Only those: other hidden faces (alpha cards, interiors meant to be kept) stay.
    Returns how many faces were removed.
    """
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        before = len(bm.faces)
        for e in remove_contacts(bm):
            # The two sides now share the crease bottom: keep it shading as a corner.
            if len(e.link_faces) == 2 and e.calc_face_angle(0.0) > SHARP_ANGLE:
                e.smooth = False
        clear_marks(bm)
        bm.to_mesh(obj.data)
        obj.data.update()
        return before - len(bm.faces)
    finally:
        bm.free()
