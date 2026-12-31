"""Open surfaces are thinned with an exact boundary, or refused with a reason.

blender --background --factory-startup --python-exit-code 1 --python tests/blender_cad_open_surface.py
"""
import json
import math
import sys
import tempfile
from pathlib import Path

import bpy
import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from test_cad_bands import LEVELS, joined, revolved
from cad_mesh_tool import open_surface
from cad_mesh_tool.geometry import topology
from cad_mesh_tool.open_surface import (
    _open_fan, boundary_branches, boundary_edges, named_pairs, run, tolerance, wanted)
from cad_mesh_tool.intersections import intersections
from cad_mesh_tool.validate import point_limits

PROFILE = dict(auto_reduction=80, auto_objective='LIGHTWEIGHT', sample_count=4000, unit_scale=1.,
               source_hash='s', code_hash='c', tool_version='t')


def grid(nx, ny, place, close=False, skip=()):
    """Triangulated nx x ny patch; ``close`` joins the first and last column."""
    columns = nx if close else nx + 1
    vertices = [place(i / nx, j / ny) for j in range(ny + 1) for i in range(columns)]
    faces = []
    for j in range(ny):
        for i in range(nx):
            if (i, j) in skip:
                continue
            a, b = j * columns + i, j * columns + (i + 1) % columns
            faces += [[a, b, b + columns], [a, b + columns, a + columns]]
    used = sorted({i for f in faces for i in f})
    new = {old: k for k, old in enumerate(used)}
    return [vertices[i] for i in used], [[new[i] for i in f] for f in faces]


def ring(radius, u):
    return radius * math.cos(math.tau * u), radius * math.sin(math.tau * u)


def join(*parts):
    vertices, faces = [], []
    for v, f in parts:
        faces += [[i + len(vertices) for i in face] for face in f]
        vertices += v
    return vertices, faces


def body(shape, **extra):
    vertices, faces = shape
    return dict(dict(vertices=[list(v) for v in vertices], faces=faces, triangles=faces, sharp_edges=[],
                     materials=[0] * len(faces), user_protected_faces=[]), **extra)


def reduced(shape, closed=False, **extra):
    """Run one surface; return (manifest, source, result vertices, vertex map)."""
    source = body(shape, **extra)
    assert wanted(PROFILE, topology(source['faces']), source['faces'])
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        manifest = run(directory, source, PROFILE)
        validation = json.loads((directory/'validation_final.json').read_text(encoding='utf8'))
        mapping = json.loads((directory/'vertex_map.json').read_text(encoding='utf8'))['source_to_final']
        assert (directory/'result.blend').stat().st_size and all(validation['checks'].values())
        assert ('closed_oriented' in validation['checks']) == closed
    assert manifest['partial'] and manifest['surface_kind'] == ('CLOSED' if closed else 'OPEN')
    assert manifest['open_edges'] == len(boundary_edges(source['faces']))
    assert manifest['quality']['volume_change_percent']['available'] == closed
    assert closed or not manifest['quality']['wall_thinning_mm']['available']
    print('OPEN', manifest['before']['t'], '->', manifest['final']['t'], manifest['open_surface'], flush=True)
    return manifest, source, mapping


def refused(shape, message):
    with tempfile.TemporaryDirectory() as temp:
        try:
            run(Path(temp), body(shape), PROFILE)
        except ValueError as error:
            assert message in str(error), error
            assert not (Path(temp)/'manifest.json').exists()
        else:
            raise AssertionError('Accepted: ' + message)


assert _open_fan([(1, 2), (2, 3)]) and _open_fan([(2, 3), (1, 2)]) and _open_fan([(1, 2)])
for corners in ([(1, 2), (2, 1)], [(1, 2), (3, 4)], [(1, 2), (1, 3)], [(1, 2), (2, 3), (3, 2)]):
    assert not _open_fan(corners), corners

sheet = grid(12, 12, lambda u, v: (u, v, 0.))
annulus = grid(32, 5, lambda u, v: (*ring(.5 + v, u), 0.), close=True)
cylinder = grid(64, 8, lambda u, v: (*ring(.5, u), v), close=True)
curved = grid(14, 14, lambda u, v: (u, v, .02 * u * u + .05 * v))
results = {}
for name, shape, loops in (('sheet', sheet, 1), ('annulus', annulus, 2), ('cylinder', cylinder, 2), ('curved', curved, 1)):
    results[name] = manifest = reduced(shape)[0]
    assert manifest['open_loops'] == loops and manifest['final']['t'] < .8 * manifest['before']['t'], name
