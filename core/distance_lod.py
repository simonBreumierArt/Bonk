"""Distance-driven LODs: each LOD removes only what is too small to be seen.

LOD ``k`` (k >= 1) is meant to be shown once the object covers at most its screen
size of the screen height (``screen_sizes``). At that size one pixel of a
``REFERENCE_HEIGHT`` screen is ``size / (screen_size * REFERENCE_HEIGHT)`` world units,
which times the pixel tolerance gives the error budget of the LOD.

LOD1 removes the main bevels (and adds strips): it is meant to switch in once the
main bevels are too small to be seen, i.e. once the widest one is under the pixel
tolerance on screen. Its surface deviation from LOD0 (strips, reduced bevels) must be
within the tolerance too (``lod1_screen_size``): the switch is the smaller of the two.
The deviation alone is not enough: removing a bevel barely moves the surface but
changes the edge highlight, which is what a LOD1 switch shows. Big assets with thin
main bevels can switch above 100% of the screen height. The last LOD is
shown below the user's last screen size, and the LODs between are spaced evenly from
LOD1 to the last (same ratio from one to the next). The range does not depend on the
number of LODs: more LODs make smaller steps, so each one changes less.

Every LOD from 2 on is built from LOD1 (strips included) and measured against it,
so deliberate LOD1 changes (crevices replaced by strips) cost nothing, and errors
never pile up along the chain:

1. Loose parts smaller than ``SMALL_PART`` budgets are deleted whole; decal islands
   (strips, text, POM decals: recognised by material) when thinner than
   ``THIN_DECAL`` budgets. Decimate would only turn them into blobs.
2. The rest of the body is decimated, cut open along its material borders (welded
   back after) so they stay where they are. Decals (strips included) and faces with an ID
   material (``export.KEEP_UV_ATTRIBUTE``: trim sheet and atlas UVs) are left out of
   it and copied back untouched: collapsing them drags their UVs and stretches the
   texture, which the measurement below cannot see. Where such faces were attached to
   the body, the decimated body is welded back onto them. (No
   feature protection on the body: on a cut
   hard-surface mesh nearly every vertex is on a sharp edge, material border or
   UV seam; the measurement below is what keeps the shape.)
3. The lowest triangle count whose deviation from LOD1 stays within the budget is
   found by bisection. Deviation is measured both ways on surface samples, and the
   shading is checked too: a sample whose surface normal turned more than
   ``NORMAL_LIMIT`` (or flipped) counts against the result. So are materials: a
   sample with no surface of its own material within the budget (both ways) is a
   colour change, e.g. a thin painted band between two flush panels collapsed away,
   which moves the surface by nothing.
4. Welding close vertices (a fraction of the budget) is tried after the decimation
   and kept when it saves triangles and passes the same measure.
5. Normals are rebuilt: sharp edges re-marked by angle (decimation leaves stale
   sharp flags on merged edges) and a Weighted Normal modifier, so large faces drive
   the shading instead of the thin triangles decimation leaves behind.

Every requested LOD is built, even when it saves little over the previous one (the
summary flags those under ``MIN_GAIN``). Small-part removal always keeps the largest
part, so a LOD cannot come out empty; if one still did, it is not created, nor any
after it (their budgets are only larger).
"""

import math

import bmesh
import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

from .export import KEEP_UV_ATTRIBUTE

REFERENCE_HEIGHT = 1080  # screen height (px) the pixel tolerance refers to
REPORT_FOV = math.radians(60.0)  # vertical FOV used for the distance hints only
DECAL_MATERIAL_PREFIXES = ("POM_Decals", "StateSecret")

SMALL_PART = 2.0  # loose parts below this many budgets (bounding diagonal) are deleted
THIN_DECAL = 2.0  # decal islands thinner than this many budgets are deleted
SHARP_ANGLE = math.radians(30.0)

SAMPLES = 20000
NORMAL_LIMIT = math.radians(30.0)
NORMAL_SHARE = 0.02  # share of visible samples allowed beyond NORMAL_LIMIT at LOD2 (x4 per level)
MAX_NORMAL_SHARE = 0.35
FLIP_SHARE = 0.002  # share of visible samples allowed flipped at LOD2 (x4 per level)
MAX_FLIP_SHARE = 0.03
MATERIAL_SHARE = 0.002  # share of samples allowed to change material at LOD2 (x4 per level)
MAX_MATERIAL_SHARE = 0.03
SEARCH_STEPS = 7
MIN_RATIO = 0.002
MIN_GAIN = 0.15  # LODs saving less than this share of the previous one are flagged
DEFAULT_LAST_SCREEN_SIZE = 0.125
MIN_SCREEN_SIZE = 0.005
# Screen sizes go above 1.0 (Unreal too): a big asset fills the screen long before the
# camera reaches it, and LOD1 can be within the pixel error well inside that distance.
MAX_SCREEN_SIZE = 10.0
LAST_TO_LOD1 = 0.25  # when LOD1 switches below the last screen size, the last LOD is at this share of it
REFERENCE_SCREEN_SIZE = 0.25  # the shading shares below are given for a LOD shown at this size

