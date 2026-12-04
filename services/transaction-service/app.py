"""transaction-service: deposit, withdraw, transfer (idempotent), statement.

* Balances live in account-service; this service owns the transaction history.
* Transfers are idempotent on request_id: a replay returns the stored result and never double-debits.
  account-service additionally de-duplicates on the same reference, so even a retry after a timeout
  (unknown outcome) is safe.
* Completion events are written to an OUTBOX table in the same DB transaction as the history rows and
  relayed to RabbitMQ by a background thread, so the API never waits for (or fails because of) the
  broker or notification-service.
"""
import hashlib
import json
import os
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pika
from fastapi import Query, Request
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

import db
from common import (ApiError, correlation_id_var, create_app, get_logger, log_event, outbound_headers,
                    require_internal, require_user)

ACCOUNT_SERVICE_URL = os.getenv("ACCOUNT_SERVICE_URL", "http://account-service:8000")
RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/")
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT_SECONDS", "5"))
EXCHANGE = "bank.events"

SCHEMA = """
CREATE TABLE IF NOT EXISTS transfer_requests (
  request_id TEXT PRIMARY KEY,
  user_id UUID NOT NULL,
  payload_hash TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('PENDING','COMPLETED','FAILED')),
  http_status INT,
  response JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS transactions (
  id UUID PRIMARY KEY,
  seq BIGSERIAL,
  account_number TEXT NOT NULL,
  user_id UUID NOT NULL,
  type TEXT NOT NULL CHECK (type IN ('DEPOSIT','WITHDRAWAL','TRANSFER_OUT','TRANSFER_IN')),
  amount NUMERIC(14,2) NOT NULL,
  balance_after NUMERIC(14,2) NOT NULL,
  counterparty_account TEXT,
  reference TEXT NOT NULL,
  description TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (reference, account_number, type)
);
CREATE INDEX IF NOT EXISTS idx_tx_account_time ON transactions(account_number, created_at DESC, seq DESC);
CREATE TABLE IF NOT EXISTS outbox (
  id BIGSERIAL PRIMARY KEY,
  event_id UUID NOT NULL UNIQUE,
  routing_key TEXT NOT NULL,
  payload JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  published_at TIMESTAMPTZ,
  attempts INT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox(id) WHERE published_at IS NULL;
"""

log = get_logger()
_stop = threading.Event()


# ---------------------------------------------------------------- outbox relay

def _relay_loop() -> None:
    connection = channel = None
    while not _stop.is_set():
        try:
            if connection is None or connection.is_closed:
                connection = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL + "?heartbeat=30"))
                channel = connection.channel()
                channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
                channel.confirm_delivery()
                log_event(log, "outbox relay connected to broker")
            with db.pool().connection() as conn, conn.transaction():
                rows = conn.execute("SELECT * FROM outbox WHERE published_at IS NULL ORDER BY id LIMIT 50 "
                                    "FOR UPDATE SKIP LOCKED").fetchall()
                for row in rows:
                    cid = row["payload"].get("correlation_id", "-")
                    channel.basic_publish(EXCHANGE, row["routing_key"], json.dumps(row["payload"]),
                                          pika.BasicProperties(delivery_mode=2, content_type="application/json",
                                                               message_id=str(row["event_id"]),
                                                               headers={"x-correlation-id": cid}),
                                          mandatory=False)
                    conn.execute("UPDATE outbox SET published_at=now(), attempts=attempts+1 WHERE id=%s", (row["id"],))
                    token = correlation_id_var.set(cid)
                    log_event(log, "event published", routing_key=row["routing_key"], event_id=str(row["event_id"]))
                    correlation_id_var.reset(token)
            if connection:
                connection.process_data_events(time_limit=1)
            else:
                time.sleep(1)
        except Exception as exc:
            log_event(log, "outbox relay error; will retry", level=30, error=f"{type(exc).__name__}: {exc}")
            try:
                if connection and connection.is_open:
                    connection.close()
            except Exception:
                pass
            connection = None
            _stop.wait(5)


def startup() -> None:
    db.init(SCHEMA)
    threading.Thread(target=_relay_loop, name="outbox-relay", daemon=True).start()


def health() -> dict:
    with db.pool().connection() as conn:
        pending = conn.execute("SELECT count(*) AS n FROM outbox WHERE published_at IS NULL").fetchone()["n"]
    return {"database": db.ping(), "outbox_pending": pending}


app = create_app("transaction-service", health_check=health, on_startup=startup, on_shutdown=_stop.set)

Money = Field(gt=0, le=Decimal("10000000"), max_digits=12, decimal_places=2)


class MovementIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    account_number: str = Field(min_length=6, max_length=20)
    amount: Decimal = Money
    description: str | None = Field(default=None, max_length=140)
    request_id: str | None = Field(default=None, alias="requestId", min_length=8, max_length=100)


class TransferIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    from_account: str = Field(min_length=6, max_length=20)
    to_account: str = Field(min_length=6, max_length=20)
    amount: Decimal = Money
    request_id: str = Field(alias="requestId", min_length=8, max_length=100)
    description: str | None = Field(default=None, max_length=140)


def _call_account_service(method: str, path: str, *, json_body=None, user_id=None, role=None) -> dict:
    try:
        r = httpx.request(method, f"{ACCOUNT_SERVICE_URL}{path}", json=json_body,
                          headers=outbound_headers(user_id, role), timeout=HTTP_TIMEOUT)
    except httpx.TimeoutException:
        raise ApiError(504, "DEPENDENCY_TIMEOUT", "account-service timed out; the outcome is unknown, "
                                                  "retry with the same request_id (safe, idempotent)")
    except httpx.HTTPError as exc:
        raise ApiError(503, "DEPENDENCY_UNAVAILABLE", f"account-service unavailable: {type(exc).__name__}")
    if r.status_code >= 400:
        err = (r.json().get("error") if r.headers.get("content-type", "").startswith("application/json") else None) or {}
        raise ApiError(r.status_code, err.get("code", "DEPENDENCY_ERROR"), err.get("message", "account-service error"))
    return r.json()


def _event(routing_key: str, payload: dict) -> tuple:
    event_id = uuid.uuid4()
    body = {"event_id": str(event_id), "type": routing_key, "occurred_at": datetime.now(timezone.utc).isoformat(),
            "correlation_id": correlation_id_var.get(), **payload}
    return event_id, routing_key, Jsonb(body)


def _movement(data: MovementIn, request: Request, direction: str, tx_type: str):
    user_id, _ = require_user(request)
    ref = f"{tx_type}:{data.request_id or uuid.uuid4()}"
    result = _call_account_service("POST", "/internal/movements", json_body={
        "ref": ref, "account_number": data.account_number, "user_id": user_id,
        "amount": str(data.amount), "direction": direction})
    with db.pool().connection() as conn:
        conn.execute(
            """INSERT INTO transactions (id, account_number, user_id, type, amount, balance_after, reference, description)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (reference, account_number, type) DO NOTHING""",
            (uuid.uuid4(), data.account_number, user_id, tx_type, data.amount, result["balance_after"], ref,
             data.description))
    log_event(log, f"{tx_type.lower()} completed", user_id=user_id, account_number=data.account_number,
              replayed=result.get("replayed"))
    return {"reference": ref, "type": tx_type, "account_number": data.account_number, "amount": float(data.amount),
            "balance": result["balance_after"], "status": "COMPLETED"}


@app.post("/transactions/deposit")
def deposit(data: MovementIn, request: Request):
    return _movement(data, request, "CREDIT", "DEPOSIT")


@app.post("/transactions/withdraw")
def withdraw(data: MovementIn, request: Request):
    return _movement(data, request, "DEBIT", "WITHDRAWAL")


