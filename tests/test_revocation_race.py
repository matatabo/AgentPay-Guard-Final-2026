"""Deterministic payment/revocation ordering at the real SQLite write lock.

Author: MU JIAN
Last modified by: MU JIAN

Events hold the first real transaction immediately before its commit. The
second operation attempts its real transaction while that lock is held. This
tests both serialization orders without guessing which racing thread wins.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import threading
import uuid

import pytest

from agentpay.api import create_app
from agentpay.crypto import sign_payload


@pytest.mark.parametrize("first_role", ["payment", "revocation"])
def test_payment_and_revocation_follow_real_transaction_commit_order(tmp_path, monkeypatch, first_role):
    app = create_app(tmp_path, clock=lambda: 1_800_000_000, enable_demo=True)
    engine = app.state.engine
    status, policy = engine.demo_authorize(spending_cap=100, per_payment_cap=30)
    assert status == 201
    policy_id = policy["policy_id"]
    # The pending proof exists before either operation; budget cannot cause rejection.
    payment = engine.make_payment_envelope(policy_id)
    revocation = sign_payload(engine.principal_key, {
        "policy_id": policy_id,
        "principal_id": "principal-demo",
        "request_id": str(uuid.uuid4()),
        "issued_at": engine.now(),
    }, "revoke:v1")

    original_transaction = engine._transaction
    local = threading.local()
    first_ready_to_commit = threading.Event()
    allow_first_commit = threading.Event()
    attempted = {role: threading.Event() for role in ("payment", "revocation")}
    acquired = {role: threading.Event() for role in ("payment", "revocation")}

    @contextmanager
    def controlled_transaction():
        role = getattr(local, "role", None)
        if role in attempted:
            attempted[role].set()
        # Keep the real BEGIN IMMEDIATE, mutation, commit, rollback, and close.
        with original_transaction() as db:
            if role in acquired:
                acquired[role].set()
            yield db
            if role == first_role:
                first_ready_to_commit.set()
                assert allow_first_commit.wait(timeout=10), "Test did not release the first transaction"

    monkeypatch.setattr(engine, "_transaction", controlled_transaction)

    def operate(role):
        local.role = role
        if role == "payment":
            return engine.pay(payment)
        return engine.revoke(policy_id, revocation)

    second_role = "revocation" if first_role == "payment" else "payment"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(operate, first_role)
        try:
            assert first_ready_to_commit.wait(timeout=5), "First transaction did not reach the commit gate"
            second = pool.submit(operate, second_role)
            assert attempted[second_role].wait(timeout=5), "Second operation did not attempt its transaction"
            assert acquired[first_role].is_set()
            assert not acquired[second_role].is_set(), "Second writer bypassed the first writer's lock"
            # Another connection cannot observe the first uncommitted mutation.
            uncommitted = next(p for p in engine.state()["policies"] if p["policy_id"] == policy_id)
            assert (uncommitted["spent"], uncommitted["revoked"]) == (0, False)
        finally:
            allow_first_commit.set()
        results = {first_role: first.result(timeout=5), second_role: second.result(timeout=5)}

    assert results["revocation"][0] == 200
    assert results["revocation"][1]["revoked"] is True
    if first_role == "payment":
        assert results["payment"][0] == 200
        expected_spent = 25
        expected_order = [("payment", "accepted", "PAID"), ("revocation", "accepted", "REVOKED")]
    else:
        assert results["payment"][0] == 403
        assert results["payment"][1]["error"]["code"] == "REVOKED"
        expected_spent = 0
        expected_order = [("revocation", "accepted", "REVOKED"), ("payment", "denied", "REVOKED")]

    state = engine.state()
    committed = next(p for p in state["policies"] if p["policy_id"] == policy_id)
    assert (committed["spent"], committed["remaining"], committed["revoked"]) == (
        expected_spent, 100 - expected_spent, True)
    ordered_audit = sorted((row for row in state["audit"]
                            if row["policy_id"] == policy_id and row["event"] in {"payment", "revocation"}),
                           key=lambda row: row["id"])
    assert [(row["event"], row["decision"], row["reason"]) for row in ordered_audit] == expected_order

    # A genuinely new challenge after the committed revocation must also fail.
    status, body = engine.pay(engine.make_payment_envelope(policy_id))
    assert status == 403 and body["error"]["code"] == "REVOKED"
    final = next(p for p in engine.state()["policies"] if p["policy_id"] == policy_id)
    assert final["spent"] == expected_spent
