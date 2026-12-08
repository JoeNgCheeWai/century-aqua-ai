"""
The FETCH ORCHESTRATOR (Phase 2): schedule_fetch_cycle, prioritize_domain, execute_fetch_cycle and run_fetch_cycle.

    cd backend; python -m unittest tests.test_fetch_orchestrator

No network, OpenAI, Pinecone or real database. The fetch queue is an in-memory fake with the same functions and rules as app/governance/fetch_queue.py (claim is atomic, finish
needs FETCHING); the search is a fake; the REAL web_ingest.ingest_to_rag runs against the fake database from tests/test_epistemic_tagger.py, so de-duplication on urlKey and the
epistemic tags are exercised end to end. What it proves: the emptiest domain is fed first, covered domains get nothing, an unreadable count schedules nothing, the executives'
requests are never touched, off-source and low-reliability results are never ingested, a page is never ingested twice, and nothing runs while the switch is off.
It does NOT prove the queue SQL (tests/test_knowledge_queue.py covers that against a local Postgres) or what Tavily really returns.
"""

import asyncio
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db, fetch_queue  # noqa: E402
from app.orchestration import coverage_tracker as cov  # noqa: E402
from app.orchestration import domain_registry as reg  # noqa: E402
from app.orchestration import fetch_orchestrator as orch  # noqa: E402
from app.rag import web_search  # noqa: E402
from tests.test_epistemic_tagger import FakeClaims, FakeStore, world  # noqa: E402

G, H, T, S = reg.CORE_DOMAINS  # the four core domains; the three strategic ones are the sweep's (tests/test_fetch_scheduler.py)
TARGET = {k: c.target_documents for k, c in reg.REGISTRY.items()}
PAGE = "Aquaculture water quality: nitrite and ammonia must be monitored daily in recirculating systems. " * 6


def run(coro):
    return asyncio.run(coro)


class FakeQueue:
    """The fetch queue in memory. It enforces what the real one does: a flood is refused, claim is won once, finish only works on FETCHING."""

    def __init__(self, max_pending=50):
        self.rows, self.next_id, self.max_pending, self.claims_lost = [], 1, max_pending, set()

    def add(self, query, requester="CAO", priority="MED", status="PENDING"):
        row = {"id": self.next_id, "requester": requester, "query": query, "priority": priority, "status": status, "fetchedUrls": [], "summaryText": None}
        self.rows.append(row)
        self.next_id += 1
        return row["id"]

    def get(self, request_id):
        return next(r for r in self.rows if r["id"] == request_id)

    def order(self, rows):
        rank = {"HIGH": 0, "MED": 1, "LOW": 2}
        return sorted(rows, key=lambda r: (rank[r["priority"]], r["id"]))

    def list_tagged(self, prefix, status="PENDING", limit=25):
        return self.order([r for r in self.rows if r["status"] == status and r["query"].startswith(prefix)])[:limit]

    def query_counts(self, prefix):
        counts = {}
        for r in self.rows:
            if r["query"].startswith(prefix):
                counts[r["query"]] = counts.get(r["query"], 0) + 1
        return counts

    def create_request(self, requester, query, priority="MED"):
        if sum(1 for r in self.rows if r["status"] == "PENDING") >= self.max_pending:
            return "queue_full", None
        return "ok", self.add(query, requester, priority)

    def claim(self, request_id):
        row = self.get(request_id)
        if request_id in self.claims_lost or row["status"] != "PENDING":
            return False
        row["status"] = "FETCHING"
        return True

    def finish(self, request_id, status, urls, summary):
        row = self.get(request_id)
        if row["status"] != "FETCHING":
            return False
        row.update(status=status, fetchedUrls=list(urls), summaryText=summary)
        return True

    def reset_stale(self):
        return 0

    def patches(self):
        return [mock.patch.object(fetch_queue, name, getattr(self, name)) for name in ("list_tagged", "query_counts", "create_request", "claim", "finish", "reset_stale")]


def hit(url, title="A page", text=PAGE):
    return web_search.Hit(title, url, text)


