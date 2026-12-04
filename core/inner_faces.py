"""Delete faces that can never be seen from outside (e.g. left inside by a boolean slash).

A face is inner when, from points just in front of it (on the side its normal points
to), the outside cannot be reached:

- sealed: no ray in the front hemisphere escapes. Faces buried in the solid (including
  the touching cut faces a slash leaves) and faces looking into a closed void.
- practically sealed: almost no ray escapes (under ``NEAR_SEALED``) and the space in
  front is a thin gap (opposite wall closer than ``THIN_GAP`` of the object size). This
  is the thin channel between a bevelled insert and the sharp corner of the slot it sits
  in: open at its ends, but only visible by looking straight down a hair-thin tunnel.
  Deep but wide holes (far walls) and grooves open along their length (many rays
  escape) are not affected.

A face is deleted only if its centre and points near each corner all qualify, so faces
that are only partly hidden are kept. Faces sharing their exact corners with another
face (the two sides of a slash cut) are inner by definition.
"""

import math
from collections import deque

import bmesh
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree

RAY_COUNT = 128  # directions over the sphere; about half fall in a face's front hemisphere
FINE_RAY_COUNT = 1024  # second, finer look before deleting a sealed face (narrow openings)
NEAR_SEALED = 0.03  # share of escaping rays below which a face in a thin gap is hidden
THIN_GAP = 0.02  # thin gap: opposite wall closer than this share of the object size
CORNER_PULL = 0.2  # corner samples are moved this far towards the face centre
TREE_EDGE = 0.02  # ray tree: triangles longer than this share of the object size are split
CORNER_RAY_COUNT = 32  # corners of a face whose centre is sealed only confirm it
FINE_PER_REGION = 4  # sealed faces of a patch given the fine look first
PATCH_SIZE = 64  # sealed regions are checked in patches of this many neighbouring faces


def _sphere_directions(count):
    golden = math.pi * (3.0 - math.sqrt(5.0))
    out = []
    for i in range(count):
        z = 1.0 - 2.0 * (i + 0.5) / count
        r = math.sqrt(max(0.0, 1.0 - z * z))
        out.append(Vector((r * math.cos(golden * i), r * math.sin(golden * i), z)))
    return out


DIRECTIONS = _sphere_directions(RAY_COUNT)
CORNER_DIRECTIONS = _sphere_directions(CORNER_RAY_COUNT)
FINE_DIRECTIONS = _sphere_directions(FINE_RAY_COUNT)


def _front(directions, normal):
    """Front-hemisphere directions, the face normal first, most direct ones first."""
    return [normal.normalized()] + sorted((d for d in directions if d.dot(normal) > 0.0),
                                          key=lambda d: -d.dot(normal))


def _sealed(bvh, point, directions):
    """True if no ray from ``point`` along ``directions`` escapes the geometry."""
    for d in directions:
        if bvh.ray_cast(point, d)[0] is None:
            return False
    return True


def _escape_share(bvh, point, directions, limit):
    """Share of rays escaping from ``point``; stops early once above ``limit``."""
    stop = int(limit * len(directions))
    escaped = 0
    for d in directions:
        if bvh.ray_cast(point, d)[0] is None:
            escaped += 1
            if escaped > stop:
                return 1.0
    return escaped / len(directions)


def _split_long(co, tris, limit):
    """Halve triangles across their longest edge until no edge is longer than ``limit``."""
    done = []
    while len(tris):
        a, b, c = co[tris[:, 0]], co[tris[:, 1]], co[tris[:, 2]]
        lengths = np.stack([np.linalg.norm(b - a, axis=1), np.linalg.norm(c - b, axis=1),
                            np.linalg.norm(a - c, axis=1)], axis=1)
        short = lengths.max(axis=1) <= limit
        done.append(tris[short])
        tris, longest = tris[~short], lengths[~short].argmax(axis=1)
        if not len(tris):
            break
        # Rotate each triangle so its longest edge is (0, 1), then split it at the middle.
        rolled = np.where(longest[:, None] == 0, tris,
                          np.where(longest[:, None] == 1, tris[:, [1, 2, 0]], tris[:, [2, 0, 1]]))
        middle = np.arange(len(co), len(co) + len(rolled))
        co = np.vstack([co, (co[rolled[:, 0]] + co[rolled[:, 1]]) * 0.5])
        tris = np.vstack([np.stack([rolled[:, 0], middle, rolled[:, 2]], axis=1),
                          np.stack([middle, rolled[:, 1], rolled[:, 2]], axis=1)])
    return co, np.vstack(done) if done else np.empty((0, 3), dtype=np.int64)


def ray_tree(bm, max_edge):
    """BVH of ``bm`` for ray tests, with long triangles split (same surface).

    Booleans and knife cuts leave long sliver triangles whose boxes overlap most rays;
    splitting them makes every ray several times cheaper.
    """
    bm.verts.index_update()
    co = np.array([v.co[:] for v in bm.verts], dtype=np.float64).reshape(-1, 3)
    tris = np.array([[l.vert.index for l in loops] for loops in bm.calc_loop_triangles()],
                    dtype=np.int64).reshape(-1, 3)
    co, tris = _split_long(co, tris, max_edge)
    return BVHTree.FromPolygons(co.tolist(), tris.tolist(), all_triangles=True)


