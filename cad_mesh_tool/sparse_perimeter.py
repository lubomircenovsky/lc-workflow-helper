"""Aligned supports for polygonal cutouts and geometric verification of planar strips."""

import numpy as np

from .contours import classify, corner_support
from .errors import GeometricConflict


def partition(hole, corners, tolerance=1e-6):
    """12 outer points: rectangle corners and strip endpoints; hole unchanged."""
    from .rebuild import orient

    hole = np.asarray(hole, dtype=float)
    corners = np.asarray(corners, dtype=float)
    area = sum(orient(np.zeros(2), a, b) for a, b in zip(hole, np.roll(hole, -1, axis=0)))
    step = 1 if area > 0 else -1
    if any(step * orient(hole[i - 1], hole[i], hole[(i + 1) % len(hole)]) < -1e-12 for i in range(len(hole))):
        return None
    sides = []
    outer = []
    for a, b in zip(corners, np.roll(corners, -1, axis=0)):
        direction = (b - a) / np.linalg.norm(b - a)
        inward = np.array([-direction[1], direction[0]])
        distance = (hole - a) @ inward
        offset = float(distance.min())
        if offset <= tolerance:
            return None
        ids = np.flatnonzero(abs(distance - offset) <= tolerance).tolist()
        ids.sort(key=lambda i: float((hole[i] - a) @ direction))
        if len(ids) < 2:
            return None
        if any((y - x) % len(hole) != step % len(hole) for x, y in zip(ids, ids[1:])):
            return None
        start = float((hole[ids[0]] - a) @ direction)
        end = float((hole[ids[-1]] - a) @ direction)
        if start <= tolerance or end >= np.linalg.norm(b - a) - tolerance or end - start <= tolerance:
            return None
        outer.extend([a, a + start * direction, a + end * direction])
        sides.append(ids)
    if len({i for ids in sides for i in ids}) != sum(map(len, sides)):
        return None
    strips = []
    regions = []
    for i, ids in enumerate(sides):
        strips.append([3 * i + 1, 3 * i + 2] + [12 + j for j in reversed(ids)])
        nxt = (i + 1) % 4
        arc = [ids[-1]]
        while arc[-1] != sides[nxt][0]:
            arc.append((arc[-1] + step) % len(hole))
            if len(arc) > len(hole):
                return None
        if len(arc) < 3:
            return None
        regions.append([3 * i + 2, 3 * nxt, 3 * nxt + 1] + [12 + j for j in reversed(arc)])
    return np.asarray(outer), strips, regions


def edge_frame(hole):
    """Unit edge directions, outward normals, winding sign and signed turns."""
    edges = np.roll(hole, -1, axis=0) - hole
    lengths = np.linalg.norm(edges, axis=1)
    if min(lengths) <= 1e-8:
        return None
    directions = edges / lengths[:, None]
    prev = np.roll(directions, 1, axis=0)
    turns = prev[:, 0] * directions[:, 1] - prev[:, 1] * directions[:, 0]
    area = np.sum(hole[:, 0] * np.roll(hole[:, 1], -1) - hole[:, 1] * np.roll(hole[:, 0], -1))
    sign = 1 if area > 0 else -1
    return directions, sign * np.column_stack((directions[:, 1], -directions[:, 0])), sign, sign * turns


def is_convex(frame):
    directions, _, _, turns = frame
    denom = 1 + np.sum(np.roll(directions, 1, axis=0) * directions, axis=1)
    return min(turns) >= -1e-5 and min(denom) >= 1 - 1e-4


def edge_offset(hole, frame, gaps):
    """Move each edge outward by its own distance; None at a fold back corner."""
    directions, normals, _, _ = frame
    prev = np.roll(normals, 1, axis=0)
    cosine = np.sum(prev * normals, axis=1)
    if min(cosine) < -.9:
        return None
    before = np.roll(gaps, 1)
    ring = hole + ((before + gaps) / 2 / (1 + cosine))[:, None] * (prev + normals)
    # Different neighbouring distances slide the corner along the contour.
    slide = np.where(1 - cosine > 1e-12, (gaps - before) / 2 / np.maximum(1 - cosine, 1e-12), 0.)
    return ring + slide[:, None] * (normals - prev)


