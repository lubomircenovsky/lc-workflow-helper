"""Auto batch adapter: light live capture, external planning and incremental import.

Large solids get independent workers. Small fragments share a process and
all jobs from one object reuse the same verified partition table.
"""
import collections
import hashlib
import io
import json
import shutil
import math
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import bpy
from ..cad_mesh_tool import __version__
from ..cad_mesh_tool.api import code_hash
from ..cad_mesh_tool.auto_policy import completed_bodies, objective_name
from ..cad_mesh_tool.mesh_io import capture, fingerprint, fingerprint_data
from ..cad_mesh_tool.processes import spawn_options
from ..cad_mesh_tool.solids import solid_partitions
from . import jobs, problem_faces, reuse


class _Finished:
    """Process stand-in for a run that was completed without a worker."""
    pid = None

    @staticmethod
    def poll():
        return 0


def settings(state):
    values = dict(auto_reduction=state.auto_reduction,
                  perimeter_clearance_mm=state.auto_perimeter_clearance_mm)
    if not 0 <= values['auto_reduction'] <= 100:
        raise ValueError('Curve reduction must be between 0 and 100')
    if not math.isfinite(values['perimeter_clearance_mm']) or values['perimeter_clearance_mm'] < 0:
        raise ValueError('Perimeter clearance must be finite and non-negative')
    values['auto_objective'] = objective_name(getattr(state, 'auto_objective', 'LIGHTWEIGHT'))
    values['auto_search'] = getattr(state, 'auto_search', 'THOROUGH')
    values['protect_bores'] = getattr(state, 'auto_protect_bores', True)
    values['protect_walls'] = getattr(state, 'auto_protect_walls', True)
    values['adaptive_detection'] = getattr(state, 'auto_adaptive_detection', True)
    values['revolved_profiles'] = getattr(state, 'auto_revolved_profiles', False)
    values['source_repair'] = getattr(state, 'auto_source_repair', False)
    values['intersection_repair'] = getattr(state, 'auto_intersection_repair', True)
    values['intersection_fused'] = getattr(state, 'auto_intersection_fused', False)
    return values


def run_root(state):
    if state.run_root.startswith('//') and not bpy.data.filepath:
        root = Path(tempfile.gettempdir())/'lcw_cad_auto_runs'
        root.mkdir(parents=True, exist_ok=True)
        return root.resolve()
    return jobs.run_root(state)


