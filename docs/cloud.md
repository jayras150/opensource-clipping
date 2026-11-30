# Cloud rendering (VPS orchestrator + Vast.ai GPU workers)

The cloud path renders clips on a rented Vast.ai GPU instead of your laptop or a Kaggle session. A small always-on **orchestrator** on a VPS owns the job records, creates and destroys GPU instances, and hands out presigned download URLs. The GPU box itself is disposable: it boots the worker image, renders, uploads to S3/R2, reports status, and is destroyed.

The local pipeline (`main.py`, `web/api/`) is unchanged. This is a separate entry point.

```text
Browser (web/dashboard)
        │  POST/GET/DELETE /api/cloud/jobs
        ▼
VPS orchestrator (orchestrator/server.py, FastAPI)
        │  create instance (VAST_API_KEY)      │  presigned GET (S3/R2)
        ▼                                      ▼
Vast.ai GPU ── worker/on-start.sh ──► S3/R2 bucket
        │
        └── POST /api/cloud/jobs/{id}/status  (running / completed / failed)
```

## Components

| Path | Role |
|---|---|
| `orchestrator/server.py` | FastAPI control plane: job CRUD, worker status callback, presigned download, health |
| `orchestrator/cloud.py` | Vast.ai create/get/destroy + S3/R2 presign. `destroy_instance()` is the **only** destroy path |
| `orchestrator/store.py` | JSON job store with atomic writes and a monotonic state machine |
| `orchestrator/cleanup_worker.py` | TTL / heartbeat watchdog (daemon thread, or `--once`) |
| `worker/on-start.sh` | Container entry point: report running → pipeline → upload → report terminal |
| `worker/pipeline.py` | Runs `clipping.runner.run_pipeline` with the job config inside the container |
| `worker/upload.py` | Pushes results to S3/R2 with retries, prints a JSON report |
| `Dockerfile.worker` | GPU image: CUDA runtime + `clipping/` + `worker/` |
| `.github/workflows/docker-vast-worker.yml` | Builds and pushes `osc-worker:latest` on push to `main` |

## Job lifecycle

States are `provisioning → running → completed | failed | cancelled`. Transitions are monotonic: a late heartbeat or duplicate callback never revives a terminal job.

1. **Create** — `POST /api/cloud/jobs {"url": "...", "config": {...}}` returns `201 {"job_id", "state": "provisioning"}`. The Vast.ai instance is created in a background task; the request does not block.
2. **Boot** — the instance starts the image with `VAST_JOB_ID` plus the S3 and orchestrator credentials in its environment. `on-start.sh` reports `running`.
3. **Render** — `worker.pipeline` runs the clipping pipeline into `/app/out`.
4. **Upload** — `worker.upload` pushes every result to `s3://<bucket>/<prefix>/<job_id>/`, 3 attempts per file.
5. **Complete** — the worker reports `completed` **only after** the upload succeeded. The orchestrator then destroys the instance and marks it destroyed.
6. **Download** — `GET /api/cloud/jobs/{id}/download` presigns `render_manifest.json` and each successful clip.

`config` keys are passed through to the clipping CLI (`clips`, `ratio`, `font_style`, `whisper_model`, `ai_provider`, …). See `CONFIG_FLAGS` in `worker/pipeline.py` for the supported set.

### LLM credentials in the worker

The worker inherits only what the orchestrator explicitly puts in `Settings.worker_env`. For a generic OpenAI-compatible model endpoint, set `OPENAI_COMPAT_BASE_URL` (or `OPENAI_BASE_URL`) and `OPENAI_COMPAT_MODEL` on the orchestrator; then send the job with `config: {"ai_provider": "openai"}`.

The orchestrator forwards those values to the GPU box **only** under the canonical scoped names `OPENAI_COMPAT_BASE_URL`, `OPENAI_COMPAT_MODEL` and `OPENAI_COMPAT_API_KEY`. A generic `OPENAI_API_KEY` on the VPS is never forwarded by name, and when no base URL is configured none of these variables reach the worker at all. `VAST_API_KEY`, `HF_TOKEN` and `PEXELS_API_KEY` stay on the orchestrator.

