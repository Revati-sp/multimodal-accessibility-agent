"""OPT-IN live check against a local Ollama. Skipped unless OLLAMA_LIVE_MODEL is set, e.g.
   OLLAMA_LIVE_MODEL=gemma4:e4b PYTHONPATH=. pytest tests/platform/test_model_router_live.py -rs
Uses a synthetic prompt only; no user data."""
import os

import pytest
from pydantic import BaseModel

MODEL = os.getenv('OLLAMA_LIVE_MODEL')
pytestmark = pytest.mark.skipif(not MODEL, reason='OLLAMA_LIVE_MODEL not set: live Ollama test skipped')


class Intent(BaseModel):
    intent: str


def test_ollama_returns_schema_valid_json():
    from services.model_router.providers import OllamaProvider
    from services.model_router.router import InferenceFailed, ModelRouter
    think = {'0': False, 'false': False}.get(os.getenv('OLLAMA_THINK', '').lower())
    router = ModelRouter([OllamaProvider(MODEL, os.getenv('OLLAMA_BASE_URL', 'http://127.0.0.1:11434'), think=think)])
    try:
        result = router.infer('intent', 'Classify: "add a calendar reminder for my assignment". '
                              'Reply with JSON {"intent": <short snake_case label>}.', Intent, 'private', timeout_s=120)
    except InferenceFailed as exc:
        attempts = [(r.attempt, r.outcome, r.error_code, r.latency_ms) for r in exc.records]
        pytest.fail(f'Ollama call failed: {attempts}. http_404 = model not pulled (run: ollama list); '
                    'connection_failed = server not running (run: brew services start ollama)')
    rec = result.records[-1]
    print(f'model={rec.model_id} enforcement={rec.enforcement} latency_ms={rec.latency_ms} in={rec.input_tokens} out={rec.output_tokens} '
          f'attempts={len(result.records)} intent={result.parsed.intent}')
    assert result.parsed.intent
