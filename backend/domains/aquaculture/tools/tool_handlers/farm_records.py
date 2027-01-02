"""
Handler factory for the ``read_farm_records`` tool (tools.yaml: ``handler: farm_records.build_handler``).

    build_handler(role) -> callable(args: dict) -> str

Read-only, and scoped on the server: the ROLE is fixed when the handler is built, never taken from the tool's arguments, and the record kinds a role may read are app.governance.farm_records.ROLE_KINDS.
The heavy lifting (the parameterised SQL, the row cap, the masking of secret-looking text) stays in app/governance/farm_records.py; this module only adapts it to the plugin's handler shape.
The host's own tool loop (app/agents/exec_tools.handle_block) adds the per-turn read budget and the audit row.
"""

from __future__ import annotations

from typing import Any, Callable


def build_handler(role: str) -> Callable[[dict[str, Any]], str]:
    def handler(args: dict[str, Any]) -> str:
        from app.governance import farm_records  # imported on use: the plugin loads without the host

        text, _rows = farm_records.read_records(role, args.get("kind"), args.get("parameter"), args.get("site"), args.get("days"))
        return text

    return handler
