"""Auto-only constraints for circular bores and concentric sheet walls (metres)."""
import math
import numpy as np

from .errors import GeometricConflict, StageRejected
from .quality import ray_caster, thinning

MAX_BORE_LOSS = .01
MAX_WALL_ERROR = .05


def bore_segments(before):
    """Minimum uniform chord count relative to an inscribed source polygon."""
    minimum = math.pi / math.acos((1 - MAX_BORE_LOSS) * math.cos(math.pi / before))
    # Keep opposite facets and quarter turns aligned on a regular bore.
    return min(before, 4 * math.ceil(minimum / 4))


def axis_center(f):
    frame = np.array(f['frame'])
    return np.array(f['origin']) + np.array([*f['center'], (f['lo'] + f['hi']) / 2]) @ frame


def radial(f, angle=0.):
    a = f['start'] + angle
    return np.array([math.cos(a), math.sin(a)]) @ np.array(f['frame'][:2])


def plan_dimensions(features, holes, walls):
    """Pair only unique concentric walls with coincident axial and angular extents."""
    candidates = {}
    for f in features:
        if holes and f['category'] == 'circular_hole':
            f['protect_bore'] = True
            f['segments'] = max(f['segments'], bore_segments(f['segments_before']))
        if walls and f['category'] in ('circular_hole', 'outer_cylinder', 'convex_arc', 'concave_arc'):
            if not f.get('measured_end_contours'):
                candidates[f['id']] = f
    if not candidates:
        return
    ids = list(candidates)
    centers = np.array([axis_center(candidates[i]) for i in ids])
    pairs = {i: [] for i in ids}
    for k, i in enumerate(ids):
        a = candidates[i]
        # Bound center mismatch independently of the size of the whole assembly.
        tol = max(1e-7, a['radius'] * 1e-5)
        for j in np.flatnonzero(np.max(abs(centers[k+1:] - centers[k]), axis=1) <= tol) + k + 1:
            b = candidates[ids[j]]
            if a['sign'] == b['sign'] or a['full'] != b['full']:
                continue
            if abs(a['hi'] - a['lo'] - b['hi'] + b['lo']) > tol:
                continue
            if abs(np.dot(a['frame'][2], b['frame'][2])) < 1 - 1e-9:
                continue
            gap = abs(a['radius'] - b['radius'])
            if gap < 10 * tol or abs(a['span'] - b['span']) > 1e-4:
                continue
            if not a['full'] and np.linalg.norm(radial(a, a['span']/2) - radial(b, b['span']/2)) > 1e-4:
                continue
            pairs[i].append(b['id'])
            pairs[b['id']].append(i)
    for i, others in pairs.items():
        if len(others) != 1 or len(pairs[others[0]]) != 1:
            continue
        f = candidates[i]
        f['wall_partner'] = others[0]


def synchronize(features):
    """Return small phase adjustments, without changing source rim ordering."""
    phases = {}
    by_id = {f['id']: f for f in features}
    for a in features:
        if 'wall_partner' not in a:
            continue
        b = by_id.get(a['wall_partner'])
        if not b or any(f.get('decision', 'REBUILD') != 'REBUILD' or f.get('shared_profile') for f in (a, b)):
            a['segments'] = a['segments_before']
            continue
        if a['id'] > b['id']:
            continue
        # At a chord midpoint the common normal gap is gap*cos(step/2).
        min_count = math.ceil(a['span'] / (2 * math.acos(1 - MAX_WALL_ERROR)))
        count = max(a['segments'], b['segments'], min_count)
        if count >= min(a['segments_before'], b['segments_before']):
            for f in (a, b):
                f['segments'] = f['segments_before']
            continue
        a['segments'] = b['segments'] = count
        if a['full']:
            x, y = np.array(b['frame'][:2]) @ radial(a)
            phases[b['id']] = math.remainder(math.atan2(y, x) - b['start'], math.tau / count)
    return phases


def keep_wall_thickness(name, profile, source, previous, proposed, origin, reach, caster=ray_caster):
    """Reject an optional stage that thins a local wall past MAX_WALL_ERROR and past ``previous``.

    ``previous`` and ``proposed`` are (vertices, triangles) of two results. Both
    are sampled from the same source points with the same rays; a point that is
    not a clear wall in both of them is not compared.
    """
    if not profile.get('protect_walls', True):
        return
    v, t = np.asarray(source['vertices'], dtype=float), np.asarray(source['triangles'], dtype=int)
    cast_source = caster(v, t, origin)

    def losses(mesh):
        return {tuple(point): (lost, before, far)
                for lost, before, point, far in thinning(v, t, cast_source, caster(*mesh, origin), reach)}

    thin = {p: row for p, row in losses(proposed).items() if row[0] > MAX_WALL_ERROR * row[1]}
    if not thin:
        return
    earlier = losses(previous)
    # Result coordinates and ray hits are single precision.
    tolerance = 1e-6 * max(1., float(np.linalg.norm(np.ptp(v, axis=0))))
    worse = [(lost / before, lost, earlier[p][0], before, p) for p, (lost, before, _) in thin.items()
             if p in earlier and lost > earlier[p][0] + tolerance]
    if worse:
        worse.sort(reverse=True)
        share, lost, old, before, _ = worse[0]
        error = StageRejected(
            f'{name} would thin a {1000 * before:.3f} mm wall by {1000 * lost:.3f} mm ({100 * share:.1f}%, '
            f'limit {100 * MAX_WALL_ERROR:g}%; {1000 * old:.3f} mm before this step)')
        error.points = [end for row in worse for end in (row[4], thin[row[4]][2])]
        raise error


