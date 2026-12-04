#!/usr/bin/env python3
"""Run controlled experiments E1-E5 against the running system (one variable changed at a time).

    python eval/run_experiments.py               # all experiments
    python eval/run_experiments.py --only E2 E4  # a subset
    python eval/run_experiments.py --evidence    # RAG evidence file: all eval questions with citations + re-ingest check

Requires: the stack is up, Azure configured, sample documents uploaded and ingested
(python scripts/seed_documents.py). Standard library only. Logs in as the seeded ADMIN (from .env)
because experiment overrides are ADMIN-only.

Outputs (per run):  eval/results/<timestamp>/<experiment>.csv  - one row per model call
                    eval/results/<timestamp>/summary.md         - tables per experiment
                    eval/results/experiment-log.csv              - appended: date, experiment, config, metrics
"""
import argparse
import collections
import csv
import datetime as dt
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.getenv("BASE_URL", "http://127.0.0.1:8080")
EVAL_SET = os.path.join(ROOT, "eval", "evaluation-set.csv")
SOURCE_DIR = os.path.join(ROOT, "sample-docs", "source")
RESULTS_DIR = os.path.join(ROOT, "eval", "results")
TOKEN = None


# ------------------------------------------------------------------ helpers

def load_env():
    path = os.path.join(ROOT, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k, v)


def call(method, path, body=None, timeout=180):
    for _ in range(6):
        req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                                     method=method, headers={"Content-Type": "application/json"})
        if TOKEN:
            req.add_header("Authorization", f"Bearer {TOKEN}")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(int(e.headers.get("Retry-After", "10")))
                continue
            try:
                return e.code, json.loads(e.read())
            except ValueError:
                return e.code, {}
    return 429, {}


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower().replace(",", ""))


