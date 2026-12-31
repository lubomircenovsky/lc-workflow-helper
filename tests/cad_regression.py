"""Pure comparison core of the CAD regression benchmark (no Blender dependency).

A baseline holds metrics only, never geometry. Object names come from the
command line, so keep baselines of customer files outside this repository.
"""
import argparse
from pathlib import Path

STATUS_RANK = {'PASS': 2, 'REVIEW': 1}
SCHEMA = 1
# Allowed drift before a worse number counts as a regression.
LENGTH_TOLERANCE_MM = 1e-3
PERCENT_TOLERANCE = .01
TIME_FACTOR = 1.5
TIME_FLOOR_SECONDS = 10.


# Benchmark presets: 'editable15' is the original benchmark, 'auto' the panel's defaults.
PRESETS = {
    'editable15': dict(clearance=15., objective='EDITABLE', search='THOROUGH', revolved=True,
                       source_repair=False, intersection_repair=False, intersection_fused=False),
    'auto': dict(clearance=0., objective='LIGHTWEIGHT', search='THOROUGH', revolved=False,
                 source_repair=False, intersection_repair=True, intersection_fused=False),
}


def add_preset_options(parser):
    """Every preset value can be overridden by its own option."""
    parser.add_argument('--preset', choices=tuple(PRESETS), default='editable15')
    parser.add_argument('--clearance', type=float, help='mm')
    parser.add_argument('--objective', choices=('EDITABLE', 'LIGHTWEIGHT'))
    parser.add_argument('--search', choices=('THOROUGH', 'FAST'))
    for name in ('revolved', 'source-repair', 'intersection-repair', 'intersection-fused'):
        parser.add_argument(f'--{name}', action=argparse.BooleanOptionalAction)


def apply_preset(options):
    for name, value in PRESETS[options.preset].items():
        if getattr(options, name) is None:
            setattr(options, name, value)
    return options


def quality_value(quality, name):
    metric = (quality or {}).get(name) or {}
    return metric.get('value') if metric.get('available') else None


def summarize_body(body, manifest=None, validation=None, perimeters=(), requested_mm=0.):
    """Metrics of one solid from its Auto report item and winner artifacts."""
    result = dict(component=body['component_index'], status=body['status'], reason=body.get('reason', ''),
                  variant=body.get('selected_variant'), seconds=body.get('seconds', 0.),
                  reused_from=body.get('reused_from'), surface_kind=body.get('surface_kind', 'CLOSED'),
                  source_defects=body.get('source_defects_kept') or {}, fragment=bool(body.get('fragment_kept')),
                  solid_kept=bool(body.get('solid_kept')))
    if not body.get('winner') or manifest is None or validation is None:
        # A body without a result is reported as blocked, never as zero triangles.
        return dict(result, blocked=True)
    loops = [p for p in perimeters if p.get('ids')]
    gaps = [p['clearance_m'] * 1000 for p in loops if p.get('clearance_m') is not None]
    short = [g for g in gaps if requested_mm and g < requested_mm - LENGTH_TOLERANCE_MM]
    operations = manifest['operation_results']
    quality = manifest.get('quality')
    result.update(
        blocked=False,
        # An Auto body counts the user's mesh; a manifest may start from a repaired copy.
        triangles=manifest['final']['t'], source_triangles=body.get('before', manifest['before']['t']),
        deviation_mm=max(d['max_mm'] for d in validation['distance'].values()),
        loops=len(loops), loops_at_request=len(gaps) - len(short), clearance_short=len(short),
        clearance_requested_mm=requested_mm, clearance_min_mm=min(gaps) if gaps else None,
        clearances_mm=sorted(round(g, 6) for g in gaps),
        missing_loops=operations['perimeter_direct_joins'] + operations['perimeter_skipped'],
        invalid_cutouts=len(validation['perimeter_errors']) + len(validation['straight_perimeter_errors']),
        missing_cutouts=quality_value(quality, 'missing_holes'),
        new_intersections=len(validation['intersections']['intersections']),
        failed_checks=sorted(k for k, passed in validation['checks'].items() if not passed),
        skipped_features=[dict(feature=s['feature'], reason=s['reason']) for s in manifest['skipped_features']],
        area_change_percent=quality_value(quality, 'area_change_percent'),
        volume_change_percent=quality_value(quality, 'volume_change_percent'),
        hole_displacement_mm=quality_value(quality, 'hole_displacement_mm'),
        silhouette_approx_mm=quality_value(quality, 'silhouette_deviation_mm'),
        wall_loss_mm=quality_value(quality, 'wall_thinning_mm'),
    )
    return result


