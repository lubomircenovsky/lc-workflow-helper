"""Guards of the self-intersection repair, without Blender: the union itself is injected."""
import copy
import importlib
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from cad_mesh_tool.geometry import topology
from cad_mesh_tool.intersections import intersections
from cad_mesh_tool.open_repair import describe
from cad_mesh_tool.quality import closed, volume


def curled_solid():
    """Closed block whose top surface curls through itself by about 0.03 mm.

    The curl lies inside the material (Whitney umbrella x = s^3 - a s, z = c s^2),
    so removing it changes neither the topology nor, measurably, the shape.
    """
    s = [-1., -.5, -.2, -.1, -.06, -.03, 0., .03, .06, .1, .2, .5, 1.]
    ys = [-1., -.3, -.05, 0., .05, .3, 1.]
    vertices = [(q ** 3 - (1.36e-3 * q if y == 0. else 0.), y, .03 * q * q) for y in ys for q in s]
    n, m = len(s), len(ys)
    faces = []
    for j in range(m - 1):
        for i in range(n - 1):
            a, b, c, d = j * n + i, j * n + i + 1, (j + 1) * n + i + 1, (j + 1) * n + i
            faces += [[a, b, c], [a, c, d]]
    ring = ([i for i in range(n)] + [j * n + n - 1 for j in range(1, m)]
            + [(m - 1) * n + i for i in range(n - 2, -1, -1)] + [j * n for j in range(m - 2, 0, -1)])
    base = len(vertices)
    vertices += [(vertices[i][0], vertices[i][1], -1.) for i in ring]
    center = len(vertices)
    vertices.append((0., 0., -1.))
    for k in range(len(ring)):
        k1 = (k + 1) % len(ring)
        faces += [[ring[k1], ring[k], base + k], [ring[k1], base + k, base + k1], [base + k1, base + k, center]]
    return vertices, faces


def grazing_ring(e=3e-5, steps=16):
    """Ring (Euler 0) whose top folds through itself by about ``e``; the exact union only trims it."""
    profile = [(1, 0), (1.2, 0), (1.2, .3), (1.1, .3), (1.1 - 1.6 * e, .3 - e), (1.1 + 1.3 * e, .3 - 1.2 * e),
               (1.1 - e, .3), (1, .3)]
    shifts = [0, 0, 0, 0, 0, 5e-5, 5e-5, 0]
    vertices = [(r * np.cos(a + shift), r * np.sin(a + shift), z)
                for a in np.arange(steps) * 2 * np.pi / steps for (r, z), shift in zip(profile, shifts)]
    n, faces = len(vertices), []
    for i in range(n):
        j = i // 8 * 8 + (i + 1) % 8
        faces += [[i, (i + 8) % n, j], [j, (i + 8) % n, (j + 8) % n]]
    return np.array(vertices, dtype=np.float32).astype(float).tolist(), faces


def overlapping_ring(turn=1.03, steps=36):
    """Bar swept more than one turn: one closed shell, whose union would become a torus."""
    vertices, faces = [], []
    for k in range(steps + 1):
        angle, shift = 2 * np.pi * turn * k / steps, .02 * k / steps
        for r, z in ((1., 0.), (1.3, 0.), (1.3, .3), (1., .3)):
            vertices.append(((r + shift) * np.cos(angle), (r + shift) * np.sin(angle), z + shift))
    for k in range(steps):
        for i in range(4):
            a, b = 4 * k + i, 4 * k + (i + 1) % 4
            faces += [[a, b + 4, b], [a, a + 4, b + 4]]
    e = 4 * steps
    faces += [[0, 1, 2], [0, 2, 3], [e, e + 2, e + 1], [e, e + 3, e + 2]]
    return [tuple(map(float, p)) for p in vertices], faces


def snapshot(vertices, faces, /, **changes):
    return dict(dict(name='Part', source_hash='original', unit_scale=1., vertices=[list(p) for p in vertices],
                     faces=faces, triangles=faces, materials=[2] * len(faces), sharp_edges=[],
                     normals=[[0., 0., 1.]] * (3 * len(faces)), cad_roles=None, user_protected_faces=[],
                     source_face_ids=list(range(len(faces))), source_vertex_ids=list(range(len(vertices))),
                     source_vertex_groups=[[i] for i in range(len(vertices))]), **changes)


