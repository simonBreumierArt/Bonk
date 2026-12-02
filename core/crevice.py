"""Crevice / strip UV mapping onto the POM decal atlas."""

import bmesh
import bpy
from mathutils.bvhtree import BVHTree

from .utils import BonkError, add_modifier, make_active, set_mesh_select_mode, set_mode

# V coordinates of the crevice row on the POM decal atlas.
CREVICE_V_TOP = 0.996
CREVICE_V_BOTTOM = 0.979
CREVICE_MATERIAL = "POM_Decals_01"


STRIP_KEY = "bonk_strip"  # object property: how the strip grows, 'CENTER' or 'OUTER'
THICKNESS_KEY = "bonk_strip_thickness"  # object property: current thickness
ANCHOR_ATTR = "bonk_strip_anchor"  # vertex attribute: 1 on the fixed border of 'OUTER' strips


def make_crevice(width):
    """Inset all faces of the active mesh, keep only the inset ring and UV it as crevices.

    The result is a live strip: the outer border stays put when its thickness changes.
    """
    obj = bpy.context.active_object
    bpy.ops.object.editmode_toggle()
    border = {v.co.to_tuple(6) for v in bmesh.from_edit_mesh(obj.data).verts}
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.mesh.inset(thickness=width, depth=0)
    bpy.ops.mesh.delete(type='FACE')
    bpy.ops.mesh.select_all(action='INVERT')

    # Vertices that existed before the inset form the border that stays fixed.
    bm = bmesh.from_edit_mesh(obj.data)
    layer = bm.verts.layers.int.get(ANCHOR_ATTR) or bm.verts.layers.int.new(ANCHOR_ATTR)
    for v in bm.verts:
        v[layer] = 1 if v.co.to_tuple(6) in border else 0
    bmesh.update_edit_mesh(obj.data)

    strip = multi_auto_crevice_uv()
    mark_strip(strip, 'OUTER', width)
    return strip


def auto_uv_strip():
    """Crevice-UV the active mesh and make it a live strip (grows from its centre)."""
    strip = multi_auto_crevice_uv()
    if strip.get(STRIP_KEY) not in ('CENTER', 'OUTER'):
        mark_strip(strip, 'CENTER', measure_thickness(strip))
    return strip


# ---------------------------------------------------------------------------
# Live thickness
# ---------------------------------------------------------------------------

def mark_strip(obj, mode, thickness):
    obj[STRIP_KEY] = mode
    obj[THICKNESS_KEY] = float(thickness)


def is_strip(obj):
    return obj is not None and obj.type == 'MESH' and obj.get(STRIP_KEY) in ('CENTER', 'OUTER')


def _vertex_rows(mesh):
    """Which crevice UV row (top or bottom) each vertex is on: the two strip sides."""
    uv_layer = mesh.uv_layers.active
    if uv_layer is None:
        return {}
    middle = (CREVICE_V_TOP + CREVICE_V_BOTTOM) / 2.0
    return {loop.vertex_index: data.uv.y > middle for loop, data in zip(mesh.loops, uv_layer.data)}


def _cross_partners(mesh, mode):
    """For every vertex that moves, the vertices across the strip it is measured from."""
    partners = {}
    if mode == 'OUTER':
        attr = mesh.attributes.get(ANCHOR_ATTR)
        if attr is None:
            return partners
        fixed = [d.value for d in attr.data]
        for e in mesh.edges:
            a, b = e.vertices
            if fixed[a] != fixed[b]:
                inner, outer = (a, b) if fixed[b] else (b, a)
                partners.setdefault(inner, []).append(outer)
    else:
        rows = _vertex_rows(mesh)
        for e in mesh.edges:
            a, b = e.vertices
            if a in rows and b in rows and rows[a] != rows[b]:
                partners.setdefault(a, []).append(b)
                partners.setdefault(b, []).append(a)
    return partners


