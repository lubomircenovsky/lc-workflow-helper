"""Run with Blender --background --factory-startup --python-exit-code 1 --python worker.py -- RUN_DIR."""

import sys, json, time, hashlib, traceback, copy
from collections import Counter
from pathlib import Path

root_package = Path(__file__).resolve().parent
sys.path.insert(0, str(root_package.parent))
import bpy, numpy as np
from mathutils import Matrix, Vector
from cad_mesh_tool.api import code_hash
from cad_mesh_tool.detect import discover
from cad_mesh_tool.rebuild import reconstruct
from cad_mesh_tool.mesh_io import make_mesh, cleanup
from cad_mesh_tool.validate import validate
from cad_mesh_tool.dimensions import keep_wall_thickness, verify_mesh
from cad_mesh_tool.straight_walls import cleanup_straight_walls
from cad_mesh_tool.diagnostics import add_review_groups, vertex_maps
from cad_mesh_tool.errors import GeometricConflict, StageRejected
from cad_mesh_tool.operations import normalize
from cad_mesh_tool.recovery import decisions, is_geometric_conflict, recover
from cad_mesh_tool.reporting import explain, skipped_summary
from cad_mesh_tool.nonmanifold import protection as nonmanifold_protection


def write(root, name, data):
    (root / name).write_text(json.dumps(data, indent=2, allow_nan=False), encoding='utf-8')


def changed_from_source(source, mesh, origin):
    if len(source['vertices']) != len(mesh.vertices) or len(source['faces']) != len(mesh.polygons):
        return True
    if any(list(poly.vertices) != source['faces'][poly.index] for poly in mesh.polygons):
        return True
    return any(
        np.linalg.norm(np.array(vertex.co) + origin - source['vertices'][vertex.index]) > 1e-6
        for vertex in mesh.vertices
    )


def map_perimeters(perimeters, remap):
    mapped = []
    for perimeter in perimeters:
        item = dict(perimeter)
        for name in ('ids', 'hole'):
            item[name] = [remap[i] for i in perimeter[name]]
            if any(i < 0 for i in item[name]):
                raise StageRejected('Straight wall cleanup removed perimeter vertex')
        item['strips'] = [[remap[i] for i in face] for face in perimeter.get('strips', [])]
        if any(i < 0 for face in item['strips'] for i in face):
            raise StageRejected('Straight wall cleanup removed perimeter strip vertex')
        mapped.append(item)
    return mapped


def validated_candidate(
    source,
    features,
    operations,
    profile,
    protection=None,
    timings=None,
    validation_source=None,
    locked_faces=(),
    locked_cycles=(),
    cache=None,
):
    if timings is None:
        timings = {}
    from cad_mesh_tool.segment_backoff import relax_near_distance_failure

    if (profile.get('revolved_profiles') and not features and protection is None and not locked_faces
            and not profile.get('preserve_curve_segmentation')):
        from cad_mesh_tool.revolved import simplify

        proposal = simplify(source, profile['epsilon_m'], profile.get('auto_reduction'),
                            protect_bores=profile.get('protect_bores', True),
                            protect_walls=profile.get('protect_walls', True))
        if proposal:
            try:
                return _validated_candidate_once(
                    source, features, operations, profile, protection, timings,
                    validation_source=validation_source, cache=cache, proposal=proposal)
            except GeometricConflict as error:
                timings['revolved_rejected'] = str(error)

    features = [dict(feature) for feature in features]
    backoffs = []
    passes = []
    timings['segment_attempts'] = passes
    for retry in range(4):
        detail = {}
        try:
            result = _validated_candidate_once(
                source,
                features,
                operations,
                profile,
                protection,
                detail,
                validation_source=validation_source,
                locked_faces=locked_faces,
                locked_cycles=locked_cycles,
                cache=cache,
            )
        except ValueError as error:
            validation = getattr(error, 'candidate_validation', None)
            changes = []
            if validation is not None and retry < 3 and not profile.get('preserve_curve_segmentation'):
                changes = relax_near_distance_failure(source, features, validation)
            detail['error'] = str(error)
            detail['segment_backoff'] = changes
            if validation is not None:
                detail['failed_checks'] = [key for key, value in validation['checks'].items() if not value]
                detail['distance'] = validation['distance']
            backoffs.extend(changes)
            if not changes:
                raise
        else:
            candidate = result[0]
            candidate['segment_backoffs'] = backoffs
            candidate['actual_feature_segments'] = [
                dict(id=f['id'], before=f['segments_before'], actual=f['segments'])
                for f in features
                if f.get('decision') == 'REBUILD'
            ]
            return result
        finally:
            passes.append(detail)
            for key, value in detail.items():
                if key.endswith('_seconds'):
                    timings[key] = timings.get(key, 0) + value


def _validated_candidate_once(
    source,
    features,
    operations,
    profile,
    protection,
    timings,
    validation_source=None,
    locked_faces=(),
    locked_cycles=(),
    cache=None,
    proposal=None,
):
    phase = time.perf_counter()
    candidate = proposal or reconstruct(
        source,
        features,
        operations,
        protection=protection,
        preserve_curve_segmentation=profile.get('preserve_curve_segmentation', False),
        preferred_clearance_m=profile.get('perimeter_clearance_mm', 0.0) / 1000,
        locked_faces=locked_faces,
        clearance_policy=profile.get('perimeter_clearance_policy', 'fixed'),
    )
    timings['reconstruct_seconds'] = time.perf_counter() - phase
    phase = time.perf_counter()
    mesh, origin = make_mesh(candidate, 'CAD_CheckpointMesh')
    timings['make_mesh_seconds'] = time.perf_counter() - phase
    try:
        validation = validate(
            validation_source if validation_source is not None else source,
            mesh,
            origin,
            candidate['roles'],
            candidate['perimeters'],
            profile['epsilon_m'],
            profile['sample_count'],
            require_reduction=proposal is not None,
            protection=protection,
            source_to_output=candidate['source_to_candidate'],
            timings=timings,
            hole_deviation_regions=candidate.get('hole_deviation_regions', ()),
            locked_cycles=locked_cycles,
            cache=cache,
            screening=profile.get('screening', False),
        )
        if not all(validation['checks'].values()):
            error = GeometricConflict('Checkpoint validation failed: ' + str(validation['checks']))
            error.candidate_validation = validation
            raise error
        validation['dimension_checks'] = verify_mesh(candidate, mesh, origin, source, features)
        return candidate, mesh, origin, validation
    except Exception:
        bpy.data.meshes.remove(mesh)
        raise