def _bore_radius(points):
    """Distance of the axis to the closest actual polygon edge."""
    other = np.roll(points, -1, axis=0)
    edges = other - points
    fraction = -(edges * points).sum(1) / np.maximum((edges * edges).sum(1), 1e-30)
    return float(np.min(np.linalg.norm(points + fraction.clip(0, 1)[:, None] * edges, axis=1)))


def check_dimensions(features, grids, source, result, original_rows):
    """Check both end rings after pinning, backoff and sample selection."""
    records = []
    by_id = {f['id']: f for f in features}
    for f in features:
        i = f['id']
        if i not in grids:
            continue
        frame = np.asarray(f['frame'][:2])
        center = axis_center(f) if f.get('protect_bore') or 'wall_partner' in f else None
        if f.get('protect_bore'):
            old = min(_bore_radius((source[row] - center) @ frame.T) for row in original_rows[i])
            new = min(_bore_radius((np.array([result[k] for k in row]) - center) @ frame.T) for row in grids[i])
            if new < old * (1 - MAX_BORE_LOSS) - 1e-9:
                raise GeometricConflict(f'Bore {i} lost more than 1% of its opening')
            records.append(dict(feature=i, bore_before_mm=2000*old, bore_after_mm=2000*new))
        j = f.get('wall_partner')
        if j is None or j not in grids or j <= i:
            continue
        g = by_id[j]
        if all(len(grids[x['id']][0]) == x['segments_before'] + (0 if x['full'] else 1) for x in (f, g)):
            continue
        nominal = abs(g['radius'] - f['radius'])
        worst = 0.
        for row in grids[i]:
            a = (np.array([result[k] for k in row]) - center) @ frame.T
            opposite = min(grids[j], key=lambda r: abs(np.dot(
                np.asarray(result[r[0]]) - result[row[0]], f['frame'][2])))
            b = (np.array([result[k] for k in opposite]) - center) @ frame.T
            if len(a) != len(b):
                raise GeometricConflict('Paired walls have different segment counts')
            if f['full']:
                b = np.roll(b, -np.argmin(np.linalg.norm(b - a[0], axis=1)), axis=0)
                if np.dot(f['frame'][2], g['frame'][2]) < 0:
                    b = np.roll(b[::-1], 1, axis=0)
                a, b = np.vstack((a, a[0])), np.vstack((b, b[0]))
            elif np.linalg.norm(a[0] - b[-1]) < np.linalg.norm(a[0] - b[0]):
                b = b[::-1]
            # With matching radial directions the thickness vector is linear
            # along each chord. Check its maximum at ends and minimum inside.
            directions = a / np.linalg.norm(a, axis=1)[:, None] - b / np.linalg.norm(b, axis=1)[:, None]
            if np.max(np.linalg.norm(directions, axis=1)) * max(f['radius'], g['radius']) > nominal * .01:
                raise GeometricConflict('Paired wall samples lost alignment')
            d = a - b
            e = np.diff(d, axis=0)
            t = -(d[:-1]*e).sum(1) / np.maximum((e*e).sum(1), 1e-30)
            samples = np.vstack((d, d[:-1] + t.clip(0, 1)[:, None]*e))
            worst = max(worst, float(np.max(abs(np.linalg.norm(samples, axis=1) - nominal))))
        if worst > nominal * MAX_WALL_ERROR:
            raise GeometricConflict(f'Wall pair {i}/{j} exceeds thickness allowance')
        records.append(dict(feature=i, partner=j, thickness_mm=1000*nominal, error_mm=1000*worst))
    return records


def verify_mesh(candidate, mesh, origin, source, features, remap=None):
    """Repeat measurements on actual float32 geometry after every accepted stage."""
    if not candidate.get('dimension_rims'):
        return []
    grids = {}
    by_id = {f['id']: f for f in features}
    edges = {tuple(sorted(e.vertices)) for e in mesh.edges}
    for fid, rows in candidate['dimension_rims'].items():
        grids[fid] = []
        for row in rows:
            mapped = row if remap is None else [remap[i] for i in row]
            ends = mapped[1:] + (mapped[:1] if by_id[fid]['full'] else [])
            if min(mapped) < 0 or any(tuple(sorted(pair)) not in edges for pair in zip(mapped, ends)):
                raise GeometricConflict('Cleanup removed a dimensioned rim edge')
            grids[fid].append(mapped)
    vertices = np.asarray([v.co[:] for v in mesh.vertices]) + origin
    return check_dimensions(features, grids, np.asarray(source['vertices']), vertices,
                            candidate['original_bores'])
