"""Auto shortens a support loop only on its obstructed side; Power user keeps a fixed gap.

blender --background --factory-startup --python-exit-code 1 --python tests/blender_cad_local_perimeters.py
"""
import math
import sys
from pathlib import Path

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_mesh_tool.detect import discover
from cad_mesh_tool.mesh_io import capture
from cad_mesh_tool.operations import DEFAULTS
from cad_mesh_tool.rebuild import reconstruct, tessellation
from cad_mesh_tool.recovery import decisions
from cad_mesh_tool.sparse_perimeter import audit

GAP = .015


def source(hole, angle):
    c, s = math.cos(angle), math.sin(angle)
    turn = np.array([[c, s], [-s, c]])
    outer = np.array([[-.06, -.05], [.06, -.05], [.06, .05], [-.06, .05]]) @ turn
    points, triangles = tessellation([outer, hole @ turn])
    n = len(points)
    vertices = [(x, y, z) for z in (0., .004) for x, y in points]
    faces = [list(reversed(f)) for f in triangles] + [[n + i for i in f] for f in triangles]
    for ring, reverse in ((list(range(4)), False), (list(range(4, n)), True)):
        for a, b in zip(ring, ring[1:] + ring[:1]):
            faces.append([b, a, a + n, b + n] if reverse else [a, b, b + n, a + n])
    mesh = bpy.data.meshes.new('Plate')
    mesh.from_pydata(vertices, [], faces)
    mesh.update()
    obj = bpy.data.objects.new('Plate', mesh)
    bpy.context.scene.collection.objects.link(obj)
    bpy.context.view_layer.update()
    return capture(obj)


def perimeters(body, policy):
    plan = discover(body['vertices'], body['faces'], .0004)
    candidate = reconstruct(body, decisions(plan['features'], DEFAULTS), dict(DEFAULTS),
                            preferred_clearance_m=GAP, clearance_policy=policy)
    errors = audit(np.array(candidate['vertices']), candidate['faces'], candidate['roles'], candidate['perimeters'])
    assert not errors, errors
    return candidate['perimeters']


arc = np.linspace(-math.pi / 2, math.pi / 2, 13)
# Both openings end 5 mm from the right edge and have room on the other sides.
cap = .005 * np.column_stack((np.cos(arc), np.sin(arc)))
slot = np.vstack((cap + [.05, 0.], -cap + [.03, 0.]))
circle = [.048, 0.] + .007 * np.column_stack((np.cos(np.arange(32) * math.tau / 32),
                                             np.sin(np.arange(32) * math.tau / 32)))
for name, hole in (('slot', slot), ('circle', circle)):
    for angle in (0., .3):
        body = source(hole, angle)
        found = perimeters(body, 'shrink')
        assert len(found) == 2 and all(p['ids'] and p.get('local') for p in found), (name, angle, [
            (p['layout'], p.get('clearance_m'), p.get('local')) for p in found])
        for p in found:
            sides = sorted(p['local']['sides_m'])
            assert p['requested_clearance_m'] == GAP and 0 < p['clearance_m'] < .005 + 1e-9
            # One side is short, every other side keeps the physical distance.
            assert sides[0] < .005 + 1e-9 and np.allclose(sides[1:], GAP), (name, angle, sides)
        assert not any(p.get('local') for p in perimeters(body, 'fixed'))
print('PASS blender_cad_local_perimeters')
