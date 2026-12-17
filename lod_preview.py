"""LOD preview workspace: one 3D view per LOD, each seen from its switch distance.

After Make LODs, the "LOD" workspace (created on first use by duplicating the current
one) is rebuilt: every area but the main 3D view is closed, the view is split into a
grid with one cell per LOD, and each cell shows its LOD alone (local view) from the
distance at which it switches in, i.e. where the object covers that LOD's screen size
(``distance_lod.screen_sizes``) of the view height (LOD0: the full height).

With the Preview option the user is left in that workspace, with the triangle density
overlay switched off; without it, the workspace is still rebuilt (ready to look at
later), then the window goes back to the workspace it was in and the density overlay is
left as it was. The views are kept clean either way: no sidebar (N panel), no overlays.

Each view's lens is set so its vertical field of view is ``distance_lod.REPORT_FOV``,
the angle the distances in the Make LODs report are computed for. Blender's viewport
camera has a 72 mm sensor (36 mm with a x2 zoom), fitted to the longer side of the view.

Screen operators only see their result after the window has been refreshed, so the
layout is built by a generator stepped by a timer, one change per step.

Each view is labelled with the Unreal "Screen Size" to enter for its LOD, computed the
way Unreal does (``ComputeBoundsScreenSize``): the diameter of the mesh's bounding
sphere projected on screen, as a fraction of the screen height, with
``ScreenMultiple = max(P[0][0], P[1][1]) / 2`` taken from the projection matrix. The
sphere is Unreal's mesh bounds: centred on the LOD0 bounding box, radius out to the
farthest vertex, the same for every LOD. The label also shows the value for the view
as it is now, so it can be read while zooming.
"""

import math

import blf
import bpy
import numpy as np
from mathutils import Vector

from .core import distance_lod

WORKSPACE_NAME = "LOD"
VIEWPORT_SENSOR = 72.0  # mm: DEFAULT_SENSOR_WIDTH (36) times the perspective zoom (2)
STEP = 0.05  # seconds between two layout steps
MAX_WAIT_STEPS = 200  # steps to wait for the workspace switch before giving up (10 s: the
#                       first switch after Blender starts can be slow, shaders compiling)

MIN_DISTANCE = 0.01  # m: Unreal clamps the distance to 1 cm
LINE_HEIGHT = 18

_labels = {}  # SpaceView3D pointer -> _Label drawn in that view
_handlers = []


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def show(context, lods, object_size, preview=True):
    """Lay out ``lods`` (``[(level, object, screen_size)]``, LOD0 first) in the LOD workspace.

    ``preview``: stay in that workspace, density overlay off. Otherwise the
    window returns to the current workspace once the layout is built.
    """
    window = context.window
    if window is None or bpy.app.background or not lods or object_size <= 0:
        return

    if preview:
        context.scene.bonk.show_tri_density = False  # clean views: the shading is what matters

    bounds = _BoundsSphere(lods[0][1])  # Unreal bounds come from LOD0, for every LOD
    entries = []
    for level, obj, screen_size in lods:
        obj.data.calc_loop_triangles()
        distance = distance_lod.switch_distance(screen_size, object_size)
        screen = unreal_screen_size(bounds.radius, distance,
                                    0.5 / math.tan(distance_lod.REPORT_FOV * 0.5))
        title = (f"LOD{level}   switch at {distance:.1f} m   "
                 f"{len(obj.data.loop_triangles):,} tris")
        entries.append((obj.name, distance, _Label(title, screen, bounds)))

    # Everything touching the screen happens in the timer, after the operator has
    # returned: duplicating the workspace while Make LODs is still running made
    # Blender crash later, when the preview closed areas (ui_handler_panel).
    steps = _build(window, entries, return_to=None if preview else window.workspace)

    def step():
        try:
            next(steps)
        except (StopIteration, ReferenceError):  # done, or the window / workspace went away
            return None
        return STEP

    bpy.app.timers.register(step, first_interval=STEP)


def unreal_screen_size(radius, distance, screen_multiple):
    """Unreal's ``ComputeBoundsScreenSize``: projected sphere diameter / screen height."""
    return 2.0 * screen_multiple * radius / max(distance, MIN_DISTANCE)