BOX = [(x + 5., y, z) for z in (0., 1.) for x, y in ((0., 0.), (1., 0.), (1., 1.), (0., 1.))]
BOX_FACES = [[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7]] + [
    f for i in range(4) for f in ([i, (i + 1) % 4, (i + 1) % 4 + 4], [i, (i + 1) % 4 + 4, i + 4])]


def looped_block(loop=()):
    """2 x 1 x 1 block whose top outline runs through ``loop`` at x = 1.

    A counter-clockwise loop below the top is surface buried in material
    (winding 2), a clockwise one is an empty tunnel, one above is a rib.
    """
    top = [(1., 1.), *loop, (1., 1.)] if loop else [(1., 1.)]
    outline = [(0., 0.), (2., 0.), (2., 1.), *top, (0., 1.)]
    n = len(outline)
    vertices = [(x, y, z) for z in (0., 1.) for x, y in outline] + [(1., .5, 0.), (1., .5, 1.)]
    faces = []
    for i in range(n):
        k = (i + 1) % n
        faces += [[i, k, k + n], [i, k + n, i + n], [k, i, 2 * n], [i + n, k + n, 2 * n + 1]]
    return np.array(vertices), faces


def flat_ring(overlap=None):
    """Thin square ring; with ``overlap`` an open band whose ends overlap by twice that length."""
    corners = [(1, 1), (-1, 1), (-1, -1), (1, -1)]
    stations = [((x, y), (2 * x, 2 * y)) for x, y in corners]
    if overlap is not None:
        stations = [((1, -overlap), (2, -overlap)), *stations, ((1, overlap), (2, overlap))]
    n = len(stations)
    # Section corners: inner low, outer low, outer high, inner high.
    vertices = [(x, y, z) for a, b in stations for (x, y), z in ((a, 0.), (b, 0.), (b, .02), (a, .02))]
    faces = []
    for s in range(n if overlap is None else n - 1):
        for i in range(4):
            a, b = 4 * s + i, 4 * s + (i + 1) % 4
            c, d = 4 * ((s + 1) % n) + i, 4 * ((s + 1) % n) + (i + 1) % 4
            faces += [[a, b, d], [a, d, c]]
    if overlap is not None:
        e = 4 * (n - 1)
        faces += [[0, 2, 1], [0, 3, 2], [e, e + 1, e + 2], [e, e + 2, e + 3]]
    v = np.array(vertices, dtype=float)
    return v, faces if volume(v, np.array(faces)) > 0 else [f[::-1] for f in faces]


class Tree:
    """Any triangle is a valid upper bound for the exact distance search."""
    @classmethod
    def FromPolygons(cls, *_, **__):
        return cls()

    def find_nearest(self, _point):
        return None, None, 0, 0.


def with_center(offset=(0., 0., 0.), on_edge=False):
    """Union stand-in: split top triangle 4-5-6 at an inner (or edge) point, in 32-bit coordinates."""
    def union(v, faces):
        ids = [4, 5] if on_edge else [4, 5, 6]
        w = np.vstack((v, v[ids].mean(0) + offset)).astype(np.float32)
        return w, [f for f in faces if f != [4, 5, 6]] + [[4, 5, 8], [5, 6, 8], [6, 4, 8]]
    return union


