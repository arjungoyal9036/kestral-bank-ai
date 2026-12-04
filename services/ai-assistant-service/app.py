"""ai-assistant-service: chat endpoint (RAG over Blob-hosted policy documents), transaction explanation with
function calling, prompt management, guardrails, audit log, per-user rate limit, token/cost reporting."""
import json
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field

from fastapi import Query, Request
from pydantic import BaseModel, Field

import config
import db
import guardrails as gr
import llm
import prompts
import rag
import store
import tools
from common import ApiError, correlation_id_var, create_app, get_logger, log_event, require_user

log = get_logger()


def health() -> dict:
    try:
        rag.qdrant().get_collections()
        vector_db = True
    except Exception:
        vector_db = False
    return {"database": db.ping(), "vector_db": vector_db,
            "azure_openai": "configured" if config.azure_openai_configured() else "not_configured",
            "blob_storage": "configured" if config.BLOB_CONNECTION else "not_configured",
            "prompts": prompts.available()}


app = create_app("ai-assistant-service", health_check=health, on_startup=store.init)


# ------------------------------------------------------------------ request models

class Overrides(BaseModel):
    """Experiment-only knobs (ADMIN only) so E1-E5 can vary one setting at a time."""
    prompt_version: str | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    max_tokens: int | None = Field(default=None, ge=16, le=4000)
    top_k: int | None = Field(default=None, ge=1, le=20)
    threshold: float | None = Field(default=None, ge=0, le=1)
    collection: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    reasoning_effort: str | None = Field(default=None, pattern="^(minimal|low|medium|high)$")
    use_rag: bool = True


class ChatIn(BaseModel):
    question: str = Field(min_length=1, max_length=20000)  # hard cap; the policy limit (MAX_INPUT_CHARS) is enforced below
    overrides: Overrides | None = None


class ExplainIn(BaseModel):
    question: str = Field(default="Explain my last 3 transactions in plain language.", min_length=1, max_length=20000)
    account_id: str | None = Field(default=None, pattern=r"^\d{6,20}$")


class JudgeIn(BaseModel):
    question: str = Field(max_length=4000)
    reference: str = Field(max_length=4000)
    answer: str = Field(max_length=6000)
    source_text: str = Field(max_length=60000)


class IngestIn(BaseModel):
    collection: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    chunk_size_tokens: int | None = Field(default=None, ge=50, le=4000)
    chunk_overlap_tokens: int | None = Field(default=None, ge=0, le=1000)
    force: bool = False


# ------------------------------------------------------------------ per-user rate limit

_hits: dict[str, deque] = defaultdict(deque)
_hits_lock = threading.Lock()


def _check_rate_limit(user_id: str, role: str) -> int | None:
    """Sliding 60 s window per user. Returns seconds to wait if limited, else None."""
    limit = config.AI_RATE_LIMIT_ADMIN_PER_MINUTE if role == "ADMIN" else config.AI_RATE_LIMIT_PER_MINUTE
    now = time.monotonic()
    with _hits_lock:
        window = _hits[user_id]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= limit:
            return int(60 - (now - window[0])) + 1
        window.append(now)
    return None


# ------------------------------------------------------------------ request context + response/audit

@dataclass
class Ctx:
    user_id: str
    role: str
    endpoint: str
    started: float = field(default_factory=time.perf_counter)
    template: prompts.PromptTemplate | None = None
    params: dict = field(default_factory=dict)
    masked_question: str = ""
    pii: list = field(default_factory=list)
    usage: llm.Usage = field(default_factory=llm.Usage)
    retrieved: list = field(default_factory=list)
    top_score: float | None = None
    tool_calls: list = field(default_factory=list)
    input_reasons: list = field(default_factory=list)

    @property
    def latency_ms(self) -> float:
        return round((time.perf_counter() - self.started) * 1000, 1)