DEBUG = False

SCREEN_SIZE_KEY = "bonk_lod_screen_size"
ERROR_KEY = "bonk_lod_error"
MATERIAL_BORDER_KEY = "bonk_material_border"  # vertex tag while the borders are cut open
WELD_STEPS = (0.5, 0.25, 0.1)  # budgets: weld distances tried on a decimated LOD, largest first
LOD1_WELD_STEPS = (1.0, 0.5, 0.25, 0.1)  # the same for LOD1 (not decimated: more room)
WELD_TOLERANCE = 0.5  # budgets: material border vertices this close are merged back (Decimate
#                        moves open-border vertices a little: up to about half a budget)


def screen_sizes(lod_count, lod1, last=DEFAULT_LAST_SCREEN_SIZE):
    """Screen size (share of the screen height) each LOD is shown below, LOD0 first.

    LOD0 is 1.0, or LOD1's size when LOD1 switches above it (LOD0 is only seen closer
    than that; the preview shows it from there), LOD1 ``lod1`` (see
    ``lod1_screen_size``, can be above 1.0 for big assets), the last
    LOD ``last``, and the ones between are a geometric progression from LOD1 to the
    last. When LOD1 already switches below ``last``, the range goes on from LOD1 down
    to ``LAST_TO_LOD1`` of it instead.
    """
    lod1 = min(max(lod1, MIN_SCREEN_SIZE), MAX_SCREEN_SIZE)
    last = max(last, MIN_SCREEN_SIZE * LAST_TO_LOD1)
    if last >= lod1:
        last = lod1 * LAST_TO_LOD1
    sizes = [max(1.0, lod1)]
    if lod_count >= 2:
        sizes.append(lod1)
    steps = lod_count - 2
    for k in range(1, steps + 1):
        sizes.append(lod1 * (last / lod1) ** (k / steps))
    return sizes


def error_budget(screen_size, object_size, pixel_error):
    return pixel_error * object_size / (screen_size * REFERENCE_HEIGHT)


def switch_distance(screen_size, object_size, fov=REPORT_FOV):
    """Distance at which the object covers ``screen_size`` of the screen height."""
    return object_size / (screen_size * 2.0 * math.tan(fov * 0.5))


# ---------------------------------------------------------------------------
# Mesh data
# ---------------------------------------------------------------------------

def _arrays(mesh):
    """Vertex positions, triangles (vertex indices) and triangle material indices."""
    mesh.calc_loop_triangles()
    co = np.empty(len(mesh.vertices) * 3, dtype=np.float64)
    mesh.vertices.foreach_get("co", co)
    tris = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int64)
    mesh.loop_triangles.foreach_get("vertices", tris)
    mat = np.empty(len(mesh.loop_triangles), dtype=np.int64)
    mesh.loop_triangles.foreach_get("material_index", mat)
    return co.reshape(-1, 3), tris.reshape(-1, 3), mat


def _decal_slots(obj):
    return {i for i, slot in enumerate(obj.material_slots)
            if slot.material is not None and slot.material.name.startswith(DECAL_MATERIAL_PREFIXES)}


def _islands(edges, count):
    """Connected-component label of every vertex (label propagation + pointer jumping)."""
    labels = np.arange(count)
    if len(edges) == 0:
        return labels
    a, b = edges[:, 0], edges[:, 1]
    while True:
        old = labels.copy()
        la, lb = labels[a], labels[b]
        low = np.minimum(la, lb)
        np.minimum.at(labels, la, low)
        np.minimum.at(labels, lb, low)
        while True:
            jumped = labels[labels]
            if np.array_equal(jumped, labels):
                break
            labels = jumped
        if np.array_equal(labels, old):
            return labels


def _keep_uv_faces(mesh):
    """Boolean per face: tagged ``KEEP_UV_ATTRIBUTE`` (ID material)."""
    attribute = mesh.attributes.get(KEEP_UV_ATTRIBUTE)
    if attribute is None or attribute.domain != 'FACE':
        return np.zeros(len(mesh.polygons), dtype=bool)
    faces = np.empty(len(mesh.polygons), dtype=np.int8)
    attribute.data.foreach_get("value", faces)
    return faces != 0


def _first_vertices(mesh):
    """Index of the first vertex of every face."""
    starts = np.empty(len(mesh.polygons), dtype=np.int64)
    mesh.polygons.foreach_get("loop_start", starts)
    loop_verts = np.empty(len(mesh.loops), dtype=np.int64)
    mesh.loops.foreach_get("vertex_index", loop_verts)
    return loop_verts[starts] if len(starts) else starts


