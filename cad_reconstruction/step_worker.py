"""Optional standalone STEP reader. Runs in a separate Python with OCP."""
import json
import math
from pathlib import Path
import sys

from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepMesh import BRepMesh_IncrementalMesh
from OCP.IFSelect import IFSelect_RetDone
from OCP.STEPControl import STEPControl_Reader
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS
from OCP.TopTools import TopTools_IndexedMapOfShape


def explore(shape, kind, cast):
    it = TopExp_Explorer(shape, kind)
    while it.More():
        yield cast(it.Current())
        it.Next()


def mesh_solid(solid, deflection):
    if not BRepCheck_Analyzer(solid).IsValid():
        raise ValueError('Invalid solid in STEP file')
    mesher = BRepMesh_IncrementalMesh(solid, deflection, False, math.radians(15), False)
    if not mesher.IsDone():
        raise ValueError('Open CASCADE could not tessellate the solid')
    points, parents, triangles, surfaces, owners = [], [], [], [], []
    cylinders = {}
    edge_ids = TopTools_IndexedMapOfShape()
    edges = {}

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    for face in explore(solid, TopAbs_FACE, TopoDS.Face_s):
        loc = TopLoc_Location()
        mesh = BRep_Tool.Triangulation_s(face, loc)
        if mesh is None or not mesh.NbTriangles():
            raise ValueError('STEP face has no triangulation')
        tr = loc.Transformation()
        base = len(points) - 1
        for i in range(1, mesh.NbNodes() + 1):
            parents.append(len(points))
            points.append(mesh.Node(i).Transformed(tr).Coord())
        # Join only topologically identical edges (including periodic seams).
        # Coincident parts and distinct nearby edges must remain independent.
        for edge in explore(face, TopAbs_EDGE, TopoDS.Edge_s):
            poly = BRep_Tool.PolygonOnTriangulation_s(edge, mesh, loc)
            if poly is None:
                raise ValueError('Missing STEP edge polygon')
            chain = [base + poly.Node(i) for i in range(1, poly.NbNodes() + 1)]
            if BRep_Tool.Degenerated_s(edge):
                other = [chain[0]] * len(chain)
            else:
                other = edges.setdefault(edge_ids.Add(edge), chain)
            if len(chain) != len(other):
                raise ValueError('Incompatible STEP edge sampling')
            for i, j in zip(chain, other):
                if math.dist(points[i], points[j]) > 1e-5:
                    raise ValueError('Inconsistent STEP edge coordinates')
                parents[root(i)] = root(j)
        surface = BRepAdaptor_Surface(face)
        surfaces.append(surface.GetType().name.removeprefix('GeomAbs_'))
        if surfaces[-1] == 'Cylinder':
            cylinder = surface.Cylinder()
            cylinders[str(len(surfaces) - 1)] = dict(
                origin=cylinder.Location().Coord(), axis=cylinder.Axis().Direction().Coord(),
                radius=cylinder.Radius())
        for i in range(1, mesh.NbTriangles() + 1):
            tri = [base + v for v in mesh.Triangle(i).Get()]
            triangles.append(tri[::-1] if face.Orientation() == TopAbs_REVERSED else tri)
            owners.append(len(surfaces) - 1)
    vertices, faces, face_ids, compact = [], [], [], {}
    for tri, owner in zip(triangles, owners):
        ids = [root(v) for v in tri]
        if len(set(ids)) < 3:  # Identified poles of a sphere or cone.
            continue
        for i in ids:
            if i not in compact:
                compact[i] = len(vertices)
                vertices.append(points[i])
        faces.append([compact[i] for i in ids])
        face_ids.append(owner)
    if set(face_ids) != set(range(len(surfaces))):
        raise ValueError('A STEP face collapsed during tessellation')
    return dict(vertices_mm=vertices, triangles=faces, surface_types=surfaces, face_ids=face_ids, cylinders_mm=cylinders)


def read_step(path, deflection):
    if not math.isfinite(deflection) or deflection <= 0:
        raise ValueError('Expected positive linear deflection in millimetres')
    reader = STEPControl_Reader()
    if reader.ReadFile(str(path)) != IFSelect_RetDone:
        raise ValueError('Could not read STEP')
    reader.SetSystemLengthUnit(1.0)
    if not reader.TransferRoots():
        raise ValueError('No STEP geometry transferred')
    shape = reader.OneShape()
    solids = [mesh_solid(s, deflection) for s in explore(shape, TopAbs_SOLID, TopoDS.Solid_s)]
    if not solids:
        raise ValueError('STEP input must contain closed solids')
    if sum(len(s['surface_types']) for s in solids) != sum(1 for _ in explore(shape, TopAbs_FACE, TopoDS.Face_s)):
        raise ValueError('STEP contains loose faces outside solids')
    return solids


if __name__ == '__main__':
    source, result, tolerance = sys.argv[1:]
    solids = read_step(source, float(tolerance))
    Path(result).write_text(json.dumps(solids, allow_nan=False), encoding='utf8')
