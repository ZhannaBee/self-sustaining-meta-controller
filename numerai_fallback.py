#!/usr/bin/env python3
"""Lightweight Self-Healing Numerai v6.0 Fallback Submitter.

Designed to run inside GitHub Actions (Python 3.10–3.14) whenever the primary
Numerai cloud `.pkl` runner stalls (`BEHIND`) and `NUMERAI_PUBLIC_ID` +
`NUMERAI_SECRET_KEY` secrets are available.

Key properties:
  - Zero external HTTP/SDK dependencies: uses stdlib `urllib.request` for all
    Numerai GraphQL queries, presigned S3 dataset download, and S3 CSV PUT.
  - Ultra-compact, Python-version-independent model artifact:
    `models/lgbm_v6_baseline.txt.xz` (~828 KB LZMA-compressed LightGBM booster
    text) + `models/model_meta.json`.
  - Minimal inference dependencies (imported lazily ONLY when inference runs):
    `numpy`, `pyarrow`, `lightgbm` (no pandas, scipy, numerapi, or cloudpickle).
  - Exact numeric parity (`max_abs_diff = 0.0`) with `numerai_v6_model.pkl`
    (50% OLS feature neutralization + rank-gauss + (0, 1) percentile clipping).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import lzma
import math
import os
import statistics
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors import (
    DEFAULT_NUMERAI_MODEL_ID,
    NUMERAI_GRAPHQL_URL,
    collect_stage2_numerai,
    http_json_request,
)

DEFAULT_MODEL_XZ_PATH = ROOT / "models" / "lgbm_v6_baseline.txt.xz"
DEFAULT_MODEL_META_PATH = ROOT / "models" / "model_meta.json"
DEFAULT_LIVE_DATASET = "v6.0/live.parquet"
NUMERAI_TOURNAMENT_ID = 8


def build_numerai_auth_headers(public_id: str, secret_key: str) -> Dict[str, str]:
    """Build official Numerai GraphQL Token authentication header."""
    return {"Authorization": f"Token {public_id.strip()}${secret_key.strip()}"}


def fetch_compute_pickle_status(
    *,
    model_id: str,
    public_id: str,
    secret_key: str,
    timeout_sec: float = 15.0,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
) -> Optional[List[Dict[str, Any]]]:
    """Query authenticated Numerai `computePickles(modelId)` for cloud `.pkl` diagnostics."""
    query = """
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
    _, resp = requester(
        NUMERAI_GRAPHQL_URL,
        method="POST",
        headers=build_numerai_auth_headers(public_id, secret_key),
        payload={"query": query, "variables": {"modelId": model_id}},
        timeout_sec=timeout_sec,
    )
    if resp.get("errors"):
        raise RuntimeError(f"computePickles GraphQL errors: {resp['errors']}")
    data = resp.get("data") or {}
    uploads = data.get("computePickles")
    return list(uploads) if isinstance(uploads, list) else []


def fetch_live_dataset_url(
    *,
    dataset_name: str = DEFAULT_LIVE_DATASET,
    tournament: int = NUMERAI_TOURNAMENT_ID,
    round_num: Optional[int] = None,
    timeout_sec: float = 20.0,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
) -> str:
    """Resolve the presigned S3 download URL for `v6.0/live.parquet` via public GraphQL."""
    query = """
    query($filename: String!, $round: Int, $tournament: Int) {
      dataset(filename: $filename, round: $round, tournament: $tournament)
    }
    """
    _, resp = requester(
        NUMERAI_GRAPHQL_URL,
        method="POST",
        payload={
            "query": query,
            "variables": {
                "filename": dataset_name,
                "round": round_num,
                "tournament": tournament,
            },
        },
        timeout_sec=timeout_sec,
    )
    if resp.get("errors"):
        raise RuntimeError(f"dataset URL GraphQL errors: {resp['errors']}")
    url = (resp.get("data") or {}).get("dataset")
    if not url or not isinstance(url, str):
        raise RuntimeError(f"Numerai returned empty dataset URL for {dataset_name}")
    return url


