"""Model-id suffixes -> upstream feature flags.

Why this exists: some frontends (Janitor AI, character-card sites, fixed client
presets) send ONLY a model name. They can't add ``enable_thinking`` /
``reasoning_effort`` / search fields to the request body, and there's no hook to
inject them. The one string the user CAN type is the model id, so we overload it:
``glm-5.2-max`` means "glm-5.2, reasoning_effort=max".

Suffix grammar — chainable, case-insensitive, order-independent (on a conflicting
axis the LAST suffix wins, so ``glm-5.2-max-nothink`` ends up with thinking off):

    -nothink    enable_thinking=false   (answer directly, skip the reasoning pass)
    -think      enable_thinking=true    (thinking on, upstream's own effort default)
    -low        reasoning_effort=low    (implies thinking on)
    -high       reasoning_effort=high   (implies thinking on)
    -max        reasoning_effort=max    (implies thinking on)
    -search     web search on           (auto_web_search + advanced-search MCP)
    -nosearch   web search off
    -deepsearch deep-web-search MCP server (model-driven deep search; no auto_web_search)

A BARE id (``glm-5.2``) sends no override at all, so z.ai applies its own
defaults — which is what you want unless you're deliberately steering.

Verified against the live ``prod-fe-1.1.88`` bundle + wire capture (2026-08-19):

  * ``reasoning_effort`` levels are per-model. The UI's vocabulary is
    ``["low","high","max"]``, but a model only offers what its
    ``info.meta.info.thinking_effort_level`` lists; without that field the UI
    falls back to ``["high","max"]``. glm-5.3 advertises all three (captured on
    the wire: ``reasoning_effort:"low"``), glm-5.2 still just high/max. Levels the
    model doesn't list are DROPPED rather than sent upstream.
  * The effort field is sent ONLY when the model advertises
    ``capabilities.reasoning_effort`` AND thinking is on. Models without the
    capability get ``-low``/``-high``/``-max`` dropped, not forwarded.
  * Search is NOT ``features.web_search`` — the UI hardcodes that to ``false``.
    It's ``features.auto_web_search=true`` plus a top-level
    ``mcp_servers:["advanced-search"]``, and the UI only adds advanced-search when
    thinking is also on. So search+thinking is a supported combination, not a
    conflict.
  * The 1.1.88 composer also exposes a per-model MCP server picker; models
    advertise ``mcpServerIds`` like ``["deep-web-search","ppt-maker",
    "vibe-coding","image-search","advanced-search"]`` and the selected names go
    top-level as ``mcp_servers``. ``-deepsearch`` selects the new
    ``deep-web-search`` server that way (requires ``capabilities.mcp``).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable

# The full level vocabulary the web UI knows (its Sfe array). A MODEL only
# offers what its info.meta.info.thinking_effort_level lists…
REASONING_LEVELS = ("low", "high", "max")
# …and models without that field fall back to the UI's default pair (its BT).
DEFAULT_EFFORT_LEVELS = ("high", "max")

# suffix token -> (axis, value). Axes are applied independently; a later suffix on
# the same axis overrides an earlier one.
_SUFFIX_AXES: dict[str, tuple[str, Any]] = {
    "nothink": ("thinking", False),
    "think": ("thinking", True),
    "low": ("effort", "low"),
    "high": ("effort", "high"),
    "max": ("effort", "max"),
    "search": ("search", True),
    "nosearch": ("search", False),
    "deepsearch": ("servers", ("deep-web-search",)),
}


@dataclass(frozen=True)
class Variant:
    """A parsed model id: the real upstream id plus the overrides to apply.

    ``None`` on any field means "no override — let z.ai decide".
    """

    model: str                       # upstream id, suffixes stripped
    thinking: bool | None = None
    effort: str | None = None        # "low" | "high" | "max"
    search: bool | None = None
    servers: tuple[str, ...] | None = None  # explicit mcp_servers selection
    suffixes: tuple[str, ...] = ()   # recognised suffixes, in the order given

    @property
    def requested_id(self) -> str:
        """The id as the client asked for it (what we echo back in responses)."""
        return "-".join((self.model, *self.suffixes)) if self.suffixes else self.model


def parse_variant(requested: str | None, known_ids: Iterable[str] = ()) -> Variant:
    """Split trailing feature suffixes off a requested model id.

    Suffixes are peeled from the RIGHT so a model whose own name ends in a suffix
    word still resolves: if ``known_ids`` contains the id we've currently peeled
    back to, we stop and treat the rest as part of the name. That also means an
    unknown-but-suffix-free id passes through untouched for the caller's own alias
    resolution to handle.
    """
    raw = (requested or "").strip()
    if not raw:
        return Variant(model=raw)

    known_low = {i.lower() for i in known_ids}
    parts = raw.split("-")
    found: list[str] = []
    # Peel while the tail is a known suffix AND what remains isn't itself a real id.
    while len(parts) > 1:
        tail = parts[-1].lower()
        if tail not in _SUFFIX_AXES:
            break
        if "-".join(parts).lower() in known_low:
            break  # the full remaining string IS a real model — don't cannibalise it
        found.append(tail)
        parts.pop()

    found.reverse()  # we peeled right-to-left; apply in the user's written order

    thinking: bool | None = None
    effort: str | None = None
    search: bool | None = None
    servers: tuple[str, ...] | None = None
    # Resolve in written order so the LAST suffix on an axis wins. The thinking and
    # effort axes are coupled: a level implies thinking on, and turning thinking off
    # drops any level — so which one came last decides the outcome.
    for tok in found:
        axis, value = _SUFFIX_AXES[tok]
        if axis == "effort":
            effort = value
            thinking = True
        elif axis == "thinking":
            thinking = value
            if value is False:
                effort = None
        elif axis == "servers":
            servers = tuple(value)
        else:
            search = value

    return Variant(model="-".join(parts), thinking=thinking, effort=effort,
                   search=search, servers=servers, suffixes=tuple(found))


def supports(caps: dict[str, Any] | None, name: str) -> bool:
    """Whether an upstream model's capability map advertises ``name``."""
    return bool((caps or {}).get(name))


