"""Remove the cross-section rings of a tube where it barely bends.

A tube is walked ring by ring from one end to the other (open ends, capped ends and
closed loops are supported). At each ring two bends are measured: how much the centre
line turns, and how much the side outline (radius along the length) turns, which
catches rounded ends. A ring is kept when the bending accumulated since the last kept
ring exceeds the angle threshold, or when its radius differs from that ring's by more
than ``RADIUS_CHANGE`` (gentle bulges and tapers on thin tubes barely bend the
outline); the end rings are always kept.
The other rings are dissolved, merging the faces on both sides.
"""

import math
from collections import deque

import bmesh
from mathutils import Vector

RADIUS_CHANGE = 0.1  # relative radius change (from the last kept ring) that keeps a ring

class NotATube(Exception):
    pass


def _components(bm):
    seen, parts = set(), []
    for start in bm.verts:
        if start in seen:
            continue
        part, queue = set(), deque([start])
        seen.add(start)
        while queue:
            v = queue.popleft()
            part.add(v)
            for e in v.link_edges:
                o = e.other_vert(v)
                if o not in seen:
                    seen.add(o)
                    queue.append(o)
        parts.append(part)
    return parts


def _edge_loop(edge, vert):
    """Verts of the edge loop through ``edge`` in a quad grid (walks both ways)."""
    def walk(e, v):
        out = []
        start = e
        while True:
            out.append(v)
            if len(v.link_edges) != 4:
                return out, False
            face_edges = {x for f in e.link_faces for x in f.edges}
            nxt = [x for x in v.link_edges if x is not e and x not in face_edges]
            if len(nxt) != 1:
                return out, False
            e = nxt[0]
            v = e.other_vert(v)
            if e is start:
                return out, True
    ring, closed = walk(edge, edge.other_vert(vert))
    if closed:
        return ring, True
    back, _ = walk(edge, vert)
    return back[::-1] + ring, False


def _start_ring(part):
    """First ring of a tube and whether the tube is a closed loop."""
    boundary = [v for v in part if v.is_boundary]
    if boundary:
        ring, queue = {boundary[0]}, deque([boundary[0]])
        while queue:
            v = queue.popleft()
            for e in v.link_edges:
                if e.is_boundary and e.other_vert(v) not in ring:
                    ring.add(e.other_vert(v))
                    queue.append(e.other_vert(v))
        return ring, False
    caps = [f for v in part for f in v.link_faces if len(f.verts) > 4]
    if caps:
        return set(caps[0].verts), False
    # Closed loop (e.g. a cyclic curve): the shorter of the two loops through a vertex
    # goes around the tube.
    v = next((v for v in part if len(v.link_edges) == 4), None)
    if v is None:
        raise NotATube
    loops = []
    for e in v.link_edges[:2]:
        loop, closed = _edge_loop(e, v)
        if closed:
            loops.append(loop)
    if not loops:
        raise NotATube
    return set(min(loops, key=len)), True


def _rings(part):
    """The tube's cross-section rings in order, as vertex sets."""
    start, cyclic = _start_ring(part)
    visited = set(start)
    last = None
    if cyclic:
        # Walk one way only: the neighbouring ring on the other side comes last.
        neighbours = {e.other_vert(v) for v in start for e in v.link_edges} - start
        seed = next(iter(neighbours))
        side, queue = {seed}, deque([seed])
        while queue:
            v = queue.popleft()
            for e in v.link_edges:
                o = e.other_vert(v)
                if o in neighbours and o not in side:
                    side.add(o)
                    queue.append(o)
        last = neighbours - side
        visited |= last

    rings, current = [start], start
    while True:
        nxt = {e.other_vert(v) for v in current for e in v.link_edges} - visited
        if not nxt:
            break
        visited |= nxt
        rings.append(nxt)
        current = nxt
    if last:
        rings.append(last)

    sizes = {len(r) for r in rings if len(r) > 1}  # single-vertex rings: cap poles
    if len(sizes) != 1 or sum(len(r) for r in rings) != len(part):
        raise NotATube
    return rings, cyclic


def _rings_to_remove(rings, cyclic, threshold):
    centers = [sum((v.co for v in r), Vector()) / len(r) for r in rings]
    radii = [sum((v.co - c).length for v in r) / len(r) for r, c in zip(rings, centers)]
    n = len(rings)

    def angle(a, b):
        return 0.0 if a.length < 1e-12 or b.length < 1e-12 else a.angle(b)

    def turn(i):
        """Centre-line bend plus outline bend (radius against distance along) at ring i."""
        prev, nxt = i - 1, (i + 1) % n
        before, after = centers[i] - centers[prev], centers[nxt] - centers[i]
        outline_before = Vector((before.length, radii[i] - radii[prev]))
        outline_after = Vector((after.length, radii[nxt] - radii[i]))
        return angle(before, after) + angle(outline_before, outline_after)

    remove = []
    first, end = (0, n) if cyclic else (1, n - 1)
    kept, turned = 0, 0.0
    for i in range(first, end):
        if len(rings[i]) == 1:
            continue  # cap pole
        turned += turn(i)
        radius_jump = abs(radii[i] - radii[kept]) > RADIUS_CHANGE * max(radii[kept], 1e-12)
        if i == 0 or turned >= threshold or radius_jump:
            kept, turned = i, 0.0
        else:
            remove.append(rings[i])
    return remove


def simplify_tube_bmesh(bm, angle):
    """Dissolve low-curvature rings in every tube of ``bm``.

    Returns ``(rings_removed, tubes_done, parts_skipped)``.
    """
    removed, done, skipped = 0, 0, 0
    ring_edges = []
    for part in _components(bm):
        try:
            rings, cyclic = _rings(part)
        except NotATube:
            skipped += 1
            continue
        done += 1
        for ring in _rings_to_remove(rings, cyclic, angle):
            removed += 1
            ring_edges.extend(e for v in ring for e in v.link_edges if e.other_vert(v) in ring)
    if ring_edges:
        bmesh.ops.dissolve_edges(bm, edges=list(set(ring_edges)), use_verts=True, use_face_split=False)
    return removed, done, skipped


def simplify_tube(obj, angle_degrees=10.0):
    """Simplify the mesh of ``obj`` (object mode). Returns ``simplify_tube_bmesh``'s tuple."""
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        result = simplify_tube_bmesh(bm, math.radians(angle_degrees))
        bm.to_mesh(obj.data)
    finally:
        bm.free()
    obj.data.update()
    return result
