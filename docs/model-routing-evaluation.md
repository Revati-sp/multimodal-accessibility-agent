# Model routing: rules, providers and evaluation plan

Component: Gateway and Platform Layer (`services/model_router/`). Code: `providers.py`, `router.py`. Tests:
`tests/platform/test_model_router.py` (offline), `test_model_router_live.py` (opt-in).

**No provider or model has been selected.** Section 5 is a single smoke request, not a result.
Measured comparisons go in `docs/model-selection-log.md` only after the experiment in section 4.

## 1. Interface

```python
from services.model_router.router import build_router_from_env
router = build_router_from_env()
result = router.infer(role='intent', prompt=text, json_schema=IntentModel, privacy='private', timeout_s=20)
result.parsed    # validated output (Pydantic instance, or dict for a JSON-schema dict)
result.records   # one InferenceRecord per attempt
```

Matches `model_router.infer(role, prompt, json_schema, privacy_policy)` in `docs/api-contracts.md`.
The output is a **suggestion**. Callers still authorize, dispatch and verify deterministically; the
router never decides risk tiers, approvals or task state.

## 2. Routing rules (deterministic, no model involved)

| Privacy | Candidates, in order | If none available |
|---|---|---|
| `private` (**default**) | local providers only | `RoutingRefused`, nothing sent |
| `restricted` | local providers only | `RoutingRefused` |
| unknown value | none | `RoutingRefused` (fail closed) |
| `public`, role `intent` / `interrupt` | local; cloud only if `ALLOW_CLOUD_FALLBACK=1` (or no local exists) | `InferenceFailed` |
| `public`, other roles (e.g. `planner`) | cloud, then local | `InferenceFailed` |

Per provider: up to 2 attempts when the output is invalid (1 retry), then the next provider.
Timeout, connection failure, HTTP 429 or 5xx: next provider. HTTP 4xx (other than 429): our request
is wrong for that provider, so don't retry it. Tests assert that a cloud provider is **never called**
for private/restricted content, even when cloud fallback is enabled.

**Who sets privacy?** The caller (orchestrator/intent code), based on what the prompt contains. Rule
of thumb: anything with user text, page content or calendar data is `private` unless the team decides
otherwise for test data.

## 3. Providers

| Provider | Location | Format enforcement | Notes |
|---|---|---|---|
| `MockModelProvider` | local | n/a | only provider in `MODEL_MODE=mock`; no network |
| `OllamaProvider` | local | tries `format`=JSON schema; on HTTP 501 falls back to schema-in-instructions (`enforcement=prompt`) and remembers | `OLLAMA_THINK=false` asks reasoning models to skip thinking |
| `OpenAICompatibleProvider` | cloud | `response_format: json_schema` (strict) | any provider with an OpenAI-compatible `/chat/completions`; verify each provider's docs and strict-schema rules first |

