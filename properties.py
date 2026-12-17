"""Scene-level settings shown in the Bonk panel (``context.scene.bonk``)."""

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty

ROTATION_MODES = [
    ('AUTO', "Auto (Symmetry + OBB)", "Symmetry planes first, then bounding box and topology"),
    ('OBB_PURE', "OBB (Min Volume)", "Strict minimal-volume oriented bounding box"),
    ('TOPOLOGY', "Topology", "Align with the dominant edges and face normals"),
]


def _retarget_smart_decimate(settings, context):
    from .core import smart_decimate  # local import: core must not depend on this module
    if context.mode != 'OBJECT':
        return
    depsgraph = context.evaluated_depsgraph_get()
    for obj in context.selected_objects:
        if smart_decimate.has_smart_decimate(obj):
            smart_decimate.retarget(obj, depsgraph, settings.decimate_target,
                                    settings.decimate_ratio, settings.decimate_tris)


def _resize_selected_strips(settings, context):
    from .core import crevice  # local import: core must not depend on this module
    crevice.resize_selected_strips(context, settings.crevice_thickness)


def _density_changed(settings, context):
    from . import density_overlay
    density_overlay.on_toggle(settings, context)


class BONK_PG_settings(bpy.types.PropertyGroup):
    show_tri_density: BoolProperty(
        name="Triangle Density",
        description=("Colour every triangle in the viewport by the screen area it covers: "
                     "red where triangles are dense (tiny on screen), blue where they are large"),
        default=False,
        update=_density_changed,
    )
    density_target_px: FloatProperty(
        name="Target",
        description=("Pixels per triangle shown in green. Red is 16 times smaller, "
                     "blue 16 times larger"),
        min=0.1, max=10000.0, soft_min=1.0, soft_max=1000.0,
        default=16.0,
        update=_density_changed,
    )
    density_scope: EnumProperty(
        name="Show On",
        description="Objects coloured by the triangle density overlay",
        items=[('SELECTED', "Selected", "Selected mesh objects only"),
               ('VISIBLE', "Visible", "Every visible mesh object")],
        default='SELECTED',
        update=_density_changed,
    )
    auto_uv: BoolProperty(
        name="Auto UV",
        description=("Box-project non-ID materials on the world axes at 10.24 px/cm (2K texture): "
                     "the same surface gets the same UVs in every LOD"),
        default=True,
    )
    uv_scale: FloatProperty(
        name="UV Scale",
        description=("Scale of the Auto UV projection of non-ID materials, around UV (0, 0). "
                     "Above 1 tiles the texture more (denser), below 1 less"),
        min=0.001, soft_min=0.1, soft_max=10.0, default=1.0, precision=3,
    )
    delete_inner_faces: BoolProperty(
        name="Delete Inner Faces",
        description=("When building LODs, delete the touching cut faces left by boolean "
                     "slashes (a cutter used as Difference on one object and Intersect on "
                     "another). Other inner faces, e.g. alpha textured cards, are kept"),
        default=False,
    )
    pivot_at_cursor: BoolProperty(
        name="Pivot at Cursor",
        description="Set the exported mesh pivot at the 3D cursor and move it to the origin",
        default=True,
    )
    use_strips: BoolProperty(
        name="Strip gen",
        description=("Cover the creases of boolean slashes (a cutter used as Difference on one "
                     "object and Intersect on another) with decal strips"),
        default=True,
    )
    lod_count: IntProperty(
        name="LOD num",
        description=("Number of LODs made, LOD0 included. LOD1 switches in once the main bevels "
                     "it removes are thinner than the pixel error on screen, and the last LOD below "
                     "Last LOD Screen; more LODs split that range in smaller steps, so each LOD "
                     "changes less than the previous one"),
        min=2, max=9,
        default=4,
    )
    lod_last_screen: FloatProperty(
        name="Last LOD",
        description=("Screen size (share of the screen height) below which the last LOD is shown. "
                     "Lower gives a lighter last LOD"),
        min=1.0, max=50.0,
        default=12.5,
        precision=1,
        subtype='PERCENTAGE',
    )
    lod_pixel_error: FloatProperty(
        name="Pixel Error",
        description=("Largest visible change allowed when a LOD switches, in pixels of a 1080p "
                     "screen. Higher gives lighter LODs"),
        min=0.1, max=10.0,
        default=1.0,
        precision=1,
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
    decimate_target: EnumProperty(
        name="Target",
        items=[('RATIO', "Ratio", "Keep a share of the faces"),
               ('TRIS', "Triangles", "Aim at a number of triangles")],
        default='RATIO',
        update=_retarget_smart_decimate,
    )
    decimate_ratio: FloatProperty(
        name="Ratio", description="Share of faces Smart Decimate keeps. Changing it also "
        "updates the selected objects' Smart Decimate",
        min=0.001, max=1.0, default=0.1, subtype='FACTOR',
        update=_retarget_smart_decimate,
    )
    decimate_tris: IntProperty(
        name="Triangles", description="Triangles Smart Decimate aims at. Changing it also "
        "updates the selected objects' Smart Decimate",
        min=4, default=10000,
        update=_retarget_smart_decimate,
    )
    rotation_mode: EnumProperty(
        name="Method",
        description="How Revert Rotation finds the original orientation",
        items=ROTATION_MODES,
        default='AUTO',
    )
    patch_size: FloatProperty(
        name="Patch Size", description="How far an intersection patch reaches onto each surface",
        min=0.0001, max=10.0, soft_max=0.5, default=0.02, precision=3, subtype='DISTANCE',
    )
    patch_segments: IntProperty(
        name="Patch Resolution", description="Rows of faces across a rounded intersection patch",
        min=1, max=32, default=4,
    )
    auto_apply_decals: BoolProperty(
        name="Apply Decals",
        description=("Before building LODs, run Apply Decals on the collection's decals: "
                     "DECALmachine Use Atlas on the ones not atlased yet, then their _id material"),
        default=True,
    )
    lod_preview: BoolProperty(
        name="Preview Workspace",
        description=("After Make LODs, switch to the \"LOD\" workspace (every LOD side by side, "
                     "each from its switch distance) with the triangle density overlay on. "
                     "Off: the workspace is still updated, but you stay where you are"),
        default=False,
    )
    ui_tab: EnumProperty(
        name="Tab",
        description="Which group of Bonk tools the sidebar panel shows",
        items=[
            ('SCENE', "Scene & Objects", "Scene and object tools", 'OBJECT_DATA', 0),
            ('MODELING', "Modeling", "Bevels, decals, topology and UVs", 'MOD_BEVEL', 1),
            ('EXPORT', "Export", "Export, LODs and baking", 'EXPORT', 2),
        ],
        default='MODELING',
    )
    bevel_reduction: IntProperty(
        name="Bevel Reduction",
        description="Divide the segment count of all non-main bevels on LOD1",
        min=1, max=100,
        default=2,
    )


def _patch_changed(settings, context):
    from .core import intersection_patch  # local import: core must not depend on this module
    intersection_patch.on_settings_changed(settings, context)


class BONK_PG_patch(bpy.types.PropertyGroup):
    """An intersection patch's inputs (``object.bonk_patch``); editing them rebuilds it."""
    source: PointerProperty(
        name="Active Mesh", type=bpy.types.Object,
        description="Mesh the patch takes its material from",
    )
    other: PointerProperty(
        name="Other Mesh", type=bpy.types.Object,
        description="Second mesh of the intersection",
    )
    size: FloatProperty(
        name="Size", description="How far the patch reaches onto each surface. Rebuilds the patch",
        min=0.0001, max=10.0, soft_max=0.5, default=0.02, precision=3, subtype='DISTANCE',
        update=_patch_changed,
    )
    segments: IntProperty(
        name="Resolution", description="Rows of faces across the patch. Rebuilds the patch",
        min=1, max=32, default=4,
        update=_patch_changed,
    )


classes = (BONK_PG_settings, BONK_PG_patch)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.bonk = PointerProperty(type=BONK_PG_settings)
    bpy.types.Object.bonk_patch = PointerProperty(type=BONK_PG_patch)


def unregister():
    del bpy.types.Object.bonk_patch
    del bpy.types.Scene.bonk
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
