"""Diagnostics of a validated result against its source; pure numpy, metres in.

These numbers inform the user. They never accept, reject or change a result:
the validation gates in validate.py and dimensions.py stay the only authority.
dimensions.py samples walls with thinning(), and open_surface.py the outline with
outline_deviation(), for gates of their own.
A metric that cannot be measured says so instead of reporting zero.
"""
import json
import math

import numpy as np

from .geometry import circle_fit, topology

# Differences below this are single precision noise, not something to look at.
NOTICE_MM = .01
MAX_ISSUES = 200
OUTLINE_DIRECTIONS = 256
WALL_SAMPLES = 3000
WALL_ISSUES = 10


def measured(value, unit, method, **extra):
    return dict(available=True, value=float(value), unit=unit, method=method, **extra)


def unavailable(reason):
    return dict(available=False, value=None, reason=reason)


def area(vertices, triangles):
    p = vertices[triangles]
    return float(np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1).sum() / 2)


def volume(vertices, triangles):
    p = vertices[triangles] - vertices.mean(0)
    return float(np.einsum('ij,ij->i', p[:, 0], np.cross(p[:, 1], p[:, 2])).sum() / 6)


def closed(faces):
    counts = topology(faces)
    return not any(counts[k] for k in ('boundary', 'nonmanifold', 'winding', 'duplicates'))


def outline_deviation(source, result, count=OUTLINE_DIRECTIONS):
    """Largest change of the outermost point over evenly spread view directions."""
    k = np.arange(count) + .5
    z = 1 - 2 * k / count
    angle = math.pi * (1 + math.sqrt(5)) * k
    radius = np.sqrt(1 - z * z)
    directions = np.vstack((np.eye(3), -np.eye(3),
                            np.column_stack((radius * np.cos(angle), radius * np.sin(angle), z))))
    worst, position = 0., source[0]
    for start in range(0, len(directions), 16):
        d = directions[start:start + 16].T
        projected = source @ d
        change = abs(projected.max(0) - (result @ d).max(0))
        j = int(change.argmax())
        if change[j] > worst:
            worst, position = float(change[j]), source[projected[:, j].argmax()]
    return worst, position


def hole_center(points, feature):
    """Fitted center of rim points, on the hole axis plane; None without a fit."""
    frame = np.asarray(feature['frame'], dtype=float)
    local = (points - np.asarray(feature['origin'], dtype=float)) @ frame.T
    if len(np.unique(np.round(local[:, :2], 9), axis=0)) < 3:
        return None
    try:
        center, _, _ = circle_fit(local[:, :2])
    except ValueError:
        return None
    return center


def result_hole_points(feature, result, mapped):
    """Hole wall vertices in the result, by vertex map or else by position."""
    ids = sorted({mapped[i] for i in feature['vertices'] if 0 <= mapped[i] < len(result)})
    if len(ids) >= 3:
        return result[ids]
    frame = np.asarray(feature['frame'], dtype=float)
    local = (result - np.asarray(feature['origin'], dtype=float)) @ frame.T
    radial = np.linalg.norm(local[:, :2] - np.asarray(feature['center'], dtype=float), axis=1)
    allowed = max(feature.get('hole_deviation_m', 0.), .02 * feature['radius'])
    near = ((abs(radial - feature['radius']) <= allowed)
            & (local[:, 2] >= feature['lo'] - allowed) & (local[:, 2] <= feature['hi'] + allowed))
    return result[near]


def holes(features, source, result, mapped):
    """Return displacement records and ids of holes with no wall left."""
    records, missing = [], []
    for feature in features:
        if feature['category'] == 'rectangular_hole':
            pairs = [(i, mapped[i]) for i in feature['vertices'] if 0 <= mapped[i] < len(result)]
            if len(pairs) < 4:
                # Without a radius there is no positional check; do not guess.
                continue
            a, b = np.array(pairs).T
            moved = float(np.linalg.norm(result[b] - source[a], axis=1).max())
            records.append(dict(feature=feature['id'], moved_m=moved, position=source[a].mean(0)))
            continue
        if feature['category'] != 'circular_hole':
            continue
        points = result_hole_points(feature, result, mapped)
        before = hole_center(source[feature['vertices']], feature)
        position = source[feature['vertices']].mean(0)
        if len(points) < 3:
            missing.append(dict(feature=feature['id'], position=position))
            continue
        after = hole_center(points, feature)
        if before is not None and after is not None:
            records.append(dict(feature=feature['id'], moved_m=float(np.linalg.norm(after - before)),
                                position=position))
    return records, missing


def shortfalls(perimeters, result, origin):
    """Support loops that are missing or closer than requested, with their place."""
    rows = []
    for number, p in enumerate(perimeters):
        missing = p.get('layout') == 'direct_join'
        if not missing and p.get('requested_clearance_m') is None:
            continue
        local = p.get('local')
        rows.append(dict(
            perimeter=number, feature=p.get('feature_id'), missing=missing,
            requested_mm=None if missing else p['requested_clearance_m'] * 1000,
            minimum_mm=None if missing else p['clearance_m'] * 1000,
            sides_mm=[x * 1000 for x in local['sides_m']] if local else None,
            local=bool(local),
            position=(result[p['hole']].mean(0) - origin).tolist()))
    return rows


