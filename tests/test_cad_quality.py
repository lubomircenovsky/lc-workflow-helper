"""Post-reconstruction diagnostics: measured values, localized issues, honest gaps."""
import copy
import math
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_mesh_tool import quality
from cad_mesh_tool.dimensions import keep_wall_thickness
from cad_mesh_tool.errors import StageRejected

ORIGIN = np.array([.5, .2, .1])


def tube(count, inner=.01, outer=.02, height=.03, shift=(0., 0.)):
    """Closed tube; returns vertices, quad faces, triangles. Bore vertices come first."""
    angle = np.arange(count) * math.tau / count
    circle = np.column_stack((np.cos(angle), np.sin(angle)))
    rings = [(inner, 0.), (inner, height), (outer, 0.), (outer, height)]
    v = np.array([[*(radius * c + (np.array(shift) if radius == inner else 0)), z]
                  for radius, z in rings for c in circle]) + ORIGIN
    faces = []
    for i in range(count):
        j = (i + 1) % count
        a, b, c, d = (ring * count for ring in range(4))
        faces += [[a + j, a + i, b + i, b + j], [c + i, c + j, d + j, d + i],
                  [a + i, a + j, c + j, c + i], [b + j, b + i, d + i, d + j]]
    return v, faces, [t for f in faces for t in ([f[0], f[1], f[2]], [f[0], f[2], f[3]])]


def feature(count):
    return dict(id=0, category='circular_hole', vertices=list(range(2 * count)), origin=ORIGIN.tolist(),
                frame=np.eye(3).tolist(), center=[0., 0.], radius=.01, lo=0., hi=.03)


def caster(vertices, triangles):
    """Brute force stand-in for Blender's BVH."""
    p = np.asarray(vertices)[np.asarray(triangles)]
    e1, e2 = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
    n = np.cross(e1, e2)

    def cast(point, direction):
        with np.errstate(all='ignore'):
            h = np.cross(direction, e2)
            f = 1 / np.einsum('ij,ij->i', e1, h)
            s = point - p[:, 0]
            u = f * np.einsum('ij,ij->i', s, h)
            q = np.cross(s, e1)
            w = f * (q @ direction)
            d = f * np.einsum('ij,ij->i', e2, q)
            ok = (u >= -1e-9) & (w >= -1e-9) & (u + w <= 1 + 1e-9) & (d > 0)
        if not ok.any():
            return None
        i = int(np.where(ok, d, np.inf).argmin())
        return float(d[i]), n[i] / np.linalg.norm(n[i])

    return cast


def run(count=32, new=32, perimeters=(), hits=(), checks=(), mapped=None, casts=True, **changes):
    v, f, t = tube(count)
    w, g, u = tube(new, **changes)
    if mapped is None:
        mapped = list(range(len(v))) if new == count else [-1] * len(v)
    validation = dict(intersections=dict(intersections=list(hits)), dimension_checks=list(checks),
                      distance=dict(a=dict(max_mm=.5)))
    return quality.measure(dict(vertices=v, faces=f, triangles=t), w, g, u, ORIGIN, [feature(count)], mapped,
                           list(perimeters), validation, (caster(v, t), caster(w, u)) if casts else None)


