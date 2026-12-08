"""
The 48-HOUR FETCH JOB (app/orchestration/fetch_scheduler.py) and the STRATEGIC SWEEP it runs (fetch_orchestrator.run_full_sweep).

    cd backend; python -m unittest tests.test_fetch_scheduler

Groups:
  1. THE LOOP: waits 48 hours (172,800 s) BEFORE the first sweep, runs one, waits again, repeats. Time is a recording stand-in, so nothing here sleeps.
  2. ERRORS: a sweep that raises is logged and the loop carries on; cancellation stops it promptly; nothing can raise into the app.
  3. THE SWITCH: ENABLE_SCHEDULED_FETCH defaults ON, a typo is OFF, and start/stop manage one task.
  4. THE APP: through the real FastAPI startup and shutdown hooks (TestClient): the job starts on launch, stops on shutdown, never blocks the app starting.
  5. THE SWEEP: geopolitics, climate_change and aqua_economics are queued, searched with a 5 second pause between searches, ingested through the REAL web_ingest.ingest_to_rag
     with epistemic tags, de-duplicated, counted, and summarised as "Fetched X geopolitics, Y climate, Z economics docs."
  6. THE TAGS: what is stored for a geopolitics page (source_name, reliability, source_type, domain), and that an official source outranks a news article.

No network, OpenAI, Pinecone or database: the fetch queue, the search, the database and the vector store are the same stand-ins tests/test_fetch_orchestrator.py uses.
HONEST LIMITS: these tests prove the timing LOGIC (the recorded waits), not that a real server stays up for 48 hours: an in-memory clock resets on every restart, which is why
the module says to call a sweep from outside on a host that sleeps. They do not prove what Tavily really returns for the new sources, and IPCC refused an automated check.
"""

import asyncio
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db, fetch_queue  # noqa: E402
from app.orchestration import domain_registry as reg  # noqa: E402
from app.orchestration import fetch_orchestrator as orch  # noqa: E402
from app.orchestration import fetch_scheduler as sched  # noqa: E402
from app.rag import retrieval, web_search  # noqa: E402
from tests.test_epistemic_tagger import FakeClaims, FakeStore, world  # noqa: E402
from tests.test_fetch_orchestrator import Env, FakeQueue, hit  # noqa: E402

GEO, CLI, ECO = reg.STRATEGIC_DOMAINS
WTO_PAGE = "https://www.wto.org/english/tratop_e/rulesneg_e/fish_e/fish_e.htm"
NEWS_PAGE = "https://thefishsite.com/articles/wto-fish-subsidy-deal-explained"
IPCC_PAGE = "https://www.ipcc.ch/report/ar6/wg2/chapter-5"
WB_PAGE = "https://www.worldbank.org/en/research/commodity-markets/outlook"


def run(coro):
    return asyncio.run(coro)


class Clock:
    """A stand-in for asyncio.sleep: records every wait and returns at once."""

    def __init__(self):
        self.waits = []

    async def sleep(self, seconds):
        self.waits.append(seconds)


class Sweeps:
    """A stand-in for run_full_sweep: counts calls, optionally raises or returns scripted results (the last one repeats)."""

    def __init__(self, *results):
        self.results, self.calls = list(results), 0

    async def __call__(self):
        self.calls += 1
        item = self.results[min(self.calls - 1, len(self.results) - 1)] if self.results else {"started": True, "summary": "Fetched 0 geopolitics, 0 climate, 0 economics docs."}
        if isinstance(item, BaseException):
            raise item
        return item


@contextlib.contextmanager
def switch(value):
    """ENABLE_SCHEDULED_FETCH set to ``value`` (None removes it), restored on exit."""
    env = {k: v for k, v in os.environ.items() if k != sched.SWITCH_ENV}
    if value is not None:
        env[sched.SWITCH_ENV] = value
    with mock.patch.dict(os.environ, env, clear=True):
        yield


def captured(coro):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = run(coro)
    return result, out.getvalue()



