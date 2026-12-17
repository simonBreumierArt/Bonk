"""High-level LOD generation entry points."""

import bpy

from . import distance_lod
from .export import build_export_mesh, clear_keep_uv
from .strips import create_lod1_with_strips
from .utils import (
    MAIN_BEVEL_PREFIX, collection_suffix, finalize_lod_shading, iter_objects_deep, main_bevels_hidden,
    make_active,
)

_WIDTH_OFFSETS = {'OFFSET', 'WIDTH', 'DEPTH'}  # PERCENT / ABSOLUTE widths are not a length

MIN_LODS = 2
MAX_LODS = 9


def make_lod0(collection, auto_uv=True, uv_scale=1.0, pivot_at_cursor=True, delete_inner=False):
    """Export-ready, triangulated copy of ``collection`` named ``<collection>_LOD0``."""
    with collection_suffix(collection, "_LOD0"):
        lod0 = build_export_mesh(collection, triangulate=True,
                                 auto_uv=auto_uv, uv_scale=uv_scale, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)
    clear_keep_uv(lod0)
    return lod0


def make_lod1(collection, crease_offset, eps, bevel_reduction, use_strips=True,
              auto_uv=True, uv_scale=1.0, pivot_at_cursor=True, delete_inner=False):
    """``<collection>_LOD1``: main bevels removed, other bevels reduced, optional strips."""
    lod1 = _make_lod1(collection, crease_offset, eps, bevel_reduction, use_strips=use_strips,
                      auto_uv=auto_uv, uv_scale=uv_scale, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)
    clear_keep_uv(lod1)
    return lod1


def _make_lod1(collection, crease_offset, eps, bevel_reduction, use_strips=True,
               auto_uv=True, uv_scale=1.0, pivot_at_cursor=True, delete_inner=False):
    """LOD1 still carrying the ID face tag ``build_chain`` needs."""
    if use_strips:
        return create_lod1_with_strips(collection, eps=eps, crease_offset=crease_offset,
                                       bevel_reduction=bevel_reduction,
                                       auto_uv=auto_uv, uv_scale=uv_scale, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)

    with main_bevels_hidden(collection), collection_suffix(collection, "_LOD1"):
        lod1 = build_export_mesh(collection, triangulate=False, bevel_reduction=bevel_reduction,
                                 auto_uv=auto_uv, uv_scale=uv_scale, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)
        finalize_lod_shading(lod1)
    return lod1


def widest_main_bevel(collection):
    """World width of the widest MainBevel LOD1 removes (0 if none), cutters left out."""
    widest = 0.0
    for obj in iter_objects_deep(collection):
        if obj.display_type in {'WIRE', 'BOUNDS'}:
            continue
        scale = max(abs(s) for s in obj.matrix_world.to_scale())
        for mod in obj.modifiers:
            if (mod.type == 'BEVEL' and mod.name.startswith(MAIN_BEVEL_PREFIX) and mod.show_viewport
                    and mod.offset_type in _WIDTH_OFFSETS):
                widest = max(widest, mod.width * scale)
    return widest


def size_of(obj):
    """Object size the LOD switch distances are given for (diagonal of the mesh bounds)."""
    return obj.dimensions.length


def make_lods(collection, lod_count, crease_offset, eps, bevel_reduction, use_strips=True,
              auto_uv=True, uv_scale=1.0, pivot_at_cursor=True, delete_inner=False, pixel_error=1.0,
              last_screen_size=distance_lod.DEFAULT_LAST_SCREEN_SIZE):
    """Exactly ``lod_count`` LODs: LOD0, LOD1, then distance-driven LODs (see ``distance_lod``).

    LOD1 is shown below the screen size at which the main bevels it removes are under
    ``pixel_error`` pixels (and its surface within ``pixel_error`` of LOD0), the last
    LOD below ``last_screen_size``; the LODs between split
    that range in even steps, so more LODs give smoother transitions rather than a
    lighter last LOD. Fewer LODs than asked are made only if one would come out empty.

    Returns ``(summary, lods, size)``: a one-line summary of the LODs built, with the
    screen size of each, the ``[(level, object, screen_size)]`` built (LOD0 first) and
    the object size the switch distances are computed from.
    """
    base_name = collection.name
    main_bevel = widest_main_bevel(collection)  # before LOD1 hides them
    lod0 = make_lod0(collection, auto_uv=auto_uv, uv_scale=uv_scale, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)
    bpy.ops.object.select_all(action='DESELECT')

    lod1 = _make_lod1(collection, crease_offset, eps, bevel_reduction, use_strips=use_strips,
                      auto_uv=auto_uv, uv_scale=uv_scale, pivot_at_cursor=pivot_at_cursor, delete_inner=delete_inner)

    lod_count = max(MIN_LODS, min(lod_count, MAX_LODS))
    lod1_screen = distance_lod.lod1_screen_size(lod0, lod1, pixel_error, main_bevel)
    sizes = distance_lod.screen_sizes(lod_count, lod1_screen, last_screen_size)
    chain = distance_lod.build_chain(lod1, base_name, sizes, pixel_error)
    # After the chain: Decimate does worse on a welded mesh, the LODs come out heavier.
    welded = distance_lod.weld_lod1(lod0, lod1, lod1_screen, pixel_error, main_bevel)
    for obj in [lod1] + [obj for _level, obj, _tris, _size, _screen in chain]:
        clear_keep_uv(obj)

    lod1.data.calc_loop_triangles()
    previous = len(lod1.data.loop_triangles)
    lines = [f"LOD1: {100 * sizes[1]:.3g}% screen (~{distance_lod.switch_distance(sizes[1], size_of(lod1)):.0f} m), "
             f"{previous:,} tris" + (f" (welded: -{welded:,})" if welded else "")]
    for level, obj, tris, size, screen in chain:
        lines.append(distance_lod.describe(level, screen, tris, size, previous))
        previous = tris
    if len(chain) < lod_count - 2:
        lines.append(f"LOD{len(chain) + 2} would be empty: {len(chain) + 2} LODs made")
    make_active(chain[-1][1] if chain else lod1, deselect_others=True)
    lods = ([(0, lod0, sizes[0]), (1, lod1, sizes[1])]
            + [(level, obj, screen) for level, obj, _tris, _size, screen in chain])
    return " | ".join(lines), lods, size_of(lod1)
