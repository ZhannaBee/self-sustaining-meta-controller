# Stage 4: Multi-Channel Integrated ROI Meta-Controller

Zero-dependency Python 3.9+ meta-controller that monitors all 3 self-sustaining revenue channels, calculates portfolio runway against the `$20/mo` subscription target, enforces `ACTIVE / CONSERVE / HIBERNATE` circuit breakers per channel, and runs unattended once daily on GitHub Actions.

## Monitored Channels
1. **Stage 1 (`bounty_hunter_stage1.py`):** Reads `budget_state.json` reserve/spend/earned metrics & 24h watcher readiness.
2. **Stage 2 (Numerai Cloud `.pkl`):** Queries Numerai GraphQL for model `71d8744e-2d6d-4522-9720-9c70d50e9e08` (current round, live submission status, latest NCORR/NMMC scores, stake & payouts).
3. **Stage 3 (CleanParse A2A Micro-API):** Probes `https://cleanparse-a2a-api.onrender.com/health` (with cold-start wake-up retries) and `/v1/admin/revenue` (when `STAGE3_ADMIN_SECRET` is provided).

## Outputs
- `artifacts/SELF_SUSTAIN_REPORT.md`: Executive Markdown report (also appended to `$GITHUB_STEP_SUMMARY` in GitHub Actions).
- `meta_state.json`: Persistent portfolio state and rolling 90-day evaluation history.

## Local Usage & Testing
```powershell
# Run Meta-Controller live (zero third-party runtime dependencies)
python controller.py

# Include Stage 3 live revenue breakdown
$env:STAGE3_ADMIN_SECRET="<your-render-admin-secret>"
python controller.py

# Run full pytest verification suite
.\.venv\Scripts\python.exe -m pytest tests -v
```

## Unattended Daily Scheduling
Push `meta_controller_stage4/` to GitHub and configure optional repository secret `STAGE3_ADMIN_SECRET` under **Settings -> Secrets and variables -> Actions**. The workflow `.github/workflows/meta_daily_check.yml` runs automatically every day at `00:00 UTC` (09:00 KST) and can also be triggered manually via **Run workflow**.
