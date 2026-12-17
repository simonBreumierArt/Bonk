"""Small helpers shared by the backend modules."""

import os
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


DECAL_ATTRIBUTE = "bonk_decal"  # face tag on merged meshes: comes from a DECALmachine decal


def is_decal(obj):
    return hasattr(obj, "DM") and obj.type == 'MESH' and obj.DM.isdecal


def child_decals(collection):
    """Visible DECALmachine decals parented (at any depth) to ``collection`` but not in it.

    DECALmachine parents a decal to the object it is placed on and usually keeps it in a
    collection of its own: it still belongs to that object's export. Only decals are
    taken, so other children (boolean cutters...) stay out.
    """
    if not hasattr(bpy.types.Object, "DM"):  # DECALmachine not enabled
        return []
    members = set(collection.all_objects)
    found = {}
    for obj in members:
        for child in obj.children_recursive:
            if child not in members and is_decal(child) and child.visible_get():
                found[child.name] = child
    return list(found.values())


def export_objects(collection):
    """The objects a LOD of ``collection`` is built from: its own, plus its child decals."""
    return list(collection.all_objects) + child_decals(collection)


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


SMOOTH_BY_ANGLE = "Smooth by Angle"
# Where Blender ships the node group: one file per asset up to 4.x, one essentials file from 5.0.
_ESSENTIALS_FILES = ("geometry_nodes/smooth_by_angle.blend", "nodes/geometry_nodes_essentials.blend")


def _smooth_by_angle_group():
    """The "Smooth by Angle" node group: the file's own, else appended from Blender's essentials."""
    group = bpy.data.node_groups.get(SMOOTH_BY_ANGLE)
    if group is not None and group.bl_idname == 'GeometryNodeTree':
        return group
    assets = bpy.utils.system_resource('DATAFILES', path="assets")
    for relative in _ESSENTIALS_FILES:
        path = os.path.join(assets, *relative.split("/"))
        if not os.path.isfile(path):
            continue
        with bpy.data.libraries.load(path, link=False) as (src, dst):
            if SMOOTH_BY_ANGLE not in src.node_groups:
                continue
            before = set(bpy.data.node_groups)
            dst.node_groups = [SMOOTH_BY_ANGLE]
        new = [g for g in bpy.data.node_groups if g not in before]
        if new:
            return new[0]
    return None


def add_smooth_by_angle(obj):
    """Add a Smooth by Angle modifier (default 30 degrees) to ``obj``.

    Through the data API: the asset operator silently did nothing when called from
    inside another operator (Make LODs), leaving LOD1 smooth over its hard corners.
    """
    group = _smooth_by_angle_group()
    if group is None:
        raise BonkError("Blender's 'Smooth by Angle' node group could not be found")
    mod = obj.modifiers.new(name=SMOOTH_BY_ANGLE, type='NODES')
    mod.node_group = group
    return mod


def finalize_lod_shading(obj):
    """Smooth by Angle + Triangulate, then drop custom normals (common LOD tail)."""
    add_smooth_by_angle(obj)
    add_modifier(obj, 'TRIANGULATE', keep_custom_normals=True)
    bpy.ops.mesh.customdata_custom_splitnormals_clear()
