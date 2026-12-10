"""Day-to-day modeling helpers (bevels, cylinders, cleanup)."""

import math

import bmesh
import bpy
from mathutils.kdtree import KDTree

from .utils import add_modifier_op, set_mode

SMOOTH_BY_ANGLE = "Smooth by Angle"


def add_main_bevel(obj, width=0.015):
    """Add the ``MainBevel`` modifier and keep Smooth by Angle just before it."""
    if SMOOTH_BY_ANGLE not in obj.modifiers:
        bpy.ops.object.shade_auto_smooth()

    bevel = add_modifier_op(obj, 'BEVEL', use_selected_objects=True)
    bevel.name = "MainBevel"
    bevel.width = width
    bevel.harden_normals = True

    smooth = [m for m in obj.modifiers if SMOOTH_BY_ANGLE in m.name]
    if not smooth:
        return
    smooth = smooth[-1]
    smooth.use_pin_to_last = False
    bpy.ops.object.modifier_move_to_index(modifier=smooth.name,
                                          index=obj.modifiers.find(bevel.name))


def add_weight_bevel(obj, segments=3):
    bevel = add_modifier_op(obj, 'BEVEL', use_selected_objects=True)
    bevel.name = "WeightBevel"
    bevel.limit_method = 'WEIGHT'
    bevel.segments = segments


def _ensure_active_edge():
    """select_nth walks from the active edge: use a selected edge if none is active."""
    obj = bpy.context.edit_object
    bm = bmesh.from_edit_mesh(obj.data)
    active = bm.select_history.active
    if isinstance(active, bmesh.types.BMEdge) and active.select:
        return
    edge = next((e for e in bm.edges if e.select), None)
    if edge is not None:
        bm.select_history.add(edge)
        bmesh.update_edit_mesh(obj.data)


def _select_edge_loops():
    """Select the full loops of the selected edges (Select > Select Loops > Edge Loops).

    Blender 5.2 renamed ``mesh.loop_multi_select(ring=False)`` to
    ``mesh.select_edge_loop_multi``.
    """
    if "select_edge_loop_multi" in dir(bpy.ops.mesh):
        bpy.ops.mesh.select_edge_loop_multi()
    else:
        bpy.ops.mesh.loop_multi_select(ring=False)


def reduce_cylinder(factor=2):
    """Keep one loop out of every ``factor`` across the selected edge ring (edit mode)."""
    factor = max(2, int(factor))
    _ensure_active_edge()
    # Pattern along the ring: (factor - 1) loops dissolved, then 1 kept.
    bpy.ops.mesh.select_nth(skip=1, nth=factor - 1, offset=0)
    _select_edge_loops()
    bpy.ops.mesh.dissolve_edges()


# A cross-section turning more than this at a vertex is a corner, not part of a curve
# (a 5-sided cylinder turns 72 degrees per vertex and is still rounded).
CORNER_ANGLE = math.radians(75.0)
# Two circles fitted on consecutive vertex triplets describe the same curve when their
# centers are closer than this fraction of the radius.
SAME_CIRCLE = 0.1


def _circumcenter(a, b, c):
    """Center of the circle through three points, or None if they are (nearly) aligned."""
    ab, ac = b - a, c - a
    normal = ab.cross(ac)
    denom = 2.0 * normal.length_squared
    if denom < 1e-12 * max(ab.length_squared * ac.length_squared, 1e-30):
        return None
    return a + (normal.cross(ab) * ac.length_squared + ac.cross(normal) * ab.length_squared) / denom


def _arc_point(center, a, b, t):
    """Point at fraction ``t`` of the angle from ``a`` to ``b`` on their circle around ``center``."""
    ra, rb = a - center, b - center
    radius = (ra.length + rb.length) / 2.0
    return center + ra.normalized().slerp(rb.normalized(), t) * radius


def _next_along(edges_at, vert, edge):
    """Neighbour of ``vert`` continuing the cross-section beyond ``edge``, if it is smooth."""
    direction = (vert.co - edge.other_vert(vert).co).normalized()
    best, best_dot = None, math.cos(CORNER_ANGLE)
    for other in edges_at.get(vert, ()):
        if other is edge:
            continue
        nxt = other.other_vert(vert)
        dot = direction.dot((nxt.co - vert.co).normalized())
        if dot > best_dot:  # continues roughly straight on: same curve
            best, best_dot = nxt, dot
    return best


