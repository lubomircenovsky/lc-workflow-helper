"""Opt-in source repair collapses only seam slivers and refuses fragments."""
import math
import sys
import types
import unittest

import numpy as np

from cad_mesh_tool.open_repair import _collapse_short_edges, _loops, describe, repair_open_solid

# Closed tetrahedron, outward winding.
TETRA_V = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]], dtype=float)
TETRA_F = [[0, 2, 1], [0, 1, 3], [1, 2, 3], [0, 3, 2]]


class OpenRepairTests(unittest.TestCase):
    def test_loops_follow_open_boundary(self):
        # Tetrahedron without its base face: one 3-vertex hole.
        loops = _loops(TETRA_F[1:])
        self.assertEqual(len(loops), 1)
        self.assertEqual(sorted(loops[0]), [0, 1, 2])

    def test_closed_solid_has_no_loops(self):
        self.assertEqual(_loops(TETRA_F), [])

    def test_unwelded_seam_vertex_is_collapsed(self):
        # Vertex 4 duplicates vertex 3 within 0.1 mm; one face uses the copy.
        v = np.vstack([TETRA_V, [[0, 0, 1.00005]]])
        faces = [[0, 2, 1], [0, 1, 3], [1, 2, 4], [0, 3, 2], [1, 4, 3]]
        # [1, 4, 3] is a sliver that only exists because of the copy.
        remap, kept, collapsed, dropped, move = _collapse_short_edges(v, faces, 2e-4)
        self.assertEqual(remap[4], 3)
        self.assertEqual(len(collapsed), 1)
        self.assertIn(4, dropped)
        self.assertAlmostEqual(move, 5e-5)
        self.assertEqual(sorted(sorted(f) for _, f in kept), sorted(sorted(f) for f in TETRA_F))

    def test_long_edges_are_never_welded(self):
        faces = TETRA_F[1:]
        _, kept, collapsed, _, _ = _collapse_short_edges(TETRA_V, faces, 2e-4)
        self.assertEqual(collapsed, [])
        self.assertEqual(len(kept), 3)

    def test_chain_of_short_edges_never_moves_past_weld_limit(self):
        # Open fan whose rim has three seam copies 0.19 mm apart in a row.
        v = np.array([[0, 0, 0], [0.00019, 0, 0], [0.00038, 0, 0], [0, 1, 0]], dtype=float)
        faces = [[0, 1, 3], [1, 2, 3]]
        remap, _, collapsed, _, move = _collapse_short_edges(v, faces, 2e-4)
        self.assertLessEqual(move, 2e-4)
        self.assertEqual(remap[2], 2)
        self.assertEqual(len(collapsed), 1)

    def test_fragment_is_refused(self):
        snapshot = dict(vertices=TETRA_V.tolist(), faces=[TETRA_F[0]], materials=[0])
        with self.assertRaisesRegex(ValueError, 'not a solid'):
            repair_open_solid(snapshot)

    def test_interior_cap_triangle_takes_its_own_patch_material(self):
        # Two hexagonal prisms with open coplanar bottoms; one CDT covers both
        # holes and gives each hexagon a centre triangle without a rim edge.
        vertices, faces, materials = [], [], []
        for cx, material in ((0.0, 1), (0.1, 2)):
            base = len(vertices)
            for z in (0.0, 0.01):
                vertices += [[cx + 0.02 * math.cos(k * math.pi / 3), 0.02 * math.sin(k * math.pi / 3), z]
                             for k in range(6)]
            for k in range(6):
                b0, b1, t0, t1 = base + k, base + (k + 1) % 6, base + 6 + k, base + 6 + (k + 1) % 6
                faces += [[b0, b1, t1], [b0, t1, t0]]
            faces += [[base + 6, base + 6 + k, base + 7 + k] for k in range(1, 5)]
            materials += [material] * 16

        def cdt(points, edges, _faces, _mode, _eps, _ids):
            tris = [[o + a, o + b, o + c] for o in range(0, len(points), 6)
                    for a, b, c in ((0, 1, 2), (2, 3, 4), (4, 5, 0), (0, 2, 4))]
            return points, edges, tris, [[i] for i in range(len(points))], [], []

        fake = types.ModuleType('mathutils')
        fake.Vector = tuple
        fake.geometry = types.SimpleNamespace(delaunay_2d_cdt=cdt)
        saved = {k: sys.modules.get(k) for k in ('mathutils', 'mathutils.geometry')}
        sys.modules.update({'mathutils': fake, 'mathutils.geometry': fake.geometry})
        try:
            repaired, report = repair_open_solid(dict(vertices=vertices, faces=faces, materials=materials))
        finally:
            for key, module in saved.items():
                if module is None:
                    sys.modules.pop(key, None)
                else:
                    sys.modules[key] = module
        self.assertEqual(report['capped_holes'], 2)
        v = np.asarray(repaired['vertices'])
        for face, material in zip(repaired['faces'][len(faces):], repaired['materials'][len(faces):]):
            self.assertEqual(material, 1 if v[face, 0].mean() < 0.05 else 2)

    def test_describe_reports_changes(self):
        text = describe(dict(collapsed_edges=2, max_vertex_move_m=1e-4, capped_holes=1))
        self.assertIn('2 short edge(s) collapsed (max 0.10 mm)', text)
        self.assertIn('1 planar hole(s) capped', text)


if __name__ == '__main__':
    unittest.main()
