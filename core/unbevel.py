"""Detect bevels with exactly N segments on a mesh and collapse them back to sharp edges.

Detection: every quad is tried as the start of a chain of ``n`` strip quads running
between two "flank" faces. A chain is accepted when its face normals sweep
monotonically from one flank normal to the other, like a bevel profile does.
Reconstruction: the vertices of each collapsed cross-section are moved to the
intersection of the surrounding (non-bevel) planes, then merged.
"""

import math
from collections import deque

import bmesh
from mathutils import Matrix, Vector

# A flank face at most this many times wider than the bevel segments can be the
# continuation of a smooth curve (protects cylinders and large fillets).
CURVE_WIDTH_RATIO = 1.5
# Max ratio between the angular steps inside a chain: a bevel profile is regular.
STEP_RATIO = 1.75
# Longest bevel looked for, whatever segment count is requested (see _detect).
MAX_CHAIN = 16


# ---------------------------------------------------------------------------
# Plane solving
# ---------------------------------------------------------------------------

def solve_plane_intersection(weighted_planes, anchor, reg=1e-6):
    """Least-squares intersection of weighted planes ``(normal, d, weight)``.

    A small Tikhonov term pulls under-constrained directions towards ``anchor``.
    """
    ata = Matrix.Diagonal((reg, reg, reg))
    atb = anchor * reg
    for n, d, w in weighted_planes:
        for r in range(3):
            atb[r] += w * d * n[r]
            for c in range(3):
                ata[r][c] += w * n[r] * n[c]
    return ata.inverted() @ atb


def deduplicate_weighted_planes(raw_planes, normal_tol=2e-2, dist_tol=2e-4):
    """Merge coplanar faces into single planes, weight = sqrt(total area)."""
    groups = []
    for n, d, area in raw_planes:
        for g in groups:
            if (n - g[0]).length < normal_tol and abs(d - g[1]) < dist_tol:
                total = g[2] + area
                if total > 1e-12:
                    g[0] = (g[0] * g[2] + n * area).normalized()
                    g[1] = (g[1] * g[2] + d * area) / total
                g[2] = total
                break
        else:
            groups.append([n.copy(), d, area])
    return [(g[0], g[1], math.sqrt(max(g[2], 1e-12))) for g in groups]


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def _extent(verts):
    xs = [v.co.x for v in verts]
    ys = [v.co.y for v in verts]
    zs = [v.co.z for v in verts]
    return max(max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs), 1e-4)


def get_mesh_islands(bm):
    """Connected islands as ``(faces, max_dimension)`` and the whole mesh dimension."""
    if not bm.verts:
        return [], 1.0

    visited = set()
    islands = []
    for v in bm.verts:
        if v in visited:
            continue
        island_verts, island_faces = set(), set()
        queue = deque([v])
        visited.add(v)
        while queue:
            curr = queue.popleft()
            island_verts.add(curr)
            island_faces.update(curr.link_faces)
            for e in curr.link_edges:
                other = e.other_vert(curr)
                if other not in visited:
                    visited.add(other)
                    queue.append(other)
        islands.append((island_faces, _extent(island_verts)))
    return islands, _extent(bm.verts)


def flank_perp_extent(flank_face, shared_rail):
    """Width of ``flank_face`` measured perpendicular to ``shared_rail``."""
    v0, v1 = shared_rail.verts
    rail = v1.co - v0.co
    if rail.length < 1e-8:
        return 0.0
    rail_dir = rail.normalized()
    best = 0.0
    for v in flank_face.verts:
        if v is v0 or v is v1:
            continue
        rel = v.co - v0.co
        best = max(best, (rel - rail_dir * rel.dot(rail_dir)).length)
    return best


def is_curving_continuation(flank_face, shared_rail, bevel_face, max_seg_w, angle_tol_rad):
    """True if ``flank_face`` continues a larger smooth curve rather than a flat wall.

    A real curve is made of faces about as wide as the bevel segments; a narrow wall
    between two bevels (thin plates) is noticeably wider, so it is not a continuation.
    """
    if len(flank_face.edges) != 4:
        return False
    if flank_perp_extent(flank_face, shared_rail) > max_seg_w * CURVE_WIDTH_RATIO:
        return False

    edges = list(flank_face.edges)
    opp_rail = edges[(edges.index(shared_rail) + 2) % 4]
    beyond = [f for f in opp_rail.link_faces if f is not flank_face]
    if len(beyond) != 1:
        return False
    beyond = beyond[0]
    if beyond.normal.length < 1e-6 or flank_face.normal.length < 1e-6:
        return False

    n_bev = bevel_face.normal.normalized()
    n_flank = flank_face.normal.normalized()
    n_beyond = beyond.normal.normalized()
    step1 = n_bev.angle(n_flank)
    step2 = n_flank.angle(n_beyond)
    if step2 < math.radians(2.0) or step2 > step1 + angle_tol_rad:
        return False

    axis1 = n_bev.cross(n_flank)
    axis2 = n_flank.cross(n_beyond)
    if axis1.length < 1e-6 or axis2.length < 1e-6:
        return False
    return axis1.normalized().dot(axis2.normalized()) > 0.85


