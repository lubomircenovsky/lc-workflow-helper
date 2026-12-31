"""Guarded repair of one closed solid whose own surface crosses itself.

Auto only, after the ordinary source check has already refused the solid. The
worker runs Blender's exact self-union on a temporary centered copy. A union
removes surface buried inside the material, so the original may be far from the
result, but only where it is provably inside. verify() accepts the copy when no
outer surface moved, nothing was invented or filled, and the topology is kept.
A repaired solid is always REVIEW.
"""
import numpy as np

from .geometry import face_normals, topology, vertex_fans
from .intersections import intersections
from .quality import area, closed, volume

# Relative caps against the original solid; never raise them to accept a part.
MAX_VOLUME_CHANGE = 1e-4
MAX_AREA_GAIN = 1e-3
# Buried surface disappears. Measured on real overlaps: up to 0.31 % of the
# area and 0.27 % of the diagonal deep.
MAX_AREA_LOSS = 5e-3
MAX_BURIED_DEPTH_RATIO = 5e-3
# Outer surface deviation: fraction of the bounding diagonal, and an absolute ceiling.
MAX_DEVIATION_RATIO = 1e-4
MAX_DEVIATION_M = 5e-5
# Closed fragments beside the solid: total unsigned volume against the original.
MAX_DEBRIS_VOLUME = 2e-6
# Same limit as validate.no_degenerate_triangles.
MIN_TRIANGLE_AREA = 1e-16
SAMPLES = 20000
# Any direction works; this one is unlikely to lie in a CAD plane.
PROBE = np.array([.5398, .6271, .5616]) / np.linalg.norm([.5398, .6271, .5616])


class Refused(ValueError):
    """The solid stays blocked; ``measured`` keeps what was known by then."""

    def __init__(self, message, measured=None):
        super().__init__(message)
        self.measured = measured or {}


def check_eligible(body, shared_interface=False):
    """Raise Refused for every input this repair is not meant for."""
    faces = body['faces']
    if any(len(face) != 3 for face in faces):
        raise Refused('the solid is not triangulated')
    if not closed(faces):
        raise Refused('the solid is not closed and consistently wound')
    if len(set(body['materials'])) != 1:
        raise Refused('the solid has several materials')
    if body.get('user_protected_faces'):
        raise Refused('the solid has user-protected faces')
    if 'step_faces' in body or 'step_cylinders' in body:
        raise Refused('the solid carries STEP surface data')
    if any(role != 'UNCLASSIFIED' for role in body.get('cad_roles') or ()):
        raise Refused('the solid carries CAD roles of an earlier result')
    # Only one of the two solids of an interface has reversed faces.
    if shared_interface or body.get('reversed_source_faces'):
        raise Refused('the solid shares an interface with another solid')


def _shape(faces):
    """Topology numbers that a repair must not change."""
    from .solids import manifold_groups

    counts = topology(faces)
    used = {vi for face in faces for vi in face}
    return dict(euler=len(used) - counts['edges'] + len(faces), components=len(manifold_groups(faces)),
                pinched_vertices=sum(count > 1 for count in vertex_fans(faces).values()))


