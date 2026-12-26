"""A read-only, local Codex token-usage panel."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import math
import os
from pathlib import Path
import queue
import re
from statistics import median
import threading
import time
import tkinter as tk
from tkinter import font as tkfont, messagebox
import traceback

from active_session import DesktopSessionFollower, Selection
from codex_autostart import PANEL_MUTEX_NAME, PanelCloseSignal
from generation_speed import SpeedSample, SpeedTracker, nonnegative_integer as count, speed_label
from app_runtime import StatusPublisher, app_command, load_config
from panel_visuals import (WindowMaterial, visual_preferences, THEMES, ICONS,
                           DEFAULT_THEME, appearance_ids)
from panel_icons import IconImages, frame_for
from panel_menu import ThemedMenu
from session_cache import SessionReadCache, file_rewritten
from panel_control import reveal_window


APP_TITLE = "Codex 实时用量"
BACKGROUND = "#17222e"
SURFACE = "#202f3e"
BORDER = "#405363"
TEXT = "#eef4fa"
MUTED = "#c1ceda"
HOVER = "#334c60"
SELECTED = "#29475e"
ACCENT = "#9ed5ff"
GREEN = "#8ed6b2"
AMBER = "#e9bf80"
TRANSPARENT = "#010203"
MAX_LINE = 2 * 1024 * 1024
# A compaction can contain a multi-MiB replacement history. Only recognize
# the outer envelope, never a marker embedded in a prompt or tool result.
COMPACTION_HEADER = re.compile(
    rb'^\s*\{\s*(?:(?:"timestamp"\s*:\s*"[^"\\]*"|"ordinal"\s*:\s*\d+)\s*,\s*){0,2}'
    rb'"type"\s*:\s*"compacted"\s*[,}]')


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_output_tokens: int | None = None
    total_tokens: int | None = None

    @classmethod
    def parse(cls, data):
        if not isinstance(data, dict):
            return cls()
        values = {name: count(data.get(name)) for name in cls.__dataclass_fields__}
        # Cached input and reasoning output are subsets, not additional tokens.
        if values["input_tokens"] is not None and values["output_tokens"] is not None:
            values["total_tokens"] = values["input_tokens"] + values["output_tokens"]
        return cls(**values)

    @classmethod
    def complete(cls, data):
        usage = cls.parse(data)
        if usage.input_tokens is None or usage.output_tokens is None:
            return None
        if "total_tokens" in data and count(data["total_tokens"]) != usage.total_tokens:
            return None
        for key, limit in (("cached_input_tokens", usage.input_tokens),
                           ("reasoning_output_tokens", usage.output_tokens)):
            if key in data and (count(data[key]) is None or data[key] > limit):
                return None
        return usage

    def plus(self, other):
        def add(a, b):
            return a + b if a is not None and b is not None else None
        return Usage(*(add(getattr(self, k), getattr(other, k)) for k in self.__dataclass_fields__))

    @property
    def cache_rate(self):
        if not self.input_tokens or self.cached_input_tokens is None:
            return None
        if self.cached_input_tokens > self.input_tokens:
            return None
        return 100.0 * self.cached_input_tokens / self.input_tokens

    @property
    def uncached_input(self):
        if self.input_tokens is None or self.cached_input_tokens is None:
            return None
        if self.cached_input_tokens > self.input_tokens:
            return None
        return self.input_tokens - self.cached_input_tokens


@dataclass
class Snapshot:
    total: Usage = field(default_factory=Usage)
    last: Usage = field(default_factory=Usage)
    speed: SpeedSample = field(default_factory=SpeedSample)
    session_id: str = ""
    timestamp: str = ""
    active: bool = False
    has_usage: bool = False
    loading: bool = True
    error: str = ""
    message: str = ""
    skipped: int = 0
    oversized: int = 0
    malformed: int = 0
    pending_line: bool = False
    missing_file: bool = False
    error_kind: str = ""
    source: str = "log"
    last_source: str = ""
    last_timestamp: str = ""
    total_pending: bool = False
    turn: Usage = field(default_factory=Usage)
    turn_source: str = ""
    turn_timestamp: str = ""
    context_used: int | None = None
    context_limit: int | None = None
    context_timestamp: str = ""
    compactions: int | None = None
    turn_compactions: int | None = None
    recent_rates: tuple = ()

    @property
    def median_rate(self):
        return median(self.recent_rates) if len(self.recent_rates) >= 3 else None

    @property
    def context_percent(self):
        if self.context_used is not None and self.context_limit:
            return 100.0 * self.context_used / self.context_limit
        return None


class LogTailer:
    """Read only appended bytes; commit only complete JSONL records."""

    def __init__(self, path):
        self.path = Path(path)
        self.reset()

    def reset(self):
        self.offset = 0
        self.pending = b""
        self.discarding = False
        self.discard_compaction = False
        self.turn_started = False
        self.turn_gap = False
        self.after_compaction = False
        self.settled_in_turn = False
        self.prior_rates = ()
        self.identity = None
        self.snapshot = Snapshot()
        self.speed_tracker = SpeedTracker()
        self.prefix = self.boundary = b""
        self.file_stamp = None
        self.verify_at = 0

    def can_resume(self):
        """Reject replaced/truncated/rewritten logs before exposing a cached snapshot."""
        if self.identity is None or self.file_stamp is None:
            return False
        try:
            with self.path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                if (stat.st_dev, stat.st_ino) != self.identity or stat.st_size < self.offset:
                    return False
                if stat.st_size == self.file_stamp[0] and stat.st_mtime_ns != self.file_stamp[1]:
                    return False
                if stream.read(len(self.prefix)) != self.prefix:
                    return False
                stream.seek(self.offset - len(self.boundary))
                return stream.read(len(self.boundary)) == self.boundary
        except OSError:
            return False

    def compacted(self):
        s = self.snapshot
        s.compactions = (s.compactions or 0) + 1
        if self.turn_started:
            s.turn_compactions += 1
        self.after_compaction = True
        s.context_used, s.context_timestamp = None, ""

    def settle(self, payload, stamp):
        s = self.snapshot
        call = Usage.complete(payload.get("usage"))
        self.settled_in_turn = call is not None
        turn = Usage.complete(payload.get("turn_token_usage"))
        if call is not None:
            s.last, s.last_timestamp, s.last_source = call, stamp, "usage"
            s.has_usage = s.total_pending = True
        else:
            # Do not combine the previous call with the new timing window.
            s.last, s.last_timestamp, s.last_source = Usage(), "", ""
            s.speed = self.speed_tracker.sample = SpeedSample()
            s.total_pending = False
            self.turn_gap = True
        if turn is not None:
            s.turn, s.turn_source = turn, "turn_token_usage"
            self.turn_gap = False
        elif self.turn_started and not self.turn_gap:
            s.turn = call if s.turn.total_tokens is None else s.turn.plus(call)
            s.turn_source = "calls"
        else:
            s.turn, s.turn_source = Usage(), ""
        s.turn_timestamp = stamp if s.turn_source else ""

    def accept_count(self, info, stamp):
        s = self.snapshot
        total = Usage.parse(info.get("total_token_usage"))
        raw = info.get("last_token_usage")
        call = Usage.complete(raw)
        raw_total = count(raw.get("total_tokens")) if isinstance(raw, dict) else None
        # After compaction the context snapshot can have zero input/output,
        # positive raw total and unchanged cumulative usage. It is not a call.
        context_only = (raw_total and raw.get("input_tokens") == raw.get("output_tokens") == 0
                        and (self.after_compaction or total == s.total))
        limit = count(info.get("model_context_window"))
        if "model_context_window" in info:
            s.context_limit = limit or None
        if call is not None or context_only:
            s.context_used = raw_total if raw_total is not None else call.total_tokens
            s.context_timestamp = stamp
            self.after_compaction = False
        if total.total_tokens is not None:
            # Only this cumulative snapshot agrees with the desktop index.
            s.total, s.timestamp, s.has_usage = total, stamp, True
            if context_only or call is None or call == s.last:
                s.total_pending = False
        if call is not None and not s.total_pending and not self.settled_in_turn:
            s.last, s.last_timestamp, s.last_source = call, stamp, "token_count"
            s.has_usage = True
            s.speed = self.speed_tracker.sample = SpeedSample()

    def accept(self, record):
        if not isinstance(record, dict):
            return
        kind = record.get("type")
        if kind == "compacted":
            self.compacted()
            return
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        s = self.snapshot
        event = payload.get("type")
        if payload.get("thread_id") and s.session_id and payload["thread_id"] != s.session_id:
            return
        if (event != "task_started" and payload.get("turn_id") and self.speed_tracker.turn_id
                and payload["turn_id"] != self.speed_tracker.turn_id):
            return
        previous_speed = s.speed
        accepted = self.speed_tracker.accept(record)
        s.speed = self.speed_tracker.sample
        stamp = str(record.get("timestamp") or "")
        if kind == "session_meta":
            s.session_id = self.speed_tracker.session_id
            s.compactions = s.compactions or 0
        elif kind == "token_usage_record" and accepted:
            if not s.session_id and isinstance(payload.get("thread_id"), str):
                s.session_id = self.speed_tracker.session_id = payload["thread_id"]
            self.prior_rates = s.recent_rates
            self.settle(payload, stamp)
        elif kind == "event_msg":
            if event == "task_started" and accepted:
                s.active = self.turn_started = True
                s.turn, s.turn_source, s.turn_timestamp = Usage(), "", ""
                self.turn_gap = False
                self.settled_in_turn = False
                self.prior_rates = s.recent_rates = ()
                s.compactions, s.turn_compactions = s.compactions or 0, 0
                limit = count(payload.get("model_context_window"))
                if limit and limit != s.context_limit:
                    s.context_used, s.context_timestamp = None, ""
                    s.context_limit = limit
            elif event in ("task_complete", "turn_aborted", "task_failed"):
                s.active = False
            elif event == "token_count" and isinstance(payload.get("info"), dict):
                self.accept_count(payload["info"], stamp)
        if s.speed is not previous_speed:
            # A tool can finish after settlement. Re-evaluate the current sample
            # without adding it twice or retaining it once flagged as overlapping.
            s.recent_rates = self.prior_rates
            if not s.speed.warning:
                s.recent_rates = (*self.prior_rates, s.speed.tokens_per_second)[-5:]

    def oversized(self, line, complete):
        self.snapshot.skipped += 1
        self.snapshot.oversized += 1
        if COMPACTION_HEADER.match(line[:512]):
            if complete:
                self.compacted()
            else:
                self.discard_compaction = True

    def consume(self, data):
        if self.discarding:
            newline = data.find(b"\n")
            if newline < 0:
                return
            data = data[newline + 1:]
            self.discarding = False
            if self.discard_compaction:
                self.compacted()
                self.discard_compaction = False
        lines = (self.pending + data).split(b"\n")
        self.pending = lines.pop()
        for line in lines:
            if not line.strip():
                continue
            if len(line) > MAX_LINE:
                self.oversized(line, True)
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                self.snapshot.skipped += 1
                self.snapshot.malformed += 1
                continue
            self.accept(record)
        if len(self.pending) > MAX_LINE:
            self.oversized(self.pending, False)
            self.pending = b""
            self.discarding = True
        self.snapshot.pending_line = bool(self.pending or self.discarding)

    def poll(self, byte_budget=4 * 1024 * 1024):
        try:
            with self.path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                identity = (stat.st_dev, stat.st_ino)
                now = time.monotonic()
                if self.identity is not None and (identity != self.identity or stat.st_size < self.offset
                        or file_rewritten(stream, stat, self.file_stamp, self.offset, self.prefix, self.boundary,
                                          now >= self.verify_at)):
                    self.reset()
                if now >= self.verify_at:
                    self.verify_at = now + 15
                self.identity = identity
                self.snapshot.missing_file = False
                self.snapshot.error_kind = ""
                if self.offset == stat.st_size:
                    self.snapshot.loading, self.snapshot.error = False, ""
                    self.file_stamp = (stat.st_size, stat.st_mtime_ns)
                    return self.snapshot
                if self.offset == 0:
                    stream.seek(0)
                    header = stream.read(32)
                    if header.startswith(b"%TSD-Header-"):
                        self.snapshot.error = "日志受 TSD 保护，无法通过此面板读取"
                        self.snapshot.error_kind = "protected"
                        self.snapshot.loading = False
                        return self.snapshot
                stream.seek(self.offset)
                data = stream.read(min(stat.st_size - self.offset, byte_budget))
                if self.offset < 512:
                    self.prefix = (self.prefix + data[:512])[:512]
                self.boundary = (self.boundary + data[-512:])[-512:]
                self.offset = stream.tell()
                self.consume(data)
                after = os.fstat(stream.fileno())
                self.snapshot.loading = self.offset < after.st_size
                self.file_stamp = (stat.st_size, stat.st_mtime_ns)
                self.snapshot.error = ""
        except FileNotFoundError:
            self.snapshot.missing_file = True
            self.snapshot.error_kind = "FileNotFoundError"
            self.snapshot.error = "日志暂不可用，请检查会话或文件位置"
            self.snapshot.loading = False
        except OSError as exc:
            self.snapshot.missing_file = False
            self.snapshot.error_kind = type(exc).__name__
            self.snapshot.error = f"日志读取失败：{exc.strerror or type(exc).__name__}"
            self.snapshot.loading = False
        return self.snapshot


def read_snapshot(path):
    tailer = LogTailer(path)
    while True:
        snapshot = tailer.poll()
        if not snapshot.loading:
            return snapshot


def compact(number):
    if number is None:
        return "—"
    if number >= 1_000_000_000:
        return f"{number / 1_000_000_000:.2f}B"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.2f}M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}K"
    return str(number)


def exact(number):
    return "—" if number is None else f"{number:,}"


def timestamp_label(value):
    if not value:
        return "—（尚无用量记录）"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    except (ValueError, OverflowError, OSError, AttributeError, TypeError):
        return "—（记录时间格式未知）"


def data_age(value, now=None):
    if not value:
        return "—"
    try:
        recorded = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
        seconds = int(((now or datetime.now().astimezone()) - recorded).total_seconds())
    except (ValueError, OverflowError, OSError):
        return "—"
    if seconds < 0:
        return recorded.strftime("%m-%d %H:%M:%S")
    if seconds < 60:
        return "刚刚" if seconds < 5 else f"{seconds} 秒前"
    if seconds < 3600:
        return f"{seconds // 60} 分钟前"
    if seconds < 86400:
        return f"{seconds // 3600} 小时前"
    return f"{seconds // 86400} 天前"


def display_state(snapshot, following=False, selection=None):
    """Use reader/navigation results and explicit turn events, never data age."""
    if snapshot.error:
        return "读取失败", snapshot.error, AMBER
    if snapshot.loading:
        return "读取中", snapshot.message or "正在读取本地历史记录，已读取的统计可能尚不完整", MUTED
    if following and selection is not None and not selection.path:
        if selection.lookup == "index":
            return "索引累计", selection.message, AMBER
        if selection.lookup == "missing":
            return "缺少日志", selection.message, AMBER
        label = "等待统计" if selection.session_id else "等待会话"
        return label, selection.message, MUTED
    if snapshot.active:
        return "生成中", "本轮正在进行；用量和均速在调用结算后更新", GREEN
    if not snapshot.has_usage or not any(value is not None for usage in (snapshot.total, snapshot.last)
                                         for value in vars(usage).values()):
        return "等待统计", "日志尚无有效用量统计，等待模型调用结算", MUTED
    return "等待新的调用", "保留上次有效用量，等待新的调用", MUTED


def read_titles(root):
    titles = {}
    try:
        with (root.parent / "session_index.jsonl").open("rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - 1024 * 1024))
            if stream.tell():
                stream.readline()
            for line in stream:
                try:
                    item = json.loads(line)
                    if isinstance(item, dict) and item.get("id") and isinstance(item.get("thread_name"), str):
                        titles[str(item["id"])] = item["thread_name"]
                except (ValueError, UnicodeError, RecursionError):
                    continue
    except OSError:
        pass
    return titles


def recent_sessions(root, selected):
    """Bounded discovery; do not follow junctions or directory symlinks."""
    def directories(parent):
        try:
            return [p for p in parent.iterdir() if p.name.isdigit() and p.is_dir()
                    and not p.is_symlink() and not p.is_junction()]
        except OSError:
            return []

    days = []
    for year in directories(root):
        for month in directories(year):
            days.extend(directories(month))
    paths = []
    for day in sorted(days, reverse=True)[:30]:
        paths.extend(p for p in day.glob("rollout-*.jsonl") if not p.is_symlink())
    paths = sorted(set(paths), key=lambda p: p.name, reverse=True)[:100]
    if selected not in paths:
        paths.insert(0, selected)
    titles = read_titles(root)
    rows = []
    for path in paths:
        try:
            with path.open("rb") as stream:
                line = stream.readline(128 * 1024)
            record = json.loads(line)
            meta = record.get("payload", {})
            if record.get("type") != "session_meta" or not isinstance(meta, dict):
                continue
            source = meta.get("source")
            if isinstance(source, dict) and "subagent" in source:
                continue
            session_id = str(meta.get("id", ""))
            rows.append((path, titles.get(session_id) or Path(str(meta.get("cwd", ""))).name or "未命名会话",
                         timestamp_label(str(meta.get("timestamp", ""))), session_id))
        except (OSError, ValueError, UnicodeError, AttributeError):
            continue
    return rows


def enable_dpi():
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            pass


class MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT),
                ("work", wintypes.RECT), ("flags", wintypes.DWORD)]


def work_area(root, bounds=None):
    """Use the nearest monitor's usable desktop, including negative coordinates."""
    if os.name == "nt":
        if bounds is None:
            x, y = root.winfo_x(), root.winfo_y()
            bounds = (x, y, x + root.winfo_width(), y + root.winfo_height())
        user = ctypes.windll.user32
        user.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
        user.MonitorFromRect.restype = wintypes.HANDLE
        user.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
        rect = wintypes.RECT(*bounds)
        monitor = user.MonitorFromRect(ctypes.byref(rect), 2)  # MONITOR_DEFAULTTONEAREST
        info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
        if monitor and user.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return info.work.left, info.work.top, info.work.right, info.work.bottom
        rect = wintypes.RECT()
        if user.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):
            return rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


