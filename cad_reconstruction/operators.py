from __future__ import annotations

import time
import json
import math
import tempfile
from pathlib import Path

import bpy
from bpy.props import BoolProperty, EnumProperty, IntProperty

from . import jobs, problem_faces, problem_select, status_overlay, ui_text, analysis_jobs


class LCW_OT_cad_analyze(bpy.types.Operator):
    bl_idname = "lcw.cad_analyze"
    bl_label = "Analyze CAD Inputs"
    bl_description = "Check topology, source intersections and hole detail; screen operation profiles in external workers without modifying source meshes"
    bl_options = {"REGISTER"}

    _timer = None
    _job = None

    @classmethod
    def poll(cls, context):
        return (context.scene is not None and context.mode=='OBJECT' and jobs.ACTIVE_JOB is None
                and analysis_jobs.ACTIVE_ANALYSIS is None and not context.scene.lcw_cad_reconstruction.cleanup_running)

    def execute(self, context):
        state = context.scene.lcw_cad_reconstruction
        try:
            objects = jobs.sources(context, state)
            issues = jobs.preflight_globals(context,state)
            if issues:raise ValueError('; '.join(issues))
            root=(Path(tempfile.gettempdir())/'lcw_cad_analysis' if state.run_root.startswith('//') and not bpy.data.filepath
                  else jobs.run_root(state))
            root.mkdir(parents=True,exist_ok=True)
        except Exception as exc:
            self.report({"ERROR"}, ui_text.analysis_issue(str(exc)))
            return {"CANCELLED"}
        state.analysis_lines.clear()
        state.analysis_ready=False
        state.analysis_running=True
        self._job=analysis_jobs.CADAnalysis(context,objects,root)
        analysis_jobs.ACTIVE_ANALYSIS=self._job
        if bpy.app.background:
            try:
                while self._job.step():time.sleep(.05)
            except Exception:
                self._job.cancel()
                raise
            finally:self._finish(context)
            return {'FINISHED'}
        self._timer=context.window_manager.event_timer_add(.3,window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self,context,event):
        if event.type=='ESC':self._job.cancel()
        if event.type!='TIMER':return {'PASS_THROUGH'}
        try:active=self._job.step()
        except Exception as error:
            self._job.cancel()
            self.report({'ERROR'},f'CAD analysis stopped: {error}')
            active=False
        if active:return {'RUNNING_MODAL'}
        self._finish(context)
        return {'CANCELLED'} if self._job.cancelled else {'FINISHED'}

    def _finish(self,context):
        self._job.scene.lcw_cad_reconstruction.analysis_running=False
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer=None
        analysis_jobs.ACTIVE_ANALYSIS=None


class LCW_OT_cad_apply_recommendation(bpy.types.Operator):
    bl_idname='lcw.cad_apply_recommendation'
    bl_label='Use Suggested CAD Settings'
    bl_description='Apply this object\'s screened options to the shared controls; input selection stays unchanged'
    bl_options={'REGISTER','UNDO'}
    analysis_index: IntProperty(default=0,min=0)

    @classmethod
    def poll(cls,context):
        return (context.scene is not None and jobs.ACTIVE_JOB is None
                and analysis_jobs.ACTIVE_ANALYSIS is None and not context.scene.lcw_cad_reconstruction.cleanup_running)

    def execute(self,context):
        state=context.scene.lcw_cad_reconstruction
        if self.analysis_index>=len(state.analysis_lines):return {'CANCELLED'}
        row=state.analysis_lines[self.analysis_index]
        from ..cad_mesh_tool.mesh_io import fingerprint
        if row.source is None or fingerprint(row.source)!=row.source_hash:
            self.report({'ERROR'},'Source changed; analyze again before applying recommendations')
            return {'CANCELLED'}
        try:
            options=json.loads(row.recommendation)
            from ..cad_mesh_tool.operations import DEFAULTS
            allowed=set(DEFAULTS)|{'separate_solids','preserve_curve_segmentation'}
            if not isinstance(options,dict) or any(k not in allowed or not isinstance(v,bool) for k,v in options.items()):
                raise ValueError('Invalid recommended settings')
            for key,value in options.items():setattr(state,key,value)
        except (ValueError,TypeError) as error:
            self.report({'ERROR'},str(error))
            return {'CANCELLED'}
        self.report({'INFO'},f'Applied shared options suggested for {row.source.name}; select that source to run them')
        return {'FINISHED'}


