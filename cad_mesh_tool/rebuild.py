"""Coordinated reconstruction of analytic cylinders and their incident planar domains."""

import math
from collections import Counter
import numpy as np
from mathutils import Vector
from mathutils.geometry import delaunay_2d_cdt
from .contours import summary as contour_summary
from .errors import GeometricConflict
from .geometry import (
    adjacency,
    face_normals,
    planar_regions,
    loops,
    basis,
    topology,
    measured_cylinder_ends,
    expanded_edge_chain,
)


def orient(a, b, c):
    u = b - a
    v = c - a
    return float(u[0] * v[1] - u[1] * v[0])


def inside(p, poly):
    """Even-odd point-in-polygon test; one vectorized pass over the edges.

    Uses the same per-edge float64 expressions as the original loop, so the
    parity is identical; edges failing the straddle test are masked before
    their (possibly undefined) crossing abscissa is used.
    """
    poly = np.asarray(poly, dtype=float)
    a = poly
    b = np.roll(poly, -1, axis=0)
    straddle = (a[:, 1] > p[1]) != (b[:, 1] > p[1])
    if not straddle.any():
        return False
    a = a[straddle]
    b = b[straddle]
    crossing = (b[:, 0] - a[:, 0]) * (p[1] - a[:, 1]) / (b[:, 1] - a[:, 1]) + a[:, 0]
    return bool(np.count_nonzero(p[0] < crossing) % 2)


def segment_distance(a, b, c, d):
    if orient(a, b, c) * orient(a, b, d) < 0 and orient(c, d, a) * orient(c, d, b) < 0:
        return 0.0

    def point_dist(p, x, y):
        t = np.clip((p - x) @ (y - x) / max((y - x) @ (y - x), 1e-30), 0, 1)
        return np.linalg.norm(p - x - t * (y - x))

    return min(point_dist(a, c, d), point_dist(b, c, d), point_dist(c, a, b), point_dist(d, a, b))


CONTACT_TOLERANCE = 1e-8


def _point_segment_squared(p, x, y):
    ex = y[..., 0] - x[..., 0]
    ey = y[..., 1] - x[..., 1]
    px = p[..., 0] - x[..., 0]
    py = p[..., 1] - x[..., 1]
    t = np.clip((px * ex + py * ey) / np.maximum(ex * ex + ey * ey, 1e-30), 0, 1)
    dx = px - t * ex
    dy = py - t * ey
    return dx * dx + dy * dy


def contacts(a, b):
    """True when any edge of closed polyline a is within 1e-8 of an edge of b.

    Vectorized form of the pairwise segment_distance() test. Pairs whose
    bounding boxes are separated by clearly more than the tolerance cannot
    touch and are skipped; the remaining pairs use the same crossing and
    clamped point-to-segment distance definitions.
    """
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    if not len(a) or not len(b):
        return False
    margin = CONTACT_TOLERANCE * 4 + 1e-12
    if (a.min(0) > b.max(0) + margin).any() or (b.min(0) > a.max(0) + margin).any():
        return False
    a0 = a
    a1 = np.roll(a, -1, axis=0)
    b0 = b
    b1 = np.roll(b, -1, axis=0)
    alo = np.minimum(a0, a1) - margin
    ahi = np.maximum(a0, a1) + margin
    blo = np.minimum(b0, b1)
    bhi = np.maximum(b0, b1)
    for start in range(0, len(a0), 256):
        sl = slice(start, start + 256)
        near = (
            (alo[sl, None, 0] <= bhi[None, :, 0])
            & (blo[None, :, 0] <= ahi[sl, None, 0])
            & (alo[sl, None, 1] <= bhi[None, :, 1])
            & (blo[None, :, 1] <= ahi[sl, None, 1])
        )
        i, j = np.nonzero(near)
        if not len(i):
            continue
        i = i + start
        x = a0[i]
        y = a1[i]
        z = b0[j]
        w = b1[j]

        def orient_many(p, q, r):
            return (q[:, 0] - p[:, 0]) * (r[:, 1] - p[:, 1]) - (q[:, 1] - p[:, 1]) * (r[:, 0] - p[:, 0])

        crossing = (orient_many(x, y, z) * orient_many(x, y, w) < 0) & (
            orient_many(z, w, x) * orient_many(z, w, y) < 0
        )
        if crossing.any():
            return True
        squared = np.minimum.reduce(
            [
                _point_segment_squared(x, z, w),
                _point_segment_squared(y, z, w),
                _point_segment_squared(z, x, y),
                _point_segment_squared(w, x, y),
            ]
        )
        if (np.sqrt(squared) <= CONTACT_TOLERANCE).any():
            return True
    return False


def tessellation(boundaries):
    points = np.concatenate(boundaries)
    edges = []
    offset = 0
    for ring in boundaries:
        edges.extend((offset + i, offset + (i + 1) % len(ring)) for i in range(len(ring)))
        offset += len(ring)
    vv, out_edges, ff, orig, orig_edges, _ = delaunay_2d_cdt([Vector(p) for p in points], edges, [], 0, 1e-8, True)
    if any(len(ref) != 1 for ref in orig):
        raise GeometricConflict('CDT created ambiguous/intersecting constraints')
    result = []
    for f in ff:
        # CDT coordinates are float32; classify using the original coordinates
        # that will actually be emitted. Rounded centroids can cross a nearly
        # collinear boundary and admit an exterior sliver triangle.
        ids = [orig[i][0] for i in f]
        mid = points[ids].mean(0)
        if inside(mid, boundaries[0]) and not any(inside(mid, h) for h in boundaries[1:]):
            if abs(orient(*points[ids])) < 1e-16:
                continue
            result.append(ids)
    if not _closed(result, edges):
        # Collinear boundary vertices closer than float32 can place a sliver's
        # centroid on the wrong side. Classify by crossings of constraint edges
        # instead, and only accept that when it closes every ring exactly.
        constrained = {frozenset(e) for e, refs in zip(out_edges, orig_edges) if refs}
        parity = _parity_inside(ff, constrained)
        if parity is not None:
            parity = [ids for ids in ([orig[i][0] for i in f] for f in parity)
                      if abs(orient(*points[ids])) >= 1e-16]
            # Only float32 slivers may change side; anything else (e.g. nested
            # rings, where parity and the centroid test disagree) keeps the old result.
            resolution = 1e-6 * float(np.abs(points).max())
            changed = {tuple(f) for f in parity} ^ {tuple(f) for f in result}
            if _closed(parity, edges) and all(
                    abs(orient(*points[list(f)])) <= resolution * max(
                        np.linalg.norm(points[f[i]] - points[f[i - 1]]) for i in range(3))
                    for f in changed):
                result = parity
    return points, result


def _closed(triangles, constraint_edges):
    """Every constraint edge bounds one triangle and every other edge two."""
    used = Counter(frozenset(e) for f in triangles for e in zip(f, f[1:] + f[:1]))
    required = {frozenset(e) for e in constraint_edges}
    return all(used[e] == 1 for e in required) and all(
        n == 2 for e, n in used.items() if e not in required)


def _parity_inside(triangles, constrained):
    """Inside CDT triangles by flood fill: crossing a constraint edge flips side.

    Seeds are convex-hull edges (outside unless constrained). Returns None
    when the labels contradict each other.
    """
    owners = {}
    for t, f in enumerate(triangles):
        for e in zip(f, f[1:] + f[:1]):
            owners.setdefault(frozenset(e), []).append(t)
    state = [None] * len(triangles)
    stack = []
    for e, ts in owners.items():
        if len(ts) == 1:
            if state[ts[0]] is None:
                state[ts[0]] = e in constrained
                stack.append(ts[0])
            elif state[ts[0]] != (e in constrained):
                return None
    while stack:
        t = stack.pop()
        f = triangles[t]
        for e in zip(f, f[1:] + f[:1]):
            e = frozenset(e)
            for u in owners[e]:
                if u == t:
                    continue
                side = state[t] != (e in constrained)
                if state[u] is None:
                    state[u] = side
                    stack.append(u)
                elif state[u] != side:
                    return None
    if None in state:
        return None
    return [f for f, keep in zip(triangles, state) if keep]


def annulus_quality(outer, inner):
    p, ff = tessellation([outer, inner])
    if len(ff) != len(outer) + len(inner):
        return float('inf')
    # Triangle count alone does not prove an annulus: near-collinear CDT
    # diagonals can omit a boundary edge while duplicating an interior edge.
    edges = Counter(tuple(sorted((a, b))) for f in ff for a, b in zip(f, f[1:] + f[:1]))
    boundary = {
        tuple(sorted((offset + i, offset + (i + 1) % count)))
        for offset, count in ((0, len(outer)), (len(outer), len(inner)))
        for i in range(count)
    }
    if {e for e, n in edges.items() if n == 1} != boundary or any(n not in (1, 2) for n in edges.values()):
        return float('inf')
    return max(
        max(np.sum((p[f[(i + 1) % 3]] - p[f[i]]) ** 2) for i in range(3)) / max(abs(orient(*p[f])), 1e-30)
        for f in ff
    )


