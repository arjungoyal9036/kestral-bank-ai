"""Platform helpers: correlation IDs, JSON logging, structured errors, health.

Each service keeps its own copy of this file so services stay independently
buildable and deployable (no shared library coupling between codebases).
"""
import contextvars
import json
import logging
import os
import sys
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

SERVICE_NAME = os.getenv("SERVICE_NAME", "service")
correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")


class ApiError(Exception):
    """Raise to return {"error": {code, message, correlation_id}} with a status code."""

    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "service": SERVICE_NAME,
            "correlation_id": correlation_id_var.get(),
            "msg": record.getMessage(),
        }
        extra = getattr(record, "extra_fields", None)
        if extra:
            entry.update(extra)
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def get_logger(name: str | None = None) -> logging.Logger:
    root = logging.getLogger()
    if not getattr(root, "_bank_configured", False):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        root.handlers = [handler]
        root.setLevel(os.getenv("LOG_LEVEL", "INFO"))
        logging.getLogger("uvicorn.access").disabled = True  # replaced by our access log
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("pika").setLevel(logging.CRITICAL)
        root._bank_configured = True  # type: ignore[attr-defined]
    return logging.getLogger(name or SERVICE_NAME)


def log_event(logger: logging.Logger, msg: str, level: int = logging.INFO, **fields) -> None:
    logger.log(level, msg, extra={"extra_fields": fields})


def error_body(code: str, message: str, details: dict | None = None) -> dict:
    body = {"error": {"code": code, "message": message, "correlation_id": correlation_id_var.get()}}
    if details:
        body["error"]["details"] = details
    return body


_STATUS_CODES = {400: "BAD_REQUEST", 401: "UNAUTHORIZED", 403: "FORBIDDEN", 404: "NOT_FOUND",
                 405: "METHOD_NOT_ALLOWED", 409: "CONFLICT", 413: "PAYLOAD_TOO_LARGE",
                 422: "VALIDATION_ERROR", 429: "RATE_LIMITED", 502: "BAD_GATEWAY",
                 503: "SERVICE_UNAVAILABLE", 504: "GATEWAY_TIMEOUT"}


def create_app(title: str, health_check=None, on_startup=None, on_shutdown=None) -> FastAPI:
    """FastAPI app with correlation-ID middleware, access logging, JSON errors and /health."""
    logger = get_logger()

    @asynccontextmanager
    async def lifespan(_app):
        if on_startup:
            on_startup()
        log_event(logger, "service started")
        yield
        if on_shutdown:
            on_shutdown()

    app = FastAPI(title=title, lifespan=lifespan)

    @app.middleware("http")
    async def correlation_middleware(request: Request, call_next):
        cid = request.headers.get("x-correlation-id") or str(uuid.uuid4())
        token = correlation_id_var.set(cid)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:  # pragma: no cover - last resort
            logger.exception("unhandled error")
            response = JSONResponse(error_body("INTERNAL_ERROR", "Unexpected server error"), 500)
        response.headers["X-Correlation-ID"] = cid
        if request.url.path != "/health":
            log_event(logger, "request", method=request.method, path=request.url.path,
                      status=response.status_code, duration_ms=round((time.perf_counter() - start) * 1000, 1),
                      user_id=getattr(request.state, "user_id", None) or request.headers.get("x-user-id"))
        correlation_id_var.reset(token)
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(_: Request, exc: ApiError):
        return JSONResponse(error_body(exc.code, exc.message, exc.details), exc.status)

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(_: Request, exc: StarletteHTTPException):
        return JSONResponse(error_body(_STATUS_CODES.get(exc.status_code, "ERROR"), str(exc.detail)), exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_: Request, exc: RequestValidationError):
        problems = [{"field": ".".join(str(p) for p in e["loc"][1:]), "issue": e["msg"]} for e in exc.errors()]
        return JSONResponse(error_body("VALIDATION_ERROR", "Request validation failed", {"problems": problems}), 422)

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception):
        logger.exception("unhandled error")
        return JSONResponse(error_body("INTERNAL_ERROR", "Unexpected server error"), 500)

    @app.get("/health")
    def health():
        checks = {}
        status = "ok"
        if health_check:
            try:
                checks = health_check() or {}
            except Exception as exc:  # report, do not raise
                checks = {"error": str(exc)}
                status = "degraded"
            if any(v is False for v in checks.values()):
                status = "degraded"
        body = {"status": status, "service": SERVICE_NAME, "checks": checks}
        return JSONResponse(body, 200 if status == "ok" else 503)

    return app


def require_user(request: Request) -> tuple[str, str]:
    """Identity is injected by the api-gateway after JWT validation."""
    user_id = request.headers.get("x-user-id")
    if not user_id:
        raise ApiError(401, "UNAUTHORIZED", "Missing authenticated user context")
    return user_id, request.headers.get("x-user-role", "CUSTOMER")


def require_internal(request: Request) -> None:
    """Service-to-service endpoints require the shared internal token (never routed by the gateway)."""
    expected = os.getenv("INTERNAL_SERVICE_TOKEN", "")
    if not expected or request.headers.get("x-internal-token") != expected:
        raise ApiError(403, "FORBIDDEN", "Internal endpoint")


def outbound_headers(user_id: str | None = None, role: str | None = None) -> dict:
    headers = {"x-correlation-id": correlation_id_var.get(), "x-internal-token": os.getenv("INTERNAL_SERVICE_TOKEN", "")}
    if user_id:
        headers["x-user-id"] = user_id
    if role:
        headers["x-user-role"] = role
    return headers
