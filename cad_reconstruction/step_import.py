"""Import closed STEP solids as independent, editable CAD source meshes."""
import json
from pathlib import Path
import subprocess
import tempfile

import bpy
import numpy as np
from bpy.props import FloatProperty, StringProperty
from bpy_extras.io_utils import ImportHelper

from . import jobs
from ..cad_mesh_tool.geometry import topology
from ..cad_mesh_tool.processes import kill, spawn_options
from ..utils.common import addon_preferences


def import_solids(context, solids, name):
    scale = context.scene.unit_settings.scale_length * 1000.
    meshes, objects = [], []
    try:
        for index, solid in enumerate(solids, 1):
            vertices = np.asarray(solid['vertices_mm'], dtype=float) / scale
            faces = solid['triangles']
            counts = topology(faces)
            if (not faces or not np.isfinite(vertices).all() or
                    any(counts[k] for k in ('boundary', 'nonmanifold', 'winding', 'duplicates'))):
                raise ValueError(f'Invalid STEP tessellation on solid {index}')
            center = vertices.mean(0)
            mesh = bpy.data.meshes.new(f'{name}_Solid{index:03d}')
            meshes.append(mesh)
            mesh.from_pydata((vertices - center).tolist(), [], faces)
            mesh.update()
            if mesh.validate(verbose=False) or any(p.area <= 0 for p in mesh.polygons):
                raise ValueError(f'Blender rejected STEP solid {index}')
            mesh.attributes.new('cad_step_face', 'INT', 'FACE').data.foreach_set('value', solid['face_ids'])
            mesh['cad_step_surfaces'] = json.dumps(solid['surface_types'])
            if solid.get('cylinders_mm'):
                local = {key: dict(origin=(np.asarray(c['origin']) / scale - center).tolist(),
                                   radius=c['radius'] / scale, axis=c['axis'])
                         for key, c in solid['cylinders_mm'].items()}
                mesh['cad_step_cylinders'] = json.dumps(local)
            obj = bpy.data.objects.new(mesh.name, mesh)
            objects.append(obj)
            obj.location = center
        if not objects:
            raise ValueError('No STEP solids')
        for obj in objects:
            context.collection.objects.link(obj)
    except Exception:
        for obj in objects:
            bpy.data.objects.remove(obj, do_unlink=True)
        for mesh in meshes:
            if not mesh.users:
                bpy.data.meshes.remove(mesh)
        raise
    for obj in context.selected_objects:
        obj.select_set(False)
    for obj in objects:
        obj.select_set(True)
    context.view_layer.objects.active = objects[0]
    return objects


class LCW_OT_cad_step_import(bpy.types.Operator, ImportHelper):
    bl_idname = "lcw.cad_step_import"
    bl_label = "Import STEP Solids"
    bl_description = "Read STEP with an external Python configured in LC Workflow preferences. Run CAD validation separately"
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = ".step"
    filter_glob: StringProperty(default="*.stp;*.step", options={'HIDDEN'})
    deflection: FloatProperty(name="STEP Deflection (mm)", default=.1, min=.001, max=10.,
                              description="Open CASCADE meshing target, independent of CAD reconstruction limits")
    _timer = None
    _process = None
    _temp = None

    @classmethod
    def poll(cls, context):
        state = context.scene.lcw_cad_reconstruction
        return (context.mode == 'OBJECT' and jobs.ACTIVE_JOB is None and not state.analysis_running
                and not state.cleanup_running and context.collection and context.collection.is_editable)

    def execute(self, context):
        interpreter = Path(addon_preferences(context).step_python)
        if not interpreter.is_absolute() or not interpreter.is_file():
            self.report({'ERROR'}, "Set STEP Python in LC Workflow preferences to a Python with cadquery-ocp-novtk")
            return {'CANCELLED'}
        source = Path(bpy.path.abspath(self.filepath))
        if not source.is_file() or source.suffix.lower() not in {'.step', '.stp'}:
            self.report({'ERROR'}, "Select a STEP or STP file")
            return {'CANCELLED'}
        try:
            self._scene = context.scene
            self._collection = context.collection
            self._temp = tempfile.TemporaryDirectory(prefix='lcw_step_')
            folder = Path(self._temp.name)
            self._output = folder / 'solids.json'
            self._log = folder / 'step.log'
            with self._log.open('wb') as log:
                self._process = subprocess.Popen(
                    [str(interpreter), '-I', str(Path(__file__).with_name('step_worker.py')),
                     str(source), str(self._output), str(self.deflection)],
                    cwd=folder, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    **spawn_options())
            self._timer = context.window_manager.event_timer_add(.2, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except Exception as error:
            self.cancel(context)
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}

    def cancel(self, context):
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        if self._process is not None:
            kill(self._process)
            self._process = None
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None

    def modal(self, context, event):
        if event.type == 'ESC':
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER' or self._process.poll() is None:
            return {'RUNNING_MODAL'}
        try:
            if self._process.returncode:
                log = self._log.read_text(encoding='utf8', errors='replace').strip()
                raise ValueError(log.splitlines()[-1] if log else "STEP worker failed")
            if context.scene != self._scene or context.collection != self._collection or not self.poll(context):
                raise ValueError("The destination or active CAD job changed during STEP import")
            objects = import_solids(context, json.loads(self._output.read_bytes()), Path(self.filepath).stem)
            self.report({'INFO'}, f"Imported {len(objects)} STEP source solids. Run CAD to validate and optimize")
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        finally:
            self.cancel(context)
