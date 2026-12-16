"""
Verify the Zero-Friction Communication Protocol is really in every executive's prompt. NO model call, no network, no database: it only reads text.

    python scripts/verify_human_tone.py              (from backend/)       exit code 0 only if every check passes

For each of the six executives (CAO, COO, CMO, CSO, CTO, CoS) it loads TWO prompts:
  * the role prompt from app/prompts/<agent>_prompt.py (the text the prompt module defines), and
  * the prompt the model is actually SENT (the agent module's BASE_SYSTEM_PROMPT: the constitution first, then the role prompt),
and asserts that each one
  1. contains ZERO_FRICTION_PROTOCOL word for word, exactly once, under the "MANDATORY COMMUNICATION RULES" heading;
  2. has a "DO NOT" section that lists EVERY banned robotic phrase explicitly;
  3. has the role's own hand-off bans in that DO NOT section (the COO is banned from asking for figures to cost, and so on);
  4. carries the protocol as the LAST block of the role prompt, and, in the prompt the model is sent, after the Executive Constitution (and last of all for the CSO and the CoS:
     the CAO, COO, CMO and CTO modules add their own chat-reply and tool sections after the role prompt, which this change leaves alone).

HONEST LIMIT. This proves the INSTRUCTIONS are present. It does not prove a model obeys them: scripts/try_executive_parity.py sends real questions to the real model (needs
ANTHROPIC_API_KEY, costs a few cents), and the language guard (agents/language_guard.py) removes the same wording in code after the model answers.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("ENABLE_STRATEGIC_LAYER", "false")  # only the prompt text is read: nothing here may reach a model

from app.agents import cao_agent, cmo_agent, coo_agent, cos_agent, cso_agent, cto_agent  # noqa: E402
from app.prompts import cao_prompt, cmo_prompt, communication_protocol as cp, coo_prompt, cos_prompt, cso_prompt, cto_prompt  # noqa: E402

HEADING = "MANDATORY COMMUNICATION RULES"
ROLE_PROMPTS = {"cao": cao_prompt.CAO_SYSTEM_PROMPT, "coo": coo_prompt.COO_SYSTEM_PROMPT, "cmo": cmo_prompt.CMO_SYSTEM_PROMPT, "cso": cso_prompt.CSO_SYSTEM_PROMPT,
                "cto": cto_prompt.CTO_SYSTEM_PROMPT, "cos": cos_prompt.COS_SYSTEM_PROMPT}
SENT_PROMPTS = {"cao": cao_agent.BASE_SYSTEM_PROMPT, "coo": coo_agent.BASE_SYSTEM_PROMPT, "cmo": cmo_agent.BASE_SYSTEM_PROMPT, "cso": cso_agent.BASE_SYSTEM_PROMPT,
                "cto": cto_agent.BASE_SYSTEM_PROMPT, "cos": cos_agent.BASE_SYSTEM_PROMPT}
# A phrase from each role's OWN hand-off ban, so a generic DO NOT list cannot pass for a role-tailored one.
ROLE_BANS = {"cao": ('"consult a fish vet"', "I can ask the COO to cost this"),
             "coo": ('Do not say "send me the figures and I will cost it"', "do not ask for figures before you have costed the plan", '"get an accountant"'),
             "cmo": ('"hire an agency"', "do not ask for a brief before drafting"),
             "cso": ('"commission a literature review"',),
             "cto": ('"get a developer"', "Do not wait for permission"),
             "cos": ('"ask the CAO"', "never say you asked, sent or dispatched anything")}


LAST_WHEN_SENT = ("cso", "cos")  # the agents whose module adds nothing after the role prompt


def do_not_part(prompt: str) -> str:
    """The text from the last "DO NOT" heading line to the end of the prompt (the DO NOT section is the last thing in it)."""
    index = prompt.rfind("\nDO NOT\n")
    return prompt[index:] if index != -1 else ""


def check_prompt(agent: str, label: str, prompt: str) -> list[tuple[str, bool]]:
    """Every check for one prompt, as (description, passed). label is "role" (the prompt module's text) or "sent" (what the model is sent). Pure: nothing printed, nothing raised."""
    section = do_not_part(prompt)
    results = [
        (f"{HEADING} heading appears exactly once", prompt.count(HEADING) == 1),
        ("ZERO_FRICTION_PROTOCOL is present word for word", cp.ZERO_FRICTION_PROTOCOL in prompt),
        ("ZERO_FRICTION_PROTOCOL appears exactly once", prompt.count(cp.ZERO_FRICTION_PROTOCOL) == 1),
        ("a DO NOT section is present", bool(section)),
    ]
    results += [(f'banned phrase listed in DO NOT: "{phrase}"', f'"{phrase}"' in section) for phrase in cp.BANNED_PHRASES]
    results += [(f"role-specific ban in DO NOT: {ban[:60]}", ban in section) for ban in ROLE_BANS[agent]]
    if label == "role":
        results.append(("the protocol is the LAST block of the role prompt", prompt.endswith(cp.mandatory_communication_rules(agent))))
    else:
        after_constitution = HEADING in prompt and prompt.index(HEADING) > prompt.index("END OF EXECUTIVE CONSTITUTION")
        results.append(("the prompt starts with the Executive Constitution and the protocol comes after its end", prompt.startswith("EXECUTIVE CONSTITUTION") and after_constitution))
        # The CAO, COO, CMO and CTO modules add their own chat-reply and tool sections AFTER the role prompt, so for them the protocol is not the final block of what is sent
        # (changing that means editing the agents' Python, which this change does not do). The CSO and the CoS add nothing after it.
        if agent in LAST_WHEN_SENT:
            results.append(("the protocol is the LAST block of the prompt that is sent", prompt.endswith(cp.mandatory_communication_rules(agent))))
    return results


def main() -> int:
    failures = 0
    print(f"Verifying the Zero-Friction Communication Protocol in {len(ROLE_PROMPTS)} executive prompts (text only: no model is called).\n")
    for agent in cp.AGENT_IDS:
        for label, prompts in (("role", ROLE_PROMPTS), ("sent", SENT_PROMPTS)):
            results = check_prompt(agent, label, prompts[agent])
            bad = [description for description, passed in results if not passed]
            failures += len(bad)
            where = f"app/prompts/{agent}_prompt.py" if label == "role" else f"{agent}_agent.BASE_SYSTEM_PROMPT (sent to the model)"
            print(f"{'PASS' if not bad else 'FAIL'}  {agent.upper():4} {where:52} {len(results) - len(bad)}/{len(results)} checks")
            for description in bad:
                print(f"        FAILED: {description}")
    print("\n" + ("OK: every prompt carries the protocol and the explicit DO NOT list." if not failures else f"{failures} check(s) FAILED."))
    print("Limit: this proves the instructions are present, not that a model obeys them (scripts/try_executive_parity.py is the live check).")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())

