"""Real Tk/Win32 checks for unpin, recall, mini geometry and clear material."""
import gc
import json
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4
import win32con
import win32gui

from gui_panel_test import make_panel, scenario
from test_usage import panel
from panel_control import reveal_window
from panel_tray import TrayIcon, hotkey_parts


class MiniTests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        self.root, self.app = make_panel('mini-' + uuid4().hex[:8], {
            'layout': 'mini', 'background_style': 'clear', 'background_opacity': 55,
            'hover_deepen': False, 'zoom': .8, 'topmost': True})
        self.errors = []
        self.root.report_callback_exception = lambda *error: self.errors.append(str(error))
        self.extra = []

    def tearDown(self):
        for window in self.extra:
            if window.winfo_exists():
                window.destroy()
        if not self.app.closed:
            self.app.close()
        self.assertFalse(self.errors)

    def hwnd(self, window=None):
        return win32gui.GetAncestor((window or self.root).winfo_id(), win32con.GA_ROOT)

    def cover(self, pinned=False):
        cover = tk.Toplevel(self.root)
        cover.overrideredirect(True)
        cover.configure(bg='#777777')
        cover.geometry(f'{self.root.winfo_width()}x{self.root.winfo_height()}+{self.root.winfo_x()}+{self.root.winfo_y()}')
        cover.attributes('-topmost', pinned)
        self.extra.append(cover)
        self.root.update()
        reveal_window(cover, pinned)
        return cover

    def assert_front(self):
        x, y = self.root.winfo_x(), self.root.winfo_y()
        point = (x+self.root.winfo_width()//2, y+self.root.winfo_height()//2)
        self.assertEqual(win32gui.GetAncestor(win32gui.WindowFromPoint(point), win32con.GA_ROOT), self.hwnd())

    def test_unpin_and_recall_from_behind_another_window_preserve_preference(self):
        app = self.app
        before = app.stats_text()
        app.toggle_topmost()
        self.root.update()
        self.assertFalse(app.topmost)
        self.assert_front()
        self.assertFalse(win32gui.GetWindowLong(self.hwnd(), win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST)
        cover = self.cover()
        center = (self.root.winfo_x()+self.root.winfo_width()//2, self.root.winfo_y()+self.root.winfo_height()//2)
        self.assertEqual(win32gui.GetAncestor(win32gui.WindowFromPoint(center), win32con.GA_ROOT), self.hwnd(cover))
        app.handle_command('show')
        self.root.update()
        self.assert_front()
        self.assertFalse(app.topmost)
        self.assertEqual(app.last_action, '显示面板：已完成')
        self.assertEqual(app.stats_text(), before)
        self.assertFalse(json.loads((app.state_dir/'settings.json').read_text(encoding='utf-8'))['topmost'])
        app.handle_command('hide')
        app.handle_command('show')
        self.root.update()
        self.assert_front()
        self.assertFalse(app.hidden)

    def test_always_on_top_obstruction_is_reported_without_changing_pin(self):
        self.app.toggle_topmost()
        self.cover(pinned=True)
        self.app.handle_command('show')
        self.assertIn('仍被遮挡', self.app.last_action)
        self.assertFalse(self.app.topmost)

    def test_mini_text_and_controls_fit_across_states_sizes_and_scopes(self):
        app = self.app
        for zoom in (1, 1.25, 1.5, 2):
            app.zoom = zoom
            app.place_window(40, 80, scale=app.dpi_scale*zoom)
            for state in ('等待会话', '读取中', '等待统计', '生成中', '空闲', '读取失败', '大数值'):
                scenario(app, state)
                for mode in ('total', 'last'):
                    app.set_mode(mode)
                    app.render()
                    for item in app.canvas.find_all():
                        if app.canvas.type(item) != 'text':
                            continue
                        x1, y1, x2, y2 = app.canvas.bbox(item)
                        self.assertGreaterEqual(x1, 0, (state, mode, zoom, app.canvas.itemcget(item,'text')))
                        self.assertLessEqual(x2, app.px(app.view_width))
                        self.assertGreaterEqual(y1, 0)
                        self.assertLessEqual(y2, app.px(app.view_height))
                    for left, right in [('speed_value','tokens'), ('tokens','cache'), ('cache','more')]:
                        self.assertLess(app.canvas.bbox(left)[2], app.canvas.bbox(right)[0], (state, zoom, left, right))
                    self.assertIn(app.scope_label, app.stats_text())
                    self.assertEqual(app.canvas.itemcget(app.canvas.find_withtag('cache_rate')[0], 'text'),
                                     '—' if app.current_usage.cache_rate is None else f'{app.current_usage.cache_rate:.1f}%')
        self.assertGreaterEqual(-int(app.font(14,True,True).cget('size')), 14)

    def test_mini_scope_and_more_buttons_route_to_existing_menus(self):
        app = self.app
        def click(x, y):
            app.canvas.event_generate('<Motion>', x=app.px(x), y=app.px(y))
            app.canvas.event_generate('<ButtonPress-1>', x=app.px(x), y=app.px(y))
            app.canvas.event_generate('<ButtonRelease-1>', x=app.px(x), y=app.px(y))
            self.root.update()
        with patch.object(panel.ThemedMenu,'show') as show:
            click(202,17)
            self.assertEqual(app.scope_menu.entrycget(1,'label'),'最近调用')
            app.scope_menu.invoke(1)
            self.assertEqual(app.mode,'last')
            click(338,17)
            self.assertEqual(app.context_popup.entrycget(0,'label'),'展开明细')
            app.context_popup.invoke(0)
            self.assertTrue(app.expanded)
            self.assertEqual(show.call_count,2)

    def test_bottom_right_expansion_restores_mini_anchor_and_layout_zoom(self):
        app=self.app
        left,top,right,bottom=panel.work_area(self.root)
        app.place_window(right-app.px(app.view_width),bottom-app.px(app.view_height))
        self.root.update()
        anchor=(self.root.winfo_x(),self.root.winfo_y())
        for _ in range(3):
            app.set_expanded(True); self.root.update()
            self.assertLessEqual(self.root.winfo_x()+self.root.winfo_width(),right)
            self.assertLessEqual(self.root.winfo_y()+self.root.winfo_height(),bottom)
            app.set_expanded(False); self.root.update()
            self.assertEqual((self.root.winfo_x(),self.root.winfo_y()),anchor)
            self.assertEqual(self.root.winfo_width(),app.px(app.MINI_WIDTH))
        app.set_layout('standard')
        self.assertAlmostEqual(app.zoom,.8)
        app.set_layout('mini')
        self.assertAlmostEqual(app.zoom,1)
        app.save_settings()
        saved=json.loads((app.state_dir/'settings.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['zoom'],.8)
        self.assertEqual(saved['layout'],'mini')

    def test_resize_and_recenter_remain_bounded_in_mini(self):
        app=self.app
        for expanded in (False,True):
            app.set_expanded(expanded)
            self.root.update()
            x,y=app.px(app.view_width-2),app.px(app.view_height/2)
            origin=SimpleNamespace(x=x,y=y,x_root=self.root.winfo_x()+x,y_root=self.root.winfo_y()+y)
            app.drag_start(origin)
            app.drag_motion(SimpleNamespace(x_root=origin.x_root+10000,y_root=origin.y_root))
            app.drag_end(origin)
            app.handle_command('recenter'); self.root.update()
            left,top,right,bottom=panel.work_area(self.root)
            self.assertGreaterEqual(self.root.winfo_x(),left)
            self.assertGreaterEqual(self.root.winfo_y(),top)
            self.assertLessEqual(self.root.winfo_x()+self.root.winfo_width(),right)
            self.assertLessEqual(self.root.winfo_y()+self.root.winfo_height(),bottom)

    def test_opacity_hover_expand_and_preferences_survive_reload(self):
        app=self.app
        app.set_background(style='clear',opacity=40,deepen=True)
        with patch.object(panel,'visual_preferences',return_value=(True,True)):
            app.pointer_inside=False; app.refresh_visual_settings(force=True)
            self.assertEqual(app.material.opacity,40)
            self.assertEqual(float(self.root.attributes('-alpha')),1)
            app.pointer_inside=True; app.refresh_visual_settings(force=True)
            self.assertEqual(app.material.opacity,90)
            app.pointer_inside=False; app.set_expanded(True)
            self.assertEqual(app.material.opacity,90)
            app.set_expanded(False)
            self.assertEqual(app.material.opacity,40)
            app.set_theme('frost')
            self.assertFalse(app.material.enabled)
            app.set_theme('obsidian')
            self.assertTrue(app.material.enabled)
        with patch.object(panel,'visual_preferences',return_value=(False,False)):
            app.refresh_visual_settings(force=True)
            self.assertFalse(app.material.enabled)
        app.save_settings()
        saved=json.loads((app.state_dir/'settings.json').read_text(encoding='utf-8'))
        root2,app2=make_panel('restore-'+uuid4().hex[:8],saved)
        try:
            self.assertEqual((app2.layout,app2.background_style,app2.background_opacity,app2.theme_id),('mini','clear',40,'obsidian'))
            self.assertEqual(app2.standard_zoom,.8)
        finally:
            app2.close()

    def test_hotkey_registration_callback_conflict_and_cleanup(self):
        actions=[]
        key='Ctrl+Alt+Shift+F23'
        first=TrayIcon(actions.append,hotkey=key)
        second=None
        try:
            self.assertTrue(first.hotkey_registered,first.hotkey_error)
            first.set_state({'codex_open':True})
            win32gui.PostMessage(first.hwnd,win32con.WM_HOTKEY,1,0)
            deadline=time.monotonic()+2
            while not actions and time.monotonic()<deadline:
                time.sleep(.02)
            self.assertEqual(actions,['show'])
            second=TrayIcon(actions.append,hotkey=key)
            self.assertFalse(second.hotkey_registered)
            self.assertIn('注册失败',second.hotkey_error)
            self.assertTrue(second.present)
        finally:
            if second:
                second.close()
            first.close()
        third=TrayIcon(actions.append,hotkey=key)
        try:
            self.assertTrue(third.hotkey_registered,third.hotkey_error)
        finally:
            third.close()
        self.assertIsNone(hotkey_parts(False))
        with self.assertRaises(ValueError):
            hotkey_parts('Ctrl+Ctrl+U')

    def test_native_opacity_submenu_remains_clickable_during_material_refresh(self):
        app=self.app
        before=app.stats_text()
        for pinned in (True,False):
            if app.topmost != pinned:
                app.toggle_topmost()
            app.set_background(opacity=55,deepen=True)
            failures=[]
            def select():
                try:
                    popup=app.active_popup
                    node=popup.windows[0]
                    index=next(i for i,row in enumerate(node.rows) if row[3].startswith('背景不透明度：'))
                    node.activate(index,cascade=True)
                    self.root.update()
                    child=popup.windows[1]
                    choice=next(i for i,row in enumerate(child.rows) if row[3]=='65%')
                    top,bottom=child.rows[choice][:2]
                    point=(child.window.winfo_x()+child.gutter+5,round(child.window.winfo_y()+(top+bottom)/2))
                    for _ in range(3):
                        app.render(); app.refresh_visual_settings(force=True); self.root.update()
                        self.assertEqual(win32gui.GetAncestor(win32gui.WindowFromPoint(point),win32con.GA_ROOT),self.hwnd(child.window))
                    child.activate(choice); child.choose()
                except Exception as exc:
                    failures.append(exc)
                    if app.active_popup: app.active_popup.dismiss()
            self.root.after(80,select)
            app.context_menu()
            if failures: raise failures[0]
            self.assertEqual(app.background_opacity,65)
            self.assertEqual(app.topmost,pinned)
            self.assertEqual(app.stats_text(),before)


if __name__=='__main__':
    panel.enable_dpi()
    unittest.main(verbosity=2)