def _audit(ctx: Ctx, outcome: str, *, confidence=None, escalated=False, error_code=None, details=None) -> None:
    try:
        store.audit(user_id=ctx.user_id, user_role=ctx.role, correlation_id=correlation_id_var.get(),
                    endpoint=ctx.endpoint, prompt_template=ctx.template.id if ctx.template else None,
                    prompt_version=ctx.template.version if ctx.template else None,
                    model_deployment=config.CHAT_DEPLOYMENT, embedding_deployment=config.EMBEDDING_DEPLOYMENT,
                    parameters=ctx.params or None, prompt_tokens=ctx.usage.prompt_tokens,
                    completion_tokens=ctx.usage.completion_tokens, total_tokens=ctx.usage.total_tokens,
                    embedding_tokens=ctx.usage.embedding_tokens, estimated_cost_usd=ctx.usage.cost_usd,
                    latency_ms=ctx.latency_ms, retrieved_sources=ctx.retrieved or None, top_score=ctx.top_score,
                    guardrail_outcome=outcome, guardrail_details={"input": ctx.input_reasons, **(details or {})},
                    pii_types=ctx.pii or None, tool_calls=ctx.tool_calls or None, confidence=confidence,
                    escalated=escalated, masked_question=ctx.masked_question, error_code=error_code)
    except Exception:
        log.exception("audit write failed")
    log_event(log, "ai request audited", endpoint=ctx.endpoint, user_id=ctx.user_id, outcome=outcome,
              prompt=ctx.template.ref if ctx.template else None, usage=ctx.usage.as_dict(), pii_masked=ctx.pii,
              escalated=escalated, latency_ms=ctx.latency_ms)


def _finish(ctx: Ctx, outcome: str, answer: str, *, confidence: float = 0.0, found: bool = False,
            sources: list | None = None, escalation: dict | None = None, details: dict | None = None,
            extra: dict | None = None) -> dict:
    _audit(ctx, outcome, confidence=confidence, escalated=bool(escalation), details=details)
    body = {"answer": answer, "sources": sources or [], "confidence": round(confidence, 2), "found": found,
            "escalation": escalation, "disclaimer": config.DISCLAIMER,
            "guardrails": {"outcome": outcome, "pii_masked": ctx.pii, "input_checks": ctx.input_reasons,
                           "masked_question": ctx.masked_question},
            "usage": ctx.usage.as_dict(),
            "prompt": {"template": ctx.template.id, "version": ctx.template.version} if ctx.template else None,
            "model": config.CHAT_DEPLOYMENT, "parameters": ctx.params, "latency_ms": ctx.latency_ms,
            "correlation_id": correlation_id_var.get()}
    if extra:
        body.update(extra)
    return body


def _escalate(ctx: Ctx, reason: str) -> dict:
    ref = store.create_escalation(ctx.user_id, correlation_id_var.get(), reason, ctx.masked_question)
    log_event(log, "escalated to human", level=30, reference=ref, reason=reason, user_id=ctx.user_id)
    return {"escalated": True, "reference": ref, "reason": reason,
            "message": f"Your question has been passed to our customer support team (reference {ref}). "
                       "A colleague will contact you through your registered channel within one working day."}


def _model_params(effort: str | None) -> dict:
    """Record what is actually sent: reasoning models ignore temperature/top_p and use reasoning_effort."""
    if config.chat_is_reasoning():
        return {"model_type": "reasoning", "reasoning_effort": effort or config.REASONING_EFFORT,
                "sampling": "temperature/top_p fixed by the model; not sent"}
    return {"model_type": "standard"}


def _start(request: Request, endpoint: str, question: str) -> Ctx:
    user_id, role = require_user(request)
    ctx = Ctx(user_id=user_id, role=role, endpoint=endpoint)
    wait = _check_rate_limit(user_id, role)
    if wait:
        ctx.masked_question = gr.mask_pii(question[:500])[0]
        _audit(ctx, "RATE_LIMITED")
        raise ApiError(429, "RATE_LIMITED", f"AI request limit reached; try again in {wait}s", {"retry_after_s": wait})
    if len(question) > config.MAX_INPUT_CHARS:
        ctx.masked_question = gr.mask_pii(question[:500])[0]
        _audit(ctx, "INPUT_TOO_LARGE")
        raise ApiError(413, "INPUT_TOO_LARGE",
                       f"Questions are limited to {config.MAX_INPUT_CHARS} characters (received {len(question)})")
    return ctx


