import os
from dotenv import load_dotenv

load_dotenv()

# --- STARTUP CONFIG CHECK (never print secret values) ---
print("="*40)
print("API KEY:", "SET" if os.getenv("ANTHROPIC_API_KEY") else "NOT FOUND")
print("GATEKEEPER MODEL:", os.getenv("GATEKEEPER_MODEL", "NOT FOUND"))
print("SPECIALIST MODEL:", os.getenv("SPECIALIST_MODEL", "NOT FOUND"))
print("ALLOWED_ORIGINS RAW:", repr(os.getenv("ALLOWED_ORIGINS")))
print("ALLOWED_ORIGIN_REGEX RAW:", repr(os.getenv("ALLOWED_ORIGIN_REGEX")))
print("="*40)

import secrets

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from app.agents.gatekeeper import is_aquaculture_related
from app.agents.dr_aqua import get_aquaculture_answer
from app.api.admin.agents.kill import router as admin_kill_router
from app.api.admin.agents.reset import router as reset_router
from app.api.admin.agents.status import router as admin_status_router
from app.api.admin.audit import router as admin_audit_router
from app.api.admin.conflicts import router as admin_conflicts_router
from app.api.admin.emotional_memory import router as admin_emotional_memory_router
from app.api.admin.escalations import router as admin_escalations_router
from app.api.admin.immune import router as admin_immune_router
from app.api.admin.ingestion import router as admin_ingestion_router
from app.api.admin.predictions import router as admin_predictions_router
from app.api.admin.scenarios import router as admin_scenarios_router
from app.api.admin.token_ledger import router as admin_token_ledger_router
from app.api.audit_logs import router as audit_logs_router
from app.api.authorization import router as authorization_router
from app.api.cao import router as cao_router
from app.api.ceo_notifications import router as ceo_notifications_router
from app.api.cmo import router as cmo_router
from app.api.boardroom import router as boardroom_router
from app.api.studio import router as studio_router
from app.api.consult import router as consult_router
from app.api.coo_decisions import router as coo_decisions_router
from app.api.coo import router as coo_router
from app.api.cos import router as cos_router
from app.api.council import router as council_router
from app.api.council_sessions import router as council_sessions_router
from app.api.cross_check import router as cross_check_router
from app.api.cso import router as cso_router
from app.api.cso_outcomes import router as cso_outcomes_router
from app.api.cso_upload import router as cso_upload_router
from app.api.cto import router as cto_router
from app.api.documents import router as documents_router
from app.api.donations import router as donations_router
from app.api.dr_aqua import router as dr_aqua_router
from app.api.fetch_orchestration import router as fetch_orchestration_router
from app.api.diagnostics import router as diagnostics_router
from app.api.exporter_status import router as exporter_status_router
from app.api.feedback import router as feedback_router
from app.api.founder_console import router as founder_console_router
from app.api.memory import router as memory_router
from app.api.operations import router as operations_router
from app.api.orchestrate import router as orchestrate_router
from app.api.webhooks import router as webhooks_router

app = FastAPI(title="Century Aquaculture Intelligence Platform (CAIP)")

