"""Use analytic STEP cylinders only when the imported mesh still confirms them."""
import json
import math
from collections import defaultdict

import numpy as np

from .errors import GeometricConflict
from .geometry import basis, face_normals, loops


def capture_cylinders(snapshot, mesh, matrix, scale):
    attr = mesh.attributes.get('cad_step_face')
    if not attr or attr.domain != 'FACE' or attr.data_type != 'INT':
        return
    linear = matrix[:3, :3]
    size = np.linalg.norm(linear[:, 0])
    # A non-uniform transform can turn a circle into an ellipse.
    if size <= 0 or not np.allclose(linear.T @ linear / size**2, np.eye(3), atol=1e-6):
        return
    try:
        table = json.loads(mesh['cad_step_cylinders'])
        records = {}
        for key, c in table.items():
            origin = (linear @ c['origin'] + matrix[:3, 3]) * scale
            axis = linear @ c['axis'] / size
            radius = float(c['radius']) * size * scale
            if (axis.shape != (3,) or origin.shape != (3,) or not np.isfinite(origin).all()
                    or not math.isclose(np.linalg.norm(axis), 1., abs_tol=1e-5)
                    or not math.isfinite(radius) or radius <= 0):
                return
            records[key] = dict(origin=origin.tolist(), axis=axis.tolist(), radius=radius)
    except (ValueError, KeyError, TypeError, AttributeError):
        return
    snapshot.update(step_faces=[x.value for x in attr.data], step_cylinders=records)


def use_cylinders(source, plan):
    """Recognize complete untrimmed cylindrical walls from their original STEP face."""
    if len(source['step_faces']) != len(source['faces']):
        return
    groups = defaultdict(list)
    for fi, owner in enumerate(source['step_faces']):
        groups[str(owner)].append(fi)
    vertices = np.asarray(source['vertices'])
    features = plan['features']
    for key, c in source['step_cylinders'].items():
        ids = groups.get(key)
        if not ids or len({source['materials'][i] for i in ids}) > 1:
            continue
        owned = set(ids)
        overlap = [f for f in features if owned.intersection(f['faces'])]
        if overlap and (len(overlap) != 1 or set(overlap[0]['faces']) != owned):
            continue
        faces = [source['faces'][i] for i in ids]
        try:
            rims = loops(faces)
        except GeometricConflict:
            continue
        if len(rims) != 2 or len(rims[0]) != len(rims[1]) or len(rims[0]) < 8:
            continue
        frame = basis(c['axis'])
        rings = [((vertices[row] - c['origin']) @ frame.T) for row in rims]
        levels = sorted(float(p[:, 2].mean()) for p in rings)
        if levels[1] - levels[0] <= 2e-6 or any(np.ptp(p[:, 2]) > 5e-7 for p in rings):
            continue
        angles = [np.sort(np.arctan2(p[:, 1], p[:, 0])) for p in rings]
        if any(np.max(np.diff(np.r_[a, a[0]+math.tau])) >= math.pi/2 for a in angles):
            continue
        points = sorted({i for face in faces for i in face})
        xy = (vertices[points] - c['origin']) @ frame[:2].T
        residual = float(np.max(abs(np.linalg.norm(xy, axis=1) - c['radius'])))
        if residual > min(1e-6, c['radius'] * 1e-4):
            continue
        centers = np.array([vertices[face].mean(0) for face in faces])
        normal = face_normals(vertices, faces)
        dots = np.sum((normal @ frame[:2].T) * ((centers-c['origin']) @ frame[:2].T), axis=1)
        if not (np.all(dots > 0) or np.all(dots < 0)):
            continue
        sign = 1 if dots[0] > 0 else -1
        feature = dict(id=overlap[0]['id'] if overlap else len(features), step_face=int(key),
                       origin=c['origin'], frame=frame.tolist(), radius=c['radius'], center=[0., 0.],
                       residual=residual, full=True, start=float(angles[0][0]), span=math.tau,
                       lo=levels[0], hi=levels[1], sign=sign, faces=ids, vertices=points,
                       boundary=[[i, j] for r in rims for i, j in zip(r, r[1:] + r[:1])],
                       category='outer_cylinder' if sign > 0 else 'circular_hole',
                       segments_before=len(rims[0]), segments=len(rims[0]))
        if overlap:
            features[feature['id']] = feature
        else:
            features.append(feature)
    covered = {fi for f in features for fi in f['faces']}
    plan.update(covered_faces=len(covered), unclaimed_faces=sorted(set(range(len(source['faces']))) - covered),
                step_cylinders=sum('step_face' in f for f in features))
