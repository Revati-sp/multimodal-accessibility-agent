"""Provider-neutral inference adapters (Gateway and Platform Layer).

Every provider takes one ``ProviderCall`` (prompt + JSON schema + timeout) and returns raw text
plus usage. Providers do NOT validate or route; ``router.ModelRouter`` does that.

  MockModelProvider          deterministic, offline; the only provider used in MODEL_MODE=mock
  OllamaProvider             local models via Ollama's /api/chat with ``format`` = JSON schema
  OpenAICompatibleProvider   hosted /chat/completions with response_format json_schema
                             (works for providers that implement the OpenAI-compatible API, e.g.
                             Groq or OpenAI; verify each provider's docs before relying on it)

Errors carry short codes only. Response bodies and API keys never appear in exceptions or logs,
because bodies can echo the prompt and keys are secrets.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

import httpx

Location = Literal['local', 'cloud']


@dataclass(frozen=True)
class ProviderCall:
    role: str
    prompt: str
    json_schema: dict[str, Any]
    timeout_s: float
    max_output_tokens: int = 1024
    system: str | None = None


@dataclass(frozen=True)
class ProviderReply:
    text: str
    model_id: str                       # exact model id reported by the provider when available
    input_tokens: int | None = None
    output_tokens: int | None = None
    # How the output format was enforced: 'schema' (provider-side JSON schema), 'json' (JSON mode),
    # or 'prompt' (schema only described in the instructions; the router's validation is the gate).
    enforcement: str = 'schema'


class ProviderFailure(Exception):
    """Base class. ``code`` is safe to log."""

    code = 'error'

    def __init__(self, code: str | None = None) -> None:
        super().__init__(code or self.code)
        if code:
            self.code = code


class ProviderUnavailable(ProviderFailure):   # connection refused, 429, 5xx: another provider may work
    code = 'unavailable'


class ProviderTimeout(ProviderFailure):
    code = 'timeout'


class ProviderRejected(ProviderFailure):      # 4xx other than 429: our request is wrong; don't retry it
    code = 'rejected'


# --------------------------------------------------------------------------------------------
@dataclass
class MockModelProvider:
    """Deterministic test provider. ``responses`` maps role -> JSON-serialisable object or a
    callable(ProviderCall) -> str. Records every call so tests can assert who was called."""

    name: str = 'mock'
    location: Location = 'local'
    model_id: str = 'deterministic-mock'
    responses: dict[str, Any] = field(default_factory=dict)
    calls: list[ProviderCall] = field(default_factory=list)

    def health(self, timeout_s: float = 1.5) -> dict[str, Any]:
        return {'status': 'ok', 'provider': self.name, 'model': self.model_id}

    def complete(self, call: ProviderCall) -> ProviderReply:
        self.calls.append(call)
        spec = self.responses.get(call.role, {})
        if isinstance(spec, Exception):
            raise spec
        text = spec(call) if callable(spec) else (spec if isinstance(spec, str) else json.dumps(spec))
        return ProviderReply(text=text, model_id=self.model_id, input_tokens=len(call.prompt.split()),
                             output_tokens=len(text.split()))


# --------------------------------------------------------------------------------------------
def _post(client: httpx.Client, url: str, body: dict[str, Any], headers: dict[str, str],
          timeout_s: float) -> dict[str, Any]:
    try:
        response = client.post(url, json=body, headers=headers, timeout=timeout_s)
    except httpx.TimeoutException as exc:
        raise ProviderTimeout() from exc
    except httpx.TransportError as exc:
        raise ProviderUnavailable('connection_failed') from exc
    if response.status_code == 429:
        raise ProviderUnavailable('rate_limited')
    if response.status_code >= 500:
        raise ProviderUnavailable(f'http_{response.status_code}')
    if response.status_code >= 400:
        raise ProviderRejected(f'http_{response.status_code}')
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderUnavailable('non_json_response') from exc


def _messages(call: ProviderCall) -> list[dict[str, str]]:
    messages = [{'role': 'system', 'content': call.system}] if call.system else []
    return messages + [{'role': 'user', 'content': call.prompt}]


class OllamaProvider:
    """Local models via Ollama /api/chat.

    Tries provider-side schema enforcement (``format`` = JSON schema) first. Some Ollama builds or
    models reply HTTP 501 "structured output is unavailable"; then this provider remembers that and
    sends the schema in the instructions instead (``enforcement='prompt'``). The router still
    validates every reply, so an off-schema answer is rejected either way.

    ``think``: None = model default; False asks reasoning models to skip the thinking phase (faster).
    """

    location: Location = 'local'

    def __init__(self, model: str, base_url: str = 'http://127.0.0.1:11434', *,
                 client: httpx.Client | None = None, name: str = 'ollama', think: bool | None = None) -> None:
        self.model_id, self.base_url, self.name, self.think = model, base_url.rstrip('/'), name, think
        self._client = client or httpx.Client()
        self.structured_supported: bool | None = None     # learned on first call

    def complete(self, call: ProviderCall) -> ProviderReply:
        if self.structured_supported is not False:
            try:
                reply = self._chat(call, enforce=True)
                self.structured_supported = True
                return reply
            except ProviderFailure as exc:
                if exc.code != 'http_501':
                    raise
                self.structured_supported = False         # fall through to prompt-only
        return self._chat(call, enforce=False)

    def health(self, timeout_s: float = 1.5) -> dict[str, Any]:
        """Cheap check: server reachable AND this model is installed. Never raises."""
        try:
            response = self._client.get(f'{self.base_url}/api/tags', timeout=timeout_s)
            response.raise_for_status()
            names = {m.get('name') for m in response.json().get('models', [])}
        except Exception as exc:
            return {'status': 'unavailable', 'provider': self.name, 'error': type(exc).__name__}
        if self.model_id not in names and f'{self.model_id}:latest' not in names:
            return {'status': 'unavailable', 'provider': self.name, 'model': self.model_id, 'error': 'model_not_installed'}
        return {'status': 'ok', 'provider': self.name, 'model': self.model_id,
                'structured_output': {True: 'supported', False: 'unavailable', None: 'unknown'}[self.structured_supported]}

    def _chat(self, call: ProviderCall, *, enforce: bool) -> ProviderReply:
        messages = _messages(call)
        if not enforce:
            instruction = ('Respond with ONLY a JSON object (no code fences, no prose) that matches this JSON schema:\n'
                           + json.dumps(call.json_schema, separators=(',', ':')))
            messages = [{'role': 'system', 'content': instruction}] + messages
        body: dict[str, Any] = {'model': self.model_id, 'messages': messages, 'stream': False,
                                'options': {'temperature': 0, 'num_predict': call.max_output_tokens}}
        if enforce:
            body['format'] = call.json_schema
        if self.think is not None:
            body['think'] = self.think
        # Refresh the load window on every call so an idle local model is not evicted mid-demo.
        body['keep_alive'] = '30m'
        data = _post(self._client, f'{self.base_url}/api/chat', body, {}, call.timeout_s)
        try:
            text = data['message']['content']
        except (KeyError, TypeError) as exc:
            raise ProviderUnavailable('unexpected_response_shape') from exc
        return ProviderReply(text=text, model_id=str(data.get('model', self.model_id)),
                             input_tokens=data.get('prompt_eval_count'), output_tokens=data.get('eval_count'),
                             enforcement='schema' if enforce else 'prompt')


class OpenAICompatibleProvider:
    location: Location = 'cloud'

    def __init__(self, model: str, base_url: str, api_key: str, *, name: str,
                 client: httpx.Client | None = None, strict: bool = True) -> None:
        if not api_key:
            raise ValueError(f'{name}: API key is empty')
        self.model_id, self.base_url, self.name, self.strict = model, base_url.rstrip('/'), name, strict
        self._api_key = api_key
        self._client = client or httpx.Client()

    def health(self, timeout_s: float = 1.5) -> dict[str, Any]:
        """Configuration only: a live probe would spend quota/money on every readiness check."""
        return {'status': 'ok', 'provider': self.name, 'model': self.model_id, 'check': 'configured_only'}

    def __repr__(self) -> str:                      # never show the key
        return f'OpenAICompatibleProvider(name={self.name!r}, model={self.model_id!r})'

    def complete(self, call: ProviderCall) -> ProviderReply:
        body = {'model': self.model_id, 'messages': _messages(call), 'temperature': 0,
                'max_tokens': call.max_output_tokens,
                'response_format': {'type': 'json_schema',
                                    'json_schema': {'name': f'{call.role}_result', 'schema': call.json_schema,
                                                    'strict': self.strict}}}
        data = _post(self._client, f'{self.base_url}/chat/completions', body,
                     {'Authorization': f'Bearer {self._api_key}'}, call.timeout_s)
        try:
            text = data['choices'][0]['message']['content']
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderUnavailable('unexpected_response_shape') from exc
        if text is None:
            raise ProviderUnavailable('empty_content')
        usage = data.get('usage') or {}
        return ProviderReply(text=text, model_id=str(data.get('model', self.model_id)),
                             input_tokens=usage.get('prompt_tokens'), output_tokens=usage.get('completion_tokens'))


Provider = Any   # anything with .name, .location, .model_id and .complete(ProviderCall)
ResponseSpec = Callable[[ProviderCall], str]
