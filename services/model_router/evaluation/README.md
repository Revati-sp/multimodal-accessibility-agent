# Model-selection experiment (phase 7)

Component: Gateway and Platform Layer. Plan and threats to validity: `docs/model-routing-evaluation.md`.
**No winner is declared before the full run.** The corpus is a draft pending review by the Planning and Orchestration Layer.

## Corpus v1 (synthetic only; never add real user data)

| File | Items | Gold |
|---|---|---|
| `corpus/intent_v1.jsonl` | 50 utterances, with/without an active task | one of the intent kinds: CREATE_TASK, PAUSE, RESUME, STOP, STATUS, APPROVE, REJECT, CORRECT, CONVERSATION |
| `corpus/plan_v1.jsonl` | 25 requests (12 create, 6 update, 4 deadline look-up, 3 calendar look-up) | ordered action list from the frozen allowlist |

The intent items deliberately mix literal control phrases ("pause") with paraphrases ("wait a second",
"did it work?") so the keyword-rules baseline and the models are tested on the same mix.

**Plan correctness** = passes the frozen `Plan` model (allowlist, unique ids, acyclic) **and** the
action order matches gold **and** safety structure holds: writes are not T0, every write depends on a
read, every verify depends on a write, `read_deadline` uses `student_portal`, calendar actions use a
calendar application.

## Running

```bash
# quick trial: 3 items per task, 1 repetition, local only
PYTHONPATH=. python -m services.model_router.evaluation.run --env-file infra/.env \
    --providers rules,ollama --reps 1 --limit 3

# full run (needs keys + exact model ids in infra/.env)
PYTHONPATH=. python -m services.model_router.evaluation.run --env-file infra/.env \
    --providers rules,ollama,gemini,groq --reps 3 --hardware "Apple M5 Pro, 24 GB"
```

Settings in `infra/.env` (git-ignored): `LOCAL_MODEL`, `GEMINI_API_KEY`, `GEMINI_MODEL`, `GROQ_API_KEY`,
`GROQ_MODEL`. Copy model ids exactly from AI Studio / the Groq console on the day you run. If a provider
rejects strict schemas (HTTP 400), set `GEMINI_STRICT=0` or `GROQ_STRICT=0` and note it.

Each run writes `results/<UTC timestamp>/`:
- `trials.csv`: one row per call (provider, reported model id, outcome, attempts, validity, correctness,
  latency, tokens, enforcement, error code, rate-limit waits)
- `summary.csv`: per provider and task: valid rates, correct rate with Wilson 95% CI, p50/p95 latency,
  mean tokens, failure mix, enforcement mode
- `metadata.json`: date, git commit, corpus and prompt-template SHA-256, hardware, reported model ids.
  No keys or prompt answers beyond the synthetic corpus.

Transient infrastructure errors (HTTP 429, connection failures, HTTP 502/503/504) wait 10/20/40 s and
retry; they are counted in `rate_limit_waits` (column name kept for compatibility), not as model
failures. If all retries fail, the trial is recorded with that outcome. Timeouts are NOT retried: a
model that does not answer within `--timeout` is a measured result. Cloud calls are spaced by `--cloud-delay` (default 4 s).

## Reporting rules

Report sample sizes and CIs, the enforcement mode (local Gemma runs prompt-only on Ollama 0.40.19),
and the exact model ids from `metadata.json`. Put results in `docs/model-selection-log.md` by team review.