class QualityTest(unittest.TestCase):
    def value(self, report, name):
        self.assertTrue(report['metrics'][name]['available'], report['metrics'][name])
        return report['metrics'][name]['value']

    def test_identical_result_has_no_issues(self):
        report = run()
        for name in report['metrics']:
            self.assertAlmostEqual(self.value(report, name), 0., places=6, msg=name)
        self.assertEqual(report['issues'], [])

    def test_coarser_tube_reports_volume_outline_and_wall(self):
        report = run(count=64, new=12)
        self.assertLess(self.value(report, 'area_change_percent'), 0)
        # Both circles shrink, so the volume of a tube shrinks by the polygon ratio.
        ratio = (12 * math.sin(math.tau / 12)) / (64 * math.sin(math.tau / 64))
        self.assertAlmostEqual(self.value(report, 'volume_change_percent'), 100 * (ratio - 1), places=6)
        self.assertLessEqual(self.value(report, 'silhouette_deviation_mm'), 20 * (1 - math.cos(math.pi / 12)) + 1e-6)
        self.assertGreater(self.value(report, 'silhouette_deviation_mm'), .1)
        self.assertTrue(report['metrics']['silhouette_deviation_mm']['approximate'])
        # The bore is found by position although no vertex was mapped.
        self.assertEqual(self.value(report, 'missing_holes'), 0)
        self.assertIn('silhouette', {i['kind'] for i in report['issues']})

    def test_moved_bore_is_localized_and_thins_the_wall(self):
        report = run(shift=(.0005, 0.))
        self.assertAlmostEqual(self.value(report, 'hole_displacement_mm'), .5, places=6)
        self.assertAlmostEqual(self.value(report, 'wall_thinning_mm'), .5, delta=.03)
        issue = next(i for i in report['issues'] if i['kind'] == 'hole_displacement')
        np.testing.assert_allclose(issue['position'], [0, 0, .015], atol=1e-9)
        thin = next(i for i in report['issues'] if i['kind'] == 'wall_thinning')
        self.assertGreater(thin['position'][0], .009)

    def test_missing_hole(self):
        v, f, t = tube(16)
        box, g, u = tube(16, inner=.001)
        validation = dict(intersections=dict(intersections=[]), distance=dict(a=dict(max_mm=0.)))
        report = quality.measure(dict(vertices=v, faces=f, triangles=t), box, g, u, ORIGIN, [feature(16)],
                                 [-1] * len(v), [], validation)
        self.assertEqual(self.value(report, 'missing_holes'), 1)
        self.assertFalse(report['metrics']['hole_displacement_mm']['available'])
        self.assertIn('missing_hole', {i['kind'] for i in report['issues']})

    def test_unmeasurable_values_are_not_zero(self):
        v, f, t = tube(16)
        validation = dict(intersections=dict(intersections=[]), distance=dict(a=dict(max_mm=0.)))
        report = quality.measure(dict(vertices=v, faces=f[1:], triangles=t[2:]), v, f[1:], t[2:], ORIGIN, [],
                                 list(range(len(v))), [], validation)
        for name in ('volume_change_percent', 'wall_thinning_mm', 'missing_holes', 'hole_displacement_mm'):
            self.assertFalse(report['metrics'][name]['available'])
            self.assertIsNone(report['metrics'][name]['value'])
            self.assertTrue(report['metrics'][name]['reason'])
        self.assertIn('Not measured: volume', quality.describe(report['metrics']))

    def test_intersections_and_wall_pairs(self):
        report = run(hits=[dict(a=0, b=5)], casts=False,
                     checks=[dict(feature=0, partner=1, thickness_mm=10., error_mm=.2),
                             dict(feature=0, bore_before_mm=20., bore_after_mm=20.)])
        self.assertEqual(self.value(report, 'new_intersections'), 1)
        self.assertAlmostEqual(self.value(report, 'wall_thinning_mm'), .2)
        self.assertEqual({i['kind'] for i in report['issues']}, {'intersection', 'wall_thinning'})

    def test_clearance_shortfalls_are_local(self):
        hole, ring = list(range(32)), list(range(64, 96))
        perimeters = [
            dict(ids=ring, hole=hole, feature_id=0, clearance_m=.015),
            dict(ids=ring, hole=hole, feature_id=0, clearance_m=.004, requested_clearance_m=.015,
                 local=dict(sides_m=[.015, .004, .015, .015])),
            dict(ids=[], hole=hole, layout='direct_join', feature_id=0, clearance_m=None)]
        before = copy.deepcopy(perimeters)
        report = run(perimeters=perimeters)
        self.assertEqual(perimeters, before)
        rows = report['clearance_shortfalls']
        self.assertEqual([(r['perimeter'], r['missing'], r['local']) for r in rows], [(1, False, True), (2, True, False)])
        self.assertAlmostEqual(rows[0]['minimum_mm'], 4.)
        np.testing.assert_allclose(rows[0]['position'], [0, 0, 0], atol=1e-12)
        loops = [i['loop'] for i in report['issues'] if i['kind'] == 'clearance']
        self.assertEqual([len(x) for x in loops], [32, 32])

    def test_failure_is_reported_not_raised(self):
        report = quality.safe_measure({}, None, None, None, None, [], [], [], {})
        self.assertIn('error', report)
        self.assertFalse(any(m['available'] for m in report['metrics'].values()))


class KeepWallTest(unittest.TestCase):
    """The source wall is 10 mm thick; ``previous`` and ``proposed`` are outer radii in mm."""

    def check(self, previous, proposed, **profile):
        self.casts = 0

        def counted(vertices, triangles, _origin):
            self.casts += 1
            return caster(vertices, triangles)

        def surface(outer):
            v, _, t = tube(32, outer=outer / 1000)
            return v, t
        v, _, t = tube(32)
        keep_wall_thickness('Ring thinning', profile, dict(vertices=v, triangles=t),
                            surface(previous), surface(proposed), ORIGIN, .001, counted)

    def test_new_or_deeper_thinning_is_rejected_with_its_numbers(self):
        with self.assertRaisesRegex(StageRejected, r'thin a 9\.9\d\d mm wall by 0\.79\d mm \(8\.0%, limit 5%; 0\.39'):
            self.check(19.6, 19.2)
        with self.assertRaises(StageRejected):
            self.check(19.3, 19.2)  # Already past the limit before, now worse.

    def test_wall_that_was_already_thin_does_not_block(self):
        self.check(19.2, 19.2)
        self.check(19.2, 19.3)
        self.check(19.2, 19.2 - 1e-4)  # 0.1 micrometre: single precision noise.

    def test_loss_within_the_limit_and_no_change_need_no_second_measurement(self):
        for proposed in (20., 19.6):
            self.check(20., proposed)
            self.assertEqual(self.casts, 2)

    def test_opt_out_measures_nothing(self):
        self.check(20., 19.2, protect_walls=False)
        self.assertEqual(self.casts, 0)


if __name__ == '__main__':
    unittest.main()