class _Parts:
    """Loose parts of a mesh, with what is needed to decide which ones to drop."""

    def __init__(self, mesh, decal_slots):
        co, tris, mat = _arrays(mesh)
        edges = np.empty(len(mesh.edges) * 2, dtype=np.int64)
        mesh.edges.foreach_get("vertices", edges)
        edges = edges.reshape(-1, 2)

        _, self.vertex_part = np.unique(_islands(edges, len(co)), return_inverse=True)
        count = self.vertex_part.max() + 1 if len(co) else 0

        lo = np.full((count, 3), np.inf)
        hi = np.full((count, 3), -np.inf)
        for axis in range(3):
            np.minimum.at(lo[:, axis], self.vertex_part, co[:, axis])
            np.maximum.at(hi[:, axis], self.vertex_part, co[:, axis])
        self.diagonal = np.linalg.norm(hi - lo, axis=1)

        area = 0.5 * np.linalg.norm(np.cross(co[tris[:, 1]] - co[tris[:, 0]],
                                             co[tris[:, 2]] - co[tris[:, 0]]), axis=1)
        tri_part = self.vertex_part[tris[:, 0]]
        is_decal = np.isin(mat, list(decal_slots)) if decal_slots else np.zeros(len(mat), bool)
        part_area = np.bincount(tri_part, weights=area, minlength=count)
        decal_area = np.bincount(tri_part, weights=area * is_decal, minlength=count)
        self.decal = decal_area > 0.5 * np.maximum(part_area, 1e-30)

        # Faces kept as they are: ID material faces (their own, not their whole part)
        self.face_part = self.vertex_part[_first_vertices(mesh)]
        self.face_keep = _keep_uv_faces(mesh)

        # Width of a strip-like island: area / half its outline. The outline is taken
        # with coincident vertices welded, so UV splits inside a strip do not count.
        size = float(np.linalg.norm(co.max(axis=0) - co.min(axis=0))) if len(co) else 0.0
        _, position = np.unique(np.round(co / max(size * 1e-6, 1e-12)).astype(np.int64),
                                axis=0, return_inverse=True)
        position = position.ravel()
        loop_edges = np.empty(len(mesh.loops), dtype=np.int64)
        mesh.loops.foreach_get("edge_index", loop_edges)
        face_count = np.bincount(loop_edges, minlength=len(edges))
        welded = np.sort(position[edges], axis=1)
        _, key = np.unique(welded, axis=0, return_inverse=True)
        key = key.ravel()
        boundary = (np.bincount(key, weights=face_count)[key] == 1) & (welded[:, 0] != welded[:, 1])
        first = np.zeros(len(key), dtype=bool)
        first[np.unique(key, return_index=True)[1]] = True  # count each welded edge once
        edge_len = np.linalg.norm(co[edges[:, 0]] - co[edges[:, 1]], axis=1)
        border = np.bincount(self.vertex_part[edges[:, 0]], weights=edge_len * (boundary & first),
                             minlength=count)
        self.width = np.where(border > 0, 2.0 * part_area / np.maximum(border, 1e-30), self.diagonal)
        self.object_size = size

    def removed(self, budget):
        """Boolean mask of the parts too small to be seen with ``budget``."""
        small = self.diagonal < SMALL_PART * budget
        thin = self.decal & (self.width < THIN_DECAL * budget)
        removed = small | thin
        if len(removed) and removed.all():
            # Never empty a LOD: keep the largest part (a body rather than a decal).
            size = np.where(self.decal, -1.0, 0.0) + self.diagonal / max(self.diagonal.max(), 1e-30)
            removed[np.argmax(size)] = False
        return removed


def _mesh_of_faces(source, name, keep):
    """Copy of ``source`` with only the faces of the mask ``keep`` (and their edges, vertices)."""
    mesh = source.copy()
    mesh.name = name
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bm.faces.ensure_lookup_table()
    drop = [bm.faces[i] for i in np.nonzero(~keep)[0]]
    if drop:
        bmesh.ops.delete(bm, geom=drop, context='FACES')
    loose = [v for v in bm.verts if not v.link_faces]
    if loose:
        bmesh.ops.delete(bm, geom=loose, context='VERTS')
    bm.to_mesh(mesh)
    bm.free()
    return mesh


def _split_material_borders(mesh):
    """Cut ``mesh`` open along its material borders, tagging the vertices on them.

    Collapse decimation does not see materials: on a flat surface it slides a border
    across a face for free, so a thin painted band between two flush panels vanishes.
    Open borders are kept by Decimate (it can only drop vertices in line on them), so
    cutting the borders open keeps every material where it was. ``_weld_material_borders``
    closes them again after decimation.
    """
    bm = bmesh.new()
    bm.from_mesh(mesh)
    border = [e for e in bm.edges if len(e.link_faces) == 2
              and e.link_faces[0].material_index != e.link_faces[1].material_index]
    if border:
        tag = bm.verts.layers.float.new(MATERIAL_BORDER_KEY)
        for e in border:
            for v in e.verts:
                v[tag] = 1.0
        bmesh.ops.split_edges(bm, edges=border)
    bm.to_mesh(mesh)
    bm.free()
    return bool(border)


