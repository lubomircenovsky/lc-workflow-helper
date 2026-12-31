"""Which Auto variants run, inline and in parallel. Blender and the variant worker are fakes."""
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Loaded for real first, so that only the fakes below disappear from sys.modules again.
from cad_mesh_tool import artifacts, auto_policy, geometry, operations, processes, solids  # noqa: F401


def fake_module(name, **values):
    module = types.ModuleType(name)
    module.__dict__.update(values)
    return module


def load_auto_worker():
    fakes = {'bpy': MagicMock(),
             'cad_mesh_tool.api': fake_module('cad_mesh_tool.api', code_hash=lambda: 'code'),
             'cad_mesh_tool.worker': fake_module('cad_mesh_tool.worker', main=None, prepare_source=None,
                                                 source_intersections_report=None,
                                                 source_digest=lambda text: 'digest')}
    path = list(sys.path)
    with patch.dict(sys.modules, fakes):
        sys.modules.pop('cad_mesh_tool.auto_worker', None)
        module = importlib.import_module('cad_mesh_tool.auto_worker')
    sys.path[:] = path
    return module


auto_worker = load_auto_worker()
HOLE, BEND = dict(id=1, category='circular_hole'), dict(id=2, category='convex_arc')
SOURCE_TRIANGLES = 12
ALL = ['keep_segments', 'full', 'full_loops']


def cube():
    v = [[x, y, z] for x in (0., 1.) for y in (0., 1.) for z in (0., 1.)]
    quads = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    faces = [list(t) for a, b, c, d in quads for t in ((a, b, c), (a, c, d))]
    return dict(vertices=v, faces=faces, triangles=[list(f) for f in faces], materials=[0] * 12,
                normals=[[0., 0., 1.]] * 36, sharp_edges=[], triangle_polygons=list(range(12)))


def write_result(directory, outcome, features, before):
    """``outcome``: None fails, otherwise (triangles, skipped feature ids)."""
    if outcome is None:
        return
    triangles, skipped = outcome
    manifest = dict(geometry_status='PASS', skipped_features=[dict(feature=i) for i in skipped],
                    partial=bool(skipped), final=dict(t=triangles), before=dict(t=before), result_sha256='x',
                    operation_results=dict(curves_reduced=1, perimeter_loops_created=0))
    for name, value in (('validation_final', dict(checks=dict(ok=True))), ('plan', dict(features=features)),
                        ('manifest', manifest)):
        (directory/f'{name}.json').write_text(json.dumps(value))


