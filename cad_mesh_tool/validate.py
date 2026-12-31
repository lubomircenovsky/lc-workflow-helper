"""Checks actual Blender loop triangulation; reports sampled, not exact Hausdorff distance."""

import json
import time
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from .geometry import topology
from .precise_distance import accurate_distances, distance_index
from .intersections import intersections


# Longest edge / corresponding altitude. Extremely thin positive-area
# triangles can survive winding checks after Blender tessellates an n-gon.
SLIVER_RATIO = 10_000
MAX_FAILED_SAMPLES = 200  # Listed in the report, the worst first.
# An inherited sliver may become at most this much thinner (Qout / Qin of
# its own source triangle); a larger growth is a reconstruction defect.
INHERITED_SLIVER_GROWTH = 1.05


def quality(v, t):
    p = v[t]
    area2 = np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1)
    length2 = np.maximum.reduce([((p[:, (i + 1) % 3] - p[:, i]) ** 2).sum(1) for i in range(3)])
    return length2 / np.maximum(area2, 1e-30), area2 / 2


def split_slivers(v, t, bq, w, u, aq, source_to_output, tolerance=1e-6):
    """Return (introduced, inherited) output sliver indices.

    A sliver is inherited only when the same three source vertices survive
    within tolerance as one output triangle whose quality is at most
    INHERITED_SLIVER_GROWTH times that source triangle's quality. Every other
    thin triangle counts as introduced by reconstruction, including a moved
    or noticeably thinner copy of a source sliver.
    """
    slivers = np.flatnonzero(aq > SLIVER_RATIO)
    if source_to_output is None or not len(slivers):
        return slivers, slivers[:0]
    mapped = np.asarray(source_to_output)[t]
    limits = {}
    for j in np.flatnonzero(bq > SLIVER_RATIO):
        ids = mapped[j]
        if (
            np.isfinite(bq[j])
            and ids.min() >= 0
            and ids.max() < len(w)
            and np.max(abs(w[ids] - v[t[j]])) <= tolerance
        ):
            key = frozenset(ids.tolist())
            # Several source triangles on one vertex set: the strictest limit wins.
            limits[key] = min(limits.get(key, np.inf), INHERITED_SLIVER_GROWTH * bq[j])
    # Missing limit (-inf) and NaN comparisons are False, so they never excuse a sliver.
    kept = np.array([aq[i] <= limits.get(frozenset(u[i].tolist()), -np.inf) for i in slivers], dtype=bool)
    return slivers[~kept], slivers[kept]


def stats(q):
    if not len(q):
        return dict(count=0)
    return dict(
        count=len(q),
        median=float(np.median(q)),
        p95=float(np.percentile(q, 95)),
        max=float(q.max()),
        gt20=int(sum(q > 20)),
        gt100=int(sum(q > 100)),
    )


def samples(v, t, areas, count):
    edges = sorted({tuple(sorted((int(a), int(b)))) for tri in t for a, b in zip(tri, np.roll(tri, -1))})
    rng = np.random.default_rng(0)
    ids = rng.choice(len(t), count, p=areas / areas.sum())
    r = rng.random((count, 2))
    s = np.sqrt(r[:, 0])
    p = v[t[ids]]
    return np.concatenate(
        [
            v,
            np.array([(v[a] + v[b]) / 2 for a, b in edges]),
            v[t].mean(1),
            (1 - s)[:, None] * p[:, 0]
            + (s * (1 - r[:, 1]))[:, None] * p[:, 1]
            + (s * r[:, 1])[:, None] * p[:, 2],
        ]
    )


def point_limits(points, epsilon, regions):
    limits = np.full(len(points), epsilon, dtype=float)
    for region in regions:
        budget = region['hole_deviation_m']
        if 'surface' in region:
            continue
        local = (points - np.asarray(region['origin'])) @ np.asarray(region['frame']).T
        radial = np.linalg.norm(local[:, :2] - region['center'], axis=1)
        # Only the cylindrical hole and its changed rim neighborhood receive
        # the independent budget. Distant planar/bend samples keep epsilon.
        mask = (
            (abs(radial - region['radius']) <= budget)
            & (local[:, 2] >= region['lo'] - budget)
            & (local[:, 2] <= region['hi'] + budget)
        )
        limits[mask] = budget
    band = np.full(len(points), np.inf)
    for region in regions:
        if 'surface' in region:
            near, budgets = _on_band(points, region)
            band[near] = np.minimum(band[near], budgets)
    return np.where(np.isfinite(band), np.maximum(limits, band), limits)


