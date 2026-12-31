"""Halve the segments of circles and arcs of a surface that stays open.

A row is a run of vertices on one circle, joined by equal edges. Rows joined by
regular strips form a band and change together: every second vertex merges into
a neighbour on its own row, so no position is new and both ends of an arc stay.
Which rows may change is decided by what they are:

* a full inner circle, an arc of half a turn and any inner arc that is not
  clearly a fillet or a bend count as openings and keep 99 % of their radius,
* the two sides of a bend change together with equal phase, or not at all,
* a wall whose other side stays may lose 5 % of its thickness.

A band that would fold, thin, intersect or move the outline is put back whole.
Pure NumPy; the caller keeps the outcome only after the complete validation.
"""
import math
from collections import Counter
from types import SimpleNamespace

import numpy as np

from .auto_policy import PROMINENT, visible_step
from .collapse import MAX_TURN_DEG, MIN_QUALITY, _double_areas, _ratios
from .dimensions import MAX_BORE_LOSS, MAX_WALL_ERROR
from .geometry import basis, face_normals, unit
from .intersections import intersections
from .quality import outline_deviation

MIN_TURN, MAX_TURN = math.radians(1.5), math.radians(35)
EQUAL_LENGTH = .02
SAME_AXIS = math.cos(math.radians(1.8))
# Allowed deviation from equal spacing and equal phase, in segments.
SPACING = .1
# shortcut: a fan hub with more neighbours is never a row vertex; raise it if parts need it.
MAX_NEIGHBOURS = 64
HALF_TURN = math.radians(175)
FILLET_SPAN = math.radians(95)
# Sines of the slope of round faces, and the one below which a face lies in the plane
# of an end and must not move at all.
SLOPES, FLAT = (1., .5, .25, .125, .0625), .03
TANGENT = math.cos(math.radians(3))
# Segments twice as long make the faces of a narrow strip twice as thin (longest edge
# to height); that much is allowed up to MAX_THINNESS. validate.py calls 10 000 a sliver.
THINNER, MAX_THINNESS, SLIVER_LIMIT = 2.1, 100., 9_000.


def _triples(v, faces):
    """(a, u, b, turn, axis) of every two equal edges a-u-b with a small turn, in both directions."""
    near = {}
    for face in faces:
        for a, b in zip(face, face[1:] + face[:1]):
            near.setdefault(a, set()).add(b)
            near.setdefault(b, set()).add(a)
    blocks = []
    for u, others in near.items():
        n = len(others)
        if 1 < n <= MAX_NEIGHBOURS:
            others = np.array(sorted(others))
            blocks.append(np.column_stack((np.repeat(others, n), np.full(n * n, u), np.tile(others, n))))
    a, u, b = np.concatenate(blocks).T if blocks else np.empty((3, 0), dtype=int)
    p, q = v[u] - v[a], v[b] - v[u]
    first, second = np.linalg.norm(p, axis=1), np.linalg.norm(q, axis=1)
    axis = np.cross(p, q)
    size = np.linalg.norm(axis, axis=1)
    turn = np.arctan2(size, (p * q).sum(1))
    good = (abs(first - second) <= EQUAL_LENGTH * np.maximum(first, second)) & (turn > MIN_TURN) & (turn < MAX_TURN)
    return a[good].tolist(), u[good].tolist(), b[good].tolist(), turn[good], axis[good] / size[good, None]


def _row(v, ids, full, axis, tolerance):
    """The verified circle through ``ids`` (counterclockwise about its axis), or None."""
    points = v[ids]
    frame = basis(axis)
    local = (points - points[0]) @ frame.T
    fit = np.linalg.lstsq(np.column_stack((2 * local[:, :2], np.ones(len(ids)))),
                          (local[:, :2] ** 2).sum(1), rcond=None)[0]
    arms = local[:, :2] - fit[:2]
    distance = np.hypot(*arms.T)
    radius = float(distance.mean())
    tolerance = min(tolerance, .02 * radius)
    if np.ptp(local[:, 2]) > 2 * tolerance or abs(distance - radius).max() > tolerance:
        return None
    angle = np.unwrap(np.arctan2(arms[:, 1], arms[:, 0]))
    gaps = np.diff(angle, append=angle[0] + math.tau) if full else np.diff(angle)
    theta = float(gaps.mean())
    if theta <= 0 or abs(gaps / theta - 1).max() > SPACING:
        return None
    center = points[0] + np.array([*fit[:2], local[:, 2].mean()]) @ frame
    return SimpleNamespace(ids=ids, full=full, n=len(gaps), theta=theta, span=float(gaps.sum()), axis=frame[2],
                           center=center, radius=radius, low=0., high=0.)


