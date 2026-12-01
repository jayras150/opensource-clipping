"""Orchestrator tests with mocked Vast.ai and S3 (no network, no GPU)."""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from orchestrator import store as store_mod
from orchestrator.cleanup_worker import sweep
from orchestrator.cloud import Cloud
from orchestrator.config import Settings, load_settings
from orchestrator.server import create_app
from orchestrator.store import (
    CANCELLED, COMPLETED, FAILED, PROVISIONING, RUNNING, TERMINAL_STATES, Store,
)


class FakeVast:
    def __init__(self):
        self.created = []
        self.destroyed = []
        self.fail_create = False

    def create_instance(self, image, env, offer_id=None, disk_gb=32):
        if self.fail_create:
            raise RuntimeError("no offers")
        self.created.append({"image": image, "env": env})
        return {"new_contract": 4242}

    def get_instance(self, instance_id):
        return {"id": instance_id}

    def destroy_instance(self, instance_id):
        self.destroyed.append(instance_id)
        return True


class FakeStorage:
    def __init__(self):
        self.objects = []

    def presign(self, job_id, relative="render_manifest.json"):
        return f"https://fake.s3/{job_id}/{relative}"

    def presigned_clips(self, job_id):
        return [{"rank": 1, "filename": "highlight_rank_1_ready.mp4",
                 "url": f"https://fake.s3/{job_id}/highlight_rank_1_ready.mp4",
                 "thumbnail_url": None}]

    def manifest(self, job_id):
        return [{"rank": 1, "status": "success",
                 "video_path": f"/app/out/highlight_rank_1_ready.mp4"}]


@pytest.fixture
def env(tmp_path):
    store_mod._jobs.clear()
    settings = Settings(
        vast_image="docker.io/acme/osc-worker:latest",
        s3_bucket="bucket", s3_endpoint="https://r2.example",
        store_path=str(tmp_path / "jobs.json"), ttl=7200,
        heartbeat_timeout=600, health_check_interval=60,
    )
    store = Store(settings.store_path)
    vast, storage = FakeVast(), FakeStorage()
    cloud = Cloud(settings, store, vast=vast, storage=storage)
    app = create_app(settings=settings, store=store, cloud=cloud, start_watchdog=False)
    yield {
        "settings": settings, "store": store, "cloud": cloud,
        "vast": vast, "storage": storage, "client": TestClient(app),
        "path": settings.store_path,
    }
    store_mod._jobs.clear()


def test_create_job_provisions_and_persists_atomically(env):
    response = env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/abc", "config": {"clips": 3}})
    assert response.status_code == 201
    body = response.json()
    assert body["state"] == PROVISIONING
    assert env["vast"].created, "instance harus dibuat oleh background task"

    job = env["store"].get(body["job_id"])
    assert job["instance_id"] == "4242"
    assert job["needs_destroy"] is True
    assert job["config"] == {"clips": 3}

    on_disk = json.loads(open(env["path"], encoding="utf-8").read())
    assert body["job_id"] in on_disk
    leftovers = [n for n in os.listdir(os.path.dirname(env["path"])) if n.startswith(".jobs-")]
    assert leftovers == [], "atomic write tidak boleh meninggalkan temp file"


def test_provisioning_failure_ends_in_terminal_failed(env):
    env["vast"].fail_create = True
    body = env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/abc"}).json()
    job = env["store"].get(body["job_id"])
    assert job["state"] == FAILED
    assert job["finished_at"] is not None
    assert "Provisioning gagal" in job["error"]


def test_status_completed_destroys_instance_once(env):
    job_id = env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/abc"}).json()["job_id"]

    running = env["client"].post(f"/api/cloud/jobs/{job_id}/status", json={"state": "running", "progress": 40})
    assert running.status_code == 200
    assert running.json()["state"] == RUNNING

    done = env["client"].post(
        f"/api/cloud/jobs/{job_id}/status",
        json={"state": "completed", "progress": 100, "message": "selesai"},
    )
    assert done.status_code == 200
    job = env["store"].get(job_id)
    assert job["state"] == COMPLETED
    assert job["finished_at"]
    assert env["vast"].destroyed == ["4242"]
    assert job["needs_destroy"] is False

    # Duplicate callback must not destroy again nor revive the job.
    again = env["client"].post(f"/api/cloud/jobs/{job_id}/status", json={"state": "completed"})
    assert again.json()["state"] == COMPLETED
    assert env["vast"].destroyed == ["4242"]


def test_status_rejects_unknown_state_and_missing_job(env):
    job_id = env["client"].post("/api/cloud/jobs", json={"url": "u"}).json()["job_id"]
    assert env["client"].post(f"/api/cloud/jobs/{job_id}/status", json={"state": "bogus"}).status_code == 400
    assert env["client"].get("/api/cloud/jobs/doesnotexist").status_code == 404
    assert env["client"].get("/api/cloud/jobs/bad%20id").status_code == 400


def test_late_heartbeat_does_not_revive_terminal_job(env):
    job_id = env["store"].create({}, url="u")["id"]
    env["store"].begin_running(job_id)
    env["store"].apply_status(job_id, FAILED, error="boom")
    env["store"].apply_status(job_id, RUNNING, progress=10)
    assert env["store"].get(job_id)["state"] == FAILED