def _single_other_face(edge, face):
    others = [f for f in edge.link_faces if f is not face]
    return others[0] if len(others) == 1 else None


def _bevel_offset(flank_a, flank_b, rail_a, rail_b):
    """Distance from the outer rails to the line where both flank planes meet."""
    na, nb = flank_a.normal.normalized(), flank_b.normal.normalized()
    da, db = na.dot(flank_a.verts[0].co), nb.dot(flank_b.verts[0].co)
    u = na.cross(nb)
    u_len_sq = u.length_squared
    if u_len_sq < 1e-12:
        return float("inf")  # parallel flanks: no sharp edge to rebuild
    # Closed-form point on the intersection line of the two planes.
    origin = (nb.cross(u) * da + u.cross(na) * db) / u_len_sq
    u_dir = u / math.sqrt(u_len_sq)
    offset = 0.0
    for rail in (rail_a, rail_b):
        rel = (rail.verts[0].co + rail.verts[1].co) * 0.5 - origin
        offset = max(offset, (rel - u_dir * rel.dot(u_dir)).length)
    return offset


def trace_bevel_chain(start_face, cross_pair, rail_pair, n_segments, max_total_width,
                      angle_tol_rad, only_selected=False):
    """Follow ``n_segments`` strip quads from ``start_face`` to a second flank.

    Returns ``(score, n_segments, faces, cross_edges, (flank_a, flank_b), max_seg_width)``
    or ``None`` when the chain does not look like a bevel.
    """
    if len(start_face.edges) != 4 or start_face.normal.length < 1e-6:
        return None
    if only_selected and not start_face.select:
        return None

    rail_start, rail_next = rail_pair
    flank_a = _single_other_face(rail_start, start_face)
    if flank_a is None or flank_a.normal.length < 1e-6:
        return None

    w0 = 0.5 * (cross_pair[0].calc_length() + cross_pair[1].calc_length())
    l0 = 0.5 * (rail_start.calc_length() + rail_next.calc_length())
    # A segment chord is at most ~2x the bevel width (1 segment, 162 degrees).
    if w0 <= 1e-7 or w0 > l0 * 0.94 or w0 > max_total_width * 2.0:
        return None

    chain_faces = [start_face]
    cross_edges = list(cross_pair)
    seg_widths = [w0]
    rail_lengths = [l0]
    visited = {start_face}
    curr_face, curr_rail = start_face, rail_next

    for _ in range(n_segments - 1):
        nf = _single_other_face(curr_rail, curr_face)
        if (nf is None or nf in visited or nf is flank_a or len(nf.edges) != 4
                or nf.normal.length < 1e-6 or (only_selected and not nf.select)):
            return None

        edges = list(nf.edges)
        idx = edges.index(curr_rail)
        opp_rail = edges[(idx + 2) % 4]
        c_edges = (edges[(idx + 1) % 4], edges[(idx + 3) % 4])
        w = 0.5 * (c_edges[0].calc_length() + c_edges[1].calc_length())
        l = 0.5 * (curr_rail.calc_length() + opp_rail.calc_length())
        if w <= 1e-7 or w > l * 0.94:
            return None

        chain_faces.append(nf)
        cross_edges.extend(c_edges)
        seg_widths.append(w)
        rail_lengths.append(l)
        visited.add(nf)
        curr_face, curr_rail = nf, opp_rail

    flank_b = _single_other_face(curr_rail, curr_face)
    if flank_b is None or flank_b in visited or flank_b is flank_a or flank_b.normal.length < 1e-6:
        return None

    max_seg_w = max(seg_widths)
    total_width = sum(seg_widths)
    if max_seg_w > min(seg_widths) * 3.5:
        return None
    if is_curving_continuation(flank_a, rail_start, chain_faces[0], max_seg_w, angle_tol_rad):
        return None
    if is_curving_continuation(flank_b, curr_rail, chain_faces[-1], max_seg_w, angle_tol_rad):
        return None

    n0 = flank_a.normal.normalized()
    n_end = flank_b.normal.normalized()
    theta = n0.angle(n_end)
    if not (math.radians(18.0) <= theta <= math.radians(162.0)):
        return None

    s0 = n0.dot(chain_faces[0].calc_center_median() - rail_start.verts[0].co)
    s1 = n_end.dot(chain_faces[-1].calc_center_median() - curr_rail.verts[0].co)
    if s0 * s1 <= 0.0:
        return None

    # Bevel width as Blender defines it: distance from each rail to the sharp edge
    # the two flank planes would form.
    if _bevel_offset(flank_a, flank_b, rail_start, curr_rail) > max_total_width:
        return None

    u = n0.cross(n_end).normalized()
    ex, ey = n0, u.cross(n0)

    alphas = [0.0]
    angle_error = 0.0
    min_step = math.radians(1.5)
    for k, f in enumerate(chain_faces, start=1):
        nk = f.normal.normalized()
        out_of_plane = math.asin(min(1.0, abs(nk.dot(u))))
        if out_of_plane > angle_tol_rad:
            return None
        alpha = math.atan2(nk.dot(ey), nk.dot(ex))
        if alpha - alphas[-1] < min_step:
            return None
        # Segment k of an n-segment profile faces the middle of its arc slice.
        angle_error += abs(alpha - theta * (k - 0.5) / n_segments) + out_of_plane
        alphas.append(alpha)

    if theta - alphas[-1] < min_step:
        return None
    if n_segments == 1 and abs(alphas[1] - 0.5 * theta) > angle_tol_rad:
        return None

    # The profile turns by regular steps between consecutive segments; a chain that
    # runs through a flat wall between two bevels does not.
    inner_steps = [b - a for a, b in zip(alphas[1:], alphas[2:])]
    if len(inner_steps) >= 2 and max(inner_steps) > min(inner_steps) * STEP_RATIO:
        return None

    avg_rail = sum(rail_lengths) / len(rail_lengths)
    score = angle_error / n_segments + 0.15 * total_width / max(avg_rail, 1e-6)
    return score, n_segments, chain_faces, cross_edges, (flank_a, flank_b), max_seg_w


