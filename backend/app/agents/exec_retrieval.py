"""
THE TUNED RETRIEVAL OF THE CAO, COO AND CMO (Part 2 of the Gaussian RAG sweep, backlog B-071). One shared helper, so the three agents cannot drift apart.

WHAT IT DOES, ONLY WHILE ENABLE_GAUSSIAN_RAG_OPTIMIZATION IS ON (gaussian_optimizer.rag_flag_on(): the flag AND ORCHESTRATION_OPTIMIZER not off, read on every call):
  1. retrieval_args_for(plan): the Gaussian Optimizer's tuned top_k and similarity_threshold carried by a READY plan (re-checked here: top_k a whole number from 1 to MAX_TUNED_TOP_K, a threshold above 0
     and at most 1), handed to retrieve_context_with_sources. The agent's own library search only. read_knowledge_base (the model's own tool call, with its own query) is NOT tuned here.
  2. retrieval_for_audit(...): the retrieval record the agent leaves under executionMeta.chief_of_staff.applied.retrieval, which the Optimization Engine's daily harvest reads
     (optimization_engine.retrieval_observation: {params, relevance_score, token_cost}).
With the flag OFF every function here answers {} or None, so the agents call retrieve_context_with_sources(query) exactly as before and store exactly what they stored before.

THE RELEVANCE SCORE. Its base is the MEAN SIMILARITY of the excerpts the search returned (how well they matched the question). When the answer's own [n] citations can be counted confidently (cited_ratio),
the score is the 0.5 / 0.5 blend of the two (CITED_RATIO_WEIGHT), clamped to 0..1. cited_ratio never replaces the mean similarity; with no mean similarity there is no record at all, not a made-up one.

CITED RATIO = the distinct excerpt numbers [n] the answer cites (n from 1 to the number of excerpts retrieved) divided by the number of excerpts retrieved. NULL, not zero, when no valid citation is found:
citations are optional in the prompts, so 0 would mix 'retrieved and not cited' with 'the model did not cite', 'a post-processing step removed them' and 'the extractor could not tell'. It is computed from the
model's own text BEFORE the language guard and the strategic layer rewrite the answer (the same ``model_text`` that extract_sources reads), never from the polished text. Tags such as [K1] and [M1], a markdown
link text like [1](url), a number glued to a word (a[1]) and any number outside 1..N are ignored. A list such as [1, 2] is not counted (conservative: an undercount is safer than an invented citation).

NO TEXT, EVER. retrieval_record receives only the retrieved sources (it reads their numeric score), the prompt's LENGTH in characters and the computed cited_ratio: no query, no answer, no excerpt text and no
model_text. The record holds numbers only. The two text-reading steps (cited_ratio and the prompt length) happen in retrieval_for_audit, which keeps and logs nothing. This module has no logger on purpose.

WHEN A RECORD IS WRITTEN. Only when ALL hold: the flag is on, a plan exists, its status is "ready", its user_tier and query_type are known, a search returned excerpts, and the mean similarity could be computed.

LIMITS. Relevance is how well the excerpts MATCHED the question and (when cited) how many of them the answer used, not whether the answer was good (a reviewer's verdict is blended in later by the engine). The token
cost is characters / 4, an estimate. chunk_size and decay_rate are still not applied per request. The CTO keeps its own copy of tuned_retrieval and retrieval_record in cto_agent.py, untouched; a test pins that the
two agree. NEVER RAISES.
"""


from __future__ import annotations

import math
import re
from typing import Any

from app.agents import llm_cache
from app.orchestration import gaussian_optimizer as gauss

MAX_TUNED_TOP_K = 10  # the one ceiling on excerpts per search for every agent, whatever a plan says: the CTO's own ceiling and the optimizer's widest tier cap (a test pins both)
DEFAULT_RETRIEVAL_TOP_K = 5  # retrieval.DEFAULT_TOP_K: what a search used when the plan carried no tuned top_k
CHARS_PER_TOKEN = 4  # the usual rough ratio; the token cost is an ESTIMATE from the prompt's size, not the API's count
CITED_RATIO_WEIGHT = 0.5  # how much the cited ratio counts in the relevance score when it is known (the other half is the mean similarity)

# [n] with one to three digits, not glued to a word before it and not a markdown link text. [K1], [M1] and the like never match: a letter follows the bracket.
_EXCERPT_CITATION = re.compile(r"(?<!\w)\[(\d{1,3})\](?!\()")


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def tuned_retrieval(execution_plan: Any) -> dict[str, Any]:
    """
    The tuned retrieval arguments carried by a "ready" plan: {"top_k": int, "similarity_threshold": float}, with only the keys that are valid. {} for no plan, a plan that is not ready, or nothing
    usable, so retrieval is then called exactly as it always was. top_k is a whole number from 1 to MAX_TUNED_TOP_K, a threshold is above 0 and at most 1. NEVER RAISES. Does NOT read the flag
    (retrieval_args_for does).
    """
    try:
        if not isinstance(execution_plan, dict) or execution_plan.get("status") != "ready" or not isinstance(execution_plan.get("rag_config"), dict):
            return {}
        raw, out = execution_plan["rag_config"], {}
        k, t = raw.get("top_k"), _number(raw.get("similarity_threshold"))
        if _whole(k) and 1 <= k <= MAX_TUNED_TOP_K:
            out["top_k"] = k
        if t is not None and 0.0 < t <= 1.0:
            out["similarity_threshold"] = t
        return out
    except Exception:
        return {}


