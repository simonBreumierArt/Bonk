"""Build a single merged, export-ready mesh from a collection."""

import math
from contextlib import ExitStack, contextmanager

import bpy
import numpy as np

from . import instances, slash, uv
from .utils import (
    DECAL_ATTRIBUTE, BonkError, add_modifier, export_objects, is_collection_instance, is_decal,
    iter_objects_deep,
    set_mesh_select_mode, set_mode,
)

EXPORT_COLLECTION = "Export"
ID_SUFFIX = "_id"
KEEP_UV_ATTRIBUTE = "bonk_keep_uv"  # face tag: comes from an object with an ID material
TEXEL_DENSITY = "10.24"  # px/cm, at 2K


def reduce_bevels(obj, factor):
    """Divide the segment count of every non-main bevel modifier by ``factor``."""
    for mod in obj.modifiers:
        if mod.type == 'BEVEL' and "MainBevel" not in mod.name:
            mod.segments = math.ceil(mod.segments / factor)


def _clean_uv_layers(mesh):
    """Keep only the first UV layer, named ``UVMap``."""
    layers = mesh.uv_layers
    if not layers:
        return
    layers[0].name = "UVMap"
    for layer in reversed(layers[1:]):
        layers.remove(layer)


@contextmanager
def _bevels_reduced(objects, factor):
    """Temporarily reduce non-main bevels on ``objects`` (restored on exit)."""
    saved = []
    if factor > 1:
        for obj in objects:
            if obj.library is not None:
                continue
            for mod in obj.modifiers:
                if mod.type == 'BEVEL' and "MainBevel" not in mod.name:
                    saved.append((mod, mod.segments))
                    mod.segments = math.ceil(mod.segments / factor)
    try:
        yield
    finally:
        for mod, segments in saved:
            mod.segments = segments


@contextmanager
def realized_instances(collection, bevel_reduction=1):
    """Temporarily bake the collection instances in ``collection`` into real meshes.

    See :mod:`.instances` for why this does not use "Make Instances Real". The baked
    objects are linked to ``collection`` while the context is active, then deleted.
    """
    instancers = {o for o in collection.all_objects if is_collection_instance(o)}
    if not instancers:
        yield []
        return

    for empty in instancers:
        empty.select_set(False)  # keep the empties themselves out of the merge

    # Restored before the regular objects are merged, which reduce their own copies.
    with _bevels_reduced(list(iter_objects_deep(collection)), bevel_reduction):
        baked = [obj for _empty, obj in instances.bake_instances(instancers, "_realized")]
    for obj in baked:
        collection.objects.link(obj)

    try:
        yield baked
    finally:
        instances.remove_baked(baked)


def _merge_collection(collection, bevel_reduction):
    """Duplicate every mesh/curve of ``collection`` and join the copies into one mesh.

    Decals parented to its objects from another collection are merged too.
    """
    view_layer = bpy.context.view_layer
    for obj in export_objects(collection):
        if obj.type in {'MESH', 'CURVE'}:
            obj.select_set(True)
        if obj.type == 'MESH' and not is_decal(obj):
            # Joined into the active object: a body mesh, never a decal, so the LOD
            # is not a DECALmachine decal and is built in the same space as without it.
            view_layer.objects.active = obj

    before = set(bpy.data.objects)
    bpy.ops.object.duplicate()
    decal_copies = {o for o in bpy.data.objects if o not in before and is_decal(o)}
    if bevel_reduction > 1:
        for obj in bpy.context.selected_objects:
            reduce_bevels(obj, bevel_reduction)
    bpy.ops.object.parent_clear(type='CLEAR_KEEP_TRANSFORM')
    bpy.ops.object.convert(target='MESH')
    bpy.ops.object.make_single_user(object=True, obdata=True, material=False,
                                    animation=False, obdata_animation=False)
    for obj in bpy.context.selected_objects:
        _clamp_material_indices(obj)
        _clean_uv_layers(obj.data)  # on the copies: the source decals keep their atlas UV layers
        _tag_keep_uv(obj)
        if obj in decal_copies:
            _tag_faces(obj, DECAL_ATTRIBUTE)
    bpy.ops.object.join()
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)

    merged = bpy.context.active_object
    merged.name = collection.name
    return merged


def _clamp_material_indices(obj):
    """Point faces whose material index has no slot at the last slot, as the viewport shows them.

    Such faces are left behind when a slot is removed without reassigning them. The join
    maps them to whatever slot of the merged mesh has that index: a random material.
    """
    if obj.type != 'MESH' or not obj.material_slots:
        return
    last = len(obj.material_slots) - 1
    polygons = obj.data.polygons
    indices = [0] * len(polygons)
    polygons.foreach_get("material_index", indices)
    if max(indices, default=0) > last:
        polygons.foreach_set("material_index", [min(i, last) for i in indices])


def _tag_keep_uv(obj):
    """Tag the faces of ``obj`` that have an ID material (before the join loses that).

    ID materials carry hand-made UVs (trim sheets, atlases) that decimation would
    drag around: ``distance_lod`` copies the tagged faces as they are and decimates
    the rest of the mesh around them.
    """
    if obj.type != 'MESH':
        return
    id_slots = [ID_SUFFIX in slot.name for slot in obj.material_slots]
    if not any(id_slots):
        return
    mesh = obj.data
    indices = [0] * len(mesh.polygons)
    mesh.polygons.foreach_get("material_index", indices)
    last = len(id_slots) - 1
    attribute = mesh.attributes.get(KEEP_UV_ATTRIBUTE) or mesh.attributes.new(
        KEEP_UV_ATTRIBUTE, 'INT8', 'FACE')
    attribute.data.foreach_set("value", [int(id_slots[min(i, last)]) for i in indices])


