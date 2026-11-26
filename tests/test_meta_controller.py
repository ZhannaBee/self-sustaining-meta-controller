"""Comprehensive pytest suite for Stage 4 Meta-Controller (ROI math, fault tolerance, circuit breakers, workflow YAML)."""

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
    collect_stage1,
    collect_stage2_numerai,
    collect_stage3_micro_api,
)
from report_generator import render_markdown_report, save_outputs
from roi_engine import assign_channel_state, compute_global_state, evaluate_portfolio


def _make_tel(
    channel_id: str,
    health: str = "healthy",
    marginal_cost: float = 0.0,
    cum_rev: float = 0.0,
    proj_rev: float = 0.0,
    details: Dict[str, Any] | None = None,
    error: str | None = None,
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
    )


def test_global_circuit_breaker_transitions() -> None:
    # 1. Healthy reserve >= 30 days runway -> ACTIVE
    assert compute_global_state(effective_reserve_usd=20.0, runway_days=30.0, monthly_coverage_pct=0.0) == "ACTIVE"

    # 2. Reserve drops into 10-30d runway -> CONSERVE
    assert compute_global_state(effective_reserve_usd=12.0, runway_days=18.0, monthly_coverage_pct=25.0) == "CONSERVE"

    # 3. Reserve drops below 10d runway or <= $0 -> HIBERNATE
    assert compute_global_state(effective_reserve_usd=5.0, runway_days=7.5, monthly_coverage_pct=10.0) == "HIBERNATE"
    assert compute_global_state(effective_reserve_usd=0.0, runway_days=0.0, monthly_coverage_pct=0.0) == "HIBERNATE"

    # 4. Self-sustaining (>= 100% monthly target coverage) stays ACTIVE even with thin reserve!
    assert compute_global_state(effective_reserve_usd=4.0, runway_days=6.0, monthly_coverage_pct=105.0) == "ACTIVE"


def test_per_channel_state_assignments_under_all_modes() -> None:
    paid_s1 = _make_tel("stage1_bounty_watcher", health="healthy", marginal_cost=0.65)
    zero_s2 = _make_tel("stage2_numerai_cloud", health="healthy", marginal_cost=0.0)
    degraded_s3 = _make_tel("stage3_micro_api", health="degraded", marginal_cost=0.0)
    down_s3 = _make_tel("stage3_micro_api", health="down", marginal_cost=0.0, error="TimeoutError")

    # Under ACTIVE
    assert assign_channel_state("ACTIVE", paid_s1)[0] == "ACTIVE"
    assert assign_channel_state("ACTIVE", zero_s2)[0] == "ACTIVE"
    assert assign_channel_state("ACTIVE", degraded_s3)[0] == "CONSERVE"
    assert assign_channel_state("ACTIVE", down_s3)[0] == "HIBERNATE"

    # Under CONSERVE: zero-cost healthy channel stays ACTIVE; token-spending Stage 1 throttles to CONSERVE
    assert assign_channel_state("CONSERVE", paid_s1)[0] == "CONSERVE"
    assert assign_channel_state("CONSERVE", zero_s2)[0] == "ACTIVE"
    assert assign_channel_state("CONSERVE", degraded_s3)[0] == "CONSERVE"

    # Under HIBERNATE: paid Stage 1 halts completely (HIBERNATE); zero-cost healthy cloud holds passively (CONSERVE)
    assert assign_channel_state("HIBERNATE", paid_s1)[0] == "HIBERNATE"
    assert assign_channel_state("HIBERNATE", zero_s2)[0] == "CONSERVE"
    assert assign_channel_state("HIBERNATE", down_s3)[0] == "HIBERNATE"


def test_stage1_collector_reads_budget_and_handles_missing_or_corrupt(tmp_path: Path) -> None:
    budget_file = tmp_path / "budget_state.json"
    budget_file.write_text(
        json.dumps(
            {
                "reserve_usd": 15.0,
                "earned_usd": 5.0,
                "spent_today_usd": 0.5,
                "spent_total_usd": 10.0,
                "daily_hard_cap_usd": 2.0,
                "monthly_sub_target_usd": 20.0,
            }
        ),
        encoding="utf-8",
    )
    t_ok = collect_stage1(budget_file=budget_file)
    assert t_ok.health == "healthy"
    assert t_ok.cumulative_revenue_usd == 5.0
    assert t_ok.details["reserve_usd"] == 15.0

    # Missing file -> graceful degraded standby
    t_missing = collect_stage1(budget_file=tmp_path / "missing.json")
    assert t_missing.health == "degraded"
    assert t_missing.details["budget_file_found"] is False

    # Corrupt JSON -> graceful degraded with error
    bad = tmp_path / "bad.json"
    bad.write_text("{not-json", encoding="utf-8")
    t_bad = collect_stage1(budget_file=bad)
    assert t_bad.health == "degraded"
    assert t_bad.error is not None


