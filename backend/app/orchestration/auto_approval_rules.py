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

SEVERITY SCORE. Each violation scores SEVERITY_SCORE (minor 1, major 10) and the metadata carries the total (``score``) beside ``max_score`` (MAX_AUTO_APPROVE_SCORE, 15). A report is auto-approved only when it
holds no major violation (MAJORS_ALLOWED, 0) AND its score is within the maximum, so the score bounds how many MINOR violations are tolerated. The brief asked for "score <= 15" with major = 10 AND for one major to be
rejected: those cannot both hold (10 <= 15, and 1 major + 5 minor = 15), and the literal reading approves a report that holds a fabrication. MAJORS_ALLOWED = 1 is that literal reading, but api/boardroom's note
says every violation was minor, which would then be untrue: change the note first. A violation the COO typed constraint or other, or that code raised, is never tolerated whatever MAJORS_ALLOWED is. The gate lists at
most 6 violations (consult_quality_gate.MAX_VIOLATIONS), so in practice only 6 minor violations (score 6) can reach this check.

NOVELTY PROTOCOL. A complaint about the wording of the novelty framing the synthesizer prompt prescribes ("novel concept", "first-principles reasoning", "limited direct historical literature", "analogous systems") is minor
(``novelty_framing``, score 1), but only when it is plainly about the framing and shows none of the signs of a fabrication (a figure, a source, a confidence, an agent credited, a projection). Major patterns are read first,
so a report that uses the framing AND invents a source, a number or an attribution is still major, and MAJORS_ALLOWED stays 0.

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
SEVERITY_SCORE = {MINOR: 1, MAJOR: 10}  # what each violation adds to the total
MAX_AUTO_APPROVE_SCORE = 15  # the total at or under which a report may be auto-approved
MAJORS_ALLOWED = 0  # how many MAJOR violations a report may hold and still be auto-approved. 0 = fail closed. 1 is the brief's literal "score <= 15" and approves a fabrication: see the module note

