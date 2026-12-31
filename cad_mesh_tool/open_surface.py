"""Thin out a surface that stays open; nothing is filled or closed.

Auto Lightweight runs this for a solid whose only topological defect is an open
boundary. It is the vertex collapse of collapse.py with three differences:

* every boundary vertex and boundary edge stays exactly as it is, while a
  vertex beside the boundary may still merge into a boundary vertex,
* each collapse is tested against the triangles around it before it is applied;
  one that would touch other geometry is skipped and the rest goes on,
* triangles that already intersect in the source stay exactly as they are, with
  one ring of faces around them; the result must hold the same pairs, no others,
* so do all faces at a vertex where the boundary branches, and a whole fragment
  of fewer than MIN_FACES faces,
* the source has a defect that stays, so a result is always REVIEW.

A closed solid comes here only when its intersections could not be repaired. It
must stay closed. When every attempt fails, the source is taken over unchanged.

Circles and arcs are halved first (bands.py). That result is validated on its
own and stays when the collapse after it fails.
"""
import hashlib
import json
import math
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from .auto_policy import angular_step
from .bands import crosses, halve
from .collapse import MAX_DEVIATION_RATIO, MAX_EVALUATIONS, _one_fan, _reduce, _squared, _Surface, greedy
from .errors import StageRejected
from .geometry import topology, vertex_fans
from .intersections import intersections

SURFACE_KIND = 'OPEN'
MIN_FACES = 4
MAX_FACTOR = 2.
# The budget must stay well above what single precision coordinates can hold.
PRECISION_STEPS = 8
# A halved circle already used its chord error; what merges there later must lie almost exactly on it.
BAND_SHARE = .05
BAND_ATTEMPTS = 5


def wanted(profile, counts, faces):
    """Whether a solid blocked by an open boundary or by its own intersections qualifies."""
    return bool(profile.get('auto_reduction') and profile.get('auto_objective') == 'LIGHTWEIGHT'
                and not any(counts[key] for key in ('nonmanifold', 'winding', 'duplicates')))


def tolerance(diagonal, reduction):
    """Allowed deviation in metres; follows the chord error of the slider's angular step."""
    def chord(value):
        return math.sin(angular_step(value) / 4) ** 2
    return diagonal * MAX_DEVIATION_RATIO * min(chord(reduction) / chord(80), MAX_FACTOR)


def boundary_edges(faces):
    """Oriented edges with a face on one side only."""
    edges = {(a, b) for face in faces for a, b in zip(face, face[1:] + face[:1])}
    return {(a, b) for a, b in edges if (b, a) not in edges}


def boundary_branches(edges):
    """Vertices where the boundary passes more than once, and the number of its connected parts."""
    following = defaultdict(set)
    for a, b in edges:
        following[a].add(b)
        following[b].add(a)
    parts, seen = 0, set()
    for first in following:
        parts += first not in seen
        pending = {first} - seen
        while pending:
            seen |= pending
            pending = {vi for old in pending for vi in following[old]} - seen
    return {vi for vi, count in Counter(vi for edge in edges for vi in edge).items() if count > 2}, parts


def _open_fan(corners):
    """True when (previous, next) corners around a boundary vertex form one open chain."""
    following = dict(corners)
    starts = following.keys() - set(following.values())
    if len(following) != len(corners) or len(starts) != 1:
        return False
    current = starts.pop()
    for _ in following:
        if current not in following:
            return False
        current = following[current]
    # A chain that runs back into itself never leaves ``following``.
    return current not in following


