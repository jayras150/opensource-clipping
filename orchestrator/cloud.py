"""orchestrator.cloud — Vast.ai instances and S3/R2 storage.

``destroy_instance()`` here is the single control point for releasing GPU
instances. It is idempotent and serialized by a per-job lock so callbacks,
the watchdog, and DELETE can race safely.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_DESTROYED = "destroyed"


def _job_lock(job_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(job_id, threading.Lock())


class VastClient:
    """Minimal Vast.ai REST client (create / get / destroy)."""

    def __init__(self, api_key: str, base_url: str, timeout: int = 30):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, payload=None):
        body = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            f"{self.base_url}{path}", data=body, method=method,
            headers={
                "Authorization": f"Bearer {self.api_key}" if self.api_key else "",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            # Vast answers with the useful reason in the body; HTTPError alone hides it.
            detail = exc.read().decode(errors="replace")[:300]
            raise RuntimeError(f"Vast.ai {method} {path} -> {exc.code}: {detail}") from exc
        return json.loads(raw) if raw else {}

    def create_instance(self, image: str, env: dict, offer_id: str | None = None,
                        disk_gb: int = 32) -> dict:
        payload = {
            "image": image,
            "env": env,
            "disk": float(disk_gb),
            # Without runtype="args" Vast launches its SSH daemon and never runs
            # the image CMD; the CUDA base image has no ssh binary, so the
            # worker never boots and every job times out.
            "runtype": "args",
        }
        if offer_id:
            payload["offer_id"] = offer_id
            return self._request("PUT", f"/asks/{offer_id}/", payload)
        return self._request("POST", "/asks/", payload)

    def get_instance(self, instance_id: str) -> dict:
        return self._request("GET", f"/instances/{instance_id}/")

    def destroy_instance(self, instance_id: str) -> bool:
        self._request("DELETE", f"/instances/{instance_id}/")
        return True


class S3Storage:
    def __init__(self, endpoint: str, bucket: str, access_key: str,
                 secret_key: str, prefix: str = "outputs", presigned_ttl: int = 3600):
        self.bucket = bucket
        self.prefix = prefix.strip("/") or "outputs"
        self.presigned_ttl = presigned_ttl
        kwargs = {"config": Config(signature_version="s3v4")}
        if endpoint:
            kwargs["endpoint_url"] = endpoint
        if access_key and secret_key:
            kwargs["aws_access_key_id"] = access_key
            kwargs["aws_secret_access_key"] = secret_key
        self._client = boto3.client("s3", **kwargs)

    def _prefix(self, job_id: str) -> str:
        return f"{self.prefix}/{job_id}/"

    def job_prefix(self, job_id: str) -> str:
        return self._prefix(job_id)

    def object_key(self, job_id: str, relative: str) -> str:
        return f"{self._prefix(job_id)}{relative.lstrip('/')}"

    def list_job_objects(self, job_id: str) -> list[dict]:
        paginator = self._client.get_paginator("list_objects_v2")
        items = []
        try:
            for page in paginator.paginate(Bucket=self.bucket, Prefix=self._prefix(job_id)):
                for item in page.get("Contents", []):
                    items.append({"key": item["Key"], "size": item.get("Size", 0)})
        except (ClientError, BotoCoreError) as exc:
            logger.warning("Could not list S3 objects (%s)", type(exc).__name__)
        return items

    def manifest(self, job_id: str) -> dict | None:
        key = self.object_key(job_id, "render_manifest.json")
        try:
            body = self._client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
            return json.loads(body)
        except (ClientError, BotoCoreError, json.JSONDecodeError) as exc:
            logger.warning("Manifest unavailable for %s (%s)", job_id, type(exc).__name__)
            return None

    def presign(self, job_id: str, relative: str = "render_manifest.json") -> str | None:
        key = self.object_key(job_id, relative)
        try:
            return self._client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=self.presigned_ttl,
            )
        except (ClientError, BotoCoreError) as exc:
            logger.warning("Could not presign %s (%s)", key, type(exc).__name__)
            return None

    def presigned_clips(self, job_id: str) -> list[dict]:
        """Presign rendered clips listed in the uploaded manifest."""
        manifest = self.manifest(job_id) or []
        clips = []
        for item in manifest:
            if item.get("status") != "success":
                continue
            video = item.get("video_path") or ""
            name = video.replace("\\", "/").rsplit("/", 1)[-1]
            if not name:
                continue
            clips.append({
                "rank": item.get("rank"),
                "filename": name,
                "url": self.presign(job_id, name),
                "thumbnail_url": (
                    self.presign(job_id, f"thumbnail_rank_{item.get('rank')}.jpg")
                    if item.get("thumbnail_exists") else None
                ),
            })
        return clips


class Cloud:
    """Coordinates instances and storage; owns the only destroy path."""

    def __init__(self, settings, store, vast=None, storage=None):
        self.settings = settings
        self.store = store
        self.vast = vast or VastClient(settings.vast_api_key, settings.vast_base_url)
        self.storage = storage if storage is not None else None
        if self.storage is None and settings.s3_bucket:
            self.storage = S3Storage(
                settings.s3_endpoint, settings.s3_bucket, settings.s3_access_key,
                settings.s3_secret_key, settings.s3_prefix, settings.presigned_ttl,
            )

    # -- instances ---------------------------------------------------------
    def provision(self, job_id: str, config: dict, url: str | None) -> dict:
        """Create the GPU instance for a job (blocking; call from a thread)."""
        env = dict(self.settings.worker_env)
        env["VAST_JOB_ID"] = job_id
        if url:
            env["OSC_JOB_URL"] = url
        if config:
            # Worker pipeline menyimpan konfigurasi ke file; kirim sebagai JSON
            # inline agar instance tak perlu file tambahan di dalam container.
            env["OSC_JOB_CONFIG"] = json.dumps(config)
        created = self.vast.create_instance(
            image=self.settings.vast_image,
            env=env,
            offer_id=self.settings.vast_offer_id or None,
            disk_gb=self.settings.vast_disk_gb,
        )
        instance_id = str(created.get("new_contract") or created.get("id") or "")
        if not instance_id:
            raise RuntimeError("Vast.ai tidak mengembalikan instance id.")
        self.store.update(job_id, instance_id=instance_id, needs_destroy=True,
                          message="Instance GPU dibuat, menunggu worker.")
        return {"instance_id": instance_id}

    def destroy_instance(self, job_id: str) -> bool:
        """Idempotently release the job's GPU instance. Safe to call repeatedly."""
        lock = _job_lock(job_id)
        if not lock.acquire(blocking=False):
            # Another caller is already destroying this job.
            return False
        try:
            job = self.store.get(job_id)
            if job is None:
                return False
            instance_id = job.get("instance_id")
            if not instance_id:
                self.store.update(job_id, needs_destroy=False)
                return True
            if job.get("destroyed_at"):
                self.store.mark_destroyed(job_id)
                return True
            try:
                self.vast.destroy_instance(instance_id)
            except urllib.error.HTTPError as exc:
                if exc.code in (404, 410):
                    logger.info("Instance %s already gone", instance_id)
                else:
                    logger.error("Destroy failed for %s (%s)", job_id, exc.code)
                    return False
            except (urllib.error.URLError, OSError, ValueError) as exc:
                logger.error("Destroy failed for %s (%s)", job_id, type(exc).__name__)
                return False
            self.store.mark_destroyed(job_id)
            logger.info("Instance %s destroyed for job %s", instance_id, job_id)
            return True
        finally:
            lock.release()

    # -- results -----------------------------------------------------------
    def result_url(self, job_id: str) -> str | None:
        if self.storage is None:
            return None
        return self.storage.presign(job_id) or None

    def clips(self, job_id: str) -> list[dict]:
        if self.storage is None:
            return []
        return self.storage.presigned_clips(job_id)

    def download_info(self, job_id: str) -> dict:
        url = self.result_url(job_id)
        return {
            "job_id": job_id,
            "manifest_url": url,
            "clips": self.clips(job_id) if url else [],
        }

    def health(self) -> dict:
        return {
            "ok": True,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "storage": bool(self.storage),
            "bucket": self.settings.s3_bucket or None,
            "vast_key_configured": bool(self.settings.vast_api_key),
            "image": self.settings.vast_image,
        }