"""Build text as quads UV-mapped onto the "StateSecret" letter atlas.

The atlas is a 2048 px texture with 40 glyphs (A-Z, 0-9, ( ) ; ?) in six rows, white
on transparent, proportionally spaced. Each glyph below was measured from the texture:
``char: (left, right, cap_top, baseline, bottom)`` in pixels, origin at the top left.
``bottom`` is below ``baseline`` for the glyphs with a descender (Q, ;).
"""

import bpy

MATERIAL_NAME = "StateSecret_id"
ATLAS_SIZE = 2048
CAP_HEIGHT = 229  # pixels between cap top and baseline
PAD = 2  # pixels of margin kept around each glyph (anti-aliased edges)
SPACE_WIDTH = 0.45  # in letter heights

GLYPHS = {
    'A': (44, 381, 41, 270, 270), 'B': (396, 690, 41, 270, 270), 'C': (726, 1019, 41, 270, 270),
    'D': (1055, 1348, 41, 270, 270), 'E': (1384, 1677, 41, 270, 270), 'F': (1713, 2006, 41, 270, 270),
    'G': (42, 335, 353, 582, 582), 'H': (371, 664, 353, 582, 582), 'I': (700, 759, 353, 582, 582),
    'J': (793, 1086, 353, 582, 582), 'K': (1122, 1401, 353, 582, 582), 'L': (1427, 1680, 353, 582, 582),
    'M': (1715, 2008, 353, 582, 582),
    'N': (42, 319, 666, 895, 895), 'O': (354, 647, 666, 895, 895), 'P': (683, 976, 666, 895, 895),
    'Q': (1012, 1330, 666, 895, 912), 'R': (1349, 1644, 666, 895, 895), 'S': (1678, 1976, 666, 895, 895),
    'T': (42, 307, 979, 1207, 1207), 'U': (343, 637, 979, 1207, 1207), 'V': (674, 1011, 979, 1207, 1207),
    'W': (1028, 1376, 979, 1207, 1207), 'X': (1416, 1700, 979, 1207, 1207), 'Y': (1737, 2018, 979, 1207, 1207),
    'Z': (42, 295, 1291, 1520, 1520), '(': (330, 406, 1291, 1520, 1520), ')': (442, 518, 1291, 1520, 1520),
    '1': (569, 703, 1291, 1520, 1520), '2': (737, 1030, 1291, 1520, 1520), '3': (1066, 1359, 1291, 1520, 1520),
    '4': (1409, 1688, 1291, 1520, 1520), '5': (1724, 2018, 1291, 1520, 1520),
    '6': (42, 335, 1604, 1833, 1833), '7': (372, 645, 1604, 1833, 1833), '8': (672, 965, 1604, 1833, 1833),
    '9': (1001, 1294, 1604, 1833, 1833), '0': (1330, 1623, 1604, 1833, 1833),
    ';': (1659, 1717, 1604, 1833, 1875), '?': (1744, 2037, 1604, 1833, 1833),
}


def unsupported_characters(text):
    """Characters of ``text`` that the atlas cannot show (spaces are fine)."""
    return sorted({c for c in text.upper() if c != " " and c not in GLYPHS})


def _glyph_quads(text, height, spacing):
    """Yield ``(corners, uvs)`` per glyph, left-aligned on a baseline at y = 0."""
    scale = height / CAP_HEIGHT  # scene units per atlas pixel
    x = 0.0
    for char in text.upper():
        if char == " ":
            x += height * SPACE_WIDTH
            continue
        glyph = GLYPHS.get(char)
        if glyph is None:
            continue
        left, right, cap_top, baseline, bottom = glyph
        left, right, top, bottom = left - PAD, right + PAD, cap_top - PAD, bottom + PAD

        x0, x1 = x, x + (right - left) * scale
        y0, y1 = (baseline - bottom) * scale, (baseline - top) * scale
        u0, u1 = left / ATLAS_SIZE, right / ATLAS_SIZE
        v0, v1 = 1.0 - bottom / ATLAS_SIZE, 1.0 - top / ATLAS_SIZE
        yield ((x0, y0, 0.0), (x1, y0, 0.0), (x1, y1, 0.0), (x0, y1, 0.0)), \
              ((u0, v0), (u1, v0), (u1, v1), (u0, v1))
        x = x1 + height * spacing - 2 * PAD * scale  # pads overlap the spacing


def build_text_mesh(text, height=0.1, spacing=0.15, align='LEFT', name="TextDecal"):
    """Mesh with one UV-mapped quad per character, baseline on the X axis, facing +Z."""
    quads = list(_glyph_quads(text, height, spacing))
    verts, faces, uvs = [], [], []
    for corners, quad_uvs in quads:
        faces.append(tuple(range(len(verts), len(verts) + 4)))
        verts.extend(corners)
        uvs.extend(quad_uvs)

    if verts and align != 'LEFT':
        width = max(v[0] for v in verts) - min(v[0] for v in verts)
        shift = -width / 2.0 if align == 'CENTER' else -width
        verts = [(x + shift, y, z) for x, y, z in verts]

    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    uv_layer = mesh.uv_layers.new(name="UVMap")
    for loop_index, uv in enumerate(uvs):  # from_pydata keeps one loop per corner, in order
        uv_layer.data[loop_index].uv = uv
    mesh.materials.append(bpy.data.materials.get(MATERIAL_NAME) or bpy.data.materials.new(MATERIAL_NAME))
    mesh.update()
    return mesh


def add_text_decal(context, text, height=0.1, spacing=0.15, align='LEFT'):
    """Create the text object at the 3D cursor (location and rotation), selected and active."""
    name = "Text_" + "".join(c for c in text.upper() if c in GLYPHS or c == " ").strip().replace(" ", "_")
    mesh = build_text_mesh(text, height, spacing, align, name=name[:60] or "Text")
    obj = bpy.data.objects.new(mesh.name, mesh)
    context.collection.objects.link(obj)

    obj.matrix_world = context.scene.cursor.matrix.copy()  # cursor location and rotation

    for other in context.selected_objects:
        other.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj
    return obj