def find_rows(v, faces, tolerance):
    a, u, b, turn, axis = _triples(v, faces)
    starts, count = {}, len(u)
    for i in range(count):
        starts.setdefault((a[i], u[i]), []).append(i)
    follows, best = [-1] * count, {}
    for i in range(count):
        found = [(abs(turn[j] - turn[i]), j) for j in starts.get((u[i], b[i]), ())
                 if abs(turn[j] - turn[i]) <= SPACING * turn[i] and axis[i] @ axis[j] >= SAME_AXIS]
        if found:
            error, follows[i] = min(found)
            best[follows[i]] = min(best.get(follows[i], (math.inf, -1)), (error, i))
    before = {j: i for j, (_, i) in best.items()}
    rows, seen, done = [], set(), [False] * count
    # Open runs start where nothing leads in; what is left afterwards are closed circles.
    for start in [i for i in range(count) if i not in before] + list(range(count)):
        if done[start]:
            continue
        run, i = [], start
        while i >= 0 and not done[i]:
            done[i] = True
            run.append(i)
            j = follows[i]
            i = j if j >= 0 and before[j] == i else -1
        full = i == start and len(run) > 2
        ids = [u[k] for k in run]
        if not full:
            ids = [a[start], *ids, b[run[-1]]]
        key = frozenset(ids)
        if len(key) == len(ids) >= 4 and key not in seen:
            row = _row(v, ids, full, unit(axis[run].sum(0)), tolerance)
            if row:
                seen.add(key)
                rows.append(row)
    return rows


def _links(v, rows, faces):
    """{row: [(other, flip, shift)]} of rows joined vertex by vertex: other index = shift +- own index."""
    at, pairs = {}, {}
    for i, row in enumerate(rows):
        for k, vi in enumerate(row.ids):
            at.setdefault(vi, []).append((i, k))
    for p, q in {(min(a, b), max(a, b)) for f in faces for a, b in zip(f, f[1:] + f[:1])}:
        for i, a in at.get(p, ()):
            for j, b in at.get(q, ()):
                if i != j and rows[i].n == rows[j].n and rows[i].full == rows[j].full:
                    pairs.setdefault((min(i, j), max(i, j)), set()).add((a, b) if i < j else (b, a))
    links = {}
    for (i, j), joined in pairs.items():
        n, found = rows[i].n, []
        if rows[i].full:
            sums = Counter((False, (b - a) % n) for a, b in joined) + Counter((True, (a + b) % n) for a, b in joined)
            # Diagonals of a strip match as well; the meridians are shorter.
            for (flip, shift), hits in sums.items():
                if hits == n:
                    other = [(shift - a if flip else a + shift) % n for a in range(n)]
                    length = np.linalg.norm(v[rows[i].ids] - v[[rows[j].ids[b] for b in other]], axis=1).sum()
                    found.append((float(length), flip, shift))
        else:
            found = [(0., flip, n if flip else 0) for flip in (False, True)
                     if all((a, n - a if flip else a) in joined for a in range(1, n))]
        if found:
            _, flip, shift = min(found)
            links.setdefault(i, []).append((j, flip, shift))
            links.setdefault(j, []).append((i, flip, shift if flip else -shift))
    return links


def _heights(rows, links, tolerance):
    """Axial extent of the coaxial strips around each row, relative to its own centre."""
    for start, row in enumerate(rows):
        stack, seen = [start], {start}
        while stack:
            for j, _, _ in links.get(stack.pop(), ()):
                offset = rows[j].center - row.center
                height = float(offset @ row.axis)
                if j not in seen and np.linalg.norm(offset - height * row.axis) <= tolerance:
                    seen.add(j)
                    stack.append(j)
                    row.low, row.high = min(row.low, height), max(row.high, height)


