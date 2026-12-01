"""Give every mesh of each chosen collection a flat vertex color, one color per collection."""

import colorsys

import bpy

ATTR_NAME = "Collection_Color"
GOLDEN_RATIO = 0.618033988749895


def outliner_selected_collections():
    """Collections currently selected in any Outliner (in selection order, no duplicates)."""
    found = []
    wm = bpy.context.window_manager
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type != 'OUTLINER':
                continue
            region = next((r for r in area.regions if r.type == 'WINDOW'), None)
            if region is None:
                continue
            with bpy.context.temp_override(window=window, screen=window.screen, area=area, region=region):
                for item in getattr(bpy.context, "selected_ids", ()):
                    if isinstance(item, bpy.types.Collection) and item not in found:
                        found.append(item)
    return found


def _collection_depths(root, depth=0, depths=None):
    depths = {} if depths is None else depths
    depths[root] = depth
    for child in root.children:
        _collection_depths(child, depth + 1, depths)
    return depths


def distinct_colors(count):
    """Well separated RGBA colors (golden-ratio hue walk, alternating sat/value)."""
    colors, hue = [], 0.0
    for i in range(count):
        sat = 0.85 if i % 2 == 0 else 0.65
        val = 0.95 if i % 3 != 2 else 0.75
        colors.append((*colorsys.hsv_to_rgb(hue, sat, val), 1.0))
        hue = (hue + GOLDEN_RATIO) % 1.0
    return colors


def _apply_color(mesh, rgba):
    attrs = mesh.color_attributes
    if ATTR_NAME in attrs:
        attrs.remove(attrs[ATTR_NAME])
    attr = attrs.new(name=ATTR_NAME, type='BYTE_COLOR', domain='CORNER')
    attr.data.foreach_set("color", rgba * len(attr.data))
    attrs.active_color_index = attrs.find(ATTR_NAME)
    mesh.attributes.active = attr
    mesh.update()


def show_attribute_colors():
    """Switch every 3D view to Solid shading colored by attribute."""
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                shading = area.spaces.active.shading
                shading.type = 'SOLID'
                shading.color_type = 'VERTEX'


def color_collections(collections, scene):
    """Color the meshes of ``collections``; nested collections win over their parents.

    Returns ``(collection_count, mesh_count)``.
    """
    depths = _collection_depths(scene.collection)
    ordered = sorted(collections, key=lambda c: depths.get(c, 0))

    mesh_colors = {}
    for col, rgba in zip(ordered, distinct_colors(len(ordered))):
        for obj in col.all_objects:
            if obj.type == 'MESH' and obj.data.library is None:
                mesh_colors[obj.data] = rgba  # deeper collections are processed last

    for mesh, rgba in mesh_colors.items():
        _apply_color(mesh, rgba)
    show_attribute_colors()
    return len(ordered), len(mesh_colors)
