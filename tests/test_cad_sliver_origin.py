"""Thin triangles kept from the source are reported apart from new ones."""
import sys
import types
import unittest

import numpy as np

# validate.py imports Blender's mathutils at module level; split_slivers does not use it.
if 'mathutils' not in sys.modules:
    stub = types.ModuleType('mathutils')
    stub.Vector = None
    bvh = types.ModuleType('mathutils.bvhtree')
    bvh.BVHTree = None
    stub.bvhtree = bvh
    sys.modules.update({'mathutils': stub, 'mathutils.bvhtree': bvh})

from cad_mesh_tool.validate import quality, split_slivers  # noqa: E402


class SliverOriginTests(unittest.TestCase):
    def setUp(self):
        # Triangle 0 is a sliver, triangle 1 is well shaped.
        self.v = np.array([[0., 0, 0], [1, 0, 0], [.5, 1e-5, 0], [0, 1, 0]])
        self.t = np.array([[0, 1, 2], [0, 1, 3]])
        self.bq, _ = quality(self.v, self.t)

    def check(self, w, u, mapping):
        aq, _ = quality(w, u)
        new, kept = split_slivers(self.v, self.t, self.bq, w, u, aq, mapping)
        return new.tolist(), kept.tolist()

    def test_unchanged_source_sliver_is_inherited(self):
        w = self.v[[3, 0, 1, 2]]
        self.assertEqual(self.check(w, np.array([[1, 2, 3], [1, 2, 0]]), [1, 2, 3, 0]), ([], [0]))

    def test_moved_or_new_sliver_is_introduced(self):
        moved = self.v.copy()
        moved[2, 1] = 2e-5
        self.assertEqual(self.check(moved, self.t, [0, 1, 2, 3]), ([0], []))
        # No map: every sliver counts as introduced.
        self.assertEqual(self.check(self.v, self.t, None), ([0], []))
        # Removed source vertex (-1) cannot vouch for an output triangle.
        self.assertEqual(self.check(self.v, self.t, [0, 1, -1, 3]), ([0], []))


class InheritedSliverGrowthTests(unittest.TestCase):
    """Source sliver (0,0,0), (1,0,0), (0.5, 1.1e-6, 0) in metres; Q = L / h."""

    H = 1.1e-6

    def setUp(self):
        self.v = np.array([[0., 0, 0], [1, 0, 0], [.5, self.H, 0], [0, 1, 0]])
        self.t = np.array([[0, 1, 2], [0, 1, 3]])
        self.bq, _ = quality(self.v, self.t)

    def apex(self, height):
        w = self.v.copy()
        w[2, 1] = height
        return w

    def check(self, w, u=None, mapping=(0, 1, 2, 3), aq=None, bq=None):
        u = self.t if u is None else u
        aq = quality(w, u)[0] if aq is None else aq
        new, kept = split_slivers(self.v, self.t, self.bq if bq is None else bq, w, u, aq, mapping)
        return new.tolist(), kept.tolist()

    def test_thinner_copy_within_micron_is_introduced(self):
        w = self.apex(1.01e-7)
        self.assertLessEqual(np.max(abs(w - self.v)), 1e-6)
        self.assertAlmostEqual(quality(w, self.t)[0][0] / self.bq[0], 10.89, places=2)
        self.assertEqual(self.check(w), ([0], []))

    def test_five_percent_growth_boundary(self):
        self.assertEqual(self.check(self.apex(self.H / 1.049)), ([], [0]))
        self.assertEqual(self.check(self.apex(self.H / 1.051)), ([0], []))
        limit = 1.05 * self.bq[0]
        self.assertEqual(self.check(self.v, aq=np.array([limit, 1.])), ([], [0]))
        self.assertEqual(self.check(self.v, aq=np.array([np.nextafter(limit, np.inf), 1.])), ([0], []))

    def test_mild_noise_is_inherited(self):
        w = self.v + np.random.default_rng(0).uniform(-1e-8, 1e-8, self.v.shape)
        self.assertEqual(self.check(w), ([], [0]))

    def test_improvement_is_inherited(self):
        self.assertEqual(self.check(self.apex(2e-6)), ([], [0]))

    def test_unchanged_and_remapped_indices(self):
        self.assertEqual(self.check(self.v), ([], [0]))
        # Source vertex i lands at output index mapping[i]; triangles reordered too.
        w, mapping = self.v[[2, 3, 0, 1]], [2, 3, 0, 1]
        u = np.array([[1, 2, 3], [3, 0, 2]])
        self.assertEqual(self.check(w, u, mapping), ([], [1]))
        thin = w.copy()
        thin[0, 1] = 1.01e-7
        self.assertEqual(self.check(thin, u, mapping), ([1], []))

    def test_larger_shift_is_introduced(self):
        # Even an improvement cannot be vouched for once a vertex moves > 1 µm.
        self.assertEqual(self.check(self.apex(2.2e-6)), ([0], []))

    def test_missing_or_invalid_evidence_is_introduced(self):
        self.assertEqual(self.check(self.v, mapping=None), ([0], []))
        self.assertEqual(self.check(self.v, mapping=[0, 1, -1, 3]), ([0], []))
        self.assertEqual(self.check(self.v, mapping=[0, 1, 9, 3]), ([0], []))
        for bad in (np.inf, np.nan):
            self.assertEqual(self.check(self.v, bq=np.array([bad, 1.])), ([0], []))
        self.assertEqual(self.check(self.v, aq=np.array([np.inf, 1.])), ([0], []))


if __name__ == '__main__':
    unittest.main()
