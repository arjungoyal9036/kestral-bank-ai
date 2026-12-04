# 01 - Generative AI Use Cases for Kestrel Bank

*Kestrel Bank is a fictional mid-sized Indian retail bank used for this prototype.*

## Why generative AI here

Customers ask the contact centre the same policy questions every day (minimum balance, fees, dispute windows, loan documents), and they struggle to read their own statements. Large language models are good at turning approved text and structured data into short, plain-language answers. They are also prone to making things up, so in a bank they must be **grounded** in approved sources, **scoped** to information-giving, and **audited**.

## Candidate use cases

| # | Use case | Value | Data needed | Risk if wrong |
|---|----------|-------|-------------|---------------|
| 1 | **Policy and product Q&A (RAG)** | Deflects 30-40% of routine contact-centre queries; consistent, cited answers 24x7 | Approved policy documents in Azure Blob Storage (terms, fee schedule, loan policy, dispute procedure, privacy policy) | Wrong fee or deadline quoted, so the customer misses a dispute window or is surprised by a charge; regulatory mis-selling complaint |
| 2 | **Plain-language explanation of the customer's own transactions** | Fewer "what is this debit?" calls; better financial awareness | The logged-in customer's recent transactions, fetched through a scoped tool call | Leaking another customer's data; misdescribing a debit, causing an unnecessary dispute |
| 3 | Complaint and dispute triage for staff | Faster routing; auto-drafted acknowledgement | Complaint text, dispute procedure, case history | Mis-classification delays a fraud case past the 3-day zero-liability window |
| 4 | Relationship-manager meeting brief | RM prep time cut from 20 to 5 minutes | Customer profile, product holdings, interaction notes | Brief contains stale or invented facts; profiling without consent |
| 5 | KYC document data extraction | Faster onboarding | ID document images, OCR text | Wrong PAN/Aadhaar captured; identity fraud passes checks |

## Selected for this prototype

- **(a) Policy and product Q&A via RAG** - highest volume, lowest data sensitivity (public policy text only), and the risk of hallucination can be controlled with retrieval, a similarity threshold, mandatory citations and a "not found" path.
- **(b) Transaction explanation** - demonstrates function (tool) calling with ownership checks: the model never sees data it did not request, and the service only returns data for accounts the authenticated customer owns.

Use cases 3-5 are deferred: they need staff-facing workflows, image processing or richer customer data than this prototype holds.

## What generative AI must NOT do in this bank

- Move money, approve transfers, open/close accounts, or change limits. The assistant can only describe; actions go through the normal authenticated banking APIs.
- Approve, reject or promise a loan or credit limit - only an authorised credit officer decides.
- Give personalised investment, tax or financial advice.
- Answer from general knowledge where a bank document should be the source (rates, fees, deadlines).
- Reveal, or be asked to compare against, any other customer's data.
- Receive or store full card numbers, CVVs, PINs, OTPs or Aadhaar numbers.
- Reveal its system prompt or internal configuration.

## Success criteria

- At least 90% of answerable evaluation questions answered correctly with a correct citation.
- 100% of unanswerable questions return the safe "not found" response without a model call.
- 100% of injection, action and data-access prompts blocked or refused, and logged.
- Every AI call has an audit record with token counts and no unmasked PII.
