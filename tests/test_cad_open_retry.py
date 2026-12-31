"""One-off Retry with Open Repair: eligibility, stale runs and no option leak (fake bpy)."""
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]


class OpenRetryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bpy = MagicMock()
        bpy.types = SimpleNamespace(Operator=object, PropertyGroup=object)
        package = types.ModuleType('lcw_retry')
        package.__path__ = [str(ROOT)]
        fakes = {name: MagicMock() for name in ('bmesh', 'mathutils', 'mathutils.bvhtree', 'mathutils.geometry')}
        # Stays active for the whole class: _start() imports modules lazily.
        modules = patch.dict(sys.modules, {**fakes, 'bpy': bpy, 'bpy.props': bpy.props, 'lcw_retry': package})
        modules.start()
        cls.addClassCleanup(modules.stop)
        for name in ('operators', 'auto_jobs', 'jobs', 'problem_faces', 'settings'):
            setattr(cls, name, importlib.import_module(f'lcw_retry.cad_reconstruction.{name}'))
        cls.mesh_io = importlib.import_module('lcw_retry.cad_mesh_tool.mesh_io')
        cls.code = importlib.import_module('lcw_retry.cad_mesh_tool.api').code_hash()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.write()
        self.row = SimpleNamespace(
            open_repair_retry=True, status='FAIL', execution_mode='AUTO', source=SimpleNamespace(name='Part'),
            output=None, component_index=3, auto_run_dir=str(self.folder), files_deleted=False,
            preserve_nonmanifold=False)
        self.state = SimpleNamespace(workflow_mode='AUTO', results=[self.row], auto_reduction=80.,
                                     auto_perimeter_clearance_mm=0., auto_source_repair=False,
                                     auto_intersection_fused=False, separate_solids=False)
        self.scene = SimpleNamespace(lcw_cad_reconstruction=self.state,
                                     unit_settings=SimpleNamespace(scale_length=1.))
        self.live_hash = 'source'
        test = self

        class Batch:
            def __init__(self, context, objects, root, retry_component):
                self.objects, self.retry_component = objects, retry_component
                self.controls = test.auto_jobs.settings(context.scene.lcw_cad_reconstruction)

        for item in (patch.object(self.auto_jobs, 'AutoBatch', Batch),
                     patch.object(self.auto_jobs, 'run_root', lambda _state: self.folder),
                     patch.object(self.jobs, 'sources', lambda _context, _state, source, auto: [source]),
                     patch.object(self.jobs, 'ACTIVE_JOB', None),
                     patch.object(self.mesh_io, 'fingerprint', lambda _source: self.live_hash)):
            item.start()
            self.addCleanup(item.stop)

    def write(self, code=None, **body):
        shared = dict(source_hash='source', code_hash=code or self.code)
        (self.folder/'profile.json').write_text(json.dumps(dict(shared, unit_scale=1.)))
        solid = dict(dict(component_index=3, status='FAIL', winner=None, open_repair_retry=True), **body)
        (self.folder/'auto_manifest.json').write_text(json.dumps(dict(shared, bodies=[solid])))

    def start(self, open_repair=True, retry_index=0):
        operator = SimpleNamespace(retry_index=retry_index, preserve_nonmanifold=False,
                                   open_repair=open_repair, _job=None)
        self.operators.LCW_OT_cad_reconstruct._start(operator, SimpleNamespace(scene=self.scene, mode='OBJECT'))
        return operator._job

    def refuse(self, message, **options):
        with self.assertRaisesRegex((ValueError, OSError), message):
            self.start(**options)
        self.assertIsNone(self.jobs.ACTIVE_JOB)

    def test_only_this_batch_repairs_only_this_solid(self):
        job = self.start()
        self.assertIs(job.controls['source_repair'], True)
        self.assertIs(job.controls['intersection_fused'], False)
        self.assertEqual((job.retry_component, job.objects), (3, [self.row.source]))
        self.assertIs(self.state.auto_source_repair, False)
        self.assertIs(self.start(open_repair=False).controls['source_repair'], False)
        self.assertIs(self.start(open_repair=False, retry_index=-1).controls['source_repair'], False)

    def test_changed_source_units_or_tool_are_refused(self):
        self.live_hash = 'edited'
        self.refuse('Source changed')
        self.live_hash = 'source'
        self.scene.unit_settings.scale_length = .001
        self.refuse('scene units')
        self.scene.unit_settings.scale_length = 1.
        self.write(code='older version')
        self.refuse('tool version')

    def test_run_without_a_clean_dry_run_is_refused(self):
        for body in (dict(open_repair_retry=False), dict(component_index=2), dict(winner='solid_0003/full')):
            self.write(**body)
            self.refuse('no intersection-free open repair')
        (self.folder/'auto_manifest.json').unlink()
        self.refuse('auto_manifest')

    def test_a_thinned_open_surface_can_still_be_closed(self):
        self.row.status, self.row.output = 'REVIEW', object()
        self.write(status='REVIEW', winner='solid_0003/open_surface', surface_kind='OPEN')
        self.assertEqual(self.start().retry_component, 3)
        body = dict(winner='x', topology=dict(boundary=4))
        self.assertIsNone(self.problem_faces.auto_stage(body))
        self.assertEqual(self.problem_faces.auto_stage(dict(body, surface_kind='OPEN')), 'preflight')

    def test_other_rows_offer_nothing(self):
        self.assertTrue(self.problem_faces.can_retry_open_repair(self.row))
        for name, value in (('open_repair_retry', False), ('status', 'PASS'), ('execution_mode', 'POWER_USER'),
                            ('source', None), ('output', object()), ('component_index', -1), ('auto_run_dir', ''),
                            ('files_deleted', True)):
            row = SimpleNamespace(**dict(vars(self.row), **{name: value}))
            self.assertFalse(self.problem_faces.can_retry_open_repair(row), name)
        self.row.files_deleted = True
        self.refuse('not available')
        self.refuse('needs a failed Auto result', retry_index=-1)

    def test_registered_properties_and_tooltip(self):
        operator = self.operators.LCW_OT_cad_reconstruct
        self.assertIn(operator, self.operators.CLASSES)
        self.assertIn('SKIP_SAVE', operator.__annotations__['open_repair'])
        self.assertIn('default=False', operator.__annotations__['open_repair'])
        self.assertIn('open_repair_retry', self.settings.LCW_PG_CADResult.__annotations__)
        self.assertIn('intentional openings', operator.description(None, SimpleNamespace(open_repair=True)))
        self.assertEqual(operator.description(None, SimpleNamespace(open_repair=False)), operator.bl_description)


if __name__ == '__main__':
    unittest.main()
