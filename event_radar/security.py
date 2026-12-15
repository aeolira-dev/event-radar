"""URL canonicalization, media URL hygiene, and secret-leak prevention guards."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_QUERY_KEYS = frozenset(
    {
        "spm",
        "ref",
        "ref_src",
        "ref_url",
        "from",
        "isappinstalled",
        "fbclid",
        "gclid",
        "yclid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "share_token",
        "share_id",
        "nsukey",
        "wx_header",
        "si",
        "ved",
        "usg",
        "source_id",
        "guccounter",
        "guce_referrer",
        "guce_referrer_sig",
    }
)

TRACKING_QUERY_PREFIXES = ("utm_", "spm_", "fb_", "mc_", "ga_")

SENSITIVE_ENV_EXACT = frozenset(
    {
        "DATA_REPO_TOKEN",
        "AI_JUDGMENT_API_KEY",
        "LLM_PRIORITY_API_KEY",
        "LLM_API_KEY",
        "LLM_FALLBACK_API_KEY",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "WECOM_WEBHOOK_URL",
        "FEISHU_WEBHOOK_URL",
        "FEISHU_WEBHOOK_SECRET",
        "TELEGRAM_BOT_TOKEN",
        "TUSHARE_TOKEN",
        "TUSHARE_RAW_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
    }
)

SENSITIVE_ENV_SUBSTRINGS = ("TOKEN", "SECRET", "API_KEY", "WEBHOOK", "PASSWORD", "PRIVATE_KEY")

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_classic_token", re.compile(r"(?<![A-Za-z0-9_/\-])gh[pousr]_[A-Za-z0-9_]{20,}(?![A-Za-z0-9_\-])")),
    ("github_fine_grained_pat", re.compile(r"(?<![A-Za-z0-9_/\-])github_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9_\-])")),
    (
        "openai_style_api_key",
        re.compile(
            r"(?<![A-Za-z0-9_/\-])sk-(?:(?:proj|live|test|ant|svcacct)-[A-Za-z0-9_\-]{16,}|[A-Za-z][A-Za-z0-9]{1,15}-[A-Za-z0-9_\-]{20,}|[A-Za-z0-9]{16,})(?![A-Za-z0-9_\-])"
        ),
    ),
    ("google_aiza_api_key", re.compile(r"(?<![A-Za-z0-9_/\-])AIza[0-9A-Za-z_\-]{35}(?![A-Za-z0-9_\-])")),
    ("google_aq_api_key", re.compile(r"(?<![A-Za-z0-9_/\-])AQ\.[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9_\-])")),
    ("bearer_credential", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}\b")),
    (
        "wecom_webhook_url",
        re.compile(r"https?://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[A-Za-z0-9\-]{8,}"),
    ),
    (
        "feishu_webhook_url",
        re.compile(r"https?://open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9\-]{8,}"),
    ),
    (
        "telegram_bot_token",
        re.compile(r"\bbot\d{6,}:[A-Za-z0-9_\-]{20,}\b"),
    ),
)


class SecretLeakError(ValueError):
    """Raised when sensitive credentials or webhook URLs are detected in persisted/outgoing data."""


def canonicalize_url(raw_url: str) -> str:
    """Strip tracking parameters and normalize scheme/host/query order for dedup and provenance."""
    cleaned = raw_url.strip()
    if not cleaned:
        return ""

    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return cleaned

    hostname = (parts.hostname or "").lower()
    port = parts.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{hostname}:{port}" if port is not None else hostname

    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    kept_params: list[tuple[str, str]] = []
    for key, val in parse_qsl(parts.query, keep_blank_values=False):
        lower_key = key.lower()
        if lower_key in TRACKING_QUERY_KEYS or lower_key.startswith(TRACKING_QUERY_PREFIXES):
            continue
        kept_params.append((key, val))

    kept_params.sort(key=lambda kv: (kv[0], kv[1]))
    query = urlencode(kept_params, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def sanitize_media_urls(urls: Iterable[str] | None) -> list[str]:
    """Validate and canonicalize media/PDF reference URLs; never allow data URIs or binary blobs."""
    if not urls:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        if not isinstance(raw, str):
            continue
        stripped = raw.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            continue
        canon = canonicalize_url(stripped)
        if canon and canon not in seen:
            seen.add(canon)
            result.append(canon)
    return result


class SecretLeakGuard:
    """Scans text payloads against active secret env values and credential regex patterns."""

    def __init__(
        self,
        extra_secrets: Iterable[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        source_env = os.environ if env is None else env
        self._literal_secrets: list[tuple[str, str]] = []

        for key, value in source_env.items():
            if not value or len(value.strip()) < 8:
                continue
            upper = key.upper()
            if upper in SENSITIVE_ENV_EXACT or any(sub in upper for sub in SENSITIVE_ENV_SUBSTRINGS):
                self._literal_secrets.append((f"env:{key}", value.strip()))

        if extra_secrets:
            for idx, secret in enumerate(extra_secrets):
                if secret and len(secret.strip()) >= 8:
                    self._literal_secrets.append((f"extra_secret_{idx}", secret.strip()))

    def scan(self, text: str) -> list[str]:
        """Return matching rule labels if secrets are found (never returns secret values)."""
        if not text:
            return []
        findings: list[str] = []
        for label, literal in self._literal_secrets:
            if literal in text:
                findings.append(label)
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                findings.append(label)
        return findings

    def assert_clean(self, text: str, context: str = "payload") -> None:
        """Raise SecretLeakError if any credential pattern or secret env value is present."""
        findings = self.scan(text)
        if findings:
            joined = ", ".join(sorted(set(findings)))
            raise SecretLeakError(
                f"Blocked potential secret leak in {context} (matched: {joined})"
            )

    def redact(self, text: str) -> str:
        """Redact any matched secret literals or patterns in-place."""
        if not text:
            return text
        redacted = text
        for _label, literal in self._literal_secrets:
            if literal in redacted:
                redacted = redacted.replace(literal, "[REDACTED]")
        for _label, pattern in SECRET_PATTERNS:
            redacted = pattern.sub("[REDACTED]", redacted)
        return redacted
