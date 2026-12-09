"""Bonk - modeling and LOD export helpers.

Layout:
    properties.py  scene settings (PropertyGroup)
    operators.py   operators, thin wrappers around ``core``
    ui.py          sidebar panel
    density_overlay.py  viewport overlay (triangle density)
    lod_preview.py  "LOD" workspace showing every LOD after Make LODs
    core/          backend logic, no Blender class definitions
"""

if "bpy" in locals():
    # Script reload (F3 > Reload Scripts): reload submodules, dependencies first.
    import importlib
    for _module in (
        core.utils, core.uv, core.crevice, core.instances, core.decal_relink, core.export, core.slash, core.strips, core.distance_lod, core.lod,
        core.modeling, core.id_materials, core.curve,
        core.unbevel, core.rotation, core.collection_colors, core.text_decal,
        core.view_normals, core.smart_decimate, core.tube_simplify,
        core.auto_seams, core.decal_atlas, core.intersection_patch,
        properties, lod_preview, operators, ui, density_overlay,
    ):
        importlib.reload(_module)

import bpy  # noqa: E402,F401  (also the reload sentinel checked above)

from . import core, density_overlay, lod_preview, operators, properties, ui  # noqa: E402

_modules = (properties, operators, ui, density_overlay, lod_preview)


def register():
    for module in _modules:
        module.register()


def unregister():
    for module in reversed(_modules):
        module.unregister()
