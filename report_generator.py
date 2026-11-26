"""Report & persistent state writers (SELF_SUSTAIN_REPORT.md + meta_state.json)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any, Dict, List

from roi_engine import MetaEvaluation

STATE_BADGE = {
    "ACTIVE": "🟢 ACTIVE",
    "CONSERVE": "🟡 CONSERVE",
    "HIBERNATE": "🔴 HIBERNATE",
}

HEALTH_BADGE = {
    "healthy": "✅ healthy",
    "degraded": "⚠️ degraded",
    "down": "❌ down",
}


def render_markdown_report(evaluation: MetaEvaluation) -> str:
    """Render an executive Markdown status report for local reading & GitHub Actions Summary."""
    g_badge = STATE_BADGE.get(evaluation.global_state, evaluation.global_state)
    sustain_str = "YES (Self-Sustaining)" if evaluation.self_sustaining else "NO (Accumulating)"

    lines: List[str] = [
        "# Autonomous Agent Self-Sustainability Report (Stage 4 Meta-Controller)",
        "",
        f"- **Generated (UTC):** `{evaluation.timestamp_utc}`",
        f"- **Global Circuit Breaker:** **{g_badge}**",
        f"- **Self-Sustaining Status:** `{sustain_str}`",
        "",
        "## 1. Financial Runway & ROI KPIs",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Monthly Subscription Target | `${evaluation.monthly_sub_target_usd:.2f} / mo` |",
        f"| Daily Burn Rate | `${evaluation.daily_burn_usd:.4f} / day` |",
        f"| Cumulative Revenue (All Channels) | `${evaluation.cumulative_revenue_usd:.4f}` |",
        f"| Cumulative Spend | `${evaluation.cumulative_spend_usd:.4f}` |",
        f"| Effective Reserve | `${evaluation.effective_reserve_usd:.2f}` |",
        f"| Estimated Runway | **`{evaluation.runway_days:.1f} days`** |",
        f"| Monthly Target Coverage | **`{evaluation.monthly_coverage_pct:.2f}%`** |",
        "",
        "## 2. Multi-Channel Health & State Matrix",
        "",
        "| Channel | Health | Assigned State | Marginal Cost | Cumul. Revenue | Latency | Telemetry Summary |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]

    for ch in evaluation.channels:
        h_b = HEALTH_BADGE.get(ch.health, ch.health)
        s_b = STATE_BADGE.get(ch.state, ch.state)
        cost_str = "$0.00" if ch.marginal_cost_usd == 0 else f"${ch.marginal_cost_usd:.2f}/call"
        safe_summary = ch.summary.replace("|", r"\|")
        lines.append(
            f"| **{ch.name}** | {h_b} | **{s_b}** | `{cost_str}` | "
            f"`${ch.cumulative_revenue_usd:.4f}` | `{ch.latency_ms:.0f} ms` | {safe_summary} |"
        )

    lines.extend(["", "## 3. Recommended Actions & Circuit Breaker Guidance", ""])
    for act in evaluation.recommended_actions:
        lines.append(f"- {act}")

    lines.append("")
    return "\n".join(lines)


def save_outputs(
    evaluation: MetaEvaluation,
    *,
    state_path: Path,
    report_path: Path,
    max_history: int = 90,
) -> Dict[str, Any]:
    """Write artifacts/SELF_SUSTAIN_REPORT.md and update persistent meta_state.json."""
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
    return state_payload
