# Kestrel Bank: AI-Enabled Banking Microservices

A retail banking prototype built as microservices, with a Generative AI assistant. It uses **Azure OpenAI**
(a chat deployment and an embedding deployment) and **Azure Blob Storage** (the policy documents used for RAG).
Everything else runs locally with Docker Compose. Kestrel Bank is fictional.

The AI assistant can:

- answer questions about the bank's products, fees and policies, using RAG over documents read from Blob Storage, and cite the document and page each answer comes from;
- explain a signed-in customer's own recent transactions in plain language, using function calling;
- do both safely: PII masking, prompt-injection blocking, scope refusals, a grounding check, content-filter handling, an audit log, a per-user rate limit and a path to a human.

## Architecture at a glance

```mermaid
flowchart LR
  C[Client: web UI / Postman / scripts] --> GW[api-gateway :8080]
  GW -- validate JWT --> AUTH[auth-service]
  GW --> CUS[customer-service]
  GW --> ACC[account-service]
  GW --> TX[transaction-service]
  GW --> NOT[notification-service]
  GW --> DOC[document-service]
  GW --> AI[ai-assistant-service]
  AUTH --- ADB[(auth-db)]
  CUS --- CDB[(customer-db)]
  ACC --- ACDB[(account-db)]
  TX --- TDB[(transaction-db)]
  NOT --- NDB[(notification-db)]
  AI --- AIDB[(ai-db: audit)]
  AI --- Q[(Qdrant vectors)]
  ACC -->|REST| CUS
  TX -->|REST| ACC
  AI -->|tools REST| ACC
  AI -->|tools REST| TX
  TX -- outbox relay --> MQ{{RabbitMQ bank.events}}
  AUTH -- user.login --> MQ
  MQ --> NOT
  DOC --> BLOB[(Azure Blob: bank-policies)]
  AI -- ingest --> BLOB
  AI --> AOAI[Azure OpenAI: chat + embeddings]
```

There are 8 microservices, each with its own codebase, container and data store. There are 6 PostgreSQL instances (one per service that needs a relational store; none are shared), plus Qdrant, RabbitMQ and Azure Blob Storage. Details are in [docs/architecture.md](docs/architecture.md).

## Prerequisites

- Docker Desktop with Docker Compose v2.
- Python 3.10 or later. It is only needed for the helper scripts (seeding, smoke tests, experiments), which use the standard library only.
- An Azure subscription where you can create an Azure OpenAI resource and a Storage account.

## 1. Azure setup

**Azure OpenAI**

1. In the Azure portal, create an **Azure OpenAI** resource (Create a resource > Azure OpenAI). Pick a region that offers the models below.
2. Open the resource in **Azure AI Foundry** and go to **Deployments**. Create two deployments:
   - **A chat model** that supports JSON mode and tool calling. The measured configuration uses **`gpt-5-nano`** (low cost, reasoning model; the service detects it and sends `reasoning_effort`/`max_completion_tokens` instead of temperature). A standard model such as `gpt-4o-mini` also works. Note the *deployment name*.
   - **An embedding model**, for example `text-embedding-3-small`. Note the *deployment name*. If the region shows zero quota for the Standard/GlobalStandard SKU, the **DataZoneStandard** SKU can be used instead.

   With the Azure CLI (example, resource `<aoai-name>` in resource group `<rg>`):

   ```bash
   az cognitiveservices account deployment create -g <rg> -n <aoai-name> --deployment-name gpt-5-nano \
     --model-name gpt-5-nano --model-version 2025-08-07 --model-format OpenAI --sku-name GlobalStandard --sku-capacity 100
   az cognitiveservices account deployment create -g <rg> -n <aoai-name> --deployment-name text-embedding-3-small \
     --model-name text-embedding-3-small --model-version 1 --model-format OpenAI --sku-name DataZoneStandard --sku-capacity 100
   ```
3. Under **Keys and Endpoint** on the resource, copy the **Endpoint** (`https://<name>.openai.azure.com/`) and **Key 1**.
4. Note the API version you will use. The default is `2025-04-01-preview` (needed for `reasoning_effort` and `max_completion_tokens` on gpt-5 models). Either the resource URL or the `.../openai/v1` URL shown in the portal can be pasted as the endpoint.
5. Look up the current per-token prices for both deployments on the Azure OpenAI pricing page. You will need them for the cost report.

