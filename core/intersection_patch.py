"""Intersection patch: a rounded fillet strip where two meshes meet.

1. Both evaluated meshes are copied to world space, each face tagged with its side
   (``SIDE_ATTRIBUTE``: 0 active, 1 other).
2. An Exact boolean Union turns the line where they cross into real edges shared
   by both surfaces: the edges between a face of each side.
3. Those edges are bevelled (round profile, ``size`` on each surface, ``segments``
   rows). The bevel faces are the patch; the rest of the union is discarded.

The patch gets the material of the active mesh that borders the intersection most,
a cube projection UV, smooth shading, and is parented to the active mesh. Its border
vertices go in two vertex groups, one per surface they lie on, and two Data Transfer
modifiers copy each surface's normals onto its border so the patch blends in.

The patch remembers its two meshes, size and resolution (``Object.bonk_patch``):
changing size or resolution rebuilds it in place.
"""

import math
from collections import Counter

import bmesh
import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree

from .utils import BonkError, make_active

SIDE_ATTRIBUTE = "bonk_patch_side"
GROUPS = ("Patch_Active", "Patch_Other")  # border vertices on each surface, by side
NORMAL_MODIFIERS = ("Normals Active", "Normals Other")
UV_PER_METER = 0.5  # 10.24 px/cm on a 2K texture: same as the LOD auto UV


def is_patch(obj):
    return obj is not None and obj.type == 'MESH' and obj.bonk_patch.source is not None


def make_patch(context, active, other, size, segments):
    """Create ``<active>_Patch`` along the intersection of ``active`` and ``other``."""
    bm, material_index = _build(context, active, other, size, segments)
    mesh = bpy.data.meshes.new(active.name + "_Patch")
    try:
        bm.to_mesh(mesh)
    finally:
        bm.free()

    material = None
    if material_index is not None and material_index < len(active.material_slots):
        material = active.material_slots[material_index].material
    mesh.materials.append(material)

    patch = bpy.data.objects.new(mesh.name, mesh)
    for col in active.users_collection:
        col.objects.link(patch)
    patch.parent = active  # the mesh is in world space: undo the parent transform
    patch.matrix_parent_inverse = active.matrix_world.inverted()
    for name in GROUPS:  # indices 0 and 1, as written by _build
        patch.vertex_groups.new(name=name)

    settings = patch.bonk_patch  # source last: before it is set, updates do nothing
    settings.size = size
    settings.segments = segments
    settings.other = other
    settings.source = active
    _add_normal_transfer(patch, active, other)
    make_active(patch, deselect_others=True)
    return patch


def rebuild(context, patch):
    """Rebuild ``patch`` from its meshes with its current size and resolution."""
    settings = patch.bonk_patch
    source, other = settings.source, settings.other
    if source is None or other is None:
        raise BonkError(f"'{patch.name}' lost one of its two meshes")
    bm, _material = _build(context, source, other, settings.size, settings.segments)
    try:
        # _build works in world space; keep the patch where it is
        bm.transform(patch.matrix_world.inverted())
        bm.to_mesh(patch.data)
    finally:
        bm.free()
    patch.data.update()


def on_settings_changed(settings, context):
    """Update callback of ``Object.bonk_patch`` size and resolution."""
    patch = settings.id_data
    if not is_patch(patch) or patch.mode != 'OBJECT':
        return
    try:
        rebuild(context, patch)
    except BonkError as error:
        print(f"Bonk: {error}")


