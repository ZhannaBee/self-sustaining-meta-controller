# Unified Portfolio Revenue, Self-Healing & Error Control Dashboard (`meta_controller_stage4`)

Plugin-driven observability, ROI control plane, and **Self-Healing** automation for autonomous revenue channels, complete with a **GitHub Pages** live web dashboard (`docs/index.html`).

## Architecture

- **`products.json`** — Declarative plugin registry. Add a new product entry without touching Python or frontend code.
- **`collectors.py`** — Pure stdlib (`urllib.request`) channel connectors with safe `unconfigured` fallback when optional API keys are not set:
  1. `numerai` — Numerai v6.0 GraphQL live round submission, cloud `.pkl` diagnostics (`computePickles` when authenticated), scores, and NMR payouts
  2. `cleanparse_api` — 1호기 CleanParse A2A Micro-API (`/health` cold-start retry + `/v1/admin/revenue`)
  3. `apify_actor` — 2호기 Apify SaaS Monitor (`APIFY_TOKEN`, `APIFY_ACTOR_ID` → recent run success/fail error logs, users, PPE revenue)
  4. `gumroad` — 3호기 Gumroad 템플릿 팩 (`GUMROAD_ACCESS_TOKEN` → sales count & cumulative USD)
  5. `http_json` — Generic declarative JSON endpoint connector for zero-code onboarding of future products
- **`numerai_fallback.py` + `models/lgbm_v6_baseline.txt.xz`** — **Self-Healing Numerai Fallback Submitter**:
  - Whenever the 6-hour check detects Numerai is `BEHIND` and `NUMERAI_PUBLIC_ID` + `NUMERAI_SECRET_KEY` secrets are present, GitHub Actions conditionally installs only `numpy`, `pyarrow`, and `lightgbm` (no `pandas`/`scipy`/`numerapi`/`cloudpickle`), downloads `v6.0/live.parquet`, runs the LZMA-compressed (~828 KB) Python-version-independent LightGBM model with 50% OLS feature neutralization, validates `(0, 1)` bounds, and immediately submits predictions via Numerai GraphQL + presigned S3 PUT.
- **`issue_alerter.py`** — **Deduplicated Persistent-Failure Email Notifier**:
  - After self-healing completes, if any unresolved `error` or `critical` failure remains in `docs/data/dashboard.json`, creates a single deduplicated GitHub Issue labeled `auto-alert` (triggering GitHub email notifications) and auto-closes it once all `error`/`critical` failures clear.
- **`docs/data/dashboard.json` & `docs/index.html`** — GitHub Pages compatible Dark/Light modern UI with KPI cards, Chart.js 90-day revenue chart, dynamic product cards, and real-time error log panel.
- **`.github/workflows/meta_daily_check.yml`** — Runs every 6 hours (`0 */6 * * *`) + manual `workflow_dispatch`, executing self-healing fallback, deduplicated issue alerts, and auto-committing updated telemetry.

## GitHub Secrets & Variables

| Name | Type | Required By |
| :--- | :--- | :--- |
| `NUMERAI_PUBLIC_ID` | Secret | Numerai Self-Healing Fallback Submission & `computePickles` diagnostics |
| `NUMERAI_SECRET_KEY` | Secret | Numerai Self-Healing Fallback Submission & `computePickles` diagnostics |
| `NUMERAI_MODEL_ID` | Variable (default set) | Numerai v6.0 model UUID |
| `STAGE3_ADMIN_SECRET` | Secret | 1호기 CleanParse `/v1/admin/revenue` |
| `APIFY_TOKEN` | Secret | 2호기 Apify API v2 |
| `APIFY_ACTOR_ID` | Variable or Secret | 2호기 Apify Actor ID |
| `GUMROAD_ACCESS_TOKEN` | Secret | 3호기 Gumroad API v2 (`view_sales` scope) |

## Local Usage & Testing

```bash
# Run live collection & regenerate docs/data/dashboard.json
python controller.py

# Dry-run Numerai fallback inference (requires numpy, pyarrow, lightgbm)
python numerai_fallback.py --dry-run

# Dry-run GitHub Issue alerter
python issue_alerter.py --dashboard docs/data/dashboard.json --dry-run

# Run full pytest suite
pytest -v
```
