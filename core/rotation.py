"""Recover the rotation of an object whose rotation was applied.

The mesh is analysed in world space to find its natural axes (planes of symmetry,
minimal oriented bounding box, dominant edge/face directions). The object then gets
that rotation back while the mesh is counter-rotated, so nothing moves in the scene.
"""

import itertools
import math

import bmesh
import mathutils
from mathutils import Matrix, Vector
from mathutils.kdtree import KDTree

X, Y, Z = Vector((1.0, 0.0, 0.0)), Vector((0.0, 1.0, 0.0)), Vector((0.0, 0.0, 1.0))


# ---------------------------------------------------------------------------
# Small linear algebra helpers
# ---------------------------------------------------------------------------

def eigen_symmetric_3x3(m):
    """Jacobi eigen decomposition, sorted by decreasing eigenvalue."""
    a = [[m[r][c] for c in range(3)] for r in range(3)]
    v = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    for _ in range(30):
        p, q = max(((0, 1), (0, 2), (1, 2)), key=lambda pq: abs(a[pq[0]][pq[1]]))
        if abs(a[p][q]) < 1e-12:
            break
        diff = a[q][q] - a[p][p]
        theta = math.pi * 0.25 if abs(diff) < 1e-15 else 0.5 * math.atan2(2.0 * a[p][q], diff)
        c, s = math.cos(theta), math.sin(theta)

        app = c * c * a[p][p] - 2.0 * s * c * a[p][q] + s * s * a[q][q]
        aqq = s * s * a[p][p] + 2.0 * s * c * a[p][q] + c * c * a[q][q]
        a[p][p], a[q][q] = app, aqq
        a[p][q] = a[q][p] = 0.0
        for r in range(3):
            if r != p and r != q:
                arp = c * a[r][p] - s * a[r][q]
                arq = s * a[r][p] + c * a[r][q]
                a[r][p] = a[p][r] = arp
                a[r][q] = a[q][r] = arq
        for r in range(3):
            vrp = c * v[r][p] - s * v[r][q]
            vrq = s * v[r][p] + c * v[r][q]
            v[r][p], v[r][q] = vrp, vrq

    pairs = sorted(
        ((a[i][i], Vector((v[0][i], v[1][i], v[2][i])).normalized()) for i in range(3)),
        key=lambda item: item[0], reverse=True)
    return [p[0] for p in pairs], [p[1] for p in pairs]


def _covariance(vectors):
    cov = [[0.0] * 3 for _ in range(3)]
    for p in vectors:
        for r in range(3):
            for c in range(r, 3):
                cov[r][c] += p[r] * p[c]
    for r in range(3):
        for c in range(r):
            cov[r][c] = cov[c][r]
    return cov


def _plane_basis(axis):
    ref = X if abs(axis.x) < 0.9 else Y
    u = ref.cross(axis).normalized()
    return u, axis.cross(u).normalized()


def _add_unique(candidates, vec, tol):
    if vec.length > 1e-7:
        vec = vec.normalized()
        if not any(abs(vec.dot(ex)) > tol for ex in candidates):
            candidates.append(vec)


def choose_closest_right_handed_matrix(axes):
    """Of the 24 right-handed signed permutations of ``axes``, the closest to world axes."""
    best_mat, best_trace = Matrix.Identity(3), -float("inf")
    for perm in itertools.permutations((0, 1, 2)):
        for sx, sy, sz in itertools.product((-1.0, 1.0), repeat=3):
            cx, cy, cz = axes[perm[0]] * sx, axes[perm[1]] * sy, axes[perm[2]] * sz
            if cx.cross(cy).dot(cz) > 0.5:
                mat = Matrix(((cx.x, cy.x, cz.x), (cx.y, cy.y, cz.y), (cx.z, cy.z, cz.z)))
                trace = mat[0][0] + mat[1][1] + mat[2][2]
                if trace > best_trace:
                    best_trace, best_mat = trace, mat
    return best_mat


