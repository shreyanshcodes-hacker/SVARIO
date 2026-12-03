"""Stage 3 & Stage 4 Voice Session, Public Access Token, Tool Execution & Agent Turn routes."""

import base64
from typing import Optional
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from app.agents.schemas import (
    AgentTurnRequest,
    AgentTurnResponse,
    SessionConversationContext,
    VoiceToolExecutionRequest,
    VoiceToolExecutionResponse,
)
from app.core.ai_usage import (
    AIUsageTracker,
    OrganizationAIUsageSummary,
    get_ai_usage_tracker,
)
from app.core.auth import (
    AuthenticatedUser,
    SupabaseJWTVerifier,
    bearer_scheme,
    get_current_user,
    get_jwt_verifier,
)
from app.core.client_ip import resolve_client_ip
from app.core.config import Settings, get_settings
from app.modules.onboarding.service import OnboardingService, get_onboarding_service
from app.modules.voice.schemas import (
    PublicVoiceTokenCreateRequest,
    PublicVoiceTokenResponse,
    VoiceSessionCreateRequest,
    VoiceSessionCreateResponse,
    VoiceSynthesizeRequest,
    VoiceTranscribeRequest,
    VoiceTranscribeResponse,
)
from app.modules.voice.service import VoiceSessionService, get_voice_session_service

router = APIRouter(prefix="/api/v1", tags=["Voice & Agent (Stage 3–4)"])


async def get_optional_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    verifier: SupabaseJWTVerifier = Depends(get_jwt_verifier),
) -> Optional[AuthenticatedUser]:
    """Verify Bearer token when provided; return None when omitted."""
    if credentials is None or not credentials.credentials:
        return None
    if credentials.scheme.lower() != "bearer":
        return None
    cleaned = credentials.credentials.strip()
    if not cleaned:
        return None
    return verifier.verify_token(cleaned)


@router.post(
    "/voice/sessions",
    response_model=VoiceSessionCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a short-lived Google Gemini Live voice session",
)
async def create_voice_session(
    payload: VoiceSessionCreateRequest,
    request: Request,
    actor: Optional[AuthenticatedUser] = Depends(get_optional_current_user),
    settings: Settings = Depends(get_settings),
    service: VoiceSessionService = Depends(get_voice_session_service),
) -> VoiceSessionCreateResponse:
    """Create a short-lived WebRTC session credential after verifying business authorization."""
    return await service.create_voice_session(
        actor=actor,
        client_ip=resolve_client_ip(request, settings),
        payload=payload,
    )


@router.post(
    "/organizations/{organization_id}/voice/public-token",
    response_model=PublicVoiceTokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Mint a deliberate short-lived public visitor voice access token (Owner/Admin only)",
)
async def create_public_voice_token(
    organization_id: UUID,
    payload: PublicVoiceTokenCreateRequest,
    actor: AuthenticatedUser = Depends(get_current_user),
    service: VoiceSessionService = Depends(get_voice_session_service),
) -> PublicVoiceTokenResponse:
    """Generate a signed public-business voice token bound to the organization's primary business."""
    return await service.mint_public_access_token(
        actor=actor,
        organization_id=organization_id,
        payload=payload,
    )


@router.post(
    "/voice/tools/execute",
    response_model=VoiceToolExecutionResponse,
    status_code=status.HTTP_200_OK,
    summary="Validate and execute a Stage 4 Realtime agent tool call",
)
async def execute_voice_tool(
    payload: VoiceToolExecutionRequest,
    request: Request,
    actor: Optional[AuthenticatedUser] = Depends(get_optional_current_user),
    settings: Settings = Depends(get_settings),
    service: VoiceSessionService = Depends(get_voice_session_service),
) -> VoiceToolExecutionResponse:
    """Execute one of the 5 structured Stage 4 tools on behalf of an active voice session."""
    return await service.execute_voice_tool(
        actor=actor,
        client_ip=resolve_client_ip(request, settings),
        payload=payload,
    )


