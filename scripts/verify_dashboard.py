"""Exercise the local dashboard in Microsoft Edge and preserve visible evidence.

Run from Project with:
    .venv\Scripts\python.exe scripts\verify_dashboard.py --base-url http://127.0.0.1:8017

This creates independent demo policies. It never resets or deletes existing data.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


PROJECT_DIR = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8017")
    parser.add_argument("--output-dir", type=Path, default=PROJECT_DIR / "output")
    args = parser.parse_args()
    address = urlsplit(args.base_url)
    if address.scheme != "http" or address.hostname not in {"localhost", "127.0.0.1", "::1"}:
        parser.error("Only a local HTTP demo address is allowed.")
    base_url = args.base_url.rstrip("/")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    checks: list[dict] = []
    errors: list[str] = []

    def check(name: str, condition: bool, **evidence) -> None:
        checks.append({"name": name, "passed": bool(condition), **evidence})
        if not condition:
            raise AssertionError(f"{name}: {evidence}")

    report = {
        "tested_at_utc": datetime.now(timezone.utc).isoformat(),
        "base_url": base_url,
        "browser": "Microsoft Edge, headless, Playwright",
        "checks": checks,
        "javascript_errors": errors,
        "screenshots": [],
    }
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1100}, device_scale_factor=1)
            context.add_init_script("""
                const nativeSetInterval = window.setInterval;
                window.setInterval = function (callback, delay, ...rest) {
                    if (delay === 8000) window.__testAutoRefresh = callback;
                    return nativeSetInterval.call(window, callback, delay, ...rest);
                };
            """)
            page = context.new_page()
            page.set_default_timeout(15000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            authorize_requests: list[str] = []
            page.on("request", lambda request: authorize_requests.append(request.url)
                    if request.method == "POST" and request.url.endswith("/api/demo/authorize") else None)

            def action(button: str, endpoint: str):
                with page.expect_response(lambda response: response.url == base_url + endpoint and response.request.method == "POST") as response_info:
                    page.locator(button).click()
                response = response_info.value
                expect(page.locator("#run-all-button")).to_be_enabled()
                return response.status, response.json()

            response = page.goto(base_url, wait_until="networkidle")
            check("dashboard loads", response is not None and response.status == 200)
            page.wait_for_function("document.getElementById('last-updated').textContent.startsWith('Updated')")
            expect(page.locator("h1")).to_contain_text("An agent can spend")
            check("simulation disclosure visible", page.get_by_text("Simulated funds", exact=True).is_visible())

            page.locator("#spending-cap").fill("60")
            page.locator("#per-payment-cap").fill("30")
            page.locator("#valid-for").select_option("3600")
            # Hold a genuine periodic state response, then create a policy while
            # that refresh is pending. The mutation must wait; its subsequent
            # refresh must select the new policy without waiting for the timer.
            page.evaluate("""() => {
                window.__testNativeFetch = window.fetch.bind(window);
                let holdOneStateResponse = true;
                window.fetch = async function (input, options) {
                    const response = await window.__testNativeFetch(input, options);
                    if (input === '/api/state' && holdOneStateResponse) {
                        holdOneStateResponse = false;
                        return new Promise(resolve => {
                            window.__testReleaseState = () => resolve(response);
                        });
                    }
                    return response;
                };
                window.__testAutoRefresh();
            }""")
            page.wait_for_function("typeof window.__testReleaseState === 'function'")
            with page.expect_response(lambda response: response.url == base_url + "/api/demo/authorize" and response.request.method == "POST") as created_response:
                page.locator("#authorize-button").click()
                expect(page.locator("#authorize-button")).to_be_disabled()
                page.wait_for_timeout(50)
                check("mutation waits for in-flight refresh", len(authorize_requests) == 0)
                page.evaluate("window.__testReleaseState(); window.fetch = window.__testNativeFetch;")
            response = created_response.value
            status, body = response.status, response.json()
            expect(page.locator("#run-all-button")).to_be_enabled()
            policy_id = body.get("policy_id")
            check("create authorization in UI", status == 201 and bool(policy_id), status=status, policy_id=policy_id)
            expect(page.locator("#policy-select")).to_have_value(policy_id)
            check("new policy selected after overlapping refresh", page.locator("#policy-select").input_value() == policy_id)
            expect(page.locator("#remaining-value")).to_have_text("60")

            for number in (1, 2):
                status, body = action("#pay-button", "/api/demo/pay")
                check(f"accepted payment {number}", status == 200, status=status)
            expect(page.locator("#remaining-value")).to_have_text("10")
            status, body = action("#pay-button", "/api/demo/pay")
            code = body.get("error", {}).get("code")
            check("third payment exceeds total budget", status == 403 and code == "BUDGET_EXCEEDED", status=status, code=code)
            expect(page.locator("#remaining-value")).to_have_text("10")
            expect(page.locator("#feedback-label")).to_contain_text("BUDGET_EXCEEDED")
            check("denied payment does not debit", page.locator("#remaining-value").inner_text() == "10", remaining_sim=10)
            page.locator("#feedback-json").evaluate("element => element.parentElement.removeAttribute('open')")
            dashboard_path = args.output_dir / "dashboard.png"
            page.screenshot(path=str(dashboard_path), full_page=True)
            report["screenshots"].append(str(dashboard_path.relative_to(PROJECT_DIR)))
            budget_path = args.output_dir / "budget_rejection.png"
            page.locator(".policy-card").screenshot(path=str(budget_path))
            report["screenshots"].append(str(budget_path.relative_to(PROJECT_DIR)))

            status, body = action("#revoke-button", "/api/demo/revoke")
            check("revoke authorization in UI", status == 200, status=status)
            expect(page.locator("#policy-status")).to_have_text("Revoked")
            status, body = action("#pay-button", "/api/demo/pay")
            code = body.get("error", {}).get("code")
            check("payment after revocation denied", status == 403 and code == "REVOKED", status=status, code=code)
            expect(page.locator("#remaining-value")).to_have_text("10")

            page.locator("#run-all-button").click()
            expect(page.locator("#results-count")).to_have_text("5 / 5 passed", timeout=30000)
            expect(page.locator("#run-all-button")).to_be_enabled()
            expect(page.locator(".scenario-result")).to_have_count(5)
            check("all five UI scenarios pass", page.locator("#results-count").inner_text() == "5 / 5 passed")
            check("all scenario outcomes are expected", page.locator(".scenario-result.is-failed").count() == 0)
            scenario_path = args.output_dir / "scenarios.png"
            page.screenshot(path=str(scenario_path), full_page=True)
            report["screenshots"].append(str(scenario_path.relative_to(PROJECT_DIR)))
            check("audit log is populated", page.locator("#audit-body tr").count() > 1)

            desktop_dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            check("desktop has no horizontal overflow", desktop_dimensions["document"] <= desktop_dimensions["viewport"], **desktop_dimensions)
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(150)
            mobile_dimensions = page.evaluate("({viewport: innerWidth, document: document.documentElement.scrollWidth})")
            check("390px mobile has no horizontal overflow", mobile_dimensions["document"] <= mobile_dimensions["viewport"], **mobile_dimensions)
            expect(page.locator("#authorize-button")).to_be_visible()
            check("mobile controls remain available", page.locator("#authorize-button").is_visible())
            check("no JavaScript errors", len(errors) == 0, errors=list(errors))
            context.close()
            browser.close()
        report["passed"] = True
    except Exception as error:
        report["passed"] = False
        report["failure"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        output_path = args.output_dir / "browser_validation.json"
        output_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps({"passed": report.get("passed", False), "checks": len(checks), "report": str(output_path)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