class _OpenSurface(_Surface):
    """``faces`` with more than three corners and ``obstacles`` (triangles) never change."""

    def __init__(self, vertices, faces, locked, budget, border, obstacles):
        super().__init__(vertices, faces, locked, budget)
        self.border, self.collisions, self.bands = border, 0, set()
        # shortcut: one vectorised box scan per test is linear in the surface; use a grid above ~100k triangles.
        self.triangles = np.array([face if len(face) == 3 else [0, 0, 0] for face in faces] + obstacles, dtype=int)
        self.low, self.high = self.v[self.triangles].min(1), self.v[self.triangles].max(1)
        for i, face in enumerate(faces):
            if len(face) > 3:
                self.low[i], self.high[i] = np.inf, -np.inf

    def fan(self, vertex, corners):
        return _open_fan(corners) if vertex in self.border else _one_fan(corners)

    def plan(self, u, x, crease):
        found = super().plan(u, x, crease)
        return None if found and u in self.bands and found[0] > (BAND_SHARE * self.budget) ** 2 else found

    def accepted(self, u):
        for found in self.plans(u):
            if not self.collides(u, found[2]):
                return found
            self.collisions += 1
        return None

    def collides(self, u, new):
        triangles = np.array(list(new.values()))
        points = self.v[triangles].reshape(-1, 3)
        near = ((self.low <= points.max(0) + 2e-9) & (self.high >= points.min(0) - 2e-9)).all(1)
        near[list(self.around[u])] = False
        # Exactly the final validation's test, so both agree.
        return crosses(self.v, triangles, self.triangles[near])

    def apply(self, u, x, new, history):
        around = list(self.around[u])
        touched = super().apply(u, x, new, history)
        self.low[around], self.high[around] = np.inf, -np.inf
        for i, face in new.items():
            self.triangles[i] = face
            self.low[i], self.high[i] = self.v[face].min(0), self.v[face].max(0)
        return touched


def _reduce_open(mesh, locked, budget, reduce, report):
    """Run ``reduce(surface)`` on an open mesh with ``cad_role`` faces; returns ``(new mesh or None, report)``."""
    faces = [list(p.vertices) for p in mesh.polygons]
    border = {vi for edge in boundary_edges(faces) for vi in edge}
    mesh.calc_loop_triangles()
    # An n-gon stays whole: its corners are locked and its triangles are only obstacles.
    large = {i for i, face in enumerate(faces) if len(face) > 4}
    obstacles = [list(t.vertices) for t in mesh.loop_triangles if t.polygon_index in large]

    def core(vertices, work, fixed):
        return reduce(_OpenSurface(vertices, work, fixed, budget, border, obstacles))
    return _reduce(mesh, set(locked) | border | {vi for i in large for vi in faces[i]}, core, report)


def reduce_open(mesh, locked, budget, bands=()):
    """Collapse single vertices; those of halved ``bands`` only where the shape stays."""
    def reduce(surface):
        surface.bands = set(bands)
        greedy(surface)
        surface.report = dict(evaluations=surface.evaluations, collisions_avoided=surface.collisions,
                              evaluation_limit_reached=surface.evaluations >= MAX_EVALUATIONS)
        return surface
    return _reduce_open(mesh, locked, budget, reduce, dict(removed_vertices=0, budget_m=budget))


def halve_bands(mesh, locked, step, diagonal, epsilon, skip):
    """Halve circles and arcs; also returns the changed bands."""
    bands = []

    def reduce(surface):
        halve(surface, step, diagonal, epsilon, skip)
        bands.extend(surface.bands)
        return surface
    return *_reduce_open(mesh, locked, epsilon, reduce, dict(removed_vertices=0)), bands


def boundary_errors(source_faces, source_vertices, faces, vertices, mapping):
    """What changed on the open boundary or in the fans of the kept vertices."""
    before, after = boundary_edges(source_faces), boundary_edges(faces)
    border = sorted({vi for edge in before for vi in edge})
    errors = []
    if any(mapping[vi] < 0 for vi in border):
        return ['boundary vertex removed']
    if len({mapping[vi] for vi in border}) != len(border) or {(mapping[a], mapping[b]) for a, b in before} != after:
        errors.append('boundary edges changed')
    elif not np.array_equal(source_vertices[border], vertices[[mapping[vi] for vi in border]]):
        errors.append('boundary vertex moved')
    fans = vertex_fans(faces)
    if any(mapping[vi] >= 0 and fans.get(mapping[vi]) != count for vi, count in vertex_fans(source_faces).items()):
        errors.append('vertex fan changed')
    return errors


