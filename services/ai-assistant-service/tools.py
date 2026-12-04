"""Function (tool) calling for the transaction-explanation use case.

The model may only *request* a tool call. This service:
  1. validates the arguments against the schema,
  2. verifies the authenticated caller owns the account (via account-service; the model's word is never trusted),
  3. executes the call through transaction-service with the caller's identity (a second ownership check there),
  4. returns minimised data (counterparty accounts masked) to the model.
"""
import json
import re

import httpx

import config
from common import get_logger, log_event, outbound_headers

log = get_logger("tools")
ACCOUNT_RE = re.compile(r"^\d{6,20}$")

TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "list_my_accounts",
        "description": "List the authenticated customer's own accounts (account number, type, balance).",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}},
    {"type": "function", "function": {
        "name": "get_recent_transactions",
        "description": "Get the most recent transactions (newest first, with running balance) for one of the "
                       "authenticated customer's own accounts.",
        "parameters": {"type": "object", "properties": {
            "account_id": {"type": "string", "description": "The customer's account number, digits only."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "How many transactions (default 5)."}},
            "required": ["account_id"], "additionalProperties": False}}},
]


def _mask_account(number: str | None) -> str | None:
    return f"XXXX{number[-4:]}" if number else None


def _owned_accounts(user_id: str) -> list[dict]:
    r = httpx.get(f"{config.ACCOUNT_SERVICE_URL}/accounts", headers=outbound_headers(user_id, "CUSTOMER"),
                  timeout=config.HTTP_TIMEOUT_SECONDS)
    r.raise_for_status()
    return r.json()["accounts"]


def summarise_transactions(transactions: list[dict]) -> dict:
    """Totals for the returned rows, computed here so the model never has to do arithmetic.

    Rows arrive newest first, each with the running balance after it.
    """
    if not transactions:
        return {"count": 0, "money_in": 0.0, "money_out": 0.0, "net_change": 0.0,
                "balance_before": None, "balance_after": None}
    signed = [float(t["signed_amount"]) for t in transactions]
    oldest, newest = transactions[-1], transactions[0]
    money_in = round(sum(a for a in signed if a > 0), 2)
    money_out = round(-sum(a for a in signed if a < 0), 2)
    return {"count": len(transactions), "money_in": money_in, "money_out": money_out,
            "net_change": round(money_in - money_out, 2),
            "balance_before": round(float(oldest["running_balance"]) - float(oldest["signed_amount"]), 2),
            "balance_after": round(float(newest["running_balance"]), 2)}


def execute(name: str, raw_args: str, user_id: str) -> tuple[dict, dict]:
    """Run a tool call for user_id. Returns (result_for_model, trace_for_audit)."""
    trace = {"tool": name, "status": "ok"}
    try:
        args = json.loads(raw_args or "{}")
        if not isinstance(args, dict):
            raise ValueError
    except ValueError:
        trace["status"] = "invalid_arguments"
        return {"error": "INVALID_ARGUMENTS", "message": "Arguments must be a JSON object."}, trace

    try:
        if name == "list_my_accounts":
            accounts = _owned_accounts(user_id)
            trace["rows"] = len(accounts)
            return {"accounts": [{"account_id": a["account_number"], "type": a["account_type"],
                                  "balance": a["balance"], "currency": a["currency"]} for a in accounts]}, trace

        if name == "get_recent_transactions":
            account_id = str(args.get("account_id", "")).strip()
            limit = args.get("limit", 5)
            trace["arguments"] = {"account_id": _mask_account(account_id), "limit": limit}
            if not ACCOUNT_RE.match(account_id) or not isinstance(limit, int) or not 1 <= limit <= 20:
                trace["status"] = "invalid_arguments"
                return {"error": "INVALID_ARGUMENTS", "message": "account_id must be digits; limit 1-20."}, trace
            # Ownership validation BEFORE execution: the account must belong to the authenticated caller.
            if account_id not in {a["account_number"] for a in _owned_accounts(user_id)}:
                trace["status"] = "access_denied"
                log_event(log, "tool call denied: account not owned by caller", level=30, user_id=user_id,
                          account=_mask_account(account_id))
                return {"error": "ACCESS_DENIED",
                        "message": "This account does not belong to the signed-in customer. Do not reveal any data."}, trace
            r = httpx.get(f"{config.TRANSACTION_SERVICE_URL}/accounts/{account_id}/statement", params={"limit": limit},
                          headers=outbound_headers(user_id, "CUSTOMER"), timeout=config.HTTP_TIMEOUT_SECONDS)
            if r.status_code in (403, 404):
                trace["status"] = "access_denied"
                return {"error": "ACCESS_DENIED", "message": "Account not available."}, trace
            r.raise_for_status()
            stmt = r.json()
            trace["rows"] = stmt["count"]
            return {"account_id": _mask_account(account_id), "current_balance": stmt["current_balance"],
                    "currency": "INR", "summary": summarise_transactions(stmt["transactions"]), "transactions": [
                        {"date": t["date"][:16].replace("T", " "), "type": t["type"], "amount": t["amount"],
                         "signed_amount": t["signed_amount"], "balance_after": t["running_balance"],
                         "counterparty_account": _mask_account(t["counterparty_account"]),
                         "description": t["description"]} for t in stmt["transactions"]]}, trace

        trace["status"] = "unknown_tool"
        return {"error": "UNKNOWN_TOOL", "message": f"No tool named {name}."}, trace
    except httpx.HTTPError as exc:
        trace["status"] = "dependency_error"
        log_event(log, "tool dependency error", level=40, tool=name, error=type(exc).__name__)
        return {"error": "TEMPORARILY_UNAVAILABLE", "message": "Transaction data is temporarily unavailable."}, trace