assert results['sheet']['final']['v'] <= 49  # The 48 outline vertices, all collinear per side, need one inside.
# Nothing to remove is a valid, unchanged result.
manifest, _, _ = reduced(grid(6, 1, lambda u, v: (u, v, 0.)))
assert manifest['final']['t'] == manifest['before']['t'] == 12

# A narrow slit stays open and nothing bridges it.
manifest, _, _ = reduced(grid(12, 12, lambda u, v: (u, v, 0.), skip={(6, j) for j in range(2, 10)}))
assert manifest['open_loops'] == 2

# A fin ends 0.02 mm below the middle of a shallow dome: lowering the dome there would cut into it.
def dome(u, v):
    return u, v, -.025 * ((u - .5) ** 2 + (v - .5) ** 2)


vault = grid(16, 16, dome)
fin = grid(12, 2, lambda u, v: (.505, (2 + 12 * u) / 16, dome(.505, (2 + 12 * u) / 16)[2] - 2e-5 - .1 * v))
manifest, source, mapping = reduced(join(vault, fin))
assert manifest['open_surface']['collisions_avoided'] > 0 and not manifest['open_surface']['rejected_stages']
assert manifest['open_loops'] == 2 and manifest['final']['t'] < .8 * manifest['before']['t']
# Without the local test the final validation refuses the whole first attempt.
collides, open_surface._OpenSurface.collides = open_surface._OpenSurface.collides, lambda *_: False
manifest, _, _ = reduced(join(vault, fin))
assert 'no_detected_intersections' in manifest['open_surface']['rejected_stages'][0]
open_surface._OpenSurface.collides = collides

# A failed distance only locks the faces around its worst sample; the full budget is kept.
checked, attempts = open_surface._checked, []


def far_once(source, *rest):
    result = checked(source, *rest)
    attempts.append(result)
    if len(attempts) == 1:
        point = np.array(source['vertices'])
        result['checks']['sampled_distance'] = False
        result['distance']['source_to_result'].update(
            within_limits=False, worst_budget_sample_centered_m=(point[84] - point.mean(0)).tolist())
    return result


open_surface._checked = far_once
manifest, source, mapping = reduced(sheet)
open_surface._checked = checked
report = manifest['open_surface']
assert len(attempts) == 2 and report['rejected_stages'] == ['validation failed: sampled_distance']
assert report['budget_m'] == report['epsilon_m'] and 0 < report['locked_near_failure'] < 30 and mapping[84] >= 0
attempts[0]['checks']['no_detected_intersections'] = False
assert not open_surface.near_failure(source, attempts[0])

# Circles of an outer wall go from 24 to 12 segments with their own tolerance, on the wall only.
shaft = joined(revolved([*LEVELS[:2], (2, 0), *LEVELS[2:]]))
shaft = shaft[0].tolist(), shaft[1]
manifest, source, mapping = reduced(shaft)
report, sag = manifest['open_surface'], 2 * (1 - math.cos(math.pi / 12))
assert report['bands']['bands'] == 1 and report['bands']['removed_vertices'] == 36 and not report['bands']['rejected_stages']
assert report['bands']['accepted'][0]['segment_deg'] == 30 and report['bands']['accepted'][0]['tangent_error_deg'] == 0
assert manifest['sampled_max_mm'] > 1000 * report['epsilon_m'] and manifest['sampled_max_mm'] <= 1.01 * sag
assert [sum(mapping[i] >= 0 for i in range(k, k + 24)) for k in range(0, 120, 24)] == [24, 12, 0, 12, 24]
band = dict(hole_deviation_m=1e-3, surface=[[[0, 0, 0], [1, 0, 0], [0, 1, 0]]], flat=[], trims=[],
            band=[(1e-3, 1e-3, [[[0, 0, 0], [1, 0, 0], [1, 0, 0]]])])
