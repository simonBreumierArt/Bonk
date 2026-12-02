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

import bmesh
from mathutils import Vector
from mathutils.bvhtree import BVHTree

RAY_COUNT = 128  # directions over the sphere; about half fall in a face's front hemisphere
FINE_RAY_COUNT = 1024  # second, finer look before deleting a sealed face (narrow openings)
NEAR_SEALED = 0.03  # share of escaping rays below which a face in a thin gap is hidden
THIN_GAP = 0.02  # thin gap: opposite wall closer than this share of the object size
CORNER_PULL = 0.2  # corner samples are moved this far towards the face centre


def _sphere_directions(count):
    golden = math.pi * (3.0 - math.sqrt(5.0))
    out = []
    for i in range(count):
        z = 1.0 - 2.0 * (i + 0.5) / count
        r = math.sqrt(max(0.0, 1.0 - z * z))
        out.append(Vector((r * math.cos(golden * i), r * math.sin(golden * i), z)))
    return out


DIRECTIONS = _sphere_directions(RAY_COUNT)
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
    bvh = BVHTree.FromBMesh(bm)

    inner = list(coincident)
    for f in bm.faces:
        if f in coincident:
            continue
        normal = f.normal
        if normal.length_squared < 1e-20:
            continue
        directions = _front(DIRECTIONS, normal)
        center = f.calc_center_median()
        front = normal * offset
        samples = [center + front] + [center.lerp(v.co, 1.0 - CORNER_PULL) + front for v in f.verts]
        shares = []
        for p in samples:  # visible faces usually stop at the first sample
            share = _escape_share(bvh, p, directions, NEAR_SEALED)
            if share > NEAR_SEALED:
                break
            shares.append(share)
        if len(shares) < len(samples):
            continue
        if max(shares) == 0.0:
            # Looks sealed: look again more finely before deleting (narrow openings).
            if _sealed(bvh, samples[0], _front(FINE_DIRECTIONS, normal)):
                inner.append(f)
                continue
        # Almost sealed: hidden only if the space in front is a thin gap.
        hit = bvh.ray_cast(samples[0], normal)
        if hit[0] is not None and hit[3] < THIN_GAP * size:
            inner.append(f)
    return inner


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
