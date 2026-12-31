"""Deterministic Auto profiles and final-result ordering; no Blender dependency."""
import math

from .operations import DEFAULTS


def angular_step(reduction):
    """The slider controls the maximum chord angle, independent of scene scale."""
    if not 0 <= reduction <= 100:
        raise ValueError('Curve reduction must be in the range 0 to 100')
    # 80 keeps the 30 degree default; above it the step grows to 45 degrees,
    # so 100 gives 8 sides per circle and 2 per quarter turn.
    if reduction <= 80:
        return math.radians(37.5 * reduction / 100)
    return math.radians(30 + 15 * (reduction - 80) / 20)


# Chord error relative to the body diagonal. Above PROMINENT the outline of the
# whole part looks faceted; below MINOR one more or less segment is invisible.
# Above STEPPED a reduced arc visibly sinks under a curved row that stays dense.
PROMINENT = 5e-3
STEPPED = 1e-3
MINOR = 1e-4
STEP_SHIFT = 1.5
MAX_STEP = math.radians(45)
SPAN_TOLERANCE = 1e-3


def error_step(error, radius, diagonal):
    """Largest chord angle whose error stays within ``error`` of the body diagonal."""
    return 2 * math.acos(max(-1., 1 - error * diagonal / radius))


def visible_step(step, radius, diagonal):
    """Refine prominent outer curves to PROMINENT and coarsen negligible arcs."""
    finest = min(step, error_step(PROMINENT, radius, diagonal))
    # Both limits are constant or grow with the step, so the slider stays monotone.
    return max(finest, min(step * STEP_SHIFT, MAX_STEP, error_step(MINOR, radius, diagonal)))


def match_equal_curves(features):
    """Equal radius and span get one count: the finest target of the group."""
    groups = []
    for feature in sorted(features, key=lambda f: (f['radius'], f['span'])):
        group = next((g for g in groups if abs(feature['span'] - g[0]['span']) <= SPAN_TOLERANCE
                      and abs(feature['radius'] - g[0]['radius']) <= max(1e-7, 1e-3 * g[0]['radius'])), None)
        if group is None:
            groups.append([feature])
        else:
            group.append(feature)
    for group in groups:
        target = max(f['segments'] for f in group)
        for feature in group:
            feature['segments'] = min(feature['segments_before'], target)


def apply_curve_reduction(features, reduction, diagonal=None):
    """Set local targets first. Derive a validation envelope from actual chord errors.

    With the body ``diagonal`` prominent outer curves stay within PROMINENT and
    visually negligible arcs get up to 1.5x coarser steps. Holes keep the
    preset: their openings are governed by the dimension safeguards. An open arc
    with a ``dense_rim`` keeps its segments when the step would exceed STEPPED.
    Full circles do not: fasteners would lose most of their reduction.
    """
    step = angular_step(reduction)
    # Numerical floor for Blender's single precision coordinates.
    envelope = 1e-6
    curves = [f for f in features if f['category'] != 'rectangular_hole']
    for feature in curves:
        before = feature['segments_before']
        local = step
        if step and diagonal and feature['category'] != 'circular_hole':
            local = visible_step(step, feature['radius'], diagonal)
        # A noisy quarter turn must not gain a segment at a preset boundary.
        # Curves matched below may differ by the full matching tolerance.
        noise = SPAN_TOLERANCE if diagonal else 1e-4
        count = max(2, math.ceil((feature['span'] - noise) / local)) if step else before
        if local < step:
            # The error limit has no tolerance for that noise.
            count = max(count, math.ceil(feature['span'] / local - 1e-9))
        feature['segments'] = min(before, count)
        if (step and diagonal and feature.get('dense_rim') and feature['span'] < math.tau - SPAN_TOLERANCE
                and feature['span'] / feature['segments'] > error_step(STEPPED, feature['radius'], diagonal)):
            feature['segments'] = before
    if step and diagonal:
        match_equal_curves(curves)
    for feature in curves:
        before, target, span = feature['segments_before'], feature['segments'], feature['span']
        sagitta = 2 * feature['radius'] * math.sin(span / (4 * target)) ** 2
        budget = feature['residual'] + sagitta + 1e-6 if target < before else 1e-6
        feature['auto_deviation_m'] = budget
        if feature['category'] == 'circular_hole':
            feature['hole_deviation_m'] = budget
        else:
            envelope = max(envelope, budget)
    return envelope


