"""Azure OpenAI client wrapper.

* Chat completions and embeddings through the Azure OpenAI API (endpoint, key, deployments from env).
* Retry with exponential back-off + jitter on 429 (honours Retry-After), timeouts, connection errors and 5xx.
* Content-filter results (prompt blocked with 400 / completion stopped with finish_reason=content_filter)
  raise ContentFiltered so callers can answer gracefully.
* Every call logs prompt/completion/total tokens read from the response `usage` field, plus latency and cost.
"""
import random
import time
from dataclasses import dataclass, field

import openai
from openai import AzureOpenAI

import config
from common import get_logger, log_event

log = get_logger("llm")
_client: AzureOpenAI | None = None


class LLMError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class ContentFiltered(LLMError):
    def __init__(self, where: str, categories: dict | None = None):
        super().__init__(200, "CONTENT_FILTERED", f"Azure OpenAI content filter triggered on the {where}")
        self.where, self.categories = where, categories or {}


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    embedding_tokens: int = 0
    reasoning_tokens: int = 0
    calls: int = 0

    def add_chat(self, u) -> None:
        if u is None:
            return
        self.prompt_tokens += u.prompt_tokens or 0
        self.completion_tokens += u.completion_tokens or 0
        self.total_tokens += u.total_tokens or 0
        details = getattr(u, "completion_tokens_details", None)
        self.reasoning_tokens += (getattr(details, "reasoning_tokens", 0) or 0) if details else 0
        self.calls += 1

    def add_chat_result(self, other: "Usage") -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.calls += other.calls

    def add_embedding(self, tokens: int) -> None:
        self.embedding_tokens += tokens
        self.calls += 1

    @property
    def cost_usd(self) -> float:
        return round(cost(self.prompt_tokens, self.completion_tokens, self.embedding_tokens), 8)

    def as_dict(self) -> dict:
        return {"prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
                "total_tokens": self.total_tokens, "reasoning_tokens": self.reasoning_tokens,
                "embedding_tokens": self.embedding_tokens,
                "model_calls": self.calls, "estimated_cost_usd": self.cost_usd}


@dataclass
class ChatResult:
    message: object
    finish_reason: str
    latency_ms: float
    attempts: int
    usage: Usage = field(default_factory=Usage)


def cost(prompt_tokens: int, completion_tokens: int, embedding_tokens: int = 0) -> float:
    return (prompt_tokens * config.PRICE_INPUT_PER_1M + completion_tokens * config.PRICE_OUTPUT_PER_1M
            + embedding_tokens * config.PRICE_EMBEDDING_PER_1M) / 1_000_000


def client() -> AzureOpenAI:
    global _client
    if not config.azure_openai_configured():
        raise LLMError(503, "AI_NOT_CONFIGURED", "Azure OpenAI is not configured (see README, .env)")
    if _client is None:
        # SDK retries disabled: retry policy is implemented (and logged) below.
        _client = AzureOpenAI(azure_endpoint=config.AOAI_ENDPOINT, api_key=config.AOAI_KEY,
                              api_version=config.AOAI_API_VERSION, timeout=config.OPENAI_TIMEOUT_SECONDS,
                              max_retries=0)
    return _client


def _retry_after(exc: Exception) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    for name in ("retry-after-ms", "retry-after"):
        value = headers.get(name)
        if value:
            try:
                return float(value) / (1000 if name.endswith("ms") else 1)
            except ValueError:
                pass
    return None


def _backoff(attempt: int, exc: Exception) -> float:
    hinted = _retry_after(exc)
    if hinted is not None:
        return min(hinted, config.OPENAI_BACKOFF_MAX_SECONDS)
    delay = min(config.OPENAI_BACKOFF_MAX_SECONDS, config.OPENAI_BACKOFF_BASE_SECONDS * (2 ** attempt))
    return delay * (0.5 + random.random() / 2)  # jitter


def _is_content_filter(exc: openai.BadRequestError) -> bool:
    body = exc.body if isinstance(exc.body, dict) else {}
    err = body.get("error", body) if isinstance(body, dict) else {}
    return (getattr(exc, "code", None) == "content_filter" or (isinstance(err, dict) and err.get("code") == "content_filter")
            or "content management policy" in str(exc).lower())


