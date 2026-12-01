"""Operators: thin wrappers that read settings, call ``core`` and report errors."""

import math

import bmesh
import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty

from .core import (
    collection_colors, crevice, curve, id_materials, instances, lod, modeling, rotation, unbevel,
)
from .core.utils import BonkError, is_collection_instance
from .properties import ROTATION_MODES


def _settings(context):
    return context.scene.bonk


def _has_active_mesh(context):
    obj = context.active_object
    return obj is not None and obj.type == 'MESH'


class BonkOperator:
    """Common options; subclasses implement :meth:`run` instead of ``execute``."""

    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        try:
            message = self.run(context)
        except BonkError as err:
            self.report({'ERROR'}, str(err))
            return {'CANCELLED'}
        if message:
            self.report({'INFO'}, message)
        return {'FINISHED'}

    def run(self, context):
        raise NotImplementedError


class CollectionOperator(BonkOperator):
    """Operators that work on the active collection."""

    @classmethod
    def poll(cls, context):
        return context.collection is not None and len(context.collection.all_objects) > 0


# ---------------------------------------------------------------------------
# Export / LOD
# ---------------------------------------------------------------------------

class LodOperator(CollectionOperator):
    crease_offset: FloatProperty(
        name="Strip Width", description="Width of the generated strips",
        min=0.001, max=1.0, default=0.02,
    )
    precision: FloatProperty(
        name="Precision", description="Distance tolerance for inner face detection",
        min=1e-8, max=1.0, default=1e-2,
    )
    bevel_reduction: IntProperty(
        name="Bevel Reduction", description="Divide the resolution of all non-main bevels",
        min=1, max=100, default=2,
    )

    def invoke(self, context, event):
        settings = _settings(context)
        self.crease_offset = settings.strip_thickness
        self.bevel_reduction = settings.bevel_reduction
        return self.execute(context)

    def _common_kwargs(self, context):
        settings = _settings(context)
        return dict(
            crease_offset=self.crease_offset,
            eps=self.precision,
            bevel_reduction=self.bevel_reduction,
            use_strips=settings.use_strips,
            auto_uv=settings.auto_uv,
            pivot_at_cursor=settings.pivot_at_cursor,
        )


class MESH_OT_hide_export(CollectionOperator, bpy.types.Operator):
    bl_idname = "mesh.hide_export"
    bl_label = "Make LOD0"
    bl_description = "Merge the active collection into a triangulated <name>_LOD0 in the Export collection"

    def run(self, context):
        settings = _settings(context)
        lod.make_lod0(context.collection, auto_uv=settings.auto_uv,
                      pivot_at_cursor=settings.pivot_at_cursor)


class MESH_OT_make_quicklod(LodOperator, bpy.types.Operator):
    bl_idname = "mesh.make_quicklod"
    bl_label = "Make LODs"
    bl_description = "Build LOD0, LOD1 and decimated LOD2+ from the active collection"

    def run(self, context):
        lod.make_lods(context.collection, _settings(context).lod_count,
                      **self._common_kwargs(context))


class MESH_OT_make_lodone(LodOperator, bpy.types.Operator):
    bl_idname = "mesh.make_lodone"
    bl_label = "Make LOD1"
    bl_description = "Build only LOD1 from the active collection"

    def run(self, context):
        lod.make_lod1(context.collection, **self._common_kwargs(context))


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

