import json
import os
import unittest
from email.message import Message
from io import BytesIO
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from . import otel
from .endpoints import DEFAULT_INGEST_ENDPOINT, INGEST_ENDPOINT_ENV
from .runtime import plugin_version

TOKEN = "vntg_ti_test.attribution.signature"

class ExportTest(unittest.TestCase):
    @patch.dict(os.environ, {INGEST_ENDPOINT_ENV: DEFAULT_INGEST_ENDPOINT})
    @patch("src.otel.urllib.request.build_opener")
    def test_export_posts_otlp_json_with_bearer_and_checks_acknowledgment(self, opener):
        payload = json.dumps({"prompt.id": "tu-1", "revision": 1})
        response = MagicMock()
        response.status = 200
        response.headers = Message()
        response.headers["Content-Type"] = "application/json"
        response.read.return_value = b"{}"
        transport = opener.return_value
        transport.open.return_value.__enter__.return_value = response

        otel.export_record(123, payload, TOKEN)
        request = transport.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://ingest.vantage.sh/v1/logs")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("User-agent"), f"vantage-claude-plugin/{plugin_version()}")
        resource = json.loads(request.data)["resourceLogs"][0]
        self.assertIn({"key": "vantage.source", "value": {"stringValue": "claude_code_hook"}}, resource["resource"]["attributes"])
        event = resource["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(event["body"]["stringValue"], "vantage.turn_attribution")
        self.assertIn({"key": "prompt.id", "value": {"stringValue": "tu-1"}}, event["attributes"])
        self.assertIn({"key": "turn.id", "value": {"stringValue": "tu-1"}}, event["attributes"])
        self.assertIn({"key": "revision", "value": {"intValue": "1"}}, event["attributes"])

        response.read.return_value = b'{"partialSuccess":{"rejectedLogRecords":"1"}}'
        with self.assertRaises(otel.ExportRejected):
            otel.export_record(123, payload, TOKEN)
        headers = Message()
        headers["Retry-After"] = "22"
        transport.open.side_effect = HTTPError(DEFAULT_INGEST_ENDPOINT, 503, "retry", headers, BytesIO())
        with self.assertRaises(otel.ExportUnavailable) as error:
            otel.export_record(123, payload, TOKEN)
        self.assertEqual(error.exception.retry_after, 22)
        self.assertEqual(error.exception.http_status, 503)
