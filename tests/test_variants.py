"""Unit checks for model-id suffix parsing (glm2api/variants.py).

Run: PYTHONPATH=. .venv/bin/python tests/test_variants.py
"""
from glm2api.variants import (Variant, apply_capabilities, parse_variant,
                              variant_ids)

KNOWN = ["glm-5.2", "GLM-5.1", "GLM-5-Turbo", "glm-4.7", "0727-360B-API"]

# capability maps mirroring what chat.z.ai /api/models actually returns
CAPS_52 = {"think": True, "skip_think": True, "reasoning_effort": True, "web_search": True}
CAPS_51 = {"think": True, "skip_think": True, "web_search": True}          # no effort
CAPS_45 = {"think": True, "web_search": False}                             # no skip_think
CAPS_NONE: dict = {}

# ---- bare ids pass through, no overrides ----------------------------------
v = parse_variant("glm-5.2", KNOWN)
assert v.model == "glm-5.2", v
assert (v.thinking, v.effort, v.search) == (None, None, None), v
assert v.suffixes == (), v
assert v.requested_id == "glm-5.2"

# ---- reasoning levels ------------------------------------------------------
v = parse_variant("glm-5.2-max", KNOWN)
assert v.model == "glm-5.2" and v.effort == "max", v
assert v.thinking is True, "an effort level implies thinking on"
assert v.requested_id == "glm-5.2-max"

v = parse_variant("glm-5.2-high", KNOWN)
assert (v.model, v.effort, v.thinking) == ("glm-5.2", "high", True), v

# ---- nothink ---------------------------------------------------------------
v = parse_variant("glm-5.2-nothink", KNOWN)
assert v.model == "glm-5.2" and v.thinking is False and v.effort is None, v

v = parse_variant("GLM-5.1-nothink", KNOWN)
assert v.model == "GLM-5.1" and v.thinking is False, v

# explicit think with no level: thinking on, effort left to upstream
v = parse_variant("glm-5.2-think", KNOWN)
assert v.thinking is True and v.effort is None, v

# ---- search ----------------------------------------------------------------
v = parse_variant("glm-5.2-search", KNOWN)
assert v.model == "glm-5.2" and v.search is True, v
assert v.thinking is None, "search alone must not force thinking on"

# search + reasoning together (upstream's own supported combination)
v = parse_variant("glm-5.2-max-search", KNOWN)
assert (v.model, v.effort, v.search, v.thinking) == ("glm-5.2", "max", True, True), v
assert v.requested_id == "glm-5.2-max-search"

# order independence
a = parse_variant("glm-5.2-search-high", KNOWN)
b = parse_variant("glm-5.2-high-search", KNOWN)
assert (a.effort, a.search) == (b.effort, b.search) == ("high", True), (a, b)

v = parse_variant("glm-5.2-nosearch", KNOWN)
assert v.search is False, v

# ---- conflicts: last suffix on an axis wins --------------------------------
v = parse_variant("glm-5.2-max-nothink", KNOWN)
assert v.thinking is False, v
assert v.effort is None, "effort must be dropped when thinking is explicitly off"

v = parse_variant("glm-5.2-nothink-max", KNOWN)
assert v.thinking is True and v.effort == "max", v

v = parse_variant("glm-5.2-high-max", KNOWN)
assert v.effort == "max", "later level wins"

# ---- case insensitivity ----------------------------------------------------
v = parse_variant("GLM-5.2-MAX", KNOWN)
assert v.effort == "max", v
assert v.model == "GLM-5.2", "model case is preserved for the caller to resolve"

# ---- a real id must never be cannibalised ----------------------------------
# nothing in the live lineup ends in a suffix word, but guard the mechanism:
v = parse_variant("model-max", ["model-max"])
assert v.model == "model-max" and v.effort is None, "known id wins over suffix peel"
v = parse_variant("model-max", [])
assert v.model == "model" and v.effort == "max", "unknown id still peels"

# unknown model with no suffix is untouched (caller's alias table handles it)
v = parse_variant("glm-4.6", KNOWN)
assert v.model == "glm-4.6" and v.suffixes == (), v

# empty / None
assert parse_variant(None, KNOWN).model == ""
assert parse_variant("", KNOWN).model == ""

# ---- capability gating -----------------------------------------------------
# glm-5.2 supports everything
v = apply_capabilities(parse_variant("glm-5.2-max-search", KNOWN), CAPS_52)
assert (v.effort, v.search, v.thinking) == ("max", True, True), v

# GLM-5.1 has no reasoning_effort -> level dropped, thinking kept
v = apply_capabilities(parse_variant("GLM-5.1-max", KNOWN), CAPS_51)
assert v.effort is None, "unsupported effort must be dropped, not sent"
assert v.thinking is True, v

# a model without skip_think can't be told to stop thinking
v = apply_capabilities(parse_variant("0727-360B-API-nothink", KNOWN), CAPS_45)
assert v.thinking is None, "no skip_think -> leave upstream default"

# search dropped when unsupported
v = apply_capabilities(parse_variant("0727-360B-API-search", KNOWN), CAPS_45)
assert v.search is None, v

# unknown capabilities -> don't second-guess
v0 = parse_variant("glm-5.2-max", KNOWN)
assert apply_capabilities(v0, None) == v0

# empty caps map drops everything steerable
v = apply_capabilities(parse_variant("glm-4-flash-max-search", []), CAPS_NONE)
assert (v.effort, v.search) == (None, None), v

# ---- advertised ids --------------------------------------------------------
ids = variant_ids("glm-5.2", CAPS_52)
assert ids[0] == "glm-5.2", "bare id first"
for want in ("glm-5.2-nothink", "glm-5.2-high", "glm-5.2-max",
             "glm-5.2-search", "glm-5.2-max-search", "glm-5.2-high-search"):
    assert want in ids, f"missing {want} in {ids}"
assert len(ids) == len(set(ids)), "no duplicates"

ids = variant_ids("GLM-5.1", CAPS_51)
assert "GLM-5.1-nothink" in ids and "GLM-5.1-search" in ids
assert not any(i.endswith("-max") or i.endswith("-high") for i in ids), \
    "must not advertise effort levels a model lacks"

ids = variant_ids("0727-360B-API", CAPS_45)
assert ids == ["0727-360B-API"], f"no skip_think/search -> bare only, got {ids}"

ids = variant_ids("glm-4-flash", CAPS_NONE)
assert ids == ["glm-4-flash"], ids

print("variants: OK")
