"""Curvature-aware decimation for sculpts: spend the polygon budget on the forms.

Blender's Decimate (collapse) already keeps vertices where removing them would change
the shape. On a sculpt, though, flat areas carry grain (stone texture, chips) that it
also tries to keep, so vertices end up spread evenly. Two passes fix that:

1. Flat areas only: vertices whose curvature, measured at a scale that ignores the
   grain, is below a threshold are decimated down to ``flat_keep``. Curved areas are
   locked (vertex group weight 0, which Decimate never collapses).
2. Everything: a normal Decimate brings the whole mesh to the target ``ratio``.

Within each pass Decimate chooses collapses as usual; the flat areas just hand most
of their budget to the curved ones. Steering a single Decimate with graded vertex
weights was tried and rejected: the weights override Decimate's own judgement and
the forms came out worse than with plain Decimate.
"""

import numpy as np

GROUP_NAME = "Bonk Flat Areas"  # 1 = flat (simplified first), 0 = curved (kept for pass 2)
FLAT_MODIFIER = "Bonk Decimate Flat"
MAIN_MODIFIER = "Bonk Decimate"


def _neighbour_sum(values, edges, count):
    """Sum of each vertex's neighbours' ``values`` (n x k array)."""
    out = np.zeros_like(values)
    for k in range(values.shape[1]):
        out[:, k] = (np.bincount(edges[:, 0], weights=values[edges[:, 1], k], minlength=count)
                     + np.bincount(edges[:, 1], weights=values[edges[:, 0], k], minlength=count))
    return out


def curvature(mesh, detail=3):
    """Per-vertex curvature in [0, 1], measured at a scale of ``detail`` rings.

    Normals are averaged with their neighbours ``detail`` times (removing detail
    smaller than that), then each edge measures how much the normal turns along it
    per unit length. Values are normalised so the most curved 5% are 1.
    """
    count = len(mesh.vertices)
    if count == 0 or len(mesh.edges) == 0:
        return np.zeros(count)
    co = np.empty(count * 3)
    mesh.vertices.foreach_get("co", co)
    co = co.reshape(count, 3)
    normals = np.empty(count * 3)
    mesh.vertex_normals.foreach_get("vector", normals)
    normals = normals.reshape(count, 3)
    edges = np.empty(len(mesh.edges) * 2, dtype=np.int64)
    mesh.edges.foreach_get("vertices", edges)
    edges = edges.reshape(-1, 2)

    for _ in range(max(0, int(detail))):
        normals = normals + _neighbour_sum(normals, edges, count)
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)

    cos = np.clip((normals[edges[:, 0]] * normals[edges[:, 1]]).sum(axis=1), -1.0, 1.0)
    lengths = np.linalg.norm(co[edges[:, 0]] - co[edges[:, 1]], axis=1)
    bend = np.arccos(cos) / np.maximum(lengths, 1e-12) * lengths.mean()  # turn per unit length

    degree = np.bincount(edges.ravel(), minlength=count)
    per_vertex = (np.bincount(edges[:, 0], weights=bend, minlength=count)
                  + np.bincount(edges[:, 1], weights=bend, minlength=count)) / np.maximum(degree, 1)
    top = np.percentile(per_vertex, 95)
    return np.clip(per_vertex / top, 0.0, 1.0) if top > 0 else np.zeros(count)


def write_mask(obj, mask, name=GROUP_NAME):
    """Vertex group ``name`` with weight 1 where ``mask`` is True, 0 elsewhere."""
    old = obj.vertex_groups.get(name)
    if old is not None:
        obj.vertex_groups.remove(old)
    group = obj.vertex_groups.new(name=name)
    group.add(np.nonzero(mask)[0].tolist(), 1.0, 'REPLACE')
    group.add(np.nonzero(~mask)[0].tolist(), 0.0, 'REPLACE')
    return group


def _decimate_modifier(obj, name):
    mod = obj.modifiers.get(name)
    if mod is None or mod.type != 'DECIMATE':
        mod = obj.modifiers.new(name, 'DECIMATE')
    mod.decimate_type = 'COLLAPSE'
    return mod


