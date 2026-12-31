"""Small-fragment batches, unit changes and reversible Auto comparison."""
import json
import sys
import tempfile
import time
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import LC_workflow_addon as addon
from LC_workflow_addon.cad_reconstruction.auto_jobs import AutoBatch
from LC_workflow_addon.cad_mesh_tool.mesh_io import fingerprint


def fragments(count):
    vertices, faces = [], []
    for i in range(count):
        j = len(vertices)
        vertices.extend([(i, 0., 0.), (i+.2, 0., 0.), (i, .2, 0.)])
        faces.append([j, j+1, j+2])
    mesh = bpy.data.meshes.new("Fragments")
    mesh.from_pydata(vertices, [], faces)
    mesh.update()
    obj = bpy.data.objects.new("Fragments", mesh)
    bpy.context.scene.collection.objects.link(obj)
    bpy.context.view_layer.update()
    return obj


def finish(batch):
    while batch.step():
        time.sleep(.025)


addon.register()
try:
    scene = bpy.context.scene
    state = scene.lcw_cad_reconstruction
    state.mode = 'SELECTED'
    state.concurrent_workers = 1
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        obj = fragments(42)
        before = fingerprint(obj)
        batch = AutoBatch(bpy.context, [obj], root)
        finish(batch)
        assert len(batch.items) == 2
        assert sorted(row.component_index for row in state.results) == list(range(42))
        assert all(r.status == 'REVIEW' and len(r.output.data.polygons) == 1 for r in state.results)
        assert fingerprint(obj) == before

        # 2 fragments share the running worker; 42 also leave a second batch queued.
        for count, items in ((2, 1), (42, 2)):
            changing = fragments(count)
            first = len(state.results)
            batch = AutoBatch(bpy.context, [changing], root)
            batch.step()
            scene.unit_settings.scale_length = .001
            finish(batch)
            rows = list(state.results)[first:]
            assert len(batch.items) == items and len(rows) >= count - 32 * (items - 1), (len(batch.items), len(rows))
            assert all(r.status == 'FAIL' and not r.output for r in rows)
            assert all('units changed' in r.reason.lower() for r in rows), {r.reason for r in rows}
            scene.unit_settings.scale_length = 1.
            assert changing.visible_get()

        cube = bpy.data.objects['Cube']
        batch = AutoBatch(bpy.context, [cube], root)
        finish(batch)
        row = state.results[-1]
        assert row.output and row.comparison_id, row.reason
        assert cube.hide_get() and row.output.visible_get()
        index = len(state.results)-1
        for mode, visible in [('SWAP', True), ('OUTPUT', False), ('SOURCE', True)]:
            assert bpy.ops.lcw.cad_compare(result_index=index, mode=mode) == {'FINISHED'}
            assert cube.visible_get() == visible and row.output.visible_get() != visible
        assert fingerprint(cube) == row.output['cad_source_hash']
        assert not cube.hide_render and not row.output.hide_render
        print('PASS blender_cad_batch_geometry')
finally:
    addon.unregister()
