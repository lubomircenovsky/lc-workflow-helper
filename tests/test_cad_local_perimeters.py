"""Contour recognition and locally shortened support loops, without Blender's CDT."""
import math
import sys
import types
import unittest
from unittest.mock import patch

import numpy as np

if 'mathutils' not in sys.modules:
    stub = types.ModuleType('mathutils')
    stub.Vector = None
    bvh = types.ModuleType('mathutils.bvhtree')
    bvh.BVHTree = None
    geometry = types.ModuleType('mathutils.geometry')
    geometry.delaunay_2d_cdt = None
    stub.bvhtree, stub.geometry = bvh, geometry
    sys.modules.update({'mathutils': stub, 'mathutils.bvhtree': bvh, 'mathutils.geometry': geometry})

from cad_mesh_tool.contours import classify, corner_support, summary  # noqa: E402
from cad_mesh_tool.sparse_perimeter import (  # noqa: E402
    aligned_box, audit, choose, choose_local, is_simple, minimum_gap, parallel_ring)

QUALITY = 'cad_mesh_tool.rebuild.annulus_quality'


def rectangle(x, y):
    return np.array([[-x, -y], [x, -y], [x, y], [-x, y]], dtype=float)


def rounded(x, y, radii, steps=4):
    """Rounded rectangle with one radius per corner, starting bottom right."""
    result = []
    for k, (sx, sy, r) in enumerate(zip((1, 1, -1, -1), (-1, 1, 1, -1), radii)):
        angles = -math.pi / 2 + k * math.pi / 2 + np.linspace(0, math.pi / 2, steps + 1)
        result.append(np.column_stack((sx * (x - r) + r * np.cos(angles), sy * (y - r) + r * np.sin(angles))))
    return np.vstack(result)


def slot(half, radius, steps=6):
    angle = np.linspace(-math.pi / 2, math.pi / 2, steps + 1)
    end = np.column_stack((half + radius * np.cos(angle), radius * np.sin(angle)))
    return np.vstack((end, -end))


def rotate(points, theta):
    c, s = math.cos(theta), math.sin(theta)
    return points @ np.array([[c, s], [-s, c]])


class ContourTests(unittest.TestCase):
    def test_known_shapes_under_rotation_direction_and_start(self):
        shapes = dict(
            rectangle=rectangle(.03, .01), slot=slot(.04, .02), rounded_rectangle=rounded(.05, .03, (.01,) * 4))
        for kind, shape in shapes.items():
            for theta in (0., .234, math.pi / 4, 1.2, math.pi / 2, 2.9):
                for path in (shape, np.roll(shape[::-1], 3, axis=0)):
                    with self.subTest(kind=kind, theta=theta):
                        found = classify(rotate(path, theta))
                        self.assertEqual(found['kind'], kind)
                        expected = np.array([math.cos(theta), math.sin(theta)])
                        self.assertAlmostEqual(abs(found['axis'] @ expected), 1., places=9)

    def test_short_slot_keeps_its_wall_axis(self):
        # Straight walls (4 mm) are shorter than the end facets (about 10 mm).
        shape = slot(.002, .02)
        lengths = np.linalg.norm(np.roll(shape, -1, axis=0) - shape, axis=1)
        self.assertLess(.004, lengths.max())
        for theta in (0., .4, math.pi / 2):
            found = classify(rotate(shape, theta))
            self.assertEqual(found['kind'], 'slot')
            self.assertAlmostEqual(abs(found['axis'] @ [math.cos(theta), math.sin(theta)]), 1., places=9)
            box = aligned_box(rotate(shape, theta), .015) @ np.array(
                [[math.cos(theta), -math.sin(theta)], [math.sin(theta), math.cos(theta)]])
            np.testing.assert_allclose(np.ptp(box, axis=0), [.074, .07], atol=1e-9)

    def test_radii_groups(self):
        repeated = classify(rounded(.05, .03, (.01, .004, .01, .004)))
        self.assertEqual(repeated['kind'], 'repeated_radii')
        self.assertEqual([r['count'] for r in repeated['radii']], [2, 2])
        self.assertAlmostEqual(repeated['radii'][1]['radius_m'], .01, places=6)
        self.assertEqual(classify(rounded(.05, .03, (.004, .006, .008, .01)))['kind'], 'mixed')
        self.assertIsInstance(summary(repeated)['axis'], list)

    def test_ambiguous_and_invalid_contours_are_not_guessed(self):
        circle = np.column_stack((np.cos(np.arange(32) * math.tau / 32), np.sin(np.arange(32) * math.tau / 32)))
        self.assertEqual(classify(circle)['kind'], 'circle')
        self.assertIsNone(classify(circle)['axis'])
        hexagon = np.column_stack((np.cos(np.arange(6) * math.tau / 6), np.sin(np.arange(6) * math.tau / 6)))
        self.assertEqual(classify(hexagon)['kind'], 'polygon')
        self.assertEqual(classify(rectangle(1, 1) @ np.array([[1, 0], [.3, 1]]))['kind'], 'polygon')
        self.assertEqual(classify([[0, 0], [1, 0], [1, 0], [0, 1]])['kind'], 'unknown')
        self.assertEqual(classify([[0, 0], [1, 0], [np.nan, 1]])['kind'], 'unknown')

    def test_corner_support(self):
        shape = rounded(.05, .03, (.01, .004, .01, .004))
        ring = corner_support(classify(shape), .005)
        self.assertEqual(len(ring), 4)
        self.assertAlmostEqual(minimum_gap(ring, shape), .005, places=12)
        self.assertIsNone(corner_support(classify(slot(.04, .02)), .005))


