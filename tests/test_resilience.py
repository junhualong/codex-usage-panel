"""File replacement, recovery, status heartbeat and launch failure regressions."""
from datetime import datetime, timedelta, timezone
import ctypes
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from test_usage import panel, WORK, event, line, usage
from test_follow import A, B, navigation
from active_session import RouteLog, SessionResolver
from app_runtime import StatusPublisher, read_status, status_current, process_created
from codex_autostart import LifecycleGate, codex_window
from panel_diagnostics import collect, format_report, public_report
from session_cache import SessionReadCache


class FileRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = WORK / "faults" / uuid4().hex[:8]
        self.root.mkdir(parents=True)
        self.path = self.root / "usage.jsonl"
        self.path.write_bytes(line(event(usage())))

    def rewrite(self, content):
        old = self.path.stat()
        self.path.write_bytes(content)
        os.utime(self.path, ns=(old.st_atime_ns, old.st_mtime_ns + 100000000))
        self.assertEqual(old.st_ino, self.path.stat().st_ino)

    def test_same_length_log_rewrite_has_no_stale_total(self):
        reader = panel.LogTailer(self.path)
        self.assertEqual(reader.poll().total.total_tokens, 1100)
        self.rewrite(line(event(usage(7000))))
        self.assertEqual(reader.poll().total.total_tokens, 7100)

    def test_same_length_navigation_rewrite_has_no_stale_route(self):
        self.path.write_bytes(navigation("/local/" + A).encode())
        reader = RouteLog(self.path, 1)
        self.assertEqual(reader.poll()[0][1], "/local/" + A)
        self.rewrite(navigation("/local/" + B).encode())
        self.assertEqual(reader.poll()[0][1], "/local/" + B)

    def test_rewrite_with_restored_mtime_is_seen_at_periodic_edge_check(self):
        for content, replacement, factory in (
                (line(event(usage())), line(event(usage(7000))), panel.LogTailer),
                (navigation("/local/" + A).encode(), navigation("/local/" + B).encode(), lambda p: RouteLog(p, 1))):
            self.path.write_bytes(content)
            reader = factory(self.path)
            reader.poll()
            saved = self.path.stat()
            self.path.write_bytes(replacement)
            os.utime(self.path, ns=(saved.st_atime_ns, saved.st_mtime_ns))
            reader.verify_at = 0
            result = reader.poll()
            if isinstance(reader, RouteLog):
                self.assertEqual(result[0][1], "/local/" + B)
            else:
                self.assertEqual(result.total.total_tokens, 7100)

    def test_longer_rewrite_does_not_merge_new_bytes_into_prior_session(self):
        reader = panel.LogTailer(self.path)
        reader.poll()
        self.rewrite(line({"type": "session_meta", "payload": {"id": B}}) + b" " * 800 + b"\n")
        self.assertIsNone(reader.poll().total.total_tokens)
        self.assertEqual(reader.snapshot.session_id, B)

    def test_idle_polls_do_not_read_or_clone(self):
        cache = SessionReadCache()
        cache.activate(1)
        reader = panel.LogTailer(self.path)
        nav = RouteLog(self.path, 1)
        reader.poll()
        nav.poll()
        cache.store(self.path, 1, reader)
        original = Path.open
        def open_forbidden(path, *args):
            stream = original(path, *args)
            stream.read = Mock(side_effect=AssertionError("unexpected idle read"))
            return stream
        with patch.object(Path, "open", open_forbidden), patch("session_cache.deepcopy",
                                                             side_effect=AssertionError("copied idle data")):
            reader.poll()
            nav.poll()
            cache.store(self.path, 1, reader)
        cache.activate(2)
        cache.invalidate(self.path, generation=1)
        self.assertEqual(cache.summary()["entries"], 1)

    def database(self, tokens=12345, updated_at=1):
        db = self.root / "state_5.sqlite"
        con = sqlite3.connect(db)
        try:
            con.execute("create table threads(id text, rollout_path text, tokens_used integer, updated_at integer)")
            con.execute("insert into threads values(?,?,?,?)", (A, str(self.path), tokens, updated_at))
            con.commit()
        finally:
            con.close()
        return db

    def test_missing_history_uses_index_and_recovers_immediately(self):
        self.path.unlink()
        db = self.database()
        before = db.read_bytes()
        resolver = SessionResolver(self.root / "sessions")
        self.assertFalse(resolver.resolve(A))
        self.assertEqual((resolver.index_total, resolver.lookup), (12345, "index"))
        with patch("active_session.sqlite3.connect", side_effect=AssertionError("miss was not throttled")):
            self.assertFalse(resolver.resolve(A))
            self.path.write_bytes(line(event(usage())))
            self.assertEqual(resolver.resolve(A), str(self.path))
        self.assertIsNone(resolver.index_total)
        self.assertEqual(resolver.lookup, "log")
        self.assertEqual(db.read_bytes(), before)

    def test_missing_new_history_and_database_errors_are_distinct(self):
        self.path.unlink()
        self.database(0)
        resolver = SessionResolver(self.root / "sessions")
        self.assertFalse(resolver.resolve(A))
        self.assertEqual(resolver.lookup, "missing")
        self.assertFalse(resolver.resolve(B))
        self.assertEqual(resolver.lookup, "waiting")
        with patch("active_session.sqlite3.connect", side_effect=sqlite3.OperationalError("busy")):
            self.assertFalse(resolver.resolve(A))
            self.assertEqual(resolver.lookup, "error")
            self.assertIn("索引", resolver.error)
            self.assertIsNone(resolver.index_total)

    def test_rejected_path_does_not_expose_index_or_different_session(self):
        self.database()
        resolver = SessionResolver(self.root / "sessions")
        self.assertEqual(resolver.resolve(A), str(self.path))
        st = self.path.stat()
        resolver.reject(A, self.path, (st.st_dev, st.st_ino), (st.st_size, st.st_mtime_ns))
        self.assertFalse(resolver.resolve(A))
        self.assertIn("不一致", resolver.error)
        self.assertIsNone(resolver.index_total)
        self.rewrite(line({"type": "session_meta", "payload": {"id": A}}))
        self.assertEqual(resolver.resolve(A), str(self.path))
        self.assertFalse(resolver.error)

    def test_archive_move_can_be_resolved_before_database_catches_up(self):
        self.database()
        resolver = SessionResolver(self.root / "sessions")
        resolver.resolve(A)
        archive = self.root / "archived_sessions" / ("rollout-test-" + A + ".jsonl")
        archive.parent.mkdir()
        self.path.replace(archive)
        self.assertEqual(resolver.resolve(A), str(archive))
        self.assertEqual(resolver.lookup, "log")

    def test_heartbeat_batches_health_but_emits_errors_immediately(self):
        path = self.root / "status.json"
        writer = StatusPublisher(path)
        def publish(checked, error=""):
            return writer.publish({"running": True, "process_id": os.getpid(),
                "reader_health": {"usage": {"last_success": checked, "offset": checked, "error": error}}})
        with patch("app_runtime.time.monotonic", side_effect=[1, 2, 3, 5, 5.01]):
            self.assertTrue(publish(1))
            self.assertFalse(publish(2))
            self.assertFalse(publish(3))
            self.assertTrue(publish(4))
            self.assertTrue(publish(5, "locked"))
        self.assertTrue(status_current(read_status(path)))

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_both_status_writers_survive_locked_replace_and_recover(self):
        for name in ("status.json", "autostart-status.json"):
            path = self.root / name
            path.write_text("{}", encoding="utf8")
            writer = StatusPublisher(path)
            with path.open("rb"), patch("app_runtime.time.monotonic", side_effect=[1, 1.2, 2.1]):
                for _ in range(3):
                    self.assertFalse(writer.publish({"running": True}))
                self.assertEqual(writer.failures, 2)
            self.assertTrue(writer.publish({"running": True}))
            self.assertTrue(read_status(path)["running"])
            text = writer.log.read_text(encoding="utf8")
            self.assertEqual(text.count("状态发布失败"), 1)
            self.assertEqual(text.count("已恢复"), 1)

    def test_one_tick_windows_lock_does_not_log_and_shutdown_still_reports_failure(self):
        writer = StatusPublisher(self.root / "status.json")
        busy = PermissionError(13, "busy")
        busy.winerror = 5
        with patch("app_runtime.time.monotonic", side_effect=[1, 1.1, 1.25, 2]):
            with patch.object(Path, "replace", side_effect=busy):
                self.assertFalse(writer.publish({"running": True, "value": 1}))
            self.assertFalse(writer.publish({"running": True, "value": 2}))
            self.assertTrue(writer.publish({"running": True, "value": 3}))
            self.assertEqual(read_status(writer.path)["value"], 3)
            self.assertFalse(writer.log.exists())
            with patch.object(Path, "replace", side_effect=busy):
                self.assertFalse(writer.publish({"running": False}))
        self.assertIn("状态发布失败", writer.log.read_text(encoding="utf8"))

    def test_brief_relocks_do_not_emit_orphan_recovery_and_a_persistent_lock_is_reported(self):
        writer = StatusPublisher(self.root / "status.json")
        def attempt(t, locked):
            with patch("app_runtime.time.monotonic", return_value=t):
                data = {"running": True, "value": t}
                if locked:
                    with patch.object(Path, "replace", side_effect=PermissionError(5, "busy")):
                        self.assertFalse(writer.publish(data))
                else:
                    self.assertTrue(writer.publish(data))
                    self.assertEqual(writer.failures, 0)
        attempt(1, True)
        attempt(2, False)
        attempt(3, True)
        attempt(4, False)
        attempt(60, True)
        attempt(61, True)
        attempt(62, False)
        report = writer.log.read_text(encoding="utf8")
        self.assertEqual(report.count("状态发布失败"), 2)
        self.assertEqual(report.count("已恢复"), 2)
        self.assertIn("期间失败 2 次", report)

    def test_failed_warning_write_does_not_leave_an_unmatched_recovery(self):
        writer = StatusPublisher(self.root / "status.json")
        with patch("app_runtime.time.monotonic", return_value=1), patch.object(Path, "open", side_effect=OSError()):
            self.assertFalse(writer.publish({"running": True}))
        with patch("app_runtime.time.monotonic", return_value=2):
            self.assertTrue(writer.publish({"running": True}))
        self.assertFalse(writer.log.exists())

    def test_stale_report_is_not_presented_as_current_even_with_live_mutex(self):
        path = self.root / "status.json"
        writer = StatusPublisher(path)
        writer.publish({"running": True, "process_id": os.getpid(), "session_name": "secret",
                        "display_state": "生成中", "usage_timestamp": "2020-01-01T00:00:00Z"})
        data = read_status(path)
        self.assertTrue(status_current(data))
        self.assertFalse(status_current(dict(data, process_created=0)))
        self.assertFalse(status_current(dict(data, running=False)))
        self.assertFalse(status_current(data, expected_pid=os.getpid()+1))
        old = (datetime.now(timezone.utc) - timedelta(seconds=18)).isoformat()
        with patch("codex_autostart.panel_is_running", return_value=True), \
                patch("panel_diagnostics.read_status", return_value=dict(data, reported_at=old)):
            result = collect(dict(state_dir=self.root, sessions_root=self.root, desktop_logs_root=self.root))
        self.assertTrue(result["panel_stale"])
        self.assertTrue(public_report(result)["panel_stale"])
        self.assertIn("心跳", format_report(result))
        self.assertNotIn("生成中", format_report(result))
        self.assertNotIn("secret", format_report(result))


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.gate = LifecycleGate()
        self.child = SimpleNamespace(pid=os.getpid(), poll=Mock(return_value=None))
        self.launch = Mock(return_value=self.child.pid)
        self.live = {"running": True, "process_id": self.child.pid, "process_created": process_created(self.child.pid),
                     "reported_at": datetime.now(timezone.utc).isoformat()}

    def step(self, now):
        return self.gate.step((7, 80), now, self.launch, lambda: False, lambda: True)

    def test_exit_before_ready_respects_backoff_and_three_attempt_limit(self):
        self.child.poll.return_value = 1
        for t in (0, 6, 12):
            self.step(t)
            event = self.gate.observe(self.child, {}, t+1)
            self.assertEqual(event["event"], "initialization_failed")
            self.assertIsNone(self.step(t+4))
        self.step(100)
        self.assertEqual(self.launch.call_count, 3)
        self.assertEqual(self.gate.phase, "failed")

    def test_matching_process_heartbeat_required_and_no_duplicate_while_alive(self):
        self.step(0)
        self.gate.observe(self.child, dict(self.live, process_id=1), 1)
        self.assertEqual(self.gate.phase, "starting")
        self.gate.observe(self.child, {}, 17)
        self.assertEqual(self.gate.phase, "unconfirmed")
        self.step(18)
        self.assertEqual(self.launch.call_count, 1)
        self.gate.observe(self.child, self.live, 19)
        self.assertEqual(self.gate.phase, "ready")
        self.child.poll.return_value = 1
        self.assertEqual(self.gate.observe(self.child, {}, 20)["event"], "panel_exited")
        self.step(26)
        self.assertEqual(self.launch.call_count, 2)

    def test_normal_dismissal_does_not_respawn_with_or_without_status(self):
        self.child.poll.return_value = 0
        self.step(0)
        self.gate.observe(self.child, {}, 1)
        self.step(100)
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.gate.phase, "dismissed")

    def test_existing_manual_instance_is_adopted_without_launch(self):
        self.gate.step((7, 80), 1, self.launch, lambda: True, lambda: True)
        self.assertEqual(self.gate.phase, "external")
        self.launch.assert_not_called()

    def test_empty_desktop_is_idle_but_a_real_enumeration_error_is_reported(self):
        user = Mock()
        user.EnumWindows.return_value = 0
        with patch("ctypes.WinDLL", return_value=user):
            ctypes.set_last_error(5)
            self.assertIsNone(codex_window())
            def denied(*args):
                ctypes.set_last_error(5)
                return 0
            user.EnumWindows.side_effect = denied
            with self.assertRaises(PermissionError):
                codex_window()


if __name__ == "__main__":
    unittest.main(verbosity=2)
