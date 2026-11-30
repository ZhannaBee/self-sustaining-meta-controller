"""ROI-based self-sustainability decision engine & circuit breaker (ACTIVE / CONSERVE / HIBERNATE)."""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any, Dict, List, Optional

from collectors import ChannelTelemetry


@dataclasses.dataclass
class ChannelDecision:
    channel_id: str
    name: str
    health: str
    state: str  # "ACTIVE" | "CONSERVE" | "HIBERNATE" | "UNCONFIGURED"
    marginal_cost_usd: float
    cumulative_revenue_usd: float
    projected_monthly_revenue_usd: float
    latency_ms: float
    action: str
    summary: str
    details: Dict[str, Any]
    error: Optional[str] = None
    errors: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    category: str = "Product"
    connector: str = "custom"
    url: Optional[str] = None


@dataclasses.dataclass
class MetaEvaluation:
    timestamp_utc: str
    global_state: str  # "ACTIVE" | "CONSERVE" | "HIBERNATE"
    self_sustaining: bool
    monthly_sub_target_usd: float
    daily_burn_usd: float
    starting_reserve_usd: float
    cumulative_revenue_usd: float
    cumulative_spend_usd: float
    effective_reserve_usd: float
    projected_monthly_revenue_usd: float
    monthly_coverage_pct: float
    runway_days: float
    channels: List[ChannelDecision]
    recommended_actions: List[str]
    errors: List[Dict[str, Any]] = dataclasses.field(default_factory=list)


def compute_global_state(
    *,
    effective_reserve_usd: float,
    runway_days: float,
    monthly_coverage_pct: float,
) -> str:
    """Circuit breaker state machine for overall portfolio survival."""
    if monthly_coverage_pct >= 100.0:
        return "ACTIVE"
    if effective_reserve_usd <= 0.0 or runway_days < 10.0:
        return "HIBERNATE"
    if runway_days < 30.0:
        return "CONSERVE"
    return "ACTIVE"


def assign_channel_state(global_state: str, telemetry: ChannelTelemetry) -> tuple[str, str]:
    """Determine per-channel state (ACTIVE / CONSERVE / HIBERNATE / UNCONFIGURED) and next action."""
    if telemetry.health == "unconfigured":
        missing = telemetry.details.get("missing_env") or []
        hint = f" ({', '.join(missing)})" if missing else ""
        return (
            "UNCONFIGURED",
            f"Awaiting API credentials{hint} — add secrets in GitHub Actions or environment to activate live telemetry.",
        )

    is_zero_cost = telemetry.marginal_cost_usd <= 0.0

    if telemetry.health == "down":
        return (
            "HIBERNATE",
            f"Channel unreachable/down ({telemetry.error or 'health check failed'}). Investigate and restore endpoint before resuming.",
        )

    if global_state == "HIBERNATE":
        if is_zero_cost:
            return (
                "CONSERVE",
                "Global HIBERNATE active — hold zero-cost passive cloud operation only; freeze paid upgrades or refactors.",
            )
        return (
            "HIBERNATE",
            "Global HIBERNATE active — halt LLM-spending tasks immediately until reserve >= 10d runway or revenue arrives.",
        )

    if global_state == "CONSERVE":
        if telemetry.health == "degraded":
            return (
                "CONSERVE",
                "Operating in CONSERVE with degraded telemetry (e.g. cold-start/partial errors); monitor next cycle.",
            )
        if is_zero_cost:
            return (
                "ACTIVE",
                "Keep active at $0 marginal cost to grow recurring revenue while global budget is in CONSERVE.",
            )
        return (
            "CONSERVE",
            "Throttle to lightweight watcher-only / low-cost model tier until runway >= 30 days.",
        )

    # Global ACTIVE
    if telemetry.health == "degraded":
        return (
            "CONSERVE",
            "Degraded telemetry detected — keep running passively and review recent error logs or latency.",
        )
    return (
        "ACTIVE",
        "Healthy and within ROI/runway guardrails — continue automated execution.",
    )


