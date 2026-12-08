"""Deterministic HTTP 402 payment agent; holds an agent key, never an owner key.

This client deliberately attempts payments even when a policy is exhausted:
the server, rather than a cooperative client, must enforce the policy.
"""
from __future__ import annotations

import base64
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from .crypto import load_private_key, sign_payload


@dataclass
class PaymentAttempt:
    challenge_status: int
    status: int
    body: dict[str, Any]
    envelope: dict[str, Any]

    @property
    def code(self) -> str:
        return self.body.get("error", {}).get("code", "PAID" if self.status == 200 else "UNKNOWN")


class PaymentAgent:
    def __init__(self, base_url: str, key_path: Path, agent_id: str = "agent-demo",
                 *, journal_path: Path | None = None):
        key_path = Path(key_path)
        self.key = load_private_key(key_path)
        self.agent_id = agent_id
        self.journal_path = journal_path or key_path.parent / "payment_attempts.jsonl"
        self.last_request_id: str | None = None
        self.client = httpx.Client(base_url=base_url, timeout=10, trust_env=False)

    def close(self) -> None:
        self.client.close()

    def pay(self, policy_id: str) -> PaymentAttempt:
        challenge_response = self.client.get("/paid/insight")
        if challenge_response.status_code != 402:
            raise RuntimeError(f"Expected HTTP 402, got {challenge_response.status_code}")
        quote = challenge_response.json()["payment_required"]
        # Bind the request to the one permitted service; do not follow arbitrary URLs.
        if (quote["resource"], quote["recipient"], quote["currency"]) != (
            "/paid/insight", "merchant-demo", "SIM"
        ):
            raise ValueError("Unexpected merchant, resource, or currency in quote")
        payload = {
            "policy_id": policy_id,
            "agent_id": self.agent_id,
            "request_id": str(uuid.uuid4()),
            "challenge_id": quote["challenge_id"],
            "recipient": quote["recipient"],
            "resource": quote["resource"],
            "amount": quote["amount"],
            "currency": quote["currency"],
            "issued_at": int(time.time()),
        }
        envelope = sign_payload(self.key, payload, "payment:v1")
        # Persist the identifier before transmitting. A process crash or lost
        # HTTP response must not force the caller to create another payment.
        self.last_request_id = payload["request_id"]
        self._record_attempt(payload, "submitted")
        response = self.submit(envelope)
        self._record_attempt(payload, "response_received", response.status_code)
        return PaymentAttempt(402, response.status_code, response.json(), envelope)

    def _record_attempt(self, payload, event, status=None):
        record = {"policy_id": payload["policy_id"], "request_id": payload["request_id"],
                  "timestamp": int(time.time()), "event": event, "status": status}
        descriptor = os.open(self.journal_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def latest_request_id(self, policy_id: str) -> str:
        """Read only this Agent's local request journal, never Principal files."""
        records = self.journal_path.read_text(encoding="utf-8").splitlines()
        for line in reversed(records):
            try:
                record = json.loads(line)
            except ValueError:
                continue  # A crash may leave an incomplete final log line.
            if isinstance(record, dict) and record.get("policy_id") == policy_id and isinstance(record.get("request_id"), str):
                return record["request_id"]
        raise ValueError("No recorded payment request for this policy")

    def submit(self, envelope: dict[str, Any]) -> httpx.Response:
        proof = base64.b64encode(
            json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        return self.client.get("/paid/insight", headers={"X-Agent-Payment": proof})

    def recover(self, policy_id: str, request_id: str | None = None) -> httpx.Response:
        """Retrieve a settled result after a lost response, without paying again."""
        request_id = request_id or self.latest_request_id(policy_id)
        payload = {"policy_id": policy_id, "agent_id": self.agent_id,
                   "request_id": request_id, "issued_at": int(time.time())}
        envelope = sign_payload(self.key, payload, "receipt-query:v1")
        return self.client.post("/api/receipts/query", json=envelope)

