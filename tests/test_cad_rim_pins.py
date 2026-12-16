"""Rim sampling keeps vertices shared with a neighbouring bend."""
import math
import sys
import types
import unittest

# rebuild.py imports Blender's mathutils at module level; rim sampling does not use it.
if 'mathutils' not in sys.modules:
    stub = types.ModuleType('mathutils')
    stub.Vector = None
    bvh = types.ModuleType('mathutils.bvhtree')
    bvh.BVHTree = None
    geometry = types.ModuleType('mathutils.geometry')
    geometry.delaunay_2d_cdt = None
    stub.bvhtree, stub.geometry = bvh, geometry
    sys.modules.update({'mathutils': stub, 'mathutils.bvhtree': bvh, 'mathutils.geometry': geometry})

from cad_mesh_tool.errors import GeometricConflict  # noqa: E402
from cad_mesh_tool.rebuild import rim_aliases, select_rim_samples  # noqa: E402


class RimPinTests(unittest.TestCase):
    def test_open_rim_keeps_required_sample(self):
        theta = {i: i / 10 for i in range(11)}
        free = select_rim_samples(list(theta), theta, 3, 1.0, False)
        self.assertEqual(free, [0, 5, 10])
        pinned = select_rim_samples(list(theta), theta, 3, 1.0, False, required={3})
        self.assertEqual(pinned, [0, 3, 10])
        # The pinned sample is its own alias, so neighbouring rims agree on it.
        self.assertEqual(rim_aliases(list(theta), pinned, theta, False)[3], 3)

    def test_full_rim_keeps_required_after_last_target(self):
        theta = {i: 2 * math.pi * i / 12 for i in range(12)}
        pinned = select_rim_samples(list(theta), theta, 4, 2 * math.pi, True, required={11})
        self.assertEqual(len(pinned), 4)
        self.assertIn(11, pinned)
        self.assertEqual(pinned, sorted(pinned))

    def test_unsatisfiable_required_samples_are_a_conflict(self):
        theta = {i: i / 4 for i in range(5)}
        with self.assertRaises(GeometricConflict):
            select_rim_samples(list(theta), theta, 3, 1.0, False, required={1, 2, 3})

    def test_no_required_matches_previous_result(self):
        theta = {i: (i * 0.37) % 1.0 for i in range(9)}
        self.assertEqual(select_rim_samples(list(theta), theta, 4, 1.0, False),
                         select_rim_samples(list(theta), theta, 4, 1.0, False, required=()))


if __name__ == '__main__':
    unittest.main()
