"""One external process per object; solids and immutable variants run sequentially."""
import hashlib
import math
import json
import os
import pickle
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bpy
import numpy as np
from cad_mesh_tool.api import code_hash
from cad_mesh_tool.artifacts import publish_json
from cad_mesh_tool.auto_policy import (variants, fallback_variant, fast_complete, winner, solid_order, objective_name,
                                       loops_deferred, loops_redundant, LOOPS_OMITTED)
from cad_mesh_tool.geometry import topology
from cad_mesh_tool.operations import decision
from cad_mesh_tool.processes import kill as kill_process, spawn_options
from cad_mesh_tool.solids import solid_partitions, extract_component
from cad_mesh_tool.worker import main as run_variant, prepare_source, source_digest, source_intersections_report


PARALLEL_VARIANT_TRIANGLES = 4000


def acquire_slot(profile):
    """Claim one spare CPU slot published by the batch (atomic slot files)."""
    directory = profile.get('variant_slot_dir')
    if not directory:return None
    directory = Path(directory)
    try:capacity = int((directory/'capacity.txt').read_text(encoding='utf8').strip() or 0)
    except (OSError, ValueError):return None
    for number in range(max(0, capacity)):
        slot = directory/f'slot_{number}'
        try:descriptor = os.open(slot, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:continue
        os.write(descriptor, str(os.getpid()).encode())
        os.close(descriptor)
        return slot
    return None


def release_slot(slot):
    if slot is None:return
    try:slot.unlink()
    except OSError:pass


def read(path):
    return json.loads(path.read_text(encoding='utf8'))


def publish(root, report):
    publish_json(root/'auto_manifest.json', report)


def select_winner(item, objective='LIGHTWEIGHT'):
    best = winner(item['trials'], objective)
    item['objective'] = objective
    if best:
        item.update(status=best['status'], winner=best['path'], selected_variant=best['variant'],
                    detected=best['detected'], accepted=best['accepted'], reduced=best['reduced'],
                    untreated=best['untreated'], before=best['before'], triangles=best['triangles'],
                    loops=best['loops'], result_sha256=best['result_sha256'])
        criterion = ('Editable objective: a variant with support loops first, then fewest retained regions, most support loops and fewest triangles. '
                     if objective == 'EDITABLE' else
                     'Lowest final triangle count among validated variants; ties prefer more reduced and reconstructed regions. ')
        item['reason'] = (criterion
                          + ('Support loops retained. ' if best['loops'] else 'No support loops in this result. ')
                          + f"{best['accepted']}/{best['detected']} regions reconstructed; {best['reduced']} reduced; "
                          + f"{len(best['untreated'])} retained; {best['loops']} loops.")
        item['reduced_triangles'] = best['triangles'] < best['before']
        if not item['reduced_triangles']:
            item['reason'] = (f"No triangle reduction ({best['before']} -> {best['triangles']}): "
                              'the result is valid but not lighter than the source. ' + item['reason'])
    else:
        item['reason'] = 'No fully validated Auto variant; inspect recorded failures.'

def topology_hint(body, counts):
    """What is left of the source defect after exact seams were joined."""
    parts = [f'{counts[key]} {label}' for key, label in (
        ('boundary', 'open edge(s)'), ('nonmanifold', 'non-manifold edge(s)'),
        ('winding', 'inconsistently wound edge(s)'), ('duplicates', 'duplicate face(s)')) if counts[key]]
    joined = body.get('exact_seams', {}).get('merged_vertices')
    return ('Remaining: ' + ', '.join(parts)
            + (f'; {joined} split vertices were rejoined exactly.' if joined else '.'))


def process_open_surface(root, item, body, profile, partition):
    """Reduce a solid whose open boundary or intersections stay; add the result, or the refusal, to ``item``."""
    from cad_mesh_tool import open_surface
    from cad_mesh_tool.operations import DEFAULTS

    started, index, blocked = time.perf_counter(), item['component_index'], item['reason']
    directory = root/f'solid_{index:04d}'/'open_surface'
    objects_before, meshes_before = set(bpy.data.objects), set(bpy.data.meshes)
    print('AUTO_VARIANT', index, 'open_surface', flush=True)
    try:
        directory.mkdir(parents=True, exist_ok=False)
        options = dict(profile, method='A', delivery='EDITABLE_NGONS', operations=dict(DEFAULTS, perimeter_loops=False),
                       component_index=index, shared_interface_reversed_faces=partition['reversed_faces'],
                       straight_walls=dict(enabled=True, normal_limit_deg=None))
        (directory/'source.json').write_text(json.dumps(body), encoding='utf8')
        (directory/'profile.json').write_text(json.dumps(options, indent=2), encoding='utf8')
        manifest = open_surface.run(directory, body, options)
    except Exception as error:
        # Optional: the solid stays blocked exactly as without this step.
        if not isinstance(error, ValueError):
            traceback.print_exc()
        item['open_surface_refused'] = str(error)
        item['reason'] += f' Reduction with the defect kept refused: {error}.'
    else:
        item['trials'].append(dict(
            variant='open_surface', order=0, path=str(directory.relative_to(root)), status='REVIEW',
            triangles=manifest['final']['t'], before=manifest['before']['t'], reduced=0, accepted=0, detected=0,
            skipped=0, unplanned=[], untreated=[], loops=0, partial=True, result_sha256=manifest['result_sha256']))
        select_winner(item, item['objective'])
        item.update(surface_kind=manifest['surface_kind'], epsilon_m=manifest['open_surface']['epsilon_m'])
        item['reason'] = blocked if item['reduced_triangles'] else 'No triangle could be removed. ' + blocked
        report = manifest['open_surface']
        item['fragment_kept'] = report['fragment_kept']
        item['solid_kept'] = report['taken_over'] or item['surface_kind'] == 'CLOSED' and not item['reduced_triangles']
        if report['taken_over']:
            item['reason'] += ' Every reduction failed validation; the source was taken over unchanged.'
        for key, text in (('source_intersections_kept', 'intersecting triangle pair(s)'),
                          ('branched_vertices_kept', 'branching point(s) of the open boundary')):
            if report[key]:
                item.setdefault('source_defects_kept', {})[key] = report[key]
                item['reason'] += f' {report[key]} {text} of the source stay unchanged in the result.'
    finally:
        for obj in set(bpy.data.objects)-objects_before:bpy.data.objects.remove(obj, do_unlink=True)
        for mesh in set(bpy.data.meshes)-meshes_before:
            if mesh.users == 0:bpy.data.meshes.remove(mesh)
    item['seconds'] = time.perf_counter()-started


def process_body(root, source, profile, index, partition, checkpoint=None):
    started = time.perf_counter()
    item = dict(component_index=index, status='FAIL', trials=[], winner=None)
    objective = objective_name(profile.get('auto_objective'))
    fast = profile.get('auto_search', 'THOROUGH') == 'FAST'
    item['search'] = 'FAST' if fast else 'THOROUGH'
    body = extract_component(source, partition['faces'], partition['reversed_faces'],
                             index=source.get('_component_index'))
    body.pop('_component_index', None)
    # Before any repair: a cap or union changes the count that variants report as ``before``.
    source_triangles = len(body.get('triangles') or ())
    counts = topology(body['faces'])
    repair = None
    if profile.get('source_repair') and any(counts[k] for k in ('boundary', 'nonmanifold', 'winding', 'duplicates')):
        from cad_mesh_tool.open_repair import repair_open_solid

        try:
            body, repair = repair_open_solid(body)
        except ValueError as error:
            item['source_repair'] = dict(refused=str(error))
        else:
            body.pop('step_faces', None)
            item['source_repair'] = repair
            item['source_topology'] = counts
            # Every variant reports the repair and is never PASS on its own.
            profile = dict(profile, source_repair_report=repair)
            counts = topology(body['faces'])
    item['topology'] = counts
    item['guarded'] = bool(counts['nonmanifold'])
    if any(counts[k] for k in ('boundary', 'winding', 'duplicates')):
        item['reason'] = 'Source solid has open boundaries, winding errors or duplicate faces.'
        if len(body['faces']) < 4:
            item['reason'] = f"Open fragment of {len(body['faces'])} face(s), not a solid; it stays unchanged."
        item['reason'] += ' ' + topology_hint(body, counts)
        if 'refused' in item.get('source_repair', {}):
            item['reason'] += f" Repair refused: {item['source_repair']['refused']}."
        elif len(body['faces']) >= 4 and not profile.get('source_repair'):
            from cad_mesh_tool.open_repair import repair_open_solid

            # Dry run on the working copy, so the advice is measured, not guessed.
            try:
                trial, _ = repair_open_solid(body)
            except ValueError as error:
                item['reason'] += f' Repair Open Solids would not help: {error}.'
            else:
                try:
                    pairs = len(source_intersections_report(trial)['intersections'])
                except Exception as error:  # Without the check there is no recommendation.
                    item['reason'] += f' Repair Open Solids could not be checked for intersections: {error}.'
                else:
                    if pairs:
                        item['reason'] += (f' Repair Open Solids would not help: the closed solid would have '
                                           f'{pairs} intersecting triangle pairs.')
                    else:
                        item['open_repair_retry'] = True
                        item['reason'] += (' Repair Open Solids can close it without intersections: '
                                           'use Retry with Open Repair.')
        from cad_mesh_tool.open_surface import wanted

        if wanted(profile, counts, body['faces']):
            item['objective'] = objective
            process_open_surface(root, item, body, profile, partition)
        return item
    # One detection pass per solid. Every variant receives the same immutable
    # source text and verifies the prepared plan against its digest.
    body_text = json.dumps(body)
    if 'auto_reduction' in profile:
        # Discovery needs a provisional tolerance above its cylinder-fit
        # residuals. The relative planner replaces all targets before use.
        profile = dict(profile, epsilon_m=0.0004, hole_detail_factor=1., hole_epsilon_mm=0.)
    prepared = prepare_source(json.loads(body_text), profile)
    hits = prepared['source_intersections']
    item['source_intersections'] = hits
    if hits['intersections']:
        item['reason'] = f"Source solid has {len(hits['intersections'])} intersecting triangle pairs."
        if repair is not None:
            item['reason'] += ' (after source repair)'
            return item
        if not profile.get('intersection_repair'):
            return item
        from cad_mesh_tool.self_union import Refused, repair_self_intersections

        # item['source_intersections'] keeps the original pairs, so a refused
        # solid still shows its problem areas on the source.
        try:
            report = {}
            repaired, report = repair_self_intersections(
                body, len(hits['intersections']), bool(partition.get('shared_interface_faces')),
                bool(profile.get('intersection_fused')))
            body_text = json.dumps(repaired)
            prepared = prepare_source(json.loads(body_text), profile)
            if prepared['source_intersections']['intersections']:
                raise Refused('the repaired solid still intersects itself')
        except ValueError as error:
            # Discovery may also reject the repaired copy; the source stays blocked either way.
            item['intersection_repair'] = dict(getattr(error, 'measured', None) or report, refused=str(error))
            item['reason'] += f' Automatic repair refused: {error}.'
            from cad_mesh_tool.open_surface import wanted

            if wanted(profile, counts, body['faces']):
                item['objective'] = objective
                process_open_surface(root, item, body, profile, partition)
            return item
        # Variants see only the repaired copy; this lets them measure against the user's solid.
        original_path = root/f'solid_{index:04d}'/'original.json'
        original_path.parent.mkdir(parents=True, exist_ok=True)
        original_path.write_text(json.dumps({k: body[k] for k in ('vertices', 'triangles')}), encoding='utf8')
        body, repair = repaired, report
        item['intersection_repair'] = report
        profile = dict(profile, source_repair_report=report, original_path=str(original_path.resolve()))
    if 'auto_reduction' in profile:
        plan = prepared['discovery']
        if not plan['features'] and profile.get('revolved_profiles'):
            from cad_mesh_tool.auto_policy import angular_step

            diagonal = float(np.linalg.norm(np.ptp(body['vertices'], axis=0)))
            plan['auto_envelope_m'] = max(1e-6, diagonal * math.sin(angular_step(profile['auto_reduction']) / 4) ** 2)
        profile['epsilon_m'] = plan['auto_envelope_m']
        item.update(auto_reduction=profile['auto_reduction'], epsilon_m=profile['epsilon_m'])
    prepared.update(source_sha256=source_digest(body_text),
                    profile={k: profile.get(k) for k in ('epsilon_m', 'hole_detail_factor', 'hole_epsilon_mm',
                                                         'auto_reduction', 'adaptive_detection',
                                                         'protect_bores', 'protect_walls')})
    features = prepared['discovery']['features']
    item['detected'] = len(features)
    choices = [(order,)+choice for order, choice in enumerate(variants(features))]
    pending = list(choices)
    if fast and objective == 'EDITABLE':
        pending.sort(key=lambda c: c[1] == 'full')
    # Held back until ``full`` finishes, inline and parallel alike; see finish().
    deferred = []
    if loops_deferred(objective, profile.get('perimeter_clearance_mm')):
        deferred = [c for c in pending if c[1] == 'full_loops']
        pending = [c for c in pending if c[1] != 'full_loops']
    children = {}
    fallback_checked = False
    prepared_path = None
    body_root = root/f'solid_{index:04d}'

    def choose_winner():
        select_winner(item, objective)
        if repair is not None:
            # Also in every progress checkpoint, so an interrupted run says so.
            from cad_mesh_tool.open_repair import describe

            item['reason'] = describe(repair) + ' ' + item['reason']
            final = next((t.get('original_distance') for t in item['trials'] if t['path'] == item['winner']), None)
            if final:
                from cad_mesh_tool.self_union import describe_final

                item['original_distance'] = final
                item['reason'] += ' ' + describe_final(final)
        if item.get('omission_reason'):
            item['reason'] += ' ' + item['omission_reason']

    def prepare_directory(order, label, operations, preserve, extra=None):
        directory = body_root/label
        directory.mkdir(parents=True, exist_ok=False)
        options = dict(profile, method='A', delivery='EDITABLE_NGONS', operations=operations,
                       preserve_curve_segmentation=preserve, preserve_nonmanifold=item['guarded'],
                       component_index=index, shared_interface_reversed_faces=partition['reversed_faces'],
                       straight_walls=dict(enabled=True, normal_limit_deg=None),
                       # Auto may reduce a requested support clearance that does not fit.
                       perimeter_clearance_policy='shrink', **(extra or {}))
        (directory/'source.json').write_text(body_text, encoding='utf8')
        (directory/'profile.json').write_text(json.dumps(options, indent=2), encoding='utf8')
        print('AUTO_VARIANT', index, label, flush=True)
        return directory

    def finish(order, label, operations, preserve, directory, error=None, stage=None, trace=None):
        nonlocal fallback_checked
        trial = dict(variant=label, order=order, path=str(directory.relative_to(root)), status='FAIL')
        try:
            if error is not None:raise ValueError(error)
            manifest = read(directory/'manifest.json')
            validation = read(directory/'validation_final.json')
            if manifest['geometry_status'] != 'PASS' or not all(validation['checks'].values()):
                raise ValueError('Auto variant did not pass final validation')
            plan = read(directory/'plan.json')['features']
            skipped = {s['feature'] for s in manifest['skipped_features']}
            supported = set(manifest.get('supported_features', ()))
            untreated = [f['id'] for f in plan if f['id'] in skipped or
                         (f['id'] not in supported and decision(f['category'], operations, preserve) != 'REBUILD')]
            accepted = len(plan)-len(untreated)
            # User-protected features are intentionally untreated, not a finding.
            intended = set(manifest.get('user_protected_features', ()))
            # A deliberately disabled support on a straight opening is informational.
            if not operations['perimeter_loops']:
                intended.update(f['id'] for f in plan if f['category'] == 'rectangular_hole')
            # A repaired source is never PASS: the cap or weld is not authored.
            partial = (manifest['partial'] or any(f not in intended for f in untreated)
                       or repair is not None)
            trial.update(status='REVIEW' if partial else 'PASS', triangles=manifest['final']['t'],
                         # Gains are measured against the user's mesh, not the capped or repaired copy.
                         before=(repair is not None and source_triangles) or manifest['before']['t'], reduced=manifest['operation_results']['curves_reduced'],
                         accepted=accepted, detected=len(plan), skipped=len(skipped),
                         unplanned=[i for i in untreated if i not in intended],
                         untreated=untreated, loops=manifest['operation_results']['perimeter_loops_created'],
                         dimensions=len(manifest.get('dimension_checks', [])),
                         preserve_segments=preserve, partial=partial,
                         original_distance=manifest.get('original_distance'),
                         result_sha256=manifest['result_sha256'])
        except Exception as failure:
            trial['error'] = str(failure)
            if not (directory/'auto_failure.json').exists():
                (directory/'auto_failure.json').write_text(json.dumps(dict(error=str(failure),
                    stage=stage or 'startup', traceback=trace or traceback.format_exc()), indent=2), encoding='utf8')
        item['trials'].append(trial)
        # Completion order varies with parallel variants; ranking and reports
        # use the deterministic variant order.
        item['trials'].sort(key=lambda value: value['order'])
        released = list(deferred) if label == 'full' else []
        if released:
            deferred.clear()
            pending.extend(released)
        if fast and pending and fast_complete(trial, objective):
            # Only drop work that has not started yet. An already running
            # alternative can finish on a spare slot and compete as usual.
            item['omitted_variants'] = [c[1] for c in pending]
            pending.clear()
            fallback_checked = True
        elif released and loops_redundant(trial, source_triangles):
            for choice in released:pending.remove(choice)
            item['omitted_variants'] = [c[1] for c in released]
            item['omission_reason'] = LOOPS_OMITTED
        choose_winner()
        item['seconds'] = time.perf_counter()-started
        if checkpoint is not None:
            checkpoint(item)

    def collect(block=False):
        while children:
            for order in sorted(children):
                process, slot, args, directory = children[order]
                if process.poll() is None:continue
                release_slot(slot)
                del children[order]
                error = stage = trace = None
                if not (directory/'manifest.json').exists():
                    failure = directory/'failure.json'
                    detail = read(failure) if failure.exists() else {}
                    error = detail.get('error') or f'Variant worker exited with code {process.returncode}'
                    stage, trace = detail.get('stage'), detail.get('traceback')
                finish(*args, directory, error, stage, trace)
            if not block or not children:return
            time.sleep(.2)

    def launch(order, label, operations, preserve, slot):
        nonlocal prepared_path
        # Everything between claiming the slot and registering the child is
        # inside one guard: a failed directory, profile, pickle, log or start
        # releases the slot before the error propagates.
        try:
            if prepared_path is None:
                path = body_root/'prepared.pkl'
                body_root.mkdir(parents=True, exist_ok=True)
                with path.open('wb') as stream:pickle.dump(prepared, stream)
                prepared_path = path
            directory = prepare_directory(order, label, operations, preserve,
                                          dict(prepared_path=str(prepared_path)))
            with (directory/'worker.log').open('w', encoding='utf8') as log:
                # Variants stay in this worker's process group, so stopping
                # the Auto worker's tree also stops them.
                process = subprocess.Popen([bpy.app.binary_path, '--background', '--factory-startup',
                    '--python-exit-code', '1', '--python', str(Path(__file__).with_name('worker.py')),
                    '--', str(directory)],
                    stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **spawn_options())
        except BaseException:
            release_slot(slot)
            raise
        children[order] = (process, slot, (order, label, operations, preserve), directory)

    def stop_children():
        # Any exception (failed start, failed result handling, interrupt)
        # must not leave variant processes running or slots claimed.
        running = list(children.values()) + ([speculative] if speculative is not None else [])
        children.clear()
        for process, slot, _, _ in running:
            try:
                kill_process(process)
            finally:
                release_slot(slot)

    def discard_speculative():
        nonlocal speculative
        if speculative is None:return
        process, slot, _, directory = speculative
        speculative = None
        try:
            kill_process(process)
        finally:
            release_slot(slot)
        shutil.rmtree(directory, ignore_errors=True)

    # Large solids run every variant in a child process: this process keeps
    # one of them on its own slot and starts the others whenever the batch
    # publishes a spare slot, also while earlier variants are still running.
    # Small solids stay in-process; a child's start-up would cost more.
    use_children = bool(profile.get('variant_slot_dir')) and len(body['triangles']) >= profile.get(
        'parallel_variant_triangles', PARALLEL_VARIANT_TRIANGLES)
    # The holes-only fallback depends on the other variants' outcome. With a
    # spare slot it is computed speculatively and only used if the ordinary
    # rule (auto_policy.fallback_variant) asks for it; otherwise discarded.
    possible = fallback_variant(features, [dict(variant='full', status='FAIL')]) if use_children else None
    speculative = None
    try:
        while True:
            if use_children:
                while pending:
                    own = not any(slot is None for _, slot, _, _ in children.values())
                    slot = None if own else acquire_slot(profile)
                    if not own and slot is None:break
                    launch(*pending.pop(0), slot)
                # Without full_loops no later result can still ask for the fallback.
                if fallback_checked or (item.get('omission_reason')
                                        and fallback_variant(features, item['trials']) is None):
                    discard_speculative()
                elif (not pending and possible is not None and speculative is None
                        and len(choices) < 4 and not any(c[1] == possible[0] for c in choices)):
                    slot = acquire_slot(profile)
                    if slot is not None:
                        launch(len(choices), *possible, slot)
                        speculative = children.pop(len(choices))
                if pending or children:
                    collect()
                    time.sleep(.2)
                    continue
            elif pending:
                order, label, operations, preserve = pending.pop(0)
                directory = prepare_directory(order, label, operations, preserve)
                objects_before = set(bpy.data.objects)
                meshes_before = set(bpy.data.meshes)
                state = {}
                error = trace = None
                try:
                    run_variant(directory, state, prepared)
                except Exception as failure:
                    error, trace = str(failure), traceback.format_exc()
                finally:
                    for obj in set(bpy.data.objects)-objects_before:bpy.data.objects.remove(obj, do_unlink=True)
                    for mesh in set(bpy.data.meshes)-meshes_before:
                        if mesh.users == 0:bpy.data.meshes.remove(mesh)
                finish(order, label, operations, preserve, directory, error, state.get('stage', 'startup'), trace)
                continue
            if fallback_checked or len(choices) >= 4:break
            fallback_checked = True
            fallback = fallback_variant(features, item['trials'])
            if fallback is None or any(c[1] == fallback[0] for c in choices):
                discard_speculative()
                break
            choice = (len(choices),)+fallback
            choices.append(choice)
            if speculative is not None:
                # Same order, label and options as the speculative run.
                children[choice[0]] = speculative
                speculative = None
                continue
            pending.append(choice)
    finally:
        stop_children()
    choose_winner()
    if item.get('omitted_variants') and not item.get('omission_reason'):
        item['reason'] += ' Fast search omitted ' + ', '.join(item['omitted_variants']) + '.'
    item['seconds'] = time.perf_counter()-started
    return item


def main(root):
    root = Path(root).resolve()
    profile = read(root/'profile.json')
    payload = (root/'source.json').read_bytes()
    digest = profile.get('snapshot_digest')
    if digest and hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError('Shared CAD snapshot changed')
    source = json.loads(payload)
    del payload
    if source.get('unit_scale') != profile.get('unit_scale'):
        raise ValueError('CAD snapshot and worker units differ')
    if profile['code_hash'] != code_hash():raise ValueError('Auto implementation changed since preparation')
    if (root/'auto_manifest.json').exists():raise FileExistsError('Auto run already started; use a new immutable directory')
    partitions = source.pop('auto_partitions', None)
    if not digest or partitions is None:
        partitions = solid_partitions(source['faces'], source['vertices'])
    partition_hash = hashlib.sha256(json.dumps(partitions, sort_keys=True).encode()).hexdigest()
    retry = profile.get('retry_component')
    if retry is not None and not 0 <= retry < len(partitions):raise ValueError('Source solid partition changed')
    batch = profile.get('component_batch')
    indices = batch or solid_order(partitions, retry)
    if batch:
        from cad_mesh_tool.solids import component_batches, component_index
        if batch[0] != retry or batch not in component_batches(partitions):
            raise ValueError('Unexpected solid batch')
        if len(batch) > 1:
            source['_component_index'] = component_index(source)
    report = dict(method='CAD_AUTO', complete=False, source_hash=profile['source_hash'],
                  code_hash=profile['code_hash'], partition_hash=partition_hash,
                  partitions=partitions, bodies=[],
                  selected_components=indices)
    publish(root, report)
    def checkpoint(item):
        report['active_body'] = item
        publish(root, report)

    for index in indices:
        partition = partitions[index]
        print('AUTO_SOLID', index+1, len(partitions), flush=True)
        try:item = process_body(root, source, profile, index, partition, checkpoint)
        except Exception as error:
            item = dict(component_index=index, status='FAIL', winner=None, reason=str(error),
                        traceback=traceback.format_exc(), trials=[])
        report['bodies'].append(item)
        report.pop('active_body', None)
        publish(root, report)
    report['complete'] = True
    publish(root, report)
    print('AUTO_COMPLETE', len(report['bodies']), flush=True)


if __name__ == '__main__':
    directory = Path(sys.argv[sys.argv.index('--')+1]).resolve()
    try:main(directory)
    except Exception as error:
        (directory/'failure.json').write_text(json.dumps(dict(error=str(error), traceback=traceback.format_exc())), encoding='utf8')
        raise
