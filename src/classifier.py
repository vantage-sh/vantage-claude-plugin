"""Fetch and cache the classifier document used to tag turns."""
from contextlib import contextmanager
import http.client
import json
import sqlite3
import urllib.error
import urllib.request

from .diagnostics import report_error
from .endpoints import CLASSIFIER_TOKEN_PREFIX, NoRedirect, classifier_endpoint, classifier_token, is_valid_token
from .runtime import SetupError, digest, private_dir, read_json, write_json, write_private_text

HTTP_TIMEOUT_SECONDS = 4
SETTINGS_LOCK_TIMEOUT_SECONDS = 2
MAX_DOCUMENT_BYTES = 256 * 1024

class VantageHTTPError(SetupError):
    def __init__(self, code):
        self.code = code
        super().__init__(f"Vantage returned HTTP {code}.")

@contextmanager
def settings_lock(home):
    path = private_dir(home) / "settings-lock.sqlite3"
    if path.is_symlink():
        raise SetupError("The Vantage settings lock must be a regular file.")
    connection = sqlite3.connect(str(path), timeout=SETTINGS_LOCK_TIMEOUT_SECONDS)
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            yield
    finally:
        connection.close()

def get_json(url, token):
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            body = response.read(MAX_DOCUMENT_BYTES + 1)
        if len(body) > MAX_DOCUMENT_BYTES:
            raise SetupError("Vantage returned a response that was too large.")
        result = json.loads(body)
    except urllib.error.HTTPError as error:
        if error.fp is not None:
            error.close()
        raise VantageHTTPError(error.code) from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise SetupError("Could not read the Vantage response.") from error
    if not isinstance(result, dict):
        raise SetupError("Vantage returned an unexpected response.")
    return result

def classifier_identity(token, destination):
    return digest(destination + "\0" + token)

def classifier_cache_path(home, identity):
    return home / "vantage" / f"classifier-{identity}.json"

def classifier_revision(state):
    return digest(state["credential"] + "\0" + state["markdown"])

def classifier_snapshot_path(home, state):
    markdown = state["markdown"]
    path = private_dir(home) / f"classifier-{digest(markdown)}.md"
    if not path.is_file():
        write_private_text(path, markdown)
    return path

def classifier_state(home):
    token = classifier_token()
    if is_valid_token(token, CLASSIFIER_TOKEN_PREFIX):
        try:
            identity = classifier_identity(token, classifier_endpoint())
            cache = read_json(classifier_cache_path(home, identity))
            markdown = cache.get("markdown")
            if cache.get("credential") == identity and isinstance(markdown, str) and markdown.strip():
                return cache
        except (SetupError, OSError):
            pass
    return None

def refresh_classifier(home):
    token = classifier_token()
    if not is_valid_token(token, CLASSIFIER_TOKEN_PREFIX):
        return
    cache = None
    try:
        destination = classifier_endpoint()
        identity = classifier_identity(token, destination)
        cache = private_dir(home) / f"classifier-{identity}.json"
        markdown = get_json(destination, token).get("classifier_markdown")
        if not isinstance(markdown, str) or not markdown.strip():
            raise SetupError("Vantage returned an empty classifier document.")
    except (SetupError, OSError) as error:
        if cache is not None:
            cache.unlink(missing_ok=True)
        report_error(
            home,
            "classifier_fetch_failed",
            "configuration",
            hook="SessionStart",
            http_status=error.code if isinstance(error, VantageHTTPError) else None,
        )
        return
    write_json(cache, {"credential": identity, "markdown": markdown})
