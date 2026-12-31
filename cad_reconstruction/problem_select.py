"""Select or mark the source geometry that blocked a CAD result, for manual repair.

Only selection or vertex groups change; the mesh geometry is never modified.
"""
from __future__ import annotations

import bmesh
import bpy
from bpy.props import IntProperty

from ..cad_mesh_tool.mesh_io import fingerprint, source_geometry
from ..cad_mesh_tool.seams import partial_seams, rejoined_edges
from . import problem_faces

# Result stages whose cause can be shown on the source mesh.
INTERSECTION_STAGE = problem_faces.INTERSECTION_STAGE
TOPOLOGY_STAGE = problem_faces.TOPOLOGY_STAGE
SELECTABLE_STAGES = {INTERSECTION_STAGE, TOPOLOGY_STAGE}
GROUPS = {INTERSECTION_STAGE: "CAD_Problem_Intersections", TOPOLOGY_STAGE: "CAD_Problem_OpenEdges"}


def can_select(item) -> bool:
    """Cheap check for panel drawing; files are verified by the operator."""
    # A REVIEW result keeps such a stage only when its surface stayed open.
    if item.status not in {"FAIL", "REVIEW"} or item.source is None or item.stage not in SELECTABLE_STAGES:
        return False
    return item.stage == TOPOLOGY_STAGE or not item.files_deleted


def _load_intersections(item):
    if item.execution_mode == "AUTO":
        return problem_faces.load_auto_intersections(item.auto_run_dir, item.component_index)
    return problem_faces.load_intersections(item.run_dir)


def _intersection_polygons(item, source) -> tuple[list[int], int]:
    """Stored polygon indices, checked against the current source (Object Mode data)."""
    source_hash, polygons, pairs = _load_intersections(item)
    if fingerprint(source) != source_hash:
        raise ValueError("Source changed since this run; reconstruct again to refresh the problem areas")
    if not polygons or polygons[-1] >= len(source.data.polygons):
        raise ValueError("Stored problem faces do not match the source mesh")
    return polygons, pairs


def _rejoined_edges(item, source) -> set[tuple[int, int]]:
    """Open source edges that Auto joined on its working copy; they did not block the result."""
    if item.execution_mode != "AUTO":
        return set()
    vertices, faces, seams = source_geometry(source)
    seams = seams or partial_seams(vertices, faces)
    return rejoined_edges(faces, seams) if seams else set()


def _blocking_edge(edge, item, rejoined) -> bool:
    """Same edges as Select Non-Manifold, without the seams Auto rejoined."""
    faces = len(edge.link_faces)
    if faces == 1 and tuple(sorted(vert.index for vert in edge.verts)) in rejoined:
        return False
    return (faces < 2 or (faces == 2 and not edge.is_contiguous)
            or (faces > 2 and not item.preserve_nonmanifold))


def problem_vertices(item, source) -> list[int]:
    """Vertex indices of the problem area; the source must be in Object Mode."""
    mesh = source.data
    if item.stage == INTERSECTION_STAGE:
        polygons, _pairs = _intersection_polygons(item, source)
        return sorted({index for polygon in polygons for index in mesh.polygons[polygon].vertices})
    # shortcut: loose and bow-tie vertices are not marked, add them if a source
    # ever fails on them alone.
    rejoined = _rejoined_edges(item, source)
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        return sorted({vert.index for edge in bm.edges if _blocking_edge(edge, item, rejoined)
                       for vert in edge.verts})
    finally:
        bm.free()


def _enter_edit_mode(context, obj) -> None:
    if context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    for other in context.selected_objects:
        other.select_set(False)
    obj.hide_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj
    bpy.ops.object.mode_set(mode="EDIT")


def _frame_selection(context) -> None:
    if context.area is not None and context.area.type == "VIEW_3D":
        try:
            bpy.ops.view3d.view_selected()
        except RuntimeError:
            pass


class LCW_OT_cad_select_problems(bpy.types.Operator):
    bl_idname = "lcw.cad_select_problems"
    bl_label = "Select Problem Areas"
    bl_description = (
        "Open the source in Edit Mode and select the geometry that blocked this result "
        "(intersecting faces or open/non-manifold edges) for manual repair"
    )
    bl_options = {"REGISTER", "UNDO"}

    result_index: IntProperty(default=0)

    def execute(self, context):
        rows = context.scene.lcw_cad_reconstruction.results
        if not 0 <= self.result_index < len(rows) or not can_select(rows[self.result_index]):
            self.report({"WARNING"}, "This result has no selectable problem areas")
            return {"CANCELLED"}
        item = rows[self.result_index]
        source = item.source
        if source.type != "MESH" or source.name not in context.view_layer.objects:
            self.report({"WARNING"}, "Source mesh is not in the active view layer")
            return {"CANCELLED"}
        if item.stage == INTERSECTION_STAGE:
            return self._select_intersections(context, item, source)
        return self._select_topology(context, item, source)

    def _select_intersections(self, context, item, source):
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        try:
            polygons, pairs = _intersection_polygons(item, source)
        except (OSError, ValueError, KeyError) as error:
            self.report({"WARNING"}, f"Cannot read problem areas: {error}")
            return {"CANCELLED"}
        _enter_edit_mode(context, source)
        context.tool_settings.mesh_select_mode = (False, False, True)
        bm = bmesh.from_edit_mesh(source.data)
        bm.faces.ensure_lookup_table()
        for face in bm.faces:
            face.select_set(False)
        for index in polygons:
            bm.faces[index].select_set(True)
        bm.select_flush_mode()
        bmesh.update_edit_mesh(source.data, loop_triangles=False, destructive=False)
        _frame_selection(context)
        self.report({"INFO"}, f"Selected {len(polygons)} face(s) from {pairs} intersecting triangle pair(s)")
        return {"FINISHED"}

    def _select_topology(self, context, item, source):
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        rejoined = _rejoined_edges(item, source)
        _enter_edit_mode(context, source)
        context.tool_settings.mesh_select_mode = (True, True, False)
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(source.data)
        if rejoined:
            for edge in bm.edges:
                if _blocking_edge(edge, item, rejoined):
                    edge.select_set(True)
            bmesh.update_edit_mesh(source.data, loop_triangles=False, destructive=False)
        else:
            bpy.ops.mesh.select_non_manifold(
                extend=False, use_wire=True, use_boundary=True,
                use_multi_face=not item.preserve_nonmanifold, use_non_contiguous=True, use_verts=True,
            )
            bm = bmesh.from_edit_mesh(source.data)
        edges = sum(edge.select for edge in bm.edges)
        verts = sum(vert.select for vert in bm.verts)
        _frame_selection(context)
        if not edges and not verts:
            self.report({"INFO"}, "No open or non-manifold edges selected; check duplicate faces (Merge by Distance)")
        else:
            self.report({"INFO"}, f"Selected {edges} edge(s) and {verts} vertex(es) with open or non-manifold topology")
        return {"FINISHED"}


