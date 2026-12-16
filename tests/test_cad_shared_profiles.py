"""Conservative transverse simplification and bounded group retries."""
import math
import unittest

import numpy as np

from cad_mesh_tool.auto_policy import fast_complete
from cad_mesh_tool.errors import GeometricConflict
from cad_mesh_tool.operations import DEFAULTS
from cad_mesh_tool.recovery import recover
from cad_mesh_tool.shared_profiles import (blend_seam_normals, components, fit_sweep, profile_indices,
                                           shared_plans)


def sweep(n=8):
    vertices, faces, features = [], [], []
    for i in range(n + 1):
        angle = i * .08
        u = np.array([math.cos(angle), math.sin(angle), 0.])
        for a in np.linspace(0, math.pi / 2, 13):
            vertices.append((u * (3 + .035 * math.cos(a)) + [0., 0., .035 * math.sin(a)]).tolist())
        if not i:
            continue
        base = len(faces)
        start = (i - 1) * 13
        for j in range(start, start + 12):
            faces.append([j, j + 13, j + 14, j + 1])
        mid = angle - .04
        x = np.array([math.cos(mid), math.sin(mid), 0.])
        boundary = [[j, j + 1] for j in range(start, start + 26) if j % 13 != 12]
        boundary.extend([[start, start + 13], [start + 12, start + 25]])
        features.append(dict(id=i, category='convex_arc', measured_axis=True,
                             boundary=boundary, vertices=list(range(start, start + 26)),
                             faces=list(range(base, base + 12)), segments_before=12,
                             origin=(3 * x).tolist(), center=[0., 0.], radius=.035, lo=-.12, hi=.12,
                             frame=[x.tolist(), [0., 0., 1.], [-x[1], x[0], 0.]]))
    return dict(vertices=vertices, faces=faces, materials=[0] * len(faces)), features


class SharedProfileTests(unittest.TestCase):
    def test_sweep_fit_and_single_seam_ownership(self):
        source, features = sweep()
        self.assertEqual(len(list(components(features))), 1)
        plan = shared_plans(source, features, .0015)
        fit = plan[1]['surface']
        self.assertEqual(fit['kind'], 'toroidal')
        self.assertAlmostEqual(fit['major_radius_m'], 3.)
        self.assertAlmostEqual(fit['radius_m'], .035)
        for i in range(1, len(features)):
            ids = set(range(i * 13, i * 13 + 13))
            a, b = [ids.intersection(plan[j]['drop']) for j in (i, i + 1)]
            self.assertTrue(a)
            self.assertEqual(a, b)
            self.assertFalse(a.intersection({min(ids), max(ids)}))
        source['vertices'][30][0] += .005
        self.assertIsNone(fit_sweep(np.array(source['vertices']), features))

    def test_external_incidence_material_and_sharp_locks(self):
        source, features = sweep(2)
        self.assertTrue(shared_plans(source, features, .0015))
        self.assertFalse(shared_plans(dict(source, sharp_edges=[[16, 17]]), features, .0015))
        source['materials'][0] = 1
        self.assertFalse(shared_plans(source, features, .0015))
        source['materials'][0] = 0
        source['faces'].append([15, 16, 0])
        self.assertFalse(shared_plans(source, features, .0015))

    def test_chord_budget_and_monotonicity(self):
        source, _ = sweep(1)
        points = np.array(source['vertices'][:13])
        selected = profile_indices(points, .0015)
        self.assertEqual((selected[0], selected[-1]), (0, 12))
        for i, j in zip(selected, selected[1:]):
            self.assertLessEqual((j - i) * 7.5, 37.5)
            v = points[j] - points[i]
            w = points[i:j + 1] - points[i]
            self.assertLessEqual(np.max(np.linalg.norm(np.cross(w, v), axis=1)) / np.linalg.norm(v), .0015)
        points[[2, 3]] = points[[3, 2]]
        self.assertEqual(profile_indices(points, .0015), list(range(13)))

    def test_isolated_failed_batch_preserves_winner(self):
        features = [dict(id=i, category='convex_arc', vertices=[i], faces=[i],
                         measured_axis=bool(i)) for i in range(4)]
        calls, disposed = [], []

        def attempt(selected):
            ids = {f['id'] for f in selected if f['decision'] == 'REBUILD'}
            calls.append(ids)
            if 2 in ids:
                raise GeometricConflict('conflicting trim')
            return ids, None, None, {'after': {'t': 100 - len(ids)}}

        result, skipped, count = recover(features, DEFAULTS, attempt, disposed.append,
                                          max_attempts=10, plan_profiles=lambda _: {})
        self.assertEqual(result[0], {0, 1, 3})
        self.assertEqual([row['feature'] for row in skipped], [2])
        self.assertEqual(len(calls), count)
        self.assertLessEqual(count, 10)
        self.assertEqual(len(disposed), 2)

    def test_fallback_seam_normals_are_blended_toroidal_untouched(self):
        def strip(fid, kind):
            return dict(id=fid, shared_profile=dict(group=1, surface=dict(kind=kind)))

        tilt = math.radians(5)
        a, b = [0., 0., 1.], [math.sin(tilt), 0., math.cos(tilt)]
        faces = [[0, 1, 2], [1, 3, 2], [4, 5, 6], [5, 7, 6]]
        normals = [[a, a, a], [b, b, b], [a, a, a], [b, b, b]]
        tags = ['cylinder_1', 'cylinder_2', 'cylinder_3', 'cylinder_4']
        features = [strip(1, 'shared_circular_profile'), strip(2, 'shared_circular_profile'),
                    strip(3, 'toroidal'), strip(4, 'toroidal')]
        self.assertEqual(blend_seam_normals(features, faces, normals, tags), 2)
        # Shared vertices 1 and 2 get one normal on both fallback strips.
        self.assertEqual(normals[0][1], normals[1][0])
        self.assertEqual(normals[0][2], normals[1][2])
        self.assertAlmostEqual(np.linalg.norm(normals[0][1]), 1.0)
        self.assertEqual(normals[0][0], a)
        self.assertEqual(normals[2], [a, a, a])
        # A real fold between strips stays split.
        fold = [[a, a, a], [[1., 0., 0.]] * 3]
        self.assertEqual(blend_seam_normals(features[:2], faces[:2], fold, tags[:2]), 0)

    def test_fast_never_stops_for_partial_or_wrong_objective(self):
        trial = dict(variant='full', status='PASS', before=100, triangles=50, untreated=[], loops=0)
        self.assertTrue(fast_complete(trial, 'LIGHTWEIGHT'))
        self.assertFalse(fast_complete(trial, 'EDITABLE'))
        self.assertFalse(fast_complete(dict(trial, status='REVIEW'), 'LIGHTWEIGHT'))
        self.assertFalse(fast_complete(dict(trial, triangles=100), 'LIGHTWEIGHT'))
        self.assertTrue(fast_complete(dict(trial, variant='full_loops', loops=1), 'EDITABLE'))