class Env:
    """Everything a cycle touches, faked: the queue, the coverage count, the search, the database, the vector store, and the switches."""

    def __init__(self, counts=None, hits=None, switch="on", tavily="k", configured=True, unreadable=False):
        self.queue, self.claims, self.store = FakeQueue(), FakeClaims(), FakeStore()
        self.counts, self.hits, self.searches = counts if counts is not None else {}, hits if hits is not None else [], []
        self.pauses = []  # how long the cycle WOULD have waited between searches: the real pause is replaced, so no test sleeps
        self.env = {"KNOWLEDGE_INGEST": switch, "TAVILY_API_KEY": tavily}
        self.configured, self.unreadable = configured, unreadable

    def search(self, query, include_domains=None):
        self.searches.append((query, include_domains))
        return web_search.SearchResult(True, "tavily", list(self.hits))

    async def pause(self, seconds):
        self.pauses.append(seconds)

    def count(self):
        """The coverage count: the given map, or (None, reason) when ``unreadable`` (the shape the real function returns when it cannot count)."""
        return (None, "the document count could not be read (test)") if self.unreadable else self.counts

    def __enter__(self):
        self.patchers = self.queue.patches() + [
            mock.patch.object(web_search, "web_search", self.search),
            mock.patch.object(cov, "count_documents_by_domain", self.count),
            mock.patch.object(db, "is_configured", return_value=self.configured),
            mock.patch.object(orch, "_log", mock.AsyncMock()),
            mock.patch.object(orch, "_log_sweep", mock.AsyncMock()),
            mock.patch.object(orch, "_pause", self.pause),
            mock.patch.dict(os.environ, self.env),
        ]
        for p in self.patchers:
            p.start()
        self.world = world(self.claims, self.store)
        self.world.__enter__()
        return self

    def __exit__(self, *exc):
        self.world.__exit__(*exc)
        for p in reversed(self.patchers):
            p.stop()
        orch._running = False


class HelperTests(unittest.TestCase):
    def test_a_request_query_round_trips_and_keeps_its_prefix_when_cut(self):
        query = orch.request_query(H, "fish vaccination strategies")
        self.assertEqual(query, "[orch:fish_health] fish vaccination strategies")
        self.assertEqual(orch.parse_request(query), (H, "fish vaccination strategies"))
        long = orch.request_query(H, "x " * 400)
        self.assertLessEqual(len(long), fetch_queue.MAX_QUERY_CHARS)
        self.assertEqual(orch.parse_request(long)[0], H)

    def test_an_executives_request_or_an_unknown_domain_is_not_the_orchestrators(self):
        for query in ("nitrite in ponds", "[orch:made_up] topic", "[orch:fish_health]nospace", "orch:fish_health topic", "", None):
            self.assertIsNone(orch.parse_request(query), repr(query))

    def test_the_orchestrator_only_ever_writes_what_the_queue_accepts(self):
        for key, config in reg.REGISTRY.items():
            for topic in config.queries:
                query = orch.request_query(key, topic)
                self.assertGreaterEqual(len(fetch_queue.clean_query(query)), fetch_queue.MIN_QUERY_CHARS)
                self.assertEqual(fetch_queue.clean_query(query), query)  # clean_query changes nothing: no control characters, not cut

    def test_topics_are_picked_least_asked_first_then_in_registry_order(self):
        config = reg.REGISTRY[H]
        first, second, third = config.queries[:3]
        asked = {orch.request_query(H, first): 5, orch.request_query(H, second): 1}
        self.assertEqual(orch.pick_topics(config, asked, set(), 3), [third] + list(config.queries[3:5]))
        self.assertEqual(orch.pick_topics(config, {}, set(), 2), list(config.queries[:2]))

    def test_a_topic_already_waiting_is_never_picked_again(self):
        config = reg.REGISTRY[H]
        waiting = {orch.request_query(H, config.queries[0])}
        self.assertNotIn(config.queries[0], orch.pick_topics(config, {}, waiting, 3))
        self.assertEqual(orch.pick_topics(config, {}, waiting, 0), [])

    def test_a_result_must_be_on_a_curated_host_of_the_domain(self):
        hosts = orch.curated_hosts(H)
        self.assertTrue(orch.host_allowed("https://www.woah.org/en/x", hosts))
        self.assertTrue(orch.host_allowed("https://sub.int-res.com/x", hosts))
        for url in ("https://medium.com/x", "https://woah.org.evil.example/x", "https://notwoah.org/x", "junk", "", None):
            self.assertFalse(orch.host_allowed(url, hosts), repr(url))
        self.assertEqual(orch.curated_hosts("made_up"), set())
        self.assertIn("worldfishcenter.org", orch.curated_hosts(G))
        self.assertNotIn("worldfishcenter.org", orch.curated_hosts(H))



