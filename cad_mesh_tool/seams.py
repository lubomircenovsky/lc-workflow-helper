"""Rejoin exact CAD export seams on a snapshot, before solid partitioning."""
from collections import defaultdict

from .geometry import topology


def exact_seams(vertices, faces):
    """Return a compact map only for unambiguous oppositely wound boundary pairs.

    Vertex proximity is never sufficient. Closed shells, point contacts,
    ambiguous edges and partially repairable inputs retain their original IDs.
    """
    edges = {}
    for face in faces:
        for a, b in zip(face, face[1:] + face[:1]):
            key = (min(a, b), max(a, b))
            edges[key] = (a, b) if key not in edges else None
    boundary = [edge for edge in edges.values() if edge is not None]
    if not boundary:
        return None
    pairs = defaultdict(list)
    for a, b in boundary:
        x, y = tuple(vertices[a]), tuple(vertices[b])
        if x == y:
            return None
        pairs[(min(x, y), max(x, y))].append((a, b))

    parent = list(range(len(vertices)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for pair in pairs.values():
        if len(pair) != 2:
            return None
        (a, b), (c, d) = pair
        if tuple(vertices[a]) != tuple(vertices[d]):
            return None
        for u, v in ((a, d), (b, c)):
            u, v = root(u), root(v)
            parent[max(u, v)] = min(u, v)

    kept = [i for i in range(len(vertices)) if root(i) == i]
    indices = {vi: i for i, vi in enumerate(kept)}
    remap = [indices[root(i)] for i in range(len(vertices))]
    repaired = [[remap[i] for i in face] for face in faces]
    if any(len(set(f)) != len(f) for f in repaired):
        return None
    counts = topology(repaired)
    if any(counts[k] for k in ('boundary', 'nonmanifold', 'winding', 'duplicates')):
        return None
    return dict(kept=kept, remap=remap, faces=repaired, pairs=len(pairs))


def stitch_snapshot(snapshot, seams):
    """Preserve face ordering, corner data, original fingerprint and provenance."""
    if seams is None:
        return snapshot
    remap = seams['remap']
    sharp = {tuple(sorted((remap[a], remap[b]))) for a, b in snapshot.get('sharp_edges', [])}
    groups = [[] for _ in seams['kept']]
    for vi, new in enumerate(remap):
        groups[new].append(vi)
    return dict(snapshot, vertices=[snapshot['vertices'][i] for i in seams['kept']],
                faces=seams['faces'], sharp_edges=[list(e) for e in sorted(sharp)],
                triangles=[[remap[i] for i in tri] for tri in snapshot['triangles']],
                source_vertex_groups=groups,
                exact_seams=dict(pairs=seams['pairs'], merged_vertices=len(remap) - len(groups)))
