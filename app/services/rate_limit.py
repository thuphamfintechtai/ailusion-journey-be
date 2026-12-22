"""Counters in Redis that slow down password guessing and bulk sign-ups.

Fixed window: the first hit starts the clock, the key expires by itself. Good enough to stop
a script; a burst across two windows can reach twice the limit.
"""

from dataclasses import dataclass

from fastapi import Request
from redis.asyncio import Redis

from app.core.exceptions import TooManyRequestsError


@dataclass(frozen=True)
class Limit:
    name: str
    times: int
    seconds: int


# Failed logins only: signing in correctly many times is nobody's attack. Per email *and*
# address, so a stranger cannot lock someone out of their own account.
LOGIN_ACCOUNT = Limit("login-account", 10, 15 * 60)
LOGIN_ADDRESS = Limit("login-address", 50, 15 * 60)
REGISTER_ADDRESS = Limit("register-address", 20, 60 * 60)
FORGOT_EMAIL = Limit("forgot-email", 5, 60 * 60)
FORGOT_ADDRESS = Limit("forgot-address", 20, 60 * 60)


def client_address(request: Request) -> str:
    """The visitor's address. Cloudflare sets CF-Connecting-IP itself and overwrites whatever
    the visitor sent; X-Forwarded-For keeps the visitor's own value, so it can be faked."""
    from_cloudflare = request.headers.get("cf-connecting-ip")
    if from_cloudflare:
        return from_cloudflare
    return request.client.host if request.client else "unknown"


async def check(redis: Redis, limit: Limit, who: str) -> None:
    """429 if `who` is over the limit. Does not count."""
    count = await redis.get(_key(limit, who))
    if count is not None and int(count) >= limit.times:
        raise await _too_many(redis, limit, who)


async def hit(redis: Redis, limit: Limit, who: str) -> None:
    """Count one, then 429 if that is over the limit."""
    key = _key(limit, who)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, limit.seconds, nx=True)
        count, _ = await pipe.execute()
    if int(count) > limit.times:
        raise await _too_many(redis, limit, who)


async def clear(redis: Redis, limit: Limit, who: str) -> None:
    await redis.delete(_key(limit, who))


async def _too_many(redis: Redis, limit: Limit, who: str) -> TooManyRequestsError:
    wait = await redis.ttl(_key(limit, who))
    return TooManyRequestsError(retry_after=wait if wait > 0 else limit.seconds)


def _key(limit: Limit, who: str) -> str:
    return f"limit:{limit.name}:{who}"
