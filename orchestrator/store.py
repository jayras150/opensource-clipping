"""orchestrator.store — Atomic JSON job store with a state machine.

States: provisioning -> running -> completed | failed | cancelled.
``provisioning`` and ``running`` are the only non-terminal states; every
terminal transition also stamps ``finished_at``.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

PROVISIONING = "provisioning"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"

TERMINAL_STATES = frozenset({COMPLETED, FAILED, CANCELLED})
_ORDER = {PROVISIONING: 0, RUNNING: 1, COMPLETED: 2, FAILED: 2, CANCELLED: 2}

_lock = threading.Lock()
_jobs: dict[str, dict] = {}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


class Store:
    """Process-wide job store. One instance is created by ``server``/``cleanup_worker``."""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        self._jobs = _jobs  # shared module dict so every Store sees the same data
        self._lock = _lock
        self.load()

    # -- persistence -------------------------------------------------------
    def _persist_locked(self) -> None:
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory,
                prefix=".jobs-", suffix=".tmp", delete=False,
            ) as handle:
                temporary_path = handle.name
                json.dump(self._jobs, handle, ensure_ascii=False, indent=2, default=str)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, self.path)
        except OSError as exc:
            logger.error("Could not persist jobs (%s)", type(exc).__name__)
        finally:
            if temporary_path and os.path.exists(temporary_path):
                try:
                    os.remove(temporary_path)
                except OSError:
                    pass

    def load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("Could not load jobs (%s)", type(exc).__name__)
            return
        if not isinstance(data, dict):
            return
        # Active jobs from a previous process may hold orphan instances; mark
        # them for the watchdog instead of pretending they still run.
        recovered = False
        for job_id, entry in data.items():
            if entry.get("state") not in TERMINAL_STATES:
                entry["state"] = FAILED
                entry["error"] = "Orchestrator restarted before this job finished."
                entry["finished_at"] = now()
                entry["needs_destroy"] = bool(entry.get("instance_id"))
                recovered = True
        with self._lock:
            self._jobs.clear()
            self._jobs.update(data)
            if recovered:
                self._persist_locked()

    # -- CRUD --------------------------------------------------------------
    def create(self, config: dict, url: str | None = None, job_id: str | None = None) -> dict:
        job_id = job_id or uuid.uuid4().hex[:12]
        stamp = now()
        with self._lock:
            job = {
                "id": job_id,
                "state": PROVISIONING,
                "url": url,
                "config": config or {},
                "instance_id": None,
                "created_at": stamp,
                "started_at": None,
                "finished_at": None,
                "updated_at": stamp,
                "last_seen": None,
                "progress": 0,
                "message": "Menunggu instance GPU.",
                "error": None,
                "result_key": None,
                "needs_destroy": False,
            }
            self._jobs[job_id] = job
            self._persist_locked()
            return copy.deepcopy(job)

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job else None

    def all(self) -> list[dict]:
        with self._lock:
            return [copy.deepcopy(job) for job in self._jobs.values()]

    def active(self) -> list[dict]:
        with self._lock:
            return [
                copy.deepcopy(job) for job in self._jobs.values()
                if job.get("state") not in TERMINAL_STATES
            ]

    def update(self, job_id: str, **fields) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            job.update(fields)
            job["updated_at"] = now()
            self._persist_locked()
            return copy.deepcopy(job)

    # -- state machine -----------------------------------------------------
    def begin_running(self, job_id: str, instance_id: str | None = None) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.get("state") != PROVISIONING:
                return None
            job["state"] = RUNNING
            job["started_at"] = job["started_at"] or now()
            job["last_seen"] = now()
            if instance_id:
                job["instance_id"] = instance_id
            job["updated_at"] = now()
            self._persist_locked()
            return copy.deepcopy(job)

    def apply_status(self, job_id: str, state: str, progress=None, message="", error=None) -> dict | None:
        """Apply an ingest callback from the worker; ignore regressions."""
        if state not in _ORDER:
            raise ValueError(f"Unknown state: {state}")
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.get("state") in TERMINAL_STATES:
                return copy.deepcopy(job)
            if _ORDER[state] < _ORDER.get(job.get("state"), 0) and state != FAILED:
                # Late heartbeat after a terminal callback must not revive a job.
                return copy.deepcopy(job)
            job["state"] = state
            job["last_seen"] = now()
            if job.get("started_at") is None:
                job["started_at"] = now()
            if progress is not None:
                try:
                    job["progress"] = max(0, min(100, int(progress)))
                except (TypeError, ValueError):
                    pass
            if message:
                job["message"] = message
            if state in TERMINAL_STATES:
                job["finished_at"] = now()
                job["needs_destroy"] = bool(job.get("instance_id"))
            if error:
                job["error"] = error
                job["needs_destroy"] = bool(job.get("instance_id"))
            job["updated_at"] = now()
            self._persist_locked()
            return copy.deepcopy(job)

    def cancel(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.get("state") in TERMINAL_STATES:
                return copy.deepcopy(job)
            job["state"] = CANCELLED
            job["message"] = "Job dibatalkan."
            job["finished_at"] = now()
            job["needs_destroy"] = bool(job.get("instance_id"))
            job["updated_at"] = now()
            self._persist_locked()
            return copy.deepcopy(job)

    def mark_destroyed(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job["needs_destroy"] = False
            job["destroyed_at"] = now()
            job["updated_at"] = now()
            self._persist_locked()

    # -- TTL / heartbeat ---------------------------------------------------
    def expired(self, job: dict, ttl: int, heartbeat_timeout: int) -> bool:
        reference = parse_ts(job.get("last_seen")) or parse_ts(job.get("created_at"))
        if reference is None:
            return False
        age = datetime.now(timezone.utc) - reference
        if age > timedelta(seconds=ttl):
            return True
        return age > timedelta(seconds=heartbeat_timeout)