def save_failed_review(root, error, state):
    """Preserve a failed candidate for inspection without certifying it as PASS."""
    from cad_mesh_tool import __version__

    profile_path = root / 'profile.json'
    if not profile_path.is_file():
        return False
    profile = json.loads(profile_path.read_text(encoding='utf-8'))
    if profile.get('code_hash') != code_hash():
        return False
    me = getattr(error, 'review_mesh', None) or state.get('mesh')
    origin = state.get('origin')
    if me is None or origin is None:
        return False
    stage = getattr(error, 'review_stage', None) or state.get('stage', 'unknown')
    obj = bpy.data.objects.new('CAD_NEEDS_REVIEW', me)
    scale = profile['unit_scale']
    obj.matrix_world = Matrix.Translation(Vector(origin) / scale) @ Matrix.Scale(1 / scale, 4)
    result_matrix_world = [list(row) for row in obj.matrix_world]
    obj['cad_checkpoint'] = False
    obj['cad_geometry_status'] = 'FAIL'
    obj['cad_review_stage'] = stage
    obj['cad_review_error'] = str(error)
    candidate = (
        state.get('candidate')
        if me is state.get('checkpoint_mesh') or state.get('candidate_to_final') is not None
        else None
    )
    review_groups = add_review_groups(obj, candidate, state.get('candidate_to_final'))
    blend = root / 'review_failed.blend'
    bpy.data.libraries.write(str(blend), {obj}, fake_user=True)
    manifest = dict(
        geometry_status='FAIL',
        coverage_status='REQUIRES_REVIEW',
        review_available=True,
        review_reason=str(error),
        review_stage=stage,
        objects=[obj.name],
        result_sha256=hashlib.sha256(blend.read_bytes()).hexdigest(),
        result_matrix_world=result_matrix_world,
        result_file=blend.name,
        tool_version=profile['tool_version'],
        review_groups=review_groups,
        source_hash=profile['source_hash'],
        code_hash=profile['code_hash'],
    )
    write(root, 'manifest.json', manifest)
    print('WORKER_FAILED_REVIEW_AVAILABLE', profile['source_name'], str(error), flush=True)
    return True


def source_intersections_report(source):
    from cad_mesh_tool.intersections import intersections

    source_vertices = np.asarray(source['vertices'])
    source_vertices -= source_vertices.mean(0)
    print('CHECK_SOURCE intersections', flush=True)
    return intersections(source_vertices, np.asarray(source['triangles']))


def discover_features(source, profile):
    print('DISCOVER', flush=True)
    from cad_mesh_tool.detect import discover_relative, mark_dense_rims

    detector = discover_relative if ('auto_reduction' in profile and profile.get('adaptive_detection', True)) else discover
    plan = detector(
        source['vertices'],
        source['faces'],
        profile['epsilon_m'],
        profile.get('hole_detail_factor', 1.0),
        (profile.get('hole_epsilon_mm', 0.0) / 1000) or None,
    )
    if 'auto_reduction' in profile:
        from cad_mesh_tool.auto_policy import apply_curve_reduction

        from cad_mesh_tool.dimensions import plan_dimensions

        if source.get('step_faces'):
            from cad_mesh_tool.step_profiles import use_cylinders

            use_cylinders(source, plan)
        diagonal = float(np.linalg.norm(np.ptp(source['vertices'], axis=0)))
        mark_dense_rims(source['vertices'], source['faces'], plan['features'])
        plan['auto_envelope_m'] = apply_curve_reduction(plan['features'], profile['auto_reduction'], diagonal)
        plan_dimensions(plan['features'], profile.get('protect_bores', True),
                        profile.get('protect_walls', True))
    return plan


def prepare_source(source, profile):
    """Source checks and feature discovery shared by every variant of one input.

    Returns the intersection report and, for an intersection-free source, the
    repaired source, its repair report and the discovery plan. The result
    depends only on the immutable source and the profile's detection values.
    """
    from cad_mesh_tool.source_repair import repair_collinear_faces

    prepared = dict(source_intersections=source_intersections_report(source))
    if prepared['source_intersections']['intersections']:
        return prepared
    repaired, source_repair = repair_collinear_faces(source)
    prepared.update(
        source=repaired, source_repair=source_repair, discovery=discover_features(repaired, profile)
    )
    return prepared


