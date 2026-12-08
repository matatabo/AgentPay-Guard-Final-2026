"""Run the model tool layer; offline fixtures by default. Author: MU JIAN."""
import argparse
import json
from pathlib import Path

from agentpay.client import PaymentAgent
from agentpay.model_agent import ResponsesModel, ScriptedModel, fixture_responses, run_tool_agent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy_id")
    parser.add_argument("--base-url", default="http://127.0.0.1:8017")
    parser.add_argument("--agent-key", type=Path, default=Path(".runtime/agent/agent.pem"))
    parser.add_argument("--prompt", default="Get one synthetic market insight and explain the result.")
    parser.add_argument("--live", action="store_true", help="Use OpenAI Responses API; requires local OPENAI_API_KEY")
    args = parser.parse_args()
    try:
        model = ResponsesModel() if args.live else ScriptedModel(fixture_responses())
    except ValueError as error:
        parser.error(str(error))
    agent = PaymentAgent(args.base_url, args.agent_key)
    try:
        result = run_tool_agent(model, agent, args.policy_id, args.prompt)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        agent.close()
        if isinstance(model, ResponsesModel):
            model.close()


if __name__ == "__main__":
    main()