def measure_thickness(obj):
    """Average length of the edges crossing the strip."""
    mesh = obj.data
    lengths = [(mesh.vertices[i].co - mesh.vertices[j].co).length
               for i, js in _cross_partners(mesh, 'CENTER').items() for j in js]
    return sum(lengths) / len(lengths) if lengths else 0.0


def set_strip_thickness(obj, thickness):
    """Resize a live strip by moving its vertices along the edges that cross it.

    'CENTER' strips grow on both sides of their centre line, 'OUTER' strips only on
    the inner side. Returns False when ``obj`` cannot be resized (not a strip, in Edit
    Mode, linked data, or no thickness recorded).
    """
    old = obj.get(THICKNESS_KEY) or 0.0
    if not is_strip(obj) or old <= 0.0 or thickness <= 0.0 or obj.mode == 'EDIT':
        return False
    if obj.library is not None or obj.data.library is not None:
        return False
    ratio = thickness / old
    if abs(ratio - 1.0) < 1e-9:
        return True

    mesh = obj.data
    mode = obj[STRIP_KEY]
    co = [v.co.copy() for v in mesh.vertices]
    for i, js in _cross_partners(mesh, mode).items():
        c = co[i]
        if mode == 'OUTER':
            anchor = sum((co[j] for j in js), c * 0.0) / len(js)
            mesh.vertices[i].co = anchor + (c - anchor) * ratio
        else:
            # Each partner gives the same rule around the middle of their edge.
            mesh.vertices[i].co = sum(((c + co[j]) * 0.5 + (c - co[j]) * (0.5 * ratio) for j in js),
                                      c * 0.0) / len(js)
    mesh.update()
    obj[THICKNESS_KEY] = float(thickness)
    return True


def resize_selected_strips(context, thickness):
    """Apply ``thickness`` to every selected live strip. Returns how many changed."""
    return sum(set_strip_thickness(o, thickness) for o in context.selected_objects if is_strip(o))


def _add_world_geometry(bm, obj, depsgraph, side_layer, side):
    """Append the evaluated mesh of ``obj`` (world space) to ``bm``, tagging its faces."""
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        matrix = obj.matrix_world
        verts = [bm.verts.new(matrix @ v.co) for v in mesh.vertices]
        for poly in mesh.polygons:
            try:
                face = bm.faces.new([verts[i] for i in poly.vertices])
            except ValueError:
                continue  # duplicate face
            face[side_layer] = side
            face.select = side == 1
    finally:
        evaluated.to_mesh_clear()


def _snap_cut_slivers(bm, orig_layer, min_length):
    """Merge knife vertices into an original vertex closer than ``min_length``.

    The bevel slides along the edges leaving the cut; one shorter than the bevel
    offset makes it overshoot the next vertex and leave the surface. The merged
    vertex is an original one, so it is exactly on the surface, and the true
    intersection stays inside the strip (it moves by less than half the width).
    """
    targetmap = {}
    for e in bm.edges:
        a, b = e.verts
        if bool(a[orig_layer]) == bool(b[orig_layer]) or e.calc_length() >= min_length:
            continue
        cut, keep = (a, b) if b[orig_layer] else (b, a)
        if cut not in targetmap and keep not in targetmap:
            targetmap[cut] = keep
    if targetmap:
        bmesh.ops.weld_verts(bm, targetmap=targetmap)
        for keep in set(targetmap.values()):
            keep[orig_layer] = 0  # now part of the cut line


