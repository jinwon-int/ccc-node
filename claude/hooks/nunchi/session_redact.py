"""Credential redaction for the session-log index (ccc-node#3039).

``CREDENTIAL_PATTERNS`` below is a **verbatim copy** of the canonical set in
``bridge/utils/redaction.py`` (#645). Hooks install separately from the
bridge, so the set is duplicated rather than imported, the same way jev
vendors its masker (``claude/hooks/jev/jevlib/redact.py``).
``sessions-index.test.sh`` fails if the two sets differ in pattern text or
flags, so the copies cannot drift silently.

``EXTRA_PATTERNS`` are transcript-specific additions. They are kept apart so
the parity check stays exact:

* environment-style assignments whose *name* carries a secret word
  (``MEMO_PASSWORD=…``, ``GH_TOKEN: …``). The canonical ``password[:=]``
  rule needs a word boundary before the keyword, so an underscore-joined
  name slips past it, and ``env``/``printenv``/``cat .env`` output is exactly
  that shape.
* ``user:password@host`` credentials embedded in URLs.
"""
import re

REDACTION_MARKER = "[REDACTED_CREDENTIAL]"

CREDENTIAL_PATTERNS = (
    re.compile(
        r"(?:\bauthorization\s*:\s*)?\bbearer\s+[A-Za-z0-9._~+/=-]{16,}",
        re.IGNORECASE,
    ),
    # Bare JWT / JWS compact serialization. The bearer pattern above only
    # fires when the literal "bearer" (or an Authorization header) precedes
    # the token, so a raw `eyJ...` copied out of a log, an env dump, or an
    # error body reached the transcript unredacted. Anchored on the base64url
    # encoding of `{"` that every JOSE header starts with, and requires all
    # three dot-separated segments so ordinary dotted words cannot match.
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"\b[0-9]{6,12}:[A-Za-z0-9_-]{20,}\b"),  # telegram bot token
    re.compile(r"\bgh(?:p|o|u|s|r)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    # AWS access-key ids. AKIA is the long-lived shape; ASIA is an STS
    # temporary credential, which is just as sensitive while it lives and was
    # not covered.
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    # Slack bot/user/app/refresh tokens (xoxb-, xoxp-, xoxa-, xoxe-, xoxr-,
    # xoxs-) and the webhook URLs that carry an equivalent send capability.
    re.compile(r"\bxox[abeprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/+_-]{10,}"),
    # Google API keys — a fixed 39-character AIza… shape.
    re.compile(r"\bAIza[A-Za-z0-9_-]{35}\b"),
    # OAuth authorization code + state pasted for a CLI login (`code#state`).
    # On 2026-10-15 four such login codes were found in plaintext in session
    # transcripts and a bridge inbox (Wiki DOC-3956) because no pattern here
    # matched them. The code side must mix upper case, lower case and digits,
    # so fragment links (`…/issues/1#issuecomment-…`) and lowercase anchors
    # (`heading-name#other-heading`) are left alone. Every repetition is
    # bounded: with open-ended runs, a long `-`-separated blob (many word
    # boundaries, no `#`) made this pattern quadratic — 80 KB took ~6 s.
    re.compile(
        r"\b(?=[A-Za-z0-9_-]{0,255}[A-Z])(?=[A-Za-z0-9_-]{0,255}[a-z])"
        r"(?=[A-Za-z0-9_-]{0,255}[0-9])"
        r"[A-Za-z0-9_-]{30,256}#[A-Za-z0-9_-]{20,256}"
    ),
    re.compile(
        r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
        r"secret|password)\s*[:=]\s*[^\s,;]{12,}",
        re.IGNORECASE,
    ),
    re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----.*?"
        r"(?:-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\Z)",
        re.IGNORECASE | re.DOTALL,
    ),
)

# Name-keeping rules: the variable name / URL user stay searchable, only the
# value is replaced (group 1 is kept).
_ENV_ASSIGN = re.compile(
    r"(\b[A-Za-z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|"
    r"ACCESS_?KEY|CLIENT_?SECRET|AUTH)[A-Za-z0-9_]*\s*[:=]\s*['\"]?)"
    r"[^\s'\",;]{8,}",
    re.IGNORECASE,
)
_URL_USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^\s/:@]{1,64}:)[^\s/@]{6,}@")
EXTRA_PATTERNS = (_ENV_ASSIGN, _URL_USERINFO)


def redact(value):
    """Replace credential-like spans with ``REDACTION_MARKER``; never raises."""
    if not isinstance(value, str) or not value:
        return value
    out = value
    for pattern in CREDENTIAL_PATTERNS:
        out = pattern.sub(REDACTION_MARKER, out)
    out = _ENV_ASSIGN.sub(lambda m: m.group(1) + REDACTION_MARKER, out)
    out = _URL_USERINFO.sub(lambda m: m.group(1) + REDACTION_MARKER + "@", out)
    return out


# Numbers that identify a person: mobile phone, resident registration, card.
# They are masked in what leaves a store (an excerpt handed to a model or
# printed), not in the store: a better search surfaces them more often, and an
# answer once quoted a phone number out of an old conversation (#3294). Each
# rule needs a prefix, a hyphen or full grouping, so comment ids, run ids and
# epoch times pass.
PERSONAL_MARKER = "[REDACTED_PERSONAL_NUMBER]"
PERSONAL_PATTERNS = (
    re.compile(r"(?<![\d.\-])(?:\+82[-. ]?0?|0)1[016789][-. ]?\d{3,4}[-. ]?\d{4}(?![\d\-])"),
    re.compile(r"(?<!\d)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])-[1-8]\d{6}(?!\d)"),
    re.compile(r"(?<![\d\-])\d{4}[- ]\d{4}[- ]\d{4}[- ]\d{4}(?![\d\-])"),
)


def mask_personal(value):
    """Replace personal numbers with ``PERSONAL_MARKER``; never raises."""
    if not isinstance(value, str) or not value:
        return value
    for pattern in PERSONAL_PATTERNS:
        value = pattern.sub(PERSONAL_MARKER, value)
    return value


def contains_credential(value):
    return isinstance(value, str) and any(
        p.search(value) for p in CREDENTIAL_PATTERNS + EXTRA_PATTERNS)