def absorb_corner_patches(bm, bevel_faces, collapsible_edges, max_seg_width, only_selected=False):
    """Absorb the small patches where bevels meet (3-way corners, L notches)."""
    if max_seg_width <= 0.0:
        return

    edge_limit = max_seg_width * 2.2
    area_limit = edge_limit ** 2

    small_faces = {
        f for f in bm.faces
        if f not in bevel_faces and len(f.edges) <= 6
        and all(e.calc_length() <= edge_limit for e in f.edges)
    }

    visited = set()
    for start in small_faces:
        if start in visited:
            continue
        comp = set()
        queue = deque([start])
        visited.add(start)
        while queue:
            curr = queue.popleft()
            comp.add(curr)
            for e in curr.edges:
                for af in e.link_faces:
                    if af in small_faces and af not in visited:
                        visited.add(af)
                        queue.append(af)

        valid, bevel_borders = True, 0
        for f in comp:
            for e in f.edges:
                if len(e.link_faces) < 2:
                    valid = False
                    break
                for af in e.link_faces:
                    if af in comp:
                        continue
                    if af in bevel_faces:
                        bevel_borders += 1
                    else:
                        valid = False
                        break
                if not valid:
                    break
            if not valid:
                break

        if valid and bevel_borders >= 2:
            bevel_faces.update(comp)
            for f in comp:
                collapsible_edges.update(f.edges)

    for _ in range(2):
        added = False
        for f in bm.faces:
            if f in bevel_faces or len(f.edges) > 4:
                continue
            if only_selected and not f.select:
                continue
            if f.calc_area() > area_limit or any(e.calc_length() > edge_limit for e in f.edges):
                continue
            bevel_edges = sum(
                1 for e in f.edges if any(af in bevel_faces for af in e.link_faces if af is not f)
            )
            if bevel_edges >= 2:
                bevel_faces.add(f)
                collapsible_edges.update(f.edges)
                added = True
        if not added:
            break


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _detect(bm, segments, width_mode, manual_width, auto_obj_ratio, auto_island_ratio,
            angle_tol_rad, only_selected):
    bevel_faces, face_flanks, collapsible = set(), {}, set()
    max_seg_w = 0.0

    islands, obj_dim = get_mesh_islands(bm)
    for island_faces, island_dim in islands:
        if width_mode == 'MANUAL':
            max_w = manual_width
        else:
            max_w = min(obj_dim * auto_obj_ratio, island_dim * auto_island_ratio)

        candidates = []
        for f in island_faces:
            if len(f.edges) != 4 or (only_selected and not f.select):
                continue
            e = list(f.edges)
            orientations = (
                ((e[0], e[2]), (e[1], e[3])),
                ((e[0], e[2]), (e[3], e[1])),
                ((e[1], e[3]), (e[0], e[2])),
                ((e[1], e[3]), (e[2], e[0])),
            )
            for n_seg in range(max(MAX_CHAIN, segments), 0, -1):
                for cross_pair, rail_pair in orientations:
                    res = trace_bevel_chain(f, cross_pair, rail_pair, n_seg, max_w,
                                            angle_tol_rad, only_selected)
                    if res is not None:
                        candidates.append(res)

        # Bevels of every length are detected, longest first, so each bevel is claimed
        # whole; only those with exactly ``segments`` are collapsed. Otherwise part of
        # a longer bevel could pass for a shorter one.
        candidates.sort(key=lambda c: (-c[1], c[0]))
        claimed = {}  # face -> segment count of the chain that owns it
        accepted = []
        for _score, n, faces, cross_edges, flanks, seg_w in candidates:
            if any(f in claimed for f in faces) or flanks[0] in claimed or flanks[1] in claimed:
                continue
            for f in faces:
                claimed[f] = n
            if n == segments:
                accepted.append((faces, cross_edges, flanks, seg_w))

        for faces, cross_edges, flanks, seg_w in accepted:
            # Touching a longer bevel: this is a piece of that bevel's corner patch,
            # not a bevel on its own.
            if any(claimed.get(other, 0) > segments
                   for f in faces for e in f.edges for other in e.link_faces):
                continue
            bevel_faces.update(faces)
            collapsible.update(cross_edges)
            max_seg_w = max(max_seg_w, seg_w)
            for f in faces:
                face_flanks[f] = flanks

    return bevel_faces, face_flanks, collapsible, max_seg_w


