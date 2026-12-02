"""Flip faces that show their back to the current view (red in Face Orientation)."""

from dataclasses import dataclass

import bmesh
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

# Sample points per face: its centre and each corner pulled this far towards the centre.
CORNER_PULL = 0.15
# A ray reaching the face within this fraction of its length is not blocked.
HIT_TOLERANCE = 1e-4


@dataclass
class View:
    eye: Vector  # viewer position (perspective)
    direction: Vector  # looking direction
    perspective: bool
    matrix: Matrix = None  # world -> clip space (perspective_matrix); None: no frustum test

    @classmethod
    def from_matrices(cls, view_matrix, perspective, perspective_matrix=None):
        """View from a 3D view's matrices. The view looks down its local -Z axis."""
        view_to_world = view_matrix.inverted()
        direction = (view_to_world.to_3x3() @ Vector((0.0, 0.0, -1.0))).normalized()
        return cls(view_to_world.translation.copy(), direction, perspective, perspective_matrix)

    def towards_viewer(self, point):
        return (self.eye - point) if self.perspective else -self.direction

    def on_screen(self, point):
        if self.matrix is None:
            return True
        clip = self.matrix @ point.to_4d()
        if clip.w <= 0.0:
            return False  # behind the viewer
        return abs(clip.x) <= clip.w and abs(clip.y) <= clip.w

    def ray_to(self, point):
        """(origin, direction, length) of the sight line reaching ``point``."""
        if self.perspective:
            offset = point - self.eye
            return self.eye, offset.normalized(), offset.length
        depth = (point - self.eye).dot(self.direction)
        return point - self.direction * depth, self.direction, depth


class _Target:
    """A mesh being processed: its BMesh and its faces in world space."""

    def __init__(self, obj, selected_only):
        self.obj = obj
        self.in_edit = obj.mode == 'EDIT'
        if self.in_edit:
            self.bm = bmesh.from_edit_mesh(obj.data)
        else:
            self.bm = bmesh.new()
            self.bm.from_mesh(obj.data)
        self.bm.normal_update()
        self.bm.verts.index_update()
        self.bm.faces.index_update()
        self.matrix = obj.matrix_world.copy()
        self.normal_matrix = self.matrix.inverted_safe().transposed().to_3x3()
        self.selected_only = selected_only

    def candidates(self):
        return [f for f in self.bm.faces
                if not f.hide and (f.select or not self.selected_only)]

    def world(self, co):
        return self.matrix @ co

    def finish(self, faces):
        if faces:
            bmesh.ops.reverse_faces(self.bm, faces=faces)
        if self.in_edit:
            bmesh.update_edit_mesh(self.obj.data)
        else:
            self.bm.to_mesh(self.obj.data)
            self.obj.data.update()
            self.bm.free()


def _occluders(context, targets):
    """BVH of everything visible in the viewport, with each target face's BVH index."""
    verts, polys, owner = [], [], {}
    for target in targets:
        base = len(verts)
        verts.extend(target.world(v.co) for v in target.bm.verts)
        for f in target.bm.faces:
            if f.hide:
                continue
            owner[(id(target), f.index)] = len(polys)
            polys.append([base + v.index for v in f.verts])

    target_objects = {t.obj for t in targets}
    depsgraph = context.evaluated_depsgraph_get()
    for obj in context.view_layer.objects:
        if (obj in target_objects or not obj.visible_get()
                or obj.type not in {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META'}
                or obj.display_type in {'WIRE', 'BOUNDS'}):  # cutters don't hide anything
            continue
        evaluated = obj.evaluated_get(depsgraph)
        try:
            mesh = evaluated.to_mesh()
        except RuntimeError:
            continue
        base = len(verts)
        verts.extend(obj.matrix_world @ v.co for v in mesh.vertices)
        polys.extend([base + i for i in p.vertices] for p in mesh.polygons)
        evaluated.to_mesh_clear()

    return BVHTree.FromPolygons(verts, polys, all_triangles=False), owner


def _is_visible(view, bvh, own_index, samples):
    for point in samples:
        if not view.on_screen(point):
            continue
        origin, direction, length = view.ray_to(point)
        if length <= 0.0:
            continue
        hit, _normal, index, distance = bvh.ray_cast(origin, direction, length * (1.0 + HIT_TOLERANCE))
        if hit is None or index == own_index or distance >= length * (1.0 - HIT_TOLERANCE):
            return True
    return False


def flip_back_faces(context, targets, view, visible_only=True):
    """Flip back-facing faces of ``targets`` (``(object, selected_only)`` pairs).

    With ``visible_only``, only faces the viewer can actually see are flipped: on
    screen, and not hidden behind other geometry (from any visible object). Returns
    the number of faces flipped.
    """
    items = [_Target(obj, selected_only) for obj, selected_only in targets]
    bvh, owner = _occluders(context, items) if visible_only else (None, {})

    flipped = 0
    for item in items:
        to_flip = []
        for f in item.candidates():
            normal = item.normal_matrix @ f.normal
            if normal.length_squared < 1e-20:
                continue  # degenerate face
            center = item.world(f.calc_center_median())
            if normal.dot(view.towards_viewer(center)) >= 0.0:
                continue  # already facing the viewer
            if visible_only:
                samples = [center] + [center.lerp(item.world(v.co), 1.0 - CORNER_PULL) for v in f.verts]
                if not _is_visible(view, bvh, owner.get((id(item), f.index)), samples):
                    continue
            to_flip.append(f)
        item.finish(to_flip)
        flipped += len(to_flip)
    return flipped