class PrioritizeTests(unittest.TestCase):
    def test_it_queues_the_least_asked_topic_with_the_domains_requester_and_the_given_priority(self):
        with Env() as env:
            result = run(orch.prioritize_domain(H, priority="HIGH", how_many=2))
        self.assertEqual((len(result.added), result.skipped), (2, ""))
        rows = [env.queue.get(i) for i in result.added]
        self.assertTrue(all(r["requester"] == "CAO" and r["priority"] == "HIGH" and r["status"] == "PENDING" for r in rows))
        self.assertEqual([orch.parse_request(r["query"]) for r in rows], [(H, t) for t in reg.REGISTRY[H].queries[:2]])

    def test_the_technology_domain_is_asked_for_by_the_cto(self):
        with Env() as env:
            result = run(orch.prioritize_domain(T))
        self.assertEqual(env.queue.get(result.added[0])["requester"], "CTO")

    def test_it_takes_a_config_when_one_is_given(self):
        config = reg.DomainConfig("custom", "Custom", "CMO", 10, ("alpha topic here", "beta topic here"), (reg.PUBMED,))
        with Env() as env:
            result = run(orch.prioritize_domain("custom", config, how_many=2))
        self.assertEqual(len(result.added), 2)
        self.assertEqual({env.queue.get(i)["requester"] for i in result.added}, {"CMO"})
        # a domain the registry does not know is queued under its own prefix, but its requests are not the orchestrator's to RUN (parse_request refuses them)
        self.assertEqual([orch.parse_request(env.queue.get(i)["query"]) for i in result.added], [None, None])

    def test_no_more_than_the_per_domain_limit_wait_at_once(self):
        with Env() as env:
            for _ in range(orch.MAX_PENDING_PER_DOMAIN + 2):
                run(orch.prioritize_domain(H, how_many=1))
            waiting = env.queue.list_tagged(orch.domain_prefix(H))
        self.assertEqual(len(waiting), orch.MAX_PENDING_PER_DOMAIN)
        self.assertEqual(len({r["query"] for r in waiting}), orch.MAX_PENDING_PER_DOMAIN)  # three different topics, none twice

    def test_a_full_domain_says_why_nothing_was_added(self):
        with Env():
            for _ in range(orch.MAX_PENDING_PER_DOMAIN):
                run(orch.prioritize_domain(H, how_many=1))
            result = run(orch.prioritize_domain(H, how_many=1))
        self.assertEqual(result.added, [])
        self.assertIn("already waiting", result.skipped)

    def test_topics_rotate_through_the_whole_domain_over_time(self):
        with Env() as env:
            for _ in range(len(reg.REGISTRY[S].queries)):
                run(orch.prioritize_domain(S, how_many=1))
                for row in env.queue.rows:
                    row["status"] = "DONE"  # each request finishes before the next day's cycle
            asked = {orch.parse_request(r["query"])[1] for r in env.queue.rows}
        self.assertEqual(asked, set(reg.REGISTRY[S].queries))

    def test_a_bad_domain_or_priority_is_refused_and_queues_nothing(self):
        with Env() as env:
            self.assertIn("not one of the registered", run(orch.prioritize_domain("made_up")).skipped)
            self.assertIn("priority", run(orch.prioritize_domain(H, priority="URGENT")).skipped)
            self.assertIn("not one of the registered", run(orch.prioritize_domain(None)).skipped)
            self.assertEqual(env.queue.rows, [])

    def test_a_full_shared_queue_is_reported_not_raised(self):
        with Env() as env:
            env.queue.max_pending = 0
            result = run(orch.prioritize_domain(H))
        self.assertEqual(result.added, [])
        self.assertIn("queue is full", result.skipped)

    def test_an_unavailable_queue_is_reported_not_raised(self):
        with Env(), mock.patch.object(fetch_queue, "list_tagged", lambda *a, **k: None):
            result = run(orch.prioritize_domain(H))
        self.assertEqual(result.added, [])
        self.assertIn("not available", result.skipped)