def _rounded_targets(edges, factor):
    """For each edge, where its ``factor - 1`` new points go on the local circle.

    Each side of the edge may suggest a circle: the one through the edge and its
    neighbour on that side. It is only trusted if the vertex one step further along
    lies on the same circle, which tells a real curve (a cylinder, a fillet) from a
    flat side that merely touches a curve. If no side gives a trusted circle, or one
    side continues straight, the edge stays straight. With two circles, the flatter
    one is used. Sharp corners and open ends give no suggestion.
    """
    edges_at = {}
    for e in edges:
        for v in e.verts:
            edges_at.setdefault(v, []).append(e)

    def edge_between(v1, v2):
        return next((x for x in edges_at.get(v1, ()) if x.other_vert(v1) is v2), None)

    def side_circle(near, far):
        """Circle suggested on ``near``'s side of edge (near, far), or 'STRAIGHT' / None."""
        edge = edge_between(near, far)
        neighbour = _next_along(edges_at, near, edge)
        if neighbour is None:
            return None
        center = _circumcenter(neighbour.co, near.co, far.co)
        if center is None:
            return 'STRAIGHT'
        beyond = _next_along(edges_at, neighbour, edge_between(neighbour, near))
        if beyond is not None and beyond is not far:
            check = _circumcenter(beyond.co, neighbour.co, near.co)
            radius = (near.co - center).length
            if check is None or (check - center).length > SAME_CIRCLE * radius:
                return None  # the neighbour belongs to another curve (or a flat run)
        return center

    targets = {}
    for e in edges:
        a, b = e.verts
        suggestions = [side_circle(a, b), side_circle(b, a)]
        centers = [c for c in suggestions if c is not None and c != 'STRAIGHT']
        center = None
        if centers and 'STRAIGHT' not in suggestions:
            center = max(centers, key=lambda c: (c - a.co).length)  # the flatter circle
        points = [_arc_point(center, a.co, b.co, k / factor) if center is not None
                  else a.co.lerp(b.co, k / factor) for k in range(1, factor)]
        targets[e] = (a.co.copy(), b.co.copy(), points)
    return targets


def _move_cuts_to_targets(verts, targets, factor):
    """Move the vertices the cut made (exactly at k/factor along an edge) to their targets.

    They are found by position: new vertices cannot be told apart from old ones by
    identity or by data layers (subdivision interpolates those from the edge ends).
    """
    straight, rounded, tolerance = [], [], []
    for a, b, points in targets:
        for k, point in enumerate(points, start=1):
            straight.append(a.lerp(b, k / factor))
            rounded.append(point)
            tolerance.append((b - a).length * 1e-4)
    if not straight:
        return
    kd = KDTree(len(straight))
    for i, co in enumerate(straight):
        kd.insert(co, i)
    kd.balance()
    for v in verts:
        _co, index, dist = kd.find(v.co)
        if index is not None and dist <= tolerance[index]:
            v.co = rounded[index]


def increase_cylinder(factor=2, round_shape=True):
    """Multiply the loops of the selected edge ring by ``factor`` (edit mode).

    Edges running between two selected loops are cut into ``factor`` parts. With
    ``round_shape`` the new points go on the curve the cross-section follows (a true
    circle on a cylinder), evenly spaced by angle, so the shape gets smoother; without
    it they stay on the existing faces. Selected loops with no selected neighbour are
    split locally instead, into ``factor`` loops around themselves.
    """
    factor = max(2, int(factor))
    _select_edge_loops()

    obj = bpy.context.edit_object
    bm = bmesh.from_edit_mesh(obj.data)
    loop_verts = {v for e in bm.edges if e.select for v in e.verts}
    between = [e for e in bm.edges
               if not e.select and e.verts[0] in loop_verts and e.verts[1] in loop_verts]
    if between:
        targets = _rounded_targets(between, factor) if round_shape else {}
        bmesh.ops.subdivide_edges(bm, edges=between, cuts=factor - 1, use_grid_fill=False)
        if targets:
            _move_cuts_to_targets(bm.verts, targets.values(), factor)
        bmesh.update_edit_mesh(obj.data)
        return

    # Isolated loops: split each one over the neighbouring faces.
    bpy.ops.mesh.bevel(offset_type='PERCENT', offset=0, offset_pct=100.0 * (factor - 1) / (2 * factor),
                       segments=factor - 1, profile=1.0, affect='EDGES')


def remove_unused_material_slots(obj):
    """Remove material slots that no face of ``obj`` uses. Returns the number removed."""
    mode = obj.mode
    set_mode('OBJECT')

    used = {p.material_index for p in obj.data.polygons}
    unused = [i for i in range(len(obj.material_slots)) if i not in used]
    for index in reversed(unused):  # highest first so lower indices stay valid
        obj.active_material_index = index
        bpy.ops.object.material_slot_remove()

    set_mode(mode)
    return len(unused)


def clean_decal_uvs(objects):
    """Rename the first UV map to ``UVMap`` and drop the ``Decal UVs`` layer."""
    for obj in objects:
        if obj.type != 'MESH' or not obj.data.uv_layers:
            continue
        layers = obj.data.uv_layers
        layers[0].name = "UVMap"
        decal = layers.get("Decal UVs")
        if decal is not None:
            layers.remove(decal)


def toggle_boolean_cutters(view_layer):
    """Show/hide every wireframe-display object (boolean cutters) together."""
    cutters = [o for o in view_layer.objects if o.display_type == 'WIRE']
    if not cutters:
        return
    hide = not cutters[0].hide_get()
    for obj in cutters:
        obj.hide_set(hide)
        obj.hide_viewport = hide