def winding(points, v, t):
    """Generalized winding number of each point; an integer off a closed surface.

    Sums solid angles, so unlike ray casting no direction can hit an edge.
    """
    result = np.zeros(len(points))
    corners = v[np.asarray(t)]
    step = max(1, 400_000 // max(1, len(corners)))
    for start in range(0, len(points), step):
        origin = points[start:start + step, None]
        a, b, c = corners[None, :, 0] - origin, corners[None, :, 1] - origin, corners[None, :, 2] - origin
        la, lb, lc = np.linalg.norm(a, axis=2), np.linalg.norm(b, axis=2), np.linalg.norm(c, axis=2)
        numerator = (a * np.cross(b, c)).sum(2)
        denominator = la * lb * lc + (a * b).sum(2) * lc + (b * c).sum(2) * la + (c * a).sum(2) * lb
        result[start:start + step] = np.arctan2(numerator, denominator).sum(1) / (2 * np.pi)
    return result


def compare_surfaces(v, t, w, u, limit):
    """Sampled two-way comparison of an original (v, t) with a closed result (w, u).

    An original sample farther than ``limit`` from the result is buried when it
    is inside the result, otherwise it is lost outer surface. Returns the
    numbers and the buried points.
    """
    from .precise_distance import accurate_distances
    from .validate import _surface, distance, quality, samples

    # Vertices, edge midpoints, triangle centers, then SAMPLES area samples.
    points = samples(v, t, quality(v, t)[1], SAMPLES)
    d = accurate_distances(points, *_surface(w, u))
    back = distance(samples(w, u, quality(w, u)[1], SAMPLES), v, t, surface=_surface(v, t))['max_mm'] / 1000
    far = np.flatnonzero(d > limit)
    inside = winding(points[far], w, u) > .5
    buried = np.zeros(len(points), dtype=bool)
    buried[far[inside]] = True
    return dict(result_to_source_m=back, source_to_result_m=float(d[~buried].max(initial=0)),
                deviation_limit_m=limit, samples=len(points), exposed_samples=int(np.sum(~inside)),
                buried_samples=int(buried.sum()), buried_depth_m=float(d[buried].max(initial=0)),
                buried_area_ratio=float(buried[-SAMPLES:].mean())), points[buried]


def drop_debris(w, faces, original_volume):
    """Keep the dominant shell of a union that also returned closed numerical slivers.

    Exact self-union leaves lens-shaped shells between nearly coincident walls.
    Each must be closed and touch the dominant shell along an edge, and all of
    them together must have no relevant volume. Returns (faces, debris, report).
    """
    from .solids import independent_components

    groups = independent_components(faces)
    main = max(groups, key=len)
    kept = [faces[i] for i in main]
    parts = [[faces[i] for i in group] for group in groups if group is not main]
    if not parts or not all(closed(part) for part in [kept] + parts):
        raise Refused('the self-union is not a closed, consistently wound manifold')

    def edges(part):
        return {frozenset(edge) for face in part for edge in zip(face, face[1:] + face[:1])}

    border = edges(kept)
    total = sum(abs(volume(w, np.asarray(part))) for part in parts) / max(abs(original_volume), 1e-30)
    report = dict(debris_fragments=len(parts), debris_triangles=sum(len(part) for part in parts),
                  debris_volume=total)
    if any(not border & edges(part) for part in parts):
        raise Refused('the self-union splits off a separate solid', report)
    if not total <= MAX_DEBRIS_VOLUME:
        raise Refused(f'split-off fragments hold {total:.1e} of the volume, more than {MAX_DEBRIS_VOLUME:.0e}',
                      report)
    return kept, [face for part in parts for face in part], report


def split_point_contacts(w, faces):
    """Give every edge-connected face fan its own copy of the vertex.

    Exact Boolean merges places where the surface touches itself in one point.
    That pinches the vertex and lowers the Euler number without any change of
    shape. Copies keep identical coordinates; nothing may merge them later by
    distance. Returns (vertices, faces, number of added copies).
    """
    pinched = {vi for vi, count in vertex_fans(faces).items() if count > 1}
    if not pinched:
        return w, faces, 0
    faces, points, around = [list(face) for face in faces], list(w), {}
    for fi, face in enumerate(faces):
        for vi in pinched.intersection(face):
            around.setdefault(vi, []).append(fi)
    for vi in sorted(pinched):
        left, first = around[vi], True
        while left:
            fan, rim = [left[0]], set(faces[left[0]]) - {vi}
            left = left[1:]
            while True:
                fresh = [fi for fi in left if rim.intersection(faces[fi])]
                if not fresh:
                    break
                fan += fresh
                rim.update(i for fi in fresh for i in faces[fi] if i != vi)
                left = [fi for fi in left if fi not in fresh]
            if not first:
                for fi in fan:
                    faces[fi][faces[fi].index(vi)] = len(points)
                points.append(points[vi])
            first = False
    return np.array(points), faces, len(points) - len(w)


def verify(v, t, w, u, debris=None, allow_fused=False):
    """Compare the union (w, u) with the centered original (v, t); raise Refused or return numbers.

    ``debris`` holds (vertices, triangles) of fragments dropped by drop_debris().
    """
    faces, result = np.asarray(t).tolist(), np.asarray(u).tolist()
    before = _shape(faces)
    report = dict(triangles_before=len(faces), triangles_after=len(result), before=before)
    if len(result) < 4 or not np.all(np.isfinite(w)):
        raise Refused('the self-union returned no usable solid', report)
    if not closed(result):
        raise Refused('the self-union is not a closed, consistently wound manifold', report)
    after = report['after'] = _shape(result)
    # Overlapping walls that fuse add handles. A lost handle is never a fused wall.
    fused = after['euler'] < before['euler'] and debris is None
    report['fused_overlaps'] = (before['euler'] - after['euler']) // 2 if fused else 0
    for key, label in (('components', 'the number of separate shells'),
                       ('euler', 'the Euler number (holes or handles)'),
                       ('pinched_vertices', 'the number of pinched vertices')):
        if before[key] == after[key]:
            continue
        hint = ''
        if key == 'euler' and fused:
            if allow_fused:
                continue
            hint = '; Allow Fused Overlaps (Run Settings) permits this change'
        raise Refused(f'the self-union changes {label} from {before[key]} to {after[key]}{hint}', report)
    p = w[u]
    areas = np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1) / 2
    if not np.all(areas > MIN_TRIANGLE_AREA):
        raise Refused('the self-union creates zero-area triangles', report)
    old_volume, new_volume = volume(v, t), volume(w, u)
    if old_volume <= 0 or new_volume <= 0:
        raise Refused('the solid is not oriented outward', report)
    report['volume_change'] = abs(new_volume - old_volume) / old_volume
    report['area_change'] = (area(w, u) - area(v, t)) / area(v, t)
    for label, value, limit in (('volume change', report['volume_change'], MAX_VOLUME_CHANGE),
                                ('area gain', report['area_change'], MAX_AREA_GAIN),
                                ('area loss', -report['area_change'], MAX_AREA_LOSS)):
        if not value <= limit:
            raise Refused(f'{label} {value:.2e} exceeds {limit:.0e}', report)
    remaining = len(intersections(w, u)['intersections'])
    if remaining:
        raise Refused(f'{remaining} intersecting triangle pairs remain', report)
    diagonal = float(np.linalg.norm(np.ptp(v, axis=0)))
    limit = min(MAX_DEVIATION_RATIO * diagonal, MAX_DEVIATION_M)
    compared, buried = compare_surfaces(v, t, w, u, limit)
    report.update(compared, buried_depth_limit_m=MAX_BURIED_DEPTH_RATIO * diagonal)
    if not report['result_to_source_m'] <= limit:
        raise Refused(f"surface deviation {report['result_to_source_m'] * 1000:.4f} mm of the self-union "
                      f'exceeds {limit * 1000:.4f} mm', report)
    if report['exposed_samples']:
        raise Refused(f"surface deviation: outer surface is lost at {report['exposed_samples']} sampled points",
                      report)
    if not report['buried_depth_m'] <= report['buried_depth_limit_m']:
        raise Refused(f"removed surface lies {report['buried_depth_m'] * 1000:.3f} mm deep, more than "
                      f"{report['buried_depth_limit_m'] * 1000:.3f} mm", report)
    if len(buried):
        # Everything inside the result must already have been material. Probing
        # both sides of a buried wall exposes a gap that the union filled.
        probes = np.vstack((buried + limit / 4 * PROBE, buried - limit / 4 * PROBE))
        empty = probes[winding(probes, v, t) < .5]
        if len(empty) and debris is not None:
            # Gaps already counted and capped as debris are the only exception.
            empty = empty[abs(winding(empty, *debris)) < .5]
        if len(empty):
            raise Refused(f'the self-union fills empty space at {len(empty)} sampled points', report)
    return report


