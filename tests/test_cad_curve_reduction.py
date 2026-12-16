import math
import unittest

from cad_mesh_tool.auto_policy import apply_curve_reduction, variants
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
