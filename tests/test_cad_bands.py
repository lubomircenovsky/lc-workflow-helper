"""Halving circles and arcs of open surfaces: what may change, what must stay."""
import math
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_mesh_tool.bands import _move, halve
from cad_mesh_tool.geometry import topology
from cad_mesh_tool.intersections import intersections
from cad_mesh_tool.open_surface import _OpenSurface, boundary_edges, tolerance

STEP = math.radians(30)


def revolved(profile, n=24, span=math.tau, start=0., inward=False):
    """Triangles of a (radius, z) profile turned about Z; a full turn closes."""
    full = abs(span - math.tau) < 1e-9
    columns = n if full else n + 1
    angle = start + span * np.arange(columns) / n
    vertices = [(r * math.cos(a), r * math.sin(a), z) for r, z in profile for a in angle]
    faces = []
    for i in range(len(profile) - 1):
        for k in range(n):
            a, b = i * columns + k, i * columns + (k + 1) % columns
            quad = [a, b, b + columns, a + columns]
            faces += [[quad[0], quad[1], quad[2]], [quad[0], quad[2], quad[3]]]
    return vertices, [face[::-1] for face in faces] if inward else faces


def joined(*parts):
    """One surface with two far sheets, so that the parts are not the outline."""
    vertices, faces = [], []
    sheets = [([(-20, -20, z), (20, -20, z), (20, 20, z), (-20, 20, z)], [[0, 1, 2], [0, 2, 3]]) for z in (-9, 9)]
    for v, f in (*parts, *sheets):
        faces += [[i + len(vertices) for i in face] for face in f]
        vertices += v
    return np.array(vertices, dtype=float) / 1000, faces


def halved(*parts, locked=(), step=STEP):
    vertices, faces = joined(*parts)
    diagonal = float(np.linalg.norm(np.ptp(vertices, axis=0)))
    border = {vi for edge in boundary_edges(faces) for vi in edge}
    epsilon = tolerance(diagonal, 80)
    surface = halve(_OpenSurface(vertices, faces, set(locked) | border, epsilon, border, []), step, diagonal, epsilon)
    out = list(surface.faces.values())
    assert not border & surface.target.keys() and boundary_edges(out) == boundary_edges(faces)
    counts = topology(out)
    assert not any(counts[key] for key in ('nonmanifold', 'winding', 'duplicates'))
    assert not intersections(vertices, np.array(out))['intersections']
    return surface


def left(surface, first, count):
    """How many of ``count`` vertices from ``first`` remain."""
    return sum(vi not in surface.target for vi in range(first, first + count))


LEVELS = [(2, -4), (2, -2), (2, 2), (2, 4)]