def map_sharp_edges(v, sharp_edges, w, faces, same):
    """Carry sharp edges to the union, including edges split at a crossing.

    ``same`` maps an original vertex to its unchanged copy. Returns the sharp
    edges and how many originals are not covered over their full length.
    """
    edges = {tuple(sorted((a, b))) for face in faces for a, b in zip(face, face[1:] + face[:1])}
    neighbors = {}
    for a, b in edges:
        neighbors.setdefault(a, []).append(b)
        neighbors.setdefault(b, []).append(a)
    tolerance = 2e-7 * float(np.linalg.norm(np.ptp(v, axis=0)))
    result, incomplete = set(), 0
    for a, b in sharp_edges:
        direct = tuple(sorted((same.get(a, -1), same.get(b, -1))))
        if direct in edges:
            result.add(direct)
            continue
        direction = v[b] - v[a]
        length = float(np.linalg.norm(direction))
        if length <= tolerance:
            incomplete += 1
            continue
        along = np.clip((w - v[a]) @ direction / length, 0, length)
        near = np.flatnonzero(np.linalg.norm(w - v[a] - along[:, None] * direction / length, axis=1) <= tolerance)
        on_line = set(near.tolist())
        pieces = {(i, j) for i in on_line for j in neighbors.get(i, ()) if i < j and j in on_line}
        result.update(pieces)
        covered = sum(abs(along[i] - along[j]) for i, j in pieces)
        incomplete += int(covered < length - 4 * tolerance)
    return sorted(result), incomplete


