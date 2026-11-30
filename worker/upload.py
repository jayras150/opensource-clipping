"""worker.upload — Unggah hasil pipeline ke S3/R2 dan laporkan status.

Dipanggil oleh worker/on-start.sh:

    python3 -m worker.upload --job-id <job-id> [--output-dir DIR]

Konfigurasi (environment):
  S3_BUCKET           bucket tujuan (required)
  S3_PREFIX           prefix kunci (default: outputs)
  S3_ENDPOINT         endpoint S3/R2 (opsional; kosong = AWS S3)
  S3_ACCESS_KEY       access key (opsional; kosong = gunakan credentials default)
  S3_SECRET_KEY       secret key
  PRESIGNED_TTL       masa berlaku presigned URL manifest (default 3600 detik)

Isi folder output diunggah ke `<prefix>/<job-id>/<path-relatif>` kecuali
file sumber video (`video_asli*`). Sinkron diunggah ulang bila gagal,
maka diverifikasi lewat list_objects_v2.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import time
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SKIP_PREFIXES = ("video_asli",)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Unggah hasil clipping ke S3/R2."
    )
    parser.add_argument("--job-id", required=True, help="ID job cloud.")
    parser.add_argument(
        "--output-dir", default=os.environ.get("OSC_OUTPUT_DIR", "/app/out"),
        help="Folder hasil pipeline.",
    )
    parser.add_argument("--bucket", default=os.environ.get("S3_BUCKET"))
    parser.add_argument("--prefix", default=os.environ.get("S3_PREFIX", "outputs"))
    parser.add_argument("--endpoint", default=os.environ.get("S3_ENDPOINT"))
    parser.add_argument("--access-key", default=os.environ.get("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.environ.get("S3_SECRET_KEY"))
    parser.add_argument(
        "--attempts", type=int,
        default=int(os.environ.get("S3_UPLOAD_ATTEMPTS", "3")),
        help="Jumlah percobaan upload per file (default 3).",
    )
    return parser.parse_args(argv)


def make_client(args):
    kwargs = {"config": Config(
        retries={"max_attempts": max(1, args.attempts), "mode": "standard"},
    )}
    if args.endpoint:
        kwargs["endpoint_url"] = args.endpoint
    if args.access_key and args.secret_key:
        kwargs["aws_access_key_id"] = args.access_key
        kwargs["aws_secret_access_key"] = args.secret_key
    return boto3.client("s3", **kwargs)


def content_type(path: Path) -> str:
    if path.suffix.lower() == ".ts":
        return "video/mp2t"
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def collect_files(root: Path):
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative == "upload_report.json":
            continue
        if path.name.startswith(SKIP_PREFIXES):
            continue
        files.append((relative, path))
    return files


def upload_with_retry(s3, bucket, key, path, attempts):
    delay = 2
    for attempt in range(1, attempts + 1):
        try:
            s3.upload_file(
                str(path), bucket, key,
                ExtraArgs={"ContentType": content_type(path)},
            )
            return
        except (ClientError, BotoCoreError) as exc:
            if attempt >= attempts:
                raise RuntimeError(
                    f"Gagal mengunggah {key} setelah {attempts} percobaan: {exc}"
                ) from exc
            print(
                f"[upload] retry {attempt}/{attempts - 1} untuk {key}: {exc}",
                file=sys.stderr, flush=True,
            )
            time.sleep(delay)
            delay *= 2


def verify_objects(s3, bucket, prefix, keys):
    paginator = s3.get_paginator("list_objects_v2")
    listed = set()
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            listed.add(obj["Key"])
    missing = sorted(set(keys) - listed)
    if missing:
        raise RuntimeError(
            "Verifikasi S3 gagal, file hilang: " + ", ".join(missing[:5])
        )


def main(argv=None) -> int:
    args = parse_args(argv)
    if not _JOB_ID_RE.fullmatch(args.job_id or ""):
        print(f"worker.upload: job-id tidak valid: {args.job_id!r}", file=sys.stderr)
        return 2
    if not args.bucket:
        print("worker.upload: S3_BUCKET tidak diset.", file=sys.stderr)
        return 2

    root = Path(args.output_dir)
    if not root.is_dir():
        print(f"worker.upload: output dir tidak ditemukan: {root}", file=sys.stderr)
        return 2

    try:
        prefix = args.prefix.strip("/") or "outputs"
    except AttributeError:
        prefix = "outputs"

    s3 = make_client(args)
    files = collect_files(root)
    if not files:
        print(f"worker.upload: tidak ada file di {root} untuk diunggah.", file=sys.stderr)
        return 2

    keys = []
    for relative, path in files:
        key = f"{prefix}/{args.job_id}/{relative}"
        upload_with_retry(s3, args.bucket, key, path, max(1, args.attempts))
        keys.append(key)
        print(f"[upload] {key} ({path.stat().st_size} byte)", flush=True)

    manifest_key = f"{prefix}/{args.job_id}/render_manifest.json"
    verify_objects(s3, args.bucket, f"{prefix}/{args.job_id}/", keys)

    report = {
        "state": "uploaded",
        "job_id": args.job_id,
        "bucket": args.bucket,
        "prefix": f"{prefix}/{args.job_id}/",
        "files": keys,
        "manifest_key": manifest_key,
        "manifest_url": None,
    }

    ttl = int(os.environ.get("PRESIGNED_TTL", "3600"))
    if ttl > 0:
        try:
            report["manifest_url"] = s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": args.bucket, "Key": manifest_key},
                ExpiresIn=ttl,
            )
        except (ClientError, BotoCoreError) as exc:
            print(f"[upload] presign manifest dilewati: {exc}", file=sys.stderr)

    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())