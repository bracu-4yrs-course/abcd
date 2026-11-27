"""Async usage statistics — zero latency on the request path.

Every counter update is a plain in-memory operation (a few dict touches +
integer adds) that runs in the same event-loop tick as the request handling,
so the hot path never awaits anything.  Persistence happens in a background
task that snapshots the counters to SQLite every 30s and on shutdown; the
snapshot is reloaded on boot.  Aggregation is per-day + per-model + total,
all lock-free reads (single event loop; no threads mutate these dicts).

Tracked: requests (stream/non-stream), errors (by type), input/output tokens,
tool calls (by tool name), coding-mode (cd:) requests, and avg latency.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime
from typing import Any
from collections import deque

from . import db


# --------------------------------------------------------------------------- #
# hot path — no awaits, no locks (single-threaded event loop mutates)
# --------------------------------------------------------------------------- #

class Stats:
    def __init__(self) -> None:
        self.requests: int = 0
        self.errors: int = 0
        self.errors_by_type: dict[str, int] = {}
        self.input_tokens: int = 0
        self.output_tokens: int = 0
        self.tool_calls: int = 0
        self.tools_by_name: dict[str, int] = {}
        self.coding_requests: int = 0
        self.web_search_requests: int = 0
        self.streaming_requests: int = 0
        self._latency_sum: float = 0.0
        self._latency_n: int = 0
        self._start_ts: float = time.time()
        # per-day rollups: {"2026-08-21": {requests: …, …}}
        self.by_day: dict[str, dict[str, int]] = {}
        # per-model: {model_id: {requests, errors, in, out, tool_calls}}
        self.by_model: dict[str, dict[str, int]] = {}
        # per-egress: {egress key: {served, errors, last_error}} — which relay /
        # worker tab / tor circuit / direct connection served how many requests.
        self.by_egress: dict[str, dict[str, Any]] = {}
        # last N raw upstream error strings — the dashboard's retry-pattern box
        # wants REAL messages to copy-paste, not classified kinds
        self.recent_errors: deque = deque(maxlen=50)
        self._dirty = False

    # ---- hot-path mutators (call inside the request handler; no await) ----

    def request_start(self, model: str, *, coding: bool, stream: bool, search: bool) -> float:
        """Record a request; returns the monotonic start time for finish()."""
        self.requests += 1
        if coding:
            self.coding_requests += 1
        if stream:
            self.streaming_requests += 1
        if search:
            self.web_search_requests += 1
        day = datetime.now().strftime("%Y-%m-%d")
        d = self.by_day.setdefault(day, self._blank())
        d["requests"] += 1
        if coding:
            d["coding"] += 1
        m = self.by_model.setdefault(model, self._blank_model())
        m["requests"] += 1
        self._dirty = True
        return time.monotonic()

    def request_finish(self, start: float, *, error: str | None) -> None:
        if error:
            self.errors += 1
            self.errors_by_type[error] = self.errors_by_type.get(error, 0) + 1
            day = datetime.now().strftime("%Y-%m-%d")
            self.by_day.setdefault(day, self._blank())["errors"] += 1
        self._latency_sum += time.monotonic() - start
        self._latency_n += 1
        self._dirty = True

    def request_error(self, kind: str, model: str = "") -> None:
        """Error recorded from the stream layer (per upstream failure chunk)."""
        self.errors += 1
        self.errors_by_type[kind] = self.errors_by_type.get(kind, 0) + 1
        day = datetime.now().strftime("%Y-%m-%d")
        self.by_day.setdefault(day, self._blank())["errors"] += 1
        if model and model in self.by_model:
            self.by_model[model]["errors"] += 1
        self._dirty = True

    def request_done(self, start: float) -> None:
        """Latency-only close-out for the success path."""
        self._latency_sum += time.monotonic() - start
        self._latency_n += 1
        self._dirty = True

    def usage(self, model: str, prompt_tokens: int, completion_tokens: int) -> None:
        self.input_tokens += prompt_tokens
        self.output_tokens += completion_tokens
        day = datetime.now().strftime("%Y-%m-%d")
        d = self.by_day.setdefault(day, self._blank())
        d["input_tokens"] += prompt_tokens
        d["output_tokens"] += completion_tokens
        m = self.by_model.setdefault(model, self._blank_model())
        m["input_tokens"] += prompt_tokens
        m["output_tokens"] += completion_tokens
        self._dirty = True

    def tool_call(self, name: str, model: str = "") -> None:
        self.tool_calls += 1
        self.tools_by_name[name] = self.tools_by_name.get(name, 0) + 1
        day = datetime.now().strftime("%Y-%m-%d")
        self.by_day.setdefault(day, self._blank())["tool_calls"] += 1
        if model and model in self.by_model:
            self.by_model[model]["tool_calls"] += 1
        self._dirty = True

    def recent_error(self, message: str) -> None:
        """Record one RAW upstream error string (newest at the front) for the
        dashboard's last-errors window. Bounded, never breaks the caller."""
        try:
            msg = (message or "").strip()[:400]
            if msg:
                from datetime import datetime as _dt
                self.recent_errors.appendleft(
                    {"ts": _dt.now().strftime("%H:%M:%S"), "msg": msg})
        except Exception:
            pass

    def egress_result(self, egress_key: str, ok: bool, detail: str = "") -> None:
        """Per-egress outcome (relay / tor / worker / direct) — feeds the
        dashboard's per-relay request & error counters. Pure in-memory dict
        ops on the request path; persisted by the background flush."""
        try:
            if egress_key not in self.by_egress and len(self.by_egress) >= 300:
                # worker ids churn on every tab reconnect — bound the map by
                # dropping the 100 least-used entries before adding a new one.
                for k in sorted(self.by_egress,
                                key=lambda k: self.by_egress[k].get("served", 0)
                                + self.by_egress[k].get("errors", 0))[:100]:
                    del self.by_egress[k]
            m = self.by_egress.setdefault(egress_key, {"served": 0, "errors": 0})
            if ok:
                m["served"] += 1
            else:
                m["errors"] += 1
                if detail:
                    m["last_error"] = str(detail)[:140]
            self._dirty = True
        except Exception:
            pass

    # ---- read-side (admin API) ----

    @staticmethod
    def _blank() -> dict[str, int]:
        return {"requests": 0, "errors": 0, "coding": 0,
                "input_tokens": 0, "output_tokens": 0, "tool_calls": 0}

    @staticmethod
    def _blank_model() -> dict[str, int]:
        return {"requests": 0, "errors": 0, "input_tokens": 0,
                "output_tokens": 0, "tool_calls": 0}

    def snapshot(self) -> dict[str, Any]:
        """Full JSON-safe snapshot for the admin stats endpoint."""
        return {
            "totals": {
                "requests": self.requests,
                "errors": self.errors,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "tool_calls": self.tool_calls,
                "coding_requests": self.coding_requests,
                "web_search_requests": self.web_search_requests,
                "streaming_requests": self.streaming_requests,
                "avg_latency_ms": round(1000 * self._latency_sum / self._latency_n, 1)
                    if self._latency_n else 0,
                "uptime_hours": round((time.time() - self._start_ts) / 3600, 2),
            },
            "errors_by_type": dict(sorted(self.errors_by_type.items(),
                                           key=lambda kv: -kv[1])),
            "tools_by_name": dict(sorted(self.tools_by_name.items(),
                                         key=lambda kv: -kv[1])),
            "by_model": {k: dict(sorted(v.items(), key=lambda kv: -kv[1]))
                         for k, v in sorted(
                             self.by_model.items(),
                             key=lambda kv: -kv[1]["requests"])},
            "by_day": {k: self.by_day[k] for k in sorted(self.by_day, reverse=True)},
            "by_egress": {k: dict(v) for k, v in sorted(
                self.by_egress.items(),
                key=lambda kv: -(kv[1].get("served", 0) + kv[1].get("errors", 0)))},
            "recent_errors": list(self.recent_errors)[:5],
        }

    # ---- persistence ----

    def serialize(self) -> str:
        return json.dumps({
            "requests": self.requests, "errors": self.errors,
            "errors_by_type": self.errors_by_type,
            "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
            "tool_calls": self.tool_calls, "tools_by_name": self.tools_by_name,
            "coding_requests": self.coding_requests,
            "web_search_requests": self.web_search_requests,
            "streaming_requests": self.streaming_requests,
            "_latency_sum": self._latency_sum, "_latency_n": self._latency_n,
            "_start_ts": self._start_ts,
            "by_day": self.by_day, "by_model": self.by_model,
            "by_egress": self.by_egress,
        })

    def load(self, raw: str) -> None:
        try:
            d = json.loads(raw)
        except (json.JSONDecodeError, ValueError, TypeError):
            return
        self.requests = d.get("requests", 0)
        self.errors = d.get("errors", 0)
        self.errors_by_type = d.get("errors_by_type", {})
        self.input_tokens = d.get("input_tokens", 0)
        self.output_tokens = d.get("output_tokens", 0)
        self.tool_calls = d.get("tool_calls", 0)
        self.tools_by_name = d.get("tools_by_name", {})
        self.coding_requests = d.get("coding_requests", 0)
        self.web_search_requests = d.get("web_search_requests", 0)
        self.streaming_requests = d.get("streaming_requests", 0)
        self._latency_sum = d.get("_latency_sum", 0.0)
        self._latency_n = d.get("_latency_n", 0)
        self._start_ts = d.get("_start_ts", time.time())
        self.by_day = d.get("by_day", {})
        self.by_model = d.get("by_model", {})
        self.by_egress = d.get("by_egress", {})


stats = Stats()

_PERSIST_KEY = "stats_snapshot"
_flush_interval = 30.0
_task: asyncio.Task | None = None


def start_persistence() -> None:
    """Load the last snapshot and schedule the periodic flush task."""
    global _task
    raw = db.get_setting(_PERSIST_KEY)
    if raw:
        stats.load(raw)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop (e.g. imported by a test) — persistence disabled
    if _task is None or _task.done():
        _task = loop.create_task(_flush_loop())


async def _flush_loop() -> None:
    try:
        while True:
            await asyncio.sleep(_flush_interval)
            if stats._dirty:
                db.set_setting(_PERSIST_KEY, stats.serialize())
                stats._dirty = False
    except asyncio.CancelledError:
        if stats._dirty:
            db.set_setting(_PERSIST_KEY, stats.serialize())
        raise


def flush_now() -> None:
    """Synchronous final flush (shutdown hook)."""
    if stats._dirty:
        db.set_setting(_PERSIST_KEY, stats.serialize())
        stats._dirty = False
