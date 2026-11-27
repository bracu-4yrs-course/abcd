"""Translate chat.z.ai's ``chat:completion`` SSE stream into OpenAI shapes.

Upstream wire format (one JSON object per ``data:`` line, frames split on
``\\n\\n``)::

    {"type":"chat:completion","data":{ ... inner ... }}

The inner object carries a ``phase`` discriminator:

  * phase "thinking"   -> reasoning tokens  (delta_content)  -> OpenAI reasoning_content
  * phase "answer"     -> final answer      (delta_content)  -> OpenAI content
  * phase "tool_call"  -> streaming function call (delta_name / delta_arguments)
  * phase "tool_response" -> tool result (internal; not surfaced to the client)
  * usage              -> {prompt_tokens, completion_tokens, total_tokens}
  * done:true / phase "done" -> stream terminator (no [DONE] sentinel upstream)

Incremental text normally arrives as ``delta_content``; occasionally as a full
``content`` (replace) or an ``edit_content`` + ``edit_index`` splice.  We keep an
authoritative buffer per channel and stream only the newly-appended suffix, which
makes delta / full / append-edit all behave correctly (a true mid-text splice
degrades gracefully but the final aggregate stays correct).
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from .debug import _cut, dbg

_DETAILS_OPEN = re.compile(r'<details\b[^>]*type="reasoning"[^>]*>', re.S)

# With web search on, upstream streams its tool transcript inline in the SAME
# buffer as the prose, addressed by absolute edit_index across ALL phases:
#   <glm_block tool_call_name="search">{...5KB of JSON...}</glm_block>\n\nThe answer…
# That's UI scaffolding, not model output, so it must never reach the caller as
# content. An unterminated block (still mid-stream) is stripped too.
_GLM_BLOCK = re.compile(r"<glm_block\b.*?(?:</glm_block>|$)", re.S)
# Citation chips the search UI renders as footnotes (【turn0search3】). They point
# at results we don't return, so they're noise in an API response.
_CITATION = re.compile(r"【[^】]*】")
# Mid-stream a chip can be half-delivered ("…final. 【turn"), and the closing 】
# arrives in a later event. Without this the fragment gets streamed to the client
# and can never be taken back.
_CITATION_PARTIAL = re.compile(r"【[^】]*$")
# Search + thinking interleaves reasoning INTO the shared display buffer as one or
# more <details type="reasoning"> blocks (rumination re-searches, so there can be
# several). Legacy mode doesn't engage — the first text event is a <glm_block>, not
# a <details> — so these must be pulled out of the answer separately.
_DETAILS_BLOCK = re.compile(r'<details\b[^>]*type="reasoning"[^>]*>(.*?)(?:</details>|$)', re.S)
_BLANK_RUN = re.compile(r"\n{3,}")


def _has_scaffolding(buf: str) -> bool:
    """Quick test: does this buffer need expensive regex stripping?"""
    return "<" in buf or "【" in buf


def extract_details_reasoning(text: str) -> str:
    """Concatenate the reasoning carried by any <details> blocks in ``text``."""
    if not text or "<details" not in text:
        return ""
    parts = [_clean_reasoning(m.group(1)) for m in _DETAILS_BLOCK.finditer(text)]
    return "\n\n".join(p for p in parts if p)


def strip_display_blocks(text: str) -> str:
    """Remove upstream's inline scaffolding (tool transcript, reasoning blocks,
    citation chips) leaving only the prose the caller asked for."""
    if not text:
        return text
    if "<glm_block" in text:
        text = _GLM_BLOCK.sub("", text)
    if "<details" in text:
        text = _DETAILS_BLOCK.sub("", text)
    if "【" in text:
        text = _CITATION.sub("", text)
        text = _CITATION_PARTIAL.sub("", text)
    # removing inline blocks leaves runs of blank lines behind
    return _BLANK_RUN.sub("\n\n", text).strip()


def _clean_reasoning(inner: str) -> str:
    """Strip the <summary> and leading blockquote '> ' markers the legacy UI uses."""
    inner = re.sub(r"<summary[^>]*>.*?</summary>", "", inner, flags=re.S)
    lines = [re.sub(r"^\s*>\s?", "", ln) for ln in inner.split("\n")]
    return "\n".join(lines).strip()


def split_legacy(raw: str) -> tuple[str, str]:
    """Split a legacy single-buffer body into (reasoning, answer).

    Legacy responses (e.g. glm-4.7) put the chain-of-thought inside a
    ``<details type="reasoning">...</details>`` (or ``<think>...</think>``) block
    in the same buffer as the answer; the answer is whatever sits outside it.
    Handles a not-yet-closed block during streaming (answer empty until it closes).
    """
    mo = _DETAILS_OPEN.search(raw)
    if mo:
        start, open_start, close_tag = mo.end(), mo.start(), "</details>"
    else:
        idx = raw.find("<think>")
        if idx == -1:
            # No reasoning wrapper at all: it's all answer. Search responses land
            # here — their <glm_block> transcript has to come out of the text.
            return "", strip_display_blocks(raw)
        start, open_start, close_tag = idx + len("<think>"), idx, "</think>"
    cidx = raw.find(close_tag, start)
    if cidx == -1:
        inner, after = raw[start:], ""
    else:
        inner, after = raw[start:cidx], raw[cidx + len(close_tag):]
    answer = (raw[:open_start] + after).strip()
    return _clean_reasoning(inner), strip_display_blocks(answer)


def _new_buffer(cur: str, inner: dict[str, Any]) -> str:
    """Apply one inner update to a text channel buffer."""
    if inner.get("edit_content") is not None:
        idx = inner.get("edit_index") or 0
        return cur[:idx] + str(inner["edit_content"])
    if inner.get("content") is not None:
        return str(inner["content"])
    if inner.get("delta_content"):
        return cur + str(inner["delta_content"])
    return cur


class OpenAITranslator:
    """Stateful converter.  Feed inner ``chat:completion`` data objects; collect
    OpenAI streaming-chunk dicts, or read the aggregated message at the end."""

    def __init__(self, model: str, completion_id: str, created: int, include_usage: bool,
                 tool_parser=None, fallback_nudge=None):
        self.model = model
        self.id = completion_id
        self.created = created
        self.include_usage = include_usage
        self._tool_parser = tool_parser  # coding.ToolParser | None
        self._clean_content = ""      # content-only buffer (parser strips tool calls)
        self._client_tool = False     # parser emitted a tool call this turn
        # Always-tool fallback: callable(level, last_text) -> nudge tool-call
        # dict, or None.  When set and the stream ends without ANY tool call,
        # _finish_chunks injects the synthetic nudge call (see coding.py).
        self._fallback_nudge = fallback_nudge

        self._role_sent = False
        self._answer = ""
        self._answer_sent = 0
        self._reasoning = ""
        self._reasoning_sent = 0
        # Legacy single-buffer mode (glm-4.7 etc.): reasoning + answer share one
        # buffer with <details>/<think> wrapping.  None until first text event.
        self._legacy: bool | None = None
        self._raw = ""
        # tool_call_id -> {"index", "id", "name", "arguments"}
        self._tools: dict[str, dict[str, Any]] = {}
        self._tool_order: list[str] = []
        self.usage: dict[str, Any] | None = None
        self.finished = False

    # ---- streaming ----------------------------------------------------------
    def _chunk(self, delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    def _role_prefix(self, delta: dict[str, Any]) -> dict[str, Any]:
        if not self._role_sent:
            self._role_sent = True
            return {"role": "assistant", **delta}
        return delta

    _TEXT_KEYS = ("delta_content", "content", "edit_content")

    def feed(self, inner: dict[str, Any]) -> list[dict[str, Any]]:
        """Process one inner object; return OpenAI chunks to emit (possibly empty)."""
        out: list[dict[str, Any]] = []
        if not isinstance(inner, dict) or self.finished:
            return out

        if inner.get("usage"):
            self.usage = inner["usage"]
            try:  # async usage accounting — never break the stream on stats
                from .stats import stats
                stats.usage(getattr(self, "model", ""),
                            int(self.usage.get("prompt_tokens") or 0),
                            int(self.usage.get("completion_tokens") or 0))
            except Exception:
                pass

        phase = inner.get("phase") or "other"
        has_error = inner.get("error") is not None
        has_text = any(inner.get(k) is not None for k in self._TEXT_KEYS)
        # A REAL function call carries delta_name/delta_arguments. Web search also
        # uses phase "tool_call", but only to splice its <glm_block> transcript into
        # the shared display buffer — those carry text and no name/arguments. Routing
        # those to the tool-call handler (as we used to) both invented empty
        # tool_calls AND skipped their edit_index, desynchronising every later splice
        # so the search JSON landed in `content` and the prose was lost.
        is_real_tool_call = bool(inner.get("delta_name") or inner.get("delta_arguments"))

        if has_error:
            pass  # errors are surfaced by the client layer, never as content
        elif phase == "tool_call" and is_real_tool_call:
            out.extend(self._feed_tool_call(inner))
        elif has_text:
            if self._legacy is None:
                first = inner.get("edit_content")
                if first is None:
                    first = inner.get("content")
                if first is None:
                    first = inner.get("delta_content") or ""
                stripped = str(first).lstrip()
                self._legacy = (stripped.startswith("<details")
                                or stripped.startswith("<think")
                                or stripped.startswith("<glm_block"))
            if self._legacy:
                out.extend(self._feed_legacy(inner))
            else:
                # Structured mode: thinking channel is selected ONLY by
                # phase=="thinking"; every other phase (answer/other/done) patches
                # the answer channel — edit_content splices arrive with phase "other".
                out.extend(self._emit_structured(inner, reasoning=(phase == "thinking")))

        if inner.get("done") or phase == "done":
            out.extend(self._finish_chunks())
        return out

    def _emit_structured(self, inner: dict[str, Any], *, reasoning: bool) -> list[dict[str, Any]]:
        if reasoning:
            self._reasoning = _new_buffer(self._reasoning, inner)
            return self._suffix("reasoning_content", self._reasoning,
                                self._reasoning_sent, _is_reasoning=True)
        # Keep the RAW buffer authoritative (later splices address it by absolute
        # index), but only ever emit the display text.
        self._answer = _new_buffer(self._answer, inner)
        out: list[dict[str, Any]] = []
        # Search+thinking embeds <details> reasoning in this same buffer; route it
        # to the reasoning channel instead of dropping it on the floor.
        if "<details" in self._answer:
            embedded = extract_details_reasoning(self._answer)
            if embedded and embedded != self._reasoning:
                self._reasoning = embedded
                out.extend(self._suffix("reasoning_content", self._reasoning,
                                        self._reasoning_sent, _is_reasoning=True))
        out.extend(self._emit_content(self.answer_text, "_answer_sent"))
        return out

    @property
    def answer_text(self) -> str:
        """Answer with upstream's inline scaffolding (tool transcript, reasoning
        blocks, citation chips) removed.

        Fast path matters: this is evaluated on EVERY delta, so a plain answer (the
        overwhelming majority — no search, no embedded blocks) must not pay for a
        regex sweep of the whole buffer. Scanning unconditionally made streaming
        O(n²) in the reply length: ~1ms per delta at 60k chars, i.e. seconds of CPU
        burnt on a long reply."""
        buf = self._answer
        if not _has_scaffolding(buf):
            return buf.strip() if (buf[:1].isspace() or buf[-1:].isspace()) else buf
        return strip_display_blocks(buf)

    def _feed_legacy(self, inner: dict[str, Any]) -> list[dict[str, Any]]:
        # All text events (any phase) edit ONE shared buffer; then split it.
        self._raw = _new_buffer(self._raw, inner)
        reasoning, answer = split_legacy(self._raw)
        # split_legacy only understands the FIRST reasoning block. Search+rumination
        # emits several (it re-searches, thinking again each time), and the extra
        # blocks would otherwise be stripped from the answer and lost — so collect
        # every block when there's more than one.
        if self._raw.count("<details") > 1:
            multi = extract_details_reasoning(self._raw)
            if multi:
                reasoning = multi
        out: list[dict[str, Any]] = []
        self._reasoning = reasoning
        out.extend(self._suffix("reasoning_content", reasoning, self._reasoning_sent,
                                _is_reasoning=True))
        self._answer = answer
        out.extend(self._emit_content(answer, "_answer_sent"))
        return out

    def _suffix(self, key: str, full: str, sent: int, *, _is_reasoning: bool) -> list[dict[str, Any]]:
        if len(full) <= sent:
            if _is_reasoning:
                self._reasoning_sent = len(full)
            else:
                self._answer_sent = len(full)
            return []
        suffix = full[sent:]
        if _is_reasoning:
            self._reasoning_sent = len(full)
        else:
            self._answer_sent = len(full)
        return [self._chunk(self._role_prefix({key: suffix}))]

    def _emit_content(self, full: str, sent_key: str) -> list[dict[str, Any]]:
        """Emit content delta, routing through the tool parser when active."""
        sent = getattr(self, sent_key)
        if len(full) <= sent:
            setattr(self, sent_key, len(full))
            return []
        suffix = full[sent:]
        setattr(self, sent_key, len(full))
        if self._tool_parser:
            self._tool_parser.feed(suffix)
            return self._parser_events(self._tool_parser.consume())
        return [self._chunk(self._role_prefix({"content": suffix}))]

    def _parser_events(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Convert ToolParser events to OpenAI streaming chunks."""
        out: list[dict[str, Any]] = []
        for ev in events:
            if ev["type"] == "content":
                dbg("parser", ev="content", delta=_cut(ev["delta"]))
                self._clean_content += ev["delta"]
                out.append(self._chunk(self._role_prefix({"content": ev["delta"]})))
            elif ev["type"] == "tool_call":
                name = ev["name"]
                args = ev["arguments"]
                dbg("parser", ev="tool_call", name=name, args=_cut(args, 400))
                try:  # async tool-call accounting
                    from .stats import stats
                    stats.tool_call(name, getattr(self, "model", ""))
                except Exception:
                    pass
                tcid = f"call_{len(self._tool_order)}"
                idx = len(self._tool_order)
                self._tools[tcid] = {"index": idx, "id": tcid, "name": name, "arguments": args}
                self._tool_order.append(tcid)
                self._client_tool = True
                fn: dict[str, Any] = {"name": name, "arguments": args}
                delta = {"tool_calls": [{"index": idx, "id": tcid, "type": "function", "function": fn}]}
                out.append(self._chunk(self._role_prefix(delta)))
        return out

    def _feed_tool_call(self, inner: dict[str, Any]) -> list[dict[str, Any]]:
        meta = inner.get("metadata") or {}
        tcid = meta.get("tool_call_id") or inner.get("tool_call_id") or f"call_{len(self._tool_order)}"
        name = inner.get("delta_name") or ""
        args = inner.get("delta_arguments") or ""

        if tcid not in self._tools:
            idx = len(self._tool_order)
            self._tools[tcid] = {"index": idx, "id": tcid, "name": name, "arguments": args}
            self._tool_order.append(tcid)
            fn: dict[str, Any] = {"name": name, "arguments": args}
            delta = {"tool_calls": [{"index": idx, "id": tcid, "type": "function", "function": fn}]}
            return [self._chunk(self._role_prefix(delta))]

        # continuation: append argument fragment
        rec = self._tools[tcid]
        rec["arguments"] += args
        if name and not rec["name"]:
            rec["name"] = name
        if not args and not name:
            return []
        fn = {}
        if name:
            fn["name"] = name
        if args:
            fn["arguments"] = args
        delta = {"tool_calls": [{"index": rec["index"], "function": fn}]}
        return [self._chunk(delta)]

    def _finish_reason(self) -> str:
        if self._tool_order and not self.answer_text:
            return "tool_calls"
        # Client-side tool calls via the parser: the model was instructed to
        # output ONLY a tool call, so if the parser emitted one, the finish
        # reason is tool_calls regardless of what's in the answer buffer.
        if self._client_tool:
            return "tool_calls"
        return "stop"

    @property
    def started(self) -> bool:
        """Whether any text has been emitted to the caller yet.

        Drives the retry decision on a truncated upstream stream: retrying after
        text has shipped would duplicate it in the client's transcript.
        """
        return bool(self._answer_sent or self._reasoning_sent or self._tool_order)

    def truncated_chunks(self, reason: str) -> list[dict[str, Any]]:
        """Close out a stream that upstream cut short.

        Uses finish_reason "length" (not "stop") plus an ``error`` field, so a
        client can TELL the reply is incomplete instead of treating a half-written
        answer as final."""
        if self.finished:
            return []
        self.finished = True
        chunk = self._chunk({}, finish_reason="length")
        chunk["error"] = {"message": f"upstream truncated the response: {reason}",
                          "type": "truncated"}
        if self.include_usage and self.usage is not None:
            chunk["usage"] = self.usage
        return [chunk]

    def _finish_chunks(self) -> list[dict[str, Any]]:
        if self.finished:
            return []
        self.finished = True
        # Flush any remaining parser state.
        if self._tool_parser:
            remaining = self._parser_events(self._tool_parser.flush())
            if remaining:
                final = self._chunk({}, finish_reason=self._finish_reason())
                if self.include_usage and self.usage is not None:
                    final["usage"] = self.usage
                return remaining + [final]
        if (self._fallback_nudge and not self._tool_order
                and self._client_tool is False):
            # Always-tool fallback: the stream ended with no tool call.  Emit
            # the synthetic nudge as a proper tool_calls chunk so the harness
            # feeds it back and the loop self-corrects.
            from .debug import dbg
            nudge = self._fallback_nudge(current=self._clean_content or self.answer_text)
            if nudge:
                dbg("fallback", action="nudge", name=nudge["name"])
                tc = {"index": 0, "id": "call_fallback_0", "type": "function",
                      "function": {"name": nudge["name"],
                                   "arguments": nudge["arguments"]}}
                first = self._chunk(self._role_prefix({"tool_calls": [tc]}))
                final = self._chunk({}, finish_reason="tool_calls")
                if self.include_usage and self.usage is not None:
                    final["usage"] = self.usage
                return [first, final]
        chunk = self._chunk({}, finish_reason=self._finish_reason())
        if self.include_usage and self.usage is not None:
            chunk["usage"] = self.usage
        return [chunk]

    # ---- non-streaming ------------------------------------------------------
    def aggregate_message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {"role": "assistant"}
        if self._tool_parser:
            # Parser mode: use the content-only buffer (tool calls are stripped).
            msg["content"] = self._clean_content if self._clean_content else (None if self._tool_order else "")
        else:
            msg["content"] = self.answer_text if self.answer_text else (None if self._tool_order else "")
        if self._reasoning:
            msg["reasoning_content"] = self._reasoning
        if self._tool_order:
            msg["tool_calls"] = [
                {
                    "id": self._tools[t]["id"],
                    "type": "function",
                    "function": {
                        "name": self._tools[t]["name"],
                        "arguments": self._tools[t]["arguments"],
                    },
                }
                for t in self._tool_order
            ]
        elif (self._fallback_nudge and self._client_tool is False
              and (self._tool_parser is not None)):
            # Always-tool fallback, non-streaming: attach the nudge call.
            from .debug import dbg
            nudge = self._fallback_nudge(current=self._clean_content or self.answer_text)
            if nudge:
                dbg("fallback", action="nudge", name=nudge["name"])
                msg["tool_calls"] = [{
                    "id": "call_fallback_0", "type": "function",
                    "function": {"name": nudge["name"],
                                 "arguments": nudge["arguments"]},
                }]
        return msg

    def completion_object(self) -> dict[str, Any]:
        obj = {
            "id": self.id,
            "object": "chat.completion",
            "created": self.created,
            "model": self.model,
            "choices": [
                {
                    "index": 0,
                    "message": self.aggregate_message(),
                    "finish_reason": self._finish_reason(),
                }
            ],
        }
        obj["usage"] = self.usage or {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        return obj


def feed_all(translator: OpenAITranslator, inners: Iterable[dict[str, Any]]) -> None:
    for inner in inners:
        translator.feed(inner)
