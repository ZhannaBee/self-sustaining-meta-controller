"""Extensible zero-dependency product telemetry & error collectors.

Plugin-driven via products.json (add new products without modifying code).
Built-in connectors (all pure Python stdlib urllib):
  - numerai        : Numerai v6.0 GraphQL submission status, scores & payouts
  - cleanparse_api : Render /health + /v1/admin/revenue (STAGE3_ADMIN_SECRET)
  - apify_actor    : Apify v2 Actor stats, recent run success/fail logs, users & PPE revenue
  - gumroad        : Gumroad v2 Products API sales count & cumulative USD revenue
                     (all products, or a pinned `product_id` / `product_ids` subset)
  - store_listing  : Declarative Chrome Web Store / Edge Add-ons / marketplace listing
                     identifiers, public URLs and review status (no double-counted revenue)
  - http_json      : Generic declarative JSON endpoint connector for zero-code new products

Missing optional API tokens/secrets fall back safely to health="unconfigured"
without emitting false-alarm errors.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

DEFAULT_NUMERAI_MODEL_ID = "71d8744e-2d6d-4522-9720-9c70d50e9e08"
DEFAULT_STAGE3_BASE_URL = "https://cleanparse-a2a-api.onrender.com"
NUMERAI_GRAPHQL_URL = "https://api-tournament.numer.ai/"
APIFY_API_BASE_URL = "https://api.apify.com/v2"
GUMROAD_API_BASE_URL = "https://api.gumroad.com/v2"


@dataclasses.dataclass
class ChannelTelemetry:
    channel_id: str
    name: str
    health: str  # "healthy" | "degraded" | "down" | "unconfigured"
    marginal_cost_usd: float
    cumulative_revenue_usd: float
    projected_monthly_revenue_usd: float
    latency_ms: float
    summary: str
    details: Dict[str, Any] = dataclasses.field(default_factory=dict)
    error: Optional[str] = None
    errors: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    category: str = "Product"
    connector: str = "custom"
    url: Optional[str] = None


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def make_error_event(
    *,
    channel_id: str,
    channel_name: str,
    message: str,
    severity: str = "critical",
    source: str = "exception",
    status_code: Optional[int] = None,
    timestamp_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a standardized error event record for dashboard.json errors[]."""
    return {
        "timestamp_utc": timestamp_utc or _utc_now_iso(),
        "channel_id": channel_id,
        "channel_name": channel_name,
        "severity": severity,
        "source": source,
        "status_code": status_code,
        "message": str(message),
        "resolved": False,
    }


def _extract_http_code(exc: BaseException) -> Optional[int]:
    if isinstance(exc, urllib.error.HTTPError):
        try:
            return int(exc.code)
        except Exception:
            return None
    return None


def http_json_request(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    payload: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 15.0,
) -> tuple[int, Dict[str, Any]]:
    """Stdlib HTTP JSON helper returning (status_code, parsed_json)."""
    req_headers = {
        "User-Agent": "self-sustaining-meta-controller/2.0",
        "Accept": "application/json",
    }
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
# Legacy Stage 1 Collector (retained for backward compatibility)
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
                marginal_cost_usd=0.65,
                cumulative_revenue_usd=earned,
                projected_monthly_revenue_usd=round(earned, 2),
                latency_ms=ms,
                summary=f"Watcher ready (24h/<=1 attempt) | Reserve=${reserve:.2f}, Earned=${earned:.2f}, Spent=${spent_total:.2f}",
                details=details,
                category="Bounty Watcher",
                connector="stage1_budget",
            )
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            err_ev = make_error_event(
                channel_id="stage1_bounty_watcher",
                channel_name="Stage 1: Algora 24h Bounty Watcher",
                message=f"Failed parsing budget_state.json: {exc}",
                severity="warning",
                source="exception",
            )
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
                errors=[err_ev],
                category="Bounty Watcher",
                connector="stage1_budget",
            )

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
        category="Bounty Watcher",
        connector="stage1_budget",
    )


