"""Persist completed turns in the local SQLite outbox and report queue status."""
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager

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
            CREATE TABLE IF NOT EXISTS turn_revisions (
                session_id TEXT NOT NULL,
                prompt_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                event_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                updated_ns INTEGER NOT NULL,
                PRIMARY KEY (session_id, prompt_id)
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

def _turn_event_id(session_id, prompt_id, revision):
    suffix = "" if revision == 1 else f"/rev/{revision}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"vantage/claude_code/turn/{session_id}/{prompt_id}{suffix}"))

def _turn_fingerprint(facts, tags, classifier_ran, capture_source):
    canonical = json.dumps(
        {
            "capture_source": capture_source,
            "classifier_ran": bool(classifier_ran),
            "facts": facts,
            "tags": tags,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return digest(canonical)

def _payload_fingerprint(raw_payload):
    try:
        payload = json.loads(raw_payload)
        state = json.loads(payload["state"])
    except (TypeError, ValueError, KeyError):
        return None
    git = state.get("git")
    facts = git[-1].get("facts", {}) if isinstance(git, list) and git and isinstance(git[-1], dict) else {}
    tags = state.get("tags") if isinstance(state.get("tags"), dict) else {}
    return _turn_fingerprint(
        facts,
        tags,
        bool(state.get("classifier_ran")),
        payload.get("vantage.capture.source", "Stop"),
    )

def queue_turn(home, token, session_id, prompt_id, observation, tags, *, classifier_ran=False, capture_source="Stop"):
    ended_ns = time.time_ns()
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
    merged_tags = {**git_tags, **classifier_tags, **dict.fromkeys(execution, "true")}
    fingerprint = _turn_fingerprint(facts, merged_tags, classifier_ran, capture_source)
    credential = queue_credential(token, ingest_endpoint())

    def build_payload(event_id, revision):
        state = {
            "ended_ns": ended_ns,
            "git": [{"facts": facts}] if facts else [],
            "tags": merged_tags,
            "tag_sources": dict.fromkeys(execution, "plugin"),
            **execution,
        }
        payload = {
            "agent": "claude_code",
            "event.name": EVENT_NAME,
            "event_id": event_id,
            "session.id": session_id,
            "prompt.id": prompt_id,
            "revision": revision,
            "state": json.dumps(state, separators=(",", ":"), sort_keys=True),
            "vantage.capture.source": capture_source,
            "vantage.plugin.version": plugin_version(),
            "vantage.schema.version": "1",
        }
        if facts.get("branch") and facts.get("repository", "").startswith("github.com/"):
            payload["pending_github_pr"] = True
        return json.dumps(payload, separators=(",", ":"))

    with outbox(home) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT revision, event_id, fingerprint FROM turn_revisions WHERE session_id = ? AND prompt_id = ?",
            (session_id, prompt_id),
        ).fetchone()
        if existing is None:
            event_id = _turn_event_id(session_id, prompt_id, 1)
            legacy = connection.execute(
                "SELECT status, payload FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if legacy is None:
                connection.execute(
                    "INSERT INTO events (event_id, credential, timestamp_ns, payload) VALUES (?, ?, ?, ?)",
                    (event_id, credential, ended_ns, build_payload(event_id, 1)),
                )
                connection.execute(
                    """
                    INSERT INTO turn_revisions (session_id, prompt_id, revision, event_id, fingerprint, updated_ns)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (session_id, prompt_id, 1, event_id, fingerprint, ended_ns),
                )
                return
            legacy_status, legacy_payload = legacy
            if legacy_status != "pending" or not legacy_payload:
                return
            if _payload_fingerprint(legacy_payload) == fingerprint:
                connection.execute(
                    """
                    INSERT INTO turn_revisions (session_id, prompt_id, revision, event_id, fingerprint, updated_ns)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (session_id, prompt_id, 1, event_id, fingerprint, ended_ns),
                )
                return
            with sender_lock(home) as idle:
                if idle:
                    updated = connection.execute(
                        "UPDATE events SET credential = ?, timestamp_ns = ?, payload = ? WHERE event_id = ? AND status = 'pending'",
                        (credential, ended_ns, build_payload(event_id, 1), event_id),
                    ).rowcount
                    if updated == 1:
                        connection.execute(
                            """
                            INSERT INTO turn_revisions (session_id, prompt_id, revision, event_id, fingerprint, updated_ns)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (session_id, prompt_id, 1, event_id, fingerprint, ended_ns),
                        )
                        return
            next_event_id = _turn_event_id(session_id, prompt_id, 2)
            connection.execute(
                "INSERT OR IGNORE INTO events (event_id, credential, timestamp_ns, payload) VALUES (?, ?, ?, ?)",
                (next_event_id, credential, ended_ns, build_payload(next_event_id, 2)),
            )
            connection.execute(
                """
                INSERT INTO turn_revisions (session_id, prompt_id, revision, event_id, fingerprint, updated_ns)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, prompt_id, 2, next_event_id, fingerprint, ended_ns),
            )
            return

        revision, current_event_id, previous_fingerprint = existing
        if previous_fingerprint == fingerprint:
            return
        with sender_lock(home) as idle:
            if idle:
                updated = connection.execute(
                    "UPDATE events SET credential = ?, timestamp_ns = ?, payload = ? WHERE event_id = ? AND status = 'pending'",
                    (credential, ended_ns, build_payload(current_event_id, revision), current_event_id),
                ).rowcount
                if updated == 1:
                    connection.execute(
                        "UPDATE turn_revisions SET fingerprint = ?, updated_ns = ? WHERE session_id = ? AND prompt_id = ?",
                        (fingerprint, ended_ns, session_id, prompt_id),
                    )
                    return
        next_revision = revision + 1
        next_event_id = _turn_event_id(session_id, prompt_id, next_revision)
        connection.execute(
            "INSERT OR IGNORE INTO events (event_id, credential, timestamp_ns, payload) VALUES (?, ?, ?, ?)",
            (next_event_id, credential, ended_ns, build_payload(next_event_id, next_revision)),
        )
        connection.execute(
            """
            UPDATE turn_revisions
            SET revision = ?, event_id = ?, fingerprint = ?, updated_ns = ?
            WHERE session_id = ? AND prompt_id = ?
            """,
            (next_revision, next_event_id, fingerprint, ended_ns, session_id, prompt_id),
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
