"""Blender mesh IO and strictly role-restricted editable delivery."""

import hashlib, json, math
import bpy, bmesh, numpy as np
from .errors import GeometricConflict, StageRejected

ROLES = [
    'UNCLASSIFIED',
    'DETAIL_REBUILT',
    'PERIMETER_RING',
    'BACKGROUND_PLANE',
    'PROTECTED_OTHER',
    'PERIMETER_STRAIGHT',
    'LOCKED_FEATURE',
]


def source_geometry(obj):
    """Use exactly the same local-coordinate seam test for preflight and capture."""
    from .seams import exact_seams

    faces = [list(poly.vertices) for poly in obj.data.polygons]
    vertices = [list(v.co) for v in obj.data.vertices]
    seams = exact_seams(vertices, faces)
    return vertices, faces, seams


def source_topology(obj):
    from .geometry import topology

    _, faces, seams = source_geometry(obj)
    return topology(seams['faces'] if seams else faces)


def topology_problem(obj, preserve_nonmanifold=False):
    return _topology_problem(obj, source_topology(obj), preserve_nonmanifold)


def _topology_problem(obj, counts, preserve_nonmanifold):
    blocked = (
        ('boundary', 'winding', 'duplicates')
        if preserve_nonmanifold
        else ('boundary', 'nonmanifold', 'winding', 'duplicates')
    )
    problems = {key: counts[key] for key in blocked if counts[key]}
    if not problems:
        return ''
    detail = ', '.join(f'{key}={count}' for key, count in problems.items())
    return f'{obj.name}: CAD source must be a closed manifold mesh ({detail}). Merge split vertices if needed, then repair and inspect the remaining topology.'


def fingerprint_data(obj):
    """Everything of the source that a reconstruction reads. Key order is part of the hash."""
    role = obj.data.attributes.get('cad_role')
    data = dict(
        v=[list(v.co) for v in obj.data.vertices],
        f=[list(p.vertices) for p in obj.data.polygons],
        n=[list(n.vector) for n in obj.data.corner_normals],
        matrix=[list(r) for r in obj.matrix_world],
        materials=[p.material_index for p in obj.data.polygons],
        sharp_edges=[list(e.vertices) for e in obj.data.edges if e.use_edge_sharp],
        cad_role=(
            [value.value for value in role.data]
            if role and role.domain == 'FACE' and role.data_type == 'INT'
            else None
        ),
    )
    from .protected import faces_from_mesh

    if obj.data.get('cad_step_cylinders'):
        data['step_cylinders'] = obj.data['cad_step_cylinders']
        step = obj.data.attributes.get('cad_step_face')
        if step and step.domain == 'FACE' and step.data_type == 'INT':
            data['step_faces'] = [x.value for x in step.data]
    protected = faces_from_mesh(obj.data)
    if protected:
        # Only present when authored, so unprotected sources keep their hashes.
        data['cad_protected'] = protected
    return data


def fingerprint(obj):
    return hashlib.sha256(json.dumps(fingerprint_data(obj), separators=(',', ':')).encode()).hexdigest()