def _tag_faces(obj, name):
    """Set the face attribute ``name`` to 1 on every face of mesh ``obj``."""
    mesh = obj.data
    attribute = mesh.attributes.get(name) or mesh.attributes.new(name, 'INT', 'FACE')
    attribute.data.foreach_set("value", [1] * len(mesh.polygons))


def clear_keep_uv(obj):
    """Remove the build face tags (ID material, decal) from a finished LOD."""
    for name in (KEEP_UV_ATTRIBUTE, DECAL_ATTRIBUTE):
        attribute = obj.data.attributes.get(name)
        if attribute is not None:
            obj.data.attributes.remove(attribute)


def _resolve_id_materials(obj):
    """Swap every ``<name>_id`` material for ``<name>`` (created from a copy if missing).

    Returns the indices of the slots that were *not* ID materials.
    """
    regular_slots = []
    for index, slot in enumerate(obj.material_slots):
        if ID_SUFFIX not in slot.name:
            regular_slots.append(index)
            continue
        base_name = slot.name[:-len(ID_SUFFIX)]
        base = bpy.data.materials.get(base_name)
        if base is None:
            base = slot.material.copy()
            base.name = base_name
        slot.material = base
    return regular_slots


def _select_faces_of_slots(obj, slot_indices):
    set_mode('EDIT')
    set_mesh_select_mode('FACE')
    bpy.ops.mesh.select_all(action='DESELECT')
    for index in slot_indices:
        obj.active_material_index = index
        bpy.ops.object.material_slot_select()
    set_mode('OBJECT')


def _cube_unwrap_selection():
    """Cube project the selected faces and set texel density (Texel Density Checker add-on)."""
    td = getattr(bpy.context.scene, "td", None)
    if td is None:
        raise BonkError("Auto UV needs the 'Texel Density Checker' add-on")
    td['texture_size'] = 2  # 2048 (third item in both the 2023 add-on and the 2025 extension)
    set_mode('EDIT')
    bpy.ops.uv.cube_project(cube_size=2)
    # Set the value directly: the preset operator was renamed (object.preset_set ->
    # object.texel_density_preset_set) in the extension version, texel_density_set wasn't.
    td.density_set = TEXEL_DENSITY
    bpy.ops.object.texel_density_set()
    set_mode('OBJECT')


def _scale_uvs(obj, slot_indices, factor):
    """Scale the active UV map of the faces using ``slot_indices`` by ``factor``, around (0, 0)."""
    mesh = obj.data
    uv_layer = mesh.uv_layers.active
    if factor == 1.0 or uv_layer is None or not slot_indices:
        return
    material = np.empty(len(mesh.polygons), dtype=np.int64)
    mesh.polygons.foreach_get("material_index", material)
    faces = np.isin(material, list(slot_indices))
    if not faces.any():
        return
    starts = np.empty(len(mesh.polygons), dtype=np.int64)
    totals = np.empty(len(mesh.polygons), dtype=np.int64)
    mesh.polygons.foreach_get("loop_start", starts)
    mesh.polygons.foreach_get("loop_total", totals)
    order = np.argsort(starts)  # each polygon's loops are contiguous, from loop_start
    loops = np.repeat(faces[order], totals[order])
    uvs = np.empty(len(mesh.loops) * 2, dtype=np.float32)
    uv_layer.data.foreach_get("uv", uvs)
    uvs = uvs.reshape(-1, 2)
    uvs[loops] *= factor
    uv_layer.data.foreach_set("uv", uvs.ravel())
    mesh.update()


def _move_to_export_collection(obj):
    export_col = bpy.data.collections.get(EXPORT_COLLECTION)
    if export_col is None:
        export_col = bpy.data.collections.new(EXPORT_COLLECTION)
        bpy.context.scene.collection.children.link(export_col)
    if export_col not in obj.users_collection:
        export_col.objects.link(obj)
    for col in list(obj.users_collection):
        if col != export_col:
            col.objects.unlink(obj)


def build_export_mesh(collection, triangulate, bevel_reduction=1, auto_uv=True, uv_scale=1.0, pivot_at_cursor=True,
                      delete_inner=False):
    """Merge ``collection`` into one mesh named after it, moved to the Export collection.

    With ``delete_inner``, the faces boolean slashes leave in contact are removed and
    the two sides welded (see ``slash``). No other face is touched: interiors meant to
    be seen (alpha textures) are kept.

    The result is left as the active, selected object and returned.
    """
    if not bpy.data.filepath:
        raise BonkError("Save the .blend file first")

    with ExitStack() as stack:
        if delete_inner:
            stack.enter_context(slash.slash_faces_tagged(collection))
        with realized_instances(collection, bevel_reduction):
            obj = _merge_collection(collection, bevel_reduction)

    if delete_inner:
        slash.delete_contact_faces(obj)

    # Only faces with regular (non-ID) materials get re-unwrapped.
    regular_slots = _resolve_id_materials(obj)
    _select_faces_of_slots(obj, regular_slots)

    if auto_uv:
        _cube_unwrap_selection()
        _scale_uvs(obj, regular_slots, uv_scale)
    else:
        uv.clamp_uv()

    if triangulate:
        add_modifier(obj, 'TRIANGULATE', keep_custom_normals=True)

    _move_to_export_collection(obj)

    if pivot_at_cursor:
        bpy.ops.object.origin_set(type='ORIGIN_CURSOR', center='MEDIAN')
        obj.location = (0.0, 0.0, 0.0)

    return obj