def parallel_ring(hole, gap):
    """Offset every edge of a convex contour, bounding corner miters to a right angle.

    ``gap`` is one distance or one distance per contour edge.
    """
    frame = edge_frame(hole)
    if frame is None or np.min(gap) <= 0 or not is_convex(frame):
        return None
    directions, normals, sign, _ = frame
    if np.ndim(gap):
        ring = edge_offset(hole, frame, np.asarray(gap, dtype=float))
        if np.min(np.sum((np.roll(ring, -1, axis=0) - ring) * directions, axis=1)) <= 1e-8:
            return None
    else:
        denom = 1 + np.sum(np.roll(directions, 1, axis=0) * directions, axis=1)
        ring = hole + gap * (normals + np.roll(normals, 1, axis=0)) / denom[:, None]
    n = len(hole)
    order = list(range(n)) if sign > 0 else list(reversed(range(n)))
    quads = [[i, (i + 1) % n, n + order[(i + 1) % n], n + order[i]] for i in range(n)]
    return ring[order], quads


def clear(ring, hole, outer, obstacles):
    from .rebuild import inside, contacts

    return (all(inside(p, outer) for p in ring) and not contacts(ring, outer)
            and all(inside(p, ring) for p in hole) and not contacts(ring, hole)
            and not any(contacts(ring, o) or inside(o[0], ring) or inside(ring[0], o)
                        for o in obstacles))


def box_frame(hole, shape=None):
    """Axes of a support box: the recognized straight walls, else the long edge."""
    shape = classify(hole) if shape is None else shape
    if shape['kind'] in ('rectangle', 'rounded_rectangle', 'slot'):
        # Also covers a short slot whose end facets are longer than its walls.
        axis = shape['axis']
    else:
        # A facet on a rounded end is not a straight side. Use the actual long edge.
        edges = np.roll(hole, -1, axis=0) - hole
        lengths = np.linalg.norm(edges, axis=1)
        k = int(lengths.argmax())
        # Reject an arbitrary short chord on a rounded end as a box axis.
        if lengths[k] <= 1e-8 or lengths[k] < 1.5 * np.median(lengths):
            return None
        axis = edges[k] / lengths[k]
    frame = np.array([axis, [-axis[1], axis[0]]])
    across = hole @ frame[1]
    if any(np.sum(abs(across - y) < 1e-6) < 2 for y in (across.min(), across.max())):
        return None
    return frame


def side_box(hole, frame, sides):
    """Box corners at the distances (+x, +y, -x, -y) from the hole in ``frame``."""
    local = hole @ frame.T
    low = local.min(0) - np.array([sides[2], sides[3]])
    high = local.max(0) + np.array([sides[0], sides[1]])
    return np.array([[low[0], low[1]], [high[0], low[1]],
                     [high[0], high[1]], [low[0], high[1]]]) @ frame


def aligned_box(hole, gap, shape=None):
    frame = box_frame(hole, shape)
    return None if frame is None else side_box(hole, frame, (gap,) * 4)


def quality_of(support, hole):
    from .rebuild import annulus_quality

    try:
        return annulus_quality(support, hole)
    except GeometricConflict:
        return float('inf')


def split_box(corners, hole):
    """Fewest support vertices passing the quality gate; splits only the support."""
    for sides in ((), (0, 2), (0, 1, 2, 3)):
        support = []
        for i, a in enumerate(corners):
            support.append(a)
            if i in sides:
                support.append((a + corners[(i + 1) % 4]) / 2)
        support = np.array(support)
        q = quality_of(support, hole)
        if q <= 20:
            return support, q
    return None