def download_binary_file(url: str, dest_path: Path, *, timeout_sec: float = 120.0) -> Path:
    """Download a binary file (e.g. live.parquet) via stdlib urllib streaming."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "self-sustaining-meta-controller/2.1"},
        method="GET",
    )
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp, open(tmp_path, "wb") as fh:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            fh.write(chunk)
    tmp_path.replace(dest_path)
    return dest_path


def http_put_bytes(
    url: str,
    data: bytes,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout_sec: float = 120.0,
) -> int:
    """Upload raw bytes via HTTP PUT using stdlib urllib."""
    req_headers = {
        "User-Agent": "self-sustaining-meta-controller/2.1",
        "Content-Type": "text/csv",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method="PUT")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return int(resp.status)


def upload_predictions_csv(
    csv_bytes: bytes,
    *,
    filename: str,
    model_id: str,
    public_id: str,
    secret_key: str,
    tournament: int = NUMERAI_TOURNAMENT_ID,
    timeout_sec: float = 60.0,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
    put_uploader: Callable[..., int] = http_put_bytes,
) -> str:
    """Upload a validated v6.0 predictions CSV to Numerai and return `submission_id`."""
    auth_headers = build_numerai_auth_headers(public_id, secret_key)

    # Step 1: Request presigned S3 upload URL
    auth_query = """
    query($filename: String!, $tournament: Int!, $modelId: String) {
      submission_upload_auth(
        filename: $filename
        tournament: $tournament
        modelId: $modelId
      ) {
        filename
        url
      }
    }
    """
    _, auth_resp = requester(
        NUMERAI_GRAPHQL_URL,
        method="POST",
        headers=auth_headers,
        payload={
            "query": auth_query,
            "variables": {
                "filename": os.path.basename(filename),
                "tournament": tournament,
                "modelId": model_id,
            },
        },
        timeout_sec=timeout_sec,
    )
    if auth_resp.get("errors"):
        raise RuntimeError(f"submission_upload_auth errors: {auth_resp['errors']}")

    upload_auth = (auth_resp.get("data") or {}).get("submission_upload_auth") or {}
    signed_url = upload_auth.get("url")
    remote_filename = upload_auth.get("filename")
    if not signed_url or not remote_filename:
        raise RuntimeError(f"Invalid submission_upload_auth response: {auth_resp}")

    # Step 2: PUT CSV payload to presigned S3 URL
    put_status = put_uploader(signed_url, csv_bytes, timeout_sec=max(timeout_sec, 120.0))
    if not (200 <= int(put_status) < 300):
        raise RuntimeError(f"S3 prediction upload failed with HTTP {put_status}")

    # Step 3: Commit submission via create_submission mutation
    create_query = """
    mutation($filename: String!, $tournament: Int!, $modelId: String) {
      create_submission(
        filename: $filename
        tournament: $tournament
        modelId: $modelId
        source: "numerapi"
      ) {
        id
      }
    }
    """
    _, create_resp = requester(
        NUMERAI_GRAPHQL_URL,
        method="POST",
        headers=auth_headers,
        payload={
            "query": create_query,
            "variables": {
                "filename": remote_filename,
                "tournament": tournament,
                "modelId": model_id,
            },
        },
        timeout_sec=timeout_sec,
    )
    if create_resp.get("errors"):
        raise RuntimeError(f"create_submission errors: {create_resp['errors']}")

    submission = (create_resp.get("data") or {}).get("create_submission") or {}
    submission_id = submission.get("id")
    if not submission_id:
        raise RuntimeError(f"create_submission returned no id: {create_resp}")
    return str(submission_id)


def _rankdata_average(values: Any) -> Any:
    """Pure-NumPy tie-averaged 1-based ranking (exact parity with scipy.stats.rankdata)."""
    import numpy as np

    arr = np.asarray(values, dtype=np.float64)
    n = len(arr)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    sorter = np.argsort(arr, kind="mergesort")
    sorted_arr = arr[sorter]
    obs = np.r_[True, sorted_arr[1:] != sorted_arr[:-1]]
    inv = np.empty(n, dtype=np.intp)
    inv[sorter] = np.arange(n, dtype=np.intp)
    dense = obs.cumsum()[inv]
    count = np.r_[np.nonzero(obs)[0], n]
    avg_ranks = 0.5 * (count[1:] + count[:-1] + 1.0)
    return avg_ranks[dense - 1]


def _rank_gauss(values: Any) -> Any:
    """Rank-gauss transform using stdlib NormalDist.inv_cdf (zero scipy dependency)."""
    import numpy as np

    n = len(values)
    ranks = (_rankdata_average(values) - 0.5) / n
    nd = statistics.NormalDist()
    return np.array([nd.inv_cdf(float(p)) for p in ranks], dtype=np.float64)


def load_compressed_booster_text(model_path: Path) -> str:
    """Load plain UTF-8 or `.xz`-compressed LightGBM model text with LF normalization."""
    if not model_path.exists():
        raise FileNotFoundError(f"Model artifact not found: {model_path}")
    raw = model_path.read_bytes()
    text = lzma.decompress(raw).decode("utf-8") if model_path.suffix == ".xz" else raw.decode("utf-8")
    return text.replace("\r\n", "\n")


def format_and_validate_submission_csv(
    tickers: Sequence[str],
    signals: Sequence[float],
) -> Tuple[bytes, Dict[str, Any]]:
    """Build & strictly validate Numerai v6.0 submission CSV (`numerai_ticker,signal`)."""
    n = len(tickers)
    if n == 0 or n != len(signals):
        raise ValueError(f"Invalid prediction shape: tickers={n}, signals={len(signals)}")

    seen: set[str] = set()
    pred_min = float("inf")
    pred_max = float("-inf")
    pred_sum = 0.0

    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["numerai_ticker", "signal"])

    for ticker_raw, val_raw in zip(tickers, signals):
        if ticker_raw is None or str(ticker_raw).strip() == "":
            raise ValueError("Missing/empty numerai_ticker encountered in predictions")
        ticker = str(ticker_raw)
        if ticker in seen:
            raise ValueError(f"Duplicate numerai_ticker encountered: {ticker}")
        seen.add(ticker)

        val = float(val_raw)
        if not math.isfinite(val) or not (0.0 < val < 1.0):
            raise ValueError(f"Signal value out of strict (0, 1) bounds for {ticker}: {val}")
        if val < pred_min:
            pred_min = val
        if val > pred_max:
            pred_max = val
        pred_sum += val
        writer.writerow([ticker, f"{val:.12g}"])

    csv_bytes = buf.getvalue().encode("utf-8")
    stats_out = {
        "n_rows": n,
        "pred_min": round(pred_min, 6),
        "pred_max": round(pred_max, 6),
        "pred_mean": round(pred_sum / n, 6),
        "csv_bytes": len(csv_bytes),
    }
    return csv_bytes, stats_out


def predict_live_parquet(
    live_parquet_path: Path,
    *,
    model_xz_path: Path = DEFAULT_MODEL_XZ_PATH,
    model_meta_path: Path = DEFAULT_MODEL_META_PATH,
) -> Tuple[List[str], List[float], Dict[str, Any]]:
    """Run lightweight LightGBM + 50% OLS neutralization on `v6.0/live.parquet`.

    Requires ONLY `numpy`, `pyarrow`, and `lightgbm` (imported lazily here).
    """
    import lightgbm as lgb
    import numpy as np
    import pyarrow.parquet as pq

    meta = json.loads(model_meta_path.read_text(encoding="utf-8"))
    feature_cols: List[str] = [str(c) for c in meta["feature_cols"]]
    cat_cols: List[str] = [str(c) for c in meta.get("cat_cols") or []]
    cat_maps: Dict[str, List[str]] = {
        str(k): [str(v) for v in vals] for k, vals in (meta.get("category_maps") or {}).items()
    }
    neut_cols: List[str] = [str(c) for c in meta.get("neutralize_cols") or []]
    neut_prop = float(meta.get("neutralize_proportion", 0.5))

    needed_cols = list(dict.fromkeys(["numerai_ticker", "date"] + feature_cols + neut_cols))
    schema_names = set(pq.read_schema(live_parquet_path).names)
    read_cols = [c for c in needed_cols if c in schema_names]
    missing_feats = [c for c in feature_cols if c not in schema_names]
    if missing_feats:
        raise ValueError(f"live.parquet missing required features: {missing_feats[:5]}")
    if "numerai_ticker" not in schema_names:
        raise ValueError("live.parquet missing required 'numerai_ticker' column")

    table = pq.read_table(live_parquet_path, columns=read_cols)
    n = table.num_rows
    if n == 0:
        raise ValueError("live.parquet contains 0 rows")

    # Build float32 feature matrix with integer-encoded categoricals matching training map
    X = np.empty((n, len(feature_cols)), dtype=np.float32)
    cat_col_set = set(cat_cols)
    for j, col in enumerate(feature_cols):
        if col in cat_col_set:
            cats = cat_maps[col]
            cat_to_idx = {c: i for i, c in enumerate(cats)}
            missing_idx = cat_to_idx.get("__MISSING__", len(cats) - 1)
            vals = table[col].to_pylist()
            X[:, j] = [
                cat_to_idx.get(str(v) if v is not None else "__MISSING__", missing_idx)
                for v in vals
            ]
        else:
            X[:, j] = table[col].to_numpy(zero_copy_only=False).astype(np.float32, copy=False)

    model_str = load_compressed_booster_text(model_xz_path)
    booster = lgb.Booster(model_str=model_str)
    raw_preds = np.asarray(booster.predict(X), dtype=np.float64)

    active_neut_cols = [c for c in neut_cols if c in schema_names]
    E_full = (
        np.column_stack(
            [
                np.nan_to_num(
                    table[c].to_numpy(zero_copy_only=False).astype(np.float64, copy=False),
                    nan=0.0,
                )
                for c in active_neut_cols
            ]
        )
        if (neut_prop > 0.0 and active_neut_cols)
        else None
    )

    def _postprocess_slice(pos: Any) -> Any:
        m = len(pos)
        gauss = _rank_gauss(raw_preds[pos])
        if E_full is not None:
            E_sub = E_full[pos]
            E_aug = np.hstack([E_sub, np.ones((m, 1), dtype=np.float64)])
            coef, *_ = np.linalg.lstsq(E_aug, gauss, rcond=None)
            score = gauss - neut_prop * (E_aug @ coef)
        else:
            score = gauss
        final_ranks = (_rankdata_average(score) - 0.5) / m
        return np.clip(final_ranks, 1e-6, 1.0 - 1e-6)

    final_preds = np.empty(n, dtype=np.float64)
    if "date" in schema_names:
        dates = [str(d) for d in table["date"].to_pylist()]
        unique_dates = list(dict.fromkeys(dates))
        if len(unique_dates) > 1:
            by_date: Dict[str, List[int]] = {d: [] for d in unique_dates}
            for idx_row, d_val in enumerate(dates):
                by_date[d_val].append(idx_row)
            for idx_list in by_date.values():
                pos = np.asarray(idx_list, dtype=np.intp)
                final_preds[pos] = _postprocess_slice(pos)
        else:
            final_preds[:] = _postprocess_slice(np.arange(n, dtype=np.intp))
        live_date = unique_dates[-1]
    else:
        final_preds[:] = _postprocess_slice(np.arange(n, dtype=np.intp))
        live_date = None

    tickers = [str(t) for t in table["numerai_ticker"].to_pylist()]
    return tickers, final_preds.tolist(), {
        "n_rows": n,
        "live_date": live_date,
        "n_features": len(feature_cols),
        "neutralize_proportion": neut_prop,
    }


def run_numerai_fallback_submission(
    *,
    model_id: str,
    public_id: str,
    secret_key: str,
    current_round: Optional[int] = None,
    model_xz_path: Path = DEFAULT_MODEL_XZ_PATH,
    model_meta_path: Path = DEFAULT_MODEL_META_PATH,
    live_parquet_path: Optional[Path] = None,
    dataset_name: str = DEFAULT_LIVE_DATASET,
    dry_run: bool = False,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
    downloader: Callable[..., Path] = download_binary_file,
    put_uploader: Callable[..., int] = http_put_bytes,
    predictor: Optional[Callable[..., Tuple[List[str], List[float], Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Download `v6.0/live.parquet`, run lightweight inference, validate, and submit."""
    t0 = time.perf_counter()
    pred_fn = predictor or predict_live_parquet

    with tempfile.TemporaryDirectory(prefix="numerai_fallback_") as tmp_dir:
        if live_parquet_path is None:
            dataset_url = fetch_live_dataset_url(
                dataset_name=dataset_name,
                requester=requester,
            )
            parquet_file = Path(tmp_dir) / "live.parquet"
            downloader(dataset_url, parquet_file)
        else:
            parquet_file = Path(live_parquet_path)

        tickers, signals, infer_meta = pred_fn(
            parquet_file,
            model_xz_path=model_xz_path,
            model_meta_path=model_meta_path,
        )
        csv_bytes, csv_stats = format_and_validate_submission_csv(tickers, signals)

        round_tag = f"r{current_round}" if current_round is not None else "live"
        filename = f"fallback_{round_tag}_predictions.csv"

        if dry_run:
            submission_id = "dry-run-no-upload"
        else:
            submission_id = upload_predictions_csv(
                csv_bytes,
                filename=filename,
                model_id=model_id,
                public_id=public_id,
                secret_key=secret_key,
                requester=requester,
                put_uploader=put_uploader,
            )

    elapsed = round(time.perf_counter() - t0, 2)
    return {
        "attempted": True,
        "succeeded": True,
        "dry_run": dry_run,
        "submission_id": submission_id,
        "round_number": current_round,
        "live_date": infer_meta.get("live_date"),
        "n_rows": csv_stats["n_rows"],
        "pred_min": csv_stats["pred_min"],
        "pred_max": csv_stats["pred_max"],
        "pred_mean": csv_stats["pred_mean"],
        "elapsed_sec": elapsed,
        "error": None,
    }