def _edit_union(obj):
    import bpy

    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    status = bpy.ops.mesh.intersect_boolean(operation='UNION', use_self=True, solver='EXACT')
    bpy.ops.object.mode_set(mode='OBJECT')
    return status


def _modifier_union(obj):
    import bpy

    # Without an operand collection the modifier unions the mesh with itself.
    modifier = obj.modifiers.new('CAD self-union', 'BOOLEAN')
    modifier.operation = 'UNION'
    modifier.solver = 'EXACT'
    modifier.operand_type = 'COLLECTION'
    modifier.use_self = True
    modifier.use_hole_tolerant = True
    return bpy.ops.object.modifier_apply(modifier=modifier.name)


def _run_union(v, faces, operation):
    """Self-union and triangulate in a temporary mesh. No vertices are merged by distance."""
    import bmesh
    import bpy

    mesh = bpy.data.meshes.new('CAD self-union')
    obj = bpy.data.objects.new('CAD self-union', mesh)
    layer = bpy.context.view_layer
    active, selected = layer.objects.active, list(bpy.context.selected_objects)
    try:
        mesh.from_pydata(v.tolist(), [], faces)
        mesh.update()
        bpy.context.scene.collection.objects.link(obj)
        for other in selected:
            other.select_set(False)
        obj.select_set(True)
        layer.objects.active = obj
        if operation(obj) != {'FINISHED'}:
            raise Refused('Blender could not compute the self-union')
        bm = bmesh.new()
        try:
            bm.from_mesh(obj.data)
            bmesh.ops.triangulate(bm, faces=list(bm.faces))
            bm.verts.index_update()
            return (np.array([x.co[:] for x in bm.verts], dtype=float).reshape(-1, 3),
                    [[x.index for x in face.verts] for face in bm.faces])
        finally:
            bm.free()
    except RuntimeError as error:
        raise Refused(f'Blender could not compute the self-union: {error}') from error
    finally:
        if obj.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        mesh = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.meshes.remove(mesh)
        for other in selected:
            other.select_set(True)
        layer.objects.active = active


def _exact_union(v, faces):
    return _run_union(v, faces, _edit_union)


def _hole_tolerant_union(v, faces):
    return _run_union(v, faces, _modifier_union)


def _compact(w, faces):
    used = sorted({vi for face in faces for vi in face})
    index = {vi: i for i, vi in enumerate(used)}
    return w[used], [[index[vi] for vi in face] for face in faces]


def _attempt(v, t, union, allow_fused):
    """Run one union; return verified (vertices, faces, unchanged vertex map, report)."""
    points, faces = union(v, t.tolist())
    if len(faces) < 4 or any(len(set(face)) != 3 for face in faces):
        raise Refused('the self-union returned no usable solid')
    points, debris, dropped = np.array(points, dtype=float), None, {}
    if not closed(faces):
        faces, fragments, dropped = drop_debris(points, faces, volume(v, t))
        debris = points, fragments
    w, faces = _compact(points, faces)
    if not _shape(t.tolist())['pinched_vertices']:
        # An original that is pinched itself keeps its own vertices comparable.
        w, faces, dropped['point_contacts'] = split_point_contacts(w, faces)
    # Blender stores 32-bit coordinates. Put untouched vertices back exactly.
    copies, originals = {}, {}
    for coordinates, table in ((w, copies), (v, originals)):
        for i, point in enumerate(coordinates.astype(np.float32).tolist()):
            table.setdefault(tuple(point), []).append(i)
    same = {ids[0]: copies[key][0] for key, ids in originals.items()
            if len(ids) == 1 and len(copies.get(key, ())) == 1}
    for old, new in same.items():
        w[new] = v[old]
    try:
        report = verify(v, t, w, np.asarray(faces), debris, allow_fused)
    except Refused as error:
        error.measured = dict(dropped, **error.measured)
        raise
    return w, faces, same, dict(dropped, **report)


