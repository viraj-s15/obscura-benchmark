#!/usr/bin/env python3

import argparse
import csv
import json
import math
import subprocess
import time
from collections import defaultdict
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median
from typing import Any
from urllib.parse import urlparse

from playwright.sync_api import Browser, Playwright, sync_playwright

DEFAULT_URLS = [
    "https://finance.yahoo.com/",
    "https://www.investing.com/",
    "https://www.tradingview.com/",
    "https://www.bloomberg.com/markets",
    "https://example.com/",
    "https://news.ycombinator.com/",
    "https://www.americanexpress.com/",
    "https://www.citi.com/",
]

NAV_TIMING_JS = """
() => {
  const nav = performance.getEntriesByType('navigation')[0];
  if (nav) {
    return {
      domcontentloaded_ms: nav.domContentLoadedEventEnd,
      load_event_end_ms: nav.loadEventEnd,
    };
  }

  const t = performance.timing;
  if (!t || !t.navigationStart) {
    return { domcontentloaded_ms: null, load_event_end_ms: null };
  }

  return {
    domcontentloaded_ms: t.domContentLoadedEventEnd - t.navigationStart,
    load_event_end_ms: t.loadEventEnd - t.navigationStart,
  };
}
"""


@dataclass
class ResultRow:
    engine: str
    mode: str
    url: str
    iteration: int
    startup_ms: float | None
    shared_startup_ms: float | None
    nav_ms: float | None
    domcontentloaded_ms: float | None
    load_event_end_ms: float | None
    screenshot_ms: float | None
    total_ms: float | None
    success: bool
    error: str
    screenshot_path: str | None


@dataclass
class ProgressTracker:
    total: int
    enabled: bool = True
    current: int = 0

    def step(self, *, engine: str, mode: str, url: str, iteration: int, iterations: int) -> None:
        if not self.enabled:
            return
        self.current += 1
        print(
            f"[{self.current}/{self.total}] {engine} {mode} iter {iteration}/{iterations} {url}",
            flush=True,
        )

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark local Playwright Chromium vs Obscura via Playwright CDP."
    )
    parser.add_argument("--urls", action="append", default=[], help="Repeatable URL input")
    parser.add_argument("--url-file", type=Path, help="Optional text/csv file with URLs")
    parser.add_argument("--iterations", type=int, default=10, help="Iterations per URL/setup")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("benchmarks/out"),
        help="Output directory for CSV, JSON, and screenshots",
    )
    parser.add_argument(
        "--obscura-path",
        default="obscura",
        help="Path to obscura binary when spawning obscura serve",
    )
    parser.add_argument(
        "--obscura-endpoint",
        help="WebSocket endpoint for an already-running Obscura CDP server (e.g. ws://127.0.0.1:9222)",
    )
    parser.add_argument(
        "--obscura-port",
        type=int,
        default=9222,
        help="Port for spawned obscura serve process",
    )

    headless_group = parser.add_mutually_exclusive_group()
    headless_group.add_argument("--headless", dest="headless", action="store_true")
    headless_group.add_argument("--no-headless", dest="headless", action="store_false")
    parser.set_defaults(headless=True)

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--cold-only", action="store_true", help="Run cold mode only")
    mode_group.add_argument("--warm-only", action="store_true", help="Run warm mode only")

    parser.add_argument(
        "--startup-timeout-s",
        type=float,
        default=30.0,
        help="Timeout for startup/connect operations",
    )
    parser.add_argument(
        "--goto-timeout-ms",
        type=float,
        default=60_000,
        help="page.goto timeout in milliseconds",
    )
    parser.add_argument(
        "--connect-timeout-ms",
        type=float,
        default=5_000,
        help="Per-attempt CDP connection timeout in milliseconds",
    )

    args = parser.parse_args()
    if args.iterations <= 0:
        parser.error("--iterations must be >= 1")
    return args


def now_ms() -> float:
    return time.perf_counter() * 1000.0


def normalize_url(raw: str) -> str:
    url = raw.strip()
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        return f"https://{url}"
    return url