points = np.array([[.5, 5e-4, 0], [.5, 5e-4, 5e-4], [.5, .4, 0], [.5, -5e-4, 0]])
assert point_limits(points, 1e-5, [band]).tolist() == [1e-3, 1e-5, 1e-5, 1e-5]
assert point_limits(points, 1e-5, [band, dict(band, band=[(6e-4, 1e-3, band['band'][0][2])])])[0] == 6e-4
# Inside one band the nearest part decides: here a flat part that starts where the steep one ends.
parts = dict(band, band=[*band['band'], (1e-4, 1e-4, [[[0, 1e-6, 0], [1, 1e-6, 0], [0, 1, 0]]])])
assert point_limits(points, 1e-5, [parts]).tolist() == [1e-4, 1e-5, 1e-4, 1e-5]
# A point may move farther along the band than it may leave the surface.
slope = dict(band, band=[(1e-4, 1e-3, band['band'][0][2])])
assert point_limits(points, 1e-5, [slope]).tolist() == [1e-4, 1e-5, 1e-5, 1e-5]
# A flat end keeps epsilon within that reach, except where its outline was trimmed.
flat = dict(band, flat=band['surface'], trims=[[[.4, 0, 0], [.45, 6e-4, 0], [.6, 0, 0]]])
near_end = np.array([[.45, 5e-4, 0], [.7, 5e-4, 0]])
assert point_limits(near_end, 1e-5, [band]).tolist() == [1e-3, 1e-3]
assert point_limits(near_end, 1e-5, [flat]).tolist() == [1e-3, 1e-5]


# A failed collapse keeps the validated bands; failed bands leave the ordinary collapse.
def without(stage):
    def fails(*arguments):
        result = checked(*arguments)
        halved_only = len(arguments[3].vertices) == len(shaft[0]) - 36
        if (stage == 'bands') == (halved_only and not failed):
            failed.append(stage)
            result['checks']['no_new_slivers'] = False
        return result
    failed = []
    open_surface._checked = fails
    try:
        return reduced(shaft)[0]['open_surface'], failed
    finally:
        open_surface._checked = checked


collapse = open_surface.reduce_open
open_surface.reduce_open = lambda *a: (_ for _ in ()).throw(ValueError('collapse refused'))
report = reduced(shaft)[0]['open_surface']
open_surface.reduce_open = collapse
assert report['bands']['bands'] == 1 and set(report['rejected_stages']) == {'collapse refused'}
report, failed = without('bands')
assert failed and report['bands']['bands'] == 0 and report['bands']['rejected_stages'] == ['validation failed: no_new_slivers']

# Protected faces, sharp edges and material borders stay complete.
columns = 13
inside = [f for f, face in enumerate(sheet[1]) if all(3 * columns <= i < 6 * columns for i in face)]
_, source, mapping = reduced(sheet, user_protected_faces=inside)
assert all(mapping[i] >= 0 for f in inside for i in source['faces'][f])
line = [[6 * columns + i, 6 * columns + i + 1] for i in range(12)]
_, _, mapping = reduced(sheet, sharp_edges=line)
assert all(mapping[i] >= 0 for edge in line for i in edge)
_, _, mapping = reduced(sheet, materials=[int(f >= 12 * 12) for f in range(len(sheet[1]))])
assert all(mapping[i] >= 0 for edge in line for i in edge)

# Triangles that already intersect stay with one ring around them; the rest is thinned.
def kept_faces(source, mapping, faces):
    return all(mapping[i] >= 0 for f in faces for i in source['faces'][f])


plate = grid(12, 12, lambda u, v: (u, .3 + .4 * v, .4 * u - .27))
crossed = join(sheet, plate)
manifest, source, mapping = reduced(crossed)
report, points = manifest['open_surface'], np.array(source['vertices'])
hits = intersections(points - points.mean(0), np.array(source['triangles']))['intersections']
touched = {i for hit in hits for side in 'ab' for i in source['faces'][hit[side]]}
ring_faces = [f for f, face in enumerate(source['faces']) if touched.intersection(face)]
assert report['intersections'] == dict(source=len(hits), source_single_precision=len(hits), result=len(hits),
                                       added_by_precision=0, lost_by_precision=0)
assert report['source_intersections_kept'] == len(hits) > 0 and report['faces_kept'] == len(ring_faces)
assert kept_faces(source, mapping, ring_faces) and f'{len(hits)} intersecting' in manifest['summary']
assert manifest['final']['t'] < .8 * manifest['before']['t'] and manifest['quality']['new_intersections']['value'] == 0
# A pair that appears, disappears, changes its kind or cannot be identified is not the source's.
corners = [[0, 1, 2], [3, 4, 5], [6, 7, 8]]
pair, same = [dict(a=0, b=1, type='proper_crossing')], range(9)
assert named_pairs(pair, corners, same) == named_pairs([dict(pair[0], a=1, b=2)], [corners[2], corners[1], [2, 0, 1]], same)
for other in ([], pair + [dict(pair[0], b=2)], [dict(pair[0], b=2)], [dict(pair[0], type='coplanar_positive_area')]):
    assert named_pairs(pair, corners, same) != named_pairs(other, corners, same)
