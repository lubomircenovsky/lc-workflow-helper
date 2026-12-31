"""Bounded deterministic retries of independently selectable CAD features."""

import numpy as np

from .errors import GeometricConflict
from .operations import decision


def is_geometric_conflict(error):
    """True for candidate conflicts that a smaller feature selection may avoid."""
    return isinstance(error, GeometricConflict)


def decisions(features, operations, accepted=None, reasons=None,
              preserve_curve_segmentation=False):
    accepted = set(accepted) if accepted is not None else None
    reasons = reasons or {}
    result = []
    for feature in features:
        item = dict(feature)
        choice = decision(item['category'], operations, preserve_curve_segmentation)
        if choice != 'DISABLED' and item.get('forced_skip_reason'):
            choice = 'SKIP'
        if accepted is not None and choice != 'DISABLED' and item['id'] not in accepted:
            choice = 'SKIP'
        item['decision'] = choice
        if choice == 'SKIP':
            item['skip_reason'] = item.get('forced_skip_reason') or reasons.get(
                item['id'], 'Deferred during safe-recovery search')
        result.append(item)
    return result


# Full validations spent on adding supplemental bends to a checkpoint.
MAX_EXTENSION_TRIES = 24


def _extend_validated(result, established, supplemental, operations, attempt, dispose,
                      plan_profiles, budget, preserve):
    """Keep the established checkpoint while trying whole independent groups.

    Every accepted combination has passed full validation. Split failed batches
    in a deterministic order, never splitting a shared profile across attempts.
    """
    from .shared_profiles import components

    # A previously validated trim wins over a speculative bend. Never move
    # one of its vertices as a side effect of a second recovery transaction.
    blocked = {v for f in established for v in f['vertices']}
    groups = components(supplemental)
    eligible = [f for f in supplemental if not blocked.intersection(f['vertices'])]
    plans = plan_profiles(eligible)
    coordinated, ordinary = [], []
    for group in groups:
        # A single locked endpoint must not block a distant independent seam.
        # shared_plans only contracts edges with both owners present and no
        # external incidence. Keep both owners in the same validation batch.
        compatible = [dict(f, shared_profile=plans[f['id']], segments=plans[f['id']]['segments'])
                      for f in group if f['id'] in plans]
        if compatible:
            coordinated.extend(components(compatible))
        elif not any(blocked.intersection(f['vertices']) for f in group):
            ordinary.append(group)
    # A single combined validation normally suffices. If it fails, retry
    # the coordinated strips first, keeping the prior accepted geometry.
    batches = [coordinated + ordinary] if coordinated or ordinary else []
    if not coordinated and len(ordinary) > 1:
        # The full set was already refused once.
        mid = len(ordinary) // 2
        batches = [ordinary[:mid], ordinary[mid:]]
    elif not coordinated and len(ordinary) == 1 and len(ordinary[0]) > 1:
        mid = len(ordinary[0]) // 2
        batches = [[ordinary[0][:mid]], [ordinary[0][mid:]]]
    accepted = []
    # Why each bend was left out; a later, smaller batch overwrites its entry.
    attempted = {f['id'] for group in coordinated + ordinary for f in group}
    reasons = {f['id']: 'shares vertices with an established feature'
               for f in supplemental if f['id'] not in attempted}
    tries = 0
    while batches and tries < min(MAX_EXTENSION_TRIES, budget):
        batch = batches.pop(0)
        addition = [f for group in batch for f in group]
        # Supplemental bends outside this batch stay preserved (SKIP), so a
        # neighbour in the same rim group keeps its shared vertices exactly.
        chosen = {f['id'] for f in accepted + addition}
        deferred = [dict(f, forced_skip_reason='Deferred during supplemental bend recovery')
                    for f in supplemental if f['id'] not in chosen]
        selected = decisions(established + accepted + addition + deferred, operations,
                             preserve_curve_segmentation=preserve)
        tries += 1
        try:
            proposed = attempt(selected)
        except GeometricConflict as error:
            reasons.update((f['id'], str(error)) for f in addition)
            if tries == 1 and ordinary and coordinated:
                batches.extend((coordinated, ordinary))
            elif len(batch) > 1:
                mid = len(batch) // 2
                batches.extend((batch[:mid], batch[mid:]))
            elif len(batch[0]) > 1 and not any(f.get('shared_profile') for f in batch[0]):
                # One connected group of ordinary bends: the half left out is
                # passed as SKIP, so its shared rim vertices are preserved.
                mid = len(batch[0]) // 2
                batches.extend(([batch[0][:mid]], [batch[0][mid:]]))
            continue
        if proposed[3]['after']['t'] >= result[3]['after']['t']:
            dispose(proposed)
            reasons.update((f['id'], 'valid, but without a triangle reduction') for f in addition)
            continue
        dispose(result)
        result = proposed
        accepted.extend(addition)
    for batch in batches:
        reasons.update((f['id'], 'recovery attempt limit reached before a separate trial')
                       for group in batch for f in group)
    return result, {f['id'] for f in accepted}, tries, reasons


