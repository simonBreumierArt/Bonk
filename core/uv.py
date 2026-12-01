"""UV helpers."""

from math import floor

import bmesh
import bpy

_UV_EPS = 1e-4


def _uv_close(a, b):
    return abs(a.x - b.x) < _UV_EPS and abs(a.y - b.y) < _UV_EPS


def _uv_islands(bm, uv_layer):
    """Group faces into islands connected by edges that are continuous in UV space."""
    neighbors = {face: set() for face in bm.faces}
    for face in bm.faces:
        for l1 in face.loops:
            uv1 = l1[uv_layer].uv
            for l2 in l1.link_loops:
                uv2_a = l2[uv_layer].uv
                uv2_b = l2.link_loop_next[uv_layer].uv
                if _uv_close(uv1, uv2_a) or _uv_close(uv1, uv2_b):
                    neighbors[face].add(l2.face)

    unvisited = set(bm.faces)
    islands = []
    while unvisited:
        seed = unvisited.pop()
        island = {seed}
        stack = [seed]
        while stack:
            for neighbor in neighbors[stack.pop()]:
                if neighbor in unvisited:
                    unvisited.remove(neighbor)
                    island.add(neighbor)
                    stack.append(neighbor)
        islands.append(island)
    return islands


def clamp_uv():
    """Shift every UV island of the active mesh by whole tiles so its U center lies in [0, 1)."""
    obj = bpy.context.active_object
    if obj is None or obj.type != 'MESH':
        return

    was_edit = obj.mode == 'EDIT'
    if not was_edit:
        bpy.ops.object.mode_set(mode='EDIT')

    bm = bmesh.from_edit_mesh(obj.data)
    uv_layer = bm.loops.layers.uv.verify()

    for island in _uv_islands(bm, uv_layer):
        loops = [loop for face in island for loop in face.loops]
        u_coords = [loop[uv_layer].uv.x for loop in loops]
        shift = -floor((min(u_coords) + max(u_coords)) / 2.0)
        if shift:
            for loop in loops:
                loop[uv_layer].uv.x += shift

    bmesh.update_edit_mesh(obj.data)

    if not was_edit:
        bpy.ops.object.mode_set(mode='OBJECT')
