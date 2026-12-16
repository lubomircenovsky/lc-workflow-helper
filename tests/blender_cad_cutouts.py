"""Verify physical gap, orientation and intact straight walls on rotated cutouts."""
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
from cad_mesh_tool.sparse_perimeter import audit, choose, minimum_gap


def rectangle(x, y):
    return np.array([[-x, -y], [x, -y], [x, y], [-x, y]])


domain = rectangle(.4, .4)
angle = np.linspace(-math.pi / 2, math.pi / 2, 7)
end = np.column_stack((.04 + .028 * np.cos(angle), .028 * np.sin(angle)))
slot = np.vstack((end, -end))
for theta in (0., .234, math.pi / 4, math.pi / 2):
    rotation = np.array([[math.cos(theta), -math.sin(theta)], [math.sin(theta), math.cos(theta)]])
    for shape in (slot, rectangle(.033, .1)):
        for gap in (.005, .015):
            for path in (shape, np.roll(shape[::-1], 3, axis=0)):
                hole = path @ rotation
                ring, _ = choose(hole, domain, [], gap)
                assert abs(minimum_gap(ring, hole) - gap) < 1e-8
                assert np.allclose(np.ptp(ring @ rotation.T, axis=0), np.ptp(shape, axis=0) + 2 * gap)
                if len(shape) == 4 or gap == .015:
                    assert len(ring) == 4
                assert choose(hole, domain, [hole * 1.01], gap) is None

# Complete plate with a rectangular through cut, including both planar faces.
points, triangles = tessellation([domain, rectangle(.033, .1)])
n = len(points)
verts = [(x, y, z) for z in (0., .02) for x, y in points]
faces = [list(reversed(t)) for t in triangles] + [[i + n for i in t] for t in triangles]
for start in (0, 4):
    for i in range(4):
        a, b = start + i, start + (i + 1) % 4
        faces.append([b, a, a + n, b + n] if start else [a, b, b + n, a + n])
mesh = bpy.data.meshes.new('Rectangular cut')
mesh.from_pydata(verts, [], faces)
mesh.update()
obj = bpy.data.objects.new('Plate', mesh)
bpy.context.scene.collection.objects.link(obj)
source = capture(obj)
features = discover(source['vertices'], source['faces'])['features']
assert [f['category'] for f in features] == ['rectangular_hole'], features
for enabled in (False, True):
    options = dict(DEFAULTS, perimeter_loops=enabled)
    result = reconstruct(source, decisions(features, options), options, preferred_clearance_m=.015)
    rings = result['perimeters']
    if not enabled:
        assert not rings
        continue
    assert len(rings) == 2 and all(len(r['ids']) == len(r['hole']) == 4 for r in rings)
    args = (np.array(result['vertices']), result['faces'], result['roles'], rings)
    assert not audit(*args)
    rings[0]['clearance_m'] = .014
    assert audit(*args)
print('PASS blender_cad_cutouts')
