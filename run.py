"""Start the local, simulated delegated-payment prototype."""
from __future__ import annotations

import argparse
import errno
from pathlib import Path
import socket
import sys

import uvicorn

from agentpay.api import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8017)
    parser.add_argument("--data-dir", type=Path, help="Strict server directory, or demo directory with --demo")
    parser.add_argument("--principal-public-key", type=Path, help="Trusted Principal public PEM (strict mode only)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="Explicitly enable local demo signing controls and synthetic private keys")
    mode.add_argument("--no-demo", action="store_true", help="Compatibility alias for the default strict mode")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    address = f"http://127.0.0.1:{args.port}"
    # Hold the bound socket through startup, avoiding a check-then-bind race.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", args.port))
        except OSError as error:
            alternate = args.port + 1 if args.port < 65535 else 8017
            if error.errno == errno.EADDRINUSE or getattr(error, "winerror", None) == 10048:
                print(f"Port {args.port} is already in use.", file=sys.stderr)
            else:
                print(f"Cannot bind {address}: {error}", file=sys.stderr)
                print("The port may be occupied, reserved, or restricted.", file=sys.stderr)
            print(f"If AgentPay Guard is already running, open {address}", file=sys.stderr)
            print(f"To use another port: python run.py --port {alternate}", file=sys.stderr)
            raise SystemExit(1) from None
        listener.listen(2048)
        listener.setblocking(False)
        try:
            app = create_app(args.data_dir, enable_demo=args.demo,
                             principal_public_key_path=args.principal_public_key)
        except (FileNotFoundError, ValueError) as error:
            parser.error(str(error))
        print(f"AgentPay Guard: {address}", flush=True)
        print("Local simulated funds. Stop with Ctrl+C.", flush=True)
        print("DEMO: local signing controls are enabled." if args.demo else "STRICT: server uses the Principal public key only.", flush=True)
        config = uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning")
        uvicorn.Server(config).run(sockets=[listener])


if __name__ == "__main__":
    main()

