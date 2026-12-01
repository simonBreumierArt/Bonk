"""Small helpers shared by the backend modules."""

from contextlib import contextmanager

import bpy


class BonkError(RuntimeError):
    """Expected, user-facing failure. Operators report it instead of raising."""


MAIN_BEVEL_PREFIX = "MainBevel"


def set_mode(mode):
    """Switch the active object to ``mode`` if it is not already in it."""
    obj = bpy.context.active_object
    if obj is not None and obj.mode != mode:
        bpy.ops.object.mode_set(mode=mode)


def set_mesh_select_mode(select_type):
    bpy.ops.mesh.select_mode(use_extend=False, use_expand=False, type=select_type)


def make_active(obj, deselect_others=False):
    if deselect_others:
        bpy.ops.object.select_all(action='DESELECT')
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj


def deselect_all_mesh_elements():
    """Deselect every vertex/edge/face of the active mesh, ending in object mode."""
    set_mode('EDIT')
    bpy.ops.mesh.select_all(action='DESELECT')
    set_mode('OBJECT')


def is_collection_instance(obj):
    return obj.instance_type == 'COLLECTION' and obj.instance_collection is not None


def iter_objects_deep(collection):
    """Objects of ``collection`` plus, recursively, those of collections it instances."""
    seen_cols, seen_objs = set(), set()
    stack = [collection]
    while stack:
        col = stack.pop()
        if col in seen_cols:
            continue
        seen_cols.add(col)
        for obj in col.all_objects:
            if obj not in seen_objs:
                seen_objs.add(obj)
                yield obj
            if is_collection_instance(obj):
                stack.append(obj.instance_collection)


def set_main_bevels_visible(collection, visible):
    """Toggle every ``MainBevel*`` modifier in ``collection`` and the collections it instances."""
    for obj in iter_objects_deep(collection):
        if obj.library is not None:
            continue  # linked data is read-only
        for mod in obj.modifiers:
            if mod.name.startswith(MAIN_BEVEL_PREFIX):
                mod.show_viewport = visible


@contextmanager
def main_bevels_hidden(collection):
    set_main_bevels_visible(collection, False)
    try:
        yield
    finally:
        set_main_bevels_visible(collection, True)


@contextmanager
def collection_suffix(collection, suffix):
    """Temporarily rename ``collection`` (the export mesh is named after it)."""
    original = collection.name
    collection.name = original + suffix
    try:
        yield
    finally:
        collection.name = original


def add_modifier(obj, mod_type, **settings):
    """Add a modifier through the data API and apply ``settings`` to it."""
    mod = obj.modifiers.new(name=mod_type.title(), type=mod_type)
    for key, value in settings.items():
        setattr(mod, key, value)
    return mod


def add_modifier_op(obj, mod_type, **op_kwargs):
    """Add a modifier with the operator (respects selection flags) and return the new one."""
    before = {mod.name for mod in obj.modifiers}
    bpy.ops.object.modifier_add(type=mod_type, **op_kwargs)
    return next(mod for mod in obj.modifiers if mod.name not in before)


def add_smooth_by_angle():
    bpy.ops.object.modifier_add_node_group(
        asset_library_type='ESSENTIALS',
        asset_library_identifier="",
        relative_asset_identifier="geometry_nodes\\smooth_by_angle.blend\\NodeTree\\Smooth by Angle",
    )


def finalize_lod_shading(obj):
    """Smooth by Angle + Triangulate, then drop custom normals (common LOD tail)."""
    add_smooth_by_angle()
    add_modifier(obj, 'TRIANGULATE', keep_custom_normals=True)
    bpy.ops.mesh.customdata_custom_splitnormals_clear()
