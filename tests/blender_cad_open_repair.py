"""Run in background Blender: a washer missing one annular face is capped once."""

import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_mesh_tool.geometry import topology
from cad_mesh_tool.open_repair import repair_open_solid

N, R0, R1, H = 24, 0.004, 0.009, 0.002
rng = np.random.default_rng(7)
vertices = []
for z in (0.0, H):
    for r in (R0, R1):
        for k in range(N):
            a = 2 * math.pi * k / N
            # Far from the origin like a placed assembly part; CAD-level 10 nm noise.
            vertices.append([6.98 + r * math.cos(a), -12.83 + r * math.sin(a), 0.17 + z + rng.uniform(-1e-8, 1e-8)])


def ring(z, r, k):
    return (2 if z else 0) * N + (N if r else 0) + k % N


faces = []
for k in range(N):
    for a, b, c, d in (
        (ring(0, 1, k), ring(0, 1, k + 1), ring(1, 1, k + 1), ring(1, 1, k)),  # outer wall
        (ring(0, 0, k + 1), ring(0, 0, k), ring(1, 0, k), ring(1, 0, k + 1)),  # inner wall
        (ring(1, 0, k), ring(1, 1, k), ring(1, 1, k + 1), ring(1, 0, k + 1)),  # top annulus
    ):
        faces += [[a, b, c], [a, c, d]]
snapshot = dict(vertices=vertices, faces=faces, materials=[0] * len(faces))
before = topology(faces)
assert before['boundary'] == 2 * N, before

repaired, report = repair_open_solid(snapshot)
after = topology(repaired['faces'])
assert not any(after[k] for k in ('boundary', 'nonmanifold', 'winding', 'duplicates')), after
assert report['capped_holes'] == 2 and report['collapsed_edges'] == 0, report

v = np.asarray(repaired['vertices'])
caps = np.asarray(repaired['faces'][len(faces):])
area = 0.5 * np.linalg.norm(np.cross(v[caps[:, 1]] - v[caps[:, 0]], v[caps[:, 2]] - v[caps[:, 0]]), axis=1).sum()
expected = 0.5 * N * math.sin(2 * math.pi / N) * (R1 ** 2 - R0 ** 2)
# One annulus, not two overlapping discs.
assert abs(area - expected) < 1e-6 * expected, (area, expected)
# The bottom cap faces down (-Z) like the rest of the outward-wound solid.
normals = np.cross(v[caps[:, 1]] - v[caps[:, 0]], v[caps[:, 2]] - v[caps[:, 0]])
assert np.all(normals[:, 2] < 0), normals[:, 2]
print('PASS open repair caps a washer annulus once')