def ray_caster(vertices, triangles, origin):
    """cast(point, direction) -> (distance, face normal) or None, from Blender's BVH."""
    from mathutils import Vector
    from mathutils.bvhtree import BVHTree

    tree = BVHTree.FromPolygons((np.asarray(vertices) - origin).tolist(),
                                np.asarray(triangles).tolist(), all_triangles=True)

    def cast(point, direction):
        location, normal, _, distance = tree.ray_cast(Vector(point - origin), Vector(direction))
        return None if location is None else (distance, np.array(normal))

    return cast


def thinning(vertices, triangles, cast_source, cast_result, reach, count=WALL_SAMPLES):
    """Material thickness behind sampled source surface points, before and after.

    ``reach`` is how far the result surface may lie from the source. Only walls
    whose far side faces away (within 25 degrees) in both meshes are compared,
    so corners and tapering edges cannot imitate a thinner wall. Rows are (lost,
    before, point, far side in the result).
    """
    p = vertices[triangles]
    normal = np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0])
    length = np.linalg.norm(normal, axis=1)
    usable = np.flatnonzero(length > 1e-14)
    usable = usable[np.unique(np.linspace(0, len(usable) - 1, min(count, len(usable))).astype(int))]
    step = 1e-6
    rows = []

    def exit_distance(cast, point, direction):
        hit = cast(point + direction * step, direction)
        return None if hit is None or hit[1] @ direction < .9 else hit[0] + step

    for i in usable:
        inward = -normal[i] / length[i]
        point = p[i].mean(0)
        before = exit_distance(cast_source, point, inward)
        entry = cast_result(point - inward * (reach + step), inward)
        if before is None or before <= 2 * step or entry is None or entry[1] @ inward > -.9 \
                or entry[0] > 2 * (reach + step):
            continue
        after = exit_distance(cast_result, point + inward * (entry[0] - reach - step), inward)
        if after is not None:
            rows.append((before - after, before, point, point + inward * after))
    return rows


