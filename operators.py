"""Operators: thin wrappers that read settings, call ``core`` and report errors."""

import math

import bmesh
import bpy
from bpy.props import (
    BoolProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty, StringProperty,
)
from mathutils import Matrix

from .core import (
    auto_seams, collection_colors, crevice, curve, decal_atlas, decal_relink, id_materials, intersection_patch, instances, lod, modeling, rotation, smart_decimate,
    text_decal, tube_simplify, unbevel, view_normals,
)
from .core.utils import BonkError, is_collection_instance
from . import lod_preview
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

def _apply_decals_first(context):
    """Before a LOD build: relink DECALmachine decals made on another computer (so
    Use Atlas finds them), then Apply Decals on the collection if enabled. Returns the
    reports."""
    relinked = decal_relink.relink()
    relink_report = str(relinked) if relinked is not None and (relinked.changed or relinked.unknown) else ""
    if not _settings(context).auto_apply_decals:
        return relink_report
    return _join_reports(relink_report, decal_atlas.apply_collection_decals(context, context.collection)) or ""


def _join_reports(*reports):
    return " | ".join(r for r in reports if r) or None


class LodOperator(CollectionOperator):
    crease_offset: FloatProperty(
        name="Strip Width", description="Width of the generated strips",
        min=0.001, max=1.0, default=0.02,
    )
    precision: FloatProperty(  # no longer used by strip generation; kept for old scripts
        name="Precision", description="Unused (strip generation no longer needs a tolerance)",
        min=1e-8, max=1.0, default=1e-2, options={'HIDDEN'},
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
            uv_scale=settings.uv_scale,
            pivot_at_cursor=settings.pivot_at_cursor,
            delete_inner=settings.delete_inner_faces,
        )


class MESH_OT_hide_export(CollectionOperator, bpy.types.Operator):
    bl_idname = "mesh.hide_export"
    bl_label = "Make LOD0"
    bl_description = "Merge the active collection into a triangulated <name>_LOD0 in the Export collection"

    def run(self, context):
        settings = _settings(context)
        decals = _apply_decals_first(context)
        lod.make_lod0(context.collection, auto_uv=settings.auto_uv, uv_scale=settings.uv_scale,
                      pivot_at_cursor=settings.pivot_at_cursor,
                      delete_inner=settings.delete_inner_faces)
        return _join_reports(decals)


class MESH_OT_make_quicklod(LodOperator, bpy.types.Operator):
    bl_idname = "mesh.make_quicklod"
    bl_label = "Make LODs"
    bl_description = ("Build exactly the requested number of LODs: LOD0, LOD1, then LODs that each "
                      "drop what is too small to be seen at their screen size, spread from LOD1's "
                      "switch size (main bevels under a pixel) down to the last LOD's screen size")

    def run(self, context):
        settings = _settings(context)
        decals = _apply_decals_first(context)
        summary, lods, size = lod.make_lods(context.collection, settings.lod_count,
                                            pixel_error=settings.lod_pixel_error,
                                            last_screen_size=settings.lod_last_screen / 100.0,
                                            **self._common_kwargs(context))
        lod_preview.show(context, lods, size, preview=settings.lod_preview)
        return _join_reports(decals, summary)


class MESH_OT_make_lodone(LodOperator, bpy.types.Operator):
    bl_idname = "mesh.make_lodone"
    bl_label = "Make LOD1"
    bl_description = "Build only LOD1 from the active collection"

    def run(self, context):
        decals = _apply_decals_first(context)
        lod.make_lod1(context.collection, **self._common_kwargs(context))
        return _join_reports(decals)


# ---------------------------------------------------------------------------
# Decals
# ---------------------------------------------------------------------------

class OBJECT_OT_apply_decals(BonkOperator, bpy.types.Operator):
    bl_idname = "object.apply_decals"
    bl_label = "Apply Decals"
    bl_description = ("For each selected DECALmachine decal: Use Atlas with the atlas named in "
                      "the decal name, then assign that atlas's _id material (POM_Decals_01_id...)")

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and bool(context.selected_objects)

    def run(self, context):
        return decal_atlas.apply_decals(context, list(context.selected_objects))


