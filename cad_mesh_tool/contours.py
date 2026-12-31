"""Recognize line/arc contours of planar cutouts; pure 2D numpy, metres.

Recognition is a planning hint. An unrecognized contour returns kind 'unknown'
or 'polygon' and callers keep their generic path; nothing here moves geometry.
"""
import math

import numpy as np

# A regular polygon with fewer than eight sides is authored, not a coarse arc.
MAX_ARC_TURN = math.radians(50)
MAX_SHORT_ARC_TURN = math.radians(95)
MIN_TURN = math.radians(.1)
ANGLE_TOLERANCE = math.radians(1)
TANGENT_TOLERANCE = math.radians(4)
RADIUS_TOLERANCE = .01


def _cross(a, b):
    return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]


def _circle(a, b, c):
    """Circumcircle of three points, or None for a nearly straight triple."""
    u, v = b - a, c - a
    d = 2 * float(_cross(u, v))
    if abs(d) <= 1e-9 *float(np.linalg.norm(u) * np.linalg.norm(v)):
        return None
    uu, vv = float(u @ u), float(v @ v)
    center = a + np.array([v[1] * uu - u[1] * vv, u[0] * vv - v[0] * uu]) / d
    return center, float(np.linalg.norm(a - center))


def _angle(a, b):
    return math.atan2(float(_cross(a, b)), float(a @ b))


def _tangent(center, point, sign):
    r = point - center
    return sign * np.array([-r[1], r[0]])


def segments(points):
    """Ordered line/arc runs of a closed CCW contour without collinear vertices."""
    lengths = np.linalg.norm(np.roll(points, -1, axis=0) - points, axis=1)
    previous = np.roll(lengths, 1)
    # A scan must not start inside an arc. The longest edge is usually a wall;
    # on a short slot only the change of edge length marks the arc's end.
    starts = {int(lengths.argmax()), int((abs(lengths - previous) / np.maximum(lengths, previous)).argmax())}

    def cost(parts):
        # facet-wall-facet is concyclic by symmetry; evenly sampled arcs win a tie.
        spread = sum(float(np.ptp(lengths[(s['start'] + np.arange(s['count'])) % len(points)])) / s['radius']
                     for s in parts if s['kind'] == 'arc')
        return len(parts), spread

    return min((_scan(points, first) for first in sorted(starts)), key=cost)


def _scan(points, first):
    n = len(points)
    edges = np.roll(points, -1, axis=0) - points
    turns = np.array([_angle(edges[i - 1], edges[i]) for i in range(n)])
    at =lambda i: points[(first + i) % n]  # noqa: E731
    turn = lambda i: turns[(first + i) % n]  # noqa: E731
    edge = lambda i: edges[(first + i) % n]  # noqa: E731
    result = []
    i = 0
    while i < n:
        arc = None
        if i + 2 <= n and MIN_TURN < abs(turn(i + 1)) <= MAX_SHORT_ARC_TURN:
            fit = _circle(at(i), at(i + 1), at(i + 2))
            sign = 1 if turn(i + 1) > 0 else -1
            if fit is not None:
                center, radius = fit
                stop = i + 2
                if abs(turn(i + 1)) <= MAX_ARC_TURN:
                    while (stop < n and MIN_TURN < sign * turn(stop) <= MAX_ARC_TURN
                           and abs(np.linalg.norm(at(stop + 1) - center) - radius) <= 1e-6 + 2e-3 * radius):
                        stop += 1
                # Three points always share a circle; two chords count as an
                # arc only when both neighbouring edges are tangent to it.
                tangent = (abs(_angle(edge(i - 1), _tangent(center, at(i), sign))) <= TANGENT_TOLERANCE
                           and abs(_angle(_tangent(center, at(stop), sign), edge(stop))) <= TANGENT_TOLERANCE)
                if stop - i >= 3 or tangent:
                    middle = (i + stop) // 2
                    center, radius = _circle(at(i), at(middle), at(stop)) or fit
                    span = sum(2 * math.asin(min(1., float(np.linalg.norm(edge(k))) / (2 * radius)))
                               for k in range(i, stop))
                    arc = dict(kind='arc', start=(first + i) % n, count=stop - i, radius=radius,
                               center=center, span=span, convex=sign > 0)
        if arc is None:
            arc = dict(kind='line', start=(first + i) % n, count=1, vector=edge(i))
        result.append(arc)
        i += arc['count']
    # An unevenly sampled arc can still contain the start.
    if len(result) > 1 and all(s['kind'] == 'arc' for s in (result[0], result[-1])):
        a, b = result[-1], result[0]
        if (a['convex'] == b['convex'] and abs(a['radius'] - b['radius']) <= RADIUS_TOLERANCE * a['radius']
                and np.linalg.norm(a['center'] - b['center']) <= RADIUS_TOLERANCE * a['radius']):
            result[0] = dict(a, count=a['count'] + b['count'], span=a['span'] + b['span'])
            result.pop()
    return result


