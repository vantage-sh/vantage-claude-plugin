"""Encode attribution records and interpret OTLP/HTTP delivery acknowledgments."""
import http.client
import json
import urllib.error
import urllib.request

from .endpoints import NoRedirect, ingest_endpoint
from .runtime import plugin_version

DEFAULT_EVENT_NAME = "vantage.turn_attribution"
SERVICE_NAME = "vantage-agent-hook"

EXPORT_TIMEOUT_SECONDS = 4
MAX_RESPONSE_BYTES = 16 * 1024
TRANSPORT_ERRORS = (OSError, http.client.HTTPException, ValueError)

class ExportRejected(Exception):
    def __init__(self, http_status=None):
        self.http_status = http_status

class ExportUnavailable(Exception):
    def __init__(self, retry_after=0, http_status=None):
        self.retry_after = retry_after
        self.http_status = http_status

def encode_otlp_attribute(key, value):
    encoded = {"intValue": str(value)} if type(value) is int else {"stringValue": value}
    return {"key": key, "value": encoded}

def encode_log(timestamp_ns, payload):
    fields = json.loads(payload)
    # Older queued records have only the native Claude prompt ID.
    if "prompt.id" in fields:
        fields.setdefault("turn.id", fields["prompt.id"])
    event_name = fields.get("event.name") or DEFAULT_EVENT_NAME
    record = {
        "timeUnixNano": str(timestamp_ns),
        "body": {"stringValue": event_name},
        "attributes": [encode_otlp_attribute(key, value) for key, value in fields.items()],
    }
    return json.dumps({
        "resourceLogs": [{
            "resource": {
                "attributes": [
                    encode_otlp_attribute("service.name", SERVICE_NAME),
                    encode_otlp_attribute("vantage.source", "claude_code_hook"),
                ]
            },
            "scopeLogs": [{"scope": {"name": SERVICE_NAME}, "logRecords": [record]}],
        }]
    }, separators=(",", ":")).encode()

def export_record(timestamp_ns, payload, token):
    request = urllib.request.Request(
        ingest_endpoint(),
        data=encode_log(timestamp_ns, payload),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"vantage-claude-plugin/{plugin_version()}",
        },
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=EXPORT_TIMEOUT_SECONDS) as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ExportUnavailable(http_status=response.status)
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        retry_after = error.headers.get("Retry-After", "")
        code = error.code
        if error.fp is not None:
            error.close()
        if code in (400, 413):
            raise ExportRejected(http_status=code) from None
        if retry_after.isascii() and retry_after.isdigit() and len(retry_after) <= 7:
            raise ExportUnavailable(int(retry_after), http_status=code) from None
        raise ExportUnavailable(http_status=code) from None
    except TRANSPORT_ERRORS as error:
        raise ExportUnavailable() from error
    if len(body) > MAX_RESPONSE_BYTES:
        raise ExportUnavailable()
    try:
        result = json.loads(body)
    except ValueError as error:
        raise ExportUnavailable() from error
    if not isinstance(result, dict) or result.keys() - {"partialSuccess"}:
        raise ExportUnavailable()
    partial = result.get("partialSuccess", {})
    if not isinstance(partial, dict):
        raise ExportUnavailable()
    rejected = partial.get("rejectedLogRecords", 0)
    if isinstance(rejected, str) and rejected.isascii() and rejected.isdigit() and len(rejected) <= 20:
        rejected = int(rejected)
    if type(rejected) is not int or rejected < 0:
        raise ExportUnavailable()
    if rejected:
        raise ExportRejected()