class Bands(unittest.TestCase):
    def test_outer_cylinder_keeps_its_open_ends(self):
        surface = halved(revolved(LEVELS))
        self.assertEqual([left(surface, 24 * k, 24) for k in range(4)], [24, 12, 12, 24])
        removed = [{vi % 24 for vi in surface.target if vi // 24 == k} for k in (1, 2)]
        self.assertEqual(removed[0], removed[1])

    def test_48_segments_become_24(self):
        surface = halved(revolved(LEVELS, 48))
        self.assertEqual(left(surface, 48, 96), 48)

    def test_cone_is_one_band(self):
        surface = halved(revolved([(3, -4), (2.5, -2), (1.5, 2), (1, 4)]))
        self.assertEqual((left(surface, 24, 48), len(surface.bands)), (24, 1))

    def test_coaxial_parts_choose_their_own_phase(self):
        other = [(1.5, z + 30) for z in (-4, -2, 2, 4)]
        surface = halved(revolved(LEVELS), revolved(other, start=.05))
        self.assertEqual(len(surface.bands), 2)
        self.assertEqual(left(surface, 0, 192), 192 - 48)

    def test_shaft_changes_and_its_bore_stays(self):
        bore = [(2.02, z) for _, z in LEVELS]
        surface = halved(revolved(LEVELS), revolved(bore, inward=True))
        self.assertEqual((left(surface, 0, 96), left(surface, 96, 96)), (72, 96))
        self.assertIn('opening', surface.report['refused_rows'])

    def test_fine_bore_may_lose_one_percent(self):
        surface = halved(revolved(LEVELS, 48, inward=True))
        self.assertEqual(left(surface, 0, 192), 192 - 48)

    def test_thin_tube_stays(self):
        inside = [(1.8, z) for _, z in LEVELS]
        surface = halved(revolved(LEVELS), revolved(inside, inward=True))
        self.assertFalse(surface.target)
        self.assertIn('wall thickness', surface.report['refused_rows'])

    def test_bend_changes_on_both_sides_or_not_at_all(self):
        outer = revolved(LEVELS, 6, math.pi / 2)
        inner = revolved([(1, z) for _, z in LEVELS], 6, math.pi / 2, inward=True)
        surface = halved(outer, inner)
        self.assertEqual((left(surface, 7, 14), left(surface, 35, 14)), (8, 8))
        self.assertEqual({vi % 7 for vi in surface.target}, {1, 3, 5})
        self.assertEqual(len(surface.bands), 1)
        locked = halved(outer, inner, locked=[8, 15])
        self.assertFalse(locked.target)
        coarse = halved(outer, revolved([(1, z) for _, z in LEVELS], 5, math.pi / 2, inward=True))
        self.assertFalse(coarse.target)

    def test_inner_arc_needs_tangent_ends(self):
        # The two open ends of a bare arc prove no fillet; planes in line with them do.
        arc = revolved(LEVELS, 6, math.pi / 2, inward=True)
        self.assertFalse(halved(arc).target)
        points = [(2 * math.cos(a), 2 * math.sin(a)) for a in np.linspace(0, math.pi / 2, 7)]
        line = [(2, -5), *points, (-5, 2)]
        vertices = [(x, y, z) for z in (-4, -2, 2, 4) for x, y in line]
        faces = [face for i in range(3) for k in range(8) for a in [9 * i + k]
                 for face in ([a + 10, a + 1, a], [a + 9, a + 10, a])]
        surface = halved((vertices, faces))
        self.assertEqual({vi % 9 for vi in surface.target}, {2, 4, 6})
        half = revolved(LEVELS, 12, math.pi, inward=True)
        self.assertFalse(halved(half).target)

    def test_irregular_odd_and_coarse_circles_stay(self):
        vertices, faces = revolved(LEVELS)
        for k in (1, 2):
            a = math.tau * 3.4 / 24
            vertices[24 * k + 3] = (2 * math.cos(a), 2 * math.sin(a), LEVELS[k][1])
        # Only the even part of the circle changes; as a bore it would be an opening.
        surface = halved((vertices, faces))
        self.assertTrue(surface.target and not {vi % 24 for vi in surface.target} & {2, 3, 4})
        self.assertFalse(halved((vertices, [face[::-1] for face in faces])).target)
        self.assertFalse(halved(revolved(LEVELS, 25)).target)
        self.assertFalse(halved(revolved(LEVELS, 16)).target)
        self.assertFalse(halved(revolved(LEVELS), step=math.radians(20)).target)

    def budgets(self, profile):
        """({row radius: budget of the faces between it and the next row}, diagonal, epsilon)"""
        vertices, _ = joined(part := revolved(profile))
        (band,), diagonal = halved(part).bands, float(np.linalg.norm(np.ptp(vertices, axis=0)))
        found = {tuple(sorted({vi // 24 for vi in face})): budget for budget, _, part in band['parts'] for face in part}
        return found, diagonal, tolerance(diagonal, 80)

    def test_each_row_has_the_budget_of_its_own_radius(self):
        found, diagonal, epsilon = self.budgets([(4, -4), (4, -2), (1.5, 2), (1.5, 4)])
        for rows, radius in (((0, 1), 4), ((1, 2), 4), ((2, 3), 1.5)):
            sag = radius / 1000 * (1 - math.cos(math.pi / 12))
            self.assertAlmostEqual(found[rows], max(epsilon, min(.005 * diagonal, .1 * epsilon + sag)), delta=1e-7)

    def test_a_slope_lowers_the_budget(self):
        # The slope of the faces is 0.2, so its step is 0.25.
        found, _, epsilon = self.budgets([(3, 0), (5, .4), (7, .8)])
        self.assertAlmostEqual(found[0, 1], .1 * epsilon + .25 * 5e-3 * (1 - math.cos(math.pi / 12)), delta=1e-7)

    def test_a_flat_shoulder_is_named_with_what_it_loses(self):
        surface = halved(revolved([(4, -4), (4, 0), (2, 0), (2, 4)]))
        flat = {tuple(sorted(f)) for band in surface.bands for f in band['flat']}
        self.assertEqual(flat, {tuple(sorted(f)) for f in revolved([(4, -4), (4, 0), (2, 0), (2, 4)])[1][48:96]})
        self.assertEqual({t[1] for band in surface.bands for t in band['trims']}, set(surface.target))
        for t in (t for band in surface.bands for t in band['trims']):
            self.assertEqual({t[0] % 24, t[2] % 24}, {(t[1] - 1) % 24, (t[1] + 1) % 24})

    def test_an_old_sliver_does_not_excuse_a_new_one(self):
        for y, allowed in ((-.99, False), (-.7, True)):
            vertices = np.array([(0, 0, 0), (1, 0, 0), (-.001, .9, 0), (-.001, -.6, 0), (0, y, 0), (.5, -.5, 0)])
            faces = [[0, a, b] for a, b in ((1, 2), (2, 3), (3, 4), (4, 5), (5, 1))]
            surface = _OpenSurface(vertices, faces, set(), 1., set(range(1, 6)), [])
            self.assertEqual(_move(surface, {0: 1}, math.radians(10)) is not None, allowed)

    def test_the_highest_reduction_keeps_the_turn_limit(self):
        # 16 segments would become 8 and turn the faces by 11.25 degrees.
        self.assertFalse(halved(revolved(LEVELS, 16), step=math.radians(45)).target)
        self.assertTrue(halved(revolved(LEVELS), step=math.radians(45)).target)

    def test_locked_row_stays_and_the_other_changes(self):
        surface = halved(revolved(LEVELS), locked=range(24, 48))
        self.assertEqual([left(surface, 24 * k, 24) for k in range(4)], [24, 24, 12, 24])

    def test_large_wheel_and_outline_stay(self):
        wheel = halved(revolved([(15 * r / 2, z) for r, z in LEVELS]))
        self.assertIn('prominent curve', wheel.report['refused_rows'])
        self.assertFalse(wheel.target)
        outside = halved(revolved([(2, z + 30) for _, z in LEVELS]), revolved([(2, z - 30) for _, z in LEVELS]))
        self.assertTrue(outside.target)
        rows = [(1, -4), (1, -2), (2, 0), (1, 2), (1, 4)]
        vertices, faces = revolved(rows)
        moved = halved(([(x + 30, y, z) for x, y, z in vertices], faces))
        self.assertIn('outline', moved.report['refused_rows'])
        self.assertFalse(moved.target)

    def test_collision_puts_the_band_back(self):
        # A pin inside the shaft wall ends 0.01 mm below the surface, in the middle of a future chord.
        a = math.radians(15)
        pin = [(r * math.cos(a) + s * -math.sin(a), r * math.sin(a) + s * math.cos(a), z)
               for r, s, z in ((1.99, 0, 0), (1.5, .1, 0), (1.5, 0, .1))]
        surface = halved(revolved(LEVELS), (pin, [[0, 1, 2]]))
        b = [(x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a), z) for x, y, z in pin]
        both = halved(revolved(LEVELS), (pin, [[0, 1, 2]]), (b, [[0, 1, 2]]))
        self.assertTrue(surface.target)
        self.assertFalse(both.target)
        self.assertIn('intersection', both.report['refused_rows'])


if __name__ == '__main__':
    unittest.main()