def _on_band(points, region):
    """Indices and budgets of points on a face that touches a band.

    ``region['band']`` lists (budget, reach, triangles) of its parts. The nearest part
    decides, the strictest of several equally near, and the point must lie
    within its reach. A flat end keeps epsilon except where its outline was trimmed.
    """
    surface, parts = np.asarray(region['surface']), region['band']
    corners, reach = np.concatenate([np.asarray(part) for *_, part in parts]), max(reach for _, reach, _ in parts)
    ids = np.flatnonzero(((points >= corners.min((0, 1)) - reach) & (points <= corners.max((0, 1)) + reach)).all(1))

    def distances(triangles):
        if not len(ids) or not len(triangles):
            return np.full(len(ids), np.inf)
        return accurate_distances(points[ids], triangles, _tree(triangles), distance_index(triangles))

    ids = ids[distances(surface) <= 1e-9]
    ids = ids[(distances(np.asarray(region['flat'])) > 1e-9) | (distances(np.asarray(region['trims'])) <= 1e-9)]
    best, budgets, reaches = np.full(len(ids), np.inf), np.zeros(len(ids)), np.zeros(len(ids))
    for budget, reach, part in sorted(parts, key=lambda item: item[0]):
        found = distances(np.asarray(part))
        nearer = found < best - 1e-9
        best[nearer], budgets[nearer], reaches[nearer] = found[nearer], budget, reach
    keep = best <= reaches
    return ids[keep], budgets[keep]


def _tree(triangles):
    return BVHTree.FromPolygons([Vector(x) for x in triangles.reshape(-1, 3)],
                                np.arange(3 * len(triangles)).reshape(-1, 3).tolist(), all_triangles=True)


def _surface(v, t):
    bvh = BVHTree.FromPolygons([Vector(x) for x in v], [tuple(map(int, x)) for x in t], all_triangles=True)
    triangles = v[t]
    return triangles, bvh, distance_index(triangles)


def distance(points, v, t, epsilon=None, regions=(), center=None, surface=None, screening=False):
    limits = None if epsilon is None else point_limits(points + center, epsilon, regions)
    # Screening needs the decision and the failed samples; within the limit an upper bound is enough.
    d = accurate_distances(points, *(surface if surface is not None else _surface(v, t)),
                           enough=limits if screening else None)
    result = dict(
        max_mm=float(d.max() * 1000),
        p95_mm=float(np.percentile(d, 95) * 1000),
        rms_mm=float(np.sqrt(np.mean(d * d)) * 1000),
        samples=len(d),
        worst_sample_centered_m=np.asarray(points[int(np.argmax(d))]).tolist(),
    )
    if epsilon is not None:
        failed = np.flatnonzero(d > limits)
        result.update(
            failed_samples_centered_m=np.asarray(points)[failed[np.argsort(-(d / limits)[failed])][:MAX_FAILED_SAMPLES]].tolist(),
            within_limits=bool(np.all(d <= limits)),
            max_budget_ratio=float(np.max(d / limits)),
            worst_budget_sample_centered_m=np.asarray(points[int(np.argmax(d / limits))]).tolist(),
            independent_hole_samples=int(np.count_nonzero(limits != epsilon)),
        )
    return result


