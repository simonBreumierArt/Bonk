"""Turn collection instances into real objects while keeping their Boolean results.

Blender's "Make Instances Real" copies each object with its modifiers, but the copied
Boolean modifiers still point at the original cutters, which are not where the
instance is, so the result changes. Two fixes live here:

* :func:`bake_instances` (used by the LOD export) flattens each instance from the
  evaluated depsgraph: modifiers applied, placed with the instance's world matrix.
* :func:`make_instances_real` (Bake Collection Instance) keeps everything editable:
  objects *and* cutters are copied to the instance's transform and the copied
  modifiers are re-targeted to the copied cutters.
"""

import bpy
from mathutils import Matrix

from .utils import is_collection_instance

CUTTERS_COLLECTION = "Cutters"


def is_cutter(obj):
    """Boolean cutters are displayed as wire/bounds; they are never baked."""
    return obj.display_type in {'WIRE', 'BOUNDS'}


def _mesh_from_instance(src):
    # No depsgraph argument on purpose: passing one re-evaluates the object and drops
    # part of the modifier stack for instances.
    mesh = bpy.data.meshes.new_from_object(src)
    # The mesh only carries data materials: apply what the slots really show
    # (object-linked materials). Extra entries (e.g. from Boolean cutters) are kept.
    # ``src`` is evaluated, so are its slot materials: always store the original
    # datablock, an evaluated copy in real data is a dangling pointer (crash).
    for index, slot in enumerate(src.material_slots):
        if slot.material is None:
            continue
        material = slot.material.original
        if index < len(mesh.materials):
            mesh.materials[index] = material
        else:
            mesh.materials.append(material)
    for index, material in enumerate(mesh.materials):
        if material is not None and material.is_evaluated:
            mesh.materials[index] = material.original
    return mesh


def bake_instances(instancers, name_suffix=""):
    """Create real, unlinked mesh objects for every visible instance of ``instancers``.

    Nested instances are included; mesh/curve objects only, cutters skipped.
    Returns a list of ``(instancer, baked_object)`` pairs.
    """
    instancers = {o for o in instancers if is_collection_instance(o)}
    if not instancers:
        return []

    depsgraph = bpy.context.evaluated_depsgraph_get()
    depsgraph.update()

    baked = []
    for instance in depsgraph.object_instances:
        if not instance.is_instance or instance.parent is None:
            continue
        parent = instance.parent.original
        if parent not in instancers:
            continue
        src = instance.object  # evaluated: modifiers already applied
        if src.original.type not in {'MESH', 'CURVE'} or is_cutter(src.original):
            continue
        obj = bpy.data.objects.new(src.original.name + name_suffix, _mesh_from_instance(src))
        obj.matrix_world = instance.matrix_world.copy()
        baked.append((parent, obj))
    return baked


def remove_baked(objects):
    for obj in objects:
        mesh = obj.data
        bpy.data.objects.remove(obj)
        if mesh is not None and mesh.users == 0:
            bpy.data.meshes.remove(mesh)


# ---------------------------------------------------------------------------
# Editable copy: keep modifiers, copy and re-target the cutters
# ---------------------------------------------------------------------------

def _object_pointer_props(struct):
    for prop in struct.bl_rna.properties:
        if (prop.type == 'POINTER' and not prop.is_readonly
                and getattr(prop.fixed_type, "identifier", "") == 'Object'):
            yield prop.identifier


def _idprop_items(struct):
    """Custom-property items (e.g. Geometry Nodes inputs); empty if unsupported."""
    try:
        return [(key, struct[key]) for key in struct.keys()]
    except TypeError:
        return []


def _referenced_objects(obj):
    """Objects the modifiers/constraints of ``obj`` depend on (Boolean cutters, ...)."""
    for owner in (*obj.modifiers, *obj.constraints):
        for name in _object_pointer_props(owner):
            target = getattr(owner, name)
            if target is not None:
                yield target
        for _key, value in _idprop_items(owner):
            if isinstance(value, bpy.types.Object):
                yield value
        if getattr(owner, "operand_type", None) == 'COLLECTION' and owner.collection:
            yield from owner.collection.all_objects


def _objects_to_copy(collection):
    """All objects of ``collection`` plus everything their modifiers depend on."""
    result = list(collection.all_objects)
    seen = set(result)
    i = 0
    while i < len(result):
        for target in _referenced_objects(result[i]):
            if target not in seen:
                seen.add(target)
                result.append(target)
        i += 1
    return result


def _remap_references(owner, obj_map, col_map):
    for name in _object_pointer_props(owner):
        target = getattr(owner, name)
        if target in obj_map:
            setattr(owner, name, obj_map[target])
    for key, value in _idprop_items(owner):
        if isinstance(value, bpy.types.Object) and value in obj_map:
            owner[key] = obj_map[value]
    if getattr(owner, "operand_type", None) == 'COLLECTION' and owner.collection in col_map:
        owner.collection = col_map[owner.collection]


