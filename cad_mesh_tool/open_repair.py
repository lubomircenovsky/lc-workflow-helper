"""Opt-in repair of an open or non-manifold solid before Auto reconstruction.

Two narrow operations, each checked against the topology it must produce:

* collapse source edges no longer than ``weld_m`` that touch a defect edge
  (an unwelded CAD seam vertex); the lower-index vertex keeps its position;
* cap boundary loops that lie in one plane, grouping coplanar loops so a
  missing annulus between concentric circles is filled with even-odd rule.

Anything else (curved holes, cracks between distinct vertices) is refused.
A repaired body is never PASS: Auto reports it as REVIEW with this report.
"""
import math

import numpy as np

from .geometry import face_normals, topology

DEFECTS = ('boundary', 'nonmanifold', 'winding', 'duplicates')


def _edge_faces(faces):
    result = {}
    for fi, face in enumerate(faces):
        for a, b in zip(face, face[1:] + face[:1]):
            result.setdefault((min(a, b), max(a, b)), []).append(fi)
    return result


def _collapse_short_edges(v, faces, weld_m):
    edges = _edge_faces(faces)
    bad = {vi for e, owners in edges.items() if len(owners) != 2 for vi in e}
    parent = list(range(len(v)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    members = {i: [i] for i in range(len(v))}
    collapsed = []
    for a, b in sorted(edges):
        if (a in bad or b in bad) and np.linalg.norm(v[a] - v[b]) <= weld_m:
            ra, rb = root(a), root(b)
            if ra == rb:
                continue
            keep, gone = min(ra, rb), max(ra, rb)
            group = members[keep] + members[gone]
            # A chain of short edges must not drag a vertex further than weld_m.
            if np.max(np.linalg.norm(v[group] - v[keep], axis=1)) > weld_m:
                continue
            parent[gone] = keep
            members[keep] = group
            del members[gone]
            collapsed.append((a, b))
    remap = [root(i) for i in range(len(v))]
    moves = np.linalg.norm(v - v[remap], axis=1) if len(v) else np.zeros(0)
    kept, dropped = [], []
    for fi, face in enumerate(faces):
        mapped = [remap[i] for i in face]
        (dropped if len(set(mapped)) < len(mapped) else kept).append((fi, mapped))
    # A collapsed sliver can leave two opposite copies of one triangle: an
    # internal fin, removed as a pair. Same-winding copies are not repairable.
    by_key = {}
    for fi, face in kept:
        by_key.setdefault(tuple(sorted(face)), []).append((fi, face))
    result = []
    for copies in by_key.values():
        if len(copies) == 1:
            result.append(copies[0])
        elif len(copies) == 2 and topology([copies[0][1], copies[1][1]])['winding'] == 0:
            dropped.extend(copies)
        else:
            raise ValueError('Collapsed edges leave duplicate faces')
    result.sort()
    return remap, result, collapsed, [fi for fi, _ in dropped], float(moves.max(initial=0.0))


def _loops(faces):
    nxt = {}
    for face in faces:
        for a, b in zip(face, face[1:] + face[:1]):
            nxt[(a, b)] = True
    starts = {}
    for a, b in nxt:
        if (b, a) not in nxt:
            if b in starts:
                raise ValueError('Open boundary branches at a vertex')
            starts[b] = a  # boundary runs opposite to the face edge
    loops, seen = [], set()
    for first in sorted(starts):
        if first in seen:
            continue
        loop, current = [], first
        while current not in seen:
            seen.add(current)
            loop.append(current)
            if current not in starts:
                raise ValueError('Open boundary does not close')
            current = starts[current]
        if current != first:
            raise ValueError('Open boundary does not close')
        loops.append(loop)
    return loops


def _inside(point, ring):
    x, y = point
    hit = False
    for (x1, y1), (x2, y2) in zip(ring, np.roll(ring, -1, axis=0)):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            hit = not hit
    return hit


def _cap(v, loops, plane_tol):
    from mathutils import Vector
    from mathutils.geometry import delaunay_2d_cdt

    planes = []
    for loop in loops:
        p = v[loop]
        c = p.mean(0)
        normal = np.linalg.svd(p - c)[2][2]
        if np.max(abs((p - c) @ normal)) > plane_tol:
            raise ValueError(f'A {len(loop)}-vertex hole is not planar; repair the source')
        planes.append((normal, float(c @ normal)))
    # A loop joins a group when all its points lie in the group's first plane;
    # comparing fitted normals alone splits a washer into two overlapping discs.
    groups = []
    for index, loop in enumerate(loops):
        for group in groups:
            n0, d0 = planes[group[0]]
            if np.max(abs(v[loop] @ n0 - d0)) <= plane_tol:
                group.append(index)
                break
        else:
            groups.append([index])
    loop_dir = {(a, b) for loop in loops for a, b in zip(loop, loop[1:] + loop[:1])}
    caps, cap_loops = [], []
    for group in groups:
        normal = planes[group[0]][0]
        axis = np.eye(3)[int(np.argmin(abs(normal)))]
        u = np.cross(normal, axis)
        u /= np.linalg.norm(u)
        w = np.cross(normal, u)
        ids = [vi for li in group for vi in loops[li]]
        points = np.column_stack((v[ids] @ u, v[ids] @ w))
        rings, edges, offset = [], [], 0
        for li in group:
            n = len(loops[li])
            rings.append(points[offset:offset + n])
            edges.extend((offset + i, offset + (i + 1) % n) for i in range(n))
            offset += n
        _, _, tris, orig, _, _ = delaunay_2d_cdt([Vector(q) for q in points], edges, [], 0, 1e-9, True)
        if any(len(ref) != 1 for ref in orig):
            raise ValueError('Coplanar holes overlap or touch; repair the source')
        inner = []
        for tri in tris:
            local = [orig[i][0] for i in tri]
            if sum(_inside(points[local].mean(0), ring) for ring in rings) % 2:
                inner.append([ids[i] for i in local])
        # CDT triangles share one 2D orientation; the loop edges decide its
        # sign separately for each connected patch of this plane.
        patch = list(range(len(inner)))

        def find(i):
            while patch[i] != i:
                patch[i] = patch[patch[i]]
                i = patch[i]
            return i

        by_edge = {}
        for k, tri in enumerate(inner):
            for a, b in zip(tri, tri[1:] + tri[:1]):
                other = by_edge.setdefault((min(a, b), max(a, b)), k)
                if other != k:
                    patch[find(k)] = find(other)
        flip, rim = {}, {}
        for k, tri in enumerate(inner):
            for a, b in zip(tri, tri[1:] + tri[:1]):
                if (b, a) in loop_dir:
                    flip[find(k)] = True
                edge = (a, b) if (a, b) in loop_dir else (b, a) if (b, a) in loop_dir else None
                if edge is not None:
                    rim[find(k)] = min(rim.get(find(k), edge), edge)
        for k, tri in enumerate(inner):
            caps.append(tri[::-1] if flip.get(find(k)) else tri)
            # Provenance of an interior triangle comes from its own patch's rim.
            cap_loops.append(rim[find(k)])
    return caps, cap_loops, [len(loops[i]) for group in groups for i in group]


def repair_open_solid(snapshot, weld_m=2e-4):
    """Return (repaired snapshot, report) or raise ValueError with the reason."""
    faces = [list(face) for face in snapshot['faces']]
    if any(len(face) != 3 for face in faces):
        raise ValueError('Source repair needs a triangulated solid')
    if snapshot.get('user_protected_faces'):
        raise ValueError('Source repair is not available with user-protected faces')
    v = np.asarray(snapshot['vertices'], dtype=float)
    if len(faces) < 4:
        raise ValueError(f'Open fragment of {len(faces)} face(s) is not a solid; it stays unchanged in the source')
    remap, kept, collapsed, dropped, max_move = _collapse_short_edges(v, faces, weld_m)
    work = [face for _, face in kept]
    if len(work) < 4:
        raise ValueError('Source repair would leave no solid')
    loops = _loops(work)
    diagonal = float(np.linalg.norm(np.ptp(v, axis=0)))
    caps, cap_loops, cap_sizes = _cap(v, loops, max(1e-7, 1e-7 * diagonal)) if loops else ([], [], [])
    merged = work + caps
    after = topology(merged)
    if any(after[key] for key in DEFECTS):
        raise ValueError('Source repair could not close the solid: ' + ', '.join(
            f'{after[key]} {key}' for key in DEFECTS if after[key]))
    t = np.asarray(merged)
    area2 = np.linalg.norm(np.cross(v[t[:, 1]] - v[t[:, 0]], v[t[:, 2]] - v[t[:, 0]]), axis=1)
    if not np.all(area2 > 1e-18):
        raise ValueError('Source repair would create a zero-area face')
    # Compact vertices; a merged vertex keeps every original provenance id.
    used = sorted({vi for face in merged for vi in face})
    index = {vi: i for i, vi in enumerate(used)}
    out_faces = [[index[vi] for vi in face] for face in merged]
    origins = [kept_fi for kept_fi, _ in kept]
    loop_owner = {}
    for fi, face in zip(origins, work):
        for a, b in zip(face, face[1:] + face[:1]):
            loop_owner[(b, a)] = fi
    for tri, loop_edge in zip(caps, cap_loops):
        # A rim triangle copies its neighbour; an interior one its patch's rim.
        owner = next((loop_owner[e] for e in zip(tri, tri[1:] + tri[:1]) if e in loop_owner),
                     loop_owner[loop_edge])
        origins.append(owner)
    source_ids = snapshot.get('source_face_ids', list(range(len(faces))))
    repaired = dict(
        snapshot,
        vertices=v[used].tolist(),
        faces=out_faces,
        triangles=out_faces,
        triangle_polygons=list(range(len(out_faces))),
        materials=[snapshot['materials'][fi] for fi in origins],
        source_face_ids=[source_ids[fi] for fi in origins],
        normals=[n.tolist() for n in face_normals(v[used], out_faces) for _ in range(3)],
    )
    if snapshot.get('cad_roles'):
        roles = snapshot['cad_roles']
        repaired['cad_roles'] = [roles[fi] for fi in origins[:len(work)]] + ['UNCLASSIFIED'] * len(caps)
    sharp = {(min(index[remap[a]], index[remap[b]]), max(index[remap[a]], index[remap[b]]))
             for a, b in snapshot.get('sharp_edges', ())
             if remap[a] != remap[b] and remap[a] in index and remap[b] in index}
    if caps:
        normals = face_normals(v, merged)
        owners = _edge_faces(merged)
        limit = math.cos(math.radians(30.0))
        for k in range(len(work), len(merged)):
            for a, b in zip(merged[k], merged[k][1:] + merged[k][:1]):
                other = [fi for fi in owners[(min(a, b), max(a, b))] if fi != k]
                if other and other[0] < len(work) and normals[k] @ normals[other[0]] < limit:
                    sharp.add((min(index[a], index[b]), max(index[a], index[b])))
    repaired['sharp_edges'] = [list(e) for e in sorted(sharp)]
    groups = snapshot.get('source_vertex_groups')
    ids = snapshot.get('source_vertex_ids', list(range(len(v))))
    members = {}
    for vi in range(len(v)):
        if remap[vi] in index:
            members.setdefault(index[remap[vi]], []).extend(groups[vi] if groups else [ids[vi]])
    repaired['source_vertex_ids'] = [members[i][0] for i in range(len(used))]
    if groups is not None or any(len(m) > 1 for m in members.values()):
        repaired['source_vertex_groups'] = [sorted(members[i]) for i in range(len(used))]
    report = dict(
        collapsed_edges=len(collapsed),
        max_vertex_move_m=max_move,
        removed_faces=len(dropped),
        capped_holes=len(cap_sizes),
        cap_triangles=len(caps),
        weld_limit_m=weld_m,
    )
    return repaired, report


def describe(report):
    if report.get('method') == 'self_union':
        from .self_union import describe as describe_union

        return describe_union(report)
    parts = []
    if report['collapsed_edges']:
        parts.append(f"{report['collapsed_edges']} short edge(s) collapsed "
                     f"(max {report['max_vertex_move_m'] * 1000:.2f} mm)")
    if report['capped_holes']:
        parts.append(f"{report['capped_holes']} planar hole(s) capped")
    return 'Source repaired before reconstruction: ' + ', '.join(parts or ['no change']) + '.'
