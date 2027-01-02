"""
DOMAIN PLUGIN LOADER: the one place the engine learns what a domain is.

A domain plugin is a folder ``backend/domains/<name>/`` of plain files (YAML and Markdown). The engine never imports a domain's code to learn its prompts, tools, tiers, budgets, RAG namespace or JIT sources; it reads them here.

    domain_name(explicit=None) -> str          the active domain: ``explicit``, else the DOMAIN environment variable, else DEFAULT_DOMAIN
    domain_path(name=None)     -> Path         backend/domains/<name> (the name is validated: letters, digits and underscores only, so it cannot walk out of domains/)
    load_yaml(path)            -> dict         a YAML mapping; a missing or malformed file raises DomainError naming the file
    load_prompt(domain, name, section="main") -> str    one prompt text, byte for byte
    load_prompts(prompts_dir)  -> {name: Prompt}        every *.md in a folder
    load_tools(path)           -> ToolCatalog           tools.yaml: declarative tool definitions
    load_domain(name=None)     -> DomainPlugin          everything above in one object, validated

PROMPT FILE FORMAT. A prompt is a Markdown file made of sections. A section starts with a marker line ``<!-- section: NAME -->``; its body runs to the next marker (or the end of the file) and
loses ONE trailing newline, which is only the separator. Anything before the first marker is a human header and is ignored. A file with no marker is one section called ``main``. Reading is
newline-universal (CRLF or LF on disk gives the same text), so a checkout on Windows and one on Linux load the same prompt.

TOOL FILE FORMAT. See ToolCatalog. A tool is data: name, description, parameters (JSON-schema properties), required, and the NAME of a handler. Two placeholders let a description or an enum depend on the
caller: ``{var}`` in a description and ``$var`` as an enum value are filled from the ``context`` given to ToolCatalog.spec().

DEPENDENCIES: PyYAML and the standard library. Nothing from ``app``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

BACKEND_DIR = Path(__file__).resolve().parents[1]
DOMAINS_DIR = BACKEND_DIR / "domains"
DEFAULT_DOMAIN = "aquaculture"
DOMAIN_ENV = "DOMAIN"
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MARKER = re.compile(r"^<!-- section: ([a-z][a-z0-9_]*) -->\n", re.M)
REQUIRED_CONFIG_KEYS = ("name", "domains", "tiers", "budget")


class DomainError(Exception):
    """A domain plugin is missing, malformed or incomplete. The message names the file and what is wrong."""


def domain_name(explicit: str | None = None) -> str:
    """The active domain name: ``explicit``, else $DOMAIN, else DEFAULT_DOMAIN. Raises DomainError for a name that is not lower-case letters, digits and underscores."""
    name = (explicit or os.getenv(DOMAIN_ENV, "") or DEFAULT_DOMAIN).strip()
    if not _NAME.match(name):
        raise DomainError(f"{name!r} is not a valid domain name (lower-case letters, digits and underscores, starting with a letter)")
    return name


def domain_path(name: str | None = None) -> Path:
    """backend/domains/<name>. Raises DomainError when the folder does not exist."""
    path = DOMAINS_DIR / domain_name(name)
    if not path.is_dir():
        known = sorted(p.name for p in DOMAINS_DIR.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))) if DOMAINS_DIR.is_dir() else []
        raise DomainError(f"no domain plugin at {path} (available: {', '.join(known) or 'none'})")
    return path


def read_text(path: Path) -> str:
    """A text file as UTF-8 with universal newlines (CRLF and LF both read as LF)."""
    try:
        with open(path, encoding="utf-8", newline=None) as handle:
            return handle.read()
    except OSError as exc:
        raise DomainError(f"cannot read {path}: {type(exc).__name__}") from exc


def load_yaml(path: Path) -> dict[str, Any]:
    """The YAML mapping in ``path``. Raises DomainError for a missing file, a syntax error or a document that is not a mapping."""
    try:
        data = yaml.safe_load(read_text(Path(path)))
    except yaml.YAMLError as exc:
        raise DomainError(f"{path} is not valid YAML: {str(exc)[:120]}") from exc
    if not isinstance(data, dict):
        raise DomainError(f"{path} must hold a YAML mapping at the top level")
    return data


def parse_sections(text: str) -> dict[str, str]:
    """{section name: body} for a prompt file (see the module note). A file with no marker is {"main": text}."""
    marks = list(_MARKER.finditer(text))
    if not marks:
        return {"main": text}
    sections: dict[str, str] = {}
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        body = text[mark.end():end]
        if body.endswith("\n"):
            body = body[:-1]  # the separator, not part of the prompt
        if mark.group(1) in sections:
            raise DomainError(f"section {mark.group(1)!r} appears twice")
        sections[mark.group(1)] = body
    return sections


def render_sections(sections: dict[str, str], header: str = "") -> str:
    """The inverse of parse_sections: the text of a prompt file for these sections (used by the tool that extracts prompts from code, and by tests)."""
    out = header
    for name, body in sections.items():
        out += f"<!-- section: {name} -->\n{body}\n"
    return out


@dataclass(frozen=True)
class Prompt:
    """One prompt file: its sections by name. ``text`` is the section called main, or every section in file order joined by a newline."""

    name: str
    sections: dict[str, str]

    @property
    def text(self) -> str:
        return self.sections["main"] if "main" in self.sections else "\n".join(self.sections.values())

    def get(self, section: str = "main") -> str:
        if section not in self.sections:
            raise DomainError(f"prompt {self.name!r} has no section {section!r} (it has: {', '.join(self.sections)})")
        return self.sections[section]


def load_prompts(prompts_dir: Path) -> dict[str, Prompt]:
    """Every ``*.md`` file in a folder, by file name without the extension."""
    prompts_dir = Path(prompts_dir)
    if not prompts_dir.is_dir():
        raise DomainError(f"no prompts folder at {prompts_dir}")
    out: dict[str, Prompt] = {}
    for path in sorted(prompts_dir.glob("*.md")):
        try:
            out[path.stem] = Prompt(path.stem, parse_sections(read_text(path)))
        except DomainError as exc:
            raise DomainError(f"{path}: {exc}") from exc
    return out


_PROMPT_CACHE: dict[tuple[str, str], Prompt] = {}


def load_prompt(domain: str, name: str, section: str = "main") -> str:
    """The text of one prompt section of a domain, byte for byte. Cached per process (prompts are read once, at import)."""
    key = (domain_name(domain), name)
    if key not in _PROMPT_CACHE:
        if not _NAME.match(name):
            raise DomainError(f"{name!r} is not a valid prompt name")
        path = domain_path(key[0]) / "prompts" / f"{name}.md"
        _PROMPT_CACHE[key] = Prompt(name, parse_sections(read_text(path)))
    return _PROMPT_CACHE[key].get(section)



@dataclass(frozen=True)
class ToolDefinition:
    """One declarative tool: what the model is told (name, description, parameters) and the name of the handler that runs it."""

    name: str
    description: str
    parameters: dict[str, Any]
    required: tuple[str, ...] = ()
    handler: str = ""
    read_only: bool = True
    meta: dict[str, Any] = field(default_factory=dict)


class ToolCatalog:
    """The tools of a domain (tools.yaml) and which role may use which. ``spec(name, **context)`` builds the model-facing dict (name, description, input_schema)."""

    def __init__(self, tools: dict[str, ToolDefinition], roles: dict[str, list[str]]) -> None:
        self.tools, self.roles = tools, roles

    def names(self) -> list[str]:
        return list(self.tools)

    def tool_names(self, role: str) -> list[str]:
        return list(self.roles.get(role, []))

    @staticmethod
    def _fill(value: Any, context: dict[str, Any]) -> Any:
        if isinstance(value, str):
            for key, item in context.items():
                value = value.replace("{" + key + "}", ", ".join(map(str, item)) if isinstance(item, (list, tuple)) else str(item))
            return value
        if isinstance(value, list):
            out: list[Any] = []
            for item in value:
                if isinstance(item, str) and item.startswith("$") and item[1:] in context:
                    out.extend(context[item[1:]])
                else:
                    out.append(ToolCatalog._fill(item, context))
            return out
        if isinstance(value, dict):
            return {k: ToolCatalog._fill(v, context) for k, v in value.items()}
        return value

    def spec(self, name: str, **context: Any) -> dict[str, Any]:
        """{"name", "description", "input_schema"}: the shape the Anthropic tool-use API takes. Raises DomainError for an unknown tool."""
        if name not in self.tools:
            raise DomainError(f"unknown tool {name!r} (known: {', '.join(self.tools)})")
        tool = self.tools[name]
        schema: dict[str, Any] = {"type": "object", "properties": self._fill(tool.parameters, context)}
        if tool.required:
            schema["required"] = list(tool.required)
        return {"name": tool.name, "description": self._fill(tool.description, context), "input_schema": schema}

    def specs_for(self, role: str, **context: Any) -> list[dict[str, Any]]:
        return [self.spec(n, **context) for n in self.tool_names(role)]


def load_tools(path: Path) -> ToolCatalog:
    """Parse tools.yaml: ``tools: {name: {description, parameters, required, handler, read_only}}`` and ``roles: {role: [tool names]}``. Every role tool must be defined."""
    data = load_yaml(Path(path))
    raw = data.get("tools") or {}
    if not isinstance(raw, dict):
        raise DomainError(f"{path}: 'tools' must be a mapping of tool name to definition")
    known = {"description", "parameters", "required", "handler", "read_only"}
    tools: dict[str, ToolDefinition] = {}
    for name, body in raw.items():
        if not isinstance(body, dict) or not isinstance(body.get("description"), str):
            raise DomainError(f"{path}: tool {name!r} needs a description")
        tools[name] = ToolDefinition(name=name, description=body["description"], parameters=dict(body.get("parameters") or {}), required=tuple(body.get("required") or ()),
                                     handler=str(body.get("handler") or ""), read_only=bool(body.get("read_only", True)), meta={k: v for k, v in body.items() if k not in known})
    roles = {str(r): [str(t) for t in (names or [])] for r, names in (data.get("roles") or {}).items()}
    for role, names in roles.items():
        for tool in names:
            if tool not in tools:
                raise DomainError(f"{path}: role {role!r} lists the undefined tool {tool!r}")
    return ToolCatalog(tools, roles)



@dataclass
class DomainPlugin:
    """A loaded domain: its folder, config.yaml, prompts, tool catalog, RAG namespace config and JIT sources config."""

    name: str
    path: Path
    config: dict[str, Any]
    prompts: dict[str, Prompt]
    tools: ToolCatalog
    rag: dict[str, Any]
    jit: dict[str, Any]

    @property
    def tiers(self) -> list[str]:
        return list(self.config["tiers"])

    @property
    def domains(self) -> list[str]:
        return [d["key"] if isinstance(d, dict) else str(d) for d in self.config["domains"]]


def validate_config(config: dict[str, Any], where: str = "config.yaml") -> None:
    """Raise DomainError when config.yaml lacks a required key or a tier / domain list is empty or has repeats."""
    for key in REQUIRED_CONFIG_KEYS:
        if key not in config:
            raise DomainError(f"{where}: missing required key {key!r}")
    tiers = config["tiers"]
    if not isinstance(tiers, list) or len(tiers) < 1 or len(set(map(str, tiers))) != len(tiers) or not all(isinstance(t, str) and t for t in tiers):
        raise DomainError(f"{where}: 'tiers' must be a non-empty list of distinct names, lowest first")
    if not isinstance(config["domains"], list) or not config["domains"]:
        raise DomainError(f"{where}: 'domains' must be a non-empty list")
    budget = config["budget"]
    if not isinstance(budget, dict) or "daily_usd" not in budget:
        raise DomainError(f"{where}: 'budget' must be a mapping with at least daily_usd")
    for key, value in budget.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise DomainError(f"{where}: budget.{key} must be a number of dollars, 0 or more")


def load_domain(name: str | None = None) -> DomainPlugin:
    """Load and validate a whole plugin. A plugin must have config.yaml, prompts/, tools/tools.yaml, rag/namespace_config.yaml and jit/sources.yaml."""
    path = domain_path(name)
    config = load_yaml(path / "config.yaml")
    validate_config(config, str(path / "config.yaml"))
    if config["name"] != path.name:
        raise DomainError(f"{path / 'config.yaml'}: name {config['name']!r} does not match the folder {path.name!r}")
    return DomainPlugin(name=path.name, path=path, config=config, prompts=load_prompts(path / "prompts"), tools=load_tools(path / "tools" / "tools.yaml"),
                        rag=load_yaml(path / "rag" / "namespace_config.yaml"), jit=load_yaml(path / "jit" / "sources.yaml"))