def solid_order(partitions, retry=None):
    """Finish smaller independent bodies first without changing their identity."""
    if retry is not None:
        return [retry]
    return sorted(range(len(partitions)),
                  key=lambda index: (len(partitions[index]['faces']), index))


def variants(features):
    curved = bool(features)
    holes = any(f['category'] in {'circular_hole', 'rectangular_hole', 'concave_arc'} for f in features)
    # Establish a fully validated planar baseline before expensive curve
    # recovery, so a worker deadline can retain useful completed geometry.
    result = ([('keep_segments', dict(DEFAULTS, perimeter_loops=False), True)]
              if curved else [])
    result.append(('full', dict(DEFAULTS, perimeter_loops=False), False))
    if holes:
        result.append(('full_loops', dict(DEFAULTS), False))
    return result


def fast_complete(trial, objective):
    preferred = 'full_loops' if objective == 'EDITABLE' else 'full'
    return (trial['variant'] == preferred and trial['status'] == 'PASS'
            and not trial.get('unplanned', trial['untreated']) and trial['triangles'] < trial['before']
            and (objective != 'EDITABLE' or trial['loops'] > 0))


LOOPS_OMITTED = ('Variant full_loops not run: no clearance was requested and full already has '
                 'fewer triangles than the source.')


def loops_deferred(objective, clearance_mm):
    """Without a requested clearance, Lightweight tries loops only after ``full``."""
    return objective == 'LIGHTWEIGHT' and not clearance_mm


def loops_redundant(trial, source_triangles):
    """``source_triangles`` counts the solid before any repair; 0 or None is not comparable."""
    return (trial['variant'] == 'full' and trial['status'] in {'PASS', 'REVIEW'}
            and bool(source_triangles) and trial['triangles'] < source_triangles)


def fallback_variant(features, trials):
    holes = any(f['category'] == 'circular_hole' for f in features)
    bends = any(f['category'] != 'circular_hole' for f in features)
    failed_full = any(t['variant'] in {'full', 'full_loops'} and
                      (t['status'] == 'FAIL' or t.get('skipped', 0)) for t in trials)
    if holes and bends and failed_full:
        return ('holes_only', dict(DEFAULTS, perimeter_loops=False, arcs=False,
                                  outer_cylinders=False), False)
    return None


OBJECTIVES = ('LIGHTWEIGHT', 'EDITABLE')


def objective_name(value=None):
    value = value or 'LIGHTWEIGHT'
    if value not in OBJECTIVES:
        raise ValueError(f'Unknown Auto objective: {value}')
    return value


def rank(trial, objective='LIGHTWEIGHT'):
    """Lower is better. Every ranked trial already passed full validation.

    LIGHTWEIGHT: fewest final triangles, then more reduced/reconstructed regions.
    EDITABLE: any support loops before none, fewest retained regions, then more
    support loops around holes, then the LIGHTWEIGHT order.
    """
    lightweight = (trial['triangles'], -trial['reduced'], -trial['accepted'], trial['order'])
    if objective_name(objective) == 'EDITABLE':
        loops = trial.get('loops', 0)
        return (not loops, len(trial.get('untreated', ())), -loops) + lightweight
    return lightweight


def winner(trials, objective='LIGHTWEIGHT'):
    passed = [t for t in trials if t['status'] != 'FAIL']
    return min(passed, key=lambda trial: rank(trial, objective)) if passed else None


def completed_bodies(report, timed_out=False, interrupted_reason=None,
                     include_unfinished=True):
    """Keep validated checkpoints after deadlines, cancellation or worker failure."""
    bodies = list(report['bodies'])
    reason = 'Time limit reached' if timed_out else interrupted_reason
    if not reason:return bodies
    known = {body['component_index'] for body in bodies}
    active = report.get('active_body')
    if active and active.get('winner') and active['component_index'] not in known:
        active = dict(active, status='REVIEW', search_complete=False,
                      reason=reason+'; best fully validated completed variant retained. '+active['reason'])
        bodies.append(active)
        known.add(active['component_index'])
    if not include_unfinished:return bodies
    indices = report.get('selected_components', range(len(report['partitions'])))
    for index in indices:
        if index not in known:
            bodies.append(dict(component_index=index, status='FAIL', winner=None,
                               reason=reason+' before this solid completed.'))
    return bodies
