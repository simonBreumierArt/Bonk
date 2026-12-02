"""Automatic seams for decimated (noisy) meshes: few islands, low stretch.

Every decision is made on a smoothed copy of the surface (same topology, grain
removed): while the seams are searched, the mesh's vertex positions are temporarily
replaced by smoothed ones, and restored for the final unwrap.

1. Charts: regions of similar surface direction are grown from the flattest spots,
   their borders are relaxed (no zigzags) and tiny charts are absorbed.
2. Too-stretched charts are split in two along their main change of direction.
3. Neighbouring charts are merged while the result still flattens with little
   stretch, tested by actually unwrapping it. Borders on flat or convex areas (very
   visible seams) are merged first, borders in concave creases last, so the seams
   that remain tend to sit in creases.
4. The chart borders become seams; the original mesh is unwrapped and packed.
"""

import heapq
import math
from collections import Counter, deque

import bmesh
import bpy
import numpy as np


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def _smoothed(co, edges, iterations):
    """Laplacian-smoothed copy of ``co`` (n x 3) over ``edges`` (e x 2)."""
    count = len(co)
    degree = np.maximum(np.bincount(edges.ravel(), minlength=count), 1)[:, None]
    out = co.copy()
    for _ in range(iterations):
        acc = np.zeros_like(out)
        for k in range(3):
            acc[:, k] = (np.bincount(edges[:, 0], weights=out[edges[:, 1], k], minlength=count)
                         + np.bincount(edges[:, 1], weights=out[edges[:, 0], k], minlength=count))
        out += 0.5 * (acc / degree - out)
    return out


def _face_neighbours(bm):
    """For each face index: list of (neighbour face index, shared edge)."""
    out = [[] for _ in bm.faces]
    for e in bm.edges:
        faces = e.link_faces
        if len(faces) == 2:
            a, b = faces[0].index, faces[1].index
            out[a].append((b, e))
            out[b].append((a, e))
    return out


def _concavity(edge):
    """> 0 for a concave (valley) edge, < 0 for a convex one, ~0 when flat."""
    f1, f2 = edge.link_faces
    direction = f2.calc_center_median() - f1.calc_center_median()
    return (f2.normal - f1.normal).dot(direction) * -1.0 / max(direction.length, 1e-12)


# ---------------------------------------------------------------------------
# Distortion measure
# ---------------------------------------------------------------------------

def chart_stretch(bm, face_indices, uv_layer):
    """Area-weighted distortion of a chart's UVs: 0 = perfect.

    Per triangle, the singular values s1 >= s2 of the 3D -> UV map are taken after
    scaling the chart to the same total area; the distortion is max(s1, 1/s2) - 1.
    Flipped triangles count as fully distorted.
    """
    p0, p1, p2, u0, u1, u2 = [], [], [], [], [], []
    for i in face_indices:
        loops = bm.faces[i].loops
        a = loops[0]
        for b, c in zip(loops[1:-1], loops[2:]):
            p0.append(a.vert.co[:]); p1.append(b.vert.co[:]); p2.append(c.vert.co[:])
            u0.append(a[uv_layer].uv[:]); u1.append(b[uv_layer].uv[:]); u2.append(c[uv_layer].uv[:])
    if not p0:
        return 0.0
    p0, p1, p2 = np.array(p0), np.array(p1), np.array(p2)
    u0, u1, u2 = np.array(u0), np.array(u1), np.array(u2)

    e1, e2 = p1 - p0, p2 - p0
    len1 = np.maximum(np.linalg.norm(e1, axis=1), 1e-12)
    x = e1 / len1[:, None]
    e2x = (e2 * x).sum(axis=1)
    y_vec = e2 - x * e2x[:, None]
    e2y = np.linalg.norm(y_vec, axis=1)
    area3d = 0.5 * len1 * e2y
    d1, d2 = u1 - u0, u2 - u0
    area_uv = 0.5 * (d1[:, 0] * d2[:, 1] - d1[:, 1] * d2[:, 0])
    total3d, total_uv = area3d.sum(), np.abs(area_uv).sum()
    if total3d <= 0 or total_uv <= 0:
        return 1.0
    scale = math.sqrt(total3d / total_uv)

    valid = e2y > 1e-12
    # Jacobian J = U @ inv(Q): Q = [[len1, e2x], [0, e2y]], U = [d1, d2] as columns.
    inv = np.zeros((len(p0), 2, 2))
    inv[valid, 0, 0] = 1.0 / len1[valid]
    inv[valid, 0, 1] = -e2x[valid] / (len1[valid] * e2y[valid])
    inv[valid, 1, 1] = 1.0 / e2y[valid]
    U = np.stack([d1, d2], axis=2) * scale  # (t, 2 uv-dims, 2 cols)
    J = U @ inv
    s = np.linalg.svd(J, compute_uv=False)
    s1, s2 = s[:, 0], np.maximum(s[:, 1], 1e-9)
    distortion = np.maximum(s1, 1.0 / s2) - 1.0
    distortion = np.where(area_uv < 0, 1.0, np.minimum(distortion, 1.0))  # flipped: full
    weights = np.where(valid, area3d, 0.0)
    return float((distortion * weights).sum() / max(weights.sum(), 1e-12))