def trimmed_level_rims(cy, p, angle):
    """Recognize two level chains joined by measured, possibly skew rails.

    Require two level chains and two nonbranching measured rail paths. Rail
    subdivisions stay fixed; an arbitrary contour is not a pair of rims.
    """
    edges = {tuple(sorted(e)) for e in cy['boundary']}
    if len(edges) != len(cy['boundary']):
        return None
    boundary = {i for edge in edges for i in edge}
    degree = Counter(i for edge in edges for i in edge)
    if not boundary or any(degree[i] != 2 for i in boundary):
        return None
    rows = [
        sorted((i for i in boundary if abs(p[i, 2] - z) < 1e-6), key=lambda i: (angle[i], i))
        for z in (cy['lo'], cy['hi'])
    ]
    if any(len(row) < 3 for row in rows):
        return None
    if set(rows[0]) & set(rows[1]):
        return None
    chains = set()
    for row in rows:
        if any(angle[b] - angle[a] <= 1e-9 for a, b in zip(row, row[1:])):
            return None
        chains.update(tuple(sorted((a, b))) for a, b in zip(row, row[1:]))
    if not chains <= edges:
        return None
    rails = edges - chains
    graph = {}
    for a, b in rails:
        graph.setdefault(a, set()).add(b)
        graph.setdefault(b, set()).add(a)
    visited = set()
    for k in (0, -1):
        current, end = rows[0][k], rows[1][k]
        previous = None
        path = set()
        while current != end:
            if current in path:
                return None
            path.add(current)
            following = graph.get(current, set()) - {previous}
            if len(following) != 1:
                return None
            nxt = next(iter(following))
            # The rail must run from the lower to the upper axial level.
            if p[nxt, 2] < p[current, 2] - 1e-6:
                return None
            visited.add(tuple(sorted((current, nxt))))
            previous, current = current, nxt
        if graph.get(end) != {previous}:
            return None
    if visited != rails:
        return None
    return rows


def cylinder_rims(cy, p):
    """Two end chains, including planar oblique cuts of an open bend."""
    return _cylinder_rim_data(cy, p)[0]


def _cylinder_rim_data(cy, p):
    skew_intervals = False
    bd = sorted({i for e in cy['boundary'] for i in e})
    c = np.array(cy['center'])
    angular_tolerance = max(1e-4, 2e-6 / cy['radius'])
    angle = {i: float((math.atan2(p[i, 1] - c[1], p[i, 0] - c[0]) - cy['start']) % (2 * math.pi)) for i in bd}
    angle = {i: 0.0 if abs(t - 2 * math.pi) < 1e-4 else t for i, t in angle.items()}
    if cy.get('measured_end_contours'):
        rings = measured_cylinder_ends(cy['boundary'], p, c, cy['radius'], cy['start'], cy['span'])
        if rings is None:
            raise GeometricConflict('Measured cylinder end contours are no longer valid')
    elif cy['full']:
        rings = [[i for i in bd if abs(p[i, 2] - level) < 1e-6] for level in (cy['lo'], cy['hi'])]
    else:
        graph = {}
        for a, b in cy['boundary']:
            # Near-coincident CAD vertices can form a tiny circumferential
            # edge at a rail endpoint. Remove axial rails only; dropping
            # that tiny end-chain edge loses the adjoining planar boundary.
            axial = abs(p[a, 2] - p[b, 2])
            radial = float(np.linalg.norm(p[a, :2] - p[b, :2]))
            if axial > max(1e-12, radial * 10) and any(
                abs(angle[a] - t) < angular_tolerance and abs(angle[b] - t) < angular_tolerance
                for t in (0.0, cy['span'])
            ):
                continue
            graph.setdefault(a, set()).add(b)
            graph.setdefault(b, set()).add(a)
        pending = set(graph)
        rings = []
        while pending:
            comp = {min(pending)}
            stack = list(comp)
            pending -= comp
            while stack:
                fresh = graph[stack.pop()] & pending
                comp |= fresh
                pending -= fresh
                stack.extend(fresh)
            if any(len(graph[i]) > 2 for i in comp):
                raise GeometricConflict('Branching cylinder end contour')
            rings.append(sorted(comp, key=lambda i: angle[i]))
        rings = [r for r in rings if len(r) >= 3]
        if len(rings) != 2:
            # Trimmed cuts can end a rail inside the fitted angular interval.
            # Its measured axial edges still separate two simple end chains.
            graph = {}
            for a, b in cy['boundary']:
                axial = abs(p[a, 2] - p[b, 2])
                radial = float(np.linalg.norm(p[a, :2] - p[b, :2]))
                if axial > max(1e-12, radial * 10):
                    continue
                graph.setdefault(a, set()).add(b)
                graph.setdefault(b, set()).add(a)
            pending = set(graph)
            measured = []
            while pending:
                comp = {min(pending)}
                stack = list(comp)
                pending -= comp
                while stack:
                    fresh = graph[stack.pop()] & pending
                    comp |= fresh
                    pending -= fresh
                    stack.extend(fresh)
                measured.append(comp)
            if len(measured) == 2 and all(
                len(r) >= 3 and sum(len(graph[i]) == 1 for i in r) == 2 and all(len(graph[i]) <= 2 for i in r)
                for r in measured
            ):
                rings = [sorted(r, key=lambda i: angle[i]) for r in measured]
        if len(rings) != 2:
            constant = [[i for i in bd if abs(p[i, 2] - level) < 1e-6] for level in (cy['lo'], cy['hi'])]
            if all(
                len(r) >= 3
                and min(angle[i] for i in r) < angular_tolerance
                and abs(max(angle[i] for i in r) - cy['span']) < angular_tolerance
                for r in constant
            ):
                rings = constant
            else:
                measured = trimmed_level_rims(cy, p, angle)
                if measured is None:
                    raise GeometricConflict(
                        'Expected two cylinder end contours: ' + str((cy['id'], [len(r) for r in rings]))
                    )
                rings = measured
                skew_intervals = True
        rings.sort(key=lambda ids: float(p[ids, 2].mean()))
    result = []
    for ids in rings:
        if len(ids) < 3:
            raise GeometricConflict('Cylinder end contour has fewer than three samples')
        points = p[ids]
        center = points.mean(0)
        _, _, vh = np.linalg.svd(points - center, full_matrices=False)
        normal = vh[-1]
        if np.max(abs((points - center) @ normal)) > 1e-6 or abs(normal[2]) < 1e-5:
            # Retain a trimmed end's measured axial profile rather than forcing
            # a constant extrusion or planar cap. Full validation bounds error.
            result.append((ids, None, None))
        else:
            result.append((ids, normal, float(normal @ center)))
    return result, skew_intervals


def automatic_support_sizes(radius):
    """Candidate support half-sizes used when no fixed clearance is requested."""
    return list(
        dict.fromkeys(
            [
                max(radius + max(0.002, 0.25 * radius), 0.008),
                radius + max(0.002, 0.25 * radius),
                radius + max(0.002, 0.125 * radius),
                radius + 0.002,
                radius + 0.001,
                radius + 0.0005,
                radius + 0.00025,
            ]
        )
    )


