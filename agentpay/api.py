"""Local FastAPI transport for the signed delegated-payment engine."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .engine import PaymentEngine
from .crypto import is_signature_envelope
from .models import DemoAuthorize, PolicyRef, Scenario

PROJECT_DIR = Path(__file__).resolve().parents[1]
STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(data_dir: str | Path | None = None, *, clock: Callable[[], float] = time.time,
               enable_demo: bool = False,
               principal_public_key_path: str | Path | None = None) -> FastAPI:
    directory = data_dir or PROJECT_DIR / ".runtime" / ("demo" if enable_demo else "server")
    engine = PaymentEngine(directory, clock=clock, enable_demo=enable_demo,
                           principal_public_key_path=principal_public_key_path)
    app = FastAPI(title="AgentPay Guard - local simulation", version="0.1.0",
                  description="Signed payment delegation, simulated settlement, and persistent audit records.")
    app.state.engine = engine

    def result(value):
        status, body = value
        return JSONResponse(body, status_code=status)

    def error(status, code, message):
        return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)

    def malformed(envelope):
        if not is_signature_envelope(envelope):
            return error(422, "MALFORMED_PROOF", "Expected exactly a payload object and a signature string.")
        return None

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        # Prevent DNS rebinding against a service deliberately bound to loopback.
        host_header = request.headers.get("host", "")
        try:
            parsed_host = urlsplit("//" + host_header)
            host = parsed_host.hostname
            if parsed_host.username is not None or parsed_host.password is not None:
                raise ValueError("Credentials are not allowed in Host")
        except ValueError:
            return error(400, "INVALID_HOST", "Malformed Host header.")
        if host not in {"localhost", "127.0.0.1", "::1"}:
            return error(403, "LOCAL_ONLY", "This prototype is available on loopback hosts only.")
        origin = request.headers.get("origin")
        if origin:
            try:
                parsed_origin = urlsplit(origin)
                same_origin = (parsed_origin.scheme == request.url.scheme
                               and parsed_origin.netloc.lower() == host_header.lower()
                               and not parsed_origin.path and not parsed_origin.query
                               and not parsed_origin.fragment)
            except ValueError:
                same_origin = False
            if not same_origin:
                return error(403, "ORIGIN_REJECTED", "Cross-origin requests are disabled for the local demo.")
        if request.method in {"POST", "PUT", "PATCH"}:
            length = request.headers.get("content-length")
            if length:
                try:
                    if int(length) > 65536 or int(length) < 0:
                        return error(413, "BODY_TOO_LARGE", "Request body must be at most 64 KiB.")
                except ValueError:
                    return error(400, "INVALID_LENGTH", "Invalid Content-Length.")
            if request.url.path.startswith("/api/demo/") and request.headers.get("x-demo-request") != "1":
                return error(403, "DEMO_HEADER_REQUIRED", "Local demo controls require X-Demo-Request: 1.")
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exception):
        return error(422, "INVALID_REQUEST", "Request fields or JSON encoding do not match the endpoint schema.")

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": "local-simulation"}

    @app.get("/api/state")
    def state():
        return engine.state()

    @app.post("/api/delegations", status_code=201)
    def register(envelope: dict[str, Any] = Body(...)):
        invalid = malformed(envelope)
        if invalid is not None:
            return invalid
        return result(engine.register(envelope))

    @app.post("/api/delegations/{policy_id}/revoke")
    def revoke(policy_id: str, envelope: dict[str, Any] = Body(...)):
        invalid = malformed(envelope)
        if invalid is not None:
            return invalid
        return result(engine.revoke(policy_id, envelope))

    @app.post("/api/receipts/query")
    def recover_receipt(envelope: dict[str, Any] = Body(...)):
        invalid = malformed(envelope)
        if invalid is not None:
            return invalid
        return result(engine.recover_receipt(envelope))

    @app.get("/paid/insight")
    def paid_insight(request: Request):
        proof = request.headers.get("x-agent-payment")
        if proof is None:
            return JSONResponse({"payment_required": engine.new_challenge()}, status_code=402)
        try:
            if len(proof) > 16384:
                raise ValueError("Oversized proof")
            raw = base64.b64decode(proof, validate=True)
            envelope = json.loads(raw)
            if not is_signature_envelope(envelope):
                raise ValueError("Expected a signature envelope with an object payload")
        except (ValueError, UnicodeError, TypeError, RecursionError):
            return result(engine.reject(422, "MALFORMED_PROOF", "X-Agent-Payment must encode a JSON signature envelope as standard base64."))
        return result(engine.pay(envelope))

    if enable_demo:
        @app.post("/api/demo/authorize", status_code=201)
        def demo_authorize(command: DemoAuthorize):
            return result(engine.demo_authorize(**command.model_dump()))

        @app.post("/api/demo/pay")
        def demo_pay(command: PolicyRef):
            return result(engine.demo_pay(command.policy_id))

        @app.post("/api/demo/revoke")
        def demo_revoke(command: PolicyRef):
            return result(engine.demo_revoke(command.policy_id))

        @app.post("/api/demo/scenario")
        def demo_scenario(command: Scenario):
            return result(engine.demo_scenario(command.name))

    @app.get("/")
    def dashboard():
        path = STATIC_DIR / "index.html"
        if not path.is_file():
            return error(503, "DASHBOARD_UNAVAILABLE", "Dashboard assets are not installed.")
        return FileResponse(path, media_type="text/html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR, check_dir=False), name="static")
    return app

