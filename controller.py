#!/usr/bin/env python3
"""
Stage 4 Multi-Channel Integrated ROI Meta-Controller
----------------------------------------------------
Zero-third-party-dependency Python 3.9+ orchestrator that collects live health,
usage, and revenue telemetry across:
  - Stage 1: Algora 24h lightweight bounty watcher (budget_state.json)
  - Stage 2: Numerai v6.0 cloud-uploaded .pkl model (GraphQL)
  - Stage 3: CleanParse A2A Micro-API on Render (/health + /v1/admin/revenue)

Computes global & per-channel ACTIVE / CONSERVE / HIBERNATE circuit breaker states
against the $20/mo subscription target and exports:
  - artifacts/SELF_SUSTAIN_REPORT.md
  - meta_state.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors import (
    DEFAULT_NUMERAI_MODEL_ID,
    DEFAULT_STAGE3_BASE_URL,
    collect_stage1,
    collect_stage2_numerai,
    collect_stage3_micro_api,
)
from report_generator import render_markdown_report, save_outputs
from roi_engine import MetaEvaluation, evaluate_portfolio


def run_meta_controller(
    *,
    budget_file: Optional[Path] = None,
    watcher_script: Optional[Path] = None,
    numerai_model_id: str = DEFAULT_NUMERAI_MODEL_ID,
    stage3_base_url: str = DEFAULT_STAGE3_BASE_URL,
    stage3_admin_secret: Optional[str] = None,
    monthly_sub_target_usd: float = 20.0,
    fallback_reserve_usd: float = 20.0,
    state_path: Path = ROOT / "meta_state.json",
    report_path: Path = ROOT / "artifacts" / "SELF_SUSTAIN_REPORT.md",
    stage3_timeout_sec: float = 25.0,
    stage3_retries: int = 2,
    github_step_summary: Optional[Path] = None,
) -> MetaEvaluation:
    previous_state = None
    if state_path.exists():
        try:
            previous_state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            previous_state = None

    c1 = collect_stage1(budget_file=budget_file, watcher_script=watcher_script)
    c2 = collect_stage2_numerai(model_id=numerai_model_id)
    c3 = collect_stage3_micro_api(
        base_url=stage3_base_url,
        admin_secret=stage3_admin_secret,
        timeout_sec=stage3_timeout_sec,
        max_retries=stage3_retries,
    )

    evaluation = evaluate_portfolio(
        [c1, c2, c3],
        monthly_sub_target_usd=monthly_sub_target_usd,
        fallback_reserve_usd=fallback_reserve_usd,
        previous_state=previous_state,
    )

    save_outputs(evaluation, state_path=state_path, report_path=report_path)

    if github_step_summary is not None:
        try:
            with open(github_step_summary, "a", encoding="utf-8") as fh:
                fh.write(render_markdown_report(evaluation) + "\n")
        except OSError:
            pass

    print(
        f"[Meta-Controller] Global={evaluation.global_state} | "
        f"Reserve=${evaluation.effective_reserve_usd:.2f} | "
        f"Revenue=${evaluation.cumulative_revenue_usd:.4f} | "
        f"Runway={evaluation.runway_days:.1f}d | Coverage={evaluation.monthly_coverage_pct:.2f}%"
    )
    for ch in evaluation.channels:
        print(f"  - {ch.name:34s} | health={ch.health:8s} | state={ch.state:9s} | {ch.summary}")
    print(f"[Outputs] Report -> {report_path} | State -> {state_path}")
    return evaluation


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parent_budget = ROOT.parent / "budget_state.json"
    parent_watcher = ROOT.parent / "bounty_hunter_stage1.py"
    parser = argparse.ArgumentParser(description="Stage 4 Multi-Channel Integrated ROI Meta-Controller")
    parser.add_argument(
        "--budget-file",
        type=Path,
        default=Path(os.environ.get("STAGE1_BUDGET_FILE", str(parent_budget))),
    )
    parser.add_argument(
        "--watcher-script",
        type=Path,
        default=Path(os.environ.get("STAGE1_WATCHER_SCRIPT", str(parent_watcher))),
    )
    parser.add_argument(
        "--numerai-model-id",
        type=str,
        default=os.environ.get("NUMERAI_MODEL_ID", DEFAULT_NUMERAI_MODEL_ID),
    )
    parser.add_argument(
        "--stage3-url",
        type=str,
        default=os.environ.get("STAGE3_BASE_URL", DEFAULT_STAGE3_BASE_URL),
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
    parser.add_argument("--stage3-timeout", type=float, default=25.0)
    parser.add_argument("--stage3-retries", type=int, default=2)
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    summary_env = os.environ.get("GITHUB_STEP_SUMMARY")
    run_meta_controller(
        budget_file=args.budget_file,
        watcher_script=args.watcher_script,
        numerai_model_id=args.numerai_model_id,
        stage3_base_url=args.stage3_url,
        stage3_admin_secret=args.stage3_admin_secret or None,
        monthly_sub_target_usd=args.monthly_target_usd,
        fallback_reserve_usd=args.fallback_reserve_usd,
        state_path=args.state_out,
        report_path=args.report_out,
        stage3_timeout_sec=args.stage3_timeout,
        stage3_retries=args.stage3_retries,
        github_step_summary=Path(summary_env) if summary_env else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
