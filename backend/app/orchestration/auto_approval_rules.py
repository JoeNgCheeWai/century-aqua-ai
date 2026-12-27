"""
AUTO-APPROVAL RULES for a COO quality-gate REJECTION on the boardroom path (SYSTEM_MANUAL 8.8). An explicit, deterministic rule set: no model call, no randomness.

    AutoApprovalRules.should_auto_approve(violations)   ->  (should_approve, reason, metadata)
    AutoApprovalRules.classify_violation(violation)     ->  "major" | "minor"

WHAT IT DECIDES. The COO gate (api/boardroom.coo_quality_gate) judges a report and, when it rejects, lists violations ({type, detail}). A MAJOR violation is a fabrication that undermines trust (an invented
confidence figure, a claim given to the wrong specialist, an invented number, date or source, a contradiction of the source). A MINOR one is "helpful" behaviour that does not cross into fabrication (a
logical inference, an over-generalisation, narrative smoothing, a paraphrase). A rejection whose violations are ALL minor may be auto-approved; any major one keeps the rejection.

FAIL CLOSED. The classifier is a heuristic over the violation's text. A violation it cannot place is MAJOR (``UNCLEAR``): an unrecognised wording never lets a report through. The first draft of these
rules defaulted to minor; run on sample violations written in the gate's own wording (an invented cost, a softened hard constraint, an instruction hidden in the memo, a confidence the specialist never
stated) it called every one minor, so the default was reversed. Flip ``UNCLEAR`` to tune, and read SYSTEM_MANUAL 8.8 first. A violation the COO typed ``constraint`` (a hard constraint was softened) or
``other`` (for example an instruction hidden in the memo), or that CODE raised (``gap_not_disclosed``, ``format``), is always major whatever its text says.

SWITCH. Off unless ENABLE_GATE_AUTO_APPROVAL is on/true/1/yes (read on every call). Off, nothing here runs and the gate is exactly what it was. The caller (api/boardroom) also refuses to auto-approve
when the verdict was not the COO model's, listed no violation, or the decision row could not be written: every auto-approval is audited, or it does not happen.
"""

from __future__ import annotations

import os
import re
from typing import Any

ENABLE_ENV = "ENABLE_GATE_AUTO_APPROVAL"
_ON = ("on", "true", "1", "yes")
MAJOR, MINOR = "major", "minor"
UNCLEAR = MAJOR  # what a violation the rules cannot place is treated as. MAJOR = fail closed. Changing it to MINOR is an owner decision (SYSTEM_MANUAL 8.8).
KNOWN_TYPES = ("faithfulness", "constraint", "other", "gap_not_disclosed", "format")
PROTECTED_TYPES = ("constraint", "other", "gap_not_disclosed", "format")  # always major: they are not the "helpful inference" kind
UNCLASSIFIED, PROTECTED = "unclassified", "protected_type"

_AGENT = "cao|cmo|coo|cto|cso"
# (kind, pattern), read against the violation's detail in lower case. MAJOR is looked at first. The spec's own phrases are all here; the others are the gate's real wording.
_MAJOR_RULES = (
    ("fabricated_confidence", re.compile(r"\b(?:states?|stated|gives?|gave|reports?|reported|offers?|offered)\s+no\s+confidence|\bno\s+(?:stated\s+)?confidence\b|confidence[^.]{0,40}\b(?:not|never)\s+stated|invented\s+(?:confidence|percent)")),
    ("wrong_attribution", re.compile(rf"wrong\s+(?:agent|domain|specialist|executive)|\bmis-?attribut|\battribut\w*\b[^.]{{0,80}}\bto\b[^.a-z]{{0,6}}\b(?:{_AGENT})\b|\b(?:comes?|came|belongs?)\s+(?:from|to)\s+the\s+(?:{_AGENT})\b")),
    ("hallucinated_data", re.compile(r"never stated|no domain answers?\s+(?:shows?|gives?|states?|contains?|supports?|mentions?)|not stated by any|not (?:in|given by|supported by|found in) any (?:domain )?answer|not supported by any|\bfabricat|\binvent|does not appear in any")),
    ("contradicts_source", re.compile(r"\bcontradict")),
)
_MINOR_RULES = (
    ("logical_inference", re.compile(r"inference|\binferred\b|\binfers?\b|not explicitly|extends? beyond|memo's own")),
    ("over_generalization", re.compile(r"blanket claim|over-?generali[sz]|\bgenerali[sz]\w*|\bno specialists?\b|\bnone of the (?:specialists|domains|executives)\b|\b(?:all|every) (?:the )?(?:specialists|executives|domains)\b|\bthe specialists (?:all )?agree")),
    ("narrative_coherence", re.compile(r"partly to the wrong frame|\bnarrative\b|\bfills? (?:in )?(?:the |a )?gaps?\b|\bsmooth")),
    ("reasonable_paraphrase", re.compile(r"\bparaphras|\brewor(?:ded|ding)\b")),
)


