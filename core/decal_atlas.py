"""Apply Decals: DECALmachine "Use Atlas" per decal, then the game's atlas material.

For every selected DECALmachine decal:

1. Its atlas is found from its name (decal objects are named after their library:
   ``POM2_008``, ``Dirt_Trim_006.002_projected``...), the longest atlas name wins so
   ``Dirt_Trim`` beats ``Dirt``. The decal material name is the fallback.
2. DECALmachine's Use Atlas is run with only that atlas enabled: UVs fitted to the
   atlas, pre-atlas materials stored on the decal. Decals it does not contain (Use
   Atlas matches decals by UUID: the POM1 trim sheet does not hold the UUIDs of the
   POM1 decals, POM1_Atlas does) get a second pass with the atlases the user has
   enabled, which is what clicking Use Atlas does. The user's atlas toggles are
   restored afterwards. Decals already atlased are not atlased twice.
3. The slots Use Atlas filled get the ``*_id`` material named after the decal's
   atlas, taken from the file, else appended from an asset library, else created
   empty.

The LOD operators run it on the decals of the collection before building
(``apply_collection_decals``), so no decal goes into a LOD unatlased.
"""

import os

import bpy

from .utils import BonkError, export_objects

ATLAS_MATERIALS = {
    "POM1": "POM_Decals_01_id",
    "POM2": "POM_Decals_02_id",
    "POM3": "POM_Decals_03_id",
    "Signaletique_01": "Signaletique_01_id",
    "Signaletique_02": "Signaletique_02_id",
    "StateSecret": "StateSecret_id",
    "Dirt_Trim": "Dirt_Trim_id",
}


def apply_decals(context, objects):
    """Atlas the decals among ``objects`` (the Apply Decals button); returns a report."""
    atlases = _dm_atlases()
    decals = [o for o in objects if o.type == 'MESH' and o.DM.isdecal]
    if not decals:
        raise BonkError("Select DECALmachine decals")
    result = _apply(context, atlases, decals)
    report = f"{result.done} decal(s) applied" + result.issues()
    if not result.done:
        raise BonkError(report)
    return report


def apply_collection_decals(context, collection):
    """Apply Decals on the visible, local decals a LOD of ``collection`` is built from.

    Those are its own and the ones parented to its objects (``utils.export_objects``).

    Never raises: without DECALmachine, or with no decal, it does nothing. Returns a
    short report when decals were atlased or could not be, else an empty string.
    """
    if not hasattr(bpy.types.Object, "DM"):
        return ""
    try:
        atlases = _dm_atlases()
    except BonkError:
        return ""
    decals = [o for o in export_objects(collection)
              if o.type == 'MESH' and o.DM.isdecal and o.library is None and o.visible_get()]
    if not decals:
        return ""
    result = _apply(context, atlases, decals)
    issues = result.issues()
    if not result.atlased and not issues:
        return ""
    return f"decals: {result.atlased} atlased" + issues


class _Result:
    def __init__(self):
        self.done = 0  # decals given their _id material
        self.atlased = 0  # of which atlased by this call
        self.fallback, self.failed, self.unknown = [], [], []

    def issues(self):
        text = ""
        if self.fallback:
            text += f" | not in their trim sheet, atlased like Use Atlas does: {_names(self.fallback)}"
        if self.failed:
            text += f" | not found in any enabled atlas: {_names(self.failed)}"
        if self.unknown:
            text += f" | no atlas recognised: {_names(self.unknown)}"
        return text