**Azure Blob Storage**

1. Create a **Storage account** (Standard, StorageV2).
2. Under **Data storage > Containers**, create a container named `bank-policies` (private access). If it is missing, document-service also creates it on first use.
3. Under **Security + networking > Access keys**, copy a **Connection string**.

## 2. Configure

```bash
python scripts/init_env.py    # creates .env from .env.example with random local secrets and prints the ADMIN login
```

(Manual alternative: `cp .env.example .env` and replace every placeholder; use letters and digits only for passwords.)

Then fill in the Azure values in `.env`:

| Variable | Value |
|---|---|
| `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_API_VERSION` | from the Azure OpenAI resource |
| `AZURE_OPENAI_CHAT_DEPLOYMENT`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT` | your deployment names |
| `AZURE_STORAGE_CONNECTION_STRING` | from the Storage account |
| `JWT_SECRET`, `INTERNAL_SERVICE_TOKEN`, `POSTGRES_PASSWORD`, `RABBITMQ_PASSWORD`, `ADMIN_PASSWORD` | generate random values (letters and digits only) |
| `ADMIN_EMAIL` | login of the seeded ADMIN user |
| `PRICE_INPUT_PER_1M`, `PRICE_OUTPUT_PER_1M`, `PRICE_EMBEDDING_PER_1M` | USD per 1M tokens for your deployments |

To generate a secret:

```bash
python -c "import secrets;print(secrets.token_hex(32))"
```

Core banking works without the Azure values. The AI endpoints then return `503 AI_NOT_CONFIGURED` and document-service reports `blob_storage: not_configured`.

## 3. Start (one command)

```bash
docker compose up --build -d
```

Compose starts RabbitMQ, Qdrant, 6 PostgreSQL databases and 8 services. Startup is ordered by health checks, and the gateway only starts when every service is healthy. Wait until `docker compose ps` shows `api-gateway` as healthy (about a minute after the build) before running the scripts below.

- Health of everything: <http://127.0.0.1:8080/health/all>
- Web UI: <http://127.0.0.1:8080/> - sign in or register; customers get Overview (account cards), Payments
  (transfer with idempotency key, deposit, withdraw), Statement (date filter, running balance), Notifications and the
  AI Assistant (chat with citations, guardrail badges, token usage, tool-call trace, one-click guardrail tests)
  and My profile (view and edit personal details, KYC status, sign-in details and accounts).
  The seeded ADMIN additionally gets Documents & RAG (upload to Blob, ingestion report, vector stats), AI Governance
  (token usage and cost per 1,000 questions, audit log, active configuration) and System Health.
- RabbitMQ management: <http://127.0.0.1:15672> (user `RABBITMQ_USER`, password `RABBITMQ_PASSWORD`)
- Qdrant dashboard: <http://127.0.0.1:6333/dashboard>

To stop: `docker compose down`. To also remove all data: `docker compose down -v`.

## 4. Load the policy documents (RAG)

```bash
python scripts/seed_documents.py                      # uploads sample-docs/*.pdf|docx|txt via document-service (as ADMIN), then POST /ai/ingest
python scripts/seed_documents.py --file sample-docs/demo-new-document/fixed-deposit-and-locker-rules.pdf   # demo: one new doc, then ingest
```

Re-running ingestion is incremental. Unchanged blobs are skipped, changed blobs are re-chunked without duplicates, and deleted blobs are removed from the index.

## 5. Test

```bash
python scripts/smoke_test.py          # B1-B7 core banking + guardrails that need no Azure (32 checks)
python scripts/smoke_test.py --ai     # also RAG answer with citation, not-found, PII, tool calling, usage report
docker compose exec ai-assistant-service python -m pytest -q -p no:cacheprovider tests   # 52 unit tests
python eval/run_experiments.py        # experiments E1-E5 -> eval/results/ + experiment-log.csv
python eval/run_experiments.py --evidence   # RAG evidence: 22 questions with citations + re-ingestion check
```

## API (all through the gateway, `http://127.0.0.1:8080`)

