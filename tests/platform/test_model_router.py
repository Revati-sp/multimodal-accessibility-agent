"""Model router: privacy routing, fallback, output validation, records. Offline (fakes only)."""
import json
import logging

import httpx
import pytest
from pydantic import BaseModel

from services.model_router.providers import (MockModelProvider, OllamaProvider, OpenAICompatibleProvider,
                                             ProviderTimeout, ProviderUnavailable)
from services.model_router.router import (InferenceFailed, ModelRouter, Prices, RoutingRefused,
                                          build_router_from_env, choose_provider, strip_code_fence)

PROMPT = 'Remind me about my private thesis meeting with Dr. Example on Thursday'


class Intent(BaseModel):
    intent: str
    confidence: float


GOOD = {'intent': 'create_reminder', 'confidence': 0.9}


class ExplodingCloud(MockModelProvider):
    """A cloud provider that must never be called in privacy tests."""

    def complete(self, call):
        raise AssertionError('cloud provider was called for private content')


def local(**responses):
    return MockModelProvider(name='local-mock', location='local', model_id='local-1', responses=responses)


def cloud(**responses):
    return MockModelProvider(name='cloud-mock', location='cloud', model_id='cloud-1', responses=responses)


# ---- privacy: fail closed -------------------------------------------------------------------
@pytest.mark.parametrize('privacy', ['private', 'restricted'])
def test_private_never_reaches_cloud_even_for_planner(privacy):
    lp = local(planner=GOOD)
    router = ModelRouter([ExplodingCloud(name='cloud', location='cloud'), lp], allow_cloud_fallback=True)
    result = router.infer('planner', PROMPT, Intent, privacy)
    assert result.provider == 'local-mock' and result.parsed.intent == 'create_reminder'


@pytest.mark.parametrize('privacy', ['private', 'restricted', 'unknown-level'])
def test_private_without_local_model_is_refused_not_sent(privacy):
    router = ModelRouter([ExplodingCloud(name='cloud', location='cloud')], allow_cloud_fallback=True)
    with pytest.raises(RoutingRefused):
        router.infer('planner', PROMPT, Intent, privacy)


def test_private_local_failure_does_not_fall_back_to_cloud():
    lp = local(intent=ProviderUnavailable('connection_failed'))
    router = ModelRouter([lp, ExplodingCloud(name='cloud', location='cloud')], allow_cloud_fallback=True)
    with pytest.raises(InferenceFailed) as info:
        router.infer('intent', PROMPT, Intent, 'private')
    assert [r.provider for r in info.value.records] == ['local-mock']


def test_default_privacy_is_private():
    router = ModelRouter([ExplodingCloud(name='cloud', location='cloud'), local(planner=GOOD)])
    assert router.infer('planner', PROMPT, Intent).provider == 'local-mock'


# ---- routing order for public content ----------------------------------------------------------
def test_public_intent_is_local_first_and_no_cloud_fallback_by_default():
    lp, cp = local(intent=ProviderUnavailable()), cloud(intent=GOOD)
    with pytest.raises(InferenceFailed):
        ModelRouter([cp, lp]).infer('intent', 'hello', Intent, 'public')
    assert cp.calls == []


def test_public_intent_cloud_fallback_when_allowed():
    lp, cp = local(intent=ProviderUnavailable()), cloud(intent=GOOD)
    result = ModelRouter([cp, lp], allow_cloud_fallback=True).infer('intent', 'hello', Intent, 'public')
    assert result.provider == 'cloud-mock' and [r.outcome for r in result.records] == ['unavailable', 'ok']


def test_public_planner_cloud_first_then_local_on_timeout():
    cp, lp = cloud(planner=ProviderTimeout()), local(planner=GOOD)
    result = ModelRouter([lp, cp]).infer('planner', 'plan this', Intent, 'public')
    assert result.provider == 'local-mock'
    assert [(r.provider, r.outcome) for r in result.records] == [('cloud-mock', 'timeout'), ('local-mock', 'ok')]


# ---- output validation ----------------------------------------------------------------------
def test_invalid_json_retried_once_then_next_provider():
    bad = local(intent='not json at all')
    good = MockModelProvider(name='local-2', location='local', model_id='l2', responses={'intent': GOOD})
    result = ModelRouter([bad, good]).infer('intent', 'x', Intent, 'private')
    assert [(r.provider, r.attempt, r.outcome) for r in result.records] == [
        ('local-mock', 1, 'invalid_output'), ('local-mock', 2, 'invalid_output'), ('local-2', 1, 'ok')]


