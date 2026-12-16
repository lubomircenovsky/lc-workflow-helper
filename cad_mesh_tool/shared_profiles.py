"""Reduce measured bend strips along shared transverse profiles only.

Keep every longitudinal station, outer trim and original sample position.
All lengths are in metres. A fitted sweep never replaces the source surface.
"""
from collections import defaultdict
import math

import numpy as np

from .errors import GeometricConflict
from .geometry import circle_fit, loops


def components(features):
    """Vertex dependencies, in stable source id order."""
    owners = defaultdict(set)
    by_id = {f['id']: f for f in features}
    for f in features:
        for v in f['vertices']:
            owners[v].add(f['id'])
    pending = set(by_id)
    for seed in sorted(by_id):
        if seed not in pending:
            continue
        pending.remove(seed)
        group, stack = {seed}, [seed]
        while stack:
            for v in by_id[stack.pop()]['vertices']:
                fresh = owners[v] & pending
                pending -= fresh
                group.update(fresh)
                stack.extend(sorted(fresh))
        yield [by_id[i] for i in sorted(group)]


def fit_sweep(vertices, group):
    """Fit the spine through successive cylinder centres, then the section."""
    if len(group) < 4:
        return None
    mids = np.array([
        np.array(f['origin']) + np.array([*f['center'], (f['lo'] + f['hi']) / 2]) @ f['frame']
        for f in group
    ])
    base = mids.mean(0)
    _, singular, frame = np.linalg.svd(mids - base, full_matrices=False)
    if singular[1] < 1e-6 or singular[2] > 1e-4 * math.sqrt(len(group)):
        return None
    center, _, radial_error = circle_fit(((mids - base) @ frame.T)[:, :2])
    if radial_error > 1e-4:
        return None
    origin = base + center @ frame[:2]
    axes = np.array([f['frame'][2] for f in group])
    radial = mids - origin
    if (np.max(abs(axes @ frame[2])) > .002 or
            np.any(abs((radial * axes).sum(1)) > .002 * np.linalg.norm(radial, axis=1))):
        return None
    ids = sorted({v for f in group for v in f['vertices']})
    x, y, z = ((vertices[ids] - origin) @ frame.T).T
    (major, height), radius, error = circle_fit(np.column_stack((np.hypot(x, y), z)))
    if major <= radius or error > 1e-5:
        return None
    return dict(kind='toroidal', major_radius_m=float(major), radius_m=radius,
                center=(origin + height * frame[2]).tolist(), axis=frame[2].tolist(),
                max_vertex_error_m=error)


def profile_indices(points, epsilon):
    """Shortest path over ordered source samples, with chord and angle bounds."""
    centered = points - points.mean(0)
    _, _, frame = np.linalg.svd(centered, full_matrices=False)
    xy = centered @ frame[:2].T
    center, _, error = circle_fit(xy)
    if error > 1e-5 or np.max(abs(centered @ frame[2])) > 1e-5:
        return list(range(len(points)))
    x, y = (xy - center).T
    theta = np.unwrap(np.arctan2(y, x))
    delta = np.diff(theta)
    if not (np.all(delta > 0) or np.all(delta < 0)):
        return list(range(len(points)))
    # Minimize segment count, then worst chord error, then source index.
    best = [(0, 0., -1)]
    for j in range(1, len(points)):
        cost = (best[-1][0] + 1, best[-1][1], j - 1)
        for i in range(j - 2, -1, -1):
            if abs(theta[j] - theta[i]) > math.radians(37.5):
                break
            chord = points[j] - points[i]
            offset = points[i:j + 1] - points[i]
            projection = (offset @ chord) / (chord @ chord)
            if np.min(np.diff(projection)) <= 0:
                continue
            deviation = float(np.max(np.linalg.norm(offset - projection[:, None] * chord, axis=1)))
            if deviation <= epsilon:
                cost = min(cost, (best[i][0] + 1, max(best[i][1], deviation), i))
        best.append(cost)
    path = [len(points) - 1]
    while path[-1]:
        path.append(best[path[-1]][2])
    return path[::-1]


def _chain(edges):
    graph = defaultdict(set)
    for a, b in edges:
        graph[a].add(b)
        graph[b].add(a)
    ends = sorted(i for i, adj in graph.items() if len(adj) == 1)
    if len(ends) != 2 or any(len(adj) > 2 for adj in graph.values()):
        return []
    path = [ends[0]]
    while path[-1] != ends[1]:
        path.append(next(iter(graph[path[-1]] - set(path[-2:]))))
    return path if len(path) == len(graph) else []


