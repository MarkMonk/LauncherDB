"""Keep keys and tokens out of logs and stored errors.

An HTTP error's message includes the full request URL, and the Steam API takes its key in the
URL: on 15 Dec 2026 a Steam 502 put the key into scan_runs.error, the log and the owner status
page. Everything logged goes through RedactingFormatter, and run errors go through redact()
before they are stored. Two layers: the values of the secret environment variables are replaced
wherever they appear, and anything shaped like key=..., token=... or "Bearer ..." is masked.
"""
from __future__ import annotations

import logging
import os
import re

SECRET_ENV = ("STEAM_API_KEY", "IPINFO_TOKEN", "BM_TOKEN", "API_OWNER_KEY", "POSTGRES_PASSWORD",
              "CLOUDFLARE_TUNNEL_TOKEN", "TUNNEL_TOKEN", "OFFSITE_ACCESS_KEY_ID", "OFFSITE_SECRET_ACCESS_KEY")
MASK = "***"
_PARAM = re.compile(r"((?:api_?key|key|access_token|token|password|secret)=)[^&\s'\"<>]+", re.IGNORECASE)
_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)


def _secrets() -> list[str]:
    vals = [os.environ.get(n, "") for n in SECRET_ENV]
    return sorted({v for v in vals if len(v) >= 8}, key=len, reverse=True)


def redact(text: str | None) -> str | None:
    if not text:
        return text
    for v in _secrets():
        text = text.replace(v, MASK)
    text = _PARAM.sub(lambda m: m.group(1) + MASK, text)
    return _BEARER.sub(lambda m: m.group(1) + MASK, text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(level) -> None:
    """logging.basicConfig with the redacting formatter."""
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    fmt = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for h in logging.getLogger().handlers:
        h.setFormatter(fmt)