# ---------------------------------------------------------------------------
# Connector 1: Numerai v6.0 (GraphQL)
# ---------------------------------------------------------------------------
def collect_stage2_numerai(
    model_id: str = DEFAULT_NUMERAI_MODEL_ID,
    *,
    channel_id: str = "stage2_numerai_cloud",
    name: str = "Stage 2: Numerai v6.0 Cloud .pkl",
    category: str = "Quant ML",
    url: Optional[str] = "https://numer.ai",
    marginal_cost_usd: float = 0.0,
    nmr_usd_price: float = 15.0,
    timeout_sec: float = 15.0,
    public_id: Optional[str] = None,
    secret_key: Optional[str] = None,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
) -> ChannelTelemetry:
    """Query Numerai GraphQL API for current round, live submissions, scores, and payouts."""
    t0 = time.perf_counter()
    if not model_id or not model_id.strip():
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="unconfigured",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary="Unconfigured: NUMERAI_MODEL_ID not set",
            details={"configured": False},
            category=category,
            connector="numerai",
            url=url,
        )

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

        health = "healthy" if submitted_current else "degraded"
        errors_list: List[Dict[str, Any]] = []
        if not submitted_current:
            errors_list.append(
                make_error_event(
                    channel_id=channel_id,
                    channel_name=name,
                    message=f"Submission behind current round (current={current_round}, latest_submitted={latest_submitted_round})",
                    severity="warning",
                    source="graphql",
                )
            )

        corr_val = (
            latest_scores.get("neutral_corr")
            or latest_scores.get("canon_neutral_corr")
            or latest_scores.get("corr20v2")
            or latest_scores.get("v2_corr20")
        )
        score_str = f"CORR={corr_val:.4f}" if corr_val is not None else "Pending score resolution"
        summary = (
            f"Round={current_round} | Latest Sub=R{latest_submitted_round} "
            f"({'ON-TIME' if submitted_current else 'BEHIND'}) | {score_str} | "
            f"Stake={total_at_risk_nmr:.2f} NMR"
        )
        latest_cloud_upload: Optional[Dict[str, Any]] = None
        if (public_id or "").strip() and (secret_key or "").strip():
            pickle_query = """
            query($modelId: String!) {
              computePickles(modelId: $modelId) {
                id
                filename
                dataVersion
                dockerImage
                diagnosticsStatus
                triggerStatus
                validationStatus
                insertedAt
                updatedAt
              }
            }
            """
            try:
                _, p_resp = requester(
                    NUMERAI_GRAPHQL_URL,
                    method="POST",
                    headers={
                        "Authorization": f"Token {public_id.strip()}${secret_key.strip()}"
                    },
                    payload={
                        "query": pickle_query,
                        "variables": {"modelId": model_id},
                    },
                    timeout_sec=timeout_sec,
                )
                pickles = (p_resp.get("data") or {}).get("computePickles") or []
                if isinstance(pickles, list) and pickles:
                    latest_cloud_upload = pickles[0]
            except Exception:
                latest_cloud_upload = None

        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        details_payload: Dict[str, Any] = {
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
        }
        if latest_cloud_upload is not None:
            details_payload["latest_cloud_upload"] = latest_cloud_upload

        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health=health,
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=settled_usd,
            projected_monthly_revenue_usd=round(max(0.0, settled_usd + pending_usd), 4),
            latency_ms=ms,
            summary=summary,
            details=details_payload,
            errors=errors_list,
            category=category,
            connector="numerai",
            url=url,
        )
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        code = _extract_http_code(exc)
        err_msg = f"Numerai API error: {type(exc).__name__}: {exc}"
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="down",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary=f"Numerai API unreachable: {exc}",
            details={"model_id": model_id},
            error=str(exc),
            errors=[
                make_error_event(
                    channel_id=channel_id,
                    channel_name=name,
                    message=err_msg,
                    severity="critical",
                    source="http" if code else "exception",
                    status_code=code,
                )
            ],
            category=category,
            connector="numerai",
            url=url,
        )