def effort_levels(caps: dict[str, Any] | None) -> tuple[str, ...] | None:
    """Effort levels the model actually offers, or None when unknown.

    Mirrors the UI: the per-model ``thinking_effort_level`` list wins; a model
    without one falls back to the default high/max pair. Anything outside the
    UI's own low/high/max vocabulary is ignored.
    """
    if caps is None:
        return None
    listed = caps.get("effort_levels")
    if isinstance(listed, (list, tuple)) and listed:
        allowed = tuple(l for l in listed if l in REASONING_LEVELS)
        if allowed:
            return allowed
    return DEFAULT_EFFORT_LEVELS


def apply_capabilities(v: Variant, caps: dict[str, Any] | None) -> Variant:
    """Drop overrides the target model can't honour.

    Sending a field upstream rejects is worse than silently ignoring it: an
    unsupported ``reasoning_effort`` risks a 4xx/500 for the whole request, and a
    fixed client preset can't recover from that.
    """
    if caps is None:                       # unknown model — don't second-guess
        return v
    out = v
    if out.effort is not None:
        if not supports(caps, "reasoning_effort"):
            out = replace(out, effort=None)
        elif out.effort not in (effort_levels(caps) or REASONING_LEVELS):
            out = replace(out, effort=None)   # level not offered by this model
    if out.servers and not supports(caps, "mcp"):
        out = replace(out, servers=None)
    if out.thinking is False and not supports(caps, "skip_think"):
        # model can't skip its reasoning pass — leave upstream's default alone
        out = replace(out, thinking=None)
    if out.thinking and not supports(caps, "think"):
        out = replace(out, thinking=None)
    if out.search and not supports(caps, "web_search"):
        out = replace(out, search=None)
    return out


def variant_ids(model_id: str, caps: dict[str, Any] | None) -> list[str]:
    """Suffixed ids to advertise in /v1/models for one upstream model.

    Only combinations the model actually supports are listed, so a client browsing
    the list can't pick something that will be ignored. The bare id comes first.
    """
    ids = [model_id]
    think = supports(caps, "think")
    effort = supports(caps, "reasoning_effort")
    search = supports(caps, "web_search")
    mcp = supports(caps, "mcp")

    levels = effort_levels(caps) if effort else ()
    thinking_variants: list[str] = []
    if think and supports(caps, "skip_think"):
        thinking_variants.append("nothink")
    thinking_variants.extend(levels)

    ids.extend(f"{model_id}-{s}" for s in thinking_variants)
    if search:
        ids.append(f"{model_id}-search")
        # search pairs with a reasoning level (the UI's own combination)
        ids.extend(f"{model_id}-{s}-search" for s in thinking_variants)
    if mcp:
        ids.append(f"{model_id}-deepsearch")
    return ids