def _vertex_clusters(edges):
    adjacency = {}
    for e in edges:
        a, b = e.verts
        adjacency.setdefault(a, []).append(b)
        adjacency.setdefault(b, []).append(a)

    visited = set()
    for start in adjacency:
        if start in visited:
            continue
        cluster = []
        queue = deque([start])
        visited.add(start)
        while queue:
            v = queue.popleft()
            cluster.append(v)
            for nxt in adjacency[v]:
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        yield cluster


def unbevel_bmesh(bm, segments=1, width_mode='AUTO', manual_width=0.05, auto_obj_ratio=0.06,
                  auto_island_ratio=0.25, angle_tol_rad=math.radians(18.0), merge_distance=1e-5,
                  only_selected=False):
    """Remove bevels from ``bm`` in place. Returns the number of bevel faces removed."""
    bm.normal_update()
    segments = max(1, int(segments))

    bevel_faces, face_flanks, collapsible, max_seg_w = _detect(
        bm, segments, width_mode, manual_width, auto_obj_ratio, auto_island_ratio,
        angle_tol_rad, only_selected)
    if not bevel_faces:
        return 0

    absorb_corner_patches(bm, bevel_faces, collapsible, max_seg_w, only_selected)

    new_positions = {}
    for cluster in _vertex_clusters(collapsible):
        raw = []
        for v in cluster:
            for f in v.link_faces:
                if f not in bevel_faces and f.normal.length > 1e-6:
                    n = f.normal.normalized()
                    raw.append((n, n.dot(v.co), f.calc_area()))
        planes = deduplicate_weighted_planes(raw)
        if len(planes) < 2:
            continue
        centroid = sum((v.co for v in cluster), Vector()) / len(cluster)
        target = solve_plane_intersection(planes, centroid)
        radius = max((v.co - centroid).length for v in cluster)
        if (target - centroid).length <= max(radius * 2.5, 1e-4):
            for v in cluster:
                new_positions[v] = target

    for f, (f1, f2) in face_flanks.items():
        if f1 in bevel_faces or f2 in bevel_faces:
            continue
        n1, n2 = f1.normal.normalized(), f2.normal.normalized()
        planes = deduplicate_weighted_planes([
            (n1, n1.dot(f1.verts[0].co), f1.calc_area()),
            (n2, n2.dot(f2.verts[0].co), f2.calc_area()),
        ])
        if len(planes) < 2:
            continue
        for v in f.verts:
            if v not in new_positions:
                target = solve_plane_intersection(planes, v.co)
                if (target - v.co).length <= max_seg_w * segments * 2.0:
                    new_positions[v] = target

    for v, pos in new_positions.items():
        v.co = pos

    bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=merge_distance)
    bmesh.ops.dissolve_degenerate(bm, dist=merge_distance, edges=list(bm.edges))
    degenerate = [f for f in bm.faces if len(f.verts) < 3 or f.calc_area() < 1e-10]
    if degenerate:
        bmesh.ops.delete(bm, geom=degenerate, context='FACES')
    bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
    return len(bevel_faces)
