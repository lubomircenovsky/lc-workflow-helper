"""Verify exact seam capture and view-layer-only replacement of complete results."""
import sys
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import LC_workflow_addon as addon
from LC_workflow_addon.cad_reconstruction import jobs
from LC_workflow_addon.cad_mesh_tool.mesh_io import capture, fingerprint, topology_problem
from LC_workflow_addon.cad_mesh_tool.validate import SLIVER_RATIO, quality

import numpy as np


def fixture():
    cube = bpy.data.objects['Cube'].data
    points = [cube.vertices[i].co[:] for p in cube.polygons for i in p.vertices]
    mesh = bpy.data.meshes.new('CAD seams')
    mesh.from_pydata(points, [], [list(range(i, i + 4)) for i in range(0, 24, 4)])
    mesh.update()
    obj = bpy.data.objects.new('CAD seams', mesh)
    bpy.context.scene.collection.objects.link(obj)
    return obj


addon.register()
try:
    scene = bpy.context.scene
    layer = bpy.context.view_layer
    state = scene.lcw_cad_reconstruction
    src = fixture()
    layer.update()
    before = fingerprint(src)
    snapshot = capture(src)
    assert not topology_problem(src)
    assert snapshot['exact_seams'] == dict(pairs=12, merged_vertices=16)
    assert len(snapshot['vertices']) == 8 and len(snapshot['triangles']) == 12
    assert fingerprint(src) == before == snapshot['source_hash'] and len(src.data.vertices) == 24
    ratios, _ = quality(np.array([[0, 0, 0], [1, 0, 0], [.5, .000001, 0]]), np.array([[0, 1, 2]]))
    assert ratios[0] > SLIVER_RATIO

    def output():
        obj = src.copy()
        scene.collection.objects.link(obj)
        obj['lcw_cad_source_name'] = src.name
        obj['lcw_cad_run_id'] = 'test'
        obj['lcw_cad_status'] = 'PASS'
        obj['cad_source_hash'] = before
        return obj

    old, moved, other, new = (output() for _ in range(4))
    moved.location.x = 2.
    other['cad_source_hash'] = 'another source'
    row = state.results.add()
    row.source, row.output = src, new
    row.status, row.geometry_status = 'REVIEW', 'PASS'
    layer.objects.active = old
    old.select_set(True)
    failed = state.results.add()
    failed.source, failed.status = src, 'FAIL'
    jobs.show_latest_results(state, 0, layer)
    assert src.visible_get() and old.visible_get()
    state.results.remove(1)
    jobs.show_latest_results(state, 0, layer, {src})
    assert src.visible_get() and old.visible_get()
    new.hide_set(True)
    jobs.show_latest_results(state, 0, layer)
    assert src.visible_get() and old.visible_get()
    new.hide_set(False)
    state.hide_previous_results = False
    jobs.show_latest_results(state, 0, layer)
    assert src.visible_get() and old.visible_get()
    state.hide_previous_results = True
    jobs.show_latest_results(state, 0, layer)
    assert old.hide_get() and src.hide_get() and new.visible_get()
    assert moved.visible_get() and other.visible_get() and new.select_get()
    assert layer.objects.active == new and not old.hide_render and not src.hide_render
    assert fingerprint(src) == before
    print('PASS blender_cad_seams')
finally:
    addon.unregister()