class LCW_OT_cad_open_analysis(bpy.types.Operator):
    bl_idname = 'lcw.cad_open_analysis'
    bl_label = 'Open CAD Analysis Files'
    bl_description = 'Open source intersection pairs, screened profile checks and the analysis report'
    analysis_index: IntProperty(default=0, min=0)

    def execute(self, context):
        rows = context.scene.lcw_cad_reconstruction.analysis_lines
        if self.analysis_index >= len(rows):
            return {'CANCELLED'}
        path = Path(rows[self.analysis_index].run_dir)
        if not rows[self.analysis_index].run_dir or not path.is_dir():
            self.report({'WARNING'}, 'Analysis files no longer exist')
            return {'CANCELLED'}
        bpy.ops.wm.path_open(filepath=str(path))
        return {'FINISHED'}


class LCW_OT_cad_reconstruct(bpy.types.Operator):
    bl_idname = "lcw.cad_reconstruct"
    bl_label = "Reconstruct CAD Meshes"
    bl_description = ("Reconstruct selected CAD operations; source meshes stay unchanged. "
                      "Non-manifold junctions are handled in guarded mode automatically")
    bl_options = {"REGISTER"}

    retry_index: IntProperty(default=-1)
    preserve_nonmanifold: BoolProperty(default=False, options={"HIDDEN"})
    # SKIP_SAVE: the next run must not inherit this one-off choice.
    open_repair: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    _timer = None
    _job = None

    @classmethod
    def poll(cls, context):
        return (context.scene is not None and context.mode == "OBJECT"
                and jobs.ACTIVE_JOB is None
                and analysis_jobs.ACTIVE_ANALYSIS is None
                and not context.scene.lcw_cad_reconstruction.cleanup_running)

    @classmethod
    def description(cls, _context, properties):
        if getattr(properties, "open_repair", False):
            return ("Retry only this solid once and close its planar open boundaries on a copy. "
                    "This may also fill intentional openings: inspect the result, which is always Review. "
                    "Run Settings and the source stay unchanged")
        if getattr(properties, "preserve_nonmanifold", False):
            return ("Try safe regions of a non-manifold mesh. Bad edges stay unchanged; "
                    "may take minutes. Output needs manual review. Source stays unchanged")
        return cls.bl_description

    def _start(self, context):
        state = context.scene.lcw_cad_reconstruction
        auto = state.workflow_mode == 'AUTO'
        source = None
        retry_component = None
        if self.open_repair and self.retry_index < 0:
            raise ValueError("Open repair needs a failed Auto result")
        if self.retry_index >= 0:
            if self.retry_index >= len(state.results):
                raise ValueError("Retry result no longer exists")
            row = state.results[self.retry_index]
            auto = row.execution_mode == 'AUTO'
            if row.status == "PASS" or row.source is None:
                raise ValueError("Retry requires a failed source object")
            if self.open_repair and not problem_faces.can_retry_open_repair(row):
                raise ValueError("Open repair is not available for this result")
            source = row.source
            if (auto or state.separate_solids) and row.component_index>=0:
                retry_component=row.component_index
            if auto and row.auto_run_dir:
                from ..cad_mesh_tool.mesh_io import fingerprint
                old_profile=json.loads((Path(row.auto_run_dir)/'profile.json').read_text(encoding='utf8'))
                source_hash=fingerprint(source)
                if source_hash!=old_profile['source_hash']:
                    raise ValueError('Source changed since Auto partitioning; start a new reconstruction')
                if self.open_repair:
                    from ..cad_mesh_tool.api import code_hash
                    problem_faces.check_open_repair(row,source_hash,code_hash(),
                                                    context.scene.unit_settings.scale_length)
            if row.preserve_nonmanifold:
                self.preserve_nonmanifold = True
        objects = jobs.sources(context, state, source, auto=auto)
        if auto:
            from . import auto_jobs
            scale = context.scene.unit_settings.scale_length
            if context.mode != 'OBJECT' or not math.isfinite(scale) or scale <= 0:
                raise ValueError('Auto requires Object Mode and positive scene unit scale')
            self._job=auto_jobs.AutoBatch(context,objects,auto_jobs.run_root(state),retry_component)
            if self.open_repair:
                # Only this batch; workers start later, in step(). The scene option stays as it is.
                self._job.controls=dict(self._job.controls,source_repair=True)
            jobs.ACTIVE_JOB=self._job
            state.running=True
            state.progress=f'Queued {len(objects)} Auto source object(s)'
            return
        issues = jobs.preflight_globals(context, state)
        if issues:
            raise ValueError("Preflight: " + "; ".join(issues[:3]))
        object_issues = [jobs.preflight_object(obj, jobs.guarded_strategy(obj,self.preserve_nonmanifold))
                         for obj in objects]
        root = jobs.run_root(state)
        self._job = jobs.CADBatch(context, objects, root,
                                  preserve_nonmanifold=self.preserve_nonmanifold,
                                  object_issues=object_issues,retry_component=retry_component)
        jobs.ACTIVE_JOB = self._job
        state.running = True
        state.progress = f"Queued {len(self._job.objects)} CAD work item(s)"

    def invoke(self, context, event):
        state = context.scene.lcw_cad_reconstruction
        if 0 <= self.retry_index < len(state.results) and state.results[self.retry_index].preserve_nonmanifold:
            self.preserve_nonmanifold = True
        if state.concurrent_workers >= 8:
            return context.window_manager.invoke_props_dialog(self, width=420)
        if state.workflow_mode == 'POWER_USER' and state.normal_override:
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

    def draw(self, context):
        if context.scene.lcw_cad_reconstruction.concurrent_workers >= 8:
            self.layout.label(text="Many Blender workers can exhaust RAM. Continue?", icon="ERROR")
        if self.preserve_nonmanifold:
            col = self.layout.column()
            col.label(text="Existing non-manifold junctions will remain unchanged.", icon="ERROR")
            col.label(text="Only safely isolated geometry can be reconstructed.")
            col.label(text="Results require manual review; sources are never modified.")
            if context.scene.lcw_cad_reconstruction.normal_override:
                col.label(text="Manual normal validation is also enabled.", icon="ERROR")

    def execute(self, context):
        try:
            self._start(context)
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        if bpy.app.background:
            try:
                while self._job.step():
                    time.sleep(0.05)
            except Exception:
                self._job.cancel()
                raise
            finally:
                self._finish(context)
            return {"FINISHED"}
        self._timer = context.window_manager.event_timer_add(0.3, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type == "ESC":
            self._job.cancel()
        if event.type != "TIMER":
            return {"PASS_THROUGH"}
        try:
            active = self._job.step()
        except Exception as exc:
            self._job.cancel()
            self.report({"ERROR"}, f"CAD batch stopped: {exc}")
            active = False
        if active:
            return {"RUNNING_MODAL"}
        self._finish(context)
        if self._job.cancelled:
            return {"CANCELLED"}
        problem_select.offer_marks(self._job.row_offset)
        return {"FINISHED"}

    def _finish(self, context):
        state = self._job.scene.lcw_cad_reconstruction
        state.running = False
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        jobs.ACTIVE_JOB = None


class LCW_OT_cad_cancel(bpy.types.Operator):
    bl_idname = "lcw.cad_cancel"
    bl_label = "Cancel CAD Batch"
    bl_description = "Stop the worker; completed results remain and the unfinished object is not imported"

    @classmethod
    def poll(cls, context):
        return jobs.ACTIVE_JOB is not None or analysis_jobs.ACTIVE_ANALYSIS is not None

    def execute(self, context):
        if jobs.ACTIVE_JOB is not None:jobs.ACTIVE_JOB.cancel()
        if analysis_jobs.ACTIVE_ANALYSIS is not None:analysis_jobs.ACTIVE_ANALYSIS.cancel()
        return {"FINISHED"}


class LCW_OT_cad_select_source(bpy.types.Operator):
    bl_idname = "lcw.cad_select_source"
    bl_label = "Select CAD Source"
    bl_description = "Select the source object of this result"

    result_index: IntProperty(default=0)

    def execute(self, context):
        results = context.scene.lcw_cad_reconstruction.results
        if self.result_index >= len(results) or results[self.result_index].source is None:
            return {"CANCELLED"}
        source = results[self.result_index].source
        try:
            source.hide_set(False)
            if not source.visible_get():
                self.report({"WARNING"}, "Source collection or object is disabled in this view layer")
                return {"CANCELLED"}
            for obj in context.selected_objects:
                obj.select_set(False)
            source.select_set(True)
            context.view_layer.objects.active = source
        except RuntimeError:
            self.report({"WARNING"}, "Source is outside the active view layer")
            return {"CANCELLED"}
        return {"FINISHED"}


class LCW_OT_cad_compare(bpy.types.Operator):
    bl_idname = "lcw.cad_compare"
    bl_label = "Compare CAD Reconstruction"
    bl_description = "Switch between the original and the complete validated set in this view layer"
    bl_options = {"REGISTER", "UNDO"}

    result_index: IntProperty(min=0)
    mode: EnumProperty(items=(("SOURCE", "Original", ""), ("OUTPUT", "Result", ""),
                              ("SWAP", "Compare", "Switch between original and result")), default="SWAP")

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and not context.scene.lcw_cad_reconstruction.running

    def execute(self, context):
        rows = context.scene.lcw_cad_reconstruction.results
        if self.result_index >= len(rows):
            return {"CANCELLED"}
        row = rows[self.result_index]
        source = row.source
        if not source or not row.comparison_id:
            return {"CANCELLED"}
        outputs = [r.output for r in rows if r.comparison_id == row.comparison_id and r.source == source]
        layer = context.view_layer
        if (len(outputs) != row.comparison_size or
                any(not obj or obj.name not in layer.objects for obj in [source, *outputs])):
            self.report({"WARNING"}, "A comparison object is missing from this view layer")
            return {"CANCELLED"}
        original = self.mode == "SOURCE" or (self.mode == "SWAP" and not source.visible_get())
        show, hide = ([source], outputs) if original else (outputs, [source])
        previous = [obj.hide_get() for obj in show]
        for obj in show:
            obj.hide_set(False)
        if not all(obj.visible_get() for obj in show):
            for obj, hidden in zip(show, previous):
                obj.hide_set(hidden)
            self.report({"WARNING"}, "Enable the comparison collections first")
            return {"CANCELLED"}
        active = layer.objects.active in hide
        selected = any(obj.select_get() for obj in hide)
        for obj in hide:
            obj.hide_set(True)
        target = source if original else row.output
        if selected:
            target.select_set(True)
        if active:
            layer.objects.active = target
        return {"FINISHED"}


class LCW_OT_cad_object_colors(bpy.types.Operator):
    bl_idname = "lcw.cad_object_colors"
    bl_label = "Show CAD Status Colors"
    bl_description = "Temporarily show CAD status colors via Object Color; save this viewport's shading and CAD result colors"

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == "VIEW_3D"

    def execute(self, context):
        status_overlay.show(context.space_data, context.scene.lcw_cad_reconstruction)
        context.area.tag_redraw()
        return {"FINISHED"}


class LCW_OT_cad_hide_object_colors(bpy.types.Operator):
    bl_idname = "lcw.cad_hide_object_colors"
    bl_label = "Hide CAD Status Colors"
    bl_description = "Restore previous shading in all CAD-colored viewports and restore the original CAD result colors"

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == "VIEW_3D"

    def execute(self, context):
        status_overlay.hide(context.space_data)
        context.area.tag_redraw()
        return {"FINISHED"}


class LCW_OT_cad_open_run(bpy.types.Operator):
    bl_idname = "lcw.cad_open_run"
    bl_label = "Open CAD Run Folder"
    bl_description = "Open worker logs, validation files and reports for this run"

    result_index: IntProperty(default=0)

    def execute(self, context):
        rows = context.scene.lcw_cad_reconstruction.results
        if self.result_index >= len(rows):
            return {"CANCELLED"}
        path = Path(rows[self.result_index].run_dir)
        if not path.is_dir():
            self.report({"WARNING"}, "Run folder no longer exists")
            return {"CANCELLED"}
        bpy.ops.wm.path_open(filepath=str(path))
        return {"FINISHED"}


class LCW_OT_cad_finish_meshes(bpy.types.Operator):
    bl_idname = "lcw.cad_finish_meshes"
    bl_label = "Finish Selected Meshes"
    bl_description = (
        "Run the checked steps on all faces of the selected meshes: Limited Dissolve, "
        "Set Sharpness by Angle (existing sharp edges are kept) and Clear Custom Normals"
    )
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode in {"OBJECT", "EDIT_MESH"} and any(
            obj.type == "MESH" and obj.data.is_editable for obj in context.selected_objects)

    def execute(self, context):
        state = context.scene.lcw_cad_reconstruction
        meshes = [obj for obj in context.selected_objects if obj.type == "MESH" and obj.data.is_editable]
        if not (state.finish_clear_normals or state.finish_dissolve or state.finish_sharp):
            self.report({"WARNING"}, "No step is checked")
            return {"CANCELLED"}
        previous = context.mode
        if previous != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        if state.finish_dissolve or state.finish_sharp:
            active = context.view_layer.objects.active
            if active not in meshes:
                context.view_layer.objects.active = meshes[0]
            # Multi-object Edit Mode: the edit operators run on every selected mesh at once.
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_mode(type="FACE")
            bpy.ops.mesh.select_all(action="SELECT")
            if state.finish_dissolve:
                bpy.ops.mesh.dissolve_limited(angle_limit=state.finish_dissolve_angle)
            if state.finish_sharp:
                bpy.ops.mesh.set_sharpness_by_angle(angle=state.finish_sharp_angle, extend=True)
            bpy.ops.object.mode_set(mode="OBJECT")
            context.view_layer.objects.active = active
        if state.finish_clear_normals:
            # Last: Set Sharpness by Angle adds a custom normal layer in Blender 5.2.
            for obj in meshes:
                with context.temp_override(active_object=obj, object=obj, selected_objects=[obj]):
                    bpy.ops.mesh.customdata_custom_splitnormals_clear()
        if previous != "OBJECT":
            bpy.ops.object.mode_set(mode="EDIT")
        self.report({"INFO"}, f"Finished {len(meshes)} mesh(es)")
        return {"FINISHED"}


CLASSES = (
    LCW_OT_cad_analyze,
    LCW_OT_cad_apply_recommendation,
    LCW_OT_cad_open_analysis,
    LCW_OT_cad_reconstruct,
    LCW_OT_cad_cancel,
    LCW_OT_cad_select_source,
    LCW_OT_cad_compare,
    LCW_OT_cad_object_colors,
    LCW_OT_cad_hide_object_colors,
    LCW_OT_cad_open_run,
    LCW_OT_cad_finish_meshes,
)
