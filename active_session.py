"""Follow the desktop's main-window route using local, read-only logs."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import unquote, urlsplit

from session_cache import file_rewritten


ROUTE_EVENT = "[electron-message-handler] IAB_LIFECYCLE received browser sidebar owner sync "
UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
LOG_NAME = re.compile(r"codex-desktop-" + UUID + r"-(\d+)-t0-i\d+-(\d+)-(\d+)\.log$")
ROUTE_FIELD = re.compile(r'\bownerRoutePath=("(?:\\.|[^"\\])*"|\S+)')
ROUTE_LINE = re.compile(r"^(\S+) info " + re.escape(ROUTE_EVENT) + r"(.*)$")
WINDOW_LINE = re.compile(r"^(\S+) (?:info|warning|error|debug) \[([^\]]+)\] (.*)$")
FIELD_START = re.compile(r"(?:^|\s)([A-Za-z][A-Za-z0-9_]*)=")


@dataclass(frozen=True)
class Selection:
    session_id: str = ""
    path: str = ""
    route: str = ""
    message: str = "正在识别当前聊天"
    source_log: str = ""
    loading: bool = False
    error: str = ""
    window_id: int | None = None
    desktop_pid: int | None = None
    navigation_timestamp: str = ""
    window_reason: str = ""
    lookup: str = ""
    index_total: int | None = None


def parse_route_event(line, window_id=1):
    """Only owner-sync navigation counts; background replies/resumes never do."""
    header = ROUTE_LINE.match(line)
    if header is None:
        return None
    fields = header[2]
    window = re.search(r"\bwindowId=(\d+)\b", fields)
    if window is None or int(window[1]) != window_id:
        return None
    match = ROUTE_FIELD.search(fields)
    if match is None:
        return None
    value = match[1]
    try:
        route = json.loads(value) if value.startswith('"') else value
        if route in ("null", "undefined"):
            route = ""
        timestamp = datetime.fromisoformat(header[1].replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return timestamp, str(route)


def log_fields(text):
    """Read top-level log fields without treating quoted/JSON payloads as metadata."""
    fields, end = {}, 0
    decoder = json.JSONDecoder()
    for match in FIELD_START.finditer(text):
        if match.start() < end:
            continue
        start = match.end()
        if text[start:start+1] in ('"', '{', '['):
            try:
                value, length = decoder.raw_decode(text[start:])
                end = start + length
            except ValueError:
                # A malformed structured value is not trustworthy window evidence.
                break
        else:
            end = text.find(" ", start)
            if end < 0:
                end = len(text)
            value = text[start:end].strip()
        fields[match[1]] = value
    return fields


def parse_window_event(line):
    header = WINDOW_LINE.match(line)
    if header is None or header[2] not in ("electron-message-handler", "window-manager", "browser-session-registry"):
        return None
    try:
        stamp = datetime.fromisoformat(header[1].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        component, body = header[2], header[3]
        fields = log_fields(body)
        changes = {}
        if component == "electron-message-handler" and body.startswith("IAB_LIFECYCLE received browser sidebar owner sync "):
            window = int(fields["windowId"])
            event = parse_route_event(line, window)
            if event is None:
                return None
            changes["route"] = event[1]
        elif component == "window-manager" and body.startswith(("window main frame finished load ", "window ready-to-show ")):
            window = int(fields["windowId"])
            changes.update(role=fields["appearance"], opened=True)
        elif component == "browser-session-registry" and body.startswith("IAB_LIFECYCLE removed browser session window "):
            window = int(fields["windowId"])
            changes["closed"] = True
        elif component == "electron-message-handler" and "rendererWindowAppearance" in fields:
            window = int(fields["rendererWindowId"])
            changes["role"] = fields["rendererWindowAppearance"]
            if fields.get("rendererWindowFocused") == "true" and fields.get("rendererWindowVisible") == "true":
                changes["focused"] = True
        else:
            return None
        if window < 1 or ("role" in changes and not isinstance(changes["role"], str)):
            return None
        return window, stamp, changes
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def classify_route(route):
    path = unquote(urlsplit(route).path)
    local = re.fullmatch(r"/local/(" + UUID + r")/?", path)
    if local:
        return local[1].lower(), ""
    if path.startswith("/remote/") or path.startswith("/remote-control/"):
        return "", "当前为远程会话，无法读取本地用量"
    if path.startswith("/local/"):
        return "", "等待新会话建立"
    if path.startswith(("/c/", "/chat/", "/chatgpt/", "/cloud/")):
        return "", "当前聊天没有可读取的本地用量"
    return "", "当前页面未打开本地 Codex 会话"


def desktop_pid_is_alive(pid):
    if os.name != "nt":
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                 ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        exit_code, size = wintypes.DWORD(), wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != 259:
            return False
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return False
        executable = buffer.value.lower()
        return (Path(executable).name in ("chatgpt.exe", "codex.exe")
                and "\\app\\" in executable and "codex" in executable)
    finally:
        kernel.CloseHandle(handle)


def foreground_pid():
    if os.name != "nt":
        return None
    user = ctypes.windll.user32
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    process = wintypes.DWORD()
    window = user.GetForegroundWindow()
    if window:
        user.GetWindowThreadProcessId(window, ctypes.byref(process))
    return process.value or None


def main_window_pid():
    if os.name != "nt":
        return None
    # Reuse the watcher's visible main-window check. Import lazily because the
    # watcher also uses desktop_pid_is_alive from this module.
    from codex_autostart import codex_window
    window = codex_window()
    return window[0] if window else None


def numeric_directories(parent):
    try:
        return [p for p in parent.iterdir() if p.name.isdigit() and p.is_dir()
                and not p.is_symlink() and not p.is_junction()]
    except OSError:
        return []


def dated_directories(root, limit=None):
    days = []
    for year in sorted(numeric_directories(root), reverse=True):
        for month in sorted(numeric_directories(year), reverse=True):
            days.extend(sorted(numeric_directories(month), reverse=True))
            if limit and len(days) >= limit:
                return days[:limit]
    return days


class RouteLog:
    def __init__(self, path, window_id):
        self.path, self.window_id = path, window_id
        self.offset, self.pending, self.identity = 0, b"", None
        self.latest = None
        self.windows = {}
        self.file_stamp = None
        self.verify_at = 0
        self.prefix = self.boundary = b""
        self.discarding = False

    def poll(self):
        try:
            with self.path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                identity = (stat.st_dev, stat.st_ino)
                now = time.monotonic()
                if (stat.st_size < self.offset or (self.identity is not None and identity != self.identity)
                        or file_rewritten(stream, stat, self.file_stamp, self.offset, self.prefix, self.boundary,
                                          now >= self.verify_at)):
                    self.__init__(self.path, self.window_id)
                if now >= self.verify_at:
                    self.verify_at = now + 15
                self.identity = identity
                self.file_stamp = (stat.st_size, stat.st_mtime_ns)
                if self.offset == stat.st_size:
                    return self.latest, False, ""
                stream.seek(self.offset)
                chunk = stream.read(min(stat.st_size - self.offset, 4 * 1024 * 1024))
                if self.offset < 512:
                    self.prefix = (self.prefix + chunk[:512])[:512]
                self.boundary = (self.boundary + chunk[-512:])[-512:]
                self.offset = stream.tell()
                if self.discarding:
                    _, newline, chunk = chunk.partition(b"\n")
                    self.discarding = not newline
                lines = (self.pending + chunk).split(b"\n")
                self.pending = lines.pop()
                # Desktop log lines are bounded; avoid retaining huge unrelated output.
                if len(self.pending) > 2 * 1024 * 1024:
                    self.pending = b""
                    self.discarding = True
                for raw in lines:
                    if not any(marker in raw for marker in (b"owner sync ", b"rendererWindowAppearance=",
                                                           b"[window-manager]", b"removed browser session window ")):
                        continue
                    event = parse_window_event(raw.decode("utf-8", "replace"))
                    if event is None:
                        continue
                    window, stamp, changes = event
                    facts = self.windows.setdefault(window, {})
                    for key, value in changes.items():
                        if key not in facts or stamp >= facts[key][0]:
                            facts[key] = (stamp, value)
                    if window == self.window_id and "route" in changes and (self.latest is None or stamp >= self.latest[0]):
                        self.latest = (stamp, changes["route"])
                return self.latest, self.offset < stat.st_size, ""
        except OSError as exc:
            return self.latest, False, f"导航日志读取失败：{exc.strerror or type(exc).__name__}"


class SessionResolver:
    def __init__(self, sessions_root):
        self.root = Path(sessions_root)
        self.cache = {}
        self.rejected = {}
        self.lookup, self.error, self.index_total = "", "", None
        self.missing_id, self.next_lookup, self.attempts = "", 0, 0
        self.missing_path = None

    def retry(self):
        self.missing_id, self.next_lookup, self.attempts = "", 0, 0
        self.missing_path = None

    def reject(self, session_id, path, identity, stamp):
        self.cache.pop(session_id, None)
        self.rejected[session_id] = (Path(path), identity, stamp)
        self.retry()

    def available(self, session_id, path):
        try:
            stat = path.stat()
            if self.rejected.get(session_id) == (path, (stat.st_dev, stat.st_ino),
                                                  (stat.st_size, stat.st_mtime_ns)):
                self.error = "日志会话标识与导航目标不一致，正在重新定位"
                return False
            if path.is_file():
                self.cache[session_id] = path
                self.rejected.pop(session_id, None)
                self.error, self.lookup, self.index_total = "", "log", None
                self.retry()
                return True
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            self.error = f"无法访问会话文件（{type(exc).__name__}）"
        return False

    def resolve(self, session_id):
        cached = self.cache.get(session_id)
        if cached and session_id not in self.rejected and cached.is_file():
            self.error, self.lookup, self.index_total = "", "log", None
            self.retry()
            return str(cached)
        now = time.monotonic()
        if self.missing_id != session_id:
            self.retry()
        elif now < self.next_lookup:
            if self.missing_path and self.available(session_id, self.missing_path):
                return str(self.cache[session_id])
            return ""
        self.error, self.lookup, self.index_total = "", "waiting", None
        self.missing_path = None
        databases = sorted(self.root.parent.glob("state_*.sqlite"),
                           key=lambda p: int(p.stem.split("_")[-1]) if p.stem.split("_")[-1].isdigit() else 0,
                           reverse=True)
        for database in databases[:1]:
            connection = None
            try:
                connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.15)
                connection.execute("PRAGMA query_only = ON")
                columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
                fields = [key if key in columns else "NULL" for key in ("tokens_used", "updated_at", "archived")]
                row = connection.execute("SELECT rollout_path, " + ", ".join(fields) +
                                         " FROM threads WHERE id = ?", (session_id,)).fetchone()
                if row and isinstance(row[0], str) and row[0]:
                    value = row[0]
                    if value.startswith("\\\\?\\"):
                        value = value[4:]
                    path = Path(value)
                    if self.available(session_id, path):
                        return str(path)
                    self.missing_path = path
                if row:
                    if type(row[1]) is int and row[1] > 0:
                        self.index_total, self.lookup = row[1], "index"
                    elif row[3] or (type(row[2]) is int and row[2] < time.time() - 86400):
                        self.lookup = "missing"
            except (sqlite3.Error, OSError) as exc:
                self.error = f"无法读取会话索引（{type(exc).__name__}）"
            finally:
                if connection:
                    connection.close()
        # UUIDv7 encodes creation time; use it to find older logs without a full scan.
        candidates = []
        try:
            created = datetime.fromtimestamp(int(session_id.replace("-", "")[:12], 16) / 1000, timezone.utc)
            candidates = [self.root / (created + timedelta(days=delta)).strftime("%Y/%m/%d") for delta in (0, -1, 1)]
        except (ValueError, OverflowError, OSError):
            pass
        candidates.extend(dated_directories(self.root, 3))
        candidates.append(self.root.parent / "archived_sessions")
        for directory in dict.fromkeys(candidates):
            if directory.is_symlink() or directory.is_junction():
                continue
            for path in directory.glob(f"rollout-*-{session_id}.jsonl"):
                if not path.is_symlink() and self.available(session_id, path):
                    return str(path)
        if session_id in self.rejected and not self.error:
            self.error = "日志会话标识与导航目标不一致，正在重新定位"
        if self.error:
            self.lookup, self.index_total = "error", None
        self.missing_id = session_id
        self.next_lookup = now + (0.5, 1, 2, 5, 10)[min(self.attempts, 4)]
        self.attempts += 1
        return ""


class DesktopSessionFollower:
    def __init__(self, log_root, sessions_root, window_id=1, alive=desktop_pid_is_alive,
                 foreground=foreground_pid, resolver=None, main_window=main_window_pid):
        self.log_root = Path(log_root)
        self.window_id = window_id
        self.alive, self.foreground = alive, foreground
        self.main_window = main_window
        self.resolver = resolver or SessionResolver(sessions_root)
        self.pid = None
        self.files = {}
        self.last_discovery = -float("inf")
        self.state = Selection()

    def discover(self):
        candidates, live = [], {}
        for day in dated_directories(self.log_root, 4):
            for path in day.glob("codex-desktop-*-t0-*.log"):
                match = LOG_NAME.fullmatch(path.name)
                if not match or path.is_symlink():
                    continue
                pid = int(match[1])
                if pid not in live:
                    live[pid] = self.alive(pid)
                if live[pid]:
                    candidates.append((path, pid, (str(day), match[2], int(match[3]))))
        if not candidates:
            self.pid, self.files = None, {}
            return
        focused = self.foreground()
        pids = {entry[1] for entry in candidates}
        visible = self.main_window() if focused not in pids else None
        # Utility processes share the executable and log naming scheme, but do
        # not own navigation. Restarting under another app must select the UI.
        chosen = (focused if focused in pids else visible if visible in pids else
                  self.pid if self.pid in pids else max(candidates, key=lambda x: x[2])[1])
        if chosen != self.pid:
            self.files = {}
        self.pid = chosen
        paths = [entry[0] for entry in sorted(candidates, key=lambda x: x[2]) if entry[1] == chosen]
        self.files = {path: self.files.get(path) or RouteLog(path, self.window_id) for path in paths}

    def poll(self):
        now = time.monotonic()
        if now - self.last_discovery >= 1:
            self.discover()
            self.last_discovery = now
        if not self.files:
            self.state = Selection(message="等待 Codex 主窗口打开")
            return self.state
        windows, loading, errors = {}, False, []
        for path, reader in self.files.items():
            _, pending, error = reader.poll()
            loading |= pending
            if error:
                errors.append(error)
            # Merge timestamped facts across rotation boundaries; a late route or
            # renderer message cannot resurrect a window with a newer close event.
            for window, facts in reader.windows.items():
                merged = windows.setdefault(window, {})
                for key, (stamp, value) in facts.items():
                    if key not in merged or stamp >= merged[key][0]:
                        merged[key] = (stamp, (value, str(path)) if key == "route" else value)
        if errors:
            return Selection(error="；".join(dict.fromkeys(errors)), desktop_pid=self.pid)
        if loading:
            return Selection(message="正在读取界面导航记录", loading=True, desktop_pid=self.pid)
        live = {window: facts for window, facts in windows.items()
                if "closed" not in facts or ("opened" in facts and facts["opened"][0] > facts["closed"][0])}
        primary = {window: facts for window, facts in live.items() if facts.get("role", (None, ""))[1] == "primary"}
        floor = datetime.min.replace(tzinfo=timezone.utc)
        if primary:
            focused = {window: facts for window, facts in primary.items()
                       if "focused" in facts and facts["focused"][0] >= facts.get("opened", (floor,))[0]}
            if focused:
                window = max(focused, key=lambda candidate: focused[candidate]["focused"][0])
                reason = "最近聚焦的主窗口"
            elif self.state.desktop_pid == self.pid and self.state.window_id in primary:
                window, reason = self.state.window_id, "保持已识别的主窗口"
            else:
                window = max(primary, key=lambda candidate: primary[candidate].get("opened", primary[candidate].get("route", (floor,)))[0])
                reason = "已确认的主窗口"
        elif self.window_id in live and "role" not in live[self.window_id]:
            # Keep old configuration files usable when older logs lack window
            # metadata. It never overrides an identified primary or a closed ID.
            window, reason = self.window_id, "旧版导航记录，使用兼容窗口编号"
        else:
            self.state = Selection(message="等待可用的 Codex 主窗口及导航记录", desktop_pid=self.pid,
                                   window_reason="原主窗口已关闭" if any("closed" in facts for facts in windows.values()) else "尚未识别主窗口")
            return self.state
        facts = live[window]
        metadata = dict(window_id=window, desktop_pid=self.pid, window_reason=reason)
        route_event = facts.get("route")
        if route_event is None or route_event[0] < facts.get("opened", (floor,))[0]:
            self.state = Selection(message="已识别主窗口，等待当前聊天的导航记录", **metadata)
            return self.state
        stamp, (route, source_log) = route_event
        session_id, message = classify_route(route)
        if isinstance(self.resolver, SessionResolver) and (self.state.session_id != session_id
                or self.state.navigation_timestamp != stamp.isoformat() or self.state.window_id != window):
            self.resolver.retry()
        path = self.resolver.resolve(session_id) if session_id else ""
        if session_id and not path:
            lookup = getattr(self.resolver, "lookup", "waiting")
            message = {"index": "历史日志不可用，仅显示索引中的累计用量，非实时",
                       "missing": "未找到历史会话日志，正在定期重新定位"}.get(
                           lookup, "已跟随当前聊天，等待本地用量日志")
            metadata.update(lookup=lookup, index_total=getattr(self.resolver, "index_total", None),
                            error=getattr(self.resolver, "error", ""))
        self.state = Selection(session_id, path, route, message, source_log,
                               navigation_timestamp=stamp.isoformat(), **metadata)
        return self.state
