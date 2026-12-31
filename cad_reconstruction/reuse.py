"""Reuse one finished Auto result for identical, only translated parts (no bpy).

A part is identical when everything the reconstruction reads is bit-for-bit
equal: local vertices and polygons, corner normals, material indices, sharp
edges, roles, protected faces, STEP data and the rotation/scale of the object.
Only the location may differ. Settings and units are fixed for one batch, and
only results finished in the same batch are offered here.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

RESULT_FILES = ("result.blend", "perimeters_final.json", "quality.json")


def identity(data: dict) -> str:
    """Key of ``mesh_io.fingerprint_data`` without the object location."""
    data = dict(data, matrix=[row[:3] for row in data["matrix"][:3]])
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, allow_nan=False), encoding="utf-8")


def verified_winner(run_dir: Path, source_hash: str, code_hash: str) -> tuple[dict, dict, Path]:
    """Return (report, body, winner folder) of a completed run, or raise ValueError."""
    report = _read(run_dir / "auto_manifest.json")
    if not report.get("complete") or len(report["partitions"]) != 1 or len(report["bodies"]) != 1:
        raise ValueError("Only a completed run of one solid can be reused")
    if report["source_hash"] != source_hash or report["code_hash"] != code_hash:
        raise ValueError("The finished run belongs to another source or tool version")
    body = report["bodies"][0]
    if body["status"] not in {"PASS", "REVIEW"} or not body.get("winner"):
        raise ValueError("The finished run has no validated result")
    winner = (run_dir / body["winner"]).resolve()
    if not winner.is_relative_to(run_dir.resolve()):
        raise ValueError("Result escaped its run directory")
    manifest = _read(winner / "manifest.json")
    if manifest["geometry_status"] != "PASS" or manifest["source_hash"] != source_hash:
        raise ValueError("The finished result is not validated for its source")
    digest = hashlib.sha256((winner / "result.blend").read_bytes()).hexdigest()
    if not digest == manifest["result_sha256"] == body["result_sha256"]:
        raise ValueError("The finished result file changed")
    return report, body, winner


def publish(leader: dict, directory: Path, source_name: str, source_hash: str, code_hash: str,
            location, unit_scale: float) -> None:
    """Write a complete, independent run for a translated copy of ``leader``.

    ``directory`` already holds the copy's own source.json and profile.json.
    The report is written last, so an interrupted copy never looks finished.
    """
    report, body, winner = verified_winner(leader["run_dir"], leader["source_hash"], code_hash)
    offset = [float(b) - float(a) for a, b in zip(leader["location"], location)]
    origin = dict(source_name=leader["source_name"], source_hash=leader["source_hash"],
                  run_dir=str(leader["run_dir"]), component_index=body["component_index"])
    target = directory / body["winner"]
    target.mkdir(parents=True)
    for name in RESULT_FILES:
        shutil.copyfile(winner / name, target / name)
    if hashlib.sha256((target / "result.blend").read_bytes()).hexdigest() != body["result_sha256"]:
        raise ValueError("The copied result file is damaged")
    manifest = _read(winner / "manifest.json")
    matrix = [list(row) for row in manifest["result_matrix_world"]]
    for axis in range(3):
        matrix[axis][3] += offset[axis]
    manifest.update(source_hash=source_hash, result_matrix_world=matrix, reused_from=origin)
    validation = _read(winner / "validation_final.json")
    validation["distance_reference_center_m"] = [
        c + d * unit_scale for c, d in zip(validation["distance_reference_center_m"], offset)]
    validation["reused_from"] = origin
    note = f"Result of the identical part {leader['source_name']} reused at this location."
    _write(target / "manifest.json", manifest)
    _write(target / "validation_final.json", validation)
    _write(target / "profile.json", dict(_read(winner / "profile.json"), source_name=source_name,
                                         source_hash=source_hash))
    (target / "REPORT.md").write_text(
        f"# CAD mesh reconstruction\n\n{note}\nFull evidence: {winner}\n", encoding="utf-8")
    _write(directory / "auto_manifest.json", dict(
        report, source_hash=source_hash,
        bodies=[dict(body, reason=f"{note} {body['reason']}", seconds=0., reused_from=origin)]))