def _tag_cut_edges(bm, side_layer, orig_layer):
    """Tag (edge layer ``bonk_cut``) the active-side edges lying along the intersection.

    Both ends must be knife vertices (bridge edges the knife adds to link an inner
    loop to a face border have an original end) and the edge must lie on the other
    object's surface. The second test rejects pieces of the active mesh's own edges
    that run *inside* the other object between two crossing points: both their ends
    are knife vertices too, and bevelling them would fill the cut region. The tag is
    kept on the edges themselves so it survives the sliver snapping that follows.
    """
    other_faces = [f for f in bm.faces if f[side_layer] == 1]
    bm.verts.index_update()
    surface = BVHTree.FromPolygons([v.co for v in bm.verts],
                                   [[v.index for v in f.verts] for f in other_faces])
    size = max((max(c) - min(c) for c in zip(*(v.co for f in other_faces for v in f.verts))), default=1.0)
    tolerance = max(size, 1e-6) * 1e-4

    layer = bm.edges.layers.int.new("bonk_cut")
    for e in bm.edges:
        if any(v[orig_layer] for v in e.verts):
            continue
        if not any(f[side_layer] == 0 for f in e.link_faces):
            continue
        middle = (e.verts[0].co + e.verts[1].co) * 0.5
        hit = surface.find_nearest(middle)
        if hit[0] is not None and hit[3] <= tolerance:
            e[layer] = 1
    return layer


def strip_intersection(active, other, width):
    """Crevice strip along the line where ``other`` intersects ``active``.

    The strip is ``width`` wide, centered on the intersection, and lies on the
    surface of ``active`` (it follows its faces, also across edges). It is UVed like
    Make Crevice. Returns the new strip object, left active and selected.
    """
    depsgraph = bpy.context.evaluated_depsgraph_get()
    bm = bmesh.new()
    side_layer = bm.faces.layers.int.new("bonk_side")
    _add_world_geometry(bm, active, depsgraph, side_layer, 0)
    _add_world_geometry(bm, other, depsgraph, side_layer, 1)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-6)
    # Vertices created by the knife keep the default 0: that is how cut edges are found.
    orig_layer = bm.verts.layers.int.new("bonk_orig")
    for v in bm.verts:
        v[orig_layer] = 1

    mesh = bpy.data.meshes.new(active.name + "_Strip")
    bm.to_mesh(mesh)
    bm.free()
    strip = bpy.data.objects.new(mesh.name, mesh)
    for col in active.users_collection:
        col.objects.link(strip)

    try:
        make_active(strip, deselect_others=True)
        set_mode('EDIT')
        set_mesh_select_mode('FACE')
        # Selection = the other object's faces, so the knife cuts both sides.
        bpy.ops.mesh.intersect(mode='SELECT_UNSELECT', separate_mode='CUT')

        bm = bmesh.from_edit_mesh(mesh)
        side_layer = bm.faces.layers.int["bonk_side"]
        orig_layer = bm.verts.layers.int["bonk_orig"]
        cut_layer = _tag_cut_edges(bm, side_layer, orig_layer)
        bmesh.ops.delete(bm, geom=[f for f in bm.faces if f[side_layer] == 1], context='FACES')
        _snap_cut_slivers(bm, orig_layer, width / 2.0)
        cut_edges = [e for e in bm.edges if e.link_faces and e[cut_layer]]
        if not cut_edges:
            raise BonkError(f"'{other.name}' does not intersect '{active.name}'")
        # A bevel lays its faces on the neighbouring faces: the strip follows the
        # active surface. No overlap clamp: Blender clamps the whole bevel at once, so
        # a single short edge would make the entire strip thin (slivers are removed
        # above instead).
        cut_verts = list({v for e in cut_edges for v in e.verts})
        result = bmesh.ops.bevel(bm, geom=cut_verts + cut_edges, offset=width / 2.0,
                                 offset_type='OFFSET', segments=1, profile=0.5, affect='EDGES',
                                 clamp_overlap=False, loop_slide=True)
        # Keep exactly the faces the bevel made. (Selecting them instead would also
        # keep any region enclosed by the cut: in edge mode a face whose edges are all
        # selected counts as selected.)
        strip_faces = result["faces"]
        for f in bm.faces:
            f.select = False
        for f in strip_faces:
            f.select = True
        bmesh.ops.delete(bm, geom=[f for f in bm.faces if not f.select], context='FACES')
        bmesh.update_edit_mesh(mesh)
        set_mode('OBJECT')
    except BaseException:
        set_mode('OBJECT')
        bpy.data.objects.remove(strip)
        bpy.data.meshes.remove(mesh)
        raise

    for name in ("bonk_side", "bonk_orig", "bonk_cut"):
        if name in mesh.attributes:
            mesh.attributes.remove(mesh.attributes[name])
    strip = multi_auto_crevice_uv(use_id=True)
    strip.name = active.name + "_Strip"
    mark_strip(strip, 'CENTER', width)
    return strip


