# 02 - LLM Fundamentals Applied in the AI Assistant

## Key concepts

**Tokens.** Models read and write tokens - sub-word pieces, roughly 4 characters or 0.75 English words each. Price, latency and limits are all counted in tokens, not characters. Indian-number formats ("Rs. 1,00,000") and codes such as "KB-FEE-2026" split into more tokens than ordinary words.

**Context window.** The maximum number of tokens (system prompt + few-shot examples + retrieved chunks + question + answer) a model can handle in one call. Anything outside the window does not exist for the model. Even when the window is large, filling it costs money and latency and dilutes attention, so we send only the top-k relevant chunks.

**Hallucination.** The model predicts plausible text; it has no built-in notion of truth. Asked "what is the cheque bounce charge?" without context, it will produce a believable but invented number taken from some other bank.

**Why grounding matters in a bank.** A wrong fee, interest rate or dispute deadline is a mis-selling or conduct risk, and can cost the customer money (for example, missing the 60-day dispute window). We therefore (1) retrieve approved text from Azure Blob Storage, (2) instruct the model to answer **only** from that context, (3) refuse to call the model when no chunk passes the similarity threshold, and (4) reject any answer that does not cite a retrieved source.

## Parameter choices

| Task | temperature | top_p | max_tokens | Reason |
|------|-------------|-------|------------|--------|
| Policy Q&A (RAG, JSON output) | 0.1 | 1.0 | 500 | Answers must be factual and repeatable; low temperature gives near-identical answers on repeated questions (see E2). 500 tokens fits a full answer plus sources in JSON. |
| Transaction explanation (tool calling) | 0.3 | 1.0 | 400 | Slightly more natural wording is acceptable because the facts come from structured tool data; output is a short summary. |

We change temperature **or** top_p, not both; top_p stays at 1.0. All values are environment variables (`TEMPERATURE`, `TOP_P`, `MAX_OUTPUT_TOKENS`, `EXPLAIN_TEMPERATURE`, `EXPLAIN_MAX_TOKENS`) so they can be tuned without code changes.

**Deployed model: `gpt-5-nano` (a reasoning model).** The table above applies to standard chat models (for example `gpt-4o-mini`). Reasoning models such as `gpt-5-nano` do not accept custom temperature or top_p; they generate hidden *reasoning tokens* before the visible answer, and those tokens are billed as output. `llm.py` detects this (`CHAT_MODEL_TYPE=auto` matches `gpt-5*` and `o1/o3/o4` deployment names) and sends instead:

| Parameter | Value | Reason |
|---|---|---|
| `reasoning_effort` | `minimal` (`REASONING_EFFORT`) | Policy look-ups need retrieval, not deliberation. In E2, minimal had the same 100% fact accuracy as low/medium with 73 instead of 689 completion tokens and 1.9 s instead of 4.7 s latency. |
| `max_completion_tokens` | answer budget + `REASONING_TOKEN_BUDGET` (500 + 1500) | The limit covers reasoning **and** answer tokens; without the extra budget a long reasoning pass could leave an empty answer. |

Reasoning tokens are read from `usage.completion_tokens_details.reasoning_tokens`, logged per call and returned in the `usage` block.

**Input limit.** `MAX_INPUT_CHARS=2000` (about 500 tokens). A genuine banking question is rarely over 300 characters; very long inputs are a common carrier for prompt-injection payloads and inflate cost. Oversized questions are **rejected with HTTP 413** (not silently truncated, because truncation could change the meaning of the question).

**Context budget.** `TOP_K x CHUNK_SIZE` = 4 x 600 = about 2,400 tokens of retrieved context, plus about 600 tokens of system prompt and few-shot examples, plus up to 500 tokens of question. A typical call is about 3,000-3,500 prompt tokens - far below the model's window, leaving headroom while keeping cost predictable.

## Token logging

- Every chat-completion and embedding call reads the `usage` field from the API response (`prompt_tokens`, `completion_tokens`, `total_tokens`).
- The numbers are written to the structured service log (with correlation ID), returned to the client in the `usage` field of the response, and stored in the audit table.
- `GET /ai/usage` aggregates the audit table: number of calls, average prompt/completion tokens and the estimated **cost per 1,000 questions**.

## Cost estimate method

Prices come from environment variables `PRICE_INPUT_PER_1M`, `PRICE_OUTPUT_PER_1M` and `PRICE_EMBEDDING_PER_1M` (USD per 1 million tokens), so they can be updated when Azure changes its prices.

```
cost per question = avg_prompt_tokens     x PRICE_INPUT_PER_1M     / 1,000,000
                  + avg_completion_tokens x PRICE_OUTPUT_PER_1M    / 1,000,000
                  + avg_embedding_tokens  x PRICE_EMBEDDING_PER_1M / 1,000,000
cost per 1,000 questions = 1,000 x cost per question
```

**Worked example (illustrative prices only - verify against the current Azure OpenAI pricing page for your region and deployment type before reporting):** assume a small chat model at USD 0.15 per 1M input tokens and USD 0.60 per 1M output tokens, and an embedding model at USD 0.02 per 1M tokens. With 3,200 prompt tokens, 180 completion tokens and 20 embedding tokens per question:

```
3,200 x 0.15/1M = 0.000480
  180 x 0.60/1M = 0.000108
   20 x 0.02/1M = 0.0000004
per question    = about USD 0.00059  ->  about USD 0.59 per 1,000 questions
```

Prompt tokens dominate the cost, so `TOP_K` and chunk size are the main cost levers (see experiment E4). Questions stopped by guardrails or the "not found" threshold cost only the embedding call (or nothing).

## Measured

Prices configured for the run (verify against the current Azure OpenAI price list): `gpt-5-nano` USD 0.05 input / 0.40 output per 1M tokens, `text-embedding-3-small` USD 0.02 per 1M tokens.

`GET /ai/usage` after the full evaluation run (2026-12-04, 492 `/ai/chat` requests including all experiments):

| Endpoint | Requests | Avg prompt tokens | Avg completion tokens | Avg embedding tokens | Avg latency ms | Cost / 1,000 questions (USD) |
|---|---|---|---|---|---|---|
| `/ai/chat` | 492 | 1,752 | 124 | 14.5 | 1,669 | **0.110** (0.143 per 1,000 answered questions) |
| `/ai/explain-transactions` | 2 | 1,175 | 177 | 0 | 3,851 | 0.130 |
| `/ai/eval/judge` | 39 | 1,756 | 65 | 0 | 1,300 | 0.114 |

Worked through the formula for an answered question: 1,750 x 0.05/1M + 124 x 0.40/1M + 15 x 0.02/1M = USD 0.0000875 + 0.0000496 + 0.0000003, about USD 0.00014, i.e. **about USD 0.14 per 1,000 answered questions**. Questions stopped by a guardrail or the similarity threshold cost only the embedding (or nothing), which is why the all-requests figure (0.110) is lower. Ingesting the five documents cost USD 0.00011 in embedding tokens. Per-experiment costs are in `docs/05-experiments.md`.
