"""orchestrator.cleanup_worker — TTL/heartbeat watchdog.

Every ``HEALTH_CHECK_INTERVAL`` seconds it destroys GPU instances whose job is
cancelled, terminal, expired by TTL, or silent past the heartbeat timeout.
Runs as a daemon thread inside the FastAPI process, or standalone:

    python -m orchestrator.cleanup_worker
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading
import time

from .cloud import Cloud
from .config import load_settings
from .store import Store

logger = logging.getLogger(__name__)


def sweep(store: Store, cloud: Cloud, ttl: int, heartbeat_timeout: int) -> list[str]:
    """One watchdog pass. Returns IDs of jobs whose instance was destroyed."""
    destroyed = []
    for job in store.all():
        job_id = job["id"]
        state = job.get("state")
        pending_destroy = job.get("needs_destroy") and state in ("completed", "failed", "cancelled")
        expired = state not in ("completed", "failed", "cancelled") and store.expired(
            job, ttl, heartbeat_timeout
        )
        if not (pending_destroy or expired):
            continue
        if expired:
            logger.warning("Job %s expired (state=%s); destroying instance", job_id, state)
            store.apply_status(
                job_id, "failed", message="TTL/heartbeat habis; instance dihapus.",
                error="Timeout: worker tidak melapor dalam batas waktu.",
            )
        if job.get("instance_id") and cloud.destroy_instance(job_id):
            destroyed.append(job_id)
        elif not job.get("instance_id"):
            store.mark_destroyed(job_id)
    return destroyed


class CleanupThread(threading.Thread):
    def __init__(self, store: Store, cloud: Cloud, ttl: int,
                 heartbeat_timeout: int, interval: int):
        super().__init__(name="orchestrator-watchdog", daemon=True)
        self.store = store
        self.cloud = cloud
        self.ttl = ttl
        self.heartbeat_timeout = heartbeat_timeout
        self.interval = max(5, interval)
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                sweep(self.store, self.cloud, self.ttl, self.heartbeat_timeout)
            except Exception:  # a watchdog must survive a single bad job
                logger.exception("Watchdog pass failed")

    def stop(self) -> None:
        self._stop.set()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Orchestrator cleanup watchdog.")
    parser.add_argument("--once", action="store_true", help="Run one sweep and exit.")
    args = parser.parse_args(argv)

    settings = load_settings()
    logging.basicConfig(level=settings.log_level)
    store = Store(settings.store_path)
    cloud = Cloud(settings, store)

    if args.once:
        destroyed = sweep(store, cloud, settings.ttl, settings.heartbeat_timeout)
        print(f"destroyed: {destroyed}")
        return 0

    watchdog = CleanupThread(
        store, cloud, settings.ttl, settings.heartbeat_timeout,
        settings.health_check_interval,
    )
    stop = threading.Event()

    def _shutdown(*_):
        stop.set()
        watchdog.stop()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    watchdog.start()
    logger.info("Watchdog started (interval=%ss, ttl=%ss)", watchdog.interval, settings.ttl)
    while not stop.wait(1):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())