NEAREST_OWNERS = 3


def near_distance_failure(error, features, accepted, vertices):
    """Accepted features nearest to the worst sample of each failed surface distance.

    Only for a validation that failed nothing but the sampled distance. Being
    near does not prove that a feature caused the deviation; it is only a better
    guess than the last one in the list. Empty when the location is unknown.
    """
    validation = getattr(error, 'candidate_validation', None)
    if vertices is None or not validation:
        return set()
    if [name for name, passed in validation['checks'].items() if not passed] != ['sampled_distance']:
        return set()
    center, result = validation.get('distance_reference_center_m'), set()
    for direction in validation.get('distance', {}).values():
        sample = direction.get('worst_budget_sample_centered_m')
        if direction.get('within_limits', True) or center is None or sample is None:
            continue
        point = np.add(center, sample)
        ranked = sorted(
            (float(np.linalg.norm(np.array([vertices[i] for i in f['vertices']]) - point, axis=1).min()), f['id'])
            for f in features if f['id'] in accepted and f['vertices'])
        result.update(feature_id for _, feature_id in ranked[:NEAREST_OWNERS])
    return result


def recover(features, operations, attempt, dispose, max_attempts=64, screen_attempt=None,
            preserve_curve_segmentation=False, plan_profiles=None, vertices=None):
    """Return a validated candidate and exact skip reasons, or propagate failure.

    The callback must validate and release failed temporary data. A full pass is
    attempted first; only known geometric conflicts permit a bounded search.
    Screening may use fewer deterministic surface samples, but final validation
    always calls the full attempt callback again. ``vertices`` are the source
    coordinates that the feature vertex ids refer to.
    """
    if max_attempts < 2:
        raise ValueError('Recovery attempt limit must allow a final validation')
    fixed = [f for f in features if f.get('forced_skip_reason')
             and decision(f['category'], operations, preserve_curve_segmentation) != 'DISABLED']
    active = [f['id'] for f in features if decision(f['category'], operations, preserve_curve_segmentation) != 'DISABLED'
              and not f.get('forced_skip_reason')]
    tries = 0
    try:
        tries += 1
        result = attempt(decisions(features, operations,
                                   preserve_curve_segmentation=preserve_curve_segmentation))
        return result, [dict(feature=f['id'],reason=f['forced_skip_reason'],group='CAD_Skipped')
                        for f in fixed], tries
    except Exception as error:
        if not is_geometric_conflict(error) or not active:
            raise
        first_error = error
    supplemental=[f for f in features if f.get('measured_axis') and f['id'] in active]
    supplemental_ids={f['id'] for f in supplemental}
    established=[f for f in features if f['id'] not in supplemental_ids]
    if supplemental and not established and plan_profiles and max_attempts - tries >= 3:
        # A pure sweep can have no legacy cylinders at all. Try its shared
        # rows before the ordinary bounded recovery, keeping its budget.
        plans = plan_profiles(supplemental)
        if plans:
            selected = decisions(features, operations, preserve_curve_segmentation=preserve_curve_segmentation)
            for f in selected:
                if f['id'] in plans:
                    plan = plans[f['id']]
                    f.update(shared_profile=plan, segments=plan['segments'])
            tries += 1
            try:
                return attempt(selected), [], tries
            except GeometricConflict:
                pass
    if supplemental and established and max_attempts-tries>=2:
        # New proposals must not turn a previously reconstructable body into
        # an all-protected dependency group. The first attempt above fully
        # validates the extended set. On failure retry the established set,
        # spending the SAME bounded recovery budget and reporting every omitted
        # proposal. User-disabled operations and non-manifold protection remain
        # enforced by the ordinary callback.
        # The supplemental bends stay preserved (SKIP) while the established
        # set is retried, so their rim vertices shared with it stay exact.
        held = [dict(f, forced_skip_reason='Supplemental bend set failed') for f in supplemental]
        result,skipped,used=recover(established+held,operations,attempt,dispose,
            max_attempts=max_attempts-tries,screen_attempt=screen_attempt,
            preserve_curve_segmentation=preserve_curve_segmentation, vertices=vertices)
        skipped = [row for row in skipped if row['feature'] not in supplemental_ids]
        recovered, own_reasons = set(), {}
        if plan_profiles and tries + used < max_attempts:
            # Established features the retry skipped stay preserved (SKIP)
            # while the validated checkpoint is extended with whole groups.
            reasons = {row['feature']: row['reason'] for row in skipped}
            kept = [dict(f, forced_skip_reason=reasons[f['id']]) if f['id'] in reasons else f
                    for f in established]
            result, recovered, extra, own_reasons = _extend_validated(
                result, kept, supplemental, operations, attempt, dispose, plan_profiles,
                max_attempts - tries - used, preserve_curve_segmentation)
            tries += extra
        skipped.extend(dict(feature=f['id'],group='CAD_Skipped',
            reason=(f"Supplemental bend not added: {own_reasons[f['id']]}" if f['id'] in own_reasons else
                    f'Supplemental bend set failed: {first_error}; established features retried'),
            detected_not_reconstructed=True)
            for f in supplemental if f['id'] not in recovered)
        return result,skipped,tries+used
    accepted = set()
    reasons = {}
    screen_attempt = screen_attempt or attempt
    final_reserve = min(4, max(1, max_attempts // 8))
    # Shared bends may only be valid together: screen their connected groups
    # before the old single-feature search. Failed groups still fall back to
    # individual trials; every accepted combination receives full validation.
    by_id={f['id']:f for f in features}
    pending=set(active)
    groups=[]
    while pending:
        seed=min(pending);pending.remove(seed)
        group={seed};stack=[seed]
        while stack:
            current=by_id[stack.pop()]
            family=current['category']=='circular_hole'
            own=set(current['vertices'])
            neighbors={fid for fid in pending
                       if (by_id[fid]['category']=='circular_hole')==family
                       and own.intersection(by_id[fid]['vertices'])}
            pending-=neighbors;group|=neighbors;stack.extend(sorted(neighbors))
        if len(group)>1:groups.append(group)
    # Spend at most a quarter of the search on joint transactions.
    for group in groups[:max_attempts//4]:
        if tries>=max_attempts-final_reserve:break
        try:
            tries+=1
            result=screen_attempt(decisions(features,operations,accepted|group,reasons,
                                           preserve_curve_segmentation))
        except Exception as error:
            if not is_geometric_conflict(error):raise
        else:
            accepted|=group
            dispose(result)
    # Single trials in feature order. When the remaining budget cannot cover
    # one trial per feature, screen ordered batches and halve failed ones, so a
    # few bad features do not leave the rest untried.
    queue = [[feature_id] for feature_id in active if feature_id not in accepted]
    budget = max_attempts - final_reserve - tries
    if len(queue) > budget >= 8:
        # About half the budget screens whole chunks, the rest halves failures.
        size = -(-2 * len(queue) // budget)
        flat = [chunk[0] for chunk in queue]
        queue = [flat[i:i + size] for i in range(0, len(flat), size)]
    while queue:
        chunk = queue.pop(0)
        if tries >= max_attempts - final_reserve:
            for feature_id in chunk:
                reasons[feature_id] = f'Recovery attempt limit ({max_attempts}) reached'
            continue
        remaining = len(chunk) + sum(len(c) for c in queue)
        if len(chunk) > 1 and remaining <= max_attempts - final_reserve - tries:
            # Enough budget again: identical to the classic one-by-one search.
            queue[:0] = [[feature_id] for feature_id in chunk]
            continue
        trial = accepted | set(chunk)
        try:
            tries += 1
            result = screen_attempt(decisions(features, operations, trial, reasons,
                                              preserve_curve_segmentation))
        except Exception as error:
            if not is_geometric_conflict(error):
                raise
            if len(chunk) == 1:
                reasons[chunk[0]] = str(error)
            else:
                mid = len(chunk) // 2
                queue[:0] = [chunk[:mid], chunk[mid:]]
        else:
            accepted = trial
            dispose(result)
    for feature_id in active:
        if feature_id not in accepted and feature_id not in reasons:
            reasons[feature_id] = f'Recovery attempt limit ({max_attempts}) reached'
    if not accepted and tries >= max_attempts:
        raise ValueError(f'No safe feature could be reconstructed: {first_error}')
    while True:
        tries += 1
        try:
            result = attempt(decisions(features, operations, accepted, reasons,
                                       preserve_curve_segmentation))
        except Exception as error:
            if not is_geometric_conflict(error) or not accepted or tries >= max_attempts:
                raise
            near = near_distance_failure(error, features, accepted, vertices)
            # Dropping everything at once would give up what a smaller step can keep.
            if near and near != accepted:
                accepted = accepted - near
                reasons.update((feature_id, f'{error}; left out as one of the features nearest to the largest '
                                'deviation (proximity, not a proven cause)') for feature_id in near)
                continue
            removed = next(feature_id for feature_id in reversed(active) if feature_id in accepted)
            accepted.remove(removed)
            reasons[removed] = str(error)
        else:
            break
    skipped = [dict(feature=f['id'],reason=f['forced_skip_reason'],group='CAD_Skipped')
               for f in fixed]
    skipped.extend(dict(feature=feature_id, reason=reasons[feature_id], group='CAD_Skipped')
                   for feature_id in active if feature_id not in accepted)
    return result, skipped, tries
