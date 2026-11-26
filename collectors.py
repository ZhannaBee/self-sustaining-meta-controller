"""Zero-dependency 3-channel health & performance collectors for Stage 4 Meta-Controller.

Collects live telemetry from:
  - Stage 1: Algora 24h lightweight bounty watcher & budget_state.json
  - Stage 2: Numerai tournament model (default: 71d8744e-2d6d-4522-9720-9c70d50e9e08) via GraphQL
  - Stage 3: CleanParse A2A Micro-API on Render (/health + optional /v1/admin/revenue)
             with automatic cold-start wake-up retry & graceful timeout handling.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

DEFAULT_NUMERAI_MODEL_ID = "71d8744e-2d6d-4522-9720-9c70d50e9e08"
DEFAULT_STAGE3_BASE_URL = "https://cleanparse-a2a-api.onrender.com"
NUMERAI_GRAPHQL_URL = "https://api-tournament.numer.ai/"


@dataclasses.dataclass
class ChannelTelemetry:
    channel_id: str
    name: str
    health: str  # "healthy" | "degraded" | "down"
    marginal_cost_usd: float
    cumulative_revenue_usd: float
    projected_monthly_revenue_usd: float
    latency_ms: float
    summary: str
    details: Dict[str, Any] = dataclasses.field(default_factory=dict)
    error: Optional[str] = None


def http_json_request(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    payload: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 15.0,
) -> tuple[int, Dict[str, Any]]:
    """Stdlib HTTP JSON helper returning (status_code, parsed_json)."""
    req_headers = {"User-Agent": "self-sustaining-meta-controller/1.0", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data_bytes = None
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return int(resp.status), json.loads(raw) if raw.strip() else {}


# ---------------------------------------------------------------------------
# Stage 1 Collector: Local budget_state.json + watcher config status
# ---------------------------------------------------------------------------
def collect_stage1(
    budget_file: Optional[Path] = None,
    watcher_script: Optional[Path] = None,
) -> ChannelTelemetry:
    """Read Stage 1 budget_state.json and verify lightweight 24h watcher presence."""
    t0 = time.perf_counter()
    details: Dict[str, Any] = {
        "budget_file": str(budget_file) if budget_file else None,
        "watcher_mode": "24h_fresh_max1_attempt_unarchived",
        "budget_file_found": False,
        "watcher_script_found": bool(watcher_script and watcher_script.exists()),
    }

    if budget_file and budget_file.exists():
        try:
            data = json.loads(budget_file.read_text(encoding="utf-8"))
            reserve = float(data.get("reserve_usd", 20.0))
            earned = float(data.get("earned_usd", 0.0))
            spent_today = float(data.get("spent_today_usd", 0.0))
            spent_total = float(data.get("spent_total_usd", 0.0))
            monthly_target = float(data.get("monthly_sub_target_usd", 20.0))
            details.update(
                {
                    "budget_file_found": True,
                    "reserve_usd": reserve,
                    "earned_usd": earned,
                    "spent_today_usd": spent_today,
                    "spent_total_usd": spent_total,
                    "daily_hard_cap_usd": float(data.get("daily_hard_cap_usd", 2.0)),
                    "monthly_sub_target_usd": monthly_target,
                    "last_reset_date": data.get("last_reset_date"),
                }
            )
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return ChannelTelemetry(
                channel_id="stage1_bounty_watcher",
                name="Stage 1: Algora 24h Bounty Watcher",
                health="healthy",
                marginal_cost_usd=0.65,  # Estimated LLM cost per attempted issue
                cumulative_revenue_usd=earned,
                projected_monthly_revenue_usd=round(earned, 2),
                latency_ms=ms,
                summary=f"Watcher ready (24h/<=1 attempt) | Reserve=${reserve:.2f}, Earned=${earned:.2f}, Spent=${spent_total:.2f}",
                details=details,
            )
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return ChannelTelemetry(
                channel_id="stage1_bounty_watcher",
                name="Stage 1: Algora 24h Bounty Watcher",
                health="degraded",
                marginal_cost_usd=0.65,
                cumulative_revenue_usd=0.0,
                projected_monthly_revenue_usd=0.0,
                latency_ms=ms,
                summary=f"Failed parsing budget_state.json: {exc}",
                details=details,
                error=str(exc),
            )

    # Graceful cloud/CI fallback when budget_state.json is outside the CI checkout
    ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return ChannelTelemetry(
        channel_id="stage1_bounty_watcher",
        name="Stage 1: Algora 24h Bounty Watcher",
        health="degraded",
        marginal_cost_usd=0.65,
        cumulative_revenue_usd=0.0,
        projected_monthly_revenue_usd=0.0,
        latency_ms=ms,
        summary="Passive standby (budget_state.json not present in runtime workspace)",
        details=details,
    )


# ---------------------------------------------------------------------------
# Stage 2 Collector: Numerai Live Model Submission & Score Status (GraphQL)
# ---------------------------------------------------------------------------
def collect_stage2_numerai(
    model_id: str = DEFAULT_NUMERAI_MODEL_ID,
    *,
    nmr_usd_price: float = 15.0,
    timeout_sec: float = 15.0,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
) -> ChannelTelemetry:
    """Query Numerai GraphQL API for current round, live submissions, scores, and payouts."""
    t0 = time.perf_counter()
    query = """
    query($modelId: ID!, $modelIdStr: String!) {
      rounds(tournament: 8, number: 0) {
        number
      }
      submissionScores(modelId: $modelId, tournament: 8, lastNRounds: 10, distinctOnRound: true) {
        roundNumber
        submissionId
        displayName
        value
        percentile
        resolved
        date
      }
      v2RoundModelPerformances(modelId: $modelIdStr, lastNRounds: 10) {
        roundNumber
        roundOpenTime
        roundResolved
        atRisk
        submissionScores {
          displayName
          value
          percentile
          payoutPending
          payoutSettled
        }
      }
    }
    """
    try:
        _, resp = requester(
            NUMERAI_GRAPHQL_URL,
            method="POST",
            payload={
                "query": query,
                "variables": {"modelId": model_id, "modelIdStr": model_id},
            },
            timeout_sec=timeout_sec,
        )
        if resp.get("errors"):
            raise RuntimeError(f"GraphQL errors: {resp['errors']}")

        data = resp.get("data") or {}
        rounds = data.get("rounds") or []
        current_round = int(rounds[0]["number"]) if rounds and rounds[0] else None

        perf_rows = data.get("v2RoundModelPerformances") or []
        score_rows = data.get("submissionScores") or []

        submitted_rounds = sorted(
            {
                int(r["roundNumber"])
                for r in perf_rows
                if r.get("roundNumber") is not None
            }
            | {
                int(s["roundNumber"])
                for s in score_rows
                if s.get("roundNumber") is not None
            },
            reverse=True,
        )
        latest_submitted_round = submitted_rounds[0] if submitted_rounds else None
        submitted_current = (
            current_round is not None
            and latest_submitted_round is not None
            and latest_submitted_round >= current_round - 1
        )

        # Extract latest non-null scores (neutral_corr, neutral_mmc, corr, etc.)
        latest_scores: Dict[str, float] = {}
        total_settled_nmr = 0.0
        total_pending_nmr = 0.0
        total_at_risk_nmr = 0.0

        for row in perf_rows:
            try:
                total_at_risk_nmr += float(row.get("atRisk") or 0.0)
            except (TypeError, ValueError):
                pass
            for sc in row.get("submissionScores") or []:
                dname = sc.get("displayName")
                val = sc.get("value")
                if dname and val is not None and dname not in latest_scores:
                    latest_scores[str(dname)] = round(float(val), 6)
                if sc.get("payoutSettled") is not None:
                    total_settled_nmr += float(sc["payoutSettled"])
                if sc.get("payoutPending") is not None:
                    total_pending_nmr += float(sc["payoutPending"])

        for sc in score_rows:
            dname = sc.get("displayName")
            val = sc.get("value")
            if dname and val is not None and dname not in latest_scores:
                latest_scores[str(dname)] = round(float(val), 6)

        settled_usd = round(max(0.0, total_settled_nmr * nmr_usd_price), 4)
        pending_usd = round(total_pending_nmr * nmr_usd_price, 4)

        if submitted_current:
            health = "healthy"
        elif latest_submitted_round is not None:
            health = "degraded"
        else:
            health = "degraded"

        corr_val = latest_scores.get("neutral_corr") or latest_scores.get("canon_neutral_corr") or latest_scores.get("corr20v2")
        score_str = f"NCORR={corr_val:.4f}" if corr_val is not None else "Pending first score resolution"
        summary = (
            f"Current Round={current_round} | Latest Sub=R{latest_submitted_round} "
            f"({'ON-TIME' if submitted_current else 'BEHIND/AWAITING'}) | {score_str} | "
            f"StakeAtRisk={total_at_risk_nmr:.2f} NMR"
        )
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ChannelTelemetry(
            channel_id="stage2_numerai_cloud",
            name="Stage 2: Numerai v6.0 Cloud .pkl",
            health=health,
            marginal_cost_usd=0.0,
            cumulative_revenue_usd=settled_usd,
            projected_monthly_revenue_usd=round(max(0.0, settled_usd + pending_usd), 4),
            latency_ms=ms,
            summary=summary,
            details={
                "model_id": model_id,
                "current_round": current_round,
                "latest_submitted_round": latest_submitted_round,
                "submitted_rounds_recent": submitted_rounds[:5],
                "submitted_current_round": submitted_current,
                "latest_scores": latest_scores,
                "at_risk_nmr": round(total_at_risk_nmr, 4),
                "payout_settled_nmr": round(total_settled_nmr, 4),
                "payout_pending_nmr": round(total_pending_nmr, 4),
                "payout_settled_usd": settled_usd,
                "payout_pending_usd": pending_usd,
            },
        )
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ChannelTelemetry(
            channel_id="stage2_numerai_cloud",
            name="Stage 2: Numerai v6.0 Cloud .pkl",
            health="down",
            marginal_cost_usd=0.0,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary=f"Numerai API unreachable: {exc}",
            details={"model_id": model_id},
            error=str(exc),
        )


# ---------------------------------------------------------------------------
# Stage 3 Collector: Render Micro-API /health + /v1/admin/revenue (with cold-start retry)
# ---------------------------------------------------------------------------
def collect_stage3_micro_api(
    base_url: str = DEFAULT_STAGE3_BASE_URL,
    *,
    admin_secret: Optional[str] = None,
    timeout_sec: float = 25.0,
    max_retries: int = 2,
    retry_delay_sec: float = 2.0,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> ChannelTelemetry:
    """Check Render Micro-API liveness (handling free-tier cold starts) and aggregate admin revenue."""
    t0 = time.perf_counter()
    clean_base = base_url.rstrip("/")
    health_url = f"{clean_base}/health"

    health_payload: Optional[Dict[str, Any]] = None
    last_error: Optional[str] = None
    attempts_used = 0

    for attempt in range(1, max_retries + 2):
        attempts_used = attempt
        try:
            status_code, body = requester(health_url, method="GET", timeout_sec=timeout_sec)
            if status_code == 200 and body.get("status") == "ok":
                health_payload = body
                last_error = None
                break
            last_error = f"Unexpected /health status={status_code} body={body}"
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"

        if attempt <= max_retries:
            sleep_fn(retry_delay_sec)

    if health_payload is None:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ChannelTelemetry(
            channel_id="stage3_micro_api",
            name="Stage 3: CleanParse A2A Micro-API",
            health="down",
            marginal_cost_usd=0.0,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary=f"Render API unreachable/timeout after {attempts_used} attempts ({last_error})",
            details={"base_url": clean_base, "attempts": attempts_used, "cold_start_recovered": False},
            error=last_error,
        )

    cold_start_recovered = attempts_used > 1
    revenue_summary: Optional[Dict[str, Any]] = None
    revenue_status = "skipped_no_admin_secret"
    cumulative_rev = 0.0
    billable_requests = 0
    active_keys = 0

    if admin_secret and admin_secret.strip():
        rev_url = f"{clean_base}/v1/admin/revenue"
        try:
            r_code, r_body = requester(
                rev_url,
                method="GET",
                headers={"X-Admin-Secret": admin_secret.strip()},
                timeout_sec=timeout_sec,
            )
            if r_code == 200 and r_body.get("ok"):
                revenue_summary = r_body.get("summary") or {}
                cumulative_rev = float(revenue_summary.get("estimated_revenue_usd", 0.0))
                billable_requests = int(revenue_summary.get("billable_requests", 0))
                active_keys = int(revenue_summary.get("active_api_keys", 0))
                revenue_status = "collected"
            else:
                revenue_status = f"error_http_{r_code}"
        except Exception as exc:
            revenue_status = f"error: {type(exc).__name__}: {exc}"

    ms = round((time.perf_counter() - t0) * 1000.0, 2)
    health_state = "degraded" if (cold_start_recovered or revenue_status.startswith("error")) else "healthy"
    rev_note = (
        f"Billable={billable_requests}, EstRev=${cumulative_rev:.4f}, Keys={active_keys}"
        if revenue_status == "collected"
        else f"Revenue={revenue_status}"
    )
    wake_note = f" [woke after {attempts_used} tries]" if cold_start_recovered else ""
    summary = f"HTTP 200 OK ({health_payload.get('version', '?')}){wake_note} | {rev_note}"

    return ChannelTelemetry(
        channel_id="stage3_micro_api",
        name="Stage 3: CleanParse A2A Micro-API",
        health=health_state,
        marginal_cost_usd=0.0,
        cumulative_revenue_usd=round(cumulative_rev, 6),
        projected_monthly_revenue_usd=round(cumulative_rev, 6),
        latency_ms=ms,
        summary=summary,
        details={
            "base_url": clean_base,
            "service": health_payload.get("service"),
            "version": health_payload.get("version"),
            "protocols": health_payload.get("protocols", []),
            "llm_marginal_cost_usd": health_payload.get("llm_marginal_cost_usd", 0.0),
            "attempts": attempts_used,
            "cold_start_recovered": cold_start_recovered,
            "revenue_status": revenue_status,
            "revenue_summary": revenue_summary,
        },
        error=revenue_status if revenue_status.startswith("error") else None,
    )