def _build(context, active, other, size, segments):
    """World-space patch bmesh, with UV and border vertex groups, and the contact material."""
    union = _union_mesh(context, active, other)
    try:
        bm = bmesh.new()
        bm.from_mesh(union)
    finally:
        bpy.data.meshes.remove(union)

    try:
        side = bm.faces.layers.int.get(SIDE_ATTRIBUTE)
        seam = [e for e in bm.edges
                if len(e.link_faces) == 2 and side is not None
                and e.link_faces[0][side] != e.link_faces[1][side]]
        if not seam:
            raise BonkError(f"'{other.name}' does not intersect '{active.name}'")
        material_index = _contact_material(seam, side)
        trees = [_side_tree(bm, side, s) for s in (0, 1)]
        rows = [([_row(v, edges, side, trees, size) for v, edges in chain], closed)
                for chain, closed in _chains(seam)]
    finally:
        bm.free()

    patch = bmesh.new()
    try:
        for chain_rows, closed in rows:
            _grid(patch, chain_rows, closed, segments)
        for f in patch.faces:
            f.smooth = True
        _cube_uv(patch)
    except BaseException:
        patch.free()
        raise
    return patch, material_index


def _chains(seam):
    """Seam edges as ordered vertex runs: ``[(vertex, its seam edges), ...]``, ``closed``.

    A run stops at a vertex that does not have exactly two seam edges.
    """
    seam_set = set(seam)
    links = {}
    for e in seam:
        for v in e.verts:
            links.setdefault(v, []).append(e)
    used = set()
    chains = []
    starts = [v for v, es in links.items() if len(es) != 2] + list(links)
    for start in starts:
        for first in links[start]:
            if first in used:
                continue
            run, v, e = [start], start, first
            closed = False
            while True:
                used.add(e)
                v = e.other_vert(v)
                if v is start:
                    closed = True
                    break
                run.append(v)
                nxt = [x for x in links[v] if x not in used and x in seam_set]
                if len(links[v]) != 2 or not nxt:
                    break
                e = nxt[0]
            chains.append(([(x, links[x]) for x in run], closed))
    return [(chain, closed) for chain, closed in chains if len(chain) > 1]


def _side_tree(bm, side, value):
    """BVH of the union faces that come from one mesh."""
    bm.verts.index_update()
    faces = [[v.index for v in f.verts] for f in bm.faces if f[side] == value]
    return BVHTree.FromPolygons([v.co for v in bm.verts], faces) if faces else None


def _row(vertex, seam_edges, side, trees, size):
    """Seam point and where the patch ends on each surface, ``size`` away from it."""
    ends = []
    for this in (0, 1):
        # Away from the seam along this surface = the other surface's normal, flattened
        # onto this one: no need for the seam direction, which is noisy on tiny edges.
        directions = []
        for e in seam_edges:
            faces = {f[side]: f for f in e.link_faces}
            if 0 not in faces or 1 not in faces:
                continue
            n_this, n_other = faces[this].normal, faces[1 - this].normal
            d = n_other - n_this * n_other.dot(n_this)
            if d.length > 1e-6:
                directions.append(d.normalized())
        if directions:
            mean = sum(directions, Vector()).normalized()
            # Mitre at corners, at most twice the size
            stretch = 1.0 / max(min(mean.dot(d) for d in directions), 0.5)
            target = vertex.co + mean * size * stretch
        else:
            target = vertex.co.copy()
        hit = trees[this].find_nearest(target) if trees[this] else None
        ends.append(hit[0] if hit and hit[0] is not None else target)
    return vertex.co.copy(), ends[0], ends[1]


def _grid(bm, rows, closed, segments):
    """Quads between consecutive rows, each row a round profile from side 0 to side 1.

    The profile is Blender's round bevel shape: a quarter superellipse in the corner
    made by the seam point and the two ends, tangent to both surfaces.
    """
    deform = bm.verts.layers.deform.verify()
    grid = []
    for corner, end0, end1 in rows:
        a, b = end0 - corner, end1 - corner
        column = []
        for k in range(segments + 1):
            t = k / segments * math.pi / 2
            v = bm.verts.new(corner + a * (1 - math.sin(t)) + b * (1 - math.cos(t)))
            column.append(v)
        column[0][deform][0] = 1.0  # vertex group index == side
        column[-1][deform][1] = 1.0
        grid.append(column)
    pairs = list(zip(grid, grid[1:]))
    if closed:
        pairs.append((grid[-1], grid[0]))
    faces, vote = [], 0.0
    for i, (c0, c1) in enumerate(pairs):
        corner, end0, end1 = rows[i]
        outward = (end0 - corner) + (end1 - corner)  # the open air, seen from the seam
        for k in range(segments):
            quad = (c0[k], c1[k], c1[k + 1], c0[k + 1])
            if len(set(quad)) == 4:
                try:
                    f = bm.faces.new(quad)
                except ValueError:
                    continue  # duplicate face
                f.normal_update()
                vote += f.normal.dot(outward) * f.calc_area()
                faces.append(f)
    if faces and vote < 0:
        bmesh.ops.reverse_faces(bm, faces=faces)


