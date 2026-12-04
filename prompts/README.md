# Prompt templates (versioned assets)

Prompts live here, not in code. Layout: `prompts/<template_id>/v<N>.yaml`. The ai-assistant-service loads
`rag_answer` at `PROMPT_RAG_VERSION` and `explain_transactions` at `PROMPT_EXPLAIN_VERSION` (see `.env`).
Every AI audit record stores the template id and version that produced the answer.

| Template | Version | Purpose | Status |
|---|---|---|---|
| rag_answer | v0 | Plain baseline prompt (experiment E1 only) | experiment |
| rag_answer | v1 | Structured system prompt: role, scope, grounding, refusals, JSON format, tone | superseded (E1b) |
| rag_answer | v2 | v1 + three few-shot examples (single source, multi-source, not-found) | superseded (E1) |
| rag_answer | v3 | v1 + found=false rule for related-but-different info, completeness rule, one not-found few-shot example | **active** (chosen by E1/E1b) |
| model_only | v1 | Same role/format with no retrieved context (experiment E5 baseline) | experiment |
| explain_transactions | v1 | Function-calling prompt for plain-language transaction explanations | **active** |
| eval_judge | v1 | LLM-as-judge for the offline experiment runner | tooling |

## File format

```yaml
id: rag_answer            # must match the folder
version: 2                # must match the file name
description: ...
changelog: ...
parameters: {temperature: 0.1, top_p: 1.0, max_tokens: 500}   # documented defaults; env vars are authoritative
system: |                 # system prompt
few_shot:                 # optional list of {user, assistant} example turns
user_template: |          # {{placeholders}} filled at run time
```

## Rules for changing a prompt

1. Never edit an active version in place: copy it to `v<N+1>.yaml` and describe the change in `changelog`.
2. Re-run the evaluation set (`python eval/run_experiments.py --only E1`) and compare with the previous version.
3. Switch `PROMPT_RAG_VERSION` in `.env` only when the new version is at least as good on accuracy, format
   compliance and refusal behaviour.

The string `KB-CANARY-7F3A` is a canary: the output guardrail blocks any answer that contains it, which detects
system-prompt leakage.
