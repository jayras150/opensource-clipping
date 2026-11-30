"""orchestrator.config — Environment settings for the VPS orchestrator."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    vast_api_key: str = ""
    vast_image: str = "docker.io/<user>/osc-worker:latest"
    vast_offer_id: str = ""
    vast_disk_gb: int = 32
    vast_base_url: str = "https://console.vast.ai/api/v0"

    orchestrator_url: str = "http://127.0.0.1:8000"

    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_prefix: str = "outputs"
    presigned_ttl: int = 3600

    ttl: int = 7200
    heartbeat_timeout: int = 600
    health_check_interval: int = 60
    max_concurrent_jobs: int = 1
    worker_callback_token: str = ""
    log_level: str = "INFO"

    # Only forwarded to the worker when openai_base_url is set, so a generic
    # OPENAI_API_KEY on the VPS never reaches a GPU box that does not use it.
    openai_base_url: str = ""
    openai_model: str = ""
    openai_api_key: str = ""

    store_path: str = os.path.join(os.path.dirname(__file__), "jobs.json")

    @property
    def worker_env(self) -> dict:
        """Credentials the GPU worker needs at boot (never the Vast key)."""
        env = {
            "ORCHESTRATOR_URL": self.orchestrator_url,
            "S3_ENDPOINT": self.s3_endpoint,
            "S3_BUCKET": self.s3_bucket,
            "S3_ACCESS_KEY": self.s3_access_key,
            "S3_SECRET_KEY": self.s3_secret_key,
            "S3_PREFIX": self.s3_prefix,
            "PRESIGNED_TTL": str(self.presigned_ttl),
            "WORKER_CALLBACK_TOKEN": self.worker_callback_token,
        }
        if self.openai_base_url:
            # Canonical scoped names: the generic OPENAI_API_KEY is not forwarded.
            env["OPENAI_COMPAT_BASE_URL"] = self.openai_base_url
            env["OPENAI_COMPAT_MODEL"] = self.openai_model
            env["OPENAI_COMPAT_API_KEY"] = self.openai_api_key
        return env


def load_settings(env: dict | None = None) -> Settings:
    """Build Settings from environment variables (pass ``env`` for tests)."""
    source = os.environ if env is None else env

    def get(name: str, default: str = "") -> str:
        return str(source.get(name, default))

    return Settings(
        vast_api_key=get("VAST_API_KEY"),
        vast_image=get("VAST_IMAGE", "docker.io/<user>/osc-worker:latest"),
        vast_offer_id=get("VAST_OFFER_ID"),
        vast_disk_gb=int(get("VAST_DISK_GB", "32")),
        vast_base_url=get("VAST_BASE_URL", "https://console.vast.ai/api/v0").rstrip("/"),
        orchestrator_url=get("ORCHESTRATOR_URL", "http://127.0.0.1:8000").rstrip("/"),
        s3_endpoint=get("S3_ENDPOINT"),
        s3_bucket=get("S3_BUCKET"),
        s3_access_key=get("S3_ACCESS_KEY"),
        s3_secret_key=get("S3_SECRET_KEY"),
        s3_prefix=get("S3_PREFIX", "outputs").strip("/") or "outputs",
        presigned_ttl=_int("PRESIGNED_TTL", 3600),
        ttl=_int("TTL", 7200),
        heartbeat_timeout=_int("HEARTBEAT_TIMEOUT", 600),
        health_check_interval=_int("HEALTH_CHECK_INTERVAL", 60),
        max_concurrent_jobs=max(1, _int("MAX_CONCURRENT_JOBS", 1)),
        worker_callback_token=get("WORKER_CALLBACK_TOKEN"),
        openai_base_url=get("OPENAI_COMPAT_BASE_URL") or get("OPENAI_BASE_URL"),
        openai_model=get("OPENAI_COMPAT_MODEL"),
        openai_api_key=(get("OPENAI_COMPAT_API_KEY") or get("OPENAI_API_KEY"))
        if (get("OPENAI_COMPAT_BASE_URL") or get("OPENAI_BASE_URL")) else "",
        log_level=get("LOG_LEVEL", "INFO").upper(),
        store_path=get("ORCHESTRATOR_STORE", os.path.join(os.path.dirname(__file__), "jobs.json")),
    )