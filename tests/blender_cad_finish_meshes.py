"""Finish Selected Meshes: clear custom normals, Limited Dissolve, Sharp by Angle (extend).

blender --background --factory-startup --python tests/blender_cad_finish_meshes.py
"""
import math
import sys
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import LC_workflow_addon as addon


def subdivided_cube(x):
    bpy.ops.mesh.primitive_cube_add(location=(x, 0, 0))
    obj = bpy.context.object
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.subdivide(number_cuts=1)
    bpy.ops.object.mode_set(mode='OBJECT')
    obj.data.normals_split_custom_set_from_vertices([(0, 0, 1)] * len(obj.data.vertices))
    assert obj.data.has_custom_normals and len(obj.data.polygons) == 24
    return obj


def sharp(obj):
    values = obj.data.attributes.get('sharp_edge')
    return sum(v.value for v in values.data) if values else 0


addon.register()
try:
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj)
    state = bpy.context.scene.lcw_cad_reconstruction
    assert math.isclose(math.degrees(state.finish_dissolve_angle), 0.1, abs_tol=1e-4)
    assert math.isclose(math.degrees(state.finish_sharp_angle), 60.0, abs_tol=1e-4)

    # Defaults on two selected meshes at once.
    a, b = subdivided_cube(0), subdivided_cube(4)
    for obj in (a, b):
        obj.select_set(True)
    assert bpy.ops.lcw.cad_finish_meshes() == {'FINISHED'}
    assert bpy.context.mode == 'OBJECT'
    for obj in (a, b):
        assert not obj.data.has_custom_normals
        assert len(obj.data.polygons) == 6, len(obj.data.polygons)
        assert sharp(obj) == 12, sharp(obj)

    # Existing sharp edges stay sharp when the angle marks nothing new.
    bpy.ops.object.select_all(action='DESELECT')
    c = subdivided_cube(8)
    c.data.edges[0].use_edge_sharp = True
    state.finish_dissolve = False
    state.finish_sharp_angle = math.radians(179)
    assert bpy.ops.lcw.cad_finish_meshes() == {'FINISHED'}
    assert sharp(c) == 1 and c.data.edges[0].use_edge_sharp and len(c.data.polygons) == 24
    print('PASS blender_cad_finish_meshes')
finally:
    addon.unregister()
