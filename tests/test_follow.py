import hashlib
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
from test_usage import panel, WORK
from active_session import DesktopSessionFollower, RouteLog, SessionResolver, classify_route, parse_route_event, parse_window_event

A = "00000000-0000-4000-8000-000000000001"
B = "00000000-0000-4000-8000-000000000002"
APP_ID = "00000000-0000-4000-8000-000000000003"


def navigation(route, second=1, window=1):
    return (f"2026-10-23T08:00:{second:02d}.000Z info [electron-message-handler] "
            "IAB_LIFECYCLE received browser sidebar owner sync "
            f"browserTabId=null conversationId=client-new-thread:any originWebContentsId=1 ownerRoutePath={route} windowId={window}\n")


def window_ready(window, second=0, appearance="primary"):
    return (f"2026-10-23T08:00:{second:02d}.000Z info [window-manager] window ready-to-show "
            f"appearance={appearance} hostId=local startupElapsedMs=198 webContentsId=11 windowId={window}\n")


def window_focus(window, second, focused=True, appearance="primary"):
    return (f"2026-10-23T08:00:{second:02d}.000Z info [electron-message-handler] Skills/list ok entryCount=1 "
            f"rendererWebContentsId=11 rendererWindowAppearance={appearance} rendererWindowFocused={str(focused).lower()} "
            f"rendererWindowId={window} rendererWindowVisible=true\n")


def window_closed(window, second):
    return (f"2026-10-23T08:00:{second:02d}.000Z info [browser-session-registry] "
            f"IAB_LIFECYCLE removed browser session window windowId={window}\n")


class FakeResolver:
    def __init__(self):
        self.paths = {A: "A.jsonl", B: "B.jsonl"}

    def resolve(self, session_id):
        return self.paths.get(session_id, "")