def _cube_uv(bm):
    """Box projection on world axes, by face normal, at ``UV_PER_METER``."""
    uv = bm.loops.layers.uv.new("UVMap")
    for f in bm.faces:
        n = f.normal
        axis = max(range(3), key=lambda i: abs(n[i]))
        sign = 1.0 if n[axis] >= 0 else -1.0
        for loop in f.loops:
            x, y, z = loop.vert.co
            if axis == 0:
                u, v = sign * y, z
            elif axis == 1:
                u, v = -sign * x, z
            else:
                u, v = sign * x, y
            loop[uv].uv = (u * UV_PER_METER, v * UV_PER_METER)


def _add_normal_transfer(patch, active, other):
    """Copy each surface's normals onto the patch border lying on it."""
    if hasattr(patch.data, "use_auto_smooth"):  # Blender < 4.1: custom normals need it
        patch.data.use_auto_smooth = True
    for name, group, source in zip(NORMAL_MODIFIERS, GROUPS, (active, other)):
        mod = patch.modifiers.new(name, 'DATA_TRANSFER')
        mod.object = source
        mod.use_object_transform = True
        mod.use_loop_data = True
        mod.data_types_loops = {'CUSTOM_NORMAL'}
        mod.loop_mapping = 'POLYINTERP_NEAREST'
        mod.vertex_group = group


def _world_mesh(obj, depsgraph, side):
    """Evaluated mesh of ``obj`` in world space, every face tagged ``side``."""
    mesh = bpy.data.meshes.new_from_object(obj.evaluated_get(depsgraph))
    mesh.transform(obj.matrix_world)
    if obj.matrix_world.determinant() < 0:
        mesh.flip_normals()
    attribute = mesh.attributes.new(SIDE_ATTRIBUTE, 'INT', 'FACE')
    attribute.data.foreach_set("value", [side] * len(mesh.polygons))
    return mesh


def _union_mesh(context, active, other):
    """World-space Exact boolean Union of ``active`` and ``other`` (a new mesh)."""
    depsgraph = context.evaluated_depsgraph_get()
    temps = []
    try:
        for obj, side in ((active, 0), (other, 1)):
            temp = bpy.data.objects.new(f".bonk_patch_{side}", _world_mesh(obj, depsgraph, side))
            context.scene.collection.objects.link(temp)
            temps.append(temp)
        base, operand = temps
        operand.hide_set(True)
        boolean = base.modifiers.new("Union", 'BOOLEAN')
        boolean.operation = 'UNION'
        boolean.solver = 'EXACT'
        boolean.object = operand
        boolean.use_hole_tolerant = True  # props are rarely watertight
        context.view_layer.update()
        evaluated = base.evaluated_get(context.evaluated_depsgraph_get())
        return bpy.data.meshes.new_from_object(evaluated)
    finally:
        for temp in temps:
            mesh = temp.data
            bpy.data.objects.remove(temp)
            bpy.data.meshes.remove(mesh)


def _contact_material(seam, side):
    """Material index of the active side that borders the intersection the most."""
    lengths = Counter()
    for e in seam:
        for f in e.link_faces:
            if f[side] == 0:
                lengths[f.material_index] += e.calc_length()
    return lengths.most_common(1)[0][0] if lengths else None
