"""worker.pipeline — Jalankan clipping pipeline untuk satu job cloud.

Dipanggil oleh worker/on-start.sh:

    python3 -m worker.pipeline --job-id <job-id> [--output-dir DIR]

Sumber video:
  - OSC_JOB_URL / --url               : URL video remote (YouTube/TikTok/Instagram/Drive)
  - OSC_REUSE_SOURCE / --reuse-source : path MP4 lokal yang sudah diunduh

Hasil ditulis ke folder output (default /app/out):
  - render_manifest.json, gemini_response.json, metadata_preview.json,
    highlight_rank_*_ready.mp4, thumbnail_rank_*.jpg, ...

Exit 0 bila pipeline selesai; exit non-zero bila konfigurasi tidak valid
atau run_pipeline melempar exception.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from clipping.config import build_config
from clipping.runner import run_pipeline

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Peta key JSON (payload job orchestrator) -> flag CLI clipping.config.
CONFIG_FLAGS = {
    "source": "--source",
    "clips": "--clips",
    "ratio": "--ratio",
    "render_height": "--render-height",
    "words_per_sub": "--words-per-sub",
    "hook_duration": "--hook-duration",
    "hook_source": "--hook-source",
    "no_broll": "--no-broll",
    "no_hook": "--no-hook",
    "no_bgm": "--no-bgm",
    "no_karaoke": "--no-karaoke",
    "use_split_screen": "--split-screen",
    "use_camera_switch": "--camera-switch",
    "diarization_speakers": "--diarization-speakers",
    "whisper_model": "--whisper-model",
    "whisper_device": "--whisper-device",
    "whisper_compute_type": "--whisper-compute-type",
    "use_dlp_subs": "--use-dlp-subs",
    "ai_provider": "--ai-provider",
    "gemini_model": "--gemini-model",
    "gemini_fallback_model": "--gemini-fallback-model",
    "video_cq": "--video-cq",
    "video_crf": "--video-crf",
    "video_preset": "--video-preset",
    "font_style": "--font-style",
    "voiceover": "--voiceover",
    "load_gemini_json": "--load-gemini-json",
}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Jalankan pipeline clipping untuk satu job cloud."
    )
    parser.add_argument(
        "--job-id", required=True,
        help="ID job cloud; dipakai untuk isolasi output.",
    )
    parser.add_argument(
        "--output-dir", default=os.environ.get("OSC_OUTPUT_DIR", "/app/out"),
        help="Folder hasil pipeline (default: /app/out).",
    )
    parser.add_argument(
        "--url", default=os.environ.get("OSC_JOB_URL"),
        help="URL video remote yang diproses.",
    )
    parser.add_argument(
        "--reuse-source", default=os.environ.get("OSC_REUSE_SOURCE"),
        help="Path MP4 lokal yang sudah diunduh.",
    )
    parser.add_argument(
        "--config-json", default=os.environ.get("OSC_JOB_CONFIG"),
        help="File JSON berisi konfigurasi klip (opsional).",
    )
    return parser.parse_args(argv)


def load_job_config(path):
    if not path:
        return {}
    if path.lstrip()[:1] in ("{", "["):
        # Orchestrator mengirim config inline lewat env (OSC_JOB_CONFIG).
        data = json.loads(path)
        if not isinstance(data, dict):
            raise ValueError("OSC_JOB_CONFIG harus berisi JSON object.")
        return data
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path} harus berisi JSON object.")
    return data


def job_config_argv(config):
    """Terjemahkan key JSON konfigurasi menjadi list argumen CLI."""
    argv = []
    for key, flag in CONFIG_FLAGS.items():
        if key not in config or config[key] is None:
            continue
        value = config[key]
        if isinstance(value, bool):
            if value:
                argv.append(flag)
        elif isinstance(value, (dict, list)):
            continue
        else:
            argv += [flag, str(value)]
    return argv


def build_worker_config(args, job_config):
    if args.reuse_source:
        source_video = str(Path(args.reuse_source).expanduser().resolve())
        if not os.path.isfile(source_video) or os.path.getsize(source_video) == 0:
            raise ValueError(f"--reuse-source bukan file MP4 valid: {source_video}")
        # --url tetap wajib untuk build_config; URL asli dipakai atribusi manifest.
        cfg = build_config(["--url", args.url or source_video])
        cfg.url_youtube = args.url or ""
        cfg.file_video_asli = source_video
        cfg.reuse_source_video = source_video
    else:
        if not args.url:
            raise ValueError(
                "Tidak ada sumber video: set --url/OSC_JOB_URL "
                "atau --reuse-source/OSC_REUSE_SOURCE."
            )
        cfg = build_config(["--url", args.url] + job_config_argv(job_config))

    cfg.outputs_dir = os.path.abspath(args.output_dir)
    cfg.file_video_asli = os.path.join(cfg.outputs_dir, "video_asli.mp4")
    os.makedirs(cfg.outputs_dir, exist_ok=True)
    return cfg


def main(argv=None) -> int:
    args = parse_args(argv)
    if not _JOB_ID_RE.fullmatch(args.job_id or ""):
        print(f"worker.pipeline: job-id tidak valid: {args.job_id!r}", file=sys.stderr)
        return 2
    try:
        job_config = load_job_config(args.config_json)
        cfg = build_worker_config(args, job_config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"worker.pipeline: konfigurasi tidak valid: {exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code or 2

    print(
        f"[pipeline] job={args.job_id} output={cfg.outputs_dir} "
        f"source={getattr(cfg, 'source_platform', 'youtube')}",
        flush=True,
    )
    render_manifest = run_pipeline(cfg)
    print(f"[pipeline] selesai: {len(render_manifest)} klip", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())