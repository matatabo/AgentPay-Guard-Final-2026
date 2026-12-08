"""Ed25519 signatures with explicit message domains and deterministic JSON."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

DOMAINS = frozenset({"delegation:v1", "payment:v1", "revoke:v1", "receipt-query:v1"})


def generate_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def load_private_key(path: str | Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("Expected an Ed25519 private key")
    return key


def load_public_key(path: str | Path) -> Ed25519PublicKey:
    key = serialization.load_pem_public_key(Path(path).read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("Expected an Ed25519 public key")
    return key


def public_key_b64(key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    return base64.b64encode(public.public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )).decode("ascii")


def canonical_bytes(payload: dict[str, Any], domain: str) -> bytes:
    if domain not in DOMAINS:
        raise ValueError("Unknown signature domain")
    return domain.encode("ascii") + b"\n" + json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def sign_payload(key: Ed25519PrivateKey, payload: dict[str, Any], domain: str) -> dict:
    signature = key.sign(canonical_bytes(payload, domain))
    # Copy through JSON: later caller mutation cannot silently change this envelope.
    copied = json.loads(json.dumps(payload, allow_nan=False))
    return {"payload": copied, "signature": base64.b64encode(signature).decode("ascii")}


def is_signature_envelope(envelope: Any) -> bool:
    return (isinstance(envelope, dict) and set(envelope) == {"payload", "signature"}
            and isinstance(envelope["payload"], dict) and isinstance(envelope["signature"], str))


def verify_envelope(pub_b64: str, envelope: dict, domain: str) -> bool:
    try:
        if not is_signature_envelope(envelope):
            return False
        public_raw = base64.b64decode(pub_b64, validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        Ed25519PublicKey.from_public_bytes(public_raw).verify(
            signature, canonical_bytes(envelope["payload"], domain)
        )
        return True
    except (InvalidSignature, ValueError, TypeError, KeyError, UnicodeError, RecursionError, OverflowError):
        return False