def source_digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def main(root, state=None, prepared=None):
    """Run one immutable reconstruction.

    ``prepared`` may carry prepare_source() output computed by a caller for
    the byte-identical source.json (verified by digest); it is copied, never
    mutated, so several variants can share one detection pass.
    """
    root = Path(root)
    start = time.time()
    if state is None:
        state = {}
    source_text = (root / 'source.json').read_text(encoding='utf-8')
    source = json.loads(source_text)
    profile = json.loads((root / 'profile.json').read_text(encoding='utf-8'))
    if source.get('unit_scale') != profile.get('unit_scale'):
        raise ValueError('CAD snapshot and worker units differ')
    if profile['code_hash'] != code_hash():
        raise ValueError('Implementation changed since prepare_selected')
    if (root / 'manifest.json').exists():
        raise FileExistsError('Completed run already exists')
    state['stage'] = 'discover'
    if prepared is None and profile.get('prepared_path'):
        # A parallel Auto variant receives its solid's detection pass as a
        # pickle written by the parent Auto worker; it is verified below.
        import pickle

        with open(profile['prepared_path'], 'rb') as stream:
            prepared = pickle.load(stream)
    if prepared is not None:
        detection_keys = ('epsilon_m', 'hole_detail_factor', 'hole_epsilon_mm', 'auto_reduction',
                          'adaptive_detection', 'protect_bores', 'protect_walls')
        if prepared.get('source_sha256') != source_digest(source_text) or any(
            prepared.get('profile', {}).get(k) != profile.get(k) for k in detection_keys
        ):
            raise ValueError('Prepared detection does not match this immutable input')
        # Variants mutate their plan (forced skips); sources and reports are read-only.
        prepared = (
            dict(prepared, discovery=copy.deepcopy(prepared['discovery']))
            if 'discovery' in prepared
            else dict(prepared)
        )
    source_intersections = (
        prepared['source_intersections'] if prepared is not None else source_intersections_report(source)
    )
    write(root, 'validation_source.json', source_intersections)
    if source_intersections['intersections']:
        state['stage'] = 'source_geometry'
        raise ValueError(
            f"Source geometry has {len(source_intersections['intersections'])} intersecting triangle pairs; inspect separate solids or repair the source before reconstruction"
        )
    original_source = source
    state['stage'] = 'source_repair'
    if prepared is not None:
        source, source_repair = prepared['source'], prepared['source_repair']
    else:
        from cad_mesh_tool.source_repair import repair_collinear_faces

        source, source_repair = repair_collinear_faces(source)
    write(root, 'source_repair.json', source_repair)
    state['stage'] = 'discover'
    discovery = prepared['discovery'] if prepared is not None else discover_features(source, profile)
    if 'auto_envelope_m' in discovery:
        profile['epsilon_m'] = discovery['auto_envelope_m']
    discover_seconds = time.time() - start
    protection = (
        nonmanifold_protection(source, discovery['features']) if profile.get('preserve_nonmanifold') else None
    )
    if protection is not None:
        for feature in discovery['features']:
            if feature['id'] in protection['features']:
                feature['forced_skip_reason'] = 'Touches an unchanged source non-manifold junction'
    from cad_mesh_tool.protected import (
        mark_features,
        locked_faces as protected_faces,
        face_cycles,
        SKIP_REASON,
    )

    locked = protected_faces(source)
    locked_cycles = face_cycles(source)
    user_protected_features = mark_features(source, discovery['features'])
    write(root, 'plan.json', discovery)
    operations = normalize(profile.get('operations'))
    preserve_curve_segmentation = bool(profile.get('preserve_curve_segmentation', False))
    state['stage'] = 'reconstruct'
    print('RECONSTRUCT', len(discovery['features']), operations, flush=True)
    attempts = 0
    attempt_timings = []
    validation_cache = {}

    def attempt(features):
        nonlocal attempts
        attempts += 1
        print('RECONSTRUCTION_ATTEMPT', attempts, flush=True)
        timing = dict(attempt=attempts, kind='full')
        timing['selected_features'] = [
            f['id'] for f in features if f.get('decision') in {'REBUILD', 'PERIMETER_ONLY'}
        ]
        started = time.perf_counter()
        try:
            return validated_candidate(
                source,
                features,
                operations,
                profile,
                protection,
                timing,
                validation_source=original_source,
                locked_faces=locked,
                locked_cycles=locked_cycles,
                cache=validation_cache,
            )
        except Exception as error:
            timing['error'] = str(error)
            raise
        finally:
            timing['total_seconds'] = time.perf_counter() - started
            attempt_timings.append(timing)
            write(root, 'recovery_trace.json', attempt_timings)

    def dispose(result):
        bpy.data.meshes.remove(result[1])

    screening_profile = dict(profile, sample_count=min(profile['sample_count'], 750), screening=True)

    def screen_attempt(features):
        nonlocal attempts
        attempts += 1
        print('RECOVERY_SCREEN', attempts, flush=True)
        timing = dict(attempt=attempts, kind='screen')
        timing['selected_features'] = [
            f['id'] for f in features if f.get('decision') in {'REBUILD', 'PERIMETER_ONLY'}
        ]
        started = time.perf_counter()
        try:
            return validated_candidate(
                source,
                features,
                operations,
                screening_profile,
                protection,
                timing,
                validation_source=original_source,
                locked_faces=locked,
                locked_cycles=locked_cycles,
                cache=validation_cache,
            )
        except Exception as error:
            timing['error'] = str(error)
            raise
        finally:
            timing['total_seconds'] = time.perf_counter() - started
            attempt_timings.append(timing)
            write(root, 'recovery_trace.json', attempt_timings)

    from cad_mesh_tool.shared_profiles import shared_plans

    (candidate, mesh, origin, validation), skipped, recovery_attempts = recover(
        discovery['features'],
        operations,
        attempt,
        dispose,
        screen_attempt=screen_attempt,
        plan_profiles=lambda fs: shared_plans(
            source, [f for f in fs if 'wall_partner' not in f and not f.get('protect_bore')],
            profile['epsilon_m']),
        preserve_curve_segmentation=preserve_curve_segmentation,
        vertices=source['vertices'],
    )
    for item in skipped:
        if item.get('detected_not_reconstructed'):
            feature = next(f for f in discovery['features'] if f['id'] == item['feature'])
            # Replace the provisional entry of a bend deferred during recovery.
            candidate['review_features'] = [
                row for row in candidate.get('review_features', [])
                if not (row.get('group') == 'CAD_Skipped' and row.get('id') == feature['id'])
            ]
            candidate['review_features'].append(
                dict(
                    id=feature['id'],
                    category=feature['category'],
                    group='CAD_Skipped',
                    reason=item['reason'],
                    source_faces=feature['faces'],
                    source_vertices=feature['vertices'],
                    detected_not_reconstructed=True,
                )
            )
    review_by_id = {
        item['id']: item
        for item in candidate.get('review_features', [])
        if item.get('group') == 'CAD_Skipped' and item.get('id') is not None
    }
    for item in skipped:
        region = review_by_id.get(item['feature'], {})
        item['preserved_faces'] = len(region.get('source_faces', []))
        item['preserved_vertices'] = len(region.get('source_vertices', []))
    write(root, 'candidate.json', candidate)
    write(root, 'validation_checkpoint.json', validation)
    state.update(
        candidate=candidate, mesh=mesh, checkpoint_mesh=mesh, origin=origin, stage='checkpoint_validated'
    )
    from cad_mesh_tool.mesh_io import ROLES

    final = mesh.copy()
    remap = list(range(len(mesh.vertices)))
    final_perimeters = map_perimeters(candidate['perimeters'], remap)
    validation_final = validation
    cleanup_report = dict(
        dissolved_edges=0, protected_faces=0, protected_faces_lost=0, locally_triangulated_ngons=0
    )
    wall_report = dict(merged_patches=[], removed_faces=0, vertex_map=remap)
    stage_fallbacks = []
    if operations['perimeter_loops']:
        for perimeter in candidate['perimeters']:
            if perimeter.get('layout') == 'direct_join':
                stage_fallbacks.append(
                    dict(
                        stage='Perimeter Loops',
                        reason='A support perimeter would not fit; the hole was joined directly',
                        message='This opening was connected safely without the requested support loop.',
                    )
                )

    def validate_stage(proposed, proposed_remap, name):
        from cad_mesh_tool.mesh_io import ROLES

        proposed_roles = [ROLES[x.value] for x in proposed.attributes['cad_role'].data]
        proposed_perimeters = map_perimeters(candidate['perimeters'], proposed_remap)
        checked = validate(
            original_source,
            proposed,
            origin,
            proposed_roles,
            proposed_perimeters,
            profile['epsilon_m'],
            profile['sample_count'],
            require_reduction=False,
            protection=protection,
            source_to_output=[proposed_remap[i] if i >= 0 else -1 for i in candidate['source_to_candidate']],
            hole_deviation_regions=candidate.get('hole_deviation_regions', ()),
            locked_cycles=locked_cycles,
            cache=validation_cache,
        )
        if not all(checked['checks'].values()):
            raise StageRejected(f'{name} validation failed: {checked["checks"]}')
        if checked['sliver_count'] > validation_final['sliver_count']:
            raise StageRejected(f'{name} introduced extremely thin triangles')
        checked['dimension_checks'] = verify_mesh(
            candidate, proposed, origin, source, discovery['features'], proposed_remap)
        return checked, proposed_perimeters

    if operations['background_cleanup']:
        state['stage'] = 'background_cleanup_unvalidated'
        proposed = None
        cleanup_started = time.perf_counter()
        try:
            proposed, _, report = cleanup(final)
            next_remap = [report['vertex_map'][i] if i >= 0 else -1 for i in remap]
            checked, perimeters = validate_stage(proposed, next_remap, 'Background cleanup')
        except ValueError as error:
            if not (is_geometric_conflict(error) or isinstance(error, StageRejected)):
                raise
            if proposed is not None:
                bpy.data.meshes.remove(proposed)
            stage_fallbacks.append(
                dict(stage='Background Cleanup', reason=str(error), message=explain(str(error)))
            )
        else:
            bpy.data.meshes.remove(final)
            final = proposed
            remap = next_remap
            validation_final = checked
            final_perimeters = perimeters
            cleanup_report = {key: value for key, value in report.items() if key != 'vertex_map'}
            write(root, 'validation_background.json', checked)
        cleanup_report['elapsed_seconds'] = time.perf_counter() - cleanup_started
    if operations['straight_walls']:
        state['stage'] = 'straight_walls_unvalidated'
        proposed = None
        walls_started = time.perf_counter()
        try:
            proposed, report = cleanup_straight_walls(final, profile['straight_walls'])
            next_remap = [report['vertex_map'][i] if i >= 0 else -1 for i in remap]
            checked, perimeters = validate_stage(proposed, next_remap, 'Straight wall cleanup')
        except ValueError as error:
            if not (is_geometric_conflict(error) or isinstance(error, StageRejected)):
                raise
            if proposed is not None:
                bpy.data.meshes.remove(proposed)
            stage_fallbacks.append(
                dict(stage='Merge Straight Walls', reason=str(error), message=explain(str(error)))
            )
        else:
            bpy.data.meshes.remove(final)
            final = proposed
            remap = next_remap
            validation_final = checked
            final_perimeters = perimeters
            wall_report = report
            write(root, 'validation_straight_walls.json', checked)
        wall_report['elapsed_seconds'] = time.perf_counter() - walls_started

    def stage_locks():
        """(perimeter vertices, protected vertices) of the current final mesh."""
        to_final = [remap[i] if i >= 0 else -1 for i in candidate['source_to_candidate']]
        blocked = {i for p in final_perimeters for name in ('ids', 'hole') for i in p[name]}
        blocked |= {i for p in final_perimeters for face in p.get('strips', []) for i in face}
        frozen = {to_final[v] for cycle in locked_cycles for v in cycle if 0 <= v < len(to_final)}
        if protection is not None:
            frozen |= {to_final[v] for v in protection['vertices'] if 0 <= v < len(to_final)}
        frozen.discard(-1)
        places = {}
        for vertex in final.vertices:
            places.setdefault(tuple(vertex.co), []).append(vertex.index)
        # Without one of its copies a point contact becomes a crossing.
        blocked.update(i for ids in places.values() if len(ids) > 1 for i in ids)
        return blocked, frozen, to_final

    collinear_report = dict(removed_vertices=0)
    if operations['background_cleanup']:
        # Collinear vertices on straight creases (typically plane vertices
        # pinned onto a bend rim) are removed where nothing depends on them.
        # Optional refinement: a rejection keeps the previous validated
        # result and is reported, but does not make the result REVIEW.
        from cad_mesh_tool.collinear import remove_collinear_vertices

        state['stage'] = 'collinear_cleanup_unvalidated'
        proposed = None
        collinear_started = time.perf_counter()
        blocked, frozen, _ = stage_locks()
        try:
            proposed, report = remove_collinear_vertices(final, blocked, frozen)
            if report['removed_vertices']:
                next_remap = [report['vertex_map'][i] if i >= 0 else -1 for i in remap]
                checked, perimeters = validate_stage(proposed, next_remap, 'Collinear cleanup')
        except ValueError as error:
            if not (is_geometric_conflict(error) or isinstance(error, StageRejected)):
                raise
            if proposed is not None:
                bpy.data.meshes.remove(proposed)
            collinear_report = dict(removed_vertices=0, rejected_stage=str(error))
        else:
            if report['removed_vertices']:
                bpy.data.meshes.remove(final)
                final = proposed
                remap = next_remap
                validation_final = checked
                final_perimeters = perimeters
                write(root, 'validation_collinear.json', checked)
            else:
                bpy.data.meshes.remove(proposed)
            collinear_report = {key: value for key, value in report.items() if key != 'vertex_map'}
        collinear_report['elapsed_seconds'] = time.perf_counter() - collinear_started
    from cad_mesh_tool.collapse import MAX_DEVIATION_RATIO, collapse_mesh, thin_mesh_rows, wanted

    def optional_reduction(name, key, shares, reduce, accept=None):
        """Try ``reduce(share, locked, to_final)`` until one outcome passes the complete validation.

        Optional like the collinear cleanup: a rejection keeps the previous
        validated result and does not make the result REVIEW.
        """
        nonlocal final, remap, validation_final, final_perimeters
        outcome, rejections = dict(removed_vertices=0), []
        if protection is not None or not wanted(profile, validation['before']['t'], validation_final['after']['t']):
            return outcome
        state['stage'] = key + '_unvalidated'
        started = time.perf_counter()
        blocked, frozen, to_final = stage_locks()
        locked_vertices = blocked | frozen | {
            to_final[v] for f in discovery['features'] for v in f['vertices'] if 0 <= v < len(to_final)}
        # The reconstruction may already have used part of the tolerance, so
        # validation can still refuse; then one much smaller step is tried.
        for share in shares:
            proposed = None
            try:
                proposed, report = reduce(share, locked_vertices, to_final)
                if proposed is not None:
                    next_remap = [report['vertex_map'][i] if i >= 0 else -1 for i in remap]
                    checked, perimeters = validate_stage(proposed, next_remap, name)
                    if checked['after']['t'] >= validation_final['after']['t']:
                        raise StageRejected(f'{name} did not reduce triangles')
                    if len(checked['sharp_edge_errors']) > len(validation_final['sharp_edge_errors']):
                        raise StageRejected(f'{name} changed authored sharp edges')
                    if accept is not None:
                        accept(name, proposed, checked)
            except ValueError as error:
                if not (is_geometric_conflict(error) or isinstance(error, StageRejected)):
                    raise
                if proposed is not None:
                    bpy.data.meshes.remove(proposed)
                rejections.append(str(error))
                continue
            outcome = {field: value for field, value in report.items() if field != 'vertex_map'}
            if proposed is not None:
                outcome['triangles_removed'] = validation_final['after']['t'] - checked['after']['t']
                bpy.data.meshes.remove(final)
                final = proposed
                remap = next_remap
                validation_final = checked
                final_perimeters = perimeters
                write(root, f'validation_{key}.json', checked)
            break
        return dict(outcome, rejected_stages=rejections, elapsed_seconds=time.perf_counter() - started)

    def thin_rows(share, locked_vertices, to_final):
        from cad_mesh_tool.auto_policy import angular_step
        from cad_mesh_tool.rings import feature_axes

        authored = [(to_final[a], to_final[b]) for a, b in original_source.get('sharp_edges') or ()]
        return thin_mesh_rows(final, locked_vertices, feature_axes(discovery['features'], origin),
                              angular_step(profile['auto_reduction']), share * profile['epsilon_m'], authored)

    def surface(mesh):
        mesh.calc_loop_triangles()
        return np.array([v.co[:] for v in mesh.vertices]) + origin, [list(t.vertices) for t in mesh.loop_triangles]

    def keep_walls(name, proposed, checked):
        # One reach for both meshes, so the same rays are compared.
        reach = 1.1 * max(d['max_mm'] for c in (validation_final, checked) for d in c['distance'].values()) / 1000
        keep_wall_thickness(name, profile, original_source, surface(final), surface(proposed), origin, reach)

    rows_report = optional_reduction('Ring thinning', 'rows', (.8, .4), thin_rows, keep_walls)
    diagonal = float(np.linalg.norm(np.ptp(np.asarray(original_source['vertices']), axis=0)))
    budget = min(profile['epsilon_m'], MAX_DEVIATION_RATIO * diagonal)
    collapse_report = optional_reduction(
        'Vertex collapse', 'collapse', (.5, .125),
        lambda share, locked_vertices, _: collapse_mesh(final, locked_vertices, share * budget))
    # An independent subset is already a new result relative to its parent.
    # Keep clean partitioned solids even when no contour needed reconstruction.
    separated_solid = profile.get('component_index') is not None and bool(source.get('source_face_ids'))
    if (not separated_solid and not original_source.get('exact_seams')
            and not profile.get('source_repair_report') and not changed_from_source(original_source, final, origin)):
        raise ValueError('No selected operation produced a validated geometry change')
    state.update(mesh=final, candidate_to_final=remap, stage='final_validated')
    protected_marked = {}
    if locked_cycles:
        # Carry the user's protection onto both validated results, so a
        # result used as the next input stays protected.
        from cad_mesh_tool.protected import mark_output

        to_candidate = candidate['source_to_candidate']
        protected_marked = dict(
            checkpoint=mark_output(mesh, locked_cycles, to_candidate),
            final=mark_output(final, locked_cycles, [remap[i] if i >= 0 else -1 for i in to_candidate]),
        )
        if protected_marked['final'] != len(locked_cycles):
            raise ValueError('Validated protected faces could not be marked on the result')
    write(root, 'straight_walls.json', wall_report)
    write(root, 'perimeters_final.json', final_perimeters)
    write(root, 'validation_final.json', validation_final)
    write(root, 'cleanup.json', cleanup_report)
    write(root, 'collinear.json', collinear_report)
    write(root, 'rows.json', rows_report)
    write(root, 'collapse.json', collapse_report)
    maps = vertex_maps(candidate, remap)
    if 'source_vertex_groups' in source:
        maps['source_vertex_groups'] = source['source_vertex_groups']
    write(root, 'vertex_map.json', maps)
    from cad_mesh_tool.quality import describe as describe_quality, safe_measure

    final.calc_loop_triangles()
    quality = safe_measure(
        original_source,
        np.array([v.co[:] for v in final.vertices]) + origin,
        [list(p.vertices) for p in final.polygons],
        [list(t.vertices) for t in final.loop_triangles],
        origin,
        discovery['features'],
        [remap[i] if i >= 0 else -1 for i in candidate['source_to_candidate']],
        final_perimeters,
        validation_final,
    )
    write(root, 'quality.json', quality)
    scale = profile['unit_scale']
    objects = []
    result_matrix_world = Matrix.Translation(origin / scale) @ Matrix.Scale(1 / scale, 4)
    review_groups = []
    for me, name, checkpoint in [(mesh, 'CAD_Checkpoint', True), (final, 'CAD_Optimized', False)]:
        obj = bpy.data.objects.new(name, me)
        obj.matrix_world = result_matrix_world
        if not checkpoint:
            review_groups = add_review_groups(obj, candidate, remap)
        obj['cad_checkpoint'] = checkpoint
        objects.append(obj)
    bpy.data.libraries.write(str(root / 'result.blend'), set(objects), fake_user=True)
    lost_sharp_edges = validation_final['sharp_edge_errors']
    # Features left as authored inside a user-protected region are intended,
    # not a review finding; every other skip still makes the result partial.
    review_skips = [item for item in skipped if item['reason'] != SKIP_REASON]
    # Authored sharp edges are informational: shading is usually re-authored
    # (e.g. Set Sharp by Angle). A changed sharp edge alone is not REVIEW.
    if validation_final['sliver_count']:
        stage_fallbacks.append(
            dict(
                stage='Final triangulation',
                reason='Extremely thin triangles in the final mesh',
                message=f"{validation_final['sliver_count']} thin triangle(s). See validation_final.json.",
            )
        )
    for item in candidate.get('review_features', []):
        if item.get('requires_review'):
            stage_fallbacks.append(
                dict(
                    stage='Shared rim vertices',
                    reason=item['reason'],
                    message=f"Feature {item['id']}: {item['avoided_displacement_m'] * 1000:.2f} mm "
                    'from its analytic position.',
                    notice=True,
                )
            )
    if profile.get('source_repair_report'):
        from cad_mesh_tool.open_repair import describe

        stage_fallbacks.append(
            dict(stage='Source repair', reason='Source was repaired before reconstruction',
                 message=describe(profile['source_repair_report']), notice=True)
        )
    original_distance = None
    if profile.get('original_path'):
        from cad_mesh_tool.self_union import compare_final, describe_final

        # validation_final compares with the repaired copy; this is the user's own solid.
        limit = profile['source_repair_report']['deviation_limit_m'] + max(
            [profile['epsilon_m']] + [r['hole_deviation_m'] for r in candidate.get('hole_deviation_regions', ())])
        final.calc_loop_triangles()
        original_distance = compare_final(
            json.loads(Path(profile['original_path']).read_text(encoding='utf-8')),
            np.array([v.co[:] for v in final.vertices]) + origin,
            [list(t.vertices) for t in final.loop_triangles], limit)
        stage_fallbacks.append(
            dict(stage='Source repair', reason='Distance to the unrepaired source',
                 message=describe_final(original_distance), notice=True)
        )
    partial = bool(protection or review_skips or stage_fallbacks)
    skipped_ids = {item['feature'] for item in skipped}
    actual_segments = {item['id']: item['actual'] for item in candidate.get('actual_feature_segments', [])}
    rebuilt_count = sum(
        decisions([feature], operations, preserve_curve_segmentation=preserve_curve_segmentation)[0][
            'decision'
        ]
        == 'REBUILD'
        and feature['id'] not in skipped_ids
        for feature in discovery['features']
    )
    accepted_reductions = [
        feature
        for feature in discovery['features']
        if feature['id'] not in skipped_ids
        and decisions([feature], operations, preserve_curve_segmentation=preserve_curve_segmentation)[0][
            'decision'
        ]
        == 'REBUILD'
        and actual_segments.get(feature['id'], feature['segments']) < feature['segments_before']
    ]
    circular_skips = [
        item
        for item in skipped
        if next(
            (feature['category'] for feature in discovery['features'] if feature['id'] == item['feature']),
            None,
        )
        == 'circular_hole'
    ]
    created_loops = sum(
        p.get('layout') != 'direct_join' for p in candidate['perimeters']
    )
    direct_joins = sum(
        p.get('layout') == 'direct_join' for p in candidate['perimeters']
    )
    operation_results = dict(
        circular_holes_detected=sum(
            feature['category'] == 'circular_hole' for feature in discovery['features']
        ),
        perimeter_loops_created=created_loops,
        perimeter_clearances_mm=[p['clearance_m'] * 1000 for p in final_perimeters
                                 if p.get('clearance_m') is not None],
        perimeter_clearances_reduced=sum('requested_clearance_m' in p for p in final_perimeters),
        perimeter_clearances_local=sum('requested_clearance_m' in p and bool(p.get('local'))
                                       for p in final_perimeters),
        perimeter_direct_joins=direct_joins,
        perimeter_skipped=len(circular_skips) if operations['perimeter_loops'] else 0,
        perimeter_not_attempted=(
            sum('Recovery attempt limit' in item['reason'] for item in circular_skips)
            if operations['perimeter_loops']
            else 0
        ),
        segments_reduced=sum(
            feature['segments_before'] - actual_segments.get(feature['id'], feature['segments'])
            for feature in accepted_reductions
        ),
        curves_reduced=len(accepted_reductions),
        planar_edges_removed=cleanup_report['dissolved_edges'],
        ngons_before=sum(len(face) > 4 for face in source['faces']),
        ngons_after=sum(len(face.vertices) > 4 for face in final.polygons),
        locally_triangulated_ngons=cleanup_report.get('locally_triangulated_ngons', 0),
        collinear_vertices_removed=collinear_report.get('removed_vertices', 0),
        ring_triangles_removed=rows_report.get('triangles_removed', 0),
        collapse_triangles_removed=collapse_report.get('triangles_removed', 0),
    )
    manifest = dict(
        geometry_status='PASS',
        coverage_status='REQUIRES_REVIEW',
        partial=partial,
        source_repair=source_repair,
        original_distance=original_distance,
        exact_seams=source.get('exact_seams'),
        actual_feature_segments=candidate.get('actual_feature_segments', []),
        shared_profiles=candidate.get('shared_profiles', []),
        dimension_checks=validation_final.get('dimension_checks', []),
        sampled_max_mm=max(v['max_mm'] for v in validation_final['distance'].values()),
        quality=quality['metrics'],
        quality_issue_count=quality['issue_count'],
        clearance_shortfalls=quality['clearance_shortfalls'],
        contour_kinds=dict(Counter(p['contour']['kind'] for p in final_perimeters if p.get('contour'))),
        supported_features=sorted({p['feature_id'] for p in final_perimeters
                                   if p.get('ids') and p.get('feature_id') is not None}),
        revolved=candidate.get('revolved'),
        segment_backoffs=candidate.get('segment_backoffs', []),
        reversed_source_interface_faces=source.get('reversed_source_faces', []),
        preserved_source_nonmanifold=protection,
        operations=operations,
        skipped_features=skipped,
        stage_fallbacks=stage_fallbacks,
        preserve_curve_segmentation=preserve_curve_segmentation,
        perimeter_clearance_mm=profile.get('perimeter_clearance_mm', 0.0),
        auto_reduction=profile.get('auto_reduction'),
        hole_detail_factor=profile.get('hole_detail_factor', 1.0),
        hole_epsilon_mm=profile.get('hole_epsilon_mm', 0.0),
        hole_segment_targets=[
            dict(id=f['id'], before=f['segments_before'], target=f['segments'])
            for f in discovery['features']
            if f['category'] == 'circular_hole'
        ],
        circular_perimeter_clearances_mm=[
            p['clearance_m'] * 1000
            for p in final_perimeters
            if p.get('kind') == 'circular' and p.get('clearance_m') is not None
        ],
        lost_sharp_edges=lost_sharp_edges,
        **(
            dict(user_protected_faces=len(locked), user_protected_features=user_protected_features,
                 user_protected_faces_marked=protected_marked)
            if locked
            else {}
        ),
        operation_results=operation_results,
        recovery_attempts=recovery_attempts,
        objects=[o.name for o in objects],
        result_sha256=hashlib.sha256((root / 'result.blend').read_bytes()).hexdigest(),
        before=validation['before'],
        checkpoint=validation['after'],
        final=validation_final['after'],
        tool_version=profile['tool_version'],
        cylinders_rebuilt=rebuilt_count,
        perimeters=len(candidate['perimeters']),
        feature_categories=dict(Counter(c['category'] for c in discovery['features'])),
        source_faces_not_claimed_by_cylinders=len(discovery['unclaimed_faces']),
        transition_patches=len(candidate.get('transitions', [])),
        locally_triangulated_ngons=cleanup_report.get('locally_triangulated_ngons', 0),
        protected_faces_lost=cleanup_report['protected_faces_lost'],
        elapsed_seconds=time.time() - start,
        straight_wall_patches=len(wall_report['merged_patches']),
        straight_wall_faces_removed=wall_report['removed_faces'],
        sparse_perimeters=sum(p.get('layout') in {'straight_strips', 'parallel_strips'} for p in candidate['perimeters']),
        direct_join_perimeters=sum(p.get('layout') == 'direct_join' for p in candidate['perimeters']),
        compound_perimeters_dense=[
            i
            for i, p in enumerate(candidate['perimeters'])
            if p.get('kind') == 'compound' and p.get('layout') == 'triangulated'
        ],
        review_groups=review_groups,
        timings=dict(
            discover_seconds=discover_seconds,
            attempts=attempt_timings,
            background_cleanup_seconds=cleanup_report.get('elapsed_seconds', 0),
            straight_walls_seconds=wall_report.get('elapsed_seconds', 0),
            rows_seconds=rows_report.get('elapsed_seconds', 0),
            collapse_seconds=collapse_report.get('elapsed_seconds', 0),
        ),
        source_hash=profile['source_hash'],
        code_hash=profile['code_hash'],
    )
    manifest['result_matrix_world'] = [list(row) for row in result_matrix_world]
    manifest['normal_limit_override_deg'] = profile['straight_walls'].get('normal_limit_deg')
    manifest['summary'] = (
        f"Original non-manifold junction preserved across "
        f"{len(protection['faces'])} source faces; {len(skipped)} feature(s) skipped. "
        'Inspect CAD_Skipped and REPORT.md.'
        if protection is not None
        else (
            f"Validated partial result: {len(review_skips)} feature(s) preserved, "
            f"{len(stage_fallbacks)} step warning(s). "
            + ('Inspect CAD_Skipped and REPORT.md.' if skipped else 'Inspect REPORT.md.')
            if review_skips or stage_fallbacks
            else 'Selected CAD operations completed; inspect the output visually.'
        )
    )
    manifest['skip_summary'] = skipped_summary(skipped)
    if manifest['skip_summary']:
        manifest['summary'] += ' ' + manifest['skip_summary']
    if lost_sharp_edges:
        manifest['summary'] += f' {len(lost_sharp_edges)} authored sharp edge(s) changed (informational).'
    if manifest['normal_limit_override_deg'] is not None:
        manifest['normal_limit_warning'] = (
            'Manual normal limit may accept visible shading changes'
            if manifest['normal_limit_override_deg'] > 0.05
            else ''
        )
    write(root, 'manifest.json', manifest)
    lines = [
        '# CAD mesh reconstruction',
        '',
        'Result: PARTIAL / REVIEW.' if partial else 'Result: PASS.',
        'The output passed geometry validation. Visual review is still required.',
        '',
        f"Selected operations: {', '.join(name for name,enabled in operations.items() if enabled)}.",
        f"Preserve curve segmentation: {preserve_curve_segmentation}.",
        f"Perimeter clearance: {profile.get('perimeter_clearance_mm',0.0):.2f} mm "
        + ("(0 = automatic; Auto may reduce a positive value when a support loop does not fit)."
           if profile.get('perimeter_clearance_policy', 'fixed') == 'shrink'
           else "(0 = automatic; a positive value is kept fixed)."),
        f"Hole detail factor: {profile.get('hole_detail_factor',1.0):.2f}; hole deviation: {profile.get('hole_epsilon_mm',0.0):.3f} mm (0 = general limit).",
        f"Circular holes detected: {operation_results['circular_holes_detected']}.",
        f"Perimeter loops: {created_loops} created, {direct_joins} direct joins without a loop, "
        f"{operation_results['perimeter_skipped']} skipped ({operation_results['perimeter_not_attempted']} not attempted).",
        f"Curve reduction: {operation_results['curves_reduced']} features, "
        f"{operation_results['segments_reduced']} segments removed.",
        f"Planar cleanup: {operation_results['planar_edges_removed']} internal edges removed; "
        f"ngons {operation_results['ngons_before']} -> {operation_results['ngons_after']}; "
        f"{operation_results['collinear_vertices_removed']} collinear crease vertices removed.",
        *([f"Round fillets: {rows_report['removed_rings']} vertex rings, "
           f"{operation_results['ring_triangles_removed']} triangles removed."]
          if operation_results['ring_triangles_removed'] else []),
        *(f'Round fillets, refused attempt: {reason}.' for reason in rows_report.get('rejected_stages', ())),
        *([f"Unrecognised curved surface: {operation_results['collapse_triangles_removed']} triangles removed."]
          if operation_results['collapse_triangles_removed'] else []),
        f"Triangles: {manifest['before']['t']} -> {manifest['final']['t']}.",
        f"Validated reconstruction attempts: {recovery_attempts}.",
        '',
    ]
    if 'auto_reduction' in profile:
        lines = [line for line in lines if not line.startswith('Hole detail factor:')]
        lines.append(f"Curve reduction: {profile['auto_reduction']:g}/100. "
                     f"Body deviation limit {profile['epsilon_m'] * 1000:.4f} mm. "
                     "Per-hole limits and segment targets are in plan.json.")
    if source.get('exact_seams'):
        lines.append(f"Rejoined {source['exact_seams']['merged_vertices']} split vertices "
                     "on exactly matching boundary edges of the working copy.")
    for check in manifest['dimension_checks']:
        if 'bore_before_mm' in check:
            lines.append(f"Bore {check['feature']} clear diameter "
                         f"{check['bore_before_mm']:.5f} -> {check['bore_after_mm']:.5f} mm.")
        else:
            lines.append(f"Wall {check['feature']}/{check['partner']} nominal {check['thickness_mm']:.5f} mm, "
                         f"maximum chord thickness error {check['error_mm']:.5f} mm.")
    if validation_final.get('inherited_sliver_count'):
        lines.append(f"{validation_final['inherited_sliver_count']} extremely thin source triangle(s) "
                     "kept unchanged; not counted as a reconstruction finding.")
    shared = manifest['shared_profiles']
    if manifest['revolved']:
        rev = manifest['revolved']
        lines.append(f"Revolved solid ({rev['kind']}), {rev['rings']} rings, "
                     f"{rev['before']} to {rev['actual']} angular samples per ring.")
    if shared:
        groups = {item['group'] for item in shared}
        toroidal = sum(item['surface']['kind'] == 'toroidal' for item in shared)
        removed = {v for item in shared for v in item['drop']}
        lines.append(f"Shared profiles across {len(groups)} groups, {len(shared)} strips "
                     f"({toroidal} toroidal), {len(removed)} distinct interior vertices removed.")
    reduced = [p for p in final_perimeters if p.get('requested_clearance_m') is not None]
    if reduced:
        lines.append(
            f"Auto reduced the support clearance for {len(reduced)} hole(s) where the requested "
            f"{reduced[0]['requested_clearance_m']*1000:.2f} mm did not fit; all placement and quality checks applied."
        )
        for row in quality['clearance_shortfalls']:
            if row['local']:
                lines.append(f"- Loop at feature {row['feature']}: minimum {row['minimum_mm']:.2f} mm; sides "
                             + ' / '.join(f'{x:.2f}' for x in row['sides_mm'])
                             + ' mm (only the obstructed sides are shortened).')
    compound = [p['clearance_m'] * 1000 for p in final_perimeters
                if p['kind'] == 'compound' and p.get('clearance_m') is not None]
    if compound:
        lines.append(f"Non-circular support clearance: {min(compound):.2f}-{max(compound):.2f} mm "
                     f"({len(compound)} loops).")
    if manifest['circular_perimeter_clearances_mm']:
        used = manifest['circular_perimeter_clearances_mm']
        lines.append(f"Selected circular perimeter clearance (nominal): {min(used):.2f}-{max(used):.2f} mm.")
    lines.append('Diagnostics (information only, ~ = approximation): ' + describe_quality(quality['metrics']) + '.')
    if lost_sharp_edges:
        lines.append(
            f"Shading note: {len(lost_sharp_edges)} authored sharp edge(s) were removed; "
            "geometry validation passed. This does not require review; re-apply Set Sharp by Angle "
            "if needed (CAD_Review_SharpEdges marks them)."
        )
        lines.append(f"Source vertex pairs (first 20): {lost_sharp_edges[:20]}.")
        if len(lost_sharp_edges) > 20:
            lines.append(f"The remaining {len(lost_sharp_edges)-20} pairs are in validation_final.json.")
    if source.get('reversed_source_faces'):
        lines.append(
            f"Separate Solids: {len(source['reversed_source_faces'])} measured shared interface face(s) "
            'were oriented outward for this independent solid; the original object is unchanged.'
        )
    if source_repair['removed_zero_area_faces']:
        lines.append(
            f"Source cleanup: {len(source_repair['removed_zero_area_faces'])} exact zero-area face(s) "
            'were removed by sewing existing collinear edge intervals, with no vertex movement. '
            'Validation compares against the original immutable input.'
        )
    if locked:
        lines.append(
            f"User-protected faces kept unchanged: {len(locked)}; "
            f"{len(user_protected_features)} touching feature(s) left as authored."
        )
    if manifest['skip_summary']:
        lines.append(f"Skipped cause: {manifest['skip_summary']}")
    if protection is not None:
        lines.append(
            f"- The original {len(protection['edges'])} non-manifold edge(s) "
            f"and their {len(protection['faces'])}-face dependent patch were preserved "
            'exactly. This is not a repaired manifold mesh. Review CAD_Skipped.'
        )
    for item in skipped:
        lines.append(
            f"- Feature {item['feature']} was preserved ({item['preserved_faces']} source faces, "
            f"{item['preserved_vertices']} vertices): {explain(item['reason'])} "
            'Review its CAD_Skipped vertex group.'
        )
    for item in stage_fallbacks:
        if item.get('notice'):
            # Applied, but needs a visual check; not a skipped step.
            lines.append(f"- {item['stage']}: {item['message']} Review this before use.")
            continue
        lines.append(
            f"- {item['stage']} was not applied: {item['message']} The last validated mesh was kept."
        )
    if not partial:
        lines.append('All selected operations completed without a local recovery fallback.')
    lines.extend(
        [
            '',
            'Details: candidate.json, validation_checkpoint.json, validation_final.json, '
            'vertex_map.json and worker.log contain exact technical evidence.',
        ]
    )
    (root / 'REPORT.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(
        'WORKER_COMPLETE',
        manifest['summary'],
        f"triangles={manifest['before']['t']}->{manifest['final']['t']}",
        flush=True,
    )


if __name__ == '__main__':
    run = Path(sys.argv[sys.argv.index('--') + 1])
    review_state = {}
    try:
        main(run, review_state)
    except Exception as error:
        detail = dict(
            status='FAIL',
            error=str(error),
            stage=review_state.get('stage', 'startup'),
            message=explain(str(error)),
            traceback=traceback.format_exc(),
            review_available=False,
            diagnostic_output_created=False,
        )
        write(run, 'failure.json', detail)
        (run / 'REPORT.md').write_text(
            '# CAD mesh reconstruction\n\nResult: FAIL. No validated output was created.\n\n'
            + detail['message']
            + '\n\nTechnical details are in failure.json and worker.log.\n',
            encoding='utf-8',
        )
        raise
