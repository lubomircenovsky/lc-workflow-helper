"""Saved category orders migrate to the current categories; no Blender required."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from constants import PANEL_LABELS, PANEL_ORDER_DEFAULT, normalize_panel_order


def in_order(result, *keys):
    return [result.index(key) for key in keys] == sorted(result.index(key) for key in keys)


class PanelOrderTests(unittest.TestCase):
    def test_old_panel_orders_migrate(self):
        # The former "Project specific tools" group expands in place.
        result = normalize_panel_order('materials,project_specific_tools,uv')
        self.assertTrue(in_order(result, 'materials', 'kalibra_tools', 'uv'), result)
        self.assertNotIn('project_specific_tools', result)
        self.assertEqual(set(result), set(PANEL_LABELS), 'old orders get every category, no separators')
        self.assertEqual(normalize_panel_order(None), PANEL_ORDER_DEFAULT)

    def test_removed_babylon_category_is_dropped(self):
        result = normalize_panel_order('babylon_export,uv,separator_1,kalibra_tools')
        self.assertNotIn('babylon_export', result)
        self.assertTrue(in_order(result, 'uv', 'separator_1', 'kalibra_tools'), result)

    def test_new_category_lands_at_default_position(self):
        # A full 0.5.9 order (no Annotations) keeps the user's layout and gets
        # Annotations right under Scene Info.
        saved = [key for key in PANEL_ORDER_DEFAULT if key != 'annotations']
        saved.remove('scene_info')
        saved.insert(3, 'scene_info')
        result = normalize_panel_order(','.join(saved))
        expected = saved[:4] + ['annotations'] + saved[4:]
        self.assertEqual(result, tuple(expected))


if __name__ == '__main__':
    unittest.main()
