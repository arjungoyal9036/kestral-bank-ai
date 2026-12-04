# Evidence

Captured from the running system on 2026-12-04. No file here contains keys or connection strings.

| File | What it shows | How it was captured |
|---|---|---|
| `compose-healthy.txt` / `health-all.json` | All 16 containers healthy; every service reports `ok` | `docker compose ps`, `GET /health/all` |
| `blob-container.txt` | 5 documents in `bank-policies`, with size and SHA-256 | Blob Storage listing through the SDK (a portal screenshot `blob-container.png` can be added) |
| `ingestion-log.txt` | Per-blob chunk counts, metadata, run summary | `docker compose logs ai-assistant-service` filtered on ingestion/blob |
| `reingest-no-duplicates.json` | Ingest run twice: second run everything `unchanged`, same `vector_count` | `POST /ai/ingest` twice |
| `qdrant-collection.png` / `ai-stats.json` | Collection `bank_policies`, point payload and count | Qdrant dashboard, `GET /ai/stats` |
| `rag-qa-results.md` | Answered questions with citations plus safe "not found" answers | `python eval/run_experiments.py --evidence` |
| `tool-call.json` | `/ai/explain-transactions` response with `tool_calls` | demo step 8 |
| `audit-sample.json` | `GET /ai/audit?limit=20`: card numbers masked, no raw PII | demo step 9 |
| `token-usage.json` | `GET /ai/usage` with cost per 1,000 questions | demo step 10 |
| `guardrail-test-results.md` | Unit tests, smoke tests, guardrail outcomes | see that file |
| `smoke-ai.txt` | `python scripts/smoke_test.py --ai` output | run with Azure credentials |
| `experiments-summary.md` | Summaries of experiments E1 to E5 | copied from `eval/results/<run>/summary.md` |