def with_retries(fn, purpose: str, sleep=time.sleep):
    """Run fn() with the retry policy. Returns (result, attempts)."""
    last: Exception | None = None
    for attempt in range(config.OPENAI_MAX_RETRIES + 1):
        try:
            return fn(), attempt + 1
        except openai.BadRequestError as exc:
            if _is_content_filter(exc):
                log_event(log, "content filter blocked prompt", level=30, purpose=purpose)
                raise ContentFiltered("prompt")
            raise LLMError(502, "AI_BAD_REQUEST", "Azure OpenAI rejected the request") from exc
        except (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError) as exc:
            raise LLMError(502, "AI_CONFIGURATION_ERROR",
                           f"Azure OpenAI configuration problem ({type(exc).__name__}); check key, endpoint and deployment names") from exc
        except (openai.RateLimitError, openai.APITimeoutError, openai.APIConnectionError, openai.InternalServerError) as exc:
            last = exc
            if attempt == config.OPENAI_MAX_RETRIES:
                break
            delay = _backoff(attempt, exc)
            log_event(log, "azure openai call failed; retrying", level=30, purpose=purpose, attempt=attempt + 1,
                      error=type(exc).__name__, retry_in_s=round(delay, 2))
            sleep(delay)
    if isinstance(last, openai.RateLimitError):
        raise LLMError(429, "AI_RATE_LIMITED", "The AI model is busy (rate limited). Please try again shortly.")
    if isinstance(last, openai.APITimeoutError):
        raise LLMError(504, "AI_TIMEOUT", "The AI model did not respond in time. Please try again.")
    raise LLMError(503, "AI_UNAVAILABLE", "The AI model is temporarily unavailable. Please try again.")


def chat(messages: list[dict], *, purpose: str, temperature: float, top_p: float, max_tokens: int,
         json_mode: bool = False, tools: list | None = None, reasoning_effort: str | None = None) -> ChatResult:
    reasoning = config.chat_is_reasoning()
    if reasoning:
        # Reasoning models: temperature/top_p are fixed by the service; the completion budget must also cover
        # hidden reasoning tokens, otherwise the visible answer can be empty.
        effort = reasoning_effort or config.REASONING_EFFORT
        kwargs = dict(model=config.CHAT_DEPLOYMENT, messages=messages,
                      max_completion_tokens=max_tokens + config.REASONING_TOKEN_BUDGET, reasoning_effort=effort)
    else:
        effort = None
        kwargs = dict(model=config.CHAT_DEPLOYMENT, messages=messages, temperature=temperature, top_p=top_p,
                      max_tokens=max_tokens)
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    start = time.perf_counter()
    response, attempts = with_retries(lambda: client().chat.completions.create(**kwargs), purpose)
    latency = round((time.perf_counter() - start) * 1000, 1)
    choice = response.choices[0] if response.choices else None
    finish = getattr(choice, "finish_reason", None) or "content_filter"
    usage = Usage()
    usage.add_chat(response.usage)
    log_event(log, "chat completion", purpose=purpose, deployment=config.CHAT_DEPLOYMENT,
              prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
              reasoning_tokens=usage.reasoning_tokens, total_tokens=usage.total_tokens, latency_ms=latency,
              attempts=attempts, finish_reason=finish, cost_usd=usage.cost_usd,
              **({"reasoning_effort": effort, "max_completion_tokens": kwargs["max_completion_tokens"]} if reasoning
                 else {"temperature": temperature, "top_p": top_p, "max_tokens": max_tokens}))
    if finish == "content_filter":
        raise ContentFiltered("completion", getattr(choice, "content_filter_results", None) if choice else None)
    return ChatResult(message=choice.message, finish_reason=finish, latency_ms=latency, attempts=attempts, usage=usage)


def embed(texts: list[str], *, purpose: str) -> tuple[list[list[float]], int]:
    start = time.perf_counter()
    response, attempts = with_retries(
        lambda: client().embeddings.create(model=config.EMBEDDING_DEPLOYMENT, input=texts), purpose)
    tokens = response.usage.total_tokens if response.usage else 0
    log_event(log, "embedding", purpose=purpose, deployment=config.EMBEDDING_DEPLOYMENT, inputs=len(texts),
              total_tokens=tokens, latency_ms=round((time.perf_counter() - start) * 1000, 1), attempts=attempts,
              cost_usd=round(cost(0, 0, tokens), 8))
    return [d.embedding for d in sorted(response.data, key=lambda d: d.index)], tokens