# ---------------------------------------------------------------------------
# Chart building
# ---------------------------------------------------------------------------

def _grow_charts(bm, neighbours, max_angle):
    """Charts of faces whose normal stays within ``max_angle`` of the chart's mean."""
    count = len(bm.faces)
    normals = [f.normal.copy() for f in bm.faces]
    areas = [f.calc_area() for f in bm.faces]
    roughness = [sum(normals[i].angle(normals[j], 0.0) for j, _ in neighbours[i]) / max(len(neighbours[i]), 1)
                 for i in range(count)]
    chart = [-1] * count
    next_id = 0
    for seed in sorted(range(count), key=lambda i: roughness[i]):  # flattest spots first
        if chart[seed] != -1:
            continue
        chart[seed] = next_id
        mean = normals[seed] * areas[seed]
        heap = [(0.0, j) for j, _ in neighbours[seed]]
        heapq.heapify(heap)
        while heap:
            _, j = heapq.heappop(heap)
            if chart[j] != -1:
                continue
            if normals[j].angle(mean.normalized(), math.pi) > max_angle:
                continue
            chart[j] = next_id
            mean += normals[j] * areas[j]
            direction = mean.normalized()
            for k, _ in neighbours[j]:
                if chart[k] == -1:
                    heapq.heappush(heap, (normals[k].angle(direction, math.pi), k))
        next_id += 1
    return chart


def _relax(chart, neighbours, passes=3):
    """Move faces that stick into a neighbouring chart (removes zigzag borders)."""
    for _ in range(passes):
        changed = False
        for i, nbrs in enumerate(neighbours):
            if not nbrs:
                continue
            votes = Counter(chart[j] for j, _ in nbrs)
            best, n = votes.most_common(1)[0]
            if best != chart[i] and n * 2 > len(nbrs):
                chart[i] = best
                changed = True
        if not changed:
            break


def _connected_charts(chart, neighbours):
    """Renumber so every chart is one connected piece."""
    out = [-1] * len(chart)
    next_id = 0
    for start in range(len(chart)):
        if out[start] != -1:
            continue
        out[start] = next_id
        queue = deque([start])
        while queue:
            i = queue.popleft()
            for j, _ in neighbours[i]:
                if out[j] == -1 and chart[j] == chart[i]:
                    out[j] = next_id
                    queue.append(j)
        next_id += 1
    return out


def _chart_sets(chart):
    sets = {}
    for i, c in enumerate(chart):
        sets.setdefault(c, set()).add(i)
    return sets


def _borders(chart, neighbours):
    """{(a, b): [edges]} for every pair of adjacent charts (a < b)."""
    out = {}
    for i, nbrs in enumerate(neighbours):
        for j, e in nbrs:
            a, b = chart[i], chart[j]
            if a < b:
                out.setdefault((a, b), []).append(e)
    return out