def test_wrong_shape_rejected_with_pydantic_and_dict_schema():
    wrong = {'intent': 'x', 'confidence': 'very'}
    with pytest.raises(InferenceFailed):
        ModelRouter([local(intent=wrong)]).infer('intent', 'x', Intent, 'private')
    schema = {'type': 'object', 'required': ['intent'], 'properties': {'intent': {'type': 'string'}},
              'additionalProperties': False}
    with pytest.raises(InferenceFailed):
        ModelRouter([local(intent={'intent': 1})]).infer('intent', 'x', schema, 'private')
    assert ModelRouter([local(intent={'intent': 'ok'})]).infer('intent', 'x', schema, 'private').parsed == {'intent': 'ok'}


def test_flaky_output_recovers_on_retry():
    replies = iter(['{"intent": "x"', json.dumps(GOOD)])
    result = ModelRouter([local(intent=lambda call: next(replies))]).infer('intent', 'x', Intent, 'private')
    assert [r.outcome for r in result.records] == ['invalid_output', 'ok']


# ---- records and logs -----------------------------------------------------------------------
def test_records_have_identity_latency_tokens_and_no_text(caplog):
    sink = []
    router = ModelRouter([local(intent=GOOD)], record_sink=sink.append, prices={'local-mock': Prices(1.0, 2.0)})
    with caplog.at_level(logging.DEBUG):
        router.infer('intent', PROMPT, Intent, 'private')
    (rec,) = sink
    assert rec.provider == 'local-mock' and rec.model_id == 'local-1' and rec.outcome == 'ok'
    assert rec.latency_ms >= 0 and rec.input_tokens and rec.output_tokens
    assert len(rec.prompt_sha256) == 64 and rec.estimated_cost_usd is not None
    dumped = json.dumps(rec.__dict__) + caplog.text
    assert 'thesis' not in dumped and 'create_reminder' not in dumped


def test_cost_unknown_without_configured_prices():
    result = ModelRouter([local(intent=GOOD)]).infer('intent', 'x', Intent, 'private')
    assert result.records[0].estimated_cost_usd is None


# ---- real provider adapters against a fake HTTP server -----------------------------------------
def test_ollama_request_and_response():
    seen = {}

    def handler(request):
        seen['url'], seen['body'] = str(request.url), json.loads(request.content)
        return httpx.Response(200, json={'model': 'gemma4:e4b', 'message': {'content': json.dumps(GOOD)},
                                         'prompt_eval_count': 12, 'eval_count': 7})
    provider = OllamaProvider('gemma4:e4b', client=httpx.Client(transport=httpx.MockTransport(handler)))
    result = ModelRouter([provider]).infer('intent', 'hi', Intent, 'private')
    assert seen['url'] == 'http://127.0.0.1:11434/api/chat'
    assert seen['body']['format']['properties']['intent'] and seen['body']['stream'] is False
    assert result.model_id == 'gemma4:e4b' and result.records[0].input_tokens == 12


