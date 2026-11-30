#!/usr/bin/env python3
"""
Unified Portfolio Revenue & Error Control Meta-Controller (Plugin-Driven)
-------------------------------------------------------------------------
Zero-third-party-dependency Python 3.9+ orchestrator that dynamically loads
product channels from `products.json` and collects live health, revenue,
and error telemetry across:
  - Numerai v6.0 Cloud Model (GraphQL)
  - 1호기 CleanParse A2A Micro-API (/health + /v1/admin/revenue)
  - 2호기 Apify SaaS Monitor (Apify v2 API: runs, errors, users, PPE revenue)
  - 3호기 Gumroad 템플릿 팩 (Gumroad v2 API: sales count & cumulative USD)
  - Any future product added declaratively to `products.json`

Outputs:
  - docs/data/dashboard.json  (consumed by GitHub Pages docs/index.html)
  - meta_state.json           (persistent circuit-breaker state & run history)
  - artifacts/SELF_SUSTAIN_REPORT.md
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors import (
    DEFAULT_NUMERAI_MODEL_ID,
    DEFAULT_STAGE3_BASE_URL,
    collect_all_products,
    http_json_request,
    load_products_config,
)
from report_generator import render_markdown_report, save_outputs
from roi_engine import MetaEvaluation, evaluate_portfolio


def run_meta_controller(
    *,
    products_path: Path = ROOT / "products.json",
    numerai_model_id: Optional[str] = None,
    stage3_base_url: Optional[str] = None,
    stage3_admin_secret: Optional[str] = None,
    monthly_sub_target_usd: Optional[float] = None,
    fallback_reserve_usd: Optional[float] = None,
    state_path: Path = ROOT / "meta_state.json",
    report_path: Path = ROOT / "artifacts" / "SELF_SUSTAIN_REPORT.md",
    dashboard_path: Path = ROOT / "docs" / "data" / "dashboard.json",
    stage3_timeout_sec: float = 25.0,
    stage3_retries: int = 2,
    github_step_summary: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
) -> MetaEvaluation:
    previous_state = None
    if state_path.exists():
        try:
            previous_state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            previous_state = None

    products_cfg = load_products_config(products_path)
    target_usd = (
        monthly_sub_target_usd
        if monthly_sub_target_usd is not None
        else float(products_cfg.get("monthly_goal_usd", 20.0))
    )
    reserve_usd = (
        fallback_reserve_usd
        if fallback_reserve_usd is not None
        else float(products_cfg.get("fallback_reserve_usd", 20.0))
    )

    overrides: Dict[str, Any] = {
        "stage3_timeout_sec": stage3_timeout_sec,
        "stage3_retries": stage3_retries,
    }
    if numerai_model_id:
        overrides["numerai_model_id"] = numerai_model_id
    if stage3_base_url:
        overrides["stage3_base_url"] = stage3_base_url
    if stage3_admin_secret is not None:
        overrides["stage3_admin_secret"] = stage3_admin_secret

    channels = collect_all_products(
        products_cfg,
        env=env,
        requester=requester,
        overrides=overrides,
    )

    evaluation = evaluate_portfolio(
        channels,
        monthly_sub_target_usd=target_usd,
        fallback_reserve_usd=reserve_usd,
        previous_state=previous_state,
    )

    save_outputs(
        evaluation,
        state_path=state_path,
        report_path=report_path,
        dashboard_path=dashboard_path,
    )

    if github_step_summary is not None:
        try:
            with open(github_step_summary, "a", encoding="utf-8") as fh:
                fh.write(render_markdown_report(evaluation) + "\n")
        except OSError:
            pass

    print(
        f"[Meta-Controller] Global={evaluation.global_state} | "
        f"Revenue=${evaluation.cumulative_revenue_usd:.4f} | "
        f"Goal={evaluation.monthly_coverage_pct:.2f}% of ${evaluation.monthly_sub_target_usd:.2f} | "
        f"Errors={len(evaluation.errors)}"
    )
    for ch in evaluation.channels:
        print(f"  - {ch.name:30s} | health={ch.health:12s} | state={ch.state:12s} | {ch.summary}")
    print(f"[Outputs] Dashboard -> {dashboard_path} | Report -> {report_path} | State -> {state_path}")
    return evaluation


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Unified Portfolio Revenue & Error Control Meta-Controller")
    parser.add_argument(
        "--products-file",
        type=Path,
        default=Path(os.environ.get("PRODUCTS_CONFIG_FILE", str(ROOT / "products.json"))),
    )
    parser.add_argument(
        "--numerai-model-id",
        type=str,
        default=os.environ.get("NUMERAI_MODEL_ID", ""),
    )
    parser.add_argument(
        "--stage3-url",
        type=str,
        default=os.environ.get("STAGE3_BASE_URL", ""),
    )
    parser.add_argument(
        "--stage3-admin-secret",
        type=str,
        default=os.environ.get("STAGE3_ADMIN_SECRET", ""),
    )
    parser.add_argument(
        "--monthly-target-usd",
        type=float,
        default=float(os.environ.get("MONTHLY_SUB_TARGET_USD", "20.0")),
    )
    parser.add_argument(
        "--fallback-reserve-usd",
        type=float,
        default=float(os.environ.get("FALLBACK_RESERVE_USD", "20.0")),
    )
    parser.add_argument("--state-out", type=Path, default=ROOT / "meta_state.json")
    parser.add_argument("--report-out", type=Path, default=ROOT / "artifacts" / "SELF_SUSTAIN_REPORT.md")
    parser.add_argument("--dashboard-out", type=Path, default=ROOT / "docs" / "data" / "dashboard.json")
    parser.add_argument("--stage3-timeout", type=float, default=25.0)
    parser.add_argument("--stage3-retries", type=int, default=2)
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    summary_env = os.environ.get("GITHUB_STEP_SUMMARY")
    run_meta_controller(
        products_path=args.products_file,
        numerai_model_id=args.numerai_model_id or None,
        stage3_base_url=args.stage3_url or None,
        stage3_admin_secret=args.stage3_admin_secret or None,
        monthly_sub_target_usd=args.monthly_target_usd,
        fallback_reserve_usd=args.fallback_reserve_usd,
        state_path=args.state_out,
        report_path=args.report_out,
        dashboard_path=args.dashboard_out,
        stage3_timeout_sec=args.stage3_timeout,
        stage3_retries=args.stage3_retries,
        github_step_summary=Path(summary_env) if summary_env else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