try:
    named_pairs(pair, corners + [[1, 2, 0]], same)
except ValueError as error:
    assert 'cannot be told' in str(error)
else:
    raise AssertionError('Ambiguous triangle accepted')
# The final validation notices a changed pair on its own.
names, open_surface.named_pairs = named_pairs, lambda hits, triangles, _: len(triangles)
manifest, source, mapping = reduced(crossed)
assert manifest['open_surface']['taken_over'] and manifest['final']['t'] == manifest['before']['t']
assert any('source_intersections_unchanged' in text for text in manifest['open_surface']['rejected_stages'])
open_surface.named_pairs = names

# A closed solid with intersections stays closed; with no safe collapse it is taken over unchanged.
def block(size, shift, n=6):
    vertices, faces = {}, []
    for axis in range(3):
        for side in (0, n):
            for a in range(n):
                for b in range(n):
                    quad = []
                    for i, j in ((a, b), (a + 1, b), (a + 1, b + 1), (a, b + 1)):
                        point = [i, j]
                        point.insert(axis, side)
                        quad.append(vertices.setdefault(tuple(point), len(vertices)))
                    quad = quad if (side == n) == (axis != 1) else quad[::-1]
                    faces += [[quad[0], quad[1], quad[2]], [quad[0], quad[2], quad[3]]]
    return [tuple(shift[k] + size[k] * p[k] / n for k in range(3)) for p in vertices], faces


solid = join(block((1, 1, 1), (0, 0, 0)), block((.3, .3, .3), (.37, .41, .87)))
assert not any(topology(solid[1])[key] for key in ('boundary', 'nonmanifold', 'winding', 'duplicates'))
manifest, source, mapping = reduced(solid, closed=True)
assert manifest['final']['t'] < .8 * manifest['before']['t'] and manifest['open_surface']['source_intersections_kept'] > 0
assert 'stays closed' in manifest['summary'] and 'Open surface' not in manifest['summary']
reduce_open = open_surface.reduce_open
open_surface.reduce_open = lambda mesh, fixed, budget, bands: (_ for _ in ()).throw(ValueError('no')) if budget else (
    reduce_open(mesh, fixed, budget, bands))
manifest, source, mapping = reduced(solid, closed=True)
assert manifest['final']['t'] == manifest['before']['t'] and mapping == list(range(len(source['vertices'])))
assert manifest['open_surface']['taken_over'] and reduced(sheet)[0]['open_surface']['taken_over']
open_surface.reduce_open = reduce_open

# All faces stay where the boundary branches: two sheets that share one corner.
vertices, faces = join(sheet, grid(12, 12, lambda u, v: (1 + u, 1 + v, 0.)))
corner, twin = [i for i, p in enumerate(vertices) if p[:2] == (1., 1.)]
branched = vertices, [[corner if i == twin else i for i in face] for face in faces]
branched = vertices[:twin] + vertices[twin + 1:], [[i - (i > twin) for i in face] for face in branched[1]]
assert boundary_branches(boundary_edges(branched[1])) == ({corner}, 1)
assert boundary_branches(boundary_edges(faces)) == (set(), 2)
manifest, source, mapping = reduced(branched)
assert manifest['open_surface']['branched_vertices_kept'] == 1 and manifest['final']['t'] < .8 * manifest['before']['t']
assert kept_faces(source, mapping, [f for f, face in enumerate(source['faces']) if corner in face])

# A fragment is taken over as it is; a degenerate one is refused.
fragment = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)], [[0, 1, 2], [0, 2, 3]]
manifest, _, mapping = reduced(fragment, materials=[0, 1])
assert manifest['open_surface']['fragment_kept'] and mapping == [0, 1, 2, 3] and manifest['final']['t'] == 2
refused(([(0, 0, 0), (1, 0, 0), (2, 0, 0)], [[0, 1, 2]]), 'zero-area')

# A budget below the coordinate precision is refused, not rounded away.
original, PROFILE = PROFILE, dict(PROFILE, auto_reduction=.5)
refused(sheet, 'too low for the coordinate precision')
PROFILE = original
assert not wanted(dict(PROFILE, auto_reduction=0), topology(sheet[1]), sheet[1])
assert not wanted(dict(PROFILE, auto_objective='EDITABLE'), topology(sheet[1]), sheet[1])
assert math.isclose(tolerance(1., 80), 1e-4) and tolerance(1., 40) < 3e-5 and tolerance(1., 100) == 2e-4
print('PASS blender_cad_open_surface')
