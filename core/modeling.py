"""Day-to-day modeling helpers (bevels, cylinders, cleanup)."""

import bpy

from .utils import add_modifier_op, set_mode

SMOOTH_BY_ANGLE = "Smooth by Angle"


def add_main_bevel(obj, width=0.015):
    """Add the ``MainBevel`` modifier and keep Smooth by Angle just before it."""
    if SMOOTH_BY_ANGLE not in obj.modifiers:
        bpy.ops.object.shade_auto_smooth()

    bevel = add_modifier_op(obj, 'BEVEL', use_selected_objects=True)
    bevel.name = "MainBevel"
    bevel.width = width
    bevel.harden_normals = True

    smooth = [m for m in obj.modifiers if SMOOTH_BY_ANGLE in m.name]
    if not smooth:
        return
    smooth = smooth[-1]
    smooth.use_pin_to_last = False
    bpy.ops.object.modifier_move_to_index(modifier=smooth.name,
                                          index=obj.modifiers.find(bevel.name))


def add_weight_bevel(obj, segments=3):
    bevel = add_modifier_op(obj, 'BEVEL', use_selected_objects=True)
    bevel.name = "WeightBevel"
    bevel.limit_method = 'WEIGHT'
    bevel.segments = segments


def reduce_cylinder():
    """Dissolve every other loop of the selected edge ring (edit mode)."""
    bpy.ops.mesh.select_nth()
    bpy.ops.mesh.loop_multi_select(ring=False)
    bpy.ops.mesh.dissolve_edges()


def increase_cylinder():
    """Split the selected loops in two (edit mode)."""
    bpy.ops.mesh.loop_multi_select(ring=False)
    bpy.ops.mesh.bevel(offset_type='PERCENT', offset=0, offset_pct=25, affect='EDGES')


def remove_unused_material_slots(obj):
    """Remove material slots that no face of ``obj`` uses. Returns the number removed."""
    mode = obj.mode
    set_mode('OBJECT')

    used = {p.material_index for p in obj.data.polygons}
    unused = [i for i in range(len(obj.material_slots)) if i not in used]
    for index in reversed(unused):  # highest first so lower indices stay valid
        obj.active_material_index = index
        bpy.ops.object.material_slot_remove()

    set_mode(mode)
    return len(unused)


def clean_decal_uvs(objects):
    """Rename the first UV map to ``UVMap`` and drop the ``Decal UVs`` layer."""
    for obj in objects:
        if obj.type != 'MESH' or not obj.data.uv_layers:
            continue
        layers = obj.data.uv_layers
        layers[0].name = "UVMap"
        decal = layers.get("Decal UVs")
        if decal is not None:
            layers.remove(decal)


def toggle_boolean_cutters(view_layer):
    """Show/hide every wireframe-display object (boolean cutters) together."""
    cutters = [o for o in view_layer.objects if o.display_type == 'WIRE']
    if not cutters:
        return
    hide = not cutters[0].hide_get()
    for obj in cutters:
        obj.hide_set(hide)
        obj.hide_viewport = hide
