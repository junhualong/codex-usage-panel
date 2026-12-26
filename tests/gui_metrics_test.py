"""Tk integration checks for the detail cards, recovery, and the existing mini bar."""
from dataclasses import replace
import gc
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from gui_panel_test import make_panel
from test_usage import panel, usage
from active_session import Selection
from app_runtime import read_status


class DetailTests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        self.root, self.app = make_panel("metrics-" + uuid4().hex[:8], {"layout": "mini"})
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(str(args))
        self.app.snapshot = replace(self.app.snapshot, turn=panel.Usage.parse(usage(700000, 500000, 1950, 40)),
                                    context_used=41659, context_limit=258400, compactions=23, turn_compactions=2,
                                    recent_rates=(19.12, 35.6, 50, 61.7, 71.24))
        self.app.render()

    def tearDown(self):
        self.app.close()
        self.assertFalse(self.errors)

    def value(self, tag):
        c = self.app.canvas
        return c.itemcget(c.find_withtag(tag)[0], "text")

    def click_tag(self, tag):
        c = self.app.canvas
        x1, y1, x2, y2 = c.bbox(tag)
        for event in ("<Motion>", "<ButtonPress-1>", "<ButtonRelease-1>"):
            c.event_generate(event, x=(x1+x2)//2, y=(y1+y2)//2)
        self.root.update()

    def test_more_restores_edges_and_has_independent_copy_feedback(self):
        a = self.app
        left, top, right, bottom = panel.work_area(self.root)
        for layout in ("mini", "standard"):
            a.set_layout(layout)
            a.place_window(right, bottom)
            self.root.update()
            saved = a.compact_position
            a.set_expanded(True)
            first = self.root.geometry()
            before = a.stats_text()
            self.click_tag("extra")
            self.assertTrue(a.extra_details)
            self.assertEqual((a.view_width, a.view_height), (604, 438))
            self.assertLessEqual(self.root.winfo_y()+self.root.winfo_height(), bottom)
            self.assertEqual(self.value("uncached_value"), "4,000")
            self.assertIn("38.77 秒", self.value("call_summary"))
            self.assertEqual(a.stats_text(), before)
            with patch.object(self.root, "clipboard_append") as append, patch.object(self.root, "clipboard_clear"):
                self.click_tag("safe_copy")
                self.assertEqual(append.call_args.args[0], a.stats_text(redacted=True))
                self.assertEqual(self.value("safe_copy_label"), "已脱敏复制")
                self.assertEqual(self.value("copy_label"), "复制统计")
                self.click_tag("copy")
                self.assertEqual(append.call_args.args[0], before)
                self.assertEqual(self.value("copy_label"), "已复制")
                self.assertEqual(self.value("safe_copy_label"), "复制脱敏统计")
            self.click_tag("extra")
            self.assertEqual(self.root.geometry(), first)
            self.click_tag("extra")
            self.root.focus_force()
            self.root.event_generate("<Escape>")
            self.root.update()
            self.assertFalse(a.expanded or a.extra_details)
            self.assertEqual((self.root.winfo_x(), self.root.winfo_y()), saved)

    def test_extra_fits_a_short_work_area_without_shrinking_the_next_mini(self):
        a = self.app
        with patch.object(panel, "work_area", return_value=(0, 0, 672, 355)):
            a.dpi_scale = a.zoom = 1.0
            a.place_window(312, 321, scale=1)
            a.set_expanded(True)
            self.assertEqual(a.scale, 1)
            a.toggle_extra_details()
            self.assertLessEqual(self.root.winfo_height(), 355)
            self.assertLess(a.scale, 1)
            a.toggle_extra_details()
            self.assertEqual(a.scale, 1)
            a.set_expanded(False)
            self.assertEqual((self.root.winfo_width(), self.root.winfo_height()), (360, 34))
            self.assertEqual((self.root.winfo_x(), self.root.winfo_y()), (312, 321))

    def test_new_values_only_in_detail_not_in_mini_or_standard(self):
        a = self.app
        for layout, width, height in (("mini", 360, 34), ("standard", 912, 56)):
            a.set_layout(layout)
            self.assertEqual((a.view_width, a.view_height), (width, height))
            for tag in ("turn", "context", "compactions"):
                self.assertFalse(a.canvas.find_withtag(tag))
            a.set_expanded(True)
            self.assertEqual((a.view_width, a.view_height), (604, 322))
            self.assertFalse(a.extra_details)
            self.assertFalse(a.canvas.find_withtag("uncached_value"))
            for tag in ("turn_value", "context_value", "session_compactions"):
                self.assertLess(a.canvas.bbox(tag)[3], a.canvas.bbox("total_value")[1])
            for mode in ("last", "total"):
                a.set_mode(mode)
                self.assertEqual(self.value("turn_value"), "701,950")
                self.assertEqual(self.value("context_value"), "41,659 / 258,400")
                self.assertEqual(self.value("context_percent"), "16.1%")
                self.assertEqual(self.value("turn_compactions"), "2")
                self.assertEqual(self.value("session_compactions"), "23")
                self.assertTrue(a.canvas.find_withtag("context_bar"))
            a.set_expanded(False)

    def test_fixed_number_of_bindings_and_one_invocation_after_press_redraw(self):
        a = self.app
        for layout in ("mini", "standard"):
            a.set_layout(layout)
            a.set_expanded(True)
            a.toggle_extra_details()
            a.set_expanded(False)
        baseline = len(a.canvas._tclCommands)
        for _ in range(4):
            for layout in ("mini", "standard"):
                a.set_layout(layout)
                for expand in (True, False):
                    a.set_expanded(expand)
                    for _ in range(5):
                        a.render()
                    self.assertEqual(len(a.canvas._tclCommands), baseline)
        callback = Mock()
        a.open_scope_menu = callback
        a.render()
        for kind in ("<Motion>", "<ButtonPress-1>", "<ButtonRelease-1>"):
            if kind == "<ButtonRelease-1>":
                a.render()
                a.canvas.event_generate("<Motion>", x=a.px(310), y=a.px(28))
            a.canvas.event_generate(kind, x=a.px(310), y=a.px(28))
            self.root.update()
        callback.assert_called_once_with()

    def test_repeated_expansion_preserves_anchor_at_top_middle_and_bottom(self):
        a = self.app
        left, top, right, bottom = panel.work_area(self.root)
        for layout in ("mini", "standard"):
            a.set_layout(layout)
            for y in (top + 3, (top + bottom) // 2, bottom - a.px(a.view_height) - 3):
                a.place_window(left + 25, y)
                self.root.update_idletasks()
                origin = (self.root.winfo_x(), self.root.winfo_y())
                for _ in range(8):
                    a.set_expanded(True)
                    self.root.update_idletasks()
                    self.assertGreaterEqual(self.root.winfo_y(), top)
                    self.assertLessEqual(self.root.winfo_y() + self.root.winfo_height(), bottom)
                    a.set_expanded(False)
                    self.root.update_idletasks()
                    self.assertEqual((self.root.winfo_x(), self.root.winfo_y()), origin)

    def test_hidden_skips_redraw_but_collects_and_reveals_latest_snapshot(self):
        a = self.app
        a.handle_command("hide")
        updated = replace(a.snapshot, total=panel.Usage.parse(usage(7000)))
        a.queue.put((a.generation, updated))
        with patch.object(a, "update_icon", side_effect=AssertionError("hidden redraw")):
            a.refresh_state()
        self.assertTrue(a.hidden)
        self.assertEqual(a.snapshot.total.total_tokens, 7100)
        self.assertEqual(read_status(a.state_dir / "status.json")["total_tokens"], 7100)
        a.handle_command("show")
        self.assertFalse(a.hidden)
        self.assertEqual(self.value("compact_total"), "7.1K")

    def test_index_summary_clears_every_live_field_and_does_not_save_auto_path(self):
        a = self.app
        a.follow_enabled = True
        a.apply_follow_selection(Selection(session_id="history", lookup="index", index_total=123400,
                                          message="历史日志不可用，非实时"))
        a.render()
        self.assertEqual(a.state()[0], "索引累计")
        self.assertEqual(a.snapshot.total.total_tokens, 123400)
        self.assertIsNone(a.snapshot.last.total_tokens)
        self.assertIsNone(a.snapshot.total.cache_rate)
        self.assertIsNone(a.snapshot.speed.tokens_per_second)
        self.assertIn("非实时", a.stats_text(True))
        a.set_expanded(True)
        for tag in ("turn_value", "context_percent", "session_compactions", "turn_compactions"):
            self.assertEqual(self.value(tag), "—")
        a.save_settings()
        self.assertNotIn("session", read_status(a.state_dir / "settings.json"))

    def test_bad_fields_fall_back_independently_with_exact_backup(self):
        bad = {"layout": "standard", "mode": "last", "theme": "obsidian", "x": "broken", "y": None,
               "session": ["invalid"], "topmost": False, "zoom": float("inf"), "mini_zoom": -1,
               "icon": [], "background_opacity": 10**400, "background_style": {}}
        root, app = make_panel("bad-" + uuid4().hex[:8], bad)
        try:
            self.assertEqual((app.layout, app.mode, app.theme_id, app.topmost),
                             ("standard", "last", "obsidian", False))
            self.assertEqual(app.zoom, 1.0)
            self.assertTrue({"session", "x", "y", "icon", "zoom"}.issubset(app.invalid_settings))
            self.assertTrue(app.save_settings())
            backups = list(app.state_dir.glob("settings-invalid-*.json"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), json.dumps(bad).encode())
            self.assertEqual(read_status(app.state_dir / "settings.json")["mode"], "last")
        finally:
            app.close()

    def test_damaged_file_is_not_overwritten_if_backup_fails(self):
        root, app = make_panel("invalid-" + uuid4().hex[:8], {"x": "broken", "y": 100})
        try:
            original = Path.open
            def fail(path, *args, **kwargs):
                if path.name.startswith("settings-invalid-"):
                    raise PermissionError("simulated lock")
                return original(path, *args, **kwargs)
            with patch.object(Path, "open", fail):
                self.assertFalse(app.save_settings())
                self.assertEqual(read_status(app.state_dir / "settings.json")["x"], "broken")
            self.assertTrue(app.save_settings())
        finally:
            app.close()

    def test_status_and_redacted_copy_agree(self):
        a = self.app
        a.publish_status()
        status = read_status(a.state_dir / "status.json")
        self.assertEqual(status["turn_tokens"], 701950)
        self.assertEqual(status["compactions"], 23)
        self.assertEqual(status["turn_compactions"], 2)
        self.assertEqual(status["context_used"], 41659)
        self.assertEqual(status["context_limit"], 258400)
        self.assertAlmostEqual(status["context_percent"], 100 * 41659 / 258400)
        with patch.object(self.root, "clipboard_append") as append, patch.object(self.root, "clipboard_clear"):
            a.copy_stats(redacted=True)
        text = append.call_args.args[0]
        self.assertIn("701,950", text)
        self.assertNotIn(a.session_name(), text)
        self.assertNotIn(a.snapshot.session_id, text)

    def test_scaled_details_do_not_overlap_and_overfill_is_clamped(self):
        a = self.app
        a.set_layout("standard")
        a.set_expanded(True)
        for scale in (.8, 1, 1.25, 1.5, 1.75, 2):
            a.scale = scale
            a.fonts.clear()
            for limit in (None, 0, 258400, 30000):
                a.snapshot.context_limit = limit
                a.render()
                boxes = []
                for item in a.canvas.find_all():
                    if a.canvas.type(item) != "text":
                        continue
                    box = a.canvas.bbox(item)
                    label = a.canvas.itemcget(item, "text")
                    self.assertTrue(0 <= box[0] < box[2] <= a.px(a.view_width), (label, scale, box))
                    self.assertTrue(0 <= box[1] < box[3] <= a.px(a.EXPANDED_HEIGHT), (label, scale, box))
                    for other, title in boxes:
                        self.assertFalse(min(box[2], other[2]) > max(box[0], other[0])
                                         and min(box[3], other[3]) > max(box[1], other[1]),
                                         (scale, label, title, box, other))
                    boxes.append((box, label))
                if limit:
                    self.assertLessEqual(a.canvas.coords("context_bar")[2], a.canvas.coords("context_track")[2])
                else:
                    self.assertFalse(a.canvas.find_withtag("context_bar"))

    def test_long_counters_and_late_snapshots_remain_legible_with_more_open(self):
        a = self.app
        a.set_layout("standard")
        a.set_expanded(True)
        a.toggle_extra_details()
        big = 2**63-1
        values = panel.Usage.parse(usage(big, big-1, big, big-1))
        a.snapshot = replace(a.snapshot, total=values, turn=values, total_pending=True,
                             speed=panel.SpeedSample(big, 1), context_used=big, context_limit=1,
                             turn_compactions=123456, compactions=234567)
        for scale in (.8, .9, 1, 1.1, 1.25, 1.5, 1.75, 2):
            a.scale = scale
            a.fonts.clear()
            a.render()
            self.assertEqual(self.value("total_value"), f"{2*big:,}")
            self.assertEqual(self.value("input_value"), f"{big:,}")
            self.assertEqual(self.value("pending"), "快照待更新")
            self.assertEqual(a.canvas.itemcget("context_bar", "fill"), a.theme.warning)
            boxes = []
            for item in a.canvas.find_all():
                if a.canvas.type(item) != "text":
                    continue
                label = a.canvas.itemcget(item, "text")
                x1, y1, x2, y2 = a.canvas.bbox(item)
                self.assertTrue(0 <= x1 < x2 <= a.px(a.view_width), (scale, label, x1, x2))
                self.assertTrue(0 <= y1 < y2 <= a.px(a.view_height), (scale, label, y1, y2))
                for x, y, right, bottom, title in boxes:
                    self.assertTrue(x2 <= x or y2 <= y or x1 >= right or y1 >= bottom,
                                    (scale, label, title, (x1, y1, x2, y2), (x, y, right, bottom)))
                boxes.append((x1, y1, x2, y2, label))


if __name__ == "__main__":
    panel.enable_dpi()
    unittest.main(verbosity=2)
