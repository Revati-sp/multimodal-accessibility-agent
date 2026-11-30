"""Development-only authentication and task ownership for the gateway (owner: Yukta).

NOT a production identity system. It exists so every gateway decision is tied to an
authenticated user instead of a client-supplied ``user_id`` field.

Tokens: ``v1.<base64url(json claims)>.<base64url(HMAC-SHA256)>`` with claims
``{"sub": user_id, "iat": ..., "exp": ...}``, signed with DEV_AUTH_SECRET.

Settings (environment):
  APP_ENV=dev            enables POST /dev/token. Any other value (or unset) disables it.
  AUTH_MODE=optional     (default) valid token -> that user; invalid token -> 401;
                         no token -> shared user 'dev-anonymous' (keeps the current frontend working).
  AUTH_MODE=required     no token -> 401. Switch to this once the frontend sends tokens.
  DEV_AUTH_SECRET        >= 32 chars. If unset, a random per-process secret is used (tokens stop
                         working after a restart) and a warning is logged.
  DEV_TOKEN_TTL_S        token lifetime, default 8 hours.

Tokens and secrets are never logged.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request

log = logging.getLogger(__name__)

ANONYMOUS_USER = 'dev-anonymous'
USER_ID_PATTERN = re.compile(r'^[a-z0-9][a-z0-9_-]{0,31}$')
_TOKEN_PREFIX = 'v1'


@dataclass(frozen=True)
class Principal:
    user_id: str
    authenticated: bool   # False only for the optional-mode anonymous dev user


class TokenError(ValueError):
    """Short, non-secret reason code (e.g. 'expired', 'bad_signature')."""


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


class DevTokenSigner:
    def __init__(self, secret: str, ttl_s: int = 8 * 3600) -> None:
        if len(secret) < 32:
            raise ValueError('DEV_AUTH_SECRET must be at least 32 characters')
        self._key = secret.encode()
        self.ttl_s = ttl_s

    def issue(self, user_id: str, *, now: float | None = None) -> str:
        if not USER_ID_PATTERN.fullmatch(user_id) or user_id == ANONYMOUS_USER:
            raise ValueError('invalid user id')
        now = int(now if now is not None else time.time())
        claims = _b64e(json.dumps({'sub': user_id, 'iat': now, 'exp': now + self.ttl_s},
                                  separators=(',', ':')).encode())
        signing_input = f'{_TOKEN_PREFIX}.{claims}'
        return f'{signing_input}.{_b64e(self._sign(signing_input))}'

    def verify(self, token: str, *, now: float | None = None) -> Principal:
        parts = token.split('.')
        if len(parts) != 3 or parts[0] != _TOKEN_PREFIX:
            raise TokenError('malformed')
        signing_input = f'{parts[0]}.{parts[1]}'
        try:
            signature = _b64d(parts[2])
        except Exception as exc:
            raise TokenError('malformed') from exc
        if not hmac.compare_digest(signature, self._sign(signing_input)):
            raise TokenError('bad_signature')
        try:
            claims = json.loads(_b64d(parts[1]))
        except Exception as exc:
            raise TokenError('malformed') from exc
        sub, exp = claims.get('sub'), claims.get('exp')
        if not isinstance(sub, str) or not USER_ID_PATTERN.fullmatch(sub) or not isinstance(exp, int):
            raise TokenError('malformed')
        if exp <= (now if now is not None else time.time()):
            raise TokenError('expired')
        return Principal(user_id=sub, authenticated=True)

    def _sign(self, signing_input: str) -> bytes:
        return hmac.new(self._key, signing_input.encode(), hashlib.sha256).digest()


@dataclass(frozen=True)
class AuthSettings:
    mode: str = 'optional'           # 'optional' | 'required'
    dev_tokens_enabled: bool = False

    @classmethod
    def from_env(cls) -> 'AuthSettings':
        mode = os.getenv('AUTH_MODE', 'optional').strip().lower()
        if mode not in ('optional', 'required'):
            raise RuntimeError(f'AUTH_MODE must be optional or required, not {mode!r}')
        return cls(mode=mode, dev_tokens_enabled=os.getenv('APP_ENV', '').strip().lower() == 'dev')


def signer_from_env() -> DevTokenSigner:
    secret = os.getenv('DEV_AUTH_SECRET', '')
    if not secret:
        log.warning('DEV_AUTH_SECRET not set: using a random per-process secret (tokens reset on restart)')
        secret = secrets.token_urlsafe(48)
    return DevTokenSigner(secret, ttl_s=int(os.getenv('DEV_TOKEN_TTL_S', str(8 * 3600))))


def principal_from_token(token: str | None, signer: DevTokenSigner, settings: AuthSettings) -> Principal:
    """Shared by HTTP and WebSocket. Raises HTTPException(401) when not allowed."""
    if not token:
        if settings.mode == 'required':
            raise HTTPException(401, 'authentication required', headers={'WWW-Authenticate': 'Bearer'})
        return Principal(user_id=ANONYMOUS_USER, authenticated=False)
    try:
        return signer.verify(token)
    except TokenError as exc:
        log.info('rejected token reason=%s', exc)          # reason code only, never the token
        raise HTTPException(401, 'invalid or expired token', headers={'WWW-Authenticate': 'Bearer'}) from exc


def bearer_token(request: Request) -> str | None:
    header = request.headers.get('authorization', '')
    scheme, _, value = header.partition(' ')
    if scheme.lower() != 'bearer' or not value.strip():
        if header:
            raise HTTPException(401, 'use Authorization: Bearer <token>', headers={'WWW-Authenticate': 'Bearer'})
        return None
    return value.strip()


def current_user(request: Request) -> Principal:
    """FastAPI dependency: the authenticated user for this request. Ignores any body user_id."""
    state = request.app.state
    return principal_from_token(bearer_token(request), state.token_signer, state.auth_settings)


class TaskOwnership:
    """task_id -> owner user_id, recorded by the gateway when a task is created.

    In-memory, because tasks themselves are still in the in-memory mock store. When Ramya's durable
    task table has user_id, ownership is read from there instead (same interface).
    """

    def __init__(self) -> None:
        self._owners: dict[str, str] = {}
        self._lock = threading.Lock()

    def record(self, task_id: str, user_id: str) -> None:
        with self._lock:
            existing = self._owners.setdefault(task_id, user_id)
        if existing != user_id:
            raise ValueError('task already owned by another user')

    def owner_of(self, task_id: str) -> str | None:
        return self._owners.get(task_id)

    def is_owner(self, task_id: str, user: Principal) -> bool:
        return self.owner_of(task_id) == user.user_id