def classify(contour):
    """Return kind, axis (unit vector or None), radii and CCW segments.

    kind: rectangle, rounded_rectangle, slot, circle, repeated_radii, mixed,
    polygon or unknown. ``axis`` follows a real pair of opposite straight walls.
    """
    unknown = dict(kind='unknown', axis=None, radii=[], segments=[], points=None)
    p = np.asarray(contour, dtype=float)
    if p.ndim != 2 or p.shape[1] != 2 or len(p) < 3 or not np.isfinite(p).all():
        return unknown
    if _cross(p, np.roll(p, -1, axis=0)).sum() < 0:
        p = p[::-1]
    edges = np.roll(p, -1, axis=0) - p
    if np.linalg.norm(edges, axis=1).min() <= 1e-9:
        return unknown
    p = p[[abs(_angle(edges[i - 1], edges[i])) > MIN_TURN for i in range(len(p))]]
    if len(p) < 3:
        return unknown
    parts = segments(p)
    lines = [s for s in parts if s['kind'] == 'line']
    arcs = [s for s in parts if s['kind'] == 'arc']
    # Opposite walls run in opposite directions on a closed contour.
    axis = None
    for line in sorted(lines, key=lambda s: -np.linalg.norm(s['vector'])):
        if any(abs(_angle(line['vector'], -other['vector'])) <= ANGLE_TOLERANCE for other in lines):
            axis = line['vector'] / np.linalg.norm(line['vector'])
            break
    groups = []
    for arc in sorted(arcs, key=lambda s: s['radius']):
        if groups and arc['radius'] - groups[-1][0] <= RADIUS_TOLERANCE * groups[-1][0]:
            groups[-1].append(arc['radius'])
        else:
            groups.append([arc['radius']])
    radii = [dict(radius_m=float(np.mean(g)), count=len(g)) for g in groups]
    alternating = all(a['kind'] != b['kind'] for a, b in zip(parts, parts[1:] + parts[:1]))
    parallel = len(lines) in (2, 4) and all(
        abs(_angle(lines[i]['vector'], -lines[i + len(lines) // 2]['vector'])) <= ANGLE_TOLERANCE
        for i in range(len(lines) // 2))
    spans = lambda angle: all(  # noqa: E731
        s['convex'] and abs(s['span'] - angle) <= TANGENT_TOLERANCE for s in arcs)
    if not arcs:
        square = len(lines) == 4 and parallel and all(
            abs(abs(_angle(a['vector'], b['vector'])) - math.pi / 2) <= ANGLE_TOLERANCE
            for a, b in zip(lines, lines[1:] + lines[:1]))
        kind = 'rectangle' if square else 'polygon'
    elif not lines and len(arcs) == 1 and abs(arcs[0]['span'] - math.tau) <= TANGENT_TOLERANCE:
        kind, axis = 'circle', None
    elif alternating and parallel and len(lines) == 2 and len(radii) == 1 and spans(math.pi):
        kind = 'slot'
    elif alternating and parallel and len(lines) == 4 and len(radii) == 1 and spans(math.pi / 2):
        kind = 'rounded_rectangle'
    else:
        kind = 'repeated_radii' if any(r['count'] > 1 for r in radii) else 'mixed'
    return dict(kind=kind, axis=axis, radii=radii, segments=parts, points=p)


def summary(shape):
    """JSON-safe record stored with a support perimeter."""
    return dict(kind=shape['kind'], radii=shape['radii'],
                axis=None if shape['axis'] is None else shape['axis'].tolist())


def corner_support(shape, gap):
    """Offset only the straight walls of a mixed contour and meet them at its corners.

    Fewer support vertices than one per arc sample. None when an arc is not a
    plain convex corner; the caller then offsets the complete contour.
    """
    parts = shape['segments']
    lines = [k for k, s in enumerate(parts) if s['kind'] == 'line']
    if len(lines) < 3:
        return None
    points = shape['points']
    corners = []
    for a, b in zip(lines, lines[1:] + lines[:1]):
        between = (b - a) % len(parts) - 1
        if between > 1 or any(not s['convex'] or s['span'] > math.radians(100)
                              for s in ([parts[(a + 1) % len(parts)]] if between else [])):
            return None
        u, v = (parts[k]['vector'] / np.linalg.norm(parts[k]['vector']) for k in (a, b))
        sine = float(_cross(u, v))
        if sine < .5:
            return None
        # CCW contour: outward is to the right of the travel direction.
        p, q = (points[parts[k]['start']] + gap * np.array([d[1], -d[0]]) for k, d in ((a, u), (b, v)))
        corners.append(p + u * float(_cross(q - p, v)) / sine)
    return np.array(corners)
