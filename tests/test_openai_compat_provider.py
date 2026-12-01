"""Generic OpenAI-compatible endpoint over an in-memory transport; no network."""

from collections import deque
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from clipping.providers.base import (
    InvalidOutputError, ProviderConfigError, ProviderUnavailableError,
)
from clipping.providers.openai_compat import OpenAICompatibleProvider
from clipping.providers.schema import build_clips_schema

TRANSCRIPT = "[0.00 - 30.00] Pembuka.\n[30.00 - 120.00] Pembahasan utama."
MODEL = "any-served-model"


@pytest.fixture
def schema():
    return build_clips_schema({"education": {}})


@pytest.fixture
def clip():
    return {
        "rank": 1, "viral_score": 85, "start_time": 10, "end_time": 40,
        "hook_start_time": 10, "hook_end_time": 13, "bgm_mood": "chill",
        "typography_plan": [], "broll_list": [], "recommended_visual_broll_hook": [],
        "title_indonesia": "Belajar bersama", "title_inggris": "Learning together",
        "hastag": "#belajar", "description_hook": "Satu pelajaran penting",
        "description_context": "Pembahasan cara belajar", "keyword_tags": ["learning"],
        "tiktok_title_id": "Belajar", "tiktok_caption_id": "Ayo belajar",
        "tiktok_caption": "Keep learning", "alasan": "Pesan lengkap",
        "klasifikasi_akun": {
            "tipe_akun": "education", "akun_tujuan": "Belajar", "confidence": 90,
            "angle_utama": "Pendidikan", "alasan": "Relevan", "kata_kunci_pendukung": [],
            "bio_akun": "Belajar bersama", "alternatif_akun": {
                "tipe_akun": "education", "akun_tujuan": "Belajar", "alasan": "Relevan",
            },
        },
        "hook_v2": {"enabled": False, "items": [], "transition": {"type": "glitch"}},
        "keep_segments": [{"start_time": 10, "end_time": 40}],
    }


def completion(content, *, finish_reason="stop"):
    return {
        "id": "compat-test", "object": "chat.completion", "created": 1, "model": MODEL,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                     "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 64, "completion_tokens": 128, "total_tokens": 192},
    }


@pytest.fixture
def provider_factory():
    clients = []

    def create(outcomes, *, base_url="https://gateway.test/v1", key="synthetic-key",
               max_tokens=512, timeout=900):
        state = SimpleNamespace(requests=[], completions=[], remaining=deque(outcomes),
                                time=0.0, delays=[])
        # Retries replay the first outcome rather than exhausting the queue.
        state.remaining_source = list(outcomes)

        def respond(request):
            state.requests.append(request)
            assert request.url.path.endswith("/v1/chat/completions"), str(request.url)
            state.completions.append(__import__("json").loads(request.content))
            if not state.remaining:
                state.remaining.append(state.remaining_source[0])
            outcome = state.remaining.popleft()
            if isinstance(outcome, Exception):
                raise outcome
            status, body = outcome if isinstance(outcome, tuple) else (200, outcome)
            return httpx.Response(status, json=body)

        def sleep(seconds):
            state.delays.append(seconds)
            state.time += seconds

        client = httpx.Client(
            transport=httpx.MockTransport(respond), follow_redirects=False, trust_env=False,
        )
        clients.append(client)
        cfg = SimpleNamespace(
            ai_provider="openai", openai_base_url=base_url, openai_model=MODEL,
            api_key_openai_compat=key, openai_max_tokens=max_tokens,
            openai_timeout=timeout,
        )
        provider = OpenAICompatibleProvider(cfg, http_client=client, sleep=sleep, clock=lambda: state.time)
        state.provider, state.cfg = provider, cfg
        return state

    yield create
    for client in clients:
        client.close()


def generate(state, schema):
    return state.provider.generate_clips(
        "Ringkas momen terbaik.\nTranskrip:\n" + TRANSCRIPT, schema,
        transcript=TRANSCRIPT, requested_clips=1,
    )