def load_urls(args: argparse.Namespace) -> list[str]:
    urls: list[str] = []

    for raw in args.urls:
        url = normalize_url(raw)
        if url:
            urls.append(url)

    if args.url_file:
        if not args.url_file.exists():
            raise FileNotFoundError(f"URL file not found: {args.url_file}")

        with args.url_file.open("r", encoding="utf-8") as handle:
            reader = csv.reader(handle)
            for row in reader:
                for item in row:
                    stripped = item.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    url = normalize_url(stripped)
                    if url:
                        urls.append(url)

    if not urls:
        urls = list(DEFAULT_URLS)

    deduped: list[str] = []
    seen: set[str] = set()
    for url in urls:
        if url in seen:
            continue
        deduped.append(url)
        seen.add(url)
    return deduped


def slugify_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.netloc or "url").replace(":", "_")
    path = parsed.path.strip("/").replace("/", "_") or "root"
    return f"{host}__{path}".replace("__", "_")


def to_float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(numeric) or math.isinf(numeric):
        return None
    return numeric


def collect_timing(page) -> tuple[float | None, float | None]:
    try:
        data = page.evaluate(NAV_TIMING_JS)
    except Exception:
        return None, None

    dcl = to_float_or_none(data.get("domcontentloaded_ms")) if isinstance(data, dict) else None
    load_end = to_float_or_none(data.get("load_event_end_ms")) if isinstance(data, dict) else None
    return dcl, load_end


def close_browser_and_process(browser: Browser | None, proc: subprocess.Popen[str] | None) -> None:
    if browser is not None:
        try:
            browser.close()
        except Exception:
            pass

    if proc is not None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def launch_local_playwright(playwright: Playwright, headless: bool) -> tuple[Browser, None, float]:
    started_ms = now_ms()
    browser = playwright.chromium.launch(headless=headless)
    return browser, None, now_ms() - started_ms


def launch_obscura(playwright: Playwright, args: argparse.Namespace) -> tuple[Browser, subprocess.Popen[str] | None, float]:
    started_ms = now_ms()
    proc: subprocess.Popen[str] | None = None

    endpoint = args.obscura_endpoint
    if not endpoint:
        command = [args.obscura_path, "serve", "--port", str(args.obscura_port)]
        proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
        endpoint = f"http://127.0.0.1:{args.obscura_port}"

    deadline = time.monotonic() + args.startup_timeout_s
    last_error: Exception | None = None

    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(
                f"obscura exited before CDP connect (code={proc.returncode})"
            )

        try:
            browser = playwright.chromium.connect_over_cdp(
                endpoint_url=endpoint,
                timeout=args.connect_timeout_ms,
            )
            return browser, proc, now_ms() - started_ms
        except Exception as exc:
            last_error = exc
            time.sleep(0.25)

    close_browser_and_process(None, proc)
    raise RuntimeError(f"failed to connect to obscura CDP endpoint {endpoint}: {last_error}")


def run_iteration(
    *,
    browser: Browser,
    engine: str,
    mode: str,
    url: str,
    iteration: int,
    startup_ms: float,
    shared_startup_ms: float | None,
    screenshot_path: Path,
    goto_timeout_ms: float,
) -> ResultRow:
    total_started = now_ms()
    nav_ms: float | None = None
    dcl_ms: float | None = None
    load_event_end_ms: float | None = None
    screenshot_ms: float | None = None
    success = False
    error = ""

    context = browser.new_context(viewport={'width': 1280, 'height': 720})
    page = context.new_page()

    try:
        nav_started = now_ms()
        page.goto(url, wait_until="load", timeout=goto_timeout_ms)
        nav_ms = now_ms() - nav_started

        dcl_ms, load_event_end_ms = collect_timing(page)

        shot_started = now_ms()
        page.screenshot(path=str(screenshot_path), full_page=False)
        screenshot_ms = now_ms() - shot_started

        success = True
    except Exception as exc:
        error = repr(exc)
    finally:
        try:
            context.close()
        except Exception:
            pass

    total_ms = now_ms() - total_started
    return ResultRow(
        engine=engine,
        mode=mode,
        url=url,
        iteration=iteration,
        startup_ms=round(startup_ms, 3),
        shared_startup_ms=round(shared_startup_ms, 3) if shared_startup_ms is not None else None,
        nav_ms=round(nav_ms, 3) if nav_ms is not None else None,
        domcontentloaded_ms=round(dcl_ms, 3) if dcl_ms is not None else None,
        load_event_end_ms=round(load_event_end_ms, 3) if load_event_end_ms is not None else None,
        screenshot_ms=round(screenshot_ms, 3) if screenshot_ms is not None else None,
        total_ms=round(total_ms, 3),
        success=success,
        error=error,
        screenshot_path=str(screenshot_path) if success else None,
    )


