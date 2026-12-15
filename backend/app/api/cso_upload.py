"""
POST /api/cso/upload: the CEO hands a document to the CSO, which PROPOSES it to the Century Internal RAG (the proprietary "Walled Garden").

    header    X-Internal-CEO-Key: <INTERNAL_CEO_KEY>
    body      {"content": str (1-12000), "source": str (1-100), "classification": str (1-100), "sensitivity": "high" | "medium" | "low"}
    200       {"proposal_id", "status": "pending_co_review", "message"}: the document is NOT in the knowledge base. It now waits for the COO, then the CAO and, when sensitive, the CEO's own approval.
    400       the CSO's tool refused the document (the message says why: a blank document, a store full of open proposals ...)
    401/503   a missing or wrong key / INTERNAL_CEO_KEY not configured on the server (fails closed)
    422       the body is not valid (empty or too long content, an empty source or classification, a sensitivity that is not high, medium or low, a missing field)
    503       ENABLE_INTERNAL_RAG is off, or the CSO is switched off (kill switch), or its state cannot be read (fails closed)

AUTHENTICATION. The CEO's own key, INTERNAL_CEO_KEY (app/api/security.require_ceo_key), nothing new. The key is checked as a dependency, so it runs BEFORE the body is validated: a caller without
the right key gets a 401 whatever JSON it sends, and learns nothing about the schema, the switch or the kill switch. ONE LIMIT, FastAPI's own: a body that is not JSON AT ALL is rejected while the
request is being read, before any dependency runs, so that caller gets a 422 first. It learns only that its body is not JSON, nothing about this endpoint, and no document is touched.
No other agent's key opens this and this key opens nothing new.
A shared key identifies the CALLER SYSTEM, not a person (see app/api/security.py): the proposal records the CSO as the proposer, and the key holder is the CEO by definition of the key.

WHAT IT DOES. It calls ``cso_agent.receive_human_document``, whose role is hard-coded to the CSO and which sends the document into the approval workflow (governance/internal_rag_approval.py). It adds no
rule of its own: the length limit, the sensitivity check, the audit rows (``internal_rag_approval``) and the gates are the workflow's. It never approves anything and nothing it receives reaches Pinecone.

PRIVACY. The document text and the source are never logged here.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.agents.cso_agent import AGENT_ID, receive_human_document
from app.api.security import require_agent_active, require_ceo_key
from app.governance import internal_rag_ingestor

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/cso", tags=["internal-rag"])

MAX_CONTENT_CHARS = 12000  # the same limit as internal_rag_ingestor.MAX_CONTENT_CHARS (a test pins that), so a too-long document is a clean 422 and never reaches the workflow
MAX_LABEL_CHARS = 100
SENSITIVITY_PATTERN = "^(high|medium|low)$"
SUCCESS_MESSAGE = "Document received by CSO and proposed to Internal RAG"


def require_ceo_upload_key(x_internal_ceo_key: str | None = Header(default=None)) -> None:
    """The CEO's gate as a dependency (the existing require_ceo_key: 401 if the key is missing or wrong, 503 if INTERNAL_CEO_KEY is not set). Runs before the body is validated."""
    require_ceo_key(x_internal_ceo_key)


class UploadDocumentRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=MAX_CONTENT_CHARS)
    source: str = Field(..., min_length=1, max_length=MAX_LABEL_CHARS)
    classification: str = Field(..., min_length=1, max_length=MAX_LABEL_CHARS)
    sensitivity: str = Field(..., pattern=SENSITIVITY_PATTERN)


class UploadDocumentResponse(BaseModel):
    proposal_id: str
    status: str
    message: str


@router.post("/upload", response_model=UploadDocumentResponse)
async def upload_internal_document(request: UploadDocumentRequest, _: None = Depends(require_ceo_upload_key)):
    """CEO uploads a document to Internal RAG. Requires INTERNAL_CEO_KEY. Routes to the CSO, which proposes it into the approval workflow (status pending_co_review)."""
    # AFTER the key (an unauthenticated caller learns nothing) and BEFORE anything is proposed. Both fail closed with a 503.
    if not internal_rag_ingestor.enabled():
        raise HTTPException(status_code=503, detail="The internal RAG is switched off (ENABLE_INTERNAL_RAG). Nothing was proposed.")
    await require_agent_active(AGENT_ID)  # a switched-off CSO receives nothing (the same kill switch as POST /api/cso)

    result = await receive_human_document(content=request.content, source=request.source, classification=request.classification, sensitivity=request.sensitivity)
    if result.get("error"):
        logger.warning("CSO upload refused (%d characters, sensitivity %s)", len(request.content), request.sensitivity)  # sizes and a fixed label only: never the text or the source
        raise HTTPException(status_code=400, detail=result["error"])
    return UploadDocumentResponse(proposal_id=result["proposal_id"], status=result["status"], message=SUCCESS_MESSAGE)
