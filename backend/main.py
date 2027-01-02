"""
INTEGRATION LAYER: choose a domain plugin, build the cognitive system around it and serve it.

    python main.py                      the default domain, aquaculture (serves the production app, app.main:app, unchanged)
    DOMAIN=ironwall_mock python main.py a generic engine server for that plugin (GET /health, POST /api/agent)
    python main.py --domain NAME --port 8001

``app`` (module level) is what ``uvicorn main:app`` serves. Production still starts ``uvicorn app.main:app`` (backend/Dockerfile): this file does not replace it.

A domain's config.yaml may name a ``host_app`` ("package.module:attribute"): an application that already implements the domain's full behaviour. When it does, that app is served and the engine is built alongside for inspection.
Without it, the generic engine app is served. Set ENGINE_API_KEY to require an X-Engine-Key header on POST /api/agent.
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from engine.plugin import DEFAULT_DOMAIN, DOMAIN_ENV, DomainError, domain_name  # noqa: E402
from engine.system import CognitiveSystem, build_system, create_fastapi_app  # noqa: E402


def make_app(system: CognitiveSystem) -> Any:
    """The host application the domain names (``host_app``), else the generic engine app."""
    target = str(system.domain_config.get("host_app") or "")
    if target:
        module, _, attribute = target.partition(":")
        return getattr(importlib.import_module(module), attribute)
    return create_fastapi_app(system)


def create(domain: str | None = None) -> tuple[CognitiveSystem, Any]:
    system = build_system(domain)
    return system, make_app(system)


try:
    system, app = create()
except DomainError as exc:  # a bad $DOMAIN must stop the server with a clear message, not a traceback from deep inside
    if __name__ != "__main__":
        raise
    sys.exit(f"main.py: {exc}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Serve a domain plugin on the cognitive engine.")
    parser.add_argument("--domain", default=None, help=f"domain plugin name (default: ${DOMAIN_ENV}, else {DEFAULT_DOMAIN})")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    args = parser.parse_args(argv)
    chosen = domain_name(args.domain)
    served = system if chosen == system.domain else None
    if served is None:
        served, chosen_app = create(chosen)
    else:
        chosen_app = app
    print(f"main.py: domain={served.domain} agents={sorted(served.orchestrator.agents)} serving {'host app ' + str(served.domain_config.get('host_app')) if served.domain_config.get('host_app') else 'the generic engine app'}", flush=True)
    import uvicorn

    uvicorn.run(chosen_app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
