"""Viewport overlay: every triangle coloured by the screen area it covers right now.

Red: tiny triangles (dense geometry, expensive to rasterise, candidates to remove).
Green: the target size (``density_target_px`` pixels per triangle). Blue: large ones.
The colour scale is logarithmic, from ``target / SPREAD`` (red) to ``target * SPREAD``
(blue).

The area is computed on the GPU: each vertex carries the three corners of its
triangle, and the vertex shader projects them with the current view. Orbiting and
zooming cost nothing; the vertex buffer of an object is rebuilt only when its
evaluated geometry changes (depsgraph update).
"""

import gpu
import blf
import bpy
import numpy as np
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader

SPREAD = 16.0  # colour scale: red at target / SPREAD, blue at target * SPREAD
ALPHA = 0.65
DEPTH_BIAS = 1e-3  # pulls the overlay towards the camera, relative to the depth range left

_VERTEX = """
void main()
{
    vec4 p = mvp * vec4(pos, 1.0);
    vec4 a = mvp * vec4(pa, 1.0);
    vec4 b = mvp * vec4(pb, 1.0);
    vec4 c = mvp * vec4(pc, 1.0);
    float area = 1e9;  // partly behind the camera: treat as large
    if (a.w > 0.0 && b.w > 0.0 && c.w > 0.0) {
        vec2 sa = a.xy / a.w * 0.5 * viewport;
        vec2 sb = b.xy / b.w * 0.5 * viewport;
        vec2 sc = c.xy / c.w * 0.5 * viewport;
        vec2 u = sb - sa;
        vec2 v = sc - sa;
        area = 0.5 * abs(u.x * v.y - u.y * v.x);
    }
    float t = clamp(log2(max(area, 1e-6) / target) / (2.0 * log2(spread)) + 0.5, 0.0, 1.0);
    float hue = t * 0.66;  /* 0 red, 0.33 green, 0.66 blue */
    vec3 rgb = clamp(abs(fract(hue + vec3(1.0, 2.0 / 3.0, 1.0 / 3.0)) * 6.0 - 3.0) - 1.0, 0.0, 1.0);
    color = vec4(rgb, alpha);
    gl_Position = p;
    gl_Position.z -= depthBias * (p.w - p.z);
}
"""

_FRAGMENT = """
void main()
{
    fragColor = color;
}
"""

_shader = None
_cache = {}  # object pointer -> batch
_handlers = []


def _get_shader():
    global _shader
    if _shader is None:
        info = gpu.types.GPUShaderCreateInfo()
        # One matrix (view projection x object, made on the CPU): push constants are
        # only guaranteed up to 128 bytes.
        info.push_constant('MAT4', "mvp")
        info.push_constant('VEC2', "viewport")
        info.push_constant('FLOAT', "target")
        info.push_constant('FLOAT', "spread")
        info.push_constant('FLOAT', "alpha")
        info.push_constant('FLOAT', "depthBias")
        info.vertex_in(0, 'VEC3', "pos")
        info.vertex_in(1, 'VEC3', "pa")
        info.vertex_in(2, 'VEC3', "pb")
        info.vertex_in(3, 'VEC3', "pc")
        interface = gpu.types.GPUStageInterfaceInfo("bonk_density_iface")
        interface.flat('VEC4', "color")
        info.vertex_out(interface)
        info.fragment_out(0, 'VEC4', "fragColor")
        info.vertex_source(_VERTEX)
        info.fragment_source(_FRAGMENT)
        _shader = gpu.shader.create_from_info(info)
    return _shader


def _batch(obj, depsgraph):
    """Vertex buffer of the evaluated triangles of ``obj`` (cached)."""
    key = obj.original.as_pointer()
    batch = _cache.get(key)
    if batch is not None:
        return batch
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        mesh.calc_loop_triangles()
        co = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
        mesh.vertices.foreach_get("co", co)
        tris = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get("vertices", tris)
    finally:
        evaluated.to_mesh_clear()
    corners = co.reshape(-1, 3)[tris.reshape(-1, 3)]  # (triangles, 3 corners, xyz)
    if not len(corners):
        _cache[key] = None
        return None
    pos = corners.reshape(-1, 3)
    data = {"pos": pos}
    for name, corner in (("pa", 0), ("pb", 1), ("pc", 2)):
        data[name] = np.ascontiguousarray(np.repeat(corners[:, corner], 3, axis=0))
    batch = batch_for_shader(_get_shader(), 'TRIS', data)
    _cache[key] = batch
    return batch


