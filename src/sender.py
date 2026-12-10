"""Drain queued attribution records with GitHub PR enrichment and retries."""
import json
import time

from .diagnostics import report_error
from .endpoints import ingest_endpoint, ingest_token
from .git import github_pr_tags
from .otel import ExportRejected, ExportUnavailable, export
from .outbox import outbox, queue_credential, sender_lock
from .runtime import RECEIPT_LIFETIME_SECONDS

BATCH_SIZE = 32

def resolve_github_prs(connection, rows):
    lookups = {}
    updates = []
    for index, (event_id, timestamp, data) in enumerate(rows):
        payload = json.loads(data)
        if not payload.pop("pending_github_pr", False):
            continue
        state = json.loads(payload["state"])
        facts = state["git"][-1]["facts"]
        key = (facts["repository"], facts["branch"], facts.get("head"))
        if key not in lookups:
            lookups[key] = github_pr_tags(*key)
        github_tags = lookups[key]
        classifier_tags = state["tags"]
        if not any(
            name in classifier_tags and classifier_tags[name] != github_tags.get(name)
            for name in ("pull_request_id", "pull_request_url", "pull_request_provider")
        ):
            state["tags"] = {**github_tags, **classifier_tags}
        payload["state"] = json.dumps(state, separators=(",", ":"), sort_keys=True)
        data = json.dumps(payload, separators=(",", ":"))
        rows[index] = (event_id, timestamp, data)
        updates.append((data, event_id))
    if updates:
        with connection:
            connection.executemany("UPDATE events SET payload = ? WHERE event_id = ?", updates)

def flush(home):
    token = ingest_token()
    if not token:
        return 0
    credential = queue_credential(token, ingest_endpoint())
    with sender_lock(home) as acquired:
        if not acquired:
            return 0
        with outbox(home) as connection:
            retry = connection.execute(
                "SELECT failures, retry_at FROM retries WHERE credential = ?", (credential,)
            ).fetchone()
            failures, retry_at = retry or (0, 0)
            if retry_at > time.time():
                return 0
            rows = connection.execute(
                """
                SELECT event_id, timestamp_ns, payload FROM events
                WHERE credential = ? AND status = 'pending'
                ORDER BY timestamp_ns, event_id LIMIT ?
                """,
                (credential, BATCH_SIZE),
            ).fetchall()
            if not rows:
                return 0
            resolve_github_prs(connection, rows)
            try:
                export(rows, token)
            except ExportUnavailable as error:
                wait = max(error.retry_after, min(300, 5 * 2 ** min(failures, 6)))
                connection.execute(
                    "INSERT OR REPLACE INTO retries VALUES (?, ?, ?)",
                    (credential, failures + 1, time.time() + wait),
                )
                error_code, http_status = "ingest_unavailable", error.http_status
            except ExportRejected as error:
                connection.executemany(
                    "UPDATE events SET status = 'rejected' WHERE event_id = ?",
                    [(event_id,) for event_id, _, _ in rows],
                )
                connection.execute("DELETE FROM retries WHERE credential = ?", (credential,))
                error_code, http_status = "ingest_rejected", error.http_status
            else:
                connection.executemany(
                    "UPDATE events SET status = 'sent', payload = NULL WHERE event_id = ?",
                    [(event_id,) for event_id, _, _ in rows],
                )
                connection.execute("DELETE FROM retries WHERE credential = ?", (credential,))
                connection.execute(
                    "DELETE FROM events WHERE status = 'sent' AND timestamp_ns < ?",
                    (time.time_ns() - RECEIPT_LIFETIME_SECONDS * 1_000_000_000,),
                )
                return len(rows)

    report_error(home, error_code, "attribution_sender", http_status=http_status)
    return 0
