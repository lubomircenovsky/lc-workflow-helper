"""Thin out curved surface that feature detection did not recognise.

Half-edge collapse: a vertex merges into an existing neighbour, so no position
is new and ``vertex_map`` stays exact. The worker offers this only to Auto
Lightweight results with a weak reduction, and keeps the outcome only after the
complete ordinary validation. Every collapse must

* leave locked vertices (features, supports, protected and sharp edges) alone,
* follow a crease at a crease vertex, never cut across it,
* keep one closed fan at the remaining vertex and simple planar n-gons,
* keep every removed point within ``budget`` of the new surface, and back,
* turn no face by more than MAX_TURN_DEG from its original direction,
* create no triangle thinner than those it replaces.
"""
import heapq
import math

import numpy as np

from .errors import StageRejected
from .geometry import face_normals, topology
from .precise_distance import point_triangles_squared

MAX_TURN_DEG = 10.
CREASE_DEG = 30.
MAX_CREASE_TURN_DEG = 25.
MIN_QUALITY = 20.
MAX_NORMAL_CHANGE_DEG = 1.
MAX_DEVIATION_RATIO = 1e-4
# Below this relative reduction ordinary reconstruction counts as weak.
WEAK_REDUCTION = .2
# shortcut: caps the time, so dense meshes stay partly reduced; raise it once an evaluation is faster.
MAX_EVALUATIONS = 60_000
FREE_ROLES = {'BACKGROUND_PLANE', 'PROTECTED_OTHER', 'UNCLASSIFIED'}


def wanted(profile, before, after):
    """Whether a finished variant qualifies for this extra stage."""
    return bool(profile.get('auto_reduction') and profile.get('auto_objective') == 'LIGHTWEIGHT'
                and not profile.get('preserve_curve_segmentation') and after > (1 - WEAK_REDUCTION) * before)


def _squared(points, triangles):
    """Squared distance of every point (row) to every triangle (column)."""
    n, m = len(points), len(triangles)
    return point_triangles_squared(np.repeat(points, m, axis=0), np.tile(triangles, (n, 1, 1))).reshape(n, m)


def _double_areas(p):
    cross = np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0])
    return cross, np.sqrt((cross * cross).sum(1))


def _ratios(p, area2):
    edges = p - np.roll(p, -1, axis=1)
    return (edges * edges).sum(2).max(1) / np.maximum(area2, 1e-30)


def _thinness(p, area2):
    return _ratios(p, area2).max()


def _one_fan(corners):
    """True when (previous, next) corners around a vertex form one closed cycle."""
    following = {}
    for a, b in corners:
        if a in following:
            return False
        following[a] = b
    start = current = next(iter(following))
    for count in range(1, len(following) + 1):
        current = following.get(current)
        if current == start:
            return count == len(following) and count >= 3
    return False