class ScheduleTests(unittest.TestCase):
    def schedule(self, counts):
        with Env(counts=counts) as env:
            result = run(orch.schedule_fetch_cycle())
        return result, env

    def test_an_empty_knowledge_base_queues_every_domain_at_high_with_two_topics_each(self):
        result, env = self.schedule({})
        self.assertTrue(result.ok)
        self.assertEqual([d.domain for d in result.domains], list(reg.CORE_DOMAINS))  # the daily cycle feeds the core four; the strategic three are the sweep's
        self.assertTrue(all(d.priority == "HIGH" and len(d.added) == orch.MAX_NEW_PER_HIGH_DOMAIN for d in result.domains))
        self.assertEqual(len(env.queue.rows), 2 * len(reg.CORE_DOMAINS))
        self.assertFalse(any(orch.parse_request(r["query"])[0] in reg.STRATEGIC_DOMAINS for r in env.queue.rows))

    def test_the_emptiest_domain_is_fed_first_and_a_covered_domain_gets_nothing(self):
        counts = {G: int(TARGET[G] * 0.6), H: 0, T: TARGET[T], S: int(TARGET[S] * 0.3)}
        result, env = self.schedule(counts)
        self.assertEqual([d.domain for d in result.domains], [H, S, G])  # emptiest first; technology is covered and absent
        self.assertEqual([d.priority for d in result.domains], ["HIGH", "MED", "MED"])
        self.assertEqual([len(d.added) for d in result.domains], [orch.MAX_NEW_PER_HIGH_DOMAIN, orch.MAX_NEW_PER_DOMAIN, orch.MAX_NEW_PER_DOMAIN])
        self.assertFalse(any(orch.parse_request(r["query"])[0] == T for r in env.queue.rows))

    def test_everything_covered_queues_nothing(self):
        result, env = self.schedule({k: TARGET[k] for k in TARGET})
        self.assertTrue(result.ok)
        self.assertEqual((result.domains, result.added, env.queue.rows), ([], 0, []))

    def test_priority_follows_coverage(self):
        counts = {G: int(TARGET[G] * 0.1), H: int(TARGET[H] * 0.5), T: int(TARGET[T] * 0.8), S: TARGET[S]}
        result, _ = self.schedule(counts)
        self.assertEqual({d.domain: d.priority for d in result.domains}, {G: "HIGH", H: "MED", T: "LOW"})

    def test_an_unreadable_count_queues_nothing_and_says_why(self):
        with Env(unreadable=True) as env:
            result = run(orch.schedule_fetch_cycle())
        self.assertFalse(result.ok)
        self.assertTrue(result.error)
        self.assertEqual((result.domains, env.queue.rows), ([], []))  # "cannot count" is not "everything is empty"

    def test_it_never_touches_a_request_an_executive_made(self):
        with Env() as env:
            mine = env.queue.add("nitrite in recirculating systems", "CTO", "HIGH")
            run(orch.schedule_fetch_cycle())
        self.assertEqual((env.queue.get(mine)["status"], env.queue.get(mine)["query"]), ("PENDING", "nitrite in recirculating systems"))

    def test_repeated_cycles_do_not_pile_up_duplicates(self):
        with Env() as env:
            for _ in range(3):
                run(orch.schedule_fetch_cycle())
            for key in reg.domain_keys():
                waiting = env.queue.list_tagged(orch.domain_prefix(key))
                self.assertLessEqual(len(waiting), orch.MAX_PENDING_PER_DOMAIN, key)
                self.assertEqual(len({r["query"] for r in waiting}), len(waiting), key)

    def test_the_result_is_plain_json(self):
        import json
        result, _ = self.schedule({})
        json.dumps(result.as_dict())
        self.assertEqual(result.as_dict()["added"], result.added)



WOAH = "https://www.woah.org/en/what-we-do/standards/codes-and-manuals/aquatic-code"
DAO_PAGE = "https://www.int-res.com/journals/dao/article-1"
PUBMED_PAGE = "https://pubmed.ncbi.nlm.nih.gov/12345/"


