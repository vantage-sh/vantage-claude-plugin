"""Vantage endpoints, credentials and redirect policy."""
import os
import re
import urllib.request
from urllib.parse import urlsplit, urlunsplit

from .runtime import SetupError

DEFAULT_INGEST_ENDPOINT = "https://ingest.vantage.sh/v1/logs"
DEFAULT_CLASSIFIER_ENDPOINT = "https://api.vantage.sh/plugins/realtime_ai_classifier"
INGEST_ENDPOINT_ENV = "VANTAGE_CLAUDE_INGEST_ENDPOINT"
INGEST_TOKEN_ENV = "VANTAGE_CLAUDE_INGEST_TOKEN"
INGEST_TOKEN_PREFIX = "vntg_ti_"
CLASSIFIER_ENDPOINT_ENV = "VANTAGE_CLASSIFIER_ENDPOINT"
CLASSIFIER_TOKEN_ENV = "VANTAGE_CLASSIFIER_TOKEN"
CLASSIFIER_TOKEN_PREFIX = "vntg_cr_"

SAFE_TOKEN = re.compile(r"[A-Za-z0-9._-]{16,2048}", re.ASCII)

def is_valid_token(token, prefix):
    return isinstance(token, str) and token.startswith(prefix) and SAFE_TOKEN.fullmatch(token) is not None

def resolve_endpoint(variable, default):
    value = os.environ.get(variable, default)
    try:
        if any(character.isspace() for character in value) or "\\" in value:
            raise ValueError
        parsed = urlsplit(value)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.fragment:
            raise ValueError
        if parsed.port == 0:
            raise ValueError
        if parsed.scheme == "https" or (
            parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            return value
    except ValueError:
        pass
    raise SetupError(f"{variable} must be an HTTPS or loopback HTTP URL without user credentials.")

def ingest_endpoint():
    url = urlsplit(resolve_endpoint(INGEST_ENDPOINT_ENV, DEFAULT_INGEST_ENDPOINT))
    if url.path in ("", "/"):
        url = url._replace(path="/v1/logs")
    return urlunsplit(url)

def classifier_endpoint():
    return resolve_endpoint(CLASSIFIER_ENDPOINT_ENV, DEFAULT_CLASSIFIER_ENDPOINT)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None

def ingest_token():
    token = os.environ.get(INGEST_TOKEN_ENV)
    return token if is_valid_token(token, INGEST_TOKEN_PREFIX) else None

def classifier_token():
    return os.environ.get(CLASSIFIER_TOKEN_ENV, "").strip()