def test_delete_cancels_and_destroys(env):
    job_id = env["client"].post("/api/cloud/jobs", json={"url": "u"}).json()["job_id"]
    response = env["client"].delete(f"/api/cloud/jobs/{job_id}")
    assert response.status_code == 200
    assert response.json()["state"] == CANCELLED
    assert env["vast"].destroyed == ["4242"]
    assert env["store"].get(job_id)["needs_destroy"] is False


def test_destroy_instance_is_idempotent(env):
    env["store"].create({}, url="u", job_id="jobx")
    env["store"].update("jobx", instance_id="99", needs_destroy=True)
    assert env["cloud"].destroy_instance("jobx") is True
    assert env["cloud"].destroy_instance("jobx") is True
    assert env["vast"].destroyed == ["99"]


def test_watchdog_destroys_expired_and_orphan_jobs(env):
    settings = env["settings"]
    expired_id = env["store"].create({}, url="u")["id"]
    env["store"].begin_running(expired_id, instance_id="777")
    env["store"].update(expired_id, last_seen=(
        datetime.now(timezone.utc) - timedelta(seconds=700)).isoformat())

    orphan_id = env["store"].create({}, url="u")["id"]
    env["store"].update(orphan_id, instance_id="888", needs_destroy=True, state=FAILED)

    destroyed = sweep(env["store"], env["cloud"], settings.ttl, settings.heartbeat_timeout)
    assert sorted(destroyed) == sorted([expired_id, orphan_id])
    assert sorted(env["vast"].destroyed) == ["777", "888"]
    assert env["store"].get(expired_id)["state"] == FAILED
    assert env["store"].get(expired_id)["needs_destroy"] is False


def test_watchdog_ignores_healthy_running_job(env):
    job_id = env["store"].create({}, url="u")["id"]
    env["store"].begin_running(job_id, instance_id="555")
    assert sweep(env["store"], env["cloud"], env["settings"].ttl, env["settings"].heartbeat_timeout) == []
    assert env["vast"].destroyed == []


def test_download_requires_completed_and_returns_presigned(env):
    job_id = env["store"].create({}, url="u")["id"]
    assert env["client"].get(f"/api/cloud/jobs/{job_id}/download").status_code == 409

    env["store"].apply_status(job_id, COMPLETED, progress=100)
    info = env["client"].get(f"/api/cloud/jobs/{job_id}/download").json()
    assert info["manifest_url"] == f"https://fake.s3/{job_id}/render_manifest.json"
    assert info["clips"][0]["filename"] == "highlight_rank_1_ready.mp4"

    detail = env["client"].get(f"/api/cloud/jobs/{job_id}").json()
    assert detail["state"] == COMPLETED
    assert detail["result_url"] == info["manifest_url"]


def test_retry_requires_terminal_and_reprovisions(env):
    job_id = env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/abc"}).json()["job_id"]
    assert env["client"].post(f"/api/cloud/jobs/{job_id}/retry").status_code == 409

    env["store"].apply_status(job_id, FAILED, error="render failed")
    env["vast"].created.clear()
    response = env["client"].post(f"/api/cloud/jobs/{job_id}/retry")
    assert response.status_code == 200
    assert response.json()["state"] == PROVISIONING
    job = env["store"].get(job_id)
    assert job["error"] is None
    assert job["instance_id"] == "4242"
    assert env["vast"].created


def test_recovery_marks_active_jobs_failed_with_orphan_flag(tmp_path):
    store_mod._jobs.clear()
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({
        "a": {"id": "a", "state": RUNNING, "instance_id": "1", "created_at": "2026-01-01T00:00:00+00:00"},
        "b": {"id": "b", "state": COMPLETED, "created_at": "2026-01-01T00:00:00+00:00"},
    }), encoding="utf-8")
    store = Store(str(path))
    a, b = store.get("a"), store.get("b")
    assert a["state"] == FAILED and a["needs_destroy"] is True
    assert b["state"] == COMPLETED
    store_mod._jobs.clear()


def test_health_reports_counts(env):
    env["store"].create({}, url="u")
    body = env["client"].get("/api/cloud/health").json()
    assert body["ok"] is True
    assert body["jobs_total"] == 1
    assert body["jobs_active"] == 1
    assert body["storage"] is True


def test_terminal_states_cover_plan(env):
    assert TERMINAL_STATES == {COMPLETED, FAILED, CANCELLED}


def test_create_rejects_second_job_when_limit_reached(env):
    first = env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/one"})
    assert first.status_code == 201

    second = env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/two"})
    assert second.status_code == 429
    assert "MAX_CONCURRENT_JOBS=1" in second.json()["detail"]
    assert len(env["vast"].created) == 1, "tidak boleh ada instance kedua"
    assert len(env["store"].all()) == 1


def test_concurrency_limit_frees_up_after_terminal(env):
    first = env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/one"}).json()
    env["store"].apply_status(first["job_id"], COMPLETED, progress=100)

    second = env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/two"})
    assert second.status_code == 201
    assert len(env["vast"].created) == 2