def imported_body(report, component, run, output_dir=None):
    """Auto report item behind one result row; ``output_dir`` is the winner directory of an imported output.

    A stopped worker leaves its best validated variant in ``active_body``, and
    AutoBatch imports that. It counts only for an output that really came from
    it. An output that no report item explains raises ValueError.
    """
    body = next((b for b in report['bodies'] if b['component_index'] == component), None)
    if output_dir is None:
        return dict(body or {}, winner=None)
    item = body or report.get('active_body') or {}
    if (item.get('component_index') == component and item.get('winner')
            and (Path(run)/item['winner']).resolve() == Path(output_dir).resolve()):
        return item
    raise ValueError(f'The imported output of solid {component + 1} matches no result in the Auto report')


# Best first; losing a place is a regression.
CATEGORIES = ('Complete closed', 'Complete with open surfaces', 'Complete with source defects', 'Partial', 'Failed')


def category(bodies):
    """Completeness of one source. Reports older than open surfaces hold closed solids only."""
    done = [b for b in bodies if not b['blocked']]
    if not done:
        return 'Failed'
    if len(done) < len(bodies):
        return 'Partial'
    if any(b.get('source_defects') for b in done):
        return 'Complete with source defects'
    return CATEGORIES[any(b.get('surface_kind') == 'OPEN' for b in done)]


def summarize_object(bodies):
    """Aggregate solids of one source; the worst status and deviation win."""
    if not bodies:
        return dict(status='MISSING', bodies=[], blocked=0, category='Failed', unchanged=False)
    done = [b for b in bodies if not b['blocked']]
    result = dict(
        status=min((b['status'] for b in bodies), key=lambda s: STATUS_RANK.get(s, 0)),
        bodies=bodies, blocked=len(bodies) - len(done), kept_fragments=sum(b.get('fragment', False) for b in done),
        kept_solids=sum(b.get('solid_kept', False) for b in done),
        seconds=sum(b['seconds'] for b in bodies),
        skipped_features=sum(len(b['skipped_features']) for b in done),
        clearance_min_mm=min((b['clearance_min_mm'] for b in done if b['clearance_min_mm'] is not None),
                             default=None))
    for key in ('triangles', 'source_triangles', 'loops', 'loops_at_request', 'clearance_short',
                'missing_loops', 'invalid_cutouts', 'new_intersections'):
        result[key] = sum(b[key] for b in done)
    # Independent of completeness: every output is as heavy as its source.
    result.update(category=category(bodies),
                  unchanged=bool(done) and all(b['triangles'] >= b['source_triangles'] for b in done))
    missing = [b['missing_cutouts'] for b in done if b['missing_cutouts'] is not None]
    result['missing_cutouts'] = sum(missing) if missing else None
    for key in ('deviation_mm', 'area_change_percent', 'volume_change_percent',
                'hole_displacement_mm', 'silhouette_approx_mm', 'wall_loss_mm'):
        result[key] = max((abs(b[key]) for b in done if b[key] is not None), default=None)
    return result


# metric -> (direction that is worse, allowed drift)
RULES = {
    'triangles': (1, 0), 'deviation_mm': (1, LENGTH_TOLERANCE_MM),
    'loops': (-1, 0), 'loops_at_request': (-1, 0), 'clearance_short': (1, 0),
    'clearance_min_mm': (-1, LENGTH_TOLERANCE_MM), 'missing_loops': (1, 0),
    'invalid_cutouts': (1, 0), 'missing_cutouts': (1, 0), 'new_intersections': (1, 0),
    'blocked': (1, 0), 'skipped_features': (1, 0),
    'area_change_percent': (1, PERCENT_TOLERANCE), 'volume_change_percent': (1, PERCENT_TOLERANCE),
    'hole_displacement_mm': (1, LENGTH_TOLERANCE_MM), 'silhouette_approx_mm': (1, LENGTH_TOLERANCE_MM),
    'wall_loss_mm': (1, LENGTH_TOLERANCE_MM),
}


