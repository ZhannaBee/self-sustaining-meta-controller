"""Report, state, and unified web dashboard JSON writers.

Exports:
  - artifacts/SELF_SUSTAIN_REPORT.md
  - meta_state.json
  - docs/data/dashboard.json (90-day daily revenue history + structured errors[])
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from roi_engine import MetaEvaluation

STATE_BADGE = {
    "ACTIVE": "🟢 ACTIVE",
    "CONSERVE": "🟡 CONSERVE",
    "HIBERNATE": "🔴 HIBERNATE",
    "UNCONFIGURED": "⚪ UNCONFIGURED",
}

HEALTH_BADGE = {
    "healthy": "✅ healthy",
    "degraded": "⚠️ degraded",
    "down": "❌ down",
    "unconfigured": "⚙️ unconfigured",
}


def render_markdown_report(evaluation: MetaEvaluation) -> str:
    """Render an executive Markdown status report for local reading & GitHub Actions Summary."""
    g_badge = STATE_BADGE.get(evaluation.global_state, evaluation.global_state)
    sustain_str = "YES (Self-Sustaining)" if evaluation.self_sustaining else "NO (Accumulating)"
    unresolved = sum(1 for e in evaluation.errors if not e.get("resolved", False))

    lines: List[str] = [
        "# Autonomous Portfolio Revenue & Error Control Report",
        "",
        f"- **Generated (UTC):** `{evaluation.timestamp_utc}`",
        f"- **Global Circuit Breaker:** **{g_badge}**",
        f"- **Self-Sustaining Status:** `{sustain_str}`",
        f"- **Active Unresolved Errors:** `{unresolved}`",
        "",
        "## 1. Financial Runway & Monthly Goal ($20) KPIs",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Monthly Subscription Target | `${evaluation.monthly_sub_target_usd:.2f} / mo` |",
        f"| Daily Burn Rate | `${evaluation.daily_burn_usd:.4f} / day` |",
        f"| Cumulative Revenue (All Channels) | `${evaluation.cumulative_revenue_usd:.4f}` |",
        f"| Effective Reserve | `${evaluation.effective_reserve_usd:.2f}` |",
        f"| Estimated Runway | **`{evaluation.runway_days:.1f} days`** |",
        f"| Monthly Target Coverage | **`{evaluation.monthly_coverage_pct:.2f}%`** |",
        "",
        "## 2. Multi-Channel Product Matrix",
        "",
        "| Channel | Category | Health | State | Cumul. Revenue | Latency | Telemetry Summary |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
    ]

    for ch in evaluation.channels:
        h_b = HEALTH_BADGE.get(ch.health, ch.health)
        s_b = STATE_BADGE.get(ch.state, ch.state)
        safe_summary = ch.summary.replace("|", r"\|")
        lines.append(
            f"| **{ch.name}** | `{ch.category}` | {h_b} | **{s_b}** | "
            f"`${ch.cumulative_revenue_usd:.4f}` | `{ch.latency_ms:.0f} ms` | {safe_summary} |"
        )

    if evaluation.errors:
        lines.extend(["", "## 3. Active Error Log", ""])
        for err in evaluation.errors:
            sev = str(err.get("severity", "warning")).upper()
            lines.append(
                f"- **[{sev}]** `{err.get('channel_name')}` ({err.get('source')}): {err.get('message')}"
            )

    lines.extend(["", "## 4. Recommended Actions", ""])
    for act in evaluation.recommended_actions:
        lines.append(f"- {act}")

    lines.append("")
    return "\n".join(lines)


def _merge_daily_revenue_history(
    previous_history: List[Dict[str, Any]],
    evaluation: MetaEvaluation,
    *,
    max_days: int = 90,
) -> List[Dict[str, Any]]:
    """Upsert today's UTC date entry into the rolling 90-day per-channel revenue series."""
    day_key = evaluation.timestamp_utc[:10]
    by_date: Dict[str, Dict[str, Any]] = {}

    for row in previous_history:
        if isinstance(row, dict) and isinstance(row.get("date"), str):
            by_date[row["date"]] = {
                "date": row["date"],
                "total_usd": round(float(row.get("total_usd", 0.0)), 4),
                "by_channel": {
                    str(k): round(float(v), 4)
                    for k, v in (row.get("by_channel") or {}).items()
                },
            }

    by_date[day_key] = {
        "date": day_key,
        "total_usd": round(float(evaluation.cumulative_revenue_usd), 4),
        "by_channel": {
            ch.channel_id: round(float(ch.cumulative_revenue_usd), 4)
            for ch in evaluation.channels
        },
    }

    sorted_dates = sorted(by_date.keys())[-max_days:]
    return [by_date[d] for d in sorted_dates]


