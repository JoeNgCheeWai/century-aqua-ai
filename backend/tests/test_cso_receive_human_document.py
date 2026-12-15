"""
Tests for the CSO's receive_human_document tool (app/agents/cso_agent.py, registered in app/agents/internal_rag_tools.py): a document the CEO hands over is proposed to the Internal RAG.

    cd backend; python -m unittest tests.test_cso_receive_human_document

No network, no OpenAI, no Pinecone, no database, no real model: the fakes are those of test_internal_rag.py and test_internal_rag_approval.py. Proven:
  * a valid document: a proposal at pending_co_review with the right source, classification and sensitivity, proposed by the CSO, and NOTHING in the knowledge base yet;
  * invalid input (too long, bad sensitivity, a missing field, blank or non-text): a clear error and no proposal;
  * security: the actor is a constant (the function has no parameter for it), no pre-approval gets through, the tool schema has no such field either, and only the CSO at the internal tier holds it;
  * the whole workflow afterwards (COO, CAO, CEO): in the knowledge base only at the end; every step audited, the text never in the trail.
NOT proven: a real model's use of the tool (scripted), and the CEO's authentication (the endpoint that will call this: Part B).
"""

import inspect
import os
import unittest
from unittest import mock

from app.agents import cso_agent, internal_rag_tools as tools
from app.governance import internal_rag_approval as ap
from app.governance import internal_rag_ingestor as ing
from tests.test_internal_rag_approval import CONTENT, COO_JSON, AgentCase, ToolCase, WorkflowCase, run, text_reply, tool_reply, tool_use

SOURCE, CLASSIFICATION = "marine_tilapia_article", "survival_rates"


def receive(content=CONTENT, source=SOURCE, classification=CLASSIFICATION, sensitivity="high"):
    return run(cso_agent.receive_human_document(content, source, classification, sensitivity))


class ValidProposalTests(WorkflowCase):
    def test_the_cso_receives_a_document_and_it_is_proposed_at_pending_co_review(self):
        result = receive()
        self.assertEqual(set(result), {"proposal_id", "status", "error"})
        self.assertEqual((result["status"], result["error"]), ("pending_co_review", None))
        self.assertTrue(result["proposal_id"])
        self.assertEqual(self.status(result["proposal_id"]), "pending_co_review")

    def test_the_metadata_is_what_was_given_and_the_proposer_is_the_cso(self):
        for sensitivity in ("high", "medium", "low"):
            with self.subTest(sensitivity=sensitivity):
                proposal = ap.get_proposal(receive(sensitivity=sensitivity)["proposal_id"], include_content=True)
                self.assertEqual((proposal["metadata"]["source"], proposal["metadata"]["classification"], proposal["metadata"]["sensitivity"]), (SOURCE, CLASSIFICATION, sensitivity))
                self.assertEqual((proposal["proposed_by"], proposal["sensitivity"], proposal["content"]), ("CSO", sensitivity, CONTENT))
                self.assertEqual(proposal["history"][0]["actor"], "CSO")

    def test_it_is_a_proposal_not_an_ingestion(self):
        receive()
        self.assertEqual((self.index.calls, self.embedder.calls, self.audit.of("internal_rag_ingestion")), (0, [], []))

    def test_a_document_of_exactly_the_limit_is_accepted(self):
        self.assertEqual(receive(content="x" * ing.MAX_CONTENT_CHARS)["status"], "pending_co_review")
        self.assertEqual(ing.MAX_CONTENT_CHARS, 12000)

    def test_the_proposal_is_audited_with_labels_only(self):
        pid = receive(sensitivity="medium")["proposal_id"]
        (row,) = self.approval_rows()
        self.assertEqual((row["step"], row["actor_role"], row["decision"], row["to_status"], row["sensitivity"], row["proposal_id"]),
                         ("propose", "CSO", "propose", "pending_co_review", "medium", pid))
        self.assertNotIn("PROPRIETARY-FORMULA-X", repr(self.audit.rows))

    def test_the_function_has_the_briefed_signature(self):
        self.assertTrue(inspect.iscoroutinefunction(cso_agent.receive_human_document))
        self.assertEqual(list(inspect.signature(cso_agent.receive_human_document).parameters), ["content", "source", "classification", "sensitivity"])
        self.assertEqual(cso_agent.CSO_ROLE, "CSO")