def choose_perimeter(
    hole, outer, obstacles, radius=None, center=None, preferred_clearance_m=0.0, sizes_override=None
):
    attempts = []
    center = hole.mean(0) if center is None else center
    if sizes_override is not None:
        sizes = list(sizes_override)
    elif radius and preferred_clearance_m:
        sizes = [radius + preferred_clearance_m]
    else:
        sizes = automatic_support_sizes(radius) if radius else []
    squares = []
    for size in sizes:
        for degree in [0, 15, 30, 45, 60, 75]:
            a = math.radians(degree)
            rot = np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])
            corners = (
                np.array([[-size, -size], [size, -size], [size, size], [-size, size]]) @ rot.T + center
            )
            reason = None
            if not all(inside(p, outer) for p in corners) or contacts(corners, outer):
                reason = 'outer_boundary'
            elif not all(inside(p, corners) for p in hole):
                reason = 'does_not_enclose_hole'
            elif any(
                contacts(corners, o) or any(inside(p, corners) for p in o) or inside(corners[0], o)
                for o in obstacles
            ):
                reason = 'other_feature'
            if reason:
                attempts.append(dict(degree=degree, size=size, rejected=reason))
                continue
            squares.append((corners, degree, size))
    if radius:
        # Rank vertex count before clearance/rotation. Auto may use a wider
        # support; explicit clearance uses exactly one size. Keep the existing
        # maximum subdivision and all containment/triangle quality checks.
        for divisions in (1, 2, 3, 4, 6, 8, 12, 16):
            for corners, degree, size in squares:
                sq = np.array(
                    [
                        p + (q - p) * k / divisions
                        for p, q in zip(corners, np.roll(corners, -1, axis=0))
                        for k in range(divisions)
                    ]
                )
                q = annulus_quality(sq, hole)
                attempts.append(
                    dict(degree=degree, size=size, divisions=divisions, q=q if math.isfinite(q) else None)
                )
                if q <= 20:
                    attempts[-1]['vertices'] = len(sq)
                    return sq, attempts
        # A contour-following ring needs less room at rounded/narrow borders
        # than a square. Keep the same clearance candidates and quality gate.
        for size in sizes:
            contour = center + (hole - center) * (size / radius)
            reason = None
            if not all(inside(p, outer) for p in contour) or contacts(contour, outer):
                reason = 'outer_boundary'
            elif not all(inside(p, contour) for p in hole) or contacts(contour, hole):
                reason = 'does_not_enclose_hole'
            elif any(
                contacts(contour, o) or any(inside(p, contour) for p in o) or inside(contour[0], o)
                for o in obstacles
            ):
                reason = 'other_feature'
            if reason:
                attempts.append(dict(shape='contour', size=size, rejected=reason))
                continue
            q = annulus_quality(contour, hole)
            attempts.append(dict(shape='contour', size=size, q=q if math.isfinite(q) else None))
            if q <= 20:
                return contour, attempts
    else:
        # Offset an irregular cutout's measured contour. Reject folds, contacts
        # and low-quality annuli through the same tests as square supports.
        delta = np.roll(hole, -1, axis=0) - hole
        lengths = np.linalg.norm(delta, axis=1)
        if np.all(lengths > 1e-12):
            winding = (
                1
                if sum(orient(np.zeros(2), a, b) for a, b in zip(hole, np.roll(hole, -1, axis=0))) > 0
                else -1
            )
            normals = winding * np.column_stack((delta[:, 1], -delta[:, 0])) / lengths[:, None]
            previous = np.roll(normals, 1, axis=0)
            denominator = 1 + np.sum(previous * normals, axis=1)
            if np.all(denominator > 1e-6):
                offset = (previous + normals) / denominator[:, None]
                gaps = [preferred_clearance_m] if preferred_clearance_m else (0.002, 0.0015, 0.001, 0.0005, 0.00025)
                for clearance in gaps:
                    contour = hole + clearance * offset
                    reason = None
                    if not all(inside(p, outer) for p in contour) or contacts(contour, outer):
                        reason = 'outer_boundary'
                    elif not all(inside(p, contour) for p in hole) or contacts(contour, hole):
                        reason = 'does_not_enclose_hole'
                    elif any(
                        contacts(contour, o) or any(inside(p, contour) for p in o) or inside(contour[0], o)
                        for o in obstacles
                    ):
                        reason = 'other_feature'
                    if reason:
                        attempts.append(dict(shape='contour', clearance=clearance, rejected=reason))
                        continue
                    try:
                        q = annulus_quality(contour, hole)
                    except ValueError as error:
                        if not str(error).startswith('CDT created ambiguous'):
                            raise
                        attempts.append(
                            dict(shape='contour', clearance=clearance, rejected='invalid_contour')
                        )
                        continue
                    if not math.isfinite(q):
                        attempts.append(
                            dict(shape='contour', clearance=clearance, rejected='annulus_topology')
                        )
                        continue
                    attempts.append(dict(shape='contour', clearance=clearance, q=q))
                    if q <= 20:
                        return contour, attempts
    return None, attempts


# Upper bound on shared rim vertices held at source positions in one candidate.
MAX_SHARED_RIM_PINS = 256


def select_rim_samples(ids, theta, count, span, full, required=()):
    """Choose distinct rim vertices in order with minimum angular error.

    Every vertex in ``required`` must be selected (a rim shared with a
    neighbouring bend); a mapping that cannot keep them all is a conflict.
    """
    ordered = sorted(ids, key=lambda i: (theta[i], i))
    m = len(ordered)
    must = {j for j, vi in enumerate(ordered) if vi in required}
    if len(must) != len(set(required)):
        raise GeometricConflict('Required rim sample is not on this rim')
    if count > m:
        raise GeometricConflict('Too few independent rim samples')
    targets = [span * k / (count if full else count - 1) for k in range(count)]
    costs = [float('inf')] * m
    costs[0] = 0.0
    parents = []
    for k in range(1, count):
        next_costs = [float('inf')] * m
        previous = [-1] * m
        best = float('inf')
        best_index = -1
        for j in range(k, m - (count - k) + 1):
            i = j - 1
            # A transition from before a required sample would skip it.
            if i in must or costs[i] < best:
                best = costs[i]
                best_index = i
            distance = abs(theta[ordered[j]] - targets[k])
            if full:
                distance = min(distance, 2 * math.pi - distance)
            next_costs[j] = best + distance * distance
            previous[j] = best_index
        costs = next_costs
        parents.append(previous)
    first_end = max([count - 1, *must])
    end = min(range(first_end, m), key=lambda j: (costs[j], j)) if full else m - 1
    if not math.isfinite(costs[end]):
        raise GeometricConflict('No ordered rim sample mapping')
    selected = [end]
    for previous in reversed(parents):
        selected.append(previous[selected[-1]])
    return [ordered[j] for j in reversed(selected)]


def rim_aliases(ids, row, theta, full):
    """Map each source sample to an ordered retained sample, keeping anchors fixed."""
    selected = set(row)
    aliases = {}
    for vi in ids:
        if vi in selected:
            aliases[vi] = vi
            continue

        def distance(k):
            delta = abs(theta[vi] - theta[row[k]])
            return min(delta, 2 * math.pi - delta) if full else delta

        aliases[vi] = row[min(range(len(row)), key=lambda k: (distance(k), k))]
    return aliases