# AI_CAO (internal only, POST /api/cao) and the constitutional governance endpoints are
# gated by INTERNAL_CAO_KEY. AI_COO (internal only, POST /api/coo) has its own INTERNAL_COO_KEY,
# AI_CTO (internal only, POST /api/cto) has its own INTERNAL_CTO_KEY, and AI_CMO (internal only,
# POST /api/cmo) has its own INTERNAL_CMO_KEY.
app.include_router(cao_router)
app.include_router(coo_router)
app.include_router(cto_router)
app.include_router(cmo_router)
# AI_CSO (Chief Science Officer: fish health, vaccines, pathology; internal only, POST /api/cso) has its own INTERNAL_CSO_KEY and refuses callers below the enterprise tier.
app.include_router(cso_router)
# POST /api/cso/upload: the CEO hands the CSO a document, which is PROPOSED to the Century Internal RAG (never ingested directly). Gated by INTERNAL_CEO_KEY (header X-Internal-CEO-Key) and ENABLE_INTERNAL_RAG.
app.include_router(cso_upload_router)
# POST /api/cso/upload_outcome: the CEO feeds measured farm outcomes (FarmRecord rows) so the 24 h learning job can settle predictions. Gated by INTERNAL_CEO_KEY (header X-Internal-CEO-Key); one transaction writes the records and an AdminAuditLog row.
app.include_router(cso_outcomes_router)
# AI_COS (Chief of Staff, the founder's strategic advisor in conversation; internal only, POST /api/cos, Phase 1) has its own INTERNAL_COS_KEY (header X-Internal-Cos-Key) and a rate limit of 30 per minute.
app.include_router(cos_router)
# Dr. Aqua's PUBLIC airlock endpoint (POST /api/dr_aqua): the tier is resolved by the SERVER (the body has no tier field), free and pro are limited to 10 messages per 5 hours, Haiku only.
# Its optional INTERNAL_DR_AQUA_KEY marks the platform's own server; with none, a caller is an anonymous free user. POST /api/chat below is unchanged.
app.include_router(dr_aqua_router)
# The council sessions LIST (GET /api/council/sessions) MUST be registered BEFORE the council router, or
# /api/council/{session_id} would capture "sessions" as an id. A test pins this order.
app.include_router(council_sessions_router)
# The AI Executive Council (Phase 5, POST/GET /api/council) has its own INTERNAL_COUNCIL_KEY.
app.include_router(council_router)
# Mission Control (Phase 6): the audit-log browser and the authorization decisions. Both are gated by the SAME
# INTERNAL_COUNCIL_KEY, which doubles as the admin key (no agent key opens them).
app.include_router(audit_logs_router)
app.include_router(authorization_router)
# The CEO's notifications (a critical decision the COO escalated), gated by the same INTERNAL_COUNCIL_KEY.
app.include_router(ceo_notifications_router)
# What the COO decided (the COO Decisions dashboard), same key.
app.include_router(coo_decisions_router)
# The COO's Operations Summary (what it approved on the CEO's behalf), gated by the same INTERNAL_COUNCIL_KEY.
app.include_router(operations_router)
app.include_router(cross_check_router)
app.include_router(reset_router)
# The kill switch's on/off STATE (POST /api/admin/agents/{agent}/kill and /restore): its own INTERNAL_ADMIN_KEY; 503 until it is set.
app.include_router(admin_kill_router, prefix="/api/admin")
# Mission Control's four admin READ endpoints (GET /api/admin/escalations, /token-ledger, /audit, /agents/status): the same INTERNAL_ADMIN_KEY; 503 until it is set.
app.include_router(admin_status_router, prefix="/api/admin")
app.include_router(admin_audit_router, prefix="/api/admin")
app.include_router(admin_token_ledger_router, prefix="/api/admin")
app.include_router(admin_escalations_router, prefix="/api/admin")
# The Sustainable Fetcher's trigger and stats (POST /api/admin/trigger-sustainable-fetch, GET /api/admin/ingestion-stats): the same INTERNAL_ADMIN_KEY; 503 until it is set.
app.include_router(admin_ingestion_router, prefix="/api/admin")
# The Predictive Memory Input Layer's stats (GET /api/admin/prediction-stats, table Prediction): the same INTERNAL_ADMIN_KEY; 503 until it is set.
app.include_router(admin_predictions_router, prefix="/api/admin")
# The cross-agent conflicts the Chief of Staff's conflict detector found (GET /api/admin/conflicts, from AdminAuditLog action epistemic_conflict_detected): the same INTERNAL_ADMIN_KEY; 503 until it is set.
app.include_router(admin_conflicts_router, prefix="/api/admin")
# The what-if runs the Predictive Scenario Modeler made (GET /api/admin/scenarios, from AdminAuditLog action scenario_model_run): the same INTERNAL_ADMIN_KEY; 503 until it is set.
app.include_router(admin_scenarios_router, prefix="/api/admin")
# What the immune system blocked or flagged (GET /api/admin/immune-stats, from AdminAuditLog action immune_system_triggered): the same INTERNAL_ADMIN_KEY; 503 until it is set.
app.include_router(admin_immune_router, prefix="/api/admin")
# What the Conscious Layer has learned about one user's tone (GET /api/admin/emotional-memory/{user_id}): the same INTERNAL_ADMIN_KEY; 503 until it is set.
app.include_router(admin_emotional_memory_router, prefix="/api/admin")
# The memory review queue (GET /api/memory/held: what the memory controller holds on probation): the same INTERNAL_ADMIN_KEY as the kill switch; 503 until it is set.
app.include_router(memory_router)
# The fetcher orchestration (POST /api/fetch-orchestration/run starts a daily cycle, GET /api/fetch-orchestration/coverage reads the per-domain document counts): the same
# INTERNAL_ADMIN_KEY; 503 until it is set. Fetching itself also needs KNOWLEDGE_INGEST=on and TAVILY_API_KEY.
app.include_router(fetch_orchestration_router)
# The CEO's fetcher diagnostic (GET /api/diagnostics/fetcher-stats): a read-only summary of the knowledge base and the fetcher's failures, gated by INTERNAL_CEO_KEY (X-Internal-CEO-Key); 503 until it is set. It does not open any admin endpoint.
app.include_router(diagnostics_router)