def capture(obj, preserve_nonmanifold=False, check_topology=True, join_open_seams=False):
    """Read-only snapshot of a source mesh.

    ``join_open_seams`` (Auto) also joins exact seams of a mesh that stays open
    elsewhere. It cannot be combined with the closed-topology check.
    """
    if join_open_seams and check_topology:
        raise ValueError('Partial seam joining cannot replace the source topology check')
    if obj.type != 'MESH' or obj.modifiers:
        raise ValueError('Requires a mesh without unevaluated modifiers')
    if bpy.context.mode != 'OBJECT':
        raise ValueError('Object mode required')
    local, faces, seams = source_geometry(obj)
    if join_open_seams and seams is None:
        from .seams import partial_seams

        seams = partial_seams(local, faces)
    if check_topology and not seams:
        from .geometry import topology

        problem = _topology_problem(obj, topology(faces), preserve_nonmanifold)
        if problem:
            raise ValueError(problem)
    obj.data.calc_loop_triangles()
    scale = bpy.context.scene.unit_settings.scale_length
    from .geometry import face_normals

    m = np.array(obj.matrix_world, dtype=float)
    v = np.array(local)
    world = (v @ m[:3, :3].T + m[:3, 3]) * scale
    # Authored split normals are not a geometric constraint for reconstruction.
    geometric = face_normals(world, faces)
    n = [normal.tolist() for normal, face in zip(geometric, faces) for _ in face]
    triangles = [list(t.vertices) for t in obj.data.loop_triangles]
    triangle_polygons = [t.polygon_index for t in obj.data.loop_triangles]
    bad = set()
    for tri, fi in zip(triangles, triangle_polygons):
        if len(faces[fi]) <= 4:
            continue
        cross = np.cross(world[tri[1]] - world[tri[0]], world[tri[2]] - world[tri[0]])
        if cross @ geometric[fi] <= max(2e-16, 0.99 * np.linalg.norm(cross)):
            bad.add(fi)
    repaired = {}
    if bad:
        from .geometry import basis, topology
        from .rebuild import tessellation, orient

        for fi in sorted(bad):
            ids = faces[fi]
            points = world[ids] - world[ids].mean(0)
            normal = geometric[fi]
            if np.max(abs(points @ normal)) > 1e-6:
                continue
            uv = (points @ basis(normal).T)[:, :2]
            _, local = tessellation([uv])
            replacement = [
                [ids[i] for i in (face if orient(*uv[face]) > 0 else face[::-1])] for face in local
            ]

            # Change only the read-only surface triangulation. Preserve the
            # polygon's vertices, position, exact boundary and source hash.
            def boundary(fs):
                from collections import Counter

                counts = Counter(tuple(sorted((a, b))) for f in fs for a, b in zip(f, f[1:] + f[:1]))
                return {edge for edge, count in counts.items() if count == 1}

            if (
                boundary(replacement) != boundary([ids])
                or topology(replacement)['nonmanifold']
                or any(
                    np.cross(world[t[1]] - world[t[0]], world[t[2]] - world[t[0]]) @ normal <= 2e-16
                    for t in replacement
                )
            ):
                raise ValueError('Invalid source n-gon triangulation')
            repaired[fi] = replacement
        if repaired:
            kept = [(tri, fi) for tri, fi in zip(triangles, triangle_polygons) if fi not in repaired]
            kept.extend((tri, fi) for fi, ts in repaired.items() for tri in ts)
            triangles = [tri for tri, fi in kept]
            triangle_polygons = [fi for tri, fi in kept]
    role = obj.data.attributes.get('cad_role')
    from .protected import faces_from_mesh
    from .seams import stitch_snapshot

    snapshot = dict(
        name=obj.name,
        source_hash=fingerprint(obj),
        unit_scale=scale,
        vertices=world.tolist(),
        faces=faces,
        triangles=triangles,
        triangle_polygons=triangle_polygons,
        source_triangulation_repaired_faces=sorted(repaired),
        normals=n,
        sharp_edges=[list(sorted(e.vertices)) for e in obj.data.edges if e.use_edge_sharp],
        materials=[p.material_index for p in obj.data.polygons],
        matrix=m.tolist(),
        cad_roles=(
            [ROLES[value.value] for value in role.data]
            if role and role.domain == 'FACE' and role.data_type == 'INT'
            else None
        ),
        user_protected_faces=faces_from_mesh(obj.data),
    )
    if obj.data.get('cad_step_cylinders'):
        from .step_profiles import capture_cylinders

        capture_cylinders(snapshot, obj.data, m, scale)
    return stitch_snapshot(snapshot, seams)