`ai_provider: "vllm"` still works if the GPU image can reach a vLLM server; `gemini`/`nvidia` keep their existing behavior and their keys remain operator-side (the worker image does not receive `GOOGLE_API_KEY`/`NVIDIA_API_KEY` through this path).

> Ordering matters: the instance is destroyed **after** the upload and the terminal callback. A crashed worker or lost callback leaves an orphan instance, which the watchdog collects.

## Endpoints

| Method | Path | Notes |
|---|---|---|
| `POST` | `/api/cloud/jobs` | `201`; requires `url` |
| `GET` | `/api/cloud/jobs/{id}` | job record, incl. `state`, `progress`, `message` |
| `POST` | `/api/cloud/jobs/{id}/status` | worker callback; accepts `running`, `completed`, `failed`, `cancelled` |
| `DELETE` | `/api/cloud/jobs/{id}` | cancel; destroys the instance |
| `POST` | `/api/cloud/jobs/{id}/retry` | only when terminal; re-provisions |
| `GET` | `/api/cloud/jobs/{id}/download` | `409` unless `completed`; returns presigned URLs |
| `GET` | `/api/cloud/health` | storage/instance counts, `ok`, configured image |

The status callback is guarded by `WORKER_CALLBACK_TOKEN` when that variable is set: the token travels in the worker environment and comes back as an `X-Worker-Token` header (query `?token=` and a `token` payload field are also accepted). Requests with a wrong or missing token get **401**. Leave the variable empty to keep the callback open — only acceptable on a private network.

`MAX_CONCURRENT_JOBS` (default `1`) rejects a `POST /api/cloud/jobs` with **429** while that many jobs are `provisioning`/`running`. There is no queue: the caller retries when a slot frees.

## Anti-nyangkut: keeping Vast.ai instances from leaking

The orchestrator is the only thing that destroys instances. `worker/on-start.sh` does **not** destroy anything; its EXIT trap only reports `failed`, so a crash still produces a callback.

| Contingency | Handling |
|---|---|
| Instance fails to start / never reports | `cleanup_worker` sees `created_at` older than `TTL` → destroys |
| Worker crash / OOM / `kill -9` | EXIT trap reports `failed`; if even that fails, the heartbeat watchdog destroys |
| Worker silent past `HEARTBEAT_TIMEOUT` | Watchdog marks `failed` and destroys |
| Job cancelled from the UI | `DELETE` → `destroy_instance()` |
| Orchestrator restarted mid-job | On boot, non-terminal jobs are marked `failed` with `needs_destroy`; the watchdog reclaims the instance |
| Zombie instance | `TTL` default 2 h; watchdog destroys anything still un-updated |
| Duplicate/racing destroy | Per-job lock + `destroy_instance()` tolerates `404/410` and repeated calls |
| Upload failure | 3 retries/file, then `failed`; retry the job from the UI |

Run the watchdog as part of the API process (default) or standalone:

```bash
python -m orchestrator.cleanup_worker            # daemon loop
python -m orchestrator.cleanup_worker --once     # single sweep, prints destroyed ids
```

`ORCHESTRATOR_STORE` points at the JSON file (`orchestrator/jobs.json` by default). Keep it on persistent storage — it is the only record of which instances exist.

## Build and publish the worker image

GitHub Actions builds `Dockerfile.worker` on every push to `main` and pushes `docker.io/<user>/osc-worker:latest`:

1. Repository **Settings → Secrets and variables → Actions**: add `DOCKER_USERNAME` and `DOCKER_PAT` (a Docker Hub token with read/write).
2. Set `VAST_IMAGE` to the same tag, e.g. `docker.io/<user>/osc-worker:latest`.
3. Push to `main` → workflow `docker-vast-worker.yml` → tag `latest` on Docker Hub.

Locally:

```bash
docker build -f Dockerfile.worker -t osc-worker:local .
```

The build context is limited by `Dockerfile.worker.dockerignore` to `clipping/`, `worker/`, `requirements-worker.txt` and `assets/bgm/`. The image is large (CUDA runtime + torch + whisper); the ~5 GB layers are expected.

