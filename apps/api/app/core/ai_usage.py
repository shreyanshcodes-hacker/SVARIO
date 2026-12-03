"""Centralized AI usage & cost monitoring for Google Gemini workloads.

Security & Privacy Guarantees:
- Never logs customer conversation content, prompts, transcripts, or PII.
- Enforces strict organization_id isolation when querying usage summaries.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import logging
from threading import Lock
from typing import Deque, Dict, List, Literal, Optional
from uuid import UUID
from pydantic import BaseModel, Field

logger = logging.getLogger("svario.ai.usage")

UsageStatus = Literal["success", "error", "rate_limited", "timeout", "malformed"]

# Approximate per-1M-token USD pricing (used for internal cost estimation only).
MODEL_PRICING_USD_PER_1M: Dict[str, Dict[str, float]] = {
    "gemini-3.5-flash-lite": {"input": 0.075, "output": 0.30},
    "gemini-3.8-flash": {"input": 0.15, "output": 0.60},
    "gemini-3.5-transcribe": {"input": 0.10, "output": 0.30},
    "gemini-3.5-transcribe-live": {"input": 0.10, "output": 0.30},
    "gemini-3.8-flash-lite-tts": {"input": 0.075, "output": 0.40},
    "gemini-2.5-flash-native-audio-latest": {"input": 0.30, "output": 1.20},
    "gemini-3.8-live": {"input": 0.30, "output": 1.20},
}


def estimate_gemini_cost_usd(
    *,
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    audio_duration_seconds: float = 0.0,
) -> float:
    """Estimate API cost in USD from token counts and optional audio duration."""
    clean_model = (model or "").replace("models/", "").strip().lower()
    pricing = MODEL_PRICING_USD_PER_1M.get(
        clean_model,
        {"input": 0.10, "output": 0.40},
    )
    token_cost = (
        (max(0, input_tokens) / 1_000_000.0) * pricing["input"]
        + (max(0, output_tokens) / 1_000_000.0) * pricing["output"]
    )
    # Approximate audio surcharge if token counts are unavailable for audio-only calls
    audio_cost = (
        max(0.0, audio_duration_seconds) * 0.0001
        if (input_tokens == 0 and output_tokens == 0 and audio_duration_seconds > 0)
        else 0.0
    )
    return round(token_cost + audio_cost, 8)


class AIUsageRecord(BaseModel):
    """Sanitized single AI invocation telemetry record (no PII/conversation content)."""

    model: str
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    audio_duration_seconds: float = Field(default=0.0, ge=0.0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    latency_ms: float = Field(default=0.0, ge=0.0)
    status: UsageStatus = "success"
    organization_id: Optional[UUID] = None
    feature_category: str = "general"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class OrganizationAIUsageSummary(BaseModel):
    """Tenant-isolated aggregated AI usage and cost summary."""

    organization_id: UUID
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_audio_duration_seconds: float = 0.0
    total_estimated_cost_usd: float = 0.0
    average_latency_ms: float = 0.0
    by_feature: Dict[str, int] = Field(default_factory=dict)
    by_model: Dict[str, int] = Field(default_factory=dict)


class AIUsageTracker:
    """Thread-safe in-memory ring-buffer & structured logger for Gemini usage tracking."""

    def __init__(self, max_records: int = 5000) -> None:
        self._records: Deque[AIUsageRecord] = deque(maxlen=max_records)
        self._lock = Lock()

    def record(
        self,
        *,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        audio_duration_seconds: float = 0.0,
        latency_ms: float = 0.0,
        status: UsageStatus = "success",
        organization_id: Optional[UUID] = None,
        feature_category: str = "general",
    ) -> AIUsageRecord:
        """Record a single AI call metric and emit a PII-free structured log."""
        cost = estimate_gemini_cost_usd(
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            audio_duration_seconds=audio_duration_seconds,
        )
        entry = AIUsageRecord(
            model=model,
            input_tokens=max(0, int(input_tokens)),
            output_tokens=max(0, int(output_tokens)),
            audio_duration_seconds=max(0.0, float(audio_duration_seconds)),
            estimated_cost_usd=cost,
            latency_ms=round(max(0.0, float(latency_ms)), 2),
            status=status,
            organization_id=organization_id,
            feature_category=feature_category,
        )
        with self._lock:
            self._records.append(entry)

        logger.info(
            "ai_usage model=%s org=%s feature=%s status=%s in_tok=%d out_tok=%d audio_s=%.2f latency_ms=%.2f cost_usd=%.6f",
            entry.model,
            str(entry.organization_id) if entry.organization_id else "system",
            entry.feature_category,
            entry.status,
            entry.input_tokens,
            entry.output_tokens,
            entry.audio_duration_seconds,
            entry.latency_ms,
            entry.estimated_cost_usd,
        )
        return entry

    def get_organization_records(self, organization_id: UUID) -> List[AIUsageRecord]:
        """Return only records belonging to `organization_id` (strict tenant isolation)."""
        with self._lock:
            return [r for r in self._records if r.organization_id == organization_id]

    def get_organization_summary(self, organization_id: UUID) -> OrganizationAIUsageSummary:
        """Aggregate usage metrics strictly scoped to `organization_id`."""
        records = self.get_organization_records(organization_id)
        if not records:
            return OrganizationAIUsageSummary(organization_id=organization_id)

        total_in = sum(r.input_tokens for r in records)
        total_out = sum(r.output_tokens for r in records)
        total_audio = round(sum(r.audio_duration_seconds for r in records), 3)
        total_cost = round(sum(r.estimated_cost_usd for r in records), 6)
        avg_latency = round(sum(r.latency_ms for r in records) / len(records), 2)
        success_count = sum(1 for r in records if r.status == "success")

        by_feature: Dict[str, int] = {}
        by_model: Dict[str, int] = {}
        for r in records:
            by_feature[r.feature_category] = by_feature.get(r.feature_category, 0) + 1
            by_model[r.model] = by_model.get(r.model, 0) + 1

        return OrganizationAIUsageSummary(
            organization_id=organization_id,
            total_requests=len(records),
            successful_requests=success_count,
            failed_requests=len(records) - success_count,
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            total_audio_duration_seconds=total_audio,
            total_estimated_cost_usd=total_cost,
            average_latency_ms=avg_latency,
            by_feature=by_feature,
            by_model=by_model,
        )

    def clear(self) -> None:
        """Clear all stored usage records (for test isolation)."""
        with self._lock:
            self._records.clear()


_global_usage_tracker = AIUsageTracker()


def get_ai_usage_tracker() -> AIUsageTracker:
    """FastAPI dependency returning the shared AIUsageTracker instance."""
    return _global_usage_tracker
