"""Shared sanitization for workflow diagnostics and reviewer evidence."""

import re

# Structured keys can identify secret containers even when the value is opaque.
_PRIVATE_KEYS = {"auth", "headers", "proxy", "env", "environment"}
_SENSITIVE_NAME = re.compile(
    r"authorization|cookie|password|passwd|secret|credential|apikey|privatekey|accesskey|"
    r"token"
)
_TOKEN_METRIC = re.compile(
    r"(?:max|total|cached|remaining|used|num)*(?:input|output|context|completion|prompt|reasoning)?"
    r"tokens?(?:count|usage|limit|budget|persecond)?"
)


def _sensitive_key(name: str, value=None) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", name.lower())
    if compact in {"tokenizer", "tokenization", "tokeniser", "tokenisation"}:
        return False
    if (
        compact != "token"
        and _TOKEN_METRIC.fullmatch(compact)
        and (
            isinstance(value, (int, float))
            or (isinstance(value, str) and value.isdecimal())
        )
    ):
        return False
    return compact in _PRIVATE_KEYS or bool(_SENSITIVE_NAME.search(compact))


# In prose require evidence of a value, not just mention of a security concept.
# Drop ambiguous assignment tails (including multi-part cookies and passwords).
_ASSIGNMENT = re.compile(
    r"""(?i)(?<![\w.-])[\w.-]*(?:(?:authorization|auth)["']?[ \t]*[:=]|"""
    r"""(?:cookies?|password|passwd|secret|credentials?|api[-_ ]?key|private[-_ ]?key|access[-_ ]?key|token)"""
    r"""(?:[-_]?(?:value|hash))?["']?[ \t]*(?::|=|\bis\b[ \t]+))[ \t]*(?:\r?\n[ \t]*)?[^\n]*"""
)
_USERINFO = re.compile(r"(://)[^/\s?#]+@")
_CREDENTIAL = re.compile(
    r"(?i)\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|eyJ)[\w.\-]+|"
    r"\bbearer[ \t]+(?!tokens?(?=[ \t.,;:]|$)|authentication\b)\S+|"
    r"\bbasic[ \t]+(?!auth(?:entication)?\b)(?=[\w+/.-]*(?-i:[A-Z0-9+/=_-]))[\w+/=.-]+"
)


def sanitize(value, field=None):
    if isinstance(value, dict):
        # Model options also appear as pairs, with the sensitive name in a sibling field.
        if (
            "value" in value
            and isinstance(name := value.get("id"), str)
            and _sensitive_key(name, value["value"])
        ):
            value = {**value, "value": "[redacted]"}
        return {
            key: sanitize(item, key)
            for key, item in value.items()
            if (
                field in {"workers", "selections", "dispatches", "routes", "admissions"}
                or not _sensitive_key(key, item)
            )
        }
    if isinstance(value, list):
        return [sanitize(item, field) for item in value]
    if isinstance(value, str):
        # Control sequences can split a credential label before redaction.
        value = terminal_safe(value)
        value = re.sub(
            r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)",
            "[redacted]",
            value,
        )
        value = _USERINFO.sub(r"\1[redacted]@", value)
        value = _ASSIGNMENT.sub("[redacted]", value)
        value = re.sub(
            r"(?i)(?:--(?:password|passwd|token|api-key)|\b(?:access_token|refresh_token|api_key|client_secret))[ \t]+[^\n]+",
            "[redacted]",
            value,
        )
        return _CREDENTIAL.sub("[redacted]", value)
    return value


_ANSI_ESCAPE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|"
    r"\x1b\[[0-?]*[ -/]*[@-~]|"
    r"\x1b[@-Z\\-_]"
)
_UNSAFE_CONTROL = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)


def terminal_safe(text: str) -> str:
    """Strip escape, control and bidi characters while keeping Markdown and Unicode."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _ANSI_ESCAPE.sub("", cleaned)
    return _UNSAFE_CONTROL.sub("", cleaned)