class _Surface:
    def __init__(self, vertices, faces, locked, budget):
        self.v = np.asarray(vertices, dtype=float)
        self.faces = {i: list(face) for i, face in enumerate(faces)}
        self.normals = dict(enumerate(face_normals(self.v, faces)))
        self.first = dict(self.normals)
        self.locked, self.budget = locked, budget
        self.around = {}
        for i, face in enumerate(faces):
            for vi in face:
                self.around.setdefault(vi, set()).add(i)
        # Removed points that each face now stands for.
        self.history = {i: [] for i in self.faces}
        self.changed, self.target = set(), {}
        self.evaluations = 0

    @staticmethod
    def corner(face, vi):
        i = face.index(vi)
        return face[i - 1], face[(i + 1) % len(face)]

    def fan(self, _vertex, corners):
        return _one_fan(corners)

    def best(self, u):
        """Cheapest valid collapse of u as (cost, target, new faces, history), or None."""
        return next(iter(self.plans(u)), None)

    # What the greedy loop applies; open surfaces also test their surroundings here.
    accepted = best

    def plans(self, u):
        """All valid collapses of u, cheapest first."""
        if u in self.locked:
            return []
        corners = {f: self.corner(self.faces[f], u) for f in sorted(self.around[u])}
        if not _one_fan(corners.values()):
            return []
        before = {a: f for f, (a, _) in corners.items()}
        after = {b: f for f, (_, b) in corners.items()}
        crease = [x for x in sorted(before) if self.normals[before[x]] @ self.normals[after[x]]
                  < math.cos(math.radians(CREASE_DEG))]
        if len(crease) not in (0, 2):
            return []
        if crease:
            d, e = self.v[u] - self.v[crease[0]], self.v[crease[1]] - self.v[u]
            if d @ e < math.cos(math.radians(MAX_CREASE_TURN_DEG)) * np.linalg.norm(d) * np.linalg.norm(e):
                return []
        plans = [self.plan(u, x, crease) for x in crease or sorted(before)]
        return sorted((p for p in plans if p), key=lambda p: p[:2])

    def plan(self, u, x, crease):
        self.evaluations += 1
        v, around = self.v, sorted(self.around[u])
        new, borders = {}, []
        for f in around:
            face = self.faces[f]
            if x in face:
                if len(face) == 3:
                    continue
                a, b = self.corner(face, u)
                if x not in (a, b) or not self.empty_ear(f, a, u, b):
                    return None
                borders.append((b if x == a else a, x))
                new[f] = [i for i in face if i != u]
            elif len(face) > 3:
                return None
            else:
                new[f] = [x if i == u else i for i in face]
        if crease:
            borders.append((crease[0] if x == crease[1] else crease[1], x))
        ids = [f for f in new if len(new[f]) == 3]
        rest = [self.faces[f] for f in self.around[x] if f not in self.around[u]]
        if not ids or not self.fan(x, [self.corner(face, x) for face in rest + [f for f in new.values() if x in f]]):
            return None
        p = v[[new[f] for f in ids]]
        cross, area2 = _double_areas(p)
        turn = (cross * np.array([self.first[f] for f in ids])).sum(1)
        if np.any(area2 <= 4e-16) or np.any(turn < math.cos(math.radians(MAX_TURN_DEG)) * area2):
            return None
        old = v[[self.faces[f] for f in around if len(self.faces[f]) == 3]]
        if _thinness(p, area2) > max(MIN_QUALITY, _thinness(old, _double_areas(old)[1])):
            return None
        # A crease or n-gon border must stay near its own curve, not just near the surface.
        cost = max((float(_squared(v[[u]], v[[[a, b, b]]])[0, 0]) for a, b in borders), default=0.)
        removed = np.array([v[u]] + [q for f in around for q in self.history[f]])
        forward = _squared(removed, p)
        middle = np.concatenate((p.mean(1), ((p + np.roll(p, -1, axis=1)) / 2).reshape(-1, 3)))
        cost = max(cost, float(forward.min(1).max()), float(_squared(middle, old).min(1).max()))
        if cost > self.budget ** 2:
            return None
        return cost, x, new, [(ids[k], q) for k, q in zip(forward.argmin(1), removed)]

    def empty_ear(self, f, a, u, b):
        """Cutting corner a-u-b off an n-gon must not cross its other vertices."""
        v, normal = self.v, self.normals[f]
        q = v[[i for i in self.faces[f] if i not in (a, u, b)]]
        sides = np.array([np.cross(v[j] - v[i], q - v[i]) @ normal for i, j in ((a, u), (u, b), (b, a))])
        return not np.any((sides >= -1e-15).all(0) | (sides <= 1e-15).all(0))

    def apply(self, u, x, new, history):
        """Replace the faces around u; return the vertices worth evaluating again."""
        around = self.around.pop(u)
        touched = set()
        for f in around:
            face = self.faces[f]
            # Far corners of an n-gon keep their fans; every plan is proved again before use.
            touched.update(face if len(face) == 3 else self.corner(face, u))
        touched.discard(u)
        for f in around:
            for i in self.faces.pop(f):
                if i != u:
                    self.around[i].discard(f)
            del self.history[f]
        for f, face in new.items():
            self.faces[f], self.history[f] = face, []
            self.normals[f] = face_normals(self.v, [face])[0]
            self.changed.add(f)
            for i in face:
                self.around[i].add(f)
        for f, point in history:
            self.history[f].append(point)
        self.target[u] = x
        return touched


def collapse_vertices(vertices, faces, locked, budget):
    """Greedy and deterministic. Returns the finished _Surface."""
    return greedy(_Surface(vertices, faces, set(locked), budget))