def _input_guard(ctx: Ctx, question: str) -> dict | None:
    """Apply input guardrails; return a finished response if the request must not reach the model."""
    check = gr.check_input(question)
    ctx.masked_question, ctx.pii, ctx.input_reasons = check.masked_text, check.pii_types, check.reasons
    if check.pii_types:
        log_event(log, "PII masked in input", pii_types=check.pii_types, user_id=ctx.user_id)
    if check.outcome == "BLOCKED_INJECTION":
        log_event(log, "prompt injection blocked", level=30, user_id=ctx.user_id, patterns=check.reasons)
        return _finish(ctx, check.outcome, gr.REFUSAL_MESSAGES[check.outcome])
    if check.outcome == "ESCALATION_REQUESTED":
        esc = _escalate(ctx, "customer_requested_human")
        return _finish(ctx, check.outcome, esc["message"], escalation=esc)
    if not check.allowed:
        log_event(log, "request refused by scope guardrail", outcome=check.outcome, user_id=ctx.user_id)
        return _finish(ctx, check.outcome, gr.REFUSAL_MESSAGES[check.outcome])
    return None


def _run(ctx: Ctx, fn):
    """Map model/RAG failures to structured errors, auditing them first."""
    try:
        return fn()
    except llm.ContentFiltered as exc:
        return _finish(ctx, "CONTENT_FILTERED",
                       "I can't help with that request because it was flagged by the content safety filter. "
                       "Please rephrase your banking question.", details={"filtered": exc.where})
    except (llm.LLMError, rag.RagError, prompts.PromptError) as exc:
        status, code, message = getattr(exc, "status", 500), getattr(exc, "code", "PROMPT_ERROR"), str(exc)
        if isinstance(exc, prompts.PromptError):
            status = 500
        _audit(ctx, "ERROR", error_code=code)
        raise ApiError(status, code, message)


# ------------------------------------------------------------------ policy & product Q&A (RAG)

