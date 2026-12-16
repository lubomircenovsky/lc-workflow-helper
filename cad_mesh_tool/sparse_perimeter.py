"""Aligned supports for polygonal cutouts and geometric verification of planar strips."""

import numpy as np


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


def parallel_ring(hole, gap):
    """Offset every edge of a convex contour, bounding corner miters to a right angle."""
    edges = np.roll(hole, -1, axis=0) - hole
    lengths = np.linalg.norm(edges, axis=1)
    if min(lengths) <= 1e-8 or gap <= 0:
        return None
    directions = edges / lengths[:, None]
    prev = np.roll(directions, 1, axis=0)
    turns = prev[:, 0] * directions[:, 1] - prev[:, 1] * directions[:, 0]
    sign = 1 if turns.sum() > 0 else -1
    denom = 1 + np.sum(prev * directions, axis=1)
    if min(sign * turns) < -1e-5 or min(denom) < 1 - 1e-4:
        return None
    normals = sign * np.column_stack((directions[:, 1], -directions[:, 0]))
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


def aligned_box(hole, gap):
    # A slot has two parallel sides and two rounded ends. A facet on each
    # end is not a third or fourth straight side. Use the actual long edge.
    edges = np.roll(hole, -1, axis=0) - hole
    lengths = np.linalg.norm(edges, axis=1)
    k = int(lengths.argmax())
    # Reject an arbitrary short chord on a rounded end as a box axis.
    # Narrow slots whose straight walls are shorter than the end facets
    # are better served by the parallel offset.
    if lengths[k] <= 1e-8 or lengths[k] < 1.5 * np.median(lengths):
        return None
    axis = edges[k] / lengths[k]
    frame = np.array([axis, [-axis[1], axis[0]]])
    local = hole @ frame.T
    low, high = local.min(0), local.max(0)
    if any(np.sum(abs(local[:, 1] - y) < 1e-6) < 2 for y in (low[1], high[1])):
        return None
    low -= gap
    high += gap
    return np.array([[low[0], low[1]], [high[0], low[1]],
                     [high[0], high[1]], [low[0], high[1]]]) @ frame


def choose(hole, outer, obstacles, gap):
    """Do not add collinear samples to an opening to make a ring triangulate."""
    from .rebuild import annulus_quality

    hole = np.asarray(hole)
    corners = aligned_box(hole, gap)
    parallel = parallel_ring(hole, gap)
    if corners is not None and len(hole) > 4 and clear(corners, hole, outer, obstacles):
        # If necessary split only the *support*, never the cutout wall.
        for sides in ((), (0, 2), (0, 1, 2, 3)):
            support = []
            for i, a in enumerate(corners):
                support.append(a)
                if i in sides:
                    support.append((a + corners[(i + 1) % 4]) / 2)
            support = np.array(support)
            q = annulus_quality(support, hole)
            if q <= 20:
                return support, [dict(shape='aligned_box', clearance=gap, q=q)]
    if parallel is not None and clear(parallel[0], hole, outer, obstacles):
        return parallel[0], [dict(shape='contour', clearance=gap, layout='parallel_strips',
                                  strips=parallel[1], corner_regions=[])]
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
        if p.get('kind') == 'compound' and p['ids'] and p.get('clearance_m') is not None:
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
            layout = parallel_ring(hh, p['clearance_m'])
            if (np.max(abs((np.concatenate([ring, hole]) - origin) @ normal)) > 1e-6
                    or layout is None or len(ring) != len(hole)
                    or np.max(np.linalg.norm(layout[0] - xy, axis=1)) > 1e-6):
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
