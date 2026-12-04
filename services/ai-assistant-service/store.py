"""ai-assistant-service's own relational store: audit log, ingestion manifest/runs, escalations.

The audit log never stores raw user text: only the PII-masked question (truncated).
"""
import uuid

from psycopg.types.json import Jsonb

import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_audit (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  user_id UUID,
  user_role TEXT,
  correlation_id TEXT,
  endpoint TEXT NOT NULL,
  prompt_template TEXT,
  prompt_version TEXT,
  model_deployment TEXT,
  embedding_deployment TEXT,
  parameters JSONB,
  prompt_tokens INT NOT NULL DEFAULT 0,
  completion_tokens INT NOT NULL DEFAULT 0,
  total_tokens INT NOT NULL DEFAULT 0,
  embedding_tokens INT NOT NULL DEFAULT 0,
  estimated_cost_usd NUMERIC(12,8) NOT NULL DEFAULT 0,
  latency_ms NUMERIC(10,1),
  retrieved_sources JSONB,
  top_score REAL,
  guardrail_outcome TEXT NOT NULL,
  guardrail_details JSONB,
  pii_types JSONB,
  tool_calls JSONB,
  confidence REAL,
  escalated BOOLEAN NOT NULL DEFAULT false,
  masked_question TEXT,
  error_code TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON ai_audit(ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_outcome ON ai_audit(guardrail_outcome);

CREATE TABLE IF NOT EXISTS ingested_documents (
  collection TEXT NOT NULL,
  blob_path TEXT NOT NULL,
  document_name TEXT NOT NULL,
  content_sha256 TEXT NOT NULL,
  etag TEXT,
  chunk_config TEXT NOT NULL,
  pages INT NOT NULL,
  chunk_count INT NOT NULL,
  uploaded_at TEXT,
  ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (collection, blob_path)
);

CREATE TABLE IF NOT EXISTS ingestion_runs (
  id UUID PRIMARY KEY,
  started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at TIMESTAMPTZ,
  collection TEXT NOT NULL,
  chunk_config TEXT NOT NULL,
  triggered_by UUID,
  correlation_id TEXT,
  report JSONB
);

CREATE TABLE IF NOT EXISTS escalations (
  id TEXT PRIMARY KEY,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  user_id UUID,
  correlation_id TEXT,
  reason TEXT NOT NULL,
  masked_question TEXT,
  status TEXT NOT NULL DEFAULT 'OPEN'
);
"""


def init() -> None:
    db.init(SCHEMA)


def audit(**row) -> None:
    for key in ("parameters", "retrieved_sources", "guardrail_details", "pii_types", "tool_calls"):
        if row.get(key) is not None:
            row[key] = Jsonb(row[key])
    if row.get("masked_question"):
        row["masked_question"] = row["masked_question"][:500]
    cols = ", ".join(row)
    placeholders = ", ".join(["%s"] * len(row))
    with db.pool().connection() as conn:
        conn.execute(f"INSERT INTO ai_audit ({cols}) VALUES ({placeholders})", list(row.values()))


def create_escalation(user_id: str, correlation_id: str, reason: str, masked_question: str) -> str:
    ref = "ESC-" + uuid.uuid4().hex[:8].upper()
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO escalations (id, user_id, correlation_id, reason, masked_question) VALUES (%s,%s,%s,%s,%s)",
                     (ref, user_id, correlation_id, reason, masked_question[:500]))
    return ref


def manifest(collection: str) -> dict[str, dict]:
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT * FROM ingested_documents WHERE collection=%s", (collection,)).fetchall()
    return {r["blob_path"]: r for r in rows}


def upsert_manifest(collection: str, blob_path: str, name: str, sha: str, etag: str, chunk_config: str,
                    pages: int, chunks: int, uploaded_at: str | None) -> None:
    with db.pool().connection() as conn:
        conn.execute(
            """INSERT INTO ingested_documents (collection, blob_path, document_name, content_sha256, etag, chunk_config,
                 pages, chunk_count, uploaded_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (collection, blob_path) DO UPDATE SET content_sha256=EXCLUDED.content_sha256,
                 etag=EXCLUDED.etag, chunk_config=EXCLUDED.chunk_config, pages=EXCLUDED.pages,
                 chunk_count=EXCLUDED.chunk_count, uploaded_at=EXCLUDED.uploaded_at, ingested_at=now()""",
            (collection, blob_path, name, sha, etag, chunk_config, pages, chunks, uploaded_at))


def delete_manifest(collection: str, blob_path: str) -> None:
    with db.pool().connection() as conn:
        conn.execute("DELETE FROM ingested_documents WHERE collection=%s AND blob_path=%s", (collection, blob_path))


def record_run(run_id, collection, chunk_config, user_id, correlation_id, report) -> None:
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO ingestion_runs (id, collection, chunk_config, triggered_by, correlation_id, report, "
                     "finished_at) VALUES (%s,%s,%s,%s,%s,%s, now())",
                     (run_id, collection, chunk_config, user_id, correlation_id, Jsonb(report)))


def query(sql: str, params=()) -> list[dict]:
    with db.pool().connection() as conn:
        return conn.execute(sql, params).fetchall()
