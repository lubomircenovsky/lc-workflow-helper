import argparse
import ast
import copy
import unittest
from pathlib import Path

import cad_regression as core


def body(gaps=(.015, .015), **changes):
    manifest = dict(final=dict(t=100), before=dict(t=400), skipped_features=[],
                    operation_results=dict(perimeter_direct_joins=0, perimeter_skipped=0),
                    quality=dict(missing_holes=dict(available=True, value=0)))
    validation = dict(distance=dict(a=dict(max_mm=.1), b=dict(max_mm=.2)), perimeter_errors=[],
                      straight_perimeter_errors=[], intersections=dict(intersections=[]), checks=dict(ok=True))
    item = dict(dict(component_index=0, status='PASS', winner='x', seconds=2.), **changes)
    return core.summarize_body(item, manifest, validation, [dict(ids=[1], clearance_m=g) for g in gaps], 15.)


def report(*bodies):
    return dict(schema=1, settings=dict(auto_reduction=80), objects=dict(
        Part=dict(core.summarize_object(list(bodies)), source_hash='h')))


class RegressionTests(unittest.TestCase):
    def test_identical_runs_are_clean(self):
        self.assertEqual(core.compare(report(body()), report(body())), ([], []))

    def test_worse_metrics_are_flagged_separately(self):
        old, new = report(body()), report(body(gaps=(.015, .012), status='REVIEW'))
        found = {r['metric'] for r in core.compare(old, new)[0]}
        self.assertEqual(found, {'status', 'loops_at_request', 'clearance_short', 'clearance_min_mm'})

    def test_blocked_body_is_not_a_triangle_improvement(self):
        blocked = core.summarize_body(dict(component_index=0, status='FAIL', winner=None, reason='open'))
        found = {r['metric'] for r in core.compare(report(body()), report(blocked))[0]}
        self.assertTrue({'status', 'blocked', 'loops', 'deviation_mm'} <= found)

    def test_categories_keep_open_surfaces_apart(self):
        closed = body(before=400)
        opened = dict(body(status='REVIEW', component_index=1, before=100), surface_kind='OPEN')
        blocked = core.summarize_body(dict(component_index=2, status='FAIL', winner=None))
        inherited = dict(opened, source_defects=dict(source_intersections_kept=3))
        for bodies, name in (((closed, inherited), 'Complete with source defects'),
                             ((inherited, blocked), 'Partial'), ((closed,), 'Complete closed'), ((closed, opened), 'Complete with open surfaces'),
                             ((opened, blocked), 'Partial'), ((blocked,), 'Failed')):
            self.assertEqual(core.summarize_object(bodies)['category'], name)
        self.assertFalse(core.summarize_object([closed, opened])['unchanged'])
        self.assertTrue(core.summarize_object([opened])['unchanged'])
        kept = core.summarize_object([dict(opened, fragment=True)])
        self.assertTrue(kept['unchanged'] and kept['kept_fragments'] == 1 and not kept['kept_solids'])
        self.assertEqual(core.summarize_object([dict(opened, surface_kind='CLOSED', solid_kept=True)])['kept_solids'], 1)
        found = {r['metric'] for r in core.compare(report(closed), report(dict(closed, surface_kind='OPEN')))[0]}
        self.assertEqual(found, {'category'})

    def test_added_outputs_are_not_triangle_growth(self):
        def solid(index, triangles, **changes):
            return dict(body(component_index=index), triangles=triangles, **changes)

        def blocked(index):
            return core.summarize_body(dict(component_index=index, status='FAIL', winner=None))

        def triangles(old, new):
            return [[(r['before'], r['after']) for r in rows if r['metric'] == 'triangles']
                    for rows in core.compare(report(*old), report(*new))]

        partial = [solid(0, 100), blocked(1)]
        self.assertEqual(triangles(partial, [solid(0, 100), solid(1, 80)]), [[], [(100, 180)]])
        self.assertEqual(core.compare(report(*partial), report(solid(0, 100), solid(1, 80)))[0], [])
        # Growth of a common solid stays a regression, also next to loops of an added one.
        self.assertEqual(triangles(partial, [solid(0, 101), solid(1, 80, loops=9)]), [[(100, 101)], [(100, 181)]])
        # More loops on the common solid are still a trade.
        self.assertEqual(triangles(partial, [solid(0, 101, loops=3), solid(1, 80)]), [[], [(100, 181), (100, 101)]])
        # The baseline had no output at all, or no rows.
        self.assertEqual(triangles([blocked(0)], [solid(0, 80)]), [[], [(0, 80)]])
        self.assertEqual(triangles([], [solid(0, 80)]), [[], [(None, 80)]])
        # A lost output or another partition keeps the whole-object comparison.
        self.assertEqual(triangles([solid(0, 100), blocked(1), blocked(2)], [blocked(0), solid(1, 80, loops=1), solid(2, 80, loops=1)]),
                         [[(100, 160)], []])
        self.assertEqual(triangles(partial, [solid(0, 100, source_triangles=9, loops=1), solid(1, 80, loops=1)]),
                         [[(100, 180)], []])
        # Other gates are untouched: a lost output is blocked.
        lost = core.compare(report(solid(0, 100), solid(1, 80)), report(*partial))[0]
        self.assertIn('blocked', {r['metric'] for r in lost})

    def test_missing_object_changed_source_and_settings(self):
        old = report(body())
        self.assertEqual(core.compare(old, dict(old, objects={}))[0][0]['metric'], 'object')
        changed = copy.deepcopy(old)
        changed['objects']['Part']['source_hash'] = 'other'
        self.assertEqual(core.compare(old, changed)[0][0]['metric'], 'source_hash')
        with self.assertRaises(ValueError):
            core.compare(old, dict(old, settings=dict(auto_reduction=70)))

    def test_modules_that_need_blender_at_least_parse(self):
        root = Path(__file__).resolve().parents[1]
        for folder in ('cad_mesh_tool', 'cad_reconstruction', 'tests'):
            for path in (root/folder).glob('*.py'):
                ast.parse(path.read_text(encoding='utf-8-sig'), str(path))

    def test_presets(self):
        def parse(*values):
            parser = argparse.ArgumentParser()
            core.add_preset_options(parser)
            return vars(core.apply_preset(parser.parse_args(values)))

        # The default stays the original 15 mm benchmark.
        self.assertEqual(parse(), dict(preset='editable15', clearance=15., objective='EDITABLE', search='THOROUGH',
                                       revolved=True, source_repair=False, intersection_repair=False,
                                       intersection_fused=False))
        self.assertEqual(parse('--preset', 'auto', '--source-repair'), dict(
            preset='auto', clearance=0., objective='LIGHTWEIGHT', search='THOROUGH',
            revolved=False, source_repair=True, intersection_repair=True, intersection_fused=False))
        self.assertTrue(parse('--preset', 'auto', '--intersection-fused')['intersection_fused'])
        self.assertFalse(parse('--no-revolved')['revolved'])
        self.assertEqual(parse('--clearance', '0')['clearance'], 0.)

    def test_baseline_older_than_intersection_repair(self):
        old = report(body())
        same = dict(old, settings=dict(auto_reduction=80, intersection_repair=False))
        self.assertEqual(core.compare(old, same), ([], []))
        for option in ('intersection_repair', 'intersection_fused'):
            with self.assertRaises(ValueError):
                core.compare(old, dict(old, settings={'auto_reduction': 80, option: True}))

    def test_repaired_solid_counts_the_original_triangles(self):
        self.assertEqual(body(before=380)['source_triangles'], 380)

    def test_lost_metric_is_a_regression(self):
        old, new = report(body()), report(body())
        old['objects']['Part']['hole_displacement_mm'] = 0.
        self.assertEqual(core.compare(old, new)[0][0]['metric'], 'hole_displacement_mm')

    def test_output_is_matched_to_its_report_item(self):
        run = Path('run')
        done = dict(component_index=0, winner='solid_0000/full', selected_variant='full')
        active = dict(component_index=1, winner='solid_0001/holes_only', selected_variant='holes_only')
        # A timed out or interrupted worker leaves the same report: incomplete, with a checkpoint.
        stopped = dict(complete=False, bodies=[done], active_body=active)
        self.assertIs(core.imported_body(stopped, 1, run, run/'solid_0001/holes_only'), active)
        self.assertIs(core.imported_body(stopped, 0, run, run/'solid_0000/full'), done)
        # Without an imported output there is no result, whatever the report offers.
        for component in (0, 1, 2):
            self.assertIsNone(core.imported_body(stopped, component, run)['winner'])
        # A finalized item wins over a checkpoint of the same solid.
        final = dict(active, winner='solid_0001/full')
        both = dict(bodies=[final], active_body=active)
        self.assertIs(core.imported_body(both, 1, run, run/'solid_0001/full'), final)
        for report_, component, directory in (
                (stopped, 2, 'solid_0001/holes_only'),  # Another solid.
                (stopped, 1, 'solid_0001/full'),  # Another variant.
                (both, 1, 'solid_0001/holes_only'),
                (dict(bodies=[]), 0, 'solid_0000/full'),
                (dict(bodies=[], active_body=dict(active, winner=None)), 1, 'solid_0001'),
                (dict(bodies=[dict(done, winner=None)]), 0, 'solid_0000/full')):
            with self.subTest(directory), self.assertRaisesRegex(ValueError, 'matches no result'):
                core.imported_body(report_, component, run, run/directory)

    def test_expected_loops(self):
        objects = report(body())['objects']
        self.assertEqual(core.check_expectations(objects, [core.parse_expectation('Part=2@15')]), [])
        self.assertEqual(len(core.check_expectations(objects, [('Part', 3, 15.), ('Absent', 1, 15.)])), 2)
        self.assertEqual(core.parse_expectation('a=b=34@15'), ('a=b', 34, 15.))
        with self.assertRaises(ValueError):
            core.parse_expectation('Part=34')


if __name__ == '__main__':
    unittest.main()
