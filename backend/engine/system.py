"""
THE COGNITIVE SYSTEM: the engine components wired together around one domain plugin.

    build_system(domain=None) -> CognitiveSystem       loads backend/domains/<domain>/ (the argument, else $DOMAIN, else the default domain) and builds every component from it
    create_fastapi_app(system) -> FastAPI              a small generic HTTP surface: GET /health, POST /api/agent
    load_handlers(plugin) -> {tool name: callable}     the plugin's tool handlers (``<module>.build_handler`` in its tools/tool_handlers/ folder)

WHAT IS WIRED: EpisodicMemory, SemanticMemory (the domain's RAG namespace), ExecutiveMemory, ImmuneSystem (Tier 1 always; Tiers 2 to 4 only when the host injects a model), CostGovernance (the domain's tiers and
daily budget), AuditLog, RAGRetriever, JITFetcher (the domain's sources.yaml), TonePolisher, and the AgentOrchestrator that runs the request pipeline.

THE MODEL. ``config["model"]`` with ``provider: rules`` uses the deterministic RuleModel (no API key: for tests and portability checks). Any other domain must pass ``model=`` to build_system. With no model every request
is answered with status ``error`` rather than a guess. A domain's production model calls live in its host application (app/ for the reference domain), which backend/main.py serves for that domain (config key ``host_app``).
DEPENDENCIES: engine.* and engine.plugin. FastAPI only inside create_fastapi_app.
"""

from __future__ import annotations

import hmac
import importlib
import os
import re
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel, Field

from engine.constitutional import CitationRules, TonePolisher
from engine.governance import AuditLog, CostGovernance
from engine.immune import ImmuneSystem
from engine.jit import JITFetcher
from engine.memory import EpisodicMemory, ExecutiveMemory, SemanticMemory
from engine.orchestration import AgentOrchestrator, RuleModel
from engine.plugin import DomainError, DomainPlugin, load_domain
from engine.retrieval import RAGRetriever

_MODULE = re.compile(r"^[a-z][a-z0-9_]*$")
API_KEY_ENV = "ENGINE_API_KEY"
MAX_MESSAGE_CHARS = 8000


class AgentRequest(BaseModel):
    """The body of POST /api/agent. Module level on purpose: FastAPI cannot resolve a model defined inside a function under ``from __future__ import annotations``."""

    agent: str = Field(min_length=1, max_length=60)
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    user_tier: str = Field(default="free", max_length=40)
    user_id: str = Field(default="anonymous", max_length=120)


@dataclass
class CognitiveSystem:
    plugin: DomainPlugin
    orchestrator: AgentOrchestrator
    memory: dict[str, Any]
    immune: ImmuneSystem
    governance: CostGovernance
    audit: AuditLog
    retriever: RAGRetriever
    jit: JITFetcher
    constitutional: TonePolisher
    citations: CitationRules
    domain_config: dict[str, Any]
    domain_prompts: dict[str, Any]
    domain_tools: Any

    @property
    def domain(self) -> str:
        return self.plugin.name


def load_handlers(plugin: DomainPlugin) -> dict[str, Callable[[dict[str, Any]], str]]:
    """{tool name: handler} for every tool whose ``handler`` is ``<module>.build_handler``. A handler written as ``package.module:function`` belongs to a host application and is not loaded here."""
    handlers: dict[str, Callable[[dict[str, Any]], str]] = {}
    for name, tool in plugin.tools.tools.items():
        module, _, factory = tool.handler.partition(".")
        if not tool.handler or ":" in tool.handler or factory != "build_handler":
            continue
        if not _MODULE.match(module):
            raise DomainError(f"tool {name!r}: handler module {module!r} is not a valid name")
        role = next((r for r, names in plugin.tools.roles.items() if name in names), "")
        try:
            imported = importlib.import_module(f"domains.{plugin.name}.tools.tool_handlers.{module}")
        except ImportError as exc:
            raise DomainError(f"tool {name!r}: cannot import its handler module {module!r} ({type(exc).__name__})") from exc
        handlers[name] = imported.build_handler(role)
    return handlers


def build_system(domain: str | None = None, model: Callable[..., Any] | None = None, search: Callable[..., Any] | None = None) -> CognitiveSystem:
    """Load the domain plugin and build every component from it. ``model`` and ``search`` are the host's model call and vector search (both optional)."""
    plugin = load_domain(domain)
    config = plugin.config
    audit = AuditLog()
    governance = CostGovernance(config)
    immune = ImmuneSystem(audit=audit, governance=governance)
    if model is None and (config.get("model") or {}).get("provider") == "rules":
        model = RuleModel(config["model"])
    if model is None:
        model = _no_model
    memory = {"episodic": EpisodicMemory(), "semantic": SemanticMemory(plugin.rag, search), "executive": ExecutiveMemory()}
    polisher = TonePolisher()
    orchestrator = AgentOrchestrator(config, plugin.prompts, plugin.tools, model, load_handlers(plugin), immune, governance, audit, memory=memory, polisher=polisher)
    return CognitiveSystem(plugin=plugin, orchestrator=orchestrator, memory=memory, immune=immune, governance=governance, audit=audit, retriever=RAGRetriever(plugin.rag, search),
                           jit=JITFetcher(plugin.jit), constitutional=polisher, citations=CitationRules(), domain_config=config, domain_prompts=plugin.prompts, domain_tools=plugin.tools)


def _no_model(system: str, messages: list[dict[str, Any]], specs: list[dict[str, Any]]) -> Any:
    raise RuntimeError("no model is configured for this domain")


def create_fastapi_app(system: CognitiveSystem) -> Any:
    """A small generic HTTP surface for a system: GET /health and POST /api/agent."""
    from fastapi import FastAPI, Header, HTTPException

    app = FastAPI(title=str(system.domain_config.get("title") or system.domain))

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "domain": system.domain, "agents": sorted(system.orchestrator.agents), "tiers": system.plugin.tiers, "budget": system.governance.report()}

    @app.post("/api/agent")
    def agent(request: AgentRequest, x_engine_key: str | None = Header(default=None)) -> dict[str, Any]:
        expected = os.getenv(API_KEY_ENV, "")
        if expected and not hmac.compare_digest(x_engine_key or "", expected):  # a configured key is required; with none set the server is open (a local test server)
            raise HTTPException(status_code=401, detail="missing or wrong X-Engine-Key")
        reply = system.orchestrator.handle(request.agent, request.message, request.user_tier, request.user_id)
        return {"status": reply.status, "agent": reply.agent, "text": reply.text, "tools_used": reply.tools_used, "blocked_by": reply.blocked_by, "cost_usd": reply.cost_usd}

    return app

