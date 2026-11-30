"""Provider-neutral scaffold. Mock is the only ready provider; live is intentionally disabled."""
import os
from dataclasses import dataclass

@dataclass(frozen=True)
class ModelDecision:
    provider: str
    model: str
    reason: str

def choose_provider(role: str, *, sensitive: bool=False, network: bool=True)->ModelDecision:
    if role in ('intent','interrupt'):
        return ModelDecision('mock' if os.getenv('MODEL_MODE','mock')=='mock' else 'ollama',os.getenv('LOCAL_MODEL','qwen2.5:3b'),'bounded control task')
    if sensitive or not network:
        return ModelDecision('mock' if os.getenv('MODEL_MODE','mock')=='mock' else 'ollama',os.getenv('LOCAL_MODEL','qwen2.5:3b'),'cloud disallowed: local or fail closed')
    return ModelDecision('mock' if os.getenv('MODEL_MODE','mock')=='mock' else 'cloud',os.getenv('CLOUD_MODEL','unselected'),'complex planning; provider evaluation pending')


# ============================================================================================
# Inference router (stage 4). choose_provider() above is kept unchanged for the preview endpoint.
#
#   router = build_router_from_env()
#   result = router.infer(role='intent', prompt=..., json_schema=IntentModel, privacy='private')
#   result.parsed  -> validated output (dict, or a model instance if a Pydantic class was given)
#   result.records -> one InferenceRecord per provider attempt (model id, latency, tokens, outcome)
#
# Routing is deterministic (no model decides where its own prompt goes):
#   privacy 'private' or 'restricted' -> local providers ONLY; none configured -> RoutingRefused
#   privacy 'public', role in LOCAL_FIRST_ROLES -> local first; cloud only if allow_cloud_fallback
#   privacy 'public', other roles (e.g. planner) -> cloud first, then local
# The output is a SUGGESTION: callers still authorize, dispatch and verify deterministically.
# ============================================================================================
import hashlib  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from dataclasses import field  # noqa: E402
from typing import Any, Literal  # noqa: E402

from .providers import (MockModelProvider, OllamaProvider, OpenAICompatibleProvider, ProviderCall,  # noqa: E402
                        ProviderFailure, ProviderRejected)

log = logging.getLogger(__name__)
Privacy = Literal['public', 'private', 'restricted']
PRIVACY_LEVELS = ('public', 'private', 'restricted')
LOCAL_FIRST_ROLES = frozenset({'intent', 'interrupt'})


class RoutingRefused(Exception):
    """No provider may receive this prompt under its privacy policy (fail closed)."""


class InferenceFailed(Exception):
    def __init__(self, message: str, records: list['InferenceRecord']) -> None:
        super().__init__(message)
        self.records = records


@dataclass
class InferenceRecord:
    """Log-safe: no prompt text, no output text, no keys."""

    call_id: str
    role: str
    privacy: str
    provider: str
    location: str
    model_id: str
    attempt: int
    outcome: str                     # ok | invalid_output | timeout | unavailable | rejected | error
    latency_ms: float
    prompt_sha256: str
    schema_sha256: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    error_code: str | None = None
    estimated_cost_usd: float | None = None   # only if prices are configured; never guessed
    enforcement: str | None = None            # schema | json | prompt (see ProviderReply)


@dataclass
class InferenceResult:
    parsed: Any
    provider: str
    model_id: str
    records: list[InferenceRecord] = field(default_factory=list)


@dataclass(frozen=True)
class Prices:
    """USD per 1M tokens, from configuration recorded at evaluation time. None = unknown."""

    input_per_million: float
    output_per_million: float

    def estimate(self, input_tokens: int | None, output_tokens: int | None) -> float | None:
        if input_tokens is None or output_tokens is None:
            return None
        return round(input_tokens / 1e6 * self.input_per_million + output_tokens / 1e6 * self.output_per_million, 8)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def strip_code_fence(text: str) -> str:
    """Remove ONE surrounding ```json ... ``` fence and whitespace. No other repair: anything else
    off-schema must fail validation (that failure rate is a measured result, not something to hide)."""
    stripped = text.strip()
    if stripped.startswith('```') and stripped.endswith('```') and stripped.count('```') == 2:
        stripped = stripped[3:-3]
        if stripped[:4].lower() == 'json':
            stripped = stripped[4:]
    return stripped.strip()


