import unittest

from cad_mesh_tool.geometry import topology, vertex_fans
from cad_mesh_tool.seams import exact_seams, partial_seams, rejoined_edges, stitch_snapshot
from cad_mesh_tool.solids import component_batches, extract_component, mark_open, solid_partitions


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

    def assert_clean(self, faces):
        counts = topology(faces)
        self.assertEqual([counts[k] for k in ('nonmanifold', 'winding', 'duplicates')], [0, 0, 0])
        self.assertTrue(all(len(set(f)) == len(f) for f in faces))

    def test_partial_keeps_the_real_opening(self):
        seams = partial_seams(self.points, self.faces[:-1])
        self.assertEqual((seams['pairs'], seams['open_edges'], seams['unjoined_matches']), (3, 3, 0))
        self.assert_clean(seams['faces'])
        self.assertEqual(len(rejoined_edges(self.faces[:-1], seams)), 6)
        faces = self.faces[:-1]
        snapshot = dict(vertices=self.points, faces=faces, triangles=faces, triangle_polygons=[0, 1, 2],
                        materials=[0, 1, 2], normals=list(range(9)), sharp_edges=[], source_hash='original')
        result = stitch_snapshot(snapshot, seams)
        self.assertEqual(result['exact_seams'], dict(pairs=3, merged_vertices=5, open_edges=3, unjoined_matches=0))
        partitions = solid_partitions(result['faces'], result['vertices'])
        self.assertEqual([p['faces'] for p in partitions], [[0, 1, 2]])
        body = extract_component(result, [0, 1, 2])
        self.assertEqual((body['source_face_ids'], body['materials']), ([0, 1, 2], [0, 1, 2]))
        self.assertEqual(sorted(sum(body['source_vertex_groups'], [])), list(range(9)))

    def test_partial_leaves_ambiguous_and_reversed_faces_alone(self):
        seams = partial_seams(self.points, [self.faces[0][::-1], *self.faces[1:]])
        self.assertEqual((seams['pairs'], seams['open_edges']), (3, 6))
        doubled = self.faces + [[v + 12 for v in face] for face in self.faces]
        self.assertIsNone(partial_seams(self.points * 2, doubled))
        self.assertIsNone(partial_seams(self.points, self.faces[:1]))
        self.assertIsNone(partial_seams([(0, 0, 0), (1, 0, 0), (0, 1, 0)] * 2, [[0, 1, 2], [3, 5, 4]]))

    def test_partial_never_uses_proximity(self):
        self.points[0] = (1e-14, 0, 0)
        seams = partial_seams(self.points, self.faces)
        self.assertEqual(seams['pairs'], 4)
        self.assertEqual(seams['kept'][0], 0)
        self.assertEqual(seams['remap'].count(seams['remap'][0]), 1)

    def test_partial_ignores_zero_length_edges(self):
        faces = self.faces + [[12, 13, 14]]
        seams = partial_seams(self.points + [self.v[0], self.v[0], self.v[1]], faces)
        self.assert_clean(seams['faces'])
        self.assertEqual(topology(seams['faces'][:4])['boundary'], 0)
        self.assertEqual(topology(seams['faces'][4:])['boundary'], 3)

    def test_partial_shells_touching_along_an_edge(self):
        turned = [(x, -y, -z) for x, y, z in self.points]
        faces = self.faces + [[v + 12 for v in f] for f in self.faces]
        seams = partial_seams(self.points + turned, faces)
        self.assertEqual((seams['open_edges'], seams['unjoined_matches']), (0, 1))
        self.assertEqual(len(solid_partitions(seams['faces'], [(self.points + turned)[i] for i in seams['kept']])), 2)
        # Shared corners would fuse both shells into one four-face edge: undone.
        glued = [[{18: 6, 22: 10}.get(v, v) for v in f] for f in faces]
        seams = partial_seams(self.points + turned, glued)
        self.assertEqual(seams['pairs'], 2)
        self.assert_clean(seams['faces'])
        before, after = vertex_fans(glued), vertex_fans(seams['faces'])
        self.assertLessEqual(max(after.values()), max(before.values()))

    def test_partial_leaves_closed_solids_unchanged(self):
        self.assertIsNone(partial_seams(self.v, self.f))
        # A closed solid next to an exploded open one keeps its own vertices.
        faces = self.f + [[v + 4 for v in f] for f in self.faces[:-1]]
        points = self.v + [(x + 9, y, z) for x, y, z in self.points]
        seams = partial_seams(points, faces)
        self.assertEqual(seams['faces'][:4], self.f)

    def test_vertex_fans(self):
        self.assertEqual(set(vertex_fans(self.f).values()), {1})
        pinched = self.f + [[{0: 0}.get(v, v + 3) for v in f] for f in self.f]
        self.assertEqual(vertex_fans(pinched)[0], 2)

    def test_open_parts_share_workers(self):
        parts = [dict(faces=list(range(100))), dict(faces=[0], open=True), dict(faces=[1, 2]),
                 dict(faces=list(range(200)), open=True)]
        self.assertEqual(component_batches(parts), [[0], [1, 3], [2]])
        many = [dict(faces=[i], open=True) for i in range(42)]
        self.assertEqual(component_batches(many), [list(range(32)), list(range(32, 42))])
        partitions = [dict(faces=[0, 1, 2, 3]), dict(faces=[4])]
        mark_open(partitions, self.f + [[4, 5, 6]])
        self.assertEqual([p.get('open', False) for p in partitions], [False, True])

    def test_closed_shells_and_point_contacts(self):
        self.assertIsNone(exact_seams(self.v * 2, self.f + [[v + 4 for v in f] for f in self.f]))
        points = self.points + [tuple(-x for x in p) for p in self.points]
        faces = self.faces + [[v + 12 for v in f] for f in self.faces]
        self.assertEqual(len(exact_seams(points, faces)['kept']), 8)
