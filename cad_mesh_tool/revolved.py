"""Optional simplification of isolated, regularly sampled solids of revolution."""
import math
from collections import defaultdict

import numpy as np

from .geometry import basis, face_normals, segment_count, topology


def _rings(points, axis):
    # Axial height alone is ambiguous on annular caps and returning profiles.
    xyz = points @ basis(axis).T
    radius = np.linalg.norm(xyz[:, :2], axis=1)
    groups = defaultdict(list)
    for i, (z, r) in enumerate(zip(xyz[:, 2], radius)):
        if r > 1e-6:
            groups[round(float(z), 5), round(float(r), 5)].append(i)
    if not groups or min(map(len, groups.values())) < 12:
        return None
    theta = np.arctan2(xyz[:, 1], xyz[:, 0])
    rows = []
    for ids in groups.values():
        row = np.array(ids)[np.argsort(theta[ids])]
        gaps = np.diff(np.r_[theta[row], theta[row[0]] + math.tau])
        if (np.max(abs(gaps - math.tau / len(row))) > 1e-4 or
                np.ptp(radius[row]) > 2e-6 or np.ptp(xyz[row, 2]) > 2e-6):
            return None
        rows.append(row)
    if len({len(row) for row in rows}) != 1:
        return None
    return rows, xyz[:, 2], radius


def _classify(height, radius):
    # Use the measured meridian, never project the source onto the fit.
    if len(height) >= 3:
        matrix = np.column_stack((2 * height, np.ones_like(height)))
        center, _ = np.linalg.lstsq(matrix, height**2 + radius**2, rcond=None)[0]
        if np.ptp(np.hypot(height - center, radius)) <= 2e-6:
            return 'sphere'
    if np.ptp(height) > 1e-6 and np.ptp(radius) > 1e-6:
        slope = (radius[height.argmax()] - radius[height.argmin()]) / np.ptp(height)
        if np.ptp(radius - slope * height) <= 2e-6:
            return 'cone'
    return 'revolved_profile'


def simplify(source, epsilon, reduction=None, *, protect_bores=True, protect_walls=True):
    """Contract common angular stations, keeping axial and radial samples fixed.

    Only used on unclaimed whole solids. Nonuniform rings, disconnected fans,
    ambiguous topology and semantic boundaries fall back to normal processing.
    """
    if (source.get('sharp_edges') or source.get('user_protected_faces') or
            len(set(source['materials'])) != 1 or source.get('cad_roles')):
        return None
    vertices = np.asarray(source['vertices'])
    if len(vertices) < 12:
        return None
    points = vertices - vertices.mean(0)
    _, _, axes = np.linalg.svd(points, full_matrices=False)
    for axis in axes:
        match = _rings(points, axis)
        if match:
            break
    else:
        return None
    rows, z, radii = match
    n = len(rows[0])
    # Choose a divisor so the largest chord obeys the deviation bound and
    # unequal start phases cannot create an occasional oversized last step.
    if reduction is not None:
        from .auto_policy import angular_step

        step = angular_step(reduction)
        if not step:
            return None
        epsilon = min(epsilon, 2 * max(radii) * math.sin(step / 4) ** 2 + 1e-12)
    if epsilon >= max(radii):
        minimum = 9
    elif epsilon <= max(radii) * (1 - math.cos(math.pi / n)):
        return None
    else:
        minimum = segment_count(float(max(radii)), math.tau, full=True, epsilon=epsilon)
    if reduction is not None and (protect_bores or protect_walls):
        # Annular sections may have an inner return and different phases.
        # This fallback only removes existing stations and cannot rephase a ring.
        from .dimensions import bore_segments, MAX_WALL_ERROR

        theta = np.arctan2(*(points @ basis(axis).T)[:, [1, 0]].T)
        stations = defaultdict(list)
        for row in rows:
            stations[round(float(z[row[0]]), 5)].append(row)
        for group in stations.values():
            if len(group) < 2:
                continue
            if protect_bores:
                minimum = max(minimum, bore_segments(n))
            if protect_walls:
                minimum = max(minimum, math.ceil(math.pi / math.acos(1 - MAX_WALL_ERROR)))
                if any(np.max(abs(theta[row] - theta[group[0]])) > 1e-5 for row in group[1:]):
                    return None
    target = next((k for k in range(minimum, n) if n % k == 0), None)
    if target is None:
        return None
    step = n // target
    edges = {tuple(sorted((a, b))) for f in source['faces'] for a, b in zip(f, f[1:] + f[:1])}
    mapping = np.arange(len(points))
    for row in rows:
        if any(tuple(sorted((a, b))) not in edges for a, b in zip(row, np.roll(row, 1))):
            return None
        mapping[row] = row[np.arange(n) // step * step]
    kept = np.flatnonzero(mapping == np.arange(len(points)))
    inverse = {int(v): i for i, v in enumerate(kept)}
    faces, owners = [], []
    for fi, face in enumerate(source['faces']):
        mapped = [inverse[mapping[i]] for i in face]
        clean = [a for a, b in zip(mapped, mapped[1:] + mapped[:1]) if a != b]
        if len(clean) < 3:
            continue
        if len(set(clean)) != len(clean):
            return None
        faces.append(clean)
        owners.append(fi)
    if not faces or set(range(len(kept))) != {v for f in faces for v in f}:
        return None
    top = topology(faces)
    if any(top[k] for k in ('boundary', 'nonmanifold', 'winding', 'duplicates')):
        return None
    try:
        normals = face_normals(vertices[kept], faces)
        original = face_normals(vertices, source['faces'])[owners]
    except ValueError:
        return None
    if np.any((normals * original).sum(1) <= 0):
        return None
    level = np.array([row[0] for row in rows])
    return dict(
        vertices=vertices[kept].tolist(), faces=faces, topology=top,
        normals=[[normal.tolist()] * len(face) for normal, face in zip(normals, faces)],
        roles=['DETAIL_REBUILT'] * len(faces), tags=['revolved'] * len(faces),
        materials=[source['materials'][0]] * len(faces), patches=[], transitions=[], perimeters=[],
        review_features=[], sharp_edges=[], lost_sharp_edges=[],
        source_to_candidate=[inverse.get(i, -1) for i in range(len(points))],
        candidate_to_source=kept.tolist(),
        revolved=dict(kind=_classify(z[level], radii[level]), rings=len(rows),
                      before=n, actual=target, axis=axis.tolist()),
    )
