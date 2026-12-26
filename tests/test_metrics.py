"""Call alignment, cumulative snapshots, per-turn totals and compaction boundaries."""
import unittest

from test_usage import event, line, panel, usage
from test_speed import generated, record, settled, stamp, started, SESSION, TURN
from test_panel_view import view


def metric_count(totals, last, limit=258400, seconds=6):
    row = event(totals, last)
    row["timestamp"] = stamp(seconds)
    row["payload"]["info"]["model_context_window"] = limit
    return row


def call(at=5.1, identifier="r1", turn=TURN, value=None, turn_value=None):
    row = settled(at, 1000, identifier, turn)
    row["payload"]["usage"] = value or usage(10000, 9000, 1000, 300)
    if turn_value is not None:
        row["payload"]["turn_token_usage"] = turn_value
    return row


class MetricTests(unittest.TestCase):
    def setUp(self):
        self.reader = panel.LogTailer("unused")
        self.send = self.reader.accept
        self.send(record("session_meta", 0, {"id": SESSION}))
        self.send(started())
        self.s = self.reader.snapshot
        self.u = usage(10000, 9000, 1000, 300)

    def test_settlement_updates_last_and_speed_immediately_not_total(self):
        self.send(generated())
        self.send(call(turn_value=self.u))
        self.assertEqual((self.s.last.total_tokens, self.s.turn.total_tokens), (11000, 11000))
        self.assertEqual(self.s.last.cache_rate, 90)
        self.assertTrue(self.s.total_pending)
        self.assertEqual(self.s.speed.tokens_per_second, 250)
        self.assertEqual(self.s.last_timestamp, self.s.speed.timestamp)
        self.assertIsNone(self.s.total.total_tokens)
        self.send(metric_count(self.u, self.u, seconds=76))
        self.assertFalse(self.s.total_pending)
        self.assertEqual(self.s.last_timestamp, stamp(5.1))
        self.assertEqual(self.s.timestamp, stamp(76))
        self.assertEqual(self.s.context_timestamp, stamp(76))

    def test_authoritative_turn_is_not_thread_total_or_a_sum_of_snapshots(self):
        t = usage(20000, 16000, 2000, 700)
        row = call(turn_value=t)
        row["payload"]["thread_token_usage"] = usage(40000, 30000, 5000, 120)
        self.send(row)
        self.send(row)
        self.send(metric_count(self.u, self.u))
        self.send(metric_count(self.u, self.u))
        self.assertEqual(self.s.turn.total_tokens, 22000)
        self.assertEqual(self.s.turn_source, "turn_token_usage")
        self.assertEqual(self.s.total.total_tokens, 11000)
        self.assertEqual(self.s.context_used, 11000)
        self.assertAlmostEqual(self.s.context_percent, 100 * 11000 / 258400)

    def test_fallback_deduplicates_calls_and_preserves_end_until_new_turn(self):
        self.send(call())
        self.send(call())
        self.send(started())
        self.send(call(7, "r2"))
        self.send(record("event_msg", 8, {"type": "turn_aborted", "turn_id": TURN}))
        self.assertEqual(self.s.turn.total_tokens, 22000)
        self.assertFalse(self.s.active)
        self.assertEqual(self.s.turn_source, "calls")
        self.send(started("other", 9))
        self.assertIsNone(self.s.turn.total_tokens)
        self.assertIsNone(self.s.speed.tokens_per_second)
        self.send(call(10, "old"))
        self.assertIsNone(self.s.turn.total_tokens)
        self.send(call(11, "r3", "other"))
        self.assertEqual(self.s.turn.total_tokens, 11000)

    def test_duplicate_after_512_accepted_records_does_not_inflate_turn(self):
        for i in range(520):
            self.send(call(10 + i, str(i)))
        self.send(call(550, "0"))
        self.assertEqual(self.s.turn.total_tokens, 520 * 11000)

    def test_wrong_thread_turn_stale_and_no_identifier_are_rejected(self):
        self.send(call())
        a = call(6, "other")
        a["payload"]["thread_id"] = "not-current"
        self.send(a)
        self.send(call(6, "late", "earlier"))
        self.send(call(4, "out-of-order"))
        self.send(call(7, ""))
        for key in ("thread_id", "turn_id"):
            partial = call(8, "missing-" + key)
            del partial["payload"][key]
            self.send(partial)
        self.send(started("stale", 2))
        self.assertEqual(self.s.speed.response_id, "r1")
        self.assertEqual(self.s.turn.total_tokens, 11000)

    def test_median_excludes_late_overlap_and_resets_each_turn(self):
        for i, tokens in enumerate((100, 200, 300, 400, 500, 600)):
            start = 1 + 4 * i
            self.send(generated(start, start+2))
            self.send(call(start+2.1, str(i), value=usage(1200, 600, tokens, 10)))
            if i < 2:
                self.assertIsNone(self.s.median_rate)
        self.assertEqual(self.s.median_rate, 200)
        self.assertEqual(len(self.s.recent_rates), 5)
        self.send(generated(21, 24, "CommandExecution"))
        self.assertEqual(self.s.median_rate, 150)
        self.send(call(25, "no-timing"))
        self.assertEqual(self.s.median_rate, 150)
        self.assertIn("中位数", view(self.s).call_summary())
        self.send(started("fresh", 26))
        self.assertIsNone(self.s.median_rate)

    def test_delayed_repeated_count_does_not_reassign_timing(self):
        self.send(generated())
        self.send(call())
        self.send(metric_count(self.u, self.u))
        self.send(metric_count(self.u, usage(20, 10, 3, 1)))
        self.assertEqual(self.s.last.total_tokens, 11000)
        self.assertEqual(self.s.speed.tokens_per_second, 250)

    def test_delayed_older_count_cannot_overwrite_newer_settlement(self):
        self.send(call())
        b = usage(700, 500, 250, 100)
        self.send(call(7, "r2", value=b))
        self.send(metric_count(self.u, self.u, seconds=8))
        self.assertEqual(self.s.last.total_tokens, 950)
        self.assertEqual(self.s.speed.response_id, "r2")
        self.assertTrue(self.s.total_pending)
        self.send(metric_count(usage(10700, 9500, 1250, 400), b, seconds=9))
        self.assertFalse(self.s.total_pending)
        self.assertEqual(self.s.total.total_tokens, 11950)

    def test_compaction_keeps_recent_and_replaces_raw_context_only(self):
        self.send(metric_count(self.u, self.u))
        self.send(generated())
        self.send(call())
        self.send(record("compacted", 7, {}))
        self.assertIsNone(self.s.context_used)
        special = dict(usage(0, 0, 0, 0), total_tokens=41659)
        self.send(metric_count(self.u, special, seconds=8))
        self.assertEqual(self.s.last.total_tokens, 11000)
        self.assertEqual(self.s.speed.tokens_per_second, 250)
        self.assertEqual(self.s.context_used, 41659)
        self.assertEqual(self.s.compactions, 1)
        self.assertEqual(self.s.turn_compactions, 1)
        self.send(started("two", 10))
        self.assertEqual((self.s.compactions, self.s.turn_compactions), (1, 0))

    def test_missing_compaction_marker_does_not_zero_last_or_guess_count(self):
        self.send(metric_count(self.u, self.u))
        self.send(metric_count(self.u, dict(usage(0, 0, 0, 0), total_tokens=30000)))
        self.assertEqual((self.s.last.total_tokens, self.s.context_used, self.s.compactions), (11000, 30000, 0))

    def test_real_zero_call_and_unknown_context_denominator(self):
        self.send(metric_count(self.u, self.u))
        self.send(metric_count(self.u, usage(0, 0, 0, 0), 0))
        self.assertEqual(self.s.last.total_tokens, 0)
        self.assertEqual(self.s.context_used, 0)
        self.assertIsNone(self.s.context_percent)
        self.send(metric_count(self.u, self.u, 10000))
        self.assertEqual(self.s.context_percent, 110)

    def test_no_turn_snapshot_does_not_use_old_counts_or_cached_as_extra(self):
        self.send(metric_count(self.u, self.u))
        self.assertIsNone(self.s.turn.total_tokens)
        self.assertEqual(self.s.last_source, "token_count")
        self.assertEqual(self.s.last.total_tokens, 11000)
        self.send(record("event_msg", 7, {"type": "token_count", "info": None}))
        self.assertEqual(self.s.last.total_tokens, 11000)

    def test_invalid_call_drops_speed_until_legacy_fallback(self):
        self.send(generated())
        self.send(call(value=usage(10, 5, 100, 300)))
        self.assertIsNone(self.s.speed.tokens_per_second)
        self.assertIsNone(self.s.last.total_tokens)
        self.send(metric_count(self.u, self.u))
        self.assertEqual(self.s.last.total_tokens, 11000)
        self.assertIsNone(self.s.speed.tokens_per_second)
        self.assertIsNone(self.s.turn.total_tokens)

    def test_oversized_marker_waits_for_newline_and_skips_nested_fake(self):
        huge = line({"timestamp": stamp(9), "ordinal": 12307, "type": "compacted",
                     "payload": {"replacement_history": ["x" * (panel.MAX_LINE + 200)]}})
        for i in range(0, len(huge) - 1, 60001):
            self.reader.consume(huge[i:min(len(huge)-1, i+60001)])
        self.assertEqual(self.reader.pending, b"")
        self.assertTrue(self.s.pending_line)
        self.assertEqual(self.s.compactions, 0)
        self.reader.consume(b"\n" + huge + b"broken\n")
        self.reader.consume(line({"type": "response_item", "payload": {"type": "compacted",
                                "text": "a" * panel.MAX_LINE}}))
        self.assertEqual((self.s.compactions, self.s.turn_compactions), (2, 2))
        self.assertEqual((self.s.oversized, self.s.malformed, self.s.skipped), (3, 1, 4))
        self.assertFalse(self.s.pending_line)

    def test_short_timing_and_parallel_tool_are_flagged_without_capping(self):
        self.send(generated(1, 1.039))
        self.send(call(1.05, value=usage(6000, 5000, 142, 30)))
        self.assertGreater(self.s.speed.tokens_per_second, 3600)
        self.assertIn("计时不足", self.s.speed.warning)
        self.send(generated(2, 6))
        self.send(call(6.2, "r2"))
        self.send(generated(3, 7, "McpToolCall"))
        self.assertEqual(self.s.speed.tool_overlap_ms, 3000)
        self.assertIn("工具并行", self.s.speed.warning)
        self.send(call(8, "r3"))
        self.assertIsNone(self.s.speed.tokens_per_second)
        self.assertIn("缺少计时", self.s.speed.warning)

    def test_summary_and_redaction_follow_selected_timestamps(self):
        self.send(call())
        self.send(metric_count(self.u, self.u))
        self.s.loading = False
        app = view(self.s)
        app.titles[SESSION] = "secret-title"
        self.assertEqual(app.usage_timestamp, stamp(6))
        app.mode = "last"
        self.assertEqual(app.usage_timestamp, stamp(5.1))
        self.s.error = "secret-path"
        safe = app.stats_text(redacted=True)
        for private in (SESSION, "secret-title", "secret-path"):
            self.assertNotIn(private, safe)
        for label in ("本轮用量：11,000", "上下文占用估算：11,000 / 258,400", "压缩次数：本轮 0，会话 0"):
            self.assertIn(label, safe)
        self.assertIn("secret-title", app.stats_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
