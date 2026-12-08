"""Business priority, durable backlog and configuration changes across restarts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib.metadata import version
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import QueueSettings, Settings
from app.main import create_app
from app.models import ServiceBusy
from app.queue.metrics import read_observability
from app.queue.store import QueueStore
from tests.helpers import make_pdf as pdf
from tests.helpers import submit


@pytest.fixture
def store(tmp_path):
    return QueueStore(
        Settings(preload_models=False),
        QueueSettings(database=str(tmp_path / "queue.db")),
    )


def test_upload_recovery_records_have_unique_tokens_and_survive_restart(store):
    with ThreadPoolExecutor(max_workers=16) as pool:
        tokens = list(pool.map(lambda _: store.reserve_upload(), range(64)))
    assert len(set(tokens)) == 64
    reopened = QueueStore(store.settings, store.config)
    assert all(reopened.renew_upload(token) for token in tokens)
    for token in tokens:
        reopened.release_upload(token)
    with reopened.connect() as connection:
        assert connection.execute("SELECT count(*) FROM uploads").fetchone()[0] == 0


def test_env_is_the_only_source_of_capacity_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_PENDING", "2")
    monkeypatch.setenv("QUEUE_MAX_UPLOADS", "2")
    monkeypatch.setenv("QUEUE_DATABASE", str(tmp_path / "queue.db"))
    original = QueueStore(Settings.from_env(), QueueSettings.from_env())
    jobs = [submit(original)[0] for _ in range(2)]
    tokens = [original.reserve_upload() for _ in range(2)]

    monkeypatch.setenv("MAX_PENDING", "1")
    monkeypatch.setenv("QUEUE_MAX_UPLOADS", "1")
    lowered = QueueStore(Settings.from_env(), QueueSettings.from_env())
    assert read_observability(lowered)["queue"]["max_pending"] == 1
    assert all(lowered.get(job["id"])["state"] == "queued" for job in jobs)
    with pytest.raises(ServiceBusy):
        submit(lowered)
    for token in tokens:
        lowered.release_upload(token)
    lowered.release_upload(lowered.reserve_upload())

    monkeypatch.setenv("MAX_PENDING", "3")
    raised = QueueStore(Settings.from_env(), QueueSettings.from_env())
    submit(raised)
    assert raised.stats()["queued"] == 3


def test_backlog_survives_a_day_without_a_worker(store):
    now = [1000.0]
    store.clock = lambda: now[0]
    job, _ = submit(store, pages=1000)
    now[0] += 86401
    store.maintenance()
    reopened = QueueStore(store.settings, store.config, clock=lambda: now[0])
    assert reopened.get(job["id"])["state"] == "queued"
    assert reopened.claim(uuid4().hex)["id"] == job["id"]


def test_priority_then_fifo_without_page_or_age_heuristics(store):
    now = [1000.0]
    store.clock = lambda: now[0]
    first, _ = submit(store, pages=1000)
    now[0] += 1
    second, _ = submit(store, pages=1)
    assert store.claim(uuid4().hex, min_priority=1) is None
    now[0] += 120
    urgent, _ = submit(store, pages=1000, priority=1)
    assert store.claim(uuid4().hex)["id"] == urgent["id"]
    assert store.claim(uuid4().hex)["id"] == first["id"]
    assert store.claim(uuid4().hex)["id"] == second["id"]


def test_claim_prefers_lower_inflight_pages_even_with_more_running_jobs(store):
    now = [1000.0]
    store.clock = lambda: now[0]
    heavy, light = uuid4().hex, uuid4().hex

    def claim(pool):
        return store.claim(uuid4().hex, pool_id=pool)

    submit(store, pages=500)
    assert claim(heavy)["pages"] == 500
    for _ in range(2):
        submit(store, pages=10)
        assert claim(light)["pages"] == 10
    light_slot = uuid4().hex
    assert store.claim(light_slot, pool_id=light) is None
    now[0] += 0.1
    first, _ = submit(store, pages=100)
    now[0] += 0.1
    second, _ = submit(store, pages=200)

    # A coordinator restart preserves the pool membership of live leases.
    store = QueueStore(store.settings, store.config, clock=lambda: now[0])
    assert claim(heavy) is None
    assert store.claim(light_slot, pool_id=light)["id"] == first["id"]
    assert store.claim(light_slot, pool_id=light) is None
    assert claim(heavy)["id"] == second["id"]


def test_balancing_respects_reserved_slots_and_expires_idle_claims(store):
    now = [1000.0]
    store.clock = lambda: now[0]
    heavy, light = uuid4().hex, uuid4().hex
    submit(store, pages=500)
    store.claim(uuid4().hex, pool_id=heavy)
    vip = uuid4().hex
    assert store.claim(vip, 1, pool_id=light) is None

    regular, _ = submit(store, pages=10)
    assert store.claim(uuid4().hex, pool_id=heavy)["id"] == regular["id"]
    urgent, _ = submit(store, pages=20, priority=1)
    assert store.claim(uuid4().hex, pool_id=heavy) is None
    now[0] += max(1.0, 3 * store.config.poll_seconds)
    assert store.claim(uuid4().hex, pool_id=heavy)["id"] == urgent["id"]


def test_six_general_and_two_reserved_slots_leave_capacity_for_urgent_jobs(store):
    for _ in range(8):
        submit(store)
    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = list(
            pool.map(lambda minimum: store.claim(uuid4().hex, minimum), [0] * 6 + [1] * 2)
        )
    assert sum(job is not None for job in attempts) == 6
    urgent = [submit(store, priority=1)[0] for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        vip = list(pool.map(lambda _: store.claim(uuid4().hex, 1), range(2)))
    assert {job["id"] for job in vip} == {job["id"] for job in urgent}
    assert store.stats()["running"] == 8
    assert store.stats()["queued"] == 2


def test_urgent_reuse_promotes_existing_task_even_when_queue_is_full(store):
    store.settings = replace(store.settings, max_pending=1)
    first, _ = submit(store, "identical")
    urgent, reused = submit(store, "identical", priority=1)
    assert reused and urgent["id"] == first["id"] and urgent["priority"] == 1
    assert submit(store, "identical")[0]["priority"] == 1
    attempt = store.claim(uuid4().hex, 1)
    store.fail(attempt["id"], attempt["lease_token"])
    reopened = QueueStore(store.settings, store.config)
    assert reopened.get(first["id"])["priority"] == 1
    assert reopened.stats()["queued"] == 1


def test_http_priority_and_reserved_claim_work_through_the_public_contract(tmp_path):
    settings = Settings(preload_models=False)
    config = QueueSettings(
        database=str(tmp_path / "queue.db"),
        object_dir=str(tmp_path / "objects"),
        worker_token="worker",
    )
    with TestClient(create_app(settings, queue_settings=config)) as client:
        upload = {"file": ("test.pdf", pdf())}
        regular = client.post("/jobs", files=upload).json()
        assert regular["priority"] == 0
        request = {
            "worker_id": uuid4().hex,
            "pool_id": uuid4().hex,
            "model_revision": config.model_revision,
            "mineru_version": version("mineru"),
            "protocol_version": 4,
            "min_priority": 1,
        }
        headers = {"Authorization": "Bearer worker"}
        assert (
            client.post("/internal/worker/claim", headers=headers, json=request).status_code == 204
        )
        response = client.post("/jobs?priority=1", files=upload)
        assert response.status_code == 202, response.text
        urgent = response.json()
        assert urgent["reused"] and urgent["priority"] == 1
        attempt = client.post("/internal/worker/claim", headers=headers, json=request).json()
        assert attempt["id"] == regular["id"]
        for route in ("/jobs", "/v2/parse/file"):
            assert client.post(route + "?priority=2", files=upload).status_code == 422


def test_priority_worker_count_must_fit_inside_execution_pool():
    with pytest.raises(ValueError, match="PRIORITY_WORKERS"):
        Settings(parse_workers=2, priority_workers=3)
    with pytest.raises(ValueError, match="PRIORITY_WORKERS"):
        Settings(priority_workers=-1)
    assert Settings(parse_workers=8, priority_workers=2).priority_workers == 2