@patch(QUALITY, lambda ring, hole: 5.)
class LocalLoopTests(unittest.TestCase):
    def test_rectangle_keeps_four_vertices_and_only_the_near_side_shrinks(self):
        hole, outer = rectangle(.03, .01), rectangle(.034, .2)
        outer[:, 0] = [-.2, .036, .036, -.2]
        for theta in (0., .3, math.pi / 2, 2.):
            for path in (hole, np.roll(hole[::-1], 1, axis=0)):
                h, o = rotate(path, theta), rotate(outer, theta)
                self.assertIsNone(choose(h, o, [], .015))
                ring, attempts = choose_local(h, o, [], .015)
                self.assertEqual(len(ring), 4)
                local = attempts[-1]['local']
                self.assertEqual(local['shortened_sides'], 1)
                back = rotate(ring, -theta)
                np.testing.assert_allclose([back[:, 0].min(), back[:, 1].min(), back[:, 1].max()],
                                           [-.045, -.025, .025], atol=1e-9)
                self.assertTrue(.03 < back[:, 0].max() < .036)
                self.assertAlmostEqual(attempts[-1]['clearance'], back[:, 0].max() - .03, places=9)

    def test_diagonal_bend_preserves_best_common_gap(self):
        # x + y <= .063 leaves 23 mm between the corner and the bend
        # along the two axes combined. Growing x first must not starve y.
        outer = np.array([[-.2, -.2], [.2, -.2], [.2, -.137], [-.137, .2], [-.2, .2]])
        _, attempts = choose_local(rectangle(.03, .01), outer, [], .015)
        np.testing.assert_allclose(sorted(attempts[-1]['local']['sides_m']),
                                   [.0105, .0105, .015, .015], atol=1e-9)

    def test_slot_box_and_dense_fallback(self):
        hole = slot(.04, .02)
        outer = np.array([[-.2, -.024], [.2, -.024], [.2, .2], [-.2, .2]])
        ring, attempts = choose_local(hole, outer, [], .015)
        self.assertEqual((len(ring), attempts[-1]['shape']), (4, 'local_box'))
        np.testing.assert_allclose([ring[:, 0].max(), ring[:, 1].max()], [.075, .035], atol=1e-9)
        with patch(QUALITY, lambda ring, hole: 50.):
            ring, attempts = choose_local(hole, outer, [], .015)
        self.assertEqual(attempts[-1]['layout'], 'parallel_strips')
        self.assertEqual(len(ring), len(hole))
        self.assertAlmostEqual(ring[:, 1].max(), .035)
        # The mitred corner of the end facets lies slightly beyond the offset.
        self.assertTrue(.075 <= ring[:, 0].max() < .0755)
        self.assertTrue(is_simple(ring))

    def test_neighbour_receives_its_half(self):
        hole, neighbour = rectangle(.02, .02), rectangle(.02, .02) + [.05, 0.]
        outer = rectangle(.5, .5)
        ring, _ = choose_local(hole, outer, [neighbour], .015, waiting=[neighbour])
        self.assertLessEqual(ring[:, 0].max(), .025 + 1e-12)
        other, _ = choose_local(neighbour, outer, [hole, ring], .015)
        self.assertGreater(other[:, 0].min(), ring[:, 0].max())
        self.assertAlmostEqual(other[:, 0].max(), .085)

    def test_no_room_and_circle(self):
        self.assertIsNone(choose_local(rectangle(.02, .02), rectangle(.0205, .0205), [], .015))
        angle = np.arange(16) * math.tau / 16
        hole = .0065 * np.column_stack((np.cos(angle), np.sin(angle)))
        outer = np.array([[-.05, -.05], [.009, -.05], [.009, .05], [-.05, .05]])
        for quality in (5., 50.):
            with patch(QUALITY, lambda ring, hole: quality):
                ring, attempts = choose_local(hole, outer, [], .004, circular=True)
            self.assertLess(ring[:, 0].max(), .009)
            self.assertTrue(-.0107 < ring[:, 0].min() <= -.0105 + 1e-9)
            self.assertLess(attempts[-1]['clearance'], .0025)

    def test_concave_contour_never_uses_unproven_strips(self):
        hole = np.array([[0, 0], [.06, 0], [.06, .02], [.02, .02], [.02, .06], [0, .06]], dtype=float)
        outer = np.array([[-.2, -.2], [.063, -.2], [.063, .2], [-.2, .2]])
        ring, attempts = choose_local(hole, outer, [], .01)
        self.assertNotIn('strips', attempts[-1])
        self.assertTrue(is_simple(ring))
        with patch(QUALITY, lambda ring, hole: float('inf')):
            self.assertIsNone(choose_local(hole, outer, [], .01))