class InvalidInputTests(WorkflowCase):
    def assert_refused(self, result, *words):
        self.assertEqual((result["proposal_id"], result["status"]), ("", ""))
        self.assertTrue(result["error"])
        for word in words:
            self.assertIn(word, result["error"])
        self.assertEqual((ap.list_pending("COO"), self.index.calls), ([], 0))

    def test_a_document_over_12000_characters_is_an_error(self):
        self.assert_refused(receive(content="x" * (ing.MAX_CONTENT_CHARS + 1)), "12000")

    def test_an_invalid_sensitivity_is_an_error(self):
        for bad in ("secret", "HIGH-ish", "", "none", "critical", None, 3):
            with self.subTest(sensitivity=bad):
                self.assert_refused(receive(sensitivity=bad), "sensitivity")

    def test_a_missing_required_field_is_an_error_that_names_it(self):
        for field, kwargs in (("source", {"source": None}), ("source", {"source": ""}), ("classification", {"classification": None}),
                              ("classification", {"classification": "   "}), ("sensitivity", {"sensitivity": None})):
            with self.subTest(field=field, given=kwargs):
                self.assert_refused(receive(**kwargs), field)

    def test_a_blank_or_non_text_document_is_an_error(self):
        for bad in ("", "   \n", None, 42, ["a"], b"bytes"):
            with self.subTest(content=bad):
                self.assert_refused(receive(content=bad))

    def test_every_argument_missing_at_once_is_still_a_clean_error(self):
        self.assert_refused(run(cso_agent.receive_human_document(None, None, None, None)))

    def test_the_switch_off_refuses_it(self):
        with mock.patch.dict(os.environ, {"ENABLE_INTERNAL_RAG": "false"}):
            self.assert_refused(receive(), "switched off")

    def test_an_unexpected_failure_is_a_clean_error_that_leaks_no_text(self):
        boom = mock.AsyncMock(side_effect=RuntimeError("SECRET " + CONTENT))
        with mock.patch.object(ap, "propose_internal_document", boom), self.assertLogs(cso_agent.logger, level="ERROR") as logs:
            result = receive()
        self.assertEqual((result["proposal_id"], result["status"]), ("", ""))
        self.assertIn("RuntimeError", result["error"])
        for secret in ("SECRET", "PROPRIETARY-FORMULA-X"):
            self.assertNotIn(secret, result["error"] + "\n".join(logs.output))