_AGENT = "cao|cmo|coo|cto|cso"
# (kind, pattern), read against the violation's detail in lower case. MAJOR is looked at first. The spec's own phrases are all here; the others are the gate's real wording.
_MAJOR_RULES = (
    ("fabricated_confidence", re.compile(r"\b(?:states?|stated|gives?|gave|reports?|reported|offers?|offered)\s+no\s+confidence|\bno\s+(?:stated\s+)?confidence\b|confidence[^.]{0,40}\b(?:not|never)\s+stated|invented\s+(?:confidence|percent)")),
    ("wrong_attribution", re.compile(rf"wrong\s+(?:agent|domain|specialist|executive)|\bmis-?attribut|\battribut\w*\b[^.]{{0,80}}\bto\b[^.a-z]{{0,6}}\b(?:{_AGENT})\b|\b(?:comes?|came|belongs?)\s+(?:from|to)\s+the\s+(?:{_AGENT})\b")),
    ("hallucinated_data", re.compile(r"never stated|no domain answers?\s+(?:shows?|gives?|states?|contains?|supports?|mentions?)|not stated by any|not (?:in|given by|supported by|found in) any (?:domain )?answer|not supported by any|\bfabricat|\binvent|does not appear in any")),
    ("contradicts_source", re.compile(r"\bcontradict")),
    # The gate's real wording about what the memo claims of the SYSTEM (which answers exist, what was cut off, what was cited). These are claims about facts code could check, so a wrong one is a fabrication.
    ("system_state_fabrication", re.compile(rf"\bno\s+(?:(?:{_AGENT}|specialists?|agents?|executives?|domains?)\s+)?(?:answers?|findings?|responses?|contributions?)?\s*(?:exists?|existed|(?:was|were|is|are)\s+(?:provided|supplied|given|available|returned|present|found))\b")),
    ("false_truncation", re.compile(rf"\b(?:all|every|each)\s+(?:of\s+)?(?:the\s+)?(?:\w+\s+){{0,2}}?(?:findings?|answers?|responses?|specialists?|agents?|executives?|domains?|{_AGENT})\b[^.]{{0,40}}?\b(?:cut off|cut short|truncated|incomplete)\b")),
    ("false_truncation", re.compile(r"(?s)(?=.*\b(?:cut off|cut short|truncated|truncation|incomplete)\b)(?=.*(?:\bnot\s+(?:visibly\s+)?(?:truncated|cut off|cut short|incomplete)|\bno\s+(?:visible\s+)?truncation|\b(?:does|did)\s+(?:cover|state|include|contain|mention|address)\b|\b(?:is|are)\s+(?:visibly\s+)?(?:present|complete)\b))")),
    # "No sources cited" is a false negative when the specialist DID cite (the memo's text cannot say which, so any such claim is major rather than guessed at).
    ("false_negative_sources", re.compile(r"\bno\s+sources?\b|\bcites?\s+no\s+(?:sources?|citations?|references?)|\b(?:did not|does not|didn't|doesn't)\s+cite\s+(?:any\s+)?(?:sources?|citations?|references?)|\bwithout\s+(?:any\s+)?(?:sources?|citations?)")),
)
_MINOR_RULES = (
    # The Novelty and First-Principles Protocol (synthesizer prompt): a complaint about the WORDING of the novelty framing ("a novel concept with limited direct historical literature", "first-principles reasoning",
    # "analogous systems") is a minor wording point. It needs positive evidence that the complaint is about the framing (fram*, phrase, wording, language, label, describes) and NONE of the signs of a fabrication or
    # a false attribution: a digit or %, a confidence, a source, study, citation or reference, an agent named, a credit or attribution, a projection or conclusion, an invented or never-made claim. Any of those, and it
    # does not match here: a major pattern above already caught the obvious ones, and the rest fall to the MAJOR default. So a memo that uses the framing AND invents a source or a figure is still major.
    # A blacklist of fabrication words always has holes (the first draft passed "the wording ... is odd and it says the pond doubled in size"), so the rule ALSO needs positive evidence that the complaint is about the
    # words themselves (the memo's own wording, boilerplate, generic, plainer wording than the findings use) and is one short, single-clause sentence (240 characters, no ", and ..." / "but" / "so"), which leaves little room for a second claim. LITTLE, not none: a regex cannot read meaning, so this is a heuristic and the switch is off.
    ("novelty_framing", re.compile(r"(?s)^(?=.{0,240}$)(?!.*(?:,\s*(?:and|but|so|yet)\b|\band\s+(?:it|the|that|says|states|adds)\b|\bper the memo\b))(?!.*(?:\d|%|\bconfiden|\bcit(?:e|es|ed|ing|ation|ations)\b|\bsources?\b|\bstud(?:y|ies)\b|\bpapers?\b|\bpublications?\b|\bjournals?\b|\breferences?\b|\bdoi\b|\bet al\b|\battribut\w*|\bcredit\w*|\b(?:cao|cmo|coo|cto|cso)\b|\baccording to\b|\bproject\w*|\bconclu\w*|\bforecast\w*|\bpredict\w*|\brecommend\w*|\bsuggest\w*|\bclaims?\b|\bnever\b|\binvent\w*|\bfabricat\w*))(?=.*(?:novel concept|first[- ]principles|limited direct (?:historical )?literature|analogous systems?|frontier science|peer-reviewed validation))(?=.*(?:boilerplate|\bgeneric\b|stock phrase|formulaic|\btemplate\b|plainer wording|simpler wording|memo's (?:own )?(?:wording|phrasing|language|framing|label)|not (?:the )?(?:language|wording|words|terms|phrasing) (?:that )?(?:the )?(?:findings|specialists?)(?: use| used)?|findings do not use|framing is (?:the memo's|generic|boilerplate)))")),
    ("logical_inference", re.compile(r"inference|\binferred\b|\binfers?\b|not explicitly|extends? beyond|memo's own")),
    ("over_generalization", re.compile(r"blanket claim|over-?generali[sz]|\bgenerali[sz]\w*|\bno specialists?\b|\bnone of the (?:specialists|domains|executives)\b|\b(?:all|every) (?:the )?(?:specialists|executives|domains)\b|\bthe specialists (?:all )?agree")),
    ("narrative_coherence", re.compile(r"partly to the wrong frame|\bnarrative\b|\bfills? (?:in )?(?:the |a )?gaps?\b|\bsmooth")),
    ("reasonable_paraphrase", re.compile(r"\bparaphras|\brewor(?:ded|ding)\b")),
    # "any X" where the source said "X": the memo widened a phrase, it invented nothing.
    ("over_generalization", re.compile(r"[\"'\u201c]any\s+(?P<t>[^\"'\u201d]{2,40}?)[\"'\u201d].{0,120}?[\"'\u201c](?P=t)[\"'\u201d]")),
    # A framing difference: the memo said "no X exists" where the specialist only COULD NOT CONFIRM X (or the COO itself calls it a framing difference).
    ("framing_difference", re.compile(r"framing differences?|different(?:ly)? fram(?:ing|ed)|\bfram(?:ed|ing) (?:it )?differently|differ(?:s|ence)? in (?:framing|emphasis|wording)")),
    ("framing_difference", re.compile(r"(?s)(?=.*\b(?:could not|cannot|can't|unable to|not able to|did not|does not)\s+confirm\b)(?=.*(?:\bno\s+(?:\w+\s+){0,3}?exists?\b|\b(?:does|do|did) not exist\b|\bnone exist))")),
    # The memo ADDED the words "in fact" or "actually" AND the violation itself says the source states the claim. Absence of a contradiction is NOT enough: an unplaceable sentence that merely mentions "actually" next to a
    # wrong figure or attribution would otherwise pass as minor. No positive support in the sentence means no match, and the default is major.
    ("minor_phrasing", re.compile(r"(?s)^(?!.*\b(?:contradict\w*|but|however|although|whereas|instead|rather than|wrong|not|never|no|none|without|incorrect|false|fails?|opposite|differ\w*|different|mismatch\w*|unsupported|invent\w*|attribut\w*|figure|percent)\b)(?=.*(?:\b(?:does|did)\s+(?:state|say|support|contain|include)\b|\bis\s+(?:stated|supported)\b|\b(?:cao|cmo|coo|cto|cso)\s+(?:states|says|supports)\b)).*(?:[\"'\u201c](?:in fact|actually)[\"'\u201d]|\b(?:adds?|inserts?|uses?|writes?)\s+(?:the\s+)?(?:(?:words?|phrases?)\s+)?(?:in fact|actually)\b)")),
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
    SEVERITY_SCORE = SEVERITY_SCORE
    MAX_SCORE = MAX_AUTO_APPROVE_SCORE
    MAJORS_ALLOWED = MAJORS_ALLOWED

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
    def score_of(cls, severity: str) -> int:
        """What one violation of this severity adds to the total. Anything that is not "minor" scores as a major."""
        return cls.SEVERITY_SCORE.get(severity, cls.SEVERITY_SCORE[MAJOR])

    @classmethod
    def should_auto_approve(cls, violations: list) -> tuple[bool, str, dict]:
        """
        Should a rejected report be auto-approved? (should_approve, reason, metadata). Yes only when it holds no more major violations than MAJORS_ALLOWED (0) AND its severity score (minor 1, major 10) is
        within MAX_AUTO_APPROVE_SCORE (15). A violation of a protected type (constraint, other, or one code raised) is never tolerated. No violations at all is also a yes, as specified; the caller never asks
        about a REJECTION that listed none (api/boardroom treats that as not eligible). Reasons: no_violations, auto_approved_minor_violations, auto_approved_within_severity_score (only when MAJORS_ALLOWED
        was raised), major_violations_present, severity_score_exceeded. The metadata holds counts, the score, the violation TYPES and the kinds, never the violations' text.
        """
        items = violations if isinstance(violations, list) else None
        if items is None:  # not a list: nothing can be said to be minor
            return False, "major_violations_present", {"major_count": 1, "minor_count": 0, "score": cls.score_of(MAJOR), "max_score": cls.MAX_SCORE, "violation_types": [], "kinds": [UNCLASSIFIED]}
        major_count = minor_count = protected_count = 0
        kinds: list[str] = []
        for violation in items:
            severity, kind = cls.classify(violation)
            kinds.append(kind)
            if kind == PROTECTED:
                protected_count += 1
            if severity == MAJOR:
                major_count += 1
            else:
                minor_count += 1
        score = major_count * cls.score_of(MAJOR) + minor_count * cls.score_of(MINOR)
        meta = {"major_count": major_count, "minor_count": minor_count, "score": score, "max_score": cls.MAX_SCORE, "violation_types": [cls.type_of(v) for v in items], "kinds": kinds}
        if not items:
            return True, "no_violations", meta
        if protected_count or major_count > cls.MAJORS_ALLOWED:
            return False, "major_violations_present", meta
        if score > cls.MAX_SCORE:
            return False, "severity_score_exceeded", meta
        return True, ("auto_approved_minor_violations" if major_count == 0 else "auto_approved_within_severity_score"), meta