def validate(
    snapshot,
    mesh,
    origin,
    roles,
    perimeters,
    epsilon=0.0004,
    sample_count=20000,
    require_reduction=True,
    protection=None,
    source_to_output=None,
    timings=None,
    hole_deviation_regions=(),
    locked_cycles=(),
    cache=None,
    screening=False,
):
    started = time.perf_counter()
    mesh.calc_loop_triangles()
    center = np.asarray(snapshot['vertices']).mean(0)
    v = np.asarray(snapshot['vertices']) - center
    t = np.array(snapshot['triangles'])
    w = np.array([x.co[:] for x in mesh.vertices]) + origin - center
    u = np.array([list(x.vertices) for x in mesh.loop_triangles])
    bq, ba = quality(v, t)
    aq, aa = quality(w, u)
    poly = np.array([x.polygon_index for x in mesh.loop_triangles])
    labels = np.array(roles)[poly]
    slivers, inherited = split_slivers(v, t, bq, w, u, aq, source_to_output)
    f = [list(p.vertices) for p in mesh.polygons]
    top = topology(f)
    oldtop = topology(snapshot['faces'])
    if timings is None:
        timings = {}
    # One cache per worker variant. Only the triangle queries can be reused.
    # Polygon incidence, roles, quality, sharp flags and locks are checked anew.
    if cache is None:
        cache = {}
    source_key = (center.tobytes(), v.tobytes(), t.tobytes())
    if cache.get('source') != source_key:
        cache.clear()
        cache.update(source=source_key, surface=_surface(v, t), samples={})
    key = (w.tobytes(), u.tobytes(), sample_count, epsilon, json.dumps(hole_deviation_regions), screening)
    if cache.get('key') == key:
        isect, forward, backward = cache['queries']
        timings.update(intersections_seconds=0., source_to_result_seconds=0.,
                       result_to_source_seconds=0., reused_triangle_queries=True)
    else:
        phase = time.perf_counter()
        isect = intersections(w, u)
        timings['intersections_seconds'] = time.perf_counter() - phase
        phase = time.perf_counter()
        if sample_count not in cache['samples']:
            cache['samples'][sample_count] = samples(v, t, ba, sample_count)
        forward = distance(cache['samples'][sample_count], w, u, epsilon, hole_deviation_regions, center,
                           screening=screening)
        timings['source_to_result_seconds'] = time.perf_counter() - phase
        phase = time.perf_counter()
        backward = distance(samples(w, u, aa, sample_count), v, t, epsilon,
                            hole_deviation_regions, center, cache['surface'], screening)
        timings['result_to_source_seconds'] = time.perf_counter() - phase
        cache.update(key=key, queries=(isect, forward, backward))
    annulus = stats(aq[labels == 'PERIMETER_RING'])
    edge_roles = {}
    for fi, face in enumerate(f):
        for a, b in zip(face, face[1:] + face[:1]):
            edge_roles.setdefault(tuple(sorted((a, b))), []).append(roles[fi])
    errors = []
    for pi, p in enumerate(perimeters):
        if p.get('layout') == 'direct_join':
            if p['ids'] or p.get('strips'):
                errors.append(dict(perimeter=pi, reason='direct_join_has_helper_geometry'))
            for a, b in zip(p['hole'], p['hole'][1:] + p['hole'][:1]):
                rr = edge_roles.get(tuple(sorted((a, b))), [])
                walls = {'DETAIL_REBUILT'}
                if p.get('kind') == 'compound':
                    walls.update({'PROTECTED_OTHER', 'LOCKED_FEATURE'})
                if len(rr) != 2 or 'BACKGROUND_PLANE' not in rr or not walls.intersection(rr):
                    errors.append(dict(perimeter=pi, edge=[a, b], roles=rr))
            continue
        for ringname in ('ids', 'hole'):
            ring = p[ringname]
            for a, b in zip(ring, ring[1:] + ring[:1]):
                rr = edge_roles.get(tuple(sorted((a, b))), [])
                expected = (
                    {'BACKGROUND_PLANE'}
                    if ringname == 'ids'
                    else {'DETAIL_REBUILT', 'PROTECTED_OTHER', 'LOCKED_FEATURE'}
                )
                # Straight wall sections of compound cutouts may be retained exactly.
                valid = (
                    len(rr) == 2
                    and sum(r in {'PERIMETER_RING', 'PERIMETER_STRAIGHT'} for r in rr) == 1
                    and any(r in expected for r in rr)
                )
                if not valid:
                    errors.append(dict(perimeter=pi, edge=[a, b], roles=rr))
    from .sparse_perimeter import audit

    strip_errors = audit(w, f, roles, perimeters)
    preservation = []
    if protection is not None:
        from .nonmanifold import preservation_errors

        if source_to_output is None:
            raise ValueError('Missing explicit source-to-output map for non-manifold validation')
        preservation = preservation_errors(
            snapshot,
            f,
            (np.asarray([vertex.co[:] for vertex in mesh.vertices]) + origin).tolist(),
            source_to_output,
            protection,
            origin=origin,
        )
    sharp_errors = []
    if snapshot.get('sharp_edges') and source_to_output is None:
        raise ValueError('Missing explicit source-to-output map for sharp-edge validation')
    if source_to_output is not None:
        output_sharp = {tuple(sorted(edge.vertices)) for edge in mesh.edges if edge.use_edge_sharp}
        for a, b in snapshot.get('sharp_edges', []):
            mapped = (source_to_output[a], source_to_output[b])
            if min(mapped) < 0 or tuple(sorted(mapped)) not in output_sharp:
                sharp_errors.append([a, b])
    checks = dict(
        euler_unchanged=len(v) - oldtop['edges'] + len(snapshot['faces']) == len(w) - top['edges'] + len(f),
        no_degenerate_triangles=bool(np.all(aa > 1e-16)),
        annulus_quality=annulus.get('max', 0) <= 20,
        perimeter_edges=not errors,
        straight_perimeter_layout=not strip_errors,
        no_detected_intersections=not isect['intersections'],
        sampled_distance=forward['within_limits'] and backward['within_limits'],
    )
    if snapshot.get('self_union'):
        from .self_union import _shape

        # A repaired copy may hold point contacts, which a later step could join again.
        checks['shells_and_fans_unchanged'] = _shape(f) == _shape(snapshot['faces'])
    if protection is None:
        checks['closed_oriented'] = not any(
            top[k] for k in ('boundary', 'nonmanifold', 'winding', 'duplicates')
        )
    else:
        checks['source_defects_preserved'] = not preservation and not any(
            top[k] for k in ('boundary', 'winding', 'duplicates')
        )
    locked_errors = []
    if locked_cycles:
        if source_to_output is None:
            raise ValueError('Missing explicit source-to-output map for protected-face validation')
        from .protected import preservation_errors as locked_preservation_errors

        locked_errors = locked_preservation_errors(
            locked_cycles,
            snapshot['vertices'],
            f,
            (np.asarray([vertex.co[:] for vertex in mesh.vertices]) + origin).tolist(),
            source_to_output,
            origin=origin,
        )
        checks['user_protected_preserved'] = not locked_errors
    if require_reduction:
        checks['fewer_triangles'] = len(u) < len(t)
    timings['validation_seconds'] = time.perf_counter() - started
    result_extra = dict(user_protected_errors=locked_errors[:20]) if locked_cycles else {}
    return dict(
        **result_extra,
        checks=checks,
        topology=top,
        preservation_errors=preservation,
        sharp_edges_preserved=not sharp_errors,
        sharp_edge_errors=sharp_errors,
        timings=dict(timings),
        topology_policy='preserve_source_nonmanifold' if protection else 'closed_manifold',
        triangle_reduction_observed=len(u) < len(t),
        triangle_reduction_required=require_reduction,
        before=dict(v=len(v), f=len(snapshot['faces']), t=len(t), q=stats(bq)),
        after=dict(v=len(w), f=len(f), t=len(u), q=stats(aq)),
        sliver_count=len(slivers),
        inherited_sliver_count=len(inherited),
        worst_slivers=[
            dict(face=int(poly[i]), role=str(labels[i]), vertices=u[i].tolist(), ratio=float(aq[i]))
            for i in sorted(slivers, key=aq.__getitem__, reverse=True)[:10]
        ],
        quality_by_role={r: stats(aq[labels == r]) for r in sorted(set(labels))},
        perimeter_errors=errors,
        straight_perimeter_errors=strip_errors,
        intersections=isect,
        distance=dict(source_to_result=forward, result_to_source=backward),
        distance_reference_center_m=center.tolist(),
        distance_method='Bidirectional sampled float64 point-triangle, vertices/edge midpoints/triangle centroids plus area samples seed 0; not exact Hausdorff'
    )