class _AngularAlignment:
    """Score of 2D direction alignment with an orthogonal cross at angle ``ang``.

    Equivalent to ``sum(w * ((cos(4*(a - ang)) + 1) / 2) ** 2)`` over all (a, w), but
    O(1) per query: expanding the square gives cos(4x) and cos(8x) terms whose sums
    are precomputed once.
    """

    def __init__(self, angle_weights):
        self.total = sum(w for _, w in angle_weights)
        self.c4 = sum(w * math.cos(4 * a) for a, w in angle_weights)
        self.s4 = sum(w * math.sin(4 * a) for a, w in angle_weights)
        self.c8 = sum(w * math.cos(8 * a) for a, w in angle_weights)
        self.s8 = sum(w * math.sin(8 * a) for a, w in angle_weights)

    def __call__(self, ang):
        cos4 = self.c4 * math.cos(4 * ang) + self.s4 * math.sin(4 * ang)
        cos8 = self.c8 * math.cos(8 * ang) + self.s8 * math.sin(8 * ang)
        # ((c+1)/2)^2 = (c^2 + 2c + 1)/4 with c^2 = (1 + cos 2x)/2
        return 0.25 * (1.5 * self.total + 2.0 * cos4 + 0.5 * cos8)


def _projected_angles(weighted_vectors, u0, v0):
    out = []
    for vec, w in weighted_vectors:
        px, py = vec.dot(u0), vec.dot(v0)
        plen = math.hypot(px, py)
        if plen > 0.25:
            out.append((math.atan2(py, px), w * plen))
    return out


def _rect_area(points, ca, sa):
    us = [p.x * ca + p.y * sa for p in points]
    vs = [-p.x * sa + p.y * ca for p in points]
    return (max(us) - min(us)) * (max(vs) - min(vs))


# ---------------------------------------------------------------------------
# Geometry analysis
# ---------------------------------------------------------------------------

def get_convex_hull_data(world_verts):
    """Hull vertices, unique hull face normals and hull edge directions."""
    bm = bmesh.new()
    try:
        for v in world_verts:
            bm.verts.new(v)
        geom = bmesh.ops.convex_hull(bm, input=bm.verts)["geom"]
        hull_verts = [el.co.copy() for el in geom if isinstance(el, bmesh.types.BMVert)]
        normals, edges = [], []
        for el in geom:
            if isinstance(el, bmesh.types.BMFace) and el.normal.length > 1e-7:
                _add_unique(normals, el.normal, 0.99999)
            elif isinstance(el, bmesh.types.BMEdge):
                d = el.verts[1].co - el.verts[0].co
                if d.length > 1e-7:
                    edges.append(d.normalized())
        return hull_verts, normals, edges
    except (ValueError, RuntimeError):
        return list(world_verts), [], []
    finally:
        bm.free()


