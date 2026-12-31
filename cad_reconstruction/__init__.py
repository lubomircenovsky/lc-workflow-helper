from __future__ import annotations


def non_ui_classes():
    from . import operators, problem_select, protection, quality_overlay, result_actions, settings, uv_prep
    from .step_import import LCW_OT_cad_step_import

    return (*settings.CLASSES, LCW_OT_cad_step_import, *operators.CLASSES, *result_actions.CLASSES,
            *uv_prep.CLASSES, *protection.CLASSES, *problem_select.CLASSES,
            *quality_overlay.CLASSES)


def register_properties():
    from . import settings

    settings.register_properties()


def unregister_properties():
    from . import quality_overlay, result_actions, settings, status_overlay

    result_actions.cancel_active_cleanup()
    status_overlay.clear()
    quality_overlay.clear()
    settings.unregister_properties()
