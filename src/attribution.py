"""Persist local turn state and validate turn attribution tags."""
import json
import re
import sqlite3
import time
from contextlib import contextmanager

from .runtime import RECEIPT_LIFETIME_SECONDS, SetupError, private_dir

REFERENCE = re.compile(r"[A-Za-z0-9._-]{1,128}", re.ASCII)
TAG_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,63}", re.ASCII)
MAX_TAG_COUNT = 32
MAX_TAG_VALUE_LENGTH = 512

TURNS_LOCK_TIMEOUT_SECONDS = 3

@contextmanager
def connect(home):
    path = private_dir(home) / "turns.sqlite3"
    if path.is_symlink():
        raise SetupError("The Vantage attribution database must be a regular file.")
    # Keep the original column name so existing databases can store the Claude prompt ID.
    connection = sqlite3.connect(str(path), timeout=TURNS_LOCK_TIMEOUT_SECONDS)
    try:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS turns (
                session_id TEXT PRIMARY KEY,
                turn_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                classifier TEXT NOT NULL,
                observation TEXT NOT NULL,
                tags TEXT
            );
            CREATE TABLE IF NOT EXISTS previous_turns (
                session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                observation TEXT NOT NULL,
                tags TEXT,
                superseded_at INTEGER NOT NULL,
                PRIMARY KEY (session_id, turn_id)
            );
        """)
        if connection.execute("PRAGMA user_version").fetchone()[0] < 1:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute("PRAGMA user_version").fetchone()[0] < 1:
                    connection.execute("ALTER TABLE turns ADD COLUMN classifier_ran INTEGER NOT NULL DEFAULT 0")
                    connection.execute("ALTER TABLE previous_turns ADD COLUMN classifier_ran INTEGER NOT NULL DEFAULT 0")
                    connection.execute("PRAGMA user_version = 1")
        with connection:
            yield connection
    finally:
        connection.close()

def record_turn(home, session_id, prompt_id, scope, observation, classifier):
    with connect(home) as connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = connection.execute(
            "SELECT tags FROM turns WHERE session_id = ? AND scope = ? AND classifier = ?",
            (session_id, scope, classifier),
        ).fetchone()
        inherited = previous[0] if previous else None
        # Preserve the previous turn if its Stop arrives after another prompt.
        now = int(time.time())
        connection.execute("DELETE FROM previous_turns WHERE superseded_at < ?", (now - RECEIPT_LIFETIME_SECONDS,))
        connection.execute(
            """
            INSERT OR REPLACE INTO previous_turns
                (session_id, turn_id, observation, tags, superseded_at, classifier_ran)
            SELECT session_id, turn_id, observation, tags, ?, classifier_ran FROM turns
            WHERE session_id = ? AND turn_id != ?
            """,
            (now, session_id, prompt_id),
        )
        connection.execute(
            """
            INSERT INTO turns (session_id, turn_id, scope, classifier, observation, tags, classifier_ran)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                turn_id = excluded.turn_id,
                scope = excluded.scope,
                classifier = excluded.classifier,
                observation = excluded.observation,
                tags = excluded.tags,
                classifier_ran = CASE
                    WHEN turns.turn_id = excluded.turn_id THEN turns.classifier_ran
                    ELSE excluded.classifier_ran
                END
            """,
            (session_id, prompt_id, scope, classifier, json.dumps(observation), inherited, inherited is not None),
        )
    return inherited

def set_turn_attribution(home, session_id, prompt_id, tags):
    if not isinstance(session_id, str) or not REFERENCE.fullmatch(session_id):
        raise SetupError("Use the session ID from the current Vantage hook context.")
    if not isinstance(prompt_id, str) or not REFERENCE.fullmatch(prompt_id):
        raise SetupError("Use the prompt ID from the current Vantage hook context.")
    if not isinstance(tags, dict) or len(tags) > MAX_TAG_COUNT:
        raise SetupError(f"Provide a tags object with up to {MAX_TAG_COUNT} entries.")
    for key, value in tags.items():
        if not isinstance(key, str) or not TAG_KEY.fullmatch(key):
            raise SetupError("A tag key must begin with a lowercase letter.")
        if (
            not isinstance(value, str) or not 1 <= len(value) <= MAX_TAG_VALUE_LENGTH
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise SetupError("Use a short, single-line string for each tag value.")
    with connect(home) as connection:
        # A classifier refresh affects subsequent turns. The current turn's
        # session and prompt IDs determine whether its attribution can be saved.
        updated = connection.execute(
            "UPDATE turns SET tags = ?, classifier_ran = 1 WHERE session_id = ? AND turn_id = ? AND classifier != ''",
            (json.dumps(tags, sort_keys=True), session_id, prompt_id),
        ).rowcount
    if updated != 1:
        raise SetupError("This reference is no longer current or has no classifier. Use the latest Vantage hook context.")

def load_turn(home, session_id, prompt_id):
    if not (home / "vantage" / "turns.sqlite3").is_file():
        return None
    with connect(home) as connection:
        return connection.execute(
            """
            SELECT observation, tags, classifier_ran, 1 FROM turns WHERE session_id = ? AND turn_id = ?
            UNION ALL
            SELECT observation, tags, classifier_ran, 0 FROM previous_turns WHERE session_id = ? AND turn_id = ?
            LIMIT 1
            """,
            (session_id, prompt_id, session_id, prompt_id),
        ).fetchone()

def load_active_turn(home, session_id):
    if not (home / "vantage" / "turns.sqlite3").is_file():
        return None
    with connect(home) as connection:
        return connection.execute(
            "SELECT turn_id, observation, tags, classifier_ran, 1 FROM turns WHERE session_id = ?",
            (session_id,),
        ).fetchone()

def delete_previous_turn(home, session_id, prompt_id):
    with connect(home) as connection:
        connection.execute(
            "DELETE FROM previous_turns WHERE session_id = ? AND turn_id = ?", (session_id, prompt_id)
        )