class _BoundsSphere:
    """Unreal mesh bounds (``FBoxSphereBounds`` of the vertices), in world space."""

    def __init__(self, obj):
        mesh = obj.data
        co = np.empty(len(mesh.vertices) * 3, dtype=np.float64)
        mesh.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3)
        if len(co):
            center = (co.min(axis=0) + co.max(axis=0)) * 0.5
            radius = float(np.sqrt(((co - center) ** 2).sum(axis=1).max()))
        else:
            center, radius = np.zeros(3), 0.0
        self.object_name = obj.name
        self.local_center = Vector(center)
        self.local_radius = radius
        self.center, self.radius = self.world(obj)

    def world(self, obj):
        scale = max(abs(s) for s in obj.matrix_world.to_scale())
        return obj.matrix_world @ self.local_center, self.local_radius * scale


class _Label:
    def __init__(self, title, screen_size, bounds):
        self.title = title
        self.screen_size = screen_size  # Unreal Screen Size at the switch distance
        self.bounds = bounds

    def lines(self, view):
        px = self.screen_size * distance_lod.REFERENCE_HEIGHT
        target = (f"Unreal Screen Size {self.screen_size:.3f}   "
                  f"({100 * self.screen_size:.1f}% of height, {px:.0f} px @{distance_lod.REFERENCE_HEIGHT}p)")
        now = self._current(view)
        if now is not None:
            target += f"   now {now:.3f}"
        return [self.title, target]

    def _current(self, view):
        """Screen Size of the bounds in ``view`` (RegionView3D), as Unreal computes it."""
        if view is None or not view.is_perspective:
            return None
        obj = bpy.data.objects.get(self.bounds.object_name)
        center, radius = self.bounds.world(obj) if obj is not None else (self.bounds.center,
                                                                          self.bounds.radius)
        projection = view.window_matrix
        multiple = 0.5 * max(projection[0][0], projection[1][1])
        eye = view.view_matrix.inverted().translation
        return unreal_screen_size(radius, (center - eye).length, multiple)


def _lod_workspace(window):
    workspace = bpy.data.workspaces.get(WORKSPACE_NAME)
    if workspace is not None:
        return workspace
    before = set(bpy.data.workspaces)
    with bpy.context.temp_override(window=window):
        bpy.ops.workspace.duplicate()
    workspace = next(w for w in bpy.data.workspaces if w not in before)
    workspace.name = WORKSPACE_NAME
    return workspace


# ---------------------------------------------------------------------------
# Layout (generator: each ``yield`` lets the window refresh)
# ---------------------------------------------------------------------------

def _build(window, entries, return_to=None):
    """Build the layout; with ``return_to``, switch back to that workspace at the end.

    The screen operators need the LOD workspace to be the window's, so it is shown
    while being built even when the user is to be taken back.
    """
    workspace = _lod_workspace(window)
    window.workspace = workspace  # takes effect on the next window refresh
    yield
    for _ in range(MAX_WAIT_STEPS):
        if window.workspace == workspace:
            break
        yield
    else:
        return
    try:
        yield from _layout(window, entries)
    finally:
        if return_to is not None and return_to != workspace:
            try:
                window.workspace = return_to
            except ReferenceError:  # the workspace was deleted meanwhile
                pass


def _layout(window, entries):
    yield  # let the new screen get its geometry
    screen = window.screen

    main = _main_view(screen)
    # One close per step: closing several areas before the window refreshes leaves
    # UI handlers pointing at freed panels (crash in ui_handler_panel, seen with an
    # asset browser area).
    while True:
        others = [a for a in screen.areas if a != main]
        if not others:
            break
        if _area_op(bpy.ops.screen.area_close, window, screen, others[0]) != {'FINISHED'}:
            break
        yield
    _exit_local_view(window, screen, main)  # split copies would inherit it
    yield

    _labels.clear()
    cells = []
    rows = yield from _split(window, screen, main, len(_row_sizes(len(entries))), 'HORIZONTAL')
    for row, count in zip(rows, _row_sizes(len(entries))):
        cells += yield from _split(window, screen, row, count, 'VERTICAL')
    yield  # the new areas get their size

    view_layer = window.view_layer
    selected = [o.name for o in view_layer.objects if o.select_get(view_layer=view_layer)]
    active = view_layer.objects.active
    for area, (name, distance, label) in zip(cells, entries):
        obj = bpy.data.objects.get(name)
        if obj is not None:
            _show_object(window, screen, area, view_layer, obj, distance, label)

    for obj in view_layer.objects:
        obj.select_set(obj.name in selected, view_layer=view_layer)
    view_layer.objects.active = active


def _row_sizes(count):
    """Views per row: one row up to 3 views, then a grid of up to 3 columns."""
    if count <= 3:
        return [count]
    columns = math.ceil(math.sqrt(count))
    rows = math.ceil(count / columns)
    base, extra = divmod(count, rows)
    return [base + 1] * extra + [base] * (rows - extra)


