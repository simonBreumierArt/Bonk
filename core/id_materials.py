"""Temporary random-color materials for ID map baking, with exact restore."""

import colorsys
import random

import bpy

BACKUP_KEY = "backup_tree_name"
BACKUP_PREFIX = "_FULL_BACKUP_"
_SKIPPED_PROPS = {'rna_type', 'name', 'location'}


def _collection_materials(collection):
    return {
        slot.material
        for obj in collection.all_objects if obj.type == 'MESH'
        for slot in obj.material_slots if slot.material
    }


def _copy_node_tree(src_tree, dst_tree):
    """Recreate every node (with properties and input values) and link of ``src_tree``."""
    node_map = {}
    for node in src_tree.nodes:
        copy = dst_tree.nodes.new(type=node.bl_idname)
        node_map[node] = copy

        for prop in node.bl_rna.properties:
            if not prop.is_readonly and prop.identifier not in _SKIPPED_PROPS:
                try:
                    setattr(copy, prop.identifier, getattr(node, prop.identifier))
                except (AttributeError, TypeError, ValueError):
                    pass

        copy.name = node.name
        copy.location = node.location

        for i, inp in enumerate(node.inputs):
            if hasattr(inp, 'default_value'):
                try:
                    copy.inputs[i].default_value = inp.default_value
                except (AttributeError, TypeError, ValueError, IndexError):
                    pass

    for link in src_tree.links:
        from_node = node_map.get(link.from_node)
        to_node = node_map.get(link.to_node)
        if from_node and to_node:
            try:
                dst_tree.links.new(from_node.outputs[link.from_socket.name],
                                   to_node.inputs[link.to_socket.name])
            except KeyError:
                pass


def apply_id_colors(collection):
    """Back up each material's node tree, then replace it with a random-hue Diffuse BSDF.

    Returns the number of materials changed.
    """
    materials = list(_collection_materials(collection))
    count = len(materials)
    if not count:
        return 0

    hues = list(range(count))
    random.shuffle(hues)

    for hue_index, mat in zip(hues, materials):
        mat.use_nodes = True
        tree = mat.node_tree

        backup_name = BACKUP_PREFIX + mat.name
        if backup_name not in bpy.data.node_groups:
            backup = bpy.data.node_groups.new(name=backup_name, type='ShaderNodeTree')
            _copy_node_tree(tree, backup)
            mat[BACKUP_KEY] = backup_name

        tree.nodes.clear()
        output = tree.nodes.new(type='ShaderNodeOutputMaterial')
        output.location = (300, 0)
        diffuse = tree.nodes.new(type='ShaderNodeBsdfDiffuse')
        diffuse.location = (0, 0)
        r, g, b = colorsys.hsv_to_rgb(hue_index / count, 0.85, 0.90)
        diffuse.inputs['Color'].default_value = (r, g, b, 1.0)
        tree.links.new(diffuse.outputs['BSDF'], output.inputs['Surface'])

    return count


def revert_id_colors(collection):
    """Restore node trees saved by :func:`apply_id_colors`. Returns the number restored."""
    restored = 0
    for mat in _collection_materials(collection):
        backup = bpy.data.node_groups.get(mat.get(BACKUP_KEY, ""))
        if backup is None:
            continue
        mat.node_tree.nodes.clear()
        _copy_node_tree(backup, mat.node_tree)
        bpy.data.node_groups.remove(backup)
        del mat[BACKUP_KEY]
        restored += 1
    return restored