def test_stage2_numerai_collector_success_and_outage() -> None:
    def mock_ok(url: str, **kwargs):
        return 200, {
            "data": {
                "rounds": [{"number": 1407}],
                "submissionScores": [
                    {"roundNumber": 1407, "displayName": "neutral_corr", "value": 0.0312, "resolved": False}
                ],
                "v2RoundModelPerformances": [
                    {
                        "roundNumber": 1407,
                        "roundResolved": False,
                        "atRisk": "2.5",
                        "submissionScores": [
                            {"displayName": "neutral_corr", "value": 0.0312, "payoutPending": 0.2, "payoutSettled": 0.5}
                        ],
                    }
                ],
            }
        }

    t_ok = collect_stage2_numerai("71d8744e-2d6d-4522-9720-9c70d50e9e08", nmr_usd_price=20.0, requester=mock_ok)
    assert t_ok.health == "healthy"
    assert t_ok.details["current_round"] == 1407
    assert t_ok.details["submitted_current_round"] is True
    assert t_ok.details["latest_scores"]["neutral_corr"] == pytest.approx(0.0312)
    assert t_ok.cumulative_revenue_usd == pytest.approx(10.0)  # 0.5 NMR * $20

    def mock_timeout(url: str, **kwargs):
        raise TimeoutError("Numerai GraphQL timed out")

    t_down = collect_stage2_numerai("71d8744e-2d6d-4522-9720-9c70d50e9e08", requester=mock_timeout)
    assert t_down.health == "down"
    assert "timed out" in (t_down.error or "").lower()


def test_stage3_cold_start_retry_recovery_and_total_timeout() -> None:
    # Case A: Render free tier sleeping on attempt 1 (TimeoutError), wakes up on attempt 2 + admin revenue works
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
                    "avg_duration_ms": 42.5,
                },
            }
        raise AssertionError(f"Unexpected URL: {url}")

    t_wake = collect_stage3_micro_api(
        "https://cleanparse-a2a-api.onrender.com",
        admin_secret="sec-123",
        max_retries=2,
        retry_delay_sec=0.0,
        requester=mock_cold_start,
        sleep_fn=lambda _: None,
    )
    assert calls["health"] == 2
    assert calls["rev"] == 1
    assert t_wake.health == "degraded"  # degraded flag because cold-start retry was required
    assert t_wake.details["cold_start_recovered"] is True
    assert t_wake.cumulative_revenue_usd == pytest.approx(3.0)

    # Case B: Complete server outage across all retries -> health="down"
    def mock_always_down(url: str, **kwargs):
        raise urllib.error.URLError("Connection refused")

    t_down = collect_stage3_micro_api(
        "https://cleanparse-a2a-api.onrender.com",
        max_retries=2,
        retry_delay_sec=0.0,
        requester=mock_always_down,
        sleep_fn=lambda _: None,
    )
    assert t_down.health == "down"
    assert t_down.details["attempts"] == 3
    assert t_down.error is not None


def test_portfolio_evaluation_report_and_state_persistence(tmp_path: Path) -> None:
    # Simulate a portfolio where Stage 1 has $10 reserve (15d runway -> CONSERVE),
    # Stage 2 Numerai is healthy ($0 cost), Stage 3 earned $12/mo -> total reserve $22 -> runway 33d -> ACTIVE!
    c1 = _make_tel(
        "stage1_bounty_watcher",
        health="healthy",
        marginal_cost=0.65,
        cum_rev=0.0,
        proj_rev=0.0,
        details={"budget_file_found": True, "reserve_usd": 10.0, "earned_usd": 0.0, "spent_total_usd": 10.0},
    )
    c2 = _make_tel("stage2_numerai_cloud", health="healthy", marginal_cost=0.0, cum_rev=10.0, proj_rev=10.0)
    c3 = _make_tel("stage3_micro_api", health="healthy", marginal_cost=0.0, cum_rev=12.0, proj_rev=12.0)

    ev = evaluate_portfolio(
        [c1, c2, c3],
        monthly_sub_target_usd=20.0,
        now_utc=dt.datetime(2026, 11, 27, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert ev.cumulative_revenue_usd == pytest.approx(22.0)
    assert ev.effective_reserve_usd == pytest.approx(32.0)
    assert ev.monthly_coverage_pct == pytest.approx(110.0)
    assert ev.self_sustaining is True
    assert ev.global_state == "ACTIVE"
    assert all(ch.state == "ACTIVE" for ch in ev.channels)

    state_path = tmp_path / "meta_state.json"
    report_path = tmp_path / "artifacts" / "SELF_SUSTAIN_REPORT.md"

    payload1 = save_outputs(ev, state_path=state_path, report_path=report_path)
    payload2 = save_outputs(ev, state_path=state_path, report_path=report_path)
    assert len(payload1["history"]) == 1
    assert len(payload2["history"]) == 2

    md = report_path.read_text(encoding="utf-8")
    assert "Autonomous Agent Self-Sustainability Report" in md
    assert "110.00%" in md
    assert "ACTIVE" in md


def test_github_actions_workflow_yaml_validity() -> None:
    wf_path = ROOT / ".github" / "workflows" / "meta_daily_check.yml"
    assert wf_path.exists()
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))

    # PyYAML parses bare `on` key as boolean True in YAML 1.1
    triggers = wf.get("on") or wf.get(True)
    assert triggers is not None
    assert "schedule" in triggers and triggers["schedule"][0]["cron"] == "0 0 * * *"
    assert "workflow_dispatch" in triggers

    job = wf["jobs"]["meta-daily-check"]
    step_runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "python controller.py" in step_runs
    assert any("upload-artifact" in str(s.get("uses", "")) for s in job["steps"])