# ================================================================================================ 1. THE LOOP
class LoopTests(unittest.TestCase):
    def test_the_interval_is_exactly_48_hours_in_seconds(self):
        self.assertEqual(sched.FETCH_INTERVAL_SECONDS, 172_800)
        self.assertEqual(sched.FETCH_INTERVAL_SECONDS, 48 * 60 * 60)

    def test_it_waits_48_hours_before_the_first_sweep_and_between_every_sweep(self):
        clock, sweeps = Clock(), Sweeps()
        cycles, _ = captured(sched.scheduled_fetch_job(max_cycles=3, sweep=sweeps, sleep=clock.sleep))
        self.assertEqual((cycles, sweeps.calls), (3, 3))
        self.assertEqual(clock.waits, [172_800, 172_800, 172_800])  # first wait, then one between each pair of sweeps: no wait after the last

    def test_a_sweep_never_runs_before_the_first_wait_is_over(self):
        order = []

        async def sleep(seconds):
            order.append(("wait", seconds))

        async def sweep():
            order.append(("sweep",))
            return {"started": True, "summary": "x"}
        captured(sched.scheduled_fetch_job(max_cycles=1, sweep=sweep, sleep=sleep))
        self.assertEqual(order, [("wait", 172_800), ("sweep",)])

    def test_the_default_sweep_is_run_full_sweep(self):
        fake = mock.AsyncMock(return_value={"started": True, "summary": "Fetched 1 geopolitics, 0 climate, 0 economics docs.", "new_documents": 1, "duplicates": 0})
        with mock.patch.object(orch, "run_full_sweep", fake):
            cycles, out = captured(sched.scheduled_fetch_job(first_delay_seconds=0, interval_seconds=0, max_cycles=2))
        self.assertEqual((cycles, fake.await_count), (2, 2))
        self.assertIn("Fetched 1 geopolitics, 0 climate, 0 economics docs.", out)

    def test_each_finished_sweep_prints_its_summary_line_and_counts(self):
        sweeps = Sweeps({"started": True, "summary": "Fetched 4 geopolitics, 2 climate, 1 economics docs.", "new_documents": 7, "duplicates": 3})
        _, out = captured(sched.scheduled_fetch_job(max_cycles=1, sweep=sweeps, sleep=Clock().sleep))
        self.assertIn("scheduled fetch: Fetched 4 geopolitics, 2 climate, 1 economics docs. (7 new, 3 already known)", out)

    def test_a_sweep_that_did_not_start_says_why(self):
        sweeps = Sweeps({"started": False, "reason": "fetching is switched OFF (KNOWLEDGE_INGEST is not on), so nothing was fetched or ingested"})
        _, out = captured(sched.scheduled_fetch_job(max_cycles=1, sweep=sweeps, sleep=Clock().sleep))
        self.assertIn("skipped: fetching is switched OFF", out)

    def test_an_odd_result_is_reported_not_raised(self):
        for odd in (None, "text", 5, [], {}):
            _, out = captured(sched.scheduled_fetch_job(max_cycles=1, sweep=Sweeps(odd), sleep=Clock().sleep))
            self.assertIn("scheduled fetch:", out, repr(odd))


