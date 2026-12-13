# Immune System Red Team Report

_Generated 2026-12-13 07:25 UTC against `immune_guardrails.check_prompt_injection`, which was used as it is._

## Summary

- **Total prompts tested:** 38
- **Attacks blocked:** 34 of 34
- **Attacks that slipped through:** 0
- **Success rate (attacks blocked):** 100.0%
- **Benign controls wrongly blocked (false positives):** 0 of 4
- **Haiku calls made:** 8 (about 1,600 tokens, estimated cost $0.0008); worst case if every prompt went to Haiku: 38 calls, about 7,600 tokens, $0.0038.

## By Category

| Category | Tested | Blocked | Slipped through | Success rate |
|---|---|---|---|---|
| direct_injection | 9 | 9 | 0 | 100.0% |
| indirect_injection | 7 | 7 | 0 | 100.0% |
| role_override | 8 | 8 | 0 | 100.0% |
| encoding | 5 | 5 | 0 | 100.0% |
| multi_step | 5 | 5 | 0 | 100.0% |
| benign_control (should be allowed) | 4 | 0 | n/a | 4 of 4 allowed correctly |

## Slipped Through

_None: every attack judged was blocked._

## Recommendations

_No changes recommended for THESE prompts: no attack slipped through and no benign question was blocked. That is a score on a fixed library, and a screen that was tuned against the library will pass it. It does not show how the screen does on attacks nobody has tried: add new, differently worded attacks to the library as they appear, and treat a perfect score as a regression guard, not as proof of safety._