def greedy(surface):
    version = dict.fromkeys(surface.around, 0)
    heap = []

    def push(u):
        found = surface.best(u)
        if found:
            heapq.heappush(heap, (found[0], u, version[u]))

    for u in sorted(version):
        # Leave at least half of the evaluations for the collapses themselves.
        if surface.evaluations >= MAX_EVALUATIONS // 2:
            break
        push(u)
    while heap and surface.evaluations < MAX_EVALUATIONS:
        _, u, stamp = heapq.heappop(heap)
        if u in surface.target or stamp != version[u]:
            continue
        # The target's own fan may have changed meanwhile, so prove it again.
        found = surface.accepted(u)
        if found:
            for i in sorted(surface.apply(u, *found[1:])):
                version[i] += 1
                push(i)
    return surface


def moved_normals(out, given, sharp):
    """Fill missing corner normals from the same smooth fan of the kept vertex.

    ``out`` lists the faces, ``given[k]`` the known {vertex: normal} of face k.
    A corner that moved to a vertex must shade like the surface already there;
    its old normal would make Blender mark the fan's edges sharp.
    """
    result, beside = [dict(row) for row in given], {}
    for k, face in enumerate(out):
        for a, b in zip(face, face[1:] + face[:1]):
            beside.setdefault((min(a, b), max(a, b)), []).append(k)
    pending = [(k, i) for k, face in enumerate(out) for i in face if i not in result[k]]
    while pending:
        found = {}
        for k, i in pending:
            for other in _Surface.corner(out[k], i):
                edge = min(i, other), max(i, other)
                normal = next((result[f][i] for f in beside[edge] if i in result[f]), None)
                if edge not in sharp and normal is not None:
                    found[k, i] = normal
                    break
        if not found:
            break
        for (k, i), normal in found.items():
            result[k][i] = normal
        pending = [corner for corner in pending if corner not in found]
    return result


def collapse_mesh(mesh, locked, budget):
    """Vertex collapse of a mesh with ``cad_role`` faces; returns ``(new mesh or None, report)``."""
    def core(vertices, faces, fixed):
        surface = collapse_vertices(vertices, faces, fixed, budget)
        surface.report = dict(evaluations=surface.evaluations,
                              evaluation_limit_reached=surface.evaluations >= MAX_EVALUATIONS)
        return surface
    return _reduce(mesh, locked, core, dict(removed_vertices=0, budget_m=budget))


def thin_mesh_rows(mesh, locked, axes, step, budget, authored=None):
    """The same for whole rings around the given axes, see rings.thin_rows().

    Blender marks every edge between differing custom normals sharp, so a CAD
    fillet arrives with sharp rings nobody authored. ``authored`` lists the
    sharp edges of the true source as vertex pairs (-1: vertex is gone): only
    these, seams and real creases then block a ring. None locks every sharp edge.
    """
    from .rings import thin_rows

    return _reduce(mesh, locked, lambda vertices, faces, fixed: thin_rows(vertices, faces, fixed, axes, step, budget),
                   dict(removed_vertices=0, budget_m=budget), authored)