def _absorb_small(chart, neighbours, min_faces):
    """Merge charts smaller than ``min_faces`` into the neighbour they share most border with."""
    while True:
        sets = _chart_sets(chart)
        small = [c for c, faces in sets.items() if len(faces) < min_faces]
        if not small or len(sets) == 1:
            return chart
        borders = _borders(chart, neighbours)
        moved = False
        for c in small:
            shared = Counter()
            for (a, b), edges in borders.items():
                if c in (a, b):
                    shared[b if a == c else a] += sum(e.calc_length() for e in edges)
            if shared:
                target = shared.most_common(1)[0][0]
                for i in sets[c]:
                    chart[i] = target
                moved = True
        if not moved:
            return chart


def _split_two(faces, bm, neighbours):
    """Split a chart in two around its two most different face directions."""
    faces = list(faces)
    normals = {i: bm.faces[i].normal for i in faces}
    a = faces[0]
    seed_a = min(faces, key=lambda i: normals[i].dot(normals[a]))
    seed_b = min(faces, key=lambda i: normals[i].dot(normals[seed_a]))
    member = set(faces)
    side = {seed_a: 0, seed_b: 1}
    queue = deque([seed_a, seed_b])
    while queue:  # simultaneous growth: each face joins the closer seed direction
        i = queue.popleft()
        for j, _ in neighbours[i]:
            if j in member and j not in side:
                da = normals[j].dot(normals[seed_a])
                db = normals[j].dot(normals[seed_b])
                side[j] = 0 if da >= db else 1
                queue.append(j)
    part_a = {i for i in faces if side.get(i, 0) == 0}
    return part_a, member - part_a


# ---------------------------------------------------------------------------
# Unwrapping inside edit mode
# ---------------------------------------------------------------------------

class _Unwrapper:
    """Unwrap a set of faces of the edit mesh and measure its stretch."""

    def __init__(self, obj, method):
        self.obj = obj
        self.method = method
        self.calls = 0

    def stretch(self, face_indices):
        me = self.obj.data
        bm = bmesh.from_edit_mesh(me)
        bm.faces.ensure_lookup_table()
        for f in bm.faces:
            f.select = False
        for i in face_indices:
            bm.faces[i].select = True
        bm.select_flush_mode()
        bmesh.update_edit_mesh(me, loop_triangles=False, destructive=False)
        bpy.ops.uv.unwrap(method=self.method, margin=0.0)
        self.calls += 1
        bm = bmesh.from_edit_mesh(me)
        bm.faces.ensure_lookup_table()
        return chart_stretch(bm, face_indices, bm.loops.layers.uv.active)


def unwrap_method():
    """Best unwrap method this Blender offers (Minimum Stretch exists from 4.3)."""
    items = bpy.ops.uv.unwrap.get_rna_type().properties["method"].enum_items.keys()
    return 'MINIMUM_STRETCH' if 'MINIMUM_STRETCH' in items else 'ANGLE_BASED'


