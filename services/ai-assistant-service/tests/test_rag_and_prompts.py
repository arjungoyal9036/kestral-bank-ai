"""Chunking (token based, overlap, page tracking) and versioned prompt loading."""
import pytest

import prompts
import rag


def test_chunking_overlap_and_pages():
    pages = [(1, " ".join(f"w{i}" for i in range(400))), (2, " ".join(f"w{i}" for i in range(400, 800)))]
    chunks = rag.chunk_pages(pages, size=300, overlap=50)
    assert len(chunks) >= 3
    assert all(c.tokens <= 300 for c in chunks)
    assert chunks[0].page_start == 1 and chunks[-1].page_end == 2
    assert any(c.page_start == 1 and c.page_end == 2 for c in chunks)   # a chunk spanning the page break
    tail = chunks[0].text.split()[-5:]
    assert " ".join(tail) in chunks[1].text[:400]                         # overlap carried into next chunk


def test_chunking_rejects_bad_config():
    with pytest.raises(ValueError):
        rag.chunk_pages([(1, "x")], size=100, overlap=100)


def test_txt_pages_split_on_form_feed():
    pages = rag.extract_pages("p.txt", "page one text\fpage two text\f\f".encode())
    assert pages == [(1, "page one text"), (2, "page two text")]


def test_prompt_templates_load_with_versions():
    for version in ("0", "1", "2", "3"):
        t = prompts.load("rag_answer", version)
        assert t.version == version
    active = prompts.load("rag_answer", "2")
    assert active.few_shot, "v2 must contain few-shot examples"
    assert "answer only from the provided context" in active.system.lower()
    msgs = active.messages(context="[S1] x", question="q?")
    assert msgs[0]["role"] == "system" and msgs[-1]["content"].endswith("q?")
    assert len(msgs) == 2 + 2 * len(active.few_shot)
    assert prompts.load("explain_transactions", "1").id == "explain_transactions"


def test_missing_prompt_version_errors():
    with pytest.raises(prompts.PromptError):
        prompts.load("rag_answer", "99")


def test_explain_prompt_v2_loads():
    tpl = prompts.load("explain_transactions", "2")
    assert str(tpl.version) == "2" and "summary" in tpl.system


def test_transaction_summary_is_computed_in_code():
    import tools
    rows = [  # newest first, as transaction-service returns them
        {"signed_amount": -12500, "running_balance": 60500},
        {"signed_amount": -2000, "running_balance": 73000},
        {"signed_amount": 75000, "running_balance": 75000},
    ]
    s = tools.summarise_transactions(rows)
    assert s == {"count": 3, "money_in": 75000.0, "money_out": 14500.0, "net_change": 60500.0,
                 "balance_before": 0.0, "balance_after": 60500.0}
    assert tools.summarise_transactions([])["count"] == 0