def make_mesh(candidate, name):
    origin = np.array(candidate['vertices']).mean(0)
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata((np.array(candidate['vertices']) - origin).tolist(), [], candidate['faces'])
    mesh.update()
    if mesh.validate(verbose=False):
        bpy.data.meshes.remove(mesh)
        raise GeometricConflict('Blender had to repair candidate mesh')
    for p, mat in zip(mesh.polygons, candidate['materials']):
        p.material_index = mat
        p.use_smooth = True
    sharp = {tuple(edge) for edge in candidate.get('sharp_edges', [])}
    for edge in mesh.edges:
        edge.use_edge_sharp = tuple(sorted(edge.vertices)) in sharp
    role = mesh.attributes.new('cad_role', 'INT', 'FACE')
    role.data.foreach_set('value', [ROLES.index(r) for r in candidate['roles']])
    return mesh, origin


def cleanup(mesh):
    """Return a NEW mesh; retain validated checkpoint and its protected topology.

    Dissolving all edges around a vertex inside a flat background region leaves
    that vertex unused, and Blender drops it. Such interior vertices may be
    removed; every other vertex keeps its exact position. The report's
    ``vertex_map`` maps each input vertex index to its output index (-1 when
    removed), and all protected-face, sharp-edge and normal checks compare
    through that map."""
    result = mesh.copy()
    result.name = mesh.name + '_Editable'
    before_edges = {tuple(sorted(edge.vertices)) for edge in mesh.edges}
    sharp_edges = {tuple(sorted(edge.vertices)) for edge in mesh.edges if edge.use_edge_sharp}
    bm = bmesh.new()
    bm.from_mesh(result)
    bm.faces.ensure_lookup_table()
    bm.verts.ensure_lookup_table()
    source_layer = bm.verts.layers.int.new('cad_cleanup_source_vertex')
    for vertex in bm.verts:
        vertex[source_layer] = vertex.index
    role = bm.faces.layers.int.get('cad_role')
    if role is None:
        bm.free()
        bpy.data.meshes.remove(result)
        raise ValueError('Missing explicit role map')

    def key(ids):
        return tuple(sorted(ids))

    old = {
        key(p.vertices): {
            vi: list(mesh.corner_normals[li].vector) for vi, li in zip(p.vertices, p.loop_indices)
        }
        for p in mesh.polygons
    }
    protected = {
        key(p.vertices): tuple(p.vertices)
        for p in mesh.polygons
        if mesh.attributes['cad_role'].data[p.index].value != ROLES.index('BACKGROUND_PLANE')
    }
    eligible = []
    for e in bm.edges:
        if len(e.link_faces) != 2:
            continue
        a, b = e.link_faces
        if a[role] != ROLES.index('BACKGROUND_PLANE') or b[role] != a[role]:
            continue
        if not e.smooth or e.seam or a.material_index != b.material_index:
            continue
        if a.normal.dot(b.normal) < math.cos(math.radians(0.1)):
            continue
        if max(abs((v.co - a.verts[0].co).dot(a.normal)) for v in b.verts) > 1e-6:
            continue
        # Protect authored corner-normal discontinuities as well as sharp flags.
        ka, kb = key(v.index for v in a.verts), key(v.index for v in b.verts)
        if any(np.dot(old[ka][v.index], old[kb][v.index]) < math.cos(math.radians(0.1)) for v in e.verts):
            continue
        eligible.append(e)
    bmesh.ops.dissolve_edges(bm, edges=eligible, use_verts=False, use_face_split=False)
    bm.to_mesh(result)
    bm.free()
    result.update()
    attribute = result.attributes['cad_cleanup_source_vertex']
    new_to_old = [0] * len(result.vertices)
    attribute.data.foreach_get('value', new_to_old)
    result.attributes.remove(attribute)
    old_to_new = [-1] * len(mesh.vertices)
    for new_index, old_index in enumerate(new_to_old):
        old_to_new[old_index] = new_index

    def old_key(ids):
        return key(new_to_old[i] for i in ids)

    # Blender ear-clipping of a concave n-gon with collinear boundary vertices
    # can create a zero-area or reversed loop triangle. Keep other large n-gons;
    # retriangulate only the offending background polygons with constrained CDT.
    result.calc_loop_triangles()
    vv = np.array([v.co[:] for v in result.vertices])
    from .validate import quality, SLIVER_RATIO

    bad_polys = set()
    ratios, _ = quality(vv, np.array([t.vertices[:] for t in result.loop_triangles]))
    for tri, ratio in zip(result.loop_triangles, ratios):
        p = vv[list(tri.vertices)]
        cross = np.cross(p[1] - p[0], p[2] - p[0])
        poly = result.polygons[tri.polygon_index]
        background = result.attributes['cad_role'].data[poly.index].value == ROLES.index('BACKGROUND_PLANE')
        if background and len(poly.vertices) > 3 and ratio > SLIVER_RATIO:
            bad_polys.add(poly.index)
        elif np.linalg.norm(cross) <= 2e-16 or cross @ np.array(poly.normal) <= 0:
            if not background:
                bpy.data.meshes.remove(result)
                raise StageRejected('Invalid triangulation in protected detail')
            bad_polys.add(poly.index)
    if bad_polys:
        from .geometry import basis, topology
        from .rebuild import tessellation, orient

        faces = []
        face_roles = []
        face_mats = []
        for p in result.polygons:
            ids = list(p.vertices)
            r = result.attributes['cad_role'].data[p.index].value
            if p.index not in bad_polys:
                faces.append(ids)
                face_roles.append(r)
                face_mats.append(p.material_index)
                continue
            frame = basis(p.normal)
            points = ((vv[ids] - vv[ids[0]]) @ frame.T)[:, :2]
            _, triangles = tessellation([points])
            for tri in triangles:
                if orient(*points[tri]) < 0:
                    tri = tri[::-1]
                faces.append([ids[i] for i in tri])
                face_roles.append(r)
                face_mats.append(p.material_index)
        before_top = topology([list(p.vertices) for p in result.polygons])
        after_top = topology(faces)
        if any(before_top[k] != after_top[k] for k in ('boundary', 'nonmanifold', 'winding', 'duplicates')):
            bpy.data.meshes.remove(result)
            raise StageRejected('Local n-gon repair changed topology')
        replacement = bpy.data.meshes.new(result.name + '_Safe')
        replacement.from_pydata(vv.tolist(), [], faces)
        replacement.update()
        attr = replacement.attributes.new('cad_role', 'INT', 'FACE')
        attr.data.foreach_set('value', face_roles)
        for p, mat in zip(replacement.polygons, face_mats):
            p.material_index = mat
        bpy.data.meshes.remove(result)
        result = replacement
    new = {old_key(p.vertices): tuple(p.vertices) for p in result.polygons}
    missing = [k for k in protected if k not in new]
    if missing:
        bpy.data.meshes.remove(result)
        raise StageRejected('Protected faces lost during cleanup: ' + str(len(missing)))
    result_edges = {old_key(edge.vertices): edge for edge in result.edges}
    if not sharp_edges <= result_edges.keys():
        bpy.data.meshes.remove(result)
        raise ValueError('Cleanup removed a protected sharp edge')
    for edge_key in sharp_edges:
        result_edges[edge_key].use_edge_sharp = True
    normals = []
    for p in result.polygons:
        ns = old.get(old_key(p.vertices))
        normals.extend([ns[new_to_old[v]] if ns else list(p.normal) for v in p.vertices])
        p.use_smooth = True
    result.normals_split_custom_set(normals)
    removed = [vi for vi, target in enumerate(old_to_new) if target < 0]
    if any(target >= 0 and (mesh.vertices[vi].co - result.vertices[target].co).length > 0
           for vi, target in enumerate(old_to_new)):
        bpy.data.meshes.remove(result)
        raise StageRejected('Cleanup changed vertices')
    roles = [ROLES[x.value] for x in result.attributes['cad_role'].data]
    after_edges = {old_key(edge.vertices) for edge in result.edges}
    return (
        result,
        roles,
        dict(
            dissolved_edges=len(before_edges - after_edges),
            protected_faces=len(protected),
            protected_faces_lost=len(missing),
            locally_triangulated_ngons=len(bad_polys),
            removed_interior_vertices=len(removed),
            vertex_map=old_to_new,
        ),
    )
