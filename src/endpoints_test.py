import os
import unittest
from unittest.mock import patch

from .endpoints import (
    DEFAULT_INGEST_ENDPOINT,
    INGEST_ENDPOINT_ENV,
    INGEST_TOKEN_ENV,
    ingest_endpoint,
    ingest_token,
)
from .runtime import SetupError

TOKEN = "vntg_ti_test.attribution.signature"

class EndpointTest(unittest.TestCase):
    def test_only_uses_managed_ingest_token(self):
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_LOGS_HEADERS": f"Authorization=Bearer {TOKEN}"}, clear=True):
            self.assertIsNone(ingest_token())
            os.environ[INGEST_TOKEN_ENV] = TOKEN
            self.assertEqual(ingest_token(), TOKEN)

    def test_managed_endpoints_require_https_or_loopback(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ingest_endpoint(), DEFAULT_INGEST_ENDPOINT)
        for value in ("http://ingest.example.com", "https://", "https://user@ingest.example.com"):
            with self.subTest(value=value), patch.dict(os.environ, {INGEST_ENDPOINT_ENV: value}), self.assertRaisesRegex(
                SetupError, INGEST_ENDPOINT_ENV
            ):
                ingest_endpoint()
        with patch.dict(os.environ, {INGEST_ENDPOINT_ENV: "http://127.0.0.1:9876"}):
            self.assertEqual(ingest_endpoint(), "http://127.0.0.1:9876/v1/logs")
