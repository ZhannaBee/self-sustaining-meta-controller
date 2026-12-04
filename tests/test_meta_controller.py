"""Comprehensive pytest suite for Unified Portfolio Revenue & Error Control Dashboard.

Covers:
  - Global & per-channel circuit breaker transitions (including unconfigured)
  - All built-in connectors: Numerai, CleanParse API, Apify Actor, Gumroad, store_listing
  - Unconfigured safe fallback (no false-alarm errors when API keys are omitted)
  - Error collection & resolution lifecycle (HTTP, exceptions, failed Apify runs)
  - Zero-code plugin extensibility via products.json (adding an 8th product)
  - Dashboard JSON schema, 90-day daily revenue history cap, docs/index.html, and 6h workflow YAML
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collectors import (
    ChannelTelemetry,
    collect_all_products,
    collect_apify_actor,
    collect_gumroad,
    collect_stage1,
    collect_stage2_numerai,
    collect_stage3_micro_api,
    collect_store_listing,
    load_products_config,
)
from controller import run_meta_controller
from issue_alerter import (
    ALERT_LABEL,
    compute_incident_fingerprint,
    extract_persistent_errors,
    sync_persistent_error_issues,
)
from numerai_fallback import (
    DEFAULT_MODEL_META_PATH,
    DEFAULT_MODEL_XZ_PATH,
    check_fallback_needed,
    format_and_validate_submission_csv,
    load_compressed_booster_text,
    run_numerai_fallback_submission,
)
from report_generator import build_dashboard_payload, render_markdown_report, save_outputs
from roi_engine import assign_channel_state, compute_global_state, evaluate_portfolio


def _make_tel(
    channel_id: str,
    health: str = "healthy",
    marginal_cost: float = 0.0,
    cum_rev: float = 0.0,
    proj_rev: float = 0.0,
    details: Dict[str, Any] | None = None,
    error: str | None = None,
    errors: list[Dict[str, Any]] | None = None,
) -> ChannelTelemetry:
    return ChannelTelemetry(
        channel_id=channel_id,
        name=channel_id,
        health=health,
        marginal_cost_usd=marginal_cost,
        cumulative_revenue_usd=cum_rev,
        projected_monthly_revenue_usd=proj_rev,
        latency_ms=120.0,
        summary=f"{channel_id}:{health}",
        details=details or {},
        error=error,
        errors=errors or [],
    )


def test_global_circuit_breaker_transitions() -> None:
    assert compute_global_state(effective_reserve_usd=20.0, runway_days=30.0, monthly_coverage_pct=0.0) == "ACTIVE"
    assert compute_global_state(effective_reserve_usd=12.0, runway_days=18.0, monthly_coverage_pct=25.0) == "CONSERVE"
    assert compute_global_state(effective_reserve_usd=5.0, runway_days=7.5, monthly_coverage_pct=10.0) == "HIBERNATE"
    assert compute_global_state(effective_reserve_usd=0.0, runway_days=0.0, monthly_coverage_pct=0.0) == "HIBERNATE"
    assert compute_global_state(effective_reserve_usd=4.0, runway_days=6.0, monthly_coverage_pct=105.0) == "ACTIVE"


def test_per_channel_state_assignments_including_unconfigured() -> None:
    paid_s1 = _make_tel("stage1_bounty_watcher", health="healthy", marginal_cost=0.65)
    zero_s2 = _make_tel("numerai_v6", health="healthy", marginal_cost=0.0)
    degraded_s3 = _make_tel("cleanparse_api", health="degraded", marginal_cost=0.0)
    down_s3 = _make_tel("cleanparse_api", health="down", marginal_cost=0.0, error="TimeoutError")
    unconf = _make_tel("gumroad_template_pack", health="unconfigured", details={"missing_env": ["GUMROAD_ACCESS_TOKEN"]})

    assert assign_channel_state("ACTIVE", paid_s1)[0] == "ACTIVE"
    assert assign_channel_state("ACTIVE", zero_s2)[0] == "ACTIVE"
    assert assign_channel_state("ACTIVE", degraded_s3)[0] == "CONSERVE"
    assert assign_channel_state("ACTIVE", down_s3)[0] == "HIBERNATE"
    assert assign_channel_state("ACTIVE", unconf)[0] == "UNCONFIGURED"

    assert assign_channel_state("CONSERVE", paid_s1)[0] == "CONSERVE"
    assert assign_channel_state("CONSERVE", zero_s2)[0] == "ACTIVE"
    assert assign_channel_state("HIBERNATE", paid_s1)[0] == "HIBERNATE"
    assert assign_channel_state("HIBERNATE", zero_s2)[0] == "CONSERVE"
    assert assign_channel_state("HIBERNATE", unconf)[0] == "UNCONFIGURED"


def test_stage1_legacy_collector_compat(tmp_path: Path) -> None:
    budget_file = tmp_path / "budget_state.json"
    budget_file.write_text(
        json.dumps({"reserve_usd": 15.0, "earned_usd": 5.0, "spent_total_usd": 10.0}),
        encoding="utf-8",
    )
    t_ok = collect_stage1(budget_file=budget_file)
    assert t_ok.health == "healthy"
    assert t_ok.cumulative_revenue_usd == 5.0


def test_connector_1_numerai_success_and_outage() -> None:
    def mock_ok(url: str, **kwargs):
        return 200, {
            "data": {
                "rounds": [{"number": 1408}],
                "submissionScores": [
                    {"roundNumber": 1408, "displayName": "neutral_corr", "value": 0.0312, "resolved": False}
                ],
                "v2RoundModelPerformances": [
                    {
                        "roundNumber": 1408,
                        "roundResolved": False,
                        "atRisk": "2.5",
                        "submissionScores": [
                            {"displayName": "neutral_corr", "value": 0.0312, "payoutPending": 0.2, "payoutSettled": 0.5}
                        ],
                    }
                ],
            }
        }

    t_ok = collect_stage2_numerai(
        "71d8744e-2d6d-4522-9720-9c70d50e9e08",
        channel_id="numerai_v6",
        nmr_usd_price=20.0,
        requester=mock_ok,
    )
    assert t_ok.health == "healthy"
    assert t_ok.details["current_round"] == 1408
    assert t_ok.details["submitted_current_round"] is True
    assert t_ok.details["latest_scores"]["neutral_corr"] == pytest.approx(0.0312)
    assert t_ok.cumulative_revenue_usd == pytest.approx(10.0)
    assert t_ok.errors == []

    def mock_timeout(url: str, **kwargs):
        raise TimeoutError("Numerai GraphQL timed out")

    t_down = collect_stage2_numerai("71d8744e-2d6d-4522-9720-9c70d50e9e08", channel_id="numerai_v6", requester=mock_timeout)
    assert t_down.health == "down"
    assert len(t_down.errors) == 1
    assert t_down.errors[0]["severity"] == "critical"
    assert t_down.errors[0]["channel_id"] == "numerai_v6"


def test_connector_2_cleanparse_cold_start_revenue_and_outage() -> None:
    calls = {"health": 0, "rev": 0}

    def mock_cold_start(url: str, **kwargs):
        if url.endswith("/health"):
            calls["health"] += 1
            if calls["health"] == 1:
                raise TimeoutError("Render cold start sleeping")
            return 200, {"status": "ok", "version": "1.0.0", "protocols": ["rest", "mcp-jsonrpc-2.0"]}
        if url.endswith("/v1/admin/revenue"):
            calls["rev"] += 1
            assert kwargs["headers"]["X-Admin-Secret"] == "sec-123"
            return 200, {
                "ok": True,
                "summary": {
                    "active_api_keys": 4,
                    "billable_requests": 1500,
                    "estimated_revenue_usd": 3.0,
                },
            }
        raise AssertionError(f"Unexpected URL: {url}")

    t_wake = collect_stage3_micro_api(
        "https://cleanparse-a2a-api.onrender.com",
        channel_id="cleanparse_api",
        admin_secret="sec-123",
        max_retries=2,
        retry_delay_sec=0.0,
        requester=mock_cold_start,
        sleep_fn=lambda _: None,
    )
    assert calls["health"] == 2
    assert calls["rev"] == 1
    assert t_wake.health == "degraded"
    assert t_wake.cumulative_revenue_usd == pytest.approx(3.0)

    def mock_http_500(url: str, **kwargs):
        raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, None)

    t_down = collect_stage3_micro_api(
        "https://cleanparse-a2a-api.onrender.com",
        channel_id="cleanparse_api",
        max_retries=1,
        retry_delay_sec=0.0,
        requester=mock_http_500,
        sleep_fn=lambda _: None,
    )
    assert t_down.health == "down"
    assert len(t_down.errors) == 1
    assert t_down.errors[0]["status_code"] == 502
    assert t_down.errors[0]["severity"] == "critical"


def test_connector_3_apify_unconfigured_success_and_run_errors() -> None:
    # Unconfigured fallback (missing token / actor_id -> NO errors emitted)
    t_unconf = collect_apify_actor(api_token=None, actor_id="")
    assert t_unconf.health == "unconfigured"
    assert t_unconf.errors == []
    assert "APIFY_TOKEN" in t_unconf.details["missing_env"]
    assert "APIFY_ACTOR_ID" in t_unconf.details["missing_env"]

    # Configured with mixed SUCCEEDED + FAILED runs
    def mock_apify(url: str, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer apify_tok_123"
        if "/runs" in url:
            return 200, {
                "data": {
                    "items": [
                        {
                            "id": "run_ok_1",
                            "status": "SUCCEEDED",
                            "finishedAt": "2026-12-01T00:00:00Z",
                            "chargedEventCounts": {"company-monitored": 25},
                        },
                        {
                            "id": "run_fail_2",
                            "status": "FAILED",
                            "finishedAt": "2026-12-01T00:05:00Z",
                            "statusMessage": "Target returned 403 Forbidden",
                            "chargedEventCounts": {"company-monitored": 5},
                        },
                    ]
                }
            }
        return 200, {
            "data": {
                "title": "B2B SaaS Pricing & Changelog Diff Monitor",
                "stats": {"totalUsers": 12, "totalUsers30Days": 9, "totalRuns": 44},
            }
        }

    t_mixed = collect_apify_actor(
        api_token="apify_tok_123",
        actor_id="zhannabee/b2b-saas-pricing-changelog-monitor",
        event_price_usd=0.01,
        requester=mock_apify,
    )
    assert t_mixed.health == "degraded"  # 1 ok + 1 fail
    assert t_mixed.details["total_users"] == 12
    assert t_mixed.details["recent_succeeded"] == 1
    assert t_mixed.details["recent_failed"] == 1
    assert t_mixed.cumulative_revenue_usd == pytest.approx(0.30)  # (25 + 5) * $0.01
    assert len(t_mixed.errors) == 1
    assert t_mixed.errors[0]["source"] == "apify_run"
    assert "run_fail_2" in t_mixed.errors[0]["message"]


def test_connector_4_gumroad_unconfigured_success_and_error() -> None:
    # Unconfigured safe fallback
    t_unconf = collect_gumroad(access_token="")
    assert t_unconf.health == "unconfigured"
    assert t_unconf.errors == []

    def mock_gumroad_ok(url: str, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer gum_tok_999"
        return 200, {
            "success": True,
            "products": [
                {"id": "p1", "name": "SaaS Monitor Pack", "sales_count": 3, "sales_usd_cents": 2700, "published": True},
                {"id": "p2", "name": "Draft Pack", "sales_count": 1, "sales_usd_cents": 900, "published": False},
            ],
        }

    t_ok = collect_gumroad(access_token="gum_tok_999", requester=mock_gumroad_ok)
    assert t_ok.health == "healthy"
    assert t_ok.details["sales_count"] == 4
    assert t_ok.cumulative_revenue_usd == pytest.approx(36.0)
    assert t_ok.errors == []

    def mock_gumroad_err(url: str, **kwargs):
        raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

    t_err = collect_gumroad(access_token="bad_tok", requester=mock_gumroad_err)
    assert t_err.health == "down"
    assert len(t_err.errors) == 1
    assert t_err.errors[0]["status_code"] == 401


def test_plugin_extensibility_adding_5th_product_in_products_json(tmp_path: Path) -> None:
    """Adding one more product solely to products.json collects & exports without code changes."""
    base_cfg = load_products_config(ROOT / "products.json")
    assert len(base_cfg["products"]) == 9

    # Append a brand-new 10th product using the generic http_json connector
    base_cfg["products"].append(
        {
            "id": "product_6_webhook_saas",
            "name": "6호기: Webhook Relay SaaS",
            "category": "SaaS",
            "connector": "http_json",
            "enabled": True,
            "marginal_cost_usd": 0.0,
            "url": "https://relay.example.com",
            "config": {
                "endpoint_url": "https://relay.example.com/api/metrics",
                "revenue_field": "billing.total_usd",
                "token_env": "RELAY_API_KEY",
            },
        }
    )
    custom_products_file = tmp_path / "products.json"
    custom_products_file.write_text(json.dumps(base_cfg), encoding="utf-8")

    def mock_router(url: str, **kwargs):
        if "numer.ai" in url:
            return 200, {"data": {"rounds": [{"number": 1408}], "submissionScores": [], "v2RoundModelPerformances": [{"roundNumber": 1408, "atRisk": 1.0, "submissionScores": []}]}}
        if "cleanparse" in url and url.endswith("/health"):
            return 200, {"status": "ok", "version": "1.0.0"}
        if "relay.example.com" in url:
            assert kwargs["headers"]["Authorization"] == "Bearer relay_key_77"
            return 200, {"billing": {"total_usd": 14.5}}
        raise AssertionError(f"Unexpected URL: {url}")

    dash_path = tmp_path / "docs" / "data" / "dashboard.json"
    ev = run_meta_controller(
        products_path=custom_products_file,
        state_path=tmp_path / "meta_state.json",
        report_path=tmp_path / "report.md",
        dashboard_path=dash_path,
        env={"RELAY_API_KEY": "relay_key_77"},
        requester=mock_router,
    )

    assert len(ev.channels) == 10
    dash = json.loads(dash_path.read_text(encoding="utf-8"))
    ids = [c["id"] for c in dash["channels"]]
    assert ids == [
        "numerai_v6",
        "cleanparse_api",
        "apify_saas_monitor",
        "gumroad_template_pack",
        "chattable_pro",
        "chattable_store_listings",
        "promptkit_pro",
        "promptkit_store_listings",
        "agensi_skill_listing",
        "product_6_webhook_saas",
    ]
    assert dash["global"]["total_cumulative_revenue_usd"] == pytest.approx(14.5)
    assert dash["global"]["goal_progress_pct"] == pytest.approx(72.5)
    assert dash["global"]["unconfigured_channels"] == 4  # Apify + 3 Gumroad channels safely unconfigured
    assert dash["global"]["unresolved_error_count"] == 0

    store_ch = next(c for c in dash["channels"] if c["id"] == "chattable_store_listings")
    assert store_ch["connector"] == "store_listing"
    assert store_ch["metrics"]["published_count"] == 0
    assert store_ch["metrics"]["pending_count"] == 2
    listing_ids = [l.get("extension_id") or l.get("crx_id") for l in store_ch["metrics"]["listings"]]
    assert listing_ids == ["gfihfoihjnlghgjdbbbgkjamblibgpni", "ekbeabkhlfkgncbcabmcfbgijfmangpe"]
    assert all(l["url"] for l in store_ch["metrics"]["listings"])

    promptkit_store_ch = next(c for c in dash["channels"] if c["id"] == "promptkit_store_listings")
    assert promptkit_store_ch["connector"] == "store_listing"
    assert promptkit_store_ch["health"] == "healthy"
    assert promptkit_store_ch["cumulative_revenue_usd"] == 0.0  # revenue stays on 5호기 Gumroad channel
    assert promptkit_store_ch["metrics"]["pending_count"] == 2
    promptkit_listings = {l["store"]: l for l in promptkit_store_ch["metrics"]["listings"]}
    assert promptkit_listings["Chrome Web Store"]["extension_id"] == "oidlgdjckfaaoklgdahoofapplkbkigl"
    assert promptkit_listings["Microsoft Edge Add-ons"]["crx_id"] == "kagdnehknojjopmdjpflocoihmhihdpo"
    assert promptkit_listings["Microsoft Edge Add-ons"]["status_label"] == "In review"


def test_gumroad_pinned_product_ids_prevent_double_counting() -> None:
    """Each channel can pin its own Gumroad product IDs so revenue is never summed twice."""
    template_a = "LBxrzuz4YxLpXoczHm3aLA=="
    template_b = "4Eq23DpEga-2tli81C4Wlw=="
    chattable = "-MoFXcJUfSifdVKyY7o8FQ=="
    promptkit = "u3ZSRnE25aQzQif7pL3JvA=="
    catalog = {
        template_a: {"id": template_a, "name": "AI Competitor Pricing Pack", "sales_count": 2, "sales_usd_cents": 3800, "published": True},
        template_b: {"id": template_b, "name": "Etsy Tracker", "sales_count": 1, "sales_usd_cents": 700, "published": True},
        chattable: {"id": chattable, "name": "ChatTable Pro", "sales_count": 5, "sales_usd_cents": 4500, "published": True},
        promptkit: {"id": promptkit, "name": "PromptKit Pro", "sales_count": 1, "sales_usd_cents": 900, "published": True},
    }
    requested: list[str] = []

    def mock(url: str, **kwargs):
        requested.append(url)
        for pid, product in catalog.items():
            if url.endswith(urllib.parse.quote(pid, safe="")):
                assert kwargs["headers"]["Authorization"] == "Bearer gum_tok"
                return 200, {"success": True, "product": product}
        raise AssertionError(f"Unexpected Gumroad URL: {url}")

    t_templates = collect_gumroad(
        access_token="gum_tok",
        channel_id="gumroad_template_pack",
        product_ids=[template_a, template_b],
        requester=mock,
    )
    assert t_templates.health == "healthy"
    assert t_templates.details["scope"] == "product_ids"
    assert t_templates.details["sales_count"] == 3
    assert t_templates.cumulative_revenue_usd == pytest.approx(45.0)

    t_chattable = collect_gumroad(
        access_token="gum_tok",
        channel_id="chattable_pro",
        product_id=chattable,
        requester=mock,
    )
    assert t_chattable.health == "healthy"
    assert t_chattable.details["product_count"] == 1
    assert t_chattable.details["sales_count"] == 5
    assert t_chattable.cumulative_revenue_usd == pytest.approx(45.0)

    t_promptkit = collect_gumroad(
        access_token="gum_tok",
        channel_id="promptkit_pro",
        product_id=promptkit,
        requester=mock,
    )
    assert t_promptkit.health == "healthy"
    assert t_promptkit.details["scope"] == "product_ids"
    assert t_promptkit.details["product_ids"] == [promptkit]
    assert t_promptkit.details["product_count"] == 1
    assert t_promptkit.details["sales_count"] == 1
    assert t_promptkit.cumulative_revenue_usd == pytest.approx(9.0)

    # 3호기(2 products) + 4호기(1 product) + 5호기(1 product) == every sale counted exactly once.
    portfolio_total = (
        t_templates.cumulative_revenue_usd
        + t_chattable.cumulative_revenue_usd
        + t_promptkit.cumulative_revenue_usd
    )
    assert portfolio_total == pytest.approx(sum(p["sales_usd_cents"] for p in catalog.values()) / 100.0)
    assert portfolio_total == pytest.approx(99.0)
    assert len(requested) == 4  # 2 pinned template calls + 1 ChatTable + 1 PromptKit call, no "all products" call
    assert len(requested) == len(set(requested))  # no product is queried by two channels


def test_gumroad_partial_product_failure_degrades_without_failing_channel() -> None:
    template_a = "LBxrzuz4YxLpXoczHm3aLA=="
    template_b = "4Eq23DpEga-2tli81C4Wlw=="

    def mock(url: str, **kwargs):
        if url.endswith(urllib.parse.quote(template_a, safe="")):
            return 200, {"success": True, "product": {"id": template_a, "sales_count": 2, "sales_usd_cents": 3800, "published": True}}
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    t = collect_gumroad(access_token="gum_tok", product_ids=[template_a, template_b], requester=mock)
    assert t.health == "degraded"
    assert t.cumulative_revenue_usd == pytest.approx(38.0)
    assert len(t.errors) == 1
    assert t.errors[0]["severity"] == "warning"
    assert t.errors[0]["status_code"] == 404
    assert t.details["failed_products"]

    # Both products failing keeps the old hard-failure behaviour (channel down).
    def mock_all_fail(url: str, **kwargs):
        raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

    t_down = collect_gumroad(access_token="bad", product_ids=[template_a, template_b], requester=mock_all_fail)
    assert t_down.health == "down"
    assert t_down.errors[0]["status_code"] == 401


def test_connector_store_listing_declared_status_and_links() -> None:
    t = collect_store_listing(
        channel_id="chattable_store_listings",
        name="4호기 스토어: Chrome · Edge",
        listings=[
            {
                "store": "Chrome Web Store",
                "status": "pending_review",
                "status_label": "검토 대기 중",
                "extension_id": "gfihfoihjnlghgjdbbbgkjamblibgpni",
                "url": "https://chromewebstore.google.com/detail/gfihfoihjnlghgjdbbbgkjamblibgpni",
                "dashboard_url": "https://chrome.google.com/webstore/devconsole/abc",
            },
            {
                "store": "Microsoft Edge Add-ons",
                "status": "in_review",
                "status_label": "In review",
                "store_id": "0RDCKFKPRS7P",
                "crx_id": "ekbeabkhlfkgncbcabmcfbgijfmangpe",
                "url": "https://microsoftedge.microsoft.com/addons/detail/ekbeabkhlfkgncbcabmcfbgijfmangpe",
            },
        ],
        status_as_of="2026-12-04",
    )
    assert t.health == "healthy"
    assert t.cumulative_revenue_usd == 0.0  # revenue never counted here
    assert t.details["source"] == "declared_partner_dashboard"
    assert t.details["listing_count"] == 2
    assert t.details["published_count"] == 0
    assert t.details["pending_count"] == 2
    assert "검토 대기 중" in t.summary and "In review" in t.summary
    assert [l["store_id"] for l in t.details["listings"] if l.get("store_id")] == ["0RDCKFKPRS7P"]

    published = collect_store_listing(
        channel_id="agensi_skill_listing",
        name="Agensi.io skill",
        listings=[{"store": "Agensi.io", "status": "published", "status_label": "Live", "url": "https://www.agensi.io/skills/x"}],
    )
    assert published.details["published_count"] == 1
    assert published.details["pending_count"] == 0

    empty = collect_store_listing(channel_id="empty", name="empty", listings=[])
    assert empty.health == "unconfigured"
    assert empty.errors == []


def test_products_json_declares_chattable_pro_and_store_links() -> None:
    cfg = load_products_config(ROOT / "products.json")
    by_id = {p["id"]: p for p in cfg["products"]}

    chattable = by_id["chattable_pro"]
    assert chattable["connector"] == "gumroad"
    assert chattable["config"]["product_id"] == "-MoFXcJUfSifdVKyY7o8FQ=="
    assert chattable["url"] == "https://9413612092659.gumroad.com/l/chattable-pro"

    stores = by_id["chattable_store_listings"]["config"]["listings"]
    chrome = next(l for l in stores if l["store"] == "Chrome Web Store")
    edge = next(l for l in stores if l["store"] == "Microsoft Edge Add-ons")
    assert chrome["extension_id"] == "gfihfoihjnlghgjdbbbgkjamblibgpni"
    assert chrome["status"] == "pending_review"
    assert edge["crx_id"] == "ekbeabkhlfkgncbcabmcfbgijfmangpe"
    assert edge["store_id"] == "0RDCKFKPRS7P"
    assert edge["product_id"] == "2c5d5a2f-ae84-4542-842a-5b80e99084dc"
    assert edge["dashboard_url"] == "https://partner.microsoft.com/en-us/dashboard/microsoftedge/overview"

    # Every Gumroad line is pinned, so the four Gumroad products are counted exactly once.
    pinned = [
        by_id["chattable_pro"]["config"]["product_id"],
        by_id["promptkit_pro"]["config"]["product_id"],
        *by_id["gumroad_template_pack"]["config"]["product_ids"],
    ]
    assert len(set(pinned)) == 4


def test_products_json_declares_promptkit_pro_and_store_links() -> None:
    cfg = load_products_config(ROOT / "products.json")
    by_id = {p["id"]: p for p in cfg["products"]}

    promptkit = by_id["promptkit_pro"]
    assert promptkit["connector"] == "gumroad"
    assert promptkit["enabled"] is True
    assert promptkit["config"]["token_env"] == "GUMROAD_ACCESS_TOKEN"
    # Single pinned product: the channel can never aggregate the whole Gumroad account.
    assert promptkit["config"]["product_id"] == "u3ZSRnE25aQzQif7pL3JvA=="
    assert "product_ids" not in promptkit["config"]
    assert promptkit["url"] == "https://9413612092659.gumroad.com/l/promptkit-pro"

    stores = by_id["promptkit_store_listings"]["config"]["listings"]
    chrome = next(l for l in stores if l["store"] == "Chrome Web Store")
    edge = next(l for l in stores if l["store"] == "Microsoft Edge Add-ons")
    assert chrome["extension_id"] == "oidlgdjckfaaoklgdahoofapplkbkigl"
    assert chrome["status"] == "pending_review"
    assert chrome["status_label"] == "검토 대기 중"
    assert chrome["url"] == "https://chromewebstore.google.com/detail/oidlgdjckfaaoklgdahoofapplkbkigl"
    assert edge["crx_id"] == "kagdnehknojjopmdjpflocoihmhihdpo"
    assert edge["store_id"] == "0RDCKGSVV2MP"
    assert edge["product_id"] == "cad5d121-d8c3-47fe-af1a-5b7d9aa95427"
    assert edge["status"] == "in_review"
    assert edge["status_label"] == "In review"
    assert edge["url"] == "https://microsoftedge.microsoft.com/addons/detail/kagdnehknojjopmdjpflocoihmhihdpo"
    assert by_id["promptkit_store_listings"]["config"]["status_as_of"] == "2026-12-04"

    # The 5호기 store channel only declares listings: it holds no revenue field at all.
    assert "product_id" not in by_id["promptkit_store_listings"]["config"]
    assert by_id["promptkit_store_listings"]["connector"] == "store_listing"


def test_dashboard_json_schema_90day_history_and_error_resolution(tmp_path: Path) -> None:
    # Seed 95 days of history + 1 active error from yesterday
    seed_history = [
        {
            "date": (dt.date(2026, 8, 1) + dt.timedelta(days=i)).isoformat(),
            "total_usd": float(i),
            "by_channel": {"numerai_v6": float(i)},
        }
        for i in range(95)
    ]
    prev_dash = {
        "daily_revenue_history": seed_history,
        "errors": [
            {
                "timestamp_utc": "2026-11-30T00:00:00+00:00",
                "channel_id": "cleanparse_api",
                "channel_name": "CleanParse",
                "severity": "critical",
                "source": "http",
                "status_code": 503,
                "message": "Old transient 503",
                "resolved": False,
            }
        ],
    }

    # Current run: cleanparse recovered (0 errors), apify has 1 new warning error
    c1 = _make_tel("numerai_v6", health="healthy", cum_rev=8.0, proj_rev=8.0)
    c2 = _make_tel("cleanparse_api", health="healthy", cum_rev=12.0, proj_rev=12.0)
    c3 = _make_tel(
        "apify_saas_monitor",
        health="degraded",
        cum_rev=2.5,
        proj_rev=2.5,
        errors=[
            {
                "timestamp_utc": "2026-12-01T00:00:00+00:00",
                "channel_id": "apify_saas_monitor",
                "channel_name": "Apify",
                "severity": "warning",
                "source": "apify_run",
                "status_code": None,
                "message": "Run xyz timed out",
                "resolved": False,
            }
        ],
    )

    ev = evaluate_portfolio(
        [c1, c2, c3],
        monthly_sub_target_usd=20.0,
        now_utc=dt.datetime(2026, 12, 1, 6, 0, tzinfo=dt.timezone.utc),
    )
    dash = build_dashboard_payload(ev, previous_dashboard=prev_dash, max_history_days=90)

    assert dash["schema_version"] == "2.0"
    assert dash["global"]["monthly_goal_usd"] == 20.0
    assert dash["global"]["total_cumulative_revenue_usd"] == pytest.approx(22.5)
    assert dash["global"]["goal_progress_pct"] == pytest.approx(112.5)
    assert dash["global"]["unresolved_error_count"] == 1

    # Rolling 90-day cap enforced & today's entry added
    assert len(dash["daily_revenue_history"]) == 90
    assert dash["daily_revenue_history"][-1]["date"] == "2026-12-01"
    assert dash["daily_revenue_history"][-1]["total_usd"] == pytest.approx(22.5)
    assert dash["daily_revenue_history"][-1]["by_channel"]["cleanparse_api"] == pytest.approx(12.0)

    # Error resolution check: new error active, old error marked resolved
    err_by_msg = {e["message"]: e for e in dash["errors"]}
    assert err_by_msg["Run xyz timed out"]["resolved"] is False
    assert err_by_msg["Old transient 503"]["resolved"] is True

    # Verify save_outputs writes all 3 files cleanly
    state_path = tmp_path / "meta_state.json"
    report_path = tmp_path / "artifacts" / "SELF_SUSTAIN_REPORT.md"
    dash_path = tmp_path / "docs" / "data" / "dashboard.json"
    save_outputs(ev, state_path=state_path, report_path=report_path, dashboard_path=dash_path)
    assert state_path.exists()
    assert report_path.exists()
    assert dash_path.exists()
    assert "Active Unresolved Errors" in render_markdown_report(ev)


def test_github_actions_workflow_and_web_dashboard_files() -> None:
    wf_path = ROOT / ".github" / "workflows" / "meta_daily_check.yml"
    assert wf_path.exists()
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))

    triggers = wf.get("on") or wf.get(True)
    assert triggers is not None
    assert "schedule" in triggers and triggers["schedule"][0]["cron"] == "0 */6 * * *"
    assert "workflow_dispatch" in triggers

    job = wf["jobs"]["meta-daily-check"]
    step_runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "python controller.py" in step_runs
    assert "docs/data/dashboard.json" in step_runs
    assert any("upload-artifact" in str(s.get("uses", "")) for s in job["steps"])

    # Verify GitHub Pages dashboard HTML exists and includes key UI modules
    html_path = ROOT / "docs" / "index.html"
    assert html_path.exists()
    html = html_path.read_text(encoding="utf-8")
    assert "chart.js" in html.lower()
    assert "./data/dashboard.json" in html
    assert "errorLogContainer" in html
    assert "productGrid" in html
    assert "data-theme" in html

    # Verify self-healing & issue-alerting workflow enhancements
    assert wf["permissions"]["contents"] == "write"
    assert wf["permissions"]["issues"] == "write"
    assert "numerai_fallback.py --check-needed" in step_runs
    assert "requirements-numerai-fallback.txt" in step_runs
    assert "issue_alerter.py --dashboard docs/data/dashboard.json" in step_runs
    controller_step = next(s for s in job["steps"] if "python controller.py" in str(s.get("run", "")))
    assert "NUMERAI_PUBLIC_ID" in controller_step["env"]
    assert "NUMERAI_SECRET_KEY" in controller_step["env"]


def test_compressed_model_artifact_and_fallback_csv_validation() -> None:
    assert DEFAULT_MODEL_XZ_PATH.exists()
    assert DEFAULT_MODEL_META_PATH.exists()
    assert DEFAULT_MODEL_XZ_PATH.stat().st_size < 1_000_000  # < 1 MB lightweight repo footprint

    text = load_compressed_booster_text(DEFAULT_MODEL_XZ_PATH)
    assert text.startswith("tree\n")
    assert "Tree=0" in text
    assert "\r\n" not in text

    meta = json.loads(DEFAULT_MODEL_META_PATH.read_text(encoding="utf-8"))
    assert len(meta["feature_cols"]) == 351
    assert meta["neutralize_proportion"] == pytest.approx(0.5)

    csv_bytes, stats = format_and_validate_submission_csv(
        ["000100 KR", "AAPL US"],
        [0.25, 0.75],
    )
    assert csv_bytes.decode("utf-8").splitlines()[0] == "numerai_ticker,signal"
    assert stats["n_rows"] == 2
    assert 0.0 < stats["pred_min"] < stats["pred_max"] < 1.0

    with pytest.raises(ValueError, match="Duplicate"):
        format_and_validate_submission_csv(["AAPL US", "AAPL US"], [0.4, 0.6])
    with pytest.raises(ValueError, match="strict \\(0, 1\\)"):
        format_and_validate_submission_csv(["AAPL US"], [1.0])


def test_numerai_fallback_preflight_and_upload_flow(tmp_path: Path) -> None:
    def mock_behind_api(url: str, **kwargs):
        q = (kwargs.get("payload") or {}).get("query", "")
        if "dataset(" in q:
            return 200, {"data": {"dataset": "https://s3.example.com/v6.0/live.parquet"}}
        if "submission_upload_auth" in q:
            assert kwargs["headers"]["Authorization"] == "Token pub_id$sec_key"
            return 200, {
                "data": {
                    "submission_upload_auth": {
                        "filename": "remote_fallback.csv",
                        "url": "https://s3.example.com/upload/put",
                    }
                }
            }
        if "create_submission" in q:
            assert kwargs["headers"]["Authorization"] == "Token pub_id$sec_key"
            return 200, {"data": {"create_submission": {"id": "sub-uuid-9999"}}}
        return 200, {
            "data": {
                "rounds": [{"number": 1409}],
                "submissionScores": [],
                "v2RoundModelPerformances": [{"roundNumber": 1407, "atRisk": "0", "submissionScores": []}],
            }
        }

    # Preflight without secrets -> False
    chk_no_sec = check_fallback_needed(env={}, requester=mock_behind_api)
    assert chk_no_sec["needs_fallback"] is False

    # Preflight with secrets while BEHIND -> True
    chk_behind = check_fallback_needed(
        env={"NUMERAI_PUBLIC_ID": "pub_id", "NUMERAI_SECRET_KEY": "sec_key"},
        requester=mock_behind_api,
    )
    assert chk_behind["needs_fallback"] is True
    assert chk_behind["current_round"] == 1409
    assert chk_behind["latest_submitted_round"] == 1407

    put_captured: Dict[str, Any] = {}

    def mock_download(url: str, dest: Path) -> Path:
        assert "live.parquet" in url
        dest.write_bytes(b"PAR1dummy")
        return dest

    def mock_predict(parquet_path: Path, **kwargs):
        assert parquet_path.exists()
        return ["TICK1 US", "TICK2 US"], [0.25, 0.75], {"n_rows": 2, "live_date": "2026-11-27"}

    def mock_put(url: str, data: bytes, **kwargs) -> int:
        put_captured["url"] = url
        put_captured["csv"] = data.decode("utf-8")
        return 200

    res = run_numerai_fallback_submission(
        model_id="71d8744e-2d6d-4522-9720-9c70d50e9e08",
        public_id="pub_id",
        secret_key="sec_key",
        current_round=1409,
        requester=mock_behind_api,
        downloader=mock_download,
        predictor=mock_predict,
        put_uploader=mock_put,
    )
    assert res["succeeded"] is True
    assert res["submission_id"] == "sub-uuid-9999"
    assert res["n_rows"] == 2
    assert put_captured["url"] == "https://s3.example.com/upload/put"
    assert put_captured["csv"].startswith("numerai_ticker,signal\nTICK1 US,")


def test_controller_self_healing_recovery_and_failure_escalation(tmp_path: Path) -> None:
    def mock_router(url: str, **kwargs):
        if "numer.ai" in url:
            q = (kwargs.get("payload") or {}).get("query", "")
            if "computePickles" in q:
                return 200, {
                    "data": {
                        "computePickles": [
                            {
                                "id": "4b52e9bc-a068-4541-8ed2-1e5772dddde",
                                "validationStatus": "FAILED",
                                "triggerStatus": "FAILED",
                            }
                        ]
                    }
                }
            return 200, {
                "data": {
                    "rounds": [{"number": 1409}],
                    "submissionScores": [],
                    "v2RoundModelPerformances": [{"roundNumber": 1407, "atRisk": "0", "submissionScores": []}],
                }
            }
        if "cleanparse" in url and url.endswith("/health"):
            return 200, {"status": "ok", "version": "1.0.0"}
        raise AssertionError(f"Unexpected URL: {url}")

    # 1. Successful self-healing recovery clears warning and marks Numerai healthy
    dash_ok = tmp_path / "dash_ok.json"
    ev_ok = run_meta_controller(
        products_path=ROOT / "products.json",
        state_path=tmp_path / "state_ok.json",
        report_path=tmp_path / "report_ok.md",
        dashboard_path=dash_ok,
        env={"NUMERAI_PUBLIC_ID": "pub_1", "NUMERAI_SECRET_KEY": "sec_1"},
        requester=mock_router,
        numerai_fallback_fn=lambda **kw: {
            "attempted": True,
            "succeeded": True,
            "submission_id": "sub-healed-1409",
            "round_number": kw["current_round"],
            "n_rows": 7030,
            "error": None,
        },
    )
    num_ch = next(c for c in ev_ok.channels if c.channel_id == "numerai_v6")
    assert num_ch.health == "healthy"
    assert num_ch.state == "ACTIVE"
    assert num_ch.details["submitted_current_round"] is True
    assert num_ch.details["latest_submitted_round"] == 1409
    assert num_ch.details["self_healing"]["status"] == "recovered"
    assert num_ch.details["latest_cloud_upload"]["validationStatus"] == "FAILED"
    assert "SELF-HEALED" in num_ch.summary
    assert extract_persistent_errors(json.loads(dash_ok.read_text(encoding="utf-8"))) == []

    # 2. Failed self-healing escalates to severity="error" for GitHub Issue alerting
    dash_fail = tmp_path / "dash_fail.json"
    run_meta_controller(
        products_path=ROOT / "products.json",
        state_path=tmp_path / "state_fail.json",
        report_path=tmp_path / "report_fail.md",
        dashboard_path=dash_fail,
        env={"NUMERAI_PUBLIC_ID": "pub_1", "NUMERAI_SECRET_KEY": "sec_1"},
        requester=mock_router,
        numerai_fallback_fn=lambda **kw: (_ for _ in ()).throw(RuntimeError("S3 403 Forbidden")),
    )
    persistent = extract_persistent_errors(json.loads(dash_fail.read_text(encoding="utf-8")))
    assert len(persistent) == 1
    assert persistent[0]["severity"] == "error"
    assert persistent[0]["source"] == "self_healing"
    assert "S3 403 Forbidden" in persistent[0]["message"]


def test_issue_alerter_create_deduplicate_and_autoclose() -> None:
    dashboard_with_errors = {
        "generated_at_utc": "2026-12-01T12:00:00+00:00",
        "global": {"state": "ACTIVE"},
        "channels": [{"id": "cleanparse_api", "metrics": {}}],
        "errors": [
            {
                "channel_id": "numerai_v6",
                "channel_name": "Numerai",
                "severity": "warning",
                "source": "graphql",
                "message": "Warning only (should not open issue)",
                "resolved": False,
            },
            {
                "channel_id": "cleanparse_api",
                "channel_name": "1호기: CleanParse A2A API",
                "severity": "critical",
                "source": "http",
                "status_code": 502,
                "message": "/health unreachable: HTTP 502",
                "resolved": False,
            },
            {
                "channel_id": "gumroad_template_pack",
                "channel_name": "Gumroad",
                "severity": "critical",
                "source": "http",
                "status_code": 500,
                "message": "Already resolved error",
                "resolved": True,
            },
        ],
    }

    persistent = extract_persistent_errors(dashboard_with_errors)
    assert len(persistent) == 1
    assert persistent[0]["channel_id"] == "cleanparse_api"

    stored_issues: list[Dict[str, Any]] = []
    api_calls: list[tuple[str, str]] = []

    def mock_github_api(url: str, *, method: str = "GET", token: str, payload=None, **kwargs):
        api_calls.append((method, url))
        if method == "GET" and "/issues?" in url:
            return 200, [i for i in stored_issues if i["state"] == "open"]
        if method == "POST" and url.endswith("/labels"):
            return 201, {"name": ALERT_LABEL}
        if method == "POST" and url.endswith("/issues"):
            issue = {
                "number": len(stored_issues) + 1,
                "title": payload["title"],
                "body": payload["body"],
                "labels": payload["labels"],
                "state": "open",
                "html_url": f"https://github.com/ZhannaBee/repo/issues/{len(stored_issues) + 1}",
            }
            stored_issues.append(issue)
            return 201, issue
        if method == "POST" and "/comments" in url:
            return 201, {"id": 1}
        if method == "PATCH" and "/issues/" in url:
            num = int(url.rstrip("/").split("/")[-1])
            for i in stored_issues:
                if i["number"] == num:
                    i["state"] = payload["state"]
            return 200, {"number": num, "state": payload["state"]}
        raise AssertionError(f"Unexpected GitHub API call: {method} {url}")

    # 1. First run creates ONE issue
    r1 = sync_persistent_error_issues(
        dashboard_with_errors,
        repo="ZhannaBee/self-sustaining-meta-controller",
        token="ghs_test",
        run_url="https://github.com/ZhannaBee/self-sustaining-meta-controller/actions/runs/1",
        api_fn=mock_github_api,
    )
    assert r1["action"] == "created_issue"
    assert r1["issue_number"] == 1
    assert len(stored_issues) == 1

    # 2. Second run with same error skips duplicate!
    r2 = sync_persistent_error_issues(
        dashboard_with_errors,
        repo="ZhannaBee/self-sustaining-meta-controller",
        token="ghs_test",
        api_fn=mock_github_api,
    )
    assert r2["action"] == "skipped_duplicate"
    assert r2["reason"] == "exact_fingerprint_open"
    assert len(stored_issues) == 1

    # 3. Third run with different error message on SAME channel also skips creating duplicate!
    dash_changed_msg = json.loads(json.dumps(dashboard_with_errors))
    dash_changed_msg["errors"][1]["message"] = "/health unreachable: TimeoutError"
    assert compute_incident_fingerprint(extract_persistent_errors(dash_changed_msg)) != r1["fingerprint"]
    r3 = sync_persistent_error_issues(
        dash_changed_msg,
        repo="ZhannaBee/self-sustaining-meta-controller",
        token="ghs_test",
        api_fn=mock_github_api,
    )
    assert r3["action"] == "skipped_duplicate"
    assert r3["reason"] == "same_channels_open"
    assert len(stored_issues) == 1

    # 4. Fourth run after recovery auto-closes the open issue!
    dash_recovered = {
        "generated_at_utc": "2026-12-01T18:00:00+00:00",
        "global": {"state": "ACTIVE"},
        "channels": [],
        "errors": [],
    }
    r4 = sync_persistent_error_issues(
        dash_recovered,
        repo="ZhannaBee/self-sustaining-meta-controller",
        token="ghs_test",
        api_fn=mock_github_api,
    )
    assert r4["action"] == "closed_recovered"
    assert r4["closed_issues"] == [1]
    assert stored_issues[0]["state"] == "closed"

