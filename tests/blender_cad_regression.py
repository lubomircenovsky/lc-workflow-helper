"""Headless Auto CAD regression benchmark for selected meshes of a supplied .blend.

blender --background --factory-startup FILE.blend --python-exit-code 1 \
    --python tests/blender_cad_regression.py -- --out NEW_DIR --names A B C \
    [--preset auto] [--source-repair] [--baseline OLD.json] [--expect-loops NAME=COUNT@MM ...]

The input is never saved. --out must not exist and must lie outside this addon.
Exit code: 0 clean, 1 regression, failed expectation or broken invariant.
"""
import argparse
import json
import sys
import time
from pathlib import Path

import bpy

ADDON = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ADDON.parent), str(ADDON/'tests')]
import cad_regression as core  # noqa: E402
import LC_workflow_addon as addon  # noqa: E402
from LC_workflow_addon.cad_mesh_tool.api import code_hash  # noqa: E402
from LC_workflow_addon.cad_mesh_tool.mesh_io import fingerprint  # noqa: E402
from LC_workflow_addon.cad_reconstruction.auto_jobs import AutoBatch  # noqa: E402


def arguments(values):
    parser = argparse.ArgumentParser(prog='blender_cad_regression')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--names', nargs='+', required=True)
    parser.add_argument('--reduction', type=float, default=80.)
    core.add_preset_options(parser)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--expect-loops', nargs='*', default=[], type=core.parse_expectation)
    options = core.apply_preset(parser.parse_args(values))
    options.out = options.out.resolve()
    if options.out.is_relative_to(ADDON):
        parser.error('--out must be outside the addon: results contain source geometry')
    if len(set(options.names)) != len(options.names):
        parser.error('--names contains duplicates')
    return options


def read(path):
    return json.loads(path.read_text(encoding='utf8'))


def body_metrics(row, requested):
    run = Path(row.auto_run_dir)
    path = run/'auto_manifest.json'
    report = read(path) if row.auto_run_dir and path.exists() else dict(bodies=[])
    found = core.imported_body(report, row.component_index, run, None if row.output is None else row.run_dir)
    # The row is authoritative: an import failure must not read as a pass.
    body = dict(found, component_index=row.component_index, status=row.status, reason=row.reason)
    if not body.get('winner'):
        return core.summarize_body(body)
    winner = run/body['winner']
    return core.summarize_body(body, read(winner/'manifest.json'), read(winner/'validation_final.json'),
                               read(winner/'perimeters_final.json'), requested)


def main():
    options = arguments(sys.argv[sys.argv.index('--') + 1:])
    objects = [bpy.context.scene.objects.get(name) for name in options.names]
    missing = [n for n, o in zip(options.names, objects) if o is None or o.type != 'MESH']
    if missing:
        raise SystemExit(f'Mesh objects not found in the active scene: {missing}')
    baseline = read(options.baseline) if options.baseline else None
    options.out.mkdir(parents=True)
    before = {o.name: fingerprint(o) for o in objects}
    addon.register()
    try:
        state = bpy.context.scene.lcw_cad_reconstruction
        state.mode = 'SELECTED'
        state.concurrent_workers = options.workers
        state.auto_reduction = options.reduction
        state.auto_perimeter_clearance_mm = options.clearance
        state.auto_objective, state.auto_search = options.objective, options.search
        state.auto_revolved_profiles = options.revolved
        state.auto_source_repair = options.source_repair
        state.auto_intersection_repair = options.intersection_repair
        state.auto_intersection_fused = options.intersection_fused
        # Rows saved in the file belong to older runs.
        state.results.clear()
        started = time.perf_counter()
        batch = AutoBatch(bpy.context, objects, options.out)
        settings = dict(batch.controls, unit_scale=batch.unit_scale)
        while batch.step():
            time.sleep(.05)
        elapsed = time.perf_counter() - started
        result, unaccounted = {}, []
        for obj in objects:
            bodies = []
            for row in [r for r in state.results if r.source == obj]:
                try:
                    bodies.append(body_metrics(row, options.clearance))
                except ValueError as error:
                    # Fails the run below, but keeps the other measurements.
                    bodies.append(core.summarize_body(dict(component_index=row.component_index, status='FAIL',
                                                           reason=str(error))))
                    unaccounted.append(dict(object=obj.name, metric='unaccounted output', before=0, after=1,
                                            reason=str(error)))
            result[obj.name] = dict(core.summarize_object(bodies), source_hash=before[obj.name])
        unchanged = {o.name: fingerprint(o) == before[o.name] for o in objects}
    finally:
        addon.unregister()
    report = dict(schema=core.SCHEMA, settings=settings, code_hash=code_hash(),
                  blender=bpy.app.version_string, total_seconds=elapsed, workers=options.workers, objects=result)
    regressions = unaccounted + core.invariants(result) + core.check_expectations(result, options.expect_loops)
    regressions += [dict(object=n, metric='source unchanged', before=True, after=False)
                    for n, same in unchanged.items() if not same]
    notices = []
    if baseline is not None:
        worse, notices = core.compare(baseline, report)
        regressions += worse
    report.update(regressions=regressions, notices=notices)
    # The report itself is the baseline of a later run.
    (options.out/'benchmark.json').write_text(json.dumps(report, indent=2, allow_nan=False), encoding='utf8')
    for name, item in result.items():
        print(f"CAD_REGRESSION {name}: {item['status']} [{item['category']}{', unchanged' * item['unchanged']}] "
              f"triangles={item.get('source_triangles')}->{item.get('triangles')} "
              f"deviation_mm={item.get('deviation_mm')} "
              f"loops={item.get('loops')} at_request={item.get('loops_at_request')} "
              f"short={item.get('clearance_short')} missing_loops={item.get('missing_loops')} "
              f"blocked={item['blocked']} seconds={item.get('seconds', 0):.1f}", flush=True)
    for kind, rows in (('NOTICE', notices), ('REGRESSION', regressions)):
        for row in rows:
            print(f"{kind} {row['object']}: {row['metric']} {row['before']} -> {row['after']} "
                  f"{row.get('reason', '')}", flush=True)
    print('CAD_REGRESSION_RESULT', 'FAIL' if regressions else 'OK', options.out/'benchmark.json', flush=True)
    return bool(regressions)


if __name__ == '__main__':
    failed = main()
    sys.stdout.flush()
    sys.exit(int(failed))
