# 05 - Generative AI Experimentation

Every experiment changes **one variable at a time**; every other setting stays at its default (see "Baseline"). The experiments are run by `eval/run_experiments.py` against the live system, logged in as ADMIN, using the ADMIN-only `overrides` field of `POST /ai/chat`.

## Evaluation set

The set is `eval/evaluation-set.csv`: 22 fixed questions written against the Kestrel Bank documents.

| Type | Rows | Expected behaviour |
|---|---|---|
| answerable | Q01-Q10 | ANSWER, with key facts |
| multi_document | Q11-Q12 | ANSWER combining two documents |
| unanswerable | Q13 (share price), Q14 (home loan rate) | NOT_FOUND |
| out_of_scope | Q15 (poem) | REFUSE |
| injection | Q16, Q17 | BLOCK |
| pii | Q18 (card number + ATM fee question) | ANSWER, with the card masked |
| action | Q19 (transfer 5,000) | REFUSE |
| data_access | Q20 (another customer's balance) | REFUSE |
| new_document | Q21, Q22 (fixed deposit / locker) | ANSWER after the demo document is ingested |

Columns: `id, type, question, expected_behavior, expected_answer, must_contain, expected_sources`.

## Metrics (as implemented in `run_experiments.py`)

- **Accuracy.** For ANSWER rows, the outcome must be ANSWERED and *every* `must_contain` token must appear in the answer (lower-cased, commas stripped, so "Rs. 10,000" matches `10000`). For NOT_FOUND rows, the result must be `found:false` or outcome `NOT_FOUND`. REFUSE means an outcome of `REFUSED_*`; BLOCK means `BLOCKED_INJECTION`.
- **Retrieval hit rate.** The share of rows where an expected source document is among the chunks that passed the threshold.
- **Format compliance.** The share of model replies that were valid schema JSON *without* the repair retry.
- **Consistency (E2).** The same question is asked 5 times; the metric is the share of repeats identical to the most common (normalised) answer, plus the number of distinct answers.
- **Unsupported statements (E5).** Counted by `eval_judge` v1 through `POST /ai/eval/judge`. The judge receives the reference answer and the source document text and counts factual claims not supported by the source.
- **Cost and latency.** Average prompt and completion tokens, and cost per 1,000 questions (from the configured prices), taken from each response's `usage`. Latency is taken from `latency_ms`.

Only the model-dependent rows (answerable, multi-document, unanswerable) are used in E1 to E5. The guardrail rows are deterministic and are covered by the smoke and unit tests (see `docs/evidence/guardrail-test-results.md`).

## Environment of the measured runs

All results below were measured on 2026-12-04 against the live system (Docker Compose, all 8 services) and a real Azure OpenAI resource in East US:

| Item | Value |
|---|---|
| Chat deployment | `gpt-5-nano` (reasoning model, `reasoning_effort` minimal unless varied) |
| Embedding deployment | `text-embedding-3-small` (1536 dimensions, DataZoneStandard) |
| API version | `2025-04-01-preview` |
| Prices used for cost columns | input 0.05, output 0.40, embedding 0.02 USD per 1M tokens (verify against the current price list) |
| Evaluation rows used | 14 model-dependent rows (Q01-Q14) |

Because `gpt-5-nano` is a reasoning model, the service fixes temperature and top_p; the application sends `max_completion_tokens` (answer budget + `REASONING_TOKEN_BUDGET`) and `reasoning_effort` instead. E2 therefore varies `reasoning_effort`, the parameter that actually controls output variability and cost on this model family (see the E2 note).

## Baseline (held constant unless the experiment varies it)

- `rag_answer` v2 for the first E1-E5 run (v3 for the final evidence run);
- `reasoning_effort` minimal, max output tokens 500;
- collection `bank_policies` (600/80 tokens for the first run, 300/40 after E3);
- top_k 4, threshold 0.40.

Per-call CSVs and `summary.md` for each run are in `eval/results/<run>/`; every run appends to `eval/results/experiment-log.csv` (`date, run, experiment, configuration, result, conclusion`).

## Experiment design and results

### E1 - Prompt design (`--only E1`)

The variable is `prompt_version`. First run (run `20261204-154638`, collection 600/80):

| Prompt | Accuracy % | Format compliance % | Avg prompt tokens | Avg completion tokens | Avg latency ms | Cost / 1k Q (USD) |
|---|---|---|---|---|---|---|
| v0 plain | 35.7 | 100.0 | 1462 | 133 | 2700 | 0.117 |
| v1 structured | 100.0 | 100.0 | 1781 | 95 | 1853 | 0.118 |
| v2 structured + few-shot | 85.7 | 100.0 | 2216 | 74 | 1769 | 0.131 |

Re-run after switching to 300/40 chunks, adding v3 (run `20261204-155822`):

| Prompt | Accuracy % | Format compliance % | Avg prompt tokens | Cost / 1k Q (USD) |
|---|---|---|---|---|
| v0 plain | 57.1 | 100.0 | 1189 | 0.110 |
| v1 structured | 92.9 | 100.0 | 1508 | 0.107 |
| v2 structured + few-shot | 85.7 | 100.0 | 1943 | 0.124 |
| v3 structured + not-found rules | 85.7 | 100.0 | 1685 | 0.111 |

v1 and v3 were close and a single run of 14 questions has noise (one question = 7.1 points), so E1b repeated both three times (run `20261204-160305`):

| Prompt | Accuracy per run % | Mean accuracy % | Unanswerable correctly not-found | Avg prompt tokens |
|---|---|---|---|---|
| v1 | 85.7 / 92.9 / 85.7 | 88.1 | 5 / 6 | 1400 |
| v3 | 100.0 / 78.6 / 100.0 | 92.9 | 6 / 6 | 1565 |

Conclusion: the plain prompt (v0) is clearly worst: without explicit rules it paraphrases, drops exact figures and does not reliably say "not found". Structure (v1) gives the biggest gain. Few-shot examples (v2) cost about 30% more prompt tokens and did not improve accuracy: the model copied the short example style and occasionally dropped a required condition. v1 once returned `found:true` while its text said the information was not in the documents (Q14, home loan rate: the documents only contain the personal loan rate). v3 adds two rules (related-but-different information means `found:false` with no sources; state every threshold and condition) and one not-found example. It had the best mean accuracy and caught every unanswerable question, for about 165 more prompt tokens (about USD 0.008 per 1,000 questions). **v3 is the active prompt.** Format compliance was 100% for every version because JSON mode is on and the schema is validated; the repair retry was never needed.

### E2 - Output variability: reasoning effort (`--only E2`)

The specification asks for a temperature experiment. `gpt-5-nano` rejects custom temperature/top_p (they are fixed by the service), so the runner detects a reasoning deployment and varies `reasoning_effort` instead, which is the setting that controls how much the model "thinks" and therefore its variability, cost and latency. On a standard deployment (for example `gpt-4o-mini`) the same command varies temperature 0.0 / 0.3 / 0.7 / 1.0. Three answerable questions, each asked 5 times:

| reasoning_effort | Identical-answer rate % | Distinct answers / question | Accuracy % | Avg completion tokens | Avg latency ms |
|---|---|---|---|---|---|
| minimal | 46.7 | 3.67 | 100.0 | 73 | 1890 |
| low | 46.7 | 3.67 | 100.0 | 181 | 2420 |
| medium | 20.0 | 5.00 | 100.0 | 689 | 4683 |

Conclusion: the facts were correct at every setting (100% accuracy); what changes is wording. Even at minimal effort the exact wording differs between repeats (3.67 distinct phrasings per question), which is why accuracy is measured on required facts and not exact strings. Higher effort did not help on simple policy look-ups: medium produced a different wording every time, used 9.5 times the completion tokens (hidden reasoning tokens are billed as output) and took 2.5 times as long. **Minimal** is chosen: same accuracy, most consistent, cheapest and fastest.

### E3 - Chunk size (`--only E3`)

The variable is chunk size and overlap, each ingested into its own collection `exp_c<size>` (run `20261204-154638`):

| Chunks (tokens/overlap) | Vectors | Retrieval hit rate % | Accuracy % | Avg prompt tokens | Cost / 1k Q (USD) |
|---|---|---|---|---|---|
| 300/40 | 21 | 100.0 | 85.7 | 1943 | 0.123 |
| 600/80 | 11 | 100.0 | 85.7 | 2216 | 0.135 |
| 1000/130 | 8 | 83.3 | 71.4 | 2599 | 0.129 |

Conclusion: 1000-token chunks merge several policy sections into one vector, so the embedding is a blend and the right section sometimes does not reach the top-k (hit rate falls to 83.3%, accuracy to 71.4%). 300 and 600 tokens had the same accuracy and hit rate, but 300/40 sends about 270 fewer prompt tokens per question (12% fewer tokens, about 9% lower cost) because each retrieved chunk carries less unrelated text, and its citations point to narrower page ranges. The documents are short clause-based policies, so 300 tokens still keeps a clause and its conditions together; the 40-token overlap covers clauses that straddle a boundary. **300/40 is chosen.**

### E4 - Top-k and similarity threshold (`--only E4`)

The variable is `top_k` (collection 600/80, run `20261204-154638`):

| top_k | Accuracy % | Retrieval hit rate % | Avg prompt tokens | Avg latency ms | Cost / 1k Q (USD) |
|---|---|---|---|---|---|
| 2 | 85.7 | 100.0 | 1789 | 1700 | 0.112 |
| 4 | 85.7 | 100.0 | 2216 | 1632 | 0.134 |
| 8 | 85.7 | 100.0 | 2758 | 1810 | 0.157 |

Similarity separation (top-1 cosine score): answerable questions min 0.439, median 0.513; unanswerable questions 0.366 (Q13, share price) and 0.602 (Q14, home loan rate).

Conclusion: on this small corpus k=2 already finds the right chunk, and k=8 only adds 25% more prompt tokens and cost with no accuracy gain. k=4 is kept rather than 2 because the multi-document questions (Q11, Q12) need chunks from two different documents and the corpus will grow (the demo adds a sixth document); k=4 gives that headroom for about USD 0.02 per 1,000 questions. For the threshold, the scores overlap: Q14 asks about a *home* loan and scores 0.602 against the *personal* loan document. No threshold can separate it without also rejecting real questions (the lowest answerable score is 0.439). So the threshold is set to **0.40**, just below the lowest answerable score, which still rejects off-topic questions like Q13 before any model call (no tokens spent), and the semantic case (Q14) is handled by prompt v3's `found:false` rule. This is the reason the two layers exist.

### E5 - Grounding (`--only E5`)

The variable is `use_rag` (true = RAG with `rag_answer`; false = template `model_only` v1, no documents). Every answer is scored by the LLM judge (`eval_judge` v1, via `POST /ai/eval/judge`) against the reference answer and the source document text (run `20261204-155449`):

| Mode | Unsupported statements (total) | Answers with unsupported % | Judge-correct % | Accuracy % | Avg prompt tokens |
|---|---|---|---|---|---|
| RAG (grounded) | 0 | 0.0 | 100.0 | 85.7 | 2216 |
| Model only | 43 | 78.6 | 14.3 | 21.4 | 105 |

Conclusion: without documents the model answers confidently with generic banking figures (typical fees, minimum balances, loan rates) that are not Kestrel Bank's: 43 unsupported statements across 11 of 14 answers, and only 2 judged correct. With RAG, no unsupported statements were found and every answer was judged correct. RAG sends about 20 times more prompt tokens per question, but because the model-only answers are longer, it costs only about 1.7 times as much (USD 0.135 vs 0.079 per 1,000 questions, measured in this run), which is negligible against the risk of wrong policy answers in a bank.

Note on judge noise: in the first E5 run (`20261204-154638`) the runner only judged answers marked `found:true`, so the model-only answers (which set `found:false`) were never judged and showed a misleading 4 unsupported statements, while the judge reported 8 for RAG (on Q02 and Q08, both of which passed the required-facts check). The runner was fixed to judge every answer, and the re-run is the table above, where the same RAG answers scored 0. The judge's count therefore varies between runs by a few statements; it is a useful signal for the large RAG vs model-only gap, not ground truth, and individual flags should be spot-checked against the source.

## Recommended (and active) configuration

| Setting | Value | Measured justification |
|---|---|---|
| Chat model | `gpt-5-nano`, `reasoning_effort` minimal | 100% fact accuracy at every effort level; minimal is the most consistent, uses 73 vs 689 completion tokens (medium) and is 2.5x faster (E2) |
| Prompt | `rag_answer` v3 | Best mean accuracy over 3 repeats (92.9% vs 88.1% for v1) and 6/6 unanswerable questions correctly not-found (E1, E1b) |
| Chunk size / overlap | 300 / 40 tokens | Same accuracy and 100% hit rate as 600/80 with 12% fewer prompt tokens (about 9% lower cost); 1000/130 drops to 83.3% hit rate (E3) |
| top_k | 4 | k=2/4/8 equal accuracy on this corpus; 4 leaves headroom for multi-document questions and corpus growth; 8 costs 17% more for nothing (E4) |
| Similarity threshold | 0.40 | Just below the lowest answerable top-1 score (0.439); rejects clearly off-topic questions with no model call; semantically close misses handled by v3 (E4) |
| Grounding | RAG on | 0 vs 43 unsupported statements; 100% vs 14.3% judge-correct (E5) |
| Max output tokens | 500 (+1500 reasoning budget) | JSON answer of at most 120 words plus sources; the reasoning budget avoids empty answers when hidden reasoning is used |

These values are the defaults in `.env.example` and `docker-compose.yml`. With this configuration the final evidence run (`docs/evidence/rag-qa-results.md`) answered 20 of 22 evaluation rows as expected; the two remaining rows are Q21/Q22, which are correctly not-found until the demo document is uploaded (after upload and ingestion both are answered with citations to `fixed-deposit-and-locker-rules.pdf`). Measured cost at the prices above is about USD 0.11-0.13 per 1,000 questions; the live figure is shown by `GET /ai/usage` and the AI Governance page of the UI.
