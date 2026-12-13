# Realistic failure trials

Three instructions the mock planner already refuses, run once through local Gemma 4.
The portal is seed 1. The calendar is the mock testbed. No approval is sent, and
`ACCESSPILOT_LIVE_GOOGLE` is not set. The runner uses ports 8210 and 8211 so it does
not reset the demo portal on 8100 or the live Google gateway on 8101.

The runner stops before creating a task unless `/health/ready` reports live
`gemma4:e4b` and routers `mock_calendar` and `student_portal` only.

```bash
PYTHONPATH=. .venv/bin/python experiments/realistic_tasks/run_failure_trials.py
```

Each run writes `results/<utc-timestamp>/` with `metadata.json`, `trials.json`,
`summary.md`, and the two server logs. Instructions are not changed after a failure.