def failure_row(
    *,
    engine: str,
    mode: str,
    url: str,
    iteration: int,
    error: str,
) -> ResultRow:
    return ResultRow(
        engine=engine,
        mode=mode,
        url=url,
        iteration=iteration,
        startup_ms=None,
        shared_startup_ms=None,
        nav_ms=None,
        domcontentloaded_ms=None,
        load_event_end_ms=None,
        screenshot_ms=None,
        total_ms=None,
        success=False,
        error=error,
        screenshot_path=None,
    )


def run_cold_mode(
    *,
    playwright: Playwright,
    args: argparse.Namespace,
    engine: str,
    urls: list[str],
    screenshot_dir: Path,
    progress: ProgressTracker,
) -> list[ResultRow]:
    results: list[ResultRow] = []

    engine_screenshot_dir = screenshot_dir / engine
    engine_screenshot_dir.mkdir(parents=True, exist_ok=True)

    launch = launch_local_playwright if engine == "playwright" else launch_obscura

    for url in urls:
        for iteration in range(1, args.iterations + 1):
            progress.step(engine=engine, mode="cold", url=url, iteration=iteration, iterations=args.iterations)
            browser: Browser | None = None
            proc: subprocess.Popen[str] | None = None
            try:
                if engine == "playwright":
                    browser, proc, startup_ms = launch(playwright, args.headless)
                else:
                    browser, proc, startup_ms = launch(playwright, args)
            except Exception as exc:
                results.append(
                    failure_row(
                        engine=engine,
                        mode="cold",
                        url=url,
                        iteration=iteration,
                        error=f"startup_failed: {exc}",
                    )
                )
                close_browser_and_process(browser, proc)
                continue

            shot_name = f"{engine}_cold_iter{iteration:02d}_{slugify_url(url)}.png"
            shot_path = engine_screenshot_dir / shot_name
            try:
                results.append(
                    run_iteration(
                        browser=browser,
                        engine=engine,
                        mode="cold",
                        url=url,
                        iteration=iteration,
                        startup_ms=startup_ms,
                        shared_startup_ms=None,
                        screenshot_path=shot_path,
                        goto_timeout_ms=args.goto_timeout_ms,
                    )
                )
            finally:
                close_browser_and_process(browser, proc)

    return results


def run_warm_mode(
    *,
    playwright: Playwright,
    args: argparse.Namespace,
    engine: str,
    urls: list[str],
    screenshot_dir: Path,
    progress: ProgressTracker,
) -> list[ResultRow]:
    results: list[ResultRow] = []

    engine_screenshot_dir = screenshot_dir / engine
    engine_screenshot_dir.mkdir(parents=True, exist_ok=True)

    browser: Browser | None = None
    proc: subprocess.Popen[str] | None = None

    try:
        if engine == "playwright":
            browser, proc, shared_startup_ms = launch_local_playwright(playwright, args.headless)
        else:
            browser, proc, shared_startup_ms = launch_obscura(playwright, args)
    except Exception as exc:
        error = f"startup_failed: {exc}"
        for url in urls:
            for iteration in range(1, args.iterations + 1):
                progress.step(engine=engine, mode="warm", url=url, iteration=iteration, iterations=args.iterations)
                results.append(
                    failure_row(
                        engine=engine,
                        mode="warm",
                        url=url,
                        iteration=iteration,
                        error=error,
                    )
                )
        close_browser_and_process(browser, proc)
        return results

    try:
        for url in urls:
            for iteration in range(1, args.iterations + 1):
                progress.step(engine=engine, mode="warm", url=url, iteration=iteration, iterations=args.iterations)
                shot_name = f"{engine}_warm_iter{iteration:02d}_{slugify_url(url)}.png"
                shot_path = engine_screenshot_dir / shot_name
                results.append(
                    run_iteration(
                        browser=browser,
                        engine=engine,
                        mode="warm",
                        url=url,
                        iteration=iteration,
                        startup_ms=shared_startup_ms,
                        shared_startup_ms=shared_startup_ms,
                        screenshot_path=shot_path,
                        goto_timeout_ms=args.goto_timeout_ms,
                    )
                )
    finally:
        close_browser_and_process(browser, proc)

    return results