# ---------------------------------------------------------------------------
# Connector 2: 1호기 CleanParse A2A Micro-API (/health + /v1/admin/revenue)
# ---------------------------------------------------------------------------
def collect_stage3_micro_api(
    base_url: str = DEFAULT_STAGE3_BASE_URL,
    *,
    channel_id: str = "stage3_micro_api",
    name: str = "Stage 3: CleanParse A2A Micro-API",
    category: str = "Micro-API",
    url: Optional[str] = None,
    marginal_cost_usd: float = 0.0,
    admin_secret: Optional[str] = None,
    timeout_sec: float = 25.0,
    max_retries: int = 2,
    retry_delay_sec: float = 2.0,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> ChannelTelemetry:
    """Check Render Micro-API liveness (handling free-tier cold starts) and admin revenue."""
    t0 = time.perf_counter()
    clean_base = base_url.rstrip("/")
    health_url = f"{clean_base}/health"
    public_url = url or f"{clean_base}/docs"

    health_payload: Optional[Dict[str, Any]] = None
    last_error: Optional[str] = None
    last_status_code: Optional[int] = None
    attempts_used = 0

    for attempt in range(1, max_retries + 2):
        attempts_used = attempt
        try:
            status_code, body = requester(health_url, method="GET", timeout_sec=timeout_sec)
            if status_code == 200 and body.get("status") == "ok":
                health_payload = body
                last_error = None
                last_status_code = None
                break
            last_status_code = status_code
            last_error = f"Unexpected /health status={status_code} body={body}"
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            last_status_code = _extract_http_code(exc)
            last_error = f"{type(exc).__name__}: {exc}"

        if attempt <= max_retries:
            sleep_fn(retry_delay_sec)

    if health_payload is None:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        err_ev = make_error_event(
            channel_id=channel_id,
            channel_name=name,
            message=f"/health unreachable after {attempts_used} attempts: {last_error}",
            severity="critical",
            source="http" if last_status_code else "exception",
            status_code=last_status_code,
        )
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="down",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary=f"Render API unreachable/timeout after {attempts_used} attempts ({last_error})",
            details={"base_url": clean_base, "attempts": attempts_used, "cold_start_recovered": False},
            error=last_error,
            errors=[err_ev],
            category=category,
            connector="cleanparse_api",
            url=public_url,
        )

    cold_start_recovered = attempts_used > 1
    revenue_summary: Optional[Dict[str, Any]] = None
    revenue_status = "skipped_no_admin_secret"
    cumulative_rev = 0.0
    billable_requests = 0
    active_keys = 0
    errors_list: List[Dict[str, Any]] = []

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
                errors_list.append(
                    make_error_event(
                        channel_id=channel_id,
                        channel_name=name,
                        message=f"/v1/admin/revenue returned HTTP {r_code}",
                        severity="warning",
                        source="http",
                        status_code=r_code,
                    )
                )
        except Exception as exc:
            r_code = _extract_http_code(exc)
            revenue_status = f"error: {type(exc).__name__}: {exc}"
            errors_list.append(
                make_error_event(
                    channel_id=channel_id,
                    channel_name=name,
                    message=f"/v1/admin/revenue failed: {type(exc).__name__}: {exc}",
                    severity="warning",
                    source="http" if r_code else "exception",
                    status_code=r_code,
                )
            )

    ms = round((time.perf_counter() - t0) * 1000.0, 2)
    health_state = (
        "degraded" if (cold_start_recovered or revenue_status.startswith("error")) else "healthy"
    )
    rev_note = (
        f"Billable={billable_requests}, EstRev=${cumulative_rev:.4f}, Keys={active_keys}"
        if revenue_status == "collected"
        else f"Revenue={revenue_status}"
    )
    wake_note = f" [woke after {attempts_used} tries]" if cold_start_recovered else ""
    summary = f"HTTP 200 OK ({health_payload.get('version', '?')}){wake_note} | {rev_note}"

    return ChannelTelemetry(
        channel_id=channel_id,
        name=name,
        health=health_state,
        marginal_cost_usd=marginal_cost_usd,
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
            "billable_requests": billable_requests,
            "active_api_keys": active_keys,
            "revenue_summary": revenue_summary,
        },
        error=revenue_status if revenue_status.startswith("error") else None,
        errors=errors_list,
        category=category,
        connector="cleanparse_api",
        url=public_url,
    )


