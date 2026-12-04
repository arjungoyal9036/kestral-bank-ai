"""customer-service: customer profile and KYC status."""
from datetime import date

from fastapi import Request
from pydantic import BaseModel, Field

import db
from common import ApiError, create_app, get_logger, log_event, require_internal, require_user

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
  user_id UUID PRIMARY KEY,
  full_name TEXT NOT NULL,
  phone TEXT,
  date_of_birth DATE,
  address TEXT,
  kyc_status TEXT NOT NULL DEFAULT 'PENDING' CHECK (kyc_status IN ('PENDING','VERIFIED','REJECTED')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

log = get_logger()
app = create_app("customer-service", health_check=lambda: {"database": db.ping()}, on_startup=lambda: db.init(SCHEMA))


class ProfileIn(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=20)
    date_of_birth: date | None = None
    address: str | None = Field(default=None, max_length=300)


class KycIn(BaseModel):
    kyc_status: str = Field(pattern="^(PENDING|VERIFIED|REJECTED)$")


def _out(row: dict) -> dict:
    return {**row, "user_id": str(row["user_id"])}


@app.post("/customers", status_code=201)
def create_or_update_profile(data: ProfileIn, request: Request):
    user_id, _ = require_user(request)
    with db.pool().connection() as conn:
        row = conn.execute(
            """INSERT INTO customers (user_id, full_name, phone, date_of_birth, address) VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (user_id) DO UPDATE SET full_name=EXCLUDED.full_name, phone=EXCLUDED.phone,
                 date_of_birth=EXCLUDED.date_of_birth, address=EXCLUDED.address, updated_at=now()
               RETURNING *""",
            (user_id, data.full_name, data.phone, data.date_of_birth, data.address)).fetchone()
    log_event(log, "customer profile saved", user_id=user_id)
    return _out(row)


@app.get("/customers/me")
def my_profile(request: Request):
    user_id, _ = require_user(request)
    with db.pool().connection() as conn:
        row = conn.execute("SELECT * FROM customers WHERE user_id=%s", (user_id,)).fetchone()
    if not row:
        raise ApiError(404, "PROFILE_NOT_FOUND", "Create your customer profile first with POST /customers")
    return _out(row)


@app.patch("/customers/{user_id}/kyc")
def set_kyc(user_id: str, data: KycIn, request: Request):
    _, role = require_user(request)
    if role != "ADMIN":
        raise ApiError(403, "FORBIDDEN", "ADMIN role required")
    with db.pool().connection() as conn:
        row = conn.execute("UPDATE customers SET kyc_status=%s, updated_at=now() WHERE user_id=%s RETURNING *",
                           (data.kyc_status, user_id)).fetchone()
    if not row:
        raise ApiError(404, "PROFILE_NOT_FOUND", "Customer not found")
    log_event(log, "kyc status changed", target_user_id=user_id, kyc_status=data.kyc_status)
    return _out(row)


@app.get("/internal/customers/{user_id}")
def internal_get(user_id: str, request: Request):
    """Used by account-service to confirm a profile exists before opening an account."""
    require_internal(request)
    with db.pool().connection() as conn:
        row = conn.execute("SELECT user_id, full_name, kyc_status FROM customers WHERE user_id=%s",
                           (user_id,)).fetchone()
    if not row:
        raise ApiError(404, "PROFILE_NOT_FOUND", "Customer profile not found")
    return _out(row)
