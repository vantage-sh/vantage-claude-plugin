"""Persist completed turns in the local SQLite outbox and report queue status."""
from contextlib import contextmanager
import json
import os
import sqlite3
import time
import uuid

from .endpoints import DEFAULT_INGEST_ENDPOINT, ingest_endpoint, ingest_token
from .runtime import SetupError, digest, plugin_version, private_dir, start_background

EVENT_NAME = "vantage.turn_attribution"
OUTBOX_LOCK_TIMEOUT_SECONDS = 2

def queue_credential(token, destination):
    # Keep production entries made by older plugin versions drainable.
    return digest(token if destination == DEFAULT_INGEST_ENDPOINT else destination + "\0" + token)

def database_path(home, name):
    path = private_dir(home) / name
    if path.is_symlink():
        raise SetupError("Vantage sender state must use a regular file.")
    return path

@contextmanager
def outbox(home):
    connection = sqlite3.connect(str(database_path(home, "attribution-outbox.sqlite3")), timeout=OUTBOX_LOCK_TIMEOUT_SECONDS)
    try:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                credential TEXT NOT NULL,
                timestamp_ns INTEGER NOT NULL,
                payload TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE INDEX IF NOT EXISTS pending_events
                ON events (credential, timestamp_ns) WHERE status = 'pending';
            CREATE TABLE IF NOT EXISTS retries (
                credential TEXT PRIMARY KEY,
                failures INTEGER NOT NULL,
                retry_at REAL NOT NULL
            );
        """)
        with connection:
            yield connection
    finally:
        connection.close()

@contextmanager
def sender_lock(home):
    connection = sqlite3.connect(str(database_path(home, "attribution-sender.sqlite3")), timeout=0)
    try:
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if "database is locked" not in str(error):
                raise
            yield False
        else:
            yield True
    finally:
        connection.close()

def queue_turn(home, token, session_id, prompt_id, observation, tags, *, classifier_ran=False):
    ended_ns = time.time_ns()
    event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"vantage/claude_code/turn/{session_id}/{prompt_id}"))
    facts = {
        key: observation[key]
        for key in ("repository", "branch", "default_ref", "ticket")
        if isinstance(observation.get(key), str)
    }
    commit = observation.get("commit")
    if isinstance(commit, str):
        facts["head"] = commit
    git_tags = {"ticket_id": facts["ticket"]} if facts.get("ticket") else {}
    classifier_tags = {name: value for name, value in tags.items() if name not in ("hooks_ran", "classifier_ran")}
    execution = {"hooks_ran": True}
    if classifier_ran:
        execution["classifier_ran"] = True
    state = {
        "ended_ns": ended_ns,
        "git": [{"facts": facts}] if facts else [],
        "tags": {**git_tags, **classifier_tags, **dict.fromkeys(execution, "true")},
        "tag_sources": dict.fromkeys(execution, "plugin"),
        **execution,
    }
    payload = {
        "agent": "claude_code",
        "event.name": EVENT_NAME,
        "event_id": event_id,
        "session.id": session_id,
        "prompt.id": prompt_id,
        "revision": 1,
        "state": json.dumps(state, separators=(",", ":"), sort_keys=True),
        "vantage.capture.source": "Stop",
        "vantage.plugin.version": plugin_version(),
        "vantage.schema.version": "1",
    }
    if facts.get("branch") and facts.get("repository", "").startswith("github.com/"):
        payload["pending_github_pr"] = True
    with outbox(home) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO events (event_id, credential, timestamp_ns, payload) VALUES (?, ?, ?, ?)",
            (event_id, queue_credential(token, ingest_endpoint()), ended_ns, json.dumps(payload, separators=(",", ":"))),
        )

def queue_status(home):
    if not (home / "vantage" / "attribution-outbox.sqlite3").is_file():
        return {"pending": 0, "rejected": 0}
    with outbox(home) as connection:
        counts = dict(connection.execute(
            "SELECT status, COUNT(*) FROM events WHERE status IN ('pending', 'rejected') GROUP BY status"
        ))
    return {"pending": counts.get("pending", 0), "rejected": counts.get("rejected", 0)}

def start_sender(home):
    if not (home / "vantage" / "attribution-outbox.sqlite3").is_file():
        return
    if not ingest_token():
        return
    start_background(
        "src",
        "flush-attribution",
        env={**os.environ, "CLAUDE_CONFIG_DIR": str(home)},
    )
