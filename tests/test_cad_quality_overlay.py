"""Issue markers without a viewport: stale output, geometry and complete cleanup (fake bpy)."""
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class QualityOverlayTest(unittest.TestCase):
    def setUp(self):
        fake = {name: types.ModuleType(name) for name in ('bpy', 'bpy.props')}
        self.handlers, self.load_pre = [], []

        def remove(handle, _region):
            self.handlers.remove(handle)

        def add(callback, *_):
            self.handlers.append(callback)
            return callback

        bpy = fake['bpy']
        bpy.types = SimpleNamespace(Operator=object, SpaceView3D=SimpleNamespace(
            draw_handler_add=add, draw_handler_remove=remove))
        bpy.app = SimpleNamespace(handlers=SimpleNamespace(persistent=lambda f: f, depsgraph_update_post=[], load_pre=self.load_pre))
        bpy.context = SimpleNamespace(window_manager=SimpleNamespace(windows=[]))
        fake['bpy.props'].IntProperty = lambda **_: 0
        package = types.ModuleType('lcw_overlay')
        package.__path__ = [str(ROOT)]
        fake['lcw_overlay'] = package
        with patch.dict(sys.modules, fake):
            self.module = importlib.import_module('lcw_overlay.cad_reconstruction.quality_overlay')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name)
        self.write([dict(kind='clearance', position=[0, 0, 0], loop=[[0, 0, 0], [1, 0, 0], [1, 1, 0]])])

    def write(self, issues):
        (self.run_dir/'manifest.json').write_text(json.dumps(dict(source_hash='a', final=dict(v=4, f=2))))
        (self.run_dir/'quality.json').write_text(json.dumps(dict(issues=issues)))

    def output(self, vertices=4, source='a'):
        self.module.mesh_signature = lambda mesh: 'mock'
        return SimpleNamespace(get=dict(cad_source_hash=source, cad_run_dir=str(self.run_dir.resolve()),
                                        lcw_quality_geometry='mock').get, bound_box=[(0, 0, 0), (1, 1, 1)],
                               data=SimpleNamespace(is_editmode=False, vertices=[0] * vertices, polygons=[0] * 2))

    def test_lines_are_closed_loops_and_crosses(self):
        lines = self.module.segments(json.loads((self.run_dir/'quality.json').read_text())['issues'], .1)
        self.assertEqual(len(lines['clearance']), 2 * 3 + 6)
        self.assertEqual(lines['clearance'][4:6], [[1, 1, 0], [0, 0, 0]])

    def test_show_twice_and_clear_leave_nothing(self):
        for _ in range(2):
            self.module.show(str(self.run_dir), self.output())
        self.assertEqual((len(self.handlers), len(self.load_pre)), (1, 1))
        self.assertEqual(self.module.shown_run(), str(self.run_dir))
        self.load_pre[0](None)
        self.module.clear()
        self.assertEqual((self.handlers, self.load_pre, self.module.shown_run()), ([], [], ''))

    def test_edited_or_foreign_output_is_refused(self):
        for output in (self.output(vertices=5), self.output(source='b')):
            with self.assertRaises(ValueError):
                self.module.show(str(self.run_dir), output)
        self.write([])
        with self.assertRaises(ValueError):
            self.module.show(str(self.run_dir), self.output())
        self.assertEqual(self.handlers, [])


class SyntaxTest(unittest.TestCase):
    def test_modules_that_need_blender_compile(self):
        for folder in ('cad_mesh_tool', 'cad_reconstruction', 'tests'):
            for path in (ROOT/folder).glob('*.py'):
                with self.subTest(path=path.name):
                    compile(path.read_text(encoding='utf-8-sig'), str(path), 'exec')


if __name__ == '__main__':
    unittest.main()
