"""Identical parts reuse one Auto result; quality data and the overlay follow each copy.

blender --background --factory-startup --python-exit-code 1 --python tests/blender_cad_reuse.py
"""
import json
import math
import sys
import tempfile
import time
from pathlib import Path

import bpy
import numpy as np
from mathutils import Matrix

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import LC_workflow_addon as addon
from LC_workflow_addon.cad_reconstruction import auto_jobs, quality_overlay, run_files
from LC_workflow_addon.cad_mesh_tool.mesh_io import fingerprint
from LC_workflow_addon.cad_mesh_tool.rebuild import tessellation


def plate():
    """The hole is close to the right edge, so its 15 mm support must be shortened there."""
    outer = np.array([[-.05, -.05], [.05, -.05], [.05, .05], [-.05, .05]])
    theta = np.arange(48) * math.tau / 48
    hole = np.array([.03, 0.]) + .0065 * np.column_stack((np.cos(theta), np.sin(theta)))
    points, triangles = tessellation([outer, hole])
    n = len(points)
    vertices = [(x, y, z) for z in (0, .01) for x, y in points]
    faces = [f[::-1] for f in triangles] + [[i + n for i in f] for f in triangles]
    for ring, reverse in ((list(range(4)), False), (list(range(4, n)), True)):
        for a, b in zip(ring, ring[1:] + ring[:1]):
            faces.append([b, a, a + n, b + n] if reverse else [a, b, b + n, a + n])
    mesh = bpy.data.meshes.new('Plate')
    mesh.from_pydata(vertices, [], faces)
    mesh.update()
    return mesh


def world(obj):
    m = np.array(obj.matrix_world)
    return np.array([v.co[:] for v in obj.data.vertices]) @ m[:3, :3].T + m[:3, 3]


def add(name, mesh, matrix):
    obj = bpy.data.objects.new(name, mesh)
    obj.matrix_world = matrix
    bpy.context.scene.collection.objects.link(obj)
    return obj


mesh = plate()
other_material = mesh.copy()
other_material.materials.append(bpy.data.materials.new('One'))
other_material.materials.append(bpy.data.materials.new('Two'))
other_material.polygons[0].material_index = 1
first = add('A', mesh, Matrix.Identity(4))
linked = add('B', mesh, Matrix.Translation((.5, .25, -.125)))
single = add('C', mesh.copy(), Matrix.Translation((0., 1., 0.)))
rotated = add('D', mesh, Matrix.Translation((1., 0., 0.)) @ Matrix.Rotation(.5, 4, 'Z'))
painted = add('E', other_material, Matrix.Translation((2., 0., 0.)))
objects = [first, linked, single, rotated, painted]
bpy.context.view_layer.update()
before = {o.name: fingerprint(o) for o in objects}

addon.register()
try:
    state = bpy.context.scene.lcw_cad_reconstruction
    state.mode = 'SELECTED'
    state.concurrent_workers = 4
    state.auto_objective = 'EDITABLE'
    state.auto_perimeter_clearance_mm = 15.
    with tempfile.TemporaryDirectory() as temp:
        batch = auto_jobs.AutoBatch(bpy.context, objects, Path(temp))
        while batch.step():
            time.sleep(.02)
        rows = {r.source.name: r for r in state.results}
        assert len(state.results) == 5 and all(r.output for r in rows.values()), [
            (r.source_label, r.status, r.reason) for r in state.results]
        manifests = {n: json.loads((Path(r.run_dir) / 'manifest.json').read_text()) for n, r in rows.items()}
        assert {n for n, m in manifests.items() if 'reused_from' in m} == {'B', 'C'}
        assert manifests['B']['reused_from']['source_name'] == 'A'
        assert 'identical part A' in rows['B'].strategy_summary
        for name in 'BC':
            assert rows[name].status == rows['A'].status
            a, b = world(rows['A'].output), world(rows[name].output)
            offset = np.array(rows[name].source.matrix_world.translation)
            assert np.abs(b - a - offset).max() < 1e-6, name
            assert rows[name].output.data != rows['A'].output.data  # Independent meshes.
            assert rows[name].output['cad_source_hash'] == before[name]
            assert run_files.is_owned_run(temp, Path(rows[name].auto_run_dir))
        assert {o.name: fingerprint(o) for o in objects} == before

        quality = manifests['A']['quality']
        assert quality['silhouette_deviation_mm']['available'] and quality['volume_change_percent']['available']
        assert quality['missing_holes']['value'] == 0 and quality['new_intersections']['value'] == 0
        assert quality['wall_thinning_mm']['available'], quality['wall_thinning_mm']
        assert manifests['A']['clearance_shortfalls'], manifests['A']['operation_results']

        # Overlay: read-only toggles that reject an edited output and clean up.
        row = rows['B']
        index = next(i for i, r in enumerate(state.results) if r == row)
        assert quality_overlay.can_show(row), row.quality_summary
        color, materials = tuple(row.output.color), list(row.output.data.materials)
        assert bpy.ops.lcw.cad_show_quality(result_index=index) == {'FINISHED'}
        assert quality_overlay.shown_run() == row.run_dir and quality_overlay._output() == row.output
        points = np.array([p for line in quality_overlay._shown['lines'].values() for p in line])
        local = np.array([v.co[:] for v in row.output.data.vertices])
        assert (points.min(0) > local.min(0) - .02).all() and (points.max(0) < local.max(0) + .02).all()
        assert tuple(row.output.color) == color and list(row.output.data.materials) == materials
        assert bpy.ops.lcw.cad_show_quality(result_index=index) == {'FINISHED'}
        assert not quality_overlay.shown_run()
        row.output.data.vertices[0].co.x += .001
        assert bpy.ops.lcw.cad_show_quality(result_index=index) == {'CANCELLED'}
        row.output.data.vertices.add(1)
        assert bpy.ops.lcw.cad_show_quality(result_index=index) == {'CANCELLED'}
        index = next(i for i, r in enumerate(state.results) if r.source == first)
        assert bpy.ops.lcw.cad_show_quality(result_index=index) == {'FINISHED'}
        assert quality_overlay._handle is not None
finally:
    addon.unregister()
assert quality_overlay._handle is None and not quality_overlay.shown_run()
assert quality_overlay._before_load not in bpy.app.handlers.load_pre
print('PASS blender_cad_reuse')
