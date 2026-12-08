"""Start the optional local 10-call-pack experiment. Author: MU JIAN."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import socket
import sys

import uvicorn
from agentpay.prepaid_center import create_prepaid_center_app
from agentpay.prepaid_demo import local_prepaid_agent

ROOT = Path(__file__).resolve().parent


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8028)
    parser.add_argument("--demo-drop-first-delivery", action="store_true")
    parser.add_argument("--demo-drop-first-use-response", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    with ExitStack() as resources:
        listener = resources.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", args.port))
        except OSError:
            print("Port unavailable; choose another --port. Existing services are retained.", file=sys.stderr)
            return 1
        listener.listen(128)
        listener.setblocking(False)
        agent, policy = resources.enter_context(local_prepaid_agent(ROOT / ".runtime/prepaid-center",
            drop_first_delivery=args.demo_drop_first_delivery,
            drop_first_use_response=args.demo_drop_first_use_response))
        print(f"Experimental local call-pack center: http://127.0.0.1:{args.port}/prepaid", flush=True)
        print("Fresh disposable chain, synthetic funds; no public transaction or model call.", flush=True)
        try:
            uvicorn.Server(uvicorn.Config(create_prepaid_center_app(agent, policy),
                proxy_headers=False, log_level="warning", access_log=False)).run(sockets=[listener])
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