def _schema_and_validator(json_schema: Any) -> tuple[dict[str, Any], Any]:
    """Accept a Pydantic model class or a JSON-schema dict. Returns (schema, validate(text))."""
    model_json_schema = getattr(json_schema, 'model_json_schema', None)
    if callable(model_json_schema):
        return model_json_schema(), lambda text: json_schema.model_validate_json(text)
    if not isinstance(json_schema, dict):
        raise TypeError('json_schema must be a Pydantic model class or a JSON schema dict')
    from jsonschema import Draft202012Validator
    Draft202012Validator.check_schema(json_schema)
    validator = Draft202012Validator(json_schema)

    def validate(text: str) -> Any:
        value = json.loads(text)
        errors = list(validator.iter_errors(value))
        if errors:
            raise ValueError(f'{len(errors)} schema error(s)')
        return value
    return json_schema, validate


class ModelRouter:
    def __init__(self, providers: list[Any], *, allow_cloud_fallback: bool = False,
                 invalid_output_retries: int = 1, prices: dict[str, Prices] | None = None,
                 record_sink: Any = None) -> None:
        if not providers:
            raise ValueError('at least one provider is required')
        self.local = [p for p in providers if p.location == 'local']
        self.cloud = [p for p in providers if p.location == 'cloud']
        self.allow_cloud_fallback = allow_cloud_fallback
        self.invalid_output_retries = invalid_output_retries
        self.prices = prices or {}
        self.record_sink = record_sink          # callable(InferenceRecord) | None

    def candidates(self, role: str, privacy: str) -> list[Any]:
        if privacy not in PRIVACY_LEVELS:
            raise RoutingRefused(f'unknown privacy level {privacy!r}')   # unknown = most restrictive: refuse
        if privacy in ('private', 'restricted'):
            if not self.local:
                raise RoutingRefused(f'{privacy} content needs a local model and none is configured')
            return list(self.local)
        if role in LOCAL_FIRST_ROLES:
            return self.local + (self.cloud if self.allow_cloud_fallback or not self.local else [])
        return self.cloud + self.local

    def infer(self, role: str, prompt: str, json_schema: Any, privacy: str = 'private', *,
              timeout_s: float = 20.0, max_output_tokens: int = 1024, system: str | None = None) -> InferenceResult:
        """Default privacy is 'private' (local only): callers must opt in to cloud with 'public'."""
        schema, validate = _schema_and_validator(json_schema)
        providers = self.candidates(role, privacy)
        call = ProviderCall(role=role, prompt=prompt, json_schema=schema, timeout_s=timeout_s,
                            max_output_tokens=max_output_tokens, system=system)
        call_id, records = str(uuid.uuid4()), []
        base = dict(call_id=call_id, role=role, privacy=privacy, prompt_sha256=_sha256(prompt),
                    schema_sha256=_sha256(json.dumps(schema, sort_keys=True)))
        for provider in providers:
            for attempt in range(1, self.invalid_output_retries + 2):
                started = time.perf_counter()
                record = InferenceRecord(**base, provider=provider.name, location=provider.location,
                                         model_id=provider.model_id, attempt=attempt, outcome='error', latency_ms=0.0)
                try:
                    reply = provider.complete(call)
                    record.model_id, record.input_tokens, record.output_tokens = \
                        reply.model_id, reply.input_tokens, reply.output_tokens
                    record.enforcement = reply.enforcement
                    price = self.prices.get(provider.name)
                    record.estimated_cost_usd = price.estimate(reply.input_tokens, reply.output_tokens) if price else None
                    try:
                        parsed = validate(strip_code_fence(reply.text))
                    except Exception as exc:
                        record.outcome, record.error_code = 'invalid_output', type(exc).__name__
                        continue                          # retry same provider (bounded), then next
                    record.outcome = 'ok'
                    return InferenceResult(parsed=parsed, provider=provider.name, model_id=record.model_id,
                                           records=records + [record])
                except ProviderRejected as exc:
                    record.outcome, record.error_code = 'rejected', exc.code
                    break                                 # our request is wrong for this provider
                except ProviderFailure as exc:
                    record.outcome, record.error_code = exc.code if exc.code in ('timeout',) else 'unavailable', exc.code
                    break                                 # try the next provider
                except Exception as exc:                  # provider bug: never crash the caller blindly
                    record.outcome, record.error_code = 'error', type(exc).__name__
                    break
                finally:
                    record.latency_ms = round((time.perf_counter() - started) * 1000, 2)
                    records.append(record)
                    self._emit(record)
        raise InferenceFailed(f'no provider produced valid output for role {role!r}', records)

    @property
    def mode(self) -> str:
        return 'mock' if all(isinstance(p, MockModelProvider) for p in self.local + self.cloud) else 'live'

    def health(self) -> dict[str, Any]:
        providers = [p.health() for p in self.local + self.cloud]
        ok = all(p.get('status') == 'ok' for p in providers)
        return {'status': 'ok' if ok else 'unavailable', 'mode': self.mode, 'providers': providers}

    def _emit(self, record: InferenceRecord) -> None:
        log.info('inference role=%s provider=%s model=%s attempt=%s outcome=%s latency_ms=%s in=%s out=%s',
                 record.role, record.provider, record.model_id, record.attempt, record.outcome,
                 record.latency_ms, record.input_tokens, record.output_tokens)
        if self.record_sink is not None:
            try:
                self.record_sink(record)
            except Exception:
                pass


