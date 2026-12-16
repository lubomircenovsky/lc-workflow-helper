import unittest

from cad_mesh_tool.seams import exact_seams, stitch_snapshot
from cad_mesh_tool.solids import extract_component


class SeamTests(unittest.TestCase):
    def setUp(self):
        self.v = [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)]
        self.f = [[0, 2, 1], [0, 1, 3], [1, 2, 3], [2, 0, 3]]
        self.points = [self.v[i] for face in self.f for i in face]
        self.faces = [[i, i + 1, i + 2] for i in range(0, 12, 3)]

    def test_exact_repair_retains_provenance(self):
        seams = exact_seams(self.points, self.faces)
        snapshot = dict(vertices=self.points, faces=self.faces, triangles=self.faces,
                        materials=[0, 1, 2, 3], normals=list(range(12)), user_protected_faces=[2],
                        sharp_edges=[[0, 2], [3, 4]], source_hash='original')
        result = stitch_snapshot(snapshot, seams)
        self.assertEqual(len(result['vertices']), 4)
        self.assertEqual(result['sharp_edges'], [[0, 2]])
        self.assertEqual(result['faces'], result['triangles'])
        self.assertEqual(result['exact_seams'], dict(pairs=6, merged_vertices=8))
        solid = extract_component(result, list(range(4)))
        for key in ('normals', 'materials', 'user_protected_faces', 'source_hash'):
            self.assertEqual(solid[key], snapshot[key])
        self.assertEqual(sorted(sum(solid['source_vertex_groups'], [])), list(range(12)))
        self.assertEqual(len(snapshot['vertices']), 12)

    def test_incomplete_ambiguous_or_reversed(self):
        self.assertIsNone(exact_seams(self.points, self.faces[:-1]))
        self.assertIsNone(exact_seams(self.points, [self.faces[0][::-1], *self.faces[1:]]))
        doubled = self.faces + [[v + 12 for v in face] for face in self.faces]
        self.assertIsNone(exact_seams(self.points * 2, doubled))
        self.points[0] = (1e-14, 0, 0)
        self.assertIsNone(exact_seams(self.points, self.faces))

    def test_closed_shells_and_point_contacts(self):
        self.assertIsNone(exact_seams(self.v * 2, self.f + [[v + 4 for v in f] for f in self.f]))
        points = self.points + [tuple(-x for x in p) for p in self.points]
        faces = self.faces + [[v + 12 for v in f] for f in self.faces]
        self.assertEqual(len(exact_seams(points, faces)['kept']), 8)