def named_pairs(hits, triangles, mapping):
    """Intersecting pairs by the mapped corners of both triangles, with the kind of intersection."""
    names = [tuple(sorted(mapping[vi] for vi in face)) for face in np.asarray(triangles).tolist()]
    counts = Counter(names)
    if any(counts[names[hit[side]]] > 1 for hit in hits for side in 'ab'):
        raise ValueError('an intersecting triangle cannot be told from another one')
    return {(*sorted((names[hit['a']], names[hit['b']])), hit['type']) for hit in hits}


def near_failure(body, validation, every=False):
    """Source vertices around the worst sample of each failed distance direction, or around ``every`` failed one.

    One ring of faces around the nearest source triangle. Empty unless the
    sampled distance is the only failed check.
    """
    if [name for name, passed in validation['checks'].items() if not passed] != ['sampled_distance']:
        return set()
    center = np.asarray(body['vertices'], dtype=float).mean(0)
    return _around(body, [center + point for d in validation['distance'].values() if not d['within_limits']
                          for point in (d['failed_samples_centered_m'] if every else [d['worst_budget_sample_centered_m']])])


def _around(body, points):
    """Vertices of one ring of faces around the source triangle nearest to each point."""
    vertices, triangles = np.asarray(body['vertices'], dtype=float), np.asarray(body['triangles'])
    near = {vi for point in points
            for vi in triangles[_squared(np.array([point]), vertices[triangles]).argmin()].tolist()}
    return {vi for face in body['faces'] if near.intersection(face) for vi in face}


def _regions(body, bands, mapping, points, triangles):
    """Where validation allows each band its own chord error: only on the faces of that band."""
    vertices, source = np.asarray(body['vertices'], dtype=float), np.asarray(body['triangles'])
    result = []
    for band in bands:
        ids = np.array(sorted({vi for row in band['rows'] for vi in row}))
        kept = np.array([mapping[vi] for vi in ids if mapping[vi] >= 0])
        surface = np.concatenate((vertices[source[np.isin(source, ids).any(1)]],
                                  points[triangles[np.isin(triangles, kept).any(1)]])).tolist()
        result.append(dict(
            hole_deviation_m=band['budget_m'], surface=surface,
            band=[(*limits, vertices[np.array(part)].tolist()) for *limits, part in band['parts']],
            **{key: vertices[np.array(band[key], dtype=int).reshape(-1, 3)].tolist() for key in ('flat', 'trims')}))
    return result


def _checked(body, mesh, origin, final, mapping, epsilon, profile, cycles, hits, cache, bands=()):
    """The ordinary validation with an exact boundary in place of a closed surface."""
    from .mesh_io import ROLES
    from .quality import outline_deviation
    from .self_union import _shape
    from .validate import quality, split_slivers, validate

    roles = [ROLES[x.value] for x in final.attributes['cad_role'].data]
    final.calc_loop_triangles()
    source_points, points = (np.array([v.co[:] for v in item.vertices], dtype=float) for item in (mesh, final))
    triangles = np.array([t.vertices[:] for t in final.loop_triangles])
    result = validate(body, final, origin, roles, [], epsilon, profile['sample_count'], require_reduction=False,
                      source_to_output=mapping, locked_cycles=cycles, cache=cache,
                      hole_deviation_regions=_regions(body, bands, mapping, points + origin, triangles))
    faces = [list(p.vertices) for p in final.polygons]
    # Against the source in the same precision: rounding alone multiplies the ratio of a triangle without width.
    source_triangles = np.asarray(body['triangles'])
    slivers, inherited = split_slivers(source_points, source_triangles, quality(source_points, source_triangles)[0],
                                       points, triangles, quality(points, triangles)[0], mapping)
    result.update(sliver_count=len(slivers), inherited_sliver_count=len(inherited))
    errors = boundary_errors(body['faces'], source_points, faces, points, mapping)
    checks = result['checks']
    opened = bool(boundary_edges(body['faces']))
    if opened:
        del checks['closed_oriented']
    checks.update(
        open_boundary_unchanged=not errors,
        manifold_oriented=not any(result['topology'][k] for k in ('nonmanifold', 'winding', 'duplicates')),
        shells_and_fans_unchanged=_shape(faces) == _shape(body['faces']),
        sharp_edges_unchanged=result['sharp_edges_preserved'],
        no_new_slivers=not result['sliver_count'],
        outline_within_tolerance=outline_deviation(source_points, points)[0] <= epsilon)
    result['boundary_errors'] = errors
    if opened:
        result['topology_policy'] = 'preserve_open_boundary'
    if hits:
        found = result['intersections']['intersections']
        del checks['no_detected_intersections']
        checks['source_intersections_unchanged'] = (
            named_pairs(hits, body['triangles'], mapping) == named_pairs(found, triangles, range(len(points))))
        if checks['source_intersections_unchanged']:
            # What is left of the list are new intersections; the cached query stays complete.
            result['intersections'] = dict(result['intersections'], intersections=[], source_pairs_kept=len(found))
    return result


