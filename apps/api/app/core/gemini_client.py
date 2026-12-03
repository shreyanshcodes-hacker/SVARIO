"""Centralized Google Gemini AI client service powered by the official `google-genai` SDK.

Capabilities:
- Reuses managed `google.genai.Client` instances across async requests.
- Centralizes model routing (`gemini-3.5-flash-lite` default, `gemini-3.8-flash` advanced).
- Supports text generation, streaming, structured JSON outputs, and function calling.
- Supports Speech-to-Text (`gemini-3.5-transcribe`), Text-to-Speech (`gemini-3.8-flash-lite-tts`),
  and ephemeral Live API token minting (`client.auth_tokens.create` on `v1alpha`).
- Enforces timeouts, exponential backoff retries, rate-limit/quota handling,
  malformed response recovery, and tenant-scoped AI usage & latency tracking.
- Never exposes API keys in logs or responses.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import random
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple, Type, TypeVar
from uuid import UUID

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError

from app.core.ai_usage import AIUsageTracker, UsageStatus, get_ai_usage_tracker
from app.core.config import Settings, get_settings

logger = logging.getLogger("svario.gemini")

T = TypeVar("T", bound=BaseModel)


class GeminiError(Exception):
    """Base exception for Gemini client failures."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class GeminiNotConfiguredError(GeminiError):
    """Raised when GEMINI_API_KEY is missing or placeholder."""

    def __init__(self, message: str = "Google Gemini API is not configured on the server.") -> None:
        super().__init__(message, status_code=503)


class GeminiRateLimitError(GeminiError):
    """Raised when Gemini API returns rate-limit or quota-exhaustion errors."""

    def __init__(self, message: str = "Gemini API rate limit or quota exceeded.") -> None:
        super().__init__(message, status_code=429)


class GeminiTimeoutError(GeminiError):
    """Raised when a Gemini request exceeds the configured timeout."""

    def __init__(self, message: str = "Gemini API request timed out.") -> None:
        super().__init__(message, status_code=504)


class GeminiMalformedResponseError(GeminiError):
    """Raised when Gemini returns empty or unparseable structured output."""

    def __init__(self, message: str = "Gemini returned a malformed or empty response.") -> None:
        super().__init__(message, status_code=502)


def _extract_token_counts(response: Any) -> Tuple[int, int]:
    """Safely extract (input_tokens, output_tokens) from a Gemini response."""
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return 0, 0
    in_tok = getattr(usage, "prompt_token_count", None) or 0
    out_tok = getattr(usage, "candidates_token_count", None) or 0
    return int(in_tok), int(out_tok)


def _is_retryable_api_error(exc: Exception) -> Tuple[bool, UsageStatus]:
    """Determine if an exception is transient/retryable and classify its status."""
    if isinstance(exc, asyncio.TimeoutError):
        return True, "timeout"
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None) or 0
        if code == 429:
            return True, "rate_limited"
        if code in {500, 502, 503, 504}:
            return True, "error"
        return False, "error"
    if isinstance(exc, (ConnectionError, OSError)):
        return True, "error"
    return False, "error"