def _merge_charts(chart, neighbours, unwrapper, max_stretch):
    """Merge neighbouring charts while their union stays under ``max_stretch``."""
    sets = _chart_sets(chart)
    owner = {c: c for c in sets}  # union-find: chart -> current chart

    def find(c):
        while owner[c] != c:
            owner[c] = owner[owner[c]]
            c = owner[c]
        return c

    def priority(edges):
        # Long, visible borders (flat or convex) first; concave creases make good seams.
        return sum(e.calc_length() * (0.25 if _concavity(e) > 0.15 else 1.0) for e in edges)

    borders = _borders(chart, neighbours)
    heap = [(-priority(edges), a, b) for (a, b), edges in borders.items()]
    heapq.heapify(heap)
    failed = set()
    while heap:
        _, a, b = heapq.heappop(heap)
        a, b = find(a), find(b)
        if a == b or (a, b) in failed or (b, a) in failed:
            continue
        union = sets[a] | sets[b]
        if unwrapper.stretch(union) <= max_stretch:
            sets[a] = union
            del sets[b]
            owner[b] = a
            for i in union:
                chart[i] = a
        else:
            failed.add((a, b))
    return chart


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def auto_seams(obj, detail=5, chart_angle=math.radians(60.0), max_stretch=0.08, min_faces=12,
               margin=0.005):
    """Mark seams on ``obj`` (a mesh, in Object Mode) and unwrap + pack its active UV map.

    Returns a dict with the island count, the final stretch and the number of trial
    unwraps.
    """
    me = obj.data
    if not me.uv_layers:
        me.uv_layers.new(name="UVMap")
    method = unwrap_method()

    count = len(me.vertices)
    co = np.empty(count * 3)
    me.vertices.foreach_get("co", co)
    original = co.reshape(count, 3).copy()
    edges = np.empty(len(me.edges) * 2, dtype=np.int64)
    me.edges.foreach_get("vertices", edges)
    smooth = _smoothed(original, edges.reshape(-1, 2), detail)

    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    try:
        bm = bmesh.from_edit_mesh(me)
        bm.verts.ensure_lookup_table()
        bm.faces.ensure_lookup_table()
        bm.faces.index_update()
        for v, c in zip(bm.verts, smooth):  # decisions are made on the smoothed surface
            v.co = c
        bm.normal_update()
        for e in bm.edges:
            e.seam = False
        neighbours = _face_neighbours(bm)

        chart = _grow_charts(bm, neighbours, chart_angle)
        _relax(chart, neighbours)
        chart = _connected_charts(chart, neighbours)
        chart = _absorb_small(chart, neighbours, min_faces)
        chart = _connected_charts(chart, neighbours)
        bmesh.update_edit_mesh(me)

        unwrapper = _Unwrapper(obj, method)
        # Split charts that are already too stretched.
        sets = _chart_sets(chart)
        todo = list(sets.values())
        final_sets = []
        while todo:
            faces = todo.pop()
            if len(faces) >= 2 * min_faces and unwrapper.stretch(faces) > max_stretch:
                bm = bmesh.from_edit_mesh(me)
                bm.faces.ensure_lookup_table()
                part_a, part_b = _split_two(faces, bm, neighbours)
                if part_a and part_b:
                    todo += [part_a, part_b]
                    continue
            final_sets.append(faces)
        chart = [0] * len(chart)
        for cid, faces in enumerate(final_sets):
            for i in faces:
                chart[i] = cid
        chart = _connected_charts(chart, neighbours)

        chart = _merge_charts(chart, neighbours, unwrapper, max_stretch)

        # Seams on chart borders, real positions back, final unwrap and pack.
        bm = bmesh.from_edit_mesh(me)
        bm.verts.ensure_lookup_table()
        for v, c in zip(bm.verts, original):
            v.co = c
        bm.normal_update()
        for (a, b), border_edges in _borders(chart, neighbours).items():
            for e in border_edges:
                e.seam = True
        for f in bm.faces:
            f.select = True
        bm.select_flush_mode()
        bmesh.update_edit_mesh(me)
        bpy.ops.uv.unwrap(method=method, margin=margin)
        bpy.ops.uv.pack_islands(rotate=True, margin=margin)

        bm = bmesh.from_edit_mesh(me)
        bm.faces.ensure_lookup_table()
        uv = bm.loops.layers.uv.active
        sets = _chart_sets(chart)
        total_area = sum(f.calc_area() for f in bm.faces) or 1.0
        stretch = sum(chart_stretch(bm, faces, uv) * sum(bm.faces[i].calc_area() for i in faces)
                      for faces in sets.values()) / total_area
        result = {"islands": len(sets), "stretch": stretch, "trial_unwraps": unwrapper.calls,
                  "method": method}
    except BaseException:
        bm = bmesh.from_edit_mesh(me)
        bm.verts.ensure_lookup_table()
        for v, c in zip(bm.verts, original):
            v.co = c
        bmesh.update_edit_mesh(me)
        raise
    finally:
        bpy.ops.object.mode_set(mode='OBJECT')
    return result