Every reply is validated against the schema (Pydantic or `jsonschema`) regardless of enforcement.
The only clean-up is removing one surrounding ```` ```json ```` fence; prose, extra fields or wrong
types fail validation. That failure rate is a **measurement**, not something to repair away.

## 4. Evaluation plan (run on 2026-12-01; results in §5)

**Goal:** compare two hosted structured-output models and at least one local model on **the same**
task corpus, with identical prompts and schemas. Decide by evidence, not vendor benchmarks.

**Candidates (proposed, subject to team agreement and API access):**

| Slot | Candidate | Why |
|---|---|---|
| Cloud A | a Gemini Flash-class model via Google AI Studio | has a free tier |
| Cloud B | an open model on Groq with JSON-schema support | has a free tier |
| Local A | `gemma4:e4b` via Ollama | installed; 24 GB Mac |
| Local B (optional) | a ~4B Qwen 3.5 model via Ollama | second local family |

Exact model IDs, API versions and prices are recorded **on the day of the run**. Free tiers can use
prompts to improve the provider's products (Google's pricing page says so for Gemini's free tier,
as read 2026-11-29), so the corpus must contain **synthetic data only**.

**Corpus** (agreed with the Planning and Orchestration Layer; its intent/planner schemas are the targets):

1. Intent: ~50 short synthetic user utterances with gold labels (create/update reminder, pause, stop,
   correct, status, out-of-scope), including ambiguous and adversarial ones.
2. Planning: ~25 instructions with gold constraints (deadline, title, timezone) whose output must
   validate as a `Plan` (allowlisted actions, acyclic dependencies).
3. Seeded and versioned in the repo (e.g. `tests/platform/corpus/`), so every model sees identical inputs.

**Procedure:** fixed prompt templates (record their SHA-256; `InferenceRecord.prompt_sha256` and
`schema_sha256` do this per call), temperature 0, same timeout, N = 3 repetitions per item, warm-up
call excluded, run on the same machine and network. Local runs are on Apple M5 Pro, 24 GB.

**Metrics per candidate:**

| Metric | Source |
|---|---|
| schema-valid rate (first attempt; after 1 retry) | `InferenceRecord.outcome`, `attempt` |
| task correctness (intent accuracy; plan constraint match) | compare `parsed` with gold labels |
| latency median and p95 | `latency_ms` |
| tokens in/out per item; cost (only with configured prices) | `input_tokens`, `output_tokens`, `estimated_cost_usd` |
| failure mix (timeout, unavailable, rejected, invalid_output) | `outcome`, `error_code` |
| enforcement mode | `enforcement` (schema / prompt), **must be reported**: prompt-only is a handicap |

Report sample sizes and, where justified, confidence intervals (e.g. Wilson interval for rates).

**Threats to validity:** local models run with `enforcement=prompt` on this Ollama build while cloud
models use provider-side schema enforcement; free-tier rate limits can inflate latency; providers
update models silently (pin versioned IDs where offered); a small corpus means wide intervals.

## 5. Results: full run, 2026-12-01

**Raw data:** `services/model_router/evaluation/results/20261201T083236Z/` (`trials.csv`, `summary.csv`,
`metadata.json`). Corpus v1 (sha256 `ca63446b…`), prompt template sha256 `a1736352…`, temperature 0,
3 repetitions per item, 60 s timeout, Apple M5 Pro 24 GB, run from commit `559f721`.
An item counts as correct if it was correct in a majority of its repetitions; intervals are Wilson 95%.

| System | Runs | Intent items correct (n = 50) | 95% CI | Plan items correct (n = 25) | 95% CI | Latency p50 / p95 (intent; plan) | Schema enforcement |
|---|---|---|---|---|---|---|---|
| Keyword rules (`speech_intent.parse_text`) | local | **38** (76%) | 63–86% | n/a | n/a | <1 ms | n/a |
| `gemma4:e4b` via Ollama 0.40.19 (open weights) | local, laptop | **49** (98%) | 89–100% | **22** (88%) | 70–96% | 98 / 128 ms; 2.5 / 3.4 s | prompt only |
| `openai/gpt-oss-20b` via Groq (open weights, hosted) | cloud | **48** (96%) | 87–99% | **21** (84%) | 65–94% | 377 / 716 ms; 0.67 / 1.0 s | provider schema |
| `gemini-3.5-flash` (commercial baseline) | cloud | **not measured** | – | **not measured** | – | – | provider schema |

**Gemini was not measured:** 128 of 150 intent calls and all 75 plan calls returned "unavailable" (HTTP 503)
on the free tier, with 616 rate-limit waits; this is a service outage, not a model score. The run took
~12 h mainly because of these waits.

**Errors (item level):**
- Intent: Gemma and GPT-OSS both missed `i13`; GPT-OSS also missed `i22`. `i13` should be re-checked
  against its gold label (corpus labels are still pending review by the Planning and Orchestration Layer).
- Plan, Gemma: `p13`, `p16`, `p18`. Every Gemma plan error included a **write without a prior read**, which the
  deterministic safety check rejects, so none of these plans would execute. `p13` and `p16` were correct in
  one of three repetitions, so repetitions were **not** fully identical at temperature 0 (23/25 items consistent).
- Plan, GPT-OSS: `p15`, `p18`, `p23` (wrong actions; `p23` also verified without writing); `p16` was rejected by the
  provider in 2 of 3 repetitions.

**What this supports:** on this synthetic text corpus, a ~4B open-weight model running locally on a laptop
understood spoken-style commands far better than keyword rules (49 vs 38 of 50) and matched a larger hosted
open model, at lower latency for intents and with no data leaving the machine.

**What this does not show:** performance on audio (input was text), on real users, or on a published benchmark;
the corpus is small and written by the team, so intervals are wide (Gemma vs GPT-OSS is not a significant difference).
An earlier partial run (2026-11-30, `20261130T043150Z`, local only) gave the same intent result and 23/25 plans.

## 6. Early observations (single requests, 2026-11-29; not a benchmark)

| Date | Setup | Result |
|---|---|---|
| 2026-11-29 | Ollama 0.40.19 (Homebrew), `gemma4:e4b`, Apple M5 Pro 24 GB | `format` (schema and `"json"`) → HTTP 501 "structured output is unavailable"; plain requests work |
| 2026-11-29 | same, via router, `enforcement=prompt`, thinking default | 1/1 schema-valid, 318 ms, 90 in / 10 out tokens |
| 2026-11-29 | same, `OLLAMA_THINK=false` | 1/1 schema-valid, 243 ms, 88 in / 10 out tokens |
| 2026-11-29 | gateway in Docker → host Ollama via `host.docker.internal` | readiness ok, model installed |

Without the router's schema instruction, the same model answered a JSON request with a code-fenced
object using its own field names, which validation would reject. One request each; no conclusion.

## 7. Proposed entry for `docs/model-selection-log.md` (team file, so add by review)

| Candidate | Tested date | Exact ID | Valid plans | Successful tasks | Median latency | Cost | Decision |
|---|---|---|---|---|---|---|---|
| Local A | 2026-12-01 | `gemma4:e4b` (Ollama 0.40.19, prompt-only schema) | 22/25 plan items (3 rejected by safety check) | 49/50 intent items | 98 ms intent; 2.5 s plan | local resources | proposed default for private/local routing |
| Cloud B | 2026-12-01 | `openai/gpt-oss-20b` (Groq, schema) | 21/25 plan items | 48/50 intent items | 377 ms intent; 0.67 s plan | free tier | proposed fallback for public content |
| Cloud A | 2026-12-01 | `gemini-3.5-flash` | not measured (HTTP 503) | not measured | – | free tier | commercial baseline only |

## 8. Planner integration (branch `feature/revati/llm-planner`; pending review by the Gateway and Platform Layer and the Planning and Orchestration Layer)

With `MODEL_MODE=live`, `POST /api/v1/tasks` asks the router for a plan:
`services/orchestrator/llm_planner.py` (`RouterPlannerModel`) calls
`router.infer(role='planner', prompt, PLANNER_SCHEMA, privacy=PLANNER_PRIVACY, timeout_s=PLANNER_TIMEOUT_S)`.
It is a thin adapter onto the planner's existing `ModelClient` interface, not a new client.

- **Schema:** strict (all fields required, no extra properties). Steps use only the frozen action and
  application enums. The only argument a model may send is `arguments.course` (string or null).
- **Privacy:** `PLANNER_PRIVACY=private` (default) sends the instruction to local models only;
  `public` lets the router try the hosted provider first.
- **After the router**, `planner.generate` applies every deterministic rule: step limit, retries,
  risk tiers, acyclic graph, known dependencies, and every write depending on a read, being at least
  T1 and having a verify step (whose idempotency key is bound by the planner, never by the model).
  A model `course` must be the course named in the instruction. Two named courses are refused
  before any model is asked.
- **Failure:** timeout, unavailable provider, refused routing, off-schema output or an unsafe plan
  raise `PlannerError`. The gateway answers 422 with a reason code only (no model output), and no
  task is stored, so nothing can be dispatched.
- **Mock mode:** `MODEL_MODE=mock` keeps the deterministic planner, and no model is called.

The system prompt is `PLANNER_SYSTEM` in `llm_planner.py`. It extends the evaluated `PLAN_SYSTEM`
template with the `course` argument and has **not** been re-measured on the corpus (section 4).

