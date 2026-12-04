# Architecture

## 1. Services and data ownership

```mermaid
flowchart TB
  subgraph Edge
    GW[api-gateway]
  end
  subgraph Core banking
    AUTH[auth-service] --- ADB[(auth-db)]
    CUS[customer-service] --- CDB[(customer-db)]
    ACC[account-service] --- ACDB[(account-db)]
    TX[transaction-service] --- TDB[(transaction-db)]
    NOT[notification-service] --- NDB[(notification-db)]
  end
  subgraph GenAI
    DOC[document-service] --- BLOB[(Azure Blob bank-policies)]
    AI[ai-assistant-service] --- AIDB[(ai-db)]
    AI --- QD[(Qdrant)]
    AI --- AOAI[Azure OpenAI]
    AI -. reads blobs .-> BLOB
  end
  GW --> AUTH & CUS & ACC & TX & NOT & DOC & AI
  ACC -->|GET /internal/customers| CUS
  TX -->|/internal/movements, /internal/transfers, GET /accounts| ACC
  AI -->|tool: GET /accounts| ACC
  AI -->|tool: GET statement| TX
  TX -->|outbox relay| MQ{{RabbitMQ bank.events}}
  AUTH -->|user.login| MQ
  MQ --> NOT
```

| Service | Responsibility | Own data store | Key tables / objects |
|---|---|---|---|
| api-gateway | Single entry point; routing, token validation, role checks, rate limiting, correlation IDs, web UI | none | in-memory token cache and rate windows |
| auth-service | Register, login, JWT issue and validation, roles CUSTOMER/ADMIN, login events | PostgreSQL `auth` | `users` |
| customer-service | Profile and KYC status | PostgreSQL `customer` | `customers` |
| account-service | Accounts, balances (the only writer of balances) | PostgreSQL `account` | `accounts`, `applied_operations` |
| transaction-service | Deposit, withdraw, idempotent transfer, statement, event outbox | PostgreSQL `transaction` | `transfer_requests`, `transactions`, `outbox` |
| notification-service | Consumes `transfer.completed` and `user.login` and records notifications | PostgreSQL `notification` | `notifications` |
| document-service | Upload, list, fetch and delete policy documents (ADMIN) | Azure Blob Storage | container `bank-policies` (blob metadata: uploader, upload time, SHA-256) |
| ai-assistant-service | RAG, transaction explanation, prompts, guardrails, audit, usage | PostgreSQL `ai` + Qdrant | `ai_audit`, `ingested_documents`, `ingestion_runs`, `escalations`; collection `bank_policies` |

**Why one database per service.** Each service can change its schema, scale and fail independently. No service reads another service's tables, so any cross-service data goes through an API. With a shared database a schema change in one service can break others, locks and load are coupled, and ownership of invariants such as "balance ≥ 0" becomes unclear. All six databases are separate PostgreSQL containers with separate volumes.

## 2. Gateway trust model

- Downstream services are not published on the host; only the gateway is (on `127.0.0.1:8080`).
- The gateway **strips** client-supplied `Authorization`, `x-user-id`, `x-user-role`, `x-internal-token` and `x-correlation-id` before forwarding.
- For every route except `POST /auth/register` and `POST /auth/login`, it validates the bearer token by calling **auth-service `POST /auth/validate`**. Positive results are cached for 60 s, and never beyond the token's `exp`. It then injects `x-user-id` and `x-user-role`.
- Role checks happen at the gateway (`/documents/*`, `POST /ai/ingest`, `/ai/audit|stats|usage|config|eval` require ADMIN) and again in each service (defence in depth).
- Any path containing `/internal/` returns 404 at the gateway. Internal endpoints also require the shared `x-internal-token`.
- Rate limit: a sliding 60 s window keyed by user ID (by IP for public routes), `GATEWAY_RATE_LIMIT_PER_MINUTE` (default 120). On top of that, the AI service applies its own per-user AI limit.

## 3. Inter-service communication

| Caller → callee | Call | Timeout | Error mapping |
|---|---|---|---|
| gateway → any | proxied REST | 15 s (AI: 120 s) | timeout → 504 `GATEWAY_TIMEOUT`; connection → 503 `SERVICE_UNAVAILABLE` |
| gateway → auth | `POST /auth/validate` | 5 s | non-200 → 401; unreachable → 503 |
| account → customer | `GET /internal/customers/{id}` | 3 s | 404 → 409 `PROFILE_REQUIRED`; unreachable → 503 `DEPENDENCY_UNAVAILABLE` |
| transaction → account | `/internal/movements`, `/internal/transfers`, `GET /accounts/{n}` | 5 s | timeout → 504 `DEPENDENCY_TIMEOUT` ("retry with same request_id"); downstream codes passed through |
| ai → account / transaction | tool calls | 5 s | errors returned to the model as `TEMPORARILY_UNAVAILABLE` / `ACCESS_DENIED` |

