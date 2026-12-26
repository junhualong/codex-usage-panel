"""Estimate a completed model response's rate from local output timing records."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime


def nonnegative_integer(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def timestamp_ms(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return round(parsed.timestamp() * 1000) if parsed.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class SpeedSample:
    output_tokens: int | None = None
    duration_ms: int | None = None
    timestamp: str = ""
    turn_id: str = ""
    response_id: str = ""
    tool_overlap_ms: int = 0

    @property
    def tokens_per_second(self):
        if self.output_tokens is None or not self.duration_ms or self.duration_ms < 0:
            return None
        return self.output_tokens * 1000.0 / self.duration_ms

    @property
    def warning(self):
        if self.tokens_per_second is None:
            return "缺少计时记录"
        flags = []
        if self.duration_ms < 100:
            flags.append("计时不足 0.1 秒")
        if self.tokens_per_second > 500:
            flags.append("估算偏高")
        if self.tool_overlap_ms >= 200:
            flags.append("工具并行")
        return "、".join(flags)


class SpeedTracker:
    """Estimate visible generation spans. Parallel tools can overlap those spans."""
    def __init__(self):
        self.sample = SpeedSample()
        self.turn_id = ""
        self.session_id = ""
        self.start_ms = None
        self.end_ms = None
        self.boundary_ms = None
        self.seen = set()
        self.tools = deque(maxlen=64)
        self.last_window = None

    def clear_window(self):
        self.start_ms = self.end_ms = None

    def overlap(self):
        if not self.last_window:
            return 0
        start, end = self.last_window
        # Longest intersection, not a sum of concurrent tool durations.
        return max((max(0, min(end, b) - max(start, a)) for a, b in self.tools), default=0)

    def accept(self, record):
        if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
            return
        payload = record["payload"]
        kind = record.get("type")
        event = payload.get("type")
        if kind == "session_meta":
            self.session_id = str(payload.get("id") or "")
            return
        if payload.get("thread_id") and self.session_id and payload["thread_id"] != self.session_id:
            return
        if kind == "event_msg" and event == "task_started":
            turn_id = str(payload.get("turn_id") or "")
            if turn_id and turn_id == self.turn_id:
                return
            at_ms = timestamp_ms(record.get("timestamp"))
            if self.boundary_ms is not None and at_ms is not None and at_ms < self.boundary_ms:
                return
            self.turn_id = turn_id
            self.sample = SpeedSample()
            self.boundary_ms = at_ms
            self.clear_window()
            self.seen.clear()
            self.tools.clear()
            self.last_window = None
            return True
        if payload.get("turn_id") and self.turn_id and payload["turn_id"] != self.turn_id:
            return
        if kind == "event_msg" and event == "item_completed":
            item = payload.get("item")
            if not isinstance(item, dict):
                return
            start = nonnegative_integer(payload.get("started_at_ms"))
            end = nonnegative_integer(payload.get("completed_at_ms"))
            if start is None or end is None or end <= start:
                return
            if item.get("type") not in ("Reasoning", "AgentMessage"):
                if item.get("type") in ("CommandExecution", "McpToolCall", "DynamicToolCall",
                                         "FileChange", "WebSearch", "CollabAgentToolCall"):
                    self.tools.append((start, end))
                    overlap = self.overlap()
                    if overlap > self.sample.tool_overlap_ms:
                        self.sample = replace(self.sample, tool_overlap_ms=overlap)
                return
            if self.boundary_ms is not None and start < self.boundary_ms:
                return
            self.start_ms = start if self.start_ms is None else min(self.start_ms, start)
            self.end_ms = end if self.end_ms is None else max(self.end_ms, end)
        elif kind == "response_item":
            generated = event in ("reasoning", "function_call", "custom_tool_call")
            generated |= event == "message" and payload.get("role") == "assistant"
            at_ms = timestamp_ms(record.get("timestamp")) if generated else None
            if generated and at_ms is not None and (self.boundary_ms is None or at_ms >= self.boundary_ms):
                self.end_ms = at_ms if self.end_ms is None else max(self.end_ms, at_ms)
        elif kind == "token_usage_record":
            if ((self.turn_id and payload.get("turn_id") != self.turn_id)
                    or (self.session_id and payload.get("thread_id") != self.session_id)):
                return
            identifier = payload.get("response_id")
            if not isinstance(identifier, str) or not identifier or identifier in self.seen:
                return
            at_ms = timestamp_ms(record.get("timestamp"))
            if at_ms is not None and self.boundary_ms is not None and at_ms < self.boundary_ms:
                return
            self.seen.add(identifier)
            usage = payload.get("usage")
            output = nonnegative_integer(usage.get("output_tokens")) if isinstance(usage, dict) else None
            duration = None
            self.last_window = None
            if (at_ms is not None and self.start_ms is not None and self.end_ms is not None
                    and self.start_ms < self.end_ms <= at_ms):
                duration = self.end_ms - self.start_ms
                self.last_window = (self.start_ms, self.end_ms)
            # Missing timing makes this sample unknown, not the prior call's rate.
            self.sample = SpeedSample(output, duration, str(record.get("timestamp", "")),
                                      str(payload.get("turn_id", self.turn_id)), identifier, self.overlap())
            if at_ms is not None:
                self.boundary_ms = at_ms
            self.clear_window()
            return True


def speed_label(sample):
    rate = sample.tokens_per_second
    if rate is None:
        return "—"
    if rate >= 1000:
        return f"≈{rate / 1000:.1f}K"
    return f"≈{rate:.1f}"