def common_outputs(old, new):
    """Triangles and loops of the solids both runs produced, if the new run only added outputs.

    None keeps the whole-object comparison: nothing was added, an output was
    lost, or the solids of the two runs do not match.
    """
    before, after = ({b['component']: b for b in item.get('bodies', ()) if not b['blocked']} for item in (old, new))
    if not before.keys() < after.keys() or any(
            before[k]['source_triangles'] != after[k]['source_triangles'] for k in before):
        return None
    return [{key: sum(bodies[k][key] for k in before) for key in ('triangles', 'loops')}
            for bodies in (before, after)]


def compare(baseline, current):
    """Return (regressions, notices). Every worse metric is listed separately."""
    if baseline.get('schema') != SCHEMA or current.get('schema') != SCHEMA:
        raise ValueError('Unsupported benchmark schema')
    # Reports older than a self-intersection option ran without it.
    old_settings, new_settings = ({'intersection_repair': False, 'intersection_fused': False, **r['settings']}
                                  for r in (baseline, current))
    if old_settings != new_settings:
        raise ValueError('Baseline used different settings; comparison would be meaningless')
    regressions, notices = [], []
    for name, old in baseline['objects'].items():
        new = current['objects'].get(name)
        if new is None:
            regressions.append(dict(object=name, metric='object', before='present', after='missing'))
            continue
        if old.get('source_hash') != new.get('source_hash'):
            regressions.append(dict(object=name, metric='source_hash', before=old.get('source_hash'),
                                    after=new.get('source_hash')))
            continue
        before, after = (STATUS_RANK.get(x['status'], 0) for x in (old, new))
        if before != after:
            (regressions if after < before else notices).append(
                dict(object=name, metric='status', before=old['status'], after=new['status']))
        before, after = (CATEGORIES.index(category(x.get('bodies', ()))) for x in (old, new))
        if before != after:
            (regressions if after > before else notices).append(
                dict(object=name, metric='category', before=CATEGORIES[before], after=CATEGORIES[after]))
        common = common_outputs(old, new)
        if common:
            notices.append(dict(object=name, metric='triangles', before=old.get('triangles'), after=new['triangles'],
                                reason='more solids have an output; only solids with an output in both runs '
                                       'are compared'))
        for metric, (worse, allowed) in RULES.items():
            counted = common if common and metric == 'triangles' else (old, new)
            before, after = (item.get(metric) for item in counted)
            if before is None and after is None:
                continue
            row = dict(object=name, metric=metric, before=before, after=after)
            if after is None:
                regressions.append(dict(row, reason='metric no longer available'))
            elif before is None:
                notices.append(dict(row, reason='metric newly available'))
            elif worse * (after - before) > allowed:
                # More loops cost triangles; that trade is reported, not failed.
                traded = metric == 'triangles' and counted[1].get('loops', 0) > counted[0].get('loops', 0)
                (notices if traded else regressions).append(row)
            elif worse * (after - before) < -allowed:
                notices.append(dict(row, reason='improved'))
        if new.get('seconds', 0) > max(TIME_FLOOR_SECONDS, TIME_FACTOR * old.get('seconds', 0)):
            notices.append(dict(object=name, metric='seconds', before=old.get('seconds'), after=new['seconds'],
                                reason='slower'))
    for name in sorted(current['objects'].keys() - baseline['objects'].keys()):
        notices.append(dict(object=name, metric='object', before='missing', after='present'))
    return regressions, notices


def parse_expectation(text):
    """NAME=COUNT@CLEARANCE_MM, for example Plate=34@15."""
    try:
        name, value = text.rsplit('=', 1)
        count, clearance = value.split('@')
        return name, int(count), float(clearance)
    except ValueError:
        raise ValueError(f'Expected NAME=COUNT@CLEARANCE_MM, got {text!r}') from None


def check_expectations(objects, expectations):
    failures = []
    for name, count, clearance in expectations:
        gaps = [g for body in objects.get(name, {}).get('bodies', []) for g in body.get('clearances_mm', [])]
        actual = sum(abs(g - clearance) <= LENGTH_TOLERANCE_MM for g in gaps)
        if actual != count:
            failures.append(dict(object=name, metric=f'loops at {clearance:g} mm', before=count, after=actual))
    return failures


def invariants(objects):
    """Findings that are wrong in any run, with or without a baseline."""
    return [dict(object=name, metric=metric, before=0, after=item[metric])
            for name, item in objects.items()
            for metric in ('new_intersections', 'invalid_cutouts', 'missing_cutouts') if item.get(metric)]
