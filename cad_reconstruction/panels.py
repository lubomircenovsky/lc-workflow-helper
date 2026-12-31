from __future__ import annotations

import math

import bpy

from ..cad_mesh_tool.auto_policy import angular_step

from . import jobs, problem_faces, problem_select, protection, quality_overlay, status_overlay, ui_status, ui_text
from ..icons import draw_header_icon, status_icon


def draw_uv_preparation(layout, context):
    """CAD UV Preparation controls, drawn inside the UV panel (no CAD run needed)."""
    state = context.scene.lcw_cad_reconstruction
    busy = jobs.ACTIVE_JOB is not None or state.analysis_running or state.cleanup_running
    box = _section(layout, state, "uv_prep_section_open", "CAD UV Preparation", "GROUP_UVS")
    if box is None:
        return
    settings = box.column(align=True)
    settings.enabled = not busy
    settings.prop(state, "uv_prep_map_name")
    settings.prop(state, "uv_prep_margin")
    settings.prop(state, "uv_prep_angle_degrees")
    actions = settings.row(align=True)
    actions.scale_y = 1.15
    actions.operator("lcw.cad_analyze_uv", text="Analyze", icon="VIEWZOOM")
    actions.operator("lcw.cad_prepare_uv", text="Generate UV", icon="GROUP_UVS")
    for line in ui_text.lines(state.uv_prep_summary):
        box.label(text=line)


def _section(layout, state, property_name, label, icon):
    box = layout.box()
    row = box.row(align=True)
    opened = getattr(state, property_name)
    row.prop(
        state, property_name, text="", emboss=False,
        icon="TRIA_DOWN" if opened else "TRIA_RIGHT",
    )
    row.label(text=label, icon=icon)
    return box if opened else None