def test_ollama_down_is_unavailable():
    def handler(request):
        raise httpx.ConnectError('refused')
    provider = OllamaProvider('m', client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(InferenceFailed) as info:
        ModelRouter([provider]).infer('intent', 'hi', Intent, 'private')
    assert info.value.records[0].error_code == 'connection_failed'


def make_cloud(handler, key='sk-test-SECRETKEY'):
    return OpenAICompatibleProvider('model-x', 'https://api.example.test/v1', key, name='example',
                                    client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_openai_compatible_request_and_usage():
    seen = {}

    def handler(request):
        seen['auth'], seen['body'] = request.headers['authorization'], json.loads(request.content)
        return httpx.Response(200, json={'model': 'model-x-2026', 'choices': [{'message': {'content': json.dumps(GOOD)}}],
                                         'usage': {'prompt_tokens': 30, 'completion_tokens': 9}})
    result = ModelRouter([make_cloud(handler)]).infer('planner', 'hi', Intent, 'public')
    assert seen['auth'] == 'Bearer sk-test-SECRETKEY'
    assert seen['body']['response_format']['type'] == 'json_schema'
    assert result.model_id == 'model-x-2026' and result.records[0].output_tokens == 9


@pytest.mark.parametrize('status,code', [(429, 'rate_limited'), (503, 'http_503'), (400, 'http_400')])
def test_openai_compatible_errors_never_leak_key_or_body(status, code, caplog):
    def handler(request):
        return httpx.Response(status, json={'error': f'echo: {PROMPT}'})
    provider = make_cloud(handler)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(InferenceFailed) as info:
            ModelRouter([provider]).infer('planner', PROMPT, Intent, 'public')
    rec = info.value.records[0]
    assert rec.error_code == code
    text = caplog.text + repr(provider) + str(info.value) + json.dumps(rec.__dict__)
    assert 'SECRETKEY' not in text and 'thesis' not in text


def test_cloud_provider_requires_key():
    with pytest.raises(ValueError):
        OpenAICompatibleProvider('m', 'https://x', '', name='x')


# ---- configuration --------------------------------------------------------------------------
def test_mock_mode_uses_only_mock(monkeypatch):
    monkeypatch.setenv('MODEL_MODE', 'mock')
    monkeypatch.setenv('CLOUD_API_KEY', 'should-not-be-used')
    router = build_router_from_env()
    assert [p.name for p in router.local + router.cloud] == ['mock']


def test_live_mode_builds_configured_providers(monkeypatch):
    monkeypatch.setenv('MODEL_MODE', 'live')
    monkeypatch.setenv('LOCAL_MODEL', 'gemma4:e4b')
    for k, v in {'CLOUD_PROVIDER': 'groq', 'CLOUD_BASE_URL': 'https://api.example.test/v1',
                 'CLOUD_MODEL': 'some-model', 'CLOUD_API_KEY': 'k'}.items():
        monkeypatch.setenv(k, v)
    router = build_router_from_env()
    assert [p.name for p in router.local] == ['ollama'] and [p.name for p in router.cloud] == ['groq']


def test_live_mode_unselected_cloud_is_skipped(monkeypatch):
    monkeypatch.setenv('MODEL_MODE', 'live')
    monkeypatch.setenv('LOCAL_MODEL', 'gemma4:e4b')
    monkeypatch.setenv('CLOUD_MODEL', 'unselected')
    assert build_router_from_env().cloud == []


def test_preview_endpoint_helper_unchanged():
    assert choose_provider('planner', sensitive=True).reason.startswith('cloud disallowed')


# ---- Ollama without structured output (seen on Ollama 0.40.19 + gemma4:e4b) -------------------
def test_ollama_falls_back_to_prompt_mode_on_501_and_remembers():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if 'format' in body:
            return httpx.Response(501, json={'error': 'structured output is unavailable'})
        return httpx.Response(200, json={'model': 'gemma4:e4b', 'prompt_eval_count': 40, 'eval_count': 9,
                                         'message': {'content': '```json\n' + json.dumps(GOOD) + '\n```'}})
    provider = OllamaProvider('gemma4:e4b', client=httpx.Client(transport=httpx.MockTransport(handler)), think=False)
    router = ModelRouter([provider])
    result = router.infer('intent', 'hi', Intent, 'private')
    assert result.parsed.intent == 'create_reminder' and result.records[-1].enforcement == 'prompt'
    assert 'format' in bodies[0] and 'format' not in bodies[1]
    assert bodies[1]['messages'][0]['role'] == 'system' and '"intent"' in bodies[1]['messages'][0]['content']
    assert bodies[1]['think'] is False
    router.infer('intent', 'again', Intent, 'private')
    assert len(bodies) == 3 and 'format' not in bodies[2]          # no second 501 round trip


def test_prompt_mode_off_schema_answer_still_rejected():
    def handler(request):
        if 'format' in json.loads(request.content):
            return httpx.Response(501, json={'error': 'structured output is unavailable'})
        return httpx.Response(200, json={'message': {'content': '{"classification": "Task Management"}'}})
    provider = OllamaProvider('m', client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(InferenceFailed) as info:
        ModelRouter([provider]).infer('intent', 'hi', Intent, 'private')
    assert [r.outcome for r in info.value.records] == ['invalid_output', 'invalid_output']


def test_strip_code_fence_is_minimal():
    assert strip_code_fence('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert strip_code_fence('  {"a": 1}  ') == '{"a": 1}'
    assert strip_code_fence('Sure! {"a": 1}') == 'Sure! {"a": 1}'     # prose is NOT repaired
