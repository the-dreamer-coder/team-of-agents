"""Sensitive-data hygiene scanner supporting Verifier Gate (c)."""

from __future__ import annotations

import re
from typing import Any

# Patterns cover common credential formats without echoing raw values.
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_fine_grained", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("sendgrid_key", re.compile(r"\bSG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{20,}\b")),
    ("twilio_key", re.compile(r"\bSK[0-9a-fA-F]{32}\b")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b")),
    (
        "database_url_secret",
        re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^:/\s'\"@]+:[^/\s'\"@]+@[^\s'\"]+"),
    ),
    (
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{20,}=*", re.IGNORECASE),
    ),
    (
        "inline_secret_assignment",
        re.compile(
            r"""(?:api[_-]?key|secret(?:[_-]?access)?(?:[_-]?key)?|password|passwd|access[_-]?token)['"]?\s*[:=]\s*['"]?[A-Za-z0-9\-._~+/!@#$%^&*]{12,}['"]?""",
            re.IGNORECASE,
        ),
    ),
]


def _redact(match_text: str) -> str:
    if len(match_text) <= 8:
        return "[REDACTED]"
    return f"{match_text[:4]}...[REDACTED:{len(match_text)}chars]"


def scan_text(text: str) -> dict[str, Any]:
    """Scan text for likely secrets and return redacted findings."""
    findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in SECRET_PATTERNS:
            for match in pattern.finditer(line):
                findings.append(
                    {
                        "rule": rule_name,
                        "line": line_no,
                        "preview": _redact(match.group(0)),
                    }
                )
    return {
        "clean": len(findings) == 0,
        "finding_count": len(findings),
        "findings": findings,
    }


def redact_text(text: str) -> tuple[str, int]:
    """Mask likely secrets in text while keeping non-secret content intact.

    Returns (redacted_text, replacement_count).
    """
    redacted = text
    total = 0
    for rule_name, pattern in SECRET_PATTERNS:
        redacted, count = pattern.subn(f"[REDACTED:{rule_name}]", redacted)
        total += count
    return redacted, total