@router.post(
    "/agent/turns",
    response_model=AgentTurnResponse,
    status_code=status.HTTP_200_OK,
    summary="Execute a full controlled Stage 4 conversational turn",
)
async def process_agent_turn(
    payload: AgentTurnRequest,
    request: Request,
    actor: Optional[AuthenticatedUser] = Depends(get_optional_current_user),
    settings: Settings = Depends(get_settings),
    service: VoiceSessionService = Depends(get_voice_session_service),
) -> AgentTurnResponse:
    """Run intent recognition, tool execution, safety checks, and response composition."""
    return await service.process_agent_turn(
        actor=actor,
        client_ip=resolve_client_ip(request, settings),
        payload=payload,
    )


@router.get(
    "/voice/sessions/{session_id}/context",
    response_model=SessionConversationContext,
    status_code=status.HTTP_200_OK,
    summary="Inspect session-scoped conversation context (Organization member only)",
)
async def get_voice_session_context(
    session_id: str,
    organization_id: UUID = Query(..., description="Authorized organization UUID"),
    actor: AuthenticatedUser = Depends(get_current_user),
    service: VoiceSessionService = Depends(get_voice_session_service),
) -> SessionConversationContext:
    """Retrieve the current session-scoped conversation context for an authorized member."""
    return await service.get_session_context(
        actor=actor,
        session_id=session_id,
        organization_id=organization_id,
    )


@router.post(
    "/voice/transcribe",
    response_model=VoiceTranscribeResponse,
    status_code=status.HTTP_200_OK,
    summary="Transcribe customer speech using Gemini Transcribe (STT)",
)
async def transcribe_voice_audio(
    payload: VoiceTranscribeRequest,
    request: Request,
    actor: Optional[AuthenticatedUser] = Depends(get_optional_current_user),
    settings: Settings = Depends(get_settings),
    service: VoiceSessionService = Depends(get_voice_session_service),
) -> VoiceTranscribeResponse:
    """Decode base64 audio and transcribe with `gemini-3.5-transcribe`."""
    try:
        audio_bytes = base64.b64decode(payload.audio_base64, validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid base64 audio payload.",
        ) from exc

    return await service.transcribe_audio(
        actor=actor,
        client_ip=resolve_client_ip(request, settings),
        organization_id=payload.organization_id,
        business_id=payload.business_id,
        access_mode=payload.access_mode,
        public_access_token=payload.public_access_token,
        audio_bytes=audio_bytes,
        mime_type=payload.mime_type,
        language_hint=payload.language_hint,
    )


@router.post(
    "/voice/synthesize",
    status_code=status.HTTP_200_OK,
    summary="Synthesize receptionist speech using Gemini TTS",
)
async def synthesize_voice_speech(
    payload: VoiceSynthesizeRequest,
    request: Request,
    actor: Optional[AuthenticatedUser] = Depends(get_optional_current_user),
    settings: Settings = Depends(get_settings),
    service: VoiceSessionService = Depends(get_voice_session_service),
) -> Response:
    """Synthesize natural receptionist audio via `gemini-3.8-flash-lite-tts`."""
    audio_bytes, mime_type, voice_name = await service.synthesize_speech(
        actor=actor,
        client_ip=resolve_client_ip(request, settings),
        payload=payload,
    )
    return Response(
        content=audio_bytes,
        media_type=mime_type,
        headers={
            "X-Gemini-Voice": voice_name,
            "X-Gemini-Model": settings.gemini_tts_model,
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/organizations/{organization_id}/ai-usage",
    response_model=OrganizationAIUsageSummary,
    status_code=status.HTTP_200_OK,
    summary="Get tenant-isolated Gemini AI usage & cost summary (Organization member only)",
)
async def get_organization_ai_usage(
    organization_id: UUID,
    actor: AuthenticatedUser = Depends(get_current_user),
    onboarding_service: OnboardingService = Depends(get_onboarding_service),
    tracker: AIUsageTracker = Depends(get_ai_usage_tracker),
) -> OrganizationAIUsageSummary:
    """Return AI usage and cost metrics strictly scoped to the verified organization."""
    await onboarding_service.get_onboarding_bundle(
        actor=actor, organization_id=organization_id
    )
    return tracker.get_organization_summary(organization_id)
