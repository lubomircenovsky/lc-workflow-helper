"""Auto on defective sources: partial exact seams and guarded self-intersection repair.

blender --background --factory-startup --python-exit-code 1 --python tests/blender_cad_auto_defects.py
"""
import json
import sys
import tempfile
import time
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import LC_workflow_addon as addon
from LC_workflow_addon.cad_mesh_tool.mesh_io import capture, fingerprint
from LC_workflow_addon.cad_reconstruction import problem_select
from LC_workflow_addon.cad_reconstruction.auto_jobs import AutoBatch
from LC_workflow_addon.tests.test_cad_self_union import (
    BOX, BOX_FACES, curled_solid, flat_ring, grazing_ring, overlapping_ring)


def add(name, vertices, faces):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(vertices, [], faces)
    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    bpy.context.view_layer.update()
    return obj


def exploded(faces, offset, start):
    points = [(BOX[i][0] + offset, *BOX[i][1:]) for face in faces for i in face]
    return points, [[start + 3 * k + i for i in range(3)] for k in range(len(faces))]


def run(obj, root):
    before = fingerprint(obj)
    first = len(state.results)
    batch = AutoBatch(bpy.context, [obj], root)
    while batch.step():
        time.sleep(.025)
    assert fingerprint(obj) == before, 'source changed'
    rows = sorted(list(state.results)[first:], key=lambda row: row.component_index)
    body = json.loads((Path(rows[0].auto_run_dir)/'auto_manifest.json').read_text(encoding='utf8'))['bodies'][0]
    return rows, body


