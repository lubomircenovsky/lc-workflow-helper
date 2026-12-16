"""Select/Mark Problem Areas: stored intersections and open topology, manual and Auto runs.

blender --background --factory-startup --python tests/blender_cad_problem_select.py
"""
import json
import sys
import tempfile
from pathlib import Path

import bmesh
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import LC_workflow_addon as addon
from LC_workflow_addon.cad_mesh_tool.mesh_io import capture, fingerprint
from cad_mesh_tool.solids import extract_component
from cad_mesh_tool.worker import source_intersections_report


def joined_cubes():
    """Cubes A and B overlap (their faces cross); cube C is far away."""
    for location in ((0, 0, 0), (0.5, 0.5, 0.5), (10, 0, 0)):
        bpy.ops.mesh.primitive_cube_add(location=location)
    for obj in bpy.context.scene.objects:
        obj.select_set(obj.type == 'MESH')
    bpy.ops.object.join()
    obj = bpy.context.object
    bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)
    return obj


def selected_faces(obj):
    return sorted(face.index for face in bmesh.from_edit_mesh(obj.data).faces if face.select)


def add_result(state, source, stage, run_dir=''):
    row = state.results.add()
    row.source, row.status, row.stage, row.run_dir = source, 'FAIL', stage, run_dir
    return len(state.results) - 1


addon.register()
try:
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj)
    state = bpy.context.scene.lcw_cad_reconstruction
    obj = joined_cubes()
    source = capture(obj)
    report = source_intersections_report(source)
    assert report['intersections'], 'fixture must contain crossing faces'
    # Independent expectation: Blender's own triangle -> polygon map.
    obj.data.calc_loop_triangles()
    owner = [t.polygon_index for t in obj.data.loop_triangles]
    expected = sorted({owner[pair[key]] for pair in report['intersections'] for key in ('a', 'b')})
    far_cube = {polygon.index for polygon in obj.data.polygons if (obj.matrix_world @ polygon.center).x > 5}
    assert len(far_cube) == 6
    assert expected and not far_cube & set(expected)

    with tempfile.TemporaryDirectory() as directory:
        run = Path(directory)
        (run / 'source.json').write_text(json.dumps(source), encoding='utf-8')
        (run / 'validation_source.json').write_text(json.dumps(report), encoding='utf-8')
        index = add_result(state, obj, 'source_geometry', str(run))
        before = fingerprint(obj)
        assert bpy.ops.lcw.cad_select_problems(result_index=index) == {'FINISHED'}
        assert bpy.context.mode == 'EDIT_MESH'
        assert selected_faces(obj) == expected, (selected_faces(obj), expected)
        bpy.ops.object.mode_set(mode='OBJECT')
        assert fingerprint(obj) == before, 'selecting must not change the mesh'

        # A changed source no longer matches the stored indices.
        obj.data.vertices[0].co.x += 0.01
        assert bpy.ops.lcw.cad_select_problems(result_index=index) == {'CANCELLED'}
        obj.data.vertices[0].co.x -= 0.01
        (run / 'validation_source.json').unlink()
        assert bpy.ops.lcw.cad_select_problems(result_index=index) == {'CANCELLED'}

    # Auto: pairs index the solid's own triangles; one solid holds cubes A and B.
    with tempfile.TemporaryDirectory() as directory:
        run = Path(directory)
        near = sorted(set(range(len(obj.data.polygons))) - far_cube)
        body = extract_component(source, near)
        auto_report = source_intersections_report(body)
        manifest = dict(source_hash=fingerprint(obj), partitions=[{'faces': sorted(far_cube)}, {'faces': near}],
                        bodies=[dict(component_index=1, winner=None, source_intersections=auto_report)])
        (run / 'source.json').write_text(json.dumps(source), encoding='utf-8')
        (run / 'auto_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        index = add_result(state, obj, 'source_geometry', str(run))
        row = state.results[index]
        row.execution_mode, row.auto_run_dir, row.component_index = 'AUTO', str(run), 1
        assert bpy.ops.lcw.cad_select_problems(result_index=index) == {'FINISHED'}
        assert selected_faces(obj) == expected, (selected_faces(obj), expected)
        bpy.ops.object.mode_set(mode='OBJECT')

        # Vertex Group: vertices of exactly those faces; geometry and fingerprint unchanged.
        before = fingerprint(obj)
        assert bpy.ops.lcw.cad_mark_problems(result_index=index) == {'FINISHED'}
        group = obj.vertex_groups['CAD_Problem_Intersections']
        members = sorted(v.index for v in obj.data.vertices if any(g.group == group.index for g in v.groups))
        assert members == sorted({v for f in expected for v in obj.data.polygons[f].vertices}), members
        assert fingerprint(obj) == before, 'marking must not change the fingerprint'
        bpy.ops.object.mode_set(mode='OBJECT')

    # Open topology: a cube without one face has four boundary edges.
    bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.mesh.primitive_cube_add(location=(0, 20, 0))
    open_cube = bpy.context.object
    bm = bmesh.new()
    bm.from_mesh(open_cube.data)
    bm.faces.ensure_lookup_table()
    bmesh.ops.delete(bm, geom=[bm.faces[0]], context='FACES_ONLY')
    bm.to_mesh(open_cube.data)
    bm.free()
    index = add_result(state, open_cube, 'preflight')
    assert bpy.ops.lcw.cad_select_problems(result_index=index) == {'FINISHED'}
    bm = bmesh.from_edit_mesh(open_cube.data)
    assert sum(edge.select for edge in bm.edges) == 4
    bpy.ops.object.mode_set(mode='OBJECT')
    # The batch dialog marks every markable row from first_row and replaces older marks.
    open_cube.vertex_groups.new(name='CAD_Problem_OpenEdges').add(list(range(8)), 1.0, 'REPLACE')
    assert bpy.ops.lcw.cad_mark_problems(first_row=index) == {'FINISHED'}
    group = open_cube.vertex_groups['CAD_Problem_OpenEdges']
    members = [v.index for v in open_cube.data.vertices if any(g.group == group.index for g in v.groups)]
    assert len(members) == 4, members

    # A preflight failure without open edges (e.g. a modifier) keeps existing marks.
    bpy.ops.mesh.primitive_cube_add(location=(9, 0, 0))
    closed_cube = bpy.context.object
    closed_cube.vertex_groups.new(name='CAD_Problem_OpenEdges').add([0, 1], 1.0, 'REPLACE')
    index = add_result(state, closed_cube, 'preflight')
    assert bpy.ops.lcw.cad_mark_problems(first_row=index) == {'CANCELLED'}
    assert sum(1 for v in closed_cube.data.vertices if v.groups) == 2

    # Rows without a selectable cause are refused.
    index = add_result(state, open_cube, 'worker')
    assert bpy.ops.lcw.cad_select_problems(result_index=index) == {'CANCELLED'}
    assert bpy.ops.lcw.cad_mark_problems(result_index=index) == {'CANCELLED'}
    print('PASS blender_cad_problem_select')
finally:
    addon.unregister()
