"""Optional local call-pack UI beside the stable single-payment center.

Author: MU JIAN. Last modified by: MU JIAN.
"""
from pathlib import Path
import threading

from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from .agent_center import create_center_app
from .billing import build_history, filter_history
from .chain_api import hex32
from .fee_preview import FeeLimits
from .prepaid_client import PrepaidPaymentAgent

STATIC = Path(__file__).resolve().parent / "static"


class UseCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transaction_hash: StrictStr = Field(pattern=r"^0x[0-9a-fA-F]{64}$")
    request_id: StrictStr = Field(pattern=r"^0x[0-9a-fA-F]{64}$")


def create_prepaid_center_app(agent, policy_id, *, limits=None):
    if not isinstance(agent, PrepaidPaymentAgent):
        raise ValueError("Call-pack center requires the fixed-package Agent")
    policy_id = hex32(policy_id)
    app = create_center_app(agent, policy_id, limits=limits or FeeLimits(
        max_fee_wei=10**15, max_gas_price_wei=20 * 10**9, min_balance_wei=10**13))
    # The experimental signer buys packs. Do not show the single-call purchase
    # label on this instance; the stable center runs independently on its port.
    app.router.routes = [route for route in app.router.routes if route.path != "/"]
    action = threading.Lock()

    def error(code, message, status=409):
        return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)

    @app.get("/")
    def redirect_home():
        return RedirectResponse("/prepaid")

    @app.get("/prepaid")
    def prepaid_home():
        return FileResponse(STATIC / "prepaid_center.html")

    @app.get("/static/prepaid_center.{extension}")
    def asset(extension: str):
        if extension not in {"js", "css"}:
            return error("NOT_FOUND", "Unknown asset", 404)
        return FileResponse(STATIC / ("prepaid_center." + extension))

    @app.get("/api/pack/config")
    def configuration():
        return {"units": agent.pack_units, "unit_price_wei": str(agent.unit_price_wei),
                "package_price_wei": str(agent.config["price_wei"]),
                "mode": "local-evm" if agent.allow_local else "base-sepolia",
                "scope": "Fixed prepaid API calls; paid rights remain usable after revocation. No merchant refund mechanism."}

    @app.get("/api/packs")
    def packs():
        if not action.acquire(blocking=False):
            return error("CENTER_BUSY", "Wait for the current package action")
        try:
            with agent._journal_lock():
                journal = agent._load_journal()
                history = filter_history(build_history(agent.web3, journal), policy_id=policy_id)
            current_rows = [row for row in history["rows"] if row["policy_id"] == policy_id]
            owned = []
            unavailable = []
            for row in current_rows:
                if row["receipt_status"] != 1:
                    continue
                try:
                    result = agent.pack_status(row["transaction_hash"])
                except Exception:
                    # The node may have accepted payment while its response was
                    # lost, leaving the private checkpoint at prepared. Keep the
                    # recovery entry visible instead of failing the whole page.
                    unavailable.append(row["transaction_hash"])
                    continue
                if result["status"] == 200:
                    owned.append(result["body"]["pack"])
                else:
                    unavailable.append(row["transaction_hash"])
            # Never silently use only the subset of packs whose status could be
            # queried; an unavailable status invalidates the combined usage count.
            used = sum(int(pack["used"]) for pack in owned)
            fee = history["gas_fees"].get("total_fee_wei")
            complete = not unavailable
            return {"packs": owned, "unavailable_packs": unavailable,
                "pending_purchases": [row for row in current_rows if row["state"]
                    in {"prepared", "broadcast", "settled", "unknown"}],
                "usage_history": [item for item in agent.usage_history()
                    if item["transaction_hash"].lower() in
                    {row["transaction_hash"].lower() for row in current_rows}], "history": history,
                "calls_used": used if complete else None, "usage_complete": complete,
                "unit_price_wei": str(agent.unit_price_wei), "pack_units": agent.pack_units,
                "amortized_gas_per_used_call_wei": str(int(fee) // used)
                    if fee is not None and used > 0 and complete else None,
                "amortization_note": "Total recorded purchase gas divided by calls used, rounded down to wei; includes failed purchase gas; excludes Principal setup and is not an individual call fee."}
        except Exception:
            return error("PACK_STATUS_UNAVAILABLE", "Could not confirm call-pack usage; no new payment was created", 503)
        finally:
            action.release()

    @app.post("/api/pack/use")
    def use(command: UseCommand):
        if not action.acquire(blocking=False):
            return error("CENTER_BUSY", "Wait for the current package action")
        try:
            with agent._journal_lock():
                journal = agent._load_journal()
                if not any(entry["policy_id"] == policy_id
                        and entry["transaction_hash"].lower() == command.transaction_hash.lower()
                        for entry in journal["entries"]):
                    return error("PACK_NOT_FOUND", "Use a recorded purchase for this configured policy", 404)
            return agent.consume(command.transaction_hash, request_id=command.request_id)
        except Exception:
            return error("USE_NOT_COMPLETED", "Check and resume the recorded call before starting another", 503)
        finally:
            action.release()

    return app