def check_fallback_needed(
    *,
    model_id: str = DEFAULT_NUMERAI_MODEL_ID,
    env: Optional[Mapping[str, str]] = None,
    requester: Callable[..., tuple[int, Dict[str, Any]]] = http_json_request,
) -> Dict[str, Any]:
    """Zero-dependency preflight check used by GitHub Actions to decide if fallback deps are needed."""
    env_map = env if env is not None else os.environ
    public_id = (env_map.get("NUMERAI_PUBLIC_ID") or "").strip()
    secret_key = (env_map.get("NUMERAI_SECRET_KEY") or "").strip()
    has_secrets = bool(public_id and secret_key)

    if not has_secrets:
        return {
            "needs_fallback": False,
            "reason": "missing_numerai_secrets",
            "has_secrets": False,
        }

    tel = collect_stage2_numerai(model_id=model_id, channel_id="numerai_v6", requester=requester)
    if tel.health == "degraded" and tel.details.get("submitted_current_round") is False:
        return {
            "needs_fallback": True,
            "reason": f"behind_current_round(current={tel.details.get('current_round')}, latest={tel.details.get('latest_submitted_round')})",
            "has_secrets": True,
            "current_round": tel.details.get("current_round"),
            "latest_submitted_round": tel.details.get("latest_submitted_round"),
        }
    return {
        "needs_fallback": False,
        "reason": f"health={tel.health}",
        "has_secrets": True,
        "current_round": tel.details.get("current_round"),
        "latest_submitted_round": tel.details.get("latest_submitted_round"),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Numerai v6.0 Self-Healing Fallback Submitter")
    parser.add_argument(
        "--check-needed",
        action="store_true",
        help="Check whether Numerai is BEHIND and secrets are available (prints JSON & writes GITHUB_OUTPUT)",
    )
    parser.add_argument(
        "--model-id",
        type=str,
        default=os.environ.get("NUMERAI_MODEL_ID") or DEFAULT_NUMERAI_MODEL_ID,
    )
    parser.add_argument("--live-parquet", type=Path, default=None)
    parser.add_argument("--model-xz", type=Path, default=DEFAULT_MODEL_XZ_PATH)
    parser.add_argument("--model-meta", type=Path, default=DEFAULT_MODEL_META_PATH)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.check_needed:
        info = check_fallback_needed(model_id=args.model_id)
        print(json.dumps(info, ensure_ascii=False))
        gh_out = os.environ.get("GITHUB_OUTPUT")
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as fh:
                fh.write(f"needs_fallback={'true' if info['needs_fallback'] else 'false'}\n")
        return 0

    public_id = (os.environ.get("NUMERAI_PUBLIC_ID") or "").strip()
    secret_key = (os.environ.get("NUMERAI_SECRET_KEY") or "").strip()
    if not args.dry_run and (not public_id or not secret_key):
        print(
            "[Numerai Fallback] Missing NUMERAI_PUBLIC_ID or NUMERAI_SECRET_KEY.",
            file=sys.stderr,
        )
        return 2

    res = run_numerai_fallback_submission(
        model_id=args.model_id,
        public_id=public_id or "dry-run",
        secret_key=secret_key or "dry-run",
        model_xz_path=args.model_xz,
        model_meta_path=args.model_meta,
        live_parquet_path=args.live_parquet,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
