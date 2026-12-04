# 04 - Retrieval-Augmented Generation and Vector Database

Documents go from Azure Blob Storage (container `bank-policies`) into Qdrant (collection `bank_policies`), and then into cited answers. The code is in `services/ai-assistant-service/rag.py`.

## Ingestion pipeline (`POST /ai/ingest`, ADMIN)

1. **Upload.** An ADMIN uploads PDF, DOCX or TXT files through document-service `POST /documents`; `scripts/seed_documents.py` does this for all of `sample-docs/`. document-service stores the blob with metadata `uploaded_by`, `uploaded_at` and `sha256`.
2. **List and download.** `list_blobs(include=metadata)` on the container, then download each blob.
3. **Extract text per page.**
   - PDF: real pages, via `pypdf`.
   - DOCX: a new page starts at each explicit page-break run (`w:type="page"`); tables are appended.
   - TXT: pages are separated by form feed `\f`.
4. **Chunk.** A token sliding window using the `cl100k_base` tokenizer (the one the Azure OpenAI embedding models use). The size is `CHUNK_SIZE_TOKENS` (600) and the overlap `CHUNK_OVERLAP_TOKENS` (80). Every token remembers its page, so each chunk carries `page` (start) and `page_end`, and a citation can say "pages 1-2".
5. **Embed.** Azure OpenAI embeddings in batches of 16. Token usage is logged.
6. **Store.** Qdrant cosine collection (created with the embedding dimension), payload index on `blob_path`. Each point's payload holds:
   `document_name, blob_path, page, page_end, chunk_id (<name>#chunk-007), chunk_index, upload_date, content_sha256, chunk_tokens, chunk_config, text`.
7. **Re-ingest without duplication.** The manifest table `ingested_documents (collection, blob_path) → content_sha256, chunk_config, chunk_count` drives this:
   - **unchanged:** same SHA-256 and same chunk config, so the blob is skipped (not even re-embedded);
   - **updated:** the blob's old points are deleted (filter on `blob_path`), then the new points are upserted;
   - **removed:** the blob is no longer in the container, so its points and manifest row are deleted;
   - point IDs are deterministic (`uuid5(collection|blob_path|sha256|chunk_index)`), so even a repeated upsert overwrites instead of duplicating.
8. **Report.** Each run is stored in `ingestion_runs` and returned. The report includes the per-document status (`indexed|updated|unchanged|removed`), pages, chunks, `vector_count`, embedding tokens and cost.

Experiment E3 can ingest into another collection with another chunk size (`{"collection":"exp_c300","chunk_size_tokens":300,"chunk_overlap_tokens":40}`) without touching the production collection.

## Query pipeline (`POST /ai/chat`)

1. Apply the input guardrails, including **PII masking**. Only the masked question is embedded, sent to the model and logged.
2. Embed the masked question and retrieve the **top-k** (`TOP_K`=4) chunks by cosine similarity.
3. Keep only the chunks scoring at or above **`SIMILARITY_THRESHOLD`** (0.40). **If none pass, return the safe answer "I could not find this in the bank's documents…" without calling the chat model** (outcome `NOT_FOUND`, embedding cost only).
4. Build the prompt from template `rag_answer` v3. Each passing chunk becomes `[S#] document: <name> | page: <p>` followed by its text.
5. Generate the answer with the chat model in JSON mode, then validate it (see 03).
6. **Grounding check.** If the model says `found:false`, the result is `NOT_FOUND`. If `found:true` but none of its cited labels is among the retrieved chunks, the result is `BLOCKED_UNGROUNDED`, and the safe not-found answer is returned. No source means no answer.
7. Return the answer with `sources: [{document, page, blob_path, chunk_id, score}]` and `retrieval.candidates` (all top-k scores), plus `usage` and the disclaimer.

## Threshold rationale

Cosine scores depend on the embedding model. `text-embedding-3-*` models score related text clearly lower than `text-embedding-ada-002`, so the assignment's starting value of 0.75 would reject nearly everything. **0.40** was the starting hypothesis and was confirmed by E4.

E4 prints the top-1 similarity for answerable questions (minimum and median) and for unanswerable ones (maximum). Choose a threshold between the two. Questions that slip past the threshold but are still not covered (for example a home-loan question that retrieves personal-loan text) are caught by the model's `found:false` and the grounding check. Measured with `text-embedding-3-small`: answerable questions scored top-1 between 0.439 and about 0.60 (median 0.513); the off-topic share-price question scored 0.366 and is rejected without a model call; the home-loan question scored 0.602 (it matches the personal-loan document) and is caught by prompt v3's `found:false`. Final value **0.40**; details in [05-experiments.md](05-experiments.md).

## Evidence checklist

Save every artefact in `docs/evidence/` (see `docs/evidence/README.md`).

| Evidence | How to produce it |
|---|---|
| Blob container with 5 or more documents | Azure portal → Storage account → Containers → `bank-policies` (screenshot `blob-container.png`). Or `GET /documents` as ADMIN. |
| Ingestion logs | `docker compose logs ai-assistant-service \| findstr ingestion` (PowerShell/cmd) or `\| grep -E "ingestion\|blob "` (bash). Save as `ingestion-log.txt`. |
| Re-ingestion without duplicates | Run `POST /ai/ingest` twice. The second run shows every document `unchanged` with the same `vector_count`. |
| Vector DB collection and chunk count | `GET /ai/stats` (`vector_collections`), or <http://127.0.0.1:6333/dashboard> → `bank_policies` (screenshot `qdrant-collection.png`) |
| Ten test questions with cited answers | `python eval/run_experiments.py --evidence` writes `docs/evidence/rag-qa-results.md` (all 22 evaluation questions with answers and citations, plus a re-ingestion run proving the vector count does not change). |
| Two or more "not found" answers | Q13 (share price) and Q14 (home loan rate) from the evaluation set |
| New-document answer | Demo step: upload `fixed-deposit-and-locker-rules.pdf`, ingest, then ask Q21/Q22 |

Measured on the live system (2026-12-04): 5 documents (12 pages in total: PDF, DOCX, TXT) give **21 chunks** at 300/40 tokens (11 at 600/80) in collection `bank_policies`; ingesting them used 5,512 embedding tokens (USD 0.00011). A second `POST /ai/ingest` reported every document `unchanged` with the same vector count (no duplicates). The final evidence run answered 20 of 22 evaluation rows as expected, with citations; Q21/Q22 are not found until the demo document is uploaded, after which it adds 4 chunks (25 vectors) and both are answered from `fixed-deposit-and-locker-rules.pdf`. Deleting it and re-ingesting removes its chunks (back to 21). Full answers: `docs/evidence/rag-qa-results.md`.