def _weld_material_borders(mesh, tolerance):
    """Close the borders opened by ``_split_material_borders`` after decimation.

    Both sides were decimated on their own, so a vertex kept on one side may have been
    dropped on the other: coincident vertices are merged, then every tagged vertex left
    on an open edge of the other side (a T-junction, a crack of zero width that
    still shows pixels) is inserted into that edge and merged too.
    """
    layer = mesh.attributes.get(MATERIAL_BORDER_KEY)
    if layer is None:
        return
    bm = bmesh.new()
    bm.from_mesh(mesh)
    tag = bm.verts.layers.float.get(MATERIAL_BORDER_KEY)

    def open_tagged():
        return [v for v in bm.verts if v.is_valid and v[tag] > 0.5 and any(e.is_boundary for e in v.link_edges)]

    bmesh.ops.remove_doubles(bm, verts=open_tagged(), dist=tolerance)
    verts = open_tagged()
    if verts:
        tree = KDTree(len(verts))
        for i, v in enumerate(verts):
            tree.insert(v.co, i)
        tree.balance()
        splits = []  # (edge, [(factor, vertex)])
        for e in [e for e in bm.edges if e.is_boundary]:
            a, b = e.verts[0].co, e.verts[1].co
            axis = b - a
            length = axis.length
            if length <= 2.0 * tolerance:
                continue
            axis /= length
            inside = []
            for co, i, _d in tree.find_range((a + b) * 0.5, length * 0.5 + tolerance):
                v = verts[i]
                if v in e.verts:
                    continue
                t = (co - a).dot(axis)
                if tolerance < t < length - tolerance and (a + axis * t - co).length <= tolerance:
                    inside.append((t / length, v))
            if inside:
                splits.append((e, sorted(inside, key=lambda item: item[0])))
        targets = {}
        for e, inside in splits:
            start, end = e.verts
            done = 0.0
            for factor, v in inside:
                # Cut what is left of the edge (``start`` to ``end``): rescale the factor.
                _e, new = bmesh.utils.edge_split(e, start, (factor - done) / (1.0 - done))
                new.co = v.co
                targets[new] = v
                e = next(x for x in new.link_edges if end in x.verts)
                start, done = new, factor
        if targets:
            bmesh.ops.weld_verts(bm, targetmap=targets)
    bm.to_mesh(mesh)
    bm.free()
    mesh.attributes.remove(mesh.attributes[MATERIAL_BORDER_KEY])


# ---------------------------------------------------------------------------
# Measuring
# ---------------------------------------------------------------------------

def _sample(co, tris, count, rng):
    """Area-weighted random points on the triangles: points, triangle normals, triangle indices."""
    a, b, c = co[tris[:, 0]], co[tris[:, 1]], co[tris[:, 2]]
    cross = np.cross(b - a, c - a)
    double_area = np.linalg.norm(cross, axis=1)
    total = double_area.sum()
    if total <= 0:
        return np.empty((0, 3)), np.empty((0, 3)), np.empty(0, dtype=np.int64)
    pick = rng.choice(len(tris), size=count, p=double_area / total)
    r1, r2 = rng.random(count), rng.random(count)
    s = np.sqrt(r1)
    points = ((1 - s)[:, None] * a[pick] + (s * (1 - r2))[:, None] * b[pick]
              + (s * r2)[:, None] * c[pick])
    normals = cross[pick] / np.maximum(double_area[pick], 1e-30)[:, None]
    return points, normals, pick


def _tree(co, tris):
    return BVHTree.FromPolygons(co.tolist(), tris.tolist(), all_triangles=True)


def _material_trees(co, tris, mat):
    """One BVH per material index."""
    return {m: _tree(co, tris[mat == m]) for m in np.unique(mat).tolist()}


def _material_faults(points, mats, trees, budget):
    """Per sample: True when no surface of its material is within ``budget``."""
    out = np.ones(len(points), dtype=bool)
    for m in np.unique(mats).tolist():
        tree = trees.get(m)
        if tree is None:
            continue  # material gone: every one of its samples is a fault
        rows = np.flatnonzero(mats == m)
        for i, p in zip(rows.tolist(), points[rows].tolist()):
            hit = tree.find_nearest(p, budget)
            out[i] = hit[0] is None
    return out