def choose(hole, outer, obstacles, gap, shape=None):
    """Do not add collinear samples to an opening to make a ring triangulate."""
    hole = np.asarray(hole)
    shape = classify(hole) if shape is None else shape
    corners = aligned_box(hole, gap, shape)
    parallel = parallel_ring(hole, gap)
    if corners is not None and len(hole) > 4 and clear(corners, hole, outer, obstacles):
        support = split_box(corners, hole)
        if support is not None:
            return support[0], [dict(shape='aligned_box', clearance=gap, q=support[1])]
    if corners is None and shape['kind'] in ('mixed', 'repeated_radii'):
        support = corner_support(shape, gap)
        if (support is not None and clear(support, hole, outer, obstacles)
                and abs(minimum_gap(support, hole) - gap) <= 1e-9):
            q = quality_of(support, hole)
            if q <= 20:
                return support, [dict(shape='corner_support', clearance=gap, q=q)]
    if parallel is not None and clear(parallel[0], hole, outer, obstacles):
        return parallel[0], [dict(shape='contour', clearance=gap, layout='parallel_strips',
                                  strips=parallel[1], corner_regions=[])]
    return None


LOCAL_LEVELS = (1., .9, .8, .7, .6, .5, .375, .25, .125)


def directional_gaps(normals, frame, sides):
    """Edge distances from four side distances (+x, +y, -x, -y).

    The support function of an ellipse quarter joins neighbouring sides, so a
    convex contour stays convex and equal sides give a constant offset.
    """
    n = normals @ frame.T
    x = np.where(n[:, 0] >= 0, sides[0], sides[2])
    y = np.where(n[:, 1] >= 0, sides[1], sides[3])
    return np.hypot(x * n[:, 0], y * n[:, 1])


def is_simple(ring):
    """No crossing between non-neighbouring edges of one closed polyline."""
    a, b = ring, np.roll(ring, -1, axis=0)
    side = lambda p, q, r: ((q[:, None, 0] - p[:, None, 0]) * (r[None, :, 1] - p[:, None, 1])  # noqa: E731
                            - (q[:, None, 1] - p[:, None, 1]) * (r[None, :, 0] - p[:, None, 0]))
    ab = side(a, b, a) * side(a, b, b)
    return not np.any((ab < 0) & (ab.T < 0))


def choose_local(hole, outer, obstacles, gap, waiting=(), circular=False):
    """Keep the requested distance and shorten only the obstructed sides.

    ``waiting`` are obstacles that still need their own support: a shortened
    loop leaves them half of the space between both openings. Returns None if
    even the smallest local distance does not fit; callers keep their fallback.
    """
    hole = np.asarray(hole, dtype=float)
    edges = edge_frame(hole)
    if edges is None or gap <= 0:
        return None
    frame = None if circular else box_frame(hole)
    boxed = circular or frame is not None
    if frame is None:
        # Without straight walls, face the nearest obstruction directly.
        middle = hole.mean(0)
        toward = min((nearest_point(middle, c) - middle for c in (outer, *obstacles)), key=np.linalg.norm)
        if np.linalg.norm(toward) <= 1e-9:
            return None
        axis = toward / np.linalg.norm(toward)
        frame = np.array([axis, [-axis[1], axis[0]]])
    # A loop hugging its obstruction would only move thin triangles outside.
    margin = gap / 16
    limits = [(contour, margin) for contour in (outer, *obstacles)]
    limits += [(contour, minimum_gap(hole, contour) / 2) for contour in waiting]

    def fits(ring):
        if ring is None or not is_simple(ring) or not clear(ring, hole, outer, obstacles):
            return False
        low, high = ring.min(0), ring.max(0)
        return not any(np.all(c.min(0) <= high + distance) and np.all(c.max(0) >= low - distance)
                       and minimum_gap(ring, c) < distance for c, distance in limits)

    def contour(sides):
        return edge_offset(hole, edges, directional_gaps(edges[1], frame, sides))

    def grow(build):
        # Maximize the weakest side first. Otherwise a greedy first
        # expansion can starve the next side near a diagonal obstacle.
        for level in LOCAL_LEVELS:
            sides = [gap * level] * 4
            if fits(build(sides)):
                break
        else:
            return None
        for i in range(4):
            for level in LOCAL_LEVELS:
                if gap * level <= sides[i]:
                    break
                proposed = sides[:i] + [gap * level] + sides[i + 1:]
                if fits(build(proposed)):
                    sides = proposed
                    break
        return sides

    def record(ring, sides, **extra):
        return dict(extra, clearance=float(minimum_gap(ring, hole)),
                    local=dict(requested_m=float(gap), sides_m=[float(x) for x in sides], axis=frame[0].tolist(),
                               shortened_sides=sum(x < gap for x in sides)))

    if boxed and len(hole) > 4:
        sides = grow(lambda s: side_box(hole, frame, s))
        support = sides and split_box(side_box(hole, frame, sides), hole)
        if support:
            return support[0], [record(support[0], sides, shape='local_box', q=float(support[1]))]
    sides = grow(contour)
    if sides is None:
        return None
    gaps = directional_gaps(edges[1], frame, sides)
    # A very short edge cannot prove its own direction in single precision.
    short = np.linalg.norm(np.roll(hole, -1, axis=0) - hole, axis=1).min() < gaps.max() / 200
    strips = None if short else parallel_ring(hole, gaps)
    if strips is not None:
        return strips[0], [record(strips[0], sides, shape='local_contour', layout='parallel_strips',
                                  strips=strips[1], corner_regions=[], edge_clearances_m=gaps.tolist())]
    ring = contour(sides)
    q = quality_of(ring, hole)
    return (ring, [record(ring, sides, shape='local_contour', q=float(q))]) if q <= 20 else None