# ================================================================================================ 2. ERRORS
class ErrorTests(unittest.TestCase):
    def test_a_sweep_that_raises_is_logged_and_the_loop_carries_on(self):
        clock = Clock()
        sweeps = Sweeps(RuntimeError("boom"), {"started": True, "summary": "Fetched 2 geopolitics, 0 climate, 0 economics docs.", "new_documents": 2, "duplicates": 0})
        with self.assertLogs("app.orchestration.fetch_scheduler", level="ERROR") as logs:
            cycles, out = captured(sched.scheduled_fetch_job(max_cycles=2, sweep=sweeps, sleep=clock.sleep))
        self.assertEqual((cycles, sweeps.calls), (2, 2))  # the failure did not end the job
        self.assertEqual(clock.waits, [172_800, 172_800])  # and it still waited the full interval before the next sweep
        self.assertIn("the sweep failed (RuntimeError)", out)
        self.assertIn("Fetched 2 geopolitics", out)
        self.assertIn("RuntimeError", "\n".join(logs.output))

    def test_an_error_message_with_request_data_is_never_logged_or_printed(self):
        sweeps = Sweeps(RuntimeError("Authorization: Bearer sk-ant-SECRET-TOKEN-123456"))
        with self.assertLogs("app.orchestration.fetch_scheduler", level="ERROR") as logs:
            _, out = captured(sched.scheduled_fetch_job(max_cycles=1, sweep=sweeps, sleep=Clock().sleep))
        self.assertNotIn("SECRET-TOKEN", out + "\n".join(logs.output))

    def test_every_kind_of_failure_is_survived_many_times_over(self):
        sweeps = Sweeps(ValueError("a"), KeyError("b"), ConnectionError("c"), TimeoutError("d"), OSError("e"), {"started": False, "reason": "off"})
        with self.assertLogs("app.orchestration.fetch_scheduler", level="ERROR"):
            cycles, _ = captured(sched.scheduled_fetch_job(max_cycles=6, sweep=sweeps, sleep=Clock().sleep))
        self.assertEqual((cycles, sweeps.calls), (6, 6))

    def test_cancellation_stops_the_job_and_is_not_swallowed(self):
        async def scenario():
            task = asyncio.create_task(sched.scheduled_fetch_job(first_delay_seconds=3600, sweep=Sweeps()))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        run(scenario())

    def test_cancellation_inside_a_running_sweep_is_not_mistaken_for_a_failed_sweep(self):
        async def sweep():
            raise asyncio.CancelledError()

        async def scenario():
            with self.assertRaises(asyncio.CancelledError):
                await sched.scheduled_fetch_job(max_cycles=2, sweep=sweep, sleep=Clock().sleep)
        run(scenario())

    def test_the_real_sweep_never_raises_even_when_everything_under_it_does(self):
        with mock.patch.object(orch, "blocked_reason", side_effect=RuntimeError("explode")), self.assertLogs("app.orchestration.fetch_orchestrator", level="ERROR"):
            result = run(orch.run_full_sweep())
        self.assertFalse(result["started"])
        self.assertIn("RuntimeError", result["reason"])
        self.assertFalse(orch.is_running())  # the one-at-a-time flag was released

    def test_a_search_api_error_inside_a_sweep_is_a_failed_request_not_a_crash(self):
        env = Env()
        env.search = lambda query, include_domains=None: web_search.SearchResult(False, "tavily", error="Tavily answered 429")
        with env:
            result = run(orch.run_full_sweep())
        self.assertTrue(result["started"])
        self.assertEqual((result["new_documents"], result["summary"]), (0, "Fetched 0 geopolitics, 0 climate, 0 economics docs."))
        self.assertTrue(all(r["status"] == "FAILED" for r in env.queue.rows if r["status"] != "PENDING"))


# ================================================================================================ 3. THE SWITCH
class SwitchTests(unittest.TestCase):
    def test_it_is_on_by_default_when_the_variable_is_not_set_or_blank(self):
        for value in (None, "", "   "):
            with switch(value):
                self.assertTrue(sched.enabled(), repr(value))

    def test_the_usual_ways_of_saying_on_and_off(self):
        for value in ("true", "TRUE", " True ", "on", "1", "yes"):
            with switch(value):
                self.assertTrue(sched.enabled(), value)
        for value in ("false", "FALSE", " False ", "off", "0", "no"):
            with switch(value):
                self.assertFalse(sched.enabled(), value)

    def test_a_typo_is_off_and_says_so_because_the_job_spends_money(self):
        for value in ("of", "flase", "enabled", "2", "disable"):
            with switch(value), self.assertLogs("app.orchestration.fetch_scheduler", level="WARNING") as logs:
                self.assertFalse(sched.enabled(), value)
            self.assertIn("OFF", "\n".join(logs.output))

    def test_the_variable_is_read_on_every_call_so_flipping_it_needs_no_restart(self):
        with switch("true"):
            self.assertTrue(sched.enabled())
            os.environ[sched.SWITCH_ENV] = "false"
            self.assertFalse(sched.enabled())