def retrieval_args_for(execution_plan: Any) -> dict[str, Any]:
    """What an agent passes to retrieve_context_with_sources besides the query: the plan's tuned arguments while the flag is on, {} otherwise. {} means the call is exactly retrieve_context_with_sources(query). NEVER RAISES."""
    try:
        return tuned_retrieval(execution_plan) if gauss.rag_flag_on() else {}
    except Exception:
        return {}


def cited_ratio(model_text: Any, excerpt_count: Any) -> float | None:
    """
    The share of the retrieved excerpts the model's own text cites: distinct [n] with 1 <= n <= excerpt_count, divided by excerpt_count (0 to 1, four decimals). None, NOT zero, when the text is not
    available, there were no excerpts, or no valid citation was found (see the module note). Pure; keeps nothing. NEVER RAISES.
    """
    try:
        if not isinstance(model_text, str) or not model_text or not _whole(excerpt_count) or excerpt_count < 1:
            return None
        cited = {int(n) for n in _EXCERPT_CITATION.findall(model_text) if 1 <= int(n) <= excerpt_count}
        return round(len(cited) / excerpt_count, 4) if cited else None
    except Exception:
        return None


def mean_similarity(sources: Any) -> float | None:
    """The mean similarity score (0 to 1) of the retrieved sources that carry a numeric score, or None when none does. Reads only ``.score``. NEVER RAISES."""
    try:
        scores = [s for s in (_number(getattr(source, "score", None)) for source in sources) if s is not None]
        return min(1.0, max(0.0, sum(scores) / len(scores))) if scores else None
    except Exception:
        return None


def blended_relevance(mean: float | None, ratio: Any = None) -> float | None:
    """
    The relevance score for the optimizer: the mean similarity alone when there is no usable cited ratio, else (1 - CITED_RATIO_WEIGHT) * mean + CITED_RATIO_WEIGHT * ratio, clamped to 0..1 and rounded to four
    decimals. None when there is no mean similarity: the ratio never stands in for it. A ratio that is not a number from 0 to 1 counts as None.
    """
    if mean is None:
        return None
    share = _number(ratio)
    if share is not None and not 0.0 <= share <= 1.0:
        share = None
    value = mean if share is None else (1.0 - CITED_RATIO_WEIGHT) * mean + CITED_RATIO_WEIGHT * share
    return round(min(1.0, max(0.0, value)), 4)


def retrieval_record(sources: Any, prompt_chars: Any, retrieval_args: Any, cited_ratio: Any = None) -> dict[str, Any] | None:
    """
    What the Gaussian Optimizer learns from (executionMeta.chief_of_staff.applied.retrieval): {params, relevance_score, token_cost, mean_similarity, cited_ratio}. ``params`` are the retrieval parameters this answer
    USED (the tuned ones, else the defaults), ``relevance_score`` the blend described in the module note, ``token_cost`` the prompt's length in characters / 4, ``mean_similarity`` and ``cited_ratio`` the two
    numbers behind the score (cited_ratio is null when it could not be counted). None when there is no mean similarity or no usable prompt length. Receives NO text: only the sources (their numeric scores), a
    character COUNT and the computed ratio. NEVER RAISES.
    """
    try:
        mean = mean_similarity(sources)
        if mean is None or not _whole(prompt_chars) or prompt_chars < 0:
            return None
        used = retrieval_args if isinstance(retrieval_args, dict) else {}
        k, t = used.get("top_k"), _number(used.get("similarity_threshold"))
        params = {"top_k": k if _whole(k) and 1 <= k <= MAX_TUNED_TOP_K else DEFAULT_RETRIEVAL_TOP_K,
                  "similarity_threshold": t if t is not None and 0.0 < t <= 1.0 else 0.0}
        share = _number(cited_ratio)
        share = share if share is not None and 0.0 <= share <= 1.0 else None
        return {"params": params, "relevance_score": blended_relevance(mean, share), "token_cost": round(prompt_chars / CHARS_PER_TOKEN),
                "mean_similarity": round(mean, 4), "cited_ratio": share}
    except Exception:
        return None


def _known(label: Any) -> bool:
    return isinstance(label, str) and bool(label.strip())


def retrieval_for_audit(execution_plan: Any, sources: Any, system: Any, retrieval_args: Any, model_text: Any) -> dict[str, Any] | None:
    """
    The retrieval record an agent hands to exec_tools.plan_execution_meta(..., retrieval=...), or None (then the stored telemetry is exactly what it was). A record only when the flag is on, a plan exists with
    status "ready", its user_tier and query_type are known, the search returned excerpts and the record can be built. ``system`` is the prompt (only its LENGTH is used) and ``model_text`` the model's OWN text before
    any rewrite (only the [n] citations in it are counted); neither is kept, passed on or logged. NEVER RAISES.
    """
    try:
        if not gauss.rag_flag_on() or not isinstance(execution_plan, dict) or execution_plan.get("status") != "ready":
            return None
        if not _known(execution_plan.get("user_tier")) or not _known(execution_plan.get("query_type")):
            return None
        excerpts = list(sources) if isinstance(sources, (list, tuple)) else []
        if not excerpts:
            return None
        ratio = cited_ratio(model_text, len(excerpts))
        return retrieval_record(excerpts, len(llm_cache.text_of(system) or ""), retrieval_args, ratio)
    except Exception:
        return None

