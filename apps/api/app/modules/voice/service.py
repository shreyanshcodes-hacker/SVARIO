"""Domain service for Stage 3 Shared Browser Voice Infrastructure (`POST /api/v1/voice/sessions`).

Security & Architecture Guarantees:
1. Validates request schema (`extra="forbid"` rejects browser-supplied system instructions).
2. Resolves intended business and enforces strict access policy:
   - `organization_member`: requires verified Supabase JWT and membership in `organization_id`.
   - `public_visitor`: requires a cryptographically valid, non-expired `public_access_token`
     minted for `(organization_id, business_id)` AND requires `assistant.enabled == True`.
3. Composes system instructions strictly on the server from verified Stage 2 business settings,
   including mandatory administrative-only healthcare guardrails for `clinic` and `hospital`.
4. Enforces per-caller sliding-window rate limiting (`429 Too Many Requests`).
5. Mints short-lived ephemeral OpenAI Realtime client credentials (`POST /v1/realtime/sessions`)
   using the backend-only `OPENAI_API_KEY`.
6. Never returns or logs the permanent `OPENAI_API_KEY` or raw session secrets.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Coroutine, Dict, Optional
from uuid import UUID, uuid4
import httpx
from fastapi import Depends, HTTPException, status
from app.agents.context import ConversationContextManager
from app.agents.industries import get_industry_agent
from app.agents.instructions import (
    build_gemini_tool_declarations,
    build_realtime_tool_definitions,
    build_stage4_agent_instructions,
)
from app.agents.orchestrator import AgentOrchestrator, get_agent_orchestrator
from app.agents.schemas import (
    AgentToolName,
    AgentTurnRequest,
    AgentTurnResponse,
    SessionConversationContext,
    VoiceToolExecutionRequest,
    VoiceToolExecutionResponse,
)
from app.core.auth import AuthenticatedUser
from app.core.config import Settings, get_settings
from app.core.gemini_client import (
    GeminiClientService,
    GeminiError,
    get_gemini_client_service,
)
from app.core.state_protocols import PolicyRegistryProtocol, RateLimiterProtocol
from app.modules.onboarding.schemas import OnboardingBundleResponse
from app.modules.onboarding.service import OnboardingService, get_onboarding_service
from app.modules.organizations.schemas import OrganizationIndustry, OrganizationRole
from app.modules.voice.public_access import (
    PublicVoicePolicyRegistry,
    get_public_voice_policy_registry,
    mint_public_voice_token,
    verify_public_voice_token,
)
from app.modules.voice.rate_limit import VoiceSessionRateLimiter, get_voice_rate_limiter
from app.modules.voice.schemas import (
    EphemeralClientSecret,
    PublicVoiceTokenCreateRequest,
    PublicVoiceTokenResponse,
    SafeVoiceAssistantContext,
    VoiceAccessMode,
    VoiceSessionCapabilities,
    VoiceSessionCreateRequest,
    VoiceSessionCreateResponse,
    VoiceSynthesizeRequest,
    VoiceTranscribeResponse,
)

GEMINI_LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained"
)

ALLOWED_STT_MIME_TYPES = {
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/mpeg",
    "audio/mp3",
    "audio/webm",
    "audio/ogg",
    "audio/mp4",
    "audio/x-m4a",
    "audio/m4a",
    "audio/flac",
}
MAX_STT_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB

RealtimeUpstreamCallable = Callable[
    [Settings, Dict[str, Any]], Coroutine[Any, Any, Dict[str, Any]]
]


async def _default_gemini_live_mint(
    settings: Settings, session_payload: Dict[str, Any]
) -> Dict[str, Any]:
    """Mint a short-lived ephemeral Gemini Live API token via `google-genai`."""
    gemini = GeminiClientService(settings=settings)
    try:
        token_value, expire_time = await gemini.create_ephemeral_live_token(
            ttl_seconds=settings.gemini_live_session_ttl_seconds,
            model=session_payload.get("model"),
            system_instruction=session_payload.get("instructions"),
            tools=session_payload.get("gemini_tools"),
            voice_name=session_payload.get("voice"),
        )
    except GeminiError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=str(exc),
        ) from exc
    return {
        "id": f"gem_{uuid4().hex[:16]}",
        "client_secret": {
            "value": token_value,
            "expires_at": expire_time.isoformat(),
        },
    }


class TupleSecretResult:
    """Internal container for parsed session ID and ephemeral credential."""

    def __init__(self, session_id: str, secret: EphemeralClientSecret) -> None:
        self.session_id = session_id
        self.secret = secret


def _extract_ephemeral_secret(
    upstream_data: Dict[str, Any],
    settings: Settings,
) -> TupleSecretResult:
    """Extract and validate the short-lived client secret from OpenAI's response."""
    raw_secret_obj = upstream_data.get("client_secret")
    ephemeral_value: Optional[str] = None
    raw_expires_at: Any = None

    if isinstance(upstream_data.get("value"), str) and upstream_data["value"].strip():
        ephemeral_value = upstream_data["value"].strip()
        raw_expires_at = upstream_data.get("expires_at")
    elif isinstance(raw_secret_obj, dict):
        val = raw_secret_obj.get("value")
        if isinstance(val, str) and val.strip():
            ephemeral_value = val.strip()
        raw_expires_at = raw_secret_obj.get("expires_at")
    elif isinstance(raw_secret_obj, str) and raw_secret_obj.strip():
        ephemeral_value = raw_secret_obj.strip()
        raw_expires_at = upstream_data.get("expires_at")

    if not ephemeral_value:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Upstream voice provider response did not include an ephemeral client credential.",
        )

    # Security assertion: never allow the permanent API key to be returned as the client secret
    permanent_key = (settings.gemini_api_key or "").strip()
    if permanent_key and ephemeral_value == permanent_key:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Security policy violation: upstream returned a non-ephemeral credential.",
        )

    now = datetime.now(timezone.utc)
    default_ttl = settings.gemini_live_session_ttl_seconds
    expires_at = now + timedelta(seconds=default_ttl)

    if isinstance(raw_expires_at, (int, float)) and raw_expires_at > 0:
        candidate = datetime.fromtimestamp(float(raw_expires_at), tz=timezone.utc)
        if candidate > now:
            expires_at = candidate
    elif isinstance(raw_expires_at, str) and raw_expires_at.strip():
        try:
            candidate = datetime.fromisoformat(
                raw_expires_at.strip().replace("Z", "+00:00")
            )
            if candidate > now:
                expires_at = candidate
        except ValueError:
            pass

    ttl_seconds = max(1, int((expires_at - now).total_seconds()))
    nested_session = upstream_data.get("session")
    nested_id = (
        nested_session.get("id")
        if isinstance(nested_session, dict) and nested_session.get("id")
        else None
    )
    session_id = str(nested_id or upstream_data.get("id") or f"sess_{uuid4().hex[:16]}")

    return TupleSecretResult(
        session_id=session_id,
        secret=EphemeralClientSecret(
            value=ephemeral_value,
            expires_at=expires_at,
            ttl_seconds=ttl_seconds,
        ),
    )