class _Reference:
    """Surface samples of the reference (LOD1 body, small parts removed) and its BVH.

    The shading test only uses samples that can be seen (inner and contact faces of
    overlapping pieces move around when decimated, but nobody sees them) and that
    already pass it on the reference. The material test uses the visible ones.
    """

    def __init__(self, co, tris, mat, rng, budget):
        self.points, self.normals, pick = _sample(co, tris, SAMPLES, rng)
        self.mats = mat[pick]
        self.tree = _tree(co, tris)
        self.material_trees = _material_trees(co, tris, mat)
        self.rng = rng
        self.visible = _visible(self.points, self.normals, self.tree, budget * 1e-2)
        self.valid = self.visible & (_normal_faults(self.points, self.normals, self.tree, budget) == OK)


def _tilted(normal, count=8, tilt=math.radians(50.0)):
    """``normal`` and ``count`` directions tilted ``tilt`` away from it, around it."""
    helper = Vector((1.0, 0.0, 0.0)) if abs(normal.x) < 0.9 else Vector((0.0, 1.0, 0.0))
    u = normal.cross(helper).normalized()
    v = normal.cross(u)
    out = [normal]
    for i in range(count):
        a = 2.0 * math.pi * i / count
        out.append(normal * math.cos(tilt) + (u * math.cos(a) + v * math.sin(a)) * math.sin(tilt))
    return out


def _visible(points, normals, tree, offset):
    """Samples from which the sky can be seen along the normal or a tilted direction."""
    out = np.zeros(len(points), dtype=bool)
    for i, (p, n) in enumerate(zip(points.tolist(), normals.tolist())):
        n = Vector(n)
        origin = Vector(p) + n * offset
        for d in _tilted(n):
            if tree.ray_cast(origin, d)[0] is None:
                out[i] = True
                break
    return out


def _distances(points, tree):
    out = np.empty(len(points))
    for i, p in enumerate(points.tolist()):
        hit = tree.find_nearest(p)
        out[i] = hit[3] if hit[0] is not None else np.inf
    return out


OK, TURNED, FLIPPED = 0, 1, 2


def _normal_faults(points, normals, tree, budget):
    """Per sample: ``OK``, ``TURNED`` (beyond ``NORMAL_LIMIT``) or ``FLIPPED``.

    The surface is found by a ray along the sample normal, from one budget outside to
    one budget inside: the face really seen at that point. A miss (surface moved by
    more than the budget) is left to the distance test.
    """
    limit = math.cos(NORMAL_LIMIT)
    out = np.zeros(len(points), dtype=np.int8)
    for i, (p, n) in enumerate(zip(points.tolist(), normals.tolist())):
        n = Vector(n)
        hit = tree.ray_cast(Vector(p) + n * budget, -n, 2.0 * budget)
        if hit[0] is None:
            continue
        dot = hit[1].dot(n)
        if dot < 0.0:
            out[i] = FLIPPED
        elif dot < limit:
            out[i] = TURNED
    return out


def _acceptable(reference, co, tris, mat, budget, normal_share, flip_share, material_share):
    if len(tris) == 0:
        return False
    tree = _tree(co, tris)
    back, _n, back_pick = _sample(co, tris, SAMPLES, reference.rng)
    dist = np.concatenate([_distances(reference.points, tree), _distances(back, reference.tree)])
    p95, p99 = np.percentile(dist, 95), np.percentile(dist, 99)
    faults = _normal_faults(reference.points[reference.valid], reference.normals[reference.valid], tree, budget)
    count = max(len(faults), 1)
    turned, flipped = np.count_nonzero(faults == TURNED) / count, np.count_nonzero(faults == FLIPPED) / count
    if p95 > budget or p99 > 2.0 * budget or turned > normal_share or flipped > flip_share:
        if DEBUG:
            print(f"  tris {len(tris)}: p95 {p95 / budget:.2f} p99 {p99 / budget:.2f} budgets, "
                  f"turned {turned:.3f} flipped {flipped:.4f}")
        return False
    # Materials last (the costliest test, often not reached): lost both ways, so a
    # band that vanished and a panel that grew over its neighbour both count.
    visible = reference.visible
    lost = _material_faults(reference.points[visible], reference.mats[visible],
                            _material_trees(co, tris, mat), budget)
    grown = _material_faults(back, mat[back_pick], reference.material_trees, budget)
    changed = max(np.count_nonzero(lost) / max(len(lost), 1), np.count_nonzero(grown) / max(len(grown), 1))
    if DEBUG:
        print(f"  tris {len(tris)}: p95 {p95 / budget:.2f} p99 {p99 / budget:.2f} budgets, "
              f"turned {turned:.3f} flipped {flipped:.4f} material {changed:.4f}")
    return changed <= material_share


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

def _evaluated_arrays(obj):
    depsgraph = bpy.context.evaluated_depsgraph_get()
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        return _arrays(mesh)
    finally:
        evaluated.to_mesh_clear()