def _merge_error_log(
    previous_errors: List[Dict[str, Any]],
    current_errors: List[Dict[str, Any]],
    *,
    max_errors: int = 100,
) -> List[Dict[str, Any]]:
    """Keep active errors unresolved at top; transition cleared historical errors to resolved."""
    active_keys = {
        (str(e.get("channel_id", "")), str(e.get("message", ""))) for e in current_errors
    }
    merged: List[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for err in current_errors:
        key = (str(err.get("channel_id", "")), str(err.get("message", "")))
        if key in seen:
            continue
        seen.add(key)
        item = dict(err)
        item["resolved"] = False
        merged.append(item)

    for prev in previous_errors:
        if not isinstance(prev, dict):
            continue
        key = (str(prev.get("channel_id", "")), str(prev.get("message", "")))
        if key in seen:
            continue
        seen.add(key)
        item = dict(prev)
        if key not in active_keys:
            item["resolved"] = True
        merged.append(item)

    return merged[:max_errors]


def build_dashboard_payload(
    evaluation: MetaEvaluation,
    *,
    previous_dashboard: Optional[Dict[str, Any]] = None,
    max_history_days: int = 90,
    max_errors: int = 100,
) -> Dict[str, Any]:
    """Build the unified docs/data/dashboard.json payload consumed by docs/index.html."""
    prev = previous_dashboard or {}
    prev_daily = prev.get("daily_revenue_history") if isinstance(prev.get("daily_revenue_history"), list) else []
    prev_errors = prev.get("errors") if isinstance(prev.get("errors"), list) else []

    daily_history = _merge_daily_revenue_history(
        prev_daily,
        evaluation,
        max_days=max_history_days,
    )
    merged_errors = _merge_error_log(
        prev_errors,
        evaluation.errors,
        max_errors=max_errors,
    )
    unresolved_count = sum(1 for e in merged_errors if not e.get("resolved", False))

    healthy_count = sum(1 for ch in evaluation.channels if ch.health == "healthy")
    degraded_count = sum(1 for ch in evaluation.channels if ch.health == "degraded")
    down_count = sum(1 for ch in evaluation.channels if ch.health == "down")
    unconfigured_count = sum(1 for ch in evaluation.channels if ch.health == "unconfigured")

    goal_pct = round(
        (evaluation.cumulative_revenue_usd / evaluation.monthly_sub_target_usd) * 100.0
        if evaluation.monthly_sub_target_usd > 0
        else 100.0,
        2,
    )

    channels_out: List[Dict[str, Any]] = []
    for ch in evaluation.channels:
        channels_out.append(
            {
                "id": ch.channel_id,
                "name": ch.name,
                "category": ch.category,
                "connector": ch.connector,
                "url": ch.url,
                "health": ch.health,
                "state": ch.state,
                "marginal_cost_usd": ch.marginal_cost_usd,
                "cumulative_revenue_usd": round(ch.cumulative_revenue_usd, 4),
                "projected_monthly_revenue_usd": round(ch.projected_monthly_revenue_usd, 4),
                "latency_ms": ch.latency_ms,
                "summary": ch.summary,
                "action": ch.action,
                "metrics": ch.details,
                "error": ch.error,
            }
        )

    return {
        "schema_version": "2.0",
        "generated_at_utc": evaluation.timestamp_utc,
        "global": {
            "state": evaluation.global_state,
            "self_sustaining": evaluation.self_sustaining,
            "monthly_goal_usd": evaluation.monthly_sub_target_usd,
            "total_cumulative_revenue_usd": round(evaluation.cumulative_revenue_usd, 4),
            "projected_monthly_revenue_usd": round(evaluation.projected_monthly_revenue_usd, 4),
            "goal_progress_pct": goal_pct,
            "monthly_coverage_pct": evaluation.monthly_coverage_pct,
            "effective_reserve_usd": round(evaluation.effective_reserve_usd, 4),
            "runway_days": evaluation.runway_days,
            "total_channels": len(evaluation.channels),
            "healthy_channels": healthy_count,
            "degraded_channels": degraded_count,
            "down_channels": down_count,
            "unconfigured_channels": unconfigured_count,
            "unresolved_error_count": unresolved_count,
        },
        "channels": channels_out,
        "daily_revenue_history": daily_history,
        "errors": merged_errors,
        "recommended_actions": list(evaluation.recommended_actions),
    }


def save_outputs(
    evaluation: MetaEvaluation,
    *,
    state_path: Path,
    report_path: Path,
    dashboard_path: Optional[Path] = None,
    max_history: int = 90,
) -> Dict[str, Any]:
    """Write SELF_SUSTAIN_REPORT.md, meta_state.json, and optional docs/data/dashboard.json."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.parent.mkdir(parents=True, exist_ok=True)

    md_text = render_markdown_report(evaluation)
    report_path.write_text(md_text, encoding="utf-8")

    history: List[Dict[str, Any]] = []
    if state_path.exists():
        try:
            prev = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(prev.get("history"), list):
                history = list(prev["history"])
        except Exception:
            history = []

    history.append(
        {
            "timestamp_utc": evaluation.timestamp_utc,
            "global_state": evaluation.global_state,
            "effective_reserve_usd": evaluation.effective_reserve_usd,
            "cumulative_revenue_usd": evaluation.cumulative_revenue_usd,
            "runway_days": evaluation.runway_days,
            "monthly_coverage_pct": evaluation.monthly_coverage_pct,
            "channel_states": {c.channel_id: c.state for c in evaluation.channels},
        }
    )
    history = history[-max_history:]

    state_payload: Dict[str, Any] = dataclasses.asdict(evaluation)
    state_payload["history"] = history
    state_path.write_text(json.dumps(state_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    if dashboard_path is not None:
        dashboard_path.parent.mkdir(parents=True, exist_ok=True)
        prev_dash: Optional[Dict[str, Any]] = None
        if dashboard_path.exists():
            try:
                prev_dash = json.loads(dashboard_path.read_text(encoding="utf-8"))
            except Exception:
                prev_dash = None
        dashboard_payload = build_dashboard_payload(
            evaluation,
            previous_dashboard=prev_dash,
            max_history_days=max_history,
        )
        dashboard_path.write_text(
            json.dumps(dashboard_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        state_payload["dashboard"] = dashboard_payload

    return state_payload
