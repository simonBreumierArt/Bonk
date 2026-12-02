"""High-level LOD generation entry points."""

import bpy

from .export import build_export_mesh
from .strips import create_lod1_with_strips
from .utils import (
    add_modifier_op, collection_suffix, finalize_lod_shading, main_bevels_hidden, make_active,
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


def _decimate_ratios(lod_count):
    """Same spacing as ``numpy.linspace(1/n, 1 - 1/n, n)``, converted to Decimate ratios."""
    start, stop = 1.0 / lod_count, 1.0 - 1.0 / lod_count
    step = (stop - start) / (lod_count - 1)
    return [1.0 - (start + i * step) for i in range(lod_count)]


def make_lods(collection, lod_count, crease_offset, eps, bevel_reduction, use_strips=True,
              auto_uv=True, pivot_at_cursor=True, delete_inner=False):
    """LOD0, LOD1, then LOD2..N as decimated copies of LOD1."""
    base_name = collection.name
    make_lod0(collection, auto_uv=auto_uv, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)
    bpy.ops.object.select_all(action='DESELECT')

    lod1 = make_lod1(collection, crease_offset, eps, bevel_reduction, use_strips=use_strips,
                     auto_uv=auto_uv, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)

    lod_count = max(MIN_LODS, min(lod_count, MAX_LODS))
    ratios = _decimate_ratios(lod_count)
    for level in range(2, lod_count):
        make_active(lod1, deselect_others=True)
        bpy.ops.object.duplicate()
        lod = bpy.context.active_object
        lod.name = f"{base_name}_LOD{level}"
        decimate = add_modifier_op(lod, 'DECIMATE')
        decimate.ratio = ratios[level]
        bpy.ops.object.modifier_move_to_index(modifier=decimate.name, index=0)
