"""notification-service: consumes bank events from RabbitMQ and records notifications.

Delivery is at-least-once, so records are de-duplicated on (event_id, user_id, kind).
Messages that fail processing are dead-lettered to notification-service.dlq for inspection.
If this service is down, events wait in the durable queue and are processed on restart.
"""
import json
from datetime import datetime, timezone
import os
import threading
import uuid

import pika
from fastapi import Query, Request

import db
from common import ApiError, correlation_id_var, create_app, get_logger, log_event, require_user

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/")
EXCHANGE, DLX = "bank.events", "bank.events.dlx"
QUEUE, DLQ = "notification-service.events", "notification-service.dlq"
BINDINGS = ("transfer.completed", "user.login")

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
  id UUID PRIMARY KEY,
  event_id UUID NOT NULL,
  user_id UUID NOT NULL,
  kind TEXT NOT NULL,
  channel TEXT NOT NULL DEFAULT 'IN_APP',
  message TEXT NOT NULL,
  correlation_id TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (event_id, user_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, created_at DESC);
"""

log = get_logger()
_state = {"consumer_connected": False}
_stop = threading.Event()


def _mask(account: str) -> str:
    return "XXXX" + account[-4:] if account else "-"



def _readable_time(iso: str) -> str:
    """'2026-12-04T10:46:51.71+00:00' -> '04 Dec 2026, 10:46 UTC' (falls back to the raw value)."""
    try:
        return datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    except (TypeError, ValueError):
        return str(iso)

def _notifications_for(event: dict) -> list[tuple[str, str, str]]:
    """Return (user_id, kind, message) tuples for an event."""
    if event["type"] == "transfer.completed":
        amt = f"INR {event['amount']:,.2f}"
        return [
            (event["from_user_id"], "TRANSFER_DEBIT",
             f"{amt} was transferred from your account {_mask(event['from_account'])} to {_mask(event['to_account'])}. "
             f"Ref {event['transfer_id']}."),
            (event["to_user_id"], "TRANSFER_CREDIT",
             f"{amt} was credited to your account {_mask(event['to_account'])} from {_mask(event['from_account'])}. "
             f"Ref {event['transfer_id']}."),
        ]
    if event["type"] == "user.login":
        return [(event["user_id"], "LOGIN", f"New sign-in to your account on {_readable_time(event['occurred_at'])}.")]
    return []


def _handle(ch, method, props, body) -> None:
    cid = (props.headers or {}).get("x-correlation-id", "-")
    token = correlation_id_var.set(cid)
    try:
        event = json.loads(body)
        with db.pool().connection() as conn, conn.transaction():
            for user_id, kind, message in _notifications_for(event):
                conn.execute("INSERT INTO notifications (id, event_id, user_id, kind, message, correlation_id) "
                             "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (event_id, user_id, kind) DO NOTHING",
                             (uuid.uuid4(), event["event_id"], user_id, kind, message, cid))
        ch.basic_ack(method.delivery_tag)
        log_event(log, "notification recorded", event_type=event.get("type"), event_id=event.get("event_id"))
    except Exception as exc:
        log_event(log, "event processing failed; dead-lettered", level=40, error=str(exc))
        ch.basic_nack(method.delivery_tag, requeue=False)
    finally:
        correlation_id_var.reset(token)


def _consume_loop() -> None:
    while not _stop.is_set():
        try:
            conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL + "?heartbeat=30"))
            ch = conn.channel()
            ch.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
            ch.exchange_declare(DLX, exchange_type="fanout", durable=True)
            ch.queue_declare(DLQ, durable=True)
            ch.queue_bind(DLQ, DLX)
            ch.queue_declare(QUEUE, durable=True, arguments={"x-dead-letter-exchange": DLX})
            for key in BINDINGS:
                ch.queue_bind(QUEUE, EXCHANGE, routing_key=key)
            ch.basic_qos(prefetch_count=10)
            ch.basic_consume(QUEUE, _handle)
            _state["consumer_connected"] = True
            log_event(log, "consumer connected", queue=QUEUE, bindings=list(BINDINGS))
            ch.start_consuming()
        except Exception as exc:
            _state["consumer_connected"] = False
            log_event(log, "consumer disconnected; retrying", level=30, error=f"{type(exc).__name__}: {exc}")
            _stop.wait(5)


def startup() -> None:
    db.init(SCHEMA)
    threading.Thread(target=_consume_loop, name="event-consumer", daemon=True).start()


app = create_app("notification-service",
                 health_check=lambda: {"database": db.ping(), "consumer_connected": _state["consumer_connected"]},
                 on_startup=startup, on_shutdown=_stop.set)


@app.get("/notifications")
def list_notifications(request: Request, all_users: bool = Query(default=False, alias="all"),
                       limit: int = Query(default=50, ge=1, le=200)):
    user_id, role = require_user(request)
    if all_users and role != "ADMIN":
        raise ApiError(403, "FORBIDDEN", "ADMIN role required to list all notifications")
    with db.pool().connection() as conn:
        if all_users:
            rows = conn.execute("SELECT * FROM notifications ORDER BY created_at DESC LIMIT %s", (limit,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM notifications WHERE user_id=%s ORDER BY created_at DESC LIMIT %s",
                                (user_id, limit)).fetchall()
    return {"notifications": [{**r, "id": str(r["id"]), "event_id": str(r["event_id"]), "user_id": str(r["user_id"])}
                              for r in rows]}