class GeminiClientService:
    """Managed async service wrapping `google-genai` for all Svario AI workloads."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        usage_tracker: Optional[AIUsageTracker] = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._usage_tracker = usage_tracker or get_ai_usage_tracker()
        self._clients: Dict[Tuple[str, str], genai.Client] = {}

    @property
    def is_configured(self) -> bool:
        """Return True when a valid non-placeholder GEMINI_API_KEY is configured."""
        return self._settings.is_gemini_configured

    def _get_client(self, *, api_version: Optional[str] = None) -> genai.Client:
        """Return a cached `genai.Client` for the configured key and API version."""
        if not self._settings.is_gemini_configured:
            raise GeminiNotConfiguredError()
        api_key = (self._settings.gemini_api_key or "").strip()
        version = api_version or self._settings.gemini_api_version or "v1beta"
        cache_key = (api_key, version)
        if cache_key not in self._clients:
            self._clients[cache_key] = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(api_version=version),
            )
        return self._clients[cache_key]

    def resolve_chat_model(self, *, use_advanced: bool = False) -> str:
        """Return default Flash-Lite model or escalated Flash model."""
        return (
            self._settings.gemini_advanced_model
            if use_advanced
            else self._settings.gemini_chat_model
        )

    async def _run_with_retry(
        self,
        *,
        coro_factory: Any,
        model: str,
        organization_id: Optional[UUID],
        feature_category: str,
        timeout_seconds: Optional[float] = None,
        audio_duration_seconds: float = 0.0,
    ) -> Any:
        """Execute an async Gemini call with timeout, exponential backoff, and usage tracking."""
        timeout = timeout_seconds or self._settings.gemini_request_timeout_seconds
        max_retries = self._settings.gemini_max_retries
        started = time.perf_counter()
        last_exc: Optional[Exception] = None
        last_status: UsageStatus = "error"

        for attempt in range(max_retries + 1):
            try:
                response = await asyncio.wait_for(coro_factory(), timeout=timeout)
                latency_ms = (time.perf_counter() - started) * 1000.0
                in_tok, out_tok = _extract_token_counts(response)
                self._usage_tracker.record(
                    model=model,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    audio_duration_seconds=audio_duration_seconds,
                    latency_ms=latency_ms,
                    status="success",
                    organization_id=organization_id,
                    feature_category=feature_category,
                )
                return response
            except Exception as exc:
                last_exc = exc
                retryable, status_label = _is_retryable_api_error(exc)
                last_status = status_label
                if not retryable or attempt >= max_retries:
                    break
                backoff = min(8.0, (0.5 * (2**attempt)) + random.uniform(0.05, 0.25))
                logger.warning(
                    "gemini_retry model=%s feature=%s attempt=%d/%d status=%s backoff_s=%.2f",
                    model,
                    feature_category,
                    attempt + 1,
                    max_retries,
                    status_label,
                    backoff,
                )
                await asyncio.sleep(backoff)

        latency_ms = (time.perf_counter() - started) * 1000.0
        self._usage_tracker.record(
            model=model,
            audio_duration_seconds=audio_duration_seconds,
            latency_ms=latency_ms,
            status=last_status,
            organization_id=organization_id,
            feature_category=feature_category,
        )

        if isinstance(last_exc, asyncio.TimeoutError):
            raise GeminiTimeoutError() from last_exc
        if last_status == "rate_limited":
            raise GeminiRateLimitError() from last_exc
        raise GeminiError(f"Gemini request failed for model '{model}': {type(last_exc).__name__}") from last_exc

    async def generate_content(
        self,
        *,
        contents: Any,
        system_instruction: Optional[str] = None,
        model: Optional[str] = None,
        use_advanced: bool = False,
        tools: Optional[List[types.Tool]] = None,
        temperature: float = 0.3,
        max_output_tokens: int = 512,
        response_mime_type: Optional[str] = None,
        response_schema: Optional[Any] = None,
        organization_id: Optional[UUID] = None,
        feature_category: str = "receptionist_chat",
        timeout_seconds: Optional[float] = None,
    ) -> types.GenerateContentResponse:
        """Generate content via `client.aio.models.generate_content` with full resilience."""
        resolved_model = model or self.resolve_chat_model(use_advanced=use_advanced)
        client = self._get_client()

        config_kwargs: Dict[str, Any] = {
            "temperature": temperature,
            "max_output_tokens": max_output_tokens,
        }
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        if tools:
            config_kwargs["tools"] = tools
        if response_mime_type:
            config_kwargs["response_mime_type"] = response_mime_type
        if response_schema is not None:
            config_kwargs["response_schema"] = response_schema

        config = types.GenerateContentConfig(**config_kwargs)

        return await self._run_with_retry(
            coro_factory=lambda: client.aio.models.generate_content(
                model=resolved_model,
                contents=contents,
                config=config,
            ),
            model=resolved_model,
            organization_id=organization_id,
            feature_category=feature_category,
            timeout_seconds=timeout_seconds,
        )

    async def generate_json(
        self,
        *,
        contents: Any,
        response_model: Type[T],
        system_instruction: Optional[str] = None,
        use_advanced: bool = False,
        organization_id: Optional[UUID] = None,
        feature_category: str = "structured_json",
        max_output_tokens: int = 512,
    ) -> T:
        """Generate and validate a structured JSON response against a Pydantic model."""
        response = await self.generate_content(
            contents=contents,
            system_instruction=system_instruction,
            use_advanced=use_advanced,
            temperature=0.1,
            max_output_tokens=max_output_tokens,
            response_mime_type="application/json",
            response_schema=response_model,
            organization_id=organization_id,
            feature_category=feature_category,
        )
        raw_text = (getattr(response, "text", None) or "").strip()
        if not raw_text:
            raise GeminiMalformedResponseError("Gemini returned empty structured JSON.")
        try:
            data = json.loads(raw_text)
            return response_model.model_validate(data)
        except (json.JSONDecodeError, ValidationError) as exc:
            self._usage_tracker.record(
                model=self.resolve_chat_model(use_advanced=use_advanced),
                status="malformed",
                organization_id=organization_id,
                feature_category=feature_category,
            )
            raise GeminiMalformedResponseError(
                f"Failed to validate Gemini JSON against {response_model.__name__}."
            ) from exc

    async def generate_stream(
        self,
        *,
        contents: Any,
        system_instruction: Optional[str] = None,
        use_advanced: bool = False,
        temperature: float = 0.3,
        max_output_tokens: int = 512,
        organization_id: Optional[UUID] = None,
        feature_category: str = "receptionist_stream",
    ) -> AsyncIterator[str]:
        """Stream text chunks from Gemini asynchronously with usage & latency tracking."""
        resolved_model = self.resolve_chat_model(use_advanced=use_advanced)
        client = self._get_client()
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
        started = time.perf_counter()
        in_tok = 0
        out_tok = 0
        try:
            stream = await asyncio.wait_for(
                client.aio.models.generate_content_stream(
                    model=resolved_model,
                    contents=contents,
                    config=config,
                ),
                timeout=self._settings.gemini_request_timeout_seconds,
            )
            async for chunk in stream:
                c_in, c_out = _extract_token_counts(chunk)
                if c_in:
                    in_tok = c_in
                if c_out:
                    out_tok = c_out
                text = getattr(chunk, "text", None)
                if text:
                    yield text
            self._usage_tracker.record(
                model=resolved_model,
                input_tokens=in_tok,
                output_tokens=out_tok,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                status="success",
                organization_id=organization_id,
                feature_category=feature_category,
            )
        except asyncio.TimeoutError as exc:
            self._usage_tracker.record(
                model=resolved_model,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                status="timeout",
                organization_id=organization_id,
                feature_category=feature_category,
            )
            raise GeminiTimeoutError() from exc
        except genai_errors.APIError as exc:
            code = getattr(exc, "code", None) or 0
            status_label: UsageStatus = "rate_limited" if code == 429 else "error"
            self._usage_tracker.record(
                model=resolved_model,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                status=status_label,
                organization_id=organization_id,
                feature_category=feature_category,
            )
            if code == 429:
                raise GeminiRateLimitError() from exc
            raise GeminiError("Gemini streaming request failed.") from exc

    async def transcribe_audio(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language_hint: Optional[str] = None,
        domain_terms: Optional[List[str]] = None,
        organization_id: Optional[UUID] = None,
        audio_duration_seconds: float = 0.0,
    ) -> str:
        """Transcribe speech audio using `gemini-3.5-transcribe`."""
        if not audio_bytes:
            raise GeminiMalformedResponseError("Cannot transcribe empty audio payload.")

        prompt_parts = [
            "Transcribe this customer speech accurately into text.",
            "Preserve exact customer names, salon/business names, and service names.",
            "Support English, Indian English accents, Hindi (Devanagari or Romanized Hinglish) naturally.",
            "Return only the clean transcription text with no extra commentary.",
        ]
        if language_hint:
            prompt_parts.append(f"Preferred language context: {language_hint}.")
        if domain_terms:
            safe_terms = ", ".join(t.strip() for t in domain_terms[:20] if t.strip())
            if safe_terms:
                prompt_parts.append(f"Relevant salon/business terms: {safe_terms}.")

        model = self._settings.gemini_stt_model
        client = self._get_client()
        contents = [
            types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
            " ".join(prompt_parts),
        ]
        response = await self._run_with_retry(
            coro_factory=lambda: client.aio.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=512),
            ),
            model=model,
            organization_id=organization_id,
            feature_category="stt",
            audio_duration_seconds=audio_duration_seconds,
        )
        transcript = (getattr(response, "text", None) or "").strip()
        if not transcript:
            raise GeminiMalformedResponseError("Gemini Transcribe returned an empty transcript.")
        return transcript

    async def synthesize_speech(
        self,
        *,
        text: str,
        voice_name: Optional[str] = None,
        organization_id: Optional[UUID] = None,
    ) -> Tuple[bytes, str]:
        """Synthesize natural receptionist speech using `gemini-3.8-flash-lite-tts`."""
        if not self._settings.gemini_tts_enabled:
            raise GeminiError("Gemini TTS is disabled by configuration.", status_code=503)
        cleaned = (text or "").strip()
        if not cleaned:
            raise GeminiMalformedResponseError("Cannot synthesize empty text.")

        model = self._settings.gemini_tts_model
        resolved_voice = (voice_name or self._settings.gemini_tts_voice or "Charon").strip()
        client = self._get_client()
        config = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=resolved_voice
                    )
                )
            ),
        )
        response = await self._run_with_retry(
            coro_factory=lambda: client.aio.models.generate_content(
                model=model,
                contents=cleaned,
                config=config,
            ),
            model=model,
            organization_id=organization_id,
            feature_category="tts",
        )
        candidates = getattr(response, "candidates", None) or []
        for candidate in candidates:
            content = getattr(candidate, "content", None)
            for part in getattr(content, "parts", None) or []:
                inline = getattr(part, "inline_data", None)
                if inline and getattr(inline, "data", None):
                    mime = getattr(inline, "mime_type", None) or "audio/wav"
                    return bytes(inline.data), str(mime)
        raise GeminiMalformedResponseError("Gemini TTS response did not contain audio data.")

    async def create_ephemeral_live_token(
        self,
        *,
        ttl_seconds: Optional[int] = None,
        organization_id: Optional[UUID] = None,
        model: Optional[str] = None,
        system_instruction: Optional[str] = None,
        tools: Optional[List[types.Tool]] = None,
        voice_name: Optional[str] = None,
    ) -> Tuple[str, datetime]:
        """Mint a short-lived ephemeral token for Gemini Live API (`v1alpha`)."""
        ttl = ttl_seconds or self._settings.gemini_live_session_ttl_seconds
        now = datetime.now(timezone.utc)
        expire_time = now + timedelta(seconds=ttl)
        resolved_model = model or self._settings.gemini_live_model
        model_path = (
            resolved_model
            if resolved_model.startswith("models/")
            else f"models/{resolved_model}"
        )
        client = self._get_client(api_version="v1alpha")
        started = time.perf_counter()

        live_constraints: Optional[types.LiveConnectConstraints] = None
        if system_instruction or tools or voice_name:
            live_cfg_kwargs: Dict[str, Any] = {
                "response_modalities": [types.Modality.AUDIO],
            }
            if system_instruction:
                live_cfg_kwargs["system_instruction"] = system_instruction
            if tools:
                live_cfg_kwargs["tools"] = tools
            if voice_name:
                live_cfg_kwargs["speech_config"] = types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(
                            voice_name=voice_name
                        )
                    )
                )
            live_constraints = types.LiveConnectConstraints(
                model=model_path,
                config=types.LiveConnectConfig(**live_cfg_kwargs),
            )

        try:
            token_obj = await asyncio.wait_for(
                asyncio.to_thread(
                    client.auth_tokens.create,
                    config=types.CreateAuthTokenConfig(
                        uses=1,
                        expire_time=expire_time,
                        live_connect_constraints=live_constraints,
                    ),
                ),
                timeout=self._settings.gemini_request_timeout_seconds,
            )
            token_value = (getattr(token_obj, "name", None) or "").strip()
            if not token_value:
                raise GeminiMalformedResponseError("Gemini auth_tokens.create returned empty token.")
            self._usage_tracker.record(
                model=self._settings.gemini_live_model,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                status="success",
                organization_id=organization_id,
                feature_category="live_voice_token",
            )
            return token_value, expire_time
        except GeminiError:
            raise
        except asyncio.TimeoutError as exc:
            self._usage_tracker.record(
                model=self._settings.gemini_live_model,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                status="timeout",
                organization_id=organization_id,
                feature_category="live_voice_token",
            )
            raise GeminiTimeoutError() from exc
        except Exception as exc:
            self._usage_tracker.record(
                model=self._settings.gemini_live_model,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                status="error",
                organization_id=organization_id,
                feature_category="live_voice_token",
            )
            raise GeminiError(f"Failed to mint Gemini ephemeral Live token: {type(exc).__name__}") from exc


_global_gemini_client: Optional[GeminiClientService] = None


def get_gemini_client_service() -> GeminiClientService:
    """FastAPI dependency returning a shared GeminiClientService instance."""
    global _global_gemini_client
    settings = get_settings()
    if _global_gemini_client is None or _global_gemini_client._settings is not settings:
        _global_gemini_client = GeminiClientService(settings=settings)
    return _global_gemini_client