# ---------------------------------------------------------------------------
# Connector 3: 2호기 Apify SaaS Monitor (Apify v2 API)
# ---------------------------------------------------------------------------
def collect_apify_actor(
    *,
    api_token: Optional[str],
    actor_id: Optional[str],
    channel_id: str = "apify_saas_monitor",
    name: str = "2호기: Apify SaaS Monitor",
    category: str = "Apify PPE Actor",
    url: Optional[str] = "https://console.apify.com/actors",
    marginal_cost_usd: float = 0.0,
    event_price_usd: float = 0.01,
    runs_limit: int = 20,
    timeout_sec: float = 15.0,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
) -> ChannelTelemetry:
    """Query Apify v2 API for Actor stats (users/runs), recent run errors, and PPE revenue."""
    t0 = time.perf_counter()
    token = (api_token or "").strip()
    aid = (actor_id or "").strip()

    if not token or not aid:
        missing = []
        if not token:
            missing.append("APIFY_TOKEN")
        if not aid:
            missing.append("APIFY_ACTOR_ID")
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="unconfigured",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary=f"Unconfigured: missing {', '.join(missing)} (set in GitHub Secrets/env to enable)",
            details={"configured": False, "missing_env": missing},
            category=category,
            connector="apify_actor",
            url=url,
        )

    # Apify accepts username~actor-name or raw actorId in URL path
    encoded_actor_id = urllib.parse.quote(aid.replace("/", "~"), safe="~-_.")
    headers = {"Authorization": f"Bearer {token}"}
    actor_url = f"{APIFY_API_BASE_URL}/acts/{encoded_actor_id}"
    runs_url = f"{APIFY_API_BASE_URL}/acts/{encoded_actor_id}/runs?desc=1&limit={max(1, min(100, runs_limit))}"

    try:
        _, actor_resp = requester(actor_url, method="GET", headers=headers, timeout_sec=timeout_sec)
        _, runs_resp = requester(runs_url, method="GET", headers=headers, timeout_sec=timeout_sec)

        actor_data = actor_resp.get("data") or {}
        stats = actor_data.get("stats") or {}
        total_users = int(stats.get("totalUsers", 0) or 0)
        users_30d = int(stats.get("totalUsers30Days", 0) or 0)
        total_runs = int(stats.get("totalRuns", 0) or 0)

        runs_data = runs_resp.get("data") or {}
        items = runs_data.get("items") or []

        succeeded_runs = 0
        failed_runs = 0
        running_runs = 0
        total_charged_events = 0
        estimated_revenue_usd = 0.0
        run_errors: List[Dict[str, Any]] = []

        for run in items:
            status = str(run.get("status") or "").upper()
            run_id = str(run.get("id") or "unknown")
            finished_at = run.get("finishedAt") or run.get("startedAt") or _utc_now_iso()

            if status == "SUCCEEDED":
                succeeded_runs += 1
            elif status in ("FAILED", "TIMED-OUT", "ABORTED"):
                failed_runs += 1
                msg = str(run.get("statusMessage") or f"Actor run {run_id} ended with status {status}")
                run_errors.append(
                    make_error_event(
                        channel_id=channel_id,
                        channel_name=name,
                        message=f"Run {run_id} [{status}]: {msg}",
                        severity="critical" if status == "FAILED" else "warning",
                        source="apify_run",
                        timestamp_utc=str(finished_at),
                    )
                )
            elif status in ("RUNNING", "READY"):
                running_runs += 1

            # Calculate PPE revenue from chargedEventCounts or fallback to usageTotalUsd
            charged_map = run.get("chargedEventCounts") or {}
            if isinstance(charged_map, dict) and charged_map:
                run_events = sum(int(v or 0) for v in charged_map.values())
                total_charged_events += run_events
                estimated_revenue_usd += run_events * event_price_usd
            elif run.get("usageTotalUsd") is not None:
                try:
                    estimated_revenue_usd += float(run["usageTotalUsd"])
                except (TypeError, ValueError):
                    pass

        # Allow explicit stats revenue field if Apify returns one
        if stats.get("totalRevenueUsd") is not None:
            try:
                estimated_revenue_usd = max(estimated_revenue_usd, float(stats["totalRevenueUsd"]))
            except (TypeError, ValueError):
                pass

        estimated_revenue_usd = round(estimated_revenue_usd, 4)
        total_recent = len(items)
        success_rate = (
            round((succeeded_runs / max(1, succeeded_runs + failed_runs)) * 100.0, 1)
            if (succeeded_runs + failed_runs) > 0
            else 100.0
        )

        if failed_runs > 0 and succeeded_runs == 0:
            health = "down"
        elif failed_runs > 0:
            health = "degraded"
        else:
            health = "healthy"

        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        summary = (
            f"Users={total_users} (30d={users_30d}) | Recent Runs: {succeeded_runs} ok / "
            f"{failed_runs} fail ({success_rate:.1f}%) | Rev=${estimated_revenue_usd:.4f}"
        )
        actor_title = actor_data.get("title") or actor_data.get("name") or aid
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health=health,
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=estimated_revenue_usd,
            projected_monthly_revenue_usd=estimated_revenue_usd,
            latency_ms=ms,
            summary=summary,
            details={
                "configured": True,
                "actor_id": aid,
                "actor_title": actor_title,
                "total_users": total_users,
                "users_30d": users_30d,
                "total_runs": total_runs,
                "recent_runs_checked": total_recent,
                "recent_succeeded": succeeded_runs,
                "recent_failed": failed_runs,
                "recent_running": running_runs,
                "success_rate_pct": success_rate,
                "charged_events_recent": total_charged_events,
                "estimated_revenue_usd": estimated_revenue_usd,
            },
            error=run_errors[0]["message"] if run_errors else None,
            errors=run_errors,
            category=category,
            connector="apify_actor",
            url=url,
        )
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        code = _extract_http_code(exc)
        err_msg = f"Apify API error: {type(exc).__name__}: {exc}"
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="down",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary=f"Apify API unreachable: {exc}",
            details={"configured": True, "actor_id": aid},
            error=str(exc),
            errors=[
                make_error_event(
                    channel_id=channel_id,
                    channel_name=name,
                    message=err_msg,
                    severity="critical",
                    source="http" if code else "exception",
                    status_code=code,
                )
            ],
            category=category,
            connector="apify_actor",
            url=url,
        )


