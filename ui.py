"""Sidebar panel (View3D > N panel > Bonk): one main panel with three tabs
(Scene & Objects, Modeling, Export), each showing its own collapsible sub-panels."""

import bpy

from .core import crevice


class VIEW3D_PT_bonk(bpy.types.Panel):
    """Main panel: the tab switcher. Tool panels are its sub-panels."""
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bonk"
    bl_label = "Bonk"
    bl_options = {'HIDE_HEADER'}

    def draw(self, context):
        row = self.layout.row(align=True)
        row.scale_y = 1.2
        row.prop(context.scene.bonk, "ui_tab", expand=True)


class BonkPanel:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bonk"
    bl_parent_id = "VIEW3D_PT_bonk"
    tab = 'MODELING'
    header_icon = 'NONE'

    @classmethod
    def poll(cls, context):
        return context.scene.bonk.ui_tab == cls.tab

    def draw_header(self, context):
        self.layout.label(icon=self.header_icon)


class VIEW3D_PT_bonk_export(BonkPanel, bpy.types.Panel):
    bl_label = "Export & LODs"
    tab = 'EXPORT'
    bl_order = 0
    header_icon = 'EXPORT'

    def draw(self, context):
        settings = context.scene.bonk
        layout = self.layout

        col = layout.column(align=True)
        row = col.row(align=True)
        row.scale_y = 1.4
        row.operator("mesh.make_quicklod", text="Make LODs", icon='MOD_DECIM')
        row = col.row(align=True)
        row.operator("mesh.hide_export", text="LOD0")
        row.operator("mesh.make_lodone", text="LOD1")

        col = layout.column(align=True)
        row = col.row(align=True)
        row.prop(settings, "lod_count", text="LODs")
        row.prop(settings, "lod_pixel_error", text="Px Error")
        row = col.row(align=True)
        row.active = settings.lod_count > 2  # LOD1's switch size is measured, not set
        row.prop(settings, "lod_last_screen", text="Last LOD Screen")
        row = col.row(align=True)
        row.prop(settings, "use_strips", text="Strips", toggle=True)
        row = col.row(align=True)
        row.active = settings.use_strips  # only used by strip generation
        row.prop(settings, "strip_thickness", text="Strip Width")
        col.prop(settings, "bevel_reduction", text="Bevel Reduction")

        row = layout.row(align=True)
        row.prop(settings, "auto_uv", toggle=True)
        sub = row.row(align=True)
        sub.active = settings.auto_uv  # only scales the cube unwrap
        sub.prop(settings, "uv_scale", text="Scale")
        row = layout.row(align=True)
        row.prop(settings, "delete_inner_faces", text="Delete Inner Faces", toggle=True)
        row = layout.row(align=True)
        row.prop(settings, "pivot_at_cursor", text="Pivot at Cursor", toggle=True)
        row.prop(settings, "auto_apply_decals", text="Decals", toggle=True, icon='TEXTURE')
        row.prop(settings, "lod_preview", text="Preview", toggle=True, icon='WORKSPACE')

        layout.operator("object.relink_decals", text="Relink DECALmachine Decals", icon='LINKED')


class VIEW3D_PT_bonk_bevels(BonkPanel, bpy.types.Panel):
    bl_label = "Bevels"
    tab = 'MODELING'
    bl_order = 0
    header_icon = 'MOD_BEVEL'

    def draw(self, context):
        layout = self.layout
        row = layout.row(align=True)
        row.operator("mesh.add_mainbevel", text="Main Bevel", icon='ADD')
        row.operator("mesh.add_weightbevel", text="Weight Bevel", icon='ADD')
        layout.operator("mesh.remove_bevels", text="Remove Bevels", icon='REMOVE')

        col = layout.column(align=True)
        col.operator("mesh.intersection_patch", text="Intersection Patch", icon='MOD_BEVEL')
        row = col.row(align=True)
        row.prop(context.scene.bonk, "patch_size", text="Size")
        row.prop(context.scene.bonk, "patch_segments", text="Res")

        obj = context.active_object
        if obj is not None and obj.type == 'MESH' and obj.bonk_patch.source is not None:
            box = layout.box()
            box.label(text=obj.name, icon='MOD_BEVEL')
            row = box.row(align=True)
            row.enabled = obj.mode == 'OBJECT'
            row.prop(obj.bonk_patch, "size", text="Size")
            row.prop(obj.bonk_patch, "segments", text="Res")


class VIEW3D_PT_bonk_crevices(BonkPanel, bpy.types.Panel):
    bl_label = "Decals"
    tab = 'MODELING'
    bl_order = 1
    header_icon = 'UV'

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        row = col.row(align=True)
        row.operator("mesh.make_crevice", text="Make Crevice")
        row.operator("mesh.auto_crevice_uv", text="Auto UV Crevice")
        col.operator("mesh.strip_intersection", text="Strip Intersection", icon='MOD_BOOLEAN')
        layout.prop(context.scene.bonk, "crevice_thickness", text="Thickness")
        strips = [o for o in context.selected_objects if crevice.is_strip(o)]
        if strips:
            active = context.active_object
            current = active if crevice.is_strip(active) else strips[0]
            layout.label(text=f"Resizes {len(strips)} selected strip(s), now "
                              f"{current[crevice.THICKNESS_KEY]:.3f}", icon='INFO')

        layout.operator("mesh.add_text_decal", text="Text Decal", icon='FONT_DATA')
        layout.operator("object.apply_decals", text="Apply Decals", icon='TEXTURE')