Every error is structured JSON:

```json
{"error": {"code": "INSUFFICIENT_FUNDS", "message": "Insufficient funds: available balance is 500.00, requested 900.00", "correlation_id": "..."}}
```

**Correlation IDs.** The gateway accepts `X-Correlation-ID` or generates one. Each service middleware stores it in a context variable and writes it into every JSON log line. It is forwarded on every outbound REST call, carried in RabbitMQ message headers and event payloads, and returned in the `X-Correlation-ID` response header. It is also stored in AI audit records. One ID therefore links the gateway, transaction, account, outbox relay and notification log lines for a single transfer.

Every service exposes `GET /health`, which returns `{"status", "service", "checks"}`. `GET /health/all` on the gateway aggregates them all.

## 4. Transfer flow (atomic, idempotent, event-driven)

```mermaid
sequenceDiagram
  participant C as Client
  participant G as api-gateway
  participant T as transaction-service
  participant A as account-service
  participant O as outbox relay (thread)
  participant MQ as RabbitMQ (bank.events)
  participant N as notification-service
  C->>G: POST /transactions/transfer {from,to,amount,requestId}
  G->>T: + x-user-id, x-correlation-id
  T->>T: INSERT transfer_requests(request_id,PENDING) ON CONFLICT
  alt request_id already COMPLETED/FAILED
    T-->>C: stored response (Idempotent-Replay: true)
  end
  T->>A: POST /internal/transfers {ref=TRANSFER:requestId}
  A->>A: BEGIN; replay check (applied_operations); SELECT both rows ORDER BY account_number FOR UPDATE; check owner and balance; debit; credit; INSERT applied_operations; COMMIT
  A-->>T: balances after + owner ids
  T->>T: BEGIN; INSERT 2 history rows; UPDATE request COMPLETED; INSERT outbox event; COMMIT
  T-->>C: 200 COMPLETED
  O->>T: poll outbox (FOR UPDATE SKIP LOCKED)
  O->>MQ: publish transfer.completed (persistent, publisher confirms)
  MQ->>N: queue notification-service.events
  N->>N: INSERT notifications ON CONFLICT (event_id,user_id,kind) DO NOTHING; ack
```

- **Atomicity.** The debit and the credit happen in one local ACID transaction inside account-service, the sole owner of balances. Rows are locked in account-number order to prevent deadlocks, and a `CHECK (balance >= 0)` backs up the business rule.
- **Idempotency.** There are two layers. (1) `transfer_requests.request_id` is the primary key; a replay returns the stored response, and a different payload with the same ID gets 409 `REQUEST_ID_REUSED`. (2) account-service de-duplicates on `ref` in `applied_operations`. If account-service times out (outcome unknown), the request stays PENDING, and the client retries with the same `requestId`. The retry re-drives safely: it is either applied once, or the stored result is returned.
- **The transfer API never waits for notifications.** The event is written to the `outbox` table in the same transaction as the history rows. A background relay publishes it later.
- **If notification-service is down,** events wait in the durable queue and are processed when it restarts. If RabbitMQ is down, events wait in the outbox (`GET /health` shows `outbox_pending`) and are relayed when it returns. Delivery is at-least-once, de-duplicated on `event_id`. Messages that fail processing go to the dead-letter queue `notification-service.dlq`.
- auth-service publishes `user.login` best-effort in a background task, so a login never fails because the broker is down.

## 5. AI flows

### 5.1 Policy Q&A (`POST /ai/chat`)

```mermaid
flowchart TD
  Q[Question] --> RL{per-user rate limit}
  RL -- exceeded --> R429[429 + audit RATE_LIMITED]
  RL --> SZ{len > MAX_INPUT_CHARS}
  SZ -- yes --> R413[413 + audit INPUT_TOO_LARGE]
  SZ --> PII[mask PII: card, Aadhaar, PAN, phone, email]
  PII --> INJ{injection patterns}
  INJ -- hit --> BLK[BLOCKED_INJECTION]
  INJ --> HUM{asks for a human}
  HUM -- yes --> ESC[ESCALATION_REQUESTED + escalations row]
  HUM --> SC{scope: data access, action, advice, off-topic}
  SC -- hit --> REF[REFUSED_*]
  SC --> EMB[embed masked question] --> TOPK[Qdrant top-k]
  TOPK --> TH{any score >= threshold}
  TH -- no --> NF[NOT_FOUND - model not called]
  TH --> PR[prompt rag_answer vN + context S1..Sk] --> LLM[Azure OpenAI chat, JSON mode]
  LLM --> VAL{valid JSON schema}
  VAL -- no --> REP[one repair retry] --> VAL2{valid}
  VAL2 -- no --> FI[FORMAT_INVALID + escalation]
  VAL --> LEAK{canary / prompt leak}
  LEAK -- yes --> BO[BLOCKED_OUTPUT_LEAK]
  LEAK --> FOUND{found and cited labels in retrieved set}
  FOUND -- not found --> NF2[NOT_FOUND]
  FOUND -- no valid source --> UG[BLOCKED_UNGROUNDED]
  FOUND --> OUT[mask PII in answer; low confidence -> escalation] --> ANS[ANSWERED + citations + disclaimer + usage]
```

