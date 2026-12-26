"""
The CAO / COO / CMO scenario parser (app/agents/cao_reasoning.py, shared by all three) reads two harmless variations of EXPRESSION and still invents nothing.

    cd backend; python -m unittest tests.test_scenario_names_and_confidence

Why: the output-format prompts of the CAO, COO and CMO were removed on 11 Dec 2026, so the model is no longer shown the scenario format and improvises it. What is proven (no
network, no model):
  * the usual names for the three scenarios are read as the canonical ones (best-case, upside, base case, expected, worst-case, downside; any case, hyphen, underscore or spacing),
    and the result always carries the canonical names;
  * a confidence written as a fraction between 0 and 1 (0.7, 0.70, "0.7", ".7") is read as a whole percentage (70), rounded half up;
  * NOTHING IS INVENTED: a missing or empty field, a missing scenario, an unknown name, a name given twice, 1.0, 100.5, a negative, a word and a bool are all still rejected, and the
    whole set is dropped (all-or-nothing is unchanged);
  * the finding for a dropped set says WHICH scenario and WHICH fields failed, by name only: it never contains anything the model wrote.
"""

import copy
import json
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_reasoning as r  # noqa: E402

SECRET = "SECRET-MODEL-TEXT-424242"


def scenario(confidence=70, **over):
    base = {"description": "d " + SECRET, "timeline": "6 months", "resource_requirements": "r", "confidence_percentage": confidence, "key_assumptions": ["a"], "risks": ["k"]}
    base.update(over)
    return base


def answer(scenarios):
    return json.dumps({"response": "Do X.", "reasoning_chain": ["one"], "scenarios": scenarios, "pre_consultation_requests": {}})


CANON = {"optimistic": scenario(25), "baseline": scenario(55), "pessimistic": scenario(20)}


def renamed(**names):
    """CANON with the given canonical names replaced by other names: renamed(optimistic="best-case")."""
    return {names.get(key, key): copy.deepcopy(value) for key, value in CANON.items()}


class ScenarioNameTests(unittest.TestCase):
    def test_every_alias_is_read_as_its_canonical_name(self):
        for alias, canonical in r.SCENARIO_ALIASES.items():
            others = {k: v for k, v in CANON.items() if k != canonical}
            parsed = r.parse_cao_output(answer({alias: CANON[canonical], **others}))
            self.assertIsNotNone(parsed.scenarios, alias)
            self.assertEqual(parsed.findings, [], alias)
            self.assertEqual(set(parsed.scenarios), set(r.SCENARIO_NAMES), alias)
            self.assertEqual(parsed.scenarios[canonical]["confidence_percentage"], CANON[canonical]["confidence_percentage"], alias)

    def test_the_names_the_brief_listed_are_all_in_the_table(self):
        wanted = {"optimistic": ("optimistic", "best-case", "upside", "best case"), "baseline": ("baseline", "base-case", "expected", "base case"),
                  "pessimistic": ("pessimistic", "worst-case", "downside", "worst case")}
        for canonical, names in wanted.items():
            for name in names:
                self.assertEqual(r.SCENARIO_ALIASES.get(r._alias_key(name)), canonical, name)

    def test_case_hyphens_underscores_and_spacing_do_not_matter(self):
        for spelled in ("Best-Case", "BEST CASE", "best_case", "  best   case ", "Best--Case", "best-_case"):
            parsed = r.parse_cao_output(answer(renamed(optimistic=spelled)))
            self.assertIsNotNone(parsed.scenarios, repr(spelled))

    def test_all_three_can_be_renamed_at_once_and_come_back_canonical(self):
        parsed = r.parse_cao_output(answer(renamed(optimistic="upside", baseline="expected", pessimistic="downside")))
        self.assertEqual(list(parsed.scenarios), list(r.SCENARIO_NAMES))
        self.assertEqual([parsed.scenarios[n]["confidence_percentage"] for n in r.SCENARIO_NAMES], [25, 55, 20])

    def test_an_unknown_name_is_not_guessed_at_and_drops_the_set(self):
        for odd in ("most likely", "moderate", "scenario 1", "best", "stretch"):
            parsed = r.parse_cao_output(answer(renamed(baseline=odd)))
            self.assertIsNone(parsed.scenarios, odd)
            self.assertTrue(any("baseline: missing" in f for f in parsed.findings), (odd, parsed.findings))

    def test_a_name_given_twice_is_ambiguous_so_the_set_is_dropped(self):
        both = {**CANON, "best-case": scenario(99)}  # "optimistic" and "best-case" are the same scenario
        parsed = r.parse_cao_output(answer(both))
        self.assertIsNone(parsed.scenarios)
        self.assertTrue(any("optimistic: given more than once" in f for f in parsed.findings), parsed.findings)

    def test_an_extra_unrelated_key_is_ignored_as_it_always_was(self):
        parsed = r.parse_cao_output(answer({**CANON, "notes": {"anything": 1}}))
        self.assertIsNotNone(parsed.scenarios)
        self.assertEqual(set(parsed.scenarios), set(r.SCENARIO_NAMES))

    def test_scenarios_that_are_not_an_object_of_scenarios_are_dropped(self):
        for raw in ([CANON["optimistic"]] * 3, "optimistic", 5, [], {}):
            self.assertIsNone(r.normalize_scenarios(raw), repr(raw)[:40])


