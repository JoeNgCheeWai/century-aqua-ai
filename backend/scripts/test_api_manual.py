"""
A MANUAL check that the Anthropic API key and the specialist model work. It makes ONE real, billed call (10 output tokens).

    cd backend; python scripts/test_api_manual.py

This is a script, not a unit test. It lives in scripts/ (not tests/), and everything that talks to the network is inside main(), so importing the module does nothing: importing it must never make a call.
Moved from backend/test_api.py, whose code ran AT IMPORT, so ``python -m unittest discover`` (run from backend/) made a real API call and then failed on Windows. The messages are plain ASCII on purpose:
the old check marks could not be printed on a Windows console (cp1252).
"""

from __future__ import annotations

import os
import sys

SEPARATOR = "=" * 50
DIAGNOSES = (
    ("authentication_error", "Your API key is invalid or expired.", "Go to console.anthropic.com and create a new API key."),
    ("not_found_error", "Your account doesn't have access to this model.", "Go to console.anthropic.com > Settings > Billing and add a payment method."),
    ("permission_error", "Your API key lacks permission for this model.", "Check your key's scopes in console.anthropic.com."),
)


def diagnose(error_text: str) -> tuple[str, str] | None:
    """(what is wrong, how to fix it) for a known Anthropic error text, or None."""
    for marker, problem, fix in DIAGNOSES:
        if marker in error_text:
            return problem, fix
    return None


def main() -> int:
    from dotenv import load_dotenv  # imported here: importing this module must not need it
    from anthropic import Anthropic

    load_dotenv()
    print(SEPARATOR)
    print("TESTING ANTHROPIC API CONNECTION")
    print(SEPARATOR)

    api_key = os.getenv("ANTHROPIC_API_KEY")
    print(f"\nAPI Key (first 15 chars): {api_key[:15] if api_key else 'NOT FOUND'}...")
    model = os.getenv("SPECIALIST_MODEL", "claude-sonnet-5-5")
    print(f"Testing model: {model}")

    try:
        client = Anthropic()
        print("\nSending test request to Anthropic...")
        response = client.messages.create(model=model, max_tokens=10, messages=[{"role": "user", "content": "Hello"}])
        print("\nSUCCESS! API is working!")
        print(f"Response: {response.content[0].text}")
        print(SEPARATOR)
        return 0
    except Exception as exc:
        print(f"\nERROR: {type(exc).__name__}")
        print(f"Message: {str(exc)}")
        print(SEPARATOR)
        found = diagnose(str(exc))
        if found:
            print(f"\nDIAGNOSIS: {found[0]}")
            print(f"FIX: {found[1]}")
        else:
            print("\nDIAGNOSIS: Unknown error. Check the message above.")
        return 1


if __name__ == "__main__":
    sys.exit(main())