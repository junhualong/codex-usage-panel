"""Installation-scoped, fixed-action Windows events; no arbitrary command payloads."""
from app_runtime import instance_suffix
import ctypes
from ctypes import wintypes
import os


ACTIONS = ("hide", "show", "recenter", "rediscover", "reload", "retry_save")


def allow_foreground(process_id):
    """Transfer a user-initiated tray/launcher activation to the panel process."""
    if os.name != "nt" or type(process_id) is not int or process_id <= 0:
        return False
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    user.AllowSetForegroundWindow.restype = wintypes.BOOL
    return bool(user.AllowSetForegroundWindow(process_id))


def reveal_window(root, topmost):
    """Raise once in the requested band; never turn a normal window into pinned state."""
    root.deiconify()
    root.attributes("-topmost", topmost)
    root.update_idletasks()
    if os.name != "nt":
        root.lift()
        return {"visible": bool(root.winfo_ismapped()), "foreground": False, "unobscured": True}
    import win32con
    import win32gui
    hwnd = win32gui.GetAncestor(root.winfo_id(), win32con.GA_ROOT)
    win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
    flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST if topmost else win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
    if not topmost:
        win32gui.SetWindowPos(hwnd, win32con.HWND_TOP, 0, 0, 0, 0, flags)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except win32gui.error:
        # Windows can reject foreground activation even after an explicit request.
        # Retain the verified visibility result instead of claiming activation.
        pass
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    points = [(left + (right-left)*x//4, top + (bottom-top)*y//4) for x, y in ((1, 1), (2, 2), (3, 1))]
    unobscured = any(win32gui.GetAncestor(win32gui.WindowFromPoint(point), win32con.GA_ROOT) == hwnd for point in points)
    return {"visible": bool(win32gui.IsWindowVisible(hwnd)) and not win32gui.IsIconic(hwnd),
            "foreground": win32gui.GetForegroundWindow() == hwnd, "unobscured": unobscured,
            "topmost": bool(win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST)}


def event_name(action, suffix=None):
    if action not in ACTIONS:
        raise ValueError("Unknown panel action: " + action)
    return "Local\\CodexUsageControl-" + (suffix or instance_suffix()) + "-" + action


def request(action, suffix=None):
    from codex_autostart import request_panel_close
    return request_panel_close(event_name(action, suffix))


class PanelCommands:
    def __init__(self, suffix=None):
        from codex_autostart import kernel_api
        import ctypes
        self.kernel = kernel_api()
        self.handles = {}
        try:
            for action in ACTIONS:
                handle = self.kernel.CreateEventW(None, False, False, event_name(action, suffix))
                if not handle:
                    raise ctypes.WinError(ctypes.get_last_error())
                self.handles[action] = handle
        except Exception:
            self.close()
            raise

    def pending(self):
        return [action for action, handle in self.handles.items()
                if self.kernel.WaitForSingleObject(handle, 0) == 0]

    def close(self):
        for handle in self.handles.values():
            self.kernel.CloseHandle(handle)
        self.handles.clear()

