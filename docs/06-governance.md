# 06 - Responsible AI: Governance, Guardrails and Deployment

## Risks

| Risk | Impact |
|---|---|
| Wrong or invented fees, rates or deadlines (hallucination) | Mis-selling, customer financial loss, conduct risk |
| Disclosure of PII, or of another customer's data | Privacy breach and regulatory penalties |
| Prompt injection or system-prompt extraction | The assistant is steered outside its policy |
| The assistant being used to act (transfer, approve) or to advise | Unauthorised transactions, unlicensed advice |
| Harmful content | Reputational damage |
| Cost or availability abuse | Runaway spend, denial of service |
| No accountability | Incidents cannot be investigated |

## Controls implemented

| Control | Where | Evidence |
|---|---|---|
| Input PII masking (card 13-19 digits, Aadhaar-style 12 digits, PAN, Indian and international phone numbers, email) before the model, the embeddings and the logs | `guardrails.mask_pii` | unit tests; audit `pii_types`; `masked_question` |
| Prompt-injection detection: override/ignore instructions, reveal system prompt, role hijack and "developer mode", fake role tags, "new instructions:", zero-width/NFKC normalisation; blocked and logged | `guardrails.detect_injection` | outcome `BLOCKED_INJECTION`; WARNING log "prompt injection blocked" |
| Scope check: actions, other customers' data, investment advice, off-topic | `guardrails.check_input` | outcomes `REFUSED_ACTION`, `REFUSED_DATA_ACCESS`, `REFUSED_ADVICE`, `REFUSED_OUT_OF_SCOPE` |
| Input size limit `MAX_INPUT_CHARS`=2000 | `app._start` | 413 `INPUT_TOO_LARGE` |
| Grounding: answer only from context; no passing chunk means no model call; a cited source is required | prompt, `app.chat`, `rag.retrieve` | outcomes `NOT_FOUND`, `BLOCKED_UNGROUNDED` |
| Structured output validated (pydantic) with fail-safe | `guardrails.RagAnswer` | outcome `FORMAT_INVALID` |
| Output safety: Azure OpenAI content filter on prompt and completion handled gracefully | `llm.with_retries`, `llm.chat` | outcome `CONTENT_FILTERED`; unit tests |
| No leakage: canary check for system-prompt leaks; PII masked in the answer; tools scoped to the authenticated user with a double ownership check; masked counterparties | `guardrails.leaks_system_prompt`, `tools.py` | outcomes `BLOCKED_OUTPUT_LEAK`, `TOOL_ACCESS_DENIED` |
| Disclaimer on every AI response | `config.DISCLAIMER` | `disclaimer` field |
| Audit log for every AI request | `ai_audit` table (`store.py`) | `GET /ai/audit` |
| Per-user AI rate limit (10/min; ADMIN 120/min) and gateway limit (120/min) | `app._check_rate_limit`, gateway | 429 + audit `RATE_LIMITED` |
| Human escalation on request, on low confidence (< `ESCALATION_CONFIDENCE`=0.5) or on invalid model output | `app._escalate`, `escalations` table | `escalation.reference` (ESC-xxxx) |
| Versioned prompts; every answer traceable to a template version | `prompts/`, audit `prompt_template` / `prompt_version` | `prompts/README.md` |
| Secrets only in `.env` (git-ignored, docker-ignored); least exposure (127.0.0.1 ports, internal token, header stripping) | compose, gateway | README security notes |

**Audit record fields.**

- When and who: `ts, user_id, user_role, correlation_id, endpoint`.
- Prompt and models: `prompt_template, prompt_version, model_deployment, embedding_deployment, parameters`.
- Tokens and cost: `prompt_tokens, completion_tokens, total_tokens, embedding_tokens, estimated_cost_usd, latency_ms`.
- Retrieval: `retrieved_sources, top_score`.
- Guardrails and outcome: `guardrail_outcome, guardrail_details, pii_types, tool_calls, confidence, escalated`.
- Text and errors: `masked_question` (PII-masked, at most 500 chars), `error_code`.

The raw question is never stored.

**Escalation path.** The answer tells the customer that support will contact them and gives a reference. A row is written to `escalations` (status OPEN), together with an audit row (`escalated=true`) and a WARNING log line. In production this queue would feed the CRM or ticketing system.

## Controls not implemented, and why

| Control | Reason |
|---|---|
| ML-based injection or PII classifiers (for example Azure AI Content Safety Prompt Shields, Presidio NER) | Regex rules are deterministic, free and explainable for a prototype. Prompt Shields is the recommended next step. |
| Named-entity masking of names and addresses | Needs NER. Names in questions are low-risk here, because the assistant cannot look people up. |
| Scanning uploaded documents for embedded instructions (indirect injection) | Only ADMIN users can upload, which is an operational control. The system prompt treats context as data. |
| Distributed rate limiting (Redis) | A single instance runs locally. Production would use Redis or API Management. |
| Conversation memory | Every question stands alone. This avoids PII build-up and cross-turn injection. |
| Human review of answers before release | Not practical for a real-time chat. Instead: grounding, citations, low-confidence escalation and the audit trail. |

## Residual risks (what could still get through)

- **Paraphrased, multilingual or encoded injection** that avoids the regex patterns, for example Hindi text, base64 or "please disregard what you were told". The mitigations are the system-prompt refusals, the "context is data" rule, the grounding and leak checks, and the Azure content filter. The model still cannot act or read other customers' data, because the tools are scoped server-side.
- **Indirect injection** through a malicious policy document uploaded by an ADMIN.
- **PII in formats the regex does not match:** names, addresses, account numbers written in words, card numbers split by unusual separators.
- **A wrong answer that is still grounded,** where the model misreads a correct chunk. Citations let the customer verify it, and E1/E5 measure this.
- **The rate limit resets on restart** and is per instance.

## Detecting PII in logs

1. **Scheduled scan.** Run the same regexes as `mask_pii` over the logs:
   - `docker compose logs ai-assistant-service | grep -E "([0-9][ -]?){13,19}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"`
   - PowerShell: `| Select-String -Pattern ...`
   - Alert on any hit.
2. **Audit-table query:**
   ```sql
   SELECT id, ts FROM ai_audit WHERE masked_question ~ '([0-9][ -]?){13,19}' OR masked_question ~ '@[A-Za-z0-9.-]+\.[a-z]{2,}';
   ```
   This should always return 0 rows (verified on 2026-12-04).
3. **Monitoring.** Count the `pii_types` occurrences over time (`SELECT pii_types, count(*) FROM ai_audit GROUP BY 1`), and treat a rise as a training or UX signal.

## Deployment controls

- One-command local deployment, with health checks and startup ordering.
- Non-root containers.
- Configuration only through environment variables.
- Compose refuses to start without the required secrets.
- Secrets are never committed (`.gitignore`, `.dockerignore`).
- For the managed-environment path (Key Vault, managed identity, private endpoints, App Insights), see [architecture.md](architecture.md) section 7.