def reconstruct(
    snapshot,
    features,
    operations=None,
    protection=None,
    preserve_curve_segmentation=False,
    preferred_clearance_m=0.0,
    locked_faces=(),
    clearance_policy='fixed',
    shared_rim_pins=frozenset(),
    _shared_rim_round=0,
):
    """Build one candidate mesh from the immutable snapshot and feature decisions.

    Phases (each marked by a ``# --- Phase`` comment below):
      1. Setup: ownership sets; disabled/skipped/protected faces are locked.
      2. Cylinders: resample every REBUILD feature's rims analytically and
         record which source vertices are kept, moved (``changed``) or aliased.
      3. Dependencies: locked regions absorb neighbours whose vertices would
         move; any overlap with a rebuilt feature is a GeometricConflict.
      4. Planar regions: contract each touched flat patch onto the kept rim
         samples, plan hole supports (perimeter loops / direct joins) and
         re-tessellate with constrained Delaunay triangulation.
      5. Cylinder surfaces and locked faces are emitted.
      6. Finalize: compact vertices, map sharp edges and perimeters, verify
         locked faces, non-manifold preservation and closed topology.

    Every geometric refusal raises GeometricConflict so recovery can retry
    with fewer features. The result is a plain dict (candidate.json).

    Two bends that disagree about a shared rim vertex (different analytic
    targets, aliases, or keep/delete) do not abort the whole selection. The
    bends sharing that rim first get one common segment count; vertices that
    still disagree are then pinned at their source position in every rim that
    contains them (a rim that cannot hold its pins gets more segments).
    The candidate is rebuilt each time. Full validation still decides.
    """
    from .operations import normalize

    # --- Phase 1: setup and ownership

    operations = normalize(operations)
    if clearance_policy not in ('fixed', 'shrink'):
        raise ValueError('Clearance policy must be fixed or shrink')
    if not math.isfinite(preferred_clearance_m) or preferred_clearance_m < 0:
        raise ValueError('Preferred clearance must be a finite non-negative distance')
    V = np.array(snapshot['vertices'], dtype=float)
    F = snapshot['faces']
    vertices = V.tolist()
    normals = face_normals(V, F)
    ef, adj = adjacency(F)
    keep = np.ones(len(V), dtype=bool)
    changed = set()
    grids = {}
    fullrings = {}
    claimed = set()
    rim_alias = {}
    rail_points = {}
    protected_faces = {
        fi
        for feature in features
        if feature.get('decision', 'REBUILD') != 'REBUILD'
        for fi in feature['faces']
    }
    if protection is not None:
        protected_faces.update(protection['faces'])
    # User-protected faces stay exactly as authored (see protected.py).
    locked_faces = set(locked_faces)
    protected_faces.update(locked_faces)
    perimeter_only = [feature for feature in features if feature.get('decision') == 'PERIMETER_ONLY']
    perimeter_vertices = set()
    review_features = [
        dict(
            id=feature['id'],
            category=feature['category'],
            group='CAD_Skipped',
            reason=feature.get('skip_reason', 'This feature could not be reconstructed safely'),
            source_vertices=feature['vertices'],
        )
        for feature in features
        if feature.get('decision') == 'SKIP'
    ]
    if protection is not None:
        review_features.append(
            dict(
                id=None,
                category='source_nonmanifold',
                group='CAD_Skipped',
                reason='Original non-manifold junction preserved unchanged',
                source_vertices=protection['vertices'],
                source_faces=protection['faces'],
            )
        )
    # --- Phase 2: analytic cylinder rims
    # A rim shared with a preserved (skipped, disabled or protected) region
    # keeps those vertices exactly, like a rim shared with another bend.
    pins = frozenset(shared_rim_pins) | {vi for fi in protected_faces for vi in F[fi]}
    rim_conflicts = {}
    rim_owners = {}
    rim_capacity = {}
    CY = [c for c in features if c.get('decision', 'REBUILD') == 'REBUILD']
    from .dimensions import synchronize, check_dimensions

    phases = synchronize(features)
    original_rows = {}
    for cy in CY:
        if claimed.intersection(cy['faces']):
            raise ValueError('Overlapping cylinder ownership')
        claimed.update(cy['faces'])
        if cy.get('shared_profile'):
            keep[cy['shared_profile']['drop']] = False
            continue
        frame = np.array(cy['frame'])
        origin = np.array(cy['origin'])
        p = (V - origin) @ frame.T
        c = np.array(cy['center'])
        n = cy['segments']
        boundary = sorted({i for e in cy['boundary'] for i in e})
        rows = []
        chosen = set()
        rim_vertices = set()
        avoided_move = 0.0
        pinned_move = 0.0
        rims, skew_intervals = _cylinder_rim_data(cy, p)
        sampling = []
        for ids, end_normal, end_d in rims:
            for vi in ids:
                rim_owners.setdefault(vi, set()).add(cy['id'])
            theta = {
                i: float((math.atan2(p[i, 1] - c[1], p[i, 0] - c[0]) - cy['start']) % (2 * math.pi))
                for i in ids
            }
            theta = {i: 0.0 if abs(a - 2 * math.pi) < 1e-4 else a for i, a in theta.items()}
            # Skew side cuts give the two end chains different angular ranges.
            # Sample each measured range rather than extending both to the
            # fitted cylinder's full interval (which moves points past a cut).
            start_angle = min(theta.values()) if skew_intervals else 0.0
            end_span = max(theta.values()) - start_angle if skew_intervals else cy['span']
            sample_theta = {i: a - start_angle for i, a in theta.items()}
            sampling.append((ids, end_normal, end_d, theta, start_angle, end_span, sample_theta))
        if cy.get('protect_bore'):
            original_rows[cy['id']] = [sorted(ids, key=theta.get) for ids, _, _, theta, *_ in sampling]
        capacity = min(len(ids) for ids, *_ in sampling) - (0 if cy['full'] else 1)
        rim_capacity[cy['id']] = capacity
        while True:
            try:
                planned = [
                    select_rim_samples(ids, sample_theta, n if cy['full'] else n + 1, end_span, cy['full'],
                                       required=pins.intersection(ids))
                    for ids, _, _, _, _, end_span, sample_theta in sampling
                ]
                break
            except GeometricConflict:
                # Pinned shared samples need room: add segments up to the source.
                if n >= capacity or not any(pins.intersection(ids) for ids, *_ in sampling):
                    raise
                n += 1
        cy['segments'] = n
        for (ids, end_normal, end_d, theta, start_angle, end_span, sample_theta), row in zip(sampling, planned):
            rim_vertices.update(ids)
            preserve_samples = len(row) == len(ids)
            for k, vi in enumerate(row):
                angle = start_angle + end_span * k / n
                if cy['full'] or k not in (0, n):
                    a = cy['start'] + angle + phases.get(cy['id'], 0.)
                    xy = c + cy['radius'] * np.array([math.cos(a), math.sin(a)])
                    if end_normal is None:
                        ordered = sorted(ids, key=lambda i: theta[i])
                        z = float(np.interp(angle, [theta[i] for i in ordered], p[ordered, 2]))
                    else:
                        z = (end_d - end_normal[:2] @ xy) / end_normal[2]
                    target = np.array([*xy, z]) @ frame + origin
                    if vi in pins:
                        # Checked first: a pin over the limit needs review in either mode.
                        pinned_move = max(pinned_move, float(np.linalg.norm(target - V[vi])))
                    elif preserve_samples:
                        avoided_move = max(avoided_move, float(np.linalg.norm(target - V[vi])))
                    elif vi in changed and np.linalg.norm(np.array(vertices[vi]) - target) > 1e-6:
                        rim_conflicts.setdefault(vi, 'Conflicting shared analytic endpoint')
                    else:
                        vertices[vi] = target.tolist()
                        changed.add(vi)
                chosen.add(vi)
            rows.append(row)
            # The same rim also bounds nonplanar transition surfaces. Those
            # surfaces need a consistent edge contraction, not deleted corners.
            for vi, replacement in rim_aliases(ids, row, theta, cy['full']).items():
                if vi in rim_alias and rim_alias[vi] != replacement:
                    rim_conflicts.setdefault(vi, 'Conflicting shared transition rim mapping')
                    continue
                rim_alias[vi] = replacement
            if cy['full']:
                fullrings[frozenset(ids)] = (cy, row)
        # Intermediate rail vertices may connect long adjacent flat surfaces.
        # Keep their measured contour instead of contracting it to the caps.
        # A vertex may be a neighboring cylinder's rim and this cylinder's
        # intermediate axial rail. Only this strip's rims classify its rails.
        rails = [i for i in boundary if i not in rim_vertices and i not in chosen]
        rail_points[cy['id']] = rails
        chosen.update(rails)
        for vi in cy['vertices']:
            if vi not in chosen:
                keep[vi] = False
        grids[cy['id']] = rows
        if avoided_move > max(0.001, 0.05 * cy['radius']):
            review_features.append(
                dict(
                    id=cy['id'],
                    category=cy['category'],
                    group='CAD_Review_Constrained',
                    reason='Original uneven rim samples retained to avoid large displacement',
                    avoided_displacement_m=avoided_move,
                    source_vertices=cy['vertices'],
                )
            )
        if pinned_move > max(0.001, 0.05 * cy['radius']):
            review_features.append(
                dict(
                    id=cy['id'],
                    category=cy['category'],
                    group='CAD_Review_Constrained',
                    reason='Shared rim vertex kept at its source position for a neighbouring bend',
                    avoided_displacement_m=pinned_move,
                    source_vertices=cy['vertices'],
                    # Unlike retained original samples, a pin distorts the
                    # analytic sampling of this bend: the result needs review.
                    requires_review=True,
                )
            )
    retained = {i for rows in grids.values() for row in rows for i in row}
    conflicting = {i for i in retained if not keep[i]}
    if rim_conflicts or conflicting:
        for vi in sorted(conflicting):
            rim_conflicts.setdefault(vi, 'Shared retained/deleted vertex conflict')
        restart = None
        if _shared_rim_round == 0:
            # Bends meeting on one rim (a mitred corner) sample it alike only
            # with one segment count: use the largest of each touching group.
            by_id = {cy['id']: cy for cy in CY}
            groups = []
            for vi in sorted(rim_conflicts):
                owners = set(rim_owners.get(vi, ()))
                for group in [g for g in groups if g & owners]:
                    owners |= group
                    groups.remove(group)
                groups.append(owners)
            raised = False
            for group in groups:
                count = max(by_id[i]['segments'] for i in group)
                for i in group:
                    target = min(count, rim_capacity.get(i, count))
                    if by_id[i]['segments'] < target:
                        by_id[i]['segments'] = target
                        raised = True
            if raised:
                restart = frozenset(shared_rim_pins)
        if restart is None:
            fresh = set(rim_conflicts) - pins
            # Only conflict pins count; preserved-region vertices are free.
            if fresh and len(shared_rim_pins) + len(fresh) <= MAX_SHARED_RIM_PINS:
                restart = frozenset(shared_rim_pins) | fresh
        if restart is not None:
            return reconstruct(
                snapshot, features, operations, protection, preserve_curve_segmentation,
                preferred_clearance_m, locked_faces, clearance_policy,
                shared_rim_pins=restart, _shared_rim_round=_shared_rim_round + 1,
            )
        if not conflicting:
            raise GeometricConflict(rim_conflicts[min(rim_conflicts)])
    if conflicting:
        raise GeometricConflict(
            'Shared retained/deleted vertex conflict: '
            f'vertices={sorted(conflicting)}, features='
            + str([cy['id'] for cy in CY if conflicting.intersection(cy['vertices'])])
        )
    changed.update(np.flatnonzero(~keep).tolist())
    for cy in CY:
        if cy.get('shared_profile'):
            if changed.intersection(cy['vertices']) != set(cy['shared_profile']['drop']):
                raise GeometricConflict('Shared strip conflicts with a neighbouring trim')
            local = (V - cy['origin']) @ np.asarray(cy['frame']).T
            rims, _ = _cylinder_rim_data(cy, local)
            counts = [sum(bool(keep[i]) for i in ids) - 1 for ids, _, _ in rims]
            cy['segments'] = min(counts)
            cy['shared_profile'] = dict(cy['shared_profile'], segments=cy['segments'], rim_segments=counts)
    # --- Phase 3: locked dependencies
    skipped = [feature for feature in features if feature.get('decision') == 'SKIP']
    if locked_faces:
        # User-protected faces only require their own vertices to stay; the
        # surrounding sheet may be re-tessellated around them. Features that
        # touch them are already forced to SKIP (protected.mark_features).
        locked_vertices = {vi for fi in locked_faces for vi in F[fi]}
        if changed.intersection(locked_vertices) or claimed.intersection(locked_faces):
            raise GeometricConflict('Protected dependency conflicts with selected feature')
    if skipped:
        # A preserved (skipped/disabled) feature keeps its own faces and every
        # one of their vertices; surrounding flat areas may be re-tessellated
        # around it. Moving or removing any of its vertices is a conflict. The
        # final per-face check below and full validation still apply.
        for feature in skipped:
            region = set(feature['faces'])
            if changed.intersection(feature['vertices']) or changed.intersection(
                vi for fi in region for vi in F[fi]
            ):
                raise GeometricConflict('Protected dependency conflicts with selected feature')
            protected_faces.update(region)
            for item in review_features:
                if item['id'] == feature['id'] and item['group'] == 'CAD_Skipped':
                    item['source_vertices'] = sorted({vi for fi in region for vi in F[fi]})
                    item['source_faces'] = sorted(region)
        if claimed.intersection(protected_faces):
            raise GeometricConflict('Protected dependency conflicts with selected feature')
    dimension_checks = check_dimensions(features, grids, V, vertices, original_rows)
    for cy in perimeter_only:
        frame = np.array(cy['frame'])
        p = (V - cy['origin']) @ frame.T
        for ids, _, _ in cylinder_rims(cy, p):
            fullrings[frozenset(ids)] = (cy, list(ids))
            perimeter_vertices.update(ids)
    claimed.update(protected_faces)
    # Shared strips only contract interior cross-sections. Merely touching
    # their unchanged outer trim cannot turn a cutout into a hole support.
    incident_cylinders = [cy for cy in CY if not cy.get('shared_profile')]
    # --- Phase 4: planar regions, hole supports and re-tessellation
    groups = planar_regions(V, F, normals, adj, claimed, stable_seeds=True)
    # Even at zero reduction an unchanged slot still needs its requested
    # support. Only wake an otherwise untouched patch with an inner boundary.
    supported = {vi for cy in incident_cylinders
                 if operations['perimeter_loops'] and cy['category'] in {'concave_arc', 'circular_hole'}
                 for vi in cy['vertices']}
    corners = np.array(snapshot['normals'])
    off = np.cumsum([0] + [len(f) for f in F])
    outfaces = []
    outnormals = []
    roles = []
    tags = []
    materials = []
    patches = []
    perimeters = []
    promoted = []  # output faces of untouched planes offered for n-gon cleanup
    transitions = []
    split_edges = {}

    def add(ids, ns, role, tag, mat=0):
        if len(set(ids)) != len(ids) or len(ids) < 3:
            raise GeometricConflict('Degenerate face')
        outfaces.append(list(map(int, ids)))
        outnormals.append(np.asarray(ns).tolist())
        roles.append(role)
        tags.append(tag)
        materials.append(int(mat))

    def point(p):
        vertices.append(np.asarray(p).tolist())
        return len(vertices) - 1

    modified = changed | perimeter_vertices
    for gid, fs in enumerate(groups):
        touched = any(modified.intersection(F[fi]) for fi in fs)
        if not touched and supported and any(supported.intersection(F[fi]) for fi in fs):
            try:
                boundaries = loops([F[i] for i in fs])
            except GeometricConflict:
                # A non-simple patch outside the edit can remain untouched.
                boundaries = []
            if len(boundaries) > 1:
                def loop_area(ring):
                    points = V[ring] - V[ring[0]]
                    return np.linalg.norm(np.cross(points, np.roll(points, -1, axis=0)).sum(0))

                outside_ring = max(boundaries, key=loop_area)
                touched = any(supported.intersection(r) for r in boundaries if r is not outside_ring)
        if not touched:
            # Regions untouched by reconstruction are not automatically eligible for dissolve.
            old_roles = snapshot.get('cad_roles') or []
            protected_roles = {'PERIMETER_RING', 'PERIMETER_STRAIGHT', 'DETAIL_REBUILT', 'LOCKED_FEATURE'}
            # Same rule with or without preserved segmentation: an untouched plane
            # beside a rebuilt bend still becomes an n-gon for manual editing.
            safe_background = (
                operations['background_cleanup']
                and len({snapshot['materials'][fi] for fi in fs}) == 1
                and not any(fi < len(old_roles) and old_roles[fi] in protected_roles for fi in fs)
            )
            role = 'BACKGROUND_PLANE' if safe_background else 'PROTECTED_OTHER'
            if role == 'BACKGROUND_PLANE':
                promoted.append(range(len(outfaces), len(outfaces) + len(fs)))
            for fi in fs:
                source_role = old_roles[fi] if old_roles and not preserve_curve_segmentation else role
                add(F[fi], corners[off[fi] : off[fi + 1]], source_role, 'retained', snapshot['materials'][fi])
            continue
        normal = normals[fs[0]]
        origin = V[F[fs[0]][0]]
        frame = basis(normal)
        if len({snapshot['materials'][fi] for fi in fs}) != 1:
            raise GeometricConflict('Material boundary in planar patch')
        if any(np.min(corners[off[fi] : off[fi + 1]] @ normal) < math.cos(math.radians(0.1)) for fi in fs):
            raise GeometricConflict('Shading boundary in planar patch')
        ids = sorted({i for fi in fs for i in F[fi]})
        attached = [cy for cy in incident_cylinders if set(ids) & set(cy['vertices'])]
        boundary_loops = loops([F[i] for i in fs])
        collapsed_boundary = any(sum(bool(keep[i]) for i in ring) < 3 for ring in boundary_loops)
        if (
            attached
            and all(keep[i] or i in rim_alias for i in ids)
            and (
                collapsed_boundary
                or not any(
                    abs(normal @ np.array(cy['frame'])[2]) >= math.cos(math.radians(0.1)) for cy in attached
                )
            )
        ):
            new_faces = []
            collapsed = []
            for fi in fs:
                mapped = [rim_alias.get(i, i) for i in F[fi]]
                if any(not keep[i] for i in mapped):
                    raise GeometricConflict('Unmapped nonplanar transition vertex')
                unique = []
                ns = []
                for k, vi in enumerate(mapped):
                    if not unique or vi != unique[-1]:
                        unique.append(vi)
                        ns.append(corners[off[fi] + k])
                if len(unique) > 1 and unique[-1] == unique[0]:
                    unique.pop()
                    ns.pop()
                if len(unique) < 3:
                    collapsed.append(fi)
                    continue
                if len(set(unique)) != len(unique):
                    raise GeometricConflict('Transition contraction creates a self-touching face')
                p = np.array([vertices[i] for i in unique])
                cr = np.cross(p[1:-1] - p[0], p[2:] - p[0]).sum(0)
                if np.linalg.norm(cr) < 2e-16:
                    # A measured corner can contract a triangular transition
                    # onto an exact line with a still-needed middle vertex.
                    # Sew that vertex into the opposite edge; merely dropping
                    # the triangle would introduce a T-junction. Never use this
                    # for a tiny nonzero face or an unmeasured transition.
                    if (
                        len(unique) != 3
                        or np.any(cr != 0.0)
                        or not any(cy.get('measured_axis') for cy in attached)
                    ):
                        raise GeometricConflict('Transition contraction creates a zero-area face')
                    axis = int(np.argmax(np.ptp(p, axis=0)))
                    ordered = sorted(unique, key=lambda i: vertices[i][axis])
                    a, middle, b = ordered
                    if not vertices[a][axis] < vertices[middle][axis] < vertices[b][axis]:
                        raise GeometricConflict('Transition contraction creates coincident vertices')
                    prior = split_edges.get((a, b), [a, b])
                    chain = sorted(set(prior + ordered), key=lambda i: vertices[i][axis])
                    split_edges[a, b] = chain
                    split_edges[b, a] = chain[::-1]
                    collapsed.append(fi)
                    continue
                if cr @ normals[fi] <= 0:
                    raise GeometricConflict('Transition contraction flips a face')
                add(unique, ns, 'DETAIL_REBUILT', 'transition_' + str(gid), snapshot['materials'][fi])
                new_faces.append(len(outfaces) - 1)
            transitions.append(dict(patch=gid, old_faces=fs, new_faces=new_faces, contracted_faces=collapsed))
            continue
        if max(abs((V[ids] - origin) @ normal)) > 1e-6:
            raise GeometricConflict('Unsupported nonplanar incident patch')
        support_uv = {}

        def uv(i):
            if i in support_uv:
                return support_uv[i]
            return ((np.array(vertices[i]) - origin) @ frame.T)[:2]

        def area(ring):
            return sum(orient(np.zeros(2), uv(a), uv(b)) for a, b in zip(ring, ring[1:] + ring[:1])) / 2

        oldloops = boundary_loops
        newloops = []
        for ring in oldloops:
            mapped = []
            for i in ring:
                vi = rim_alias.get(i, i)
                if keep[vi] and (not mapped or mapped[-1] != vi):
                    mapped.append(vi)
            if len(mapped) > 1 and mapped[-1] == mapped[0]:
                mapped.pop()
            # Contract a backtracking spike created when both sides of a
            # short source contour collapse to the same retained rim sample.
            while len(mapped) >= 3:
                spike = next(
                    (k for k in range(len(mapped)) if mapped[k - 1] == mapped[(k + 1) % len(mapped)]), None
                )
                if spike is None:
                    break
                mapped = mapped[spike - 1 :] + mapped[: spike - 1] if spike else mapped[-1:] + mapped[:-1]
                mapped = mapped[2:]
            if len(set(mapped)) != len(mapped):
                raise GeometricConflict('Planar boundary contraction creates a self-touching contour')
            newloops.append(mapped)
        if any(len(ring) < 3 for ring in newloops):
            raise GeometricConflict('Collapsed incident patch')
        # Identify the outer boundary before rim contraction changes loop area.
        order = sorted(range(len(oldloops)), key=lambda k: -abs(area(oldloops[k])))
        oldloops = [oldloops[k] for k in order]
        newloops = [newloops[k] for k in order]
        outer = np.array([uv(i) for i in newloops[0]])
        outside = [newloops[0]]
        annuli = []
        squares = []
        layouts = []
        # Plan larger features first, reserving enough clearance for a minimum
        # square of every still-unplanned circular neighbour in any orientation.
        hole_pairs = sorted(zip(oldloops[1:], newloops[1:]), key=lambda pair: -abs(area(pair[1])))
        processed = set()
        for old, ring in hole_pairs:
            entry = fullrings.get(frozenset(old))
            affected = bool(entry) or any(set(old) & set(cy['vertices']) for cy in incident_cylinders)
            if not affected:
                outside.append(ring)
                continue
            hole = np.array([uv(i) for i in ring])
            obstacles = []
            actual_obstacles = []
            # Openings that still need a loop of their own.
            waiting = []
            for other_old, other_ring in hole_pairs:
                if other_ring is ring:
                    continue
                xy = np.array([uv(i) for i in other_ring])
                other_entry = fullrings.get(frozenset(other_old))
                actual_obstacles.append(xy)
                if frozenset(other_old) not in processed and (
                        other_entry or any(set(other_old) & set(cy['vertices']) for cy in incident_cylinders)):
                    waiting.append(xy)
                if (operations['perimeter_loops'] and other_entry
                        and other_entry[0]['category'] == 'circular_hole'
                        and frozenset(other_old) not in processed):
                    reserve = math.sqrt(2) * (other_entry[0]['radius'] + 0.00025) / math.cos(math.pi / 32)
                    angles = np.arange(32) * 2 * math.pi / 32
                    xy = xy.mean(0) + reserve * np.column_stack((np.cos(angles), np.sin(angles)))
                obstacles.append(xy)
            obstacles += squares
            actual_obstacles += squares
            radius = entry[0]['radius'] if entry and entry[0]['category'] == 'circular_hole' else None
            center = None
            if radius is not None:
                cy = entry[0]
                cp = (
                    np.array(
                        [
                            *cy['center'],
                            np.mean([(V[i] - cy['origin']) @ np.array(cy['frame'])[2] for i in old]),
                        ]
                    )
                    @ np.array(cy['frame'])
                    + cy['origin']
                )
                center = ((cp - origin) @ frame.T)[:2]
            # Auto only: shorten the obstructed sides before the whole loop.
            local_loop = operations['perimeter_loops'] and preferred_clearance_m and clearance_policy == 'shrink'
            shape = None
            if not operations['perimeter_loops']:
                sq, attempts = None, []
            elif radius is None:
                from .contours import classify
                from .sparse_perimeter import choose as choose_sparse, choose_local

                # Prefer the exact gap. Auto may reduce it locally, keeping
                # straight walls untouched and the support aligned throughout.
                # With no explicit distance, use a fraction of the narrow
                # dimension in the cutout's own axes.
                shape = classify(hole)
                axis = shape['axis']
                if axis is None:
                    edges = np.roll(hole, -1, axis=0) - hole
                    axis = edges[np.linalg.norm(edges, axis=1).argmax()]
                    axis = axis / max(np.linalg.norm(axis), 1e-12)
                width = min(np.ptp(hole @ axis), np.ptp(hole @ [-axis[1], axis[0]]))
                gap = preferred_clearance_m or float(width / 8)
                gaps = [gap]
                if not preferred_clearance_m or clearance_policy == 'shrink':
                    gaps.extend(gap * scale for scale in (.9, .8, .7, .6, .5, .375, .25, .125))
                sq, attempts = None, []
                for distance in gaps:
                    sparse = choose_sparse(hole, outer, actual_obstacles, distance, shape)
                    if sparse is not None:
                        sq, trial = sparse
                    else:
                        sq, trial = choose_perimeter(hole, outer, actual_obstacles,
                                                     preferred_clearance_m=distance)
                    attempts.extend(trial)
                    if sq is not None:
                        break
                if local_loop and (sq is None or distance < gap):
                    # Never sacrifice the closest side of a feasible uniform
                    # support to gain more space on the opposite side.
                    from .sparse_perimeter import minimum_gap
                    local = choose_local(hole, outer, actual_obstacles, gap, waiting)
                    if local and (sq is None or minimum_gap(local[0], hole) >= minimum_gap(sq, hole) - 1e-9):
                        sq, trial = local
                        attempts.extend(trial)
            else:
                sq, attempts = choose_perimeter(hole, outer, obstacles, radius, center, preferred_clearance_m)
            if sq is None and radius is not None and operations['perimeter_loops']:
                # Future squares are a planning reservation, not existing
                # geometry. Retry against real contours and already-built
                # rings; later openings can adapt their own support layout.
                sq, actual_attempts = choose_perimeter(
                    hole, outer, actual_obstacles, radius, center, preferred_clearance_m
                )
                attempts += actual_attempts
            if sq is None and radius is not None and local_loop:
                from .sparse_perimeter import choose_local

                local = choose_local(hole, outer, actual_obstacles, preferred_clearance_m, waiting, circular=True)
                # Auto only: a requested clearance that does not fit is
                # reduced step by step (largest first) before falling back to
                # a direct join. Every candidate keeps all placement and
                # quality checks; the actual clearance is reported.
                smaller = [s for s in automatic_support_sizes(radius) if s < radius + preferred_clearance_m]
                smaller.sort(reverse=True)
                for size in smaller:
                    sq, shrink_attempts = choose_perimeter(
                        hole, outer, actual_obstacles, radius, center, sizes_override=[size]
                    )
                    attempts += shrink_attempts
                    if sq is not None:
                        break
                if local and (sq is None or local[1][-1]['clearance'] >= size - radius - 1e-9):
                    sq, trial = local
                    trial[-1]['size'] = radius + trial[-1]['clearance']
                    attempts += trial
            if sq is None:
                outside_vertices = sum(not inside(x, outer) for x in hole)
                touches_outer = contacts(hole, outer)
                clear_outer = not outside_vertices and not touches_outer
                clear_obstacles = not any(
                    contacts(hole, o) or any(inside(x, hole) for x in o) or inside(hole[0], o)
                    for o in actual_obstacles
                )
                if not clear_outer or not clear_obstacles:
                    source_outer = np.array([uv(i) for i in oldloops[0]])
                    source_hole = np.array([uv(i) for i in old])
                    source_outside = sum(not inside(x, source_outer) for x in source_hole)
                    hole_center = np.mean(V[old], axis=0).round(5).tolist()
                    loop_areas = [round(area(loop), 8) for loop in oldloops]
                    outer_remapped = sum(rim_alias.get(i, i) != i for i in oldloops[0])
                    outer_removed = sum(not keep[i] for i in oldloops[0])
                    loop_lengths = [(len(a), len(b)) for a, b in zip(oldloops, newloops)]
                    message = (
                        f'UNRESOLVED_PERIMETER: patch={gid}, radius={radius}, '
                        f'outer_clear={clear_outer}, outside_vertices={outside_vertices}, '
                        f'source_outside_vertices={source_outside}, '
                        f'hole_center_local={hole_center}, loop_areas={loop_areas}, '
                        f'loop_lengths={loop_lengths}, outer_remapped={outer_remapped}, outer_removed={outer_removed}, '
                        f'touches_outer={touches_outer}, obstacles_clear={clear_obstacles}, '
                        f'attempts={len(attempts)}, last={attempts[-1] if attempts else None}'
                    )
                    raise GeometricConflict(message)
                outside.append(ring)
                perimeters.append(
                    dict(
                        patch=gid,
                        ids=[],
                        hole=ring,
                        attempts=attempts,
                        kind='circular' if radius is not None else 'compound',
                        layout='direct_join',
                        strips=[],
                        feature_id=entry[0]['id'] if entry else None,
                    )
                )
                processed.add(frozenset(old))
                continue
            square = [point(origin + x[0] * frame[0] + x[1] * frame[1]) for x in sq]
            # Tessellate generated supports in their original plane coordinates.
            # A 2D -> world -> 2D round trip bends a straight side by roundoff,
            # allowing CDT to emit a spurious near-zero triangle on that side.
            support_uv.update(zip(square, sq))
            outside.append(square)
            annuli.append((square, ring))
            squares.append(sq)
            layout = attempts[-1] if attempts[-1].get('strips') else None
            gap = attempts[-1]['size'] - radius if radius is not None else attempts[-1]['clearance']
            layouts.append(layout)
            ids_all = square + ring
            perimeters.append(
                dict(
                    patch=gid,
                    ids=square,
                    feature_id=entry[0]['id'] if entry else None,
                    hole=ring,
                    attempts=attempts,
                    kind='circular' if radius is not None else 'compound',
                    support_shape=attempts[-1].get('shape', 'square'),
                    clearance_m=gap,
                    **(
                        dict(requested_clearance_m=preferred_clearance_m)
                        if preferred_clearance_m and gap < preferred_clearance_m - 1e-12
                        else {}
                    ),
                    **{key: attempts[-1][key] for key in ('local', 'edge_clearances_m') if key in attempts[-1]},
                    **(dict(contour=contour_summary(shape)) if shape is not None else {}),
                    layout=layout['layout'] if layout else 'triangulated',
                    strips=[[ids_all[i] for i in f] for f in layout['strips']] if layout else [],
                )
            )
            processed.add(frozenset(old))

        def tess(boundaries, role, tag):
            rings = [np.array([uv(i) for i in ring]) for ring in boundaries]
            points, tri = tessellation(rings)
            index = [i for ring in boundaries for i in ring]
            added = []
            for face in tri:
                out = [index[i] for i in face]
                if orient(*points[face]) < 0:
                    out.reverse()
                add(out, [normal] * 3, role, tag, snapshot['materials'][fs[0]])
                added.append(len(outfaces) - 1)
            expected = abs(area(boundaries[0])) - sum(abs(area(r)) for r in boundaries[1:])
            actual = sum(abs(orient(*points[f])) / 2 for f in tri)
            if abs(actual - expected) > max(1e-10, expected * 1e-7):
                raise GeometricConflict('Planar coverage mismatch')
            return added

        # A cap touching several cylinders is a rebuilt detail, not background.
        attached = [cy for cy in incident_cylinders if set(ids) & set(cy['vertices'])]
        direct_join = any(p['patch'] == gid and p.get('layout') == 'direct_join' for p in perimeters)
        cap = (
            bool(attached)
            and not annuli
            and not direct_join
            and all(abs(normal @ np.array(cy['frame'])[2]) > 0.999 for cy in attached)
            and len(ids) < 200
        )
        role = 'DETAIL_REBUILT' if cap else 'BACKGROUND_PLANE'
        new = tess(outside, role, 'plane_' + str(gid))
        for ai, (square, ring) in enumerate(annuli):
            layout = layouts[ai]
            tag = f'annulus_{gid}_{ai}'
            if layout is None:
                tess([square, ring], 'PERIMETER_RING', tag)
            else:
                ids_all = square + ring
                for f in layout['strips']:
                    ids_strip = [ids_all[i] for i in f]
                    add(
                        ids_strip,
                        [normal] * len(ids_strip),
                        'PERIMETER_STRAIGHT',
                        tag,
                        snapshot['materials'][fs[0]],
                    )
                for f in layout['corner_regions']:
                    tess([[ids_all[i] for i in f]], 'PERIMETER_RING', tag)
        patches.append(dict(id=gid, old_faces=fs, new_faces=new, role=role))
    # --- Phase 5: cylinder surfaces and locked faces
    for cy in CY:
        if cy.get('shared_profile'):
            from .shared_profiles import strip_faces

            for ids, ns in strip_faces(cy, V, F, keep, tessellation):
                add(ids, ns, 'DETAIL_REBUILT', 'cylinder_' + str(cy['id']),
                    snapshot['materials'][cy['faces'][0]])
            continue
        rows = grids[cy['id']]
        frame = np.array(cy['frame'])
        origin = np.array(cy['origin'])
        c = np.array(cy['center'])
        rail_graph = {}
        for a, b in cy['boundary']:
            a = rim_alias.get(a, a)
            b = rim_alias.get(b, b)
            if a == b:
                continue
            rail_graph.setdefault(a, set()).add(b)
            rail_graph.setdefault(b, set()).add(a)
        for k in range(cy['segments']):
            j = (k + 1) % len(rows[0])
            ids = [rows[0][k], rows[0][j], rows[1][j], rows[1][k]]
            if not cy['full']:
                expanded = []
                for a, b in zip(ids, ids[1:] + ids[:1]):
                    expanded.append(a)
                    if (a, b) not in [
                        (rows[0][0], rows[1][0]),
                        (rows[1][0], rows[0][0]),
                        (rows[0][-1], rows[1][-1]),
                        (rows[1][-1], rows[0][-1]),
                    ]:
                        continue
                    allowed = set(rail_points[cy['id']]) | {a, b}
                    path = [a]
                    previous = None
                    while path[-1] != b:
                        fresh = (rail_graph.get(path[-1], set()) & allowed) - {previous}
                        if len(fresh) != 1:
                            raise GeometricConflict('Branching cylinder end contour: axial rail')
                        nxt = next(iter(fresh))
                        if nxt in path:
                            raise GeometricConflict('Branching cylinder end contour: cyclic axial rail')
                        previous = path[-1]
                        path.append(nxt)
                    expanded.extend(path[1:-1])
                ids = expanded
            p = np.array([vertices[i] for i in ids])
            q = (p - origin) @ frame.T
            radial = np.array([*(q[:, :2].mean(0) - c), 0.0]) @ frame
            if np.cross(p[1] - p[0], p[2] - p[0]) @ radial * cy['sign'] < 0:
                ids.reverse()
            ns = []
            for i in ids:
                pt = (np.array(vertices[i]) - origin) @ frame.T
                nn = np.array([*(pt[:2] - c), 0.0]) @ frame
                ns.append(nn / np.linalg.norm(nn) * cy['sign'])
            if len(ids) > 4:
                # Collinear rail samples are needed by adjacent faces, but
                # Blender's n-gon tessellator can emit zero-area triangles.
                # Use constrained triangulation to retain every boundary edge.
                normal = face_normals(np.array(vertices), [ids])[0]
                local = basis(normal)
                pts = np.array([vertices[i] for i in ids])
                planar = np.max(abs((pts - pts[0]) @ normal)) <= 1e-6
                if planar:
                    chart = ((pts - pts[0]) @ local.T)[:, :2]
                else:
                    # An oblique trimmed rail may have a small measured step.
                    # Unroll the cylinder for a constrained, simple chart.
                    cp = (pts - origin) @ frame.T
                    theta = (np.arctan2(cp[:, 1] - c[1], cp[:, 0] - c[0]) - cy['start']) % (2 * math.pi)
                    theta = np.where(abs(theta - 2 * math.pi) < 1e-4, 0.0, theta)
                    chart = np.column_stack((theta * cy['radius'], cp[:, 2]))
                _, tri = tessellation([chart])
                for face in tri:
                    expected = normal if planar else np.mean([ns[i] for i in face], axis=0)
                    if np.cross(pts[face[1]] - pts[face[0]], pts[face[2]] - pts[face[0]]) @ expected < 0:
                        face = face[::-1]
                    add(
                        [ids[i] for i in face],
                        [ns[i] for i in face],
                        'DETAIL_REBUILT',
                        'cylinder_' + str(cy['id']),
                        snapshot['materials'][cy['faces'][0]],
                    )
            else:
                add(
                    ids,
                    ns,
                    'DETAIL_REBUILT',
                    'cylinder_' + str(cy['id']),
                    snapshot['materials'][cy['faces'][0]],
                )
    for fi in sorted(protected_faces):
        add(
            F[fi],
            corners[off[fi] : off[fi + 1]],
            'LOCKED_FEATURE',
            'retained_feature',
            snapshot['materials'][fi],
        )
    if any(cy.get('shared_profile') for cy in CY):
        from .shared_profiles import blend_seam_normals

        blend_seam_normals(CY, outfaces, outnormals, tags)
    # Propagate annulus edge subdivisions into every incident wall. Explicit
    # constrained triangles avoid T-junctions and collinear n-gon tessellation.
    original_count = len(outfaces)
    omit = set()
    for fi in range(original_count):
        f = outfaces[fi]
        if not any((a, b) in split_edges for a, b in zip(f, f[1:] + f[:1])):
            continue
        if roles[fi] == 'LOCKED_FEATURE':
            raise GeometricConflict('Cannot propagate subdivisions into a protected feature')
        poly = []
        ns = []
        for k, (a, b) in enumerate(zip(f, f[1:] + f[:1])):
            seq = expanded_edge_chain(split_edges, a, b)
            for j, vi in enumerate(seq[:-1]):
                t = j / (len(seq) - 1)
                nn = (1 - t) * np.array(outnormals[fi][k]) + t * np.array(outnormals[fi][(k + 1) % len(f)])
                poly.append(vi)
                ns.append(nn / max(np.linalg.norm(nn), 1e-30))
        pts = np.array([vertices[i] for i in poly])
        normal = face_normals(np.array(vertices), [f])[0]
        frame = basis(normal)
        if np.max(abs((pts - pts[0]) @ normal)) > 1e-6:
            raise GeometricConflict('Cannot propagate a perimeter subdivision into a nonplanar wall')
        _, tri = tessellation([((pts - pts[0]) @ frame.T)[:, :2]])
        for indices in tri:
            out = [poly[i] for i in indices]
            if (
                np.cross(
                    np.array(vertices[out[1]]) - vertices[out[0]],
                    np.array(vertices[out[2]]) - vertices[out[0]],
                )
                @ normal
                < 0
            ):
                indices = indices[::-1]
                out = out[::-1]
            add(out, [ns[i] for i in indices], roles[fi], tags[fi], materials[fi])
        omit.add(fi)
    if omit:
        outfaces = [x for i, x in enumerate(outfaces) if i not in omit]
        outnormals = [x for i, x in enumerate(outnormals) if i not in omit]
        roles = [x for i, x in enumerate(roles) if i not in omit]
        tags = [x for i, x in enumerate(tags) if i not in omit]
        materials = [x for i, x in enumerate(materials) if i not in omit]
        for patch in patches:
            patch['new_faces'] = [i for i, t in enumerate(tags) if t == 'plane_' + str(patch['id'])]
        for patch in transitions:
            patch['new_faces'] = [i for i, t in enumerate(tags) if t == 'transition_' + str(patch['patch'])]
    # An untouched wall that borders a support ring stays protected: the ring
    # validation needs a wall role there, and it is not a plane to merge.
    ring_edges = {frozenset(e) for p in perimeters for e in zip(p['hole'], p['hole'][1:] + p['hole'][:1])}
    for group in promoted:
        if any(frozenset(e) in ring_edges for k in group
               for e in zip(outfaces[k], outfaces[k][1:] + outfaces[k][:1])):
            for k in group:
                if roles[k] == 'BACKGROUND_PLANE':
                    roles[k] = 'PROTECTED_OTHER'
    # --- Phase 6: finalize and verify the candidate
    used = sorted({i for f in outfaces for i in f})
    remap = {i: k for k, i in enumerate(used)}
    checked_ids = {d[key] for d in dimension_checks for key in ('feature', 'partner') if key in d}
    result = dict(
        dimension_checks=dimension_checks,
        dimension_rims={fid: [[remap[i] for i in row] for row in grids[fid]] for fid in checked_ids},
        original_bores=original_rows,
        vertices=[vertices[i] for i in used],
        faces=[[remap[i] for i in f] for f in outfaces],
        normals=outnormals,
        roles=roles,
        tags=tags,
        materials=materials,
        patches=patches,
        perimeters=perimeters,
        transitions=transitions,
        source_to_candidate=[remap.get(i, -1) for i in range(len(V))],
        candidate_to_source=[i if i < len(V) else -1 for i in used],
        review_features=review_features,
    )
    candidate_edges = {
        tuple(sorted((a, b))) for face in result['faces'] for a, b in zip(face, face[1:] + face[:1])
    }
    result['sharp_edges'] = []
    result['lost_sharp_edges'] = []
    for a, b in snapshot.get('sharp_edges', []):
        mapped = (result['source_to_candidate'][a], result['source_to_candidate'][b])
        if min(mapped) < 0 or tuple(sorted(mapped)) not in candidate_edges:
            result['lost_sharp_edges'].append([a, b])
            nearby = sorted({vi for fi in ef.get(tuple(sorted((a, b))), []) for vi in F[fi]})
            review_features.append(
                dict(
                    id=None,
                    group='CAD_Review_SharpEdges',
                    source_vertices=nearby,
                    reason=f'Sharp edge between source vertices {a} and {b} was removed',
                )
            )
            continue
        result['sharp_edges'].append(sorted(mapped))
    if protection is not None:
        result['preserved_nonmanifold_edges'] = [[remap[vi] for vi in edge] for edge in protection['edges']]
    candidate_faces = {tuple(face) for face in result['faces']}
    for fi in protected_faces:
        mapped = [result['source_to_candidate'][vi] for vi in F[fi]]
        if (
            -1 in mapped
            or tuple(mapped) not in candidate_faces
            or any(
                np.linalg.norm(np.array(result['vertices'][mapped[k]]) - V[vi]) > 1e-9
                for k, vi in enumerate(F[fi])
            )
        ):
            raise GeometricConflict(f'Protected feature geometry changed: source face {fi}')
    for p in perimeters:
        p['ids'] = [remap[i] for i in p['ids']]
        p['hole'] = [remap[i] for i in p['hole']]
        p['strips'] = [[remap[i] for i in f] for f in p['strips']]
        if operations['perimeter_loops'] and p.get('layout') == 'direct_join':
            review_features.append(
                dict(
                    id=p.get('feature_id'),
                    group='CAD_Skipped',
                    source_vertices=[],
                    candidate_vertices=p['hole'],
                    reason='A support perimeter would not fit; the hole was joined directly',
                )
            )
    result['topology'] = topology(result['faces'])
    shared = [cy for cy in CY if cy.get('shared_profile')]
    if shared:
        result['shared_profiles'] = [
            dict(id=cy['id'], **cy['shared_profile']) for cy in shared
        ]
    result['hole_deviation_regions'] = [
        {key: cy[key] for key in ('frame', 'origin', 'center', 'radius', 'lo', 'hi', 'hole_deviation_m')}
        for cy in CY
        if cy['category'] == 'circular_hole' and 'hole_deviation_m' in cy
    ]
    invalid = any(result['topology'][k] for k in ['boundary', 'winding', 'duplicates'])
    if protection is None:
        invalid = invalid or bool(result['topology']['nonmanifold'])
    else:
        from .nonmanifold import preservation_errors

        errors = preservation_errors(
            snapshot, result['faces'], result['vertices'], result['source_to_candidate'], protection
        )
        if errors:
            raise GeometricConflict('Protected non-manifold region changed: ' + str(errors[:8]))
    if invalid:
        incidence = Counter(
            tuple(sorted((a, b))) for face in outfaces for a, b in zip(face, face[1:] + face[:1])
        )
        open_edges = sorted(edge for edge, count in incidence.items() if count == 1)
        raise GeometricConflict(
            'Candidate topology failed: '
            + str(result['topology'])
            + '; boundary_source_index_edges='
            + str(open_edges[:32])
        )
    return result