def _coincident_faces(bm, tolerance):
    """Faces sharing their exact corner positions with another face (slash cut pairs)."""
    groups = {}
    for f in bm.faces:
        key = tuple(sorted(tuple(round(c / tolerance) for c in v.co) for v in f.verts))
        groups.setdefault(key, []).append(f)
    return {f for faces in groups.values() if len(faces) > 1 for f in faces}


def find_inner_faces(bm):
    """Faces of ``bm`` that cannot be seen from outside the geometry."""
    if not bm.faces:
        return []
    bm.normal_update()
    lo = Vector((min(v.co[i] for v in bm.verts) for i in range(3)))
    hi = Vector((max(v.co[i] for v in bm.verts) for i in range(3)))
    size = max((hi - lo).length, 1e-6)
    offset = size * 1e-4  # how far in front of the face the samples are taken

    coincident = _coincident_faces(bm, size * 1e-5)
    bvh = ray_tree(bm, TREE_EDGE * size)

    inner = list(coincident)
    sealed = []  # (face, centre sample): no coarse ray escapes, fine look pending
    for f in bm.faces:
        if f in coincident:
            continue
        normal = f.normal
        if normal.length_squared < 1e-20:
            continue
        center = f.calc_center_median()
        front = normal * offset
        corners = [center.lerp(v.co, 1.0 - CORNER_PULL) + front for v in f.verts]
        share = _escape_share(bvh, center + front, _front(DIRECTIONS, normal), NEAR_SEALED)
        if share > NEAR_SEALED:
            continue  # visible faces usually stop here, after a ray or two
        # Corners of a sealed centre only confirm it (coarse set); a nearly sealed
        # centre needs the shares measured as finely as at the centre.
        corner_dirs = _front(CORNER_DIRECTIONS if share == 0.0 else DIRECTIONS, normal)
        shares = [share]
        for p in corners:
            share = _escape_share(bvh, p, corner_dirs, NEAR_SEALED)
            if share > NEAR_SEALED:
                break
            shares.append(share)
        if len(shares) <= len(corners):
            continue
        if max(shares) == 0.0:
            sealed.append((f, center + front))
            continue
        if _thin_gap(bvh, center + front, normal, size):
            inner.append(f)

    for f, sample in _fine_checked(bvh, sealed):
        if f is not None:
            inner.append(f)
        elif _thin_gap(bvh, sample[1], sample[0].normal, size):
            inner.append(sample[0])
    return inner


def _thin_gap(bvh, point, normal, size):
    """Almost sealed faces are hidden only if the space in front is a thin gap."""
    hit = bvh.ray_cast(point, normal)
    return hit[0] is not None and hit[3] < THIN_GAP * size


def _fine_checked(bvh, sealed):
    """Second, finer look at the faces that look sealed (narrow openings).

    Sealed faces come in connected regions (the inside of a piece, a closed void),
    cut into patches of ``PATCH_SIZE`` neighbouring faces. A few faces spread over
    each patch are checked first; if none of them sees out, the whole patch is
    sealed. Otherwise every face of the patch is checked. Patches keep one narrow
    opening from sending a whole region (pieces joined by the knife) to the slow path.
    Yields ``(face, None)`` for sealed faces, ``(None, (face, sample))`` for the others.
    """
    pending = {f: p for f, p in sealed}
    seen = set()
    for start in pending:
        if start in seen:
            continue
        region, queue = [], deque([start])
        seen.add(start)
        while queue:
            f = queue.popleft()
            region.append(f)
            for e in f.edges:
                for g in e.link_faces:
                    if g in pending and g not in seen:
                        seen.add(g)
                        queue.append(g)

        def fine(f):
            return _sealed(bvh, pending[f], _front(FINE_DIRECTIONS, f.normal))

        for i in range(0, len(region), PATCH_SIZE):  # BFS order: patches are compact
            patch = region[i:i + PATCH_SIZE]
            step = max(1, len(patch) // FINE_PER_REGION)
            if all(fine(f) for f in patch[::step][:FINE_PER_REGION]):
                for f in patch:
                    yield f, None
                continue
            for f in patch:
                if fine(f):
                    yield f, None
                else:
                    yield None, (f, pending[f])


def delete_inner_faces(obj):
    """Remove the inner faces of mesh ``obj`` (object mode). Returns how many were removed."""
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        inner = find_inner_faces(bm)
        if inner:
            bmesh.ops.delete(bm, geom=inner, context='FACES')
            loose = [v for v in bm.verts if not v.link_faces]
            if loose:
                bmesh.ops.delete(bm, geom=loose, context='VERTS')
            bm.to_mesh(obj.data)
            obj.data.update()
        return len(inner)
    finally:
        bm.free()
