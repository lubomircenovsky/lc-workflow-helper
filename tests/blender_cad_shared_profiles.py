"""Real and synthetic coverage for measured toroidal reconstruction."""
from pathlib import Path
import json
import sys

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from cad_mesh_tool.shared_profiles import shared_plans, strip_faces
from cad_mesh_tool.rebuild import tessellation
from cad_mesh_tool.worker import main
from cad_mesh_tool.api import code_hash
from test_cad_shared_profiles import sweep

source, features = sweep()
plans = shared_plans(source, features, .0015)
v = np.array(source['vertices'])
keep = np.ones(len(v), dtype=bool)
for p in plans.values():
    keep[p['drop']] = False
for f in features:
    f.update(shared_profile=plans[f['id']], sign=1)
    triangles = list(strip_faces(f, v, source['faces'], keep, tessellation))
    ids = {i for face, normals in triangles for i in face}
    assert ids == {i for i in f['vertices'] if keep[i]}
    assert len(triangles) == len(ids) - 2
    for face, normals in triangles:
        a, b, c = v[face]
        assert np.cross(b - a, c - a) @ normals.mean(0) > 0
        assert np.allclose(np.linalg.norm(normals, axis=1), 1.)

if '--' in sys.argv:
    import tempfile
    fixture = Path(sys.argv[sys.argv.index('--') + 1])
    with tempfile.TemporaryDirectory() as temp:
        run = Path(temp)
        original = (fixture / 'source.json').read_bytes()
        (run / 'source.json').write_bytes(original)
        profile = json.loads((fixture / 'profile.json').read_bytes())
        profile.update(code_hash=code_hash())
        (run / 'profile.json').write_text(json.dumps(profile))
        main(run)
        m = json.loads((run / 'manifest.json').read_bytes())
        assert len(m['shared_profiles']) == 291
        assert len(m['actual_feature_segments']) >= 346
        assert m['final']['t'] <= 14934 and m['operation_results']['perimeter_loops_created'] == 28
        assert all(json.loads((run / 'validation_final.json').read_bytes())['checks'].values())
        assert (run / 'source.json').read_bytes() == original
        print('Verified .076 Solid002')
print('PASS blender_cad_shared_profiles')