def _halved(body, mesh, origin, locked, epsilon, profile, cycles, hits):
    """(mesh, vertex map, bands, validation, report) with halved circles and arcs; the mesh is None without any."""
    import bpy

    from .dimensions import keep_wall_thickness

    started = time.perf_counter()
    source = np.asarray(body['vertices'], dtype=float)
    step, diagonal = angular_step(profile['auto_reduction']), float(np.linalg.norm(np.ptp(source, axis=0)))
    skip, rejections, cache = set(), [], {}
    found, report, checking = (None, None, [], None), {}, 0.
    for _ in range(BAND_ATTEMPTS):
        proposed = validation = None
        bands = []
        try:
            proposed, report, bands = halve_bands(mesh, locked, step, diagonal, epsilon, skip)
            if proposed is None:
                break
            mapping, checked = report.pop('vertex_map'), time.perf_counter()
            validation = _checked(body, mesh, origin, proposed, mapping, epsilon, profile, cycles, hits, cache, bands)
            checking += time.perf_counter() - checked
            failed = [name for name, passed in validation['checks'].items() if not passed]
            if failed:
                raise ValueError('validation failed: ' + ', '.join(failed))
            keep_wall_thickness(
                'Band thinning', profile, body, (source, body['triangles']),
                (np.array([v.co[:] for v in proposed.vertices]) + origin,
                 [t.vertices[:] for t in proposed.loop_triangles]), origin,
                1.1 * max(d['max_mm'] for d in validation['distance'].values()) / 1000)
        except (ValueError, StageRejected) as error:
            if proposed is not None:
                bpy.data.meshes.remove(proposed)
            rejections.append(str(error))
            # Every band near a failure goes; when that is all of them, only those near the worst one.
            for every in (True, False):
                near = _around(body, error.points if every else error.points[:2]) if hasattr(error, 'points') else (
                    near_failure(body, validation, every) if validation else set())
                culprits = {band['key'] for band in bands if near.intersection(
                    vi for *_, part in band['parts'] for face in part for vi in face)}
                if len(culprits) < len(bands):
                    break
            if not culprits:
                break
            skip |= culprits
            continue
        found = proposed, mapping, bands, validation
        break
    if found[0] is None:
        report.update(bands=0, removed_vertices=0)
    report.update(rejected_stages=rejections, accepted=[band['summary'] for band in found[2]],
                  seconds=time.perf_counter() - started, validation_seconds=checking)
    return *found, report