def _finalize_normals(obj):
    """Sharp edges by angle, smooth shading, area-weighted normals, triangulated export."""
    mesh = obj.data
    mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
    mesh.set_sharp_from_angle(angle=SHARP_ANGLE)
    weighted = obj.modifiers.new("WeightedNormal", 'WEIGHTED_NORMAL')
    weighted.mode = 'FACE_AREA'
    weighted.keep_sharp = True
    triangulate = obj.modifiers.new("Triangulate", 'TRIANGULATE')
    triangulate.keep_custom_normals = True


def _join(mesh, other, weld_distance=0.0):
    """Append the geometry of ``other`` to ``mesh`` (same material slots).

    With ``weld_distance``, every open-border vertex of ``mesh`` that close to an
    open-border vertex of ``other`` is merged into it: ``other`` (kept faces) does not
    move, the decimated body closes onto it.
    """
    bm = bmesh.new()
    bm.from_mesh(mesh)
    body_count = len(bm.verts)
    bm.from_mesh(other)
    if weld_distance > 0:
        bm.verts.ensure_lookup_table()
        on_border = [any(e.is_boundary for e in v.link_edges) for v in bm.verts]
        kept = [v for v in bm.verts[body_count:] if on_border[v.index]]
        if kept:
            tree = KDTree(len(kept))
            for i, v in enumerate(kept):
                tree.insert(v.co, i)
            tree.balance()
            targets = {}
            for v in bm.verts[:body_count]:
                if on_border[v.index]:
                    _co, i, distance = tree.find(v.co)
                    if i is not None and distance <= weld_distance:
                        targets[v] = kept[i]
            if targets:
                bmesh.ops.weld_verts(bm, targetmap=targets)
    bm.to_mesh(mesh)
    bm.free()


def _welded(mesh, distance, faces=None):
    """Copy of ``mesh`` with vertices closer than ``distance`` merged (degenerate faces gone).

    ``faces``: boolean mask; only vertices whose faces are all in it are merged.
    """
    out = mesh.copy()
    bm = bmesh.new()
    bm.from_mesh(out)
    verts = list(bm.verts)
    if faces is not None:
        verts = [v for v in verts if v.link_faces and all(faces[f.index] for f in v.link_faces)]
    bmesh.ops.remove_doubles(bm, verts=verts, dist=distance)
    bmesh.ops.dissolve_degenerate(bm, edges=bm.edges, dist=distance * 1e-2)
    bm.to_mesh(out)
    bm.free()
    return out


def _lighter_weld(mesh, budget, acceptable, steps=None, faces=None):
    """``mesh`` welded at the largest of ``steps`` (budgets) that removes triangles and is
    ``acceptable``, or None. Cheap where cuts and booleans left vertices close together
    (and open borders Decimate keeps as they are), but it moves the surface: measured."""
    count = _triangles_of(mesh)
    for step in steps or WELD_STEPS:
        welded = _welded(mesh, budget * step, faces)
        if _triangles_of(welded) < count and acceptable(welded):
            if DEBUG:
                print(f"  weld {step} budget: {count} -> {_triangles_of(welded)} tris")
            return welded
        bpy.data.meshes.remove(welded)
    return None


def _decimated(source, name, lod1, budget, upper_tris, accept_arrays):
    """Lightest acceptable decimation of ``source`` (left as is): (new mesh, triangles).

    The mesh is cut open along its material borders for the decimation, then closed.
    """
    mesh = source.copy()
    mesh.name = name
    split = _split_material_borders(mesh)
    obj = bpy.data.objects.new(name, mesh)  # Decimate is a modifier: needs an object in the scene
    for col in lod1.users_collection:
        col.objects.link(obj)
    obj.matrix_world = lod1.matrix_world.copy()
    total = _triangles_of(mesh)
    decimate = obj.modifiers.new("Decimate", 'DECIMATE')

    def accept(ratio):
        decimate.ratio = ratio
        c, t, m = _evaluated_arrays(obj)
        return accept_arrays(c, t, m), len(t)

    good_ratio, good_tris = 1.0, total
    hi = min(1.0, max(upper_tris, 1) / max(total, 1))
    if hi < 1.0:
        ok, count = accept(hi)
        if ok:
            good_ratio, good_tris = hi, count
    # Decimate stops at a floor (open borders and small closed parts are kept):
    # find it first, so the bisection does not waste steps below it.
    ok, floor = accept(MIN_RATIO)
    if ok:
        good_ratio, good_tris = MIN_RATIO, floor
    lo, top = max(MIN_RATIO, floor / max(total, 1)), good_ratio
    for _ in range(0 if ok else SEARCH_STEPS):
        ratio = math.sqrt(lo * top)
        ok, count = accept(ratio)
        if ok:
            top = ratio
            if count < good_tris:
                good_ratio, good_tris = ratio, count
        else:
            lo = ratio

    if good_ratio < 1.0:
        decimate.ratio = good_ratio
        depsgraph = bpy.context.evaluated_depsgraph_get()
        result = bpy.data.meshes.new_from_object(obj.evaluated_get(depsgraph))
        bpy.data.objects.remove(obj)
        bpy.data.meshes.remove(mesh)
    else:
        bpy.data.objects.remove(obj)
        result = mesh
    if split:
        _weld_material_borders(result, budget * WELD_TOLERANCE)
    return result, _triangles_of(result)


