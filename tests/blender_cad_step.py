"""Run with -- <external-python> <closed-solids.step> to exercise the optional STEP bridge."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import LC_workflow_addon as addon
from LC_workflow_addon.cad_reconstruction.step_import import import_solids
from LC_workflow_addon.cad_mesh_tool.mesh_io import capture
from LC_workflow_addon.cad_mesh_tool.worker import source_intersections_report

if '--' not in sys.argv:
    print('SKIP blender_cad_step requires an OCP Python and STEP fixture')
    sys.exit(0)

python, source = sys.argv[sys.argv.index('--') + 1:]
addon.register()
try:
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / 'parts.json'
        script = Path(addon.__file__).parent / 'cad_reconstruction' / 'step_worker.py'
        subprocess.run([python, '-I', str(script), source, str(target), '.1'], check=True)
        solids = json.loads(target.read_bytes())
        before = len(bpy.data.meshes)
        try:
            import_solids(bpy.context, [solids[0], dict(solids[0], triangles=[])], 'Invalid')
            raise AssertionError('Expected invalid solid rejection')
        except ValueError:
            assert len(bpy.data.meshes) == before
        objects = import_solids(bpy.context, solids, 'STEP')
        bpy.context.view_layer.update()
        from LC_workflow_addon.cad_mesh_tool.worker import discover_features
        matched = 0
        for obj, solid in zip(objects, solids, strict=True):
            snapshot = capture(obj)
            assert not source_intersections_report(snapshot)['intersections'], obj.name
            if solid.get('cylinders_mm'):
                plan = discover_features(snapshot, dict(epsilon_m=.0004, auto_reduction=80))
                matched += plan.get('step_cylinders', 0)
                obj.scale.x = 2.
                bpy.context.view_layer.update()
                assert 'step_faces' not in capture(obj)
                obj.scale.x = 1.
                bpy.context.view_layer.update()
            assert json.loads(obj.data['cad_step_surfaces']) == solid['surface_types']
            assert [x.value for x in obj.data.attributes['cad_step_face'].data] == solid['face_ids']
            for v, point in zip(snapshot['vertices'], solid['vertices_mm'], strict=True):
                assert max(abs(1000 * a - b) for a, b in zip(v, point)) < .001
        if any(s.get('cylinders_mm') for s in solids):
            print('Analytic STEP cylinders', matched)
        print('PASS blender_cad_step', len(objects))
finally:
    addon.unregister()
