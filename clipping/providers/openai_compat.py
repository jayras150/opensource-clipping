"""Generic OpenAI-compatible chat endpoint (OpenAI, OpenRouter, LM Studio, vLLM, ...).

Standard ``/v1/chat/completions`` only: no ``/tokenize`` preflight, no
``/v1/models`` probe and no vendor ``extra_body``, so any gateway accepting the
OpenAI contract works. When a server rejects ``json_schema`` the request is
retried once with ``json_object`` and the downgrade is recorded in ``run_meta``.
"""

from copy import deepcopy
from time import monotonic, sleep as _sleep

from .base import (
    ContextOverflowError, InvalidOutputError, ProviderConfigError,
    ProviderError, ProviderUnavailableError,
)
from .config import normalize_base_url, openai_compat_config_values
from .parsing import clean_text, parse_clips
from .validation import transcript_end, validate_clips
from .vllm import local_prompt


MAX_ATTEMPTS = 3
_RETRYABLE = {408, 429, 500, 502, 503, 504}
# Servers reject the strict json_schema request with one of these when they only
# support json_object.
_SCHEMA_REJECTED = {400, 404, 422}


def _positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class OpenAICompatibleProvider:
    name = "openai"

    def __init__(self, cfg, *, http_client=None, sleep=None, clock=None):
        import httpx
        from openai import OpenAI

        self.cfg = cfg
        self.options = openai_compat_config_values(vars(cfg))
        self.root, self.api_base = normalize_base_url(
            self.options["openai_base_url"], env_name="OPENAI_COMPAT_BASE_URL",
        )
        self.model = self.options["openai_model"]
        self.max_tokens = self.options["openai_max_tokens"]
        self.timeout = self.options["openai_timeout"]
        self._clock = clock or monotonic
        self._sleep = sleep or _sleep
        self._owns_http = http_client is None
        self._http = http_client if http_client is not None else httpx.Client(
            follow_redirects=False, trust_env=False,
        )
        self._key = self.options["api_key_openai_compat"] or "openai-compat"
        self._client = OpenAI(
            base_url=self.api_base, api_key=self._key, max_retries=0,
            http_client=self._http, timeout=self.timeout,
        )
        self._deadline = None
        self.run_meta = {}

    @classmethod
    def from_cfg(cls, cfg):
        return cls(cfg)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._owns_http:
            self._client.close()

    def _remaining(self):
        remaining = self.timeout if self._deadline is None else self._deadline - self._clock()
        if remaining <= 0:
            raise ProviderUnavailableError("Batas waktu keseluruhan endpoint OpenAI-compatible terlampaui.")
        return remaining

    @staticmethod
    def _status_error(status):
        if status in {401, 403}:
            return ProviderConfigError("Autentikasi endpoint OpenAI-compatible ditolak. Periksa OPENAI_COMPAT_API_KEY.", status_code=status)
        if status == 404:
            return ProviderConfigError("Endpoint/model OpenAI-compatible tidak ditemukan. Periksa base URL dan nama model served.", status_code=status)
        if status in {400, 422}:
            return ProviderConfigError("Endpoint menolak request OpenAI-compatible. Periksa nama model, response_format, dan batas konteks.", status_code=status)
        return ProviderUnavailableError(
            f"Request OpenAI-compatible gagal (HTTP {status}). Periksa status endpoint.",
            status_code=status, retryable=status in _RETRYABLE,
        )

    def _begin_run(self, started):
        self._deadline = started + self.timeout
        self.run_meta = dict(
            actual_provider="openai", model=self.model, attempts=0,
            fallback_used=False, schema_downgraded=False, status="failed",
            usage=[], failures=[],
        )

    def _record_failure(self, exc, cycle, stage):
        # Only controlled diagnostics; provider bodies can contain user data.
        self.run_meta["failures"].append({
            "retry_cycle": cycle, "stage": stage, "error_type": type(exc).__name__,
            "status_code": exc.status_code, "retryable": exc.retryable,
        })

    def _completion(self, messages, *, max_tokens, temperature, top_p, schema=None, json_object=False):
        import openai
        kwargs = dict(
            model=self.model, messages=messages, max_tokens=max_tokens,
            temperature=temperature, top_p=top_p, timeout=self._remaining(),
        )
        if json_object:
            kwargs["response_format"] = {"type": "json_object"}
        elif schema is not None:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "clips", "strict": True, "schema": schema},
            }
        try:
            return self._client.chat.completions.create(**kwargs)
        except openai.APITimeoutError:
            raise ProviderUnavailableError("Inference OpenAI-compatible timeout.", retryable=True) from None
        except openai.APIConnectionError:
            raise ProviderUnavailableError("Koneksi ke endpoint OpenAI-compatible gagal. Periksa base URL.") from None
        except openai.APIStatusError as exc:
            raise self._status_error(exc.status_code) from None
        except openai.APIError:
            raise ProviderUnavailableError("Response tidak dapat dibaca SDK OpenAI. Periksa kompatibilitas endpoint.") from None

    def _generate(self, messages, *, max_tokens, temperature, top_p, schema=None, parse=None,
                  _shared_run=False, repair_messages=None):
        started = self._clock()
        if not _shared_run:
            self._begin_run(started)
        stage = "inference"
        try:
            current = list(messages)
            json_object = False
            for attempt in range(MAX_ATTEMPTS):
                try:
                    self.run_meta["attempts"] += 1
                    try:
                        response = self._completion(
                            current, max_tokens=max_tokens, temperature=temperature,
                            top_p=top_p, schema=None if json_object else schema, json_object=json_object,
                        )
                    except ProviderConfigError as exc:
                        # Many gateways only implement json_object; retry the same
                        # prompt once with the weaker format instead of failing.
                        if json_object or schema is None or exc.status_code not in _SCHEMA_REJECTED:
                            raise
                        json_object = True
                        self.run_meta["schema_downgraded"] = True
                        self._record_failure(exc, attempt + 1, "response_format")
                        response = self._completion(
                            current, max_tokens=max_tokens, temperature=temperature,
                            top_p=top_p, json_object=True,
                        )
                    stage = "output_validation"
                    usage = getattr(response, "usage", None)
                    if usage is not None:
                        self.run_meta["usage"].append({
                            k: getattr(usage, k, None)
                            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                        })
                    if not response.choices:
                        raise InvalidOutputError("Endpoint OpenAI-compatible mengembalikan choices kosong.")
                    choice = response.choices[0]
                    if choice.finish_reason == "length":
                        raise ContextOverflowError("Output terpotong pada batas token. Kurangi jumlah klip atau naikkan OPENAI_COMPAT_MAX_TOKENS.")
                    if choice.finish_reason not in (None, "stop"):
                        raise InvalidOutputError("Endpoint tidak menyelesaikan jawaban teks normal.")
                    result = parse(choice.message.content, schema) if parse else clean_text(choice.message.content)
                    self._remaining()
                    if not _shared_run:
                        self.run_meta["status"] = "completed"
                    return result
                except InvalidOutputError as exc:
                    self._record_failure(exc, attempt + 1, stage)
                    if attempt == MAX_ATTEMPTS - 1:
                        raise
                    if repair_messages is None:
                        current = list(messages) + [{"role": "user", "content": (
                            "Buat ulang jawaban secara lengkap. Perbaiki masalah berikut: " + str(exc)
                            + " Ikuti schema dan batas timestamp sumber; jangan menambahkan penjelasan."
                        )}]
                except ProviderUnavailableError as exc:
                    self._record_failure(exc, attempt + 1, stage)
                    if not exc.retryable or attempt == MAX_ATTEMPTS - 1:
                        raise
                except ProviderError as exc:
                    self._record_failure(exc, attempt + 1, stage)
                    raise
                stage = "retry_wait"
                self._sleep(min(2 ** attempt, self._remaining()))
            raise ProviderUnavailableError("Percobaan endpoint OpenAI-compatible habis.")
        except ProviderError as exc:
            self.run_meta["error_type"] = type(exc).__name__
            self.run_meta["error_stage"] = stage
            raise
        finally:
            if not _shared_run:
                self.run_meta["duration_seconds"] = round(self._clock() - started, 3)
                self._deadline = None

    def generate_clips(self, prompt, schema, *, transcript, requested_clips, min_duration=20, max_duration=179):
        """Same contract as VllmProvider.generate_clips, without the vLLM specifics."""
        if not _positive_int(requested_clips):
            raise ProviderConfigError("Jumlah klip harus integer positif.")
        end = transcript_end(transcript)
        if end < min_duration:
            raise ProviderConfigError("Transkrip lebih pendek dari durasi minimum klip.")
        array = deepcopy(schema)
        array.update(minItems=1, maxItems=requested_clips)
        wrapped = {"type": "object", "properties": {"clips": array}, "required": ["clips"], "additionalProperties": False}

        def parse(content, response_schema):
            return validate_clips(
                parse_clips(content, response_schema), source_end=end, requested_clips=requested_clips,
                min_duration=min_duration, max_duration=max_duration,
            )

        messages = [
            {"role": "system", "content": (
                'Return only a JSON object {"clips": [...]} matching the supplied schema. '
                'All timestamps are absolute source-video seconds. Choose non-overlapping clips. '
                'Return fewer clips only if the source cannot support the requested count.'
            )},
            {"role": "user", "content": local_prompt(prompt)},
        ]
        started = self._clock()
        self._begin_run(started)
        try:
            result = self._generate(
                messages, max_tokens=self.max_tokens, temperature=0.5, top_p=1,
                schema=wrapped, parse=parse,
            )
            self.run_meta["status"] = "completed"
            self.run_meta.update(requested_clips=requested_clips, returned_clips=len(result))
            return result
        finally:
            self.run_meta["duration_seconds"] = round(self._clock() - started, 3)
            self._deadline = None
            self.cfg.ai_run_meta = dict(self.run_meta)

    def generate_text(self, prompt, *, temperature=0.7, top_p=0.9, max_tokens=None):
        budget = self.max_tokens if max_tokens is None else max_tokens
        if not _positive_int(budget):
            raise ProviderConfigError("Budget token voiceover harus integer positif.")
        try:
            return self._generate(
                [{"role": "user", "content": prompt}], max_tokens=budget,
                temperature=temperature, top_p=top_p,
            )
        finally:
            self.cfg.voiceover_run_meta = dict(self.run_meta)