def nearest_point(point, contour):
    edges = np.roll(contour, -1, axis=0) - contour
    t = np.sum((point - contour) * edges, axis=1) / np.maximum(np.sum(edges * edges, axis=1), 1e-30)
    candidates = contour + np.clip(t, 0, 1)[:, None] * edges
    return candidates[np.linalg.norm(candidates - point, axis=1).argmin()]


def variable_offset_error(ring, hole, gaps, magnitude):
    """Independent edge-by-edge check of a ring with one distance per hole edge.

    Returns a reason or None. The allowance above 1e-6 is only the single
    precision rounding of a short hole edge, amplified to the ring corner.
    """
    frame = edge_frame(hole)
    if frame is None or not is_convex(frame) or len(ring) != len(hole) or len(gaps) != len(hole):
        return 'invalid_local_offset'
    directions, normals, sign, _ = frame
    ring = ring if sign > 0 else ring[::-1]
    following = np.roll(ring, -1, axis=0)
    lengths = np.linalg.norm(np.roll(hole, -1, axis=0) - hole, axis=1)
    reach = np.maximum(np.linalg.norm(ring - hole, axis=1),
                       np.linalg.norm(following - np.roll(hole, -1, axis=0), axis=1))
    allowed = 1e-6 + 4 * 2.0 ** -24 * magnitude * reach / lengths
    error = np.maximum(abs(np.sum((ring - hole) * normals, axis=1) - gaps),
                       abs(np.sum((following - hole) * normals, axis=1) - gaps))
    if (np.min(gaps) <= 0 or np.any(allowed > np.asarray(gaps) / 10) or np.any(error > allowed)
            or np.min(np.sum((following - ring) * directions, axis=1)) <= 0):
        return 'invalid_local_offset'
    return None


def minimum_gap(a, b):
    """Minimum distance between two non-intersecting closed polygon boundaries."""
    def distance(points, contour):
        edges = np.roll(contour, -1, axis=0) - contour
        length_squared = np.maximum(np.sum(edges * edges, axis=1), 1e-30)
        best = float('inf')
        for start in range(0, len(points), 64):
            rel = points[start:start + 64, None, :] - contour
            t = np.clip(np.sum(rel * edges, axis=-1) / length_squared, 0, 1)
            best = min(best, float(np.min(np.linalg.norm(rel - t[:, :, None] * edges, axis=-1))))
        return best

    return min(distance(a, b), distance(b, a))


