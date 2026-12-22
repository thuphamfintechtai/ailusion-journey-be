"""Plans running in the background: survive a disconnect, resume after a reload, fail honestly."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from fakeredis import FakeAsyncRedis
from httpx import AsyncClient
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.llm import get_llm_client
from app.main import app
from app.models.user import User
from app.services import plan_jobs
from tests.conftest import _create_user
from tests.test_chat import auth, default_handler, fake_llm

PLAN_ID = "plan-0123456789abcdef"
OTHER_ID = "plan-fedcba9876543210"
FORM = {"destination": "Huế", "start_date": "2026-12-20", "end_date": "2026-12-21"}


class SlowLlm:
    """The LLM service, holding every plan until `finish` is set."""

    def __init__(self) -> None:
        self.finish = asyncio.Event()
        self.plans = 0
        self.fail_with: httpx.Response | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/plan"):
            return default_handler(request)
        self.plans += 1
        await self.finish.wait()
        return self.fail_with or httpx.Response(
            200,
            json={
                "plan": {"status": "ok", "destination": "Huế"},
                "request_text": "Lập lộ trình: Huế, 2 ngày",
                "reply": "**Lộ trình Huế 2 ngày**",
            },
        )


@pytest.fixture
async def llm() -> AsyncIterator[SlowLlm]:
    slow = SlowLlm()
    upstream = fake_llm(slow)
    app.dependency_overrides[get_llm_client] = lambda: upstream
    yield slow
    await plan_jobs.shutdown()
    app.dependency_overrides.pop(get_llm_client, None)


async def start(
    client: AsyncClient, headers: dict[str, str], plan_id: str = PLAN_ID, thread: str | None = None
) -> httpx.Response:
    path = f"/api/v1/chat/threads/{thread}/plan" if thread else "/api/v1/chat/plan"
    return await client.post(
        path, json={"form": FORM, "plan_thread_id": plan_id, "background": True}, headers=headers
    )


async def until(check: Callable[[dict[str, object]], bool], read: Callable[[], object]) -> dict:  # type: ignore[type-arg]
    for _ in range(200):
        body = (await read()).json()  # type: ignore[misc]
        if check(body):
            return body  # type: ignore[no-any-return]
        await asyncio.sleep(0.01)
    raise AssertionError(f"never happened, last: {json.dumps(body)}")


async def ended(client: AsyncClient, headers: dict[str, str]) -> dict:  # type: ignore[type-arg]
    return await until(
        lambda b: b["status"] != "running",
        lambda: client.get(f"/api/v1/chat/plans/{PLAN_ID}", headers=headers),
    )


async def test_background_plan_answers_now_and_is_saved_later(
    client: AsyncClient, user: User, redis: FakeAsyncRedis, llm: SlowLlm
) -> None:
    headers = await auth(client, user)
    resp = await start(client, headers)
    assert resp.status_code == 202, resp.text
    job = resp.json()
    assert job["status"] == "running" and job["plan_thread_id"] == PLAN_ID
    thread = job["thread_id"]

    # Reopened while planning: the conversation says so, with the form.
    history = (await client.get(f"/api/v1/chat/threads/{thread}", headers=headers)).json()
    assert history["messages"] == []
    assert history["plan_job"]["status"] == "running"
    assert history["plan_job"]["form"] == FORM

    llm.finish.set()
    done = await ended(client, headers)
    assert done["status"] == "done" and done["thread_id"] == thread

    history = (await client.get(f"/api/v1/chat/threads/{thread}", headers=headers)).json()
    assert [m["role"] for m in history["messages"]] == ["human", "ai"]
    assert history["messages"][1]["plan"]["result"]["destination"] == "Huế"
    assert history["plan_job"] is None
    assert await redis.get(f"plan:running:{user.id}") is None


async def test_one_plan_at_a_time_and_a_repeated_request_joins_it(
    client: AsyncClient, user: User, llm: SlowLlm
) -> None:
    headers = await auth(client, user)
    first = await start(client, headers)
    again = await start(client, headers)
    assert again.status_code == 202 and again.json()["thread_id"] == first.json()["thread_id"]

    other = await start(client, headers, OTHER_ID)
    assert other.status_code == 409 and other.json()["code"] == "plan_running"
    # Neither the repeat nor the refused one left an empty conversation behind.
    threads = (await client.get("/api/v1/chat/threads", headers=headers)).json()
    assert threads["total"] == 1

    llm.finish.set()
    await ended(client, headers)
    assert llm.plans == 1
    assert (await start(client, headers, OTHER_ID)).status_code == 202


async def test_failed_background_plan_says_why_and_leaves_no_conversation(
    client: AsyncClient, user: User, llm: SlowLlm
) -> None:
    headers = await auth(client, user)
    llm.fail_with = httpx.Response(422, json={"detail": "Chưa có địa điểm cho Huế"})
    llm.finish.set()
    await start(client, headers)
    job = await ended(client, headers)
    assert job["status"] == "failed"
    assert job["error"] == "Chưa có địa điểm cho Huế" and job["code"] == "validation_error"
    assert (await client.get("/api/v1/chat/threads", headers=headers)).json()["total"] == 0


async def test_failure_shows_in_the_conversation_until_the_user_moves_on(
    client: AsyncClient, user: User, llm: SlowLlm
) -> None:
    headers = await auth(client, user)
    thread = (
        await client.post("/api/v1/chat", json={"message": "Đi Huế"}, headers=headers)
    ).json()["thread_id"]
    llm.fail_with = httpx.Response(500)
    llm.finish.set()
    await start(client, headers, thread=thread)
    await ended(client, headers)

    url = f"/api/v1/chat/threads/{thread}"
    assert (await client.get(url, headers=headers)).json()["plan_job"]["status"] == "failed"
    await client.post(
        "/api/v1/chat", json={"message": "Thôi", "thread_id": thread}, headers=headers
    )
    assert (await client.get(url, headers=headers)).json()["plan_job"] is None


async def test_plan_lost_in_a_crash_reads_as_interrupted(
    client: AsyncClient, user: User, redis: FakeAsyncRedis, llm: SlowLlm
) -> None:
    headers = await auth(client, user)
    thread = (await start(client, headers)).json()["thread_id"]
    await until(lambda _: llm.plans == 1, lambda: client.get("/health"))
    # The process died: nobody renews these two, so they expire.
    await redis.delete(f"plan:job:{user.id}:{PLAN_ID}", f"plan:running:{user.id}")

    job = (await client.get(f"/api/v1/chat/plans/{PLAN_ID}", headers=headers)).json()
    assert job["status"] == "failed" and job["code"] == "plan_interrupted"
    history = (await client.get(f"/api/v1/chat/threads/{thread}", headers=headers)).json()
    assert history["plan_job"]["code"] == "plan_interrupted"
    assert history["plan_job"]["form"] == FORM


async def test_shutdown_records_running_plans_as_interrupted(
    client: AsyncClient, user: User, redis: FakeAsyncRedis, llm: SlowLlm
) -> None:
    headers = await auth(client, user)
    await start(client, headers)
    await until(lambda _: llm.plans == 1, lambda: client.get("/health"))
    await plan_jobs.shutdown()
    job = (await client.get(f"/api/v1/chat/plans/{PLAN_ID}", headers=headers)).json()
    assert job["code"] == "plan_interrupted"
    assert await redis.get(f"plan:running:{user.id}") is None


async def test_heartbeat_keeps_a_long_plan_alive(
    client: AsyncClient,
    user: User,
    redis: FakeAsyncRedis,
    llm: SlowLlm,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plan_jobs, "HEARTBEAT_SECONDS", 0.02)
    headers = await auth(client, user)
    await start(client, headers)
    for key in (f"plan:job:{user.id}:{PLAN_ID}", f"plan:running:{user.id}"):
        await redis.expire(key, 3)
    await asyncio.sleep(0.1)
    for key in (f"plan:job:{user.id}:{PLAN_ID}", f"plan:running:{user.id}"):
        assert await redis.ttl(key) > 3


async def test_someone_elses_plan_is_404(
    client: AsyncClient, user: User, db: AsyncSession, llm: SlowLlm
) -> None:
    owner = await auth(client, user)
    await start(client, owner)
    stranger = await auth(client, await _create_user(db, "stranger@example.com"))
    assert (await client.get(f"/api/v1/chat/plans/{PLAN_ID}", headers=stranger)).status_code == 404
    # Reusing the id starts a plan of their own and does not touch the first user's.
    theirs = (await start(client, stranger)).json()
    mine = (await client.get(f"/api/v1/chat/plans/{PLAN_ID}", headers=owner)).json()
    assert theirs["thread_id"] != mine["thread_id"]


async def test_no_free_database_connection_is_a_503(
    client: AsyncClient, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await auth(client, user)

    async def exhausted(**_: object) -> None:
        raise PoolTimeoutError("QueuePool limit reached")

    monkeypatch.setattr("app.services.chat_service.list_threads", exhausted)
    resp = await client.get("/api/v1/chat/threads", headers=headers)
    assert resp.status_code == 503 and resp.json()["code"] == "database_unavailable"
