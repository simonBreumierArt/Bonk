"""Rebuild a Bezier curve from a tube-like mesh."""

import bmesh
import bpy
from mathutils import Vector

from .utils import BonkError


def rdp_3d(points, epsilon):
    """Ramer-Douglas-Peucker simplification of a 3D polyline."""
    if len(points) < 3:
        return points

    first, last = points[0], points[-1]
    line = last - first
    length = line.length

    dmax, index = 0.0, 0
    for i in range(1, len(points) - 1):
        offset = points[i] - first
        d = offset.length if length == 0 else line.cross(offset).length / length
        if d > dmax:
            dmax, index = d, i

    if dmax > epsilon:
        return rdp_3d(points[:index + 1], epsilon)[:-1] + rdp_3d(points[index:], epsilon)
    return [first, last]


def _start_ring(bm, obj):
    """One boundary loop of an open tube, or the farthest vertex of a closed one."""
    boundary = next((v for v in bm.verts if v.is_boundary), None)
    if boundary is None:
        center = sum((Vector(c) for c in obj.bound_box), Vector()) / 8
        return {max(bm.verts, key=lambda v: (v.co - center).length)}

    ring, stack = set(), [boundary]
    while stack:
        vert = stack.pop()
        ring.add(vert)
        for edge in vert.link_edges:
            if edge.is_boundary:
                other = edge.other_vert(vert)
                if other not in ring:
                    stack.append(other)
    return ring


def _topological_rings(start):
    """Walk the mesh ring by ring (breadth-first) from ``start``."""
    visited = set(start)
    rings = [start]
    current = start
    while True:
        nxt = {e.other_vert(v) for v in current for e in v.link_edges} - visited
        if not nxt:
            return rings
        visited |= nxt
        rings.append(nxt)
        current = nxt


def reconstruct_spline_from_tube(obj, epsilon=0.02):
    """Create a Bezier curve along the center line of ``obj``, beveled to its radius."""
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        rings = _topological_rings(_start_ring(bm, obj))

        centers = []
        for ring in rings:
            centers.append(sum((v.co for v in ring), Vector()) / len(ring))
        last_ring = rings[-1]
        radius = sum((v.co - centers[-1]).length for v in last_ring) / len(last_ring)
    finally:
        bm.free()

    points = rdp_3d([obj.matrix_world @ c for c in centers], epsilon)
    if len(points) < 2:
        raise BonkError("Not enough points left to build a curve")

    curve = bpy.data.curves.new(name="Spline_Reconstruite", type='CURVE')
    curve.dimensions = '3D'
    curve.bevel_depth = radius
    spline = curve.splines.new('BEZIER')
    spline.bezier_points.add(len(points) - 1)
    for bp, co in zip(spline.bezier_points, points):
        bp.co = co
        bp.handle_left_type = 'AUTO'
        bp.handle_right_type = 'AUTO'

    curve_obj = bpy.data.objects.new("Curve_Reconstruite", curve)
    bpy.context.collection.objects.link(curve_obj)
    bpy.ops.object.select_all(action='DESELECT')
    bpy.context.view_layer.objects.active = curve_obj
    curve_obj.select_set(True)
    return curve_obj
