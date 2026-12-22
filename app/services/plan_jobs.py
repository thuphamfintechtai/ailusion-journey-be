"""Trip plans that outlive the request that started them.

A plan takes minutes, longer than the proxy in front of us keeps a silent request open
(Cloudflare: ~100 s), and people reload or lock their phone meanwhile. So the plan runs as
a task of this process and its state lives in Redis:

    plan:job:<user>:<plan_id>   ->  PlanJob as JSON
    plan:running:<user_id>      ->  the one plan this user is waiting for
    plan:chat:<thread_id>       ->  the last plan started from this conversation, as it started

While the plan runs, the first two expire after `RUNNING_TTL` unless the heartbeat renews
them. If this process dies, they vanish by themselves and the plan reads as interrupted
instead of "running" forever. The plan itself is saved in the conversation, not here.
"""

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Callable, Coroutine
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.schemas.chat import ChatPlanReply, PlanJob
from app.services import plan_service

logger = logging.getLogger(__name__)

RUNNING_TTL = 45
HEARTBEAT_SECONDS = 10.0

INTERRUPTED = "Hệ thống vừa khởi động lại nên lộ trình bị dừng giữa chừng. Bạn bấm lập lại nhé."
FAILED = "Chưa lập được lộ trình, bạn thử lại nhé."
ALREADY_RUNNING = "Bạn đang có một lộ trình chưa lập xong. Chờ xong rồi hãy lập lộ trình mới."

# asyncio only keeps weak references to tasks: without this a running plan could be collected.
_tasks: set[asyncio.Task[ChatPlanReply]] = set()


async def start(
    *,
    redis: Redis,
    user_id: uuid.UUID,
    job: PlanJob,
    work: Callable[[], Coroutine[Any, Any, ChatPlanReply]],
) -> asyncio.Task[ChatPlanReply]:
    """Run `work` in the background as the user's only running plan (409 if there is one)."""
    lock = _running_key(user_id)
    if not await redis.set(lock, job.plan_thread_id, ex=RUNNING_TTL, nx=True):
        raise ConflictError(ALREADY_RUNNING, code="plan_running")
    await _save(redis, user_id, job, ttl=RUNNING_TTL)
    await redis.set(_chat_key(job.thread_id), job.model_dump_json(), ex=_kept_for())

    task = asyncio.create_task(_run(redis, user_id, job, work), name=job.plan_thread_id)
    _tasks.add(task)
    task.add_done_callback(_finished)
    return task


async def get(*, redis: Redis, user_id: uuid.UUID, plan_thread_id: str) -> PlanJob:
    """State of one of the user's plans; 404 for an unknown plan or someone else's."""
    raw = await redis.get(_job_key(user_id, plan_thread_id))
    if raw is not None:
        return PlanJob.model_validate_json(raw)
    # Claimed by this user but no state left: the process running it is gone.
    await plan_service.ensure_owned(redis=redis, user_id=user_id, thread_id=plan_thread_id)
    return PlanJob(
        plan_thread_id=plan_thread_id,
        status="failed",
        error=INTERRUPTED,
        code="plan_interrupted",
    )


async def of_conversation(*, redis: Redis, user_id: uuid.UUID, thread_id: str) -> PlanJob | None:
    """The conversation's last plan if it is still running or failed (a finished one is in the
    messages), so reopening the conversation can pick up where the user left."""
    raw = await redis.get(_chat_key(thread_id))
    if raw is None:
        return None
    started = PlanJob.model_validate_json(raw)
    try:
        job = await get(redis=redis, user_id=user_id, plan_thread_id=started.plan_thread_id)
    except NotFoundError:
        return None
    if job.status == "done":
        return None
    # An interrupted plan has lost its own state; the form it started with is still here.
    return started.model_copy(update={"status": job.status, "error": job.error, "code": job.code})


async def shutdown() -> None:
    """Stop running plans and record them as interrupted, while Redis is still connected."""
    tasks = list(_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _run(
    redis: Redis,
    user_id: uuid.UUID,
    job: PlanJob,
    work: Callable[[], Coroutine[Any, Any, ChatPlanReply]],
) -> ChatPlanReply:
    heartbeat = asyncio.create_task(_keep_alive(redis, user_id, job.plan_thread_id))
    end = job.model_copy(update={"status": "failed", "error": FAILED, "code": "internal_error"})
    try:
        reply = await work()
        end = job.model_copy(update={"status": "done"})
        return reply
    except asyncio.CancelledError:
        end.error, end.code = INTERRUPTED, "plan_interrupted"
        raise
    except AppError as exc:
        end.error, end.code = exc.message, exc.code
        raise
    finally:
        heartbeat.cancel()
        # The plan is already saved (or already failed): losing its state must not hide that.
        with contextlib.suppress(RedisError):
            await _save(redis, user_id, end, ttl=_kept_for())
            if await redis.get(_running_key(user_id)) == job.plan_thread_id:
                await redis.delete(_running_key(user_id))


async def _keep_alive(redis: Redis, user_id: uuid.UUID, plan_thread_id: str) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            await redis.expire(_running_key(user_id), RUNNING_TTL)
            await redis.expire(_job_key(user_id, plan_thread_id), RUNNING_TTL)
        except RedisError:
            logger.warning("Could not renew plan %s, will retry", plan_thread_id)


def _finished(task: asyncio.Task[ChatPlanReply]) -> None:
    _tasks.discard(task)
    if task.cancelled():
        logger.warning("Plan %s interrupted by shutdown", task.get_name())
        return
    # Reading the exception also marks it as handled: in background mode nobody awaits it.
    exc = task.exception()
    if isinstance(exc, AppError):
        logger.warning("Plan %s failed: %s", task.get_name(), exc.message)
    elif exc is not None:
        logger.error("Plan %s crashed", task.get_name(), exc_info=exc)


async def _save(redis: Redis, user_id: uuid.UUID, job: PlanJob, *, ttl: int) -> None:
    await redis.set(_job_key(user_id, job.plan_thread_id), job.model_dump_json(), ex=ttl)


def new_job(*, plan_thread_id: str, thread_id: str, form: dict[str, Any]) -> PlanJob:
    return PlanJob(
        plan_thread_id=plan_thread_id,
        thread_id=thread_id,
        status="running",
        form=form,
        started_at=time.time(),
    )


def _kept_for() -> int:
    return settings.PLAN_THREAD_TTL_MINUTES * 60


def _job_key(user_id: uuid.UUID, plan_thread_id: str) -> str:
    return f"plan:job:{user_id}:{plan_thread_id}"


def _running_key(user_id: uuid.UUID) -> str:
    return f"plan:running:{user_id}"


def _chat_key(thread_id: str) -> str:
    return f"plan:chat:{thread_id}"