def evaluate_portfolio(
    channels: List[ChannelTelemetry],
    *,
    monthly_sub_target_usd: float = 20.0,
    fallback_reserve_usd: float = 20.0,
    previous_state: Optional[Dict[str, Any]] = None,
    now_utc: Optional[dt.datetime] = None,
) -> MetaEvaluation:
    """Aggregate multi-product telemetry into a unified ROI, health, and error evaluation."""
    now = now_utc or dt.datetime.now(dt.timezone.utc)

    stage1 = next((c for c in channels if c.channel_id == "stage1_bounty_watcher"), None)
    if stage1 and stage1.details.get("budget_file_found"):
        base_reserve = float(stage1.details.get("reserve_usd", fallback_reserve_usd))
        spent_total = float(stage1.details.get("spent_total_usd", 0.0))
        stage1_earned = float(stage1.details.get("earned_usd", 0.0))
        non_s1_revenue = sum(
            c.cumulative_revenue_usd for c in channels if c.channel_id != "stage1_bounty_watcher"
        )
        cumulative_revenue = round(stage1_earned + non_s1_revenue, 6)
        effective_reserve = round(max(0.0, base_reserve + non_s1_revenue), 6)
        starting_reserve = round(base_reserve + spent_total - stage1_earned, 6)
    else:
        prev = previous_state or {}
        starting_reserve = float(prev.get("starting_reserve_usd", fallback_reserve_usd))
        spent_total = float(prev.get("cumulative_spend_usd", 0.0))
        cumulative_revenue = round(sum(c.cumulative_revenue_usd for c in channels), 6)
        effective_reserve = round(max(0.0, starting_reserve + cumulative_revenue - spent_total), 6)

    projected_monthly_rev = round(sum(c.projected_monthly_revenue_usd for c in channels), 6)
    daily_burn = max(monthly_sub_target_usd / 30.0, 0.01)
    runway_days = round(effective_reserve / daily_burn, 2)
    monthly_coverage_pct = round(
        (projected_monthly_rev / monthly_sub_target_usd) * 100.0
        if monthly_sub_target_usd > 0
        else 100.0,
        2,
    )
    self_sustaining = monthly_coverage_pct >= 100.0

    global_state = compute_global_state(
        effective_reserve_usd=effective_reserve,
        runway_days=runway_days,
        monthly_coverage_pct=monthly_coverage_pct,
    )

    decisions: List[ChannelDecision] = []
    actions: List[str] = []
    aggregated_errors: List[Dict[str, Any]] = []

    for tel in channels:
        ch_state, action = assign_channel_state(global_state, tel)
        tel_errors = list(tel.errors or [])
        if not tel_errors and tel.error and tel.health in ("down", "degraded"):
            tel_errors.append(
                {
                    "timestamp_utc": now.isoformat(),
                    "channel_id": tel.channel_id,
                    "channel_name": tel.name,
                    "severity": "critical" if tel.health == "down" else "warning",
                    "source": "exception",
                    "status_code": None,
                    "message": str(tel.error),
                    "resolved": False,
                }
            )
        aggregated_errors.extend(tel_errors)

        decisions.append(
            ChannelDecision(
                channel_id=tel.channel_id,
                name=tel.name,
                health=tel.health,
                state=ch_state,
                marginal_cost_usd=tel.marginal_cost_usd,
                cumulative_revenue_usd=tel.cumulative_revenue_usd,
                projected_monthly_revenue_usd=tel.projected_monthly_revenue_usd,
                latency_ms=tel.latency_ms,
                action=action,
                summary=tel.summary,
                details=tel.details,
                error=tel.error,
                errors=tel_errors,
                category=tel.category,
                connector=tel.connector,
                url=tel.url,
            )
        )
        if ch_state != "ACTIVE" or tel.error:
            actions.append(f"[{tel.name} -> {ch_state}] {action}")

    if not self_sustaining:
        gap = max(0.0, monthly_sub_target_usd - projected_monthly_rev)
        actions.append(
            f"[Self-Sustain Gap] Need +${gap:.2f}/mo more recurring revenue to reach 100% coverage of ${monthly_sub_target_usd:.2f}/mo target."
        )
    else:
        actions.append(
            f"[Self-Sustaining Achieved] Projected monthly revenue (${projected_monthly_rev:.2f}) covers {monthly_coverage_pct:.1f}% of ${monthly_sub_target_usd:.2f}/mo target."
        )

    return MetaEvaluation(
        timestamp_utc=now.isoformat(),
        global_state=global_state,
        self_sustaining=self_sustaining,
        monthly_sub_target_usd=round(monthly_sub_target_usd, 2),
        daily_burn_usd=round(daily_burn, 4),
        starting_reserve_usd=round(starting_reserve, 4),
        cumulative_revenue_usd=cumulative_revenue,
        cumulative_spend_usd=round(spent_total, 4),
        effective_reserve_usd=effective_reserve,
        projected_monthly_revenue_usd=projected_monthly_rev,
        monthly_coverage_pct=monthly_coverage_pct,
        runway_days=runway_days,
        channels=decisions,
        recommended_actions=actions,
        errors=aggregated_errors,
    )