class MESH_OT_clean_decals(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.clean_decals"
    bl_label = "Clean Decal UVs"
    bl_description = "Rename the first UV map to UVMap and remove 'Decal UVs' on selected objects"

    def run(self, context):
        modeling.clean_decal_uvs(context.selected_objects)


class MESH_OT_hide_bools(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.hide_bools"
    bl_label = "Hide/Show Boolean Cutters"
    bl_description = "Toggle visibility of all wireframe-display objects"

    def run(self, context):
        modeling.toggle_boolean_cutters(context.view_layer)


class MESH_OT_remove_emptymat(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.remove_emptymat"
    bl_label = "Remove Empty Materials"
    bl_description = "Remove material slots not used by any face of the active object"

    @classmethod
    def poll(cls, context):
        return _has_active_mesh(context)

    def run(self, context):
        removed = modeling.remove_unused_material_slots(context.active_object)
        return f"Removed {removed} material slot(s)"


# ---------------------------------------------------------------------------
# Modeling
# ---------------------------------------------------------------------------

class MESH_OT_add_mainbevel(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.add_mainbevel"
    bl_label = "Add Main Bevel"
    bl_description = "Add a MainBevel modifier (hidden on LOD1) with Smooth by Angle before it"

    @classmethod
    def poll(cls, context):
        return _has_active_mesh(context)

    def run(self, context):
        modeling.add_main_bevel(context.active_object)


class MESH_OT_add_weightbevel(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.add_weightbevel"
    bl_label = "Add Weight Bevel"
    bl_description = "Add a weight-limited bevel modifier"

    segments: IntProperty(
        name="Segments", description="Number of bevel segments",
        min=1, max=100, default=3,
    )

    @classmethod
    def poll(cls, context):
        return _has_active_mesh(context)

    def run(self, context):
        modeling.add_weight_bevel(context.active_object, self.segments)


class MESH_OT_make_crevice(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.make_crevice"
    bl_label = "Make Crevice"
    bl_description = "Inset the faces and UV the inset ring to the POM crevice"

    width: FloatProperty(
        name="Width", description="Crevice width",
        min=0.001, max=1.0, default=0.01,
    )

    @classmethod
    def poll(cls, context):
        return _has_active_mesh(context)

    def invoke(self, context, event):
        self.width = _settings(context).crevice_thickness
        return self.execute(context)

    def run(self, context):
        crevice.make_crevice(self.width)


class MESH_OT_strip_intersection(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.strip_intersection"
    bl_label = "Strip Intersection"
    bl_description = ("Add a crevice strip where the other selected mesh intersects the active "
                      "one, following the active surface, UVed like Make Crevice")

    width: FloatProperty(
        name="Width", description="Strip width",
        min=0.0001, max=1.0, default=0.04, precision=4, subtype='DISTANCE',
    )

    @classmethod
    def poll(cls, context):
        meshes = [o for o in context.selected_objects if o.type == 'MESH']
        active = context.active_object
        return (context.mode == 'OBJECT' and len(meshes) == 2
                and active is not None and active in meshes)

    def invoke(self, context, event):
        self.width = _settings(context).crevice_thickness
        return self.execute(context)

    def run(self, context):
        active = context.active_object
        other = next(o for o in context.selected_objects if o.type == 'MESH' and o != active)
        crevice.strip_intersection(active, other, self.width)


class MESH_OT_auto_crevice_uv(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.auto_crevice_uv"
    bl_label = "Auto UV Crevice"
    bl_description = "UV each loose part of the active mesh to the POM crevice"

    @classmethod
    def poll(cls, context):
        return _has_active_mesh(context)

    def run(self, context):
        crevice.multi_auto_crevice_uv()


class MESH_OT_reduce_cylinder(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.reduce_cylinder"
    bl_label = "Reduce Cylinder"
    bl_description = "Halve the loop resolution of the selected cylinder ring"

    @classmethod
    def poll(cls, context):
        return context.mode == 'EDIT_MESH'

    def run(self, context):
        modeling.reduce_cylinder()


class MESH_OT_increase_cylinder(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.increase_cylinder"
    bl_label = "Increase Cylinder"
    bl_description = "Double the loop resolution of the selected cylinder ring"

    @classmethod
    def poll(cls, context):
        return context.mode == 'EDIT_MESH'

    def run(self, context):
        modeling.increase_cylinder()


class MESH_OT_reconstruct_spline(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.reconstruct_spline"
    bl_label = "Reconstruct Spline"
    bl_description = "Rebuild a beveled Bezier curve from a tubular mesh"

    precision: FloatProperty(
        name="Precision", description="Max deviation allowed when simplifying the curve",
        min=0.0001, max=1.0, default=0.02,
    )

    @classmethod
    def poll(cls, context):
        return _has_active_mesh(context)

    def run(self, context):
        curve.reconstruct_spline_from_tube(context.active_object, self.precision)


class MESH_OT_bake_collection_instance(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.bake_collection_instance"
    bl_label = "Bake Collection Instance"
    bl_description = ("Make the selected collection instances real with their modifiers; "
                      "Boolean cutters are copied and re-targeted so the result is unchanged")

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(
            is_collection_instance(o) for o in context.selected_objects)

    def run(self, context):
        new_objects = instances.make_instances_real(context.selected_objects)
        if not new_objects:
            raise BonkError("The selected instances have no objects to copy")
        return f"Baked {len(new_objects)} object(s)"


class MESH_OT_remove_bevels(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.remove_bevels"
    bl_label = "Remove Bevels"
    bl_description = "Detect bevels with the given number of segments and rebuild the sharp edges"

    segments: IntProperty(
        name="Segments", description="Only bevels with exactly this many segments are removed",
        min=1, max=16, default=1,
    )
    width_mode: EnumProperty(
        name="Width Limit",
        items=[
            ('AUTO', "Auto", "Limit relative to the object and each of its loose parts"),
            ('MANUAL', "Manual", "Fixed maximum bevel width"),
        ],
        default='AUTO',
    )
    manual_width: FloatProperty(
        name="Max Bevel Width",
        description="Largest bevel to remove, measured like the Bevel modifier's Width",
        min=0.0001, max=100.0, default=0.05, precision=4, subtype='DISTANCE',
    )
    auto_obj_ratio: FloatProperty(
        name="Object Ratio", description="Max bevel width relative to the object size",
        min=0.005, max=0.5, default=0.06, subtype='FACTOR',
    )
    auto_island_ratio: FloatProperty(
        name="Part Ratio", description="Max bevel width relative to each loose part",
        min=0.01, max=1.0, default=0.25, subtype='FACTOR',
    )
    angle_tolerance: FloatProperty(
        name="Angle Tolerance", description="Allowed deviation from an ideal bevel profile",
        min=math.radians(1.0), max=math.radians(45.0), default=math.radians(18.0), subtype='ANGLE',
    )
    only_selected: BoolProperty(
        name="Selection Only", description="In Edit Mode, only process selected faces",
        default=False,
    )
    merge_distance: FloatProperty(
        name="Merge Distance", description="Vertex merge distance after the corners are rebuilt",
        min=1e-7, max=1e-2, default=1e-5, precision=6, subtype='DISTANCE',
    )

    @classmethod
    def poll(cls, context):
        return any(o.type == 'MESH' for o in context.selected_objects)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        layout.prop(self, "segments")
        layout.prop(self, "angle_tolerance")
        layout.separator()
        layout.prop(self, "width_mode")
        if self.width_mode == 'MANUAL':
            layout.prop(self, "manual_width")
        else:
            layout.prop(self, "auto_obj_ratio")
            layout.prop(self, "auto_island_ratio")
        layout.separator()
        if context.mode == 'EDIT_MESH':
            layout.prop(self, "only_selected")
        layout.prop(self, "merge_distance")

    def run(self, context):
        settings = dict(
            segments=self.segments, width_mode=self.width_mode,
            manual_width=self.manual_width, auto_obj_ratio=self.auto_obj_ratio,
            auto_island_ratio=self.auto_island_ratio, angle_tol_rad=self.angle_tolerance,
            merge_distance=self.merge_distance,
        )
        removed = 0
        for obj in (o for o in context.selected_objects if o.type == 'MESH'):
            if obj.mode == 'EDIT':
                bm = bmesh.from_edit_mesh(obj.data)
                removed += unbevel.unbevel_bmesh(bm, only_selected=self.only_selected, **settings)
                bmesh.update_edit_mesh(obj.data)
            else:
                bm = bmesh.new()
                try:
                    bm.from_mesh(obj.data)
                    removed += unbevel.unbevel_bmesh(bm, **settings)
                    bm.to_mesh(obj.data)
                finally:
                    bm.free()
                obj.data.update()
        return f"Removed {removed} bevel face(s)"


class OBJECT_OT_revert_rotation(BonkOperator, bpy.types.Operator):
    bl_idname = "object.revert_rotation"
    bl_label = "Revert Rotation"
    bl_description = ("Give back their rotation to objects whose rotation was applied, "
                      "using symmetry and the oriented bounding box. The mesh does not move")

    mode: EnumProperty(name="Method", items=ROTATION_MODES, default='AUTO')

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(o.type == 'MESH' for o in context.selected_objects)

    def invoke(self, context, event):
        self.mode = _settings(context).rotation_mode
        return self.execute(context)

    def run(self, context):
        done = sum(rotation.revert_applied_rotation(o, self.mode)
                   for o in context.selected_objects if o.type == 'MESH')
        return f"Recovered rotation of {done} object(s)"


class OBJECT_OT_color_collections(BonkOperator, bpy.types.Operator):
    bl_idname = "object.color_collections"
    bl_label = "Color Collections"
    bl_description = ("Give each collection selected in the Outliner (or the active one) its own "
                      "vertex color, and show attribute colors in the viewport")

    def run(self, context):
        cols = collection_colors.outliner_selected_collections() or (
            [context.collection] if context.collection else [])
        if not cols:
            raise BonkError("Select collections in the Outliner")
        n_cols, n_meshes = collection_colors.color_collections(cols, context.scene)
        return f"Colored {n_meshes} mesh(es) in {n_cols} collection(s)"


class MESH_OT_generate_id_colors(CollectionOperator, bpy.types.Operator):
    bl_idname = "mesh.generate_id_colors"
    bl_label = "Generate ID Materials"
    bl_description = "Temporarily replace the active collection's materials with random colors for ID baking"

    def run(self, context):
        count = id_materials.apply_id_colors(context.collection)
        return f"Applied ID colors to {count} material(s)"


class MESH_OT_revert_id_colors(CollectionOperator, bpy.types.Operator):
    bl_idname = "mesh.revert_id_colors"
    bl_label = "Remove ID Materials"
    bl_description = "Restore the materials saved before Generate ID Materials"

    def run(self, context):
        count = id_materials.revert_id_colors(context.collection)
        return f"Restored {count} material(s)"


classes = (
    MESH_OT_hide_export,
    MESH_OT_make_quicklod,
    MESH_OT_make_lodone,
    MESH_OT_clean_decals,
    MESH_OT_hide_bools,
    MESH_OT_remove_emptymat,
    MESH_OT_add_mainbevel,
    MESH_OT_add_weightbevel,
    MESH_OT_make_crevice,
    MESH_OT_auto_crevice_uv,
    MESH_OT_strip_intersection,
    MESH_OT_reduce_cylinder,
    MESH_OT_increase_cylinder,
    MESH_OT_reconstruct_spline,
    MESH_OT_bake_collection_instance,
    MESH_OT_remove_bevels,
    OBJECT_OT_revert_rotation,
    OBJECT_OT_color_collections,
    MESH_OT_generate_id_colors,
    MESH_OT_revert_id_colors,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