def enabled() -> bool:
    """True only when ENABLE_GATE_AUTO_APPROVAL is on/true/1/yes. Read on every call, so the Render dashboard switches it at once."""
    return os.getenv(ENABLE_ENV, "").strip().lower() in _ON


class AutoApprovalRules:
    """Pre-defined rules for automatic COO gate decisions. See the module note."""

    # Major violations: fabrications that undermine trust
    MAJOR_VIOLATION_TYPES = [
        "fabricated_confidence",  # invented percentages not in the source
        "wrong_attribution",  # claiming agent X said what agent Y said
        "hallucinated_data",  # invented numbers, dates, sources
        "contradicts_source",  # directly contradicts the source material
    ]
    # Minor violations: "helpful" behaviour that does not cross into fabrication
    MINOR_VIOLATION_TYPES = [
        "logical_inference",  # connecting concepts that are not explicitly linked
        "over_generalization",  # "no specialist" when only some did not mention it
        "narrative_coherence",  # filling gaps for readability
        "reasonable_paraphrase",  # slight rewording that keeps the meaning
    ]
    UNCLEAR = UNCLEAR

    @classmethod
    def enabled(cls) -> bool:
        return enabled()

    @classmethod
    def classify(cls, violation: Any) -> tuple[str, str]:
        """("major" | "minor", kind) for ONE violation. Pure; never raises. A violation that is not a {type, detail} object is major."""
        if not isinstance(violation, dict):
            return MAJOR, UNCLASSIFIED
        if cls.type_of(violation) in PROTECTED_TYPES:
            return MAJOR, PROTECTED
        detail = violation.get("detail")
        text = detail.lower() if isinstance(detail, str) else ""
        for kind, pattern in _MAJOR_RULES:  # fabrications first: a sentence that is both an inference AND an invention is an invention
            if pattern.search(text):
                return MAJOR, kind
        for kind, pattern in _MINOR_RULES:
            if pattern.search(text):
                return MINOR, kind
        return cls.UNCLEAR, UNCLASSIFIED

    @classmethod
    def classify_violation(cls, violation: dict) -> str:
        """"major" or "minor". A heuristic over the violation's text (and, for the protected types, its type): fabrications are major, helpful inferences are minor, and what it cannot place is UNCLEAR (major)."""
        return cls.classify(violation)[0]

    @staticmethod
    def type_of(violation: Any) -> str:
        """The violation's type, lower case, and only from KNOWN_TYPES (anything else is "other"): the type is model text, so only a known word is ever recorded."""
        kind = violation.get("type") if isinstance(violation, dict) else None
        kind = kind.strip().lower() if isinstance(kind, str) else ""
        return kind if kind in KNOWN_TYPES else "other"

    @classmethod
    def should_auto_approve(cls, violations: list) -> tuple[bool, str, dict]:
        """
        Should a rejected report be auto-approved? (should_approve, reason, metadata). Yes only when EVERY violation is minor. No violations at all is also a yes, as specified; the caller
        never asks about a REJECTION that listed none (api/boardroom treats that as not eligible). The metadata holds counts, the violation TYPES and the kinds, never the violations' text.
        """
        items = violations if isinstance(violations, list) else None
        if items is None:  # not a list: nothing can be said to be minor
            return False, "major_violations_present", {"major_count": 1, "minor_count": 0, "violation_types": [], "kinds": [UNCLASSIFIED]}
        major_count = minor_count = 0
        kinds: list[str] = []
        for violation in items:
            severity, kind = cls.classify(violation)
            kinds.append(kind)
            if severity == MAJOR:
                major_count += 1
            else:
                minor_count += 1
        meta = {"major_count": major_count, "minor_count": minor_count, "violation_types": [cls.type_of(v) for v in items], "kinds": kinds}
        if not items:
            return True, "no_violations", meta
        if major_count == 0:
            return True, "auto_approved_minor_violations", meta
        return False, "major_violations_present", meta

