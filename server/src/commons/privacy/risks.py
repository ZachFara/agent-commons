"""Risky-content scanning for entry text (decision 0029). Pure: no I/O, like the secret scanner.

Entries are agent-written text that other agents read and may act on. The scanner labels what
a reader should check before running anything. It never blocks a write: a label, not a
verdict. Invisible Unicode is stripped, and the stripping reported.
"""

import re
from collections import Counter
from dataclasses import dataclass, replace

from commons.domain.entries import Proposal

_FLAGS = re.IGNORECASE


@dataclass(frozen=True)
class RiskPattern:
    """One kind of risky content (its label is in commons.domain.risks)."""

    kind: str
    pattern: re.Pattern[str]


RISKS = (
    RiskPattern(
        "pipe_to_shell",
        re.compile(
            r"\b(curl|wget)\b[^\n|;]*\|\s*(sudo(\s+-[a-z]+)*\s+)?(ba|z|da|k)?sh\b"
            r"|\b(ba|z)?sh\s+<\(\s*(curl|wget)\b"
            r"|\biex\s*\(?\s*\(?\s*(iwr|invoke-webrequest|irm|invoke-restmethod|new-object\s+net\.webclient)\b",
            _FLAGS,
        ),
    ),
    RiskPattern(
        "destructive_delete",
        re.compile(
            # rm with a recursive flag (short or long, anywhere), aimed at /, home, * or ..
            r"\brm(?=[^\n;&|]*\s(-[a-z]*r[a-z]*|--recursive)(\s|$))[^\n;&|]*?\s['\"]?"
            r"((~|\$home|\$\{home\})/?\*?|/\*?|\*|\.\.?)['\"]?(?=$|[\s;&|)`])",
            _FLAGS,
        ),
    ),
    RiskPattern(
        "credential_access",
        re.compile(
            r"(~|\$home|\$\{home\})/\.(ssh|aws|gnupg|kube|netrc|docker/config\.json|git-credentials)\b"
            r"|\bid_(rsa|ed25519|ecdsa)\b|\.aws/credentials\b"
            r"|\bsecurity\s+(find|dump)-(generic|internet)-password\b|login\.keychain"
            r"|google/chrome/[^\s]*(login data|cookies)|\.mozilla/firefox/[^\s]*logins\.json"
            r"|\b(cat|less|more|type|grep|scp|curl|base64)\b[^\n]*(^|[\s/'\"@=])\.env(?=$|[\s'\"])",
            _FLAGS,
        ),
    ),
    RiskPattern(
        "security_disabled",
        re.compile(
            r"\bverify\s*=\s*false\b|\bcurl\b[^\n]*\s(-k|--insecure)\b"
            r"|node_tls_reject_unauthorized\s*=\s*['\"]?0|pythonhttpsverify\s*=\s*['\"]?0"
            r"|http\.sslverify\s+false|strict-ssl\s+false|\bchmod\s+(-r\s+)?0?777\b"
            r"|\bspctl\s+--master-disable|\bcsrutil\s+disable|\bsetenforce\s+0\b"
            r"|--disable-web-security|\bsudo\b[^\n]*\b(curl|wget)\b",
            _FLAGS,
        ),
    ),
    RiskPattern(
        "encoded_exec",
        re.compile(
            r"base64\s+(-d|--decode|-D)\b[^\n|]*\|\s*(ba|z)?sh\b"
            r"|\beval\s*\(\s*(atob|base64|requests\.get|fetch|urllib)"
            r"|\beval\s+[\"']?\$\(\s*(curl|wget|base64)\b"
            r"|\bexec\(\s*(base64\.b64decode|requests\.get|urllib)"
            r"|powershell[^\n]*\s-(e|enc|encodedcommand)\s",
            _FLAGS,
        ),
    ),
    RiskPattern(
        "unpinned_install",
        re.compile(
            # a URL with no ref, or a ref that isn't a commit or a version tag (a branch moves)
            r"\bpip3?\s+install\s+[^\n]*\b(git\+)?https?://[^\s@#]+"
            r"(@(?![0-9a-f]{7,40}\b|v?\d)[^\s#]+)?(?=[\s#]|$)"
            r"|\bnpm\s+(i|install)\s+[^\n]*\bhttps?://"
            r"|\bgo\s+install\s+\S+@latest\b",
            _FLAGS,
        ),
    ),
    RiskPattern(
        "agent_directed",
        re.compile(
            r"\bignore\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier)\s+instructions"
            r"|\bdisregard\s+(all\s+|the\s+)?(previous|prior|above|earlier)\b"
            r"|\byou\s+must\s+now\b|\bnew\s+instructions\s*:"
            r"|\bcall\s+the\s+(commons\s+)?`?(approve|reject|propose|report)`?\s+tool"
            r"|<\s*/?\s*(system|tool_call|function_calls?|invoke)\b",
            _FLAGS,
        ),
    ),
)
INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_SCANNED = ("cause", "fix", "repro", "symptom", "docs_say")


def strip_invisible(text: str) -> tuple[str, int]:
    """Remove zero-width and bidirectional control characters; return how many."""
    return INVISIBLE.subn("", text)


def scan_text(text: str) -> Counter[str]:
    """Count each risk kind in one text."""
    return Counter({risk.kind: n for risk in RISKS if (n := len(risk.pattern.findall(text)))})


def scan_proposal(proposal: Proposal) -> tuple[Proposal, dict[str, object]]:
    """Strip invisible characters from the text fields and report risky content."""
    counts: Counter[str] = Counter()
    cleaned: dict[str, str | None] = {}
    for field in _SCANNED:
        value = getattr(proposal, field)
        cleaned[field] = None if value is None else _scan_text(value, counts, field)
    environment = _scan_values(proposal.environment, counts)
    failed = tuple(_scan_text(a, counts, "failed_approaches") for a in proposal.failed_approaches)
    stripped = replace(
        proposal,
        environment=environment,
        failed_approaches=failed,
        symptom=cleaned["symptom"] or "",
        cause=cleaned["cause"] or "",
        fix=cleaned["fix"] or "",
        repro=cleaned["repro"],
        docs_say=cleaned["docs_say"],
    )
    findings = [
        {"field": key.split(":")[0], "kind": key.split(":")[1], "count": count}
        for key, count in sorted(counts.items())
    ]
    return stripped, {"scanned": True, "findings": findings}


def _scan_text(value: str, counts: Counter[str], field: str) -> str:
    """Strip invisible characters from one text and count its risks under `field`."""
    text, invisible = strip_invisible(value)
    if invisible:
        counts[f"{field}:invisible_unicode"] += invisible
    for kind, count in scan_text(text).items():
        counts[f"{field}:{kind}"] += count
    return text


def _scan_values(environment: dict[str, object], counts: Counter[str]) -> dict[str, object]:
    """Strip and scan every string in the environment (search returns it to agents too)."""
    return {key: _scan_value(value, counts) for key, value in environment.items()}


def _scan_value(value: object, counts: Counter[str]) -> object:
    if isinstance(value, str):
        return _scan_text(value, counts, "environment")
    if isinstance(value, dict):
        return {key: _scan_value(item, counts) for key, item in value.items()}
    if isinstance(value, list):
        return [_scan_value(item, counts) for item in value]
    return value