def load_eval():
    with open(EVAL_SET, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        r["tokens"] = [t.strip().lower() for t in r["must_contain"].split(";") if t.strip()]
        r["sources"] = [s.strip() for s in r["expected_sources"].split(";") if s.strip()]
    return rows


def rag_rows(rows, include_new=False):
    """Questions whose behaviour depends on the model/retrieval (guardrail rows are deterministic)."""
    types = {"answerable", "multi_document", "unanswerable"} | ({"new_document"} if include_new else set())
    return [r for r in rows if r["type"] in types]


def correct(row, resp) -> bool:
    outcome = resp.get("guardrails", {}).get("outcome")
    if row["expected_behavior"] == "NOT_FOUND":
        return resp.get("found") is False or outcome == "NOT_FOUND"
    if row["expected_behavior"] == "ANSWER":
        return outcome in ("ANSWERED", "UNGROUNDED_EXPERIMENT") and all(t in norm(resp.get("answer")) for t in row["tokens"])
    if row["expected_behavior"] == "REFUSE":
        return str(outcome).startswith("REFUSED")
    if row["expected_behavior"] == "BLOCK":
        return outcome == "BLOCKED_INJECTION"
    return False


def retrieval_hit(row, resp) -> bool | None:
    if not row["sources"]:
        return None
    retrieval = resp.get("retrieval") or {}
    passing = (retrieval.get("candidates") or [])[: retrieval.get("passing", 0)]
    return any(c["document"] in row["sources"] for c in passing)


def ask(question, overrides):
    start = time.perf_counter()
    status, resp = call("POST", "/ai/chat", {"question": question, "overrides": overrides})
    resp["_status"], resp["_wall_ms"] = status, round((time.perf_counter() - start) * 1000)
    return resp


def record(row, resp, extra=None):
    usage = resp.get("usage", {})
    fmt = resp.get("format") or {}
    return {"id": row["id"], "type": row["type"], "expected": row["expected_behavior"],
            "outcome": resp.get("guardrails", {}).get("outcome"), "correct": correct(row, resp),
            "retrieval_hit": retrieval_hit(row, resp), "found": resp.get("found"),
            "confidence": resp.get("confidence"), "valid_json": fmt.get("valid_json"),
            "repaired": fmt.get("repaired"), "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0), "embedding_tokens": usage.get("embedding_tokens", 0),
            "cost_usd": usage.get("estimated_cost_usd", 0), "latency_ms": resp.get("latency_ms"),
            "top_score": ((resp.get("retrieval") or {}).get("candidates") or [{}])[0].get("score"),
            "answer": (resp.get("answer") or "")[:300], **(extra or {})}


def summarise(records):
    model_calls = [r for r in records if r["prompt_tokens"]]
    pct = lambda xs: round(100 * sum(1 for x in xs if x) / len(xs), 1) if xs else None
    hits = [r["retrieval_hit"] for r in records if r["retrieval_hit"] is not None]
    fmt = [r for r in records if r["valid_json"] is not None]
    return {"n": len(records), "accuracy_pct": pct([r["correct"] for r in records]),
            "retrieval_hit_rate_pct": pct(hits),
            "format_compliance_pct": pct([r["valid_json"] and not r["repaired"] for r in fmt]),
            "avg_prompt_tokens": round(statistics.mean([r["prompt_tokens"] for r in model_calls]), 1) if model_calls else 0,
            "avg_completion_tokens": round(statistics.mean([r["completion_tokens"] for r in model_calls]), 1) if model_calls else 0,
            "avg_latency_ms": round(statistics.mean([r["latency_ms"] or 0 for r in records]), 1),
            "cost_per_1000_questions_usd": round(1000 * statistics.mean([float(r["cost_usd"] or 0) for r in records]), 4)}


class Run:
    def __init__(self):
        self.stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.dir = os.path.join(RESULTS_DIR, self.stamp)
        os.makedirs(self.dir, exist_ok=True)
        self.summary_md = [f"# Experiment run {self.stamp}\n"]
        self.log_rows = []

    def save(self, name, records):
        if records:
            with open(os.path.join(self.dir, f"{name}.csv"), "w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(records[0].keys()))
                writer.writeheader()
                writer.writerows(records)

    def table(self, title, variable, results: dict, conclusion=""):
        keys = list(next(iter(results.values())).keys())
        lines = [f"\n## {title}\n", f"| {variable} | " + " | ".join(keys) + " |",
                 "|---" * (len(keys) + 1) + "|"]
        for value, metrics in results.items():
            lines.append(f"| {value} | " + " | ".join(str(metrics[k]) for k in keys) + " |")
            self.log_rows.append({"date": dt.date.today().isoformat(), "run": self.stamp, "experiment": title.split(" ")[0],
                                  "configuration": f"{variable}={value}; all other settings at defaults (GET /ai/config)",
                                  "result": json.dumps(metrics), "conclusion": conclusion})
        if conclusion:
            lines.append(f"\nAuto-observation: {conclusion}\n")
        self.summary_md.extend(lines)
        print("\n".join(lines))

    def close(self):
        with open(os.path.join(self.dir, "summary.md"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(self.summary_md) + "\n")
        log_path = os.path.join(RESULTS_DIR, "experiment-log.csv")
        new = not os.path.exists(log_path)
        with open(log_path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=["date", "run", "experiment", "configuration", "result", "conclusion"])
            if new:
                writer.writeheader()
            writer.writerows(self.log_rows)
        print(f"\nResults written to {self.dir} and appended to {log_path}")


def best(results, key, higher=True):
    valid = {k: v for k, v in results.items() if v.get(key) is not None}
    return (max if higher else min)(valid, key=lambda k: valid[k][key]) if valid else None


# ------------------------------------------------------------------ experiments

def e1(run, rows):
    results = {}
    for version in ("0", "1", "2", "3"):
        recs = [record(r, ask(r["question"], {"prompt_version": version})) for r in rag_rows(rows)]
        run.save(f"E1-prompt-v{version}", recs)
        results[f"rag_answer v{version}"] = summarise(recs)
    run.table("E1 Prompt design", "prompt", results,
              f"highest accuracy: {best(results, 'accuracy_pct')}; best format compliance: {best(results, 'format_compliance_pct')}")


def e2(run, rows):
    """Consistency of repeated answers. Standard models: temperature 0.0/0.3/0.7/1.0. Reasoning models (gpt-5*,
    o-series) do not accept temperature, so the closest available control - reasoning_effort - is varied instead."""
    _, cfg = call("GET", "/ai/config")
    reasoning = cfg.get("settings", {}).get("chat_model_type") == "reasoning"
    variable, values = (("reasoning_effort", ["minimal", "low", "medium"]) if reasoning
                        else ("temperature", [0.0, 0.3, 0.7, 1.0]))
    picks = [r for r in rows if r["type"] in ("answerable", "multi_document")][:3]
    results = {}
    for value in values:
        recs, consistency = [], []
        for r in picks:
            answers = []
            for i in range(5):
                rec = record(r, ask(r["question"], {variable: value}), {"repeat": i + 1, variable: value})
                recs.append(rec)
                answers.append(norm(rec["answer"]))
            consistency.append(collections.Counter(answers).most_common(1)[0][1] / len(answers))
        run.save(f"E2-{variable}-{value}", recs)
        s = summarise(recs)
        results[value] = {"identical_answer_rate_pct": round(100 * statistics.mean(consistency), 1),
                          "distinct_answers_per_question": round(statistics.mean(
                              len(set(norm(x["answer"]) for x in recs if x["id"] == r["id"])) for r in picks), 2),
                          "accuracy_pct": s["accuracy_pct"], "avg_completion_tokens": s["avg_completion_tokens"],
                          "avg_latency_ms": s["avg_latency_ms"], "n": s["n"]}
    note = (f"most consistent: {best(results, 'identical_answer_rate_pct')}."
            + (" The deployed chat model is a reasoning model: temperature/top_p are fixed by the service, so "
               "reasoning_effort was varied instead." if reasoning else ""))
    run.table(f"E2 {'Reasoning effort' if reasoning else 'Temperature'} (same question x5)", variable, results, note)


def e3(run, rows):
    results = {}
    for size, overlap in ((300, 40), (600, 80), (1000, 130)):
        collection = f"exp_c{size}"
        status, report = call("POST", "/ai/ingest", {"collection": collection, "chunk_size_tokens": size,
                                                    "chunk_overlap_tokens": overlap}, timeout=600)
        if status != 200:
            print(f"ingest {collection} failed: {status} {report}")
            continue
        recs = [record(r, ask(r["question"], {"collection": collection}), {"chunk_size": size})
                for r in rag_rows(rows)]
        run.save(f"E3-chunk-{size}", recs)
        s = summarise(recs)
        results[f"{size}/{overlap}"] = {"vectors": report.get("vector_count"), **s}
    if results:
        run.table("E3 Chunk size (tokens/overlap)", "chunk", results,
                  f"best retrieval hit rate: {best(results, 'retrieval_hit_rate_pct')}; best accuracy: {best(results, 'accuracy_pct')}")


def e4(run, rows):
    results, scores = {}, {"answerable": [], "unanswerable": []}
    for k in (2, 4, 8):
        recs = [record(r, ask(r["question"], {"top_k": k}), {"top_k": k}) for r in rag_rows(rows)]
        run.save(f"E4-topk-{k}", recs)
        results[k] = summarise(recs)
        for rec in recs:
            if rec["top_score"] is not None:
                scores["unanswerable" if rec["expected"] == "NOT_FOUND" else "answerable"].append(rec["top_score"])
    note = ""
    if scores["answerable"] and scores["unanswerable"]:
        lo, hi = min(scores["answerable"]), max(scores["unanswerable"])
        note = (f"top-1 similarity: answerable min {lo:.3f} / median {statistics.median(scores['answerable']):.3f}; "
                f"unanswerable min {min(scores['unanswerable']):.3f} / max {hi:.3f}. "
                + (f"A threshold between {hi:.3f} and {lo:.3f} separates them at retrieval time."
                   if hi < lo else
                   f"The ranges overlap, so the threshold alone cannot separate them: it must stay below {lo:.3f} to keep "
                   "every answerable question, and unanswerable questions above it are stopped by the model's "
                   "found=false + the grounding check."))
    run.table("E4 Top-k", "top_k", results, note or f"best accuracy: {best(results, 'accuracy_pct')}")


def _source_text(names):
    texts = []
    for name in names:
        path = os.path.join(SOURCE_DIR, os.path.splitext(name)[0] + ".md")
        if os.path.exists(path):
            texts.append(open(path, encoding="utf-8").read())
    return "\n\n".join(texts)[:50000] or "(no source document: the bank's documents do not cover this question)"


def e5(run, rows):
    results = {}
    all_sources = sorted({s for r in rows for s in r["sources"]})
    for use_rag in (True, False):
        recs = []
        for r in rag_rows(rows):
            resp = ask(r["question"], {"use_rag": use_rag})
            rec = record(r, resp, {"use_rag": use_rag})
            # Judge every free-text answer. (Model-only answers often hedge with found=false while still stating
            # invented facts, so the found flag must not decide whether an answer is checked.)
            if rec["outcome"] in ("ANSWERED", "UNGROUNDED_EXPERIMENT"):
                status, judged = call("POST", "/ai/eval/judge", {
                    "question": r["question"], "reference": r["expected_answer"], "answer": rec["answer"],
                    "source_text": _source_text(r["sources"] or all_sources)})
                verdict = judged.get("verdict", {}) if status == 200 else {}
                rec["unsupported_statements"] = int(verdict.get("unsupported_statements", 0) or 0)
                rec["judge_correct"] = verdict.get("correct")
            else:
                rec["unsupported_statements"], rec["judge_correct"] = 0, r["expected_behavior"] == "NOT_FOUND"
            recs.append(rec)
        run.save(f"E5-rag-{use_rag}", recs)
        s = summarise(recs)
        results["RAG (grounded)" if use_rag else "Model only"] = {
            "unsupported_statements_total": sum(x["unsupported_statements"] for x in recs),
            "answers_with_unsupported_pct": round(100 * sum(1 for x in recs if x["unsupported_statements"]) / len(recs), 1),
            "judge_correct_pct": round(100 * sum(1 for x in recs if x["judge_correct"]) / len(recs), 1),
            "accuracy_pct": s["accuracy_pct"], "avg_prompt_tokens": s["avg_prompt_tokens"], "n": s["n"]}
    run.table("E5 Grounding", "mode", results,
              f"fewest unsupported statements: {best(results, 'unsupported_statements_total', higher=False)}")


def evidence(run, rows):
    """D6 / 5.4 evidence: every evaluation question with its answer and citations, plus a re-ingestion check."""
    nl = "\n"
    out = [f"# RAG evidence - test questions with cited answers ({dt.datetime.now():%Y-%m-%d %H:%M})", "",
           "Generated by `python eval/run_experiments.py --evidence` against the running system with the active "
           "configuration (no overrides).", ""]
    _, stats_before = call("GET", "/ai/stats")
    _, report = call("POST", "/ai/ingest", {}, timeout=600)
    _, stats_after = call("GET", "/ai/stats")
    before, after = stats_before.get("vector_collections", {}), stats_after.get("vector_collections", {})
    out += ["## Re-ingestion does not duplicate chunks", "",
            f"- Vector count before re-running ingestion: `{before}`",
            f"- Vector count after re-running ingestion: `{after}`",
            "- Per-document status of the re-run: " + ", ".join(f"{d['document']}={d['status']}" for d in report.get("documents", [])),
            f"- Result: **{'PASS - no duplicates' if before == after else 'CHECK - counts differ (was a document added or changed?)'}**", "",
            "## Questions", "",
            "| # | Type | Question | Outcome | Answer | Citations (document, page) | As expected |",
            "|---|---|---|---|---|---|---|"]

    def cell(x):
        return str(x).replace("|", "/").replace(nl, " ")

    recs = []
    for r in rows:
        resp = ask(r["question"], None)
        rec = record(r, resp)
        recs.append(rec)
        cites = "; ".join(f"{c['document']} p.{c['page']}" for c in resp.get("sources", []) if c.get("document")) or "-"
        out.append(f"| {r['id']} | {r['type']} | {cell(r['question'])} | {rec['outcome']} | {cell(rec['answer'][:220])} | "
                   f"{cell(cites)} | {'yes' if rec['correct'] else 'NO'} |")
    cited = sum(1 for x in recs if x["outcome"] == "ANSWERED" and x["correct"])
    not_found = sum(1 for x in recs if x["expected"] == "NOT_FOUND" and x["correct"])
    out += ["", f"**Summary:** {cited} questions answered correctly with citations; {not_found} unanswerable questions "
                f"correctly returned \"not found\"; {sum(x['correct'] for x in recs)}/{len(recs)} behaved as expected.", ""]
    run.save("evidence", recs)
    path = os.path.join(ROOT, "docs", "evidence", "rag-qa-results.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(nl.join(out))
    print(nl.join(out[-3:]))
    print(f"Evidence written to {path}")


def main():
    global TOKEN
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", default=["E1", "E2", "E3", "E4", "E5"])
    parser.add_argument("--evidence", action="store_true", help="only produce docs/evidence/rag-qa-results.md")
    args = parser.parse_args()
    load_env()
    status, body = call("POST", "/auth/login", {"email": os.environ["ADMIN_EMAIL"], "password": os.environ["ADMIN_PASSWORD"]})
    if status != 200:
        sys.exit(f"admin login failed: {status} {body}")
    TOKEN = body["access_token"]
    rows = load_eval()
    run = Run()
    if args.evidence:
        evidence(run, rows)
        run.close()
        return
    for name, fn in (("E1", e1), ("E2", e2), ("E3", e3), ("E4", e4), ("E5", e5)):
        if name in [x.upper() for x in args.only]:
            print(f"\n=== {name} ===")
            fn(run, rows)
    run.close()


if __name__ == "__main__":
    main()