def multi_auto_crevice_uv(use_id=True, lift=0.01):
    """Split the active mesh into loose parts, crevice-UV each one, then join them back.

    ``lift`` is the Displace strength raising the strips off the surface (they move by
    half of it). Returns the joined object (also left active and selected).
    """
    set_mode('EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.mesh.separate(type='LOOSE')
    set_mode('OBJECT')

    parts = list(bpy.context.selected_objects)
    for part in parts:
        make_active(part, deselect_others=True)
        auto_crevice_uv(part, use_id)
        add_modifier(part, 'DISPLACE', strength=lift)
        bpy.ops.object.shade_auto_smooth()

    bpy.ops.object.select_all(action='DESELECT')
    for part in parts:
        part.select_set(True)
    bpy.ops.object.convert(target='MESH')
    bpy.context.view_layer.objects.active = bpy.context.selected_objects[0]
    bpy.ops.object.join()
    return bpy.context.active_object


def auto_crevice_uv(obj, use_id=True):
    """Lay a single strip out along the crevice row of the decal atlas."""
    if not obj.data.polygons:
        return

    set_mode('EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.context.scene.tool_settings.use_uv_select_sync = False
    bpy.ops.uv.cube_project(cube_size=1)
    bpy.ops.uv.select_all(action='SELECT')
    bpy.ops.uv.uv_squares_by_shape()  # provided by the UV Squares add-on
    set_mode('OBJECT')

    _remap_strip_uvs(obj)
    _assign_crevice_material(obj, CREVICE_MATERIAL + ("_id" if use_id else ""))


def _remap_strip_uvs(obj):
    uv_data = obj.data.uv_layers.active.data
    loop_indices = [i for face in obj.data.polygons for i in face.loop_indices]
    uvs = [uv_data[i].uv for i in loop_indices]

    xs = sorted({uv[0] for uv in uvs})
    ys = sorted({uv[1] for uv in uvs})

    # ``axis`` is the UV axis running along the strip: the one with the most cuts.
    if len(xs) != len(ys):
        axis = 1 if len(ys) > len(xs) else 0
    elif len(xs) == 2:
        # Single quad (4 vertices): no cuts to count, the strip runs along its
        # longest side.
        axis = 0 if xs[-1] - xs[0] >= ys[-1] - ys[0] else 1
    else:
        return  # Not a strip: leave the cube projection untouched.
    rows = ys if axis == 0 else xs

    top_rows = set(rows[0:-1:2])
    max_u, min_u = 0.0, 1e6
    for uv in uvs:
        u = uv[axis]
        new_v = CREVICE_V_TOP if uv[1 - axis] in top_rows else CREVICE_V_BOTTOM
        uv[:] = (u, new_v)
        max_u = max(max_u, u)
        min_u = min(min_u, u)

    div = max(1.0, abs(max_u - min_u))
    if div != 1.0:
        for uv in uvs:
            uv[0] /= div


def _assign_crevice_material(obj, mat_name):
    material = bpy.data.materials.get(mat_name) or bpy.data.materials.new(mat_name)
    if not obj.material_slots:
        bpy.ops.object.material_slot_add()
    obj.material_slots[0].material = material
    set_mode('EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    obj.active_material_index = 0
    bpy.ops.object.material_slot_assign()
    set_mode('OBJECT')
