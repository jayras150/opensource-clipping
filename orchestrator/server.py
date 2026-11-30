"""orchestrator.server — FastAPI control plane (VPS).

Run:  uvicorn orchestrator.server:app --host 0.0.0.0 --port 8000

UI polls ``GET /api/cloud/jobs/{id}``; the worker posts a single status stream
to ``POST /api/cloud/jobs/{id}/status``. Every terminal transition and every
cancel goes through ``Cloud.destroy_instance()``.
"""

from __future__ import annotations

import logging
import re
import secrets
import threading

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from .cleanup_worker import CleanupThread
from .cloud import Cloud
from .config import load_settings
from .store import FAILED, PROVISIONING, RUNNING, TERMINAL_STATES, Store

logger = logging.getLogger(__name__)

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class JobCreateRequest(BaseModel):
    url: str | None = None
    config: dict = Field(default_factory=dict)


class StatusRequest(BaseModel):
    state: str
    progress: float | int | None = None
    message: str | None = None
    error: str | None = None
    finished_at: str | None = None
    token: str | None = None


def _serialize(store: Store, cloud: Cloud, job: dict) -> dict:
    terminal = job.get("state") in TERMINAL_STATES
    return {
        "job_id": job["id"],
        "state": job["state"],
        "url": job.get("url"),
        "progress": job.get("progress", 0),
        "message": job.get("message"),
        "error": job.get("error"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "last_seen": job.get("last_seen"),
        "instance_id": job.get("instance_id"),
        "result_url": cloud.result_url(job["id"]) if job.get("state") == "completed" else None,
        "download_ready": bool(job.get("state") == "completed" and terminal),
    }


def _callback_token_ok(expected: str, provided: str | None) -> bool:
    """Compare the worker token in constant time; an unset token disables auth."""
    if not expected:
        return True
    return bool(provided) and secrets.compare_digest(provided, expected)


def _job_or_404(store: Store, job_id: str) -> dict:
    if not _JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(status_code=400, detail="Invalid job id")
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def create_app(settings=None, store=None, cloud=None, start_watchdog=True) -> FastAPI:
    settings = settings or load_settings()
    logging.basicConfig(level=settings.log_level)
    store = store or Store(settings.store_path)
    cloud = cloud or Cloud(settings, store)

    app = FastAPI(title="OpenSource Clipping Orchestrator")
    app.state.settings = settings
    app.state.store = store
    app.state.cloud = cloud

    watchdog = None
    if start_watchdog:
        watchdog = CleanupThread(
            store, cloud, settings.ttl, settings.heartbeat_timeout,
            settings.health_check_interval,
        )
        watchdog.start()
        app.state.watchdog = watchdog

        @app.on_event("shutdown")
        def _stop_watchdog() -> None:
            watchdog.stop()

    # Check-and-reserve under one lock, or two simultaneous POSTs could both see
    # a free slot and rent two GPUs.
    slot_lock = threading.Lock()

    def _reserve_slot(exclude: str | None = None) -> None:
        """Raises 429 when every slot is taken. Caller holds slot_lock."""
        active = [job for job in store.active() if job["id"] != exclude]
        if len(active) >= settings.max_concurrent_jobs:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Batas job aktif tercapai (MAX_CONCURRENT_JOBS="
                    f"{settings.max_concurrent_jobs}). Selesaikan atau "
                    f"batalkan job yang sedang berjalan dulu."
                ),
            )

    def _provision(job_id: str, config: dict, url: str | None) -> None:
        try:
            cloud.provision(job_id, config, url)
        except Exception as exc:  # provisioning failure must end in a terminal state
            logger.error("Provisioning failed for %s: %s", job_id, exc)
            store.apply_status(
                job_id, FAILED, message="Gagal membuat instance GPU.",
                error=f"Provisioning gagal: {type(exc).__name__}",
            )
            if (store.get(job_id) or {}).get("instance_id"):
                cloud.destroy_instance(job_id)

    @app.post("/api/cloud/jobs", status_code=201)
    def create_job(payload: JobCreateRequest, background: BackgroundTasks):
        if not payload.url:
            raise HTTPException(status_code=400, detail="url is required")
        with slot_lock:
            _reserve_slot()
            job = store.create(payload.config, url=payload.url)
        background.add_task(_provision, job["id"], payload.config, payload.url)
        return {"job_id": job["id"], "state": job["state"]}

    @app.get("/api/cloud/jobs/{job_id}")
    def get_job(job_id: str):
        job = _job_or_404(store, job_id)
        return _serialize(store, cloud, job)

    @app.post("/api/cloud/jobs/{job_id}/status")
    def post_status(
        job_id: str,
        payload: StatusRequest,
        x_worker_token: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ):
        provided = x_worker_token or token or payload.token
        if not _callback_token_ok(settings.worker_callback_token, provided):
            raise HTTPException(status_code=401, detail="Invalid worker callback token")
        job = _job_or_404(store, job_id)
        if payload.state not in (*TERMINAL_STATES, RUNNING):
            raise HTTPException(status_code=400, detail="state must be running/completed/failed/cancelled")
        if job.get("state") in TERMINAL_STATES:
            # Duplicate callback: acknowledge without reviving the job.
            return _serialize(store, cloud, job)
        if job.get("state") == PROVISIONING and payload.state == RUNNING:
            store.begin_running(job_id)
        store.apply_status(
            job_id, payload.state, progress=payload.progress,
            message=payload.message or "", error=payload.error,
        )
        job = store.get(job_id) or job
        if job.get("state") in TERMINAL_STATES:
            cloud.destroy_instance(job_id)
            job = store.get(job_id) or job
        return _serialize(store, cloud, job)

    @app.delete("/api/cloud/jobs/{job_id}")
    def delete_job(job_id: str):
        job = _job_or_404(store, job_id)
        store.cancel(job_id)
        destroyed = cloud.destroy_instance(job_id)
        job = store.get(job_id) or job
        return {"job_id": job_id, "state": job.get("state"), "destroyed": destroyed}

    @app.post("/api/cloud/jobs/{job_id}/retry")
    def retry_job(job_id: str, background: BackgroundTasks):
        job = _job_or_404(store, job_id)
        if job.get("state") not in TERMINAL_STATES:
            raise HTTPException(status_code=409, detail="Job is still active")
        if not job.get("url"):
            raise HTTPException(status_code=400, detail="Job has no url to retry")
        if job.get("instance_id") and not cloud.destroy_instance(job_id):
            raise HTTPException(status_code=409, detail="Could not release previous instance")
        with slot_lock:
            _reserve_slot(exclude=job_id)
            store.update(
                job_id, state=PROVISIONING, instance_id=None, error=None,
                progress=0, message="Retry: menunggu instance GPU.",
                started_at=None, finished_at=None, needs_destroy=False,
                destroyed_at=None, result_key=None,
            )
        background.add_task(_provision, job_id, job.get("config") or {}, job["url"])
        return {"job_id": job_id, "state": PROVISIONING}

    @app.get("/api/cloud/jobs/{job_id}/download")
    def download_job(job_id: str):
        job = _job_or_404(store, job_id)
        if job.get("state") != "completed":
            raise HTTPException(status_code=409, detail="Job is not completed")
        info = cloud.download_info(job_id)
        if not info.get("manifest_url"):
            raise HTTPException(status_code=404, detail="Result not uploaded yet")
        return info

    @app.get("/api/cloud/health")
    def health():
        jobs = store.all()
        return {
            **cloud.health(),
            "jobs_total": len(jobs),
            "jobs_active": sum(1 for j in jobs if j.get("state") not in TERMINAL_STATES),
            "instances_pending_destroy": sum(1 for j in jobs if j.get("needs_destroy")),
        }

    return app


app = create_app()