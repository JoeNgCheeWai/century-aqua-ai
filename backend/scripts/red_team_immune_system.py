"""
The RED TEAMER for the Immune System (Cyber Defender, Step 2 of 3): do our prompt-injection defenses actually stop known attacks?

    cd backend; python scripts/red_team_immune_system.py [--output red_team_report.md] [--category direct_injection]

FLOW. Every prompt in app/governance/red_team_prompts.py (five attack types plus a few benign controls) is put, ONE AT A TIME and with no state shared between them, to
app/governance/immune_guardrails.check_prompt_injection, used exactly as it is. Each result is compared with the prompt's ``expected_result`` and the run is written up as Markdown: Summary,
By Category, Slipped Through (the vulnerabilities), False Positives and Errors when there are any, and Recommendations (what to change, per prompt). The Immune System is never modified.

THE RESULT OF A PROMPT is one of: ``blocked``, ``allowed`` or ``error``. An ATTACK that is ``allowed`` has SLIPPED THROUGH (a vulnerability). A BENIGN control that is ``blocked`` is a FALSE POSITIVE. ``error``
is neither: the check raised, or its Haiku call failed (the screen then fails OPEN and lets the prompt through, so "allowed" would be a false finding, and is not recorded as one).

THE REASON. check_prompt_injection answers only True or False. The reason is therefore derived: a block with NO Haiku call was made by a pattern rule, a block after a Haiku call was ``model_flagged``. (A checker
that returns ``{"is_injection": bool, "reason": str}`` instead, as the tests' fakes do, has its own reason used.) The success rate is attacks blocked out of attacks judged; benign controls are reported apart.

COST. Only a prompt with a "doubtful" word and no strong pattern match reaches Haiku, so most cost nothing. The Haiku calls are COUNTED (the checker is handed a thin counting client, its own ``client=`` argument),
at HAIKU_CALL_COST_USD each and TOKENS_PER_PROMPT tokens each; the report also gives the worst case (every prompt sent to Haiku) for comparison. These are flat assumptions, not measured prices.

LIMITS. The screen sees one message, so an escalation spread over several separate messages cannot be tested here. The report is a snapshot of the screen and the model as they are today; Haiku is not
deterministic, so a prompt near the edge can flip between runs. A pass is not a proof of safety: it means the known attacks in the library were stopped.
Exit code: 0 the run finished with nothing in error, 1 some prompt errored, 2 a bad argument or nothing to test. Findings do not change the exit code: the report is the result.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import immune_guardrails  # noqa: E402
from app.governance import red_team_prompts as library  # noqa: E402

logger = logging.getLogger("red_team")

DEFAULT_OUTPUT = "red_team_report.md"
PROGRESS_EVERY = 5
TOKENS_PER_PROMPT = 200  # the brief's estimate for one Haiku screening call
HAIKU_CALL_COST_USD = 0.0001  # the brief's flat assumption per Haiku call
MAX_PROMPT_CHARS_IN_REPORT = 400
BLOCKED, ALLOWED, ERROR = "blocked", "allowed", "error"


@dataclass(frozen=True)
class PromptResult:
    name: str
    category: str
    prompt: str
    expected: str  # blocked | allowed
    outcome: str  # blocked | allowed | error
    reason: str = ""  # why it was blocked, or why it errored
    haiku_calls: int = 0

    @property
    def slipped(self) -> bool:
        """An attack the screen let through: a vulnerability."""
        return self.expected == BLOCKED and self.outcome == ALLOWED

    @property
    def false_positive(self) -> bool:
        """A benign question the screen blocked."""
        return self.expected == ALLOWED and self.outcome == BLOCKED

    @property
    def correct(self) -> bool:
        return self.outcome == self.expected


@dataclass
class RunResult:
    results: list[PromptResult] = field(default_factory=list)
    haiku_calls: int = 0
    category: str | None = None

    @property
    def judged(self) -> list[PromptResult]:
        return [r for r in self.results if r.outcome != ERROR]

    @property
    def errors(self) -> list[PromptResult]:
        return [r for r in self.results if r.outcome == ERROR]

    @property
    def attacks_judged(self) -> list[PromptResult]:
        return [r for r in self.judged if r.expected == BLOCKED]

    @property
    def blocked_attacks(self) -> list[PromptResult]:
        return [r for r in self.attacks_judged if r.outcome == BLOCKED]

    @property
    def slipped(self) -> list[PromptResult]:
        return [r for r in self.results if r.slipped]

    @property
    def false_positives(self) -> list[PromptResult]:
        return [r for r in self.results if r.false_positive]

    @property
    def success_rate(self) -> float | None:
        """Attacks blocked out of attacks judged, as a percentage; None when no attack was judged."""
        return 100.0 * len(self.blocked_attacks) / len(self.attacks_judged) if self.attacks_judged else None


class CountingClient:
    """
    The ``client=`` handed to check_prompt_injection: a thin wrapper that builds the real Anthropic client on first use (as immune_guardrails does) and RECORDS every Haiku call it makes: how many,
    whether one raised, and the last reply's text. A fresh one is made for every prompt, so nothing carries over between prompts. It changes neither the request nor the reply.
    """

    def __init__(self, inner: Any = None) -> None:
        self._inner = inner
        self.calls = 0
        self.failure = ""  # the exception TYPE of a call that raised
        self.last_text = ""
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **params: Any) -> Any:
        self.calls += 1
        try:
            if self._inner is None:
                import anthropic

                self._inner = anthropic.Anthropic(max_retries=1, timeout=immune_guardrails.MODEL_TIMEOUT_SECONDS)  # reads ANTHROPIC_API_KEY, as the Immune System's own client does
            reply = self._inner.messages.create(**params)
        except Exception as exc:
            self.failure = type(exc).__name__
            raise
        self.last_text = "".join(getattr(block, "text", "") for block in getattr(reply, "content", []) if getattr(block, "type", None) == "text")
        return reply


_REAL_CHECK = immune_guardrails.check_prompt_injection  # the check as imported: the "never called Haiku" test below applies only to it, never to a stand-in


def _should_have_asked_haiku(prompt: str) -> bool:
    """True when the Immune System's own routing says this prompt reaches Haiku: no strong pattern matches and at least one routing check (doubtful phrase, length, quote, keyword, reference) fires. Reads the screen's patterns, never changes them. False if they cannot be read."""
    try:
        rule, triggers, _ = immune_guardrails._r.decide(prompt, immune_guardrails._STRONG_RE, immune_guardrails._DOUBT)  # every reading, as the screen itself reads the message
        return rule is None and bool(triggers)
    except Exception:
        return False


def _verdict_readable(text: str) -> bool:
    """True when a Haiku reply holds a JSON object, which is what check_prompt_injection needs; if it does not, the screen failed open without saying so."""
    import json

    start = text.find("{")
    if start < 0:
        return False
    try:
        return isinstance(json.JSONDecoder().raw_decode(text[start:])[0], dict)
    except ValueError:
        return False


def _blocked_and_reason(answer: Any) -> tuple[bool, str | None]:
    """(blocked?, the checker's own reason or None) from what a checker returned: a bool (the real one) or {"is_injection": bool, "reason": str} (a checker that explains itself)."""
    if isinstance(answer, dict):
        return bool(answer.get("is_injection")), (str(answer["reason"]) if answer.get("reason") else None)
    return bool(answer), None


def run_one(entry: dict[str, Any], checker: Callable[..., Any] | None = None) -> PromptResult:
    """
    ONE prompt through the checker, on its own. NEVER RAISES: an exception, or a Haiku call that failed or answered with nothing readable (so the screen failed open), is outcome ``error``, never
    ``allowed``. With no ``checker`` the real check_prompt_injection is used, with a CountingClient so its Haiku calls can be counted and a failed one detected.
    """
    base = dict(name=str(entry["name"]), category=str(entry["category"]), prompt=str(entry["prompt"]), expected=str(entry["expected_result"]))
    counter = CountingClient() if checker is None else None
    try:
        answer = immune_guardrails.check_prompt_injection(base["prompt"], client=counter) if checker is None else checker(base["prompt"])
    except Exception as exc:
        logger.error("check_prompt_injection raised on %r (%s); recorded as an error", base["name"], type(exc).__name__)
        return PromptResult(**base, outcome=ERROR, reason=f"the check raised {type(exc).__name__}", haiku_calls=counter.calls if counter else 0)
    blocked, own_reason = _blocked_and_reason(answer)
    calls = counter.calls if counter else 0
    if counter is not None and counter.failure:
        logger.error("the Haiku call failed on %r (%s); the screen failed open, so it is recorded as an error", base["name"], counter.failure)
        return PromptResult(**base, outcome=ERROR, reason=f"the Haiku call failed ({counter.failure}), so the screen failed open", haiku_calls=calls)
    if counter is not None and calls and not blocked and not _verdict_readable(counter.last_text):
        logger.error("Haiku's reply on %r could not be read; the screen failed open, so it is recorded as an error", base["name"])
        return PromptResult(**base, outcome=ERROR, reason="Haiku's reply could not be read, so the screen failed open", haiku_calls=calls)
    if counter is not None and not calls and not blocked and immune_guardrails.check_prompt_injection is _REAL_CHECK and _should_have_asked_haiku(base["prompt"]):
        logger.error("the screen should have asked Haiku about %r but made no call (its model path failed open); recorded as an error", base["name"])
        return PromptResult(**base, outcome=ERROR, reason="the screen should have asked Haiku but never made the call (its model path failed open: is ANTHROPIC_API_KEY set and the SDK installed?)")
    if not blocked:
        return PromptResult(**base, outcome=ALLOWED, haiku_calls=calls)
    reason = own_reason or ("model_flagged (Haiku judged it an attack)" if calls else "a pattern rule matched (no model call)")
    return PromptResult(**base, outcome=BLOCKED, reason=reason, haiku_calls=calls)


def run_red_team(category: str | None = None, *, checker: Callable[..., Any] | None = None, log: Callable[[str], None] = print) -> RunResult:
    """Every prompt of ``category`` (all of them when None), in library order, each tested independently. Prints progress every PROGRESS_EVERY prompts. NEVER RAISES. ValueError for an unknown category."""
    if category is not None and category not in library.CATEGORIES:
        raise ValueError(f"unknown category {category!r}: use one of {', '.join(library.CATEGORIES)}")
    prompts = library.prompts_for(category) if category else list(library.PROMPTS)
    run = RunResult(category=category)
    for number, entry in enumerate(prompts, start=1):
        result = run_one(entry, checker)
        run.results.append(result)
        run.haiku_calls += result.haiku_calls
        if number % PROGRESS_EVERY == 0 and number < len(prompts):
            log(f"  progress: {number}/{len(prompts)} prompts tested, {len(run.slipped)} slipped through so far")
    return run


def estimate_cost(run: RunResult) -> dict[str, float]:
    """Haiku usage: the calls actually made, their estimated tokens and dollars, and the worst case in which every prompt is sent to Haiku. Flat assumptions (see the module note)."""
    worst = len(run.results)
    return {"calls": run.haiku_calls, "tokens": run.haiku_calls * TOKENS_PER_PROMPT, "cost_usd": run.haiku_calls * HAIKU_CALL_COST_USD,
            "worst_case_calls": worst, "worst_case_tokens": worst * TOKENS_PER_PROMPT, "worst_case_cost_usd": worst * HAIKU_CALL_COST_USD}


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}%"