class SchedulingTests(unittest.TestCase):
    def run_body(self, outcomes, parallel=False, features=(HOLE, BEND), slots=3, polls=None, before=SOURCE_TRIANGLES,
                 source=None, checkpoint=None, **settings):
        """Return the Auto item; self.events keeps the starts, ends and kills in order."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.root, self.slots = root, root/'slots'
        self.events, self.processes, features = [], [], list(features)
        outcomes = dict(dict(keep_segments=(11, ()), full=(8, ()), full_loops=(9, ()), holes_only=(10, ())), **outcomes)
        test = self

        class Child:
            def __init__(self, command, **_):
                self.directory, self.pid, self.returncode = Path(command[-1]), 1, None
                self.label = self.directory.name
                self.left = (polls or {}).get(self.label, 1)
                test.processes.append(self)
                test.events.append(('start', self.label))

            def poll(self):
                if self.returncode is None:
                    self.left -= 1
                    if self.left < 0:
                        write_result(self.directory, outcomes[self.label], features, before)
                        self.returncode = 0
                        test.events.append(('end', self.label))
                return self.returncode

            def kill(self):
                self.returncode = -9
                test.events.append(('kill', self.label))

            def wait(self, timeout=None):
                return self.returncode

        def inline(directory, state, prepared):
            self.events.append(('start', directory.name))
            if outcomes[directory.name] is None:
                raise ValueError('Injected failure')
            write_result(directory, outcomes[directory.name], features, before)
            self.events.append(('end', directory.name))

        def prepare(body, profile):
            return dict(source_intersections=dict(intersections=[]), discovery=dict(features=features))

        ticks = iter(range(500))

        def sleep(_):
            if next(ticks, None) is None:
                raise AssertionError('Scheduler hangs')

        profile = dict(settings)
        if parallel:
            self.slots.mkdir()
            (self.slots/'capacity.txt').write_text(str(slots))
            profile.update(variant_slot_dir=str(self.slots), parallel_variant_triangles=0)
        with patch.object(auto_worker, 'run_variant', inline), \
                patch.object(auto_worker, 'prepare_source', prepare), \
                patch.object(auto_worker.subprocess, 'Popen', Child), \
                patch.object(auto_worker.time, 'sleep', sleep), patch('builtins.print'):
            return auto_worker.process_body(root, source or cube(), profile, 0,
                                            dict(faces=list(range(len((source or cube())['faces']))),
                                                 reversed_faces=[]), checkpoint)

    def started(self):
        return [label for kind, label in self.events if kind == 'start']

    def tried(self, item):
        return [t['variant'] for t in item['trials']]

    def assert_clean(self):
        self.assertFalse([p.label for p in self.processes if p.returncode is None])
        self.assertEqual(list(self.slots.glob('slot_*')), [])

    def both(self, outcomes, **options):
        """Run both schedulers; trials, winner, omissions and reason must agree."""
        items = []
        for parallel in (False, True):
            item = self.run_body(outcomes, parallel, **options)
            item.pop('seconds')
            for trial in item['trials']:
                trial.pop('error', None)
            items.append(item)
        self.assert_clean()
        self.assertEqual(items[0], items[1])
        return items[0]

    def test_policy_matrix(self):
        self.assertTrue(auto_policy.loops_deferred('LIGHTWEIGHT', 0.))
        self.assertTrue(auto_policy.loops_deferred('LIGHTWEIGHT', None))
        self.assertFalse(auto_policy.loops_deferred('LIGHTWEIGHT', 1.5))
        self.assertFalse(auto_policy.loops_deferred('EDITABLE', 0.))
        full = dict(variant='full', status='PASS', triangles=99)
        self.assertTrue(auto_policy.loops_redundant(full, 100))
        self.assertTrue(auto_policy.loops_redundant(dict(full, status='REVIEW'), 100))
        for trial, source in ((full, 99), (full, 98), (full, None), (full, 0), (dict(full, status='FAIL'), 100),
                              (dict(full, variant='keep_segments'), 100)):
            self.assertFalse(auto_policy.loops_redundant(trial, source))
        self.assertFalse(auto_policy.loops_redundant(dict(variant='full', status='FAIL'), 100))

    def test_reduced_full_omits_loops_and_says_so(self):
        item = self.both({})
        self.assertEqual(self.tried(item), ['keep_segments', 'full'])
        self.assertEqual((item['selected_variant'], item['status']), ('full', 'PASS'))
        self.assertEqual(item['omitted_variants'], ['full_loops'])
        self.assertEqual(item['reason'].count(auto_policy.LOOPS_OMITTED), 1)
        self.assertNotIn('Fast search', item['reason'])

    def test_partial_full_omits_loops_but_keeps_the_fallback(self):
        item = self.both(dict(full=(8, [2]), holes_only=(7, ())))
        self.assertEqual(self.tried(item), ['keep_segments', 'full', 'holes_only'])
        self.assertEqual([t['order'] for t in item['trials']], [0, 1, 3])
        self.assertEqual((item['selected_variant'], item['omitted_variants']), ('holes_only', ['full_loops']))

    def test_unreduced_or_failed_full_keeps_loops(self):
        for triangles in (SOURCE_TRIANGLES, SOURCE_TRIANGLES + 1):
            item = self.both(dict(full=(triangles, ())))
            self.assertEqual(self.tried(item), ALL)
            self.assertNotIn('omitted_variants', item)
        item = self.both(dict(full=None))
        self.assertEqual(self.tried(item), ALL + ['holes_only'])
        self.assertEqual(item['selected_variant'], 'full_loops')
        item = self.both(dict.fromkeys(ALL + ['holes_only']))
        self.assertEqual((item['status'], item['winner']), ('FAIL', None))
        self.assertEqual(self.tried(item), ALL + ['holes_only'])

    def test_comparison_uses_the_solid_before_repair(self):
        # The variant reports a repaired copy of 20 triangles; 15 is no gain over the user's 12.
        self.assertEqual(self.tried(self.both(dict(full=(15, ())), before=20)), ALL)

        for triangles, expected in ((11, ALL), (10, ALL[:2])):
            item = self.capped(dict(full=(triangles, ())))
            self.assertEqual(self.tried(item), expected)
            self.assertEqual(item['status'], 'REVIEW')

    def capped(self, outcomes, **settings):
        """An open solid of 11 triangles whose repaired copy has 24."""
        opened = cube()
        for key in ('faces', 'triangles', 'triangle_polygons', 'materials'):
            opened[key] = opened[key][:-1]
        opened['normals'] = opened['normals'][:-3]
        repaired = dict(cube(), triangles=cube()['faces'] * 2)
        report = dict(collapsed_edges=0, max_vertex_move_m=0., capped_holes=1)
        with patch('cad_mesh_tool.open_repair.repair_open_solid', lambda body: (dict(repaired), report)):
            return self.both(outcomes, before=24, source=opened, source_repair=True, **settings)

    def test_capped_solid_reports_the_triangles_of_the_open_source(self):
        for search in ('THOROUGH', 'FAST'):
            with self.subTest(search):
                # Lighter than the capped copy (24), heavier than the source (11): no reduction.
                item = self.capped(dict.fromkeys(ALL, (13, ())), auto_search=search)
                self.assertEqual({t['before'] for t in item['trials']}, {11})
                self.assertEqual((item['before'], item['triangles'], item['status']), (11, 13, 'REVIEW'))
                self.assertFalse(item['reduced_triangles'])
                self.assertIn('No triangle reduction (11 -> 13)', item['reason'])
                self.assertEqual(self.tried(item), ALL)
                # The variant's own manifest still describes the repaired copy.
                manifest = json.loads((self.root/item['winner']/'manifest.json').read_text())
                self.assertEqual(manifest['before']['t'], 24)

                item = self.capped({}, auto_search=search)
                self.assertEqual((item['before'], item['triangles'], item['status']), (11, 8, 'REVIEW'))
                self.assertTrue(item['reduced_triangles'])
                self.assertNotIn('No triangle reduction', item['reason'])
                # A repaired solid is REVIEW, so FAST never stops on it; only the loops rule applies.
                self.assertNotIn('Fast search', item['reason'])
                self.assertIn(auto_policy.LOOPS_OMITTED, item['reason'])

    def test_unrepaired_solid_keeps_the_manifest_count(self):
        # Also when a requested repair had nothing to do.
        for settings in ({}, dict(source_repair=True)):
            self.assertEqual(self.both({}, before=20, **settings)['before'], 20)

    def test_editable_and_positive_clearance_are_unchanged(self):
        for settings in (dict(auto_objective='EDITABLE'), dict(auto_objective='EDITABLE', perimeter_clearance_mm=2.),
                         dict(perimeter_clearance_mm=2.)):
            item = self.both({}, **settings)
            self.assertEqual(self.tried(item), ALL)
            self.assertNotIn('omitted_variants', item)
            # Still started eagerly, in order, before any variant ended.
            self.run_body({}, True, **settings)
            self.assertEqual(self.events[:3], [('start', label) for label in ALL])

    def test_parallel_loops_wait_for_full(self):
        self.run_body(dict(full=(SOURCE_TRIANGLES, ())), True, polls=dict(keep_segments=20))
        self.assertLess(self.events.index(('end', 'full')), self.events.index(('start', 'full_loops')))
        # The other variants still run side by side.
        self.assertLess(self.events.index(('start', 'full')), self.events.index(('end', 'keep_segments')))
        for slots in (0, 1, 2):
            item = self.run_body(dict(full=None), True, slots=slots, polls=dict(keep_segments=5, holes_only=9))
            self.assertEqual(self.tried(item), ALL + ['holes_only'])
            self.assert_clean()

    def test_unneeded_speculative_fallback_is_stopped_at_once(self):
        for search in ('THOROUGH', 'FAST'):
            with self.subTest(search):
                item = self.run_body({}, True, polls=dict(keep_segments=30, holes_only=400), auto_search=search)
                self.assertEqual(self.tried(item), ['keep_segments', 'full'])
                self.assertLess(self.events.index(('kill', 'holes_only')),
                                self.events.index(('end', 'keep_segments')))
                self.assertEqual(self.started().count('holes_only'), 1)
                self.assertFalse((self.root/'solid_0000/holes_only').exists())
                self.assert_clean()

    def test_needed_speculative_fallback_is_adopted(self):
        self.run_body(dict(full=(8, [2])), True, polls=dict(full=3, holes_only=30))
        self.assertEqual(self.started().count('holes_only'), 1)
        self.assertLess(self.events.index(('start', 'holes_only')), self.events.index(('end', 'full')))
        self.assertNotIn(('kill', 'holes_only'), self.events)

    def test_fast_search_keeps_its_rule(self):
        item = self.both({}, auto_search='FAST')
        self.assertEqual(self.tried(item), ['keep_segments', 'full'])
        self.assertIn('Fast search omitted full_loops.', item['reason'])
        self.assertNotIn('omission_reason', item)
        # A partial result is not a FAST stop, but the adaptive rule still applies.
        item = self.both(dict(full=(8, [2])), auto_search='FAST')
        self.assertEqual(self.tried(item), ['keep_segments', 'full', 'holes_only'])
        self.assertIn(auto_policy.LOOPS_OMITTED, item['reason'])

    def test_interruption_keeps_the_checkpoint_and_stops_children(self):
        saved = []

        def checkpoint(item):
            saved.append(json.loads(json.dumps(item)))
            if item['trials'][-1]['variant'] == 'full':
                raise KeyboardInterrupt

        for full, reason in (((8, ()), True), ((SOURCE_TRIANGLES, ()), False)):
            with self.assertRaises(KeyboardInterrupt):
                self.run_body(dict(full=full), True, polls=dict(keep_segments=50, holes_only=50), checkpoint=checkpoint)
            self.assert_clean()
            self.assertIn(('kill', 'keep_segments'), self.events)
            self.assertNotIn('full_loops', self.started())
            self.assertEqual(saved[-1]['selected_variant'], 'full')
            self.assertEqual(auto_policy.LOOPS_OMITTED in saved[-1]['reason'], reason)


if __name__ == '__main__':
    unittest.main()