class SelfUnionTests(unittest.TestCase):
    def setUp(self):
        fake = types.ModuleType('mathutils')
        fake.Vector = tuple
        fake.bvhtree = types.ModuleType('mathutils.bvhtree')
        fake.bvhtree.BVHTree = Tree
        modules = patch.dict(sys.modules, {'mathutils': fake, 'mathutils.bvhtree': fake.bvhtree})
        modules.start()
        self.addCleanup(modules.stop)
        validate = importlib.import_module('cad_mesh_tool.validate')
        self.module = importlib.import_module('cad_mesh_tool.self_union')
        for target, name, value in ((validate, 'Vector', tuple), (validate, 'BVHTree', Tree),
                                    (self.module, 'SAMPLES', 200)):
            item = patch.object(target, name, value)
            item.start()
            self.addCleanup(item.stop)

    def repair(self, union=None, shared=False, fused=False, **changes):
        self.body = snapshot(BOX, BOX_FACES, **changes)
        return self.module.repair_self_intersections(self.body, 7, shared, fused,
                                                     dict(test=union or with_center()))

    def check(self, original, result, **options):
        (v, t), (w, u) = original, result
        center = v.mean(0)
        return self.module.verify(v - center, np.array(t), w - center, np.array(u), **options)

    def refused(self, text, *args, **changes):
        with self.assertRaisesRegex(self.module.Refused, text) as caught:
            self.repair(*args, **changes)
        self.assertEqual(caught.exception.measured.get('intersecting_pairs', 7), 7)

    def test_accepted_union_has_no_stale_provenance(self):
        before = copy.deepcopy(snapshot(BOX, BOX_FACES, sharp_edges=[[4, 5], [4, 6]]))
        result, report = self.repair(sharp_edges=[[4, 5], [4, 6]])
        self.assertEqual(self.body, before)  # The input is never modified.
        json.dumps(result)
        for key in ('source_face_ids', 'source_vertex_ids', 'source_vertex_groups', 'exact_seams'):
            self.assertNotIn(key, result)
        self.assertEqual(result['source_hash'], 'original')
        self.assertEqual(result['materials'], [2] * 14)
        self.assertEqual(len(result['normals']), 42)
        self.assertEqual(result['sharp_edges'], [[4, 5], [4, 6]])
        # 32-bit Blender coordinates are replaced by the exact originals.
        np.testing.assert_allclose(result['vertices'][:8], BOX, rtol=0, atol=1e-14)
        self.assertEqual((report['intersecting_pairs'], report['triangles_before'], report['triangles_after']),
                         (7, 12, 14))
        self.assertIn('7 crossing pairs -> 0', describe(report))

    def test_split_sharp_edge_is_kept_in_pieces(self):
        v = np.array([[0., 0, 0], [2, 0, 0], [1, 0, 0], [1, 1, 0], [1, -1, 0]])
        w = v[[0, 2, 1, 3, 4]]
        faces = [[0, 1, 3], [1, 2, 3], [1, 0, 4], [2, 1, 4]]
        edges, lost = self.module.map_sharp_edges(v, [[0, 1]], w, faces, {0: 0, 1: 2, 2: 1, 3: 3, 4: 4})
        self.assertEqual((edges, lost), ([(0, 1), (1, 2)], 0))
        edges, lost = self.module.map_sharp_edges(v, [[0, 1]], w, faces[:1], {0: 0, 1: 2})
        self.assertEqual((edges, lost), ([(0, 1)], 1))

    def test_unsuitable_solids_are_refused_before_the_union(self):
        never = lambda *_: self.fail('union must not run')  # noqa: E731
        self.refused('interface', never, shared=True)
        self.refused('several materials', never, materials=[0] * 11 + [1])
        self.refused('protected', never, user_protected_faces=[3])
        self.refused('STEP', never, step_faces=[0] * 12)
        self.refused('CAD roles', never, cad_roles=['DETAIL_REBUILT'] * 12)
        self.refused('interface', never, reversed_source_faces=[1])
        self.refused('not closed', never, faces=BOX_FACES[1:], materials=[2] * 11)
        self.refused('not triangulated', never, faces=[[4, 5, 6, 7]] + BOX_FACES[:2], materials=[2] * 3)

    def test_changed_shape_is_refused(self):
        self.refused('not a closed', lambda v, f: (v, f[1:]))
        self.refused('separate shells', lambda v, f: (np.vstack((v, v + 9)), f + [[i + 8 for i in x] for x in f]))
        self.refused('zero-area', with_center(on_edge=True))
        self.refused('volume change', lambda v, f: (v * 1.001, f))
        # 0.2 mm bump: inside the volume and area caps, but not the deviation cap.
        self.refused('surface deviation', with_center((0., 0., 2e-4)))
        self.refused('usable', lambda v, f: (v[:0], []))

    def test_new_handle_is_refused(self):
        def torus(_v, _f, n=6):
            a = 2 * np.pi * np.arange(n) / n
            w = np.array([((2 + np.cos(q)) * np.cos(p), (2 + np.cos(q)) * np.sin(p), np.sin(q))
                          for p in a for q in a])
            at = lambda i, j: (i % n) * n + j % n  # noqa: E731
            return w, [f for i in range(n) for j in range(n) for f in (
                [at(i, j), at(i + 1, j), at(i + 1, j + 1)], [at(i, j), at(i + 1, j + 1), at(i, j + 1)])]
        self.refused('Euler.*Allow Fused Overlaps', torus)
        self.refused('volume change', torus, fused=True)  # The option lifts no other guard.

    def test_winding(self):
        box = np.array(BOX) - (5.5, .5, .5)
        turn = np.linalg.qr(np.random.default_rng(1).normal(size=(3, 3)))[0]
        turn *= np.linalg.det(turn)
        points = np.array([[0., 0, 0], [.49, .49, .49], [.51, 0, 0], [9, 9, 9]])
        faces = np.array(BOX_FACES)
        for v, p in ((box, points), (box @ turn, points @ turn)):
            np.testing.assert_allclose(self.module.winding(p, v, faces), [1, 1, 0, 0], atol=1e-9)
            np.testing.assert_allclose(self.module.winding(p, v, faces[:, ::-1]), [-1, -1, 0, 0], atol=1e-9)
            np.testing.assert_allclose(self.module.winding(p, v, np.vstack((faces, faces))), [2, 2, 0, 0], atol=1e-9)

    def test_only_surface_inside_material_may_disappear(self):
        block = looped_block()
        report = self.check(looped_block([(.996, .99), (1.004, .99)]), block)
        self.assertGreater(report['buried_samples'], 0)
        self.assertEqual(report['exposed_samples'], 0)
        self.assertAlmostEqual(report['buried_depth_m'], .01, delta=.003)
        self.assertLess(report['area_change'], 0)
        for text, loop in (('fills empty space', [(1.004, .99), (.996, .99)]),  # The same loop as a tunnel.
                           ('outer surface is lost', [(1.004, 1.01), (.996, 1.01)]),  # A rib.
                           ('deep, more than', [(.999, .98), (1.001, .98)]),
                           ('area loss', [(.9999, .96), (1.0001, .96)])):
            with self.subTest(text), self.assertRaisesRegex(self.module.Refused, text) as caught:
                self.check(looped_block(loop), block)
            self.assertIn('area_change', caught.exception.measured)

    def test_fused_overlap_needs_the_option(self):
        band, ring = flat_ring(4e-4), flat_ring()
        with self.assertRaisesRegex(self.module.Refused, 'from 2 to 0; Allow Fused Overlaps') as caught:
            self.check(band, ring)
        self.assertEqual(caught.exception.measured['fused_overlaps'], 1)
        report = self.check(band, ring, allow_fused=True)
        self.assertEqual((report['fused_overlaps'], report['exposed_samples']), (1, 0))
        self.assertGreater(report['buried_samples'], 0)
        # The opposite change, a lost hole, is never a fused overlap.
        with self.assertRaisesRegex(self.module.Refused, 'from 0 to 2$'):
            self.check(ring, band, allow_fused=True)

    def test_point_contact_is_split_not_counted_as_a_topology_change(self):
        # A dent from the top reaches the bottom in one point, which a Boolean merges.
        vertices = BOX + [(5.6, .4, 0.)] * 2
        faces = [f for f in BOX_FACES if f not in ([0, 2, 1], [4, 5, 6])] + [
            [0, 2, 8], [2, 1, 8], [1, 0, 8], [4, 5, 9], [5, 6, 9], [6, 4, 9]]
        welded = [[min(i, 8) for i in face] for face in faces]

        def union(v, _faces):
            return v[:9].astype(np.float32), welded
        body = snapshot(vertices, faces)
        before = copy.deepcopy(body)
        result, report = self.module.repair_self_intersections(body, 7, unions=dict(test=union))
        self.assertEqual(body, before)
        self.assertEqual((report['point_contacts'], report['before'], report['after']),
                         (1, dict(euler=2, components=1, pinched_vertices=0), report['before']))
        self.assertEqual(result['vertices'][8], result['vertices'][9])
        self.assertIn('do not use Merge by Distance', describe(report))
        # A source that is pinched itself keeps its vertices.
        _, report = self.module.repair_self_intersections(snapshot(vertices[:9], welded), 7, unions=dict(test=union))
        self.assertNotIn('point_contacts', report)
        self.assertEqual(report['after']['pinched_vertices'], 1)

    def test_only_tiny_attached_fragments_are_dropped(self):
        def with_fragment(size, attached=True, hole=False):
            def union(v, faces):
                w, result = with_center()(v, faces)
                a, b = v[4], v[5]
                n = len(w)
                w = np.vstack((w, a + (0, -size, 0), a + (0, 0, size), a, b))
                i, j = (4, 5) if attached else (n + 2, n + 3)
                sliver = [[i, j, n], [j, i, n + 1], [i, n, n + 1], [j, n + 1, n]]
                return w, result + sliver[hole:]
            return union

        _, report = self.repair(with_fragment(1e-4))
        self.assertEqual((report['debris_fragments'], report['debris_triangles']), (1, 4))
        self.assertLess(report['debris_volume'], 2e-6)
        self.assertIn('1 numerical fragment(s) dropped', describe(report))
        self.refused('of the volume', with_fragment(1e-2))
        self.refused('separate shells', with_fragment(1e-4, attached=False))
        self.refused('not a closed', with_fragment(1e-4, hole=True))

    def test_second_method_runs_only_after_a_refusal(self):
        calls = []

        def method(name, union):
            return lambda *args: calls.append(name) or union(*args)
        body = snapshot(BOX, BOX_FACES)
        broken, good = (lambda v, f: (v, f[1:])), with_center()
        unions = dict(exact=method('exact', broken), hole_tolerant=method('hole_tolerant', good))
        _, report = self.module.repair_self_intersections(body, 7, unions=unions)
        self.assertEqual((calls, report['union']), (['exact', 'hole_tolerant'], 'hole_tolerant'))
        self.assertIn('not a closed', report['refused_attempts'][0]['refused'])
        calls.clear()
        _, report = self.module.repair_self_intersections(body, 7, unions=dict(unions, exact=method('exact', good)))
        self.assertEqual((calls, report['refused_attempts']), (['exact'], []))
        with self.assertRaises(self.module.Refused) as caught:
            self.module.repair_self_intersections(body, 7, unions=dict(a=broken, b=lambda v, f: (v * 1.001, f)))
        self.assertIn('/ second method: volume change', str(caught.exception))
        self.assertIn('volume_change', caught.exception.measured['attempts'][1])

    def test_final_distance_warns(self):
        original, v = dict(vertices=BOX, triangles=BOX_FACES), np.array(BOX)
        same = self.module.compare_final(original, v, BOX_FACES, 1e-4)
        self.assertFalse(same['warning'])
        self.assertNotIn('WARNING', self.module.describe_final(same))
        for scale in (.99, 1.01):
            center = v.mean(0)
            moved = self.module.compare_final(original, center + (v - center) * scale, BOX_FACES, 1e-4)
            self.assertIn('WARNING', self.module.describe_final(moved))

    def test_remaining_crossings_are_refused(self):
        with patch.object(self.module, 'intersections', lambda *_: dict(intersections=[{}])):
            self.refused('1 intersecting triangle pairs remain')

    def test_native_fixtures_really_cross_themselves(self):
        # tests/blender_cad_auto_defects.py relies on these shapes.
        for (vertices, faces), euler in ((curled_solid(), 2), (overlapping_ring(), 2), (grazing_ring(), 0)):
            v = np.array(vertices)
            self.assertTrue(closed(faces))
            self.assertEqual(len(v) - topology(faces)['edges'] + len(faces), euler)
            self.assertGreater(volume(v, np.array(faces)), 0)
            self.assertTrue(intersections(v - v.mean(0), np.array(faces))['intersections'])


