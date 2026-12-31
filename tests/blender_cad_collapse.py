"""Vertex collapse keeps attributes, closed topology and locked regions in real Blender meshes.

blender --background --factory-startup --python-exit-code 1 --python tests/blender_cad_collapse.py
"""
import sys
import time
from pathlib import Path

import bpy

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from cad_mesh_tool.collapse import collapse_mesh, thin_mesh_rows
from cad_mesh_tool.geometry import topology
from cad_mesh_tool.mesh_io import ROLES
from test_cad_collapse import tube
from test_cad_rings import AXIS, FILLET, STEP, lathe
from test_cad_rings import SIDES as RING

SIDES = 96


def build(name, role='BACKGROUND_PLANE', materials=False, sharp=False):
    """Fine tube with quad walls and n-gon caps, like a strip merged by planar cleanup."""
    vertices, _ = tube(SIDES)
    faces = [list(range(SIDES))[::-1], [SIDES + i for i in range(SIDES)]]
    faces += [[i, (i + 1) % SIDES, SIDES + (i + 1) % SIDES, SIDES + i] for i in range(SIDES)]
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(vertices.tolist(), [], faces)
    mesh.update()
    for material in ('A', 'B'):
        mesh.materials.append(bpy.data.materials.get(material) or bpy.data.materials.new(material))
    mesh.attributes.new('cad_role', 'INT', 'FACE').data.foreach_set('value', [ROLES.index(role)] * len(faces))
    for polygon in mesh.polygons:
        polygon.use_smooth = True
        polygon.material_index = int(materials and polygon.index < 2)
    for edge in mesh.edges:
        edge.use_edge_sharp = sharp and max(edge.vertices) < SIDES
    mesh.normals_split_custom_set([n.vector.copy() for n in mesh.corner_normals])
    return mesh


def triangles(mesh):
    mesh.calc_loop_triangles()
    return len(mesh.loop_triangles)


def check(source, result, report):
    """Closed, no new position, and every corner shades like a source corner of the same vertex."""
    counts = topology([list(p.vertices) for p in result.polygons])
    assert not any(counts[k] for k in ('boundary', 'nonmanifold', 'winding', 'duplicates')), counts
    assert len(report['vertex_map']) == len(source.vertices)
    normals = {}
    for loop, normal in zip(source.loops, source.corner_normals):
        normals.setdefault(report['vertex_map'][loop.vertex_index], []).append(normal.vector.copy())
    for old, new in enumerate(report['vertex_map']):
        assert new < 0 or result.vertices[new].co == source.vertices[old].co
    worst = min(max(normal.vector.dot(n) for n in normals[loop.vertex_index])
                for loop, normal in zip(result.loops, result.corner_normals))
    assert worst > .9998, worst


def sharp_edges(mesh, vertex_map=None):
    """Sharp edges, optionally in the numbering of a reduced mesh; edges of removed vertices drop out."""
    edges = [[i if vertex_map is None else vertex_map[i] for i in e.vertices] for e in mesh.edges if e.use_edge_sharp]
    return {tuple(sorted(edge)) for edge in edges if min(edge) >= 0}


mesh = build('Tube')
started = time.perf_counter()
result, report = collapse_mesh(mesh, set(), 5e-5)
print('COLLAPSE', triangles(mesh), '->', triangles(result), report['evaluations'], 'evaluations',
      round(time.perf_counter() - started, 2), 's', flush=True)
assert triangles(result) < .7 * triangles(mesh) and not report['evaluation_limit_reached']
check(mesh, result, report)
assert sharp_edges(result) == sharp_edges(mesh, report['vertex_map'])
assert {x.value for x in result.attributes['cad_role'].data} == {ROLES.index('BACKGROUND_PLANE')}
assert [m.name for m in result.materials] == ['A', 'B']

# Locked vertices, reconstructed features and sharp or material borders stay complete.
result, report = collapse_mesh(build('Locked'), set(range(2 * SIDES)), 5e-5)
assert result is None and report['removed_vertices'] == 0
result, report = collapse_mesh(build('Feature', role='LOCKED_FEATURE'), set(), 5e-5)
assert result is None
result, report = collapse_mesh(build('Materials', materials=True), set(), 5e-5)
assert result is None
mesh = build('Sharp', sharp=True)
result, report = collapse_mesh(mesh, set(), 5e-5)
assert all(i >= 0 for i in report['vertex_map'][:SIDES])
assert sum(e.use_edge_sharp for e in result.edges) == SIDES
assert sharp_edges(result) == sharp_edges(mesh, report['vertex_map'])
check(mesh, result, report)

# A fillet whose custom normals differ per facet: Blender itself marks its rings sharp.
vertices, faces = lathe(FILLET, jitter=.005)
mesh = bpy.data.meshes.new('Fillet')
mesh.from_pydata(vertices.tolist(), [], faces)
mesh.update()
mesh.attributes.new('cad_role', 'INT', 'FACE').data.foreach_set(
    'value', [ROLES.index('BACKGROUND_PLANE')] * len(faces))
for polygon in mesh.polygons:
    polygon.use_smooth = True
mesh.normals_split_custom_set([tuple(p.normal) for p in mesh.polygons for _ in p.vertices])
ring = {tuple(sorted((5 * RING + i, 5 * RING + (i + 1) % RING))) for i in range(RING)}
assert ring <= sharp_edges(mesh)
# Without knowledge of the authored edges every sharp edge blocks.
assert thin_mesh_rows(mesh, set(), AXIS, STEP, 1e-3)[0] is None
result, report = thin_mesh_rows(mesh, set(), AXIS, STEP, 1e-3, authored=[])
print('RINGS', triangles(mesh), '->', triangles(result), report['removed_rings'], flush=True)
assert report['removed_rings'] == 6 and triangles(mesh) - triangles(result) == 6 * 2 * RING
check(mesh, result, report)
# An authored sharp ring stays, with its flags.
result, report = thin_mesh_rows(mesh, set(), AXIS, STEP, 1e-3, authored=sorted(ring))
assert report['removed_rings'] > 0
assert {tuple(sorted(report['vertex_map'][i] for i in edge)) for edge in ring} <= sharp_edges(result)
check(mesh, result, report)
print('PASS blender_cad_collapse')