# GET /api/internal/exporter_status (INTERNAL_ADMIN_KEY): is the Trajectory Exporter on and ready? Read-only; no secret, no text (app/api/exporter_status.py).
app.include_router(exporter_status_router)
# POST /api/feedback: an end user's thumbs up or down on one answer (Law 7). The same INTERNAL_CAO_KEY as /api/cao (no new variable), plus X-User-Id; calibrates memories after the response (app/api/feedback.py).
app.include_router(feedback_router)
# Document reading (POST /api/documents/read) has its OWN INTERNAL_DOCS_KEY; no agent key opens it, and it
# answers 503 until that key is set.
app.include_router(documents_router)
# Negative Design Space data donations (POST /api/donations/negative) have their OWN INTERNAL_DONATIONS_KEY; it answers 503 until set.
app.include_router(donations_router)
# The Orchestrator's LLM execution (POST /api/orchestrate/execute) has its OWN INTERNAL_ORCHESTRATION_KEY; it answers 503 until set.
app.include_router(orchestrate_router)
# The Tier 4 consultation (POST /api/orchestrate/consult) has its OWN INTERNAL_CONSULT_KEY; it answers 503 until set.
app.include_router(consult_router)
# The founder console's read-only feed: GET /api/agents/status, /api/system/pulse and /api/audit/recent (INTERNAL_FOUNDER_KEY) and GET /api/boardroom/pending (INTERNAL_CEO_KEY), each answering 503 until its key is set,
# 100 requests per minute per key. It MUST be registered BEFORE the boardroom router, or GET /api/boardroom/{job_id} would capture "pending" as a job id. A test pins this order.
app.include_router(founder_console_router)
# The Boardroom Execution Path (POST /api/boardroom, GET /api/boardroom/{job_id}, POST /api/boardroom/{job_id}/approve): async, consultation tier only, a report is held for the CEO.
# INTERNAL_BOARDROOM_KEY opens the first two, INTERNAL_CEO_KEY the approval; each answers 503 until set.
app.include_router(boardroom_router)
# DeepAqua Studio (Track 2A): POST /api/studio/generate-report and GET /api/studio/reports/{id}[/download/{fmt}]. Gated by ENABLE_DEEPAQUA_STUDIO (off: 503) and INTERNAL_STUDIO_KEY (unset: 503).
app.include_router(studio_router)
# The Audited Documentation Automator's GitHub webhook (POST /api/webhooks/github, B-073 Part 1): OFF unless ENABLE_DOC_AUTOMATOR (then it answers 200 and does nothing). Its only key is GitHub's own HMAC
# signature (GITHUB_WEBHOOK_SECRET); a merged pull request starts the CTO's documentation draft in a background task. Nothing is changed in the repository in Part 1.
app.include_router(webhooks_router)


# The Chief of Staff's self-optimization (app/orchestration/optimization_engine.py): the 24-hour learning job. OFF unless ORCHESTRATION_OPTIMIZER_SCHEDULE is on/true/1/yes (and the
# optimizer itself is not "off"), so a deploy that does not set it starts exactly as before. start_learning_job never raises; with the switch off it does nothing.
@app.on_event("startup")
async def _start_optimization_job() -> None:
    from app.orchestration import optimization_engine

    optimization_engine.start_learning_job()


@app.on_event("shutdown")
async def _stop_optimization_job() -> None:
    from app.orchestration import optimization_engine

    await optimization_engine.stop_learning_job()


# The Trajectory Exporter (app/orchestration/trajectory_capture.py): ONE line at boot saying whether it is on. It is a snapshot of the boot, because ENABLE_TRAJECTORY_EXPORT is read on every call:
# GET /api/internal/exporter_status is the live answer. PRINTED, not logger.info: this app configures no root logger, so logger.info never reaches Render's log (specialist_debug.py does the same).
@app.on_event("startup")
async def _report_trajectory_exporter() -> None:
    try:
        from app.orchestration import trajectory_capture

        print(trajectory_capture.startup_line(), flush=True)
    except Exception as exc:  # the app must always start, whatever the exporter does
        print(f"Trajectory Exporter: UNKNOWN (could not report its state: {type(exc).__name__}); the app starts anyway", flush=True)


