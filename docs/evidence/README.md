# Evidence to capture

Save the files in this folder, using the names below. Capture them from a clean run (`docker compose down -v`, then `docker compose up --build -d`).

| File | What it shows | How to capture |
|---|---|---|
| `compose-healthy.png` | All containers healthy | `docker compose ps` + `GET /health/all` |
| `blob-container.png` | 5 or more documents in `bank-policies` | Azure portal → Storage account → Containers |
| `ingestion-log.txt` | Per-blob chunk counts, metadata, run summary | `docker compose logs ai-assistant-service \| findstr ingestion` (or `grep -E "ingestion\|blob "`) |
| `reingest-no-duplicates.json` | Second `POST /ai/ingest`: everything `unchanged`, same `vector_count` | Run ingest twice and save the second response |
| `qdrant-collection.png` / `ai-stats.json` | Collection `bank_policies` and point count | <http://127.0.0.1:6333/dashboard>, `GET /ai/stats` |
| `rag-qa-results.md` | 10 answered questions with citations + 2 "not found" | `python eval/run_experiments.py --evidence` (also proves re-ingestion does not duplicate chunks) |
| `tool-call.json` | `/ai/explain-transactions` response with `tool_calls` | demo step 8 |
| `audit-sample.json` | `GET /ai/audit?limit=20`: no unmasked PII | demo step 9 |
| `token-usage.json` | `GET /ai/usage` with cost per 1,000 questions | demo step 10 |
| `guardrail-test-results.md` | Unit tests, smoke tests, guardrail outcomes | already filled (see that file) |
| `smoke-ai.txt` | `python scripts/smoke_test.py --ai` output | run with Azure credentials |
| `experiments-summary.md` | Copy of `eval/results/<run>/summary.md` | `python eval/run_experiments.py` |

Before committing, check that no screenshot shows keys or connection strings.