def run(directory, body, profile):
    """Write one validated result into ``directory`` (which holds source.json and profile.json).

    Returns the manifest. ValueError says why the surface was refused.
    """
    import bpy
    from mathutils import Matrix

    from .mesh_io import make_mesh
    from .protected import face_cycles, locked_faces, mark_output
    from .quality import safe_measure

    started = time.perf_counter()
    vertices, triangles = np.asarray(body['vertices'], dtype=float), np.asarray(body['triangles'])
    branches, loops = boundary_branches(boundary_edges(body['faces']))
    fragment = len(body['faces']) < MIN_FACES
    p = vertices[triangles]
    if np.any(np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1) <= 4e-16):
        raise ValueError('the source has zero-area triangles')
    epsilon = tolerance(float(np.linalg.norm(np.ptp(vertices, axis=0))), profile['auto_reduction'])
    extent = np.float32(abs(vertices - vertices.mean(0)).max())
    if epsilon < PRECISION_STEPS * float(np.spacing(extent)):
        raise ValueError('Curve Reduction is too low for the coordinate precision of this part')
    hits = source_hits = intersections(vertices - vertices.mean(0), triangles)['intersections']

    def write(name, value):
        (directory/name).write_text(json.dumps(value, indent=2, allow_nan=False), encoding='utf8')

    candidate = dict(body, roles=body.get('cad_roles') or ['UNCLASSIFIED'] * len(body['faces']))
    mesh, origin = make_mesh(candidate, 'CAD_CheckpointMesh')
    protected, count = face_cycles(body), len(vertices)
    if hits:
        # Storing the mesh in single precision may add or drop a bare touch, so the result is
        # compared with the unchanged mesh, and the triangles of both lists stay.
        stored = intersections(np.array([v.co[:] for v in mesh.vertices]) + origin - vertices.mean(0), triangles)
        hits, source_hits = stored['intersections'], hits
    named = [{(hit['a'], hit['b'], hit['type']) for hit in found} for found in (source_hits, hits)]
    crossing = {vi for hit in hits + source_hits for side in 'ab' for vi in triangles[hit[side]].tolist()}
    kept = [face for face in body['faces'] if fragment or not (crossing | branches).isdisjoint(face)]
    cycles = list({tuple(face): face for face in protected + kept}.values())
    locked = {vi for cycle in cycles for vi in cycle}
    base, base_map, bands, base_validation, band_report = _halved(body, mesh, origin, locked, epsilon, profile, cycles, hits)
    start, start_map = base or mesh, base_map or list(range(count))
    halved = {start_map[vi] for band in bands for row in band['rows'] for vi in row} - {-1}
    final = validation = None
    rejections, cache = [], {}
    # Full budget, full budget away from the worst samples, half budget everywhere, the source as it is.
    for share, retry in ((1., False), (1., True), (.5, False), *([] if base else [(0., False)])):
        near = near_failure(body, validation) - locked if retry and validation else set()
        if retry and not near:
            continue
        proposed = None
        try:
            fixed = {start_map[vi] for vi in locked | near} - {-1} if share else set(range(count))
            proposed, report = reduce_open(start, fixed, share * epsilon, halved)
            report.update(locked_near_failure=len(near), taken_over=not share)
            mapping = report.pop('vertex_map', None)
            mapping = [mapping[vi] if mapping and vi >= 0 else vi for vi in start_map]
            proposed = proposed or start.copy()
            validation = _checked(body, mesh, origin, proposed, mapping, epsilon, profile, cycles, hits, cache, bands)
            failed = [name for name, passed in validation['checks'].items() if not passed]
            if failed:
                raise ValueError('validation failed: ' + ', '.join(failed))
        except ValueError as error:
            if proposed is not None:
                bpy.data.meshes.remove(proposed)
            rejections.append(str(error))
            continue
        final = proposed
        break
    if final is None and base:
        final, mapping, validation, report = base, base_map, base_validation, dict(budget_m=epsilon, taken_over=False)
    if final is None:
        write('rejected.json', dict(rejections=rejections, validation=validation))
        raise ValueError(rejections[-1])
    if protected:
        for item, vertex_map in ((mesh, list(range(count))), (final, mapping)):
            mark_output(item, protected, vertex_map)
    final.calc_loop_triangles()
    quality = safe_measure(body, np.array([v.co[:] for v in final.vertices]) + origin,
                           [list(p.vertices) for p in final.polygons],
                           [list(t.vertices) for t in final.loop_triangles], origin, [], mapping, [], validation)
    write('plan.json', dict(features=[]))
    write('perimeters_final.json', [])
    write('validation_final.json', validation)
    write('vertex_map.json', dict(source_to_final=mapping))
    write('quality.json', quality)
    report.update(rejected_stages=rejections, epsilon_m=epsilon, bands=band_report,
                  source_intersections_kept=len(hits), intersections=dict(
                      source=len(source_hits), source_single_precision=len(hits),
                      added_by_precision=len(named[1] - named[0]), lost_by_precision=len(named[0] - named[1]),
                      result=validation['intersections'].get('source_pairs_kept', 0)), branched_vertices_kept=len(branches),
                  fragment_kept=fragment, faces_kept=len(kept))
    write('open_surface.json', report)
    scale = profile['unit_scale']
    matrix = Matrix.Translation(origin / scale) @ Matrix.Scale(1 / scale, 4)
    objects = []
    for item, name, checkpoint in ((mesh, 'CAD_Checkpoint', True), (final, 'CAD_Optimized', False)):
        obj = bpy.data.objects.new(name, item)
        obj.matrix_world = matrix
        obj['cad_checkpoint'] = checkpoint
        objects.append(obj)
    bpy.data.libraries.write(str(directory/'result.blend'), set(objects), fake_user=True)
    edges = topology(body['faces'])['boundary']
    summary = (f'Open surface kept open: {edges} open edge(s) in {loops} loop(s) unchanged, nothing was closed.'
               if loops else 'The solid stays closed; its intersections were not repaired.')
    if hits:
        summary += f' {len(hits)} intersecting triangle pair(s) of the source stay unchanged.'
    if branches:
        summary += f' The boundary still branches at {len(branches)} vertex/vertices.'
    if fragment:
        summary += f' The fragment of {len(body["faces"])} face(s) was taken over unchanged.'
    manifest = dict(
        geometry_status='PASS', coverage_status='REQUIRES_REVIEW', partial=True,
        surface_kind=SURFACE_KIND if loops else 'CLOSED',
        open_edges=edges, open_loops=loops, open_surface=report, summary=summary,
        operation_results=dict(
            circular_holes_detected=0, perimeter_loops_created=0, perimeter_clearances_mm=[],
            perimeter_direct_joins=0, perimeter_skipped=0, curves_reduced=0, segments_reduced=0,
            collapse_triangles_removed=validation['before']['t'] - validation['after']['t']),
        skipped_features=[], stage_fallbacks=[dict(
            stage='Open surface' if loops else 'Source intersections', message=summary, notice=True,
            reason='The source is not closed' if loops else 'The source intersects itself')],
        user_protected_faces=len(locked_faces(body)),
        sampled_max_mm=max(v['max_mm'] for v in validation['distance'].values()),
        quality=quality['metrics'], quality_issue_count=quality['issue_count'],
        before=validation['before'], checkpoint=validation['before'], final=validation['after'],
        objects=[o.name for o in objects],
        result_sha256=hashlib.sha256((directory/'result.blend').read_bytes()).hexdigest(),
        result_matrix_world=[list(row) for row in matrix],
        auto_reduction=profile['auto_reduction'], tool_version=profile['tool_version'],
        source_hash=profile['source_hash'], code_hash=profile['code_hash'],
        elapsed_seconds=time.perf_counter() - started)
    write('manifest.json', manifest)
    Path(directory/'REPORT.md').write_text(
        '# CAD mesh reconstruction\n\nResult: REVIEW.\n\n' + summary + '\n\n'
        f"Triangles: {validation['before']['t']} -> {validation['after']['t']}. "
        f"Allowed deviation {epsilon * 1000:.4f} mm, largest sampled {manifest['sampled_max_mm']:.4f} mm.\n",
        encoding='utf8')
    return manifest