def audit(vertices, faces, roles, perimeters):
    """Recompute strip geometry; an arbitrary long skinny face cannot opt out of Q."""
    from .geometry import basis, face_normals

    def canonical(f):
        f = list(f)
        k = f.index(min(f))
        return tuple(f[k:] + f[:k])

    actual = {canonical(f) for f, r in zip(faces, roles) if r == 'PERIMETER_STRAIGHT'}
    expected = set()
    errors = []
    for pi, p in enumerate(perimeters):
        if (p.get('kind') == 'compound' or p.get('local')) and p['ids'] and p.get('clearance_m') is not None:
            measured = minimum_gap(vertices[p['ids']], vertices[p['hole']])
            if abs(measured - p['clearance_m']) > 1e-6:
                errors.append(dict(perimeter=pi, reason='clearance_mismatch', measured_m=measured))
        if p.get('layout') == 'parallel_strips':
            # Verify each planar quad against an independently reconstructed
            # constant-distance contour before excluding it from triangle Q.
            ring = vertices[p['ids']]
            hole = vertices[p['hole']]
            normal = face_normals(vertices, [p['ids']])[0]
            frame = basis(normal)
            origin = ring[0]
            xy = ((ring - origin) @ frame.T)[:, :2]
            hh = ((hole - origin) @ frame.T)[:, :2]
            gaps = p.get('edge_clearances_m')
            layout = parallel_ring(hh, p['clearance_m'] if gaps is None else gaps)
            planar = np.max(abs((np.concatenate([ring, hole]) - origin) @ normal)) <= 1e-6
            if gaps is not None:
                magnitude = float(np.max(abs(np.concatenate([ring, hole]))))
                exact = variable_offset_error(xy, hh, gaps, magnitude) is None
            else:
                exact = (layout is not None and len(ring) == len(hole)
                         and np.max(np.linalg.norm(layout[0] - xy, axis=1)) <= 1e-6)
            if not planar or layout is None or not exact:
                errors.append(dict(perimeter=pi, reason='invalid_parallel_offset'))
                continue
            all_ids = p['ids'] + p['hole']
            derived = {canonical([all_ids[i] for i in f]) for f in layout[1]}
            if derived != {canonical(f) for f in p['strips']}:
                errors.append(dict(perimeter=pi, reason='strip_metadata_mismatch'))
            expected.update(derived)
            continue
        if p.get('layout') != 'straight_strips':
            if p.get('strips'):
                errors.append(dict(perimeter=pi, reason='unexpected_strips'))
            continue
        if len(p['ids']) != 12 or len(p.get('strips', [])) != 4:
            errors.append(dict(perimeter=pi, reason='layout_counts'))
            continue
        outer = vertices[p['ids']]
        hole = vertices[p['hole']]
        normal = face_normals(vertices, [p['ids']])[0]
        frame = basis(normal)
        origin = outer[0]
        if np.max(abs((np.concatenate([outer, hole]) - origin) @ normal)) > 1e-6:
            errors.append(dict(perimeter=pi, reason='nonplanar'))
            continue
        xy = ((outer - origin) @ frame.T)[:, :2]
        hh = ((hole - origin) @ frame.T)[:, :2]
        layout = partition(hh, xy[::3])
        if layout is None or np.max(np.linalg.norm(layout[0] - xy, axis=1)) > 1e-6:
            errors.append(dict(perimeter=pi, reason='not_rectangular_strips'))
            continue
        all_ids = p['ids'] + p['hole']
        derived = {canonical([all_ids[i] for i in f]) for f in layout[1]}
        if derived != {canonical(f) for f in p['strips']}:
            errors.append(dict(perimeter=pi, reason='strip_metadata_mismatch'))
        expected.update(derived)
    if actual != expected:
        errors.append(
            dict(
                reason='strip_faces_mismatch',
                missing=len(expected - actual),
                unexpected=len(actual - expected),
            )
        )
    return errors
