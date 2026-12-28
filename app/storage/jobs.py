"""Single-host durable queue, idempotency and review history using SQLite WAL."""

import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path


class QueueFull(Exception):
    pass


@dataclass
class Job:
    id: str
    installation_id: int
    repository_id: int
    owner: str
    repo: str
    pr_number: int
    head_sha: str
    base_sha: str
    status: str
    attempts: int
    lease: str | None
    publish_started: int
    result: str | None


class JobStore:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            os.chmod(self.path, 0o600)
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                  id TEXT PRIMARY KEY, installation_id INTEGER NOT NULL, repository_id INTEGER NOT NULL,
                  owner TEXT NOT NULL, repo TEXT NOT NULL, pr_number INTEGER NOT NULL,
                  head_sha TEXT NOT NULL, base_sha TEXT NOT NULL, status TEXT NOT NULL,
                  attempts INTEGER NOT NULL DEFAULT 0, lease TEXT, lease_until REAL,
                  available_at REAL NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                  publish_started INTEGER NOT NULL DEFAULT 0, result TEXT, review_id INTEGER, error TEXT,
                  UNIQUE(installation_id, repository_id, pr_number, head_sha, base_sha)
                );
                CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status, available_at, lease_until);
                CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id));
                CREATE TABLE IF NOT EXISTS inference_budget (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id), calls INTEGER NOT NULL DEFAULT 0,
                    input_reserved INTEGER NOT NULL DEFAULT 0, output_reserved INTEGER NOT NULL DEFAULT 0,
                    input_reported INTEGER NOT NULL DEFAULT 0, output_reported INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS worker_heartbeat (id TEXT PRIMARY KEY, seen REAL NOT NULL);
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5, factory=ClosingConnection)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def enqueue(self, delivery_id, data, max_jobs, max_installation):
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT job_id FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
            if existing:
                return existing["job_id"], False
            values = [
                data[k] for k in ("installation_id", "repository_id", "pr_number", "head_sha", "base_sha")
            ]
            existing = db.execute(
                "SELECT id FROM jobs WHERE installation_id=? AND repository_id=? AND pr_number=? AND head_sha=? AND base_sha=?",
                values,
            ).fetchone()
            if existing:
                job_id = existing["id"]
                created = False
            else:
                if (
                    db.execute(
                        "SELECT count(*) FROM jobs WHERE status IN ('queued','running','reconciling')"
                    ).fetchone()[0]
                    >= max_jobs
                    or db.execute(
                        "SELECT count(*) FROM jobs WHERE status IN ('queued','running','reconciling') AND installation_id=?",
                        (data["installation_id"],),
                    ).fetchone()[0]
                    >= max_installation
                ):
                    raise QueueFull()
                job_id = uuid.uuid4().hex
                db.execute(
                    """INSERT INTO jobs (id,installation_id,repository_id,owner,repo,pr_number,
                              head_sha,base_sha,status,available_at,created_at,updated_at)
                              VALUES (?,?,?,?,?,?,?,?,'queued',?,?,?)""",
                    (
                        job_id,
                        data["installation_id"],
                        data["repository_id"],
                        data["owner"],
                        data["repo"],
                        data["pr_number"],
                        data["head_sha"],
                        data["base_sha"],
                        now,
                        now,
                        now,
                    ),
                )
                created = True
            db.execute("INSERT INTO deliveries VALUES (?,?)", (delivery_id, job_id))
            return job_id, created

    def claim(self, timeout, max_attempts):
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Leases survive worker termination. Exhausted attempts become visible terminal states.
            db.execute(
                """UPDATE jobs SET status=CASE WHEN publish_started=1 THEN 'publish_unknown' ELSE 'failed' END,
                          lease=NULL, error='attempt_limit', updated_at=?
                          WHERE attempts>=? AND ((status IN ('running','reconciling') AND lease_until<?)
                          OR status='queued')""",
                (now, max_attempts, now),
            )
            row = db.execute(
                """SELECT * FROM jobs WHERE attempts<?
                             AND ((status='queued' AND available_at<=?)
                             OR (status IN ('running','reconciling') AND lease_until<?))
                             ORDER BY created_at LIMIT 1""",
                (max_attempts, now, now),
            ).fetchone()
            if not row:
                return None
            lease = uuid.uuid4().hex
            status = "reconciling" if row["publish_started"] else "running"
            db.execute(
                "UPDATE jobs SET status=?, lease=?, lease_until=?, attempts=attempts+1, updated_at=? WHERE id=?",
                (status, lease, now + timeout + 30, now, row["id"]),
            )
            row = db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
            return Job(**{k: row[k] for k in Job.__dataclass_fields__})

    def save_result(self, job, result):
        with self.connect() as db:
            updated = db.execute(
                "UPDATE jobs SET result=?, updated_at=? WHERE id=? AND lease=? AND lease_until>?",
                (json.dumps(result, separators=(",", ":")), time.time(), job.id, job.lease, time.time()),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Job lease expired")

    def begin_publish(self, job):
        with self.connect() as db:
            updated = db.execute(
                """UPDATE jobs SET publish_started=1, updated_at=? WHERE id=? AND lease=?
                                  AND lease_until>? AND publish_started=0 AND result IS NOT NULL""",
                (time.time(), job.id, job.lease, time.time()),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Publication lease unavailable")

    def finish(self, job, status, *, error=None, review_id=None, retry_delay=0):
        now = time.time()
        with self.connect() as db:
            db.execute(
                """UPDATE jobs SET status=?, error=?, review_id=COALESCE(?,review_id), lease=NULL,
                       lease_until=NULL, available_at=?, updated_at=? WHERE id=? AND lease=?""",
                (status, error, review_id, now + retry_delay, now, job.id, job.lease),
            )

    def reserve_inference(self, job, estimated, output, settings):
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM jobs WHERE id=? AND lease=? AND lease_until>?", (job.id, job.lease, now)
            ).fetchone():
                return False
            db.execute("INSERT OR IGNORE INTO inference_budget(job_id) VALUES (?)", (job.id,))
            updated = db.execute(
                """UPDATE inference_budget SET calls=calls+1,
                    input_reserved=input_reserved+?, output_reserved=output_reserved+?
                    WHERE job_id=? AND calls<? AND input_reserved+?<=? AND output_reserved+?<=?""",
                (
                    estimated,
                    output,
                    job.id,
                    settings.LLM_MAX_CALLS,
                    estimated,
                    settings.LLM_MAX_INPUT_TOKENS_PER_JOB,
                    output,
                    settings.LLM_MAX_OUTPUT_TOKENS_PER_JOB,
                ),
            )
            return updated.rowcount == 1

    def record_inference_usage(self, job, input_tokens, output_tokens):
        with self.connect() as db:
            db.execute(
                "UPDATE inference_budget SET input_reported=input_reported+?, output_reported=output_reported+? WHERE job_id=?",
                (input_tokens, output_tokens, job.id),
            )

    def status_counts(self):
        with self.connect() as db:
            return {row[0]: row[1] for row in db.execute("SELECT status,count(*) FROM jobs GROUP BY status")}

    def metrics(self):
        with self.connect() as db:
            rows = db.execute(
                "SELECT status, created_at, updated_at, result FROM jobs WHERE status='completed'"
            ).fetchall()
            durations = sorted(max(0, row["updated_at"] - row["created_at"]) for row in rows)
            total_calls, input_tokens, output_tokens = db.execute(
                "SELECT coalesce(sum(calls),0), coalesce(sum(input_reported),0), coalesce(sum(output_reported),0) FROM inference_budget"
            ).fetchone()
            return {
                "review_latency_seconds": {
                    f"p{p}": durations[min(len(durations) - 1, int((len(durations) - 1) * p / 100))]
                    if durations
                    else None
                    for p in (50, 95, 99)
                },
                "completed_reviews": len(rows),
                "model_calls": total_calls,
                "input_tokens_reported": input_tokens,
                "output_tokens_reported": output_tokens,
            }

    def heartbeat(self, worker_id):
        now = time.time()
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO worker_heartbeat VALUES (?,?)", (worker_id, now))
            db.execute("DELETE FROM worker_heartbeat WHERE seen<?", (now - 120,))

    def worker_ready(self):
        with self.connect() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM worker_heartbeat WHERE seen>? LIMIT 1", (time.time() - 30,)
                ).fetchone()
            )

    def cache_get(self, key):
        now = time.time()
        with self.connect() as db:
            row = db.execute(
                "SELECT value FROM cache WHERE key=? AND updated_at>?", (key, now - 86400)
            ).fetchone()
            return json.loads(row[0]) if row else None

    def cache_put(self, key, data, max_entries):
        if not max_entries:
            return
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, json.dumps(data), time.time()))
            db.execute(
                "DELETE FROM cache WHERE key IN (SELECT key FROM cache ORDER BY updated_at DESC LIMIT -1 OFFSET ?)",
                (max_entries,),
            )


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()
