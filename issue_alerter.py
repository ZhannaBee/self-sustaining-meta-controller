#!/usr/bin/env python3
"""Deduplicated GitHub Issue Alerter for Persistent Error/Critical Failures.

Inspects `docs/data/dashboard.json` AFTER self-healing runs:
  - Filters unresolved events with severity in {"error", "critical"}.
  - If any remain: ensures at most ONE open GitHub Issue per affected incident
    using label `auto-alert` and embedded HTML fingerprint/channel markers
    (preventing duplicate alert emails on recurring 6-hour runs).
  - If zero remain: automatically closes any open `auto-alert` issue with a
    recovery comment so future incidents generate a fresh email notification.

Zero third-party dependencies (pure Python stdlib `urllib.request`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

GITHUB_API_BASE = "https://api.github.com"
ALERT_LABEL = "auto-alert"
ALERT_SEVERITIES = frozenset({"error", "critical"})


def extract_persistent_errors(dashboard: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Return unresolved `error` and `critical` events from dashboard.json."""
    errors = dashboard.get("errors") or []
    result: List[Dict[str, Any]] = []
    for err in errors:
        if not isinstance(err, dict):
            continue
        if err.get("resolved", False):
            continue
        sev = str(err.get("severity") or "").strip().lower()
        if sev in ALERT_SEVERITIES:
            result.append(err)
    return result


def compute_channel_signature(errors: List[Dict[str, Any]]) -> str:
    """Stable comma-separated list of affected channel_ids for deduplication."""
    channels = sorted({str(e.get("channel_id") or "unknown").strip() for e in errors})
    return ",".join(channels)


def compute_incident_fingerprint(errors: List[Dict[str, Any]]) -> str:
    """Deterministic 12-char SHA-256 fingerprint for an active error set."""
    canonical = sorted(
        (
            str(e.get("channel_id") or "").strip(),
            str(e.get("severity") or "").strip().lower(),
            str(e.get("source") or "").strip().lower(),
            str(e.get("message") or "").strip(),
        )
        for e in errors
    )
    payload = json.dumps(canonical, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:12]


def format_alert_issue(
    errors: List[Dict[str, Any]],
    dashboard: Mapping[str, Any],
    *,
    run_url: Optional[str] = None,
) -> tuple[str, str, str, str]:
    """Build (title, body, fingerprint, channel_sig) for a persistent failure issue."""
    fp = compute_incident_fingerprint(errors)
    ch_sig = compute_channel_signature(errors)
    channel_names = sorted({str(e.get("channel_name") or e.get("channel_id") or "unknown") for e in errors})
    sev_tags = sorted({str(e.get("severity") or "error").upper() for e in errors})

    title_channels = ", ".join(channel_names[:3])
    if len(channel_names) > 3:
        title_channels += f" (+{len(channel_names) - 3})"
    title = f"[Self-Healing Alert] {'/'.join(sev_tags)}: {title_channels}"

    generated_at = str(dashboard.get("generated_at_utc") or "unknown")
    global_info = dashboard.get("global") or {}
    global_state = str(global_info.get("state") or "UNKNOWN")

    lines: List[str] = [
        "## Persistent Error/Critical Failure After Self-Healing",
        "",
        f"- **Detected (UTC):** `{generated_at}`",
        f"- **Global Circuit Breaker:** `{global_state}`",
        f"- **Unresolved Error/Critical Count:** `{len(errors)}`",
        f"- **Affected Channels:** `{ch_sig}`",
    ]
    if run_url:
        lines.append(f"- **Workflow Run:** {run_url}")

    lines.extend(
        [
            "",
            "### Active Failures",
            "",
            "| Severity | Channel | Source | HTTP | Message |",
            "| :---: | :--- | :---: | :---: | :--- |",
        ]
    )
    for err in errors:
        sev = str(err.get("severity") or "error").upper()
        cname = str(err.get("channel_name") or err.get("channel_id") or "unknown").replace("|", r"\|")
        src = str(err.get("source") or "unknown").replace("|", r"\|")
        code = str(err.get("status_code")) if err.get("status_code") is not None else "-"
        msg = str(err.get("message") or "").replace("|", r"\|").replace("\n", " ")
        lines.append(f"| **{sev}** | `{cname}` | `{src}` | `{code}` | {msg} |")

    # Include self-healing diagnostics if present on affected channels
    ch_map = {
        str(c.get("id")): c
        for c in (dashboard.get("channels") or [])
        if isinstance(c, dict)
    }
    healing_notes: List[str] = []
    for cid in sorted({str(e.get("channel_id") or "") for e in errors}):
        ch_obj = ch_map.get(cid)
        if not ch_obj:
            continue
        sh = (ch_obj.get("metrics") or {}).get("self_healing")
        if isinstance(sh, dict):
            healing_notes.append(
                f"- `{cid}`: status=`{sh.get('status')}`, attempted=`{sh.get('attempted')}`, "
                f"error=`{sh.get('error')}`"
            )
    if healing_notes:
        lines.extend(["", "### Self-Healing Attempt Diagnostics", ""] + healing_notes)

    lines.extend(
        [
            "",
            "---",
            "_This issue was automatically created by `meta_daily_check.yml` so GitHub sends an email alert. "
            "Duplicate issues for the same open incident are suppressed, and this issue will auto-close once all "
            "`error`/`critical` failures clear._",
            "",
            f"<!-- meta-alert-fingerprint:{fp} -->",
            f"<!-- meta-alert-channels:{ch_sig} -->",
        ]
    )
    return title, "\n".join(lines), fp, ch_sig


def github_api_request(
    url: str,
    *,
    method: str = "GET",
    token: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 20.0,
) -> tuple[int, Any]:
    """Minimal stdlib GitHub REST API v3 client."""
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "self-sustaining-meta-controller/2.1",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data_bytes = None
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return int(resp.status), json.loads(raw) if raw.strip() else {}