def clamp_position(x, y, width, height, area):
    left, top, right, bottom = area
    return (max(left, min(int(x), right - width)), max(top, min(int(y), bottom - height)))


def singleton():
    if os.name != "nt":
        return None, False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel.CreateMutexW(None, False, PANEL_MUTEX_NAME)
    exists = ctypes.get_last_error() == 183
    if exists:
        user = ctypes.windll.user32
        user.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user.FindWindowW.restype = wintypes.HWND
        window = user.FindWindowW(None, APP_TITLE)
        if window:
            user.ShowWindow(window, 5)
            user.SetForegroundWindow(window)
    return handle, exists


class UsagePanel:
    theme = THEMES[DEFAULT_THEME]
    WIDTH = 912
    BAR_HEIGHT = 56
    DETAIL_WIDTH = 604
    EXPANDED_HEIGHT = 322
    MORE_HEIGHT = 116
    MINI_WIDTH = 360
    MINI_HEIGHT = 34
    MIN_ZOOM = 0.8
    MAX_ZOOM = 2.0
    RESIZE_CURSORS = {"n": "size_ns", "s": "size_ns", "e": "size_we", "w": "size_we",
                      "nw": "size_nw_se", "se": "size_nw_se", "ne": "size_ne_sw", "sw": "size_ne_sw"}

    def __init__(self, root, config, state_dir, session_override=None, close_signal=None, commands=None):
        self.root = root
        self.close_signal = close_signal
        self.commands = commands
        self.hidden = False
        self.settings_error = ""
        self.settings_retry_at = 0
        self.save_notice = self.save_notice_job = None
        self.active_popup = None
        self.last_action = ""
        self.reader_health = {}
        self.health_lock = threading.Lock()
        self.read_cache = SessionReadCache()
        self.follow_generation = 0
        self.close_reason = ""
        self.config = config
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.publisher = StatusPublisher(self.state_dir / "status.json")
        self.invalid_settings = []
        self.settings_backup = None
        self.settings_unreadable = False
        self.saved = self.load_settings()
        self.follow_enabled = session_override is None and config.get("auto_follow", True)
        default_path = session_override or self.saved.get("session") or config["default_session"]
        self.path = Path(default_path)
        self.sessions_root = Path(config["sessions_root"])
        self.titles = {}
        self.title_stamp = None
        self.check_titles_at = 0
        self.title_queue = queue.SimpleQueue()
        self.rejected_paths = queue.SimpleQueue()
        self.mode = self.saved.get("mode", "total")
        if self.mode not in ("total", "last"):
            self.mode = "total"
        self.theme_id, self.icon = appearance_ids(self.saved.get("theme"), self.saved.get("icon"))
        self.theme = THEMES[self.theme_id]
        self.topmost = bool(self.saved.get("topmost", True))
        self.layout = "standard" if self.saved.get("layout") == "standard" else "mini"
        self.background_style = self.saved.get("background_style", "clear")
        if self.background_style not in ("clear", "glass", "solid"):
            self.background_style = "clear"
        opacity = self.saved.get("background_opacity", 55)
        self.background_opacity = max(40, min(80, round(opacity))) if type(opacity) in (int, float) and math.isfinite(opacity) else 55
        self.hover_deepen = self.saved.get("hover_deepen", True) is not False
        self.pointer_inside = False
        self.material_update_job = None
        self.expanded = False
        self.extra_details = False
        self.snapshot = Snapshot()
        self.stop = threading.Event()
        self.queue = queue.Queue(maxsize=2)
        self.follow_queue = queue.Queue(maxsize=2)
        self.follow_stop = threading.Event()
        self.follow_selection = Selection()
        self.worker = self.follow_worker = None
        self.reader_errors = {}
        self.reader_log_lock = threading.Lock()
        self.generation = 0
        self.closed = False
        self.tooltip = None
        self.tooltip_job = None
        self.hovered_tag = None
        self.hints = {}
        self.actions = {}
        self.bound_hints = set()
        self.bound_actions = set()
        self.button_fills = {}
        self.copy_until = 0
        self.copy_redacted = False
        self.scope_menu = None
        self.appearance_menus = {}
        self.context_popup = None
        self.menu_open = False
        self.pressed_action = None
        self.scope_variable = tk.StringVar(root, value=self.mode)
        self.theme_variable = tk.StringVar(root, value=self.theme_id)
        self.icon_variable = tk.StringVar(root, value=self.icon)
        self.layout_variable = tk.StringVar(root, value=self.layout)
        self.background_variable = tk.StringVar(root, value=self.background_style)
        self.opacity_variable = tk.IntVar(root, value=self.background_opacity)
        self.fonts = {}
        self.poll_job = None
        self.animation_job = None
        self.animation_start = time.monotonic()
        self.animation_enabled = True
        self.icon_images = IconImages(root)
        self.icon_image = None
        self.icon_frame = None
        self.material = None
        self.preferences = None
        self.preference_check = 0
        self.background = self.theme.background
        self.drag_origin = None
        self.resize_origin = None
        try:
            zoom = float(self.saved.get("zoom", 1.0))
        except (TypeError, ValueError):
            zoom = 1.0
        self.standard_zoom = max(self.MIN_ZOOM, min(zoom, self.MAX_ZOOM)) if math.isfinite(zoom) else 1.0
        mini_zoom = self.saved.get("mini_zoom", 1.0)
        self.mini_zoom = max(1.0, min(mini_zoom, self.MAX_ZOOM)) if type(mini_zoom) in (int, float) and math.isfinite(mini_zoom) else 1.0
        self.zoom = self.mini_zoom if self.layout == "mini" else self.standard_zoom
        root.withdraw()
        root.title(APP_TITLE)
        root.configure(bg=TRANSPARENT)
        root.overrideredirect(True)
        root.attributes("-topmost", self.topmost)
        if os.name == "nt":
            root.attributes("-transparentcolor", TRANSPARENT)
        self.dpi_scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        self.scale = self.dpi_scale * self.zoom
        self.canvas = tk.Canvas(root, bg=TRANSPARENT, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        left, top, right, bottom = work_area(root)
        width, height = self.px(self.view_width), self.px(self.view_height)
        x = int(self.saved.get("x", right - width - self.px(24)))
        y = int(self.saved.get("y", bottom - height - self.px(24)))
        self.compact_position = (x, y)
        self.last_work_area = None
        self.place_window(x, y)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda _e: self.set_expanded(False))
        self.canvas.bind("<ButtonPress-1>", self.drag_start)
        self.canvas.bind("<B1-Motion>", self.drag_motion)
        self.canvas.bind("<ButtonRelease-1>", self.drag_end)
        self.canvas.bind("<Motion>", self.pointer_motion)
        self.canvas.bind("<Button-3>", self.context_menu)
        self.canvas.bind("<Enter>", lambda _e: self.set_pointer_inside(True))
        self.canvas.bind("<Leave>", lambda _e: self.set_pointer_inside(False))
        self.render()
        root.deiconify()
        root.update_idletasks()
        self.material = WindowMaterial(root)
        self.refresh_visual_settings()
        if self.follow_enabled:
            self.snapshot = Snapshot(loading=False, message=self.follow_selection.message)
            self.start_follow_reader()
        else:
            self.start_reader()
        self.render()
        self.poll_job = root.after(100, self.tick)
        self.animation_job = root.after(100, self.animate_icon)

    def px(self, value):
        return int(round(value * self.scale))

    @property
    def mini(self):
        return getattr(self, "layout", "standard") == "mini" and not self.expanded

    @property
    def view_width(self):
        if self.expanded:
            return self.DETAIL_WIDTH
        return self.MINI_WIDTH if self.mini else self.WIDTH

    @property
    def view_height(self):
        if self.expanded:
            return self.EXPANDED_HEIGHT + (self.MORE_HEIGHT if self.extra_details else 0)
        return self.MINI_HEIGHT if self.mini else self.BAR_HEIGHT

    @property
    def minimum_zoom(self):
        return 1.0 if getattr(self, "layout", "standard") == "mini" else self.MIN_ZOOM

    def limited_scale(self, scale, area):
        left, top, right, bottom = area
        # Mini users need not reserve the entire standard bar's width.
        width = self.DETAIL_WIDTH if self.layout == "mini" else self.WIDTH
        height = max(self.EXPANDED_HEIGHT, self.view_height)
        maximum = min(self.dpi_scale * self.MAX_ZOOM,
                      (right - left) / width, (bottom - top) / height)
        minimum = min(self.dpi_scale * self.minimum_zoom, maximum)
        return max(minimum, min(scale, maximum))

    def place_window(self, x, y, scale=None, area=None):
        height = self.view_height
        if area is None:
            area = work_area(self.root, (int(x), int(y), int(x) + self.px(self.view_width), int(y) + self.px(height)))
        if scale is None:
            scale = self.dpi_scale * self.zoom if area != self.last_work_area else self.scale
        scale = self.limited_scale(scale, area)
        scaled = not math.isclose(scale, self.scale)
        if scaled:
            self.scale = scale
            self.fonts.clear()
        width, height = self.px(self.view_width), self.px(height)
        x, y = clamp_position(x, y, width, height, area)
        target = (x, y, width, height)
        current = (self.root.winfo_x(), self.root.winfo_y(), self.root.winfo_width(), self.root.winfo_height())
        if target != current:
            self.root.geometry(f"{width}x{height}+{x}+{y}")
        if self.material:
            # Apply Tk's queued move before SetWindowRgn sends WM_WINDOWPOSCHANGED;
            # otherwise Windows can restore the pre-expansion bottom-edge position.
            self.root.update_idletasks()
            self.material.resize(width, height, max(4, self.px(10)))
        self.last_work_area = area
        anchor = self.compact_position if self.expanded else (x, y)
        compact_width, compact_height = (self.MINI_WIDTH, self.MINI_HEIGHT) if self.layout == "mini" else (self.WIDTH, self.BAR_HEIGHT)
        self.compact_position = clamp_position(*anchor, self.px(compact_width), self.px(compact_height), area)
        return target != current or scaled

    def ensure_visible(self):
        if self.drag_origin or self.resize_origin or not self.root.winfo_ismapped():
            return
        if self.place_window(self.root.winfo_x(), self.root.winfo_y()):
            self.render()
            self.save_settings()

    def resize_edge(self, x, y):
        width, height = self.px(self.view_width), self.px(self.view_height)
        margin, corner = max(4, self.px(5)), max(8, self.px(10))
        if not (0 <= x <= width and 0 <= y <= height):
            return ""
        horizontal = "w" if x <= corner else "e" if x >= width - corner else ""
        vertical = "n" if y <= corner else "s" if y >= height - corner else ""
        if horizontal and vertical:
            return vertical + horizontal
        if x <= margin:
            return "w"
        if x >= width - margin:
            return "e"
        if y <= margin:
            return "n"
        if y >= height - margin:
            return "s"
        return ""

    def pointer_motion(self, event):
        edge = self.resize_origin[0] if self.resize_origin else self.resize_edge(event.x, event.y)
        if edge:
            self.hide_tooltip()
            self.canvas.configure(cursor=self.RESIZE_CURSORS[edge])
        elif self.drag_origin:
            self.canvas.configure(cursor="fleur")
        else:
            self.canvas.configure(cursor="hand2" if "button" in self.canvas.gettags("current") else "")

    def reset_size(self):
        self.zoom = 1.0
        self.place_window(self.root.winfo_x(), self.root.winfo_y(), self.dpi_scale)
        self.render()
        self.save_settings()

    def font(self, size=12, bold=False, mono=False):
        key = (size, bold, mono)
        if key not in self.fonts:
            # Keep type legible at minimum zoom; only an undersized work area can
            # lower the DPI floor so the complete panel still remains reachable.
            floor_dpi = min(self.dpi_scale, self.scale / self.minimum_zoom)
            pixels = max(self.px(size), round((16 if size >= 15 else 12) * floor_dpi))
            self.fonts[key] = tkfont.Font(root=self.root, family="Consolas" if mono else "Microsoft YaHei UI",
                                          size=-pixels, weight="bold" if bold else "normal")
        return self.fonts[key]

    def text(self, x, y, value, color=None, size=12, anchor="w", bold=False, mono=False, tags=()):
        return self.canvas.create_text(self.px(x), self.px(y), text=value, fill=color or self.theme.text,
                                       font=self.font(size, bold, mono), anchor=anchor, tags=tags)

    def line(self, x1, y1, x2, y2, color=None, width=1, tags=()):
        return self.canvas.create_line(self.px(x1), self.px(y1), self.px(x2), self.px(y2),
                                       fill=color or self.theme.border, width=self.px(width), tags=tags)

    def rounded(self, x1, y1, x2, y2, radius, fill, outline="", tags=()):
        coords = [x1+radius,y1, x2-radius,y1, x2,y1, x2,y1+radius,
                  x2,y2-radius, x2,y2, x2-radius,y2, x1+radius,y2,
                  x1,y2, x1,y2-radius, x1,y1+radius, x1,y1]
        return self.canvas.create_polygon([self.px(v) for v in coords], smooth=True,
                                          splinesteps=24, fill=fill, outline=outline, tags=tags)

    def ellipsis(self, value, width, size=12, bold=False):
        font = self.font(size, bold)
        value = " ".join(value.splitlines())
        pixels = self.px(width)
        if font.measure(value) <= pixels:
            return value
        # Tk measures the whole string on every call. Long titles used to
        # require hundreds of measurements for every expanded redraw.
        low, high = 0, len(value)
        while low < high:
            mid = (low + high + 1) // 2
            if font.measure(value[:mid] + "…") <= pixels:
                low = mid
            else:
                high = mid - 1
        return value[:low] + "…"

    @property
    def scope_label(self):
        if self.mode == "total" and self.snapshot.source == "index":
            return "索引累计"
        return "会话累计" if self.mode == "total" else "最近调用"

    @property
    def current_usage(self):
        return self.snapshot.total if self.mode == "total" else self.snapshot.last

    @property
    def usage_timestamp(self):
        s = self.snapshot
        if self.mode == "last":
            return s.last_timestamp or (s.timestamp if s.last.total_tokens is not None else "")
        return s.timestamp

    def state(self):
        state, reason, color = display_state(self.snapshot, self.follow_enabled, self.follow_selection)
        return state, reason, {AMBER: self.theme.warning, MUTED: self.theme.muted,
                              GREEN: self.theme.success}[color]

    def session_name(self):
        return self.titles.get(self.snapshot.session_id) or (
            "当前 Codex 会话（索引暂无名称）" if self.snapshot.session_id else "尚未识别聊天名称")

    def follow_hint(self):
        method = ("跟随方式：自动识别最近活动的 Codex 主窗口，随切换聊天更新"
                  if self.follow_enabled else f"固定会话：读取指定日志\n{self.path}")
        if self.follow_enabled:
            method += f"\n实际监听窗口：{self.follow_selection.window_id or '尚未识别'}"
        state, reason, _ = self.state()
        return f"{method}\n当前聊天：{self.session_name()}\n会话 ID：{self.snapshot.session_id or '—'}\n{state}：{reason}"

    def usage_hint(self):
        usage = self.current_usage
        state, reason, _ = self.state()
        if self.snapshot.source == "index":
            return ("索引累计（非实时）\n" + reason + "\n会话累计 " +
                    exact(self.snapshot.total.total_tokens) + " tokens\n最近调用、分项和计时暂不可用")
        if self.snapshot.total_pending:
            reason = "调用已结算，累计待更新\n" + reason
        return (f"统计范围：{self.scope_label}（同时影响用量和缓存命中率）\n"
                f"输入 {exact(usage.input_tokens)} + 输出 {exact(usage.output_tokens)} = {exact(usage.total_tokens)} tokens\n"
                "K = 1,000，M = 1,000,000，B = 1,000,000,000\n"
                "横条极大数值使用科学计数法（e+ 表示 10 的幂），精确数值见明细或复制统计\n"
                "会话累计用量不代表当前上下文占用；缓存已包含在输入中\n"
                f"{state}：{reason}\n— 表示该范围的统计字段缺失，不能视为 0")

    def cache_hint(self):
        usage = self.current_usage
        reason = ("— 表示输入为 0、计数缺失或缓存计数超出输入，无法计算比例"
                  if usage.cache_rate is None else f"缓存命中率：{usage.cache_rate:.2f}%")
        return (f"统计范围：{self.scope_label}\n已缓存 {exact(usage.cached_input_tokens)} ÷ 输入 {exact(usage.input_tokens)} tokens\n"
                f"{reason}\n缓存命中率不是费用节省比例\n{self.state()[1]}")

    def speed_hint(self):
        sample = self.snapshot.speed
        detail = ("等待本轮调用结算及完整生成时间，旧日志可能缺少计时记录"
                  if sample.tokens_per_second is None else
                  f"输出 {exact(sample.output_tokens)} tokens ÷ {sample.duration_ms / 1000:.3f} 秒")
        if sample.warning and sample.tokens_per_second is not None:
            detail += f"\n{sample.warning}，请谨慎参考"
        return ("速度始终表示本轮最近一次已结算调用的平均生成速度，不随统计范围切换\n" + detail +
                "\n包含推理和工具参数输出。按本地可见的生成时段估算，工具并发或计时缺失会影响结果。")

    def turn_hint(self):
        s = self.snapshot
        source = {"calls": "按本轮已去重的调用相加", "turn_token_usage": "取日志中的本轮累计"}.get(
            s.turn_source, "等待有效的本轮结算记录")
        return (f"本轮用量 {exact(s.turn.total_tokens)} tokens\n"
                f"输入 {exact(s.turn.input_tokens)}（缓存 {exact(s.turn.cached_input_tokens)}）"
                f" + 输出 {exact(s.turn.output_tokens)}（推理 {exact(s.turn.reasoning_output_tokens)}）\n"
                f"{source}，新一轮开始后重置。结束或中止后保留本轮结果。\n"
                f"本轮记录时间 {timestamp_label(s.turn_timestamp)}")

    def context_hint(self):
        s = self.snapshot
        return (f"上下文占用估算 {exact(s.context_used)} / {exact(s.context_limit)} tokens\n"
                "取最近一次上下文快照的总量和模型窗口。压缩后以新快照为准。\n"
                "生成、工具执行或等待结算时可能滞后。缺少窗口或用量时不计算比例。\n"
                f"快照时间 {timestamp_label(s.context_timestamp)}")

    def compaction_hint(self):
        s = self.snapshot
        return (f"本轮压缩 {exact(s.turn_compactions)} 次，当前会话 {exact(s.compactions)} 次\n"
                "按当前日志中完整写入的 compacted 记录计数。上下文占用下降本身不计次。\n"
                "历史日志不全时，次数只覆盖本地可读取的部分。")

    def method_hint(self):
        interval = max(0.25, float(self.config.get("refresh_ms", 1000)) / 1000)
        return ("用量和缓存命中率使用所选统计范围；最近调用指一次模型调用\n"
                "总用量 = 输入 + 输出；已缓存、未缓存组成输入，其中推理属于输出\n"
                "缓存命中率 = 已缓存 ÷ 输入；会话累计用量不代表当前上下文占用\n" + self.speed_hint() +
                f"\n每 {interval:g} 秒检查本地用量日志，通常在调用结算后更新；新一轮开始清空上一轮速度\n"
                "数据时间对应最近一次用量统计记录时间，不是面板刷新时间；空闲时保留上次数据")

    def call_summary(self):
        sample = self.snapshot.speed
        duration = "—" if sample.tokens_per_second is None else f"{sample.duration_ms / 1000:.2f} 秒"
        warning = f" · {sample.warning}" if sample.warning else ""
        output = self.snapshot.last.output_tokens if sample.output_tokens is None else sample.output_tokens
        recent = self.snapshot.median_rate
        reference = f" · 本轮近 {len(self.snapshot.recent_rates)} 次有效均速中位数 ≈{recent:.1f} tok/s" if recent is not None else ""
        return f"最近调用：{speed_label(sample)} tok/s · 输出 {exact(output)} · 耗时 {duration}{warning}{reference}"

    def hint(self, tag, help_text):
        self.hints[tag] = help_text
        # Tk keeps Python callbacks alive after delete("all"). Bind each tag
        # once and dispatch through the current render's help and action maps.
        if tag not in self.bound_hints:
            self.canvas.tag_bind(tag, "<Enter>", lambda e: self.hover(e, tag, tag in self.actions))
            self.canvas.tag_bind(tag, "<Leave>", self.hide_tooltip)
            self.bound_hints.add(tag)

    def action(self, tag, callback, help_text):
        # A press-time redraw removes Canvas's current item before drag_start runs.
        # Activate on release so a bottom-edge expansion cannot become a drag anchor.
        self.actions[tag] = callback
        if tag not in self.bound_actions:
            self.canvas.tag_bind(tag, "<ButtonPress-1>", lambda e: self.press_action(tag, e))
            self.canvas.tag_bind(tag, "<ButtonRelease-1>", lambda _e: self.release_action(tag))
            self.bound_actions.add(tag)
        self.hint(tag, help_text)

    def press_action(self, tag, event):
        self.pressed_action = None if self.resize_edge(event.x, event.y) else tag

    def release_action(self, tag):
        pressed, self.pressed_action = self.pressed_action, None
        if pressed == tag and tag in self.actions and not self.drag_origin and not self.resize_origin:
            self.actions[tag]()

    def hitbox(self, x1, x2, tag, y1=8, y2=48, selected=False):
        fill = self.theme.selected if selected else self.background
        self.button_fills[tag] = fill
        self.rounded(x1, y1, x2, y2, 6, fill, tags=("button", tag, tag + "_bg"))

    def number(self, right, y, value, width, color=None, size=13, bold=False, tags=()):
        # Keep exact, right-aligned digits even for large cumulative counts and DPI scaling.
        minimum = 15 if size >= 15 else 12
        while size > minimum and self.font(size, bold, True).measure(value) > self.px(width):
            size -= 1
        return self.text(right, y, value, color, size, anchor="e", bold=bold, mono=True, tags=tags)

    def metric_label(self, label, raw, width, prefix=""):
        if raw is not None and self.font(15, True, True).measure(label) > self.px(width):
            return prefix + f"{raw:.0e}"
        return label

    def render(self):
        if self.hidden:
            return
        self.hide_tooltip()
        self.hints.clear()
        self.actions.clear()
        self.button_fills.clear()
        c = self.canvas
        c.delete("all")
        height = self.view_height
        self.rounded(1, 1, self.view_width-1, height-1, 10 if self.mini else 12, self.background, self.theme.border)
        self.line(14, 2, self.view_width-14, 2, self.theme.border)
        if self.mini:
            self.draw_mini()
            self.finish_render(height)
            return
        if self.expanded:
            self.draw_details(self.current_usage)
            self.finish_render(height)
            return
        usage, rate = self.current_usage, self.current_usage.cache_rate
        state, reason, state_color = self.state()
        self.draw_icon()
        self.hint("state", f"{state}：{reason}\n图标：{ICONS[self.icon]} · 主题：{self.theme.name}"
                  "\n动效只表示任务状态，不表示实时生成速度")
        self.line(62, 17, 62, 39)
        self.draw_speed()
        self.hitbox(264, 375, "scope")
        self.text(276, 28, self.scope_label, self.theme.text, 12, tags=("button", "scope"))
        self.line(357, 26, 361, 30, self.theme.muted, tags=("button", "scope"))
        self.line(361, 30, 365, 26, self.theme.muted, tags=("button", "scope"))
        self.action("scope", self.open_scope_menu, "选择会话累计或最近调用：影响用量及缓存命中率，均速保持本轮最近已结算调用口径")
        total_label = self.metric_label(compact(usage.total_tokens), usage.total_tokens, 104)
        self.number(488, 28, total_label, 104, self.theme.accent, 20, True, ("tokens", "compact_total"))
        self.text(500, 29, "tok", self.theme.muted, 12, tags=("tokens",))
        self.hint("tokens", self.usage_hint)
        self.line(536, 17, 536, 39)
        self.text(550, 27, "缓存命中", self.theme.muted, 12, tags=("cache",))
        self.text(680, 27, "—" if rate is None else f"{rate:.1f}%", self.theme.success, 18, anchor="e", bold=True, mono=True, tags=("cache", "cache_rate"))
        self.line(550, 41, 680, 41, self.theme.border, 2, ("cache",))
        if rate is not None and rate > 0:
            self.line(550, 41, 550 + 130 * rate / 100, 41, self.theme.success, 2, ("cache",))
        self.hint("cache", self.cache_hint)
        self.line(694, 17, 694, 39)
        following = bool(self.follow_selection.path)
        badge = ("跟随中" if following else state) if self.follow_enabled else "固定会话"
        self.rounded(704, 11, 782, 45, 6, self.theme.surface, tags=("follow",))
        self.text(743, 28, badge, self.theme.accent if following or not self.follow_enabled else self.theme.muted,
                  12, anchor="center", tags=("follow",))
        self.hint("follow", self.follow_hint)
        self.draw_window_controls(805, 28)
        self.finish_render(height)

    def draw_window_controls(self, x, y):
        self.hitbox(x-15, x+15, "pin", y-15, y+15, selected=self.topmost)
        pin_color = self.theme.accent if self.topmost else self.theme.muted
        for x1, y1, x2, y2 in ((-5, -7, 5, -7), (-3, -7, -3, -1), (3, -7, 3, -1),
                               (-5, 0, 5, 0), (0, 0, 0, 7)):
            self.line(x+x1, y+y1, x+x2, y+y2, pin_color, 1, ("button", "pin"))
        self.action("pin", self.toggle_topmost, "置顶已开启，点击取消" if self.topmost else "点击保持面板置顶")
        self.hitbox(x+19, x+61, "details", y-15, y+15)
        self.text(x+40, y, "收起" if self.expanded else "明细", self.theme.text, 12, anchor="center", tags=("button", "details"))
        self.action("details", lambda: self.set_expanded(not self.expanded), "展开或收起精确用量；Esc 可收起")
        self.hitbox(x+65, x+95, "close", y-15, y+15)
        self.line(x+76, y-4, x+84, y+4, self.theme.muted, tags=("button", "close"))
        self.line(x+84, y-4, x+76, y+4, self.theme.muted, tags=("button", "close"))
        self.action("close", self.close, "关闭统计面板")

    def finish_render(self, height):
        self.line(self.view_width - 8, height - 3, self.view_width - 3, height - 8, self.theme.muted, tags=("resize_grip",))
        if self.resize_origin:
            self.canvas.configure(cursor=self.RESIZE_CURSORS[self.resize_origin[0]])
        if self.active_popup:
            # Tk may restack the layered panel while its canvas is redrawn.
            # Restore menu order after pending drawing, without taking focus.
            self.active_popup.schedule_restack()

    def draw_mini(self):
        self.canvas.create_image(self.px(4), self.px(6), anchor="nw", tags=("state", "status_icon"))
        self.icon_frame = None
        self.update_icon()
        self.hint("state", self.follow_hint)
        self.text(32, 17, "均速", self.theme.muted, 12, tags=("speed",))
        sample = self.snapshot.speed
        speed = self.metric_label(speed_label(sample), sample.tokens_per_second, 60, "≈")
        self.number(118, 17, speed, 60, self.theme.warning if sample.warning and sample.output_tokens is not None
                    else self.theme.accent, 16, True, ("speed", "speed_value"))
        self.text(122, 17, "tok/s", self.theme.muted, 11, tags=("speed",))
        self.hint("speed", self.speed_hint)
        self.line(159, 9, 159, 25)
        self.hitbox(163, 242, "scope", 4, 30)
        scope = ("索" if self.snapshot.source == "index" else "总") if self.mode == "total" else "次"
        self.text(167, 17, scope, self.theme.warning if scope == "索" or self.snapshot.total_pending
                  else self.theme.muted, 12, tags=("button", "scope"))
        usage = self.current_usage
        label = self.metric_label(compact(usage.total_tokens), usage.total_tokens, 54)
        self.number(238, 17, label, 54, self.theme.accent, 14, True, ("button", "scope", "tokens", "compact_total"))
        self.action("scope", self.open_scope_menu, lambda: self.usage_hint() + "\n点击选择范围。总 = 会话累计，次 = 最近调用，索 = 索引累计")
        self.line(244, 9, 244, 25)
        self.text(249, 17, "缓", self.theme.muted, 12, tags=("cache",))
        rate = usage.cache_rate
        self.number(315, 17, "—" if rate is None else f"{rate:.1f}%", 51, self.theme.success, 14, True, ("cache", "cache_rate"))
        self.hint("cache", self.cache_hint)
        self.hitbox(323, 354, "more", 4, 30)
        self.text(338, 16, "⋯", self.theme.accent if self.topmost else self.theme.muted, 18, anchor="center", tags=("button", "more"))
        self.action("more", self.context_menu, "明细、置顶、布局与背景设置；也可右键打开菜单")

    def draw_speed(self):
        self.text(76, 28, "均速", self.theme.muted, 12, tags=("speed",))
        speed = self.snapshot.speed
        speed_text = self.metric_label(speed_label(speed), speed.tokens_per_second, 78, "≈")
        self.number(190, 28, speed_text, 78, self.theme.warning if speed.warning and speed.output_tokens is not None
                    else self.theme.accent, 18, True, ("speed", "speed_value"))
        self.text(200, 29, "tok/s", self.theme.muted, 12, tags=("speed",))
        self.line(256, 17, 256, 39)
        self.hint("speed", self.speed_hint)

    def draw_icon(self):
        self.rounded(8, 7, 54, 49, 7, self.background, tags=("state",))
        self.canvas.create_image(self.px(8), self.px(6), anchor="nw",
                                 tags=("state", "status_icon"))
        self.icon_frame = None
        self.update_icon()

    def update_icon(self):
        if self.active_popup:
            self.active_popup.schedule_restack()
        factor = .5 if self.mini else .6 if self.expanded else 1
        frame = frame_for(self.icon, self.scale * factor, self.state()[0],
                          time.monotonic() - self.animation_start, self.theme, self.animation_enabled)
        if frame == self.icon_frame:
            return
        self.icon_image = self.icon_images.get(frame)
        self.canvas.itemconfigure("status_icon", image=self.icon_image)
        self.icon_frame = frame

    def animate_icon(self):
        self.animation_job = None
        if self.closed:
            return
        try:
            if not self.hidden:
                self.update_icon()
        except Exception as exc:
            self.report_reader_error("状态图标绘制", exc)
        finally:
            if not self.closed:
                delay = 1000 if self.hidden or not self.animation_enabled else 65 if self.state()[0] == "生成中" else 100
                self.animation_job = self.root.after(delay, self.animate_icon)

    def refresh_visual_settings(self, force=False):
        now = time.monotonic()
        if (not force and now < self.preference_check) or not self.material:
            return
        self.preference_check = now + 5
        preferences = visual_preferences()
        if not force and preferences == self.preferences:
            return
        self.preferences = preferences
        self.animation_enabled = preferences[1]
        # The current GDI/acrylic composition adds its tint to foreground pixels;
        # a pale tint washes out dark ink. Use opaque light surfaces for legibility.
        opacity = 90 if self.expanded or (self.hover_deepen and (self.pointer_inside or self.menu_open)) else self.background_opacity
        self.material.apply(preferences[0] and self.theme.glass and self.background_style != "solid", self.theme.background,
                            self.background_style, opacity if self.background_style == "clear" else 85)
        if not self.theme.glass:
            self.material.reason = f"{self.theme.name}使用实色背景，确保深色文字清晰"
        self.background = "#000000" if self.material.enabled else self.theme.background
        canvas_background = "#000000" if self.material.enabled else TRANSPARENT
        if os.name == "nt" and not self.material.enabled:
            self.root.attributes("-transparentcolor", TRANSPARENT)
        self.root.configure(bg=canvas_background)
        self.canvas.configure(bg=canvas_background)
        self.material.resize(self.px(self.view_width), self.px(self.view_height), self.px(10))
        self.render()

    def set_pointer_inside(self, inside):
        self.pointer_inside = inside
        if self.material_update_job is not None:
            self.root.after_cancel(self.material_update_job)
        self.material_update_job = self.root.after(100, self.update_hover_material)

    def update_hover_material(self):
        self.material_update_job = None
        if not self.closed and self.background_style == "clear" and self.hover_deepen:
            self.refresh_visual_settings(force=True)

    def set_layout(self, layout):
        if layout not in ("mini", "standard") or layout == self.layout:
            return
        if self.layout == "mini":
            self.mini_zoom = self.zoom
        else:
            self.standard_zoom = self.zoom
        self.layout = layout
        self.zoom = self.mini_zoom if layout == "mini" else self.standard_zoom
        self.fonts.clear()
        self.place_window(*self.compact_position, scale=self.dpi_scale * self.zoom)
        self.render()
        self.save_settings()

    def set_background(self, style=None, opacity=None, deepen=None):
        if style in ("clear", "glass", "solid"):
            self.background_style = style
        if opacity is not None:
            self.background_opacity = max(40, min(80, round(opacity)))
        if deepen is not None:
            self.hover_deepen = bool(deepen)
        self.refresh_visual_settings(force=True)
        self.save_settings()

    def draw_round_metrics(self):
        s, theme = self.snapshot, self.theme
        self.rounded(16, 60, 588, 172, 10, theme.surface)
        for x in (204, 428):
            self.line(x, 74, x, 158, theme.border)
        for left, right, title, tag, hint in (
                (17, 203, "本轮用量", "turn", self.turn_hint),
                (205, 427, "上下文占用 · 估算", "context", self.context_hint),
                (429, 587, "压缩次数", "compactions", self.compaction_hint)):
            self.rounded(left, 66, right, 166, 5, theme.surface, tags=(tag,))
            self.text(left + 15, 82, title, theme.muted, 12, tags=(tag,))
            self.hint(tag, hint)

        amount = exact(s.turn.total_tokens)
        if self.font(22, True, True).measure(amount) > self.px(158):
            amount = self.metric_label(compact(s.turn.total_tokens), s.turn.total_tokens, 150)
        self.text(32, 112, amount, theme.text, 22 if len(amount) <= 11 else 15,
                  bold=True, mono=True, tags=("turn", "turn_value"))
        inputs = compact(s.turn.input_tokens)
        outputs = compact(s.turn.output_tokens)
        breakdown = f"入 {inputs}    出 {outputs}"
        if self.font(12).measure(breakdown) > self.px(158):
            breakdown = "入 {}   出 {}".format(*(self.metric_label(compact(v), v, 52) for v in
                                                (s.turn.input_tokens, s.turn.output_tokens)))
        self.text(32, 143, self.ellipsis(breakdown, 158), theme.muted, tags=("turn", "turn_split"))

        percent = s.context_percent
        color = theme.muted if percent is None else theme.warning if percent >= 90 else theme.success
        ratio = "—" if percent is None else f"{percent:.1f}%"
        if self.font(22, True, True).measure(ratio) > self.px(190):
            ratio = f"{percent:.1e}%"
        self.text(220, 112, ratio, color, 22, bold=True, mono=True, tags=("context", "context_percent"))
        self.line(220, 135, 412, 135, theme.border, 4, ("context", "context_track"))
        if percent:
            self.line(220, 135, 220 + 192 * min(percent, 100) / 100, 135, color, 4, ("context", "context_bar"))
        amounts = f"{exact(s.context_used)} / {exact(s.context_limit)}"
        if self.font(12, False, True).measure(amounts) > self.px(192):
            amounts = " / ".join(self.metric_label(compact(v), v, 76) for v in (s.context_used, s.context_limit))
        self.text(220, 152, amounts, theme.muted, 12, mono=True, tags=("context", "context_value"))

        current, session = exact(s.turn_compactions), exact(s.compactions)
        size = 22
        while size > 13 and self.font(size, True, True).measure(f"{current}/{session}") > self.px(115):
            size -= 1
        if self.font(size, True, True).measure(f"{current}/{session}") > self.px(115):
            current, session = (self.metric_label(compact(v), v, 45) for v in (s.turn_compactions, s.compactions))
        x = 444
        for value, tag in ((current, "turn_compactions"), ("/", "divider"), (session, "session_compactions")):
            self.text(x, 112, value, theme.muted if tag == "divider" else theme.text, size, bold=True, mono=True,
                      tags=("compactions", tag))
            x += self.font(size, True, True).measure(value) / self.scale + 10
        self.text(444, 143, "本轮 / 会话", theme.muted, tags=("compactions",))

    def draw_detail_pair(self, x, y, right, label, value, tag):
        amount = exact(value)
        # At 80% zoom, a fully grouped 64-bit count may leave too little
        # room for a four-character caption. Keep the exact count visible.
        space = self.px(right-x-5) - self.font(12, False, True).measure(amount)
        if tag == "reasoning" and self.font(13).measure(label) > space:
            label = "推理"
        self.text(x, y, label, self.theme.muted, 13, tags=(tag,))
        self.number(right, y, amount, right-x-self.font(13).measure(label)/self.scale-8,
                    self.theme.text, 14, False, (tag, tag + "_value"))
        self.hint(tag, self.usage_hint)

    def draw_details(self, usage):
        theme, s = self.theme, self.snapshot
        state, reason, color = self.state()
        self.canvas.create_image(self.px(14), self.px(10), anchor="nw", tags=("state", "status_icon"))
        self.icon_frame = None
        self.update_icon()
        self.hint("state", self.follow_hint)
        self.text(49, 23, self.ellipsis(self.session_name(), 312, 14, True), theme.text, 14,
                  bold=True, tags=("session", "session_title"))
        self.hint("session", self.follow_hint)
        dot = 478 - self.font(12).measure(state) / self.scale - 10
        self.canvas.create_oval(self.px(dot-3), self.px(20), self.px(dot+3), self.px(26),
                                fill=color, outline="", tags=("state",))
        self.text(478, 23, state, color, anchor="e", tags=("detail_state",))
        self.hint("detail_state", self.follow_hint)
        self.draw_window_controls(502, 23)
        self.line(12, 46, 592, 46)
        self.draw_round_metrics()

        self.hitbox(10, 101, "scope", 183, 215)
        self.text(17, 199, self.scope_label, theme.warning if s.source == "index" else theme.muted,
                  13, tags=("button", "scope", "usage_scope"))
        self.line(81, 197, 86, 202, theme.muted, tags=("button", "scope"))
        self.line(86, 202, 91, 197, theme.muted, tags=("button", "scope"))
        self.action("scope", self.open_scope_menu, self.usage_hint)
        total = exact(usage.total_tokens)
        size = 19
        while size > 12 and self.font(size, True, True).measure(total) > self.px(242):
            size -= 1
        self.text(108, 199, total, theme.text, size, bold=True, mono=True, tags=("total", "total_value"))
        unit = 118 + self.font(size, True, True).measure(total) / self.scale
        if s.source == "index":
            self.text(unit, 199, "非实时", theme.warning, tags=("total",))
        elif s.total_pending:
            self.text(unit, 199, "快照待更新", theme.warning, tags=("total", "pending"))
        else:
            self.text(unit, 199, "tokens", theme.muted, tags=("total",))
        self.hint("total", lambda: self.usage_hint() + "\n" + self.data_time_text())
        rate = usage.cache_rate
        self.text(451, 199, "缓存命中", theme.muted, tags=("cache",))
        self.number(586, 199, "—" if rate is None else f"{rate:.1f}%", 67,
                    theme.success, 14, True, ("cache", "cache_rate"))
        self.hint("cache", self.cache_hint)
        self.draw_detail_pair(17, 230, 289, "输入", usage.input_tokens, "input")
        self.draw_detail_pair(17, 256, 289, "已缓存", usage.cached_input_tokens, "cached")
        self.draw_detail_pair(316, 230, 587, "输出", usage.output_tokens, "output")
        self.draw_detail_pair(316, 256, 587, "其中推理", usage.reasoning_output_tokens, "reasoning")

        self.line(12, 278, 592, 278)
        self.text(17, 300, "均速", theme.muted, tags=("speed",))
        speed = self.metric_label(speed_label(s.speed), s.speed.tokens_per_second, 74, "≈")
        ink = theme.warning if s.speed.warning and s.speed.output_tokens is not None else theme.accent
        self.text(53, 300, speed, ink, 14, bold=True, mono=True, tags=("speed", "speed_value"))
        rate_end = 59 + self.font(14, True, True).measure(speed) / self.scale
        self.text(rate_end, 300, "tok/s", theme.muted, tags=("speed",))
        self.hint("speed", self.speed_hint)
        self.line(177, 294, 177, 306)
        if state in ("等待会话", "读取中", "等待统计", "读取失败", "索引累计", "缺少日志"):
            self.text(191, 300, self.ellipsis(reason, 228), color, tags=("reason",))
            self.hint("reason", reason)
        else:
            rate = s.median_rate
            label = f"近 {len(s.recent_rates)} 次中位数" if rate is not None else "本轮中位数"
            value = "—" if rate is None else self.metric_label(f"≈{rate:.1f}", rate, 69, "≈")
            self.text(191, 300, label, theme.muted, tags=("median",))
            self.text(191 + self.font().measure(label)/self.scale + 9, 300, value + " tok/s",
                      theme.text, 13, bold=True, mono=True, tags=("median", "median_value"))
            self.hint("median", lambda: self.call_summary() + "\n取本轮最近 3～5 个有效样本的中位数。"
                      "缺少计时、计时过短或工具并行等异常样本不参与计算。")
        self.hitbox(429, 523, "copy", 285, 315)
        self.text(476, 300, "已复制" if self.copy_until and not self.copy_redacted else "复制统计", theme.accent,
                  anchor="center", tags=("button", "copy", "copy_label"))
        self.action("copy", self.copy_stats, "复制当前范围的统计，包含聊天名称、标识和数据时间。分享时可在更多中复制脱敏统计。")
        self.hitbox(529, 591, "extra", 285, 315)
        self.text(559, 300, "收拢" if self.extra_details else "更多", theme.accent,
                  anchor="center", tags=("button", "extra"))
        self.action("extra", self.toggle_extra_details, "展开或收拢未缓存输入、调用耗时、数据时间与外观设置")
        if self.extra_details:
            self.draw_extra_details(usage)

    def draw_extra_details(self, usage):
        self.line(12, 321, 592, 321)
        self.draw_detail_pair(17, 344, 289, "未缓存", usage.uncached_input, "uncached")
        self.text(587, 344, self.data_time_text(), self.theme.muted, anchor="e", tags=("data_time",))
        self.hint("data_time", lambda: "累计时间 " + timestamp_label(self.snapshot.timestamp) +
                  "\n最近调用 " + timestamp_label(self.snapshot.last_timestamp) +
                  "\n显示所选统计范围的日志时间，空闲时保留上次记录")
        sample = self.snapshot.speed
        duration = "—" if sample.tokens_per_second is None else f"{sample.duration_ms / 1000:.2f} 秒"
        warning = f" · {sample.warning}" if sample.warning else ""
        summary = f"最近调用 · 输出 {exact(self.snapshot.last.output_tokens)} · 耗时 {duration}{warning}"
        self.text(17, 373, self.ellipsis(summary, 440), self.theme.warning if warning else self.theme.accent,
                  tags=("call_summary",))
        self.hint("call_summary", lambda: self.call_summary() + "\n" + self.speed_hint())
        self.text(587, 373, self.snapshot.session_id[:8] or "尚无 ID", self.theme.muted, anchor="e",
                  mono=True, tags=("session",))
        self.line(12, 390, 592, 390)
        self.text(17, 413, "统计口径 ⓘ", self.theme.muted, tags=("method",))
        self.hint("method", self.method_hint)
        for kind, x1, x2, label in (
                ("theme", 119, 284, f"主题：{self.theme.name}"),
                ("icon", 291, 460, f"图标：{ICONS[self.icon]}")):
            self.hitbox(x1, x2, kind, 398, 428)
            self.text(x1+7, 413, label, self.theme.text, tags=("button", kind, kind + "_label"))
            self.line(x2-20, 411, x2-16, 415, self.theme.muted, tags=("button", kind))
            self.line(x2-16, 415, x2-12, 411, self.theme.muted, tags=("button", kind))
            self.action(kind, lambda value=kind: self.open_appearance_menu(value),
                        "主题与图标可独立选择，切换立即生效并保存。也可从右键菜单选择。")
        self.hitbox(465, 593, "safe_copy", 398, 428)
        self.text(529, 413, "已脱敏复制" if self.copy_until and self.copy_redacted else "复制脱敏统计",
                  self.theme.accent, anchor="center", tags=("button", "safe_copy", "safe_copy_label"))
        self.action("safe_copy", lambda: self.copy_stats(redacted=True), "省略聊天名称、标识、路径及原始错误内容")

    def data_time_text(self):
        return "索引值 · 非实时" if self.snapshot.source == "index" else "数据时间：" + data_age(self.usage_timestamp)

    def refresh_transient(self):
        # Update only these items: idle clocks must not redraw hovered controls.
        if not self.hidden:
            self.refresh_visual_settings()
        if self.expanded and self.extra_details and not self.hidden:
            self.canvas.itemconfigure("data_time", text=self.data_time_text())
        if self.copy_until and time.monotonic() >= self.copy_until:
            self.copy_until = 0
            self.canvas.itemconfigure("copy_label", text="复制统计")
            self.canvas.itemconfigure("safe_copy_label", text="复制脱敏统计")
        if self.settings_error and time.monotonic() >= self.settings_retry_at:
            self.save_settings()

    def hover(self, event, tag, clickable=False):
        self.hide_tooltip()
        if self.menu_open or self.resize_origin or self.drag_origin:
            return
        self.hovered_tag = tag
        if clickable:
            self.canvas.itemconfigure(tag + "_bg", fill=self.theme.hover)
        self.canvas.configure(cursor="hand2" if clickable else "")
        def show():
            hint = self.hints.get(tag, "")
            self.show_tooltip(event.x_root, event.y_root, hint() if callable(hint) else hint)
        self.tooltip_job = self.root.after(450, show)

    def show_tooltip(self, x, y, text):
        self.tooltip_job = None
        tip = tk.Toplevel(self.root)
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        label = tk.Label(tip, text=text, bg=self.theme.surface, fg=self.theme.text, padx=12, pady=9,
                         justify="left", font=self.font(11), relief="solid", bd=1,
                         wraplength=min(self.px(560), work_area(self.root)[2] - work_area(self.root)[0] - 40))
        label.pack()
        tip.update_idletasks()
        left, top, right, bottom = work_area(self.root)
        tip.geometry(f"+{max(left, min(x, right-tip.winfo_reqwidth()-8))}+{max(top, min(y+20, bottom-tip.winfo_reqheight()-8))}")
        self.tooltip = tip

    def hide_tooltip(self, _event=None):
        if self.hovered_tag in self.button_fills:
            self.canvas.itemconfigure(self.hovered_tag + "_bg", fill=self.button_fills[self.hovered_tag])
        self.hovered_tag = None
        if self.tooltip_job:
            self.root.after_cancel(self.tooltip_job)
            self.tooltip_job = None
        if self.tooltip:
            self.tooltip.destroy()
            self.tooltip = None
        self.canvas.configure(cursor="")

    def refresh_titles(self):
        # Called by the active reader, never on the Tk thread.
        if time.monotonic() < self.check_titles_at:
            return
        self.check_titles_at = time.monotonic() + 1
        try:
            stat = (self.sessions_root.parent / "session_index.jsonl").stat()
        except OSError:
            return
        stamp = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
        if stamp != self.title_stamp:
            titles = read_titles(self.sessions_root)
            if titles:
                self.title_queue.put(titles)
                self.title_stamp = stamp

    def report_reader_error(self, name, error, generation=None, kind=""):
        # pythonw has no stderr: record background failures explicitly, with a rate limit.
        signature = (type(error).__name__, str(error))
        now = time.monotonic()
        with self.reader_log_lock:
            if generation is not None and (generation != self.generation or self.stop.is_set()):
                return
            key = name, generation
            previous = self.reader_errors.get(key)
            if previous and previous[0] == signature and now - previous[1] < 60:
                return
            self.reader_errors[key] = (signature, now, previous[2] if previous else now)
            try:
                with (self.state_dir / "panel-error.log").open("a", encoding="utf-8") as stream:
                    extra = f"（读取代次 {generation}）" if generation is not None else ""
                    stream.write(f"\n{datetime.now().astimezone().isoformat(timespec='seconds')} [{name}] 失败，自动重试{extra}\n")
                    if generation is not None:
                        stream.write(f"{kind or type(error).__name__} · {getattr(error, 'errno', None) or '数据读取异常'}\n")
                    else:
                        traceback.print_exception(type(error), error, error.__traceback__, file=stream)
            except OSError:
                pass

    def report_reader_recovered(self, name, generation=None, cancelled=False):
        with self.reader_log_lock:
            if generation is not None and not cancelled and (generation != self.generation or self.stop.is_set()):
                return
            previous = self.reader_errors.pop((name, generation), None)
            if previous is None:
                return
            try:
                with (self.state_dir / "panel-error.log").open("a", encoding="utf-8") as stream:
                    outcome = "已取消" if cancelled else "已恢复"
                    extra = f"（读取代次 {generation}，持续 {time.monotonic() - previous[2]:.1f} 秒）" if generation is not None else ""
                    stream.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} [{name}] {outcome}{extra}\n")
            except OSError:
                pass

    def ensure_readers(self):
        # A stopped worker is evidence of failure; old usage timestamps are not.
        if (self.follow_enabled and not self.follow_stop.is_set()
                and self.follow_worker is not None and not self.follow_worker.is_alive()):
            reason = "自动跟随线程意外停止，正在恢复"
            self.report_reader_error("自动跟随", RuntimeError(reason))
            while not self.follow_queue.empty():
                self.follow_queue.get_nowait()
            self.apply_follow_selection(Selection(error=reason))
            self.start_follow_reader()
            return True
        if (not self.stop.is_set() and self.worker is not None and not self.worker.is_alive()
                and (not self.follow_enabled or self.follow_selection.path)):
            reason = "用量读取线程意外停止，正在恢复"
            self.report_reader_error("读取线程", RuntimeError(reason))
            self.start_reader()
            self.snapshot.loading, self.snapshot.error = False, reason
            return True
        return False

    def reader_checked(self, name, error="", generation=None, **details):
        with self.health_lock:
            current = self.generation if name == "usage" else self.follow_generation
            if generation != current:
                return
            health = self.reader_health.setdefault(name, {})
            retries = health.get("retries", 0) + 1 if error else 0
            health.update(last_check=datetime.now().astimezone().isoformat(timespec="seconds"),
                          error=error, generation=generation, retries=retries, **details)
            if not error and not details.get("relocating"):
                health["last_success"] = health["last_check"]

    def restart_following(self):
        if not self.follow_enabled:
            raise ValueError("当前为固定会话模式，请使用“重新读取统计”")
        self.follow_stop.set()
        self.follow_stop = threading.Event()
        self.apply_follow_selection(Selection(loading=True, message="正在重新识别当前聊天"))
        self.start_follow_reader()
        self.render()

    def reload_usage(self):
        if self.follow_enabled and not self.follow_selection.path:
            raise ValueError("尚未识别本地会话，请先重新识别当前聊天")
        self.read_cache.invalidate(self.path)
        self.start_reader()
        self.render()

    def stop_reader(self):
        self.stop.set()
        self.report_reader_recovered("用量读取", self.generation, cancelled=True)
        self.generation += 1
        self.read_cache.activate(self.generation)
        with self.health_lock:
            self.reader_health["usage"] = {}

    def start_reader(self):
        self.stop_reader()
        self.stop = threading.Event()
        generation, stop, path = self.generation, self.stop, self.path
        session_id = self.follow_selection.session_id if self.follow_enabled else ""
        self.snapshot = Snapshot(session_id=session_id)
        interval = max(0.25, float(self.config.get("refresh_ms", 1000)) / 1000)

        def worker():
            tailer = None
            reused = False
            missing_since = None
            while not stop.is_set():
                try:
                    if not self.follow_enabled:
                        self.refresh_titles()
                    if tailer is None:
                        tailer, reused = self.read_cache.acquire(path, generation, LogTailer)
                    copy = Snapshot(**vars(tailer.poll()))
                    if stop.is_set() or generation != self.generation:
                        return
                    if session_id and copy.session_id and session_id.lower() != copy.session_id.lower():
                        self.read_cache.invalidate(path, generation)
                        self.rejected_paths.put((generation, session_id, path, tailer.identity, tailer.file_stamp))
                        copy = Snapshot(loading=False, error="日志会话标识与导航目标不一致，正在重新定位",
                                        error_kind="SessionMismatch")
                    elif copy.missing_file and session_id:
                        missing_since = missing_since or time.monotonic()
                        if time.monotonic() - missing_since < 1:
                            copy = Snapshot(loading=True, message="会话文件位置变化，正在重新定位", missing_file=True)
                        else:
                            copy = Snapshot(loading=False, error=copy.error, missing_file=True, error_kind=copy.error_kind)
                    elif copy.error:
                        copy = Snapshot(loading=False, error=copy.error, session_id=copy.session_id,
                                        missing_file=copy.missing_file, error_kind=copy.error_kind)
                    else:
                        missing_since = None
                        self.read_cache.store(path, generation, tailer)
                    self.reader_checked("usage", copy.error, generation, offset=tailer.offset,
                                        reused_checkpoint=reused, skipped=copy.skipped, oversized=copy.oversized,
                                        malformed=copy.malformed, pending_line=copy.pending_line,
                                        relocating=copy.missing_file)
                    if copy.error:
                        self.report_reader_error("用量读取", RuntimeError(copy.error), generation, copy.error_kind)
                    elif not copy.loading:
                        self.report_reader_recovered("用量读取", generation)
                        self.report_reader_recovered("读取线程")
                except Exception as exc:
                    if stop.is_set() or generation != self.generation:
                        return
                    self.report_reader_error("用量读取", exc, generation)
                    # A failed batch may have advanced its offset; replay from the start.
                    self.read_cache.invalidate(path, generation)
                    tailer = None
                    copy = Snapshot(loading=False, error=f"用量读取异常，正在重试：{type(exc).__name__}: {exc}")
                    self.reader_checked("usage", copy.error, generation)
                # Navigation already identifies the chat even if its log cannot be read yet.
                copy.session_id = copy.session_id or session_id
                try:
                    self.queue.put_nowait((generation, copy))
                except queue.Full:
                    try:
                        self.queue.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self.queue.put_nowait((generation, copy))
                    except queue.Full:
                        pass
                stop.wait(0.25 if copy.missing_file and copy.loading else max(1.0, interval)
                          if copy.error else 0.01 if copy.loading else interval)

        self.worker = threading.Thread(target=worker, daemon=True, name="CodexLogReader")
        self.worker.start()

    def start_follow_reader(self):
        self.follow_generation += 1
        generation, stop = self.follow_generation, self.follow_stop
        with self.health_lock:
            self.reader_health["follow"] = {}
        def worker():
            follower = None
            while not stop.is_set():
                try:
                    if follower is None:
                        follower = DesktopSessionFollower(self.config["desktop_logs_root"], self.sessions_root,
                                                          window_id=int(self.config.get("follow_window_id", 1)))
                    self.refresh_titles()
                    while not self.rejected_paths.empty():
                        usage_generation, *rejected = self.rejected_paths.get_nowait()
                        if usage_generation == self.generation:
                            follower.resolver.reject(*rejected)
                    selection = follower.poll()
                    if stop.is_set() or generation != self.follow_generation:
                        return
                    if selection.error and selection.lookup != "error":
                        self.report_reader_error("自动跟随", RuntimeError(selection.error))
                    else:
                        self.report_reader_recovered("自动跟随")
                except Exception as exc:
                    if stop.is_set() or generation != self.follow_generation:
                        return
                    self.report_reader_error("自动跟随", exc)
                    follower = None
                    selection = Selection(error=f"当前聊天识别失败，正在重试：{type(exc).__name__}: {exc}")
                self.reader_checked("follow", selection.error, generation, window_id=selection.window_id,
                                    desktop_pid=selection.desktop_pid,
                                    navigation_timestamp=selection.navigation_timestamp,
                                    lookup_attempts=getattr(getattr(follower, "resolver", None), "attempts", 0))
                try:
                    self.follow_queue.put_nowait((generation, selection))
                except queue.Full:
                    try:
                        self.follow_queue.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self.follow_queue.put_nowait((generation, selection))
                    except queue.Full:
                        pass
                stop.wait(1.0 if selection.error else 0.02 if selection.loading else 0.5)

        self.follow_worker = threading.Thread(target=worker, daemon=True, name="CodexCurrentChat")
        self.follow_worker.start()

    def apply_follow_selection(self, selection):
        if selection == self.follow_selection:
            return False
        previous = self.follow_selection
        self.follow_selection = selection
        old_window = (previous.desktop_pid, previous.window_id)
        new_window = (selection.desktop_pid, selection.window_id)
        lookup_changed = selection.lookup != previous.lookup and selection.lookup in ("missing", "error", "index")
        if old_window != new_window or lookup_changed:
            with self.reader_log_lock:
                try:
                    with (self.state_dir / "panel-follow.log").open("a", encoding="utf-8") as stream:
                        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
                        if old_window != new_window:
                            stream.write(f"{stamp} [自动跟随窗口] {old_window} -> {new_window} "
                                         f"{selection.window_reason or selection.message or selection.error}\n")
                        if lookup_changed:
                            stream.write(f"{stamp} [会话定位] {selection.lookup} {selection.error or selection.message}\n")
                except OSError:
                    pass
        if selection.path:
            if previous.path != selection.path or previous.session_id != selection.session_id:
                self.select_session(selection.path)
                self.snapshot.session_id = selection.session_id
        else:
            # Never present the previous chat's counters as the newly opened chat.
            self.stop_reader()
            self.snapshot = Snapshot(session_id=selection.session_id, loading=selection.loading,
                                     error=selection.error, message=selection.message,
                                     source=selection.lookup or "waiting", has_usage=selection.index_total is not None,
                                     total=Usage(total_tokens=selection.index_total))
        return True

    def publish_status(self):
        with self.health_lock:
            health = {name: dict(value) for name, value in self.reader_health.items()}
        s = self.snapshot
        data = {"running": not self.closed, "process_id": os.getpid(), "close_reason": self.close_reason,
                "hidden": self.hidden, "invalid_settings": self.invalid_settings,
                "reader_health": health, "read_cache": self.read_cache.summary(),
                "settings_error": self.settings_error, "last_action": self.last_action,
                "session_name": self.session_name(),
                "usage_log": str(self.path) if not self.follow_enabled or self.follow_selection.path else "",
                "usage_log_available": bool(not self.follow_enabled or self.follow_selection.path),
                "auto_follow": self.follow_enabled,
                "follow_window_id": self.follow_selection.window_id if self.follow_enabled else None,
                "follow_process_id": self.follow_selection.desktop_pid if self.follow_enabled else None,
                "follow_window_reason": self.follow_selection.window_reason if self.follow_enabled else "固定会话",
                "navigation_timestamp": self.follow_selection.navigation_timestamp if self.follow_enabled else "",
                "follow_reader_alive": bool(self.follow_worker and self.follow_worker.is_alive()),
                "usage_reader_alive": bool(self.worker and self.worker.is_alive()),
                "material": ("clear" if self.background_style == "clear" else "acrylic") if self.material and self.material.enabled else "solid",
                "material_reason": self.material.reason if self.material else "尚未初始化",
                "layout": self.layout, "topmost": self.topmost, "background_style": self.background_style,
                "background_opacity": self.background_opacity,
                "animation_enabled": self.animation_enabled,
                "theme": self.theme_id, "icon": self.icon,
                "session_id": self.snapshot.session_id, "mode": self.mode,
                "route": self.follow_selection.route if self.follow_enabled else "",
                "source_log": self.follow_selection.source_log if self.follow_enabled else "",
                "total_tokens": self.snapshot.total.total_tokens,
                "cached_input_tokens": self.snapshot.total.cached_input_tokens,
                "input_tokens": self.snapshot.total.input_tokens,
                "last_tokens": self.snapshot.last.total_tokens,
                "usage_source": s.source, "last_source": s.last_source, "last_timestamp": s.last_timestamp,
                "total_pending": s.total_pending, "turn_tokens": s.turn.total_tokens,
                "turn_source": s.turn_source, "turn_timestamp": s.turn_timestamp,
                "context_used": s.context_used, "context_limit": s.context_limit,
                "context_percent": s.context_percent, "context_timestamp": s.context_timestamp,
                "compactions": s.compactions, "turn_compactions": s.turn_compactions,
                "speed_warning": s.speed.warning, "tool_overlap_ms": s.speed.tool_overlap_ms,
                "median_tokens_per_second": s.median_rate, "median_samples": len(s.recent_rates),
                "cache_percent": self.snapshot.total.cache_rate,
                "tokens_per_second": self.snapshot.speed.tokens_per_second,
                "speed_output_tokens": self.snapshot.speed.output_tokens,
                "speed_duration_ms": self.snapshot.speed.duration_ms,
                "speed_timestamp": self.snapshot.speed.timestamp,
                "speed_turn_id": self.snapshot.speed.turn_id,
                "usage_timestamp": self.snapshot.timestamp,
                "error": self.snapshot.error, "loading": self.snapshot.loading,
                "display_state": self.state()[0], "state_reason": self.state()[1]}
        self.publisher.publish(data)

    def tick(self):
        if self.closed:
            return
        self.poll_job = None
        try:
            self.refresh_state()
            self.report_reader_recovered("界面刷新")
        except Exception as exc:
            self.report_reader_error("界面刷新", exc)
        finally:
            # An unexpected callback failure must not permanently cancel all future updates.
            if not self.closed:
                self.poll_job = self.root.after(150, self.tick)

    def refresh_state(self):
        if self.close_signal is not None and self.close_signal.pending():
            self.close(reason="codex_closed")
            return
        if self.commands:
            for command in self.commands.pending():
                self.handle_command(command)
        if not self.hidden:
            self.ensure_visible()
        changed = self.ensure_readers()
        while not self.title_queue.empty():
            before = self.session_name()
            self.titles = self.title_queue.get_nowait()
            changed = changed or before != self.session_name()
        latest_selection = None
        try:
            while True:
                generation, selection = self.follow_queue.get_nowait()
                if generation == self.follow_generation:
                    latest_selection = selection
        except queue.Empty:
            pass
        if latest_selection is not None:
            changed = self.apply_follow_selection(latest_selection) or changed
        try:
            while True:
                generation, snapshot = self.queue.get_nowait()
                if generation == self.generation and snapshot != self.snapshot:
                    self.snapshot = snapshot
                    changed = True
        except queue.Empty:
            pass
        if changed:
            self.render()
        self.refresh_transient()
        if self.active_popup:
            self.active_popup.schedule_restack()
        self.publish_status()

    def toggle_mode(self):
        self.set_mode("last" if self.mode == "total" else "total")

    def set_mode(self, mode):
        if mode not in ("total", "last"):
            return
        self.mode = mode
        self.scope_variable.set(mode)
        self.copy_until = 0
        self.hide_tooltip()
        self.render()
        self.save_settings()

    def open_scope_menu(self):
        self.hide_tooltip()
        if self.scope_menu is not None:
            self.scope_menu.destroy()
        menu = self.scope_menu = self.new_menu()
        self.scope_variable.set(self.mode)
        for mode, label in (("total", "会话累计"), ("last", "最近调用")):
            menu.add_radiobutton(label=label, value=mode, variable=self.scope_variable,
                                 command=lambda value=mode: self.set_mode(value))
        x, y = (163, 34) if self.mini else (12, 218) if self.expanded else (264, 48)
        self.popup_menu(menu, self.canvas.winfo_rootx() + self.px(x), self.canvas.winfo_rooty() + self.px(y))

    def new_menu(self, parent=None):
        return tk.Menu(parent or self.root, tearoff=False, bg=self.theme.surface, fg=self.theme.text,
                       activebackground=self.theme.hover, activeforeground=self.theme.text,
                       disabledforeground=self.theme.muted, selectcolor=self.theme.accent, font=self.font(12))

    def appearance_menu(self, kind, parent=None):
        menu = self.new_menu(parent)
        if kind == "theme":
            variable, selected, setter = self.theme_variable, self.theme_id, self.set_theme
            options = [(key, value.name) for key, value in THEMES.items()]
        else:
            variable, selected, setter = self.icon_variable, self.icon, self.set_icon
            options = ICONS.items()
            menu.icon_keys = tuple(ICONS)
        variable.set(selected)
        for value, label in options:
            menu.add_radiobutton(label=label, value=value, variable=variable,
                                 command=lambda selected=value: setter(selected))
        return menu

    def open_appearance_menu(self, kind):
        self.hide_tooltip()
        previous = self.appearance_menus.get(kind)
        if previous is not None:
            previous.destroy()
        menu = self.appearance_menus[kind] = self.appearance_menu(kind)
        x = 122 if kind == "theme" else 296
        self.popup_menu(menu, self.canvas.winfo_rootx() + self.px(x),
                        self.canvas.winfo_rooty() + self.px(self.view_height-8))

    def set_theme(self, theme_id):
        if theme_id not in THEMES or theme_id == self.theme_id:
            return
        self.hide_tooltip()
        self.theme_id, self.theme = theme_id, THEMES[theme_id]
        self.theme_variable.set(theme_id)
        self.refresh_visual_settings(force=True)
        self.save_settings()
        self.publish_status()

    def set_icon(self, icon):
        if icon not in ICONS or icon == self.icon:
            return
        self.hide_tooltip()
        self.icon = icon
        self.icon_variable.set(icon)
        self.animation_start = time.monotonic()
        self.render()
        self.save_settings()
        self.publish_status()

    def popup_menu(self, menu, x, y):
        self.menu_open = True
        self.hide_tooltip()
        self.refresh_visual_settings(force=True)
        try:
            self.active_popup = ThemedMenu(self.root, menu, self.theme, self.font(12), self.scale, work_area(self.root))
            self.active_popup.show(x, y)
        finally:
            self.active_popup = None
            self.menu_open = False
            if not self.closed:
                self.hide_tooltip()
                self.refresh_visual_settings(force=True)

    def toggle_topmost(self):
        self.topmost = not self.topmost
        self.hide_tooltip()
        result = reveal_window(self.root, self.topmost)
        self.last_action = ("置顶已开启" if self.topmost else "置顶已取消") + (
            "" if result["visible"] and result["unobscured"] else "；窗口仍被遮挡，可从托盘找回")
        self.render()
        self.save_settings()

    def set_expanded(self, expanded):
        if expanded == self.expanded:
            return
        self.root.update_idletasks()
        if expanded:
            self.compact_position = (self.root.winfo_x(), self.root.winfo_y())
        area = work_area(self.root)
        self.expanded = expanded
        self.extra_details = False
        x, y = self.compact_position
        # Collapse always returns to the saved compact anchor, never the expanded bottom edge.
        self.place_window(x, y, scale=self.dpi_scale * self.zoom, area=area)
        self.hide_tooltip()
        self.refresh_visual_settings(force=True)

    def toggle_extra_details(self):
        if not self.expanded:
            return
        self.extra_details = not self.extra_details
        self.place_window(*self.compact_position, scale=self.dpi_scale * self.zoom, area=work_area(self.root))
        self.render()

    def drag_start(self, event):
        self.root.update_idletasks()
        edge = self.resize_edge(event.x, event.y)
        if edge:
            self.pressed_action = None
            self.drag_origin = None
            self.hide_tooltip()
            self.resize_origin = (edge, event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y(), self.scale)
            self.canvas.grab_set()
            self.canvas.configure(cursor=self.RESIZE_CURSORS[edge])
            return
        if "button" in self.canvas.gettags("current"):
            self.drag_origin = None
            return
        self.pressed_action = None
        self.hide_tooltip()
        self.drag_origin = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y())
        self.canvas.grab_set()
        self.canvas.configure(cursor="fleur")

    def drag_motion(self, event):
        if self.resize_origin:
            edge, sx, sy, x, y, original = self.resize_origin
            height = self.view_height
            dx, dy = event.x_root - sx, event.y_root - sy
            vx = -self.view_width if "w" in edge else self.view_width if "e" in edge else 0
            vy = -height if "n" in edge else height if "s" in edge else 0
            area = work_area(self.root)
            scale = self.limited_scale(original + (dx * vx + dy * vy) / (vx * vx + vy * vy), area)
            dw, dh = round(self.view_width * original) - round(self.view_width * scale), round(height * original) - round(height * scale)
            x += dw if "w" in edge else dw // 2 if not vx else 0
            y += dh if "n" in edge else dh // 2 if not vy else 0
            self.zoom = max(self.minimum_zoom, min(scale / self.dpi_scale, self.MAX_ZOOM))
            if self.place_window(x, y, scale, area):
                self.render()
        elif self.drag_origin:
            sx, sy, x, y = self.drag_origin
            # The pointer selects the destination monitor, allowing bounded cross-screen moves.
            area = work_area(self.root, (event.x_root, event.y_root, event.x_root + 1, event.y_root + 1))
            old_scale = self.scale
            self.place_window(x + event.x_root - sx, y + event.y_root - sy, area=area)
            if self.scale != old_scale:
                self.render()

    def drag_end(self, _event):
        self.pressed_action = None
        if self.drag_origin or self.resize_origin:
            moved = self.drag_origin is not None
            self.drag_origin = None
            self.resize_origin = None
            self.canvas.grab_release()
            self.root.update_idletasks()
            if moved or not self.expanded:
                self.compact_position = (self.root.winfo_x(), self.root.winfo_y())
            self.ensure_visible()
            self.save_settings()
            self.canvas.configure(cursor="")

    def context_menu(self, event=None):
        self.hide_tooltip()
        if self.context_popup is not None:
            self.context_popup.destroy()
        menu = self.context_popup = self.new_menu()
        menu.add_command(label="展开明细" if not self.expanded else "收起明细", command=lambda: self.set_expanded(not self.expanded))
        menu.add_command(label="切换到最近调用" if self.mode == "total" else "切换到会话累计", command=self.toggle_mode)
        menu.add_cascade(label=f"主题：{self.theme.name}", menu=self.appearance_menu("theme", menu))
        menu.add_cascade(label=f"图标：{ICONS[self.icon]}", menu=self.appearance_menu("icon", menu))
        menu.add_command(label="自动跟随当前聊天" if self.follow_enabled else "跟踪指定日志", state="disabled")
        menu.add_command(label="取消置顶" if self.topmost else "保持置顶", command=self.toggle_topmost)
        menu.add_command(label="恢复默认大小", command=self.reset_size)
        layout_menu = self.new_menu(menu)
        layout_var = self.layout_variable
        layout_var.set(self.layout)
        for value, label in (("mini", "迷你横条"), ("standard", "标准横条")):
            layout_menu.add_radiobutton(label=label, value=value, variable=layout_var, command=lambda selected=value: self.set_layout(selected))
        menu.add_cascade(label="布局：" + ("迷你横条" if self.layout == "mini" else "标准横条"), menu=layout_menu)
        material_menu = self.new_menu(menu)
        material_var = self.background_variable
        material_var.set(self.background_style)
        names = {"clear": "清透半透明", "glass": "毛玻璃", "solid": "实色"}
        for value, label in names.items():
            material_menu.add_radiobutton(label=label, value=value, variable=material_var, command=lambda selected=value: self.set_background(style=selected))
        fallback = "（当前实色）" if self.background_style != "solid" and self.material and not self.material.enabled else ""
        menu.add_cascade(label="背景：" + names[self.background_style] + fallback, menu=material_menu)
        opacity_menu = self.new_menu(menu)
        opacity_var = self.opacity_variable
        opacity_var.set(self.background_opacity)
        for opacity in range(40, 81, 5):
            opacity_menu.add_radiobutton(label=f"{opacity}%" + ("（更透）" if opacity == 40 else "（更实）" if opacity == 80 else ""),
                                        value=opacity, variable=opacity_var, command=lambda value=opacity: self.set_background(opacity=value))
        menu.add_cascade(label=f"背景不透明度：{self.background_opacity}%", menu=opacity_menu,
                         state="normal" if self.background_style == "clear" and self.theme.glass else "disabled")
        menu.add_command(label="悬停加深背景：" + ("开启" if self.hover_deepen else "关闭"),
                         command=lambda: self.set_background(deepen=not self.hover_deepen))
        menu.add_command(label="复制当前统计", command=self.copy_stats)
        menu.add_command(label="复制脱敏统计", command=lambda: self.copy_stats(redacted=True))
        menu.add_command(label="运行状态与诊断…", command=self.open_diagnostics)
        if self.settings_error:
            menu.add_command(label="设置未保存：立即重试", command=self.save_settings)
        menu.add_command(label="启动设置…", command=self.open_launcher)
        menu.add_separator()
        menu.add_command(label="退出", command=self.close)
        x, y = (event.x_root, event.y_root) if event is not None else (self.root.winfo_x() + self.px(self.view_width - 32), self.root.winfo_y() + self.px(self.view_height))
        self.popup_menu(menu, x, y)

    def open_launcher(self):
        import subprocess
        subprocess.Popen(app_command("--settings"), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.CREATE_NO_WINDOW)

    def open_diagnostics(self):
        import subprocess
        subprocess.Popen(app_command("--diagnostics"), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.CREATE_NO_WINDOW)

    def handle_command(self, command):
        labels = {"show": "显示面板", "hide": "隐藏面板", "recenter": "找回面板",
                  "rediscover": "重新识别聊天", "reload": "重新读取统计", "retry_save": "重试保存设置"}
        try:
            if command in ("show", "hide", "recenter"):
                if self.active_popup:
                    self.active_popup.dismiss()
                self.hide_tooltip()
                self.hide_save_notice()
                if command == "hide":
                    self.hidden = True
                    self.root.withdraw()
                else:
                    was_hidden = self.hidden
                    self.hidden = False
                    if was_hidden:
                        self.render()
                    self.root.deiconify()
                    self.root.update_idletasks()
                    if command == "recenter":
                        x, y = self.root.winfo_pointerxy()
                        area = work_area(self.root, (x, y, x+1, y+1))
                        left, top, right, bottom = area
                        x = left + (right-left-self.px(self.view_width)) // 2
                        y = top + (bottom-top-self.px(self.view_height)) // 2
                        self.compact_position = (x, y)
                        self.place_window(x, y, area=area)
                        self.render()
                        self.save_settings()
                    self.ensure_visible()
                    result = reveal_window(self.root, self.topmost)
                    if not result["visible"] or not result["unobscured"]:
                        self.last_action = labels[command] + "：窗口仍被遮挡，系统未允许前置；请从托盘重试"
                        self.publish_status()
                        return
            elif command == "rediscover":
                self.restart_following()
            elif command == "reload":
                self.reload_usage()
            elif command == "retry_save":
                if not self.save_settings():
                    raise OSError(self.settings_error)
            else:
                raise ValueError("未知操作")
            self.last_action = labels[command] + ("：已开始" if command in ("reload", "rediscover") else "：已完成")
        except Exception as exc:
            self.last_action = labels.get(command, command) + "：" + str(exc)
            self.report_reader_error("面板操作", exc)
        self.publish_status()

    def stats_text(self, redacted=False):
        s = self.snapshot
        usage = self.current_usage
        rate = "—" if usage.cache_rate is None else f"{usage.cache_rate:.2f}%"
        state, reason, _ = self.state()
        header = (f"状态：{state}" if redacted else
                  f"聊天：{self.session_name()}\n会话 ID：{s.session_id or '—'}\n状态：{state}（{reason}）")
        ratio = "—" if s.context_percent is None else f"{s.context_percent:.1f}%"
        total_label = "索引累计（非实时）" if s.source == "index" and self.mode == "total" else "总用量（输入 + 输出）"
        note = "最近调用已结算，累计待更新\n" if s.total_pending else ""
        if s.source == "index" and self.mode == "last":
            note = f"索引累计（非实时）：{exact(s.total.total_tokens)}，最近调用不可用\n"
        return (f"Codex 用量统计\n统计范围：{self.scope_label}\n"
                f"{header}\n{note}单位：tokens\n"
                f"输入总量：{exact(usage.input_tokens)}\n  已缓存：{exact(usage.cached_input_tokens)}\n"
                f"  未缓存：{exact(usage.uncached_input)}\n输出总量：{exact(usage.output_tokens)}\n"
                f"  其中推理：{exact(usage.reasoning_output_tokens)}\n{total_label}：{exact(usage.total_tokens)}\n"
                f"缓存命中率：{rate}（已缓存 ÷ 输入）\n{self.call_summary()}\n"
                f"本轮用量：{exact(s.turn.total_tokens)}（输入 {exact(s.turn.input_tokens)}，输出 {exact(s.turn.output_tokens)}）\n"
                f"上下文占用估算：{exact(s.context_used)} / {exact(s.context_limit)}（{ratio}）\n"
                f"压缩次数：本轮 {exact(s.turn_compactions)}，会话 {exact(s.compactions)}\n"
                "均速按本地可见的生成时段估算，包含推理和工具参数输出。并行工具或计时缺失会影响结果。\n"
                "会话累计用量不代表当前上下文占用。缓存属于输入，推理属于输出。— 表示缺少有效数据。\n"
                f"数据时间（用量统计记录，本地时区）：{timestamp_label(self.usage_timestamp)}\n"
                f"累计时间：{timestamp_label(s.timestamp)}\n最近调用时间：{timestamp_label(s.last_timestamp)}\n"
                f"本轮记录时间：{timestamp_label(s.turn_timestamp)}\n上下文快照时间：{timestamp_label(s.context_timestamp)}")

    def copy_stats(self, redacted=False):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.stats_text(redacted))
        self.copy_until = time.monotonic() + 1.8
        self.copy_redacted = redacted
        self.canvas.itemconfigure("copy_label", text="复制统计" if redacted else "已复制")
        self.canvas.itemconfigure("safe_copy_label", text="已脱敏复制" if redacted else "复制脱敏统计")

    def select_session(self, path):
        self.path = Path(path)
        self.start_reader()
        if not self.follow_enabled:
            self.render()
            self.save_settings()

    def load_settings(self):
        try:
            raw = (self.state_dir / "settings.json").read_bytes()
        except FileNotFoundError:
            return {}
        except OSError:
            self.settings_unreadable = True
            self.invalid_settings = ["文件读取失败"]
            return {}
        try:
            value = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeError, RecursionError):
            value = None
        if not isinstance(value, dict):
            self.invalid_settings = ["文件格式"]
            value = {}
        choices = {"layout": ("mini", "standard"), "mode": ("total", "last"),
                   "background_style": ("clear", "glass", "solid"), "theme": tuple(THEMES), "icon": tuple(ICONS)}
        limits = {"x": (-1000000, 1000000), "y": (-1000000, 1000000),
                  "zoom": (self.MIN_ZOOM, self.MAX_ZOOM), "mini_zoom": (1, self.MAX_ZOOM),
                  "background_opacity": (40, 80)}
        for key in (*choices, *limits, "session", "topmost", "hover_deepen"):
            if key not in value:
                continue
            item = value[key]
            if key in choices:
                valid = isinstance(item, str) and item in choices[key]
            elif key in limits:
                low, high = limits[key]
                valid = type(item) in (int, float) and low <= item <= high
            elif key == "session":
                valid = isinstance(item, str) and "\0" not in item
            else:
                valid = isinstance(item, bool)
            if not valid:
                del value[key]
                self.invalid_settings.append(key)
        if self.invalid_settings:
            # Never replace damaged preferences before retaining their exact bytes.
            self.settings_backup = raw
        return value

    def save_settings(self):
        if self.closed:
            return False
        if not self.expanded:
            self.root.update_idletasks()
            self.compact_position = (self.root.winfo_x(), self.root.winfo_y())
        x, y = self.compact_position
        if self.layout == "mini":
            self.mini_zoom = self.zoom
        else:
            self.standard_zoom = self.zoom
        value = {"mode": self.mode, "topmost": self.topmost,
                 "x": x, "y": y, "theme": self.theme_id, "icon": self.icon,
                 "layout": self.layout, "background_style": self.background_style,
                 "background_opacity": self.background_opacity, "hover_deepen": self.hover_deepen}
        if not self.follow_enabled:
            value["session"] = str(self.path)
        if not math.isclose(self.standard_zoom, 1.0):
            value["zoom"] = round(self.standard_zoom, 6)
        if not math.isclose(self.mini_zoom, 1.0):
            value["mini_zoom"] = round(self.mini_zoom, 6)
        temporary = self.state_dir / "settings.tmp"
        try:
            if self.settings_unreadable:
                raise OSError("启动时原设置无法读取，已保留原文件，请检查权限后重启面板")
            if self.settings_backup is not None:
                if (self.state_dir / "settings.json").read_bytes() != self.settings_backup:
                    raise OSError("原设置已被其他程序修改，已保留原文件，请重新加载面板")
                backup = self.state_dir / datetime.now().strftime("settings-invalid-%Y%m%d-%H%M%S-%f.json")
                with backup.open("xb") as stream:
                    stream.write(self.settings_backup)
                self.settings_backup = None
            if value == self.saved and not self.settings_error:
                return True
            temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.state_dir / "settings.json")
            self.saved = value
        except OSError as exc:
            message = f"{type(exc).__name__}：{exc}"
            changed = message != self.settings_error
            self.settings_error = message
            self.settings_retry_at = time.monotonic() + 5
            self.report_reader_error("设置保存", exc)
            if changed:
                self.show_save_notice()
            return False
        self.settings_error = ""
        self.settings_retry_at = 0
        self.hide_save_notice()
        self.report_reader_recovered("设置保存")
        return True

    def hide_save_notice(self):
        if self.save_notice_job is not None:
            self.root.after_cancel(self.save_notice_job)
            self.save_notice_job = None
        if self.save_notice is not None:
            self.save_notice.destroy()
            self.save_notice = None

    def show_save_notice(self):
        self.hide_save_notice()
        if self.hidden:
            return
        tip = self.save_notice = tk.Toplevel(self.root)
        tip.withdraw()
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        tip.configure(bg=self.theme.border)
        label = tk.Label(tip, text="设置未保存，将自动重试\n当前外观仍生效；重启可能恢复旧设置。\n点击重试，或从右键菜单打开运行状态查看原因。",
                         bg=self.theme.surface, fg=self.theme.warning, font=self.font(12),
                         justify="left", wraplength=self.px(380), padx=self.px(12), pady=self.px(10))
        label.pack(padx=1, pady=1)
        label.bind("<Button-1>", lambda _e: self.save_settings())
        tip.update_idletasks()
        width, height = tip.winfo_reqwidth(), tip.winfo_reqheight()
        area = work_area(self.root)
        x, y = self.root.winfo_x(), self.root.winfo_y() - height - self.px(6)
        if y < area[1]:
            y = self.root.winfo_y() + self.root.winfo_height() + self.px(6)
        x, y = clamp_position(x, y, width, height, area)
        tip.geometry(f"+{x}+{y}")
        tip.deiconify()
        self.save_notice_job = self.root.after(8000, self.hide_save_notice)

    def close(self, reason="user"):
        if self.closed:
            return
        self.save_settings()
        self.close_reason = reason
        self.closed = True
        self.stop_reader()
        self.follow_stop.set()
        self.publish_status()
        if self.poll_job:
            self.root.after_cancel(self.poll_job)
        if self.animation_job:
            self.root.after_cancel(self.animation_job)
            self.animation_job = None
        if self.material_update_job is not None:
            self.root.after_cancel(self.material_update_job)
            self.material_update_job = None
        self.hide_tooltip()
        self.hide_save_notice()
        self.icon_images.clear()
        self.icon_image = None
        self.root.destroy()


