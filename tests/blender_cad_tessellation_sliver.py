"""Plane tessellation stays closed when notch corners lie on one straight edge.

A straight plate edge far from the origin is interrupted by a notch. The notch
corners carry noise below float32 resolution, so the centroid test sometimes
kept a zero-height sliver across the notch mouth (3.051, 2026-12-16).

blender --background --factory-startup --python tests/blender_cad_tessellation_sliver.py
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cad_mesh_tool.rebuild as rebuild


def rings(rng):
    off = np.array([0.0, -1.08])
    d = np.array([0.0875, 1.0])
    d /= np.linalg.norm(d)
    n = np.array([d[1], -d[0]])

    def on(t, depth=0.0):
        return off + t * d - depth * n + rng.normal(0, 1e-8, 2)

    return [np.array([on(0), on(0.18), on(0.18, 0.0054), on(0.25, 0.0054), on(0.25),
                      on(0.40), on(0.40, 0.3), on(0.0, 0.3)])]


def unclosed(trials=400):
    rng = np.random.default_rng(1)
    count = 0
    for _ in range(trials):
        boundaries = rings(rng)
        _, triangles = rebuild.tessellation(boundaries)
        edges = [(i, (i + 1) % len(boundaries[0])) for i in range(len(boundaries[0]))]
        count += not rebuild._closed(triangles, edges)
    return count


assert unclosed() == 0, 'tessellation left an open or doubled edge'
# Nested rings: parity would refill the innermost square. Only sub-float32
# slivers may switch side, so the centroid result (no island) is kept.
square = lambda s: np.array([(-s, -s), (s, -s), (s, s), (-s, s)], dtype=float)
points, nested = rebuild.tessellation([square(3), square(2), square(1)])
assert not any(np.abs(points[f].mean(0)).max() < 1 for f in nested), 'island refilled'
# The fixture must exercise the defect: without the parity fallback it fails.
fallback = rebuild._parity_inside
rebuild._parity_inside = lambda *args: None
try:
    assert unclosed() > 0, 'fixture no longer reproduces the centroid sliver'
finally:
    rebuild._parity_inside = fallback
print('PASS blender_cad_tessellation_sliver')