class LCW_PT_cad_reconstruction(bpy.types.Panel):
    bl_idname = "LCW_PT_cad_reconstruction"
    bl_label = "CAD Mesh Reconstruction"
    bl_parent_id = "LCW_PT_root"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "LC Workflow"
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        draw_header_icon(self.layout, "cad_reconstruction")

    def draw(self, context):
        layout = self.layout
        state = context.scene.lcw_cad_reconstruction
        running = jobs.ACTIVE_JOB is not None or state.analysis_running
        busy = running or state.cleanup_running
        auto = state.workflow_mode == "AUTO"
        switch = layout.row(align=True)
        switch.enabled = not busy
        switch.prop(state, "workflow_mode", expand=True)

        box = _section(layout, state, "input_section_open", "Input", "OUTLINER_COLLECTION")
        if box is not None:
            controls = box.column(align=True)
            controls.enabled = not busy
            controls.prop(state, "mode", expand=True)
            controls.operator("lcw.cad_step_import", text="Import STEP Solids", icon="IMPORT")
            if state.mode == "COLLECTION":
                controls.prop(state, "input_collection")
                if not auto:controls.prop(state, "output_collection")
            else:
                count = sum(obj.type == "MESH" for obj in context.selected_objects)
                controls.label(text=f"Selected mesh objects: {count}", icon="OUTLINER_OB_MESH")
            if not auto:controls.prop(state, "run_root")

        box = _section(layout, state, "protection_section_open", "Protected Regions", "LOCKED")
        if box is not None:
            obj = context.active_object
            count = protection.protected_count(obj)
            if count is None:
                box.label(text="Select a mesh object.", icon="INFO")
            else:
                box.label(text=f"{obj.name}: {count} protected face(s)", icon="LOCKED")
            if obj is None or obj.mode != "EDIT":
                box.label(text="Edit Mode: select faces, then Protect.", icon="INFO")
            actions = box.column(align=True)
            actions.enabled = not busy
            row = actions.row(align=True)
            row.operator("lcw.cad_protect_faces", text="Protect", icon="LOCKED").action = "PROTECT"
            row.operator("lcw.cad_protect_faces", text="Unprotect", icon="UNLOCKED").action = "UNPROTECT"
            row = actions.row(align=True)
            row.operator("lcw.cad_protect_faces", text="Select", icon="RESTRICT_SELECT_OFF").action = "SELECT"
            row.operator("lcw.cad_protect_faces", text="Clear", icon="X").action = "CLEAR"

        if auto:
            box = layout.box()
            box.label(text="Mesh Simplification", icon="PREFERENCES")
            controls = box.column(align=True)
            controls.enabled = not busy
            controls.row(align=True).prop(state, "auto_objective", expand=True)
            controls.prop(state, "auto_reduction", slider=True)
            controls.prop(state, "auto_perimeter_clearance_mm")
            step = angular_step(state.auto_reduction)
            hint = (f"Target: {math.ceil(math.tau / step - 1e-8)} sides per circle, "
                    f"{math.ceil(math.pi / (2 * step) - 1e-8)} per quarter turn."
                    if step else "Keep original curve samples.")
            if state.auto_protect_bores and step:
                hint += " Protected bores may keep more sides."
            hint += (" Editable prefers support loops." if state.auto_objective == "EDITABLE"
                     else " Lightweight can omit support loops.")
            for line in ui_text.lines(hint):
                box.label(text=line, icon="INFO")
        else:
            box = _section(layout, state, "options_section_open", "Reconstruction Options", "MOD_REMESH")
            if box is not None:
                controls = box.column(align=True)
                controls.enabled = not busy
                controls.prop(state, "epsilon_mm")
                holes = controls.split(factor=0.5, align=True)
                holes.prop(state, "circular_holes", text="Circular Holes", toggle=True)
                field = holes.row(align=True)
                field.enabled = state.circular_holes and not state.preserve_curve_segmentation
                field.prop(state, "hole_detail_factor", text="Detail", slider=True)
                deviation = controls.row(align=True)
                deviation.enabled = state.circular_holes and not state.preserve_curve_segmentation
                deviation.prop(state, "hole_epsilon_mm")
                perimeter = controls.split(factor=0.5, align=True)
                perimeter.prop(state, "perimeter_loops", text="Perimeter Loops", toggle=True)
                field = perimeter.row(align=True)
                field.enabled = state.perimeter_loops
                field.prop(state, "perimeter_clearance_mm", text="Clearance (mm)")
                for left, left_label, right, right_label in (
                        ("arcs", "Arcs", "outer_cylinders", "Outer Cylinders"),
                        ("background_cleanup", "Planar Cleanup", "straight_walls", "Straight Walls")):
                    row = controls.row(align=True)
                    row.prop(state, left, text=left_label, toggle=True)
                    row.prop(state, right, text=right_label, toggle=True)
                controls.prop(state, "preserve_curve_segmentation", text="Keep Curve Segments", toggle=True)
                field = controls.row(align=True)
                field.enabled = not state.preserve_curve_segmentation
                field.prop(state, "revolved_profiles")
                controls.prop(state, "separate_solids", toggle=True)
                advanced = _section(
                    controls, state, "normal_section_open", "Advanced Normal Validation", "ERROR"
                )
                if advanced is not None:
                    advanced.prop(state, "normal_override")
                    if state.normal_override:
                        advanced.prop(state, "normal_limit_deg")
                        advanced.label(text="Above 0.05 degrees may change shading.", icon="ERROR")
                        advanced.label(text="Other geometry checks still apply.", icon="INFO")
                        advanced.prop(state, "normal_risk_ack")

        # The primary action is always visible: collapsing settings never hides Run.
        action_box = layout.box()
        action_box.label(text="Run", icon="PLAY")
        row = action_box.row(align=True)
        row.scale_y = 1.3
        row.enabled = not busy
        if auto:
            row.operator("lcw.cad_reconstruct", text="Analyze & Reconstruct", icon="MOD_REMESH")
        else:
            row.operator("lcw.cad_analyze", text="Analyze", icon="VIEWZOOM")
            row.operator("lcw.cad_reconstruct", text="Reconstruct", icon="MOD_REMESH")
        if running:
            action_box.operator("lcw.cad_cancel", icon="CANCEL")
        if state.progress:
            for part in state.progress.split(" | "):
                for line in ui_text.lines(part):
                    action_box.label(text=line, icon="TIME")
        if state.cleanup_running or state.cleanup_progress:
            action_box.label(text=state.cleanup_progress, icon="FILE_FOLDER")

        if auto:
            settings_box = _section(layout, state, "auto_run_settings_open", "Run Settings", "PREFERENCES")
        else:
            settings_box = _section(layout, state, "run_section_open", "Run Settings", "PREFERENCES")
        if settings_box is not None:
            controls = settings_box.column(align=True)
            controls.enabled = not busy
            if auto:
                controls.row(align=True).prop(state, "auto_search", expand=True)
                controls.prop(state, "auto_protect_bores")
                controls.prop(state, "auto_protect_walls")
                controls.prop(state, "auto_adaptive_detection")
                controls.prop(state, "auto_revolved_profiles")
                controls.prop(state, "auto_source_repair")
                controls.prop(state, "auto_intersection_repair")
                fused = controls.row()
                fused.enabled = state.auto_intersection_repair
                fused.prop(state, "auto_intersection_fused")
                controls.prop(state, "run_root")
            controls.prop(state, "hide_previous_results")
            controls.prop(state, "concurrent_workers")
            controls.prop(state, "worker_timeout_minutes")
            if state.concurrent_workers >= 8:
                settings_box.label(text="8+ Blender processes can exhaust RAM.", icon="ERROR")

        if not auto and (state.analysis_running or state.analysis_ready):
            analysis = layout.box()
            analysis.label(text="Last Analysis", icon="VIEWZOOM")
            if state.analysis_running:
                analysis.label(text="Checking geometry and screening profiles...", **status_icon("running"))
            else:
                mesh_label = "mesh" if state.analysis_meshes == 1 else "meshes"
                analysis.label(text=f"{state.analysis_meshes} {mesh_label} | {state.analysis_blockers} blocked | "
                                    f"{state.analysis_notes} notes",
                               **status_icon(ui_status.analysis_summary_status(state.analysis_blockers)))
                count = len(state.analysis_lines)
                visible = count if state.analysis_details_open else min(count, 3)
                for index in range(visible):
                    item = state.analysis_lines[index]
                    line_status = status_icon(ui_status.analysis_line_status(item.severity))
                    for line in ui_text.lines(ui_status.analysis_line_text(item.severity, item.message)):
                        analysis.label(text=line, **line_status)
                    if item.recommendation:
                        action = analysis.row()
                        action.enabled = not busy
                        action.operator("lcw.cad_apply_recommendation", text="Use Suggested Settings").analysis_index = index
                    if item.run_dir and state.analysis_details_open:
                        analysis.operator("lcw.cad_open_analysis", text="Analysis Files", icon="FILE_FOLDER").analysis_index = index
                if count > 3:
                    analysis.prop(state, "analysis_details_open", text="Show all notes" if not state.analysis_details_open
                                  else "Hide extra notes", toggle=True)

        finish_box = _section(layout, state, "finish_section_open", "Post-Run Cleanup", "BRUSH_DATA")
        if finish_box is not None:
            finish = finish_box.column(align=True)
            finish.enabled = not busy
            steps = finish.row(align=True)
            for name in ("finish_clear_normals", "finish_dissolve", "finish_sharp"):
                steps.prop(state, name)
            angles = finish.row(align=True)
            angles.label(text="")
            for enabled, name in ((state.finish_dissolve, "finish_dissolve_angle"),
                                  (state.finish_sharp, "finish_sharp_angle")):
                cell = angles.row(align=True)
                cell.active = enabled
                cell.prop(state, name, text="")
            finish.operator("lcw.cad_finish_meshes", text="Finish Selected Meshes", icon="MESH_DATA")

        layout.separator(type="LINE")
        box = layout.box()
        header = box.row(align=True)
        header.prop(state, "results_section_open", text="", emboss=False,
                    icon="TRIA_DOWN" if state.results_section_open else "TRIA_RIGHT")
        header.label(text="Results", icon="OUTLINER_OB_MESH")
        # Status colors live in the Results header: they only matter for result objects.
        colors = header.row(align=True)
        colors.operator("lcw.cad_object_colors", text="", icon="HIDE_OFF",
                        depress=status_overlay.is_enabled(context.space_data))
        colors.operator("lcw.cad_hide_object_colors", text="", icon="HIDE_ON",
                        depress=not status_overlay.any_enabled())
        if not state.results_section_open:
            return
        count = len(state.results)
        box.label(text=f"{count} result{'' if count == 1 else 's'} saved in this .blend")
        actions = box.row(align=True)
        actions.enabled = not running and not state.cleanup_running and bool(state.results)
        actions.operator("lcw.cad_archive_results", text="Archive & Clear", icon="TEXT")
        actions.operator("lcw.cad_clear_results", text="Clear Results", icon="X")
        delete_row = box.row(align=True)
        delete_row.enabled = not running and not state.cleanup_running
        delete_row.operator("lcw.cad_delete_run_files", text="Delete Run Files", icon="TRASH")
        for index in range(len(state.results) - 1,
                           max(-1, len(state.results) - state.results_visible - 1), -1):
            item = state.results[index]
            result_box = box.box()
            status_kind, display_status = ui_status.result_status(item.status, item.partial)
            header = result_box.row(align=True)
            header.prop(item, "details_open", text="", emboss=False,
                        icon="TRIA_DOWN" if item.details_open else "TRIA_RIGHT")
            header.label(text=f"{item.source_label or (item.source.name if item.source else 'Missing source')}: {display_status}",
                         **status_icon(status_kind))
            for line in ui_text.lines(ui_text.result_brief(item)):
                result_box.label(text=line)
            if item.metrics_summary and item.status in {"PASS", "REVIEW"}:
                for line in ui_text.lines(item.metrics_summary):
                    result_box.label(text=line)
            if item.strategy_summary:
                for line in ui_text.lines(item.strategy_summary):
                    result_box.label(text=line)
            if not item.details_open:
                continue
            if item.status == "RUNNING":
                result_box.label(text=item.stage or "Working")
            if item.comparison_id and item.source and item.output:
                compare = result_box.row(align=True)
                compare.enabled = not running and not state.cleanup_running
                for mode, label in (("SOURCE", "Original"), ("OUTPUT", "Result"), ("SWAP", "Compare")):
                    button = compare.operator("lcw.cad_compare", text=label)
                    button.result_index = index
                    button.mode = mode
            for detail in (item.perimeter_summary, item.dimension_summary, item.quality_summary, item.planar_summary):
                if detail:
                    for line in ui_text.lines(detail):
                        result_box.label(text=line)
            if quality_overlay.can_show(item):
                result_box.operator("lcw.cad_show_quality", icon="OVERLAY",
                                    depress=quality_overlay.shown_run() == item.run_dir).result_index = index
            if item.status == "REVIEW" and item.reason:
                for line in ui_text.lines(item.reason):
                    result_box.label(text=line)
            if item.status == "FAIL":
                result_box.label(text=f"Stage: {item.stage or 'worker'}")
                detail = item.technical_reason or item.reason
                if detail:
                    for line in ui_text.lines(detail):
                        result_box.label(text=line)
            if item.files_deleted:
                result_box.label(text="Run files deleted.", icon="INFO")
            row = result_box.row(align=True)
            row.enabled = item.status not in {"PENDING", "RUNNING"}
            row.operator("lcw.cad_select_source", text="Source").result_index = index
            files = row.row(align=True)
            files.enabled = not item.files_deleted
            files.operator("lcw.cad_open_run", text="Run Files").result_index = index
            if item.status in {"FAIL", "REVIEW"}:
                row.operator("lcw.cad_reconstruct", text="Retry").retry_index = index
            if problem_faces.can_retry_open_repair(item):
                retry = result_box.operator("lcw.cad_reconstruct", text="Retry with Open Repair")
                retry.retry_index = index
                retry.open_repair = True
            if problem_select.can_select(item):
                problems = result_box.row(align=True)
                problems.operator("lcw.cad_select_problems", text="Select Problem Areas",
                                  icon="RESTRICT_SELECT_OFF").result_index = index
                problems.operator("lcw.cad_mark_problems", text="Vertex Group",
                                  icon="GROUP_VERTEX").result_index = index
        if len(state.results) > state.results_visible:
            box.operator("lcw.cad_more_results", text="Show 5 More", icon="ADD")
