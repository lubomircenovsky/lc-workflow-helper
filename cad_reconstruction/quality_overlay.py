"""Optional viewport markers for the localized quality issues of one CAD result.

Everything is drawn on top of the viewport. No material, object color, mesh or
shading setting changes, so hiding the markers leaves nothing to restore.
"""
from __future__ import annotations

import hashlib
from array import array
import json
from pathlib import Path

import bpy
from bpy.props import IntProperty

COLORS = {
    "clearance": (1.0, 0.72, 0.08, 1.0),
    "silhouette": (0.20, 0.65, 1.0, 1.0),
    "hole_displacement": (0.80, 0.35, 1.0, 1.0),
    "wall_thinning": (1.0, 0.45, 0.10, 1.0),
    "missing_hole": (1.0, 0.10, 0.10, 1.0),
    "intersection": (1.0, 0.10, 0.10, 1.0),
}
LINE_WIDTH = 3.0
MARKER_SIZE = 0.015  # Half length of a cross, relative to the object diagonal.

_handle = None
_shown = None


def shown_run() -> str:
    return _shown["run_dir"] if _shown else ""


def can_show(item) -> bool:
    """Cheap check for panel drawing; the operator verifies the files."""
    return bool(item.output and item.quality_issue_count and not item.files_deleted)


def mesh_signature(mesh):
    """Match marker positions to local geometry, independent of object transforms."""
    digest = hashlib.sha256()
    for elements, field, kind, width in (
        (mesh.vertices, 'co', 'f', 3),
        (mesh.loops, 'vertex_index', 'i', 1),
        (mesh.polygons, 'loop_start', 'i', 1),
    ):
        buffer = array(kind, [0]) * (len(elements) * width)
        elements.foreach_get(field, buffer)
        digest.update(buffer)
    return digest.hexdigest()


def load_issues(run_dir, output) -> list[dict]:
    """Stored issues of a run, only when they still describe this output mesh."""
    root = Path(run_dir)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    report = json.loads((root / "quality.json").read_text(encoding="utf-8"))
    if output.get("cad_source_hash") != manifest["source_hash"]:
        raise ValueError("The output belongs to a different run")
    if output.get("cad_run_dir") != str(root.resolve()):
        raise ValueError("The output belongs to a different run")
    if (output.data.is_editmode or len(output.data.vertices) != manifest["final"]["v"]
            or len(output.data.polygons) != manifest["final"]["f"]
            or mesh_signature(output.data) != output.get("lcw_quality_geometry")):
        raise ValueError("The output mesh was edited after reconstruction")
    return report["issues"]


def segments(issues, size) -> dict[str, list]:
    """Line end points per issue kind, in the output's local space."""
    lines: dict[str, list] = {}
    for issue in issues:
        points = lines.setdefault(issue["kind"], [])
        loop = issue.get("loop") or []
        for a, b in zip(loop, loop[1:] + loop[:1]):
            points += [a, b]
        x, y, z = issue["position"]
        points += [(x - size, y, z), (x + size, y, z), (x, y - size, z), (x, y + size, z),
                   (x, y, z - size), (x, y, z + size)]
    return lines


def _output():
    """Resolve through the scene row, so undo and deletion cannot leave a dead pointer."""
    state = getattr(bpy.context.scene, "lcw_cad_reconstruction", None)
    if state is None or _shown is None:
        return None
    for row in state.results:
        if row.run_dir == _shown["run_dir"]:
            return row.output
    return None


def _draw():
    output = _output()
    if output is None or not output.visible_get():
        return
    import gpu
    from gpu_extras.batch import batch_for_shader

    shader = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
    if _shown["batches"] is None:
        _shown["batches"] = [(COLORS.get(kind, COLORS["missing_hole"]),
                              batch_for_shader(shader, "LINES", {"pos": points}))
                             for kind, points in _shown["lines"].items()]
    gpu.state.blend_set("ALPHA")
    try:
        with gpu.matrix.push_pop():
            gpu.matrix.multiply_matrix(output.matrix_world)
            shader.bind()
            shader.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
            shader.uniform_float("lineWidth", LINE_WIDTH)
            for color, batch in _shown["batches"]:
                shader.uniform_float("color", color)
                batch.draw(shader)
    finally:
        gpu.state.blend_set("NONE")


def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


@bpy.app.handlers.persistent
def _before_load(_dummy):
    clear()


def _on_update(scene, depsgraph):
    output = _output()
    if output is None:
        clear()
        return
    if any(u.is_updated_geometry and u.id.original in (output, output.data) for u in depsgraph.updates):
        if output.data.is_editmode or mesh_signature(output.data) != output.get("lcw_quality_geometry"):
            clear()


def show(run_dir, output):
    global _handle, _shown
    issues = load_issues(run_dir, output)
    if not issues:
        raise ValueError("This result has no localized issues")
    size = MARKER_SIZE * (sum((max(c[k] for c in output.bound_box) - min(c[k] for c in output.bound_box)) ** 2
                              for k in range(3)) ** .5)
    clear()
    _shown = dict(run_dir=run_dir, lines=segments(issues, size), batches=None)
    _handle = bpy.types.SpaceView3D.draw_handler_add(_draw, (), "WINDOW", "POST_VIEW")
    bpy.app.handlers.load_pre.append(_before_load)
    bpy.app.handlers.depsgraph_update_post.append(_on_update)
    _redraw()


def clear():
    global _handle, _shown
    if _handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_handle, "WINDOW")
        _redraw()
    _handle = _shown = None
    if _on_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_update)
    if _before_load in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_before_load)


class LCW_OT_cad_show_quality(bpy.types.Operator):
    bl_idname = "lcw.cad_show_quality"
    bl_label = "Highlight Issues"
    bl_description = (
        "Show or hide viewport markers at the places the quality check found: short support loops, moved holes, "
        "outline changes and thinner walls. Materials and meshes are not changed"
    )
    bl_options = {"INTERNAL"}

    result_index: IntProperty(default=0)

    def execute(self, context):
        rows = context.scene.lcw_cad_reconstruction.results
        if not 0 <= self.result_index < len(rows) or not can_show(rows[self.result_index]):
            self.report({"WARNING"}, "This result has no localized issues to show")
            return {"CANCELLED"}
        item = rows[self.result_index]
        if shown_run() == item.run_dir:
            clear()
            return {"FINISHED"}
        try:
            show(item.run_dir, item.output)
        except (OSError, ValueError, KeyError) as error:
            self.report({"WARNING"}, f"Cannot show quality issues: {error}")
            return {"CANCELLED"}
        return {"FINISHED"}


CLASSES = (LCW_OT_cad_show_quality,)