# ---------------------------------------------------------------------------
# Connector 4: 3호기 Gumroad 템플릿 팩 (Gumroad v2 API)
# ---------------------------------------------------------------------------
def collect_gumroad(
    *,
    access_token: Optional[str],
    channel_id: str = "gumroad_template_pack",
    name: str = "3호기: Gumroad 템플릿 팩",
    category: str = "Digital Product",
    url: Optional[str] = "https://app.gumroad.com/products",
    marginal_cost_usd: float = 0.0,
    product_id: Optional[str] = None,
    product_ids: Optional[List[str]] = None,
    timeout_sec: float = 15.0,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
) -> ChannelTelemetry:
    """Query Gumroad v2 Products API for total sales count and cumulative USD revenue.

    Scope:
      - `product_ids` / `product_id` given: only those products are queried and summed, so
        several channels can share one Gumroad account without double-counting revenue.
      - neither given: every product of the account is aggregated (legacy behaviour).
    """
    t0 = time.perf_counter()
    token = (access_token or "").strip()

    if not token:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="unconfigured",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary="Unconfigured: missing GUMROAD_ACCESS_TOKEN (set in GitHub Secrets/env to enable)",
            details={"configured": False, "missing_env": ["GUMROAD_ACCESS_TOKEN"]},
            category=category,
            connector="gumroad",
            url=url,
        )

    requested_ids: List[str] = [
        str(pid).strip() for pid in (product_ids or []) if str(pid).strip()
    ]
    if not requested_ids and product_id and str(product_id).strip():
        requested_ids = [str(product_id).strip()]
    scope = "product_ids" if requested_ids else "all_products"
    endpoints = (
        [
            f"{GUMROAD_API_BASE_URL}/products/{urllib.parse.quote(pid, safe='')}"
            for pid in requested_ids
        ]
        if requested_ids
        else [f"{GUMROAD_API_BASE_URL}/products"]
    )
    headers = {"Authorization": f"Bearer {token}"}

    try:
        products_list: List[Dict[str, Any]] = []
        endpoint_failures: List[tuple] = []
        for endpoint in endpoints:
            try:
                status_code, body = requester(
                    endpoint, method="GET", headers=headers, timeout_sec=timeout_sec
                )
                if status_code != 200 or not body.get("success", False):
                    err_detail = body.get("message") or f"HTTP {status_code}"
                    raise RuntimeError(f"Gumroad API unsuccessful response: {err_detail}")
                chunk = body.get("products")
                if chunk is None and isinstance(body.get("product"), dict):
                    chunk = [body["product"]]
                products_list.extend(chunk or [])
            except Exception as endpoint_exc:  # isolate one product from the others
                endpoint_failures.append((endpoint, endpoint_exc))

        if endpoint_failures and len(endpoint_failures) == len(endpoints):
            # Every scoped product failed: surface the original error (HTTP code preserved).
            raise endpoint_failures[0][1]

        total_sales_count = 0
        total_revenue_cents = 0
        published_count = 0
        product_summaries: List[Dict[str, Any]] = []

        for prod in products_list:
            if not isinstance(prod, dict):
                continue
            sc = int(prod.get("sales_count") or 0)
            cents = int(prod.get("sales_usd_cents") or 0)
            published = bool(prod.get("published", True))
            if published:
                published_count += 1
            total_sales_count += sc
            total_revenue_cents += cents
            product_summaries.append(
                {
                    "id": prod.get("id"),
                    "name": prod.get("name"),
                    "published": published,
                    "sales_count": sc,
                    "revenue_usd": round(cents / 100.0, 2),
                }
            )

        total_revenue_usd = round(total_revenue_cents / 100.0, 2)
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        scope_prefix = f"[{len(requested_ids)} pinned product(s)] " if requested_ids else ""
        summary = (
            f"{scope_prefix}Products={len(product_summaries)} (Published={published_count}) | "
            f"Sales={total_sales_count} | Revenue=${total_revenue_usd:.2f}"
        )
        partial_errors: List[Dict[str, Any]] = []
        for endpoint, endpoint_exc in endpoint_failures:
            partial_errors.append(
                make_error_event(
                    channel_id=channel_id,
                    channel_name=name,
                    message=(
                        f"Gumroad product fetch failed for {endpoint}: "
                        f"{type(endpoint_exc).__name__}: {endpoint_exc}"
                    ),
                    severity="warning",
                    source="http" if _extract_http_code(endpoint_exc) else "exception",
                    status_code=_extract_http_code(endpoint_exc),
                )
            )
        if endpoint_failures:
            summary += f" | PartialErrors={len(endpoint_failures)}"
        details: Dict[str, Any] = {
            "configured": True,
            "scope": scope,
            "product_count": len(product_summaries),
            "published_count": published_count,
            "sales_count": total_sales_count,
            "revenue_usd": total_revenue_usd,
            "products": product_summaries[:10],
        }
        if requested_ids:
            details["product_ids"] = requested_ids
        if endpoint_failures:
            details["failed_products"] = [
                {"endpoint": endpoint, "error": f"{type(exc).__name__}: {exc}"}
                for endpoint, exc in endpoint_failures
            ]
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="degraded" if endpoint_failures else "healthy",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=total_revenue_usd,
            projected_monthly_revenue_usd=total_revenue_usd,
            latency_ms=ms,
            summary=summary,
            details=details,
            errors=partial_errors,
            category=category,
            connector="gumroad",
            url=url,
        )
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        code = _extract_http_code(exc)
        err_msg = f"Gumroad API error: {type(exc).__name__}: {exc}"
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="down",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary=f"Gumroad API unreachable: {exc}",
            details={"configured": True},
            error=str(exc),
            errors=[
                make_error_event(
                    channel_id=channel_id,
                    channel_name=name,
                    message=err_msg,
                    severity="critical",
                    source="http" if code else "exception",
                    status_code=code,
                )
            ],
            category=category,
            connector="gumroad",
            url=url,
        )