def test_only_chat_completions_is_called_with_standard_payload(provider_factory, schema, clip):
    state = provider_factory([completion('{"clips": [%s]}' % __import__("json").dumps(clip))])
    original = deepcopy(schema)

    result = generate(state, schema)

    assert result == [clip]
    # No /tokenize and no /v1/models: a generic gateway does not offer them.
    assert [r.url.path for r in state.requests] == ["/v1/chat/completions"]
    assert all(r.headers["Authorization"] == "Bearer synthetic-key" for r in state.requests)

    body = state.completions[0]
    assert body["model"] == MODEL
    assert body["max_tokens"] == 512
    assert "extra_body" not in body
    assert "chat_template_kwargs" not in body
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert "guides_json" not in body and "nvext" not in body
    assert schema == original

    assert state.cfg.ai_run_meta["actual_provider"] == "openai"
    assert state.cfg.ai_run_meta["status"] == "completed"
    assert state.cfg.ai_run_meta["schema_downgraded"] is False
    assert state.cfg.ai_run_meta["attempts"] == 1


def test_rejected_json_schema_downgrades_once_to_json_object(provider_factory, schema, clip):
    state = provider_factory([
        (400, {"error": {"message": "response_format json_schema unsupported"}}),
        completion('{"clips": [%s]}' % __import__("json").dumps(clip)),
    ])

    assert generate(state, schema) == [clip]
    assert len(state.completions) == 2
    assert state.completions[0]["response_format"]["type"] == "json_schema"
    assert state.completions[1]["response_format"] == {"type": "json_object"}
    assert state.cfg.ai_run_meta["schema_downgraded"] is True
    # The downgrade is a format decision, not a failed request.
    assert state.cfg.ai_run_meta["failures"][0]["stage"] == "response_format"


def test_unsupported_format_is_not_downgraded_after_json_object(provider_factory, schema):
    state = provider_factory([
        (400, {"error": {"message": "no structured output"}}),
        (400, {"error": {"message": "response_format unsupported entirely"}}),
    ])
    with pytest.raises(ProviderConfigError):
        generate(state, schema)
    assert len(state.completions) == 2


def test_auth_failure_fails_fast_without_retry(provider_factory, schema):
    state = provider_factory([(401, {"error": {"message": "bad key"}})])
    with pytest.raises(ProviderConfigError):
        generate(state, schema)
    assert len(state.requests) == 1


def test_transient_429_is_retried_within_attempt_budget(provider_factory, schema, clip):
    state = provider_factory([
        (429, {"error": {"message": "rate limited"}}),
        completion('{"clips": [%s]}' % __import__("json").dumps(clip)),
    ])
    assert generate(state, schema) == [clip]
    assert len(state.requests) == 2
    assert state.delays == [1]


def test_retry_budget_is_bounded(provider_factory, schema):
    state = provider_factory([(503, {"error": {"message": "down"}})] * 3)
    with pytest.raises(ProviderUnavailableError):
        generate(state, schema)
    assert len(state.requests) == 3


def test_timeout_becomes_provider_unavailable(provider_factory, schema):
    # _generate retries timeouts within the attempt budget, so a single
    # timeout is replayed for every attempt before giving up.
    state = provider_factory([httpx.ReadTimeout("slow")])
    with pytest.raises(ProviderUnavailableError):
        generate(state, schema)


def test_invalid_schema_output_is_rejected(provider_factory, schema):
    state = provider_factory([
        completion('{"clips": [{"rank": 1}]}'),
        completion('{"clips": [{"rank": 1}]}'),
        completion('{"clips": [{"rank": 1}]}'),
    ])
    with pytest.raises(InvalidOutputError):
        generate(state, schema)


def test_generate_text_returns_plain_text(provider_factory):
    state = provider_factory([completion("Narasi komentar singkat.")])
    text = state.provider.generate_text("Tulis narasi.", max_tokens=256)
    assert text == "Narasi komentar singkat."
    # Plain text has no schema, so no response_format is sent at all.
    assert "response_format" not in state.completions[0]
    assert state.cfg.voiceover_run_meta["actual_provider"] == "openai"


def test_closed_redirects_and_proxy_are_disabled():
    cfg = SimpleNamespace(
        ai_provider="openai", openai_base_url="https://gateway.test/v1",
        openai_model=MODEL, api_key_openai_compat="", openai_max_tokens=256,
        openai_timeout=10,
    )
    provider = OpenAICompatibleProvider(cfg)
    try:
        assert provider._client.max_retries == 0
        assert provider._http.follow_redirects is False
        assert provider._key == "openai-compat"
    finally:
        provider.close()