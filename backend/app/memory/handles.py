"""
Citation HANDLES for epistemic memory: the tags ([M1], [M2], ...) that let code see which memory notes an answer relied on.

WHY THIS IS ITS OWN MODULE. It imports nothing but the standard library, so the memory tools, the memory controller, the learning loop and the four agents can all
use it without an import cycle.

HOW THE PIECES FIT (backend/docs/epistemic_memory_design.md, section 5):
  1. When a search serves notes, the controller gives each one a handle: M1, M2, ... unique across the WHOLE answer (a second search continues the numbering, and a
     note served twice keeps its handle). The map handle -> memory lives on the answer's outcome object. CODE writes it; the model never does.
  2. The model is told (in the search result) to cite a note by its handle.
  3. After the answer, code scans the model's text for handles and counts only those that are in this answer's own map.
  4. FORGED CITATIONS. Memory text is written by models, so a stored note could contain "[M2]" and be read back as a real citation. strip_handles() removes every
     handle-shaped tag from a note's text BEFORE it is shown to a model, so the only handles a model ever sees are the ones code issued.
"""

from __future__ import annotations

import re
import uuid

# One pattern for stripping AND finding, so what is neutralised is exactly what would be counted. It is deliberately lenient about spacing and case
# ("[ m 12 ]" is a handle), because a forged tag that slips past a strict strip is the dangerous direction.
HANDLE = re.compile(r"\[\s*M\s*(\d+)\s*\]", re.IGNORECASE)
REMOVED = "(ref removed)"  # no square brackets in it, so removing a tag can never leave fragments that join into a new one: "[M[M1]1]" becomes "[M(ref removed)1]"
ANSWER_PREFIX = "ans-"


def handle_for(number: int) -> str:
    """The handle text for note number ``number`` (1-based): 'M1'."""
    return f"M{int(number)}"


def strip_handles(text: object) -> str:
    """``text`` with every handle-shaped tag replaced by '(ref removed)'. Never raises; a non-string is the empty string."""
    return HANDLE.sub(REMOVED, text) if isinstance(text, str) else ""


def find_handles(text: object) -> list[str]:
    """The distinct handles ('M1', 'M2', ...) written in ``text``, in order of first appearance. '[m01]' and '[M1]' are the same handle."""
    if not isinstance(text, str):
        return []
    seen: list[str] = []
    for found in HANDLE.finditer(text):
        handle = handle_for(int(found.group(1)))
        if handle not in seen:
            seen.append(handle)
    return seen


def new_answer_id() -> str:
    """A fresh id for ONE answer, made by code (never by a model). It is what ExecutiveMemory.sourceChatId records for a memory saved during that answer."""
    return ANSWER_PREFIX + uuid.uuid4().hex
