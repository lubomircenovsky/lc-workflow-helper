"""Thin out equal vertex rings of a surface of revolution (round fillets, domes).

A fillet around a cylinder arrives as many coaxial rings with the same vertex
count and phase. Dropping a whole ring joins every column to the next kept ring,
so no position is new and the rings that remain are untouched. Pure NumPy; the
worker keeps the outcome only after the complete ordinary validation.
"""
import math
from collections import Counter
from types import SimpleNamespace

import numpy as np

from .geometry import basis, face_normals

MIN_SIDES = 12
# Allowed deviation from equal angular spacing and from equal phase, in gaps.
SPACING_TOLERANCE = .1


def feature_axes(features, origin):
    """Distinct (point, direction) axes of detected cylinders, relative to ``origin``."""
    result = {}
    for feature in features:
        if feature['category'] == 'rectangular_hole':
            continue
        frame = np.asarray(feature['frame'], dtype=float)
        point = (np.asarray(feature['origin']) + np.asarray(feature['center'][:2]) @ frame[:2]) - origin
        direction = frame[2] * (1 if frame[2][np.argmax(abs(frame[2]))] > 0 else -1)
        point = point - (point @ direction) * direction
        # Rounding only avoids repeated work; thin_rows() uses every ring once.
        result.setdefault((*np.round(direction, 4), *np.round(point, 5)), (point, direction))
    return list(result.values())


def _rings(local, tolerance, edges):
    """Vertex ids by angle of every connected, evenly spaced circle around the axis."""
    radius, angle = np.hypot(local[:, 0], local[:, 1]), np.arctan2(local[:, 1], local[:, 0])

    def clusters(ids, values):
        ids = ids[np.argsort(values[ids], kind='stable')]
        return np.split(ids, np.flatnonzero(np.diff(values[ids]) > tolerance) + 1)

    result = []
    for level in clusters(np.arange(len(local)), local[:, 2]):
        if len(level) < MIN_SIDES:
            continue
        for ids in clusters(level, radius):
            n = len(ids)
            if n < MIN_SIDES or radius[ids].min() <= tolerance:
                continue
            ids = ids[np.argsort(angle[ids], kind='stable')]
            gaps = np.diff(angle[ids], append=angle[ids[0]] + math.tau) * n / math.tau
            ring = ids.tolist()
            if abs(gaps - 1).max() <= SPACING_TOLERANCE and all(
                    tuple(sorted(pair)) in edges for pair in zip(ring, ring[1:] + ring[:1])):
                result.append(ring)
    return result, angle


def _aligned(ring, other, angle, edges):
    """``other`` rotated so that equal positions share a meridian edge, or None."""
    if len(ring) != len(other):
        return None

    def turn(ids):
        return abs((angle[ids] - angle[ring[:len(ids)]] + math.pi) % math.tau - math.pi)

    shift = int(np.argmin(abs((angle[other] - angle[ring[0]] + math.pi) % math.tau - math.pi)))
    other = other[shift:] + other[:shift]
    if turn(other).max() > SPACING_TOLERANCE * math.tau / len(ring):
        return None
    return other if all(tuple(sorted(pair)) in edges for pair in zip(ring, other)) else None


def _chains(rings, faces, around, angle, edges):
    """Runs of rings joined by regular triangle strips. Only the two end rings touch anything else."""
    owner = {vi: k for k, ring in enumerate(rings) for vi in ring}
    links = {}
    for k, ring in enumerate(rings):
        strips = Counter()
        for fi in {fi for vi in ring for fi in around[vi]}:
            strips[frozenset(owner.get(vi, -1) for vi in faces[fi]) if len(faces[fi]) == 3 else None] += 1
        if len(strips) == 2 and all(strip and len(strip) == 2 and -1 not in strip and count == 2 * len(ring)
                                    for strip, count in strips.items()):
            links[k] = sorted(other for strip in strips for other in strip if other != k)
    left = set(links)
    while left:
        start = min(left)
        run = [links[start][0], start, links[start][1]]
        left.discard(start)
        for _ in range(2):
            run.reverse()
            while run[-1] in left:
                left.discard(run[-1])
                run.append(next(k for k in links[run[-1]] if k != run[-2]))
        if run[0] in links or run[-1] in links or len(set(run)) != len(run):
            continue  # shortcut: a complete torus has no end ring and stays; add a start rule if parts need it.
        chain = [rings[run[0]]]
        for k in run[1:]:
            chain.append(_aligned(chain[-1], rings[k], angle, edges))
            if chain[-1] is None:
                break
        else:
            yield chain