class ExecuteTests(unittest.TestCase):
    def execute(self, env, domain=H, topic="fish vaccination strategies", priority="HIGH", **kw):
        env.queue.add(orch.request_query(domain, topic), "CAO", priority)
        return run(orch.execute_fetch_cycle(**kw))

    def test_a_waiting_request_is_searched_on_the_curated_hosts_and_ingested_with_its_tags(self):
        with Env(hits=[hit(WOAH, "WOAH code"), hit(PUBMED_PAGE, "A paper")]) as env:
            result = self.execute(env)
        self.assertTrue(result.ran)
        outcome = result.outcomes[0]
        self.assertEqual((outcome.status, outcome.domain, len(outcome.ingested)), ("DONE", H, 2))
        self.assertEqual(env.searches, [("fish vaccination strategies", reg.REGISTRY[H].search_hosts())])  # the topic, limited to the domain's best hosts
        by_url = {c["source_url"]: c for c in env.store.upserted}
        self.assertEqual((by_url[WOAH]["domain"], by_url[WOAH]["source_type"], by_url[WOAH]["reliability"]), (H, "document", 0.95))
        self.assertEqual((by_url[PUBMED_PAGE]["source_type"], by_url[PUBMED_PAGE]["reliability"]), ("peer_reviewed", 0.90))
        self.assertTrue(all(c["document_type"] == "auto_sourced_literature" for c in env.store.upserted))

    def test_the_queue_row_ends_done_with_the_urls_and_a_code_written_summary(self):
        with Env(hits=[hit(WOAH)]) as env:
            self.execute(env)
        row = env.queue.rows[0]
        self.assertEqual(row["status"], "DONE")
        self.assertEqual(row["fetchedUrls"], [WOAH])
        self.assertIn("Ingested 1 new page(s)", row["summaryText"])
        self.assertTrue(row["summaryText"].startswith(f"[{H}]"))

    def test_the_same_page_is_never_ingested_twice_even_across_cycles_and_spellings(self):
        with Env(hits=[hit(WOAH)]) as env:
            first = self.execute(env)
            second = self.execute(env, topic="a different topic about vaccines")
            env.hits = [hit(WOAH + "?utm_source=newsletter#top")]
            third = self.execute(env, topic="yet another topic on fish health")
        self.assertEqual([len(o.outcomes[0].ingested) for o in (first, second, third)], [1, 0, 0])
        self.assertEqual([o.outcomes[0].duplicates for o in (first, second, third)], [0, 1, 1])
        self.assertEqual(len({c["chunk_id"] for c in env.store.upserted}), len(env.store.upserted))  # nothing was stored twice
        self.assertEqual([r["status"] for r in env.queue.rows], ["DONE", "DONE", "DONE"])  # a request that only found duplicates is still DONE

    def test_a_result_from_outside_the_curated_hosts_is_never_ingested(self):
        hits = [hit("https://medium.com/@x/vaccines"), hit("https://woah.org.evil.example/x"), hit("https://www.mdpi.com/2410-3888/1/1"), hit(WOAH)]
        with Env(hits=hits) as env:
            outcome = self.execute(env).outcomes[0]
        self.assertEqual(outcome.ingested, [WOAH])
        self.assertEqual(outcome.off_source, 3)  # even a real publisher is dropped when it is not one of THIS domain's curated sources
        self.assertEqual({c["source_url"] for c in env.store.upserted}, {WOAH})
        self.assertIn("3 not on a curated source", outcome.summary)

    def test_a_result_below_the_reliability_floor_is_never_ingested(self):
        blog = "https://www.woah.org/blog/a-post"  # a curated host, but a blog: 0.40
        with Env(hits=[hit(blog), hit(WOAH)]) as env:
            outcome = self.execute(env).outcomes[0]
        self.assertEqual((outcome.ingested, outcome.low_reliability), ([WOAH], 1))
        self.assertNotIn(blog, {c["source_url"] for c in env.store.upserted})

    def test_the_domain_cap_is_applied_to_what_is_stored(self):
        trade = "https://www.globalseafood.org/advocate/post"
        with Env(hits=[hit(trade)]) as env:
            self.execute(env, domain=G, topic="aquaculture economics and farm profitability")
            self.assertEqual(env.store.upserted[0]["reliability"], 0.60)
        with Env(hits=[hit("https://pubmed.ncbi.nlm.nih.gov/9/")]) as env:
            self.execute(env, domain=H)
            self.assertEqual(env.store.upserted[0]["reliability"], 0.90)

    def test_a_search_that_finds_nothing_usable_fails_the_request_honestly(self):
        with Env(hits=[]) as env:
            outcome = self.execute(env).outcomes[0]
        self.assertEqual((outcome.status, env.queue.rows[0]["status"], env.store.upserted), ("FAILED", "FAILED", []))
        self.assertIn("Nothing was ingested", env.queue.rows[0]["summaryText"])

    def test_a_failed_search_fails_the_request_and_does_not_raise(self):
        env = Env()
        env.search = lambda query, include_domains=None: web_search.SearchResult(False, "tavily", error="Tavily answered 500")
        with env:
            outcome = self.execute(env).outcomes[0]
        self.assertEqual(outcome.status, "FAILED")
        self.assertIn("Tavily answered 500", outcome.summary)

    def test_an_unexpected_error_in_one_request_fails_it_and_the_cycle_goes_on(self):
        calls = []

        def search(query, include_domains=None):
            calls.append(query)
            if len(calls) == 1:
                raise RuntimeError("boom secret-token")
            return web_search.SearchResult(True, "tavily", [hit(WOAH)])
        env = Env()
        env.search = search
        with env:
            env.queue.add(orch.request_query(H, "first topic here"), "CAO", "HIGH")
            env.queue.add(orch.request_query(H, "second topic here"), "CAO", "MED")
            result = run(orch.execute_fetch_cycle())
        self.assertEqual([o.status for o in result.outcomes], ["FAILED", "DONE"])
        self.assertNotIn("secret-token", result.outcomes[0].summary)  # only the error type is ever reported


