"""Rejoin exact CAD export seams on a snapshot, before solid partitioning."""
from collections import Counter, defaultdict

from .geometry import topology, vertex_fans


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


def _boundary(faces):
    """Directed boundary edges of one mesh, in face order."""
    edges = {}
    for face in faces:
        for a, b in zip(face, face[1:] + face[:1]):
            key = (min(a, b), max(a, b))
            edges[key] = (a, b) if key not in edges else None
    return [edge for edge in edges.values() if edge is not None]


def _roots(count, joins):
    parent = list(range(count))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for (a, b), (c, d) in joins:
        for u, v in ((a, d), (b, c)):
            u, v = root(u), root(v)
            parent[max(u, v)] = min(u, v)
    return [root(i) for i in range(count)]


def _new_defects(faces, joined, roots):
    """Merged vertices touching a defect the unjoined mesh did not have."""
    bad, edges, owners = set(), defaultdict(list), {}
    for old, new in zip(faces, joined):
        if len(set(new)) != len(new) and len(set(old)) == len(old):
            bad.update(new)
        # Two different source faces must not become one face or its reverse.
        if owners.setdefault(frozenset(new), frozenset(old)) != frozenset(old):
            bad.update(new)
        for a, b, c, d in zip(old, old[1:] + old[:1], new, new[1:] + new[:1]):
            edges[(min(c, d), max(c, d))].append(((min(a, b), max(a, b)), c < d))
    for key, uses in edges.items():
        if ((len(uses) > 2 or len(uses) == 2 and uses[0][1] == uses[1][1])
                and len({source for source, _ in uses}) > 1):
            bad.update(key)
    if not bad:
        allowed = Counter()
        for vertex, count in vertex_fans(faces).items():
            allowed[roots[vertex]] += count - 1
        bad.update(v for v, count in vertex_fans(joined).items() if count - 1 > allowed[v])
    size = Counter(roots)
    return {v for v in bad if size[v] > 1}


def partial_seams(vertices, faces):
    """Join every unambiguous exact seam and leave all other boundaries open.

    Auto only: the result may still be open, so it must never replace the
    strict exact_seams() topology test. Same pairing rule (two boundary edges,
    identical end coordinates, opposite winding). Joins that would create a
    collapsed or duplicate face, a non-manifold or inconsistently wound edge or
    a pinched vertex are undone. Returns None when nothing can be joined.
    """
    groups = defaultdict(list)
    for a, b in _boundary(faces):
        x, y = tuple(vertices[a]), tuple(vertices[b])
        if x != y:
            groups[(min(x, y), max(x, y))].append((a, b))
    joins = [pair for pair in groups.values()
             if len(pair) == 2 and tuple(vertices[pair[0][0]]) == tuple(vertices[pair[1][1]])]
    # shortcut: at most 32 undo rounds, a mesh with longer conflict chains stays unjoined.
    for _ in range(32):
        if not joins:
            return None
        roots = _roots(len(vertices), joins)
        joined = [[roots[i] for i in face] for face in faces]
        bad = _new_defects(faces, joined, roots)
        if not bad:
            break
        joins = [pair for pair in joins if roots[pair[0][0]] not in bad and roots[pair[0][1]] not in bad]
    else:
        return None
    kept = [i for i, root in enumerate(roots) if root == i]
    indices = {vi: i for i, vi in enumerate(kept)}
    remap = [indices[root] for root in roots]
    repaired = [[remap[i] for i in face] for face in faces]
    return dict(kept=kept, remap=remap, faces=repaired, pairs=len(joins),
                open_edges=len(_boundary(repaired)),
                unjoined_matches=sum(len(g) > 1 for g in groups.values()) - len(joins))


def rejoined_edges(faces, seams):
    """Source boundary edges (sorted vertex pairs) that the joined copy closed."""
    remap = seams['remap']
    still_open = {tuple(sorted(edge)) for edge in _boundary(seams['faces'])}
    return {tuple(sorted(edge)) for edge in _boundary(faces)
            if tuple(sorted(remap[i] for i in edge)) not in still_open}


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
                exact_seams=dict(pairs=seams['pairs'], merged_vertices=len(remap) - len(groups),
                                 **{k: seams[k] for k in ('open_edges', 'unjoined_matches') if k in seams}))
