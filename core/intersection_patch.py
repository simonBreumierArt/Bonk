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

from collections import Counter

import bmesh
import bpy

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
        # The sources' UVs and vertex groups mean nothing on the patch
        for layer in list(bm.loops.layers.uv.values()):
            bm.loops.layers.uv.remove(layer)
        if bm.verts.layers.deform.active is not None:
            bm.verts.layers.deform.remove(bm.verts.layers.deform.active)

        side = bm.faces.layers.int.get(SIDE_ATTRIBUTE)
        seam = [e for e in bm.edges
                if len(e.link_faces) == 2 and side is not None
                and e.link_faces[0][side] != e.link_faces[1][side]]
        if not seam:
            raise BonkError(f"'{other.name}' does not intersect '{active.name}'")
        material_index = _contact_material(seam, side)

        seam_verts = list({v for e in seam for v in e.verts})
        # No overlap clamp: Blender clamps the whole bevel at once, so one short edge
        # would make the entire patch thin.
        result = bmesh.ops.bevel(bm, geom=seam_verts + seam, offset=size, offset_type='OFFSET',
                                 segments=segments, profile=0.5, affect='EDGES',
                                 clamp_overlap=False, loop_slide=True)
        keep = set(result["faces"])
        _tag_borders(bm, keep, side)
        bmesh.ops.delete(bm, geom=[f for f in bm.faces if f not in keep], context='FACES')
        for f in bm.faces:
            f.smooth = True
            f.material_index = 0
        bm.faces.layers.int.remove(side)
        _cube_uv(bm)
    except BaseException:
        bm.free()
        raise
    return bm, material_index


def _tag_borders(bm, patch_faces, side):
    """Put each border vertex of the patch in the vertex group of the surface it lies on."""
    deform = bm.verts.layers.deform.verify()
    for v in {v for f in patch_faces for v in f.verts}:
        sides = Counter(f[side] for f in v.link_faces if f not in patch_faces)
        if sides:
            v[deform][sides.most_common(1)[0][0]] = 1.0  # group index == side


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