def _split(window, screen, area, parts, direction):
    """Split ``area`` into ``parts`` equal areas; returns them top to bottom / left to right.

    A split gives the new area the ``factor`` part on the left (vertical) or at the
    bottom (horizontal); the original area keeps the rest and is split again.
    """
    pieces = []
    for remaining in range(parts, 1, -1):
        before = {a.as_pointer() for a in screen.areas}
        _area_op(bpy.ops.screen.area_split, window, screen, area,
                 direction=direction, factor=1.0 / remaining)
        new = next((a for a in screen.areas if a.as_pointer() not in before), None)
        if new is None:  # area too small to split: fewer views
            break
        pieces.append(new)
        yield
    pieces.append(area)
    if direction == 'HORIZONTAL':
        pieces.reverse()
    return pieces


def _main_view(screen):
    views = [a for a in screen.areas if a.type == 'VIEW_3D']
    if views:
        return max(views, key=lambda a: a.width * a.height)
    area = max(screen.areas, key=lambda a: a.width * a.height)
    area.type = 'VIEW_3D'
    return area


def _window_region(area):
    return next(r for r in area.regions if r.type == 'WINDOW')


def _area_op(op, window, screen, area, **kwargs):
    with bpy.context.temp_override(window=window, screen=screen, area=area,
                                   region=_window_region(area)):
        try:
            return op(**kwargs)
        except RuntimeError:
            return {'CANCELLED'}


def _exit_local_view(window, screen, area):
    if area.spaces.active.local_view is not None:
        _area_op(bpy.ops.view3d.localview, window, screen, area, frame_selected=False)


# ---------------------------------------------------------------------------
# One view
# ---------------------------------------------------------------------------

def _show_object(window, screen, area, view_layer, obj, distance, label):
    """Show ``obj`` alone in ``area``, centred, from ``distance``."""
    space = area.spaces.active
    _exit_local_view(window, screen, area)
    for other in view_layer.objects:
        other.select_set(other == obj, view_layer=view_layer)
    _area_op(bpy.ops.view3d.localview, window, screen, area, frame_selected=False)

    region = _window_region(area)
    space.lens = _lens_for_vertical_fov(region.width, region.height, distance_lod.REPORT_FOV)
    space.clip_end = max(space.clip_end, 4.0 * distance)
    space.show_region_ui = False  # no N panel
    space.overlay.show_overlays = False
    view = space.region_3d
    view.view_perspective = 'PERSP'
    view.view_location = label.bounds.center  # Unreal measures from the bounds origin
    view.view_distance = distance
    _labels[space.as_pointer()] = label
    area.tag_redraw()


def _lens_for_vertical_fov(width, height, fov):
    """Viewport lens (mm) giving a vertical field of view ``fov`` in a ``width x height`` view."""
    half = VIEWPORT_SENSOR * 0.5 / math.tan(fov * 0.5)
    lens = half * height / width if width >= height else half  # sensor fitted to the longer side
    return min(max(lens, 1.0), 5000.0)


# ---------------------------------------------------------------------------
# Labels
# ---------------------------------------------------------------------------

def _draw_label():
    context = bpy.context
    space = context.space_data
    label = _labels.get(space.as_pointer()) if space is not None else None
    if label is None:
        return
    font = 0
    blf.size(font, 13)
    blf.color(font, 1.0, 1.0, 1.0, 0.95)
    blf.enable(font, blf.SHADOW)
    blf.shadow(font, 3, 0.0, 0.0, 0.0, 0.8)
    lines = label.lines(context.region_data)
    left = 20 + _toolbar_width(context.area)
    for i, text in enumerate(reversed(lines)):  # bottom up
        blf.position(font, left, 70 + i * LINE_HEIGHT, 0)
        blf.draw(font, text)
    blf.disable(font, blf.SHADOW)


def _toolbar_width(area):
    """Width of the toolbar drawn over the view (region overlap), 0 when hidden."""
    if area is None:
        return 0
    tools = next((r for r in area.regions if r.type == 'TOOLS'), None)
    return tools.width if tools is not None and tools.width > 1 else 0


def register():
    _handlers.append(bpy.types.SpaceView3D.draw_handler_add(_draw_label, (), 'WINDOW', 'POST_PIXEL'))


def unregister():
    for handler in _handlers:
        bpy.types.SpaceView3D.draw_handler_remove(handler, 'WINDOW')
    _handlers.clear()
    _labels.clear()
