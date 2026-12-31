"""Thinning of equal rings on round fillets: the pure core, without Blender."""
import json
import math
import unittest

import numpy as np

from cad_mesh_tool.geometry import topology
from cad_mesh_tool.quality import closed, volume
from cad_mesh_tool.rings import feature_axes, thin_rows

SIDES = 41
STEP = math.radians(30)
AXIS = [(np.zeros(3), np.array([0., 0., 1.]))]
# A cylinder of 20 mm radius that ends in a 5 mm fillet of nine 10 degree steps.
FILLET = [(.02, 0.)] + [(.015 + .005 * math.cos(a), .01 + .005 * math.sin(a))
                        for a in np.radians(np.arange(0, 91, 10))]


def lathe(profile, sides=SIDES, phase=(), jitter=0., torus=False):
    """Closed solid from (radius, height) rings; ``phase`` turns single rings by a fraction of a gap."""
    turns = 2 * np.pi * np.arange(sides) / sides + jitter * np.sin(7 * np.arange(sides)) * 2 * np.pi / sides
    vertices = [(r * np.cos(a), r * np.sin(a), z) for k, (r, z) in enumerate(profile)
                for a in turns + dict(phase).get(k, 0.) * 2 * np.pi / sides]
    n = len(profile)
    faces = [] if torus else [list(range(sides))[::-1], [(n - 1) * sides + i for i in range(sides)]]
    for k in range(n if torus else n - 1):
        for i in range(sides):
            a, b, c, d = (k * sides + i, k * sides + (i + 1) % sides,
                          (k + 1) % n * sides + (i + 1) % sides, (k + 1) % n * sides + i)
            faces += [[a, b, c], [a, c, d]]
    return np.array(vertices), faces


class RingTests(unittest.TestCase):
    def thin(self, profile=FILLET, locked=(), axes=AXIS, step=STEP, budget=1e-3, **shape):
        self.v, self.before = lathe(profile, **shape)
        self.result = thin_rows(self.v, self.before, locked, axes, step, budget)
        faces = [self.result.faces[i] for i in sorted(self.result.faces)]
        self.assertTrue(closed(faces))
        used = {i for face in faces for i in face}
        self.assertEqual(used | set(self.result.target), set(range(len(self.v))))
        self.assertFalse(used & set(self.result.target))
        euler = len(used) - topology(faces)['edges'] + len(faces)
        self.assertEqual(euler, 0 if shape.get('torus') else 2)
        json.dumps(self.result.report)
        # Whole rings only; the report counts them.
        rings = [i // SIDES for i in used]
        self.assertEqual({rings.count(k) for k in set(rings)}, {SIDES})
        self.assertEqual(self.result.report['removed_rings'], len(profile) - len(set(rings)))
        return sorted(set(rings)), faces

    def test_fillet_keeps_ends_and_every_third_ring(self):
        kept, faces = self.thin(jitter=.005)
        self.assertEqual(kept, [0, 1, 4, 7, 10])
        self.assertEqual(len(faces), 2 + 4 * 2 * SIDES)
        # A removed vertex joins its own column.
        self.assertTrue(all(a % SIDES == b % SIDES for a, b in self.result.target.items()))

        def triangles(polygons):
            return np.array([[f[0], f[i], f[i + 1]] for f in polygons for i in range(1, len(f) - 1)])
        self.assertAlmostEqual(volume(self.v, triangles(faces)) / volume(self.v, triangles(self.before)), 1, delta=.02)

    def test_any_axis_direction_and_position(self):
        v, faces = lathe(FILLET)
        turn = np.linalg.qr(np.random.default_rng(2).normal(size=(3, 3)))[0]
        moved = v @ turn + (1., 2., 3.)
        feature = dict(category='outer_cylinder', frame=turn.tolist(), origin=[1., 2., 3.], center=[0., 0.])
        axes = feature_axes([feature, dict(feature), dict(category='rectangular_hole')], np.array([.5, .5, .5]))
        self.assertEqual(len(axes), 1)
        self.assertEqual(thin_rows(moved - .5, faces, (), axes, STEP, 1e-3).report['removed_rings'], 6)

    def test_slider_and_budget_limit_the_step(self):
        for options in (dict(step=0.), dict(budget=0.), dict(budget=1e-5), dict(axes=[]),
                        dict(step=math.radians(19))):
            with self.subTest(options):
                self.assertEqual(len(self.thin(**options)[0]), len(FILLET))
        # Two steps deviate by 0.076 mm, three by 0.17 mm.
        self.assertEqual(self.thin(budget=1e-4)[0], [0, 1, 3, 5, 7, 9, 10])

    def test_locked_ring_stays(self):
        self.assertIn(3, self.thin(locked=[3 * SIDES + 5])[0])
        self.assertEqual(self.result.report['locked_rings'], 1)
        self.assertEqual(self.thin(locked=range(len(FILLET) * SIDES))[1], self.before)

    def test_silhouette_extreme_stays(self):
        barrel = [(.02 + .005 * math.cos(a), .02 * math.sin(a)) for a in np.radians(np.arange(-40, 41, 8))]
        kept = self.thin(barrel)[0]
        self.assertIn(5, kept)
        self.assertLess(len(kept), len(barrel))

    def test_irregular_rings_stay(self):
        for name, shape in dict(misaligned=dict(phase={5: .3}), uneven=dict(jitter=.3),
                                torus=dict(torus=True, profile=[(.02 + .005 * math.cos(a), .005 * math.sin(a))
                                                                for a in np.radians(np.arange(0, 360, 10))])).items():
            with self.subTest(name):
                self.thin(**shape)
                self.assertEqual(self.result.target, {})
        # An axis beside the part has no rings around it.
        self.thin(axes=[(np.array([.003, 0., 0.]), np.array([0., 0., 1.]))])
        self.assertEqual(self.result.report['rings'], 0)

    def test_ring_with_foreign_faces_stays(self):
        v, faces = lathe(FILLET)
        # One wall quad between rings 5 and 6 is no longer triangulated.
        a = 5 * SIDES
        faces = [f for f in faces if f not in ([a, a + 1, a + 1 + SIDES], [a, a + 1 + SIDES, a + SIDES])]
        faces.append([a, a + 1, a + 1 + SIDES, a + SIDES])
        target = thin_rows(v, faces, (), AXIS, STEP, 1e-3).target
        self.assertFalse({i // SIDES for i in target} & {5, 6})
        self.assertTrue(target)


if __name__ == '__main__':
    unittest.main()