def _objects(context, scope):
    if scope == 'SELECTED':
        candidates = context.selected_objects
    else:
        candidates = context.visible_objects
    space = context.space_data  # respects local view and per-viewport hiding
    return [o for o in candidates if o.type == 'MESH' and o.visible_get(viewport=space)]


def _draw_view():
    context = bpy.context
    settings = getattr(context.scene, "bonk", None)
    region, view = context.region, context.region_data
    if settings is None or not settings.show_tri_density or view is None:
        return
    objects = _objects(context, settings.density_scope)
    if not objects:
        return
    depsgraph = context.evaluated_depsgraph_get()
    shader = _get_shader()
    gpu.state.depth_test_set('LESS_EQUAL')
    gpu.state.depth_mask_set(False)
    gpu.state.blend_set('ALPHA')
    shader.bind()
    shader.uniform_float("viewport", (region.width, region.height))
    shader.uniform_float("target", settings.density_target_px)
    shader.uniform_float("spread", SPREAD)
    shader.uniform_float("alpha", ALPHA)
    shader.uniform_float("depthBias", DEPTH_BIAS)
    for obj in objects:
        batch = _batch(obj, depsgraph)
        if batch is None:
            continue
        shader.uniform_float("mvp", view.perspective_matrix @ obj.matrix_world)
        batch.draw(shader)
    gpu.state.blend_set('NONE')
    gpu.state.depth_test_set('NONE')


def _draw_legend():
    context = bpy.context
    settings = getattr(context.scene, "bonk", None)
    if settings is None or not settings.show_tri_density:
        return
    x, y, width, height = 20, 30, 220, 10
    steps = 32
    positions, colors = [], []
    for i in range(steps):
        t0, t1 = i / steps, (i + 1) / steps
        hue = (t0 + t1) * 0.5 * 0.66
        rgb = [min(max(abs(((hue + o) % 1.0) * 6.0 - 3.0) - 1.0, 0.0), 1.0) for o in (1.0, 2 / 3, 1 / 3)]
        x0, x1 = x + width * t0, x + width * t1
        quad = [(x0, y), (x1, y), (x1, y + height), (x0, y), (x1, y + height), (x0, y + height)]
        positions += quad
        colors += [(*rgb, 1.0)] * 6
    shader = gpu.shader.from_builtin('SMOOTH_COLOR')
    gpu.state.blend_set('ALPHA')
    batch_for_shader(shader, 'TRIS', {"pos": positions, "color": colors}).draw(shader)
    gpu.state.blend_set('NONE')

    target = settings.density_target_px
    font = 0
    blf.size(font, 11)
    blf.color(font, 1.0, 1.0, 1.0, 0.9)
    for t, text in ((0.0, f"{target / SPREAD:g} px"), (0.5, f"{target:g}"),
                    (1.0, f"{target * SPREAD:g} px")):
        w, _h = blf.dimensions(font, text)
        blf.position(font, x + width * t - w * t, y + height + 5, 0)
        blf.draw(font, text)
    blf.position(font, x, y - 15, 0)
    blf.draw(font, "Pixels per triangle (red: dense)")


@persistent
def _on_depsgraph_update(_scene, depsgraph):
    for update in depsgraph.updates:
        if update.is_updated_geometry and isinstance(update.id, bpy.types.Object):
            _cache.pop(update.id.original.as_pointer(), None)


@persistent
def _on_load(_dummy):
    _cache.clear()


def redraw_views():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


def on_toggle(_settings, _context):
    """Property update: drop the cache (meshes may have changed) and redraw."""
    _cache.clear()
    redraw_views()


def register():
    space = bpy.types.SpaceView3D
    _handlers.append(space.draw_handler_add(_draw_view, (), 'WINDOW', 'POST_VIEW'))
    _handlers.append(space.draw_handler_add(_draw_legend, (), 'WINDOW', 'POST_PIXEL'))
    bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph_update)
    bpy.app.handlers.load_post.append(_on_load)


def unregister():
    global _shader
    for handler in _handlers:
        bpy.types.SpaceView3D.draw_handler_remove(handler, 'WINDOW')
    _handlers.clear()
    if _on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph_update)
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    _cache.clear()
    _shader = None
