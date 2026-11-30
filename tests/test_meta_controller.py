"""Comprehensive pytest suite for Unified Portfolio Revenue & Error Control Dashboard.

Covers:
  - Global & per-channel circuit breaker transitions (including unconfigured)
  - All 4 built-in connectors: Numerai, CleanParse API, Apify Actor, Gumroad
  - Unconfigured safe fallback (no false-alarm errors when API keys are omitted)
  - Error collection & resolution lifecycle (HTTP, exceptions, failed Apify runs)
  - Zero-code plugin extensibility via products.json (adding a 5th product)
  - Dashboard JSON schema, 90-day daily revenue history cap, docs/index.html, and 6h workflow YAML
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import urllib.error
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
    load_products_config,
)
from controller import run_meta_controller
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
    """Adding a 5th product solely to products.json collects & exports without code changes."""
    base_cfg = load_products_config(ROOT / "products.json")
    assert len(base_cfg["products"]) == 4

    # Append a brand-new 5th product using the generic http_json connector
    base_cfg["products"].append(
        {
            "id": "product_5_webhook_saas",
            "name": "4호기: Webhook Relay SaaS",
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

    assert len(ev.channels) == 5
    dash = json.loads(dash_path.read_text(encoding="utf-8"))
    ids = [c["id"] for c in dash["channels"]]
    assert ids == [
        "numerai_v6",
        "cleanparse_api",
        "apify_saas_monitor",
        "gumroad_template_pack",
        "product_5_webhook_saas",
    ]
    assert dash["global"]["total_cumulative_revenue_usd"] == pytest.approx(14.5)
    assert dash["global"]["goal_progress_pct"] == pytest.approx(72.5)
    assert dash["global"]["unconfigured_channels"] == 2  # Apify + Gumroad safely unconfigured
    assert dash["global"]["unresolved_error_count"] == 0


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