# The strategic fetch (app/orchestration/fetch_scheduler.py): every 48 hours, scheduled_fetch_job runs fetch_orchestrator.run_full_sweep over geopolitics, climate_change and
# aqua_economics. ON unless ENABLE_SCHEDULED_FETCH is false/off/0/no (default true). It still fetches nothing unless KNOWLEDGE_INGEST=on and TAVILY_API_KEY are set, and its first sweep
# is 48 hours after startup. start_fetch_job never raises; a failed import or start is logged and the app starts anyway.
@app.on_event("startup")
async def _start_scheduled_fetch_job() -> None:
    try:
        from app.orchestration import fetch_scheduler

        fetch_scheduler.start_fetch_job()
    except Exception as exc:  # the app must always start, whatever the scheduler does
        print(f"scheduled fetch: could not start ({type(exc).__name__}); the app starts without it", flush=True)


@app.on_event("shutdown")
async def _stop_scheduled_fetch_job() -> None:
    try:
        from app.orchestration import fetch_scheduler

        await fetch_scheduler.stop_fetch_job()
    except Exception as exc:
        print(f"scheduled fetch: could not stop cleanly ({type(exc).__name__})", flush=True)

# The proposal automator (app/orchestration/proposal_automator.py): polls the
# in-memory _PROPOSALS dictionary and automatically routes pending_co_review
# documents to the COO agent. OFF unless PROPOSAL_AUTOMATOR_ENABLED=true.
# Phase 1: COO-only. Phase 2: add CAO automation.
@app.on_event("startup")
async def _start_proposal_automator() -> None:
    try:
        from app.orchestration import proposal_automator

        proposal_automator.start_automator()
    except Exception as exc:  # the app must always start, whatever the automator does
        import traceback
        print(f"proposal automator: could not start ({type(exc).__name__}: {exc}); the app starts without it", flush=True)
        traceback.print_exc()

@app.on_event("shutdown")
async def _stop_proposal_automator() -> None:
    try:
        from app.orchestration import proposal_automator

        proposal_automator.stop_automator()
    except Exception as exc:
        print(f"proposal automator: could not stop cleanly ({type(exc).__name__})", flush=True)


# Comma-separated list of allowed frontend origins (no trailing slashes).
# Defaults keep local development working.
ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.getenv(
        "ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"
    ).split(",")
    if origin.strip()
]

# Optional regex for dynamic origins such as Vercel preview deployments,
# e.g. https://caip-frontend-.*-yourteam\.vercel\.app
ALLOWED_ORIGIN_REGEX = os.getenv("ALLOWED_ORIGIN_REGEX") or None

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- NEW: Message History Models ---
class MessageHistory(BaseModel):
    role: str
    content: str

class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    history: list[MessageHistory] = Field(default_factory=list)

class ChatResponse(BaseModel):
    reply: str
    in_scope: bool

@app.get("/api/health")
async def health():
    return {"status": "ok"}

@app.post("/api/chat", response_model=ChatResponse)
async def chat(request: ChatRequest):
    try:
        # 1. Gatekeeper checks if it's aquaculture
        in_scope = await is_aquaculture_related(request.message)
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"Gatekeeper unavailable: {exc}"
        ) from exc

    if not in_scope:
        return ChatResponse(
            reply=(
                "I'm the Century Aquaculture assistant, so I can only help with "
                "aquaculture topics such as species, water quality, feed, health "
                "and farm operations. Could you rephrase your question along "
                "those lines?"
            ),
            in_scope=False,
        )

    # 2. If YES, Dr. Aqua provides the expert answer with history!
    try:
        print("DEBUG 1: Converting history...")
        history_dicts = [{"role": msg.role, "content": msg.content} for msg in request.history]
        print(f"DEBUG 2: Calling Dr. Aqua with message: '{request.message}' and {len(history_dicts)} history items.")
        
        expert_reply = await get_aquaculture_answer(request.message, history_dicts)
        
        print("DEBUG 3: Dr. Aqua replied successfully!")
        return ChatResponse(reply=expert_reply, in_scope=True)
    except Exception as exc:
        print(f"ERROR IN DR. AQUA: {type(exc).__name__}: {exc}")
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=502, detail=f"Dr. Aqua specialist unavailable: {exc}"
        ) from exc