def main(argv=None):
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--session", help="Path to a Codex rollout JSONL")
    parser.add_argument("--state-dir")
    parser.add_argument("--data-dir", help=argparse.SUPPRESS)
    parser.add_argument("--snapshot", action="store_true", help="Read usage once without opening a window")
    args = parser.parse_args(argv)
    config = load_config()
    state_dir = Path(args.state_dir or config["state_dir"])
    if args.snapshot:
        snapshot = read_snapshot(args.session or config["default_session"])
        result = asdict(snapshot)
        result["total_cache_percent"] = snapshot.total.cache_rate
        result["last_cache_percent"] = snapshot.last.cache_rate
        result["context_percent"] = snapshot.context_percent
        result["tokens_per_second"] = snapshot.speed.tokens_per_second
        result["speed_warning"] = snapshot.speed.warning
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if snapshot.error else 0
    enable_dpi()
    mutex, exists = singleton()
    kernel = ctypes.windll.kernel32
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    if exists:
        if mutex:
            kernel.CloseHandle(mutex)
        return 0
    root = tk.Tk()

    def report_exception(exc_type, exc_value, exc_traceback):
        state_dir.mkdir(parents=True, exist_ok=True)
        with (state_dir / "panel-error.log").open("a", encoding="utf-8") as stream:
            traceback.print_exception(exc_type, exc_value, exc_traceback, file=stream)
        messagebox.showerror(APP_TITLE, "面板遇到错误，详细信息已写入工作目录的 panel-error.log。", parent=root)

    root.report_callback_exception = report_exception
    from panel_control import PanelCommands
    close_signal = commands = None
    try:
        close_signal = PanelCloseSignal()
        commands = PanelCommands()
        UsagePanel(root, config, state_dir, args.session, close_signal=close_signal, commands=commands)
        root.mainloop()
    finally:
        if close_signal is not None:
            close_signal.close()
        if commands is not None:
            commands.close()
        if mutex:
            kernel.CloseHandle(mutex)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
