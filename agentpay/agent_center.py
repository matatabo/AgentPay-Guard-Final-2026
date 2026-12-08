"""Loopback Agent UI: previews, exact-transaction recovery and bills.

The configured Agent alone signs spends. The merchant gateway stays keyless.
Author: MU JIAN. Last modified by: MU JIAN.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, StrictStr, Field

from .billing import build_history, filter_history, export_csv
from .chain_api import hex32
from .evm import policy_state
from .fee_preview import FeeGuardError, FeeLimits

STATIC = Path(__file__).resolve().parent / "static"


class EmptyCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PayCommand(EmptyCommand):
    preview_id: StrictStr = Field(min_length=16, max_length=128)


class RecoverCommand(EmptyCommand):
    transaction_hash: StrictStr = Field(pattern=r"^0x[0-9a-fA-F]{64}$")


def _public_result(result):
    # Explicitly omit the client's delivery proof/signature and private journal.
    return {key: result.get(key) for key in
            ("status", "body", "transaction_hash", "recoverable", "gas_fee")}


def create_center_app(agent, policy_id, *, limits=None, mode=None, preview_seconds=45):
    """Use an already configured Agent; browser inputs cannot change its scope."""
    policy_id = hex32(policy_id)
    limits = limits or FeeLimits(max_fee_wei=10**15, max_gas_price_wei=20 * 10**9,
                                 min_balance_wei=10**13)
    if not 1 <= preview_seconds <= 120:
        raise ValueError("Preview lifetime must be between 1 and 120 seconds")
    detected = "local-evm" if agent.allow_local else "base-sepolia"
    if mode is not None and mode != detected:
        raise ValueError("Center mode does not match its configured Agent")
    app = FastAPI(title="AgentPay purchase center", docs_url=None, redoc_url=None,
                  openapi_url=None)
    operation = threading.Lock()
    previews = {}
    csrf_token = secrets.token_urlsafe(32)
    cached_history = {"rows": [], "gas_fees": {}, "purchase_total_wei": "0"}

    def response(body, status=200):
        return JSONResponse(body, status_code=status)

    def error(code, message, status=409):
        return response({"error": {"code": code, "message": message}}, status)

    def history_snapshot():
        with agent._journal_lock():
            return build_history(agent.web3, agent._load_journal())

    def state_body(busy=False):
        return {"mode": detected, "chain_id": agent.chain_id,
                "agent": agent.account.address, "contract": agent.contract.address,
                "policy_id": policy_id, "price_wei": str(agent.config["price_wei"]),
                "csrf_token": csrf_token, "limits": {key: str(value) if value is not None else None
                    for key, value in asdict(limits).items()},
                "history": cached_history, "busy": busy}

    @app.middleware("http")
    async def loopback_boundary(request: Request, call_next):
        host_header = request.headers.get("host", "")
        try:
            parsed = urlsplit("//" + host_header)
            _ = parsed.port
            valid_host = (parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                and parsed.username is None and parsed.password is None
                and not (parsed.path or parsed.query or parsed.fragment))
        except ValueError:
            valid_host = False
        origin = request.headers.get("origin")
        try:
            parsed_origin = urlsplit(origin) if origin else None
            valid_origin = not origin or (parsed_origin.scheme == request.url.scheme
                and parsed_origin.netloc.lower() == host_header.lower()
                and not (parsed_origin.path or parsed_origin.query or parsed_origin.fragment))
        except ValueError:
            valid_origin = False
        if not valid_host or not valid_origin or request.headers.get("sec-fetch-site") == "cross-site":
            return error("LOCAL_ONLY", "Use this center directly on its loopback address", 403)
        if request.method == "POST":
            if not secrets.compare_digest(request.headers.get("X-Center-Token", ""), csrf_token):
                return error("TOKEN_REQUIRED", "Refresh this page before submitting an action", 403)
            if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
                return error("JSON_REQUIRED", "Actions require application/json", 415)
            # Enforce the actual size, including chunked requests; not just a
            # caller-supplied Content-Length. No arbitrary keys/config accepted.
            total = 0
            chunks = []
            async for chunk in request.stream():
                total += len(chunk)
                if total > 4096:
                    return error("BODY_TOO_LARGE", "Action body exceeds 4 KiB", 413)
                chunks.append(chunk)
            request._body = b"".join(chunks)
        result = await call_next(request)
        result.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        return result

    @app.get("/")
    def home():
        return FileResponse(STATIC / "agent_center.html")

    @app.get("/static/agent_center.{extension}")
    def asset(extension: str):
        if extension not in {"js", "css"}:
            return error("NOT_FOUND", "Unknown asset", 404)
        return FileResponse(STATIC / ("agent_center." + extension))

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": detected, "service": "agent-center"}

    @app.get("/api/center")
    def state():
        nonlocal cached_history
        if not operation.acquire(blocking=False):
            return state_body(True)
        try:
            cached_history = history_snapshot()
            return state_body()
        except Exception:
            return error("HISTORY_UNAVAILABLE", "Could not read the configured purchase journal", 503)
        finally:
            operation.release()

    @app.post("/api/preview")
    def preview(command: EmptyCommand):
        if not operation.acquire(blocking=False):
            return error("CENTER_BUSY", "Wait for the current action", 409)
        try:
            result = agent.preview(policy_id, fee_limits=limits)
            remaining = policy_state(agent.contract, policy_id)
            result["policy_remaining_wei"] = str(max(0,
                remaining["cap"] - remaining["spent"] - remaining["refunded"]))
            result["payment_amount_wei"] = str(agent.config["price_wei"])
            expires = time.time() + preview_seconds
            result["expires_at"] = datetime.fromtimestamp(expires, timezone.utc).isoformat()
            preview_id = secrets.token_urlsafe(24)
            # The browser gets estimates only; the exact validated quote and
            # journal revision stay bound to its opaque, one-use confirmation.
            if result.get("allowed"):
                while len(previews) >= 128:
                    previews.pop(next(iter(previews)))
                previews[preview_id] = {"quote": result["quote"],
                    "revision": result["journal_revision"], "deadline": time.monotonic() + preview_seconds,
                    "used": False, "result": None}
                result["preview_id"] = preview_id
            result.pop("quote", None)
            result.pop("journal_revision", None)
            return result
        except Exception:
            return error("PREVIEW_UNAVAILABLE", "No payment was signed. Check network, policy and API availability", 503)
        finally:
            operation.release()

    @app.post("/api/pay")
    def pay(command: PayCommand):
        if not operation.acquire(blocking=False):
            return error("CENTER_BUSY", "Wait for the current action", 409)
        try:
            item = previews.get(command.preview_id)
            if item is None:
                return error("PREVIEW_REQUIRED", "Create a fresh preview before paying", 410)
            if item["result"] is not None:
                return item["result"]  # Lost HTTP response / repeated click: no second spend.
            if item["used"]:
                return error("RECOVERY_REQUIRED", "Inspect the original purchase in the recovery center")
            if time.monotonic() >= item["deadline"]:
                return error("PREVIEW_EXPIRED", "This preview expired; create a fresh one", 410)
            item["used"] = True
            try:
                result = _public_result(agent.pay(policy_id, quote=item["quote"], fee_limits=limits,
                                                   expected_revision=item["revision"]))
            except FeeGuardError as exc:
                return error(exc.code, "Fresh fee checks blocked signing. Create a new preview")
            except Exception:
                # The call could have journaled/broadcast before it failed. A
                # new preview is never an automatic retry of uncertain spend.
                return error("PAYMENT_NOT_COMPLETED", "Inspect the recovery center before any new purchase", 503)
            item["result"] = result
            return result
        finally:
            operation.release()

    @app.post("/api/recover")
    def recover(command: RecoverCommand):
        if not operation.acquire(blocking=False):
            return error("CENTER_BUSY", "Wait for the current action", 409)
        try:
            with agent._journal_lock():
                journal = agent._load_journal()
                entry = next((item for item in journal["entries"]
                    if item["transaction_hash"].lower() == command.transaction_hash.lower()
                    and item["policy_id"] == policy_id), None)
                if entry is None:
                    return error("PURCHASE_NOT_FOUND", "Only this Agent's recorded purchases can be recovered", 404)
                if entry["state"] == "reverted":
                    return error("PAYMENT_REVERTED", "A reverted transaction cannot be replaced by recovery")
            return _public_result(agent.resume_transaction(command.transaction_hash))
        except Exception:
            return error("RECOVERY_UNAVAILABLE", "Could not finish recovery; the original journal is retained", 503)
        finally:
            operation.release()

    def filtered(state, search):
        return filter_history(history_snapshot(), state=state, search=search)

    @app.get("/api/history")
    def history(state: str | None = None, search: str | None = None):
        if not operation.acquire(blocking=False):
            return error("CENTER_BUSY", "Wait for the current action", 409)
        try:
            return filtered(state, search)
        except Exception:
            return error("HISTORY_UNAVAILABLE", "Could not read purchase history", 503)
        finally:
            operation.release()

    @app.get("/api/history.csv")
    def csv_history(state: str | None = None, search: str | None = None):
        if not operation.acquire(blocking=False):
            return error("CENTER_BUSY", "Wait for the current action", 409)
        try:
            return Response("\ufeff" + export_csv(filtered(state, search)), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": 'attachment; filename="agentpay-bills.csv"'})
        except Exception:
            return error("HISTORY_UNAVAILABLE", "Could not export purchase history", 503)
        finally:
            operation.release()

    # No HTTP endpoint exposes these objects or accepts replacement config.
    app.state.agent = agent
    return app