def _build_level(lod1, name, screen, budget, parts, upper_tris, rng):
    """Create ``name`` as the lightest acceptable LOD; returns (object, triangle count).

    Decal parts and ID-material faces are kept out of the decimation (copied as they
    are, or removed whole with their part) and of the measurement; the body is
    decimated, measured, then welded back onto the kept faces it was attached to.

    Welding close vertices is tried on the result too (measured against LOD1 like
    the rest). Not before the decimation: the weld uses up the error Decimate needs,
    and it always came out heavier.
    """
    alive = ~parts.removed(budget)[parts.face_part]
    kept = alive & (parts.decal[parts.face_part] | parts.face_keep)
    body = _mesh_of_faces(lod1.data, name, alive & ~kept)
    decal_mesh = _mesh_of_faces(lod1.data, name + "_decals", kept) if kept.any() else None
    decal_tris = _triangles_of(decal_mesh)

    co, tris, mat = _arrays(body)
    if len(tris):
        reference = _Reference(co, tris, mat, rng, budget)
        # The object covers (REFERENCE_SCREEN_SIZE / screen)^2 times the pixels of a
        # LOD at the reference size: the same number of wrong pixels is that much
        # bigger a share of its surface.
        scale = (REFERENCE_SCREEN_SIZE / screen) ** 2
        normal_share = min(NORMAL_SHARE * scale, MAX_NORMAL_SHARE)
        flip_share = min(FLIP_SHARE * scale, MAX_FLIP_SHARE)
        material_share = min(MATERIAL_SHARE * scale, MAX_MATERIAL_SHARE)

        def accept_arrays(c, t, m):
            return _acceptable(reference, c, t, m, budget, normal_share, flip_share, material_share)

        def acceptable(mesh):
            return accept_arrays(*_arrays(mesh))

        best, best_tris = _decimated(body, name, lod1, budget, upper_tris - decal_tris, accept_arrays)
        welded = _lighter_weld(best, budget, acceptable)
        if welded is not None:
            bpy.data.meshes.remove(best)
            best, best_tris = welded, _triangles_of(welded)
        bpy.data.meshes.remove(body)
    else:
        best, best_tris = body, 0

    best.name = name
    obj = bpy.data.objects.new(name, best)
    for col in lod1.users_collection:
        col.objects.link(obj)
    obj.matrix_world = lod1.matrix_world.copy()

    if decal_mesh is not None:
        _join(obj.data, decal_mesh, weld_distance=budget)
        bpy.data.meshes.remove(decal_mesh)

    _finalize_normals(obj)
    obj[SCREEN_SIZE_KEY] = screen
    obj[ERROR_KEY] = budget
    return obj, best_tris + decal_tris


def _triangles_of(mesh):
    if mesh is None:
        return 0
    mesh.calc_loop_triangles()
    return len(mesh.loop_triangles)


def _triangles(obj):
    obj.data.calc_loop_triangles()
    return len(obj.data.loop_triangles)


def build_chain(lod1, base_name, sizes, pixel_error=1.0):
    """LOD2 and up from ``lod1``, one per entry of ``sizes`` after LOD1 (see ``screen_sizes``).

    Returns ``[(level, object, triangles, object_size, screen_size)]``. Every level is
    built, unless one comes out with no triangles: then it and the ones after it are
    not made.
    """
    decal_slots = _decal_slots(lod1)
    parts = _Parts(lod1.data, decal_slots)
    size = parts.object_size
    if size <= 0:
        return []
    rng = np.random.default_rng(0)

    lod1[SCREEN_SIZE_KEY] = sizes[1]
    lod1[ERROR_KEY] = error_budget(sizes[1], size, pixel_error)
    previous = _triangles(lod1)
    result = []
    for level in range(2, len(sizes)):
        name = f"{base_name}_LOD{level}"
        screen = sizes[level]
        budget = error_budget(screen, size, pixel_error)
        obj, tris = _build_level(lod1, name, screen, budget, parts, previous, rng)
        if tris == 0:
            mesh = obj.data
            bpy.data.objects.remove(obj)
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)
            break
        result.append((level, obj, tris, size, screen))
        previous = tris
    return result


