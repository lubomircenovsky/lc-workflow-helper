"""Vertex collapse on unrecognised curved surface: the pure core, without Blender."""
import unittest

import numpy as np

from cad_mesh_tool.collapse import collapse_vertices, wanted
from cad_mesh_tool.geometry import topology
from cad_mesh_tool.quality import closed, volume


def tube(sides=96, radius=.01, height=.05, rows=1):
    """Closed prism with n-gon caps; its walls are split into triangles."""
    vertices = [(radius * np.cos(a), radius * np.sin(a), height * z / rows)
                for z in range(rows + 1) for a in 2 * np.pi * np.arange(sides) / sides]
    faces = [list(range(sides))[::-1], [rows * sides + i for i in range(sides)]]
    for z in range(rows):
        for i in range(sides):
            a, b = z * sides + i, z * sides + (i + 1) % sides
            faces += [[a, b, b + sides], [a, b + sides, a + sides]]
    return np.array(vertices), faces


def euler(faces):
    return len({i for f in faces for i in f}) - topology(faces)['edges'] + len(faces)


class CollapseTests(unittest.TestCase):
    def run_tube(self, budget=5e-5,locked=(), **shape):
        v, faces = tube(**shape)
        self.surface = collapse_vertices(v, faces, locked, budget)
        return v, faces, [self.surface.faces[i] for i in sorted(self.surface.faces)]

    def test_curved_wall_is_thinned_within_the_budget(self):
        for rows in (1, 3):
            v, before, after = self.run_tube(rows=rows)
            self.assertLess(len(after), .6 * len(before))
            self.assertTrue(closed(after))
            self.assertEqual(euler(after), 2)
            # A large cap must not make every collapse re-evaluate the whole rim.
            self.assertLess(self.surface.evaluations, 30 * len(v))
            used = {i for f in after for i in f}
            # No new positions, and every original vertex is accounted for.
            self.assertEqual(used | set(self.surface.target), set(range(len(v))))
            self.assertFalse(used & set(self.surface.target))
            # The rims stay on their planes and no chord leaves the budget.
            for face in after:
                p = v[face]
                if np.ptp(p[:, 2]) == 0:
                    continue
                middle = (p + np.roll(p, -1, axis=0)) / 2
                self.assertGreaterEqual(np.linalg.norm(middle[:, :2], axis=1).min(), .01 - 6e-5)

    def test_result_is_deterministic(self):
        self.assertEqual(self.run_tube()[2], self.run_tube()[2])

    def test_locked_vertices_and_their_faces_stay(self):
        v, before, after = self.run_tube(locked=range(96))
        self.assertTrue(set(range(96)) <= {i for f in after for i in f})
        self.assertFalse(set(range(96)) & set(self.surface.target))
        self.assertLess(len(after), len(before))
        self.assertEqual(self.run_tube(locked=range(192))[2], before)

    def test_no_budget_changes_nothing(self):
        _, before, after = self.run_tube(budget=0.)
        self.assertEqual(after, before)

    def test_corners_and_sharp_folds_stay(self):
        # Coarse prism: the folds between its walls are creases that end at the caps.
        _, before, after = self.run_tube(budget=1., sides=6)
        self.assertEqual(after, before)

    def test_volume_stays(self):
        v, before, after = self.run_tube(rows=2)

        def triangles(faces):
            return np.array([[f[0], f[i], f[i + 1]] for f in faces for i in range(1, len(f) - 1)])
        self.assertAlmostEqual(volume(v, triangles(after)) / volume(v, triangles(before)), 1, delta=5e-3)

    def test_only_weak_lightweight_auto_results_qualify(self):
        auto = dict(auto_reduction=80, auto_objective='LIGHTWEIGHT')
        self.assertTrue(wanted(auto, 6158, 6154))
        self.assertFalse(wanted(auto, 1000, 800))
        self.assertFalse(wanted(dict(auto, auto_reduction=0), 1000, 1000))
        self.assertFalse(wanted(dict(auto, auto_objective='EDITABLE'), 1000, 1000))
        self.assertFalse(wanted(dict(auto, preserve_curve_segmentation=True), 1000, 1000))
        self.assertFalse(wanted({}, 1000, 1000))  # Power mode.


if __name__ == '__main__':
    unittest.main()