class OBJECT_OT_relink_decals(BonkOperator, bpy.types.Operator):
    bl_idname = "object.relink_decals"
    bl_label = "Relink DECALmachine Decals"
    bl_description = ("Match every DECALmachine decal of the file to this computer's DECALmachine "
                      "assets (by library and name): fix the decal UUIDs that differ between "
                      "computers, so Use Atlas finds them, and repoint missing decal textures")

    def run(self, context):
        report = decal_relink.relink()
        if report is None:
            raise BonkError("DECALmachine is not enabled, or its assets folder is missing")
        return str(report)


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

    thickness: FloatProperty(
        name="Thickness", description="Crevice thickness (from the panel)",
        min=0.001, max=1.0, default=0.04, precision=3, subtype='DISTANCE',
    )

    @classmethod
    def poll(cls, context):
        return _has_active_mesh(context)

    def invoke(self, context, event):
        self.thickness = _settings(context).crevice_thickness
        return self.execute(context)

    def run(self, context):
        crevice.make_crevice(self.thickness)


class MESH_OT_strip_intersection(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.strip_intersection"
    bl_label = "Strip Intersection"
    bl_description = ("Add a crevice strip where the other selected mesh intersects the active "
                      "one, following the active surface, UVed like Make Crevice")

    thickness: FloatProperty(
        name="Thickness", description="Strip thickness (from the panel)",
        min=0.001, max=1.0, default=0.04, precision=3, subtype='DISTANCE',
    )

    @classmethod
    def poll(cls, context):
        meshes = [o for o in context.selected_objects if o.type == 'MESH']
        active = context.active_object
        return (context.mode == 'OBJECT' and len(meshes) == 2
                and active is not None and active in meshes)

    def invoke(self, context, event):
        self.thickness = _settings(context).crevice_thickness
        return self.execute(context)

    def run(self, context):
        active = context.active_object
        other = next(o for o in context.selected_objects if o.type == 'MESH' and o != active)
        crevice.strip_intersection(active, other, self.thickness)


class MESH_OT_intersection_patch(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.intersection_patch"
    bl_label = "Intersection Patch"
    bl_description = ("Add a rounded fillet patch where the two selected meshes meet, with the "
                      "active mesh's material at the contact and a cube UV")

    size: FloatProperty(
        name="Size", description="How far the patch reaches onto each surface",
        min=0.0001, max=10.0, soft_max=0.5, default=0.02, precision=3, subtype='DISTANCE',
    )
    segments: IntProperty(
        name="Resolution", description="Rows of faces across the rounded patch",
        min=1, max=32, default=4,
    )

    @classmethod
    def poll(cls, context):
        meshes = [o for o in context.selected_objects if o.type == 'MESH']
        active = context.active_object
        return (context.mode == 'OBJECT' and len(meshes) == 2
                and active is not None and active in meshes)

    def invoke(self, context, event):
        settings = _settings(context)
        self.size = settings.patch_size
        self.segments = settings.patch_segments
        return self.execute(context)

    def run(self, context):
        active = context.active_object
        other = next(o for o in context.selected_objects if o.type == 'MESH' and o != active)
        patch = intersection_patch.make_patch(context, active, other, self.size, self.segments)
        material = patch.material_slots[0].material if patch.material_slots else None
        return f"{patch.name}: {len(patch.data.polygons)} faces, material {material.name if material else 'none'}"


class MESH_OT_add_text_decal(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.add_text_decal"
    bl_label = "Add Text Decal"
    bl_description = ("Create the typed text at the 3D cursor as quads UV-mapped on the "
                      "StateSecret letter atlas (material StateSecret_id)")

    text: StringProperty(name="Text", description="A-Z, 0-9, ( ) ; ? and spaces", default="BONK")
    height: FloatProperty(
        name="Height", description="Capital letter height",
        min=0.0001, max=100.0, default=0.1, precision=3, subtype='DISTANCE',
    )
    spacing: FloatProperty(
        name="Spacing", description="Gap between letters, relative to the height",
        min=0.0, max=2.0, default=0.15, subtype='FACTOR',
    )
    align: EnumProperty(
        name="Align", description="Where the 3D cursor sits along the text",
        items=[('LEFT', "Left", ""), ('CENTER', "Center", ""), ('RIGHT', "Right", "")],
        default='LEFT',
    )

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=320)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        layout.prop(self, "text")
        layout.prop(self, "height")
        layout.prop(self, "spacing")
        layout.row().prop(self, "align", expand=True)

    def run(self, context):
        if not self.text.strip():
            raise BonkError("Type some text")
        obj = text_decal.add_text_decal(context, self.text, self.height, self.spacing, self.align)
        missing = text_decal.unsupported_characters(self.text)
        if missing:
            self.report({'WARNING'}, f"Not in the atlas, skipped: {' '.join(missing)}")
        return f"Created {obj.name}"


class MESH_OT_auto_crevice_uv(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.auto_crevice_uv"
    bl_label = "Auto UV Crevice"
    bl_description = ("UV each loose part of the active mesh to the POM crevice. The result "
                      "can then be resized with the panel's Thickness")

    @classmethod
    def poll(cls, context):
        return _has_active_mesh(context)

    def run(self, context):
        crevice.auto_uv_strip()


class MESH_OT_cylinder_resolution(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.cylinder_resolution"
    bl_label = "Change Cylinder Resolution"
    bl_description = ("Change the loop resolution of the selected cylinder ring. A positive "
                      "Factor multiplies the loops, a negative one keeps 1 loop out of that many")

    factor: IntProperty(
        name="Factor",
        description="+2 doubles the loops, +3 triples them; -2 halves them, -3 keeps a third",
        min=-16, max=16, default=2,
    )
    round_shape: BoolProperty(
        name="Round",
        description=("When adding loops, place them on the curve of the cylinder so it gets "
                     "smoother. Off: new loops stay on the existing flat faces"),
        default=True,
    )

    @classmethod
    def poll(cls, context):
        return context.mode == 'EDIT_MESH'

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "factor")
        row = layout.row()
        row.active = self.factor >= 2  # only used when adding loops
        row.prop(self, "round_shape")

    def run(self, context):
        if self.factor >= 2:
            modeling.increase_cylinder(self.factor, self.round_shape)
        elif self.factor <= -2:
            modeling.reduce_cylinder(-self.factor)
        else:
            return "Factor between -1 and 1: nothing changed"


class MESH_OT_flip_normals_to_view(BonkOperator, bpy.types.Operator):
    bl_idname = "mesh.flip_normals_to_view"
    bl_label = "Flip Normals to View"
    bl_description = ("Flip the faces showing their back to the current 3D view (red in Face "
                      "Orientation). By default only the ones you can actually see: on screen "
                      "and not hidden behind other geometry. In Edit Mode: selected faces only")

    visible_only: BoolProperty(
        name="Visible Only",
        description=("Only flip back faces you can see (on screen, not hidden by other objects). "
                     "Off: flip every face pointing away from the view"),
        default=True,
    )

    # The view is captured when the tool is used, so a redo uses the same view.
    view_matrix: FloatVectorProperty(size=16, options={'HIDDEN', 'SKIP_SAVE'})
    screen_matrix: FloatVectorProperty(size=16, options={'HIDDEN', 'SKIP_SAVE'})
    perspective: BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    captured: BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return (context.space_data is not None and context.space_data.type == 'VIEW_3D'
                and context.mode in {'OBJECT', 'EDIT_MESH'}
                and any(o.type == 'MESH' for o in _target_meshes(context)))

    def _capture_view(self, context):
        rv3d = context.space_data.region_3d
        self.view_matrix = _flatten(rv3d.view_matrix)
        self.screen_matrix = _flatten(rv3d.perspective_matrix)
        self.perspective = rv3d.is_perspective
        self.captured = True

    def invoke(self, context, event):
        self._capture_view(context)
        return self.execute(context)

    def run(self, context):
        if not self.captured:
            self._capture_view(context)
        view = view_normals.View.from_matrices(
            _unflatten(self.view_matrix), self.perspective, _unflatten(self.screen_matrix))
        targets = [(obj, obj.mode == 'EDIT' and _has_selected_faces(obj))
                   for obj in _target_meshes(context)]
        flipped = view_normals.flip_back_faces(context, targets, view, self.visible_only)
        return f"Flipped {flipped} face(s)"


def _flatten(matrix):
    return [matrix[r][c] for r in range(4) for c in range(4)]


def _unflatten(values):
    return Matrix([values[r * 4:(r + 1) * 4] for r in range(4)])


def _target_meshes(context):
    if context.mode == 'EDIT_MESH':
        return [o for o in context.objects_in_mode if o.type == 'MESH']
    return [o for o in context.selected_objects if o.type == 'MESH']


def _has_selected_faces(obj):
    return any(f.select for f in bmesh.from_edit_mesh(obj.data).faces)


class OBJECT_OT_smart_decimate(BonkOperator, bpy.types.Operator):
    bl_idname = "object.smart_decimate"
    bl_label = "Smart Decimate"
    bl_description = ("Decimate that spends the polygons on the forms: flat areas (sculpted "
                      "grain ignored) are simplified first, curved areas keep their detail. "
                      "Adds live Decimate modifiers you can tune or apply")

    target: EnumProperty(
        name="Target",
        items=[('RATIO', "Ratio", "Keep a share of the faces"),
               ('TRIS', "Triangle Count", "Aim at a number of triangles in the result")],
        default='RATIO',
    )
    ratio: FloatProperty(
        name="Ratio", description="Share of faces to keep overall",
        min=0.001, max=1.0, default=0.1, subtype='FACTOR',
    )
    target_tris: IntProperty(
        name="Triangles", description="Number of triangles wanted in the result",
        min=4, default=10000,
    )
    flat_keep: FloatProperty(
        name="Flat Areas Keep", description="Share of faces kept on flat areas before the "
        "overall decimation (lower gives more polygons to curved areas)",
        min=0.001, max=1.0, default=0.1, subtype='FACTOR',
    )
    detail: IntProperty(
        name="Detail Scale", description="Rings of smoothing before measuring curvature: "
        "higher ignores bigger surface details (grain, chips) when finding flat areas",
        min=0, max=50, default=3,
    )
    threshold: FloatProperty(
        name="Flat Threshold", description="Curvature (0-1) below which an area counts as flat. "
        "See it in Weight Paint, group 'Bonk Flat Areas' (red = flat)",
        min=0.0, max=1.0, default=0.3, subtype='FACTOR',
    )

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and _has_active_mesh(context)

    def invoke(self, context, event):
        settings = _settings(context)  # target as set up in the side panel
        self.target = settings.decimate_target
        self.ratio = settings.decimate_ratio
        self.target_tris = settings.decimate_tris
        return self.execute(context)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        layout.row().prop(self, "target", expand=True)
        layout.prop(self, "ratio" if self.target == 'RATIO' else "target_tris")
        layout.separator()
        layout.prop(self, "flat_keep")
        layout.prop(self, "detail")
        layout.prop(self, "threshold")

    def run(self, context):
        obj = context.active_object
        depsgraph = context.evaluated_depsgraph_get()
        if self.target == 'TRIS':
            flat_share, tris = smart_decimate.smart_decimate_to_count(
                obj, depsgraph, self.target_tris, self.flat_keep, self.detail, self.threshold)
        else:
            flat_share = smart_decimate.smart_decimate(obj, self.ratio, self.flat_keep, self.detail,
                                                       self.threshold)
            tris = smart_decimate.result_triangles(obj, depsgraph)
        return f"{flat_share:.0%} of the mesh is flat; result: {tris} triangles"


class OBJECT_OT_simplify_tube(BonkOperator, bpy.types.Operator):
    bl_idname = "object.simplify_tube"
    bl_label = "Simplify Tube"
    bl_description = ("Remove the cross-section loops of tubes where they barely bend. "
                      "Curves are converted to meshes first")

    angle: FloatProperty(
        name="Angle", description="Keep a loop each time the tube has turned this much; "
        "loops on straighter parts are removed",
        min=math.radians(0.1), max=math.radians(90.0), default=math.radians(10.0), subtype='ANGLE',
    )

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(o.type in {'MESH', 'CURVE'} for o in context.selected_objects)

    def run(self, context):
        targets = [o for o in context.selected_objects if o.type in {'MESH', 'CURVE'}]
        curves = [o for o in targets if o.type == 'CURVE']
        if curves:
            active = context.view_layer.objects.active
            for o in context.selected_objects:
                o.select_set(o in curves)
            context.view_layer.objects.active = curves[0]
            bpy.ops.object.convert(target='MESH')
            for o in targets:
                o.select_set(True)
            context.view_layer.objects.active = active

        removed = done = skipped = 0
        for obj in targets:
            r, d, s = tube_simplify.simplify_tube(obj, math.degrees(self.angle))
            removed, done, skipped = removed + r, done + d, skipped + s
        if done == 0:
            raise BonkError("No tube found (expected a mesh made of rings of quads)")
        if skipped:
            self.report({'WARNING'}, f"{skipped} part(s) are not clean tubes and were left as they are")
        return f"Removed {removed} loop(s) from {done} tube(s)"


class OBJECT_OT_auto_seams(BonkOperator, bpy.types.Operator):
    bl_idname = "object.auto_seams"
    bl_label = "Auto Seams"
    bl_description = ("Find seams for few, low-stretch islands (made for decimated, noisy meshes), "
                      "then unwrap and pack the active UV map. Replaces existing seams")

    detail: IntProperty(
        name="Detail Scale", description="Smoothing applied before deciding (ignores surface "
        "grain smaller than about this many edges)",
        min=0, max=50, default=5,
    )
    chart_angle: FloatProperty(
        name="Chart Angle", description="How much a starting chart may bend before it is cut",
        min=math.radians(10.0), max=math.radians(120.0), default=math.radians(60.0), subtype='ANGLE',
    )
    max_stretch: FloatProperty(
        name="Max Stretch", description="Charts are merged while their stretch stays below this "
        "(0 = none). Higher: fewer islands, more distortion",
        min=0.01, max=0.5, default=0.08, subtype='FACTOR',
    )
    min_faces: IntProperty(
        name="Min Island Faces", description="Smaller starting charts are absorbed by a neighbour",
        min=1, max=10000, default=12,
    )
    margin: FloatProperty(
        name="Margin", description="Space between islands when packing",
        min=0.0, max=0.1, default=0.005, precision=4,
    )

    @classmethod
    def poll(cls, context):
        return context.mode in {'OBJECT', 'EDIT_MESH'} and _has_active_mesh(context)

    def run(self, context):
        obj = context.active_object
        was_edit = obj.mode == 'EDIT'
        if was_edit:
            bpy.ops.object.mode_set(mode='OBJECT')
        try:
            result = auto_seams.auto_seams(obj, self.detail, self.chart_angle, self.max_stretch,
                                           self.min_faces, self.margin)
        finally:
            if was_edit:
                bpy.ops.object.mode_set(mode='EDIT')
        return f"{result['islands']} island(s), stretch {result['stretch']:.3f}"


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
    OBJECT_OT_apply_decals,
    OBJECT_OT_relink_decals,
    MESH_OT_intersection_patch,
    MESH_OT_clean_decals,
    MESH_OT_hide_bools,
    MESH_OT_remove_emptymat,
    MESH_OT_add_mainbevel,
    MESH_OT_add_weightbevel,
    MESH_OT_make_crevice,
    MESH_OT_auto_crevice_uv,
    MESH_OT_strip_intersection,
    MESH_OT_add_text_decal,
    MESH_OT_cylinder_resolution,
    MESH_OT_flip_normals_to_view,
    OBJECT_OT_smart_decimate,
    OBJECT_OT_simplify_tube,
    OBJECT_OT_auto_seams,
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
