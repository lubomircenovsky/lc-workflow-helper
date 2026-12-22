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


def apply_curve_reduction(features, reduction):
    """Set local targets first. Derive a validation envelope from actual chord errors."""
    step = angular_step(reduction)
    # Numerical floor for Blender's single precision coordinates.
    envelope = 1e-6
    for feature in features:
        if feature['category'] == 'rectangular_hole':
            continue
        before = feature['segments_before']
        span = feature['span']
        # A noisy quarter turn must not gain a segment at a preset boundary.
        count = max(2, math.ceil((span - 1e-4) / step)) if step else before
        target = min(before, count)
        feature['segments'] = target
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
    EDITABLE: fewest retained regions, then more support loops around holes,
    then the LIGHTWEIGHT order. Triangle count no longer outranks loops.
    """
    lightweight = (trial['triangles'], -trial['reduced'], -trial['accepted'], trial['order'])
    if objective_name(objective) == 'EDITABLE':
        return (len(trial.get('untreated', ())), -trial.get('loops', 0)) + lightweight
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
