"""Scene-level settings shown in the Bonk panel (``context.scene.bonk``)."""

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty

ROTATION_MODES = [
    ('AUTO', "Auto (Symmetry + OBB)", "Symmetry planes first, then bounding box and topology"),
    ('OBB_PURE', "OBB (Min Volume)", "Strict minimal-volume oriented bounding box"),
    ('TOPOLOGY', "Topology", "Align with the dominant edges and face normals"),
]


def _resize_selected_strips(settings, context):
    from .core import crevice  # local import: core must not depend on this module
    crevice.resize_selected_strips(context, settings.crevice_thickness)


class BONK_PG_settings(bpy.types.PropertyGroup):
    auto_uv: BoolProperty(
        name="Auto UV",
        description="Cube unwrap non-ID materials at 10.24 px/cm (needs Texel Density Checker)",
        default=True,
    )
    pivot_at_cursor: BoolProperty(
        name="Pivot at Cursor",
        description="Set the exported mesh pivot at the 3D cursor and move it to the origin",
        default=True,
    )
    use_strips: BoolProperty(
        name="Strip gen",
        description="Generate decal strips on contact edges instead of keeping bevels",
        default=True,
    )
    lod_count: IntProperty(
        name="LOD num",
        description="Total number of LODs (LOD0 included)",
        min=2, max=9,
        default=2,
    )
    crevice_thickness: FloatProperty(
        name="Thickness",
        description=("Thickness of new crevices and intersection strips. "
                     "Changing it also resizes the selected strips"),
        min=0.001, max=1.0,
        default=0.04,
        precision=3,
        update=_resize_selected_strips,
    )
    strip_thickness: FloatProperty(
        name="Strip Thickness",
        description="Width of the generated LOD1 strips",
        min=0.001, max=1.0,
        default=0.02,
        precision=3,
    )
    rotation_mode: EnumProperty(
        name="Method",
        description="How Revert Rotation finds the original orientation",
        items=ROTATION_MODES,
        default='AUTO',
    )
    bevel_reduction: IntProperty(
        name="Bevel Reduction",
        description="Divide the segment count of all non-main bevels on LOD1",
        min=1, max=100,
        default=2,
    )


classes = (BONK_PG_settings,)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.bonk = PointerProperty(type=BONK_PG_settings)


def unregister():
    del bpy.types.Scene.bonk
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