def detect_symmetry_axes(world_verts, hull_normals):
    """Up to two orthogonal normals of bilateral symmetry planes."""
    count = len(world_verts)
    if count < 4:
        return []

    centroid = sum(world_verts, Vector()) / count
    centered = [v - centroid for v in world_verts]
    lo = Vector((min(v[i] for v in world_verts) for i in range(3)))
    hi = Vector((max(v[i] for v in world_verts) for i in range(3)))
    diag = (hi - lo).length
    if diag < 1e-7:
        return []
    tol = diag * 0.025
    tol_sq = tol * tol

    kd = KDTree(count)
    for i, v in enumerate(world_verts):
        kd.insert(v, i)
    kd.balance()
    samples = world_verts[::max(1, count // 1500)]
    n_samples = len(samples)
    need = 0.78 * n_samples

    _, pca_axes = eigen_symmetric_3x3(_covariance(centered))
    candidates = []
    for cand in list(pca_axes) + hull_normals:
        _add_unique(candidates, cand, 0.9995)
    far = [centered[i] for _, i in sorted(((p.length, i) for i, p in enumerate(centered)), reverse=True)[:40]]
    for i in range(len(far)):
        for j in range(i + 1, len(far)):
            diff = far[i] - far[j]
            if diff.length > diag * 0.1:
                _add_unique(candidates, diff, 0.999)

    def evaluate(normal):
        matched, err = 0, 0.0
        for k, v in enumerate(samples):
            dist = kd.find(v - 2.0 * (v - centroid).dot(normal) * normal)[2]
            if dist <= tol:
                matched += 1
            elif matched + (n_samples - k - 1) < need:
                return None  # can no longer reach the required match ratio
            err += min(dist * dist, tol_sq)
        ratio = matched / n_samples
        if ratio < 0.78:
            return None

        # Refine: dominant direction of the vectors joining symmetric pairs.
        pairs, refined = [], normal
        for v in samples:
            co, _, dist = kd.find(v - 2.0 * (v - centroid).dot(normal) * normal)
            if dist <= tol:
                diff = v - co
                if diff.length > diag * 0.01:
                    pairs.append(diff if diff.dot(normal) >= 0.0 else -diff)
        if len(pairs) >= 3:
            refined = eigen_symmetric_3x3(_covariance(pairs))[1][0].normalized()
            if refined.dot(normal) < 0.0:
                refined = -refined
        return (round(ratio, 3), -err), refined

    def best_of(cands):
        best = None
        for cand in cands:
            res = evaluate(cand)
            if res is not None and (best is None or res[0] > best[0]):
                best = res
        return best

    first = best_of(candidates)
    if first is None:
        return []
    axis1 = first[1]

    u0, v0 = _plane_basis(axis1)
    ortho = []
    for cand in candidates:
        proj = cand - cand.dot(axis1) * axis1
        if proj.length > 0.2:
            ortho.append(proj.normalized())
    for deg in range(0, 180, 5):
        rad = math.radians(deg)
        ortho.append((u0 * math.cos(rad) + v0 * math.sin(rad)).normalized())

    second = best_of(ortho)
    if second is None:
        return [axis1]
    return [axis1, (second[1] - second[1].dot(axis1) * axis1).normalized()]


def align_remaining_axes_in_plane(world_verts, edge_dirs, face_normals, fixed_axis):
    """Two orthogonal axes in the plane normal to ``fixed_axis`` (2D OBB + topology)."""
    u0, v0 = _plane_basis(fixed_axis)
    pts = [Vector((v.dot(u0), v.dot(v0))) for v in world_verts]
    hull_idx = mathutils.geometry.convex_hull_2d(pts)
    hull = [pts[i] for i in hull_idx] or pts  # bounding rectangles only touch the hull

    min_area, obb_angles = float("inf"), []
    for i in range(len(hull_idx)):
        edge = hull[(i + 1) % len(hull)] - hull[i]
        if edge.length < 1e-8:
            continue
        ang = math.atan2(edge.y, edge.x) % (math.pi * 0.5)
        obb_angles.append(ang)
        min_area = min(min_area, _rect_area(hull, math.cos(ang), math.sin(ang)))

    topo = _projected_angles(edge_dirs + face_normals, u0, v0)
    align = _AngularAlignment(topo)

    best_angle, best_score = 0.0, -float("inf")
    for ang in [math.radians(d * 0.5) for d in range(180)] + obb_angles:
        ca, sa = math.cos(ang), math.sin(ang)
        obb_score = 0.0
        if 1e-12 < min_area < float("inf"):
            area = _rect_area(hull, ca, sa)
            if area > 1e-12:
                obb_score = min_area / area
        topo_score = align(ang) / align.total if align.total > 1e-8 else 0.0
        score = 0.65 * obb_score + 0.35 * topo_score
        if score > best_score:
            best_score, best_angle = score, ang

    axis_u = (u0 * math.cos(best_angle) + v0 * math.sin(best_angle)).normalized()
    return axis_u, fixed_axis.cross(axis_u).normalized()


def compute_pure_obb_axes(hull_verts, hull_normals, hull_edges):
    """Axes of the minimal-volume oriented bounding box (ties broken by area)."""
    candidates = list(hull_normals)
    if len(hull_edges) <= 30:
        unique = []
        for d in hull_edges:
            _add_unique(unique, d, 0.9999)
        for i in range(len(unique)):
            for j in range(i + 1, len(unique)):
                c = unique[i].cross(unique[j])
                if c.length > 1e-5:
                    _add_unique(candidates, c, 0.99999)

    best_axes = (X.copy(), Y.copy(), Z.copy())
    if not candidates or len(hull_verts) < 2:
        return best_axes

    best_score = (float("inf"), float("inf"))
    for z_axis in candidates:
        x0, y0 = _plane_basis(z_axis)
        zs = [v.dot(z_axis) for v in hull_verts]
        h = max(zs) - min(zs)
        pts = [Vector((v.dot(x0), v.dot(y0))) for v in hull_verts]
        hull_idx = mathutils.geometry.convex_hull_2d(pts)
        hull = [pts[i] for i in hull_idx]
        for i in range(len(hull)):
            edge = hull[(i + 1) % len(hull)] - hull[i]
            if edge.length < 1e-8:
                continue
            u2 = edge.normalized()
            v2 = Vector((-u2.y, u2.x))
            us = [p.dot(u2) for p in hull]
            vs = [p.dot(v2) for p in hull]
            w, d = max(us) - min(us), max(vs) - min(vs)
            score = (round(w * d * h, 7), round(2.0 * (w * d + w * h + d * h), 7))
            if score < best_score:
                best_score = score
                x_world = (x0 * u2.x + y0 * u2.y).normalized()
                best_axes = (x_world, z_axis.cross(x_world).normalized(), z_axis)
    return best_axes


def compute_topology_axes(edge_dirs, face_normals):
    """Orthogonal frame best aligned with the dominant edge and face directions."""
    vectors = edge_dirs + face_normals
    best_axes = (X.copy(), Y.copy(), Z.copy())
    if not vectors:
        return best_axes

    primaries = []
    for vec, _ in sorted(vectors, key=lambda item: item[1], reverse=True):
        _add_unique(primaries, vec, 0.995)
        if len(primaries) >= 25:
            break

    best_score = -float("inf")
    for z_axis in primaries:
        u0, v0 = _plane_basis(z_axis)
        z_score = sum(w * abs(vec.dot(z_axis)) ** 4 for vec, w in vectors)
        align = _AngularAlignment(_projected_angles(vectors, u0, v0))
        for deg in range(90):
            ang = math.radians(deg)
            score = z_score + align(ang)
            if score > best_score:
                best_score = score
                x_world = (u0 * math.cos(ang) + v0 * math.sin(ang)).normalized()
                best_axes = (x_world, z_axis.cross(x_world).normalized(), z_axis)
    return best_axes


def compute_recovered_rotation(mesh, matrix_world, mode='AUTO'):
    """Rotation (3x3) the object most likely had before its rotation was applied."""
    world_verts = [matrix_world @ v.co for v in mesh.vertices]
    if len(world_verts) < 2:
        return Matrix.Identity(3)
    rot = matrix_world.to_3x3()

    edge_dirs = []
    for e in mesh.edges:
        d = world_verts[e.vertices[1]] - world_verts[e.vertices[0]]
        if d.length > 1e-7:
            edge_dirs.append((d.normalized(), d.length))
    face_normals = [((rot @ p.normal).normalized(), p.area * 2.0)
                    for p in mesh.polygons if p.area > 1e-9 and p.normal.length > 1e-7]

    if mode == 'TOPOLOGY':
        return choose_closest_right_handed_matrix(compute_topology_axes(edge_dirs, face_normals))

    hull_verts, hull_normals, hull_edges = get_convex_hull_data(world_verts)
    if mode == 'AUTO':
        sym = detect_symmetry_axes(world_verts, hull_normals)
        if len(sym) >= 2:
            return choose_closest_right_handed_matrix((sym[0], sym[1], sym[0].cross(sym[1]).normalized()))
        if len(sym) == 1:
            ax2, ax3 = align_remaining_axes_in_plane(world_verts, edge_dirs, face_normals, sym[0])
            return choose_closest_right_handed_matrix((sym[0], ax2, ax3))

    return choose_closest_right_handed_matrix(compute_pure_obb_axes(hull_verts, hull_normals, hull_edges))


def revert_applied_rotation(obj, mode='AUTO'):
    """Give ``obj`` back its natural rotation without moving its mesh or its children."""
    if obj.type != 'MESH' or len(obj.data.vertices) < 2:
        return False
    if obj.data.users > 1:
        obj.data = obj.data.copy()  # don't counter-rotate other users of the mesh

    old = obj.matrix_world.copy()
    loc, _rot, scale = old.decompose()
    new = (Matrix.Translation(loc)
           @ compute_recovered_rotation(obj.data, old, mode).to_4x4()
           @ Matrix.Diagonal((scale.x, scale.y, scale.z, 1.0)))

    children = [(child, child.matrix_world.copy()) for child in obj.children]
    obj.data.transform(new.inverted() @ old)
    obj.data.update()
    obj.matrix_world = new
    for child, mat in children:
        child.matrix_world = mat
    return True
