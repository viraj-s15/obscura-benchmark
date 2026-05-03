# Obscura vs Playwright Benchmark

This repository benchmarks Playwright Chromium against Obscura through Playwright CDP.

## Playwright API compatibility status

This section comes from `api_compatibility.py`, which checks a defined Playwright API matrix against both engines on `https://example.com/`.

### Incompatible APIs (Playwright pass, Obscura fail)

| API | Playwright | Obscura | Obscura error |
| :--- | :---: | :---: | :--- |
| `page.locator().text_content` | ✅ | ❌ | `Timeout 15000ms exceeded waiting for locator("h1").first` |
| `page.screenshot` | ✅ | ❌ | `Protocol error (Page.getLayoutMetrics): Unknown Page method: getLayoutMetrics` |
| `cdp.Page.getLayoutMetrics` | ✅ | ❌ | `Unknown Target method: attachToBrowserTarget` |
| `context.storage_state` | ✅ | ❌ | `origins[0].localStorage[0].value: expected string, got object` |
| `page.reload` | ✅ | ❌ | `Protocol error (Page.reload): Unknown Page method: reload` |
| `page.pdf` | ✅ | ❌ | `Protocol error (Page.printToPDF): Unknown Page method: printToPDF` |

### APIs checked in the compatibility script

| API | Playwright | Obscura |
| :--- | :---: | :---: |
| `page.goto` | ✅ | ✅ |
| `page.title` | ✅ | ✅ |
| `page.content` | ✅ | ✅ |
| `page.evaluate` | ✅ | ✅ |
| `page.locator().text_content` | ✅ | ❌ |
| `page.screenshot` | ✅ | ❌ |
| `cdp.Page.getLayoutMetrics` | ✅ | ❌ |
| `context.storage_state` | ✅ | ❌ |
| `page.reload` | ✅ | ❌ |
| `page.pdf` | ✅ | ❌ |

Compatibility artifact:

- `benchmarks/out/api_compatibility.json`

## Latest Benchmark Run

Run config used for the latest run:

- Iterations: `1`
- Mode: `warm` only
- URL: `https://example.com/`
- Goto timeout: `8000ms`

### Detailed results table

| Mode | URL | Playwright total (ms) | Playwright status | Obscura total (ms) | Obscura status | Obscura failure reason |
| :--- | :--- | ---: | :---: | ---: | :---: | :--- |
| warm | `https://example.com/` | 1083.91 | ✅ | 99.57 | ❌ | `Protocol error (Page.getLayoutMetrics): Unknown Page method: getLayoutMetrics` |

### Aggregate findings

| Engine | Warm success | Mean total (warm, ms) |
| :--- | :---: | ---: |
| Playwright | 1/1 | 1083.91 |
| Obscura | 0/1 | N/A (no successful runs) |

Primary blocker remains CDP feature compatibility: Playwright screenshot path requires `Page.getLayoutMetrics`, which Obscura reports as unknown.

## Setup

1. Install Python dependencies with `uv`:

   ```bash
   uv sync
   ```

2. Install Playwright browser dependencies:

   ```bash
   uv run playwright install chromium
   ```

3. Ensure Obscura binary exists at `tools/obscura/obscura` and is executable.

## How to run the benchmark

Clean output and run benchmark (recommended command):

```bash
rm -rf benchmarks/out && mkdir -p benchmarks/out && uv run python benchmark.py \
  --iterations 1 \
  --goto-timeout-ms 15000 \
  --obscura-path tools/obscura/obscura \
  --urls https://example.com/ \
  --urls https://news.ycombinator.com/ \
  --urls https://finance.yahoo.com/ \
  --urls https://www.investing.com/
```

Artifacts are written to:

- `benchmarks/out/results.csv`
- `benchmarks/out/summary.json`
- `benchmarks/out/screenshots/`

## How to run the API compatibility test

Run this command:

```bash
uv run python api_compatibility.py \
  --url https://example.com/ \
  --timeout-ms 15000 \
  --obscura-path tools/obscura/obscura
```

Output written to:

- `benchmarks/out/api_compatibility.json`
- `benchmarks/out/compat_screenshots/`