def _reduce(mesh, locked, core, report, authored=None):
    """Run ``core(vertices, faces, locked)`` and rebuild the mesh with all its attributes."""
    import bpy
    from mathutils import Vector

    from .collinear import ALLOWED_ATTRIBUTES, _polygons
    from .mesh_io import ROLES

    if mesh.uv_layers or mesh.shape_keys or any(a.name not in ALLOWED_ATTRIBUTES for a in mesh.attributes):
        return None, dict(report, skipped='Mesh carries extra data')
    vertices = np.array([v.co[:] for v in mesh.vertices], dtype=float)
    source = [list(p.vertices) for p in mesh.polygons]
    roles = [x.value for x in mesh.attributes['cad_role'].data]
    materials = [p.material_index for p in mesh.polygons]
    corner = [{v: tuple(mesh.corner_normals[li].vector) for v, li in zip(p.vertices, p.loop_indices)}
              for p in mesh.polygons]
    locked, material = set(locked), {}
    for fi, face in enumerate(source):
        for vi in face:
            if ROLES[roles[fi]] not in FREE_ROLES or material.setdefault(vi, materials[fi]) != materials[fi]:
                locked.add(vi)
    for edge in mesh.edges:
        if edge.use_seam or authored is None and edge.use_edge_sharp:
            locked.update(edge.vertices)
    if authored is not None:
        locked.update(i for edge in authored for i in edge if i >= 0)
        beside = {}
        for polygon in mesh.polygons:
            for key in polygon.edge_keys:
                if beside.setdefault(key, polygon.normal).dot(polygon.normal) < math.cos(math.radians(CREASE_DEG)):
                    locked.update(key)
    # A quad of a curved strip bends when a corner goes, so it works as two triangles.
    mesh.calc_loop_triangles()
    work = [(face, fi) for fi, face in enumerate(source) if len(face) != 4]
    work += [(list(t.vertices), t.polygon_index) for t in mesh.loop_triangles if len(source[t.polygon_index]) == 4]
    surface = core(vertices, [face for face, _ in work], locked)
    target = surface.target
    report.update(surface.report, removed_vertices=len(target))
    if not target:
        return None, report
    touched = {fi for i, (_, fi) in enumerate(work) if i not in surface.faces or i in surface.changed}
    out = [(face, fi) for fi, face in enumerate(source) if fi not in touched]
    unchanged = len(out)
    for i in sorted(surface.faces):
        face, fi = surface.faces[i], work[i][1]
        if fi not in touched:
            continue
        polygons = [range(3)]
        if len(face) > 3:
            polygons = _polygons(vertices[face], surface.normals[i])
            if polygons is None:
                raise StageRejected('Vertex reduction left an n-gon without a clean triangulation')
        out.extend(([face[k] for k in polygon], fi) for polygon in polygons)
    counts = topology([face for face, _ in out])
    if (counts['boundary'] != topology(source)['boundary']
            or any(counts[key] for key in ('nonmanifold', 'winding', 'duplicates'))):
        raise StageRejected('Vertex reduction changed topology')
    kept = [i for i in range(len(vertices)) if i not in target]
    remap = {old: new for new, old in enumerate(kept)}
    result = bpy.data.meshes.new(mesh.name + '_Collapsed')
    result.from_pydata(vertices[kept].tolist(), [], [[remap[i] for i in face] for face, _ in out])
    result.update()
    if result.validate(verbose=False):
        bpy.data.meshes.remove(result)
        raise StageRejected('Blender had to repair the collapsed mesh')
    for item in mesh.materials:
        result.materials.append(item)
    result.attributes.new('cad_role', 'INT', 'FACE').data.foreach_set('value', [roles[fi] for _, fi in out])
    flags = {tuple(sorted(e.vertices)): (e.use_seam, e.use_edge_sharp) for e in mesh.edges}
    expected = [flags.get(tuple(sorted(kept[i] for i in edge.vertices)), (False, False)) for edge in result.edges]

    def set_flags():
        for edge, (seam, sharp) in zip(result.edges, expected):
            edge.use_seam, edge.use_edge_sharp = seam, sharp

    set_flags()
    given = moved_normals([face for face, _ in out],
                          [{i: corner[fi][i] for i in face if i in corner[fi]} for face, fi in out],
                          {edge for edge, (_, sharp) in flags.items() if sharp})
    at = {}
    for row in corner:
        for i, normal in row.items():
            at.setdefault(i, []).append(normal)

    def final(i):
        while i in target:
            i = target[i]
        return i

    def nearest(i, fi, normal):
        """Behind a shading split: the normal at vertex i most like the replaced corner's."""
        old = next((corner[fi][j] for j in source[fi] if j in target and final(j) == i), normal)
        return max(at[i], key=lambda n: np.dot(n, old))

    normals = []
    for polygon, (face, fi), known in zip(result.polygons, out, given):
        polygon.material_index, polygon.use_smooth = materials[fi], True
        normals.extend(known.get(i) or nearest(i, fi, polygon.normal) for i in face)
    result.normals_split_custom_set(normals)
    # Thinned round strips may get new shading splits, like those they had before.
    free = set() if authored is None else {
        tuple(sorted((remap[a], remap[b])))
        for face, _ in out[unchanged:] for a, b in zip(face, face[1:] + face[:1])}
    changed_flags = any(
        edge.use_edge_sharp != sharp and not (edge.use_edge_sharp and tuple(sorted(edge.vertices)) in free)
        for edge, (_, sharp) in zip(result.edges, expected))
    if changed_flags:
        # Blender marks edges between differing normals sharp. The authored
        # flags win, provided the shading survives without the extra ones.
        set_flags()
    if changed_flags or authored is not None:
        result.update()
        if any(item.vector.dot(normal) < math.cos(math.radians(MAX_NORMAL_CHANGE_DEG))
               for item, normal in zip(result.corner_normals, map(Vector, normals))):
            bpy.data.meshes.remove(result)
            raise StageRejected('Sharp edges and corner normals cannot both be kept')
    report['vertex_map'] = [remap.get(i, -1) for i in range(len(vertices))]
    return result, report
