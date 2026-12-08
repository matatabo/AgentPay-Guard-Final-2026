"""Initialize separate synthetic Principal, Agent, and server directories once.

Author: MU JIAN
This prepares role-specific files. Processes running as the same OS user are
not isolated from each other; deploy distinct users or restricted mounts when
evaluating a malicious Agent process rather than only an Agent-key compromise.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization
from agentpay.crypto import generate_key


def initialize_identities(root: str | Path) -> dict:
    root = Path(root).resolve()
    directories = {role: root / role for role in ("principal", "agent", "server")}
    for directory in directories.values():
        if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
            raise FileExistsError(f"Identity directory is not empty: {directory}; existing identities are never overwritten")
    principal, agent = generate_key(), generate_key()
    private_format = (serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    public_format = (serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    files = {
        directories["principal"] / "principal.pem": principal.private_bytes(*private_format),
        directories["principal"] / "agent.pub": agent.public_key().public_bytes(*public_format),
        directories["agent"] / "agent.pem": agent.private_bytes(*private_format),
        directories["server"] / "principal.pub": principal.public_key().public_bytes(*public_format),
    }
    for directory in directories.values():
        directory.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            directory.chmod(0o700)
    for path, content in files.items():
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
    return {"author": "MU JIAN", "last_modified_by": "MU JIAN",
            "mode": "synthetic-identities", "root": str(root),
            "directories": {name: str(path) for name, path in directories.items()},
            "files": [str(path.relative_to(root)) for path in files],
            "isolation": "Separate role files; same-OS-user processes are not sandboxed"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT / ".runtime")
    args = parser.parse_args()
    try:
        report = initialize_identities(args.root)
    except (FileExistsError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
