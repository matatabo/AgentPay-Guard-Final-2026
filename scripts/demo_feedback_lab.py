"""Run one isolated feedback replay and save its public evidence."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from agentpay.feedback_lab import run_scenario


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=["payment_first", "revocation_first"], default="payment_first")
    parser.add_argument("--no-refund", action="store_true", help="Retain unused escrow in the payment-first case")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or ROOT / "output/final_20261205" / (
        "feedback-" + args.scenario + "-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-" + uuid.uuid4().hex[:8] + ".json")
    try:
        result = run_scenario(args.scenario, refund_unused=not args.no_refund)
        code = 0 if result["passed"] else 1
    except Exception as error:
        result = {"scenario": args.scenario, "mode": "local-evm", "passed": False,
                  "reason": "REPLAY_FAILED", "error_type": type(error).__name__,
                  "public_chain_transactions": [], "live_provider_run": False}
        code = 2
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