class AutoWorkerTests(unittest.TestCase):
    """The blocked paths of process_body run without Blender data."""

    @classmethod
    def setUpClass(cls):
        fake = {name: types.ModuleType(name) for name in
                ('bpy', 'bmesh', 'mathutils', 'mathutils.bvhtree', 'mathutils.geometry')}
        fake['mathutils'].Matrix = fake['mathutils'].Vector = tuple
        fake['mathutils.bvhtree'].BVHTree = Tree
        for name in ('delaunay_2d_cdt', 'tessellate_polygon'):
            setattr(fake['mathutils.geometry'], name, None)
        path = list(sys.path)
        with patch.dict(sys.modules, fake):
            cls.worker = importlib.import_module('cad_mesh_tool.auto_worker')
        sys.path[:] = path

    def run_body(self, body, profile=None, shared=()):
        source = dict(body, triangle_polygons=list(range(len(body['faces']))))
        partition = dict(faces=list(range(len(body['faces']))), reversed_faces=[], shared_interface_faces=shared)
        return self.worker.process_body(Path('unused'), source, dict(profile or {}), 0, partition)

    def test_open_solid_says_what_remains_and_whether_repair_helps(self):
        body = snapshot(BOX, BOX_FACES[1:])
        closed_box = snapshot(BOX, BOX_FACES)
        with patch('cad_mesh_tool.open_repair.repair_open_solid', lambda _body: (closed_box, {})):
            item = self.run_body(body)
            self.assertIn('3 open edge(s)', item['reason'])
            self.assertIn('can close it', item['reason'])
            self.assertIs(item['open_repair_retry'], True)
            self.assertEqual((item['status'], item['winner'], item['trials']), ('FAIL', None, []))
            # Without the intersection check nothing is recommended.
            with patch.object(self.worker, 'source_intersections_report', side_effect=RuntimeError('no detector')):
                item = self.run_body(body)
            self.assertIn('3 open edge(s)', item['reason'])
            self.assertIn('could not be checked for intersections: no detector', item['reason'])
            self.assertNotIn('open_repair_retry', item)

        def refuse(_body):
            raise ValueError('A 9-vertex hole is not planar')
        with patch('cad_mesh_tool.open_repair.repair_open_solid', refuse):
            item = self.run_body(body)
        self.assertIn('would not help: A 9-vertex hole is not planar', item['reason'])
        self.assertNotIn('open_repair_retry', item)

    def test_cap_that_would_cross_the_solid_is_not_recommended(self):
        # The bottom is a pyramid whose apex (8) stands out of the open top.
        vertices = [*BOX, (5.4, .5, 1.5)]
        faces = [[(i + 1) % 4, i, 8] for i in range(4)] + BOX_FACES[4:]
        capped = snapshot(vertices, faces + BOX_FACES[2:4])
        self.assertFalse(any(topology(capped['faces'])[k] for k in ('boundary', 'nonmanifold', 'winding')))
        with patch('cad_mesh_tool.open_repair.repair_open_solid', lambda _body: (capped, {})):
            item = self.run_body(snapshot(vertices, faces))
        self.assertRegex(item['reason'], r'would not help: the closed solid would have \d+ intersecting')
        self.assertNotIn('can close it', item['reason'])
        self.assertNotIn('open_repair_retry', item)

    def test_refused_union_keeps_the_original_diagnostics(self):
        hits = dict(intersections=[dict(a=0, b=5)])
        with patch.object(self.worker, 'prepare_source', lambda *_: dict(source_intersections=hits)):
            body = snapshot(BOX, BOX_FACES)
            item = self.run_body(body, dict(intersection_repair=True), shared=[3])
            off = self.run_body(body)
        self.assertEqual((item['status'], item['winner']), ('FAIL', None))
        self.assertEqual(item['source_intersections'], hits)
        self.assertNotIn('source_repair', item)  # Otherwise the areas could not be shown on the source.
        self.assertIn('shares an interface', item['intersection_repair']['refused'])
        self.assertNotIn('intersection_repair', off)

    def test_rejected_repaired_copy_keeps_the_measured_report(self):
        calls = []

        def prepare(*_):
            calls.append(1)
            if len(calls) == 2:
                raise ValueError('discovery failed')
            return dict(source_intersections=dict(intersections=[dict(a=0, b=5)]))

        def repair(body, pairs, shared, fused):
            self.assertEqual((pairs, shared, fused), (1, False, True))
            return body, dict(volume_change=1e-6)
        with patch.object(self.worker, 'prepare_source', prepare), \
                patch('cad_mesh_tool.self_union.repair_self_intersections', repair):
            item = self.run_body(snapshot(BOX, BOX_FACES), dict(intersection_repair=True, intersection_fused=True))
        self.assertEqual(item['status'], 'FAIL')
        self.assertEqual(item['intersection_repair'], dict(volume_change=1e-6, refused='discovery failed'))

    def test_result_without_gain_is_named(self):
        def item(triangles):
            trial = dict(status='PASS', path='p', variant='full', detected=0, accepted=0, reduced=0, untreated=[],
                         before=100, triangles=triangles, loops=0, result_sha256='x', order=0)
            value = dict(trials=[trial])
            self.worker.select_winner(value)
            return value
        self.assertTrue(item(100)['reason'].startswith('No triangle reduction (100 -> 100)'))
        self.assertEqual((item(100)['status'], item(100)['reduced_triangles']), ('PASS', False))
        self.assertNotIn('No triangle reduction', item(60)['reason'])
        self.assertTrue(item(60)['reduced_triangles'])


if __name__ == '__main__':
    unittest.main()
