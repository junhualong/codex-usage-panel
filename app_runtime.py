"""Paths and commands shared by the source and portable Windows builds."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys
import time

VERSION = "1.0.8"
BUILD = VERSION if getattr(sys, "frozen", False) else VERSION + "-dev"
HEARTBEAT_SECONDS = 4
STALE_SECONDS = 15
APP_NAME = "Codex Usage Panel"
REPOSITORY = "https://github.com/junhualong/codex-usage-panel"


def process_created(pid):
    """Windows FILETIME identifies a process even if its PID is reused."""
    if type(pid) is not int or not 0 < pid <= 0xffffffff or os.name != "nt":
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x100000 | 0x1000, False, pid)
    if not handle:
        return None
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if kernel.WaitForSingleObject(handle, 0) == 258 and kernel.GetProcessTimes(handle, *map(ctypes.byref, times)):
            return times[0].value
    finally:
        kernel.CloseHandle(handle)
    return None


def status_current(status, key="process_id", expected_pid=None, now=None):
    """A new heartbeat and a live matching process are both required."""
    if not isinstance(status, dict) or status.get("running") is not True:
        return False
    pid = status.get(key)
    if expected_pid is not None and pid != expected_pid:
        return False
    try:
        recorded = datetime.fromisoformat(status["reported_at"])
        age = (time.time() if now is None else now) - recorded.timestamp()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return False
    if recorded.tzinfo is None or not -2 <= age <= STALE_SECONDS:
        return False
    born = process_created(pid)
    return born is not None and status.get("process_created") == born


def read_status(path, errors=None):
    # Permit atomic replacement even while another process reads this file.
    def shared_read(name, flags):
        if os.name != "nt":
            return os.open(name, flags)
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        handle = kernel.CreateFileW(name, 0x80000000, 7, None, 3, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except OSError:
            kernel.CloseHandle(wintypes.HANDLE(handle))
            raise

    try:
        with open(path, "r", encoding="utf-8", opener=shared_read) as stream:
            value = json.loads(stream.read(1024 * 1024))
        if not isinstance(value, dict):
            raise ValueError("状态记录必须是 JSON 对象")
        return value
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeError, RecursionError) as exc:
        if errors is not None:
            errors.append(f"{Path(path).name}：{type(exc).__name__}：{exc}")
        return {}


class StatusPublisher:
    """Atomic, best-effort diagnostics. Publishing must never stop either process."""
    def __init__(self, path):
        self.path = Path(path)
        self.log = self.path.with_name("panel-error.log" if self.path.name == "status.json" else "autostart-error.log")
        self.created = process_created(os.getpid())
        self.previous = None
        self.heartbeat_at = self.retry_at = self.warn_at = 0.0
        self.failures = 0
        self.warning_open = False

    def note(self, text):
        try:
            with self.log.open("a", encoding="utf-8") as stream:
                stream.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} [{self.path.name}] {text}\n")
        except OSError:
            return False
        return True

    def publish(self, data):
        now = time.monotonic()
        if data.get("running") and now < self.retry_at:
            return False
        # Include state, data, source and errors immediately. Batch unchanged
        # health checks and byte progress with the periodic heartbeat.
        key = dict(data)
        if "reader_health" in data:
            key["reader_health"] = {name: {k: v for k, v in fields.items()
                                           if k not in ("last_check", "last_success", "offset", "retries")}
                                    for name, fields in data["reader_health"].items()}
        if not self.failures and key == self.previous and now < self.heartbeat_at:
            return False
        report = dict(data, build=BUILD, process_created=self.created,
                      reported_at=datetime.now().astimezone().isoformat(timespec="seconds"))
        try:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.path)
        except OSError as exc:
            self.failures += 1
            # On Windows a scanner or reader may briefly block replacement.
            # Retry on a later tick, never sleep on Tk's thread. A final
            # shutdown report has no later tick, so surface its error now.
            if (self.failures == 1 and data.get("running")
                    and getattr(exc, "winerror", None) in (5, 32, 33)):
                self.retry_at = now + .25
                return False
            self.retry_at = now + 1
            if now >= self.warn_at:
                code = getattr(exc, "winerror", None) or exc.errno
                if self.note(f"状态发布失败，稍后重试（{type(exc).__name__}，错误码 {code}）"):
                    self.warning_open = True
                self.warn_at = now + 60
            return False
        self.previous = key
        self.heartbeat_at = now + HEARTBEAT_SECONDS
        # Short repeated locks inside the throttle window must not create
        # recovery messages without a matching warning.
        if self.warning_open:
            self.note(f"状态发布已恢复，期间失败 {self.failures} 次")
            self.warning_open = False
        self.failures = 0
        return True


def app_directory(module_file=__file__):
    # In a bundle __file__ points into _internal, not next to the executable.
    return Path(sys.executable if getattr(sys, "frozen", False) else module_file).resolve().parent


def profile_directory():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--data-dir")
    args, _ = parser.parse_known_args()
    return Path(args.data_dir).expanduser().resolve() if args.data_dir else None


def default_data_directory():
    local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local / "CodexUsagePanel"


def config_path(base=None):
    base = Path(base or app_directory())
    profile = profile_directory()
    if profile:
        return profile / "config.json"
    legacy = base / "config.json"
    if not getattr(sys, "frozen", False) and legacy.is_file():
        return legacy
    return default_data_directory() / "config.json"


def expanded_path(value):
    return str(Path(os.path.expandvars(value)).expanduser().resolve())


def load_config(base=None):
    path = config_path(base)
    settings = {}
    if path.is_file():
        try:
            settings = json.loads(path.read_text(encoding="utf-8-sig"))
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"配置文件不是有效的 UTF-8 JSON：{path}") from exc
        if not isinstance(settings, dict):
            raise ValueError(f"配置文件必须是 JSON 对象：{path}")
    codex_home = settings.get("codex_home") or os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    config = {
        "default_session": "", "sessions_root": str(Path(expanded_path(codex_home)) / "sessions"),
        "desktop_logs_root": str(local / "Codex" / "Logs"),
        "state_dir": str(default_data_directory()), "refresh_ms": 1000,
        "auto_follow": True, "follow_window_id": 1,
    }
    config.update({key: value for key, value in settings.items() if value not in (None, "")})
    for key in ("sessions_root", "desktop_logs_root", "state_dir", "default_session"):
        if config.get(key):
            config[key] = expanded_path(config[key])
    profile = profile_directory()
    if profile:
        config["state_dir"] = str(profile)
    if not isinstance(config["auto_follow"], bool):
        raise ValueError("auto_follow 必须为 true 或 false")
    if not isinstance(config["refresh_ms"], (int, float)) or not 250 <= config["refresh_ms"] <= 60000:
        raise ValueError("refresh_ms 必须在 250～60000 毫秒之间")
    if not isinstance(config["follow_window_id"], int) or config["follow_window_id"] < 1:
        raise ValueError("follow_window_id 必须是正整数")
    return config


def ensure_config(base=None):
    config = load_config(base)
    path = config_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        # Store overrides only; paths remain portable across user accounts.
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump({"codex_home": "", "sessions_root": "", "desktop_logs_root": "",
                       "refresh_ms": 1000, "auto_follow": True, "follow_window_id": 1},
                      stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    Path(config["state_dir"]).mkdir(parents=True, exist_ok=True)
    return config


def instance_suffix(base=None):
    identity = str(Path(base or app_directory()))
    profile = profile_directory()
    if profile:
        identity += "|" + os.path.normcase(str(profile))
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def pythonw():
    executable = Path(sys.executable).with_name("pythonw.exe")
    if not executable.is_file():
        raise FileNotFoundError("找不到 pythonw.exe，请使用 Windows Python 官方安装包或便携发布版")
    return executable


def profile_arguments():
    profile = profile_directory()
    return ["--data-dir", str(profile)] if profile else []


def app_command(mode, base=None):
    if getattr(sys, "frozen", False):
        return [sys.executable, mode, *profile_arguments()]
    base = Path(base or app_directory())
    return [str(pythonw()), "-B", "-X", "utf8", str(base / "launcher.py"), mode, *profile_arguments()]