# ---------------------------------------------------------------------------
# Generic Plugin Connector: http_json (Zero-code onboarding for future products!)
# ---------------------------------------------------------------------------
def _dig_path(data: Dict[str, Any], dotted_path: str, default: Any = None) -> Any:
    curr: Any = data
    for key in dotted_path.split("."):
        if isinstance(curr, dict) and key in curr:
            curr = curr[key]
        else:
            return default
    return curr


def collect_generic_http_json(
    *,
    channel_id: str,
    name: str,
    category: str = "Product",
    url: Optional[str] = None,
    marginal_cost_usd: float = 0.0,
    config: Dict[str, Any],
    env: Mapping[str, str],
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
) -> ChannelTelemetry:
    """Declarative JSON endpoint collector so new products work via products.json alone."""
    t0 = time.perf_counter()
    endpoint = str(config.get("endpoint_url") or config.get("health_url") or "").strip()
    token_env = str(config.get("token_env") or "").strip()
    token = env.get(token_env, "").strip() if token_env else ""

    if not endpoint or (token_env and not token):
        missing = [token_env] if (token_env and not token) else ["endpoint_url"]
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="unconfigured",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary=f"Unconfigured: missing {', '.join(missing)}",
            details={"configured": False, "missing_env": missing},
            category=category,
            connector="http_json",
            url=url,
        )

    headers: Dict[str, str] = {}
    if token:
        header_name = str(config.get("auth_header") or "Authorization")
        prefix = str(config.get("auth_prefix", "Bearer "))
        headers[header_name] = f"{prefix}{token}" if prefix else token

    timeout_sec = float(config.get("timeout_sec", 15.0))
    rev_path = str(config.get("revenue_field") or "revenue_usd")
    try:
        status_code, body = requester(endpoint, method="GET", headers=headers, timeout_sec=timeout_sec)
        if not (200 <= status_code < 300):
            raise RuntimeError(f"HTTP {status_code}")

        rev = float(_dig_path(body, rev_path, 0.0) or 0.0)
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="healthy",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=round(rev, 4),
            projected_monthly_revenue_usd=round(rev, 4),
            latency_ms=ms,
            summary=f"HTTP {status_code} OK | Revenue=${rev:.2f}",
            details={"configured": True, "endpoint_url": endpoint, "payload_keys": list(body.keys())[:10]},
            category=category,
            connector="http_json",
            url=url or endpoint,
        )
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        code = _extract_http_code(exc)
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="down",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary=f"Endpoint error: {exc}",
            details={"configured": True, "endpoint_url": endpoint},
            error=str(exc),
            errors=[
                make_error_event(
                    channel_id=channel_id,
                    channel_name=name,
                    message=f"{endpoint} failed: {type(exc).__name__}: {exc}",
                    severity="critical",
                    source="http" if code else "exception",
                    status_code=code,
                )
            ],
            category=category,
            connector="http_json",
            url=url or endpoint,
        )


# ---------------------------------------------------------------------------
# Store / Marketplace Listing Connector (declarative, no partner credentials)
# ---------------------------------------------------------------------------
STORE_LISTING_PUBLISHED_STATUSES = {"published", "live", "approved", "public"}
STORE_LISTING_PENDING_STATUSES = {
    "pending_review",
    "in_review",
    "reviewing",
    "submitted",
    "staged",
    "pending",
    "draft",
}