class VoiceSessionService:
    """Orchestrates Stage 3 & Stage 4 Gemini Live session creation, STT/TTS, public tokens, and tool execution."""

    def __init__(
        self,
        settings: Settings,
        onboarding_service: OnboardingService,
        rate_limiter: RateLimiterProtocol,
        public_registry: PolicyRegistryProtocol,
        upstream_mint: RealtimeUpstreamCallable = _default_gemini_live_mint,
        orchestrator: Optional[AgentOrchestrator] = None,
        gemini_client: Optional[GeminiClientService] = None,
    ) -> None:
        self._settings = settings
        self._onboarding_service = onboarding_service
        self._rate_limiter = rate_limiter
        self._public_registry = public_registry
        self._upstream_mint = upstream_mint
        self._gemini_client = gemini_client or GeminiClientService(settings=settings)
        self._orchestrator = orchestrator or AgentOrchestrator(
            context_manager=ConversationContextManager(),
            rate_limiter=rate_limiter,
            gemini_client=self._gemini_client,
        )

    async def mint_public_access_token(
        self,
        *,
        actor: AuthenticatedUser,
        organization_id: UUID,
        payload: PublicVoiceTokenCreateRequest,
    ) -> PublicVoiceTokenResponse:
        """Mint a deliberate short-lived public visitor token (Owner/Admin only)."""
        bundle = await self._onboarding_service.get_onboarding_bundle(
            actor=actor, organization_id=organization_id
        )
        if bundle.organization.membership_role not in {
            OrganizationRole.OWNER,
            OrganizationRole.ADMIN,
        }:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions: only organization owners or admins may generate public voice access tokens.",
            )

        if not bundle.assistant.enabled:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Enable the AI voice assistant in onboarding settings before generating a public visitor token.",
            )

        self._public_registry.register_bundle(bundle)
        token, expires_at, ttl_seconds = mint_public_voice_token(
            settings=self._settings,
            organization_id=bundle.organization.id,
            business_id=bundle.business_id,
            ttl_seconds=payload.ttl_seconds,
        )

        return PublicVoiceTokenResponse(
            organization_id=bundle.organization.id,
            business_id=bundle.business_id,
            industry=bundle.organization.industry,
            public_access_token=token,
            expires_at=expires_at,
            ttl_seconds=ttl_seconds,
        )

    async def _resolve_authorized_bundle(
        self,
        *,
        actor: Optional[AuthenticatedUser],
        payload: VoiceSessionCreateRequest,
    ) -> OnboardingBundleResponse:
        """Resolve and authorize the target business bundle according to `access_mode`."""
        if payload.access_mode == VoiceAccessMode.ORGANIZATION_MEMBER:
            if actor is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Authentication Bearer token is required for organization member voice sessions.",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            bundle = await self._onboarding_service.get_onboarding_bundle(
                actor=actor, organization_id=payload.organization_id
            )
            if (
                payload.business_id is not None
                and payload.business_id != bundle.business_id
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Access denied: requested business_id does not belong to this organization.",
                )

            # Keep public registry synchronized with latest member-loaded state
            self._public_registry.register_bundle(bundle)
            return bundle

        # Deliberate public visitor mode (`access_mode == PUBLIC_VISITOR`)
        verified_claims = verify_public_voice_token(
            settings=self._settings,
            token=payload.public_access_token,
            expected_organization_id=payload.organization_id,
            expected_business_id=payload.business_id,
        )

        # If an authenticated member also passed their token, refresh the bundle first
        if actor is not None:
            try:
                member_bundle = await self._onboarding_service.get_onboarding_bundle(
                    actor=actor, organization_id=verified_claims.organization_id
                )
                self._public_registry.register_bundle(member_bundle)
            except HTTPException:
                pass

        bundle = self._public_registry.get_bundle(
            organization_id=verified_claims.organization_id,
            business_id=verified_claims.business_id,
        )
        if bundle is None or not bundle.assistant.enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Voice assistant is not enabled for public visitor access on this business.",
            )

        return bundle

    async def create_voice_session(
        self,
        *,
        actor: Optional[AuthenticatedUser],
        client_ip: str,
        payload: VoiceSessionCreateRequest,
    ) -> VoiceSessionCreateResponse:
        """Validate access, enforce rate limit, and create a short-lived Realtime session."""
        # 1. Resolve business & verify access policy FIRST
        bundle = await self._resolve_authorized_bundle(actor=actor, payload=payload)

        # 2. Enforce per-caller rate limit
        rate_key = (
            f"member:{actor.id}"
            if actor is not None
            else f"visitor:{client_ip}:{bundle.business_id}"
        )
        self._rate_limiter.check_and_record(
            actor_key=rate_key,
            max_requests_per_window=self._settings.voice_session_rate_limit_per_minute,
        )

        # 3. Verify backend Gemini API key configuration
        if not self._settings.is_gemini_configured:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Google Gemini voice service is not configured on the server. "
                    "Configure GEMINI_API_KEY in apps/api/.env."
                ),
            )

        # 4. Build safe server-side agent instructions & industry-filtered tool definitions
        instructions = build_stage4_agent_instructions(bundle)
        industry_agent = get_industry_agent(bundle.organization.industry)
        tools = build_realtime_tool_definitions(allowed_tools=industry_agent.allowed_tools)
        gemini_tools = build_gemini_tool_declarations(allowed_tools=industry_agent.allowed_tools)
        resolved_voice = (
            payload.voice_override.value.capitalize()
            if payload.voice_override is not None
            else self._settings.gemini_tts_voice
        )
        model = self._settings.gemini_live_model
        modalities = ["audio", "text"]

        upstream_payload: Dict[str, Any] = {
            "provider": "gemini",
            "model": model,
            "voice": resolved_voice,
            "instructions": instructions,
            "tools": tools,
            "gemini_tools": gemini_tools,
            "ttl_seconds": self._settings.gemini_live_session_ttl_seconds,
        }

        # 5. Request short-lived ephemeral credential from Gemini Live API
        upstream_response = await self._upstream_mint(self._settings, upstream_payload)
        parsed = _extract_ephemeral_secret(upstream_response, self._settings)

        # 6. Initialize session-scoped conversation context (Phase 4E)
        self._orchestrator.context_manager.initialize_session(
            session_id=parsed.session_id,
            organization_id=bundle.organization.id,
            business_id=bundle.business_id,
            industry=bundle.organization.industry,
            initial_language=bundle.languages.primary_language,
        )

        is_healthcare = bundle.organization.industry in {
            OrganizationIndustry.CLINIC,
            OrganizationIndustry.HOSPITAL,
        }
        allowed_tool_set = set(industry_agent.allowed_tools)
        is_salon = bundle.organization.industry == OrganizationIndustry.SALON
        salon_workflows_enabled = (
            is_salon
            and self._orchestrator.salon_service is not None
            and AgentToolName.GET_SALON_SERVICES in allowed_tool_set
        )
        salon_booking_enabled = (
            salon_workflows_enabled
            and AgentToolName.CHECK_SALON_AVAILABILITY in allowed_tool_set
            and AgentToolName.CREATE_SALON_APPOINTMENT in allowed_tool_set
        )
        return VoiceSessionCreateResponse(
            session_id=parsed.session_id,
            organization_id=bundle.organization.id,
            business_id=bundle.business_id,
            industry=bundle.organization.industry,
            access_mode=payload.access_mode,
            provider="gemini",
            model=model,
            voice=resolved_voice,
            webrtc_url=GEMINI_LIVE_WS_URL,
            webrtc_calls_url=GEMINI_LIVE_WS_URL,
            websocket_url=GEMINI_LIVE_WS_URL,
            data_channel_label="gemini-live",
            client_secret=parsed.secret,
            capabilities=VoiceSessionCapabilities(
                modalities=modalities,
                barge_in_enabled=True,
                raw_audio_storage_enabled=False,
                transcript_storage_enabled=False,
                appointment_booking_enabled=salon_booking_enabled,
                industry_workflows_enabled=salon_workflows_enabled,
            ),
            assistant_context=SafeVoiceAssistantContext(
                business_name=bundle.profile.display_name,
                assistant_name=bundle.assistant.assistant_name,
                greeting=bundle.assistant.greeting,
                primary_language=bundle.languages.primary_language,
                supported_languages=bundle.languages.supported_languages,
                personality=bundle.assistant.personality,
                response_style=bundle.assistant.response_style,
                assistant_enabled=bundle.assistant.enabled,
                administrative_only_guardrails=is_healthcare,
                audio_persistence_enabled=False,
                transcript_persistence_enabled=False,
            ),
        )

    async def execute_voice_tool(
        self,
        *,
        actor: Optional[AuthenticatedUser],
        client_ip: str,
        payload: VoiceToolExecutionRequest,
    ) -> VoiceToolExecutionResponse:
        """Authorize caller, validate tool parameters, and execute a Stage 4 agent tool."""
        auth_req = VoiceSessionCreateRequest(
            organization_id=payload.organization_id,
            business_id=payload.business_id,
            access_mode=payload.access_mode,
            public_access_token=payload.public_access_token,
        )
        bundle = await self._resolve_authorized_bundle(actor=actor, payload=auth_req)
        rate_key = (
            f"member:{actor.id}"
            if actor is not None
            else f"visitor:{client_ip}:{bundle.business_id}"
        )
        return await self._orchestrator.execute_realtime_tool(
            bundle=bundle,
            session_id=payload.session_id,
            call_id=payload.call_id,
            tool_name=payload.tool_name,
            arguments=payload.arguments,
            actor=actor,
            actor_user_id=actor.id if actor is not None else None,
            rate_limit_key=rate_key,
            max_requests_per_minute=self._settings.voice_session_rate_limit_per_minute * 3,
        )

    async def process_agent_turn(
        self,
        *,
        actor: Optional[AuthenticatedUser],
        client_ip: str,
        payload: AgentTurnRequest,
    ) -> AgentTurnResponse:
        """Execute a full controlled Stage 4 conversational turn (`POST /api/v1/agent/turns`)."""
        auth_req = VoiceSessionCreateRequest(
            organization_id=payload.organization_id,
            business_id=payload.business_id,
            access_mode=payload.access_mode,
            public_access_token=payload.public_access_token,
        )
        bundle = await self._resolve_authorized_bundle(actor=actor, payload=auth_req)
        rate_key = (
            f"member:{actor.id}"
            if actor is not None
            else f"visitor:{client_ip}:{bundle.business_id}"
        )
        return await self._orchestrator.process_turn(
            bundle=bundle,
            session_id=payload.session_id,
            user_input=payload.user_input,
            preferred_language=payload.preferred_language,
            actor=actor,
            actor_user_id=actor.id if actor is not None else None,
            rate_limit_key=rate_key,
        )

    async def get_session_context(
        self,
        *,
        actor: AuthenticatedUser,
        session_id: str,
        organization_id: UUID,
    ) -> SessionConversationContext:
        """Return session-scoped conversation context for an authorized organization member."""
        bundle = await self._onboarding_service.get_onboarding_bundle(
            actor=actor, organization_id=organization_id
        )
        return self._orchestrator.context_manager.get_or_create_context(
            session_id=session_id,
            organization_id=bundle.organization.id,
            business_id=bundle.business_id,
            industry=bundle.organization.industry,
            initial_language=bundle.languages.primary_language,
        )

    async def transcribe_audio(
        self,
        *,
        actor: Optional[AuthenticatedUser],
        client_ip: str,
        organization_id: UUID,
        business_id: Optional[UUID],
        access_mode: VoiceAccessMode,
        public_access_token: Optional[str],
        audio_bytes: bytes,
        mime_type: str,
        language_hint: Optional[str] = None,
    ) -> VoiceTranscribeResponse:
        """Transcribe uploaded customer audio using `gemini-3.5-transcribe`."""
        auth_req = VoiceSessionCreateRequest(
            organization_id=organization_id,
            business_id=business_id,
            access_mode=access_mode,
            public_access_token=public_access_token,
        )
        bundle = await self._resolve_authorized_bundle(actor=actor, payload=auth_req)
        rate_key = (
            f"member:{actor.id}"
            if actor is not None
            else f"visitor:{client_ip}:{bundle.business_id}"
        )
        self._rate_limiter.check_and_record(
            actor_key=rate_key,
            max_requests_per_window=self._settings.voice_session_rate_limit_per_minute * 3,
        )

        normalized_mime = (mime_type or "").split(";")[0].strip().lower()
        if normalized_mime not in ALLOWED_STT_MIME_TYPES:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail=f"Unsupported audio format '{mime_type}'.",
            )
        if not audio_bytes or len(audio_bytes) > MAX_STT_AUDIO_BYTES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Audio payload must be non-empty and at most 10 MB.",
            )

        domain_terms = [bundle.profile.display_name] + [
            svc.name for svc in getattr(bundle, "services", [])[:15] if getattr(svc, "name", None)
        ]
        try:
            transcript = await self._gemini_client.transcribe_audio(
                audio_bytes=audio_bytes,
                mime_type=normalized_mime,
                language_hint=language_hint or bundle.languages.primary_language.value,
                domain_terms=domain_terms,
                organization_id=bundle.organization.id,
            )
        except GeminiError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        return VoiceTranscribeResponse(
            transcript=transcript,
            language=language_hint or bundle.languages.primary_language.value,
            model=self._settings.gemini_stt_model,
        )

    async def synthesize_speech(
        self,
        *,
        actor: Optional[AuthenticatedUser],
        client_ip: str,
        payload: VoiceSynthesizeRequest,
    ) -> tuple[bytes, str, str]:
        """Synthesize receptionist speech using `gemini-3.8-flash-lite-tts`."""
        auth_req = VoiceSessionCreateRequest(
            organization_id=payload.organization_id,
            business_id=payload.business_id,
            access_mode=payload.access_mode,
            public_access_token=payload.public_access_token,
        )
        bundle = await self._resolve_authorized_bundle(actor=actor, payload=auth_req)
        rate_key = (
            f"member:{actor.id}"
            if actor is not None
            else f"visitor:{client_ip}:{bundle.business_id}"
        )
        self._rate_limiter.check_and_record(
            actor_key=rate_key,
            max_requests_per_window=self._settings.voice_session_rate_limit_per_minute * 3,
        )

        voice_name = (
            payload.voice_override.value.capitalize()
            if payload.voice_override is not None
            else self._settings.gemini_tts_voice
        )
        try:
            audio_bytes, mime_type = await self._gemini_client.synthesize_speech(
                text=payload.text,
                voice_name=voice_name,
                organization_id=bundle.organization.id,
            )
        except GeminiError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        return audio_bytes, mime_type, voice_name


def get_voice_session_service(
    settings: Settings = Depends(get_settings),
    onboarding_service: OnboardingService = Depends(get_onboarding_service),
    rate_limiter: RateLimiterProtocol = Depends(get_voice_rate_limiter),
    public_registry: PolicyRegistryProtocol = Depends(get_public_voice_policy_registry),
    orchestrator: AgentOrchestrator = Depends(get_agent_orchestrator),
    gemini_client: GeminiClientService = Depends(get_gemini_client_service),
) -> VoiceSessionService:
    """FastAPI dependency returning a configured VoiceSessionService."""
    return VoiceSessionService(
        settings=settings,
        onboarding_service=onboarding_service,
        rate_limiter=rate_limiter,
        public_registry=public_registry,
        orchestrator=orchestrator,
        gemini_client=gemini_client,
    )
