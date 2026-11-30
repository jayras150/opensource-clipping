"""Shared CLI/Studio defaults; vLLM runs in its own server environment."""

import math
import os
from urllib.parse import urlsplit, urlunsplit
import ipaddress

from .base import ProviderConfigError

DEFAULT_VLLM_MODEL = "google/gemma-4-E2B-it-qat-w4a16-ct"
DEFAULT_VLLM_BASE_URL = "http://127.0.0.1:8001"
DEFAULT_LOCAL_MAX_TOKENS = 4096


def normalize_base_url(value, *, env_name="VLLM_BASE_URL"):
    """Return service root and API base; preserve a reverse proxy path prefix.

    Endpoints are operator-controlled (env/CLI), not per-job web input. Do not
    allow credentials in URLs, metadata/link-local targets, or redirects.
    """
    try:
        parsed = urlsplit(str(value))
        port = parsed.port
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or port == 0
                or any(c.isspace() or ord(c) < 32 for c in str(value))):
            raise ValueError
        host = parsed.hostname.lower()
        if host in {"metadata.google.internal", "metadata.goog"}:
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None:
            address = getattr(address, "ipv4_mapped", None) or address
            if address.is_link_local or address.is_unspecified or address.is_multicast:
                raise ValueError
        path = parsed.path.rstrip("/")
        if path.endswith("/v1"):
            path = path[:-3]
        if path.endswith("/v1") or ".." in path.split("/") or "%" in path or "\\" in str(value):
            raise ValueError
        root = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
        return root, root + "/v1"
    except (TypeError, ValueError):
        raise ProviderConfigError(f"{env_name} harus URL http/https tanpa credentials/query; target metadata/link-local tidak diizinkan.") from None


def _positive(value, name, *, integer=True):
    try:
        if isinstance(value, bool):
            raise ValueError
        result = int(value) if integer else float(value)
        if not math.isfinite(result) or result <= 0:
            raise ValueError
        if integer and float(value) != result:
            raise ValueError
        return result
    except (TypeError, ValueError, OverflowError):
        raise ProviderConfigError(f"{name} harus angka positif{' bulat' if integer else ''}.") from None


def _model_name(value, env_name):
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or any(ord(c) < 33 for c in value):
        raise ProviderConfigError(f"{env_name} harus nama/alias model served yang valid (maksimum 256 karakter).")
    return value


def vllm_config_values(values=None, environ=None):
    values = values or {}
    env = os.environ if environ is None else environ

    def pick(field, key, default):
        value = values.get(field)
        return env.get(key, default) if value is None else value

    model = _model_name(pick("vllm_model", "VLLM_MODEL", DEFAULT_VLLM_MODEL), "VLLM_MODEL")
    root, _ = normalize_base_url(pick("vllm_base_url", "VLLM_BASE_URL", DEFAULT_VLLM_BASE_URL))
    context = pick("vllm_context_limit", "VLLM_CONTEXT_LIMIT", None)
    return dict(
        vllm_model=model,
        vllm_base_url=root,
        api_key_vllm=pick("api_key_vllm", "VLLM_API_KEY", ""),
        local_max_tokens=_positive(pick("local_max_tokens", "VLLM_MAX_TOKENS", DEFAULT_LOCAL_MAX_TOKENS), "VLLM_MAX_TOKENS"),
        vllm_context_limit=None if context in (None, "") else _positive(context, "VLLM_CONTEXT_LIMIT"),
        vllm_timeout=_positive(pick("vllm_timeout", "VLLM_TIMEOUT", 900), "VLLM_TIMEOUT", integer=False),
    )


def openai_compat_config_values(values=None, environ=None):
    """Generic OpenAI-compatible endpoint; no default endpoint or model."""
    values = values or {}
    env = os.environ if environ is None else environ

    def pick(field, keys, default=None):
        value = values.get(field)
        if value is not None:
            return value
        for key in keys:
            if env.get(key) not in (None, ""):
                return env[key]
        return default

    model = _model_name(pick("openai_model", ("OPENAI_COMPAT_MODEL",)), "OPENAI_COMPAT_MODEL")
    root, _ = normalize_base_url(
        pick("openai_base_url", ("OPENAI_COMPAT_BASE_URL", "OPENAI_BASE_URL"), ""),
        env_name="OPENAI_COMPAT_BASE_URL",
    )
    return dict(
        openai_model=model,
        openai_base_url=root,
        api_key_openai_compat=pick("api_key_openai_compat", ("OPENAI_COMPAT_API_KEY", "OPENAI_API_KEY"), ""),
        openai_max_tokens=_positive(pick("openai_max_tokens", ("OPENAI_COMPAT_MAX_TOKENS",), DEFAULT_LOCAL_MAX_TOKENS), "OPENAI_COMPAT_MAX_TOKENS"),
        openai_timeout=_positive(pick("openai_timeout", ("OPENAI_COMPAT_TIMEOUT",), 900), "OPENAI_COMPAT_TIMEOUT", integer=False),
    )