class VIEW3D_PT_bonk_topology(BonkPanel, bpy.types.Panel):
    bl_label = "Topology"
    tab = 'MODELING'
    bl_order = 2
    bl_options = {'DEFAULT_CLOSED'}
    header_icon = 'MESH_CYLINDER'

    def draw(self, context):
        layout = self.layout
        layout.operator("mesh.cylinder_resolution", text="Change Cylinder Resolution",
                        icon='MESH_CYLINDER')
        layout.operator("mesh.reconstruct_spline", text="Reconstruct Spline", icon='CURVE_BEZCURVE')
        layout.operator("object.simplify_tube", text="Simplify Tube", icon='MOD_SIMPLIFY')
        layout.operator("mesh.flip_normals_to_view", text="Flip Normals to View", icon='NORMALS_FACE')
        settings = context.scene.bonk
        col = layout.column(align=True)
        col.row(align=True).prop(settings, "decimate_target", expand=True)
        col.prop(settings, "decimate_ratio" if settings.decimate_target == 'RATIO' else "decimate_tris")
        col.operator("object.smart_decimate", text="Smart Decimate", icon='MOD_DECIM')

        col = layout.column(align=True)
        col.prop(settings, "show_tri_density", text="Triangle Density", toggle=True, icon='SHADING_WIRE')
        row = col.row(align=True)
        row.active = settings.show_tri_density
        row.prop(settings, "density_target_px", text="Target px")
        row.prop(settings, "density_scope", text="")


class VIEW3D_PT_bonk_uvs(BonkPanel, bpy.types.Panel):
    bl_label = "UVs"
    tab = 'MODELING'
    bl_order = 3
    bl_options = {'DEFAULT_CLOSED'}
    header_icon = 'UV'

    def draw(self, context):
        self.layout.operator("object.auto_seams", text="Auto Seams", icon='UV_EDGESEL')


class VIEW3D_PT_bonk_scene(BonkPanel, bpy.types.Panel):
    bl_label = "Scene & Objects"
    tab = 'SCENE'
    bl_order = 0
    header_icon = 'OBJECT_DATA'

    def draw(self, context):
        layout = self.layout
        layout.operator("mesh.bake_collection_instance", text="Bake Collection Instance",
                        icon='OUTLINER_OB_GROUP_INSTANCE')
        row = layout.row(align=True)
        row.operator("object.revert_rotation", text="Revert Rotation", icon='ORIENTATION_LOCAL')
        row.prop(context.scene.bonk, "rotation_mode", text="")

        col = layout.column(align=True)
        row = col.row(align=True)
        row.operator("mesh.clean_decals", text="Clean Decal UVs", icon='UV')
        row.operator("mesh.hide_bools", text="Hide Bools", icon='HIDE_OFF')
        col.operator("mesh.remove_emptymat", text="Remove Empty Materials", icon='MATERIAL')


class VIEW3D_PT_bonk_baking(BonkPanel, bpy.types.Panel):
    bl_label = "Baking / ID"
    tab = 'EXPORT'
    bl_order = 1
    bl_options = {'DEFAULT_CLOSED'}
    header_icon = 'COLOR'

    def draw(self, context):
        layout = self.layout
        layout.operator("object.color_collections", text="Color Collections", icon='GROUP_VCOL')
        row = layout.row(align=True)
        row.operator("mesh.generate_id_colors", text="Generate ID", icon='SHADING_RENDERED')
        row.operator("mesh.revert_id_colors", text="Remove ID", icon='LOOP_BACK')


def _context_menu(self, context):
    self.layout.separator()
    self.layout.operator("mesh.remove_bevels", text="Remove Bevels", icon='MOD_BEVEL')


_CONTEXT_MENUS = ("VIEW3D_MT_object_context_menu", "VIEW3D_MT_edit_mesh_context_menu")

classes = (
    VIEW3D_PT_bonk,
    VIEW3D_PT_bonk_export,
    VIEW3D_PT_bonk_bevels,
    VIEW3D_PT_bonk_crevices,
    VIEW3D_PT_bonk_topology,
    VIEW3D_PT_bonk_uvs,
    VIEW3D_PT_bonk_scene,
    VIEW3D_PT_bonk_baking,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    for menu in _CONTEXT_MENUS:
        getattr(bpy.types, menu).append(_context_menu)


def unregister():
    for menu in _CONTEXT_MENUS:
        getattr(bpy.types, menu).remove(_context_menu)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
