# Unified Portfolio Revenue, Self-Healing & Error Control Dashboard (`meta_controller_stage4`)

Plugin-driven observability, ROI control plane, and **Self-Healing** automation for autonomous revenue channels, complete with a **GitHub Pages** live web dashboard (`docs/index.html`).

## Architecture

- **`products.json`** — Declarative plugin registry. Add a new product entry without touching Python or frontend code. Current channels: Numerai v6.0, 1호기 CleanParse, 2호기 Apify Actor, 3호기 Gumroad 템플릿 팩, 4호기 ChatTable Pro (Gumroad), 4호기 스토어 등록정보 (Chrome Web Store · Edge Add-ons), 5호기 PromptKit Pro (Gumroad), 5호기 스토어 등록정보 (Chrome Web Store · Edge Add-ons), Agensi.io 스킬.
- **`collectors.py`** — Pure stdlib (`urllib.request`) channel connectors with safe `unconfigured` fallback when optional API keys are not set:
  1. `numerai` — Numerai v6.0 GraphQL live round submission, cloud `.pkl` diagnostics (`computePickles` when authenticated), scores, and NMR payouts
  2. `cleanparse_api` — 1호기 CleanParse A2A Micro-API (`/health` cold-start retry + `/v1/admin/revenue`)
  3. `apify_actor` — 2호기 Apify SaaS Monitor (`APIFY_TOKEN`, `APIFY_ACTOR_ID` → recent run success/fail error logs, users, PPE revenue)
  4. `gumroad` — Gumroad v2 Products API (`GUMROAD_ACCESS_TOKEN` → sales count & cumulative USD). Scope is `product_ids` (pinned subset, used by 3호기) or `product_id` (single product, used by 4호기 ChatTable Pro and 5호기 PromptKit Pro); with neither, every product of the account is aggregated. Pinning every Gumroad product to exactly one channel keeps portfolio revenue free of double counting, and a failed product among several degrades only that channel (`warning`) while the rest still reports.
  5. `store_listing` — Declarative Chrome Web Store / Edge Add-ons / marketplace listing metadata (extension ID, CRX ID, store ID, product ID, public URL, review status). Review status lives only in the partner dashboards, which this controller has no credentials for, so `config.status_as_of` records when the status was read and the entry is updated by hand when review finishes. This channel never carries revenue, so it cannot double count the product's Gumroad sales.
  6. `http_json` — Generic declarative JSON endpoint connector for zero-code onboarding of future products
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
| `GUMROAD_ACCESS_TOKEN` | Secret | 3호기 Gumroad 템플릿 팩 + 4호기 ChatTable Pro + 5호기 PromptKit Pro (Gumroad API v2, `view_sales` scope) |

## 4호기 ChatTable Pro (`ZhannaBee/chattable-ai-exporter`)

| 항목 | 값 |
| :--- | :--- |
| Gumroad ($9 일시불) | `https://9413612092659.gumroad.com/l/chattable-pro` · Product ID `-MoFXcJUfSifdVKyY7o8FQ==` |
| Chrome Web Store | 확장 ID `gfihfoihjnlghgjdbbbgkjamblibgpni` · `https://chromewebstore.google.com/detail/gfihfoihjnlghgjdbbbgkjamblibgpni` · 2026-12-04 기준 검토 대기 중 |
| Microsoft Edge Add-ons | Store ID `0RDCKFKPRS7P` · CRX ID `ekbeabkhlfkgncbcabmcfbgijfmangpe` · Product ID `2c5d5a2f-ae84-4542-842a-5b80e99084dc` · 2026-12-03 기준 In review |
| 게시자 | Chrome Web Store 제공자 표시 이름 `CleanParse Lab` (게시자 ID `19da4cf0-10df-4986-a2cc-09f4e4fc15c6`) |

심사가 끝나면 `products.json` 의 `chattable_store_listings.config.listings[].status` / `status_label` 과 `status_as_of` 만 갱신하면 대시보드 카드·요약이 바뀝니다.

## 5호기 PromptKit Pro (`ZhannaBee/promptkit-ai-extension`)

| 항목 | 값 |
| :--- | :--- |
| Gumroad ($9 일시불) | `https://9413612092659.gumroad.com/l/promptkit-pro` · Product ID `u3ZSRnE25aQzQif7pL3JvA==` |
| Chrome Web Store | 확장 ID `oidlgdjckfaaoklgdahoofapplkbkigl` · `https://chromewebstore.google.com/detail/oidlgdjckfaaoklgdahoofapplkbkigl` · 2026-12-04 기준 검토 대기 중 |
| Microsoft Edge Add-ons | Store ID `0RDCKGSVV2MP` · CRX ID `kagdnehknojjopmdjpflocoihmhihdpo` · Product ID `cad5d121-d8c3-47fe-af1a-5b7d9aa95427` · 2026-12-04 기준 In review |
| 게시자 | Chrome Web Store 제공자 표시 이름 `CleanParse Lab` (게시자 ID `19da4cf0-10df-4986-a2cc-09f4e4fc15c6`) |

Gumroad 상품 4개(3호기 2 + 4호기 1 + 5호기 1)가 각 채널에 정확히 한 번씩만 핀 고정되어 있어 포트폴리오 합계에 이중 집계가 없습니다. 심사가 끝나면 `promptkit_store_listings.config.listings[].status` / `status_label` 과 `status_as_of` 만 갱신하면 됩니다.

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