def shared_plans(source, features, epsilon):
    """One deletion set per seam. Only two-owner, unbranched strips qualify."""
    vertices = np.asarray(source['vertices'])
    incident = defaultdict(set)
    for fi, face in enumerate(source['faces']):
        for v in face:
            incident[v].add(fi)
    sharp = {v for edge in source.get('sharp_edges', ()) for v in edge}
    plans = {}
    for group in components(features):
        if len(group) < 2:
            continue
        owners = defaultdict(list)
        for f in group:
            for edge in f['boundary']:
                owners[tuple(sorted(edge))].append(f['id'])
        interfaces = defaultdict(list)
        for edge, pair in owners.items():
            if len(pair) == 2:
                interfaces[tuple(pair)].append(edge)
        by_id = {f['id']: f for f in group}
        try:
            fit = fit_sweep(vertices, group)
        except (ValueError, np.linalg.LinAlgError):
            fit = None
        removed = defaultdict(set)
        reductions = defaultdict(list)
        for pair, edges in sorted(interfaces.items()):
            chain = _chain(edges)
            # Bound the quadratic profile search on unusually dense exports.
            if not 4 <= len(chain) <= 256:
                continue
            a, b = (by_id[i] for i in pair)
            if set(chain) != set(a['vertices']).intersection(b['vertices']):
                continue
            faces = set(a['faces']) | set(b['faces'])
            if len({source['materials'][fi] for fi in faces}) != 1:
                continue
            if any(incident[v] - faces or v in sharp for v in chain[1:-1]):
                continue
            # The fitted torus is evidence for a shared circular section.
            # On other sweeps require a common measured profile radius.
            if not fit and abs(a['radius'] - b['radius']) > .01 * max(a['radius'], b['radius']):
                continue
            try:
                budget = min(a.get('auto_deviation_m', epsilon), b.get('auto_deviation_m', epsilon))
                indices = profile_indices(vertices[chain], budget)
            except (ValueError, np.linalg.LinAlgError):
                continue
            dropped = set(chain) - {chain[i] for i in indices}
            if not dropped:
                continue
            for fid in pair:
                removed[fid].update(dropped)
                reductions[fid].append(len(indices) - 1)
        for fid, ids in removed.items():
            plans[fid] = dict(drop=sorted(ids), group=group[0]['id'],
                              surface=fit or dict(kind='shared_circular_profile'),
                              segments=min(by_id[fid]['segments_before'], *reductions[fid]))
    return plans


def blend_seam_normals(features, faces, normals, tags, max_angle_deg=30.0):
    """Give both strips one normal where two fallback strips of one sweep meet.

    Without a fitted torus each strip takes radial normals from its own axis,
    so a shared profile gets a visible shading step of a few degrees. A fitted
    torus already yields identical normals and is left untouched. Edits
    ``normals`` in place and returns the number of blended vertices.
    """
    groups = {'cylinder_' + str(f['id']): f['shared_profile']['group'] for f in features
              if f.get('shared_profile', {}).get('surface', {}).get('kind') == 'shared_circular_profile'}
    if not groups:
        return 0
    per_strip = defaultdict(dict)
    for face, ns, tag in zip(faces, normals, tags):
        if tag in groups:
            for v, n in zip(face, ns):
                per_strip[groups[tag], v][tag] = np.asarray(n, dtype=float)
    limit = math.cos(math.radians(max_angle_deg))
    blended = {}
    for key, strips in per_strip.items():
        if len(strips) < 2:
            continue
        ns = np.array(list(strips.values()))
        ns /= np.linalg.norm(ns, axis=1)[:, None]
        # A fold between strips is real geometry, not a seam to hide.
        if np.min(ns @ ns.T) < limit:
            continue
        mean = ns.sum(0)
        blended[key] = (mean / np.linalg.norm(mean)).tolist()
    for fi, (face, tag) in enumerate(zip(faces, tags)):
        if tag in groups:
            for k, v in enumerate(face):
                if (groups[tag], v) in blended:
                    normals[fi][k] = blended[groups[tag], v]
    return len(blended)


def strip_faces(feature, vertices, faces, keep, tessellate):
    """Unroll one strip. The boundary uses exactly the shared source samples."""
    rings = loops([faces[fi] for fi in feature['faces']])
    if len(rings) != 1:
        raise GeometricConflict('Shared strip is not a disk')
    ring = [i for i in rings[0] if keep[i]]
    if len(ring) < 3 or set(feature['vertices']) != set(rings[0]):
        raise GeometricConflict('Unsupported interior of shared strip')
    frame = np.asarray(feature['frame'])
    points = vertices[ring]
    local = (points - feature['origin']) @ frame.T
    xy = local[:, :2] - feature['center']
    angles = np.unwrap(np.arctan2(xy[:, 1], xy[:, 0]))
    chart = np.column_stack(((angles - angles.mean()) * feature['radius'], local[:, 2]))
    _, triangles = tessellate([chart])
    if len(triangles) != len(ring) - 2:
        raise GeometricConflict('Incomplete shared strip tessellation')
    surface = feature['shared_profile']['surface']
    if surface['kind'] == 'toroidal':
        axis = np.asarray(surface['axis'])
        relative = points - surface['center']
        radial = relative - np.outer(relative @ axis, axis)
        radial /= np.linalg.norm(radial, axis=1)[:, None]
        normals = relative - radial * surface['major_radius_m']
    else:
        normals = xy @ frame[:2]
    normals *= feature['sign'] / np.linalg.norm(normals, axis=1)[:, None]
    for tri in triangles:
        a, b, c = points[tri]
        if np.cross(b - a, c - a) @ normals[tri].mean(0) < 0:
            tri = tri[::-1]
        yield [ring[i] for i in tri], normals[tri]
