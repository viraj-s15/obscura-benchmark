#!/usr/bin/env python3

import argparse
import json
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from playwright.sync_api import Browser, Playwright, sync_playwright


@dataclass
class CheckResult:
    engine: str
    api: str
    success: bool
    error: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Playwright API compatibility checker for Obscura vs Playwright.")
    parser.add_argument("--url", default="https://example.com/", help="URL used for compatibility checks")
    parser.add_argument("--timeout-ms", type=float, default=15000, help="Default timeout for page operations")
    parser.add_argument("--obscura-path", default="tools/obscura/obscura", help="Path to obscura binary")
    parser.add_argument("--obscura-endpoint", help="Existing Obscura CDP endpoint, e.g. http://127.0.0.1:9222")
    parser.add_argument("--obscura-port", type=int, default=9222, help="Obscura CDP port when spawning")
    parser.add_argument(
        "--out-file",
        type=Path,
        default=Path("benchmarks/out/api_compatibility.json"),
        help="Output JSON report path",
    )
    return parser.parse_args()


def shorten_error(exc: Exception) -> str:
    return repr(exc).replace("\n", " ")[:500]


def launch_obscura(playwright: Playwright, args: argparse.Namespace) -> tuple[Browser, subprocess.Popen[str] | None]:
    proc: subprocess.Popen[str] | None = None
    endpoint = args.obscura_endpoint
    if not endpoint:
        proc = subprocess.Popen(
            [args.obscura_path, "serve", "--port", str(args.obscura_port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        endpoint = f"http://127.0.0.1:{args.obscura_port}"

    deadline = time.monotonic() + 30.0
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"obscura exited before connect (code={proc.returncode})")
        try:
            browser = playwright.chromium.connect_over_cdp(endpoint_url=endpoint, timeout=5000)
            return browser, proc
        except Exception as exc:
            last_error = exc
            time.sleep(0.25)
    if proc is not None and proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=5)
    raise RuntimeError(f"failed to connect to obscura endpoint {endpoint}: {last_error}")


def close_browser_and_proc(browser: Browser | None, proc: subprocess.Popen[str] | None) -> None:
    if browser is not None:
        try:
            browser.close()
        except Exception:
            pass
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def run_checks_for_engine(
    *,
    engine: str,
    playwright: Playwright,
    args: argparse.Namespace,
    screenshots_dir: Path,
) -> list[CheckResult]:
    checks = [
        "page.goto",
        "page.title",
        "page.content",
        "page.evaluate",
        "page.locator().text_content",
        "page.screenshot",
        "cdp.Page.getLayoutMetrics",
        "context.storage_state",
        "page.reload",
        "page.pdf",
    ]
    browser: Browser | None = None
    proc: subprocess.Popen[str] | None = None
    results: list[CheckResult] = []
    try:
        if engine == "playwright":
            browser = playwright.chromium.launch(headless=True)
        else:
            browser, proc = launch_obscura(playwright, args)
    except Exception as exc:
        return [CheckResult(engine=engine, api=api, success=False, error=f"startup_failed: {shorten_error(exc)}") for api in checks]

    try:
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(args.timeout_ms)
    except Exception as exc:
        close_browser_and_proc(browser, proc)
        return [CheckResult(engine=engine, api=api, success=False, error=f"context_failed: {shorten_error(exc)}") for api in checks]
    screenshot_path = screenshots_dir / f"{engine}_api_check.png"

    check_runners: list[tuple[str, Callable[[], object]]] = [
        ("page.goto", lambda: page.goto(args.url, wait_until="load", timeout=args.timeout_ms)),
        ("page.title", page.title),
        ("page.content", page.content),
        ("page.evaluate", lambda: page.evaluate("() => document.title")),
        ("page.locator().text_content", lambda: page.locator("h1").first.text_content()),
        ("page.screenshot", lambda: page.screenshot(path=str(screenshot_path), full_page=False)),
        ("cdp.Page.getLayoutMetrics", lambda: context.new_cdp_session(page).send("Page.getLayoutMetrics")),
        ("context.storage_state", context.storage_state),
        ("page.reload", lambda: page.reload(wait_until="load", timeout=args.timeout_ms)),
        ("page.pdf", lambda: page.pdf()),
    ]

    for api_name, runner in check_runners:
        try:
            runner()
            results.append(CheckResult(engine=engine, api=api_name, success=True, error=""))
        except Exception as exc:
            results.append(CheckResult(engine=engine, api=api_name, success=False, error=shorten_error(exc)))

    try:
        context.close()
    except Exception:
        pass
    close_browser_and_proc(browser, proc)
    return results


def build_report(results: list[CheckResult], url: str) -> dict:
    by_api: dict[str, dict[str, CheckResult]] = {}
    for row in results:
        by_api.setdefault(row.api, {})
        by_api[row.api][row.engine] = row

    incompatibilities: list[dict[str, str]] = []
    for api, engines in by_api.items():
        pw = engines.get("playwright")
        ob = engines.get("obscura")
        if pw and ob and pw.success and not ob.success:
            incompatibilities.append(
                {
                    "api": api,
                    "obscura_error": ob.error,
                }
            )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "url": url,
        "results": [asdict(r) for r in results],
        "incompatible_apis_where_playwright_passes": incompatibilities,
    }


def main() -> int:
    args = parse_args()
    args.out_file.parent.mkdir(parents=True, exist_ok=True)
    screenshots_dir = args.out_file.parent / "compat_screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    for old_file in screenshots_dir.glob("*"):
        if old_file.is_file():
            old_file.unlink()

    all_results: list[CheckResult] = []
    with sync_playwright() as playwright:
        all_results.extend(
            run_checks_for_engine(engine="playwright", playwright=playwright, args=args, screenshots_dir=screenshots_dir)
        )
        all_results.extend(run_checks_for_engine(engine="obscura", playwright=playwright, args=args, screenshots_dir=screenshots_dir))

    report = build_report(all_results, args.url)
    with args.out_file.open("w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)

    incompatible_count = len(report["incompatible_apis_where_playwright_passes"])
    print(f"Wrote {args.out_file}")
    print(f"Incompatible APIs (Playwright pass, Obscura fail): {incompatible_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