class AutoBatch(jobs.CADBatch):
    """Modal Auto batch over work items.

    A work item is one source object, or one solid of a multi-solid source.
    Items start as one per object; when an object is captured and has several
    independent solids, it expands into one item per solid. All solid items of
    an object share one immutable source.json (hard link where possible) and
    the worker processes only its ``retry_component``; partitions are computed
    from the same captured snapshot the worker reads, so indices agree.

    Identical single-solid parts that differ only in location wait for the
    first of them (the leader) and receive a copy of its finished result.
    ``leaders`` maps an identity to the leader's run record (with ``item``
    while it runs), or to None when it failed and must not be reused.
    """

    def __init__(self, context, objects, root, retry_component=None):
        self.scene = context.scene
        state = self.scene.lcw_cad_reconstruction
        self.controls = settings(state)
        self.unit_scale = self.scene.unit_settings.scale_length
        self.objects = tuple(objects)
        self.root = root
        self.retry_component = retry_component
        self.view_layer = context.view_layer
        self.incomplete = set()
        self.leaders = {}
        self.waiting = {}
        self.max_workers = min(max(int(state.concurrent_workers), 1), 16)
        self.timeout_seconds = jobs.worker_timeout_seconds(state)
        self.completed = 0
        self.running = {}
        self.cancelled = False
        self.row_offset = len(state.results)
        parent = bpy.data.collections.new('CAD_Auto_'+(state.input_collection.name if state.mode == 'COLLECTION' else 'Selected'))
        self.scene.collection.children.link(parent)
        # SELECTED routes directly to this fresh destination through _destination.
        self.routing = dict(mode='AUTO', input=None, output=parent)
        self.items = []
        for index, source in enumerate(self.objects):
            row = state.results.add()
            row.source = source
            row.source_label = source.name
            row.execution_mode = 'AUTO'
            row.status = 'PENDING'
            row.stage = 'Queued'
            self.items.append(dict(object=index, component=retry_component, row=self.row_offset+index,
                                   snapshot=None, imported=set()))
        self.queue = collections.deque(range(len(self.items)))
        # Spare worker slots let a running solid evaluate its Auto variants in
        # parallel processes once the queue no longer needs them.
        self.slot_dir = self.root/f'_variant_slots_{uuid.uuid4().hex}'
        self.slot_dir.mkdir(parents=True, exist_ok=True)
        self._publish_capacity()

    def _publish_capacity(self):
        spare = max(0, self.max_workers - len(self.running) - len(self.queue))
        try:
            (self.slot_dir/'capacity.tmp').write_text(str(spare), encoding='utf8')
            (self.slot_dir/'capacity.tmp').replace(self.slot_dir/'capacity.txt')
        except OSError:
            pass

    def _release_slots_of(self, pid):
        for slot in self.slot_dir.glob('slot_*'):
            try:
                if slot.read_text(encoding='utf8').strip() == str(pid):slot.unlink()
            except OSError:
                pass

    def _stop_expired_workers(self):
        jobs.stop_expired_workers(self.running, self.timeout_seconds, tree=True)

    @property
    def next_index(self):
        # Base-class compatibility: number of items already started.
        return len(self.items)-len(self.queue)-sum(map(len, self.waiting.values()))

    def _identical(self, source):
        """Return (identity, leader) of a source; leader as described in the class."""
        if self.retry_component is not None:
            return None, None
        key = reuse.identity(fingerprint_data(source))
        leader = self.leaders.get(key)
        if leader is not None and leader['source_name'] == source.name:
            return None, None  # The same object listed twice is a requested rerun.
        # A failed leader disables reuse for this part; its copies run normally.
        return (None if key in self.leaders and leader is None else key), leader

    def _settle(self, index, job):
        """Publish a finished leader and requeue the identical parts waiting for it."""
        key = self.items[index].get('identity')
        if key is None:
            return
        row = self._row(index)
        done = (row.status in jobs.COLORS and row.output is not None
                and not job.get('timed_out') and not job.get('interrupted_reason'))
        self.leaders[key] = {k: v for k, v in job['leader'].items() if k != 'item'} if done else None
        self.queue.extendleft(reversed(self.waiting.pop(index, [])))

    def _row(self, item_id):
        return self.scene.lcw_cad_reconstruction.results[self.items[item_id]['row']]

    def _expand(self, item_id, snapshot, source_hash):
        """Split a captured multi-solid source into per-solid work items."""
        item = self.items[item_id]
        partitions = solid_partitions(snapshot['faces'], snapshot['vertices'])
        if len(partitions) < 2:
            return
        shared = self.root/uuid.uuid4().hex
        shared.mkdir()
        from ..cad_mesh_tool.solids import component_batches, mark_open

        if not self.controls.get('source_repair'):
            mark_open(partitions, snapshot['faces'])
        batches = component_batches(partitions)
        payload = json.dumps(dict(snapshot, auto_partitions=partitions)).encode('utf8')
        digest = hashlib.sha256(payload).hexdigest()
        (shared/'source.json').write_bytes(payload)
        (shared/'SHARED_SOURCE').write_text('Immutable source shared by per-solid Auto runs\n', encoding='utf8')
        state = self.scene.lcw_cad_reconstruction
        source = self.objects[item['object']]
        item.update(component=0, snapshot=shared, source_hash=source_hash,
                    components=batches[0], snapshot_digest=digest)
        self._row(item_id).source_label = f'{source.name} / Solid 1'
        children = []
        for batch in batches[1:]:
            component = batch[0]
            row = state.results.add()
            row.source = source
            row.source_label = f'{source.name} / Solid {component+1}'
            row.execution_mode = 'AUTO'
            row.status = 'PENDING'
            row.stage = 'Queued'
            self.items.append(dict(object=item['object'], component=component, row=len(state.results)-1,
                                   snapshot=shared, source_hash=source_hash, imported=set(),
                                   components=batch, snapshot_digest=digest))
            children.append(len(self.items)-1)
        # Run the remaining solids of this object next, keeping objects compact.
        self.queue.extendleft(reversed(children))

    def _start_worker(self, item_id):
        item = self.items[item_id]
        source = self.objects[item['object']]
        row = self._row(item_id)
        directory = self.root/uuid.uuid4().hex
        row.auto_run_dir = row.run_dir = str(directory)
        row.status = 'RUNNING'
        log = None
        identity = leader = None
        try:
            if bpy.context.scene != self.scene or self.scene.unit_settings.scale_length != self.unit_scale:
                raise ValueError('Scene or units changed during Auto run. Restart reconstruction.')
            if item['snapshot'] is None:
                issues = jobs.preflight_object(source, check_topology=False)
                if issues:raise ValueError('; '.join(issues))
                identity, leader = self._identical(source)
                if leader is not None and 'item' in leader:
                    self.waiting.setdefault(leader['item'], []).append(item_id)
                    row.auto_run_dir = row.run_dir = ''
                    row.status = 'PENDING'
                    row.stage = f"Waiting for identical {leader['source_name']}"
                    return
                snapshot = capture(source, check_topology=False, join_open_seams=True)
                source_hash = snapshot['source_hash']
                if self.retry_component is None:
                    self._expand(item_id, snapshot, source_hash)
            else:
                snapshot = None
                source_hash = item['source_hash']
                if fingerprint(source) != source_hash:
                    raise ValueError('Source changed during Auto run')
            directory.mkdir()
            if item['snapshot'] is None:
                (directory/'source.json').write_text(json.dumps(snapshot), encoding='utf8')
            else:
                try:os.link(item['snapshot']/'source.json', directory/'source.json')
                except OSError:shutil.copy2(item['snapshot']/'source.json', directory/'source.json')
            profile = dict(self.controls, method='CAD_AUTO', delivery='CAD_AUTO_VARIANTS',
                           source_name=source.name, source_hash=source_hash,
                           code_hash=code_hash(), tool_version=__version__, sample_count=20000,
                           unit_scale=self.unit_scale,
                           component_batch=item.get('components'),
                           snapshot_digest=item.get('snapshot_digest'),
                           retry_component=item['component'],
                           variant_slot_dir=str(self.slot_dir),
                           worker_timeout_minutes=self.timeout_seconds / 60)
            (directory/'profile.json').write_text(json.dumps(profile, indent=2), encoding='utf8')
            if leader is not None and self._reuse(item_id, leader, source, source_hash, directory):
                return
            log = (directory/'worker.log').open('w', encoding='utf8')
            worker = Path(__file__).resolve().parents[1]/'cad_mesh_tool/auto_worker.py'
            process = subprocess.Popen([bpy.app.binary_path, '--background', '--factory-startup',
                '--python-exit-code', '1', '--python', str(worker), '--', str(directory)],
                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                **spawn_options(group=True))
            self.running[item_id] = dict(index=item_id, process=process, log=log, run_dir=directory,
                log_position=0, phase='Analyzing solids', source_hash=source_hash,
                started=time.perf_counter(), imported=item['imported'],
                leader=dict(run_dir=directory, source_name=source.name, source_hash=source_hash,
                            location=tuple(source.matrix_world.translation)))
            # A multi-solid source was split above and never leads. A leader
            # whose files no longer verify is replaced by this fresh run.
            if identity is not None and item['snapshot'] is None:
                item['identity'] = identity
                self.leaders[identity] = dict(self.running[item_id]['leader'], item=item_id)
        except Exception as error:
            if log:log.close()
            row.status = 'FAIL';row.reason = str(error);row.stage = 'Auto preparation'
            self.completed += 1

    def _reuse(self, item_id, leader, source, source_hash, directory):
        """Finish the item from an identical part; False means run a normal worker."""
        try:
            reuse.publish(leader, directory, source.name, source_hash, code_hash(),
                          source.matrix_world.translation, self.unit_scale)
        except (OSError, ValueError, KeyError):
            for path in directory.glob('solid_*'):
                shutil.rmtree(path)
            (directory/'auto_manifest.json').unlink(missing_ok=True)
            return False
        # The ordinary finish path verifies the source and the artifact again.
        self.running[item_id] = dict(index=item_id, process=_Finished, log=io.StringIO(), run_dir=directory,
            log_position=0, phase='Reusing identical part', source_hash=source_hash,
            started=time.perf_counter(), imported=self.items[item_id]['imported'])
        self._finish_worker(item_id)
        return True

    def _import_completed(self, index):
        job = self.running[index]
        path = job['run_dir']/'auto_manifest.json'
        if not path.exists():return
        report = json.loads(path.read_text(encoding='utf8'))
        if report['source_hash'] != job['source_hash'] or report['code_hash'] != code_hash():
            raise ValueError('Auto report source or implementation changed')
        state = self.scene.lcw_cad_reconstruction
        source = self.objects[self.items[index]['object']]
        # One synchronous UI tick cannot change the source between blocked fragments.
        current_hash = None
        for item in completed_bodies(report, job.get('timed_out', False),
                                     job.get('interrupted_reason'),
                                     include_unfinished=not job.get('cancelled', False)):
            component = item['component_index']
            if component in job['imported']:continue
            row_index = self.items[index]['row'] if not job['imported'] else len(state.results)
            if row_index == len(state.results):state.results.add()
            row = state.results[row_index]
            output = None;manifest = {};status = item['status'];reason = item['reason'];open_repair = item.get('open_repair_retry') is True
            directory = job['run_dir']
            try:
                # Also for solids without a result: their diagnosis used the old scale.
                if self.scene.unit_settings.scale_length != self.unit_scale:
                    raise ValueError('Scene or units changed during Auto run. Restart reconstruction.')
                if current_hash is None:
                    current_hash = fingerprint(source)
                if current_hash != job['source_hash']:
                    raise ValueError('Source changed during Auto run')
                if item['winner']:
                    directory = (job['run_dir']/item['winner']).resolve()
                    if not directory.is_relative_to(job['run_dir'].resolve()):raise ValueError('Auto result escaped run directory')
                    manifest = json.loads((directory/'manifest.json').read_text(encoding='utf8'))
                    if manifest['result_sha256'] != item['result_sha256']:raise ValueError('Auto winner artifact changed')
                    if manifest.get('partial') and manifest.get('summary'):
                        # Selection metrics must not hide preserved junctions,
                        # stage fallbacks or sharp-edge/shading warnings.
                        reason = manifest['summary']+' '+reason
                    output = jobs._import_result(state, source, directory, status, self.routing)
                    manifest = dict(manifest, partial=status == 'REVIEW', summary=reason)
            except Exception as error:
                open_repair = False
                status = 'FAIL';reason = f'Auto import/integrity failure: {error}'
            stage = (status != 'PASS' and problem_faces.auto_stage(item)) or 'Auto complete'
            jobs._result_record(state, source, directory, status, reason, stage, output,
                                manifest, item.get('guarded', False), row_index, 0., item.get('seconds', 0.))
            row.execution_mode = 'AUTO';row.auto_run_dir = str(job['run_dir'])
            row.open_repair_retry = open_repair
            row.component_index = component;row.source_label = f'{source.name} / Solid {component+1}'
            row.strategy_summary = f"{item.get('selected_variant', 'Blocked source')}: {reason}"
            if item.get('winner'):
                change = 100 * (item['before'] - item['triangles']) / max(1, item['before'])
                gain = f'{change:.1f}% reduction' if item['triangles'] < item['before'] else 'no triangle reduction'
                row.metrics_summary = f"{item['before']} -> {item['triangles']} triangles ({gain}) | {item['accepted']}/{item['detected']} reconstructed | {item['reduced']} reduced | {len(item['untreated'])} retained"
            job['imported'].add(component)

    def _read_worker_progress(self, job):
        super()._read_worker_progress(job)
        try:self._import_completed(job['index'])
        except PermissionError:
            # A Windows rename/reader sharing collision is transient. Poll on
            # the next UI tick rather than cancelling every active worker.
            pass

    def _finish_worker(self, index):
        try:self._finish_worker_report(index)
        except PermissionError as error:
            job = self.running[index]
            since = job.setdefault('report_blocked_since', time.perf_counter())
            if time.perf_counter()-since < 5.:
                return
            # Bound retries even after the process has exited. Keep imported
            # bodies and isolate a persistent file-access failure to this item.
            state = self.scene.lcw_cad_reconstruction
            row = state.results.add() if job['imported'] else self._row(index)
            row.source = self.objects[self.items[index]['object']];row.source_label = self._row(index).source_label or row.source.name
            row.execution_mode = 'AUTO';row.status = 'FAIL';row.stage = 'Auto report'
            row.auto_run_dir = row.run_dir = str(job['run_dir'])
            row.reason = f'Auto report remained inaccessible; completed results preserved: {error}'
            job['log'].close()
            del self.running[index]
            self.completed += 1

    def _finish_worker_report(self, index):
        job = self.running[index]
        report_path = job['run_dir']/'auto_manifest.json'
        complete = report_path.exists() and json.loads(report_path.read_text(encoding='utf8')).get('complete')
        if not complete or job.get('timed_out'):
            self.incomplete.add(self.objects[self.items[index]['object']])
        if not complete and not job.get('timed_out'):
            job['interrupted_reason'] = 'Worker stopped unexpectedly'
        self._import_completed(index)
        job['log'].close()
        if not job['imported']:
            state = self.scene.lcw_cad_reconstruction
            row = self._row(index) if not job['imported'] else state.results.add()
            row.source = self.objects[self.items[index]['object']];row.source_label = self._row(index).source_label or row.source.name
            row.execution_mode = 'AUTO';row.status = 'FAIL';row.stage = 'Auto worker'
            row.auto_run_dir = row.run_dir = str(job['run_dir'])
            failure = job['run_dir']/'failure.json'
            row.reason = json.loads(failure.read_text(encoding='utf8'))['error'] if failure.exists() else 'Auto worker stopped before all solids completed; completed results preserved.'
            if job.get('timed_out'):
                row.reason = f'Worker exceeded the {self.timeout_seconds / 60:g} minute time limit during preparation.'
        del self.running[index]
        self.completed += 1

    def cancel(self):
        for index in list(self.running):
            job = self.running[index]
            jobs.kill_process_tree(job['process'])
            job['cancelled'] = True
            job['interrupted_reason'] = 'Cancelled by user'
            try:self._import_completed(index)
            except (OSError, ValueError):pass
        self.cancelled = True
        for job in self.running.values():
            job['log'].close()
        self.running.clear()
        self.queue.clear()
        self.waiting.clear()
        state = self.scene.lcw_cad_reconstruction
        rows = state.results
        for row_index in sorted({item['row'] for item in self.items}, reverse=True):
            if row_index < len(rows) and rows[row_index].status in {'PENDING', 'RUNNING'}:
                rows.remove(row_index)
        state.active_result = min(max(state.active_result, 0), max(len(rows) - 1, 0))
        shutil.rmtree(self.slot_dir, ignore_errors=True)
        state.progress = 'Cancelled; completed results preserved'

    def _progress(self):
        phases = ', '.join(f"{self._row(i).source_label}: {job['phase']}"
                           for i, job in sorted(self.running.items()))
        self.scene.lcw_cad_reconstruction.progress = (
            f'Queued {len(self.queue) + sum(map(len, self.waiting.values()))} | Running {len(self.running)} | Done {self.completed}'
            + (f' | {phases}' if phases else ''))

    def step(self):
        state = self.scene.lcw_cad_reconstruction
        if self.cancelled:
            return False
        self._stop_expired_workers()
        for index, job in sorted(self.running.items()):
            if job['process'].poll() is not None:
                # The worker has exited, so any variant slots it held are stale
                # even if its report is still locked and finishing is retried.
                pid = getattr(job['process'], 'pid', None)
                self._finish_worker(index)
                if index not in self.running:
                    self._settle(index, job)
                if pid is not None:
                    self._release_slots_of(pid)
                self._publish_capacity()
                self._progress()
                return True
            self._read_worker_progress(job)
        if self.queue and len(self.running) < self.max_workers:
            self._start_worker(self.queue.popleft())
            self._publish_capacity()
            self._progress()
            return True
        if not self.running and not self.queue:
            shutil.rmtree(self.slot_dir, ignore_errors=True)
            if self.retry_component is None:
                jobs.show_latest_results(state, self.row_offset, self.view_layer, self.incomplete)
            state.progress = f'Complete: {len(self.items)} CAD work item(s)'
            return False
        self._progress()
        return True
