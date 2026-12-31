"""Map stored worker diagnostics to polygons of the source mesh (no bpy).

The worker writes the triangle pairs that intersect into
``validation_source.json``. Their indices refer to ``triangles`` in the run's
``source.json``, which for Separate Solids is a sub-mesh of the source object.
This module turns them into polygon indices of the original Blender mesh.
"""
from __future__ import annotations

import json
from pathlib import Path

SOURCE = "source.json"
VALIDATION = "validation_source.json"
AUTO_MANIFEST = "auto_manifest.json"
INTERSECTION_STAGE = "source_geometry"
TOPOLOGY_STAGE = "preflight"


def triangle_polygons(source: dict) -> list[list[int]]:
    """Return the candidate source polygons (run-local indices) of every triangle.

    Uses the capture's explicit ``triangle_polygons`` when present. A
    Separate Solids sub-mesh drops that map, so the owner is the polygon that
    contains all three triangle vertices; an ambiguous triangle keeps every
    candidate rather than guessing.
    """
    explicit = source.get("triangle_polygons")
    if explicit is not None:
        return [[int(index)] for index in explicit]
    faces_of_vertex: dict[int, set[int]] = {}
    for face_index, face in enumerate(source["faces"]):
        for vertex in face:
            faces_of_vertex.setdefault(vertex, set()).add(face_index)
    owners = []
    for triangle in source["triangles"]:
        candidates = set.intersection(*(faces_of_vertex.get(vertex, set()) for vertex in triangle))
        if not candidates:
            raise ValueError("A stored triangle does not belong to any source polygon")
        owners.append(sorted(candidates))
    return owners


def intersection_polygons(source: dict, validation: dict, faces=None) -> tuple[list[int], int]:
    """Return (sorted source-object polygon indices, intersecting pair count).

    ``faces`` names the polygons of an Auto solid: its triangles are the source
    triangles of those polygons, in source order (``solids.extract_component``).
    """
    pairs = validation.get("intersections") or []
    owners = triangle_polygons(source)
    if faces is not None:
        selected = set(faces)
        owners = [kept for kept in ([p for p in candidates if p in selected] for candidates in owners) if kept]
    local = set()
    for pair in pairs:
        for key in ("a", "b"):
            index = int(pair[key])
            if not 0 <= index < len(owners):
                raise ValueError("Stored intersection refers to a missing triangle")
            local.update(owners[index])
    face_ids = source.get("source_face_ids") or list(range(len(source["faces"])))
    return sorted({int(face_ids[index]) for index in local}), len(pairs)


def load_intersections(run_dir: str | Path) -> tuple[str, list[int], int]:
    """Read a run folder; return (source_hash, polygon indices, pair count)."""
    run_dir = Path(run_dir)
    source_path, validation_path = run_dir / SOURCE, run_dir / VALIDATION
    if not source_path.is_file() or not validation_path.is_file():
        raise FileNotFoundError("This run has no stored intersection diagnostics")
    source = json.loads(source_path.read_text(encoding="utf-8"))
    validation = json.loads(validation_path.read_text(encoding="utf-8"))
    polygons, pairs = intersection_polygons(source, validation)
    return source.get("source_hash", ""), polygons, pairs


def auto_stage(body: dict) -> str | None:
    """Stage name for an Auto solid blocked by its source, as the manual workflow names it."""
    if body.get("winner") and body.get("surface_kind") != "OPEN" and not body.get("source_defects_kept"):
        return None
    if (body.get("source_intersections") or {}).get("intersections"):
        return INTERSECTION_STAGE
    if any((body.get("topology") or {}).get(key) for key in ("boundary", "winding", "duplicates")):
        return TOPOLOGY_STAGE
    return None


def can_retry_open_repair(item) -> bool:
    """Cheap check for panel drawing; check_open_repair() verifies the run on click."""
    # An open surface that was only thinned (REVIEW, with an output) can still be closed instead.
    return bool(item.open_repair_retry and item.execution_mode == "AUTO"
                and (item.status == "REVIEW" or item.status == "FAIL" and item.output is None)
                and item.source is not None and item.component_index >= 0
                and item.auto_run_dir and not item.files_deleted)


def check_open_repair(item, source_hash: str, code_hash: str, unit_scale: float) -> None:
    """Raise unless the stored dry run still describes this solid, tool version and scene."""
    if not can_retry_open_repair(item):
        raise ValueError("Open repair is not available for this result")
    run_dir = Path(item.auto_run_dir)
    profile = json.loads((run_dir / "profile.json").read_text(encoding="utf-8"))
    manifest = json.loads((run_dir / AUTO_MANIFEST).read_text(encoding="utf-8"))
    if (any(stored.get("source_hash") != source_hash or stored.get("code_hash") != code_hash
            for stored in (profile, manifest)) or profile.get("unit_scale") != unit_scale):
        raise ValueError("Source, scene units or tool version changed since this result; start a new reconstruction")
    body = next((b for b in manifest.get("bodies", []) if b.get("component_index") == item.component_index), None)
    if body is None or body.get("winner") and body.get("surface_kind") != "OPEN" or body.get("open_repair_retry") is not True:
        raise ValueError("This run has no intersection-free open repair for the solid")


def load_auto_intersections(run_dir: str | Path, component_index: int) -> tuple[str, list[int], int]:
    """Read an Auto run folder; return (source_hash, polygon indices, pair count) of one solid."""
    run_dir = Path(run_dir)
    manifest_path, source_path = run_dir / AUTO_MANIFEST, run_dir / SOURCE
    if not manifest_path.is_file() or not source_path.is_file():
        raise FileNotFoundError("This run has no stored intersection diagnostics")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    body = next((b for b in manifest.get("bodies", []) if b.get("component_index") == component_index), None)
    if body is None or auto_stage(body) != INTERSECTION_STAGE:
        raise FileNotFoundError("This Auto solid has no stored intersection diagnostics")
    if body.get("source_repair") and "refused" not in body["source_repair"]:
        # The pairs index the repaired solid, which has no polygon map back to the source.
        raise ValueError("Intersections were found after source repair and cannot be shown on the source")
    source = json.loads(source_path.read_text(encoding="utf-8"))
    faces = manifest["partitions"][component_index]["faces"]
    polygons, pairs = intersection_polygons(source, body["source_intersections"], faces)
    return manifest.get("source_hash", ""), polygons, pairs
