"""Drain queued attribution records with GitHub PR enrichment and retries."""
import json
import time

from .diagnostics import report_error
from .endpoints import ingest_endpoint, ingest_token
from .git import github_pr_tags
from .otel import ExportRejected, ExportUnavailable, export_record
from .outbox import outbox, queue_credential, sender_lock
from .runtime import RECEIPT_LIFETIME_SECONDS

BATCH_SIZE = 32

def resolve_github_prs(connection, rows):
    lookups = {}
    updates = []
    for index, (event_id, timestamp, data) in enumerate(rows):
        payload = json.loads(data)
        if not payload.get("pending_github_pr", False):
            continue
        state = json.loads(payload["state"])
        facts = state["git"][-1]["facts"]
        key = (facts["repository"], facts["branch"], facts.get("head"))
        if key not in lookups:
            lookups[key] = github_pr_tags(*key)
        github_tags = lookups[key]
        if github_tags is None:
            # Keep pending_github_pr in the outbox so a retry can still enrich it,
            # while stripping the internal marker from the payload being exported now.
            payload.pop("pending_github_pr", None)
            rows[index] = (event_id, timestamp, json.dumps(payload, separators=(",", ":")))
            continue
        payload.pop("pending_github_pr", None)
        classifier_tags = state["tags"]
        if not any(
            name in classifier_tags and classifier_tags[name] != github_tags.get(name)
            for name in ("pull_request_id", "pull_request_url", "pull_request_provider")
        ):
            state["tags"] = {**github_tags, **classifier_tags}
        payload["state"] = json.dumps(state, separators=(",", ":"), sort_keys=True)
        updated = json.dumps(payload, separators=(",", ":"))
        rows[index] = (event_id, timestamp, updated)
        updates.append((updated, event_id))
    if updates:
        with connection:
            connection.executemany("UPDATE events SET payload = ? WHERE event_id = ?", updates)

def _deliver_pending(connection, credential, token):
    retry = connection.execute(
        "SELECT failures, retry_at FROM retries WHERE credential = ?", (credential,)
    ).fetchone()
    failures, retry_at = retry or (0, 0)
    if retry_at > time.time():
        return 0, None
    sent = 0
    diagnostic = None
    while True:
        rows = connection.execute(
            """
            SELECT event_id, timestamp_ns, payload FROM events
            WHERE credential = ? AND status = 'pending'
            ORDER BY timestamp_ns, event_id LIMIT ?
            """,
            (credential, BATCH_SIZE),
        ).fetchall()
        if not rows:
            break
        resolve_github_prs(connection, rows)
        for event_id, timestamp_ns, payload in rows:
            try:
                # OTLP partial success gives a count, without identifying the rejected records.
                export_record(timestamp_ns, payload, token)
            except ExportUnavailable as error:
                wait = max(error.retry_after, min(300, 5 * 2 ** min(failures, 6)))
                connection.execute(
                    "INSERT OR REPLACE INTO retries VALUES (?, ?, ?)",
                    (credential, failures + 1, time.time() + wait),
                )
                return sent, ("ingest_unavailable", error.http_status)
            except ExportRejected as error:
                status, stored_payload = "rejected", payload
                diagnostic = ("ingest_rejected", error.http_status)
            else:
                status, stored_payload = "sent", None
                sent += 1

            with connection:
                connection.execute(
                    "UPDATE events SET status = ?, payload = ? WHERE event_id = ?",
                    (status, stored_payload, event_id),
                )
                connection.execute("DELETE FROM retries WHERE credential = ?", (credential,))
            failures = 0
        if sent or len(rows) < BATCH_SIZE:
            break
    return sent, diagnostic

def flush(home):
    token = ingest_token()
    if not token:
        return 0
    credential = queue_credential(token, ingest_endpoint())
    with sender_lock(home) as acquired:
        if not acquired:
            return 0
        with outbox(home) as connection:
            cutoff_ns = time.time_ns() - RECEIPT_LIFETIME_SECONDS * 1_000_000_000
            with connection:
                connection.execute("DELETE FROM events WHERE timestamp_ns < ?", (cutoff_ns,))
                connection.execute("DELETE FROM turn_revisions WHERE updated_ns < ?", (cutoff_ns,))
            sent, diagnostic = _deliver_pending(connection, credential, token)

    if diagnostic is not None:
        report_error(home, diagnostic[0], "attribution_sender", http_status=diagnostic[1])
    return sent