class SafetyTests(unittest.TestCase):
    def queue_one(self, env, domain=H, priority="HIGH"):
        return env.queue.add(orch.request_query(domain, "fish vaccination strategies"), "CAO", priority)

    def test_with_the_switch_off_nothing_is_searched_ingested_or_claimed(self):
        for switch in ("", "off", "no", "0"):
            with Env(hits=[hit(WOAH)], switch=switch) as env:
                request_id = self.queue_one(env)
                result = run(orch.execute_fetch_cycle())
            self.assertFalse(result.ran, switch)
            self.assertIn("switched OFF", result.reason)
            self.assertEqual((env.searches, env.store.upserted, env.queue.get(request_id)["status"]), ([], [], "PENDING"), switch)

    def test_the_switch_accepts_the_same_values_as_the_coo_queue(self):
        for switch in ("on", "true", "1", "yes", "ON"):
            with Env(hits=[hit(WOAH)], switch=switch) as env:
                self.queue_one(env)
                self.assertTrue(run(orch.execute_fetch_cycle()).ran, switch)

    def test_without_a_tavily_key_it_refuses_rather_than_fall_back_to_wikipedia(self):
        with Env(hits=[hit(WOAH)], tavily="") as env:
            self.queue_one(env)
            result = run(orch.execute_fetch_cycle())
        self.assertFalse(result.ran)
        self.assertIn("TAVILY_API_KEY", result.reason)
        self.assertEqual(env.searches, [])

    def test_with_the_search_switched_off_it_refuses_too(self):
        with Env(hits=[hit(WOAH)]) as env:
            self.queue_one(env)
            with mock.patch.dict(os.environ, {"SEARCH_BACKEND": "off"}):
                self.assertFalse(run(orch.execute_fetch_cycle()).ran)

    def test_it_never_runs_a_request_an_executive_made(self):
        with Env(hits=[hit(WOAH)]) as env:
            mine = env.queue.add("nitrite in recirculating systems", "CTO", "HIGH")
            result = run(orch.execute_fetch_cycle())
        self.assertEqual((env.queue.get(mine)["status"], env.searches, result.reason), ("PENDING", [], "no orchestrator requests were waiting"))

    def test_a_request_with_an_unregistered_domain_is_skipped_not_run(self):
        with Env(hits=[hit(WOAH)]) as env:
            odd = env.queue.add("[orch:made_up] some topic here", "CAO", "HIGH")
            result = run(orch.execute_fetch_cycle())
        self.assertEqual((env.queue.get(odd)["status"], env.searches, result.outcomes), ("PENDING", [], []))

    def test_a_request_another_process_already_claimed_is_skipped(self):
        with Env(hits=[hit(WOAH)]) as env:
            taken, free = self.queue_one(env), self.queue_one(env, priority="MED")
            env.queue.claims_lost.add(taken)
            result = run(orch.execute_fetch_cycle())
        self.assertEqual([o.request_id for o in result.outcomes], [free])
        self.assertEqual(env.queue.get(taken)["status"], "PENDING")  # this process did not touch it

    def test_requests_run_highest_priority_first_and_no_more_than_the_cycle_limit(self):
        with Env(hits=[hit(WOAH)]) as env:
            ids = {p: self.queue_one(env, priority=p) for p in ("LOW", "MED", "HIGH")}
            self.queue_one(env, priority="LOW")
            self.queue_one(env, priority="MED")
            result = run(orch.execute_fetch_cycle())
        self.assertEqual(len(result.outcomes), orch.MAX_FETCHES_PER_CYCLE)
        self.assertEqual(env.queue.get(ids["HIGH"])["status"], "DONE")
        self.assertEqual(sum(1 for r in env.queue.rows if r["status"] == "PENDING"), 5 - orch.MAX_FETCHES_PER_CYCLE)

    def test_the_caller_cannot_raise_the_cycle_limit(self):
        with Env(hits=[hit(WOAH)]) as env:
            for _ in range(8):
                self.queue_one(env)
            self.assertEqual(len(run(orch.execute_fetch_cycle(max_requests=99)).outcomes), orch.MAX_FETCHES_PER_CYCLE)
            self.assertEqual(len(run(orch.execute_fetch_cycle(max_requests=1)).outcomes), 1)
            self.assertEqual(run(orch.execute_fetch_cycle(max_requests=0)).outcomes, [])

    def test_without_a_database_it_does_nothing_and_says_so(self):
        with Env(hits=[hit(WOAH)], configured=False):
            result = run(orch.execute_fetch_cycle())
        self.assertFalse(result.ran)
        self.assertIn("database", result.reason)



