"""Return issue types only. Never include the matching text in diagnostics."""

import re

_KEY = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"q(?:2k|ak)_[A-Za-z0-9_-]{16,}"
    r"|sk-[A-Za-z0-9_-]{16,}"
    r"|(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{22,}"
    r"|glpat-[A-Za-z0-9_-]{16,}|xox[baprsce]-[A-Za-z0-9-]{10,}"
    r"|xapp-[0-9]-[A-Za-z0-9-]{16,}"
    r"|AIza[0-9A-Za-z_-]{35}|ya29\.[0-9A-Za-z_-]{20,}|GOCSPX-[A-Za-z0-9_-]{16,}"
    r"|pypi-[A-Za-z0-9_-]{32,}|npm_[A-Za-z0-9]{30,}"
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{20,}"
    r"|hf_[A-Za-z0-9]{24,}|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{24,}"
    r"|eyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{6,}"
    r")"
)
_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:[A-Z0-9-]+ )*PRIVATE KEY(?: BLOCK)?-----|PuTTY-User-Key-File-\d+:"
)
_SECRET_URL = re.compile(
    r"https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+"
    r"|https://(?:discord\.com|discordapp\.com)/api/webhooks/\d+/[A-Za-z0-9_-]+"
    r"|otpauth://(?:totp|hotp)/\S+",
    re.IGNORECASE,
)
_URL_AUTH = re.compile(
    r"\b[a-z][a-z0-9+.-]*://([^/\s@?#\"'<>]+)@(?=[\w\[])",
    re.IGNORECASE,
)
_HOME = re.compile(
    r"(?:/(?:Users|home)/|[A-Z]:[/\\]+Users[/\\]+)(?!Shared\b|Public\b)"
    r"[\w.-]+|/(?:private/)?var/folders/[\w-]{2}/[\w-]{8,}",
    re.IGNORECASE,
)
_EMAIL = re.compile(
    r"(?<![\w.+-])[\w.+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b"
)
_ACCOUNT_ARN = re.compile(r"\barn:aws(?:-[a-z0-9-]+)?:[a-z0-9-]+:[a-z0-9-]*:[0-9]{12}:")
_MOBILE = re.compile(
    r"(?<![A-Za-z0-9_./+-])(?:\+?86[ -]?)?1[3-9][0-9](?:[ -]?[0-9]{4}){2}"
    r"(?![A-Za-z0-9_./-])"
)
_CREDENTIAL = (
    r"(?:(?:[A-Za-z0-9]+[-_])*(?:api[-_]?key|(?:access|refresh|id|session|auth)[-_]?token"
    r"|(?:client|api|access|secret)[-_]?secret(?:[-_]?key)?|secret[-_]?access[-_]?key"
    r"|private[-_]?key|password|passwd|secret|token)|quick(?:2)?api[-_]key)"
)
_ASSIGN = re.compile(
    rf"(?<![\w-])[\x22']?(?P<name>{_CREDENTIAL})[\x22']?[ \t]*(?P<op>=(?!=|>)|:)[ \t]*"
    r"(?:\"([^\"\r\n]*)\"|'([^'\r\n]*)'|([A-Za-z0-9+/_.=-]+))",
    re.IGNORECASE,
)
_AUTH = re.compile(
    r"\bauthorization[\x22']?[ \t]*[:=][ \t]*[\x22']?(?:bearer|basic)[ \t]+"
    r"([A-Za-z0-9_+/=.-]+)",
    re.IGNORECASE,
)
_PLACEHOLDER = re.compile(
    r"(?:\$\{[^{}]+\}|\$[A-Za-z_]\w*|\{[^{}]+\}|<[^<>]+>|%[\w-]+%)"
)
_DEMO = re.compile(
    r"(?:(?:fixture|example)(?:[-_][a-z0-9]{1,12}){0,5}"
    r"|(?:[a-z]{1,12}[-_]){0,3}(?:test|fake|dummy|mock)(?:[-_][a-z]{1,12}){0,3})",
    re.IGNORECASE,
)


def _example_value(value: str) -> bool:
    return (
        value.lower()
        in {"", "none", "null", "false", "true", "local", "redacted", "changeme"}
        or bool(re.fullmatch(r"[*.…]+", value))
        or bool(_PLACEHOLDER.fullmatch(value))
        or bool(_DEMO.fullmatch(value))
    )


def _example_address(domain: str) -> bool:
    domain = domain.lower()
    return domain.endswith(
        (
            ".invalid",
            ".test",
            ".example",
            ".localhost",
            ".example.com",
            ".example.org",
            ".example.net",
        )
    ) or domain in {"example.com", "example.org", "example.net"}


def _bare_literal(text: str, match: re.Match[str], value: str) -> bool:
    after = text[match.end() : match.end() + 1]
    if after in {"(", "[", "."}:
        return False
    if after in {'"', "'"} and value.lower() in {
        "f",
        "r",
        "b",
        "u",
        "fr",
        "rf",
        "br",
        "rb",
    }:
        return False
    if value.startswith(("self.", "os.", "config.", "request.", "process.env.")):
        return False
    if not value.isidentifier():
        return True
    before = text[text.rfind("\n", 0, match.start()) + 1 : match.start()].strip()
    if before.endswith(("?", "&")) and match["op"] == "=":
        return True
    if before not in {"", "-", "export"}:
        return False
    if match["op"] == ":":
        if match[0].startswith(('"', "'")) and after in {",", "}"}:
            return False  # Unquoted identifier in a multiline Python/JS object.
        return value not in {"str", "bytes", "int", "bool", "Any"}
    # Plain values in dotenv/shell assignments may be all letters. Whitespace
    # around '=' on a lowercase Python variable usually denotes a reference.
    return (
        before == "export"
        or match["name"].isupper()
        or bool(re.search(r"\w=", match[0]))
    )


def scan(text: str) -> set[str]:
    """Inspect staged text without depending on filenames or printing its contents."""
    issues = set()
    if _KEY.search(text) or _SECRET_URL.search(text):
        issues.add("service credential")
    if _PRIVATE_KEY.search(text):
        issues.add("private key")
    if _HOME.search(text):
        issues.add("personal filesystem path")
    if any(not _example_address(m[1]) for m in _EMAIL.finditer(text)):
        issues.add("email address")
    if _ACCOUNT_ARN.search(text):
        issues.add("cloud account identifier")
    if _MOBILE.search(text):
        issues.add("phone number")
    for m in _URL_AUTH.finditer(text):
        fields = m[1].split(":", 1)
        if not all(_example_value(field) for field in fields):
            issues.add("URL with embedded credentials")
            break
    for m in _AUTH.finditer(text):
        if not _example_value(m[1]):
            issues.add("literal authorization header")
            break
    for m in _ASSIGN.finditer(text):
        double, single, bare = m.group(3, 4, 5)
        following = text[m.end() : m.end() + 1]
        if bare is not None and not _bare_literal(text, m, bare):
            continue
        if bare is None and following and (following.isalnum() or following == "_"):
            continue  # Closing quote belongs to the surrounding source code.
        value = double if double is not None else single if single is not None else bare
        if m["name"] == "api_key" and value == "api":
            continue  # Configuration section name.
        if value is not None and not _example_value(value):
            issues.add("literal credential assignment")
            break
    return issues