class FollowTests(unittest.TestCase):
    def setUp(self):
        # Keep case paths bounded on Windows even with descriptive regression names.
        case = hashlib.sha256(self.id().encode()).hexdigest()[:10]
        self.base = WORK / "follow-fixtures" / APP_ID / case
        self.day = self.base / "logs" / "2026" / "10" / "23"
        self.day.mkdir(parents=True, exist_ok=True)
        self.path = self.day / f"codex-desktop-{APP_ID}-47300-t0-i1-072623-0.log"
        self.path.write_text("", encoding="utf-8")
        self.alive = {47300}
        self.resolver = FakeResolver()
        self.follower = DesktopSessionFollower(self.base / "logs", self.base / "sessions",
                       alive=lambda pid: pid in self.alive, foreground=lambda: 47300, resolver=self.resolver)

    def append(self, text):
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(text)

    def test_switches_between_already_loaded_chats(self):
        self.append(navigation("/local/" + A))
        self.assertEqual(self.follower.poll().session_id, A)
        self.append(navigation("/local/" + B, 2))
        self.assertEqual(self.follower.poll().session_id, B)
        self.append(navigation("/local/" + A, 3))
        self.assertEqual(self.follower.poll().session_id, A)

    def test_background_start_uses_main_window_not_newer_utility_log(self):
        self.append(navigation("/local/" + A))
        utility = self.day / f"codex-desktop-{APP_ID}-48300-t0-i1-092623-0.log"
        utility.write_text("utility process without navigation\n", encoding="utf-8")
        self.alive.add(48300)
        self.follower.foreground = lambda: 90000  # A different app owns focus.
        self.follower.main_window = lambda: 47300
        for previous in (None, 48300):
            self.follower.pid = previous
            self.follower.last_discovery = -float("inf")
            self.assertEqual(self.follower.poll().session_id, A)
            self.assertEqual(self.follower.pid, 47300)

    def test_foreground_codex_keeps_priority_over_default_main_window(self):
        self.append(navigation("/local/" + A))
        self.follower.main_window = lambda: 48300
        self.assertEqual(self.follower.poll().session_id, A)
        self.assertEqual(self.follower.pid, 47300)

    def test_background_usage_resume_and_reply_do_not_switch(self):
        self.append(navigation("/local/" + A))
        self.follower.poll()
        self.append(f"2026-10-23T08:00:02.000Z info [AppServerConnection] response_routed conversationId={B} method=thread/resume\n")
        self.append(f'2026-10-23T08:00:03.000Z info [electron-message-handler] Reasoning summary item completed threadId={B}\n')
        self.assertEqual(self.follower.poll().session_id, A)

    def test_embedded_route_text_in_message_is_not_navigation(self):
        self.assertIsNone(parse_route_event('2026-10-23T08:00:02Z info [message] text="' + navigation("/local/" + B) + '"'))

    def test_auxiliary_window_does_not_change_main_selection(self):
        self.append(navigation("/local/" + A))
        self.append(navigation("/local/" + B, 2, window=2))
        self.assertEqual(self.follower.poll().session_id, A)

    def test_primary_replacement_follows_new_window_without_config_change(self):
        self.append(window_ready(1) + window_focus(1, 1) + navigation("/local/" + A, 2))
        self.assertEqual(self.follower.poll().session_id, A)
        self.append(window_ready(4, 3) + window_focus(4, 4) + navigation("/local/" + B, 5, window=4))
        current = self.follower.poll()
        self.assertEqual(current.session_id, B)
        self.assertEqual(current.window_id, 4)
        self.assertEqual(current.desktop_pid, 47300)
        self.assertEqual(self.follower.window_id, 1)  # Saved fallback stays intact.
        self.append(window_closed(1, 6))
        self.assertEqual(self.follower.poll().session_id, B)

    def test_focus_only_switch_uses_each_windows_existing_route(self):
        self.append(window_ready(1) + window_ready(4) + navigation("/local/" + A, 1)
                    + navigation("/local/" + B, 2, window=4) + window_focus(4, 3))
        self.assertEqual(self.follower.poll().session_id, B)
        self.append(window_focus(1, 4))
        current = self.follower.poll()
        self.assertEqual((current.window_id, current.session_id), (1, A))
        self.assertIn("08:00:01", current.navigation_timestamp)
        self.append(window_focus(4, 5))
        self.assertEqual(self.follower.poll().session_id, B)

    def test_background_navigation_and_auxiliary_focus_do_not_steal_selection(self):
        self.append(window_ready(1) + window_ready(4) + navigation("/local/" + A, 1)
                    + window_focus(1, 2))
        self.follower.poll()
        self.append(navigation("/local/" + B, 3, window=4) + window_focus(4, 4, focused=False)
                    + window_ready(3, 5, "avatarOverlay") + window_focus(3, 6, appearance="avatarOverlay")
                    + navigation("/local/" + B, 7, window=3))
        self.assertEqual(self.follower.poll().session_id, A)
        self.append(window_focus(1, 8, focused=False))  # User switched to another app.
        self.assertEqual(self.follower.poll().session_id, A)

    def test_closed_window_and_late_renderer_records_cannot_restore_old_chat(self):
        self.append(window_ready(1) + window_focus(1, 1) + navigation("/local/" + A, 2))
        self.follower.poll()
        self.append(window_closed(1, 3) + window_focus(1, 4) + navigation("/local/" + B, 5))
        current = self.follower.poll()
        self.assertIsNone(current.window_id)
        self.assertFalse(current.path)
        self.assertIn("关闭", current.window_reason)
        self.append(window_ready(7, 6) + window_focus(7, 7))
        current = self.follower.poll()
        self.assertEqual(current.window_id, 7)
        self.assertFalse(current.session_id)
        self.append(navigation("/local/" + B, 8, window=7))
        self.assertEqual(self.follower.poll().session_id, B)

    def test_closing_active_window_falls_back_to_remaining_primary(self):
        self.append(window_ready(1) + window_ready(4) + navigation("/local/" + A, 1)
                    + navigation("/local/" + B, 2, window=4) + window_focus(4, 3))
        self.assertEqual(self.follower.poll().session_id, B)
        self.append(window_closed(4, 4))
        self.assertEqual(self.follower.poll().session_id, A)

    def test_initial_primary_can_be_identified_from_renderer_metadata(self):
        self.append(navigation("/local/" + A) + navigation("/local/" + B, 2, window=4)
                    + window_focus(4, 3))
        current = self.follower.poll()
        self.assertEqual((current.window_id, current.session_id), (4, B))

    def test_known_auxiliary_never_uses_legacy_fallback(self):
        self.append(window_ready(1, appearance="avatarOverlay") + navigation("/local/" + A))
        self.assertFalse(self.follower.poll().session_id)

    def test_old_logs_keep_custom_fallback_only_until_primary_is_identified(self):
        self.follower.window_id = 7
        self.append(navigation("/local/" + A, window=7))
        current = self.follower.poll()
        self.assertEqual((current.window_id, current.session_id), (7, A))
        self.assertIn("兼容", current.window_reason)
        self.append(navigation("/local/" + B, 2, window=4) + window_focus(4, 3))
        self.assertEqual(self.follower.poll().session_id, B)

    def test_window_lifecycle_merges_across_rotated_logs(self):
        self.append(window_ready(1) + navigation("/local/" + A, 1) + window_focus(1, 2))
        self.follower.poll()
        other = self.day / f"codex-desktop-{APP_ID}-47300-t0-i1-072623-1.log"
        other.write_text(window_closed(1, 3) + window_ready(4, 4)
                         + navigation("/local/" + B, 5, window=4), encoding="utf-8")
        self.follower.last_discovery = -float("inf")
        self.assertEqual(self.follower.poll().session_id, B)
        # Older metadata in the later filename must not override a newer close.
        with other.open("a", encoding="utf-8") as stream:
            stream.write(window_focus(1, 1))
        self.assertEqual(self.follower.poll().session_id, B)

    def test_truncation_clears_closed_window_evidence(self):
        self.append(window_ready(4) + window_focus(4, 1) + navigation("/local/" + B, 2, window=4)
                    + window_closed(4, 3) + "unrelated line\n"*20)
        self.assertFalse(self.follower.poll().session_id)
        self.path.write_text(window_ready(4, 4) + navigation("/local/" + B, 5, window=4), encoding="utf-8")
        self.assertEqual(self.follower.poll().session_id, B)

    def test_window_metadata_in_quoted_payload_is_not_evidence(self):
        text = "rendererWindowAppearance=primary rendererWindowFocused=true rendererWindowId=4 rendererWindowVisible=true"
        for payload in (json.dumps(text), json.dumps({"text": text})):
            row = '2026-10-23T08:00:01Z info [electron-message-handler] Message text=' + payload
            self.assertIsNone(parse_window_event(row))
        self.assertIsNone(parse_window_event('2026-10-23T08:00:01Z info [message] text="' + window_ready(4) + '"'))

    def test_partial_focus_line_does_not_switch_until_complete(self):
        self.append(window_ready(1) + window_ready(4) + navigation("/local/" + A, 1)
                    + navigation("/local/" + B, 2, window=4) + window_focus(1, 3))
        self.assertEqual(self.follower.poll().session_id, A)
        self.append(window_focus(4, 4)[:-1])
        self.assertEqual(self.follower.poll().session_id, A)
        self.append("\n")
        self.assertEqual(self.follower.poll().session_id, B)

    def test_process_change_does_not_mix_equal_window_numbers(self):
        self.append(window_ready(4) + window_focus(4, 1) + navigation("/local/" + A, 2, window=4))
        self.assertEqual(self.follower.poll().session_id, A)
        self.alive.add(48300)
        other = self.day / f"codex-desktop-{APP_ID}-48300-t0-i1-092623-0.log"
        other.write_text(window_ready(4) + window_focus(4, 1) + navigation("/local/" + B, 2, window=4), encoding="utf-8")
        self.follower.foreground = lambda: 48300
        self.follower.last_discovery = -float("inf")
        current = self.follower.poll()
        self.assertEqual((current.desktop_pid, current.window_id, current.session_id), (48300, 4, B))

    def test_no_chat_and_remote_do_not_keep_old_session(self):
        self.append(navigation("/local/" + A))
        self.follower.poll()
        self.append(navigation("/", 2))
        self.assertFalse(self.follower.poll().session_id)
        self.append(navigation("/remote/host/" + B, 3))
        current = self.follower.poll()
        self.assertFalse(current.path)
        self.assertIn("远程", current.message)

    def test_waits_for_complete_navigation_line(self):
        row = navigation("/local/" + A)
        self.append(row[:-1])
        self.assertFalse(self.follower.poll().session_id)
        self.append("\n")
        self.assertEqual(self.follower.poll().session_id, A)

    def test_new_session_log_can_appear_later(self):
        self.resolver.paths.pop(A)
        self.append(navigation("/local/" + A))
        self.assertFalse(self.follower.poll().path)
        self.resolver.paths[A] = "created-later.jsonl"
        self.assertEqual(self.follower.poll().path, "created-later.jsonl")

    def test_reading_and_io_failure_are_distinct_from_waiting(self):
        self.assertFalse(self.follower.poll().error)
        with patch.object(RouteLog, "poll", return_value=(None, True, "")):
            reading = self.follower.poll()
        self.assertTrue(reading.loading)
        self.assertFalse(reading.error)
        with patch.object(RouteLog, "poll", return_value=(None, False, "导航日志读取失败：拒绝访问")):
            failure = self.follower.poll()
        self.assertFalse(failure.loading)
        self.assertIn("拒绝访问", failure.error)
        self.append(navigation("/local/" + A))
        recovered = self.follower.poll()
        self.assertEqual(recovered.session_id, A)
        self.assertFalse(recovered.error)

    def test_route_reader_keeps_os_error_reason(self):
        reader = RouteLog(self.path, 1)
        with patch.object(Path, "open", side_effect=PermissionError(13, "拒绝访问")):
            self.assertIn("拒绝访问", reader.poll()[2])

    def test_process_exit_clears_route(self):
        self.append(navigation("/local/" + A))
        self.follower.poll()
        self.alive.clear()
        self.follower.last_discovery = -100000
        self.assertFalse(self.follower.poll().session_id)

    def test_rotation_uses_newest_route_timestamp(self):
        self.append(navigation("/local/" + A))
        other = self.day / f"codex-desktop-{APP_ID}-47300-t0-i1-072623-1.log"
        other.write_text(navigation("/local/" + B, 3), encoding="utf-8")
        self.assertEqual(self.follower.poll().session_id, B)

    def test_truncation_drops_previous_route(self):
        self.append(navigation("/local/" + A) * 2)
        self.follower.poll()
        self.path.write_text(navigation("/local/" + B, 3), encoding="utf-8")
        self.assertEqual(self.follower.poll().session_id, B)

    def test_query_strings_and_quoted_paths(self):
        self.assertEqual(classify_route("/local/" + A + "?view=review")[0], A)
        parsed = parse_route_event(navigation(json.dumps("/local/" + B)))
        self.assertEqual(classify_route(parsed[1])[0], B)

    def test_old_log_of_dead_process_is_ignored(self):
        self.append(navigation("/local/" + A))
        old = self.day / f"codex-desktop-{APP_ID}-99999-t0-i1-235959-0.log"
        old.write_text(navigation("/local/" + B, 59), encoding="utf-8")
        self.assertEqual(self.follower.poll().session_id, A)

    def test_database_resolves_old_sessions_read_only(self):
        root = self.base / "data" / "sessions"
        day = root / "2026" / "10" / "23"
        day.mkdir(parents=True, exist_ok=True)
        log = day / ("rollout-example-" + A + ".jsonl")
        log.write_text("", encoding="utf-8")
        db = root.parent / "state_5.sqlite"
        with sqlite3.connect(db) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY, rollout_path TEXT)")
            connection.execute("INSERT OR REPLACE INTO threads VALUES(?, ?)", (A, str(log)))
        before = db.read_bytes()
        self.assertEqual(SessionResolver(root).resolve(A), str(log))
        self.assertEqual(db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
