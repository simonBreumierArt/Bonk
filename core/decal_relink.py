"""Relink DECALmachine decals to the DECALmachine assets of this computer.

DECALmachine identifies a decal by a random UUID, made when its library or trim sheet
is created or imported, and stores absolute texture paths. A trim sheet created on
two computers gets different UUIDs on each, and the paths contain the Windows user
folder. A file made on the other computer then has decals that Use Atlas cannot
find ("None of the enabled Atlases contain the decals") and missing textures.

A decal is matched to the local assets by what does not change between computers:
its library and name (``POM3`` / ``POM3_002`` -> ``Trims/POM3/002``), else the
``Decals|Trims/<library>/<folder>`` part of its texture paths. Then:

- the decal UUID (``uuid`` file of the folder) and, for trim decals, the trim sheet
  UUID (``data.json`` of the sheet) are written to its materials and objects;
- texture files that are missing are pointed to the same file in the local assets.

Only what differs is changed. Linked (library) data and packed images are left alone.
DECALmachine properties are read as ID properties, so this works (and does nothing
harmful) whether DECALmachine is enabled or not.
"""

import json
import os
import re

import bpy

KINDS = ("Decals", "Trims", "Atlases")
_ASSET_PART = re.compile(r"[\\/](Decals|Trims|Atlases)[\\/]([^\\/]+)[\\/](?:([^\\/]+)[\\/])?([^\\/]+)$")


def assets_path():
    """DECALmachine's assets folder (its preferences), or None without DECALmachine."""
    for name, addon in bpy.context.preferences.addons.items():
        prefs = getattr(addon, "preferences", None)
        path = getattr(prefs, "assetspath", None) if prefs is not None else None
        if path and "decalmachine" in name.lower():
            path = bpy.path.abspath(path)
            return path if os.path.isdir(path) else None
    return None


class _Assets:
    """UUIDs of the local decals and trim sheets."""

    def __init__(self, root):
        self.root = root
        self.decals = {}  # (library, folder) -> uuid
        self.sheets = {}  # trim sheet library -> uuid
        for kind in ("Decals", "Trims"):
            base = os.path.join(root, kind)
            if not os.path.isdir(base):
                continue
            for library in os.listdir(base):
                library_dir = os.path.join(base, library)
                if not os.path.isdir(library_dir):
                    continue
                if kind == "Trims":
                    uuid = _sheet_uuid(library_dir)
                    if uuid:
                        self.sheets[library] = uuid
                for folder in os.listdir(library_dir):
                    uuid = _read(os.path.join(library_dir, folder, "uuid"))
                    if uuid:
                        self.decals[(library, folder)] = uuid

    def find(self, library, name, image_paths):
        """Local (library, folder) of a decal, or None."""
        if library and name and name.startswith(library + "_"):
            key = (library, name[len(library) + 1:])
            if key in self.decals:
                return key
        for path in image_paths:
            match = _ASSET_PART.search(path)
            if match and match.group(1) != "Atlases" and match.group(3):
                key = (match.group(2), match.group(3))
                if key in self.decals:
                    return key
        return None


def _read(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def _sheet_uuid(library_dir):
    try:
        with open(os.path.join(library_dir, "data.json"), encoding="utf-8") as handle:
            return json.load(handle).get("uuid")
    except (OSError, ValueError):
        return None


def _dm(idblock):
    """DECALmachine property group of ``idblock`` (as ID properties), or None."""
    try:
        return idblock.get("DM")
    except TypeError:
        return None


def _images_of(material):
    images, seen = [], set()
    stack = [material.node_tree] if material.node_tree else []
    while stack:
        tree = stack.pop()
        if tree in seen:
            continue
        seen.add(tree)
        for node in tree.nodes:
            if node.type == 'TEX_IMAGE' and node.image is not None:
                images.append(node.image)
            elif node.type == 'GROUP' and node.node_tree is not None:
                stack.append(node.node_tree)
    return images


def _local_image_path(image, root):
    """Same file in the local assets for a missing DECALmachine texture, or None."""
    if image.library is not None or image.packed_file is not None or image.source != 'FILE':
        return None
    current = bpy.path.abspath(image.filepath)
    if os.path.isfile(current):
        return None
    match = _ASSET_PART.search(current)
    if not match:
        return None
    parts = [p for p in match.groups() if p]
    candidate = os.path.join(root, *parts)
    return candidate if os.path.isfile(candidate) else None


class Report:
    def __init__(self):
        self.decals = 0  # materials/objects given the local UUIDs
        self.images = 0  # textures pointed to the local assets
        self.unknown = set()  # decal names not found in the local assets

    @property
    def changed(self):
        return self.decals + self.images

    def __str__(self):
        if not self.changed and not self.unknown:
            return "DECALmachine decals already linked"
        parts = []
        if self.changed:
            parts.append(f"relinked {self.decals} decal item(s), {self.images} texture(s)")
        if self.unknown:
            names = sorted(self.unknown)
            more = f" +{len(names) - 5}" if len(names) > 5 else ""
            parts.append(f"not in the local DECALmachine assets: {', '.join(names[:5])}{more}")
        return "; ".join(parts)


def _fix_ids(dm, uuid, sheet_uuid):
    changed = False
    if dm.get("uuid") != uuid:
        dm["uuid"] = uuid
        changed = True
    if sheet_uuid and dm.get("trimsheetuuid") and dm.get("trimsheetuuid") != sheet_uuid:
        dm["trimsheetuuid"] = sheet_uuid
        changed = True
    return changed


def relink(dry_run=False):
    """Relink every decal of the file; returns a :class:`Report` (None without DECALmachine).

    With ``dry_run`` nothing is changed: the report says what would be.
    """
    root = assets_path()
    if root is None:
        return None
    assets = _Assets(root)
    report = Report()

    for material in bpy.data.materials:
        dm = _dm(material)
        if material.library is not None or not dm or not dm.get("isdecalmat") or not dm.get("uuid"):
            continue
        images = _images_of(material)
        key = assets.find(dm.get("decallibrary"), dm.get("decalname"),
                          [bpy.path.abspath(i.filepath) for i in images])
        if key is None:
            report.unknown.add(dm.get("decalname") or material.name)
        elif dry_run:
            report.decals += dm.get("uuid") != assets.decals[key]
        elif _fix_ids(dm, assets.decals[key], assets.sheets.get(key[0])):
            report.decals += 1

    for obj in bpy.data.objects:
        dm = _dm(obj)
        if obj.library is not None or not dm or not dm.get("isdecal") or not dm.get("uuid"):
            continue
        images = [i for slot in obj.material_slots if slot.material for i in _images_of(slot.material)]
        key = assets.find(dm.get("decallibrary"), dm.get("decalname"),
                          [bpy.path.abspath(i.filepath) for i in images])
        if key is None:
            continue  # reported through its material
        if dry_run:
            report.decals += dm.get("uuid") != assets.decals[key]
        elif _fix_ids(dm, assets.decals[key], assets.sheets.get(key[0])):
            report.decals += 1

    for image in bpy.data.images:
        path = _local_image_path(image, root)
        if path is None:
            continue
        report.images += 1
        if not dry_run:
            image.filepath = path
    return report