def _ensure_label_exists(
    repo: str,
    token: str,
    api_fn: Callable[..., tuple[int, Any]],
) -> None:
    """Create the `auto-alert` label if missing (ignores 422 already-exists)."""
    try:
        api_fn(
            f"{GITHUB_API_BASE}/repos/{repo}/labels",
            method="POST",
            token=token,
            payload={
                "name": ALERT_LABEL,
                "color": "d73a4a",
                "description": "Automated self-healing persistent error/critical alert",
            },
        )
    except urllib.error.HTTPError as exc:
        if exc.code not in (422, 403):
            raise
    except Exception:
        pass


def sync_persistent_error_issues(
    dashboard: Mapping[str, Any],
    *,
    repo: str,
    token: str,
    run_url: Optional[str] = None,
    dry_run: bool = False,
    api_fn: Callable[..., tuple[int, Any]] = github_api_request,
) -> Dict[str, Any]:
    """Create a deduplicated GitHub Issue if persistent error/critical errors exist; close on recovery."""
    persistent = extract_persistent_errors(dashboard)
    open_url = (
        f"{GITHUB_API_BASE}/repos/{repo}/issues"
        f"?state=open&labels={urllib.parse.quote(ALERT_LABEL)}&per_page=50"
    )

    if dry_run:
        if persistent:
            title, _, fp, ch_sig = format_alert_issue(persistent, dashboard, run_url=run_url)
            return {
                "action": "dry_run_would_alert",
                "persistent_error_count": len(persistent),
                "fingerprint": fp,
                "channels": ch_sig,
                "title": title,
            }
        return {"action": "dry_run_healthy", "persistent_error_count": 0}

    _, open_items = api_fn(open_url, method="GET", token=token)
    open_issues = [
        item
        for item in (open_items if isinstance(open_items, list) else [])
        if isinstance(item, dict) and "pull_request" not in item
    ]

    # Recovery path: no persistent error/critical issues remain -> auto-close open alert issues
    if not persistent:
        closed_numbers: List[int] = []
        generated_at = str(dashboard.get("generated_at_utc") or "now")
        for issue in open_issues:
            num = int(issue["number"])
            api_fn(
                f"{GITHUB_API_BASE}/repos/{repo}/issues/{num}/comments",
                method="POST",
                token=token,
                payload={
                    "body": (
                        f"Auto-resolved at `{generated_at}`: 0 persistent `error`/`critical` "
                        "failures remain after the latest self-healing check."
                    )
                },
            )
            api_fn(
                f"{GITHUB_API_BASE}/repos/{repo}/issues/{num}",
                method="PATCH",
                token=token,
                payload={"state": "closed"},
            )
            closed_numbers.append(num)
        return {
            "action": "closed_recovered" if closed_numbers else "noop_healthy",
            "persistent_error_count": 0,
            "closed_issues": closed_numbers,
        }

    # Persistent failure path: deduplicate against open `auto-alert` issues
    title, body, fp, ch_sig = format_alert_issue(persistent, dashboard, run_url=run_url)
    fp_marker = f"<!-- meta-alert-fingerprint:{fp} -->"
    ch_marker = f"<!-- meta-alert-channels:{ch_sig} -->"

    for issue in open_issues:
        existing_body = str(issue.get("body") or "")
        num = int(issue["number"])
        if fp_marker in existing_body:
            return {
                "action": "skipped_duplicate",
                "reason": "exact_fingerprint_open",
                "issue_number": num,
                "fingerprint": fp,
                "channels": ch_sig,
                "persistent_error_count": len(persistent),
            }
        if ch_marker in existing_body:
            return {
                "action": "skipped_duplicate",
                "reason": "same_channels_open",
                "issue_number": num,
                "fingerprint": fp,
                "channels": ch_sig,
                "persistent_error_count": len(persistent),
            }

    _ensure_label_exists(repo, token, api_fn)
    _, created = api_fn(
        f"{GITHUB_API_BASE}/repos/{repo}/issues",
        method="POST",
        token=token,
        payload={
            "title": title,
            "body": body,
            "labels": [ALERT_LABEL],
        },
    )
    return {
        "action": "created_issue",
        "issue_number": created.get("number") if isinstance(created, dict) else None,
        "issue_url": created.get("html_url") if isinstance(created, dict) else None,
        "fingerprint": fp,
        "channels": ch_sig,
        "persistent_error_count": len(persistent),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create deduplicated GitHub Issue alerts for persistent error/critical failures"
    )
    parser.add_argument(
        "--dashboard",
        type=Path,
        default=Path(__file__).resolve().parent / "docs" / "data" / "dashboard.json",
    )
    parser.add_argument("--repo", type=str, default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not args.dashboard.exists():
        print(f"[Issue Alerter] Dashboard file not found: {args.dashboard}", file=sys.stderr)
        return 1

    dashboard = json.loads(args.dashboard.read_text(encoding="utf-8"))
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    repo = args.repo.strip()

    server_url = (os.environ.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
    run_id = (os.environ.get("GITHUB_RUN_ID") or "").strip()
    run_url = f"{server_url}/{repo}/actions/runs/{run_id}" if (repo and run_id) else None

    if not args.dry_run and (not token or not repo):
        persistent = extract_persistent_errors(dashboard)
        print(
            json.dumps(
                {
                    "action": "skipped_no_github_context",
                    "persistent_error_count": len(persistent),
                },
                ensure_ascii=False,
            )
        )
        return 0

    result = sync_persistent_error_issues(
        dashboard,
        repo=repo or "owner/repo",
        token=token,
        run_url=run_url,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