def _world_arrays(obj):
    co, tris, _mat = _arrays(obj.data)
    matrix = np.array(obj.matrix_world)
    return co @ matrix[:3, :3].T + matrix[:3, 3], tris


def lod1_screen_size(lod0, lod1, pixel_error=1.0, main_bevel=0.0):
    """Largest screen size at which ``lod1`` can replace ``lod0``.

    ``main_bevel``: width of the widest main bevel LOD1 removes; it has to be under
    ``pixel_error`` pixels. Deviation is measured both ways on visible surface samples, with
    the same test as the decimated LODs: 95% of the samples within one budget, 99%
    within two.
    """
    co0, tris0 = _world_arrays(lod0)
    co1, tris1 = _world_arrays(lod1)
    if len(tris0) == 0 or len(tris1) == 0:
        return MAX_SCREEN_SIZE if main_bevel <= 0 else 1.0
    size = float(np.linalg.norm(co1.max(axis=0) - co1.min(axis=0)))
    limit = MAX_SCREEN_SIZE
    if main_bevel > 0:
        limit = error_budget(1.0, size, pixel_error) / main_bevel
    rng = np.random.default_rng(1)
    tree0, tree1 = _tree(co0, tris0), _tree(co1, tris1)
    # Visible samples only: inner faces one LOD keeps and the other does not (Delete
    # Inner Faces, hidden backs of thick shells) change nothing on screen.
    offset = size * 1e-5
    p0, n0, _k = _sample(co0, tris0, SAMPLES, rng)
    p0 = p0[_visible(p0, n0, tree0, offset)]
    p1, n1, _k = _sample(co1, tris1, SAMPLES, rng)
    p1 = p1[_visible(p1, n1, tree1, offset)]
    if len(p0) == 0 or len(p1) == 0:
        return min(max(limit, MIN_SCREEN_SIZE), MAX_SCREEN_SIZE)
    dist = np.concatenate([_distances(p0, tree1), _distances(p1, tree0)])
    deviation = max(np.percentile(dist, 95), 0.5 * np.percentile(dist, 99))
    if DEBUG:
        print(f"LOD1 deviation {deviation:.5f}, main bevel {main_bevel:.4f} on size {size:.3f}")
    if deviation > 0:
        limit = min(limit, error_budget(1.0, size, pixel_error) / deviation)
    return min(max(limit, MIN_SCREEN_SIZE), MAX_SCREEN_SIZE)


def weld_lod1(lod0, lod1, screen, pixel_error=1.0, main_bevel=0.0):
    """Merge close vertices of ``lod1`` where it is not seen; returns the triangles saved.

    LOD1 is not decimated, and cuts and booleans leave many vertices a fraction of its
    error budget (at its switch, ``screen``) apart. The largest of ``LOD1_WELD_STEPS``
    budgets whose result passes the decimated LODs' measure against the unwelded
    LOD1 is kept, if it does not move the LOD1 switch either. Decals and ID-material
    faces (``KEEP_UV_ATTRIBUTE``) are left out: decals float just above the body.
    """
    mesh = lod1.data
    parts = _Parts(mesh, _decal_slots(lod1))
    size = parts.object_size
    co, tris, mat = _arrays(mesh)
    if size <= 0 or len(tris) == 0:
        return 0
    budget = error_budget(screen, size, pixel_error)
    body = ~(parts.decal[parts.face_part] | parts.face_keep)
    rng = np.random.default_rng(2)
    reference = _Reference(co, tris, mat, rng, budget)
    scale = (REFERENCE_SCREEN_SIZE / screen) ** 2
    shares = (min(NORMAL_SHARE * scale, MAX_NORMAL_SHARE), min(FLIP_SHARE * scale, MAX_FLIP_SHARE),
              min(MATERIAL_SHARE * scale, MAX_MATERIAL_SHARE))

    def acceptable(welded):
        if not _acceptable(reference, *_arrays(welded), budget, *shares):
            return False
        lod1.data = welded  # the switch is measured on the object
        try:
            return lod1_screen_size(lod0, lod1, pixel_error, main_bevel) >= screen * 0.999
        finally:
            lod1.data = mesh

    before = _triangles_of(mesh)
    welded = _lighter_weld(mesh, budget, acceptable, LOD1_WELD_STEPS, body)
    if welded is None:
        return 0
    name = mesh.name
    lod1.data = welded
    if mesh.users == 0:
        bpy.data.meshes.remove(mesh)
    welded.name = name
    return before - _triangles_of(welded)


def describe(level, screen, tris, size, previous_tris=None):
    gain = ""
    if previous_tris:
        saved = 1 - tris / previous_tris
        gain = f" (-{100 * saved:.0f}%{', little gain' if saved < MIN_GAIN else ''})"
    return (f"LOD{level}: {100 * screen:.3g}% screen "
            f"(~{switch_distance(screen, size):.0f} m), {tris:,} tris{gain}")