def collect_store_listing(
    *,
    channel_id: str,
    name: str,
    category: str = "Extension Store",
    url: Optional[str] = None,
    marginal_cost_usd: float = 0.0,
    listings: Optional[List[Dict[str, Any]]] = None,
    status_as_of: Optional[str] = None,
    notes: Optional[str] = None,
) -> ChannelTelemetry:
    """Aggregate store/marketplace listing identifiers, public links and review status.

    Chrome Web Store and Microsoft Edge Add-ons review status is visible only in the partner
    dashboards, which need operator credentials this controller does not hold, so the status is
    declared in products.json (`status_as_of` records when it was read) and surfaced together
    with the public listing URLs. Revenue for the same listing is collected by the product's own
    connector (e.g. `gumroad`) so it is never counted twice here.
    """
    t0 = time.perf_counter()
    items: List[Dict[str, Any]] = []
    for raw in listings or []:
        if not isinstance(raw, dict):
            continue
        status = str(raw.get("status") or "unknown").strip().lower()
        items.append(
            {
                "store": raw.get("store"),
                "status": status,
                "status_label": raw.get("status_label") or status,
                "url": raw.get("url"),
                "dashboard_url": raw.get("dashboard_url"),
                "store_id": raw.get("store_id"),
                "extension_id": raw.get("extension_id"),
                "crx_id": raw.get("crx_id"),
                "product_id": raw.get("product_id"),
                "published": status in STORE_LISTING_PUBLISHED_STATUSES,
                "pending": status in STORE_LISTING_PENDING_STATUSES,
            }
        )

    ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if not items:
        return ChannelTelemetry(
            channel_id=channel_id,
            name=name,
            health="unconfigured",
            marginal_cost_usd=marginal_cost_usd,
            cumulative_revenue_usd=0.0,
            projected_monthly_revenue_usd=0.0,
            latency_ms=ms,
            summary="Unconfigured: no store listings declared in products.json (config.listings)",
            details={"configured": False, "missing_env": [], "missing_config": ["listings"]},
            category=category,
            connector="store_listing",
            url=url,
        )

    published_count = sum(1 for item in items if item["published"])
    pending_count = sum(1 for item in items if item["pending"])
    summary = " | ".join(
        f"{item['store']}: {item['status_label']}" for item in items
    )
    summary += f" | Live={published_count}/{len(items)} (Pending={pending_count})"
    if status_as_of:
        summary += f" | as of {status_as_of}"

    return ChannelTelemetry(
        channel_id=channel_id,
        name=name,
        health="healthy",
        marginal_cost_usd=marginal_cost_usd,
        cumulative_revenue_usd=0.0,
        projected_monthly_revenue_usd=0.0,
        latency_ms=ms,
        summary=summary,
        details={
            "configured": True,
            "source": "declared_partner_dashboard",
            "status_as_of": status_as_of,
            "listing_count": len(items),
            "published_count": published_count,
            "pending_count": pending_count,
            "listings": items,
            "notes": notes,
        },
        category=category,
        connector="store_listing",
        url=url,
    )


# ---------------------------------------------------------------------------
# Plugin Loader & Dispatcher (products.json -> ChannelTelemetry[])
# ---------------------------------------------------------------------------
def load_products_config(products_path: Path) -> Dict[str, Any]:
    """Load products.json plugin registry."""
    raw = json.loads(products_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("products"), list):
        raise ValueError(f"Invalid products.json format at {products_path}")
    return raw


