"""auth-service: registration, login, JWT issue/validation, roles (CUSTOMER, ADMIN)."""
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
import pika
from fastapi import BackgroundTasks, Request
from pydantic import BaseModel, Field, field_validator

import db
from common import ApiError, correlation_id_var, create_app, get_logger, log_event, require_internal, require_user

JWT_SECRET = os.environ["JWT_SECRET"]
JWT_TTL_MINUTES = int(os.getenv("JWT_TTL_MINUTES", "60"))
RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/")
EXCHANGE = "bank.events"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id UUID PRIMARY KEY,
  email TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('CUSTOMER','ADMIN')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

log = get_logger()


def _hash(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def startup() -> None:
    db.init(SCHEMA)
    admin_email, admin_password = os.getenv("ADMIN_EMAIL"), os.getenv("ADMIN_PASSWORD")
    if admin_email and admin_password:
        with db.pool().connection() as conn:
            conn.execute(
                "INSERT INTO users (id, email, password_hash, role) VALUES (%s,%s,%s,'ADMIN') ON CONFLICT (email) DO NOTHING",
                (uuid.uuid4(), admin_email.lower(), _hash(admin_password)))
        log_event(log, "admin user ensured", email_domain=admin_email.split("@")[-1])


app = create_app("auth-service", health_check=lambda: {"database": db.ping()}, on_startup=startup)


class Credentials(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=8, max_length=64)  # bcrypt input limit is 72 bytes

    @field_validator("email")
    @classmethod
    def valid_email(cls, v: str) -> str:
        if not EMAIL_RE.match(v):
            raise ValueError("must be a valid email address")
        return v.lower().strip()


class TokenIn(BaseModel):
    token: str


def publish_login_event(user_id: str, correlation_id: str) -> None:
    """Best effort: login must never fail or wait because the broker is down."""
    try:
        conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL + "?connection_attempts=1&socket_timeout=3"))
        ch = conn.channel()
        ch.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
        event = {"event_id": str(uuid.uuid4()), "type": "user.login", "user_id": user_id,
                 "occurred_at": datetime.now(timezone.utc).isoformat(), "correlation_id": correlation_id}
        ch.basic_publish(EXCHANGE, "user.login", json.dumps(event),
                         pika.BasicProperties(delivery_mode=2, content_type="application/json",
                                              headers={"x-correlation-id": correlation_id}))
        conn.close()
    except Exception as exc:
        log_event(log, "login event publish failed", level=30, error=str(exc))


@app.post("/auth/register", status_code=201)
def register(data: Credentials):
    """Self-registration always creates a CUSTOMER. ADMIN accounts are seeded from configuration."""
    user_id = uuid.uuid4()
    with db.pool().connection() as conn:
        row = conn.execute(
            "INSERT INTO users (id, email, password_hash, role) VALUES (%s,%s,%s,'CUSTOMER') "
            "ON CONFLICT (email) DO NOTHING RETURNING id", (user_id, data.email, _hash(data.password))).fetchone()
    if not row:
        raise ApiError(409, "EMAIL_EXISTS", "This email is already registered")
    log_event(log, "user registered", user_id=str(user_id))
    return {"user_id": str(user_id), "email": data.email, "role": "CUSTOMER"}


@app.post("/auth/login")
def login(data: Credentials, background: BackgroundTasks):
    with db.pool().connection() as conn:
        user = conn.execute("SELECT * FROM users WHERE email=%s", (data.email,)).fetchone()
    if not user or not bcrypt.checkpw(data.password.encode(), user["password_hash"].encode()):
        log_event(log, "login failed", level=30)
        raise ApiError(401, "INVALID_CREDENTIALS", "Invalid email or password")
    now = datetime.now(timezone.utc)
    claims = {"sub": str(user["id"]), "role": user["role"], "email": user["email"], "iat": now,
              "exp": now + timedelta(minutes=JWT_TTL_MINUTES), "jti": str(uuid.uuid4()), "iss": "bank-auth-service"}
    token = jwt.encode(claims, JWT_SECRET, algorithm="HS256")
    background.add_task(publish_login_event, str(user["id"]), correlation_id_var.get())
    log_event(log, "login succeeded", user_id=str(user["id"]), role=user["role"])
    return {"access_token": token, "token_type": "bearer", "expires_in": JWT_TTL_MINUTES * 60,
            "user_id": str(user["id"]), "role": user["role"]}


@app.post("/auth/validate")
def validate(data: TokenIn, request: Request):
    """Called by the api-gateway for every protected request (internal only)."""
    require_internal(request)
    try:
        claims = jwt.decode(data.token, JWT_SECRET, algorithms=["HS256"], issuer="bank-auth-service")
    except jwt.ExpiredSignatureError:
        raise ApiError(401, "TOKEN_EXPIRED", "Token has expired")
    except jwt.InvalidTokenError:
        raise ApiError(401, "INVALID_TOKEN", "Token is invalid")
    return {"valid": True, "user_id": claims["sub"], "role": claims["role"], "email": claims.get("email"),
            "exp": claims["exp"]}


@app.get("/auth/me")
def me(request: Request):
    user_id, _ = require_user(request)
    with db.pool().connection() as conn:
        user = conn.execute("SELECT id, email, role, created_at FROM users WHERE id=%s", (user_id,)).fetchone()
    if not user:
        raise ApiError(404, "NOT_FOUND", "User not found")
    return {"user_id": str(user["id"]), "email": user["email"], "role": user["role"], "created_at": user["created_at"]}