class ConfidenceTests(unittest.TestCase):
    def conf(self, given):
        parsed = r.parse_cao_output(answer({**CANON, "baseline": scenario(given)}))
        return None if parsed.scenarios is None else parsed.scenarios["baseline"]["confidence_percentage"]

    def test_a_fraction_between_zero_and_one_is_read_as_a_percentage(self):
        for given, expected in ((0.7, 70), (0.70, 70), ("0.7", 70), (".7", 70), (0.05, 5), (0.999, 100), (0.005, 1), (0.001, 0), ("0.25", 25), (0.555, 56), (0.5, 50)):
            self.assertEqual(self.conf(given), expected, given)

    def test_the_old_forms_still_work_and_are_unchanged(self):
        for given, expected in ((70, 70), (70.0, 70), ("70", 70), ("70%", 70), (" 70 ", 70), (0, 0), (100, 100), ("0", 0)):
            self.assertEqual(self.conf(given), expected, repr(given))

    def test_the_ambiguous_and_the_wrong_are_still_rejected(self):
        for given in ("1.0", "0.7%", "70.5", 100.5, 101, 150, -1, -0.5, "high", "", None, True, False, [70], {"v": 70}, float("nan"), float("inf"), "1e2"):
            self.assertIsNone(self.conf(given), repr(given))

    def test_the_number_one_is_still_read_as_one_percent_a_known_quirk_that_this_change_leaves_alone(self):
        # 1 and 1.0 mean 1% here (a whole number is a percentage, as 70.0 is 70). A model that means 100% by writing 1.0 is recorded as 1%. Pinned so a change to it is a decision, not an accident.
        for given in (1, 1.0, "1"):
            self.assertEqual(self.conf(given), 1, repr(given))

    def test_a_confidence_that_is_not_one_of_the_two_readings_never_becomes_a_default(self):
        parsed = r.parse_cao_output(answer({**CANON, "baseline": scenario("unknown")}))
        self.assertIsNone(parsed.scenarios)  # not 50, not 0: the whole set goes


class NothingIsInventedTests(unittest.TestCase):
    def test_every_required_field_missing_or_empty_still_drops_the_whole_set(self):
        for field in r.SCENARIO_FIELDS:
            for bad in ("__missing__", None, "", []):
                data = copy.deepcopy(CANON)
                if bad == "__missing__":
                    del data["pessimistic"][field]
                else:
                    data["pessimistic"][field] = bad
                parsed = r.parse_cao_output(answer(data))
                self.assertIsNone(parsed.scenarios, (field, bad))
                self.assertEqual(parsed.response, "Do X.")  # the recommendation survives

    def test_a_missing_scenario_is_never_filled_in(self):
        for gone in r.SCENARIO_NAMES:
            parsed = r.parse_cao_output(answer({k: v for k, v in CANON.items() if k != gone}))
            self.assertIsNone(parsed.scenarios, gone)

    def test_a_complete_set_is_unchanged_by_all_this(self):
        parsed = r.parse_cao_output(answer(CANON))
        self.assertEqual(parsed.findings, [])
        self.assertEqual(parsed.scenarios["baseline"], r.normalize_scenario(CANON["baseline"]))
        self.assertEqual(set(parsed.scenarios["baseline"]), set(r.SCENARIO_FIELDS))

    def test_null_scenarios_are_still_valid_and_not_a_finding(self):
        parsed = r.parse_cao_output(json.dumps({"response": "Do X.", "reasoning_chain": ["one"], "scenarios": None}))
        self.assertEqual((parsed.scenarios, parsed.findings), (None, []))


class TheFindingNamesWhatFailedTests(unittest.TestCase):
    def finding(self, scenarios):
        parsed = r.parse_cao_output(answer(scenarios))
        self.assertIsNone(parsed.scenarios)
        hits = [f for f in parsed.findings if f.startswith("scenarios were present but incomplete or malformed; dropped")]
        self.assertEqual(len(hits), 1, parsed.findings)
        return hits[0]

    def test_the_original_sentence_is_kept_so_nothing_that_reads_it_breaks(self):
        self.assertTrue(self.finding({**CANON, "pessimistic": scenario(risks=[])}).startswith("scenarios were present but incomplete or malformed; dropped ("))

    def test_it_names_the_scenario_and_the_fields(self):
        bad = {**CANON, "pessimistic": scenario("high", risks=[], timeline="")}
        self.assertIn("pessimistic: timeline, confidence_percentage, risks", self.finding(bad))

    def test_it_names_every_scenario_that_is_wrong(self):
        bad = {"optimistic": scenario(description=""), "baseline": scenario(), "pessimistic": scenario(key_assumptions=None)}
        text = self.finding(bad)
        self.assertIn("optimistic: description", text)
        self.assertIn("pessimistic: key_assumptions", text)
        self.assertNotIn("baseline:", text)

    def test_it_says_missing_for_a_scenario_that_is_not_there_and_counts_unknown_names(self):
        text = self.finding({"optimistic": scenario(), "baseline": scenario(), "most likely": scenario(), "stretch": scenario()})
        self.assertIn("pessimistic: missing", text)
        self.assertIn("2 unrecognised scenario name(s)", text)

    def test_it_never_repeats_anything_the_model_wrote(self):
        weird = "ZZ-UNIQUE-KEY-777"
        bad = {"optimistic": scenario(), weird: scenario(), "pessimistic": {**scenario(), "risks": [SECRET], "timeline": ""}}
        text = self.finding(bad)
        for forbidden in (SECRET, weird, "6 months"):
            self.assertNotIn(forbidden, text, forbidden)

    def test_it_is_bounded(self):
        many = {f"name {i}": scenario() for i in range(500)}
        self.assertLessEqual(len(self.finding(many)), len("scenarios were present but incomplete or malformed; dropped ()") + r.MAX_PROBLEM_CHARS)

    def test_scenario_problems_is_empty_for_a_good_set_and_safe_on_garbage(self):
        self.assertEqual(r.scenario_problems(CANON), [])
        for raw in (None, 5, "x", [], [1], {}, {"optimistic": 5}):
            self.assertIsInstance(r.scenario_problems(raw), list)


if __name__ == "__main__":
    unittest.main()