def collect_product(
    product_spec: Dict[str, Any],
    *,
    env: Optional[Mapping[str, str]] = None,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
    sleep_fn: Callable[[float], None] = time.sleep,
    overrides: Optional[Dict[str, Any]] = None,
) -> ChannelTelemetry:
    """Dispatch a single product entry from products.json to its registered connector."""
    env_map = env if env is not None else os.environ
    ov = overrides or {}

    pid = str(product_spec["id"])
    name = str(product_spec.get("name") or pid)
    category = str(product_spec.get("category") or "Product")
    connector = str(product_spec.get("connector") or "http_json").strip().lower()
    url = product_spec.get("url")
    marginal_cost = float(product_spec.get("marginal_cost_usd", 0.0))
    cfg = dict(product_spec.get("config") or {})

    if connector == "numerai":
        model_env = str(cfg.get("model_id_env") or "NUMERAI_MODEL_ID")
        pub_env = str(cfg.get("public_id_env") or "NUMERAI_PUBLIC_ID")
        sec_env = str(cfg.get("secret_key_env") or "NUMERAI_SECRET_KEY")
        model_id = (
            ov.get("numerai_model_id")
            or env_map.get(model_env)
            or cfg.get("model_id")
            or DEFAULT_NUMERAI_MODEL_ID
        )
        return collect_stage2_numerai(
            model_id=str(model_id),
            channel_id=pid,
            name=name,
            category=category,
            url=url,
            marginal_cost_usd=marginal_cost,
            nmr_usd_price=float(cfg.get("nmr_usd_price", 15.0)),
            timeout_sec=float(cfg.get("timeout_sec", 15.0)),
            public_id=ov.get("numerai_public_id") or env_map.get(pub_env),
            secret_key=ov.get("numerai_secret_key") or env_map.get(sec_env),
            requester=requester,
        )

    if connector == "cleanparse_api":
        base_env = str(cfg.get("base_url_env") or "STAGE3_BASE_URL")
        secret_env = str(cfg.get("admin_secret_env") or "STAGE3_ADMIN_SECRET")
        base_url = (
            ov.get("stage3_base_url")
            or env_map.get(base_env)
            or cfg.get("base_url")
            or DEFAULT_STAGE3_BASE_URL
        )
        admin_secret = ov.get("stage3_admin_secret")
        if admin_secret is None:
            admin_secret = env_map.get(secret_env)
        return collect_stage3_micro_api(
            base_url=str(base_url),
            channel_id=pid,
            name=name,
            category=category,
            url=url,
            marginal_cost_usd=marginal_cost,
            admin_secret=admin_secret,
            timeout_sec=float(ov.get("stage3_timeout_sec", cfg.get("timeout_sec", 25.0))),
            max_retries=int(ov.get("stage3_retries", cfg.get("max_retries", 2))),
            retry_delay_sec=float(cfg.get("retry_delay_sec", 2.0)),
            requester=requester,
            sleep_fn=sleep_fn,
        )

    if connector == "apify_actor":
        token_env = str(cfg.get("token_env") or "APIFY_TOKEN")
        actor_env = str(cfg.get("actor_id_env") or "APIFY_ACTOR_ID")
        api_token = env_map.get(token_env) or cfg.get("api_token")
        actor_id = env_map.get(actor_env) or cfg.get("actor_id")
        return collect_apify_actor(
            api_token=api_token,
            actor_id=actor_id,
            channel_id=pid,
            name=name,
            category=category,
            url=url,
            marginal_cost_usd=marginal_cost,
            event_price_usd=float(cfg.get("event_price_usd", 0.01)),
            runs_limit=int(cfg.get("runs_limit", 20)),
            timeout_sec=float(cfg.get("timeout_sec", 15.0)),
            requester=requester,
        )

    if connector == "gumroad":
        token_env = str(cfg.get("token_env") or "GUMROAD_ACCESS_TOKEN")
        access_token = env_map.get(token_env) or cfg.get("access_token")
        return collect_gumroad(
            access_token=access_token,
            channel_id=pid,
            name=name,
            category=category,
            url=url,
            marginal_cost_usd=marginal_cost,
            product_id=cfg.get("product_id"),
            product_ids=cfg.get("product_ids"),
            timeout_sec=float(cfg.get("timeout_sec", 15.0)),
            requester=requester,
        )

    if connector == "store_listing":
        return collect_store_listing(
            channel_id=pid,
            name=name,
            category=category,
            url=url,
            marginal_cost_usd=marginal_cost,
            listings=cfg.get("listings", []),
            status_as_of=cfg.get("status_as_of"),
            notes=cfg.get("notes"),
        )

    if connector == "http_json":
        return collect_generic_http_json(
            channel_id=pid,
            name=name,
            category=category,
            url=url,
            marginal_cost_usd=marginal_cost,
            config=cfg,
            env=env_map,
            requester=requester,
        )

    return ChannelTelemetry(
        channel_id=pid,
        name=name,
        health="unconfigured",
        marginal_cost_usd=marginal_cost,
        cumulative_revenue_usd=0.0,
        projected_monthly_revenue_usd=0.0,
        latency_ms=0.0,
        summary=f"Unknown connector '{connector}' in products.json",
        details={"configured": False, "unknown_connector": connector},
        category=category,
        connector=connector,
        url=url,
    )


def collect_all_products(
    products_config: Dict[str, Any],
    *,
    env: Optional[Mapping[str, str]] = None,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
    sleep_fn: Callable[[float], None] = time.sleep,
    overrides: Optional[Dict[str, Any]] = None,
) -> List[ChannelTelemetry]:
    """Collect telemetry for all enabled entries in products.json."""
    results: List[ChannelTelemetry] = []
    for spec in products_config.get("products", []):
        if not isinstance(spec, dict) or not spec.get("enabled", True):
            continue
        results.append(
            collect_product(
                spec,
                env=env,
                requester=requester,
                sleep_fn=sleep_fn,
                overrides=overrides,
            )
        )
    return results