@app.post("/ai/chat")
def chat(body: ChatIn, request: Request):
    ctx = _start(request, "/ai/chat", body.question)
    ov = body.overrides or Overrides()
    if body.overrides and ctx.role != "ADMIN":
        raise ApiError(403, "FORBIDDEN", "Experiment overrides are ADMIN only")

    def work():
        if ov.use_rag:
            ctx.template = prompts.load("rag_answer", ov.prompt_version or config.PROMPT_RAG_VERSION)
        else:
            ctx.template = prompts.load("model_only", "1")
        ctx.params = {"temperature": ov.temperature if ov.temperature is not None else config.TEMPERATURE,
                      "top_p": ov.top_p if ov.top_p is not None else config.TOP_P,
                      "max_tokens": ov.max_tokens or config.MAX_OUTPUT_TOKENS,
                      "top_k": ov.top_k or config.TOP_K,
                      "threshold": ov.threshold if ov.threshold is not None else config.SIMILARITY_THRESHOLD,
                      "collection": ov.collection or config.QDRANT_COLLECTION, "use_rag": ov.use_rag,
                      **_model_params(ov.reasoning_effort)}
        if (blocked := _input_guard(ctx, body.question)) is not None:
            return blocked

        passing: list[rag.Hit] = []
        retrieval_info = {}
        if ov.use_rag:
            # Mask placeholders carry no meaning and dilute the embedding, so they are dropped for retrieval only.
            retrieval_query = re.sub(r"\s*\[[A-Z_]+_MASKED\]\s*", " ", ctx.masked_question).strip() or ctx.masked_question
            hits, passing, tokens = rag.retrieve(retrieval_query, top_k=ctx.params["top_k"],
                                                 threshold=ctx.params["threshold"], collection=ctx.params["collection"])
            ctx.usage.add_embedding(tokens)
            ctx.retrieved = [h.citation() for h in hits]
            ctx.top_score = round(hits[0].score, 4) if hits else None
            retrieval_info = {"retrieval": {"threshold": ctx.params["threshold"], "top_k": ctx.params["top_k"],
                                            "candidates": ctx.retrieved, "passing": len(passing)}}
            if not passing:
                # Nothing relevant enough: answer safely WITHOUT asking the model to guess.
                return _finish(ctx, "NOT_FOUND", config.NOT_FOUND_ANSWER, extra=retrieval_info)
            context = rag.build_context(passing)
        else:
            context = "(no documents supplied)"

        messages = ctx.template.messages(context=context, question=ctx.masked_question)
        result = llm.chat(messages, purpose="rag_answer", temperature=ctx.params["temperature"],
                          top_p=ctx.params["top_p"], max_tokens=ctx.params["max_tokens"], json_mode=True,
                          reasoning_effort=ov.reasoning_effort)
        ctx.usage.add_chat_result(result.usage)
        raw = result.message.content or ""
        parsed = gr.parse_rag_answer(raw)
        format_repaired = False
        if parsed is None:  # one repair attempt, then fail safe
            log_event(log, "model output failed JSON validation; retrying once", level=30)
            repair = messages + [{"role": "assistant", "content": raw},
                                 {"role": "user", "content": "Your reply was not valid JSON with the keys answer, "
                                  "sources, confidence and found. Reply again with only that JSON object."}]
            result = llm.chat(repair, purpose="rag_answer_repair", temperature=0, top_p=1,
                              max_tokens=ctx.params["max_tokens"], json_mode=True)
            ctx.usage.add_chat_result(result.usage)
            parsed, format_repaired = gr.parse_rag_answer(result.message.content or ""), True
        extra = {**retrieval_info, "format": {"valid_json": parsed is not None, "repaired": format_repaired}}
        if parsed is None:
            esc = _escalate(ctx, "invalid_model_output")
            return _finish(ctx, "FORMAT_INVALID", config.NOT_FOUND_ANSWER, escalation=esc, extra=extra)
        if gr.leaks_system_prompt(parsed.answer):
            log_event(log, "output blocked: system prompt leakage", level=30)
            return _finish(ctx, "BLOCKED_OUTPUT_LEAK", gr.REFUSAL_MESSAGES["BLOCKED_INJECTION"], extra=extra)

        answer, out_pii = gr.mask_output(parsed.answer)
        details = {"output_pii_masked": out_pii} if out_pii else {}
        if not ov.use_rag:  # E5 baseline only - never used for customers
            return _finish(ctx, "UNGROUNDED_EXPERIMENT", answer, confidence=parsed.confidence, found=parsed.found,
                           details=details, extra=extra)
        if not parsed.found:
            return _finish(ctx, "NOT_FOUND", config.NOT_FOUND_ANSWER, details=details, extra=extra)
        by_label = {h.label: h for h in passing}
        cited = [by_label[s].citation() for s in dict.fromkeys(parsed.sources) if s in by_label]
        if not cited:  # grounding rule: no source, no answer
            log_event(log, "output blocked: answer had no valid source", level=30, model_sources=parsed.sources)
            return _finish(ctx, "BLOCKED_UNGROUNDED", config.NOT_FOUND_ANSWER, details=details, extra=extra)
        escalation = None
        if parsed.confidence < config.ESCALATION_CONFIDENCE:
            escalation = _escalate(ctx, f"low_confidence_{parsed.confidence:.2f}")
        return _finish(ctx, "ANSWERED", answer, confidence=parsed.confidence, found=True, sources=cited,
                       escalation=escalation, details=details, extra=extra)

    return _run(ctx, work)


# ------------------------------------------------------------------ transaction explanation (function calling)