def _set_ratio(obj, ratio, flat_pass_ratio=None):
    """Split an overall ratio between the two passes.

    Pass 1 keeps ``flat_pass_ratio`` (the flat simplification). When the target keeps
    more than that, pass 1 is relaxed to the target and pass 2 does nothing, otherwise
    the result could never reach a high target.
    """
    first, second = obj.modifiers[FLAT_MODIFIER], obj.modifiers[MAIN_MODIFIER]
    if flat_pass_ratio is None:
        flat_pass_ratio = obj.get("bonk_flat_pass_ratio", first.ratio)
    obj["bonk_flat_pass_ratio"] = flat_pass_ratio
    ratio = min(1.0, max(ratio, 1e-6))
    first.ratio = max(flat_pass_ratio, ratio)
    second.ratio = min(1.0, ratio / max(first.ratio, 1e-6))


def input_triangles(obj, depsgraph):
    """Triangles in the mesh reaching the Smart Decimate modifiers (other modifiers applied)."""
    ours = [m for m in obj.modifiers if m.name in (FLAT_MODIFIER, MAIN_MODIFIER)]
    states = [m.show_viewport for m in ours]
    for m in ours:
        m.show_viewport = False
    try:
        depsgraph.update()
        mesh = obj.evaluated_get(depsgraph).data
        return sum(len(p.vertices) - 2 for p in mesh.polygons)
    finally:
        for m, state in zip(ours, states):
            m.show_viewport = state
        depsgraph.update()


def result_triangles(obj, depsgraph):
    """Triangle count of the result (game polycount; quads count as two)."""
    depsgraph.update()
    return sum(len(p.vertices) - 2 for p in obj.evaluated_get(depsgraph).data.polygons)


def smart_decimate_to_count(obj, depsgraph, target_tris, flat_keep=0.1, detail=3, threshold=0.3):
    """Like :func:`smart_decimate`, aiming at ``target_tris`` triangles in the result.

    The target is converted to a ratio with the incoming triangle count; correction
    passes then absorb Decimate's few percent of drift. Returns ``(flat_share, tris)``.
    """
    triangles = max(input_triangles(obj, depsgraph), 1)
    flat_share = smart_decimate(obj, min(1.0, target_tris / triangles), flat_keep, detail, threshold)
    return flat_share, _correct_to_triangles(obj, depsgraph, target_tris)


def _correct_to_triangles(obj, depsgraph, target_tris):
    """Adjust the overall ratio until the result is within 0.5% of ``target_tris``."""
    tris = result_triangles(obj, depsgraph)
    for _ in range(2):  # Decimate drifts a few percent
        if not tris or abs(tris - target_tris) <= target_tris * 0.005:
            break
        overall = obj.modifiers[MAIN_MODIFIER].ratio * obj.modifiers[FLAT_MODIFIER].ratio
        _set_ratio(obj, min(1.0, overall * target_tris / tris))
        tris = result_triangles(obj, depsgraph)
    return tris


def has_smart_decimate(obj):
    return (obj is not None and obj.type == 'MESH'
            and all(obj.modifiers.get(n) is not None for n in (FLAT_MODIFIER, MAIN_MODIFIER)))


def retarget(obj, depsgraph, mode, ratio, target_tris):
    """Change only the target of an existing Smart Decimate (flat areas are kept).

    Cheap enough to run live from the panel. Returns the resulting triangle count.
    """
    if mode == 'TRIS':
        triangles = max(input_triangles(obj, depsgraph), 1)
        _set_ratio(obj, min(1.0, target_tris / triangles))
        return _correct_to_triangles(obj, depsgraph, target_tris)
    _set_ratio(obj, ratio)
    return result_triangles(obj, depsgraph)


def smart_decimate(obj, ratio=0.1, flat_keep=0.1, detail=3, threshold=0.3):
    """Add (or update) the two Decimate modifiers on ``obj``. Returns the flat fraction.

    ``ratio``: overall share of faces to keep. ``flat_keep``: share kept on flat areas
    in the first pass. ``detail``: rings of smoothing before measuring curvature (higher
    ignores bigger details). ``threshold``: curvature (0-1) below which a vertex is flat.
    """
    flat = curvature(obj.data, detail) < threshold
    group = write_mask(obj, flat)
    flat_share = float(flat.mean()) if len(flat) else 0.0

    first = _decimate_modifier(obj, FLAT_MODIFIER)
    first.vertex_group = group.name
    first.vertex_group_factor = 1.0
    first.invert_vertex_group = False

    second = _decimate_modifier(obj, MAIN_MODIFIER)
    second.vertex_group = ""
    _set_ratio(obj, ratio, flat_pass_ratio=flat_share * flat_keep + (1.0 - flat_share))

    # Keep them last and in order: flat pass, then the overall pass.
    for mod in (first, second):
        obj.modifiers.move(obj.modifiers.find(mod.name), len(obj.modifiers) - 1)
    return flat_share
