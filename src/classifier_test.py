import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import patch

import pytest

from .classifier import VantageHTTPError, classifier_state, get_json, refresh_classifier
from .endpoints import (
    CLASSIFIER_ENDPOINT_ENV,
    DEFAULT_CLASSIFIER_ENDPOINT,
)
from .runtime import SetupError


def test_classifier_is_unavailable_on_missing_token_invalid_token_and_fetch_failure(tmp_path, monkeypatch):
    monkeypatch.delenv("VANTAGE_CLAUDE_INGEST_TOKEN", raising=False)
    monkeypatch.delenv("VANTAGE_CLASSIFIER_TOKEN", raising=False)
    monkeypatch.delenv(CLASSIFIER_ENDPOINT_ENV, raising=False)
    assert classifier_state(tmp_path) is None
    monkeypatch.setenv("VANTAGE_CLASSIFIER_TOKEN", "invalid")
    with patch("src.classifier.get_json", return_value={"classifier_markdown": "# Classifier"}) as fetch:
        refresh_classifier(tmp_path)
        fetch.assert_not_called()
        assert classifier_state(tmp_path) is None

        staging = "https://api.staging.vantage.sh/plugins/classifier"
        token = "vntg_cr_example.test.signature"
        monkeypatch.setenv("VANTAGE_CLASSIFIER_TOKEN", token)
        monkeypatch.setenv(CLASSIFIER_ENDPOINT_ENV, staging)
        refresh_classifier(tmp_path)
        fetch.assert_called_once_with(staging, token)
        assert classifier_state(tmp_path)["markdown"] == "# Classifier"
        with patch.dict(os.environ, {CLASSIFIER_ENDPOINT_ENV: DEFAULT_CLASSIFIER_ENDPOINT}):
            assert classifier_state(tmp_path) is None

        fetch.side_effect = VantageHTTPError(401)
        refresh_classifier(tmp_path)
        assert classifier_state(tmp_path) is None

def test_concurrent_endpoints_keep_separate_classifier_caches(tmp_path, monkeypatch):
    staging = "https://api.staging.vantage.sh/plugins/classifier"
    token = "vntg_cr_example.test.signature"
    monkeypatch.setenv("VANTAGE_CLASSIFIER_TOKEN", token)

    monkeypatch.setenv(CLASSIFIER_ENDPOINT_ENV, DEFAULT_CLASSIFIER_ENDPOINT)
    with patch("src.classifier.get_json", return_value={"classifier_markdown": "# Production"}):
        refresh_classifier(tmp_path)

    monkeypatch.setenv(CLASSIFIER_ENDPOINT_ENV, staging)
    with patch("src.classifier.get_json", return_value={"classifier_markdown": "# Staging"}):
        refresh_classifier(tmp_path)
    assert classifier_state(tmp_path)["markdown"] == "# Staging"

    with patch("src.classifier.get_json", side_effect=VantageHTTPError(503)):
        refresh_classifier(tmp_path)
    assert classifier_state(tmp_path) is None

    monkeypatch.setenv(CLASSIFIER_ENDPOINT_ENV, DEFAULT_CLASSIFIER_ENDPOINT)
    assert classifier_state(tmp_path)["markdown"] == "# Production"

def test_classifier_transport_rejects_redirects_http_errors_and_oversize_responses():
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/redirect-target")
            elif self.path == "/oversize":
                self.send_response(200)
            else:
                self.send_response(401)
            self.end_headers()
            if self.path == "/oversize":
                self.wfile.write(b" " * (256 * 1024) + b"{}")

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            for path, expected_code in (("/redirect", 302), ("/unauthorized", 401)):
                with pytest.raises(VantageHTTPError) as error:
                    get_json(url + path, "fixture")
                assert error.value.code == expected_code
            with pytest.raises(SetupError, match="too large"):
                get_json(url + "/oversize", "fixture")
        finally:
            server.shutdown()
            thread.join()
    assert paths == ["/redirect", "/unauthorized", "/oversize"]
