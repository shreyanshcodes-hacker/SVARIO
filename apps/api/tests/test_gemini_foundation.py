"""Phase 1 & Phase 6 tests: GeminiClientService & AIUsageTracker."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from google.genai import errors as genai_errors
from pydantic import BaseModel
import pytest

from app.core.ai_usage import AIUsageTracker, estimate_gemini_cost_usd
from app.core.config import Settings
from app.core.gemini_client import (
    GeminiClientService,
    GeminiMalformedResponseError,
    GeminiNotConfiguredError,
    GeminiRateLimitError,
    GeminiTimeoutError,
)


class _SampleOutput(BaseModel):
    intent: str
    confidence: float


def _make_settings(**overrides) -> Settings:
    defaults = {
        "gemini_api_key": "AQ.test-key-1234567890",
        "gemini_chat_model": "gemini-3.5-flash-lite",
        "gemini_advanced_model": "gemini-3.8-flash",
        "gemini_stt_model": "gemini-3.5-transcribe",
        "gemini_tts_model": "gemini-3.8-flash-lite-tts",
        "gemini_tts_enabled": True,
        "gemini_request_timeout_seconds": 2.0,
        "gemini_max_retries": 2,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _fake_response(text: str, in_tok: int = 10, out_tok: int = 5):
    return SimpleNamespace(
        text=text,
        usage_metadata=SimpleNamespace(
            prompt_token_count=in_tok,
            candidates_token_count=out_tok,
        ),
    )


@pytest.mark.asyncio
async def test_gemini_client_model_routing_and_usage_isolation():
    tracker = AIUsageTracker()
    service = GeminiClientService(settings=_make_settings(), usage_tracker=tracker)

    mock_gen = AsyncMock(
        side_effect=[
            _fake_response("Hello from Flash-Lite", 20, 10),
            _fake_response("Complex answer from Flash", 50, 25),
        ]
    )
    fake_client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=mock_gen)))
    service._clients[("AQ.test-key-1234567890", "v1beta")] = fake_client

    org_a = uuid4()
    org_b = uuid4()

    r1 = await service.generate_content(contents="Hi", organization_id=org_a, feature_category="receptionist_chat")
    r2 = await service.generate_content(contents="Complex", use_advanced=True, organization_id=org_b, feature_category="escalation")

    assert r1.text == "Hello from Flash-Lite"
    assert r2.text == "Complex answer from Flash"
    assert mock_gen.call_args_list[0].kwargs["model"] == "gemini-3.5-flash-lite"
    assert mock_gen.call_args_list[1].kwargs["model"] == "gemini-3.8-flash"

    sum_a = tracker.get_organization_summary(org_a)
    sum_b = tracker.get_organization_summary(org_b)
    assert sum_a.total_requests == 1
    assert sum_a.total_input_tokens == 20
    assert sum_b.total_requests == 1
    assert sum_b.total_input_tokens == 50
    assert sum_a.total_estimated_cost_usd > 0


@pytest.mark.asyncio
async def test_gemini_structured_json_and_malformed_handling():
    tracker = AIUsageTracker()
    service = GeminiClientService(settings=_make_settings(), usage_tracker=tracker)

    mock_gen = AsyncMock(
        side_effect=[
            _fake_response('{"intent": "booking_intent", "confidence": 0.95}'),
            _fake_response("NOT VALID JSON"),
        ]
    )
    fake_client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=mock_gen)))
    service._clients[("AQ.test-key-1234567890", "v1beta")] = fake_client

    parsed = await service.generate_json(contents="Book hair cut", response_model=_SampleOutput)
    assert parsed.intent == "booking_intent"
    assert parsed.confidence == 0.95

    with pytest.raises(GeminiMalformedResponseError):
        await service.generate_json(contents="Broken", response_model=_SampleOutput)


@pytest.mark.asyncio
async def test_gemini_streaming():
    tracker = AIUsageTracker()
    service = GeminiClientService(settings=_make_settings(), usage_tracker=tracker)

    async def _fake_stream():
        yield _fake_response("Hello ", 12, 2)
        yield _fake_response("world!", 12, 4)

    mock_stream = AsyncMock(return_value=_fake_stream())
    fake_client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=mock_stream)))
    service._clients[("AQ.test-key-1234567890", "v1beta")] = fake_client

    chunks = []
    async for ch in service.generate_stream(contents="Greet"):
        chunks.append(ch)
    assert "".join(chunks) == "Hello world!"


@pytest.mark.asyncio
async def test_gemini_timeout_and_retry_rate_limit():
    tracker = AIUsageTracker()
    service = GeminiClientService(
        settings=_make_settings(gemini_max_retries=1),
        usage_tracker=tracker,
    )

    async def _slow(**kwargs):
        await asyncio.sleep(0.2)
        return _fake_response("late")

    fake_client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_slow)))
    service._clients[("AQ.test-key-1234567890", "v1beta")] = fake_client

    with pytest.raises(GeminiTimeoutError):
        await service.generate_content(contents="Timeout test", timeout_seconds=0.05)

    # Test 429 rate limit exhaustion
    err_429 = genai_errors.ClientError(429, {"error": {"message": "Quota exceeded"}}, None)
    mock_429 = AsyncMock(side_effect=err_429)
    service._clients[("AQ.test-key-1234567890", "v1beta")] = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=mock_429))
    )
    with pytest.raises(GeminiRateLimitError):
        await service.generate_content(contents="Rate limit test")
    assert mock_429.call_count == 2  # 1 initial + 1 retry


def test_gemini_not_configured_and_cost_estimation():
    service = GeminiClientService(settings=_make_settings(gemini_api_key="your-gemini-key-placeholder"))
    assert not service.is_configured
    with pytest.raises(GeminiNotConfiguredError):
        service._get_client()

    cost = estimate_gemini_cost_usd(model="gemini-3.5-flash-lite", input_tokens=1_000_000, output_tokens=1_000_000)
    assert cost == pytest.approx(0.375, rel=1e-4)