@app.post("/transactions/transfer")
def transfer(data: TransferIn, request: Request):
    user_id, _ = require_user(request)
    if data.from_account == data.to_account:
        raise ApiError(422, "SAME_ACCOUNT", "Source and destination accounts must differ")
    payload_hash = hashlib.sha256(f"{data.from_account}|{data.to_account}|{data.amount:.2f}".encode()).hexdigest()

    # 1. Claim the request_id (or find the earlier attempt).
    with db.pool().connection() as conn:
        claimed = conn.execute(
            "INSERT INTO transfer_requests (request_id, user_id, payload_hash, status) VALUES (%s,%s,%s,'PENDING') "
            "ON CONFLICT (request_id) DO NOTHING RETURNING request_id", (data.request_id, user_id, payload_hash)).fetchone()
        if not claimed:
            prior = conn.execute("SELECT * FROM transfer_requests WHERE request_id=%s", (data.request_id,)).fetchone()
            if str(prior["user_id"]) != user_id or prior["payload_hash"] != payload_hash:
                raise ApiError(409, "REQUEST_ID_REUSED", "This request_id was already used for a different transfer")
            if prior["status"] in ("COMPLETED", "FAILED"):
                log_event(log, "idempotent replay", request_id=data.request_id, status=prior["status"])
                return JSONResponse({**prior["response"], "idempotent_replay": True}, prior["http_status"],
                                    headers={"Idempotent-Replay": "true"})
            # PENDING: an earlier attempt's outcome is unknown -> re-drive; account-service de-duplicates on ref.

    # 2. Atomic debit+credit in account-service (idempotent on ref).
    ref = f"TRANSFER:{data.request_id}"
    try:
        result = _call_account_service("POST", "/internal/transfers", json_body={
            "ref": ref, "from_account": data.from_account, "to_account": data.to_account,
            "user_id": user_id, "amount": str(data.amount)})
    except ApiError as err:
        if err.status in (403, 404, 422):  # business rejection: final, remember it so replays answer the same
            body = {"error": {"code": err.code, "message": err.message, "correlation_id": correlation_id_var.get()}}
            with db.pool().connection() as conn:
                conn.execute("UPDATE transfer_requests SET status='FAILED', http_status=%s, response=%s, updated_at=now() "
                             "WHERE request_id=%s", (err.status, Jsonb(body), data.request_id))
        raise

    # 3. History rows + outbox event + completion, all in one local transaction.
    response = {"request_id": data.request_id, "status": "COMPLETED", "from_account": data.from_account,
                "to_account": data.to_account, "amount": float(data.amount),
                "from_balance_after": result["from_balance_after"], "completed_at": datetime.now(timezone.utc).isoformat()}
    with db.pool().connection() as conn, conn.transaction():
        for acct, owner, tx_type, bal, other in (
                (data.from_account, result["from_user_id"], "TRANSFER_OUT", result["from_balance_after"], data.to_account),
                (data.to_account, result["to_user_id"], "TRANSFER_IN", result["to_balance_after"], data.from_account)):
            conn.execute(
                """INSERT INTO transactions (id, account_number, user_id, type, amount, balance_after,
                   counterparty_account, reference, description) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (reference, account_number, type) DO NOTHING""",
                (uuid.uuid4(), acct, owner, tx_type, data.amount, bal, other, ref, data.description))
        updated = conn.execute("UPDATE transfer_requests SET status='COMPLETED', http_status=200, response=%s, updated_at=now() "
                               "WHERE request_id=%s AND status='PENDING' RETURNING request_id",
                               (Jsonb(response), data.request_id)).fetchone()
        if updated:  # only the first completer emits the event
            conn.execute("INSERT INTO outbox (event_id, routing_key, payload) VALUES (%s,%s,%s)",
                         _event("transfer.completed", {
                             "transfer_id": data.request_id, "from_account": data.from_account,
                             "to_account": data.to_account, "amount": float(data.amount),
                             "from_user_id": result["from_user_id"], "to_user_id": result["to_user_id"]}))
    log_event(log, "transfer completed", user_id=user_id, request_id=data.request_id)
    return response


@app.get("/accounts/{account_number}/statement")
def statement(account_number: str, request: Request,
              from_date: date | None = Query(default=None, alias="from"),
              to_date: date | None = Query(default=None, alias="to"),
              limit: int = Query(default=100, ge=1, le=500)):
    user_id, role = require_user(request)
    # Ownership check owned by account-service (403 for another customer's account).
    account = _call_account_service("GET", f"/accounts/{account_number}", user_id=user_id, role=role)
    if from_date and to_date and from_date > to_date:
        raise ApiError(422, "VALIDATION_ERROR", "'from' must be on or before 'to'")
    sql = "SELECT * FROM transactions WHERE account_number=%s"
    params: list = [account_number]
    if from_date:
        sql += " AND created_at >= %s"
        params.append(datetime.combine(from_date, datetime.min.time(), tzinfo=timezone.utc))
    if to_date:
        sql += " AND created_at < %s"
        params.append(datetime.combine(to_date + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
    sql += " ORDER BY created_at DESC, seq DESC LIMIT %s"
    params.append(limit)
    with db.pool().connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    items = [{"transaction_id": str(r["id"]), "date": r["created_at"].isoformat(), "type": r["type"],
              "amount": float(r["amount"]),
              "signed_amount": float(r["amount"] if r["type"] in ("DEPOSIT", "TRANSFER_IN") else -r["amount"]),
              "running_balance": float(r["balance_after"]), "counterparty_account": r["counterparty_account"],
              "description": r["description"], "reference": r["reference"]} for r in rows]
    return {"account_number": account_number, "current_balance": account["balance"],
            "from": from_date, "to": to_date, "order": "newest_first", "count": len(items), "transactions": items}


@app.get("/internal/outbox/stats")
def outbox_stats(request: Request):
    require_internal(request)
    with db.pool().connection() as conn:
        return conn.execute("SELECT count(*) FILTER (WHERE published_at IS NULL) AS pending, "
                            "count(*) FILTER (WHERE published_at IS NOT NULL) AS published FROM outbox").fetchone()