def _operand_collection(mod):
    if mod.type == 'BOOLEAN' and mod.operand_type == 'COLLECTION':
        return mod.collection
    return None


def _boolean_cutters(objects):
    """Objects used by a Boolean (object or collection operand), plus wire/bounds objects."""
    result = {o for o in objects if is_cutter(o)}
    for obj in objects:
        for mod in obj.modifiers:
            if mod.type != 'BOOLEAN':
                continue
            if mod.operand_type == 'OBJECT' and mod.object is not None:
                result.add(mod.object)
            elif mod.collection is not None:
                result.update(mod.collection.all_objects)
    return result


def cutters_collection(exclude=()):
    """The scene's ``Cutters`` collection, created (and linked to the scene) if needed.

    Collections in ``exclude`` (e.g. a "Cutters" living inside the instanced
    collection) are never returned.
    """
    def usable(col):
        return col.library is None and col not in exclude

    col = bpy.data.collections.get(CUTTERS_COLLECTION)
    if col is None or not usable(col):
        col = next((c for c in bpy.data.collections
                    if c.name.startswith(CUTTERS_COLLECTION + ".") and usable(c)), None)
    if col is None:
        col = bpy.data.collections.new(CUTTERS_COLLECTION)

    scene = bpy.context.scene
    if col not in scene.collection.children_recursive:
        scene.collection.children.link(col)
    return col


def _copy_instance(empty):
    """Real, editable copies of everything ``empty`` instances, placed where it shows them.

    Each copy gets ``instance matrix @ source world matrix``: the same relative pose
    between objects and cutters as in the source collection, so Booleans and other
    object-driven modifiers give the same result once re-targeted to the copies.
    """
    source = empty.instance_collection
    instance_matrix = empty.matrix_world @ Matrix.Translation(-source.instance_offset)
    targets = list(empty.users_collection)

    originals = _objects_to_copy(source)
    obj_map = {}
    for src in originals:
        copy = src.copy()
        if src.data is not None:
            copy.data = src.data.copy()
        copy.parent = None
        copy.matrix_world = instance_matrix @ src.matrix_world
        obj_map[src] = copy

    cutters = _boolean_cutters(originals)
    instanced_cols = {source, *source.children_recursive}
    col_map = {}
    cutter_col = []  # resolved lazily so "Cutters" is only created when needed

    def get_cutter_col():
        if not cutter_col:
            cutter_col.append(cutters_collection(exclude=instanced_cols | set(col_map.values())))
        return cutter_col[0]

    # Boolean operand collections get a per-instance copy holding the copied
    # cutters, nested inside the Cutters collection.
    for src in originals:
        for mod in src.modifiers:
            operand = _operand_collection(mod)
            if operand is not None and operand not in col_map:
                parent = get_cutter_col()
                new_col = bpy.data.collections.new(operand.name)
                parent.children.link(new_col)
                col_map[operand] = new_col
    in_operand = {o: col for src_col, col in col_map.items() for o in src_col.all_objects}

    for src, copy in obj_map.items():
        if src in in_operand:
            dest = [in_operand[src]]
        elif src in cutters:
            # Keep cutters in their own (outside) collections, else in "Cutters".
            dest = [c for c in src.users_collection if c not in instanced_cols] or [get_cutter_col()]
        else:
            dest = targets
        for col in dest:
            col.objects.link(copy)
        for owner in (*copy.modifiers, *copy.constraints):
            _remap_references(owner, obj_map, col_map)

    # Rebuild the hierarchy between copies, keeping world transforms.
    for src, copy in obj_map.items():
        if src.parent in obj_map:
            parent = obj_map[src.parent]
            world = copy.matrix_world.copy()
            copy.parent = parent
            copy.parent_type = src.parent_type
            copy.matrix_parent_inverse = parent.matrix_world.inverted()
            copy.matrix_world = world

    return list(obj_map.values())


def make_instances_real(instancers):
    """Make collection instances real while keeping modifiers working.

    Objects are copied with their modifiers; Boolean cutters (and any other object a
    modifier/constraint points to) are copied too and the copies are re-targeted to
    them, so every Boolean stays live and gives the same result as the instance.
    Like Blender's "Make Instances Real", the empties are kept with instancing turned
    off. Returns the new objects (selected; the first non-cutter mesh is active).
    """
    empties = [o for o in instancers if is_collection_instance(o)]
    new_objects = []
    for empty in empties:
        new_objects += _copy_instance(empty)
        empty.instance_type = 'NONE'
    if not new_objects:
        return []

    bpy.ops.object.select_all(action='DESELECT')
    for obj in new_objects:
        if obj.visible_get():
            obj.select_set(True)
    bpy.context.view_layer.objects.active = next(
        (o for o in new_objects if o.type == 'MESH' and not is_cutter(o)), new_objects[0])
    return new_objects