def test_retry_respects_concurrency_limit(env):
    failed = env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/one"}).json()
    env["store"].apply_status(failed["job_id"], FAILED, error="boom")
    env["client"].post("/api/cloud/jobs", json={"url": "https://youtu.be/two"})

    response = env["client"].post(f"/api/cloud/jobs/{failed['job_id']}/retry")
    assert response.status_code == 429
    assert env["store"].get(failed["job_id"])["state"] == FAILED
    assert len(env["vast"].created) == 2


@pytest.fixture
def secured(tmp_path):
    store_mod._jobs.clear()
    settings = Settings(
        store_path=str(tmp_path / "jobs.json"),
        worker_callback_token="s3cret-token",
    )
    store = Store(settings.store_path)
    cloud = Cloud(settings, store, vast=FakeVast(), storage=FakeStorage())
    app = create_app(settings=settings, store=store, cloud=cloud, start_watchdog=False)
    job_id = store.create({}, url="u")["id"]
    yield {"store": store, "client": TestClient(app), "job_id": job_id}
    store_mod._jobs.clear()


def test_status_requires_callback_token_when_configured(secured):
    client, job_id = secured["client"], secured["job_id"]
    url = f"/api/cloud/jobs/{job_id}/status"

    assert client.post(url, json={"state": "running"}).status_code == 401
    assert client.post(url, json={"state": "running", "token": "wrong"}).status_code == 401
    assert secured["store"].get(job_id)["state"] == PROVISIONING

    ok = client.post(url, json={"state": "running", "progress": 10},
                     headers={"X-Worker-Token": "s3cret-token"})
    assert ok.status_code == 200
    assert ok.json()["state"] == RUNNING


def test_status_accepts_token_in_query_or_payload(secured):
    client, job_id = secured["client"], secured["job_id"]
    url = f"/api/cloud/jobs/{job_id}/status"

    assert client.post(f"{url}?token=s3cret-token", json={"state": "running"}).status_code == 200
    assert client.post(url, json={"state": "failed", "token": "s3cret-token"}).status_code == 200
    assert secured["store"].get(job_id)["state"] == FAILED


def test_status_is_open_when_no_token_configured(env):
    job_id = env["store"].create({}, url="u")["id"]
    assert env["client"].post(
        f"/api/cloud/jobs/{job_id}/status", json={"state": "running"}
    ).status_code == 200


def test_worker_env_forwards_openai_compat_only_when_configured():
    off = load_settings({"VAST_API_KEY": "vast-secret", "OPENAI_API_KEY": "cloud-key"})
    assert not any(key.startswith("OPENAI") for key in off.worker_env)
    assert "VAST_API_KEY" not in off.worker_env

    on = load_settings({
        "VAST_API_KEY": "vast-secret",
        "OPENAI_BASE_URL": "https://gateway.example/v1",
        "OPENAI_COMPAT_MODEL": "operator-model",
        "OPENAI_API_KEY": "cloud-key",
    })
    env = on.worker_env
    # Canonical scoped names only; the generic key/name is never forwarded.
    assert env["OPENAI_COMPAT_BASE_URL"] == "https://gateway.example/v1"
    assert env["OPENAI_COMPAT_MODEL"] == "operator-model"
    assert env["OPENAI_COMPAT_API_KEY"] == "cloud-key"
    assert "OPENAI_API_KEY" not in env
    assert "VAST_API_KEY" not in env


def test_provision_forwards_job_url_and_config_to_worker(env):
    job = env["store"].create({}, url="https://youtu.be/abc")
    env["cloud"].provision(job["id"], {"clips": 2, "ai_provider": "openai"}, "https://youtu.be/abc")
    sent = env["vast"].created[-1]["env"]
    assert sent["VAST_JOB_ID"] == job["id"]
    assert sent["OSC_JOB_URL"] == "https://youtu.be/abc"
    assert json.loads(sent["OSC_JOB_CONFIG"]) == {"clips": 2, "ai_provider": "openai"}


def test_worker_env_prefers_scoped_openai_key():
    settings = load_settings({
        "OPENAI_COMPAT_BASE_URL": "https://gateway.example",
        "OPENAI_COMPAT_MODEL": "m",
        "OPENAI_COMPAT_API_KEY": "scoped-key",
        "OPENAI_API_KEY": "generic-key",
    })
    assert settings.worker_env["OPENAI_COMPAT_API_KEY"] == "scoped-key"


def test_vast_create_instance_asks_for_cmd_runtype(monkeypatch):
    from orchestrator import cloud as cloud_mod

    sent = {}

    class FakeResponse:
        def read(self):
            return b'{"new_contract": 1}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout):
        sent["body"] = json.loads(request.data)
        return FakeResponse()

    monkeypatch.setattr(cloud_mod.urllib.request, "urlopen", fake_urlopen)
    cloud_mod.VastClient("key", "https://vast.example").create_instance(
        "img", {"A": "b"}, offer_id="123"
    )
    # runtype=args runs the image CMD; the default launches sshd, which the
    # CUDA runtime image lacks, so the worker never starts.
    assert sent["body"]["runtype"] == "args"