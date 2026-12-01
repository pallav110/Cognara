import json

import pytest

from services import schema_refresh_jobs
from services.cache import redis_manager


class FakeRedis:
    def __init__(self):
        self.values = {}

    async def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def setex(self, key, ttl, value):
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)

    async def delete(self, key):
        return int(self.values.pop(key, None) is not None)


@pytest.fixture
def fake_redis():
    original = redis_manager.client
    client = FakeRedis()
    redis_manager.client = client
    try:
        yield client
    finally:
        redis_manager.client = original


@pytest.mark.asyncio
async def test_refresh_job_is_deduplicated_per_connection(fake_redis):
    first, created = await schema_refresh_jobs.create_schema_refresh_job(
        connection_id=12,
        connection_user_id=7,
        requested_by_user_id=9,
    )
    duplicate, duplicate_created = await schema_refresh_jobs.create_schema_refresh_job(
        connection_id=12,
        connection_user_id=7,
        requested_by_user_id=10,
    )

    assert created is True
    assert duplicate_created is False
    assert duplicate["request_id"] == first["request_id"]
    assert duplicate["requested_by_user_id"] == 9


@pytest.mark.asyncio
async def test_refresh_job_tracks_terminal_state_and_owner_safe_release(fake_redis):
    job, _ = await schema_refresh_jobs.create_schema_refresh_job(
        connection_id=21,
        connection_user_id=4,
    )
    request_id = job["request_id"]
    completed = await schema_refresh_jobs.update_schema_refresh_job(
        request_id,
        status="completed",
        progress_percent=100,
        message="Done",
        result={"schema_changed": True},
    )
    assert completed["completed_at"]
    assert completed["result"] == {"schema_changed": True}

    await schema_refresh_jobs.release_schema_refresh_job(21, "different_request")
    assert await fake_redis.get(schema_refresh_jobs._active_key(21)) == request_id
    await schema_refresh_jobs.release_schema_refresh_job(21, request_id)
    assert await fake_redis.get(schema_refresh_jobs._active_key(21)) is None

    raw = await fake_redis.get(schema_refresh_jobs._job_key(request_id))
    assert json.loads(raw)["status"] == "completed"
