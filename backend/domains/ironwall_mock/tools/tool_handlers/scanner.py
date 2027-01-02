"""Handler factory for the mock ``scan_asset_mock`` tool. It scans nothing: it returns a fixed fake report, and refuses anything that is not a plain IPv4 address."""

from __future__ import annotations

import re
from typing import Any, Callable

_IPV4 = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")


def build_handler(role: str) -> Callable[[dict[str, Any]], str]:
    def handler(args: dict[str, Any]) -> str:
        target = str(args.get("target") or "").strip()
        if not _IPV4.match(target) or any(int(part) > 255 for part in target.split(".")):
            return "ERROR: target must be an IPv4 address."
        return f"asset {target}: 2 open ports (22, 443), 0 critical findings (MOCK DATA, nothing was scanned)."

    return handler
