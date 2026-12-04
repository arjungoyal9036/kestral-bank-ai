# Experiment run 20261204-154638


## E1 Prompt design

| prompt | n | accuracy_pct | retrieval_hit_rate_pct | format_compliance_pct | avg_prompt_tokens | avg_completion_tokens | avg_latency_ms | cost_per_1000_questions_usd |
|---|---|---|---|---|---|---|---|---|
| rag_answer v0 | 14 | 35.7 | 100.0 | 100.0 | 1462.2 | 132.5 | 2699.9 | 0.1174 |
| rag_answer v1 | 14 | 100.0 | 100.0 | 100.0 | 1781.2 | 95 | 1853.4 | 0.1183 |
| rag_answer v2 | 14 | 85.7 | 100.0 | 100.0 | 2216.2 | 74.1 | 1768.5 | 0.1307 |

Auto-observation: highest accuracy: rag_answer v1; best format compliance: rag_answer v0


## E2 Reasoning effort (same question x5)

| reasoning_effort | identical_answer_rate_pct | distinct_answers_per_question | accuracy_pct | avg_completion_tokens | avg_latency_ms | n |
|---|---|---|---|---|---|---|
| minimal | 46.7 | 3.67 | 100.0 | 72.5 | 1889.5 | 15 |
| low | 46.7 | 3.67 | 100.0 | 181.1 | 2420.0 | 15 |
| medium | 20.0 | 5 | 100.0 | 688.9 | 4682.9 | 15 |

Auto-observation: most consistent: minimal. The deployed chat model is a reasoning model: temperature/top_p are fixed by the service, so reasoning_effort was varied instead.


## E3 Chunk size (tokens/overlap)

| chunk | vectors | n | accuracy_pct | retrieval_hit_rate_pct | format_compliance_pct | avg_prompt_tokens | avg_completion_tokens | avg_latency_ms | cost_per_1000_questions_usd |
|---|---|---|---|---|---|---|---|---|---|
| 300/40 | 21 | 14 | 85.7 | 100.0 | 100.0 | 1943.2 | 87.5 | 1681.0 | 0.123 |
| 600/80 | 11 | 14 | 85.7 | 100.0 | 100.0 | 2216.2 | 85.8 | 1653.7 | 0.1351 |
| 1000/130 | 8 | 14 | 71.4 | 83.3 | 100.0 | 2598.8 | 85.8 | 1576.7 | 0.1294 |

Auto-observation: best retrieval hit rate: 300/40; best accuracy: 300/40


## E4 Top-k

| top_k | n | accuracy_pct | retrieval_hit_rate_pct | format_compliance_pct | avg_prompt_tokens | avg_completion_tokens | avg_latency_ms | cost_per_1000_questions_usd |
|---|---|---|---|---|---|---|---|---|
| 2 | 14 | 85.7 | 100.0 | 100.0 | 1788.6 | 77.8 | 1700.3 | 0.1123 |
| 4 | 14 | 85.7 | 100.0 | 100.0 | 2216.2 | 82.2 | 1632.3 | 0.1337 |
| 8 | 14 | 85.7 | 100.0 | 100.0 | 2757.9 | 76.5 | 1810.2 | 0.1568 |

Auto-observation: top-1 similarity: answerable min 0.439 / median 0.513; unanswerable max 0.602. A threshold between these separates them at retrieval time.


## E5 Grounding

| mode | unsupported_statements_total | answers_with_unsupported_pct | judge_correct_pct | accuracy_pct | avg_prompt_tokens | n |
|---|---|---|---|---|---|---|
| RAG (grounded) | 8 | 21.4 | 78.6 | 92.9 | 2216.2 | 14 |
| Model only | 4 | 7.1 | 14.3 | 28.6 | 104.8 | 14 |

Auto-observation: fewest unsupported statements: Model only

## Experiment run 20261204-155449


## E5 Grounding

| mode | unsupported_statements_total | answers_with_unsupported_pct | judge_correct_pct | accuracy_pct | avg_prompt_tokens | n |
|---|---|---|---|---|---|---|
| RAG (grounded) | 0 | 0.0 | 100.0 | 85.7 | 2216.2 | 14 |
| Model only | 43 | 78.6 | 14.3 | 21.4 | 104.8 | 14 |

Auto-observation: fewest unsupported statements: RAG (grounded)

## Experiment run 20261204-155822


## E1 Prompt design

| prompt | n | accuracy_pct | retrieval_hit_rate_pct | format_compliance_pct | avg_prompt_tokens | avg_completion_tokens | avg_latency_ms | cost_per_1000_questions_usd |
|---|---|---|---|---|---|---|---|---|
| rag_answer v0 | 14 | 57.1 | 100.0 | 100.0 | 1189.2 | 145.8 | 2258.5 | 0.1097 |
| rag_answer v1 | 14 | 92.9 | 100.0 | 100.0 | 1508.2 | 98.7 | 1870.3 | 0.107 |
| rag_answer v2 | 14 | 85.7 | 100.0 | 100.0 | 1943.2 | 88.9 | 1708.8 | 0.1235 |
| rag_answer v3 | 14 | 85.7 | 100.0 | 100.0 | 1685.2 | 88 | 1782.6 | 0.1112 |

Auto-observation: highest accuracy: rag_answer v1; best format compliance: rag_answer v0

## Experiment run 20261204-160305


## E1b Prompt v1 vs v3 (3 repeats each)

| prompt | runs_accuracy_pct | mean_accuracy_pct | not_found_correct | avg_prompt_tokens |
|---|---|---|---|---|
| rag_answer v1 | [85.7, 92.9, 85.7] | 88.1 | 5/6 | 1400.4 |
| rag_answer v3 | [100.0, 78.6, 100.0] | 92.9 | 6/6 | 1564.8 |

Auto-observation: v1 failures {'Q05': 3, 'Q14': 1, 'Q11': 1}; v3 failures {'Q05': 1, 'Q08': 1, 'Q11': 1}