def _apply(context, atlases, decals):
    result = _Result()
    groups = {}
    for decal in decals:
        atlas = _atlas_of(decal)
        if atlas is None:
            result.unknown.append(decal.name)
        else:
            groups.setdefault(atlas, []).append(decal)

    view_layer = context.view_layer
    selected = [o for o in view_layer.objects if o.select_get()]
    active = view_layer.objects.active
    user_enabled = [name for name, atlas in atlases.items() if atlas.isenabled]
    try:
        for atlas, group in groups.items():
            fresh = [d for d in group if not d.DM.preatlasmats]
            _use_atlas(context, atlases, [atlas], fresh)
            missing = [d for d in group if not d.DM.preatlasmats]
            _use_atlas(context, atlases, user_enabled, missing)
            result.fallback += [d.name for d in missing if d.DM.preatlasmats]
            result.atlased += sum(1 for d in fresh if d.DM.preatlasmats)
            material = get_material(ATLAS_MATERIALS[atlas])
            for decal in group:
                if not decal.DM.preatlasmats:  # in no enabled atlas
                    result.failed.append(decal.name)
                    continue
                for premat in decal.DM.preatlasmats:
                    decal.material_slots[premat.material_index].material = material
                result.done += 1
    finally:
        for obj in view_layer.objects:
            obj.select_set(obj in selected)
        view_layer.objects.active = active
    return result


def _names(names, limit=5):
    return ", ".join(names[:limit]) + (f" (+{len(names) - limit})" if len(names) > limit else "")


# ---------------------------------------------------------------------------
# DECALmachine
# ---------------------------------------------------------------------------

def _dm_atlases():
    """DECALmachine's atlas list (``name -> atlas``), from its preferences."""
    if not hasattr(bpy.types.Object, "DM") or not hasattr(bpy.types, "MACHIN3_OT_use_atlas"):
        raise BonkError("DECALmachine is not enabled")
    for name, addon in bpy.context.preferences.addons.items():
        if name.split(".")[-1] == "DECALmachine":
            return {atlas.name: atlas for atlas in addon.preferences.atlasesCOL}
    raise BonkError("DECALmachine preferences not found")


def _atlas_of(decal):
    """Longest atlas name the decal name starts with; else found in its decal materials."""
    candidates = [decal.name]
    candidates += [p.name.lstrip(".") for p in decal.DM.preatlasmats]
    candidates += [s.material.name.lstrip(".") for s in decal.material_slots if s.material]
    for text in candidates:
        matches = [a for a in ATLAS_MATERIALS if text.startswith(a)]
        if matches:
            return max(matches, key=len)
    return None


def _use_atlas(context, atlases, atlas_names, decals):
    """Run DECALmachine's Use Atlas on ``decals`` with only ``atlas_names`` enabled."""
    if not decals or not any(name in atlases for name in atlas_names):
        return
    enabled = {name: atlas.isenabled for name, atlas in atlases.items()}
    try:
        for name, atlas in atlases.items():
            atlas.isenabled = name in atlas_names
        for obj in context.view_layer.objects:
            obj.select_set(obj in decals)
        context.view_layer.objects.active = decals[0]
        bpy.ops.machin3.use_atlas()
    finally:
        for name, atlas in atlases.items():
            atlas.isenabled = enabled[name]


# ---------------------------------------------------------------------------
# Materials
# ---------------------------------------------------------------------------

def get_material(name):
    """``name`` from this file, else appended from an asset library, else a new one."""
    material = bpy.data.materials.get(name)
    if material is None:
        material = _append_from_libraries(name)
    if material is None:
        material = bpy.data.materials.new(name)
    return material


def _library_files():
    for library in bpy.context.preferences.filepaths.asset_libraries:
        root = bpy.path.abspath(library.path)
        for folder, _dirs, files in os.walk(root):
            for file in sorted(files):
                if file.endswith(".blend"):
                    yield os.path.join(folder, file)


def _append_from_libraries(name):
    """Append material ``name`` from the asset libraries: assets first, then any."""
    files = list(_library_files())
    for assets_only in (True, False):
        for path in files:
            try:
                with bpy.data.libraries.load(path, assets_only=assets_only) as (source, target):
                    if name not in source.materials:
                        continue
                    target.materials = [name]
            except (OSError, RuntimeError):  # unreadable or newer-version file
                continue
            material = target.materials[0] if target.materials else None
            if material is not None:
                material.asset_clear()  # a local copy, not a second asset
                return material
    return None
