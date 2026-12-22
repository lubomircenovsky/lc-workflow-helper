"""Auto regression: a pin clearance and two out-of-phase concentric sheet walls."""
import math
import sys
from pathlib import Path

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_mesh_tool.mesh_io import capture
from cad_mesh_tool.worker import discover_features, _validated_candidate_once
from cad_mesh_tool.operations import DEFAULTS
from cad_mesh_tool.recovery import decisions


def washer(outer, inner, phase):
    n = 96
    v = []
    for z in (0., .01):
        for r, start in ((outer, 0), (inner, phase)):
            for i in range(n):
                angle = math.tau * (i + start) / n
                v.append((r * math.cos(angle), r * math.sin(angle), z))
    faces = []
    for i in range(n):
        j = (i + 1) % n
        for a, b in ((0, 2*n), (2*n, 3*n), (3*n, n), (n, 0)):
            faces.append([a+i, a+j, b+j, b+i])
    mesh = bpy.data.meshes.new('Test rings')
    mesh.from_pydata(v, [], faces)
    mesh.update()
    obj = bpy.data.objects.new('Washer', mesh)
    bpy.context.scene.collection.objects.link(obj)
    return capture(obj)


def run(source, strength, protect=True):
    profile = dict(epsilon_m=.0004, auto_reduction=strength, sample_count=1000,
                   protect_bores=protect, protect_walls=protect)
    plan = discover_features(source, profile)
    profile['epsilon_m'] = plan['auto_envelope_m']
    options = dict(DEFAULTS, perimeter_loops=False)
    features = decisions(plan['features'], options)
    result, mesh, origin, checks = _validated_candidate_once(source, features, options, profile, None, {})
    assert all(checks['checks'].values())
    coords = np.array([v.co[:] for v in mesh.vertices]) + origin
    rim = coords[coords[:, 2] < .005, :2]
    print('dimensions', strength, result['dimension_checks'], len(rim))
    return rim


def radial(points):
    angles = np.linspace(0, math.tau, 6145)
    a = np.sort(np.arctan2(points[:, 1], points[:, 0]) % math.tau)
    extended = np.r_[a[-1]-math.tau, a, a[0]+math.tau]
    i = np.searchsorted(extended, angles)
    lo, hi = extended[i-1], extended[i]
    return np.mean(np.linalg.norm(points, axis=1)) * np.cos((hi-lo)/2) / np.cos(angles-(hi+lo)/2)


bore = washer(.010, .005, 0)
for factor in (.1, 1., 10.):
    scaled = dict(bore, vertices=(np.array(bore['vertices']) * factor).tolist())
    plan = discover_features(scaled, dict(epsilon_m=.0004, auto_reduction=80))
    assert len(plan['features']) == 2, (factor, plan['features'])
legacy = run(bore, 80, False)
assert min(radial(legacy[np.linalg.norm(legacy, axis=1) < .007])) * 2 < .0099
for strength in (40, 80, 100):
    output = run(bore, strength)
    assert min(radial(output[np.linalg.norm(output, axis=1) < .007])) * 2 >= .0099
    sheet = run(washer(.100, .099, .5), strength)
    outside = np.linalg.norm(sheet, axis=1) > .0995
    thickness = radial(sheet[outside]) - radial(sheet[~outside])
    assert len(sheet) < 192 and np.max(abs(thickness - .001)) < .00005
print('PASS blender_cad_dimensions')