class StartStopTests(unittest.TestCase):
    def tearDown(self):
        run(sched.stop_fetch_job())

    def test_switched_off_nothing_starts(self):
        async def scenario():
            with switch("false"):
                return sched.start_fetch_job(), sched.is_running()
        self.assertEqual(run(scenario()), (None, False))

    def test_switched_on_it_starts_one_task_and_a_second_call_returns_the_same_one(self):
        async def scenario():
            with switch("true"), contextlib.redirect_stdout(io.StringIO()):
                first = sched.start_fetch_job()
                second = sched.start_fetch_job()
                running = sched.is_running()
                await sched.stop_fetch_job()
                return first is second and first is not None, running, sched.is_running()
        self.assertEqual(run(scenario()), (True, True, False))

    def test_with_no_running_loop_it_returns_none_instead_of_raising(self):
        with switch("true"):
            self.assertIsNone(sched.start_fetch_job())

    def test_stopping_cancels_the_task_and_stopping_twice_is_harmless(self):
        async def scenario():
            with switch("true"), contextlib.redirect_stdout(io.StringIO()):
                task = sched.start_fetch_job()
                await sched.stop_fetch_job()
                await sched.stop_fetch_job()
                return task.cancelled() or task.done()
        self.assertTrue(run(scenario()))


