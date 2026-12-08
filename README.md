# AgentPay Guard

Capped and revocable delegated payments for AI agents. MSBD5017 Group3: Mu Jian and Chen Youyang. This is a reviewed source-only snapshot, preserving source-file authorship. Primary responsibilities include implementation and review; they do not imply sole authorship.

## Source versions and scope

The `main` branch corresponds to upstream stable revision `9d436028513ef3c679647c4690abad06566c815f`. The `experiment/prepaid-call-packs` branch corresponds to `e1e0c3b25fe5f533695b3d15438eeaf513ae1871`. The experimental modules do not replace the stable purchase path. `SOURCE_MANIFEST.json` maps included source files to upstream bytes.

Both paths use real Solidity bytecode and HTTP. The optional model adapter exists, but the recorded demonstrations use fixed scenarios; they do not establish live model quality. HTTP402 is a project-specific exchange, without a claim of standard x402 compatibility. The existing contract ABI is unchanged by the fee and prepaid extensions.

## Install and run tests

Use Python3.11+ and an isolated environment. On Windows, from the repository root:

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe -m pip check
& .\.venv\Scripts\python.exe -m pytest -q
```

On macOS/Linux use `python3 -m venv .venv`, then `.venv/bin/python -m pip install -r requirements.txt` and `.venv/bin/python -m pytest -q`. Direct requirements are pinned; transitive versions can vary, so record `pip freeze --all` when reproducing evidence. A fresh Windows checkout/environment independently passed349 stable tests on8December2026. The51 prepaid tests are additional, not a second independent stable-suite count.

## Local demonstrations

All commands below are local/synthetic and require no wallet funds or model key. On Windows replace `python` with `.venv\Scripts\python.exe` if the environment is not activated.

```sh
python run_feedback_lab.py --port 8025
python run_agent_center.py --local-demo --demo-drop-first-delivery --port 8026
python scripts/verify_agent_center.py --output output/center-check.json
```

Open http://127.0.0.1:8025 for the five policy/recovery scenarios. Open http://127.0.0.1:8026 for fee preview, explicit purchase confirmation, original-purchase recovery and filtered billing/CSV. Start each foreground server in its own terminal; Ctrl+C stops it. The center demo intentionally drops first delivery once. Preview/status/history do not broadcast; only explicit local purchase/recovery actions continue the original transaction.

On the experimental branch:

```sh
python run_prepaid_center.py --demo-drop-first-delivery --demo-drop-first-use-response --port 8028
python scripts/verify_prepaid_packs.py --output output/prepaid-check.json
```

Open http://127.0.0.1:8028/prepaid. One payment buys10 uses; using an entitlement is authenticated and atomically metered off-chain. Recovery returns the original result without buying again or decrementing a request twice. Paid units survive payment-authority revocation; new purchases do not. There is no service-access revocation or merchant-refund mechanism. The independent comparison passed21 checks and measured10 payment transactions versus1 under identical local synthetic conditions; its88.23percent purchase-gas reduction excludes setup and is not a mainnet forecast.

## Compile contracts

Local tests load checked-in artifacts, with source-hash validation. Regenerate them with Node.js and the pinned compiler:

```sh
npm install --prefix ../solidity-tools solc@0.8.30
node contracts/compile.cjs ../solidity-tools/node_modules/solc
```

Settings: solc0.8.30, optimizer200 runs, Paris EVM target. Artifacts include ABI, creation/runtime bytecode and source SHA256. Keep Solidity LF line endings. The local EVM demos actually deploy the artifact; compiling and deploying are different operations. The source-release verification uses the included artifacts and does not claim a fresh compiler run unless its manifest states otherwise.

## Optional Base Sepolia deployment

No historical private identity is included. Initialize new local roles, fund your own testnet signers, and inspect readiness before any broadcast:

```sh
python scripts/init_chain_identities.py
python scripts/check_testnet_readiness.py --output output/readiness.json
python scripts/deploy_testnet.py --broadcast
```

Read each command's `--help` for configuration paths, confirmation settings and recovery options. Public actions are restricted to Base Sepolia chain84532; public keys/configuration are separate from ignored signing keys and journals. Start the key-free HTTP gateway with `python run_chain.py` after configuring the deployed contract and policy. The local demos are the default reproducible route; this release does not silently create public transactions. Preserve the original private journal when recovering interrupted signing/broadcast/delivery.

## Payment, fees and trust boundaries

The owner escrows per-policy funds. The contract enforces Agent, recipient, amount, time, budget and revoke state; the gateway authenticates quote/resource and receipt correspondence. Already settled purchases remain recoverable after revoke/refund. A failed transaction can consume gas. API price is paid from escrow; gas is paid from the transaction sender's wallet and is outside the purchase cap.

Actual gas accounting uses receipt gasUsed times effectiveGasPrice plus available L1/operator components. Missing values stay unknown. Fee previews and local thresholds do not hard-cap eventual on-chain fees. Bills cover the Agent journal and deduplicate transaction hashes; they are not whole-wallet account statements. Prepaid use reduces purchase transactions while increasing reliance on merchant metering and availability.

Runtime keys, signed raw transactions, databases, environments, original private Git history, coursework requirements, reports, slides and videos are excluded from this source snapshot. No proprietary token or production security certification is claimed. See `CONTRIBUTIONS.md` for the confirmed project-wide responsibility allocation.

Source-manifest hashes refer to LF Git source-blob bytes. A Windows checkout using automatic CRLF conversion may need text newline normalization before direct byte-hash comparison. Contract source LF is pinned for the artifact fingerprint.