class AuditTests(unittest.TestCase):
    def mesh(self, offset):
        hole = rotate(slot(.04, .02), .3)
        outer = rotate(np.array([[-.2, -.024], [.2, -.024], [.2, .2], [-.2, .2]]), .3)
        with patch(QUALITY, lambda ring, hole: 50.):
            ring, attempts = choose_local(hole, outer, [], .015)
        n = len(ring)
        points = np.vstack((ring, hole)) + offset
        # Same rounding as Blender vertex coordinates.
        vertices = np.column_stack((points, np.zeros(2 * n))).astype(np.float32).astype(float)
        attempt = attempts[-1]
        perimeter = dict(ids=list(range(n)), hole=list(range(n, 2 * n)), kind='compound',
                         clearance_m=attempt['clearance'], layout='parallel_strips', strips=attempt['strips'],
                         edge_clearances_m=attempt['edge_clearances_m'], local=attempt['local'])
        return vertices, attempt['strips'], ['PERIMETER_STRAIGHT'] * n, [perimeter]

    def test_exact_local_strips_pass_and_tampering_fails(self):
        for offset in (0., 1.):
            vertices, faces, roles, perimeters = self.mesh(offset)
            self.assertEqual(audit(vertices, faces, roles, perimeters), [])
            moved = vertices.copy()
            moved[0, :2] += 5e-5
            self.assertTrue(audit(moved, faces, roles, perimeters))
            wrong = dict(perimeters[0], edge_clearances_m=[g * 1.01 for g in perimeters[0]['edge_clearances_m']])
            self.assertTrue(audit(vertices, faces, roles, [wrong]))
            self.assertTrue(audit(vertices, faces, roles, [dict(perimeters[0], clearance_m=.015)]))

    def test_equal_edge_distances_match_the_constant_offset(self):
        hole = slot(.04, .02)
        np.testing.assert_allclose(parallel_ring(hole, .01)[0], parallel_ring(hole, np.full(len(hole), .01))[0],
                                   atol=1e-14)


if __name__ == '__main__':
    unittest.main()