addon.register()
try:
    state = bpy.context.scene.lcw_cad_reconstruction
    state.mode = 'SELECTED'
    state.concurrent_workers = 2
    state.hide_previous_results = False
    assert state.auto_intersection_repair and not state.auto_source_repair
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        # A closed exploded box next to one without its top (faces 2 and 3).
        p0, f0 = exploded(BOX_FACES, 0, 0)
        open_faces = BOX_FACES[:2] + BOX_FACES[4:]
        p1, f1 = exploded(open_faces, 10, len(p0))
        obj = add('Exploded', p0 + p1, f0 + f1)
        try:
            capture(obj)
        except ValueError as error:
            assert 'closed manifold' in str(error)
        else:
            raise AssertionError('The strict capture accepted an open source')
        assert 'exact_seams' not in capture(obj, check_topology=False)
        rows, _ = run(obj, root)
        assert len(rows) == 2, [(r.status, r.reason) for r in rows]
        assert rows[0].output is not None and rows[0].status in {'PASS', 'REVIEW'}, rows[0].reason
        # The open box is kept open as an unchanged REVIEW result; it is never PASS.
        assert rows[1].status == 'REVIEW' and rows[1].output is not None and rows[1].stage == 'preflight'
        assert 'kept open' in rows[1].reason and 'No triangle could be removed' in rows[1].reason, rows[1].reason
        assert len(rows[1].output.data.polygons) == len(open_faces) and problem_select.can_select(rows[1])
        assert '4 open edge(s)' in rows[1].reason and 'can close it' in rows[1].reason, rows[1].reason
        # Only the real opening is marked, not the rejoined seams.
        marked = problem_select.problem_vertices(rows[1], obj)
        assert marked and all(i >= len(p0) and obj.data.vertices[i].co.z == 1. for i in marked), marked

        # One-off open repair of the second solid only; the scene option stays off.
        assert rows[1].open_repair_retry and not rows[0].open_repair_retry
        index = next(i for i, r in enumerate(state.results) if r.component_index == 1)
        before, count = fingerprint(obj), len(state.results)
        state.run_root = str(root)
        assert bpy.ops.lcw.cad_reconstruct(retry_index=index, open_repair=True) == {'FINISHED'}
        added = list(state.results)[count:]
        assert len(added) == 1 and added[0].component_index == 1, [(r.status, r.reason) for r in added]
        assert added[0].status == 'REVIEW' and added[0].output is not None, added[0].reason
        assert 'planar hole(s) capped' in added[0].reason and not added[0].open_repair_retry
        # Counted from the open source, not from its capped copy: a closed box cannot be lighter.
        assert added[0].metrics_summary.startswith(f'{len(open_faces)} -> '), added[0].metrics_summary
        assert 'no triangle reduction' in added[0].metrics_summary, added[0].metrics_summary
        assert fingerprint(obj) == before and not state.auto_source_repair
        profile = json.loads((Path(added[0].auto_run_dir)/'profile.json').read_text(encoding='utf8'))
        assert profile['source_repair'] and not profile['intersection_fused'] and profile['retry_component'] == 1
        # An ordinary retry afterwards does not inherit the repair.
        assert bpy.ops.lcw.cad_reconstruct(retry_index=index) == {'FINISHED'}
        assert state.results[-1].status == 'REVIEW' and state.results[-1].open_repair_retry
        # Other objectives and Curve Reduction 0 leave open solids blocked, as before.
        for name, value in (('auto_objective', 'EDITABLE'), ('auto_reduction', 0)):
            previous = getattr(state, name)
            setattr(state, name, value)
            blocked = run(obj, root)[0][1]
            setattr(state, name, previous)
            assert blocked.status == 'FAIL' and blocked.output is None and blocked.open_repair_retry, name

        # Crossing surface inside the material: repaired, never PASS.
        curled = add('Curled', *curled_solid())
        rows, body = run(curled, root)
        report = body.get('intersection_repair', {})
        print('CURLED', rows[0].status, rows[0].reason, report, flush=True)
        assert len(rows) == 1 and 'refused' not in report and report['intersecting_pairs'] > 0
        assert body['source_intersections']['intersections']
        assert rows[0].status == 'REVIEW' and rows[0].output is not None
        assert 'Self-intersections repaired' in rows[0].reason
        assert all(trial['status'] != 'PASS' for trial in body['trials'])
        assert body['before'] == len(curled.data.polygons)

        # The same repair on a shape whose topology the union never touches.
        rows, body = run(add('Grazing', *grazing_ring()), root)
        print('GRAZING', rows[0].status, rows[0].reason, flush=True)
        assert rows[0].status == 'REVIEW' and rows[0].output is not None
        assert 'refused' not in body['intersection_repair'] and not body['intersection_repair']['fused_overlaps']

        # The union would close this bar into a ring (new handle): refused, so the solid keeps its intersections.
        ring = add('Ring', *overlapping_ring())
        rows, body = run(ring, root)
        print('RING', rows[0].status, rows[0].reason, flush=True)
        assert rows[0].status == 'REVIEW' and rows[0].output is not None and rows[0].stage == 'source_geometry'
        assert 'refused' in body['intersection_repair'] and body['surface_kind'] == 'CLOSED'
        assert body['source_defects_kept']['source_intersections_kept'] > 0 and 'stay unchanged' in rows[0].reason
        assert body['solid_kept'] == (body['triangles'] == body['before'])
        polygons, _ = problem_select._intersection_polygons(rows[0], ring)
        assert polygons

        # The curled solid is also repaired next to an independent box.
        vertices, faces = curled_solid()
        n = len(vertices)
        pair = add('Pair', vertices + BOX, faces + [[i + n for i in face] for face in BOX_FACES])
        rows, body = run(pair, root)
        assert len(rows) == 2 and rows[0].status == 'REVIEW', [(r.status, r.reason) for r in rows]
        assert 'refused' not in body['intersection_repair']

        # Union methods on a real thin fused overlap: refused by default, REVIEW with the option.
        v, faces = flat_ring(4e-4)
        fused = add('Fused', v.tolist(), faces)
        rows, body = run(fused, root)
        print('FUSED default', rows[0].status, rows[0].reason, flush=True)
        assert rows[0].status == 'REVIEW' and 'Allow Fused Overlaps' in rows[0].reason
        assert len(body['intersection_repair']['attempts']) == 2
        state.auto_intersection_fused = True
        rows, body = run(fused, root)
        print('FUSED allowed', rows[0].status, rows[0].reason, flush=True)
        assert rows[0].status == 'REVIEW' and '1 overlap(s) fused' in rows[0].reason
        assert body['original_distance'] and 'unrepaired source' in rows[0].reason and 'source_defects_kept' not in body
        state.auto_intersection_fused = False

        state.auto_intersection_repair = False
        rows, body = run(curled, root)
        assert rows[0].status == 'FAIL' and 'intersection_repair' not in body
    print('PASS blender_cad_auto_defects')
finally:
    addon.unregister()
