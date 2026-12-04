"""api-gateway: single entry point - routing, token validation (via auth-service), rate limiting,
correlation IDs and identity propagation.

Downstream services are not published on the host; they trust the x-user-id / x-user-role headers
because only the gateway can reach them, and the gateway always strips client-supplied copies.
"""
import asyncio
import hashlib
import os
import time
from collections import defaultdict, deque
from pathlib import Path

import httpx
from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, Response

from common import correlation_id_var, create_app, error_body, get_logger, log_event

SERVICES = {
    "auth": os.getenv("AUTH_SERVICE_URL", "http://auth-service:8000"),
    "customer": os.getenv("CUSTOMER_SERVICE_URL", "http://customer-service:8000"),
    "account": os.getenv("ACCOUNT_SERVICE_URL", "http://account-service:8000"),
    "transaction": os.getenv("TRANSACTION_SERVICE_URL", "http://transaction-service:8000"),
    "notification": os.getenv("NOTIFICATION_SERVICE_URL", "http://notification-service:8000"),
    "document": os.getenv("DOCUMENT_SERVICE_URL", "http://document-service:8000"),
    "ai": os.getenv("AI_SERVICE_URL", "http://ai-assistant-service:8000"),
}
INTERNAL_TOKEN = os.getenv("INTERNAL_SERVICE_TOKEN", "")
RATE_LIMIT = int(os.getenv("GATEWAY_RATE_LIMIT_PER_MINUTE", "120"))
DEFAULT_TIMEOUT = float(os.getenv("GATEWAY_TIMEOUT_SECONDS", "15"))
AI_TIMEOUT = float(os.getenv("GATEWAY_AI_TIMEOUT_SECONDS", "120"))
TOKEN_CACHE_SECONDS = 60
PUBLIC = {("POST", "/auth/register"), ("POST", "/auth/login")}
STRIP_REQUEST = {"host", "content-length", "authorization", "x-user-id", "x-user-role", "x-user-email",
                 "x-internal-token", "x-correlation-id", "connection"}
PASS_RESPONSE = {"content-type", "content-disposition", "retry-after", "idempotent-replay",
                 "x-ratelimit-limit", "x-ratelimit-remaining"}
UI_FILE = Path(__file__).with_name("ui") / "index.html"

log = get_logger()
app = create_app("api-gateway")
_client = httpx.AsyncClient()
_token_cache: dict[str, tuple[float, dict]] = {}
_hits: dict[str, deque] = defaultdict(deque)


def resolve(method: str, path: str) -> tuple[str | None, str | None]:
    """Return (service, required_role) for a path, or (None, None) if not routable."""
    parts = path.strip("/").split("/")
    if "internal" in parts:
        return None, None  # service-to-service endpoints are never exposed
    head = parts[0]
    if head == "accounts" and len(parts) == 3 and parts[2] == "statement":
        return "transaction", None
    if head == "documents":
        return "document", "ADMIN"
    if head == "ai":
        admin_only = (method == "POST" and path.rstrip("/") == "/ai/ingest") or (len(parts) > 1 and parts[1] in ("audit", "stats", "usage", "config", "eval"))
        return "ai", "ADMIN" if admin_only else None
    mapping = {"auth": "auth", "customers": "customer", "accounts": "account", "transactions": "transaction",
               "notifications": "notification"}
    return mapping.get(head), None


def rate_limited(key: str) -> tuple[bool, int, int]:
    now = time.monotonic()
    window = _hits[key]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= RATE_LIMIT:
        return True, 0, int(60 - (now - window[0])) + 1
    window.append(now)
    return False, RATE_LIMIT - len(window), 0


async def validate_token(token: str) -> dict | None:
    """Ask auth-service to validate the JWT; cache positive results briefly."""
    key = hashlib.sha256(token.encode()).hexdigest()
    cached = _token_cache.get(key)
    if cached and cached[0] > time.time():
        return cached[1]
    r = await _client.post(f"{SERVICES['auth']}/auth/validate", json={"token": token}, timeout=5,
                           headers={"x-internal-token": INTERNAL_TOKEN, "x-correlation-id": correlation_id_var.get()})
    if r.status_code != 200:
        return None
    claims = r.json()
    _token_cache[key] = (min(claims["exp"], time.time() + TOKEN_CACHE_SECONDS), claims)
    if len(_token_cache) > 10000:
        _token_cache.clear()
    return claims