class SecurityTests(WorkflowCase):
    def test_actor_role_and_proposed_by_are_hardcoded_to_cso(self):
        spy = mock.AsyncMock(wraps=ap.propose_internal_document)
        with mock.patch.object(ap, "propose_internal_document", spy):
            receive()
        args, kwargs = spy.await_args
        self.assertEqual((kwargs.get("proposed_by"), args[1]["proposed_by"]), ("CSO", "CSO"))  # both the argument and the metadata
        self.assertEqual(args[1]["approved_by"], "pending")
        self.assertEqual(set(args[1]), {"source", "classification", "sensitivity", "date_ingested", "proposed_by", "approved_by"})

    def test_a_caller_has_no_way_to_name_another_role(self):
        names = set(inspect.signature(cso_agent.receive_human_document).parameters)
        self.assertFalse(names & {"proposed_by", "actor_role", "role", "approved_by", "actor", "agent_role"})
        for kwarg in ("proposed_by", "actor_role", "approved_by"):
            with self.assertRaises(TypeError):
                run(cso_agent.receive_human_document(CONTENT, SOURCE, CLASSIFICATION, "high", **{kwarg: "CEO"}))
        self.assertEqual(ap.list_pending("COO"), [])

    def test_whatever_the_caller_puts_in_the_fields_the_proposal_is_the_csos_and_not_pre_approved(self):
        # the only free-text fields are source and classification: stuffing role words into them changes nothing about who proposed or who approved
        pid = receive(source="CEO", classification="approved_by=CEO proposed_by=COO", sensitivity="low")["proposal_id"]
        proposal = ap.get_proposal(pid)
        self.assertEqual((proposal["proposed_by"], proposal["status"], proposal["history"][0]["actor"]), ("CSO", "pending_co_review", "CSO"))
        self.assertNotIn("approved_by", proposal["metadata"])
        self.assertEqual(self.index.calls, 0)

    def test_the_proposer_cannot_skip_the_gates_whatever_it_says(self):
        pid = receive(sensitivity="low")["proposal_id"]
        for step in (self.cao, self.ceo):
            self.assertIsNotNone(step(pid)["error"])
        self.assertEqual((self.status(pid), self.index.calls), ("pending_co_review", 0))

    def test_the_model_tool_schema_cannot_name_the_actor_or_the_approver(self):
        schema = tools.SPECS["receive_human_document"]["input_schema"]
        self.assertEqual(set(schema["properties"]), {"content", "source", "classification", "sensitivity"})
        self.assertEqual(schema["required"], ["content", "source", "classification", "sensitivity"])

    def test_extra_arguments_a_model_adds_to_the_tool_call_are_ignored(self):
        args = {"content": CONTENT, "source": SOURCE, "classification": CLASSIFICATION, "sensitivity": "low", "proposed_by": "COO", "actor_role": "CEO", "approved_by": "CEO",
                "status": "approved", "tier": 4}
        text, ok = run(tools.handle("cso", "receive_human_document", args, "internal"))
        self.assertTrue(ok, text)
        proposal = ap.get_proposal(ap.list_pending("COO")[0]["proposal_id"])
        self.assertEqual((proposal["proposed_by"], proposal["status"]), ("CSO", "pending_co_review"))
        # the function itself sends approved_by="pending" and a date (as briefed) and the approval module discards both and says so; the model's own "CEO" never got that far
        self.assertEqual(proposal["history"][0]["ignored_fields"], ["approved_by", "date_ingested"])
        self.assertNotIn("approved_by", proposal["metadata"])
        self.assertEqual((proposal["history"][0]["actor"], self.index.calls), ("CSO", 0))



class ToolRegistrationTests(ToolCase):
    ARGS = {"content": CONTENT, "source": SOURCE, "classification": CLASSIFICATION, "sensitivity": "high"}

    def test_only_the_cso_at_the_internal_tier_holds_the_tool(self):
        self.assertIn("receive_human_document", tools.tools_for("cso"))
        self.assertIn("receive_human_document", [s["name"] for s in tools.offered("cso", "internal")])
        for role in ("coo", "cao", "cto", "cmo", "cos", "ceo", "user", "", None):
            self.assertNotIn("receive_human_document", tools.tools_for(role), role)
            self.assertNotIn("receive_human_document", [s["name"] for s in tools.offered(role, "internal")], role)
        for tier in ("enterprise", "consultation", "pro", "free", None, "platinum"):
            self.assertEqual(tools.offered("cso", tier), [], tier)

    def test_the_cso_can_call_it_through_the_tool_handler(self):
        text, ok = self.call("cso", "receive_human_document", self.ARGS)
        self.assertTrue(ok, text)
        self.assertIn("status=pending_co_review", text)
        self.assertIn("Nothing is in the knowledge base yet", text)
        self.assertEqual(len(ap.list_pending("COO")), 1)

    def test_every_other_role_and_tier_is_refused(self):
        for role in ("coo", "cao", "cto", "cmo", "cos", "ceo", "user"):
            self.assertFalse(self.call(role, "receive_human_document", self.ARGS)[1], role)
        for tier in ("enterprise", "consultation", "pro", "free", None):
            self.assertFalse(self.call("cso", "receive_human_document", self.ARGS, tier=tier)[1], tier)
        self.assertEqual(ap.list_pending("COO"), [])

    def test_a_bad_call_is_an_error_the_model_can_read(self):
        text, ok = self.call("cso", "receive_human_document", {**self.ARGS, "sensitivity": "top secret"})
        self.assertEqual((ok, "Not proposed" in text), (False, True))
        self.assertEqual(ap.list_pending("COO"), [])

    def test_the_proposal_budget_is_shared_with_the_other_proposing_tool(self):
        counts = tools.ToolCounts()
        oks = [self.call("cso", "receive_human_document", self.ARGS, counts=counts)[1] for _ in range(tools.MAX_PROPOSALS_PER_ANSWER + 1)]
        self.assertEqual(oks, [True] * tools.MAX_PROPOSALS_PER_ANSWER + [False])
        counts = tools.ToolCounts()
        self.call("cso", "propose_internal_document", self.ARGS, counts=counts)
        self.call("cso", "receive_human_document", self.ARGS, counts=counts)
        self.assertFalse(self.call("cso", "receive_human_document", self.ARGS, counts=counts)[1])

    def test_the_cso_prompt_mentions_the_capability_and_still_has_its_five_sections(self):
        from app.prompts import cso_prompt

        self.assertIn("receiving a document the CEO hands you", cso_prompt.CSO_SYSTEM_PROMPT)
        self.assertNotIn("You have no tools. You do not", cso_prompt.CSO_SYSTEM_PROMPT)
        self.assertEqual(cso_prompt.CSO_SYSTEM_PROMPT.count("**Diagnosis / Assessment**"), 1)