def _classify(v, rows, faces, normals):
    around = {}
    for fi, face in enumerate(faces):
        for vi in face:
            around.setdefault(vi, []).append(fi)
    for row in rows:
        arms = v[row.ids] - row.center
        arms -= np.outer(arms @ row.axis, row.axis)
        arms /= np.linalg.norm(arms, axis=1)[:, None]
        inside = range(row.n) if row.full else range(1, row.n)
        facing = np.concatenate([normals[around[row.ids[k]]] @ arms[k] for k in inside])
        facing = facing[abs(facing) > .1]
        row.side = 0 if not len(facing) or facing.min() < 0 < facing.max() else int(np.sign(facing[0]))
        row.tangent = not row.full and row.side and all(
            any(row.ids[beside] not in faces[fi] and normals[fi] @ arms[end] * row.side >= TANGENT
                for fi in around[row.ids[end]]) for end, beside in ((0, 1), (-1, -2)))


class _Coaxial:
    """Rows around the same axis whose strips overlap along it and around it."""

    def __init__(self, v, rows, tolerance):
        self.v, self.rows, self.tolerance = v, rows, tolerance
        self.axes, self.centers = np.array([r.axis for r in rows]), np.array([r.center for r in rows])
        self.sides = np.array([r.side for r in rows])
        self.radii, self.reach = np.array([r.radius for r in rows]), np.array([[r.low, r.high] for r in rows])

    def turn(self, i, vi):
        """Angle of a vertex about the axis of row i, from the start of that row."""
        row = self.rows[i]
        arm, start = self.v[vi] - row.center, self.v[row.ids[0]] - row.center
        return math.atan2(np.cross(start, arm) @ row.axis, start @ arm - (start @ row.axis) * (arm @ row.axis)) % math.tau

    def others(self, i, side):
        row = self.rows[i]
        offset = self.centers - row.center
        height = offset @ row.axis
        facing = self.axes @ row.axis
        tolerance = max(self.tolerance, .01 * row.radius)
        ends = height[:, None] + self.reach * np.sign(facing)[:, None]
        hits = ((self.sides == side) & (abs(facing) > 1 - 1e-4) & (ends.min(1) <= row.high + tolerance)
                & (ends.max(1) >= row.low - tolerance)
                & (np.linalg.norm(offset - np.outer(height, row.axis), axis=1) <= tolerance))
        hits[i] = False
        for j in np.flatnonzero(hits).tolist():
            other = self.rows[j]
            middle = self.turn(i, other.ids[other.n // 2])
            apart = abs((middle - row.theta * (row.n // 2) + math.pi) % math.tau - math.pi)
            if row.full or other.full or apart < (row.span + other.span) / 2 - 1e-3:
                yield j

    def nearest(self, i, others):
        """The rows of each opposite wall that face row i: the one at its height, or those around it."""
        row, walls = self.rows[i], []
        height = {j: float((self.centers[j] - row.center) @ row.axis) for j in others}
        for j in sorted(others, key=lambda j: (self.radii[j], j)):
            if not walls or self.radii[j] - self.radii[walls[-1][-1]] > self.tolerance:
                walls.append([])
            walls[-1].append(j)
        result = []
        for wall in walls:
            level = [j for j in wall if abs(height[j]) <= self.tolerance]
            above = min((height[j] for j in wall if height[j] > 0), default=None)
            below = max((height[j] for j in wall if height[j] < 0), default=None)
            result += level or [j for j in wall if any(
                h is not None and abs(height[j] - h) <= self.tolerance for h in (above, below))]
        return result

    def match(self, i, j):
        """(flip, shift) when both rows divide the same angle alike, else None."""
        a, b = self.rows[i], self.rows[j]
        if a.n != b.n or a.full != b.full:
            return None
        if abs(a.theta / b.theta - 1) > SPACING / a.n:
            return None
        flip = bool(a.axis @ b.axis < 0)
        first = self.turn(i, b.ids[0])
        shift = round(first / a.theta) if a.full else a.n if flip else 0
        if abs((first - shift * a.theta + math.pi) % math.tau - math.pi) > SPACING * a.theta:
            return None
        if a.full:
            return flip, shift % a.n if flip else -shift % a.n
        return flip, shift


def _eligible(v, rows, locked, border, step, diagonal, tolerance):
    """Refuse rows with a reason; returns the reasons and the wall links between the rest."""
    reason, walls = {}, {}
    for i, row in enumerate(rows):
        removed = row.ids if row.full else row.ids[1::2]
        sag = row.sag = row.radius * (1 - math.cos(row.theta))
        if row.n % 2:
            reason[i] = 'odd number of segments'
        elif border.intersection(removed):
            reason[i] = 'open boundary'
        elif locked.intersection(removed):
            reason[i] = 'protected, sharp or n-gon vertex'
        elif not row.side:
            reason[i] = 'no clear inner or outer side'
        elif 2 * row.theta > step + 1e-3:
            reason[i] = 'already coarse'
        elif 2 * row.theta > visible_step(step, row.radius, diagonal) + 1e-3 or sag > PROMINENT * diagonal:
            reason[i] = 'prominent curve'
    coaxial = _Coaxial(v, rows, tolerance)
    beside = {i: list(coaxial.others(i, -row.side)) for i, row in enumerate(rows) if i not in reason}
    # The other side of the material, not a shaft facing its bore across a gap.
    beside = {i: coaxial.nearest(i, [j for j in others if (rows[i].radius - rows[j].radius) * rows[i].side > tolerance])
              for i, others in beside.items()}
    for i, row in enumerate(rows):
        row.broken = i not in reason and row.side < 0 and any(
            abs(rows[j].radius - row.radius) <= tolerance and coaxial.match(i, j) is None
            for j in coaxial.others(i, -1))
    while True:
        refused, walls = {}, {}
        for i, others in beside.items():
            if i in reason:
                continue
            row = rows[i]
            loss = 1 - math.cos(row.theta) / math.cos(row.theta / 2)
            for j in others:
                match = coaxial.match(i, j) if j in beside and j not in reason else None
                if match and loss <= MAX_WALL_ERROR:
                    walls.setdefault(i, []).append((j, *match))
                elif match or row.sag > MAX_WALL_ERROR * abs(row.radius - rows[j].radius):
                    refused[i] = 'wall thickness'
            fillet = row.tangent and row.span <= FILLET_SPAN and not row.broken
            bend = i in walls and row.span < HALF_TURN and not row.full
            if row.side < 0 and not fillet and not bend and loss > MAX_BORE_LOSS:
                refused.setdefault(i, 'opening')
        if not refused:
            return reason, walls
        reason.update(refused)


def _groups(rows, reason, links, walls):
    """Rows that change together: [{row: (sign, offset, strip)}]; column = offset + sign * index."""
    result, seen = [], set()
    for start in range(len(rows)):
        if start in seen or start in reason:
            continue
        group, strips, consistent = {start: (1, 0, 0)}, 1, True
        queue = [(start, False)]
        # All strips first, so that a wall link only starts a new strip where none leads.
        while queue:
            queue.sort(key=lambda item: item[1])
            i, wall = queue.pop(0)
            if not wall:
                queue.append((i, True))
            sign, offset, strip = group[i]
            for j, flip, shift in (walls if wall else links).get(i, ()):
                if j in reason:
                    continue
                n = rows[i].n
                own = (-sign, offset + sign * shift) if flip else (sign, offset - sign * shift)
                own = (own[0], own[1] % n if rows[i].full else own[1])
                if j not in group:
                    group[j] = (*own, strips if wall else strip)
                    strips += wall
                    queue.append((j, False))
                elif group[j][:2] != own:
                    consistent = False
        seen.update(group)
        if consistent:
            result.append(group)
        else:
            reason.update(dict.fromkeys(group, 'twisted strip'))
    return result


def _move(surface, mapping, max_turn):
    """Merge several vertices at once; returns an undo list, or None when a check fails."""
    affected = sorted({f for u in mapping for f in surface.around[u]})
    if any(len(surface.faces[f]) != 3 for f in affected):
        return None
    old = {f: surface.faces[f] for f in affected}
    new = {f: [mapping.get(i, i) for i in face] for f, face in old.items()}
    new = {f: face for f, face in new.items() if len(set(face)) == 3}
    if not new:
        return None
    p, q = surface.v[list(new.values())], surface.v[[old[f] for f in new]]
    before = _ratios(q, _double_areas(q)[1])
    cross, area2 = _double_areas(p)
    turn = (cross * np.array([surface.first[f] for f in new])).sum(1)
    if (np.any(area2 <= 4e-16) or np.any(turn < math.cos(max_turn) * area2)
            or np.any(_ratios(p, area2) > np.maximum(np.maximum(MIN_QUALITY, np.minimum(before, SLIVER_LIMIT)),
                                                     np.minimum(THINNER * before, MAX_THINNESS)))):
        return None
    corners = {vi: [] for face in old.values() for vi in face if vi not in mapping}
    for vi in corners:
        rest = [surface.faces[f] for f in surface.around[vi] if f not in old]
        corners[vi] = [surface.corner(face, vi) for face in rest + [face for face in new.values() if vi in face]]
    if not all(found and surface.fan(vi, found) for vi, found in corners.items()):
        return None
    _replace(surface, old, new)
    return old, new


def _replace(surface, old, new):
    for f, face in old.items():
        surface.faces.pop(f, None)
        for vi in face:
            surface.around[vi].discard(f)
        surface.low[f], surface.high[f] = np.inf, -np.inf
    for f, face in new.items():
        surface.faces[f] = face
        for vi in face:
            surface.around[vi].add(f)
        surface.triangles[f] = face
        surface.low[f], surface.high[f] = surface.v[face].min(0), surface.v[face].max(0)


def _touches(surface, changed):
    triangles = np.array([surface.faces[f] for f in changed])
    points = surface.v[triangles].reshape(-1, 3)
    near = ((surface.low <= points.max(0) + 2e-9) & (surface.high >= points.min(0) - 2e-9)).all(1)
    near[changed] = False
    return crosses(surface.v, triangles, surface.triangles[near])


def crosses(vertices, new, near):
    """Whether a ``new`` triangle intersects anything; pairs within ``near`` were there before."""
    hits = intersections(vertices, np.concatenate((new, near)))['intersections']
    return any(hit['a'] < len(new) for hit in hits)


def halve(surface, step, diagonal, epsilon, skip=()):
    """Halve every eligible band of an open_surface._OpenSurface.

    Fills ``surface.changed``, ``target`` and ``report``. ``surface.bands`` lists
    {rows, parts, flat, trims, budget_m} of each band that changed. ``parts`` are
    (budget, reach, triangles): the row edges (a, b, b) and round source faces, how far
    the result may deviate from them and how far along them a point may move. ``flat``
    are the faces in the plane of an end, which lose nothing but the triangles ``trims``
    at the removed vertices. ``skip`` names bands to leave alone by their smallest vertex.
    """
    v, faces = surface.v, [surface.faces[f] for f in sorted(surface.faces)]
    tolerance = max(5e-6, 1e-4 * diagonal)
    rows = find_rows(v, faces, tolerance)
    links = _links(v, rows, faces)
    _heights(rows, links, tolerance)
    _classify(v, rows, faces, np.array([surface.normals[f] for f in sorted(surface.normals)]))
    reason, walls = _eligible(v, rows, surface.locked, surface.border, step, diagonal, tolerance) if rows else ({}, {})
    groups = _groups(rows, reason, links, walls)
    around = {vi: sorted(found) for vi, found in surface.around.items()}
    original = surface.normals
    refused = Counter(reason.values())
    potential = sum(len(rows[i].ids) // 2 for group in groups for i in group)
    groups.sort(key=lambda g: (-sum(rows[i].n for i in g), min(min(rows[i].ids) for i in g)))
    used, gone, surface.bands = set(), set(), []
    alive = np.ones(len(v), dtype=bool)

    def attempt(group, phase):
        columns = {}
        for i, (sign, offset, strip) in group.items():
            row = rows[i]
            for k in range(row.n) if row.full else range(1, row.n):
                column = offset + sign * k
                if (column + phase) % 2:
                    column = column % row.n if row.full else column
                    columns.setdefault((strip, column), []).append(
                        (row.ids[k], *(row.ids[(k + d) % len(row.ids)] for d in (-sign, sign))))
        removed = {item[0] for column in columns.values() for item in column}
        if removed & used or gone.intersection(vi for i in group for vi in rows[i].ids):
            return None, 'shares vertices with another band'
        log, failure = [], None
        for _, column in sorted(columns.items()):
            for side in (1, 2):
                moved = _move(surface, {item[0]: item[side] for item in column}, math.radians(MAX_TURN_DEG))
                if moved:
                    log.append(moved)
                    target.update((item[0], item[side]) for item in column)
                    break
            else:
                failure = 'would fold or thin a face'
                break
        changed = sorted({f for _, new in log for f in new}.intersection(surface.faces))
        if not failure:
            alive[list(removed)] = False
            if outline_deviation(v, v[alive])[0] > epsilon:
                failure = 'outline'
            elif _touches(surface, changed):
                failure = 'intersection'
        if failure:
            alive[list(removed)] = True
            for old, new in reversed(log):
                _replace(surface, new, old)
            return None, failure
        surface.changed.update(changed)
        return removed, None

    for group in groups:
        ids = {vi for i in group for vi in rows[i].ids}
        if min(ids) in skip:
            refused['failed validation'] += len(group)
            continue
        for phase in (0, 1) if rows[next(iter(group))].full else (0,):
            target = {}
            removed, failure = attempt(group, phase)
            if removed:
                break
        if not removed:
            refused[failure] += len(group)
            continue
        surface.target.update(target)
        used |= ids
        gone |= removed
        full, theta = rows[next(iter(group))].full, max(rows[i].theta for i in group)
        # A removed vertex moves along the radius by the chord error of its own row, and
        # away from a face by the share of it that the steepest face around the vertex shows.
        moves, reach, parts, flat, trims = {}, {}, {}, set(), []
        for i in group:
            row, most = rows[i], 0.
            flat.update(f for vi in row.ids for f in around[vi] if 1 - float(original[f] @ row.axis) ** 2 <= FLAT ** 2)
            trims += [(row.ids[k - 1], vi, row.ids[(k + 1) % len(row.ids)]) for k, vi in enumerate(row.ids) if vi in removed]
            for vi in removed.intersection(row.ids):
                slope = {f: math.sqrt(max(0., 1 - float(original[f] @ row.axis) ** 2)) for f in around[vi]}
                # In steps of two, because the faces also turn a little.
                move = row.sag * next(step for step in SLOPES if step / 2 < max(slope.values()) or step == SLOPES[-1])
                most = max(most, move)
                for f, share in slope.items():
                    if share > FLAT:
                        moves[f], reach[f] = max(moves.get(f, 0.), move), max(reach.get(f, 0.), row.sag)
            parts.setdefault((round(most, 7), round(row.sag, 7)), []).extend((a, b, b) for a, b in zip(row.ids, row.ids[1:] + row.ids[:1] * full))
        for f, move in sorted(moves.items()):
            parts.setdefault((round(move, 7), round(reach[f], 7)), []).append(faces[f])
        parts = [(*(max(epsilon, min(PROMINENT * diagonal, .1 * epsilon + move)) for move in key), found)
                 for key, found in sorted(parts.items())]
        sag = max(rows[i].sag for i in group)
        surface.bands.append(dict(
            key=min(ids), rows=[rows[i].ids for i in group], parts=parts, budget_m=max(part[0] for part in parts),
            flat=[faces[f] for f in sorted(flat - moves.keys())], trims=trims,
            summary=dict(rows=len(group), removed_vertices=len(removed), full_circle=full,
                         radius_mm=[round(1000 * f(rows[i].radius for i in group), 4) for f in (min, max)],
                         chord_error_mm=round(1000 * sag, 5),
                         segment_deg=round(math.degrees(2 * theta), 3),
                         # Between the end of an arc and its first chord; it was half of this.
                         tangent_error_deg=0. if full else round(math.degrees(theta), 3))))
    surface.report = dict(rows=len(rows), eligible_vertices=potential, bands=len(surface.bands),
                          refused_rows=dict(sorted(refused.items())))
    return surface