class LCW_OT_cad_mark_problems(bpy.types.Operator):
    bl_idname = "lcw.cad_mark_problems"
    bl_label = "Mark Problem Areas"
    bl_description = (
        "Assign the geometry that blocked failed results to vertex groups on each source "
        "(CAD_Problem_Intersections, CAD_Problem_OpenEdges) for manual repair. The mesh itself is not changed"
    )
    bl_options = {"REGISTER", "UNDO"}

    result_index: IntProperty(default=-1, options={"HIDDEN"})
    first_row: IntProperty(default=0, options={"HIDDEN"})

    def _rows(self, context):
        rows = context.scene.lcw_cad_reconstruction.results
        indices = [self.result_index] if self.result_index >= 0 else range(self.first_row, len(rows))
        return [rows[i] for i in indices if 0 <= i < len(rows) and can_select(rows[i])]

    def invoke(self, context, event):
        if self.result_index >= 0:
            return self.execute(context)
        if not self._rows(context):
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(
            self, width=460, title="Failed CAD Sources", confirm_text="Assign Vertex Groups")

    def draw(self, context):
        rows = self._rows(context)
        col = self.layout.column()
        col.label(text=f"{len(rows)} solid(s) were blocked by their source geometry:", icon="ERROR")
        for item in rows[:6]:
            col.label(text=f"{item.source_label or item.source.name}: {item.reason}")
        if len(rows) > 6:
            col.label(text=f"... and {len(rows) - 6} more")
        col.separator()
        col.label(text="Assign the blocking geometry to vertex groups for manual repair?")
        col.label(text=", ".join(GROUPS.values()))

    def execute(self, context):
        rows = self._rows(context)
        if not rows:
            self.report({"WARNING"}, "No failed result has markable problem areas")
            return {"CANCELLED"}
        previous = context.object.mode if context.object and context.mode != "OBJECT" else None
        if previous:
            bpy.ops.object.mode_set(mode="OBJECT")
        marked, skipped = {}, []
        openings = {}  # Same for every open solid of one source; an exploded import has many.
        for item in rows:
            source = item.source
            label = item.source_label or source.name
            if source.type != "MESH" or not source.is_editable or not source.data.is_editable:
                skipped.append(label)
                continue
            try:
                key = (source, item.execution_mode, item.preserve_nonmanifold)
                if item.stage == TOPOLOGY_STAGE and key in openings:
                    vertices = openings[key]
                else:
                    vertices = problem_vertices(item, source)
                    if item.stage == TOPOLOGY_STAGE:
                        openings[key] = vertices
            except (OSError, ValueError, KeyError) as error:
                skipped.append(f"{label} ({error})")
                continue
            if not vertices:
                # Preflight also fails for modifiers or transforms; never clear marks for those.
                skipped.append(f"{label} (no problem geometry found)")
                continue
            marked.setdefault((source, GROUPS[item.stage]), set()).update(vertices)
        for (source, name), vertices in marked.items():
            group = source.vertex_groups.get(name) or source.vertex_groups.new(name=name)
            if self.result_index < 0:
                # A finished batch replaces older marks; the per-result button adds to them.
                group.remove(list(range(len(source.data.vertices))))
            group.add(sorted(vertices), 1.0, "REPLACE")
        if previous and context.object:
            bpy.ops.object.mode_set(mode=previous)
        sources = {source for source, _name in marked}
        if skipped:
            self.report({"WARNING"}, f"Marked {len(sources)} source(s); skipped: {'; '.join(skipped)[:300]}")
        else:
            self.report({"INFO"}, f"Marked problem areas on {len(sources)} source(s): {', '.join(sorted(s.name for s in sources))}")
        return {"FINISHED"} if marked else {"CANCELLED"}


def offer_marks(first_row: int) -> None:
    """Ask once after a batch whether to mark the sources that blocked their results."""
    rows = bpy.context.scene.lcw_cad_reconstruction.results
    if bpy.app.background or not any(can_select(rows[i]) for i in range(first_row, len(rows))):
        return
    try:
        bpy.ops.lcw.cad_mark_problems("INVOKE_DEFAULT", first_row=first_row)
    except RuntimeError:
        pass  # No window to show the dialog in; the per-result button remains.


CLASSES = (LCW_OT_cad_select_problems, LCW_OT_cad_mark_problems)