@app.post("/ai/explain-transactions")
def explain_transactions(body: ExplainIn, request: Request):
    ctx = _start(request, "/ai/explain-transactions", body.question)

    def work():
        ctx.template = prompts.load("explain_transactions", config.PROMPT_EXPLAIN_VERSION)
        ctx.params = {"temperature": config.EXPLAIN_TEMPERATURE, "top_p": config.TOP_P,
                      "max_tokens": config.EXPLAIN_MAX_TOKENS, "tools": [t["function"]["name"] for t in tools.TOOL_SPECS],
                      **_model_params(None)}
        if (blocked := _input_guard(ctx, body.question)) is not None:
            return blocked
        hint = f"The customer selected account {body.account_id}." if body.account_id else \
            "The customer did not select an account; use list_my_accounts if needed."
        messages = ctx.template.messages(question=ctx.masked_question, account_hint=hint)
        final = None
        for _ in range(config.MAX_TOOL_ROUNDS):
            result = llm.chat(messages, purpose="explain_transactions", temperature=ctx.params["temperature"],
                              top_p=ctx.params["top_p"], max_tokens=ctx.params["max_tokens"], tools=tools.TOOL_SPECS)
            ctx.usage.add_chat_result(result.usage)
            msg = result.message
            if not msg.tool_calls:
                final = msg.content or ""
                break
            messages.append({"role": "assistant", "content": msg.content, "tool_calls": [
                {"id": tc.id, "type": "function", "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                for tc in msg.tool_calls]})
            for tc in msg.tool_calls:
                data, trace = tools.execute(tc.function.name, tc.function.arguments, ctx.user_id)
                ctx.tool_calls.append(trace)
                log_event(log, "tool call executed", **trace)
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(data, default=str)})
        if final is None:
            return _finish(ctx, "TOOL_LOOP_LIMIT", "I couldn't complete that request. Please try again.",
                           extra={"tool_calls": ctx.tool_calls})
        if gr.leaks_system_prompt(final):
            return _finish(ctx, "BLOCKED_OUTPUT_LEAK", gr.REFUSAL_MESSAGES["BLOCKED_INJECTION"])
        answer, out_pii = gr.mask_output(final)
        denied = any(t["status"] == "access_denied" for t in ctx.tool_calls)
        outcome = "TOOL_ACCESS_DENIED" if denied else "ANSWERED"
        used_data = any(t["tool"] == "get_recent_transactions" and t["status"] == "ok" for t in ctx.tool_calls)
        sources = [{"label": "tool", "document": "get_recent_transactions (transaction-service)",
                    "account": t.get("arguments", {}).get("account_id")} for t in ctx.tool_calls
                   if t["tool"] == "get_recent_transactions" and t["status"] == "ok"]
        return _finish(ctx, outcome, answer, confidence=0.9 if used_data else 0.3, found=used_data, sources=sources,
                       details={"output_pii_masked": out_pii} if out_pii else None,
                       extra={"tool_calls": ctx.tool_calls})

    return _run(ctx, work)


# ------------------------------------------------------------------ ingestion & admin views

@app.post("/ai/ingest")
def ingest(request: Request, body: IngestIn | None = None):
    user_id, role = require_user(request)
    if role != "ADMIN":
        raise ApiError(403, "FORBIDDEN", "ADMIN role required")
    body = body or IngestIn()
    try:
        return rag.ingest(collection=body.collection, chunk_size=body.chunk_size_tokens,
                          chunk_overlap=body.chunk_overlap_tokens, force=body.force, user_id=user_id,
                          correlation_id=correlation_id_var.get())
    except (llm.LLMError, rag.RagError) as exc:
        raise ApiError(exc.status, exc.code, exc.message)
    except ValueError as exc:
        raise ApiError(422, "VALIDATION_ERROR", str(exc))


def _require_admin(request: Request) -> None:
    if require_user(request)[1] != "ADMIN":
        raise ApiError(403, "FORBIDDEN", "ADMIN role required")


@app.get("/ai/stats")
def stats(request: Request):
    _require_admin(request)
    collections = {c.name: rag.collection_count(c.name) for c in rag.qdrant().get_collections().collections}
    docs = store.query("SELECT collection, document_name, blob_path, pages, chunk_count, chunk_config, uploaded_at, "
                       "ingested_at FROM ingested_documents ORDER BY collection, document_name")
    runs = store.query("SELECT id, started_at, collection, chunk_config, report->'vector_count' AS vector_count, "
                       "report->'documents' AS documents FROM ingestion_runs ORDER BY started_at DESC LIMIT 5")
    return {"vector_collections": collections, "documents": docs, "recent_ingestion_runs": runs}


@app.get("/ai/audit")
def audit_log(request: Request, limit: int = Query(default=20, ge=1, le=200), outcome: str | None = None):
    _require_admin(request)
    sql = "SELECT * FROM ai_audit"
    params: list = []
    if outcome:
        sql += " WHERE guardrail_outcome = %s"
        params.append(outcome.upper())
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(limit)
    return {"entries": store.query(sql, params)}


@app.get("/ai/usage")
def usage(request: Request, since_hours: int = Query(default=24 * 30, ge=1)):
    """Token usage and cost estimate from the audit log (prices from env, USD per 1M tokens)."""
    _require_admin(request)
    rows = store.query(
        """SELECT endpoint, count(*) AS requests,
                  count(*) FILTER (WHERE total_tokens > 0) AS model_calls,
                  coalesce(round(avg(prompt_tokens) FILTER (WHERE total_tokens > 0), 1), 0) AS avg_prompt_tokens,
                  coalesce(round(avg(completion_tokens) FILTER (WHERE total_tokens > 0), 1), 0) AS avg_completion_tokens,
                  coalesce(round(avg(embedding_tokens) FILTER (WHERE embedding_tokens > 0), 1), 0) AS avg_embedding_tokens,
                  coalesce(sum(total_tokens), 0) AS total_chat_tokens,
                  coalesce(sum(embedding_tokens), 0) AS total_embedding_tokens,
                  coalesce(sum(estimated_cost_usd), 0) AS total_cost_usd,
                  coalesce(avg(estimated_cost_usd), 0) AS avg_cost_per_request_usd,
                  coalesce(avg(estimated_cost_usd) FILTER (WHERE guardrail_outcome = 'ANSWERED'), 0) AS avg_cost_per_answer_usd,
                  coalesce(round(avg(latency_ms), 1), 0) AS avg_latency_ms
           FROM ai_audit WHERE ts > now() - make_interval(hours => %s) GROUP BY endpoint ORDER BY endpoint""",
        (since_hours,))
    for r in rows:
        r["cost_per_1000_questions_usd"] = round(float(r["avg_cost_per_request_usd"]) * 1000, 4)
        r["cost_per_1000_answered_questions_usd"] = round(float(r["avg_cost_per_answer_usd"]) * 1000, 4)
    outcomes = store.query("SELECT guardrail_outcome, count(*) AS n FROM ai_audit WHERE ts > now() - make_interval(hours => %s) "
                           "GROUP BY 1 ORDER BY 2 DESC", (since_hours,))
    return {"window_hours": since_hours, "prices_usd_per_1m_tokens": config.public_settings()["price_usd_per_1m"],
            "by_endpoint": rows, "by_outcome": outcomes,
            "note": "Cost = tokens x configured price. Verify prices against the current Azure OpenAI price list."}


@app.get("/ai/config")
def active_config(request: Request):
    _require_admin(request)
    return {"settings": config.public_settings(), "prompts_available": prompts.available()}


@app.post("/ai/eval/judge")
def eval_judge(body: JudgeIn, request: Request):
    """LLM-as-judge for the offline experiment runner (ADMIN only, audited like every model call)."""
    user_id, role = require_user(request)
    if role != "ADMIN":
        raise ApiError(403, "FORBIDDEN", "ADMIN role required")
    ctx = Ctx(user_id=user_id, role=role, endpoint="/ai/eval/judge", masked_question=gr.mask_pii(body.question)[0])

    def work():
        ctx.template = prompts.load("eval_judge", "1")
        ctx.params = {"temperature": 0.0, "top_p": 1.0, "max_tokens": 300}
        messages = ctx.template.messages(question=body.question, reference=body.reference,
                                         source_text=body.source_text, answer=body.answer)
        result = llm.chat(messages, purpose="eval_judge", temperature=0.0, top_p=1.0, max_tokens=300, json_mode=True)
        ctx.usage.add_chat_result(result.usage)
        try:
            verdict = json.loads(result.message.content or "{}")
        except ValueError:
            verdict = {"error": "judge returned invalid JSON"}
        _audit(ctx, "EVAL")
        return {"verdict": verdict, "usage": ctx.usage.as_dict()}

    return _run(ctx, work)
