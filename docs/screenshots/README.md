# Application flow screenshots

Captured end to end from the running system with `python scripts/capture_flow.py` (fresh customer every run, 1440×900).
Each screenshot shows one distinct step, in the order a demo would follow.

| # | Screen | What it shows |
|---|---|---|
| 01 | Login | Sign-in screen |
| 02 | Register | New customer creates an account |
| 03 | First login | Profile required before opening an account; details being entered |
| 04 | Profile saved | KYC status PENDING, ready to open an account |
| 05 | Accounts opened | Savings and current accounts with generated numbers, balance zero |
| 06 | Deposit | Rs. 75,000 salary credit, new balance shown |
| 07 | Withdrawal | Rs. 2,000 ATM withdrawal |
| 08 | Overdraw rejected | Insufficient funds, with correlation ID |
| 09 | Transfer | Rs. 12,500 to another customer, idempotency request ID |
| 10 | Overview | Balances, money in and out, recent activity |
| 11 | Statement | Running balance, summary, CSV export |
| 12 | Notifications | Transfer and sign-in alerts delivered through RabbitMQ |
| 13 | My profile | Personal details (editable), sign-in and KYC details, accounts |
| 14 | Admin: documents | New policy PDF selected; 5 documents, 21 chunks indexed |
| 15 | Admin: ingestion | PDF uploaded to Blob and indexed; other 5 unchanged; 25 chunks |
| 16 | Assistant | Suggested questions and guardrail tests |
| 17 | RAG answer | Answer with document and page citations and similarity scores |
| 18 | New document | Answer cited from the PDF uploaded in step 15 |
| 19 | Not in documents | Safe "not found" answer, no chat-model call |
| 20 | PII + injection | Card number masked, injection blocked |
| 21 | Action refused | Assistant will not move money |
| 22 | Escalation | Handed to a human with a reference number |
| 23 | Explain transactions | Function call to `get_recent_transactions`, totals computed in code |
| 24 | Governance: usage | Requests, cost per 1,000 questions, outcomes, per-endpoint tokens |
| 25 | Governance: audit | Masked audit log with outcome, PII type, sources, tokens, prompt version |
| 26 | Governance: configuration | Active model, retrieval, generation and prompt settings |
| 27 | System health | All 8 services and 5 infrastructure dependencies |