@app.get("/", include_in_schema=False)
def ui():
    return FileResponse(UI_FILE) if UI_FILE.exists() else JSONResponse({"service": "api-gateway"})


UI_ASSETS = {"app.js": None, "app.css": None, "inter.woff2": "font/woff2"}


@app.get("/ui/{name}", include_in_schema=False)
def ui_asset(name: str):
    if name not in UI_ASSETS:
        return JSONResponse(error_body("NOT_FOUND", "Not found"), 404)
    return FileResponse(UI_FILE.with_name(name), media_type=UI_ASSETS[name],
                        headers={"Cache-Control": "max-age=86400"} if name.endswith(".woff2") else None)


@app.get("/health/all")
async def health_all():
    async def check(name: str, url: str):
        try:
            r = await _client.get(f"{url}/health", timeout=3, headers={"x-correlation-id": correlation_id_var.get()})
            return name, r.json() | {"http_status": r.status_code}
        except Exception as exc:
            return name, {"status": "down", "error": type(exc).__name__}
    results = dict(await asyncio.gather(*(check(n, u) for n, u in SERVICES.items())))
    overall = "ok" if all(v.get("status") == "ok" for v in results.values()) else "degraded"
    return {"status": overall, "gateway": "ok", "services": results}


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(path: str, request: Request):
    full_path = "/" + path
    method = request.method
    service, required_role = resolve(method, full_path)
    if not service:
        return JSONResponse(error_body("NOT_FOUND", f"No route for {method} {full_path}"), 404)

    headers = {k: v for k, v in request.headers.items() if k.lower() not in STRIP_REQUEST}
    headers["x-correlation-id"] = correlation_id_var.get()
    rate_key = f"ip:{request.client.host if request.client else 'unknown'}"

    if (method, full_path.rstrip("/")) not in PUBLIC:
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token:
            return JSONResponse(error_body("UNAUTHORIZED", "A bearer token is required"), 401)
        try:
            claims = await validate_token(token)
        except httpx.HTTPError:
            return JSONResponse(error_body("SERVICE_UNAVAILABLE", "auth-service unavailable"), 503)
        if not claims:
            return JSONResponse(error_body("UNAUTHORIZED", "Token is invalid or expired"), 401)
        if required_role and claims["role"] != required_role:
            log_event(log, "role check failed", level=30, user_id=claims["user_id"], path=full_path)
            return JSONResponse(error_body("FORBIDDEN", f"{required_role} role required"), 403)
        headers.update({"x-user-id": claims["user_id"], "x-user-role": claims["role"]})
        request.state.user_id = claims["user_id"]  # so the gateway access log records the authenticated user
        rate_key = f"user:{claims['user_id']}"

    limited, remaining, retry_after = rate_limited(rate_key)
    if limited:
        return JSONResponse(error_body("RATE_LIMITED", "Too many requests; slow down"), 429,
                            headers={"Retry-After": str(retry_after)})

    timeout = AI_TIMEOUT if service == "ai" else DEFAULT_TIMEOUT
    try:
        upstream = await _client.request(method, SERVICES[service] + full_path, params=request.query_params,
                                         headers=headers, content=await request.body(), timeout=timeout)
    except httpx.TimeoutException:
        return JSONResponse(error_body("GATEWAY_TIMEOUT", f"{service}-service did not respond within {timeout:.0f}s"), 504)
    except httpx.HTTPError as exc:
        return JSONResponse(error_body("SERVICE_UNAVAILABLE", f"{service}-service unavailable ({type(exc).__name__})"), 503)

    out_headers = {k: v for k, v in upstream.headers.items() if k.lower() in PASS_RESPONSE}
    out_headers["X-RateLimit-Remaining"] = str(remaining)
    return Response(upstream.content, status_code=upstream.status_code, headers=out_headers)
