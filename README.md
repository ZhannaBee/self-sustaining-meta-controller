# Unified Portfolio Revenue & Error Control Dashboard (`meta_controller_stage4`)

Plugin-driven, zero-external-dependency observability & ROI control plane for autonomous revenue channels, complete with a **GitHub Pages** live web dashboard (`docs/index.html`).

## Architecture

- **`products.json`** — Declarative plugin registry. Add a new product entry without touching Python or frontend code.
- **`collectors.py`** — Pure stdlib (`urllib.request`) channel connectors with safe `unconfigured` fallback when optional API keys are not set:
  1. `numerai` — Numerai v6.0 GraphQL live round submission, score, and NMR payout telemetry
  2. `cleanparse_api` — 1호기 CleanParse A2A Micro-API (`/health` cold-start retry + `/v1/admin/revenue`)
  3. `apify_actor` — 2호기 Apify SaaS Monitor (`APIFY_TOKEN`, `APIFY_ACTOR_ID` → recent run success/fail error logs, users, PPE revenue)
  4. `gumroad` — 3호기 Gumroad 템플릿 팩 (`GUMROAD_ACCESS_TOKEN` → sales count & cumulative USD)
  5. `http_json` — Generic declarative JSON endpoint connector for zero-code onboarding of future products
- **`docs/data/dashboard.json`** — Unified output schema containing total cumulative revenue, `$20/mo` goal progress, 90-day per-channel daily revenue history, and structured `errors[]` log.
- **`docs/index.html`** — GitHub Pages compatible Dark/Light modern UI with KPI cards, Chart.js 90-day revenue chart, dynamic product cards, real-time error log panel, and seamless local `file://` Demo/Live loader.
- **`.github/workflows/meta_daily_check.yml`** — Runs every 6 hours (`0 */6 * * *`) + manual `workflow_dispatch`, auto-committing updated `docs/data/dashboard.json`.

## GitHub Secrets & Variables

| Name | Type | Required By |
| :--- | :--- | :--- |
| `STAGE3_ADMIN_SECRET` | Secret | 1호기 CleanParse `/v1/admin/revenue` |
| `APIFY_TOKEN` | Secret | 2호기 Apify API v2 |
| `APIFY_ACTOR_ID` | Variable or Secret | 2호기 Apify Actor ID (e.g. `username~b2b-saas-pricing-changelog-monitor`) |
| `GUMROAD_ACCESS_TOKEN` | Secret | 3호기 Gumroad API v2 (`view_sales` scope) |
| `NUMERAI_MODEL_ID` | Variable (default set) | Numerai v6.0 model UUID |

## Local Usage & Testing

```bash
# Run live collection & regenerate docs/data/dashboard.json
python controller.py

# Run test suite
pytest -v
```

To enable the live website, open **GitHub Repo Settings → Pages → Source: Deploy from a branch → `main` / `/docs`**.
