"""Process-local fixed-window rate limiting for public and authenticated request paths.

The counters are process-local, so production deployments with multiple API replicas must
replace this limiter with a shared store (Redis or an atomic database-backed counter).
"""
import time
from collections import defaultdict
from functools import lru_cache

from fastapi import Depends, HTTPException, Request, status

from app.api.deps import Actor, get_current_actor
from app.core.config import get_settings


class _FixedWindowLimiter:
    def __init__(self, *, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._buckets: dict[str, list[float]] = defaultdict(list)

    def check(self, key: str) -> None:
        now = time.monotonic()
        timestamps = self._buckets[key]
        cutoff = now - self.window_seconds
        while timestamps and timestamps[0] < cutoff:
            timestamps.pop(0)
        if len(timestamps) >= self.max_requests:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please try again later.",
            )
        timestamps.append(now)


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@lru_cache
def _limiter(setting_name: str, *, window_seconds: int) -> _FixedWindowLimiter:
    return _FixedWindowLimiter(
        max_requests=getattr(get_settings(), setting_name), window_seconds=window_seconds
    )


def _register_limiter():
    return _limiter("rate_limit_register_per_minute", window_seconds=60)


def _login_limiter():
    return _limiter("rate_limit_login_per_minute", window_seconds=60)


def _password_reset_limiter():
    return _limiter("rate_limit_password_reset_per_hour", window_seconds=3600)


def _upload_limiter():
    return _limiter("rate_limit_upload_per_minute", window_seconds=60)


def _ask_question_limiter():
    return _limiter("rate_limit_ask_question_per_minute", window_seconds=60)


def _ticket_write_limiter():
    return _limiter("rate_limit_ticket_write_per_minute", window_seconds=60)


def _public_support_limiter():
    return _limiter("rate_limit_public_support_per_minute", window_seconds=60)


async def rate_limit_login(request: Request) -> None:
    _login_limiter().check(_client_key(request))


async def rate_limit_register(request: Request) -> None:
    _register_limiter().check(_client_key(request))


async def rate_limit_password_reset(request: Request) -> None:
    _password_reset_limiter().check(_client_key(request))


async def rate_limit_public_support(request: Request) -> None:
    _public_support_limiter().check(_client_key(request))


async def rate_limit_document_upload(actor: Actor = Depends(get_current_actor)) -> None:
    _upload_limiter().check(str(actor.user_id))


async def rate_limit_ask_question(actor: Actor = Depends(get_current_actor)) -> None:
    _ask_question_limiter().check(str(actor.user_id))


async def rate_limit_ticket_write(actor: Actor = Depends(get_current_actor)) -> None:
    _ticket_write_limiter().check(str(actor.user_id))
