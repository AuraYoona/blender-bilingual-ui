# SPDX-License-Identifier: GPL-3.0-or-later
"""Regression tests for deferred language changes and safe catalog replacement."""

import importlib.util
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, PropertyMock, call, patch


class AddonTestCase(unittest.TestCase):
    def setUp(self):
        self.pending = set()
        self.timers = SimpleNamespace(
            is_registered=self.pending.__contains__,
            register=Mock(side_effect=lambda timer, **kw: self.pending.add(timer)),
            unregister=Mock(side_effect=self.pending.remove),
        )
        bpy = ModuleType("bpy")
        bpy.app = SimpleNamespace(timers=self.timers)
        bpy.props = ModuleType("bpy.props")
        for name in ("BoolProperty", "EnumProperty", "IntProperty", "StringProperty"):
            setattr(bpy.props, name, lambda **kw: kw)
        bpy.types = ModuleType("bpy.types")
        bpy.types.AddonPreferences = bpy.types.Operator = bpy.types.Panel = object
        bpy.msgbus = SimpleNamespace(clear_by_owner=Mock())
        bpy.utils = SimpleNamespace(unregister_class=Mock())

        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "_test_bilingual_ui", root / "__init__.py", submodule_search_locations=[str(root)]
        )
        self.addon = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {
            "bpy": bpy, "bpy.props": bpy.props, "bpy.types": bpy.types, spec.name: self.addon,
        }):
            spec.loader.exec_module(self.addon)

        # Evaluate RNA declarations with separate locals and globals as Blender can.
        callbacks = {
            name: eval(annotation, {}, vars(self.addon)).get("update")
            for name, annotation in self.addon.BilingualPreferences.__annotations__.items()
        }

        class Preferences(SimpleNamespace):
            def __setattr__(self, name, value):
                super().__setattr__(name, value)
                callback = callbacks.get(name)
                if callback is not None:
                    callback(self, None)

        self.prefs = Preferences(enabled=True, display_mode="BILINGUAL", auto_refresh=True, mode="FIXED")
        self.addon._prefs = lambda: self.prefs
        self.addon.apply_bilingual = Mock()
        self.addon.core.current_locale = Mock(return_value="zh_HANS")
        self.redraw_ui = self.addon.core.redraw_ui
        self.addon.core.redraw_ui = Mock()


class SwitchTests(AddonTestCase):
    def run_queued_apply(self):
        timer = self.addon._deferred_apply
        self.assertEqual(self.pending, {timer})
        self.assertIsNone(timer())
        self.pending.remove(timer)

    def test_clicks_and_apply_use_one_timer_and_latest_mode(self):
        self.prefs.language_a = "ja_JP"  # A pair change already queued an update.
        cycle = self.addon.BILINGUAL_OT_cycle_display()
        self.assertEqual(cycle.execute(None), {"FINISHED"})
        self.assertEqual(cycle.execute(None), {"FINISHED"})
        self.assertEqual(self.addon.BILINGUAL_OT_apply().execute(None), {"FINISHED"})
        self.addon.apply_bilingual.assert_not_called()
        self.timers.register.assert_called_once_with(
            self.addon._deferred_apply, first_interval=0.35, persistent=True
        )
        self.assertEqual(self.prefs.display_mode, "BACK")
        self.run_queued_apply()
        self.addon.apply_bilingual.assert_called_once()
        self.addon.core.redraw_ui.assert_called_once()

    def test_clear_and_reenable_are_deferred(self):
        self.prefs.display_mode = "FRONT"
        self.assertEqual(self.addon.BILINGUAL_OT_clear().execute(None), {"FINISHED"})
        self.assertFalse(self.prefs.enabled)
        self.addon.apply_bilingual.assert_not_called()
        self.run_queued_apply()
        self.assertEqual(self.addon.BILINGUAL_OT_cycle_display().execute(None), {"FINISHED"})
        self.assertTrue(self.prefs.enabled)
        self.assertEqual(self.prefs.display_mode, "BILINGUAL")
        self.run_queued_apply()
        self.assertEqual(self.addon.apply_bilingual.call_count, 2)

    def test_language_watcher_ignores_bounce_but_accepts_new_language(self):
        def failed_apply():
            self.addon.core.current_locale.return_value = "en_US"
            self.addon._watch_language()
            self.addon.core.current_locale.return_value = "zh_HANS"
            raise PermissionError("cannot replace catalog")

        self.addon.apply_bilingual.side_effect = failed_apply
        self.prefs.display_mode = "FRONT"
        self.run_queued_apply()
        self.assertEqual(self.prefs.last_report, "Error: cannot replace catalog")
        self.addon._watch_language()
        self.timers.register.assert_called_once()
        self.assertFalse(self.pending)
        self.addon.core.current_locale.return_value = "ja_JP"
        self.addon._watch_language()
        self.assertEqual(self.pending, {self.addon._deferred_apply})

    def test_failed_external_language_refresh_can_retry_on_poll(self):
        self.addon._schedule_apply()
        self.run_queued_apply()
        self.addon.core.current_locale.return_value = "ja_JP"
        self.addon._watch_language()
        self.addon.apply_bilingual.side_effect = OSError("catalog temporarily locked")
        self.run_queued_apply()
        self.addon._watch_language()
        self.assertFalse(self.pending)
        self.addon._poll_language()
        self.assertEqual(self.pending, {self.addon._deferred_apply})

    def test_redraw_refreshes_global_bars_without_toggling_statusbar(self):
        bpy = self.addon.core.bpy
        bpy.app.background = False
        windows = []
        status_settings = []
        for visible in (True, False):
            screen = Mock(areas=[Mock()])
            setting = PropertyMock(return_value=visible)
            type(screen).show_statusbar = setting
            status_settings.append((setting, visible))
            windows.append(SimpleNamespace(screen=screen))
        bpy.context = SimpleNamespace(
            window_manager=SimpleNamespace(windows=windows),
            temp_override=Mock(return_value=nullcontext()),
        )
        self.redraw_ui()
        self.assertEqual(bpy.context.temp_override.call_args_list, [call(window=w) for w in windows])
        for window, (setting, visible) in zip(windows, status_settings):
            window.screen.areas[0].tag_redraw.assert_called_once()
            self.assertEqual(setting.call_args_list, [call(), call(visible)])

    def test_unregister_cancels_pending_apply(self):
        self.prefs.display_mode = "BACK"
        self.addon.unregister()
        self.assertFalse(self.pending)
        self.addon.apply_bilingual.assert_not_called()


