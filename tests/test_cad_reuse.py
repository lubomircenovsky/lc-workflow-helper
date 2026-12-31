"""Reuse of identical parts: identity, verified copies and batch scheduling (fake bpy)."""
import collections
import copy
import hashlib
import importlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cad_reconstruction import reuse

CODE = 'c' * 64


def data(x=0., **changes):
    matrix = [[1., 0., 0., x], [0., 1., 0., 0.], [0., 0., 1., 0.], [0., 0., 0., 1.]]
    return dict(dict(v=[[0., 0., 0.], [1., 0., 0.], [0., 1., 0.]], f=[[0, 1, 2]], n=[[0., 0., 1.]] * 3,
                     matrix=matrix, materials=[0], sharp_edges=[], cad_role=None), **changes)


def digest(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def write_run(directory, source_hash, status='PASS', complete=True, **extra):
    """The files an Auto worker leaves behind for one solid."""
    winner = directory/'solid_0000/full_loops'
    winner.mkdir(parents=True, exist_ok=True)
    blend = b'blend ' + source_hash.encode()
    (winner/'result.blend').write_bytes(blend)
    sha = hashlib.sha256(blend).hexdigest()
    matrix = [[1., 0., 0., .5], [0., 1., 0., .25], [0., 0., 1., 0.], [0., 0., 0., 1.]]
    files = {'manifest.json': dict(geometry_status='PASS', source_hash=source_hash, result_sha256=sha,
                                   result_matrix_world=matrix, summary=''),
             'validation_final.json': dict(distance_reference_center_m=[.5, .25, 0.]),
             'perimeters_final.json': [], 'quality.json': dict(issues=[dict(position=[0, 0, 0])]),
             'profile.json': dict(source_name='A', source_hash=source_hash, code_hash=CODE)}
    for name, value in files.items():
        (winner/name).write_text(json.dumps(value))
    ok = status != 'FAIL'
    body = dict(component_index=0, status=status, reason='Done.', winner='solid_0000/full_loops' if ok else None,
                result_sha256=sha, seconds=5., before=9, triangles=3, accepted=1, detected=1, reduced=0, untreated=[],
                **extra)
    (directory/'auto_manifest.json').write_text(json.dumps(dict(
        complete=complete, source_hash=source_hash, code_hash=CODE, partitions=[{}], bodies=[body])))


class IdentityTest(unittest.TestCase):
    def test_only_location_is_ignored(self):
        base = reuse.identity(data())
        self.assertEqual(base, reuse.identity(data(7.)))
        rotated = data()
        rotated['matrix'] = [[0., -1., 0., 0.], [1., 0., 0., 0.], [0., 0., 1., 0.], [0., 0., 0., 1.]]
        mirrored = data()
        mirrored['matrix'][0][0] = -1.
        moved = data(v=[[0., 0., 1e-7], [1., 0., 0.], [0., 1., 0.]])
        for other in (rotated, mirrored, moved, data(f=[[1, 2, 0]]), data(n=[[0., 0., -1.]] * 3),
                      data(materials=[1]), data(sharp_edges=[[0, 1]]), data(cad_role=[1]),
                      data(cad_protected=[0]), data(step_cylinders='x')):
            self.assertNotEqual(base, reuse.identity(other))

    def test_input_is_not_changed(self):
        value = data(3.)
        before = copy.deepcopy(value)
        reuse.identity(value)
        self.assertEqual(value, before)


class PublishTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.leader = dict(run_dir=self.root/'leader', source_name='A', source_hash='a' * 64, location=(1., 0., 0.))
        self.leader['run_dir'].mkdir()
        self.copy = self.root/'copy'
        self.copy.mkdir()
        write_run(self.leader['run_dir'], 'a' * 64)

    def publish(self, unit_scale=.001):
        reuse.publish(self.leader, self.copy, 'B', 'b' * 64, CODE, (11., 2., 0.), unit_scale)

    def test_copy_is_independent_and_translated(self):
        self.publish()
        report = json.loads((self.copy/'auto_manifest.json').read_text())
        body = report['bodies'][0]
        self.assertEqual((report['source_hash'], body['seconds'], body['reused_from']['source_name']),
                         ('b' * 64, 0., 'A'))
        self.assertIn('identical part A', body['reason'])
        winner = self.copy/body['winner']
        manifest = json.loads((winner/'manifest.json').read_text())
        self.assertEqual([row[3] for row in manifest['result_matrix_world']], [10.5, 2.25, 0., 1.])
        self.assertEqual((manifest['source_hash'], manifest['reused_from']['run_dir']),
                         ('b' * 64, str(self.leader['run_dir'])))
        profile = json.loads((winner/'profile.json').read_text())
        self.assertEqual((profile['source_name'], profile['source_hash']), ('B', 'b' * 64))
        # The object moved 10 scene units, which are 10 mm here.
        center = json.loads((winner/'validation_final.json').read_text())['distance_reference_center_m']
        self.assertAlmostEqual(center[0], .51)
        original = self.leader['run_dir']/body['winner']
        (original/'result.blend').write_bytes(b'gone')
        self.assertEqual(hashlib.sha256((winner/'result.blend').read_bytes()).hexdigest(), body['result_sha256'])
        # The leader itself was only read.
        self.assertEqual(json.loads((original/'manifest.json').read_text())['source_hash'], 'a' * 64)

    def refuse(self):
        with self.assertRaises((ValueError, OSError, KeyError)):
            self.publish()
        self.assertFalse((self.copy/'auto_manifest.json').exists())

    def test_failed_incomplete_and_stale_runs_are_refused(self):
        run = self.leader['run_dir']
        write_run(run, 'a' * 64, status='FAIL')
        self.refuse()
        write_run(run, 'a' * 64, complete=False)
        self.refuse()
        write_run(run, 'd' * 64)
        self.refuse()

    def test_changed_artifact_is_refused(self):
        (self.leader['run_dir']/'solid_0000/full_loops/result.blend').write_bytes(b'tampered')
        self.refuse()

    def test_other_tool_version_is_refused(self):
        with self.assertRaises(ValueError):
            reuse.publish(self.leader, self.copy, 'B', 'b' * 64, 'e' * 64, (0., 0., 0.), 1.)


class Rows(list):
    """Blender collections remove by index."""

    def remove(self, index):
        del self[index]


class Part:
    """Hashable stand-in for a Blender object."""


class Process:
    """A worker that writes its run when the test lets it finish."""
    pid = 1

    def __init__(self, args, **_):
        self.directory, self.code = Path(args[-1]), None

    def poll(self):
        return self.code

    def finish(self, **options):
        write_run(self.directory, json.loads((self.directory/'profile.json').read_text())['source_hash'], **options)
        self.code = 0


def load_auto_jobs():
    """Import the batch module against a minimal fake bpy, without leaking it to other tests."""
    fake = {name: types.ModuleType(name) for name in ('bpy', 'bmesh', 'mathutils')}
    fake['mathutils'].Matrix = fake['mathutils'].Vector = object
    fake['bpy'].context = SimpleNamespace()
    fake['bpy'].app = SimpleNamespace(binary_path='blender')
    package = types.ModuleType('lcw_fake')
    package.__path__ = [str(ROOT)]
    fake['lcw_fake'] = package
    with patch.dict(sys.modules, fake):
        return importlib.import_module('lcw_fake.cad_reconstruction.auto_jobs')


class SchedulingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_auto_jobs()

    def batch(self, sources, workers=4, retry=None):
        m = self.module
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.processes = []

        def popen(args, **options):
            self.processes.append(Process(args))
            return self.processes[-1]

        def record(state, source, directory, status, reason, stage, output, manifest, guarded, index, *_):
            vars(state.results[index]).update(status=status, reason=reason, stage=stage, output=output,
                                              run_dir=str(directory), manifest=manifest)

        def expand(faces, _vertices):
            return [{}] * (2 if faces == 'two solids' else 1)

        patches = [
            patch.object(m.subprocess, 'Popen', popen), patch.object(m, 'code_hash', lambda: CODE),
            patch.object(m, 'fingerprint_data', lambda o: o.data), patch.object(m, 'fingerprint', lambda o: digest(o.data)),
            patch.object(m, 'capture', lambda o, check_topology, join_open_seams: dict(source_hash=digest(o.data), faces=o.faces, vertices=[])),
            patch.object(m, 'solid_partitions', expand),
            patch.object(m.jobs, 'preflight_object', lambda o, check_topology: []),
            patch.object(m.jobs, '_import_result', lambda state, source, directory, *_: f'output of {source.name}'),
            patch.object(m.jobs, '_result_record', record),
            patch.object(m.jobs, 'show_latest_results', lambda *_: None)]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        rows = [SimpleNamespace(source=s, source_label=s.name, status='PENDING', stage='', reason='', output=None,
                                auto_run_dir='', run_dir='') for s in sources]
        state = SimpleNamespace(results=Rows(rows), active_result=0, progress='')
        scene = SimpleNamespace(lcw_cad_reconstruction=state, unit_settings=SimpleNamespace(scale_length=1.))
        m.bpy.context.scene = scene
        batch = m.AutoBatch.__new__(m.AutoBatch)
        root = Path(temp.name)
        slots = root/'slots'
        slots.mkdir()
        vars(batch).update(
            scene=scene, controls=dict(auto_reduction=80), unit_scale=1., objects=tuple(sources), root=root,
            retry_component=retry, view_layer=None, routing=None, incomplete=set(), leaders={}, waiting={}, max_workers=workers,
            timeout_seconds=0, completed=0, running={}, cancelled=False, row_offset=0, slot_dir=slots,
            items=[dict(object=i, component=retry, row=i, snapshot=None, imported=set()) for i in range(len(sources))],
            queue=collections.deque(range(len(sources))))
        self.addCleanup(lambda: [job['log'].close() for job in batch.running.values()])
        return batch

    @staticmethod
    def part(name, x=0., faces='one solid', **changes):
        value = data(x, **changes)
        obj = Part()
        vars(obj).update(name=name, data=value, faces=faces, matrix_world=SimpleNamespace(translation=(x, 0., 0.)))
        return obj

    def steps(self, batch, count=12):
        for _ in range(count):
            if not batch.step():
                return False
        return True

    def test_copies_wait_and_reuse(self):
        batch = self.batch([self.part('A'), self.part('B', 5.), self.part('C', 1., materials=[1]), self.part('D', 9.)])
        rows = batch.scene.lcw_cad_reconstruction.results
        self.assertTrue(self.steps(batch))
        self.assertEqual(len(self.processes), 2)  # A and the different C.
        self.assertEqual((rows[1].status, rows[1].stage), ('PENDING', 'Waiting for identical A'))
        self.assertEqual(batch.next_index, 2)
        for process in self.processes:
            process.finish()
        self.assertFalse(self.steps(batch))
        self.assertEqual(len(self.processes), 2)
        self.assertEqual([r.status for r in rows], ['PASS'] * 4)
        self.assertEqual(batch.completed, 4)
        self.assertEqual(rows[3].output, 'output of D')
        self.assertEqual(rows[3].manifest['reused_from']['source_name'], 'A')
        self.assertEqual(rows[3].manifest['result_matrix_world'][0][3], 9.5)
        self.assertNotIn('reused_from', rows[2].manifest)
        self.assertEqual(len({r.auto_run_dir for r in rows}), 4)

    def test_partial_seams_cannot_bypass_the_topology_check(self):
        with self.assertRaisesRegex(ValueError, 'topology check'):
            self.module.capture(None, join_open_seams=True)

    def test_failed_leader_is_never_reused(self):
        batch = self.batch([self.part('A'), self.part('B', 5.), self.part('C', 6.)])
        self.steps(batch)
        self.processes[0].finish(status='FAIL')
        self.assertTrue(self.steps(batch))
        # Both copies now run on their own, in parallel.
        self.assertEqual(len(self.processes), 3)
        for process in self.processes[1:]:
            process.finish()
        self.assertFalse(self.steps(batch))
        rows = batch.scene.lcw_cad_reconstruction.results
        self.assertEqual([r.status for r in rows], ['FAIL', 'PASS', 'PASS'], [r.reason for r in rows])

    def test_open_repair_hint_reaches_only_its_own_unchanged_row(self):
        parts = [self.part('A'), self.part('B', materials=[1]), self.part('C', materials=[2])]
        batch = self.batch(parts)
        self.steps(batch)
        parts[2].data['v'][0][2] = .1  # Edited while its worker ran.
        for process, hint in zip(self.processes, ({}, dict(open_repair_retry=True), dict(open_repair_retry=True))):
            process.finish(status='FAIL', **hint)
        self.assertFalse(self.steps(batch))
        rows = batch.scene.lcw_cad_reconstruction.results
        self.assertEqual([r.status for r in rows], ['FAIL'] * 3)
        self.assertEqual([r.open_repair_retry for r in rows], [False, True, False])

    def test_crashed_leader_is_never_reused(self):
        batch = self.batch([self.part('A'), self.part('B', 5.)])
        self.steps(batch)
        self.processes[0].finish(complete=False)
        self.steps(batch)
        self.assertEqual(len(self.processes), 2)

    def test_tampered_leader_falls_back_to_a_worker(self):
        batch = self.batch([self.part('A'), self.part('B', 5.)])
        self.steps(batch)
        self.processes[0].finish()
        blend = self.processes[0].directory/'solid_0000/full_loops/result.blend'
        blend.write_bytes(b'tampered')
        self.steps(batch)
        self.assertEqual(len(self.processes), 2)
        self.assertFalse((self.processes[1].directory/'solid_0000').exists())
        self.processes[1].finish()
        self.assertFalse(self.steps(batch))
        self.assertEqual(batch.scene.lcw_cad_reconstruction.results[1].status, 'PASS')

    def test_source_edited_while_waiting_gets_its_own_worker(self):
        parts = [self.part('A'), self.part('B', 5.)]
        batch = self.batch(parts)
        self.steps(batch)
        parts[1].data['v'][0][2] = .1
        self.processes[0].finish()
        self.steps(batch)
        self.assertEqual(len(self.processes), 2)

    def test_same_object_retry_and_multi_solid_do_not_reuse(self):
        part = self.part('A')
        batch = self.batch([part, part])
        self.steps(batch)
        self.assertEqual(len(self.processes), 2)
        batch = self.batch([self.part('A'), self.part('B', 5.)], retry=0)
        self.steps(batch)
        self.assertEqual(len(self.processes), 2)
        batch = self.batch([self.part('A', faces='two solids'), self.part('B', 5., faces='two solids')])
        with patch.object(batch, '_expand', lambda i, *_: batch.items[i].update(
                snapshot=self.shared(batch), source_hash=digest(batch.objects[batch.items[i]['object']].data))):
            self.steps(batch)
        self.assertEqual(len(self.processes), 2)
        self.assertEqual(batch.leaders, {})

    @staticmethod
    def shared(batch):
        folder = batch.root/'shared'
        folder.mkdir(exist_ok=True)
        (folder/'source.json').write_text('{}')
        return folder

    def test_progress_never_overwrites_the_stage_of_a_finished_solid(self):
        batch = self.batch([self.part('A')])
        row = batch.scene.lcw_cad_reconstruction.results[0]
        self.steps(batch, 2)
        self.assertEqual((row.status, row.stage), ('RUNNING', 'Analyzing solids'))
        process = self.processes[0]
        source_hash = json.loads((process.directory/'profile.json').read_text())['source_hash']
        write_run(process.directory, source_hash, status='FAIL', complete=False)
        path = process.directory/'auto_manifest.json'
        report = json.loads(path.read_text())
        report['bodies'][0]['topology'] = dict(boundary=4)
        path.write_text(json.dumps(report))
        self.steps(batch, 3)  # The worker still runs.
        self.assertEqual((row.status, row.stage), ('FAIL', 'preflight'))

    def test_changed_units_are_named_also_without_a_result(self):
        for status in ('FAIL', 'PASS'):
            with self.subTest(status):
                batch = self.batch([self.part('A')])
                self.steps(batch, 1)
                batch.scene.unit_settings.scale_length = .001
                self.processes[0].finish(status=status)
                self.steps(batch)
                row = batch.scene.lcw_cad_reconstruction.results[0]
                self.assertEqual((row.status, row.output), ('FAIL', None))
                self.assertIn('units changed', row.reason)

    def test_cancel_removes_waiting_rows(self):
        batch = self.batch([self.part('A'), self.part('B', 5.)])
        self.steps(batch)
        with patch.object(self.module.jobs, 'kill_process_tree', lambda process: None):
            batch.cancel()
        self.assertEqual(batch.scene.lcw_cad_reconstruction.results, [])
        self.assertFalse(batch.waiting or batch.queue or batch.running)
        self.assertFalse(batch.step())


if __name__ == '__main__':
    unittest.main()
