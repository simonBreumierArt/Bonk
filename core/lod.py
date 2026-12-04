"""High-level LOD generation entry points."""

import bpy

from . import distance_lod
from .export import build_export_mesh
from .strips import create_lod1_with_strips
from .utils import (
    collection_suffix, finalize_lod_shading, main_bevels_hidden, make_active,
)

MIN_LODS = 2
MAX_LODS = 9


def make_lod0(collection, auto_uv=True, pivot_at_cursor=True, delete_inner=False):
    """Export-ready, triangulated copy of ``collection`` named ``<collection>_LOD0``."""
    with collection_suffix(collection, "_LOD0"):
        return build_export_mesh(collection, triangulate=True,
                                 auto_uv=auto_uv, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)


def make_lod1(collection, crease_offset, eps, bevel_reduction, use_strips=True,
              auto_uv=True, pivot_at_cursor=True, delete_inner=False):
    """``<collection>_LOD1``: main bevels removed, other bevels reduced, optional strips."""
    if use_strips:
        return create_lod1_with_strips(collection, eps=eps, crease_offset=crease_offset,
                                       bevel_reduction=bevel_reduction,
                                       auto_uv=auto_uv, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)

    with main_bevels_hidden(collection), collection_suffix(collection, "_LOD1"):
        lod1 = build_export_mesh(collection, triangulate=False, bevel_reduction=bevel_reduction,
                                 auto_uv=auto_uv, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)
        finalize_lod_shading(lod1)
    return lod1


def make_lods(collection, lod_count, crease_offset, eps, bevel_reduction, use_strips=True,
              auto_uv=True, pivot_at_cursor=True, delete_inner=False, pixel_error=1.0):
    """LOD0, LOD1, then up to ``lod_count - 1`` distance-driven LODs (see ``distance_lod``).

    Returns a one-line summary of the LODs built, with the screen size of each.
    """
    base_name = collection.name
    make_lod0(collection, auto_uv=auto_uv, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)
    bpy.ops.object.select_all(action='DESELECT')

    lod1 = make_lod1(collection, crease_offset, eps, bevel_reduction, use_strips=use_strips,
                     auto_uv=auto_uv, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)

    lod_count = max(MIN_LODS, min(lod_count, MAX_LODS))
    chain = distance_lod.build_chain(lod1, base_name, lod_count - 1, pixel_error)

    lod1.data.calc_loop_triangles()
    previous = len(lod1.data.loop_triangles)
    lines = [f"LOD1: {previous:,} tris"]
    for level, obj, tris, size in chain:
        lines.append(distance_lod.describe(level, tris, size, previous))
        previous = tris
    if len(chain) < lod_count - 2:
        lines.append(f"stopped at LOD{len(chain) + 1}: further LODs would save under "
                     f"{100 * distance_lod.MIN_GAIN:.0f}%")
    make_active(chain[-1][1] if chain else lod1, deselect_others=True)
    return " | ".join(lines)