def repair_self_intersections(body, pairs, shared_interface=False, allow_fused=False, unions=None):
    """Return (repaired body, report) or raise Refused. ``body`` is not modified."""
    check_eligible(body, shared_interface)
    original = np.asarray(body['vertices'], dtype=float)
    center = original.mean(0)
    v, t = original - center, np.asarray(body['faces'])
    attempts = []
    for name, union in (unions or dict(exact=_exact_union, hole_tolerant=_hole_tolerant_union)).items():
        try:
            w, faces, same, report = _attempt(v, t, union, allow_fused)
            break
        except Refused as error:
            attempts.append(dict(error.measured, method=name, refused=str(error)))
    else:
        reasons = dict.fromkeys(row['refused'] for row in attempts)
        raise Refused(' / second method: '.join(reasons), dict(attempts=attempts, intersecting_pairs=pairs))
    sharp, incomplete = map_sharp_edges(v, body.get('sharp_edges', ()), w, faces, same)
    report.update(method='self_union', union=name, refused_attempts=attempts, intersecting_pairs=pairs,
                  unchanged_vertices=len(same), sharp_edges_incomplete=incomplete)
    w = w + center
    repaired = dict(body, vertices=w.tolist(), faces=faces, triangles=[list(face) for face in faces],
                    triangle_polygons=list(range(len(faces))),
                    materials=[body['materials'][0]] * len(faces),
                    normals=[n.tolist() for n in face_normals(w, faces) for _ in range(3)],
                    sharp_edges=[list(edge) for edge in sharp], cad_roles=None, user_protected_faces=[],
                    self_union=report)
    # The union has new indices; a stale map would point at unrelated source geometry.
    for key in ('source_face_ids', 'source_vertex_ids', 'source_vertex_groups', 'exact_seams',
                'source_triangulation_repaired_faces'):
        repaired.pop(key, None)
    return repaired, report


def describe(report):
    outer = max(report['result_to_source_m'], report['source_to_result_m']) * 1000
    text = (f"Self-intersections repaired on a working copy: {report['intersecting_pairs']} crossing pairs -> 0, "
            f"volume change {report['volume_change'] * 100:.4f}%, area change {report['area_change'] * 100:+.4f}%, "
            f"outer surface within {outer:.4f} mm")
    if report['buried_samples']:
        text += f", removed inner surface up to {report['buried_depth_m'] * 1000:.3f} mm deep"
    if report['fused_overlaps']:
        text += (f", {report['fused_overlaps']} overlap(s) fused (Euler number {report['before']['euler']} -> "
                 f"{report['after']['euler']})")
    if report.get('point_contacts'):
        text += (f", WARNING: {report['point_contacts']} point contact(s) kept as separate vertices at one position; "
                 'do not use Merge by Distance')
    if report.get('debris_fragments'):
        text += f", {report['debris_fragments']} numerical fragment(s) dropped"
    if report['sharp_edges_incomplete']:
        text += f", {report['sharp_edges_incomplete']} sharp edge(s) not fully carried over"
    return text + '.'


def compare_final(original, vertices, triangles, limit):
    """Measure a finished mesh against the user's own solid; information only."""
    v = np.asarray(original['vertices'], dtype=float)
    center = v.mean(0)
    report, _ = compare_surfaces(v - center, np.asarray(original['triangles']), vertices - center,
                                 np.asarray(triangles), limit)
    report['warning'] = bool(report['exposed_samples'] or report['result_to_source_m'] > limit)
    return report


def describe_final(report):
    worst = max(report['result_to_source_m'], report['source_to_result_m']) * 1000
    text = f'Against the unrepaired source the final outer surface deviates by up to {worst:.4f} mm (sampled).'
    if report['warning']:
        text += f" WARNING: this is above the combined limit of {report['deviation_limit_m'] * 1000:.4f} mm."
    return text