def measure(source, result, faces, triangles, origin, features, mapped, perimeters, validation, casts=None):
    """Metrics plus localized issues. Positions are local to the result object."""
    v = np.asarray(source['vertices'], dtype=float)
    t = np.asarray(source['triangles'], dtype=int)
    result, triangles = np.asarray(result, dtype=float), np.asarray(triangles, dtype=int)
    origin = np.asarray(origin, dtype=float)
    issues = []

    def issue(kind, value_mm, message, position, loop=None):
        issues.append(dict(kind=kind, value_mm=value_mm, message=message,
                           position=(np.asarray(position) - origin).tolist(),
                           loop=None if loop is None else (result[loop] - origin).tolist()))

    metrics = {}
    old_area = area(v, t)
    metrics['area_change_percent'] = (
        measured(100 * (area(result, triangles) - old_area) / old_area, '%', 'Sum of triangle areas')
        if old_area > 0 else unavailable('Source has no surface area'))
    diagonal = float(np.linalg.norm(np.ptp(v, axis=0)))
    old_volume = volume(v, t)
    if not closed(source['faces']) or not closed(faces):
        metrics['volume_change_percent'] = unavailable('Volume needs a closed, consistently oriented solid')
    elif abs(old_volume) <= 1e-9 * diagonal ** 3:
        metrics['volume_change_percent'] = unavailable('Source volume is too small to compare')
    else:
        metrics['volume_change_percent'] = measured(
            100 * (volume(result, triangles) - old_volume) / old_volume, '%', 'Signed volume of both closed solids')
    worst, position = outline_deviation(v, result)
    metrics['silhouette_deviation_mm'] = measured(
        1000 * worst, 'mm', f'Outermost points in {OUTLINE_DIRECTIONS + 6} directions; '
        'changes inside the convex outline are not seen', approximate=True)
    if 1000 * worst > NOTICE_MM:
        issue('silhouette', 1000 * worst, f'Outline moved about {1000 * worst:.3f} mm', position)
    expected = [f for f in features if f['category'] in ('circular_hole', 'rectangular_hole')]
    if not expected:
        metrics['hole_displacement_mm'] = unavailable('No holes were detected')
        metrics['missing_holes'] = unavailable('No holes were detected')
    else:
        records, missing = holes(expected, v, result, mapped)
        metrics['missing_holes'] = measured(
            len(missing), 'count', 'Circular holes without any wall vertex left in the result',
            checked=sum(f['category'] == 'circular_hole' for f in expected))
        metrics['hole_displacement_mm'] = (
            measured(1000 * max(r['moved_m'] for r in records), 'mm',
                     'Fitted centers of circular holes; largest corner move of rectangular holes',
                     checked=len(records), holes=len(expected))
            if records else unavailable('No hole could be matched in the result'))
        for r in missing:
            issue('missing_hole', None, f"Hole {r['feature']} has no wall in the result", r['position'])
        for r in records:
            if 1000 * r['moved_m'] > NOTICE_MM:
                issue('hole_displacement', 1000 * r['moved_m'],
                      f"Hole {r['feature']} moved {1000 * r['moved_m']:.3f} mm", r['position'])
    walls = [c for c in validation.get('dimension_checks', ()) if 'error_mm' in c]
    by_id = {f['id']: f for f in features}
    sampled = []
    open_edges = topology(faces)['boundary']
    if casts is not None and not open_edges:
        reach = 1.1 * max(d['max_mm'] for d in validation['distance'].values()) / 1000
        sampled = thinning(v, t, *casts, reach)
    if walls or sampled:
        thinnest = 1000 * max((r[0] for r in sampled), default=0.)
        metrics['wall_thinning_mm'] = measured(
            max([thinnest, 0.] + [c['error_mm'] for c in walls]), 'mm',
            'Largest loss at sampled surface points and largest chord error of concentric wall pairs',
            pairs=len(walls), samples=len(sampled), approximate=True)
        for lost, before, position, _ in sorted(sampled, key=lambda r: -r[0])[:WALL_ISSUES]:
            if 1000 * lost > NOTICE_MM:
                issue('wall_thinning', 1000 * lost,
                      f'Wall about {1000 * lost:.3f} mm thinner than {1000 * before:.3f} mm', position)
        for c in walls:
            if c['error_mm'] > NOTICE_MM:
                issue('wall_thinning', c['error_mm'],
                      f"Wall {c['feature']}/{c['partner']} may be {c['error_mm']:.3f} mm thinner "
                      f"than {c['thickness_mm']:.3f} mm", v[by_id[c['feature']]['vertices']].mean(0))
    else:
        metrics['wall_thinning_mm'] = unavailable(
            'Wall thickness needs a closed solid' if open_edges else 'No wall with two opposite sides could be measured')
    hits = validation['intersections']['intersections']
    metrics['new_intersections'] = measured(len(hits), 'count', 'Triangle pairs in the result that the source does not have')
    for hit in hits[:MAX_ISSUES]:
        ids = triangles[[hit['a'], hit['b']]].ravel()
        issue('intersection', None, 'New self-intersection', result[ids].mean(0))
    short = shortfalls(perimeters, result, origin)
    for row in short:
        p = perimeters[row['perimeter']]
        message = ('Opening has no support loop' if row['missing'] else
                   f"Support loop {row['minimum_mm']:.2f} mm instead of {row['requested_mm']:.2f} mm"
                   + (' on the obstructed side' if row['local'] else ''))
        issue('clearance', row['minimum_mm'], message, result[p['hole']].mean(0), p['ids'] or p['hole'])
    report = dict(metrics=metrics, clearance_shortfalls=short, issue_count=len(issues), issues=issues[:MAX_ISSUES])
    return report


def safe_measure(*arguments):
    """A diagnostic failure must not discard an already validated result."""
    try:
        source, result, triangles, origin = arguments[0], arguments[1], arguments[3], arguments[4]
        casts = (ray_caster(source['vertices'], source['triangles'], origin),
                 ray_caster(result, triangles, origin))
        # The round trip also refuses NaN here, before it could break the manifest.
        return json.loads(json.dumps(measure(*arguments, casts), allow_nan=False))
    except Exception as error:
        names = ('area_change_percent', 'volume_change_percent', 'silhouette_deviation_mm', 'missing_holes',
                 'hole_displacement_mm', 'wall_thinning_mm', 'new_intersections')
        reason = f'Diagnostics failed: {error}'
        return dict(metrics={name: unavailable(reason) for name in names}, clearance_shortfalls=[],
                    issue_count=0, issues=[], error=reason)


LABELS = (('silhouette_deviation_mm', 'Outline ~', '{:.3f} mm'), ('area_change_percent', 'Area ', '{:+.3f}%'),
          ('volume_change_percent', 'Volume ', '{:+.3f}%'), ('hole_displacement_mm', 'Holes moved ', '{:.4f} mm'),
          ('missing_holes', 'Holes missing ', '{:.0f}'), ('wall_thinning_mm', 'Wall error ~', '{:.4f} mm'),
          ('new_intersections', 'New intersections ', '{:.0f}'))


def describe(metrics):
    """One line for the panel and REPORT.md; unmeasured values are named."""
    parts = [label + pattern.format(metrics[name]['value'])
             for name, label, pattern in LABELS if metrics.get(name, {}).get('available')]
    skipped = [label.strip(' ~').lower() for name, label, _ in LABELS
               if name in metrics and not metrics[name]['available']]
    return ' | '.join(parts) + (f" | Not measured: {', '.join(skipped)}" if skipped else '')