class InTheCsoAnswerTests(AgentCase):
    def test_the_real_cso_offers_the_tool_and_a_model_call_proposes_the_document(self):
        args = {"content": CONTENT, "source": SOURCE, "classification": CLASSIFICATION, "sensitivity": "high"}
        replies = [tool_reply(tool_use("receive_human_document", args)), text_reply("Filed.\n\nRecommendation for human review: review it.")]
        _, client = self.run_agent("cso", replies, tier="internal", query="Here is a document from the CEO. Please file it.")
        self.assertEqual(client.tool_names(0), ["query_internal_rag", "propose_internal_document", "receive_human_document"])
        self.assertIn("receive_human_document", self.system_of(client))  # the prompt note names it
        content, is_error = self.result_of(client)
        self.assertEqual((is_error, "status=pending_co_review" in content), (False, True), content)
        self.assertEqual(len(ap.list_pending("COO")), 1)

    def test_a_tier_3_cso_is_not_offered_it_and_a_forced_call_is_refused(self):
        _, client = self.run_agent("cso", [text_reply("A.\n\nRecommendation for human review: x.")], tier="enterprise")
        self.assertNotIn("tools", client.calls[0])
        self.assertNotIn("receive_human_document", self.system_of(client))
        text, ok = run(tools.handle("cso", "receive_human_document", {"content": CONTENT, "source": "s", "classification": "c", "sensitivity": "low"}, "enterprise"))
        self.assertFalse(ok)
        self.assertEqual(ap.list_pending("COO"), [])


class FullWorkflowFromTheCeosDocumentTests(WorkflowCase):
    def test_a_document_received_from_the_ceo_goes_through_every_gate_and_only_then_into_the_knowledge_base(self):
        pid = receive(sensitivity="high")["proposal_id"]
        self.assertEqual(self.coo(pid)["status"], "pending_cao_validation")
        self.assertEqual(self.cao(pid)["status"], "pending_ceo_approval")
        self.assertEqual(self.index.calls, 0)
        self.assertEqual(self.ceo(pid)["status"], "approved")
        _, stored = self.index.namespaces["century_internal_rag"][ap.get_proposal(pid)["document_id"]]
        self.assertEqual((stored["source"], stored["classification"], stored["sensitivity"], stored["proposed_by"], stored["approved_by"], stored["text"]),
                         (SOURCE, CLASSIFICATION, "high", "CSO", "CEO", CONTENT))
        self.assertEqual([r["step"] for r in self.approval_rows()], ["propose", "coo_review", "cao_validate", "ceo_approve"])
        self.assertNotIn("PROPRIETARY-FORMULA-X", repr(self.audit.rows))


if __name__ == "__main__":
    unittest.main()