def build_router_from_env() -> ModelRouter:
    """MODEL_MODE=mock (default): only the deterministic mock (treated as local; no network).
    MODEL_MODE=live: Ollama local provider if LOCAL_MODEL is set, plus one hosted provider if
    CLOUD_PROVIDER, CLOUD_BASE_URL, CLOUD_MODEL and CLOUD_API_KEY are all set."""
    if os.getenv('MODEL_MODE', 'mock') == 'mock':
        return ModelRouter([MockModelProvider()])
    providers: list[Any] = []
    local_model = os.getenv('LOCAL_MODEL', '').strip()
    if local_model:
        think = {'0': False, 'false': False, '1': True, 'true': True}.get(os.getenv('OLLAMA_THINK', '').lower())
        providers.append(OllamaProvider(local_model, os.getenv('OLLAMA_BASE_URL', 'http://127.0.0.1:11434'), think=think))
    cloud = {k: os.getenv(k, '').strip() for k in ('CLOUD_PROVIDER', 'CLOUD_BASE_URL', 'CLOUD_MODEL', 'CLOUD_API_KEY')}
    prices: dict[str, Prices] = {}
    if all(cloud.values()) and cloud['CLOUD_MODEL'] != 'unselected':
        providers.append(OpenAICompatibleProvider(cloud['CLOUD_MODEL'], cloud['CLOUD_BASE_URL'],
                                                  cloud['CLOUD_API_KEY'], name=cloud['CLOUD_PROVIDER']))
        if os.getenv('CLOUD_PRICE_INPUT_PER_M') and os.getenv('CLOUD_PRICE_OUTPUT_PER_M'):
            prices[cloud['CLOUD_PROVIDER']] = Prices(float(os.environ['CLOUD_PRICE_INPUT_PER_M']),
                                                     float(os.environ['CLOUD_PRICE_OUTPUT_PER_M']))
    if not providers:
        raise RuntimeError('MODEL_MODE=live but no provider configured (set LOCAL_MODEL and/or CLOUD_*)')
    return ModelRouter(providers, allow_cloud_fallback=os.getenv('ALLOW_CLOUD_FALLBACK', '') == '1', prices=prices)
