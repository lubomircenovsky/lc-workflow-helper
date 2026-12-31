import math
import unittest

from cad_mesh_tool.auto_policy import PROMINENT, apply_curve_reduction, variants
from cad_mesh_tool.detect import mark_dense_rims
from cad_mesh_tool.dimensions import bore_segments, plan_dimensions
from cad_mesh_tool.errors import GeometricConflict
from cad_mesh_tool.operations import DEFAULTS
from cad_mesh_tool.recovery import recover


class CurveTests(unittest.TestCase):
    def test_scale_invariant_monotone(self):
        for span in (math.pi / 2, math.pi, math.tau):
            previous = 64
            for strength in range(101):
                shapes = [dict(category='circular_hole' if span == math.tau else 'convex_arc',
                               radius=r, segments_before=64, span=span, residual=0.)
                          for r in (.001, .01, 1.)]
                apply_curve_reduction(shapes, strength)
                counts = {s['segments'] for s in shapes}
                self.assertEqual(len(counts), 1)
                count = counts.pop()
                self.assertLessEqual(count, previous)
                if strength == 0:
                    self.assertEqual(count, 64)
                if strength == 80:
                    self.assertEqual(count, round(span * 12 / math.tau))
                if strength == 100:
                    self.assertEqual(count, round(span * 8 / math.tau))
                previous = count

    def arc(self, radius, span=math.pi / 2, before=64, category='convex_arc'):
        return dict(category=category, radius=radius, segments_before=before, span=span, residual=0.)

    def test_prominent_curves_gain_what_small_arcs_give(self):
        silhouette = self.arc(.4, math.tau, 128, 'outer_cylinder')
        ordinary, small = self.arc(.03), self.arc(.001)
        hole = self.arc(.4, math.tau, 128, 'circular_hole')
        apply_curve_reduction([silhouette, ordinary, small, hole], 80, 1.)
        # Holes and outer curves of one size share the finer count.
        self.assertEqual([f['segments'] for f in (silhouette, ordinary, small, hole)], [20, 3, 2, 20])
        self.assertLess(small['auto_deviation_m'], 1e-4 + 2e-6)

    def test_planning_stays_bounded_and_monotone(self):
        for radius in (.0005, .003, .02, .1, .4):
            for span in (math.pi / 2, math.tau):
                previous = 64
                for strength in range(101):
                    plain, planned = self.arc(radius, span), self.arc(radius, span)
                    apply_curve_reduction([plain], strength)
                    apply_curve_reduction([planned], strength, 1.)
                    count = planned['segments']
                    self.assertLessEqual(count, previous)
                    error = radius * (1 - math.cos(span / count / 2))
                    self.assertTrue(count == 64 or error <= PROMINENT + 1e-12)
                    if radius < .1:
                        self.assertLessEqual(count, min(64, math.ceil(1.5 * plain['segments'])))
                    self.assertGreaterEqual(count, max(2, math.floor(span / math.radians(45) + .01)))
                    if strength == 0:
                        self.assertEqual(count, 64)
                    previous = count

    def test_equivalent_radii_agree_without_adding_segments(self):
        curves = [self.arc(.02), self.arc(.02 * (1 + 5e-4), before=2), self.arc(.02, math.pi / 2 + 5e-4)]
        apply_curve_reduction(curves, 80, 1.)
        self.assertEqual([f['segments'] for f in curves], [3, 2, 3])

    def test_arc_beside_a_dense_curved_row_keeps_its_segments(self):
        n, angles = 8, [math.pi / 2 * i / 8 for i in range(9)]
        rows = [[(r * math.cos(a), r * math.sin(a), z) for a in angles] for r, z in ((1., 0.), (1., .1), (.97, .13))]
        plane = [(math.cos(a), math.sin(a), .1 + .2 * math.cos(a)) for a in angles]

        def planned(top, following, size):
            vertices = rows[0] + top + following
            quads = [[k * (n + 1) + i, k * (n + 1) + i + 1, (k + 1) * (n + 1) + i + 1, (k + 1) * (n + 1) + i]
                     for k in range(1 + bool(following)) for i in range(n)]
            if not following:
                quads.append([*range(n + 1, 2 * n + 2)][::-1])
            f = dict(self.arc(1., before=n), faces=list(range(n)), vertices=list(range(2 * n + 2)),
                     frame=[[1, 0, 0], [0, 1, 0], [0, 0, 1]],
                     boundary=[[k * (n + 1) + i, k * (n + 1) + i + 1] for k in (0, 1) for i in range(n)]
                     + [[0, n + 1], [n, 2 * n + 1]])
            mark_dense_rims(vertices, quads, [f])
            apply_curve_reduction([f], 80, size)
            return f['dense_rim'], f['segments']

        self.assertEqual(planned(rows[1], rows[2], 4.), (True, n))
        # Invisible at this size, so the row may differ.
        self.assertEqual(planned(rows[1], rows[2], 40.), (True, 3))
        for flat in (rows[1], plane):
            self.assertEqual(planned(flat, [], 4.)[0], False)
            self.assertLess(planned(flat, [], 4.)[1], n)

    def test_dense_rim_rule_spares_circles_and_keeps_equal_arcs_equal(self):
        arcs = [dict(self.arc(1., before=8), dense_rim=dense) for dense in (True, False)]
        circle = dict(self.arc(1., math.tau, 32, 'outer_cylinder'), dense_rim=True)
        apply_curve_reduction([*arcs, circle], 80, 4.)
        self.assertEqual([f['segments'] for f in arcs], [8, 8])
        self.assertLess(circle['segments'], 32)

    def test_dimension_safeguards_run_after_the_plan(self):
        hole = dict(self.arc(.001, math.tau, 64, 'circular_hole'), id=0, sign=-1, full=True, lo=0., hi=1.,
                    frame=[[1, 0, 0], [0, 1, 0], [0, 0, 1]], origin=[0, 0, 0], center=[0, 0], start=0.)
        apply_curve_reduction([hole], 100, 1.)
        plan_dimensions([hole], True, True)
        self.assertGreaterEqual(hole['segments'], bore_segments(64))

    def test_reduction_input_and_unsampled_rectangles(self):
        for bad in (-1., float('nan'), 101.):
            with self.assertRaises(ValueError):
                apply_curve_reduction([], bad)
        for category in ('rectangular_hole', 'concave_arc'):
            self.assertIn('full_loops', [v[0] for v in variants([dict(category=category)])])

    def test_locked_end_does_not_block_independent_seam(self):
        features = [dict(id=i, category='convex_arc', vertices=[i, i + 1], faces=[i],
                         measured_axis=bool(i)) for i in range(4)]

        def attempt(selected):
            ids = {f['id'] for f in selected if f['decision'] == 'REBUILD'}
            if 1 in ids:
                raise GeometricConflict('locked end')
            return ids, None, None, {'after': {'t': 100 - len(ids)}}

        def plans(eligible):
            self.assertEqual({f['id'] for f in eligible}, {2, 3})
            return {i: dict(segments=3) for i in (2, 3)}

        result, skipped, _ = recover(features, DEFAULTS, attempt, lambda _: None, plan_profiles=plans)
        self.assertEqual(result[0], {0, 2, 3})
        self.assertEqual([row['feature'] for row in skipped], [1])