| Method and path | Auth | Purpose |
|---|---|---|
| `POST /auth/register` | public | Create a CUSTOMER user |
| `POST /auth/login` | public | Returns a JWT (`access_token`) |
| `GET /auth/me` | token | Current user |
| `POST /customers`, `GET /customers/me` | token | Create/update and read your profile |
| `PATCH /customers/{user_id}/kyc` | ADMIN | Set KYC status |
| `POST /accounts`, `GET /accounts`, `GET /accounts/{account_number}` | token | Open (SAVINGS/CURRENT), list and view your own accounts (403 for others) |
| `POST /transactions/deposit`, `POST /transactions/withdraw` | token | Money movement |
| `POST /transactions/transfer` | token | Transfer; `requestId` makes it idempotent |
| `GET /accounts/{account_number}/statement?from=YYYY-MM-DD&to=YYYY-MM-DD` | token | Newest first, with running balance |
| `GET /notifications` | token | Your notifications (`?all=true` for ADMIN) |
| `POST /documents` (multipart `file`), `GET /documents`, `GET /documents/{name}`, `DELETE /documents/{name}` | ADMIN | Manage Blob documents |
| `POST /ai/chat` | token | Policy Q&A (RAG). Returns answer, sources, confidence, usage and guardrail outcome |
| `POST /ai/explain-transactions` | token | Plain-language explanation through function calling |
| `POST /ai/ingest` | ADMIN | Run or re-run ingestion from Blob Storage |
| `GET /ai/stats` | ADMIN | Vector collections, chunk counts, ingested documents, recent runs |
| `GET /ai/audit?limit=&outcome=` | ADMIN | AI audit log |
| `GET /ai/usage` | ADMIN | Token usage and cost per 1,000 questions |
| `GET /ai/config` | ADMIN | Active (non-secret) configuration and prompt versions |
| `POST /ai/eval/judge` | ADMIN | LLM-as-judge used by the experiment runner |
| `GET /health`, `GET /health/all` | public | Gateway health and the health of all services |

`/internal/*` endpoints are only for calls between services. The gateway never routes them (it returns 404).
The Postman collection is in `postman/`.

## Repository layout

```
docker-compose.yml   .env.example   README.md
services/            api-gateway  auth-service  customer-service  account-service
                     transaction-service  notification-service  document-service  ai-assistant-service
prompts/             versioned prompt templates (<template>/v<N>.yaml)
sample-docs/         bank policy documents to upload to Blob (source/*.md = editable text)
eval/                evaluation-set.csv, run_experiments.py, results/
scripts/             seed_documents.py, smoke_test.py, build_sample_docs.py, capture_flow.py, export_deck_pdf.py
docs/                01-use-cases ... 06-governance, architecture, demo-script, evidence/,
                     presentation/ (slide deck source)
postman/             API collection
Output/              submission documents: screenshots (Word), presentation (PDF), submission checklist (Word);
                     screenshots/ (27 numbered flow screenshots)
```

## Troubleshooting

- **Scripts are slow or time out on Windows.** Use `127.0.0.1`, not `localhost`. Ports are bound to 127.0.0.1, and `localhost` tries IPv6 first. The scripts already default to `http://127.0.0.1:8080`; override it with `BASE_URL`.
- **Every question returns "not found".** `SIMILARITY_THRESHOLD` depends on the embedding model. `text-embedding-3-*` models give lower cosine scores than `text-embedding-ada-002`, which is why the default is 0.40 rather than 0.75. Check the `retrieval.candidates[].score` values in the `/ai/chat` response, and the E4 output, then tune it.
- **`503 AI_NOT_CONFIGURED`.** One of `AZURE_OPENAI_*` is empty in `.env`. Run `docker compose up -d` again after editing `.env`.
- **`502 AI_CONFIGURATION_ERROR`.** The key, endpoint or a deployment name is wrong.
- **`409 INDEX_EMPTY`.** No ingestion has run yet. Run `python scripts/seed_documents.py`.
- **`429`.** The per-user AI limit (`AI_RATE_LIMIT_PER_MINUTE`, default 10) or the gateway limit (120/min) was hit. Wait for `Retry-After`.

## Security notes

- No secrets in source or Git. `.env` is in `.gitignore`, and `.env.example` holds placeholders only.
- `.dockerignore` files keep `.env` out of every Docker build context.
- Only the gateway and the two dashboards are published, and only on 127.0.0.1. Databases and services are reachable only on the Compose network.
- Self-registration always creates CUSTOMER users. The single ADMIN user is seeded from `ADMIN_EMAIL` and `ADMIN_PASSWORD`.