def percentile(values: list[float], pct: float) -> float:
    if not values:
        raise ValueError("values must not be empty")
    if len(values) == 1:
        return values[0]

    pos = (len(values) - 1) * (pct / 100.0)
    lower = math.floor(pos)
    upper = math.ceil(pos)
    if lower == upper:
        return values[lower]

    weight = pos - lower
    return values[lower] + (values[upper] - values[lower]) * weight


def metric_summary(rows: list[ResultRow], metric: str) -> dict[str, float | None]:
    values = [
        getattr(row, metric)
        for row in rows
        if row.success and getattr(row, metric) is not None
    ]
    if not values:
        return {"mean": None, "median": None, "p95": None}

    ordered = sorted(float(v) for v in values)
    return {
        "mean": round(mean(ordered), 3),
        "median": round(median(ordered), 3),
        "p95": round(percentile(ordered, 95.0), 3),
    }


def build_summary(rows: list[ResultRow], config: dict[str, Any]) -> dict[str, Any]:
    grouped: dict[tuple[str, str, str], list[ResultRow]] = defaultdict(list)
    for row in rows:
        grouped[(row.engine, row.mode, row.url)].append(row)

    metrics = [
        "startup_ms",
        "nav_ms",
        "domcontentloaded_ms",
        "load_event_end_ms",
        "screenshot_ms",
        "total_ms",
    ]

    groups: list[dict[str, Any]] = []
    for (engine, mode, url), group_rows in sorted(grouped.items()):
        successes = sum(1 for r in group_rows if r.success)
        failures = len(group_rows) - successes
        group_summary = {
            "engine": engine,
            "mode": mode,
            "url": url,
            "runs": len(group_rows),
            "successes": successes,
            "failures": failures,
            "success_rate": round(successes / len(group_rows), 4) if group_rows else 0.0,
            "metrics": {name: metric_summary(group_rows, name) for name in metrics},
        }
        groups.append(group_summary)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "config": config,
        "totals": {
            "runs": len(rows),
            "successes": sum(1 for row in rows if row.success),
            "failures": sum(1 for row in rows if not row.success),
        },
        "groups": groups,
    }


def write_results(rows: list[ResultRow], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "results.csv"
    json_path = out_dir / "summary.json"

    fieldnames = list(ResultRow.__dataclass_fields__.keys())
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(asdict(row))

    return csv_path, json_path


def main() -> int:
    args = parse_args()
    urls = load_urls(args)
    modes = ["cold", "warm"]
    if args.cold_only:
        modes = ["cold"]
    elif args.warm_only:
        modes = ["warm"]

    out_dir = args.out_dir
    screenshot_dir = out_dir / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)

    total_steps = len(("playwright", "obscura")) * len(modes) * len(urls) * args.iterations
    progress = ProgressTracker(total=total_steps)

    all_rows: list[ResultRow] = []
    with sync_playwright() as playwright:
        for engine in ("playwright", "obscura"):
            for mode in modes:
                if mode == "cold":
                    all_rows.extend(
                        run_cold_mode(
                            playwright=playwright,
                            args=args,
                            engine=engine,
                            urls=urls,
                            screenshot_dir=screenshot_dir,
                            progress=progress,
                        )
                    )
                else:
                    all_rows.extend(
                        run_warm_mode(
                            playwright=playwright,
                            args=args,
                            engine=engine,
                            urls=urls,
                            screenshot_dir=screenshot_dir,
                            progress=progress,
                        )
                    )

    csv_path, json_path = write_results(all_rows, out_dir)

    summary = build_summary(
        all_rows,
        {
            "iterations": args.iterations,
            "urls": urls,
            "modes": modes,
            "engines": ["playwright", "obscura"],
            "headless": args.headless,
            "obscura_endpoint": args.obscura_endpoint,
            "obscura_port": args.obscura_port,
        },
    )

    with json_path.open("w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2)

    print(f"Wrote {csv_path}")
    print(f"Wrote {json_path}")
    print(
        f"Runs={summary['totals']['runs']} Successes={summary['totals']['successes']} Failures={summary['totals']['failures']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
