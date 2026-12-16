"""Blender integration for the optional regular-ring reconstruction."""
import json
import math
import sys
import tempfile
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_mesh_tool.api import prepare_selected
from cad_mesh_tool.mesh_io import capture, fingerprint
from cad_mesh_tool.revolved import simplify
from cad_mesh_tool.worker import main


def run(obj, expected):
    obj.rotation_euler = (.35, .9, .18)
    bpy.context.view_layer.update()
    original = fingerprint(obj)
    source = capture(obj)
    assert simplify(dict(source, user_protected_faces=[0]), .0015) is None
    assert simplify(dict(source, sharp_edges=[[0, 1]]), .0015) is None
    proposal = simplify(source, .0015)
    assert proposal and proposal['revolved']['kind'] == expected, proposal and proposal['revolved']
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        prepare_selected(root, obj=obj, epsilon_mm=1.5, revolved_profiles=True)
        main(root)
        report = json.loads((root / 'manifest.json').read_bytes())
        assert all(json.loads((root / 'validation_final.json').read_bytes())['checks'].values())
        assert report['revolved'] and report['revolved']['kind'] == expected, report.get('revolved')
        assert report['final']['t'] < report['before']['t']
        print(expected, report['before']['t'], report['final']['t'])
    assert original == fingerprint(obj)


bpy.ops.mesh.primitive_cone_add(vertices=64, radius1=.05, radius2=.02, depth=.1)
run(bpy.context.object, 'cone')
bpy.ops.mesh.primitive_uv_sphere_add(segments=64, ring_count=16, radius=.05)
run(bpy.context.object, 'sphere')
print('PASS blender_cad_revolved')