def _kept(points, profile, fixed, step, budget):
    """Indices of rings that stay. ``points`` is (ring, column, xyz), ``profile`` (ring, radius/height)."""
    d = np.diff(profile, axis=0)
    heading = np.arctan2(d[:, 1], d[:, 0])
    turns = abs((np.diff(heading) + math.pi) % math.tau - math.pi)
    kept, last = [0], len(points) - 1
    while kept[-1] < last:
        i = kept[-1]
        best = i + 1
        for j in range(i + 2, last + 1):
            if fixed[j - 1] or (j - i) * turns[i:j - 1].max() > step + 1e-3:
                break
            chord = points[j] - points[i]
            offset = points[i + 1:j] - points[i]
            along = np.clip((offset * chord).sum(2) / (chord * chord).sum(1), 0, 1)
            if np.linalg.norm(offset - along[:, :, None] * chord, axis=2).max() > budget:
                break
            best = j
        kept.append(best)
    return kept


def thin_rows(vertices, faces, locked, axes, step, budget):
    """Drop redundant rings; every removed vertex maps to its own column in a kept ring.

    One chord replaces at most ``step`` radians of the profile and leaves no
    removed vertex farther than ``budget``. End rings, rings with a locked
    vertex and rings where radius or height turns around (the silhouette) stay.
    """
    v = np.asarray(vertices, dtype=float)
    result = SimpleNamespace(faces=dict(enumerate(faces)), changed=set(), target={}, normals={},
                             report=dict(rings=0, thinnable_rings=0, locked_rings=0, removed_rings=0))
    if step <= 0 or budget <= 0 or not axes:
        return result
    around, edges, locked, used = {}, set(), set(locked), set()
    for fi, face in enumerate(faces):
        for a, b in zip(face, face[1:] + face[:1]):
            around.setdefault(a, []).append(fi)
            edges.add((min(a, b), max(a, b)))
    # Exported coordinates scatter by some micrometres; the exact shape is checked per column.
    tolerance = max(5e-6, 1e-4 * float(np.linalg.norm(np.ptp(v, axis=0))))
    for point, direction in axes:
        local = (v - point) @ basis(direction).T
        rings, angle = _rings(local, tolerance, edges)
        result.report['rings'] = max(result.report['rings'], len(rings))
        for chain in _chains(rings, faces, around, angle, edges):
            ids = np.array(chain)
            if used.intersection(ids.ravel().tolist()):
                continue
            used.update(ids.ravel().tolist())
            profile = np.stack((np.hypot(local[ids, 0], local[ids, 1]).mean(1), local[ids, 2].mean(1)), axis=1)
            d = np.diff(profile, axis=0)
            sign = np.where(abs(d) <= tolerance, 0, np.sign(d))
            held = [bool(locked.intersection(ring)) for ring in chain]
            fixed = [True, *(held[1:-1] | (sign[1:] != sign[:-1]).any(1)), True]
            result.report['thinnable_rings'] += len(fixed) - int(sum(fixed))
            result.report['locked_rings'] += sum(held[1:-1])
            kept = _kept(v[ids], profile, fixed, step, budget)
            target = {}
            for i, j in zip(kept, kept[1:]):
                for ring in chain[i + 1:j]:
                    target.update(zip(ring, chain[i]))
            touched = sorted({fi for vi in target for fi in around[vi]})
            new = {fi: [target.get(vi, vi) for vi in faces[fi]] for fi in touched}
            new = {fi: face for fi, face in new.items() if len(set(face)) == 3}
            if not new:
                continue
            before = face_normals(v, [faces[fi] for fi in new])
            if np.any((before * face_normals(v, list(new.values()))).sum(1) <= .5):
                continue
            for fi in touched:
                del result.faces[fi]
            result.faces.update(new)
            result.changed.update(new)
            result.target.update(target)
            result.report['removed_rings'] += len(chain) - len(kept)
    return result