Every branch writes one `ai_audit` row.

### 5.2 Transaction explanation (`POST /ai/explain-transactions`)

```mermaid
sequenceDiagram
  participant U as Customer
  participant AI as ai-assistant-service
  participant M as Azure OpenAI
  participant A as account-service
  participant T as transaction-service
  U->>AI: "Explain my last 3 transactions" (+ optional account_id)
  AI->>AI: input guardrails
  AI->>M: messages + tools [list_my_accounts, get_recent_transactions]
  M-->>AI: tool_call get_recent_transactions(account_id, limit)
  AI->>A: GET /accounts (as caller) - is account_id owned?
  alt not owned
    AI-->>M: {"error":"ACCESS_DENIED"} (audited TOOL_ACCESS_DENIED)
  else owned
    AI->>T: GET /accounts/{id}/statement?limit (as caller; 2nd ownership check)
    AI-->>M: minimised rows, counterparties masked XXXX1234
  end
  M-->>AI: plain-language explanation
  AI-->>U: answer + tool_calls trace + usage + disclaimer
```

At most `MAX_TOOL_ROUNDS` (4) model rounds run.

### 5.3 Ingestion (`POST /ai/ingest`, ADMIN)

The pipeline runs: Blob `list_blobs` → download → SHA-256 → compare with the manifest (`ingested_documents`) → extract pages → token chunks (cl100k, with overlap) → Azure OpenAI embeddings (batches of 16) → delete the blob's old points → upsert points with deterministic UUIDv5 IDs and metadata → update the manifest → remove the points of deleted blobs → record the run in `ingestion_runs`. See [04-rag.md](04-rag.md).

## 6. Deployment view

- `docker compose up --build -d` starts 16 containers: 8 services, 6 PostgreSQL databases, RabbitMQ and Qdrant.
- Every container has a health check: `pg_isready` for the databases, `rabbitmq-diagnostics ping` for RabbitMQ, a TCP probe for Qdrant, and `/health` for the services.
- `depends_on: condition: service_healthy` enforces startup order: databases and broker → customer → account → transaction and ai → gateway last.
- All configuration comes from environment variables in `.env`. Compose refuses to start if a required secret is missing (`${VAR:?}`).
- Published ports are bound to 127.0.0.1 only: 8080 (gateway), 15672 (RabbitMQ UI) and 6333 (Qdrant dashboard).
- The images are `python:3.12-slim` and run as a non-root user. The ai-assistant-service image is built from the repository root so that `prompts/` ships inside it.

## 7. Moving to a managed Azure environment

| Concern | Local (now) | Managed |
|---|---|---|
| Compute | Docker Compose | Azure Container Apps or AKS. One app per service, with HPA/KEDA scaling (KEDA on queue length for notification-service). |
| Secrets | `.env` | Azure Key Vault, with managed identity for Azure OpenAI and Blob (no keys at all), Key Vault references for the rest |
| Databases | 6 Postgres containers | Azure Database for PostgreSQL Flexible Server, one database or server per service, PITR backups |
| Messaging | RabbitMQ | Azure Service Bus topics/subscriptions with a DLQ (outbox pattern unchanged) |
| Vector DB | Qdrant container | Qdrant on AKS with persistent volumes, or Azure AI Search |
| Rate limits / token cache | in-memory per instance | Azure Cache for Redis (shared across replicas), or Azure API Management policies |
| Gateway | FastAPI gateway | Azure API Management or Application Gateway + WAF; JWT validation against Entra ID |
| Monitoring | JSON logs + correlation IDs | OpenTelemetry → Application Insights / Azure Monitor; dashboards for tokens, cost, guardrail outcomes; alerts on 5xx, 429 and DLQ depth |
| Network | Compose network | VNet integration and private endpoints for OpenAI, Storage, PostgreSQL and Key Vault; no public data-plane access |
| Delivery | manual | CI/CD that builds images and pushes them to ACR, runs the unit tests, the smoke tests and the evaluation set as a quality gate before promotion |