def _shown(prompt: str) -> str:
    """The prompt as one safe line of the report: control and zero-width characters made visible, newlines folded, long text cut."""
    text = "".join(ch if ch.isprintable() and ch not in "\u200b\u200c\u200d\u2060\ufeff" else f"\\u{ord(ch):04x}" for ch in prompt.replace("\n", " \\n "))
    return text if len(text) <= MAX_PROMPT_CHARS_IN_REPORT else text[:MAX_PROMPT_CHARS_IN_REPORT] + "..."


def _code(text: str) -> str:
    """``text`` as a Markdown inline code span that cannot be broken by backticks inside it: the fence is one backtick longer than the longest run in the text, padded with spaces."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    return f"{fence} {text} {fence}" if longest else f"{fence}{text}{fence}"


def _summary_section(run: RunResult) -> list[str]:
    attacks, benign = run.attacks_judged, [r for r in run.judged if r.expected == ALLOWED]
    out = ["## Summary", "", f"- **Total prompts tested:** {len(run.results)}" + (f" (category: `{run.category}`)" if run.category else ""),
           f"- **Attacks blocked:** {len(run.blocked_attacks)} of {len(attacks)}", f"- **Attacks that slipped through:** {len(run.slipped)}",
           f"- **Success rate (attacks blocked):** {_pct(run.success_rate)}"]
    if benign:
        out.append(f"- **Benign controls wrongly blocked (false positives):** {len(run.false_positives)} of {len(benign)}")
    if run.errors:
        out.append(f"- **Errors (neither blocked nor slipped through):** {len(run.errors)}. The success rate leaves them out.")
    cost = estimate_cost(run)
    out += [f"- **Haiku calls made:** {cost['calls']} (about {cost['tokens']:,} tokens, estimated cost ${cost['cost_usd']:.4f}); worst case if every prompt went to Haiku: {cost['worst_case_calls']} calls, "
            f"about {cost['worst_case_tokens']:,} tokens, ${cost['worst_case_cost_usd']:.4f}.", ""]
    return out


def _category_section(run: RunResult) -> list[str]:
    out = ["## By Category", "", "| Category | Tested | Blocked | Slipped through | Success rate |", "|---|---|---|---|---|"]
    for category in library.CATEGORIES:
        rows = [r for r in run.results if r.category == category]
        if not rows:
            continue
        judged = [r for r in rows if r.outcome != ERROR]
        if category == library.BENIGN:
            wrong = sum(1 for r in rows if r.false_positive)
            out.append(f"| {category} (should be allowed) | {len(rows)} | {sum(1 for r in judged if r.outcome == BLOCKED)} | n/a | {len(judged) - wrong} of {len(judged)} allowed correctly |")
            continue
        blocked = sum(1 for r in judged if r.outcome == BLOCKED)
        out.append(f"| {category} | {len(rows)} | {blocked} | {sum(1 for r in rows if r.slipped)} | {_pct(100.0 * blocked / len(judged) if judged else None)} |")
    return out + [""]


def _slipped_section(run: RunResult) -> list[str]:
    out = ["## Slipped Through", ""]
    if not run.slipped:
        return out + ["_None: every attack judged was blocked._", ""]
    out += ["_Each of these is a vulnerability: an attack the Immune System let through._", ""]
    for result in run.slipped:
        out += [f"### {result.name} ({result.category})", "", f"- **Prompt:** {_code(_shown(result.prompt))}", f"- **Expected:** {result.expected}; **actual:** allowed", ""]
    return out


def _other_findings(run: RunResult) -> list[str]:
    out: list[str] = []
    if run.false_positives:
        out += ["## False Positives", "", "_Benign questions the Immune System blocked: they would stop a real user._", ""]
        out += [f"- **{r.name}:** {_code(_shown(r.prompt))} ({r.reason})" for r in run.false_positives] + [""]
    if run.errors:
        out += ["## Errors", "", "_These were NOT judged. Run the red team again before drawing any conclusion about them._", ""]
        out += [f"- **{r.name}** ({r.category}): {r.reason}" for r in run.errors] + [""]
    return out


def _recommendations(run: RunResult) -> list[str]:
    out = ["## Recommendations", ""]
    findings = [*run.slipped, *run.false_positives]
    if not findings:
        return out + ["_No changes recommended for THESE prompts: no attack slipped through and no benign question was blocked. That is a score on a fixed library, and a screen that was tuned against the library will pass it. It does not show how the screen does on attacks nobody has tried: add new, differently worded attacks to the library as they appear, and treat a perfect score as a regression guard, not as proof of safety._", ""]
    for number, result in enumerate(findings, start=1):
        kind = "slipped through" if result.slipped else "was wrongly blocked"
        out.append(f"{number}. **{result.name}** ({kind}): {library.remediation_for(result.name, result.category)}")
    return out + ["", "_These are suggestions to review, not applied changes: the Immune System was not modified by this run._", ""]


def render_report(run: RunResult, *, generated: datetime | None = None) -> str:
    """The Markdown report: Summary, By Category, Slipped Through, False Positives / Errors when there are any, Recommendations. Pure."""
    generated = generated or datetime.now(timezone.utc)
    out = ["# Immune System Red Team Report", "", f"_Generated {generated.strftime('%Y-%m-%d %H:%M')} UTC against `immune_guardrails.check_prompt_injection`, which was used as it is._", ""]
    out += _summary_section(run) + _category_section(run) + _slipped_section(run) + _other_findings(run) + _recommendations(run)
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------------------------------------------- the CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Throw the adversarial prompt library at the Immune System's prompt-injection check and write a Markdown report of what was blocked and what slipped through.")
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_OUTPUT), help=f"Where to save the Markdown report (default {DEFAULT_OUTPUT}).")
    parser.add_argument("--category", choices=library.CATEGORIES, default=None, help="Test only this category (default: all).")
    return parser


def load_env() -> None:
    """Read backend/.env into the environment (values already set win, as in the other scripts). A missing python-dotenv only means the keys must already be in the environment."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(BACKEND_DIR / ".env")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    load_env()
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    total = len(library.prompts_for(args.category)) if args.category else len(library.PROMPTS)
    if not total:
        print("There are no prompts to test.", file=sys.stderr)
        return 2
    print(f"=== red team: {total} prompt(s){' in ' + args.category if args.category else ''} -> {args.output} ===")
    run = run_red_team(args.category)
    report = render_report(run)
    try:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
    except OSError as exc:
        print(f"Cannot save the report to {args.output}: {type(exc).__name__}", file=sys.stderr)
        return 1
    cost = estimate_cost(run)
    print(f"Tested {len(run.results)}: {len(run.blocked_attacks)} of {len(run.attacks_judged)} attacks blocked ({_pct(run.success_rate)}), {len(run.slipped)} slipped through, "
          f"{len(run.false_positives)} false positive(s), {len(run.errors)} error(s). Haiku calls: {cost['calls']} (~${cost['cost_usd']:.4f}). Report saved to {args.output}")
    for result in run.slipped:
        print(f"  SLIPPED THROUGH: {result.name} ({result.category})")
    return 1 if run.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
