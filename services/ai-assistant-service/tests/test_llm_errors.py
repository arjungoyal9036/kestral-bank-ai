"""Azure OpenAI error handling: 429 with back-off, timeout, content filter, auth errors."""
import httpx
import openai
import pytest

import config
import llm

REQ = httpx.Request("POST", "https://example.openai.azure.com/openai/deployments/x/chat/completions")


def _resp(status, headers=None, json_body=None):
    return httpx.Response(status, request=REQ, headers=headers or {}, json=json_body or {"error": {"message": "x"}})


def rate_limit(retry_after="2"):
    return openai.RateLimitError("rate limited", response=_resp(429, {"retry-after": retry_after}), body=None)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_MAX_RETRIES", 3)
    monkeypatch.setattr(config, "OPENAI_BACKOFF_BASE_SECONDS", 1.0)


def test_retries_429_then_succeeds_and_honours_retry_after():
    calls, sleeps = [], []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise rate_limit("2")
        return "ok"

    result, attempts = llm.with_retries(fn, "test", sleep=sleeps.append)
    assert result == "ok" and attempts == 3
    assert sleeps == [2.0, 2.0]          # Retry-After header honoured


def test_exponential_backoff_without_retry_after():
    sleeps = []

    def fn():
        raise openai.APITimeoutError(request=REQ)

    with pytest.raises(llm.LLMError) as exc:
        llm.with_retries(fn, "test", sleep=sleeps.append)
    assert exc.value.status == 504 and exc.value.code == "AI_TIMEOUT"
    assert len(sleeps) == 3
    # base * 2^attempt with 50-100% jitter: [0.5-1], [1-2], [2-4]
    assert 0.5 <= sleeps[0] <= 1 and 1 <= sleeps[1] <= 2 and 2 <= sleeps[2] <= 4


def test_429_exhausted_returns_rate_limited_error():
    with pytest.raises(llm.LLMError) as exc:
        llm.with_retries(lambda: (_ for _ in ()).throw(rate_limit("0")), "test", sleep=lambda s: None)
    assert exc.value.status == 429 and exc.value.code == "AI_RATE_LIMITED"


def test_server_error_retried():
    calls = []

    def fn():
        calls.append(1)
        if len(calls) == 1:
            raise openai.InternalServerError("boom", response=_resp(500), body=None)
        return "ok"

    assert llm.with_retries(fn, "test", sleep=lambda s: None) == ("ok", 2)


def test_prompt_content_filter_is_not_retried():
    body = {"error": {"code": "content_filter", "message": "The response was filtered due to the prompt triggering "
                      "Azure OpenAI's content management policy."}}
    calls = []

    def fn():
        calls.append(1)
        raise openai.BadRequestError("filtered", response=_resp(400, json_body=body), body=body["error"])

    with pytest.raises(llm.ContentFiltered) as exc:
        llm.with_retries(fn, "test", sleep=lambda s: None)
    assert exc.value.where == "prompt" and len(calls) == 1


def test_auth_error_is_configuration_error_not_retried():
    calls = []

    def fn():
        calls.append(1)
        raise openai.AuthenticationError("bad key", response=_resp(401), body=None)

    with pytest.raises(llm.LLMError) as exc:
        llm.with_retries(fn, "test", sleep=lambda s: None)
    assert exc.value.code == "AI_CONFIGURATION_ERROR" and len(calls) == 1


class _Choice:
    def __init__(self, finish):
        self.finish_reason, self.message, self.content_filter_results = finish, None, {"violence": {"filtered": True}}


class _Resp:
    def __init__(self, finish):
        self.choices = [_Choice(finish)]
        self.usage = type("U", (), {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10})()


def test_completion_content_filter_raises(monkeypatch):
    class FakeClient:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    return _Resp("content_filter")
    monkeypatch.setattr(llm, "client", lambda: FakeClient)
    with pytest.raises(llm.ContentFiltered) as exc:
        llm.chat([{"role": "user", "content": "x"}], purpose="t", temperature=0, top_p=1, max_tokens=10)
    assert exc.value.where == "completion"


def test_cost_calculation(monkeypatch):
    monkeypatch.setattr(config, "PRICE_INPUT_PER_1M", 0.15)
    monkeypatch.setattr(config, "PRICE_OUTPUT_PER_1M", 0.60)
    monkeypatch.setattr(config, "PRICE_EMBEDDING_PER_1M", 0.02)
    assert llm.cost(1_000_000, 0, 0) == pytest.approx(0.15)
    assert llm.cost(3200, 180, 20) == pytest.approx(0.0005884)


class _OkResp:
    def __init__(self):
        msg = type("M", (), {"content": "{}", "tool_calls": None})()
        self.choices = [type("C", (), {"finish_reason": "stop", "message": msg})()]
        details = type("D", (), {"reasoning_tokens": 64})()
        self.usage = type("U", (), {"prompt_tokens": 100, "completion_tokens": 90, "total_tokens": 190,
                                    "completion_tokens_details": details})()


def _capture(monkeypatch):
    sent = {}

    class FakeClient:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    sent.update(kwargs)
                    return _OkResp()
    monkeypatch.setattr(llm, "client", lambda: FakeClient)
    return sent


def test_reasoning_model_request_shape(monkeypatch):
    monkeypatch.setattr(config, "CHAT_DEPLOYMENT", "gpt-5-nano")
    monkeypatch.setattr(config, "CHAT_MODEL_TYPE", "auto")
    sent = _capture(monkeypatch)
    result = llm.chat([{"role": "user", "content": "x"}], purpose="t", temperature=0.1, top_p=1, max_tokens=500)
    assert "temperature" not in sent and "top_p" not in sent and "max_tokens" not in sent
    assert sent["max_completion_tokens"] == 500 + config.REASONING_TOKEN_BUDGET
    assert sent["reasoning_effort"] == config.REASONING_EFFORT
    assert result.usage.reasoning_tokens == 64


def test_standard_model_request_shape(monkeypatch):
    monkeypatch.setattr(config, "CHAT_DEPLOYMENT", "gpt-4.1-nano")
    monkeypatch.setattr(config, "CHAT_MODEL_TYPE", "auto")
    sent = _capture(monkeypatch)
    llm.chat([{"role": "user", "content": "x"}], purpose="t", temperature=0.1, top_p=1, max_tokens=500)
    assert sent["temperature"] == 0.1 and sent["max_tokens"] == 500 and "reasoning_effort" not in sent
