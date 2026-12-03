"""Phase 2, 3, 4, 6 & 7 tests: Gemini Receptionist, Function Calling, STT, TTS, and AI Usage Isolation."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient
import jwt
import pytest

from app.agents.instructions import build_gemini_tool_declarations
from app.agents.orchestrator import AgentOrchestrator, get_agent_orchestrator
from app.agents.schemas import AgentToolName
from app.core.ai_usage import AIUsageTracker, get_ai_usage_tracker
from app.core.auth import SupabaseJWTVerifier, get_jwt_verifier
from app.core.config import Settings, get_settings
from app.core.gemini_client import GeminiClientService, get_gemini_client_service
from app.modules.onboarding.repository import InMemoryOnboardingRepository
from app.modules.onboarding.schemas import OnboardingBundleResponse
from app.modules.onboarding.service import OnboardingService, get_onboarding_service
from app.modules.organizations.repository import InMemoryOrganizationRepository
from app.modules.organizations.schemas import OrganizationIndustry
from app.modules.organizations.service import OrganizationService, get_organization_service
from app.modules.salons.repository import InMemorySalonRepository
from app.modules.salons.schemas import SalonServiceCreateRequest
from app.modules.salons.service import build_salon_workflow_service
from app.modules.voice.public_access import (
    PublicVoicePolicyRegistry,
    get_public_voice_policy_registry,
)
from app.modules.voice.rate_limit import VoiceSessionRateLimiter, get_voice_rate_limiter
from app.modules.voice.service import VoiceSessionService, get_voice_session_service
from app.routes import onboarding, organizations, voice

TEST_ISSUER = "https://test-project.supabase.co/auth/v1"
TEST_AUDIENCE = "authenticated"


def _make_token(priv, user_id):
    return jwt.encode(
        {
            "sub": str(user_id),
            "email": f"{user_id}@test.local",
            "aud": TEST_AUDIENCE,
            "iss": TEST_ISSUER,
            "role": "authenticated",
            "exp": 4102444800,
        },
        priv,
        algorithm="ES256",
        headers={"kid": "test-kid", "typ": "JWT"},
    )


def _build_app_and_deps():
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key()
    settings = Settings(
        SUPABASE_URL="https://test-project.supabase.co",
        SUPABASE_JWT_ISSUER=TEST_ISSUER,
        SUPABASE_JWT_AUDIENCE=TEST_AUDIENCE,
        SUPABASE_JWT_ALGORITHMS="ES256",
        GEMINI_API_KEY="AQ.test-gemini-key-e2e-1234567890",
        GEMINI_CHAT_MODEL="gemini-3.5-flash-lite",
        GEMINI_ADVANCED_MODEL="gemini-3.8-flash",
        GEMINI_STT_MODEL="gemini-3.5-transcribe",
        GEMINI_TTS_MODEL="gemini-3.8-flash-lite-tts",
        GEMINI_TTS_VOICE="Charon",
        VOICE_PUBLIC_TOKEN_SECRET="test-public-secret-key-2026-abcdef",
    )
    tracker = AIUsageTracker()
    gemini_client = GeminiClientService(settings=settings, usage_tracker=tracker)

    verifier = SupabaseJWTVerifier(settings=settings, key_resolver=lambda _t, _h: pub)
    org_repo = InMemoryOrganizationRepository()
    org_svc = OrganizationService(repository=org_repo)
    onb_repo = InMemoryOnboardingRepository(org_repo=org_repo)
    onb_svc = OnboardingService(repository=onb_repo)
    salon_svc = build_salon_workflow_service(
        salon_repo=InMemorySalonRepository(),
        onboarding_repo=onb_repo,
    )
    rate_limiter = VoiceSessionRateLimiter(window_seconds=60)
    public_reg = PublicVoicePolicyRegistry()
    orchestrator = AgentOrchestrator(
        rate_limiter=rate_limiter,
        salon_service=salon_svc,
        gemini_client=gemini_client,
    )
    voice_svc = VoiceSessionService(
        settings=settings,
        onboarding_service=onb_svc,
        rate_limiter=rate_limiter,
        public_registry=public_reg,
        orchestrator=orchestrator,
        gemini_client=gemini_client,
    )

    app = FastAPI()
    app.include_router(organizations.router)
    app.include_router(onboarding.router)
    app.include_router(voice.router)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_jwt_verifier] = lambda: verifier
    app.dependency_overrides[get_organization_service] = lambda: org_svc
    app.dependency_overrides[get_onboarding_service] = lambda: onb_svc
    app.dependency_overrides[get_voice_rate_limiter] = lambda: rate_limiter
    app.dependency_overrides[get_public_voice_policy_registry] = lambda: public_reg
    app.dependency_overrides[get_agent_orchestrator] = lambda: orchestrator
    app.dependency_overrides[get_voice_session_service] = lambda: voice_svc
    app.dependency_overrides[get_gemini_client_service] = lambda: gemini_client
    app.dependency_overrides[get_ai_usage_tracker] = lambda: tracker

    return TestClient(app), priv, gemini_client, orchestrator, salon_svc, tracker


def test_gemini_tool_declarations_clean_schema():
    tools = build_gemini_tool_declarations(
        allowed_tools=[AgentToolName.GET_SALON_SERVICES, AgentToolName.CREATE_SALON_APPOINTMENT]
    )
    assert len(tools) == 1
    decls = tools[0].function_declarations
    assert [d.name for d in decls] == ["get_salon_services", "create_salon_appointment"]
    for d in decls:
        assert "additionalProperties" not in (d.parameters_json_schema or {})


@pytest.mark.asyncio
async def test_gemini_function_calling_turn_routes_through_fastapi_tools():
    client, priv, gemini_client, orchestrator, salon_svc, tracker = _build_app_and_deps()
    owner_id = uuid4()
    token = _make_token(priv, owner_id)
    org_resp = client.post(
        "/api/v1/organizations",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "Glow Studio", "industry": "salon"},
    )
    org_id = org_resp.json()["id"]
    onb_resp = client.get(
        f"/api/v1/organizations/{org_id}/onboarding",
        headers={"Authorization": f"Bearer {token}"},
    )
    bundle = OnboardingBundleResponse.model_validate(onb_resp.json())

    # Seed salon service
    from app.core.auth import AuthenticatedUser
    actor = AuthenticatedUser(
        id=owner_id,
        email="owner@test.local",
        role="authenticated",
        issuer=TEST_ISSUER,
        audience=TEST_AUDIENCE,
        raw_token=token,
    )
    await salon_svc.create_service(
        actor=actor,
        organization_id=bundle.organization.id,
        business_id=bundle.business_id,
        payload=SalonServiceCreateRequest(name="Haircut & Styling", duration_minutes=45, price=799),
    )

    # Mock Gemini returning a function call first, then a grounded text answer
    call_resp = SimpleNamespace(
        function_calls=[SimpleNamespace(name="get_salon_services", args={})],
        candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
        text="",
        usage_metadata=SimpleNamespace(prompt_token_count=30, candidates_token_count=10),
    )
    final_resp = SimpleNamespace(
        function_calls=[],
        candidates=[],
        text="We offer Haircut & Styling (45 mins, INR 799).",
        usage_metadata=SimpleNamespace(prompt_token_count=60, candidates_token_count=15),
    )
    mock_gen = AsyncMock(side_effect=[call_resp, final_resp])
    gemini_client._clients[("AQ.test-gemini-key-e2e-1234567890", "v1beta")] = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=mock_gen))
    )

    result = await orchestrator.run_gemini_function_calling_turn(
        bundle=bundle,
        session_id="sess_fc_1",
        user_input="What services do you offer?",
        actor=actor,
        actor_user_id=owner_id,
    )
    assert result["provider"] == "gemini"
    assert len(result["tool_calls"]) == 1
    assert result["tool_calls"][0]["tool_name"] == "get_salon_services"
    assert result["tool_calls"][0]["status"] == "succeeded"
    assert "Haircut & Styling" in result["spoken_response"]


def test_stt_tts_and_tenant_isolated_ai_usage():
    client, priv, gemini_client, _, _, _ = _build_app_and_deps()
    owner_a = _make_token(priv, uuid4())
    owner_b = _make_token(priv, uuid4())

    org_a = client.post(
        "/api/v1/organizations",
        headers={"Authorization": f"Bearer {owner_a}"},
        json={"name": "Salon Alpha", "industry": "salon"},
    ).json()["id"]
    org_b = client.post(
        "/api/v1/organizations",
        headers={"Authorization": f"Bearer {owner_b}"},
        json={"name": "Salon Beta", "industry": "salon"},
    ).json()["id"]

    # Mock STT & TTS Gemini responses
    stt_resp = SimpleNamespace(
        text="Namaste, mujhe kal haircut book karna hai",
        usage_metadata=SimpleNamespace(prompt_token_count=25, candidates_token_count=12),
    )
    tts_resp = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[
                        SimpleNamespace(
                            inline_data=SimpleNamespace(data=b"RIFFfakewav", mime_type="audio/wav")
                        )
                    ]
                )
            )
        ],
        usage_metadata=SimpleNamespace(prompt_token_count=15, candidates_token_count=40),
    )
    mock_gen = AsyncMock(side_effect=[stt_resp, tts_resp])
    gemini_client._clients[("AQ.test-gemini-key-e2e-1234567890", "v1beta")] = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=mock_gen))
    )

    # 1. STT endpoint
    b64_wav = base64.b64encode(b"RIFFfakeaudio").decode("ascii")
    r_stt = client.post(
        "/api/v1/voice/transcribe",
        headers={"Authorization": f"Bearer {owner_a}"},
        json={
            "organization_id": org_a,
            "audio_base64": b64_wav,
            "mime_type": "audio/wav",
            "language_hint": "hinglish",
        },
    )
    assert r_stt.status_code == 200
    assert r_stt.json()["transcript"] == "Namaste, mujhe kal haircut book karna hai"
    assert r_stt.json()["model"] == "gemini-3.5-transcribe"

    # Unsupported audio format rejected
    r_bad_mime = client.post(
        "/api/v1/voice/transcribe",
        headers={"Authorization": f"Bearer {owner_a}"},
        json={
            "organization_id": org_a,
            "audio_base64": b64_wav,
            "mime_type": "application/octet-stream",
        },
    )
    assert r_bad_mime.status_code == 415

    # 2. TTS endpoint (defaults to Charon male voice)
    r_tts = client.post(
        "/api/v1/voice/synthesize",
        headers={"Authorization": f"Bearer {owner_a}"},
        json={"organization_id": org_a, "text": "Welcome to Salon Alpha!"},
    )
    assert r_tts.status_code == 200
    assert r_tts.headers["content-type"] == "audio/wav"
    assert r_tts.headers["x-gemini-voice"] == "Charon"
    assert r_tts.content == b"RIFFfakewav"

    # 3. Tenant-isolated AI usage summary
    r_usage_a = client.get(
        f"/api/v1/organizations/{org_a}/ai-usage",
        headers={"Authorization": f"Bearer {owner_a}"},
    )
    assert r_usage_a.status_code == 200
    usage_a = r_usage_a.json()
    assert usage_a["total_requests"] == 2
    assert usage_a["by_feature"] == {"stt": 1, "tts": 1}

    # Cross-org access denied (owner B cannot read Org A's usage)
    r_cross = client.get(
        f"/api/v1/organizations/{org_a}/ai-usage",
        headers={"Authorization": f"Bearer {owner_b}"},
    )
    assert r_cross.status_code == 403
