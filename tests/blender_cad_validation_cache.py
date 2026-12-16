"""Cache hits must not suppress non-distance checks or leak across inputs."""
from pathlib import Path
import sys

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_mesh_tool.mesh_io import capture
from cad_mesh_tool.validate import validate

obj = bpy.context.active_object
mesh = obj.data
source = capture(obj)
cache = {}
roles = ['BACKGROUND_PLANE'] * len(mesh.polygons)


def check(count=32, epsilon=.0004, regions=(), perimeters=()):
    return validate(source, mesh, np.zeros(3), roles, perimeters, epsilon=epsilon,
                    sample_count=count, require_reduction=False, cache=cache,
                    hole_deviation_regions=regions)


initial = check()
assert all(initial['checks'].values())
assert not initial['timings'].get('reused_triangle_queries')
repeat = check()
assert repeat['timings']['reused_triangle_queries']
assert initial['distance'] == repeat['distance']
wrong = check(perimeters=[dict(layout='direct_join', ids=[], hole=[0, 1, 2])])
assert wrong['timings']['reused_triangle_queries'] and not wrong['checks']['perimeter_edges']
assert not check(40)['timings'].get('reused_triangle_queries')
assert not check(epsilon=.0006)['timings'].get('reused_triangle_queries')
region = dict(hole_deviation_m=.01, origin=[0., 0., 0.], frame=np.eye(3).tolist(),
              center=[0., 0.], radius=1., lo=-1., hi=1.)
assert not check(regions=[region])['timings'].get('reused_triangle_queries')
region['radius'] += .1
assert not check(regions=[region])['timings'].get('reused_triangle_queries')
mesh.vertices[0].co.x += .01
mesh.update()
changed = check(regions=[region])
assert not changed['timings'].get('reused_triangle_queries') and not changed['checks']['sampled_distance']
source['vertices'][0][0] += .01
assert not check(regions=[region])['timings'].get('reused_triangle_queries')
print('PASS blender_cad_validation_cache')