class RunCycleTests(unittest.TestCase):
    def test_a_full_cycle_schedules_then_ingests_and_logs_once(self):
        with Env(hits=[hit(WOAH)]):
            result = run(orch.run_fetch_cycle())
            self.assertTrue(result["started"])
            self.assertGreater(result["schedule"]["added"], 0)
            self.assertEqual(len(result["execute"]["requests"]), orch.MAX_FETCHES_PER_CYCLE)
            self.assertGreater(result["execute"]["ingested"], 0)
            self.assertEqual(orch._log.await_count, 1)
            entry = orch._log.await_args.args[0]
            self.assertEqual((entry["scheduled"], entry["ran"]), (result["schedule"]["added"], orch.MAX_FETCHES_PER_CYCLE))

    def test_with_the_switch_off_it_does_not_even_schedule(self):
        with Env(hits=[hit(WOAH)], switch="off") as env:
            result = run(orch.run_fetch_cycle())
        self.assertFalse(result["started"])
        self.assertIn("switched OFF", result["reason"])
        self.assertEqual(env.queue.rows, [])  # nothing piles up in the shared queue while fetching cannot run

    def test_a_cycle_that_cannot_count_schedules_nothing_but_still_runs_what_waits(self):
        with Env(hits=[hit(WOAH)], unreadable=True) as env:
            waiting = env.queue.add(orch.request_query(H, "fish vaccination strategies"), "CAO", "HIGH")
            result = run(orch.run_fetch_cycle())
        self.assertFalse(result["schedule"]["ok"])
        self.assertEqual(env.queue.get(waiting)["status"], "DONE")
        self.assertEqual(len(env.queue.rows), 1)

    def test_a_second_cycle_while_one_is_running_is_refused(self):
        with Env(hits=[hit(WOAH)]):
            orch._running = True
            self.assertEqual(run(orch.run_fetch_cycle()), {"started": False, "reason": "a fetch cycle is already running in this process"})
            self.assertTrue(orch.is_running())

    def test_the_running_flag_is_cleared_after_a_cycle_and_after_a_failed_one(self):
        with Env(hits=[hit(WOAH)]):
            run(orch.run_fetch_cycle())
            self.assertFalse(orch.is_running())
            with mock.patch.object(orch, "schedule_fetch_cycle", side_effect=RuntimeError("boom")):
                result = run(orch.run_fetch_cycle())
            self.assertFalse(result["started"])
            self.assertFalse(orch.is_running())
            self.assertNotIn("boom", result["reason"])


if __name__ == "__main__":
    unittest.main()

