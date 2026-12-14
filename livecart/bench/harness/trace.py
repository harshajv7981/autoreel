"""Latency tracer: wall-clock spans per pipeline stage, written to trace.jsonl.

The trace is the only place wall-clock time is allowed. It never feeds a decision and
is never hashed; the report reads it for replay speed, consumer lag and stage latency.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager


class Tracer:
    def __init__(self) -> None:
        self.t0_ns = time.monotonic_ns()
        self.spans: list[dict] = []
        self._lock = threading.Lock()

    def rel_us(self, ns: int) -> int:
        return (ns - self.t0_ns) // 1000

    def add(self, stream: str, stage: str, segment: int | None, start_ns: int, end_ns: int) -> None:
        with self._lock:
            self.spans.append({"type": "span", "stream": stream, "stage": stage, "segment": segment,
                               "start_us": self.rel_us(start_ns), "dur_us": (end_ns - start_ns) // 1000})

    @contextmanager
    def span(self, stream: str, stage: str, segment: int | None = None):
        start = time.monotonic_ns()
        try:
            yield
        finally:
            self.add(stream, stage, segment, start, time.monotonic_ns())


class NullTracer(Tracer):
    def add(self, *args, **kwargs) -> None:  # noqa: D102
        pass
