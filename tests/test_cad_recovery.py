"""Pure tests for deterministic CAD operation selection and bounded recovery."""

import unittest

from cad_mesh_tool.errors import GeometricConflict
from cad_mesh_tool.operations import DEFAULTS, decision, normalize
from cad_mesh_tool.recovery import decisions, recover
from cad_mesh_tool.reporting import explain, skipped_summary


FEATURES = [
    dict(id=0, category='circular_hole', faces=[0], vertices=[0, 1]),
    dict(id=1, category='circular_hole', faces=[1], vertices=[2, 3]),
    dict(id=2, category='concave_arc', faces=[2], vertices=[4, 5]),
]


class OperationTests(unittest.TestCase):
    def test_supplemental_failure_preserves_established_reconstruction(self):
        features=FEATURES+[dict(id=3,category='concave_arc',faces=[3],
                               vertices=[0,4],measured_axis=True)]
        calls=[]
        def attempt(selected):
            calls.append([(f['id'],f['decision']) for f in selected])
            if any(f['id']==3 and f['decision']=='REBUILD' for f in selected):
                raise GeometricConflict('Conflicting shared analytic endpoint')
            return [f['id'] for f in selected if f['decision']=='REBUILD']
        result,skipped,count=recover(features,DEFAULTS,attempt,lambda _:None,max_attempts=4)
        self.assertEqual(result,[0,1,2])
        self.assertEqual(count,len(calls))
        self.assertEqual(count,2)
        self.assertEqual([r['feature'] for r in skipped],[3])
        self.assertTrue(skipped[0]['detected_not_reconstructed'])
    def test_supplemental_group_is_split_after_partial_established_recovery(self):
        features = [dict(id=0, category='circular_hole', faces=[0], vertices=[0, 1]),
                    dict(id=1, category='circular_hole', faces=[1], vertices=[2, 3])]
        features += [dict(id=i, category='concave_arc', faces=[i], vertices=[7 + i, 8 + i],
                          measured_axis=True) for i in range(3, 7)]
        seen = []

        def attempt(selected):
            choices = {f['id']: f['decision'] for f in selected}
            rebuilt = {i for i, d in choices.items() if d == 'REBUILD'}
            seen.append(choices)
            if rebuilt & {1, 6}:
                raise GeometricConflict('Transition contraction flips a face')
            return rebuilt, None, None, {'after': {'t': 100 - len(rebuilt)}}

        result, skipped, count = recover(features, DEFAULTS, attempt, lambda _result: None,
                                         plan_profiles=lambda _features: {})
        self.assertEqual(result[0], {0, 3, 4, 5})
        self.assertEqual({row['feature'] for row in skipped}, {1, 6})
        self.assertEqual(count, len(seen))
        # The established feature skipped by the retry stays preserved.
        self.assertTrue(all(c.get(1) == 'SKIP' for c in seen[1:] if c.get(3) == 'REBUILD'))
        # Bends outside a batch are passed as preserved SKIP, never omitted.
        for choices in seen:
            if any(i in choices for i in range(3, 7)):
                self.assertTrue(all(i in choices for i in range(3, 7)), choices)

    def test_every_omitted_supplemental_bend_has_its_own_reason(self):
        features = [dict(id=0, category='circular_hole', faces=[0], vertices=[0, 1])]
        features += [dict(id=i, category='concave_arc', faces=[i], vertices=[10 * i, 10 * i + 1],
                          measured_axis=True) for i in range(3, 7)]
        features.append(dict(id=7, category='concave_arc', faces=[7], vertices=[1, 70], measured_axis=True))

        def attempt(selected):
            rebuilt = {f['id'] for f in selected if f['decision'] == 'REBUILD'}
            for bad in (7, 3, 5):
                if bad in rebuilt:
                    raise GeometricConflict(f'conflict {bad}')
            # Bend 6 validates, but saves nothing.
            return rebuilt, None, None, {'after': {'t': 100 - len(rebuilt - {6})}}

        result, skipped, _ = recover(features, DEFAULTS, attempt, lambda _result: None,
                                     plan_profiles=lambda _features: {})
        self.assertEqual(result[0], {0, 4})
        reasons = {row['feature']: row['reason'] for row in skipped}
        self.assertEqual(set(reasons), {3, 5, 6, 7})
        self.assertIn('conflict 3', reasons[3])
        self.assertIn('conflict 5', reasons[5])
        self.assertIn('without a triangle reduction', reasons[6])
        self.assertIn('established feature', reasons[7])

    def test_supplemental_fallback_retains_disabled_and_forced_protection(self):
        features=FEATURES+[dict(id=3,category='outer_cylinder',faces=[3],
                               vertices=[0,4],measured_axis=True),
                           dict(id=4,category='concave_arc',faces=[4],vertices=[5],
                                measured_axis=True,forced_skip_reason='Protected junction'),
                           dict(id=5,category='concave_arc',faces=[5],vertices=[6],
                                measured_axis=True)]
        def attempt(selected):
            choices={f['id']:f['decision'] for f in selected}
            if choices.get(5)=='REBUILD':raise GeometricConflict('Conflicting shared analytic endpoint')
            self.assertEqual(choices[3],'DISABLED')
            self.assertEqual(choices[4],'SKIP')
            return choices
        _,skipped,count=recover(features,dict(DEFAULTS,outer_cylinders=False),
                                 attempt,lambda _:None,max_attempts=4)
        self.assertEqual({r['feature'] for r in skipped},{4,5})
        self.assertEqual(count,2)

    def test_dependent_bends_can_be_accepted_together(self):
        features=[dict(id=0,category='concave_arc',faces=[0],vertices=[0,1]),
                  dict(id=1,category='convex_arc',faces=[1],vertices=[1,2]),
                  dict(id=2,category='circular_hole',faces=[2],vertices=[3,4])]
        def attempt(selected):
            ids={f['id'] for f in selected if f['decision']=='REBUILD'}
            if 2 in ids or bool(0 in ids)!=bool(1 in ids):
                raise GeometricConflict('Protected dependency conflicts')
            return ids
        result,skipped,_=recover(features,DEFAULTS,attempt,lambda _result:None)
        self.assertEqual(result,{0,1})
        self.assertEqual([row['feature'] for row in skipped],[2])

    def test_shading_skip_has_actionable_reason(self):
        reason = 'Shading boundary in planar patch'
        self.assertIn('Face directions', explain(reason))
        self.assertIn('custom normals are already ignored', explain(reason))
        self.assertEqual(
            skipped_summary([{'reason': reason}, {'reason': reason}]),
            '2 feature(s) skipped: face directions conflict in a flat region.',
        )
        mixed = skipped_summary([{'reason': reason}, {'reason': 'UNRESOLVED_PERIMETER'}])
        self.assertIn('1 other feature(s)', mixed)

    def test_defaults_and_invalid_options(self):
        self.assertEqual(normalize(), DEFAULTS)
        with self.assertRaises(ValueError):
            normalize({'unknown': True})
        with self.assertRaises(ValueError):
            normalize({name: False for name in DEFAULTS})

    def test_arc_and_outer_cylinder_switches_are_independent(self):
        options = dict(DEFAULTS, arcs=False, outer_cylinders=True, circular_holes=False)
        self.assertEqual(decision('concave_arc', options), 'DISABLED')
        self.assertEqual(decision('convex_arc', options), 'DISABLED')
        self.assertEqual(decision('outer_cylinder', options), 'REBUILD')
        self.assertEqual(decision('circular_hole', options), 'PERIMETER_ONLY')
        self.assertEqual(decisions(FEATURES, options)[2]['decision'], 'DISABLED')

    def test_preserve_curve_segmentation_keeps_only_perimeter_decision(self):
        options = dict(DEFAULTS)
        self.assertEqual(decision('circular_hole', options), 'REBUILD')
        self.assertEqual(decision('circular_hole', options, True), 'PERIMETER_ONLY')
        self.assertEqual(decision('concave_arc', options, True), 'DISABLED')
        self.assertEqual(decision('outer_cylinder', options, True), 'DISABLED')
        options['perimeter_loops'] = False
        self.assertEqual(decision('circular_hole', options, True), 'DISABLED')

    def test_skip_only_conflicting_feature(self):
        calls = []

        def attempt(features):
            selected = tuple(f['id'] for f in features if f['decision'] == 'REBUILD')
            calls.append(selected)
            if 1 in selected:
                raise GeometricConflict('UNRESOLVED_PERIMETER: synthetic obstacle')
            return selected

        result, skipped, count = recover(FEATURES, DEFAULTS, attempt, lambda _result: None)
        self.assertEqual(result, (0, 2))
        self.assertEqual([row['feature'] for row in skipped], [1])
        self.assertEqual(count, len(calls))
        self.assertEqual(calls[0], (0, 1, 2))

    def test_program_error_is_not_a_geometric_skip(self):
        with self.assertRaisesRegex(RuntimeError, 'bug'):
            recover(FEATURES, DEFAULTS, lambda _features: (_ for _ in ()).throw(RuntimeError('bug')),
                    lambda _result: None)

    def test_recovery_limit_keeps_valid_prefix(self):
        def attempt(features):
            selected = tuple(f['id'] for f in features if f['decision'] == 'REBUILD')
            if 1 in selected:
                raise GeometricConflict('UNRESOLVED_PERIMETER: synthetic obstacle')
            return selected

        result, skipped, count = recover(FEATURES, DEFAULTS, attempt, lambda _result: None,
                                         max_attempts=3)
        self.assertEqual(result, (0,))
        self.assertEqual([row['feature'] for row in skipped], [1, 2])
        self.assertEqual(count, 3)

    def distance_recovery(self, bad=(), limit=64, count=10, failed=('sampled_distance',), **changes):
        """Screens pass; the full check fails at x = 2 and x = 6 while a ``bad`` feature is active."""
        features = [dict(id=i, category='concave_arc', faces=[i], vertices=[2 * i, 2 * i + 1])
                    for i in range(count)]
        vertices = [(i // 2 + 10., i % 2, 0.) for i in range(2 * count)]
        calls = []

        def attempt(selected, full=True):
            ids = {f['id'] for f in selected if f['decision'] == 'REBUILD'}
            if full:
                calls.append(ids)
            if full and ids & set(bad):
                error = GeometricConflict('Checkpoint validation failed: far')
                error.candidate_validation = dict(dict(
                    checks={name: name not in failed
                            for name in ('closed_oriented', 'euler_unchanged', 'sampled_distance')},
                    distance_reference_center_m=[10., 0., 0.],
                    distance={key: dict(within_limits=False, worst_budget_sample_centered_m=[x, 0., 0.])
                              for key, x in (('source_to_result', 2.), ('result_to_source', 6.))}), **changes)
                raise error
            return ids

        result, skipped, tries = recover(features, DEFAULTS, attempt, lambda _result: None, max_attempts=limit,
                                         screen_attempt=lambda selected: attempt(selected, False), vertices=vertices)
        self.assertLessEqual(tries, limit)
        return result, {row['feature']: row['reason'] for row in skipped}, calls

    def test_distance_failure_drops_the_nearest_features_of_each_direction(self):
        result, reasons, calls = self.distance_recovery(bad=[2, 6])
        self.assertEqual(result, {0, 4, 8, 9})
        self.assertEqual(set(reasons), {1, 2, 3, 5, 6, 7})
        self.assertTrue(all('proximity, not a proven cause' in r and r.startswith('Checkpoint validation failed')
                            for r in reasons.values()))
        self.assertEqual(len(calls), 3)  # The first full pass, the failed final one and the repeat.
        # Equal distances (1 and 3 beside 2) resolve by id.
        close = dict(source_to_result=dict(within_limits=False, worst_budget_sample_centered_m=[4.5, 0., 0.]),
                     result_to_source=dict(within_limits=True, worst_budget_sample_centered_m=[9., 0., 0.]))
        self.assertEqual(set(self.distance_recovery(bad=[4], distance=close)[1]), {3, 4, 5})

    def test_distance_fallback_without_a_usable_location(self):
        for options in (dict(distance_reference_center_m=None), dict(distance={}),
                        dict(failed=('sampled_distance', 'euler_unchanged')), dict(failed=('euler_unchanged',))):
            with self.subTest(options):
                result, reasons, _ = self.distance_recovery(bad=[9], **options)
                self.assertEqual((result, set(reasons)), (set(range(9)), {9}))
                self.assertNotIn('proximity', reasons[9])
        # Removing every accepted feature at once is never an improvement.
        self.assertEqual(self.distance_recovery(bad=[2], count=3)[0], {0, 1})

    def test_batched_screening_reaches_every_feature_within_budget(self):
        features = [dict(id=i, category='concave_arc', faces=[i], vertices=[2 * i, 2 * i + 1])
                    for i in range(120)]
        bad = {0, 51}
        calls = []

        def attempt(selected_features):
            selected = {f['id'] for f in selected_features if f['decision'] == 'REBUILD'}
            calls.append(len(selected))
            if selected & bad:
                raise GeometricConflict('synthetic conflict')
            return tuple(sorted(selected))

        result, skipped, count = recover(features, DEFAULTS, attempt, lambda _result: None)
        self.assertEqual(set(result), set(range(120)) - bad)
        self.assertEqual(sorted(row['feature'] for row in skipped), [0, 51])
        self.assertEqual({row['reason'] for row in skipped}, {'synthetic conflict'})
        self.assertLessEqual(count, 64)
        self.assertEqual(count, len(calls))


if __name__ == '__main__':
    unittest.main()
