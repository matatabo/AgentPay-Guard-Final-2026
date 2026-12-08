"""Start the local feedback replay page using disposable local-EVM funds."""
import argparse
import errno
import socket
import sys

import uvicorn
from agentpay.feedback_lab import create_feedback_app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8025)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    address = f"http://127.0.0.1:{args.port}"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", args.port))
        except OSError as error:
            if error.errno == errno.EADDRINUSE or getattr(error, "winerror", None) == 10048:
                print(f"Port {args.port} is already in use.", file=sys.stderr)
            else:
                print(f"Cannot bind {address}: {error}", file=sys.stderr)
            print("Choose a different --port; existing services are left running.", file=sys.stderr)
            return 1
        listener.listen(128)
        listener.setblocking(False)
        print(f"AgentPay Guard feedback replay: {address}", flush=True)
        print("Local EVM, synthetic funds, controlled fault injection. Stop with Ctrl+C.", flush=True)
        app = create_feedback_app()
        uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port,
                                     log_level="warning")).run(sockets=[listener])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