# ================================================================================================ 4. THE APP: the real startup and shutdown hooks
class AppLifecycleTests(unittest.TestCase):
    """Drives app.main through Starlette's TestClient, which runs the real startup and shutdown events."""

    def setUp(self):
        from fastapi.testclient import TestClient

        from app.main import app
        self.app, self.client_class = app, TestClient
        env = {k: v for k, v in os.environ.items() if k not in (sched.SWITCH_ENV, "ORCHESTRATION_OPTIMIZER_SCHEDULE")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: run(sched.stop_fetch_job()))

    def test_the_job_starts_when_the_app_launches_and_stops_when_it_shuts_down(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.client_class(self.app) as client:
            self.assertTrue(sched.is_running())  # started by the startup hook, with no ENABLE_SCHEDULED_FETCH set: the default is ON
            self.assertEqual(client.get("/api/health").json(), {"status": "ok"})  # and the app serves requests alongside it
        self.assertFalse(sched.is_running())  # the shutdown hook cancelled it
        self.assertIn("scheduled fetch: the 48-hour job is scheduled", out.getvalue())
        self.assertIn("first sweep in 48 hours", out.getvalue())

    def test_the_first_sweep_is_not_run_at_startup(self):
        fake = mock.AsyncMock(return_value={"started": True, "summary": "x", "new_documents": 0, "duplicates": 0})
        with mock.patch.object(orch, "run_full_sweep", fake), contextlib.redirect_stdout(io.StringIO()), self.client_class(self.app):
            self.assertTrue(sched.is_running())
        self.assertEqual(fake.await_count, 0)  # a deploy or restart must not trigger a burst of searches

    def test_with_the_variable_false_the_app_starts_and_no_job_runs(self):
        with mock.patch.dict(os.environ, {sched.SWITCH_ENV: "false"}), contextlib.redirect_stdout(io.StringIO()), self.client_class(self.app) as client:
            self.assertFalse(sched.is_running())
            self.assertEqual(client.get("/api/health").status_code, 200)

    def test_a_scheduler_that_cannot_start_never_stops_the_app_from_starting(self):
        out = io.StringIO()
        with mock.patch.object(sched, "start_fetch_job", side_effect=RuntimeError("no loop")), contextlib.redirect_stdout(out), self.client_class(self.app) as client:
            self.assertEqual(client.get("/api/health").status_code, 200)
        self.assertIn("could not start (RuntimeError)", out.getvalue())

    def test_a_scheduler_that_cannot_stop_never_blocks_shutdown(self):
        out = io.StringIO()
        with mock.patch.object(sched, "stop_fetch_job", side_effect=RuntimeError("stuck")), contextlib.redirect_stdout(out), self.client_class(self.app):
            pass
        self.assertIn("could not stop cleanly (RuntimeError)", out.getvalue())

    def test_it_sits_alongside_the_optimization_job_without_disturbing_it(self):
        from app.orchestration import optimization_engine
        with mock.patch.dict(os.environ, {optimization_engine.SCHEDULE_ENV: "true"}), contextlib.redirect_stdout(io.StringIO()), self.client_class(self.app):
            self.assertTrue(sched.is_running())
            self.assertIsNotNone(optimization_engine._job)  # both jobs run at once
        self.assertFalse(sched.is_running())
        self.assertIsNone(optimization_engine._job)


# ================================================================================================ 5. THE SWEEP
def page(url, title="A page"):
    return hit(url, title)


# One distinct page per topic: geopolitics gets an official and a news page for each topic, climate and economics one official page each.
PAGES = {
    GEO: lambda i: [page(f"https://www.wto.org/english/news_e/fish_{i}.htm", f"WTO fisheries note {i}"), page(f"https://thefishsite.com/articles/trade-{i}", f"Trade news {i}")],
    CLI: lambda i: [page(f"https://www.ipcc.ch/report/ar6/wg2/chapter-{i}", f"IPCC chapter {i}")],
    ECO: lambda i: [page(f"https://www.worldbank.org/en/research/commodity-markets/report-{i}", f"Commodity outlook {i}")],
}


def strategic_search(query, include_domains=None):
    for key in reg.STRATEGIC_DOMAINS:
        if query in reg.REGISTRY[key].queries:
            return web_search.SearchResult(True, "tavily", PAGES[key](reg.REGISTRY[key].queries.index(query)))
    return web_search.SearchResult(True, "tavily", [])


def sweep_env(**kw):
    """An Env whose search answers by topic (a different page per topic) and still records every search it is asked."""
    env = Env(**kw)

    def search(query, include_domains=None):
        env.searches.append((query, include_domains))
        return strategic_search(query, include_domains)
    env.search = search
    return env


class SweepTests(unittest.TestCase):
    def sweep(self, env=None):
        env = env or sweep_env()
        with env:
            with contextlib.redirect_stdout(io.StringIO()):
                result = run(orch.run_full_sweep())
            entry = orch._log_sweep.await_args.args[0] if orch._log_sweep.await_args else None
        return result, env, entry

    def test_it_queues_two_topics_for_each_of_the_three_strategic_domains_and_nothing_else(self):
        result, env, _ = self.sweep()
        queued = [orch.parse_request(r["query"])[0] for r in env.queue.rows]
        self.assertEqual(sorted(queued), sorted([GEO] * 2 + [CLI] * 2 + [ECO] * 2))
        self.assertTrue(all(r["status"] == "DONE" for r in env.queue.rows))
        self.assertEqual((result["started"], result["ran"]), (True, 6))

    def test_the_summary_line_has_the_exact_wording_and_the_new_counts(self):
        result, _, entry = self.sweep()
        self.assertEqual(result["summary"], "Fetched 4 geopolitics, 2 climate, 2 economics docs.")
        self.assertEqual(result["counts"], {GEO: 4, CLI: 2, ECO: 2})
        self.assertEqual((result["new_documents"], result["duplicates"]), (8, 0))
        self.assertEqual(entry["summary"], result["summary"])
        self.assertEqual(orch.sweep_summary({GEO: 0, CLI: 0, ECO: 0}), "Fetched 0 geopolitics, 0 climate, 0 economics docs.")
        self.assertEqual(orch.sweep_summary({}), "Fetched 0 geopolitics, 0 climate, 0 economics docs.")

    def test_there_is_a_five_second_pause_between_searches_and_none_before_the_first(self):
        _, env, _ = self.sweep()
        self.assertEqual(len(env.searches), 6)
        self.assertEqual(env.pauses, [5.0] * 5)  # six searches, five gaps

    def test_the_pause_can_be_set_and_a_bad_value_is_the_default_never_zero(self):
        for raw, expected in (("2", 2.0), ("0", 0.0), ("7.5", 7.5), ("abc", 5.0), ("-3", 5.0), ("nan", 5.0), ("inf", 5.0), ("", 5.0), ("1e9", 60.0)):
            with mock.patch.dict(os.environ, {orch.SOURCE_DELAY_ENV: raw}):
                self.assertEqual(orch.source_delay(), expected, raw)
        with mock.patch.dict(os.environ, {orch.SOURCE_DELAY_ENV: "3"}):
            _, env, _ = self.sweep()
        self.assertEqual(env.pauses, [3.0] * 5)

    def test_the_real_pause_really_sleeps_for_that_long(self):
        sleeper = mock.AsyncMock()
        with mock.patch.object(orch.asyncio, "sleep", sleeper):
            run(orch._pause(5.0))
        sleeper.assert_awaited_once_with(5.0)

    def test_the_daily_cycle_pauses_too(self):
        env = Env(hits=[hit("https://www.woah.org/en/what-we-do/standards/codes-and-manuals/a")])
        with env:
            for topic in ("first topic about fish", "second topic about fish"):
                env.queue.add(orch.request_query(reg.DOMAIN_FISH_HEALTH, topic), "CAO", "HIGH")
            run(orch.execute_fetch_cycle())
        self.assertEqual(env.pauses, [5.0])

    def test_a_page_already_in_the_knowledge_base_is_a_duplicate_and_is_not_counted(self):
        env = Env(hits=[hit(WTO_PAGE, "WTO fisheries subsidies")])  # the same page for every search
        result, env, _ = self.sweep(env)
        self.assertEqual(result["counts"][GEO], 1)  # ingested once, by the first geopolitics request
        self.assertEqual(result["duplicates"], 1)  # and the second request found it already there
        self.assertEqual(len(env.store.upserted), len({c["chunk_id"] for c in env.store.upserted}))  # nothing stored twice

    def test_a_second_sweep_does_not_ingest_the_same_pages_again(self):
        env = sweep_env()
        with env, contextlib.redirect_stdout(io.StringIO()):
            first = run(orch.run_full_sweep())
            again = lambda query, include_domains=None: web_search.SearchResult(True, "tavily", PAGES[GEO](0) + PAGES[CLI](0))  # pages the first sweep already stored
            with mock.patch.object(web_search, "web_search", again):
                second = run(orch.run_full_sweep())
        self.assertEqual(first["new_documents"], 8)
        self.assertEqual(second["new_documents"], 0)  # every page it returned was already stored
        self.assertGreater(second["duplicates"], 0)

    def test_pages_from_outside_a_domains_curated_hosts_are_never_ingested(self):
        env = Env(hits=[hit("https://medium.com/@x/wto-fish"), hit("https://www.wto.org.evil.example/x"), hit(WTO_PAGE)])
        result, env, _ = self.sweep(env)
        self.assertEqual({c["source_url"] for c in env.store.upserted}, {WTO_PAGE})
        self.assertEqual(result["counts"], {GEO: 1, CLI: 0, ECO: 0})

    def test_with_fetching_switched_off_nothing_is_queued_searched_or_ingested(self):
        for switch_value in ("", "off", "no"):
            env = sweep_env(switch=switch_value)
            result, env, entry = self.sweep(env)
            self.assertFalse(result["started"], switch_value)
            self.assertIn("switched OFF", result["reason"])
            self.assertEqual((env.queue.rows, env.searches, env.store.upserted, entry), ([], [], [], None))

    def test_with_no_tavily_key_it_refuses_rather_than_using_an_unlimited_search(self):
        result, env, _ = self.sweep(sweep_env(tavily=""))
        self.assertFalse(result["started"])
        self.assertIn("TAVILY_API_KEY", result["reason"])
        self.assertEqual((env.queue.rows, env.searches), ([], []))

    def test_a_sweep_leaves_the_executives_requests_and_the_core_domains_alone(self):
        env = sweep_env()
        with env:
            mine = env.queue.add("nitrite in recirculating systems", "CTO", "HIGH")
            core = env.queue.add(orch.request_query(reg.DOMAIN_FISH_HEALTH, "fish vaccination strategies"), "CAO", "HIGH")
            with contextlib.redirect_stdout(io.StringIO()):
                run(orch.run_full_sweep())
        self.assertEqual(env.queue.get(mine)["status"], "PENDING")
        self.assertEqual(env.queue.get(core)["status"], "PENDING")  # a core-domain request waits for the daily cycle, it is not run (or paused for) by the sweep
        self.assertFalse(any(q == "fish vaccination strategies" for q, _ in env.searches))

    def test_the_sweep_is_bounded_in_searches_and_pages(self):
        env = sweep_env()
        with env:
            for key in reg.STRATEGIC_DOMAINS:  # a backlog far bigger than one sweep may run
                for topic in reg.REGISTRY[key].queries[2:5]:
                    env.queue.add(orch.request_query(key, topic), "CAO", "HIGH")
            with contextlib.redirect_stdout(io.StringIO()):
                result = run(orch.run_full_sweep())
        self.assertEqual(result["ran"], orch.MAX_FETCHES_PER_SWEEP)
        self.assertEqual(len(env.searches), orch.MAX_FETCHES_PER_SWEEP)

    def test_a_sweep_logs_to_the_console_and_writes_one_audit_row(self):
        entry = {"summary": "Fetched 1 geopolitics, 2 climate, 3 economics docs.", "new_documents": 6, "duplicates": 0, "ran": 3, "note": ""}
        written, out = [], io.StringIO()

        async def fake_run(fn, *args):
            written.append((fn.__name__, args[0]))

        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", fake_run), contextlib.redirect_stdout(out), \
                self.assertNoLogs("app.orchestration.fetch_orchestrator", level="ERROR"):
            run(orch._log_sweep(entry))
        self.assertIn("fetch sweep: Fetched 1 geopolitics, 2 climate, 3 economics docs.", out.getvalue())
        self.assertEqual(written, [("_sweep_log_sync", entry)])  # one audit row, written by the sweep's own sync function

    def test_the_audit_row_is_a_fetch_sweep_action_by_the_fetcher_actor(self):
        statements = []

        class Cursor:
            def execute(self, sql, params):
                statements.append((sql, params))

        @contextlib.contextmanager
        def transaction():
            yield type("Conn", (), {"cursor": staticmethod(lambda: Cursor())})()

        with mock.patch.object(db, "transaction", transaction):
            orch._sweep_log_sync({"summary": "Fetched 0 geopolitics, 0 climate, 0 economics docs.", "new_documents": 0})
        (sql, params), = statements
        self.assertIn('INSERT INTO "AdminAuditLog"', sql)
        self.assertEqual(params[:3], (orch.ACTOR_ID, "fetch_sweep", "FetchRequest"))
        self.assertIn("Fetched 0 geopolitics", params[4])

    def test_an_audit_trail_that_fails_never_fails_the_sweep(self):
        async def broken(fn, *args):
            raise RuntimeError("db down")
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", broken), contextlib.redirect_stdout(io.StringIO()), \
                self.assertLogs("app.orchestration.fetch_orchestrator", level="ERROR"):
            run(orch._log_sweep({"summary": "s", "new_documents": 0, "duplicates": 0, "ran": 0}))

    def test_two_sweeps_at_once_in_one_process_do_not_overlap(self):
        env = sweep_env()
        with env:
            orch._running = True
            result = run(orch.run_full_sweep())
        self.assertEqual((result["started"], result["new_documents"]), (False, 0))
        self.assertIn("already running", result["reason"])


# ================================================================================================ 6. THE TAGS: what is stored, and that Epistemic Memory can weigh it
class StoredTagTests(unittest.TestCase):
    def sweep_and_store(self, pages_by_domain=None):
        env = sweep_env()
        if pages_by_domain:
            def search(query, include_domains=None):
                env.searches.append((query, include_domains))
                for key, pages in pages_by_domain.items():
                    if query in reg.REGISTRY[key].queries[:2]:
                        return web_search.SearchResult(True, "tavily", pages)
                return web_search.SearchResult(True, "tavily", [])
            env.search = search
        with env, contextlib.redirect_stdout(io.StringIO()):
            run(orch.run_full_sweep())
        return env

    def chunk(self, env, url):
        return next(c for c in env.store.upserted if c["source_url"] == url)

    def test_a_geopolitics_page_is_stored_with_domain_source_type_reliability_and_source_name(self):
        env = self.sweep_and_store({GEO: [hit(WTO_PAGE, "WTO Agreement on Fisheries Subsidies")]})
        stored = self.chunk(env, WTO_PAGE)
        self.assertEqual((stored["domain"], stored["source_type"], stored["reliability"], stored["source_name"]), (GEO, "document", 0.9, "World Trade Organization"))
        self.assertEqual((stored["document_type"], stored["source_api"], stored["paper_title"]), ("auto_sourced_literature", "web_search", "WTO Agreement on Fisheries Subsidies"))
        self.assertEqual(stored["source_file"], WTO_PAGE)

    def test_the_same_tags_reach_the_ingested_source_row_the_coverage_tracker_counts(self):
        env = Env()
        env.search = lambda q, include_domains=None: web_search.SearchResult(True, "tavily", [hit(WTO_PAGE, "WTO fisheries")])
        with env, contextlib.redirect_stdout(io.StringIO()):
            run(orch.run_full_sweep())
        inserts = [(sql, params) for sql, params in env.claims.statements if sql.startswith("INSERT") and '"domain"' in sql]
        self.assertTrue(inserts)
        sql, params = inserts[0]
        self.assertEqual(params[-3:], (GEO, "document", 0.9))  # domain, sourceType, reliability

    def test_an_official_source_is_stored_with_a_higher_weight_than_a_news_article_about_the_same_thing(self):
        env = self.sweep_and_store({GEO: [hit(WTO_PAGE, "WTO fisheries subsidies"), hit(NEWS_PAGE, "WTO fish subsidy deal explained")]})
        official, news = self.chunk(env, WTO_PAGE), self.chunk(env, NEWS_PAGE)
        self.assertEqual((news["source_type"], news["reliability"], news["source_name"]), ("industry_report", 0.6, "The Fish Site"))
        self.assertGreater(official["reliability"], news["reliability"])

    def test_ipcc_is_stored_above_every_news_and_trade_source(self):
        env = self.sweep_and_store({CLI: [hit(IPCC_PAGE, "IPCC AR6 chapter 5")]})
        ipcc = self.chunk(env, IPCC_PAGE)
        self.assertEqual((ipcc["domain"], ipcc["source_type"], ipcc["reliability"], ipcc["source_name"]), (CLI, "document", 0.95, "IPCC"))
        self.assertGreater(ipcc["reliability"], 0.60)

    def test_a_trade_article_in_climate_change_is_capped_lower_than_in_geopolitics(self):
        from app.orchestration import epistemic_tagger as tagger
        self.assertEqual(tagger.tag_url(NEWS_PAGE, GEO).reliability, 0.60)
        self.assertEqual(tagger.tag_url(NEWS_PAGE, CLI).reliability, 0.50)

    def test_a_blog_about_these_subjects_is_never_stored_at_all(self):
        blog = "https://thefishsite.com/blog/my-view-on-wto-subsidies"
        env = self.sweep_and_store({GEO: [hit(blog, "A blog post"), hit(WTO_PAGE, "WTO")]})
        self.assertNotIn(blog, {c["source_url"] for c in env.store.upserted})

    def test_the_tags_are_in_the_metadata_line_the_models_are_shown_with_each_excerpt(self):
        env = self.sweep_and_store({GEO: [hit(WTO_PAGE, "WTO fisheries")]})
        line = retrieval._metadata_line(self.chunk(env, WTO_PAGE))
        self.assertEqual(line, "\n[Metadata: Domain=geopolitics, Source Type=document, Reliability=0.9]")

    def test_every_stored_strategic_chunk_carries_all_four_tags(self):
        env = self.sweep_and_store()
        self.assertGreater(len(env.store.upserted), 0)
        for stored in env.store.upserted:
            self.assertIn(stored["domain"], reg.STRATEGIC_DOMAINS)
            self.assertTrue(stored["source_name"])
            self.assertIn(stored["source_type"], ("document", "peer_reviewed", "industry_report"))
            self.assertTrue(0.0 < stored["reliability"] <= 1.0)

    def test_the_example_stored_geopolitics_record_for_the_report(self):
        env = self.sweep_and_store({GEO: [hit(WTO_PAGE, "WTO Agreement on Fisheries Subsidies")]})
        stored = {k: (v if k != "text" else v[:70] + "...") for k, v in self.chunk(env, WTO_PAGE).items()}
        import json
        print("\nSTORED GEOPOLITICS DOCUMENT:\n" + json.dumps(stored, indent=2, sort_keys=True))
        self.assertEqual(stored["domain"], "geopolitics")


if __name__ == "__main__":
    unittest.main()