## Deploy the orchestrator on a VPS

Requirements: a small Linux VPS (1 vCPU / 1 GB is enough — no GPU here), Python 3.11+, outbound HTTPS to Vast.ai and your bucket, and a public HTTPS URL.

```bash
git clone <repo> && cd opensource-clipping
python3 -m venv .venv && . .venv/bin/activate
pip install -r orchestrator/requirements.txt

cp .env.sample .env        # fill VAST_API_KEY, ORCHESTRATOR_URL, S3_*
set -a; . ./.env; set +a   # the orchestrator reads the process environment

uvicorn orchestrator.server:app --host 0.0.0.0 --port 8000
```

`ORCHESTRATOR_URL` must be the **public** URL: the GPU instance calls it back, so `http://127.0.0.1:8000` will silently produce a job with no status updates.

Run it as a service and keep the store on disk:

```ini
# /etc/systemd/system/osc-orchestrator.service
[Unit]
Description=OpenSource Clipping orchestrator
After=network-online.target

[Service]
WorkingDirectory=/opt/opensource-clipping
EnvironmentFile=/opt/opensource-clipping/.env
ExecStart=/opt/opensource-clipping/.venv/bin/uvicorn orchestrator.server:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5
User=osc

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now osc-orchestrator
curl -s localhost:8000/api/cloud/health
```

### Point the dashboard at it

The dashboard calls `/api/cloud/*` on its own origin, so put both behind the same reverse proxy, or override the base URL:

```bash
# web/dashboard
VITE_CLOUD_API_BASE=https://orchestrator.example.com/api/cloud npm run dev
```

For the Vite dev server, `VITE_ORCHESTRATOR_URL` sets the `/api/cloud` proxy target. In production, proxy `/api/cloud` to the orchestrator and leave the rest of `/api` on the local backend.

## Monitoring

```bash
curl -s $ORCHESTRATOR_URL/api/cloud/health
```

```json
{"ok": true, "storage": true, "bucket": "osc-results", "vast_key_configured": true,
 "image": "docker.io/<user>/osc-worker:latest", "jobs_total": 4, "jobs_active": 1,
 "instances_pending_destroy": 0}
```

Watch these: `jobs_active` stuck high, `instances_pending_destroy` growing, `storage: false`.

## Smoke test (one job end to end)

```bash
curl -s -X POST $ORCHESTRATOR_URL/api/cloud/jobs \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=<id>","config":{"clips":1,"ratio":"9:16"}}'

# poll until terminal
curl -s $ORCHESTRATOR_URL/api/cloud/jobs/<job_id>

# once completed
curl -s $ORCHESTRATOR_URL/api/cloud/jobs/<job_id>/download

# cancel instead
curl -s -X DELETE $ORCHESTRATOR_URL/api/cloud/jobs/<job_id>
```

Verify in the Vast.ai console that the instance is gone. To rehearse the watchdog without waiting two hours, set `TTL=120 HEARTBEAT_TIMEOUT=30 HEALTH_CHECK_INTERVAL=10` on a test orchestrator, start a job, and confirm `cleanup_worker` destroys it.

## Limitations

- **No queue.** `MAX_CONCURRENT_JOBS` (default `1`) rejects a new job with **429** while another is `provisioning`/`running`; it does not queue it. Retry or the UI when a slot frees up. The check is per process, so run a single uvicorn worker (default) — with `--workers 2` each process would allow one job.
- **`orchestrator/tools/check-stale.py` does not exist.** The watchdog covers the same ground; there is no separate cron script.
- **Logging is plain `logging.basicConfig`**, not structured JSON. Set `LOG_LEVEL` and collect stdout with journald or your process manager.
- **The status callback is unauthenticated unless `WORKER_CALLBACK_TOKEN` is set.** Set it to a long random string; it is injected into the worker environment, and the worker sends it as `X-Worker-Token`. Without it, anyone who can reach `/api/cloud/jobs/{id}/status` can mark a job completed.
- **Job history lives partly in the browser.** The orchestrator has no list endpoint; the dashboard stores created job ids in `localStorage`.