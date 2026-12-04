"""account-service: open accounts, view balances, list accounts.

It is the single owner of balances. Money movement arrives from transaction-service through
idempotent internal endpoints; a transfer debits and credits inside ONE database transaction.
"""
import os
import secrets
from decimal import Decimal

import httpx
from fastapi import Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

import db
from common import ApiError, create_app, get_logger, log_event, outbound_headers, require_internal, require_user

CUSTOMER_SERVICE_URL = os.getenv("CUSTOMER_SERVICE_URL", "http://customer-service:8000")
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT_SECONDS", "3"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  account_number TEXT PRIMARY KEY,
  user_id UUID NOT NULL,
  account_type TEXT NOT NULL CHECK (account_type IN ('SAVINGS','CURRENT')),
  currency TEXT NOT NULL DEFAULT 'INR',
  balance NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (balance >= 0),
  status TEXT NOT NULL DEFAULT 'ACTIVE',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_accounts_user ON accounts(user_id);
-- Every applied balance change is keyed by a caller-supplied reference => replays never double-apply.
CREATE TABLE IF NOT EXISTS applied_operations (
  ref TEXT PRIMARY KEY,
  result JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

log = get_logger()
app = create_app("account-service", health_check=lambda: {"database": db.ping()}, on_startup=lambda: db.init(SCHEMA))

Money = Field(gt=0, le=Decimal("10000000"), max_digits=12, decimal_places=2)


class OpenAccountIn(BaseModel):
    account_type: str = Field(pattern="^(SAVINGS|CURRENT)$")


class MovementIn(BaseModel):
    ref: str = Field(min_length=8, max_length=100)
    account_number: str
    user_id: str
    amount: Decimal = Money
    direction: str = Field(pattern="^(CREDIT|DEBIT)$")


class TransferIn(BaseModel):
    ref: str = Field(min_length=8, max_length=100)
    from_account: str
    to_account: str
    user_id: str
    amount: Decimal = Money


def _public(row: dict) -> dict:
    return {"account_number": row["account_number"], "user_id": str(row["user_id"]), "account_type": row["account_type"],
            "currency": row["currency"], "balance": float(row["balance"]), "status": row["status"],
            "created_at": row["created_at"].isoformat()}


def _new_account_number() -> str:
    return "1100" + "".join(secrets.choice("0123456789") for _ in range(8))


@app.post("/accounts", status_code=201)
def open_account(data: OpenAccountIn, request: Request):
    user_id, _ = require_user(request)
    # Synchronous REST call with timeout: an account can only be opened for an existing customer profile.
    try:
        r = httpx.get(f"{CUSTOMER_SERVICE_URL}/internal/customers/{user_id}", headers=outbound_headers(), timeout=HTTP_TIMEOUT)
    except httpx.HTTPError as exc:
        raise ApiError(503, "DEPENDENCY_UNAVAILABLE", f"customer-service unavailable: {type(exc).__name__}")
    if r.status_code == 404:
        raise ApiError(409, "PROFILE_REQUIRED", "Create a customer profile (POST /customers) before opening an account")
    if r.status_code != 200:
        raise ApiError(502, "DEPENDENCY_ERROR", "customer-service returned an error")
    with db.pool().connection() as conn:
        for _ in range(5):
            row = conn.execute(
                "INSERT INTO accounts (account_number, user_id, account_type) VALUES (%s,%s,%s) "
                "ON CONFLICT (account_number) DO NOTHING RETURNING *",
                (_new_account_number(), user_id, data.account_type)).fetchone()
            if row:
                break
        else:
            raise ApiError(500, "INTERNAL_ERROR", "Could not allocate an account number")
    log_event(log, "account opened", user_id=user_id, account_number=row["account_number"], account_type=data.account_type)
    return _public(row)


@app.get("/accounts")
def list_accounts(request: Request):
    user_id, _ = require_user(request)
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT * FROM accounts WHERE user_id=%s ORDER BY created_at", (user_id,)).fetchall()
    return {"accounts": [_public(r) for r in rows]}


@app.get("/accounts/{account_number}")
def get_account(account_number: str, request: Request):
    user_id, role = require_user(request)
    with db.pool().connection() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE account_number=%s", (account_number,)).fetchone()
    if not row:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", "Account not found")
    if str(row["user_id"]) != user_id and role != "ADMIN":
        log_event(log, "cross-customer access denied", level=30, user_id=user_id, account_number=account_number)
        raise ApiError(403, "FORBIDDEN", "You can only access your own accounts")
    return _public(row)


# ---------------------------------------------------------------- internal (service-to-service only)

def _replay(conn, ref: str):
    row = conn.execute("SELECT result FROM applied_operations WHERE ref=%s", (ref,)).fetchone()
    return row["result"] if row else None


@app.post("/internal/movements")
def apply_movement(data: MovementIn, request: Request):
    """Deposit (CREDIT) or withdrawal (DEBIT) on an account owned by user_id. Idempotent on ref."""
    require_internal(request)
    with db.pool().connection() as conn, conn.transaction():
        if (prior := _replay(conn, data.ref)) is not None:
            return {**prior, "replayed": True}
        acct = conn.execute("SELECT * FROM accounts WHERE account_number=%s FOR UPDATE", (data.account_number,)).fetchone()
        if not acct:
            raise ApiError(404, "ACCOUNT_NOT_FOUND", "Account not found")
        if str(acct["user_id"]) != data.user_id:
            raise ApiError(403, "FORBIDDEN", "You can only move money on your own accounts")
        delta = data.amount if data.direction == "CREDIT" else -data.amount
        if acct["balance"] + delta < 0:
            raise ApiError(422, "INSUFFICIENT_FUNDS",
                           f"Insufficient funds: available balance is {acct['balance']:.2f}, requested {data.amount:.2f}")
        new = conn.execute("UPDATE accounts SET balance=balance+%s, updated_at=now() WHERE account_number=%s RETURNING balance",
                           (delta, data.account_number)).fetchone()
        result = {"ref": data.ref, "account_number": data.account_number, "balance_after": float(new["balance"])}
        conn.execute("INSERT INTO applied_operations (ref, result) VALUES (%s,%s)", (data.ref, Jsonb(result)))
    log_event(log, "movement applied", ref=data.ref, direction=data.direction, account_number=data.account_number)
    return {**result, "replayed": False}


@app.post("/internal/transfers")
def apply_transfer(data: TransferIn, request: Request):
    """Debit and credit in ONE local ACID transaction (atomic). Idempotent on ref."""
    require_internal(request)
    if data.from_account == data.to_account:
        raise ApiError(422, "SAME_ACCOUNT", "Source and destination accounts must differ")
    with db.pool().connection() as conn, conn.transaction():
        if (prior := _replay(conn, data.ref)) is not None:
            return {**prior, "replayed": True}
        # Lock both rows in a deterministic order to avoid deadlocks between opposite transfers.
        rows = conn.execute("SELECT * FROM accounts WHERE account_number = ANY(%s) ORDER BY account_number FOR UPDATE",
                            ([data.from_account, data.to_account],)).fetchall()
        by_number = {r["account_number"]: r for r in rows}
        src, dst = by_number.get(data.from_account), by_number.get(data.to_account)
        if not src:
            raise ApiError(404, "ACCOUNT_NOT_FOUND", "Source account not found")
        if not dst:
            raise ApiError(404, "ACCOUNT_NOT_FOUND", "Destination account not found")
        if str(src["user_id"]) != data.user_id:
            raise ApiError(403, "FORBIDDEN", "You can only transfer from your own accounts")
        if src["balance"] < data.amount:
            raise ApiError(422, "INSUFFICIENT_FUNDS",
                           f"Insufficient funds: available balance is {src['balance']:.2f}, requested {data.amount:.2f}")
        a = conn.execute("UPDATE accounts SET balance=balance-%s, updated_at=now() WHERE account_number=%s RETURNING balance",
                         (data.amount, data.from_account)).fetchone()
        b = conn.execute("UPDATE accounts SET balance=balance+%s, updated_at=now() WHERE account_number=%s RETURNING balance",
                         (data.amount, data.to_account)).fetchone()
        result = {"ref": data.ref, "from_account": data.from_account, "to_account": data.to_account,
                  "from_balance_after": float(a["balance"]), "to_balance_after": float(b["balance"]),
                  "from_user_id": str(src["user_id"]), "to_user_id": str(dst["user_id"])}
        conn.execute("INSERT INTO applied_operations (ref, result) VALUES (%s,%s)", (data.ref, Jsonb(result)))
    log_event(log, "transfer applied", ref=data.ref, from_account=data.from_account, to_account=data.to_account)
    return {**result, "replayed": False}


@app.get("/internal/accounts/{account_number}")
def internal_get(account_number: str, request: Request):
    require_internal(request)
    with db.pool().connection() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE account_number=%s", (account_number,)).fetchone()
    if not row:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", "Account not found")
    return _public(row)