class CatalogSwapTests(AddonTestCase):
    def setUp(self):
        super().setUp()
        self.core = self.addon.core
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.source = root / "cached.mo"
        self.source.write_bytes(b"new catalog")
        self.live = root / "zh_HANS" / "LC_MESSAGES" / "blender.mo"
        self.live.parent.mkdir(parents=True)
        self.live.write_bytes(b"old catalog")
        self.core.cached_overlay_path = Mock(return_value=str(self.source))
        self.core.overlay_folders_for = Mock(return_value=["zh_HANS"])
        self.core.user_mo_path = Mock(return_value=str(self.live))
        self.core._load_state = Mock(return_value={"user_written": [str(self.live)], "junctions": []})
        self.core._save_state = Mock()
        self.core.unload_catalogs = Mock(return_value="zh_HANS")
        self.core.restore_language = Mock()

    def test_copy_failure_keeps_live_catalog(self):
        def partial_copy(source, path, **kw):
            Path(path).write_bytes(b"partial catalog")
            raise PermissionError("cannot copy cache")

        with patch.object(self.core.shutil, "copyfile", side_effect=partial_copy):
            self.assertFalse(self.core.swap_overlay_files("new", ["zh_HANS"]))
        self.assertEqual(self.live.read_bytes(), b"old catalog")
        self.assertEqual(list(self.live.parent.iterdir()), [self.live])
        self.core.restore_language.assert_called_once_with("zh_HANS")

    def test_cached_switch_does_not_write_through_linked_locale(self):
        self.core._is_link = lambda path: path == str(self.live.parent.parent)
        self.assertFalse(self.core.swap_overlay_files("new", ["zh_HANS"]))
        self.assertEqual(self.live.read_bytes(), b"old catalog")
        self.core.unload_catalogs.assert_not_called()

    def test_failed_promotion_restores_a_mapped_catalog(self):
        replace = self.core.os.replace
        attempts = []

        def replace_mapped(source, target):
            if Path(target) == self.live and str(source).endswith(".mo.tmp"):
                attempts.append(source)
                raise PermissionError("cannot promote catalog")
            return replace(source, target)

        with patch.object(self.core.os, "replace", side_effect=replace_mapped):
            self.assertFalse(self.core.swap_overlay_files("new", ["zh_HANS"]))
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.live.read_bytes(), b"old catalog")
        self.assertEqual(list(self.live.parent.iterdir()), [self.live])

    def test_purge_leaves_catalog_under_linked_locale_intact(self):
        self.core._is_link = lambda path: path == str(self.live.parent.parent)
        state = {"user_written": [str(self.live)]}
        self.core._purge_user_files(state)
        self.assertEqual(self.live.read_bytes(), b"old catalog")
        self.assertEqual(state["user_written"], [])

    def test_install_restores_language_even_when_state_write_fails(self):
        self.core.ensure_user_locale_bridge = Mock(return_value={})
        self.core.ensure_backup = Mock()
        self.core.unload_catalogs.return_value = "en_US"
        self.core._save_state.side_effect = PermissionError("cannot save state")
        with self.assertRaisesRegex(PermissionError, "cannot save state"):
            self.core.install_overlays(
                [("zh_HANS", {("", "File"): "New label"})], cache_mo=str(self.source)
            )
        self.assertEqual(self.live.read_bytes(), b"new catalog")
        self.core.restore_language.assert_called_once_with("en_US")


if __name__ == "__main__":
    unittest.main()
