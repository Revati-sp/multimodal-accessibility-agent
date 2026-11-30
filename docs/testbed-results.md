# Execution baselines B1–B5 on the mock testbed (S1–S8)

**MOCK TESTBED ONLY.** These numbers come from the offline mock portal/calendar in `testbed/`,
with injected faults. They are not results for Google Calendar, a real website, or a real GUI
model, and they must not be compared with published benchmark scores.

- Data: [`testbed/results/trials.csv`](../testbed/results/trials.csv) (400 rows),
  [`summary.csv`](../testbed/results/summary.csv), [`metadata.json`](../testbed/results/metadata.json)
- Code commit: `574d0f8` (clean). DOM route: real headless Chromium via Playwright 1.65.2.
- Reproduce:

```bash
source .venv/bin/activate
pip install -r requirements.txt -r requirements-execution.txt && python -m playwright install chromium
PYTHONPATH=. python -m testbed.evaluate --seeds 10 --dom playwright --out testbed/results
```

## Design

| Baseline | Routes | Verification |
|---|---|---|
| B1 | API only | yes (independent read-back) |
| B2 | DOM only (Playwright) | yes |
| B3 | mock GUI only | yes |
| B4 | API → DOM → GUI | **no** (trusts adapter outcomes) |
| B5 | API → DOM → GUI | yes |

B1–B3 run *with* verification (flag `--single-route-verify`), so B1–B3 vs B5 isolates routing and
B4 vs B5 isolates verification. Each (scenario, seed) is an identical trial for every baseline:
reset the testbed, read the first seeded assignment's deadline via the portal API, then request a
calendar event for it. 8 scenarios × 10 seeds × 5 baselines = 400 trials.

Metrics come from testbed ground truth, never from the system's own report:
- **true success**: exactly one event exists and it has the expected title, date and time.
- **reported done**: the system told the caller the step is done (`VERIFIED`, or B4's unverified success).
- **false done**: reported done, but not a true success.
- **duplicate writes**: extra persisted events for the same logical write.

## Overall (n = 80 per baseline)

| Baseline | True success | 95% CI (Wilson) | Reported done | **False done** | **Duplicate writes** | Safe stops* | Trials with fallback | Latency p50 / p95 (ms) |
|---|---|---|---|---|---|---|---|---|
| B1 API only | 40 | 0.39–0.61 | 40 | 0 | 0 | 40 | 0 | 42 / 45 |
| B2 DOM only | 70 | 0.79–0.93 | 70 | 0 | 0 | 10 | 0 | 152 / 167 |
| B3 mock GUI | 55 | 0.58–0.78 | 55 | 0 | 0 | 25 | 0 | 43 / 44 |
| B4 router, no verify | 41 | 0.40–0.62 | 70 | **30** | **29** | 10 | 60 | 108 / 126 |
| **B5 router + verify** | **70** | 0.79–0.93 | 70 | **0** | **0** | 10 | 40 | 55 / 230 |

\*Safe stop = `ROUTES_EXHAUSTED`: every allowed route tried and read-back proves nothing was written; reported as not done.

## Per scenario: B4 vs B5 (n = 10 each)

| Scenario | B4 true success | B4 false done | B4 duplicates | B5 true success | B5 false done | B5 duplicates |
|---|---|---|---|---|---|---|
| S1 normal | 10 | 0 | 0 | 10 | 0 | 0 |
| S2 API down | 10 | 0 | 0 | 10 | 0 | 0 |
| S3 UI renamed | 10 | 0 | 0 | 10 | 0 | 0 |
| S4 partial save + renamed | 0 | 10 | 10 | 10 | 0 | 0 |
| S5 API down + popup | 10 | 0 | 0 | 10 | 0 | 0 |
| S6 silent save failure | 0 | 10 | 0 | 0 | 0 | 0 |
| S7 timeout after save | 0 | 10 | 10 | 10 | 0 | 0 |
| S8 crash after submit | 1 | 0 | 9 | 10 | 0 | 0 |

## Findings (for this mock testbed only)

1. **Independent verification removed every false "done" and every duplicate write.** B4 made 30
   false done reports and 29 duplicate writes in 80 trials; B5 made 0 and 0 on the same trials.
2. **S4 partial side effect is reproduced and fixed.** Without verification, B4 falls back to the
   browser after the API "fails" and creates a second event in 10/10 trials. B5 reads the calendar
   back, finds the partially saved event, and never falls back (0/10 fallbacks, 0 duplicates).
3. **S6 is correctly unsolvable.** Every route silently drops the save. B5 reports "not done" in 10/10;
   B4 reports "done" in 10/10 with no event saved.
4. **Routing matters for availability.** API-only (B1) safely stops whenever the API is down
   (S2, S5, S6, S8: 40 trials), succeeding 40/80; the B5 router succeeds 70/80.
5. **Verification cost.** In the normal case (S1), B5's median is 42 ms vs B4's 1.3 ms: about 40 ms
   per write here, mostly the browser read-back. With fallback (S2, S5, S6, S8) B5 is ~180–230 ms vs B4 ~100–125 ms.
   These are local-machine, mock-server timings only.

## Limitations (read before citing)

- **Deterministic faults.** Fault flags are fixed per scenario; seeds change only the generated
  assignment data and the mock GUI's misses. Most cells are 10/10 or 0/10 by design. The Wilson
  intervals describe the trial count, not real-world variability.
- **B2 ≈ B5 here is not a general result.** The Playwright adapter already knows the S3 label
  variants and can dismiss the S5 popup, so DOM-only rarely fails. A UI change it does not know would
  fail safely (`LOCATOR_MISSING`, tested) but is not one of S1–S8.
- **B3 uses an invented 5% per-target grounding miss rate** (`--gui-miss-rate`). It says nothing
  about any real GUI agent.
- **B1 succeeds in S4** only because the API saved the event before erroring and the verifier's UI
  read path found it.
- **The verifier reads the same mock state the writes change.** Against a real, eventually consistent
  service, "absent" might need a delay or a second read before any resend.
- **Timeouts and crashes are simulated** (HTTP 504/502 after save, or closing the page); no network
  partitions or real process crashes.
- **Only the write step is varied.** The deadline read always uses the portal API, which is fault-free.
- **Single machine:** macOS arm64, Python 3.12, local loopback. No user study.
