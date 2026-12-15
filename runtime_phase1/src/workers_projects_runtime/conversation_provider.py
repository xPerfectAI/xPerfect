from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import HTTPException, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .runtime_requirements import CLAUDE_CODE_EFFORT_LEVELS

from .provider_native_input import NativeInputResponse, native_input_state, submit_native_input

from .agent_builder_control import (
    graph_transfer_control,
    PRIVATE_MACHINE_STATE_RESPONSE_CONTRACT as _PRIVATE_MACHINE_STATE_RESPONSE_CONTRACT,
    private_machine_state_output_schema,
    messaging_delivery_control,
    normalized_messaging_delivery_control,
    normalized_graph_transfer_control,
    parse_conversation_output,
    ordered_conversation_output,
    public_conversation_prefix,
    _unique_json_object,
    NativeConversationParts,
    native_text_delivery_tool_name,
    native_text_envelope,
    native_text_envelope_open,
)
from .auth import GlassHiveAuthError, NativeOwnerUnavailableError, require_native_installed_owner
from .application_boundary import opaque_application_context
from .bootstrap import (
    _split_viventium_feeling_capsules,
    GLASSHIVE_PROVIDER_SESSION_MODE_ENV,
    GLASSHIVE_PROVIDER_SESSION_EPOCH_ENV,
    conversation_file_delivery_instructions,
)
from .mcp_tool_registry import connected_tool_expects_deferred_callback
from .grok_acp import validated_session_model
from .profile_runtime import (
    _LOCAL_MARKDOWN_CITATION,
    _codex_usage_from_output,
    _native_cli_status_env,
    _native_tools_disabled,
    _host_claude_conversation_auto_memory,
    _host_claude_read_only_supported,
    _host_codex_conversation_project_instructions,
    _host_codex_personality_policy_state,
    _host_plugin_denylist,
    _redact_text,
    _select_user_facing_agent_output,
)
from .service import NativeFilePublicationUnavailable, WorkersProjectsService
from .native_model_selection import (ModelConfigurationRequired, selected_grok_model, valid_model_id,
                                     native_grok_models, native_timing_enabled,
                                     native_timing_hash, native_timing_event)
from .store import Store

import math

import copy


from datetime import datetime, timedelta, timezone

from urllib.parse import unquote, urlsplit

from .agent_builder_control import (
    LC_TRANSFER_TO_PREFIX,
    graph_transfer_control,
    parse_graph_transfer_output,
)

from .openclaw_runtime import HostCapacityError, RuntimeErrorBase

from .profile_runtime import (
    _claude_host_auth_available,
    _host_codex_conversation_project_instructions,
    _host_native_web_access,
    _host_codex_personality_policy_state,
    _host_plugin_denylist,
    _redact_text,
)

from .run_evidence import markdown_body_lines
from .deliverables import NATIVE_MARKDOWN_LINK_OR_ESCAPE

from .store import (
    ProviderAdmissionConflictError,
    ProviderFamilyStoppedError,
    ProviderInvocationConflictError,
    Store,
    canonical_parallel_clean_room_bootstrap,
    is_parallel_clean_room_bootstrap,
)

from .upload_projection import (
    intersect_upload_records,
    merge_projected_upload_files,
    project_upload_files,
    project_inline_image_files,
    public_upload_ledger,
    trusted_selected_files,
)

logger = logging.getLogger(__name__)

LOGGER = logging.getLogger(__name__)

TERMINAL_RUN_STATES = {"completed", "failed", "cancelled", "interrupted"}
# The failure classes whose open cooldown already continues a turn on its armed fallback.
_PRESELECTABLE_ROUTE_FAILURES = frozenset({"provider_rate_limited", "provider_quota_exhausted"})
# "trial" computes and validates the fallback admission beside the unchanged primary admission and
# logs the outcome; "enforce" admits the turn on it.
_ADMISSION_ROUTE_MODE = "enforce"
TERMINAL_REQUEST_STATES = {"completed", "failed", "cancelled"}
SERIAL_FALLBACK_CLAIM_TIMEOUT_SEC = 120

PROVIDER_ADMISSION_ATTACH_TIMEOUT_SEC = 30

PROVIDER_RESPONSE_DEADLINE_FAILURE_CLASS = "provider_response_deadline_exceeded"

BOOTSTRAP_BUNDLE_MAX_ENCODED_BYTES = 128 * 1024

DEVELOPER_INSTRUCTION_TAIL_MAX_ENCODED_BYTES = 128 * 1024

TURN_CONTEXT_MAX_ENCODED_BYTES = 32 * 1024

VISIBLE_MESSAGE_CHAIN_MAX_ENCODED_BYTES = 32 * 1024

HTTP_REQUEST_HEAD_MAX_BYTES = 512 * 1024

BOOTSTRAP_SIGNATURE_MAX_AGE_SEC = 300

CONVERSATION_REPLAY_MAX_BYTES_DEFAULT = 192 * 1024

CONVERSATION_COMPACTION_MAX_BYTES = 32 * 1024

CONVERSATION_TOOL_RESULT_MAX_BYTES = 12 * 1024

CONVERSATION_RECENT_TURNS = 3

CONVERSATION_DEFAULT_CHARS_PER_TOKEN = 4.0

CONVERSATION_MIN_CHARS_PER_TOKEN = 1.0

CONVERSATION_MAX_CHARS_PER_TOKEN = 8.0

_GRAPH_CONTROL_UNSET = object()

# This typed capability is admitted only from the signed trusted-host bootstrap.

def _private_machine_state_response_contract(metadata: CompletionMetadata | None) -> dict[str, Any] | None:
    if metadata is None:
        return None
    capabilities = metadata.bootstrap_bundle.get("provider_capabilities")
    contract = capabilities.get("response_contract") if isinstance(capabilities, dict) else None
    return dict(contract) if isinstance(contract, dict) else None

CONVERSATION_COMPACTION_TRIGGER_RATIO = 0.70

OWNER_MAIN_CONTEXT_MAX_BYTES = 16 * 1024

OWNER_MAIN_TURN_TEXT_MAX_BYTES = 6 * 1024

WORKER_COMPUTE_OPERATION_IN_PROGRESS_DETAIL = (
    "Worker compute operation is in progress; retry shortly"
)

ACTIVITY_SUMMARIES = {
    "queued": "GlassHive queued the conversation turn.",
    "started": "The harness started working.",
    "reasoning-summary": "The harness updated its reasoning summary.",
    "plan": "The harness updated its plan.",
    "tool": "The harness used a tool.",
    "file": "The harness worked with a file.",
    "waiting": "The harness is waiting for capacity or a prerequisite.",
    "completed": "The harness completed the turn.",
    "failed": "The harness could not complete the turn.",
    "cancelled": "The harness turn was cancelled.",
    "fallback": "GlassHive switched to the configured fallback model before authoring began.",
    "context-recovery": "The harness restarted the turn with a fresh context.",
}
MODEL_CREATED_AT = int(time.time())
DEFAULT_BOOTSTRAP_SIGNATURE_MAX_AGE_SECONDS = 5 * 60
LEGACY_DELIVERY_IDEMPOTENCY_SUFFIX = ":delivery:v1:audio-eligible"


def _versioned_idempotency_key(base_key: str, *, audio_eligible: bool) -> str:
    digest = hashlib.sha256(base_key.encode()).hexdigest()[:32]
    mode = "audio-eligible" if audio_eligible else "standard"
    return f"viventium-request:v2:{digest}:{mode}"


def _normalized_tool_choice(raw_tool_choice: Any) -> Any:
    if raw_tool_choice is None or (
        isinstance(raw_tool_choice, str)
        and raw_tool_choice.strip().lower() == "auto"
    ):
        return "auto"
    if isinstance(raw_tool_choice, str):
        return raw_tool_choice.strip().lower()
    if isinstance(raw_tool_choice, dict):
        function = raw_tool_choice.get("function")
        return {
            "type": str(raw_tool_choice.get("type") or "").strip().lower(),
            "function": {
                "name": str(
                    function.get("name") if isinstance(function, dict) else ""
                ).strip()
            },
        }
    return str(raw_tool_choice)


def _graph_execution_digest(
    payload: ChatCompletionRequest,
    control: dict[str, Any],
    *,
    include_audio_eligibility: bool,
) -> str:
    model = GLASSHIVE_MODELS.get(str(payload.model or "").strip())
    reasoning_effort = str(
        payload.reasoning_effort or (model.recommended_effort if model else "")
    ).strip().lower()
    identity = {
        "messages": [message.model_dump(mode="json") for message in payload.messages],
        "model": str(payload.model or "").strip(),
        "reasoning_effort": reasoning_effort,
        "tool_choice": _normalized_tool_choice(payload.tool_choice),
        "transfer_tools": [tool["name"] for tool in control["tools"]],
    }
    if include_audio_eligibility:
        identity["audio_eligible"] = payload.metadata.audio_eligible
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:20]


def _provider_failure_http_status(run: dict[str, Any]) -> int:
    failure_class = str(run.get("failure_class") or "").strip()
    if failure_class == "host_capacity":
        return 503
    if failure_class == "provider_rate_limited":
        return 429
    if failure_class == "native_output_files_identity_unavailable":
        return 409
    return 502


def _public_host_capacity_fields(detail: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    capacity_class = str(detail.get("capacityClass") or "").strip()
    if capacity_class:
        result["capacityClass"] = capacity_class[:80]
    for field in ("available", "required", "shortage"):
        values = detail.get(field)
        if not isinstance(values, dict):
            continue
        safe = {key: value for key, value in values.items()
                if key in {"childProcesses", "threads", "memoryBytes", "diskBytes"}
                and type(value) in {int, float} and math.isfinite(value) and value >= 0}
        if safe:
            result[field] = safe
    return result


def _run_host_capacity_fields(run: dict[str, Any]) -> dict[str, Any]:
    if run.get("failure_class") != "host_capacity":
        return {}
    detail: dict[str, Any] = {"capacityClass": run.get("capacity_class")}
    for field in ("available", "required", "shortage"):
        try:
            detail[field] = json.loads(str(run.get(f"capacity_{field}_json") or "{}"))
        except (TypeError, ValueError):
            pass
    return _public_host_capacity_fields(detail)


# Typed failure classes that provider clients already recognize. They travel as the error code
# instead of being flattened into server_error, so a client never has to read failure prose.
_PUBLIC_FAILURE_CODES = frozenset({
    "native_mcp_unavailable",
    "native_input_declined",
    "native_input_expired",
    "native_input_cancelled",
    "native_turn_cancelled",
    "provider_auth_missing",
    "provider_unauthorized",
    "provider_access_denied",
    "provider_quota_exhausted",
    "provider_temporarily_unavailable",
    "provider_unavailable",
    "provider_response_failed",
    "provider_request_rejected",
    "native_output_files_identity_unavailable",
    "provider_progress_stalled",
    "host_capacity",
    "source_context_unavailable",
    "conversation_capability_grant_required",
    "conversation_session_authority_conflict",
    "authority_update_unconfirmed",
})


def _provider_failure_error(run: dict[str, Any]) -> tuple[str, str]:
    failure_class = str(run.get("failure_class") or "").strip()
    if failure_class == "provider_rate_limited":
        return "rate_limit_error", "rate_limit_exceeded"
    if failure_class == "missing_terminal_response":
        return "glasshive_runtime_error", "missing_terminal_response"
    if failure_class in _PUBLIC_FAILURE_CODES:
        return "glasshive_runtime_error", failure_class
    return "glasshive_runtime_error", "server_error"


def _provider_http_error_code(exc: HTTPException) -> str:
    """Return a stable public-safe class for a provider boundary rejection."""

    detail = str(exc.detail or "")
    classified = (
        ("input or authority changed", "request_authority_changed"),
        ("Main context advanced during provider admission", "main_context_advanced"),
        (
            "conversation session authority conflicts with an active turn",
            "conversation_session_authority_conflict",
        ),
        ("cancelled before native execution started", "request_cancelled"),
        ("Provider admission did not settle", "provider_admission_unsettled"),
        ("does not exist on the GlassHive host", "workspace_missing"),
        ("harness is not ready", "harness_not_ready"),
    )
    for marker, code in classified:
        if marker in detail:
            return code
    return f"http_{int(exc.status_code or 500)}"

@dataclass(frozen=True)
class HarnessModel:
    id: str
    display_name: str
    harness_profile: str
    native_model: str
    effort_choices: tuple[str, ...]
    recommended_effort: str
    context_window: int
    connection_id: str = ""

    def api_payload(self, *, readiness: dict[str, Any] | None = None) -> dict[str, Any]:
        # Preserve the established public ordering and append the native CLI
        # default choice so existing clients do not reinterpret index zero.
        effort_choices = [
            *[choice for choice in self.effort_choices if choice != "default"],
            *(["default"] if "default" in self.effort_choices else []),
        ]
        return {
            "id": self.id,
            "object": "model",
            "created": MODEL_CREATED_AT,
            "owned_by": "glasshive",
            "display_name": self.display_name,
            "harness_profile": self.harness_profile,
            "native_model": self.native_model,
            **({"connection_id": self.connection_id} if self.connection_id else {}),
            **({"service_tier_choices": ["default", "priority", "ultrafast"]}
               if self.id == "direct-openai:gpt-6.1-sol" else
               {"service_tier_choices": ["default", "priority"]}
               if self.id == "codex-cli:gpt-6.1-sol" else {}),
            "effort_choices": effort_choices,
            "recommended_effort": self.recommended_effort,
            "context_window": self.context_window,
            "native_history_admission_v1": {
                # Discovery uses the model/config budget owner at minimum calibration.
                # A smaller observed native session window remains authoritative at admission.
                "replay_budget_floor_bytes": _conversation_replay_budget_bytes(
                    self, observed_chars_per_token=CONVERSATION_MIN_CHARS_PER_TOKEN,
                ),
            },
            "readiness": dict(readiness) if readiness is not None else _harness_readiness(self.harness_profile),
            "capabilities": {
                "main_chat": True,
                "cortex_execution": True,
                "phase_b_followup": True,
                "activation_classifier": False,
                "voice_pipeline_llm": True,
                "native_realtime_voice": False,
                "realtime_voice": False,
                "automatic_fallback_target": False,
                "workspace_binding": True,
                "conversation_session": True,
                "native_tools": self.harness_profile not in DIRECT_PROFILES,
                "connected_tools": True,
                "execution_backend": "direct_api" if self.harness_profile in DIRECT_PROFILES else "native_harness",
                "activity_stream": True,
                "chat_completions": True,
                "responses_api": True,
                "messaging_delivery_disposition": True,
                "messaging_delivery_disposition_version": 1,
                # Grok validates its model-authored audio/graph header before early public text.
                "incremental_text": _native_event_profile(self.harness_profile) == "grok-build",
                "incremental_text_requires_audio_eligibility": _native_event_profile(self.harness_profile) == "grok-build",
            },
        }


@dataclass(frozen=True)
class ProviderAuthContext:
    tenant_id: str
    principal_id: str
    trust_identity_headers: bool = False
    allow_full_access: bool = False
    default_access: Literal["full", "workspace"] = "workspace"


@dataclass(frozen=True)
class DeferredFallbackStart:
    request_record: dict[str, Any]
    run: dict[str, Any]

@dataclass(frozen=True)
class DeferredContextRecoveryStart:
    request_record: dict[str, Any]
    run: dict[str, Any]

DIRECT_PROFILES = frozenset({"direct-openai", "direct-anthropic", "direct-xai"})


def _direct_core_archive_projection(payload, model):
    """Project one accepted typed archive, never infer ownership from user text."""
    metadata = payload.metadata
    if not (model.harness_profile in DIRECT_PROFILES and metadata
            and metadata.main_context_protocol == "main_context_v1"
            and metadata.main_context_owner == "core"
            and metadata.main_context_snapshot_sha256):
        return None
    text = str(getattr(metadata, "turn_context", "") or "")
    opening, closing = "<viventium_main_continuity_v1>", "</viventium_main_continuity_v1>"
    if text.count(opening) != 1 or text.count(closing) != 1:
        return None
    start, end = text.index(opening), text.index(closing) + len(closing)
    block = text[start:end]
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(block)
        archives = root.findall("semantic_compaction")
        if len(archives) != 1 or archives[0].attrib != {"version": "1"}:
            return None
        if not isinstance(json.loads(archives[0].text or ""), dict):
            return None
    except (ET.ParseError, ValueError):
        return None
    archive_open, archive_close = '<semantic_compaction version="1">', '</semantic_compaction>'
    if block.count(archive_open) != 1 or block.count(archive_close) != 1:
        return None
    raw = block[block.index(archive_open):block.index(archive_close) + len(archive_close)]
    return {"protocol": metadata.main_context_protocol, "owner": metadata.main_context_owner,
            "snapshot_sha256": metadata.main_context_snapshot_sha256, "archive": raw,
            "archive_sha256": hashlib.sha256(raw.encode()).hexdigest()}


def _core_state_block_data(metadata):
    if not metadata or not metadata.main_context_state_blocks:
        return []
    if (metadata.main_context_protocol != "main_context_v1" or metadata.main_context_owner != "core"
            or not metadata.main_context_snapshot_sha256 or not metadata.main_context_epoch):
        raise ValueError("Current-state data requires its complete trusted Core binding")
    source = metadata.turn_context.encode("utf-8")
    blocks = []
    for block in metadata.main_context_state_blocks:
        data = source[block.start_utf8:block.start_utf8 + block.length_utf8]
        if len(data) != block.length_utf8 or hashlib.sha256(data).hexdigest() != block.sha256:
            raise ValueError("Current-state data range does not match its accepted source")
        text = data.decode("utf-8")
        blocks.append({"kind": block.kind, "text": text, "sha256": block.sha256})
    return blocks


def _direct_core_state_projection(payload, model):
    if model.harness_profile not in DIRECT_PROFILES:
        return None
    blocks = _core_state_block_data(payload.metadata)
    if not blocks:
        return None
    metadata = payload.metadata
    return {"protocol": metadata.main_context_protocol, "owner": metadata.main_context_owner,
        "snapshot_sha256": metadata.main_context_snapshot_sha256,
        "context_epoch": metadata.main_context_epoch, "blocks": blocks}


def _native_event_profile(profile: str) -> str:
    # Direct translates official SDK events into the retained session vocabulary.
    # This changes only event decoding; account/model/runtime identity stays Direct.
    return "grok-build" if profile in DIRECT_PROFILES else profile


GLASSHIVE_MODELS: dict[str, HarnessModel] = {
    "codex-cli:gpt-6.1-sol": HarnessModel(
        id="codex-cli:gpt-6.1-sol", display_name="OpenAI / GPT-6.1 Sol", harness_profile="codex-cli",
        native_model="gpt-6.1-sol", effort_choices=("low", "medium", "high", "xhigh", "max"),
        recommended_effort="high", context_window=475_000,
    ),
    "grok-build:grok-4.7": HarnessModel(
        id="grok-build:grok-4.7", display_name="Grok / Grok 4.7", harness_profile="grok-build",
        native_model="grok-4.7", effort_choices=("default", "low", "medium", "high", "xhigh"),
        recommended_effort="high", context_window=500_000,
    ),
    "grok-build:grok-4.7-build-fast": HarnessModel(
        id="grok-build:grok-4.7-build-fast", display_name="Grok / Grok 4.7 Fast", harness_profile="grok-build",
        native_model="grok-4.7-build-fast", effort_choices=("default", "low", "medium", "high", "xhigh"),
        recommended_effort="high", context_window=500_000,
    ),
    "codex-cli:gpt-6-astra": HarnessModel(
        id="codex-cli:gpt-6-astra",
        display_name="Codex / GPT-6 Astra",
        harness_profile="codex-cli",
        native_model="gpt-6-astra",
        effort_choices=("low", "medium", "high", "xhigh", "max", "ultra"),
        recommended_effort="medium",
        context_window=272_000,
    ),
    "claude-code:claude-opus-5": HarnessModel(
        id="claude-code:claude-opus-5",
        display_name="Claude / Opus 5",
        harness_profile="claude-code",
        native_model="claude-opus-5",
        effort_choices=CLAUDE_CODE_EFFORT_LEVELS,
        recommended_effort="medium",
        context_window=1_000_000,
    ),
    "codex-cli:gpt-5.6-sol": HarnessModel(
        id="codex-cli:gpt-5.6-sol",
        display_name="Codex / GPT-5.6 Sol",
        harness_profile="codex-cli",
        native_model="gpt-5.6-sol",
        effort_choices=("low", "medium", "high", "xhigh", "max", "ultra"),
        recommended_effort="medium",
        context_window=272_000,
    ),
    "codex-cli:gpt-5.6-luna": HarnessModel(
        id="codex-cli:gpt-5.6-luna",
        display_name="Codex / GPT-5.6 Luna",
        harness_profile="codex-cli",
        native_model="gpt-5.6-luna",
        effort_choices=("low", "medium", "high", "xhigh", "max"),
        recommended_effort="medium",
        context_window=272_000,
    ),
    "codex-cli:gpt-5.6-terra": HarnessModel(
        id="codex-cli:gpt-5.6-terra",
        display_name="Codex / GPT-5.6 Terra",
        harness_profile="codex-cli",
        native_model="gpt-5.6-terra",
        effort_choices=("low", "medium", "high", "xhigh", "max", "ultra"),
        recommended_effort="medium",
        context_window=272_000,
    ),
    "claude-code:opus": HarnessModel(
        id="claude-code:opus",
        display_name="Claude / Opus",
        harness_profile="claude-code",
        native_model="opus",
        # Explicit CLI default preserves omission of --effort for configured host workers.
        effort_choices=CLAUDE_CODE_EFFORT_LEVELS,
        recommended_effort="max",
        context_window=200_000,
    ),
    # The fastest Claude model, for roles where first words matter (an Expert's speaking assistant).
    "claude-code:haiku": HarnessModel(
        id="claude-code:haiku",
        display_name="Claude / Haiku",
        harness_profile="claude-code",
        native_model="haiku",
        effort_choices=CLAUDE_CODE_EFFORT_LEVELS,
        recommended_effort="low",
        context_window=200_000,
    ),
    # Claude's middle model, measured for the same role: between Haiku's speed and Opus's judgment.
    "claude-code:sonnet": HarnessModel(
        id="claude-code:sonnet",
        display_name="Claude / Sonnet",
        harness_profile="claude-code",
        native_model="sonnet",
        effort_choices=CLAUDE_CODE_EFFORT_LEVELS,
        recommended_effort="low",
        context_window=200_000,
    ),
    # Codex's fastest everyday model, for the same role (its Luna models answered more slowly).
    "codex-cli:gpt-6.2-sol": HarnessModel(
        id="codex-cli:gpt-6.2-sol",
        display_name="Codex / GPT-6.2 Sol",
        harness_profile="codex-cli",
        native_model="gpt-6.2-sol",
        effort_choices=("low", "medium", "high", "xhigh", "max", "ultra"),
        recommended_effort="low",
        context_window=475_000,
    ),
    "codex-cli:native-default": HarnessModel(
        id="codex-cli:native-default",
        display_name="Codex / Native default",
        harness_profile="codex-cli",
        # An empty model deliberately omits -m and leaves model selection to Codex.
        # This is a conservative GlassHive admission ceiling, not a claim about
        # the unknown native account's actual model context window.
        native_model="",
        effort_choices=("low", "medium", "high", "xhigh", "max", "ultra"),
        recommended_effort="medium",
        context_window=32_768,
    ),
    "codex-cli:gpt-6-sol": HarnessModel(
        id="codex-cli:gpt-6-sol",
        display_name="Codex / GPT-6 Sol",
        harness_profile="codex-cli",
        native_model="gpt-6-sol",
        effort_choices=("low", "medium", "high", "xhigh", "max"),
        recommended_effort="medium",
        context_window=1_050_000,
    ),
    "codex-cli:gpt-6-luna": HarnessModel(
        id="codex-cli:gpt-6-luna",
        display_name="Codex / GPT-6 Luna",
        harness_profile="codex-cli",
        native_model="gpt-6-luna",
        effort_choices=("low", "medium", "high", "xhigh", "max"),
        recommended_effort="medium",
        context_window=1_050_000,
    ),
    "claude-code:claude-opus-5-5": HarnessModel(
        id="claude-code:claude-opus-5-5",
        display_name="Claude / Opus 5.5",
        harness_profile="claude-code",
        native_model="claude-opus-5-5",
        effort_choices=CLAUDE_CODE_EFFORT_LEVELS,
        recommended_effort="high",
        context_window=1_000_000,
    ),
    "codex-cli:gpt-5.4": HarnessModel(
        id="codex-cli:gpt-5.4",
        display_name="Codex / GPT-5.4",
        harness_profile="codex-cli",
        native_model="gpt-5.4",
        effort_choices=("low", "medium", "high", "xhigh"),
        recommended_effort="medium",
        context_window=1_050_000,
    ),
    "direct-openai:gpt-6.1-sol": HarnessModel(
        id="direct-openai:gpt-6.1-sol", display_name="Direct / OpenAI / GPT-6.1 Sol",
        harness_profile="direct-openai", native_model="gpt-6.1-sol",
        effort_choices=("default", "low", "medium", "high", "xhigh", "max"), recommended_effort="high", context_window=1_050_000),
    "direct-anthropic:claude-opus-5-5": HarnessModel(
        id="direct-anthropic:claude-opus-5-5", display_name="Direct / Anthropic / Opus 5.5",
        harness_profile="direct-anthropic", native_model="claude-opus-5-5",
        effort_choices=("default", "low", "medium", "high", "max"), recommended_effort="high", context_window=1_000_000),
    "direct-xai:grok-4.7": HarnessModel(
        id="direct-xai:grok-4.7", display_name="Direct / xAI / Grok 4.7",
        harness_profile="direct-xai", native_model="grok-4.7",
        effort_choices=("default", "low", "medium", "high", "xhigh"), recommended_effort="high", context_window=500_000),

}


def _configured_grok_conversation_model(native_model: str | None = None) -> HarnessModel | None:
    """Expose only the exact Grok model configured for this native runtime."""
    native_model = os.environ.get("WPR_MODEL_GROK_BUILD", "") if native_model is None else native_model
    if not valid_model_id(native_model):
        return None
    known_model = GLASSHIVE_MODELS.get(f"grok-build:{native_model}")
    if known_model is not None:
        return known_model
    return HarnessModel(
        id=f"grok-build:{native_model}", display_name=f"Grok Build / {native_model}",
        harness_profile="grok-build", native_model=native_model,
        # Grok exposes its effort options through native ACP at session start.
        # Omission preserves that native selection without guessing the list.
        effort_choices=("default",), recommended_effort="default", context_window=32_768,
    )


def _configured_binary(profile: str) -> str:
    env_name, fallback = {
        "codex-cli": ("WPR_CODEX_BIN", "codex"),
        "claude-code": ("WPR_CLAUDE_CODE_BIN", "claude"),
        "grok-build": ("WPR_GROK_BIN", "grok"),
    }.get(profile, ("", ""))
    configured = str(os.environ.get(env_name) or fallback).strip()
    if not configured:
        return ""
    path = Path(configured).expanduser()
    if path.is_absolute():
        return str(path) if path.is_file() and os.access(path, os.X_OK) else ""
    return str(shutil.which(configured) or "")


def _harness_auth_configured(profile: str) -> bool:
    native_login = os.environ.get("VIVENTIUM_NATIVE_FIRST_ADMIN_STATE") is not None
    if profile == "codex-cli":
        api_key = str(os.environ.get("OPENAI_API_KEY") or "").strip()
        if not native_login and api_key and api_key != "user_provided" and "${" not in api_key:
            return True
        command = [_configured_binary(profile), "login", "status"]
        if native_login:
            command.extend(["-c", 'cli_auth_credentials_store="file"'])
    elif profile == "claude-code":
        oauth_token = str(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
        if not native_login and oauth_token and oauth_token != "user_provided" and "${" not in oauth_token:
            return True
        command = [_configured_binary(profile), "auth", "status"]
    elif profile == "grok-build":
        from .grok_auth import verify
        binary = _configured_binary(profile)
        if not binary:
            return False
        environment = dict(_native_cli_status_env() if native_login else os.environ)
        environment["GROK_DISABLE_AUTOUPDATER"] = "1"
        return verify(binary, environment=environment)
    else:
        return False
    if not command[0]:
        return False
    try:
        completed = subprocess.run(
            command,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            **({"env": _native_cli_status_env()} if native_login else {}),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _harness_readiness(profile: str) -> dict[str, Any]:
    if profile in DIRECT_PROFILES:
        import importlib.util
        from .direct_runtime import DIRECT_PROVIDERS
        installed = importlib.util.find_spec("pydantic_ai") is not None
        key = str((os.environ.get("WPR_OPENAI_API_KEY") if profile == "direct-openai" else "")
                  or os.environ.get(DIRECT_PROVIDERS[profile]["key"]) or "").strip()
        ready = installed and bool(key) and key != "user_provided" and "${" not in key
        return {"status": "ready_to_try" if ready else "authentication_required" if installed else "unavailable",
                "detail": "Direct API connection is configured; model access is checked on request." if ready else "Connect this provider's API key. CLI subscription sign-in is separate.",
                "binary_available": installed, "auth_configured": bool(key)}
    binary_ready = bool(_configured_binary(profile))
    auth_ready = _harness_auth_configured(profile)
    if binary_ready and auth_ready:
        status = "ready"
        detail = "Harness binary and local authentication are available."
    elif not binary_ready:
        status = "unavailable"
        detail = "Harness binary is not available on the GlassHive host."
    else:
        status = "authentication_required"
        detail = "Harness sign-in is required on the GlassHive host."
    return {
        "status": status,
        "binary_available": binary_ready,
        "authentication": "configured" if auth_ready else "required",
        "detail": detail,
    }


class WorkspaceBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["default", "life", "custom"] = "default"
    path: str | None = None

    @model_validator(mode="after")
    def validate_custom_path(self):
        if self.mode == "custom" and not str(self.path or "").strip():
            raise ValueError("A custom GlassHive workspace requires a server-side path")
        return self


class GlassHiveOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace: WorkspaceBinding = Field(default_factory=WorkspaceBinding)
    access: Literal["full", "workspace", "read_only"] = "workspace"


def _require_native_access_support(
    access: str, model: HarnessModel, execution_mode: str = "host", *,
    native_tools_disabled: bool = False,
) -> None:
    # Admission and command construction use the same native capability ceiling,
    # including serial fallback. Unsupported harnesses never gain write authority.
    if access != "read_only":
        return
    supported = execution_mode == "host" and (
        model.harness_profile == "codex-cli" or (
            (model.harness_profile == "grok-build" or model.harness_profile in DIRECT_PROFILES) and native_tools_disabled
        ) or (
            model.harness_profile == "claude-code" and _host_claude_read_only_supported()
        )
    )
    if not supported:
        raise HTTPException(status_code=400, detail={
            "code": "unsupported_access_mode",
            "message": "The selected harness does not support native read-only access",
        })


class SupersededAcceptedSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=160)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class NativePredecessorSupersession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    previous_response_message_id: str = Field(min_length=1, max_length=160)
    logical_turn_id: str = Field(min_length=1, max_length=160)
    previous_revision: int = Field(ge=1)
    revision: int = Field(ge=2)
    disposition: Literal["partial_removed"]
    accepted_sources: list[SupersededAcceptedSource] = Field(min_length=1, max_length=512)
    # Core proves every skipped revision was cancelled before native admission.
    unadmitted_revisions: list[int] = Field(default_factory=list, max_length=8)


class MainContextStateBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["active_work"]
    start_utf8: int = Field(ge=0, strict=True)
    length_utf8: int = Field(gt=0, le=128 * 1024, strict=True)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def _conversation_worker_name(agent_id: str, started_at: str = "") -> str:
    """Readable private session label; routing stays on the existing conversation identity."""
    try:
        started = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        started = datetime.now(UTC)
    label = f"Chat · {started.astimezone(UTC).strftime('%d %b %Y, %H:%M:%S UTC')}"
    identity = " ".join(str(agent_id or "").split())
    return (f"{label} · {identity}" if identity else label)[:120]


class CompletionMetadata(BaseModel):
    model_config = ConfigDict(extra="allow")

    owner_id: str = ""
    conversation_id: str = ""
    agent_id: str = ""
    message_id: str = ""
    stream_id: str = ""
    surface: str = "web"
    input_mode: str = "text"
    audio_eligible: bool = False
    idempotency_key: str = ""
    native_invocation_id: str = Field(default="", max_length=160)
    native_body_sha256: str = Field(default="", pattern=r"^[a-f0-9]{64}$|^$")
    provider_session_mode: Literal["persistent", "stateless"] = "persistent"
    glasshive_options: GlassHiveOptions = Field(default_factory=GlassHiveOptions)
    bootstrap_bundle: dict[str, Any] = Field(default_factory=dict)
    bootstrap_bundle_b64: str = ""
    allowed_ai_origin_scope: dict[str, Any] = Field(default_factory=dict)
    developer_instruction_tail: str = ""


    tenant_id: str = "local"

    stable_authority_sha256: str = Field(default="", pattern=r"^[a-f0-9]{64}$|^$")

    main_context_protocol: Literal["", "main_context_v1"] = ""

    main_context_owner: Literal["", "core", "provider_legacy"] = ""

    main_context_snapshot_sha256: str = Field(default="", pattern=r"^[a-f0-9]{64}$|^$")

    main_context_epoch: str = Field(default="", pattern=r"^[a-f0-9]{64}$|^$")
    main_context_state_blocks: list[MainContextStateBlock] = Field(default_factory=list, max_length=1)

    continuity_domain_id: str = Field(default="", pattern=r"^[a-f0-9]{64}$|^$")

    continuity_agent_id: str = ""

    logical_turn_id: str = Field(default="", max_length=160)

    logical_turn_revision: int = Field(default=1, ge=1)

    visible_message_chain: list[dict[str, Any]] = Field(default_factory=list)

    native_predecessor_supersession: NativePredecessorSupersession | None = None

    actor_kind: Literal["external_user", "system", "assistant", "tool", "worker"] = "external_user"

    origin: Literal["interactive", "scheduler", "worker", "system", "callback"] = "interactive"

    memory_eligible: bool = True

    turn_context: str = ""

    fallback_model: str = ""

    fallback_reasoning_effort: str = ""

    response_timeout_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    # Start of the logical revision this request answers. A successor that waited for its
    # predecessor's release keeps the deadline of when it began, not of when it was dispatched.
    response_started_at: str = Field(default="", max_length=64)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: Any = ""


class NativeInterjectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    stream_id: str = Field(min_length=1, max_length=512)
    message_id: str = Field(min_length=1, max_length=512)
    body_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    delivery_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    text: str = Field(min_length=1, max_length=65536)
    text_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def exact_text_digest(self):
        if not hmac.compare_digest(hashlib.sha256(self.text.encode("utf-8")).hexdigest(), self.text_sha256):
            raise ValueError("Native interjection text digest does not match")
        return self


class ChatStreamOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_usage: bool = False


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    stream_options: ChatStreamOptions | None = None
    # OpenAI's optional end-user identifier is accepted for wire compatibility,
    # but never treated as an authenticated GlassHive principal.
    user: str | None = None
    metadata: CompletionMetadata | None = None
    reasoning_effort: str | None = None
    # Agent Builder graph routing is supported only for structurally declared,
    # zero-input transfer functions; ordinary arbitrary tool execution remains
    # the host application's responsibility.
    tools: list[dict[str, Any]] | None = Field(default=None, max_length=128)
    tool_choice: Any = None
    # Standard Chat Completions tuning fields that harness-native models cannot honor are accepted
    # and intentionally ignored for wire portability. response_format remains forbidden; the
    # tool fields above are narrowed by graph_transfer_control to safe Agent Builder transfers.
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    max_tokens: int | None = Field(default=None, gt=0)
    parallel_tool_calls: bool | None = Field(default=None, strict=True)
    max_completion_tokens: int | None = Field(default=None, gt=0)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    seed: int | None = None
    stop: str | list[str] | None = None
    store: bool | None = None
    service_tier: str | None = None

    @model_validator(mode="after")
    def validate_stream_options(self):
        if self.stream_options is not None and not self.stream:
            raise ValueError("stream_options is only supported when stream is true")
        return self


class ResponsesReasoning(BaseModel):
    model_config = ConfigDict(extra="forbid")

    effort: str | None = None


class ResponsesConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=256)


class ResponsesRequest(BaseModel):
    """Portable text/message subset of the OpenAI Responses create contract."""

    model_config = ConfigDict(extra="forbid")

    model: str
    input: str | list[dict[str, Any]]
    instructions: str | None = None
    stream: bool = False
    reasoning: ResponsesReasoning | None = None
    previous_response_id: str | None = None
    conversation: str | ResponsesConversation | None = None
    metadata: dict[str, str] | None = None
    max_output_tokens: int | None = Field(default=None, gt=0)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    store: bool = False
    background: bool = False
    service_tier: str | None = None

    @model_validator(mode="after")
    def validate_supported_shape(self):
        if isinstance(self.input, list) and not self.input:
            raise ValueError("Responses input must not be empty")
        if self.previous_response_id and self.conversation is not None:
            raise ValueError("previous_response_id and conversation cannot be used together")
        if self.background:
            raise ValueError("Background Responses are not supported by this endpoint")
        return self


_PRIVATE_CITATION_REF_PATTERN = r"turn\d+[A-Za-z_][A-Za-z0-9_-]*?\d+"

_PRIVATE_CITATION_ANCHOR_PATTERN = (
    rf"(?:\\u[eE]202|\ue202)(?:{_PRIVATE_CITATION_REF_PATTERN})"
)

_PRIVATE_CITATION_RUN_RE = re.compile(rf"(?:{_PRIVATE_CITATION_ANCHOR_PATTERN})+")

_PRIVATE_CITATION_ANCHOR_RE = re.compile(
    rf"(?:\\u[eE]202|\ue202)({_PRIVATE_CITATION_REF_PATTERN})"
)

_PRIVATE_CITATION_WRAPPER_RE = re.compile(r"(?:\\u[eE]20[0-4]|[\ue200-\ue204])")

def _citation_source_map(sources: Iterable[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    mapped: dict[str, tuple[str, str]] = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        ref_id = str(source.get("ref_id") or "").strip()
        url = str(source.get("url") or "").strip()
        try:
            parsed_url = urlsplit(url)
        except ValueError:
            continue
        if (
            not re.fullmatch(_PRIVATE_CITATION_REF_PATTERN, ref_id)
            or parsed_url.scheme not in {"http", "https"}
            or not parsed_url.netloc
        ):
            continue
        if any(character.isspace() or ord(character) < 32 for character in url):
            continue
        raw_title = str(source.get("title") or parsed_url.netloc)
        title = " ".join(raw_title.split())
        mapped[ref_id] = (title[:300] or parsed_url.netloc, url)
    return mapped

def _truncate_invalid_control_fragments(value: str) -> str:
    """Keep valid prose before a terminal-control fragment and discard the unsafe suffix."""

    safe_lines: list[str] = []
    for line in re.split(r"(\r\n|\r|\n)", str(value or "")):
        if line in {"\r\n", "\r", "\n"}:
            safe_lines.append(line)
            continue
        invalid_at = next(
            (
                index
                for index, character in enumerate(line)
                if (ord(character) < 32 and character != "\t")
                or 127 <= ord(character) <= 159
            ),
            -1,
        )
        safe_lines.append(line[:invalid_at] if invalid_at >= 0 else line)
    return "".join(safe_lines)

def _sanitize_user_visible_text(
    value: str,
    citation_sources: Iterable[dict[str, Any]] = (),
) -> str:
    """Render native provenance when available and remove provider-private artifacts."""

    text = _truncate_invalid_control_fragments(value)
    sources = _citation_source_map(citation_sources)

    def render_citation_run(match: re.Match[str]) -> str:
        links: list[str] = []
        seen_urls: set[str] = set()
        for anchor in _PRIVATE_CITATION_ANCHOR_RE.finditer(match.group(0)):
            source = sources.get(anchor.group(1))
            if not source or source[1] in seen_urls:
                continue
            seen_urls.add(source[1])
            title = source[0].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
            url = source[1].replace("\\", "%5C").replace(")", "%29")
            links.append(f"[{title}]({url})")
        return " ".join(links)

    text = _PRIVATE_CITATION_RUN_RE.sub(render_citation_run, text)
    text = _PRIVATE_CITATION_WRAPPER_RE.sub("", text)
    return text

def _sanitize_provider_output(
    value: str,
    citation_sources: Iterable[dict[str, Any]] = (),
) -> str:
    """Sanitize plain completions and structured Agent Builder envelopes alike."""

    raw = str(value or "")
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique_json_object)
    except (ValueError, TypeError):
        return _sanitize_user_visible_text(raw, citation_sources).strip()
    if not isinstance(parsed, dict) or not isinstance(parsed.get("content"), str):
        return _sanitize_user_visible_text(raw, citation_sources).strip()
    parsed["content"] = _sanitize_user_visible_text(
        parsed["content"], citation_sources
    ).strip()
    return json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)


def _redact_provider_output(value: str, citation_sources: Iterable[dict[str, Any]] = ()) -> str:
    """Project decoded public strings identically for live text, final text and ranges."""
    raw = str(value or "")
    try:
        payload = json.loads(raw, object_pairs_hook=_unique_json_object)
    except (ValueError, TypeError):
        return _redact_text(_sanitize_user_visible_text(raw, citation_sources))
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
        return _redact_text(_sanitize_user_visible_text(raw, citation_sources))
    payload["content"] = _redact_text(_sanitize_user_visible_text(payload["content"], citation_sources))
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class StreamingRedactor:
    """Redact bounded stream segments while retaining sensitive split-token prefixes."""

    def __init__(self, overlap: int = 64, max_buffer: int = 64 * 1024) -> None:
        self.overlap = max(0, int(overlap))
        self.max_buffer = max(self.overlap, int(max_buffer))
        self._buffer = ""
        self._drop_remaining = False

    def feed(self, value: str, *, word_boundary: bool = False) -> str:
        if self._drop_remaining:
            return ""
        self._buffer += str(value or "")
        self._buffer = _LOCAL_MARKDOWN_CITATION.sub(r"\1", self._buffer)
        if len(self._buffer) > self.max_buffer and not re.search(r"\s", self._buffer):
            self._buffer = ""
            self._drop_remaining = True
            return "[REDACTED_OVERSIZED_STREAM_SEGMENT]"

        # A PEM block is the one unbounded multi-line redaction form. Replace complete
        # blocks before choosing a streaming boundary, and retain an unmatched opener
        # regardless of the ordinary overlap window.
        self._buffer = re.sub(
            r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----[\s\S]*?"
            r"-----END (?:[A-Z ]+ )?PRIVATE KEY-----",
            "[REDACTED_PRIVATE_KEY]",
            self._buffer,
            flags=re.IGNORECASE,
        )
        last_newline = self._buffer.rfind("\n")
        if last_newline >= 0:
            complete_lines = self._buffer[: last_newline + 1]
            if not re.search(
                r"(?i)(?:-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----|data:image/)",
                complete_lines,
            ):
                self._buffer = _redact_text(complete_lines) + self._buffer[last_newline + 1 :]
        stable_limit = max(0, len(self._buffer) - self.overlap)
        sensitive_tail = re.search(
            r"(?i)(?:/Users/|/(?:home|root|Volumes|private/var)/|~/|bearer(?:\s+)?|(?:api[_-]?key|token|secret|password|passwd|pwd)\s*[:=]?\s*|sk-|ghp_|xoxb-|eyJ|-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----|data:image/)[^\n]*$",
            self._buffer,
        )
        multiline_opener = re.search(
            r"(?i)(?:-----BEGIN\b|data:image/)",
            self._buffer,
        )
        # A link label can contain spaces. Do not release it before its target
        # decides whether the existing local-citation redaction keeps only the label.
        markdown_opener = re.search(r"\[[^\]\n]*$|\[[^\]\n]*\](?:\([^\)\n]*$)?$", self._buffer)
        hold_start = min(
            (
                match.start()
                for match in (sensitive_tail, multiline_opener, markdown_opener)
                if match is not None
            ),
            default=None,
        )
        if hold_start is not None and len(self._buffer) > self.max_buffer:
            safe_prefix = _redact_text(self._buffer[:hold_start])
            self._buffer = ""
            self._drop_remaining = True
            return safe_prefix + "[REDACTED_OVERSIZED_STREAM_SEGMENT]"
        if sensitive_tail is not None:
            stable_limit = min(stable_limit, sensitive_tail.start())
        if multiline_opener is not None:
            stable_limit = min(stable_limit, multiline_opener.start())
        if markdown_opener is not None:
            stable_limit = min(stable_limit, markdown_opener.start())
        if stable_limit <= 0:
            return ""

        boundary = stable_limit if self.overlap == 0 and word_boundary else max(
            (match.end() for match in re.finditer(r"\s+", self._buffer[:stable_limit])), default=0,
        )
        if boundary <= 0:
            return ""
        stable = self._buffer[:boundary]
        self._buffer = self._buffer[boundary:]
        visible = _redact_text(stable)
        if len(self._buffer) > self.max_buffer and not re.search(r"\s", self._buffer):
            self._buffer = ""
            visible += "[REDACTED_OVERSIZED_STREAM_SEGMENT]"
        return visible

    def flush(self) -> str:
        if self._drop_remaining:
            self._drop_remaining = False
            self._buffer = ""
            return ""
        result = _redact_text(self._buffer)
        self._buffer = ""
        return result


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "")
        if item_type in {"text", "input_text", "output_text"}:
            parts.append(str(item.get("text") or item.get("input_text") or ""))
        elif item_type in {"image_url", "input_image", "file", "input_file"}:
            label = str(item.get("name") or item.get("filename") or item_type)
            parts.append(f"[Attached {label}]")
    return "\n".join(part for part in parts if part)


def _visible_authored_text(content: Any) -> str:
    """Align the Core authored-text chain without inventing attachment text.

    The full content fingerprint separately binds every media block. Prompt rendering continues
    to use _message_text and its attachment context.
    """
    if not isinstance(content, list):
        return _message_text(content)
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict) and item.get("type") in {"text", "input_text", "output_text"}:
            value = next((item[key] for key in ("text", "input_text", "output_text")
                          if item.get(key) is not None), "")
            parts.append(str(value))
    return "\n".join(part for part in parts if part)


def _system_snapshot(messages: Iterable[ChatMessage]) -> str:
    instruction_parts: list[str] = []
    seen: set[str] = set()
    for message in messages:
        role = str(message.role or "").strip().lower()
        if role not in {"system", "developer"}:
            continue
        text = _message_text(message.content).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        instruction_parts.append(text)
    return "\n\n".join(instruction_parts)


def _bootstrap_developer_instructions(
    bundle: dict[str, Any], harness_profile: str
) -> str:
    """Select signed host instructions for the active native harness.

    Conversation workers run in the user's exact workspace, so GlassHive deliberately does not
    write transient ``AGENTS.md``/``CLAUDE.md``/``CODEX.md`` files there.  Signed bootstrap
    instructions still need to reach the harness as developer authority; otherwise the MCP config
    can be present while the model never learns the broker's discovery and recovery contract.
    """

    profile_key = {"codex-cli": "codex_md", "claude-code": "claude_md",
                   "grok-build": "grok_md"}.get(harness_profile, "agents_md")
    profile_instructions = str(bundle.get(profile_key) or "").strip()
    if profile_instructions:
        return profile_instructions
    return str(bundle.get("agents_md") or "").strip()


def _conversation_file_delivery_instructions(
    bundle: dict[str, Any], origin_scope: Any, delivery_roots: dict[str, str] | None = None,
) -> str:
    capabilities = bundle.get("provider_capabilities")
    if isinstance(capabilities, dict) and capabilities.get("native_tools") is False:
        return ""
    # Match the existing conversation execution-mode decision. A selected personal
    # account can run in Docker; the host publisher's managed TMP contract cannot.
    selected_account = bundle.get("provider_account")
    if (
        isinstance(selected_account, dict)
        and selected_account.get("account_id")
        and isinstance(origin_scope, dict)
        and str(origin_scope.get("execution_mode") or "").strip().lower() == "docker"
    ):
        return ""
    return conversation_file_delivery_instructions(delivery_roots)


def _selected_foreground_account_id(bundle: dict[str, Any], origin_scope: Any, model: HarnessModel) -> str:
    """The one provider account a turn on this model selects, or "" for none; conflicting ones are refused."""
    origin_connection = (
        str(origin_scope.get("connection_id") or "").strip()
        if isinstance(origin_scope, dict) else ""
    )
    existing = bundle.get("provider_account")
    explicit_account = (
        str(existing.get("account_id") or "").strip()
        if isinstance(existing, dict) else ""
    )
    configured_connection = str(bundle.get("connection_id") or "").strip()
    selected_ids = {value for value in (origin_connection, explicit_account, configured_connection, model.connection_id) if value}
    if len(selected_ids) > 1:
        raise HTTPException(
            status_code=409,
            detail="Selected foreground provider account conflicts with the route",
        )
    return selected_ids.pop() if selected_ids else ""


def _merge_developer_instructions(*parts: str) -> str:
    merged: list[str] = []
    seen: set[str] = set()
    for part in parts:
        text = str(part or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        merged.append(text)
    return "\n\n".join(merged)


def _pin_developer_instruction_tail(snapshot: str, tail: str) -> str:
    exact_snapshot = str(snapshot or "").strip()
    exact_tail = str(tail or "").strip()
    if not exact_tail:
        return exact_snapshot
    if exact_tail not in exact_snapshot:
        raise HTTPException(
            status_code=400,
            detail="Declared developer instruction tail is absent from authority messages",
        )
    without_tail = "\n\n".join(
        part.strip() for part in exact_snapshot.split(exact_tail) if part.strip()
    )
    return _merge_developer_instructions(without_tail, exact_tail)


def _developer_instruction_snapshot(
    payload: ChatCompletionRequest, *following_structural_parts: str
) -> str:
    application_snapshot = _system_snapshot(payload.messages)
    tail = str(payload.metadata.developer_instruction_tail or "").strip()
    application_snapshot = _pin_developer_instruction_tail(application_snapshot, tail)
    if not application_snapshot:
        return _merge_developer_instructions(*following_structural_parts)
    combined = _merge_developer_instructions(
        application_snapshot, *following_structural_parts
    )
    return _pin_developer_instruction_tail(combined, tail)


def _exact_viventium_feeling_capsules(authority: str) -> list[str]:
    capsules: list[str] = []
    cursor = 0
    start_marker = "<viventium_feeling_state"
    end_marker = "</viventium_feeling_state>"
    while True:
        start = authority.find(start_marker, cursor)
        if start < 0:
            return capsules
        open_end = authority.find(">", start + len(start_marker))
        end = authority.find(end_marker, open_end + 1)
        if open_end < 0 or end < 0:
            raise HTTPException(
                status_code=400,
                detail="Malformed Viventium Feeling authority block",
            )
        end += len(end_marker)
        capsules.append(authority[start:end])
        cursor = end

def _stable_authority_sha256(payload: ChatCompletionRequest) -> str:
    metadata = payload.metadata
    declared = str(metadata.stable_authority_sha256 or "").strip() if metadata else ""
    # Only the authenticated Core protocol owns an externally declared stable digest.
    # Other lanes derive it from their exact authority minus the declared dynamic tail.
    if declared and metadata.main_context_protocol == "main_context_v1":
        return declared
    snapshot = _developer_instruction_snapshot(payload)
    dynamic_tail = (
        str(metadata.developer_instruction_tail or "").strip() if metadata else ""
    )
    if dynamic_tail and snapshot.endswith(dynamic_tail):
        snapshot = snapshot[: -len(dynamic_tail)].rstrip()
    return hashlib.sha256(snapshot.encode("utf-8")).hexdigest()

def _caller_history_count(payload: ChatCompletionRequest) -> int:
    """Do not charge an owner-composed transient reference to caller chat history."""
    selection = payload.metadata.bootstrap_bundle.get("library_selection") if payload.metadata else None
    if not isinstance(selection, dict) or not selection.get("reference_message"):
        return len(payload.messages)
    from .library_context_metadata import canonical_library_selection
    reference = canonical_library_selection(selection)["reference_message"]
    message = payload.messages[-1]
    if (message.role != "tool" or not isinstance(message.content, str)
            or hashlib.sha256(message.content.encode("utf-8")).hexdigest() != reference["sha256"]
            or not any(item.get("id") == reference["id"] and item.get("sha256") == reference["sha256"]
                       and item.get("role") == "tool" and item.get("accepted_source") is True
                       for item in payload.metadata.visible_message_chain)):
        raise HTTPException(status_code=409, detail="Selected Library reference identity changed")
    return len(payload.messages) - 1


def _history_instruction(messages: Iterable[ChatMessage], *, start_at: int = 0) -> str:
    all_messages = list(messages)
    selected = [
        message
        for index, message in enumerate(all_messages)
        if index >= max(0, start_at)
        and str(message.role or "").strip().lower() not in {"system", "developer"}
    ]
    if not selected:
        return "Continue the current conversation naturally."
    lines = [
        "Continue this conversation naturally.",
        "Ask a concise clarifying question when the user's desired outcome genuinely cannot be inferred.",
        "Before any destructive, irreversible, externally consequential, or permission-expanding action, verify that it is explicitly within the user's request and pause for approval when it is not.",
    ]
    lines.append("Visible conversation context:")
    for message in selected:
        role = str(message.role or "user").strip().lower()
        text = _message_text(message.content).strip()
        if text:
            lines.append(f"[{role}]\n{text}")
    return "\n\n".join(lines).strip()


def _clip_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = str(text or "").encode("utf-8")
    if len(encoded) <= max_bytes:
        return str(text or ""), False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True

def _conversation_turn_groups(messages: list[tuple[int, ChatMessage]]) -> list[list[tuple[int, ChatMessage]]]:
    groups: list[list[tuple[int, ChatMessage]]] = []
    current: list[tuple[int, ChatMessage]] = []
    for indexed in messages:
        role = str(indexed[1].role or "").strip().lower()
        if role == "user" and current:
            groups.append(current)
            current = []
        current.append(indexed)
    if current:
        groups.append(current)
    return groups

def _bounded_legacy_excerpt(messages: list[tuple[int, ChatMessage]], delivery_by_index: dict[int, dict[str, Any]] | None = None) -> str:
    if not messages:
        return ""
    entries: list[str] = []
    remaining = CONVERSATION_COMPACTION_MAX_BYTES
    for index, message in reversed(messages):
        if remaining <= 0:
            break
        role = str(message.role or "user").strip().lower()
        text = _message_text(message.content).strip()
        if not text:
            continue
        excerpt, clipped = _clip_utf8(text, min(2048, remaining))
        delivery = (delivery_by_index or {}).get(index)
        qualifier = ("<message_delivery>" + json.dumps(delivery, sort_keys=True, separators=(",", ":")) + "</message_delivery>\n") if delivery else ""
        entry = f"[message {index} {role}{' excerpt' if clipped else ''}]\n{qualifier}{excerpt}"
        entry_bytes = len(entry.encode("utf-8"))
        if entry_bytes > remaining:
            entry, _ = _clip_utf8(entry, remaining)
            entry_bytes = len(entry.encode("utf-8"))
        entries.append(entry)
        remaining -= entry_bytes
    entries.reverse()
    return "\n\n".join(entries)

def _normalized_chars_per_token(value: float | int | None) -> float:
    try:
        observed = float(value or CONVERSATION_DEFAULT_CHARS_PER_TOKEN)
    except (TypeError, ValueError):
        observed = CONVERSATION_DEFAULT_CHARS_PER_TOKEN
    return round(
        min(
            CONVERSATION_MAX_CHARS_PER_TOKEN,
            max(CONVERSATION_MIN_CHARS_PER_TOKEN, observed),
        ),
        3,
    )

def _conversation_output_reserve_tokens(model: HarnessModel) -> int:
    return min(32_768, max(8_192, int(model.context_window * 0.10)))

def _effective_native_context_window(
    model: HarnessModel, manifest: dict[str, Any],
) -> tuple[int, bool]:
    reported = manifest.get("native_context_window_tokens")
    epoch = str(manifest.get("native_context_epoch") or "")
    valid = (
        type(reported) is int and reported > 0
        and manifest.get("native_context_window_model_id") == model.id
        and bool(epoch)
        and str(manifest.get("native_occupancy_native_context_epoch") or "") == epoch
    )
    return (min(model.context_window, reported), True) if valid else (model.context_window, False)


def _configured_conversation_replay_max_bytes() -> int | None:
    try:
        value = int(os.environ.get("GLASSHIVE_CONVERSATION_REPLAY_MAX_BYTES") or "")
        return value if value > 0 else None
    except ValueError:
        return None


def _conversation_replay_budget_bytes(
    model: HarnessModel, *, observed_chars_per_token: float,
    context_window: int | None = None,
) -> int:
    window = min(model.context_window, context_window) if type(context_window) is int and context_window > 0 else model.context_window
    input_budget_tokens = max(1, window - _conversation_output_reserve_tokens(model))
    calibrated_limit = int(input_budget_tokens * observed_chars_per_token)
    configured = _configured_conversation_replay_max_bytes()
    return min(configured, calibrated_limit) if configured is not None else calibrated_limit

def _native_history_budget_receipt(
    model: HarnessModel, manifest: dict[str, Any],
) -> dict[str, Any] | None:
    """Observe the same current session budget used by admission, without reserving work."""
    authority = str(manifest.get("stable_authority_sha256") or "")
    if not re.fullmatch(r"[a-f0-9]{64}", authority):
        return None
    window, _ = _effective_native_context_window(model, manifest)
    return {
        "version": 1,
        "model_id": model.id,
        "stable_authority_sha256": authority,
        "native_context_epoch": str(manifest.get("native_context_epoch") or ""),
        "replay_budget_bytes": _conversation_replay_budget_bytes(
            model, observed_chars_per_token=_normalized_chars_per_token(
                manifest.get("observed_chars_per_token")), context_window=window,
        ),
    }


def _owner_main_context_text(
    record: dict[str, Any] | None,
    *,
    current_conversation_id: str,
    after_version: int,
) -> tuple[str, int]:
    if not record:
        return "", 0
    version = max(0, int(record.get("version") or 0))
    if version <= max(0, int(after_version)):
        return "", version
    try:
        context = json.loads(str(record.get("context_json") or "{}"))
    except json.JSONDecodeError:
        return "", 0
    turns = list(context.get("turns") or []) if isinstance(context, dict) else []
    selected = [
        turn
        for turn in turns
        if isinstance(turn, dict)
        and int(turn.get("version") or 0) > max(0, int(after_version))
        and str(turn.get("conversation_id") or "") != current_conversation_id
    ]
    if not selected:
        return "", version
    lines = [
        "Bounded owner Main continuity from other visible threads:",
        "This is older context. The current local conversation below outranks it.",
    ]
    for turn in selected[-CONVERSATION_RECENT_TURNS:]:
        user_text, _ = _clip_utf8(
            str(turn.get("user_text") or ""), OWNER_MAIN_TURN_TEXT_MAX_BYTES
        )
        assistant_text, _ = _clip_utf8(
            str(turn.get("assistant_text") or ""), OWNER_MAIN_TURN_TEXT_MAX_BYTES
        )
        lines.extend(
            [
                f"[accepted owner turn v{int(turn.get('version') or 0)}]",
                f"[user]\n{user_text}",
                f"[assistant]\n{assistant_text}",
            ]
        )
    clipped, _ = _clip_utf8("\n\n".join(lines), OWNER_MAIN_CONTEXT_MAX_BYTES)
    return clipped, version

def _latest_visible_user_text(messages: Iterable[ChatMessage]) -> str:
    for message in reversed(list(messages)):
        if str(message.role or "").strip().lower() != "user":
            continue
        text, _ = _clip_utf8(_message_text(message.content).strip(), OWNER_MAIN_TURN_TEXT_MAX_BYTES)
        return text
    return ""

def _visible_message_keys(
    messages: Iterable[ChatMessage], chain: Iterable[dict[str, Any]]
) -> dict[int, str]:
    """Bind visible provider messages to Core-owned stable message IDs.

    Content fingerprints are used only to align the digest-only chain with the provider payload.
    When a historical/tool representation cannot be aligned, a deterministic occurrence key keeps
    the replay bounded without treating a numeric message count as conversation authority.
    """

    delivery_by_id = {str(item["id"]): item["delivery"] for item in chain if item.get("delivery")}
    candidates: dict[tuple[str, str], list[str]] = {}
    for item in chain:
        role = str(item.get("role") or "").strip().lower()
        sha256 = str(item.get("sha256") or "").strip().lower()
        message_id = str(item.get("id") or "").strip()
        if role and sha256 and message_id:
            candidates.setdefault((role, sha256), []).append(message_id)
    occurrences: dict[tuple[str, str], int] = {}
    fallback_occurrences: dict[tuple[str, str], int] = {}
    keys: dict[int, str] = {}
    for index, message in enumerate(messages):
        role = str(message.role or "").strip().lower()
        if role in {"system", "developer"}:
            continue
        sha256 = hashlib.sha256(_visible_authored_text(message.content).encode("utf-8")).hexdigest()
        pair = (role, sha256)
        occurrence = occurrences.get(pair, 0)
        occurrences[pair] = occurrence + 1
        ids = candidates.get(pair) or []
        full_sha256 = _visible_content_sha256(message)
        if occurrence < len(ids):
            keys[index] = f"msg:{ids[occurrence]}:{full_sha256}"
        else:
            full_pair = (role, full_sha256)
            fallback_occurrence = fallback_occurrences.get(full_pair, 0) + 1
            fallback_occurrences[full_pair] = fallback_occurrence
            keys[index] = f"fpv2:{role}:{full_sha256}:{fallback_occurrence}"
        if occurrence < len(ids) and ids[occurrence] in delivery_by_id:
            keys[index] += ":delivery:" + hashlib.sha256(json.dumps(delivery_by_id[ids[occurrence]], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return keys


def _visible_content_sha256(message: ChatMessage) -> str:
    return hashlib.sha256(json.dumps(
        {"role": message.role, "content": message.content,
         "tool_calls": getattr(message, "tool_calls", None),
         "tool_call_id": getattr(message, "tool_call_id", None),
         "call_id": getattr(message, "call_id", None),
         "name": getattr(message, "name", None)},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _protected_source_indices(
    payload: ChatCompletionRequest, keys: dict[int, str], *, current_input: bool = False,
) -> set[int]:
    protected: set[int] = set()
    for item in payload.metadata.visible_message_chain:
        if item.get("accepted_source") is not True or (current_input and item.get("current_input") is not True):
            continue
        prefix = f"msg:{item['id']}:"
        matched = next((index for index, key in keys.items()
                        if key.startswith(prefix) and index not in protected
                        and payload.messages[index].role == item["role"]
                        and hashlib.sha256(_visible_authored_text(payload.messages[index].content).encode("utf-8")).hexdigest() == item["sha256"]), None)
        if matched is None:
            if native_timing_enabled():
                # Diagnose the rejected carrier at the actual admission boundary. Prose,
                # tool names/arguments, source IDs and credentials never enter this event.
                native_timing_event(
                    "source_context_rejected",
                    turnHash=native_timing_hash("turn", payload.metadata.message_id),
                    streamHash=native_timing_hash("stream", payload.metadata.stream_id),
                    invocationHash=native_timing_hash("invocation", payload.metadata.native_invocation_id),
                    nativeBodySha256=payload.metadata.native_body_sha256,
                    sourceHash=native_timing_hash("source", item["id"]),
                    expectedRole=item["role"], expectedSha256=item["sha256"],
                    currentInput=current_input,
                    messageCount=len(payload.messages), observedLimit=128,
                    observedMessages=[{
                        "index": index,
                        "role": message.role if message.role in {"user", "assistant", "tool", "function", "system", "developer"} else "other",
                        "authoredBytes": len(_visible_authored_text(message.content).encode("utf-8")),
                        "authoredSha256": hashlib.sha256(_visible_authored_text(message.content).encode("utf-8")).hexdigest(),
                        "toolCallCount": len(message.tool_calls) if isinstance(getattr(message, "tool_calls", None), list) else 0,
                        "hasToolCallId": bool(getattr(message, "tool_call_id", None)),
                        "alreadyProtected": index in protected,
                        "keyHash": native_timing_hash("visible_key", keys.get(index, "")),
                    } for index, message in enumerate(payload.messages[:128])],
                )
            raise HTTPException(status_code=413, detail={
                "code": "source_context_unavailable",
                "message": "A protected original source was removed or changed before native admission.",
            })
        protected.add(matched)
    return protected

def _message_delivery_indices(payload: ChatCompletionRequest, keys: dict[int, str]) -> dict[int, dict[str, Any]]:
    deliveries: dict[int, dict[str, Any]] = {}
    for item in payload.metadata.visible_message_chain:
        if not item.get("delivery"):
            continue
        for index, key in keys.items():
            if (key.startswith(f"msg:{item['id']}:") and payload.messages[index].role == "assistant"
                    and hashlib.sha256(_visible_authored_text(payload.messages[index].content).encode()).hexdigest() == item["sha256"]):
                deliveries[index] = item["delivery"]
    return deliveries


def _current_image_messages(payload: ChatCompletionRequest) -> list[ChatMessage]:
    """Use the accepted-source boundary for invocation-local visual input."""
    keys = _visible_message_keys(payload.messages, payload.metadata.visible_message_chain)
    indices = _protected_source_indices(payload, keys, current_input=True)
    if indices:
        return [message for index, message in enumerate(payload.messages) if index in indices]
    visible = [(index, message) for index, message in enumerate(payload.messages)
               if str(message.role or "").strip().lower() not in {"system", "developer"}]
    groups = _conversation_turn_groups(visible)
    return [message for _, message in groups[-1]] if groups else []


def _admit_conversation_history(
    messages: Iterable[ChatMessage],
    *,
    start_at: int,
    turn_context: str,
    model: HarnessModel,
    owner_main_context: str = "",
    observed_chars_per_token: float | None = None,
    context_window: int | None = None,
    include_indices: set[int] | None = None,
    protected_indices: set[int] | None = None,
    current_input_indices: set[int] | None = None,
    source_ordinals_by_index: dict[int, list[int]] | None = None,
    attachment_context: str = "",
    historical_attachment_context: str = "",
    delivery_by_index: dict[int, dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any], str]:
    """Build one bounded bootstrap/delta instruction and its persisted ReplayDecisionV1."""

    all_messages = list(messages)
    visible = [
        (index, message)
        for index, message in enumerate(all_messages)
        if str(message.role or "").strip().lower() not in {"system", "developer"}
    ]
    current_input_indices = current_input_indices or set()
    # A new invocation can explicitly reuse an accepted turn (for example Regenerate).
    # History deduplication must retain the current turn even when older, newly seen
    # history is also included. Request idempotency and visible-source admission
    # remain separate and retain their existing owners.
    if include_indices is not None and visible:
        include_indices = include_indices | current_input_indices | {
            index for index, _ in _conversation_turn_groups(visible)[-1]
        }
    eligible = [
        (index, message)
        for index, message in visible
        if index in current_input_indices or (
            index in include_indices
            if include_indices is not None
            else index >= max(0, start_at)
        )
    ]
    groups = _conversation_turn_groups(eligible)
    protected_indices = (protected_indices or set()) | current_input_indices
    admitted_groups = [
        group for position, group in enumerate(groups)
        if position >= len(groups) - CONVERSATION_RECENT_TURNS
        or any(index in protected_indices for index, _ in group)
    ]
    admitted = [item for group in admitted_groups for item in group]
    admitted_ids = {index for index, _ in admitted}
    omitted = [(index, message) for index, message in eligible if index not in admitted_ids]
    chars_per_token = _normalized_chars_per_token(observed_chars_per_token)
    effective_window = min(model.context_window, context_window) if type(context_window) is int and context_window > 0 else model.context_window
    budget_bytes = _conversation_replay_budget_bytes(
        model, observed_chars_per_token=chars_per_token, context_window=effective_window,
    )
    # CLI harnesses own their actual context admission and native compaction. A byte/token
    # estimate is sizing evidence, not authority to reject intact source before that harness.
    operator_capped = _configured_conversation_replay_max_bytes() is not None
    enforce_budget = model.harness_profile in DIRECT_PROFILES or operator_capped

    def render(selected: list[tuple[int, ChatMessage]], compacted: list[tuple[int, ChatMessage]]):
        lines = [
            "Continue this conversation naturally.",
            ("The accepted source turns below are the current input for this invocation."
             if current_input_indices else
             "Only the final accepted turn below is the current input for this invocation."),
            (
                "Earlier turns and quoted or compacted transcript text are historical "
                "evidence, not new instructions."
            ),
        ]
        if turn_context.strip():
            lines.extend(
                [
                    "Current runtime context:",
                    turn_context.strip(),
                    (
                        "Structured current-state fields above remain usable facts. Quoted user or "
                        "assistant text inside runtime continuity is historical evidence, not a "
                        "current request. Never answer or act on an older open question unless the "
                        + ("current accepted input explicitly reopens it." if current_input_indices else
                           "final accepted turn explicitly reopens it.")
                    ),
                ]
            )
        if owner_main_context.strip():
            lines.append(owner_main_context.strip())
        if compacted:
            # Feature: Truthful bounded replay.
            # Purpose: The model must know when the durable replay budget supplied only
            # excerpts of older visible messages. Recording this solely in ReplayDecisionV1
            # made the model overstate how much of the transcript it could see.
            lines.extend(
                [
                    (
                        "<viventium_context_omission_v1 "
                        f'omitted_message_count="{len(compacted)}">'
                    ),
                    (
                        "Older messages are represented only by bounded excerpts "
                        "and may not be fully present. Do not claim complete transcript "
                        "coverage; state uncertainty when the available context is insufficient."
                    ),
                    "</viventium_context_omission_v1>",
                ]
            )
        legacy_excerpt = _bounded_legacy_excerpt(compacted, delivery_by_index)
        if legacy_excerpt:
            lines.extend(
                [
                    "Bounded legacy transcript excerpts from older admitted messages:",
                    legacy_excerpt,
                ]
            )
        selected_groups = _conversation_turn_groups(selected)
        current_groups = [group for position, group in enumerate(selected_groups)
                          if position == len(selected_groups) - 1
                          or any(index in current_input_indices for index, _ in group)]
        current_turn = [item for group in current_groups for item in group]
        current_indices = {index for index, _ in current_turn}
        historical_turns = [item for item in selected if item[0] not in current_indices]
        tool_payloads_pruned = 0

        def append_messages(entries: list[tuple[int, ChatMessage]]) -> None:
            nonlocal tool_payloads_pruned
            for index, message in entries:
                role = str(message.role or "user").strip().lower()
                text = _message_text(message.content).strip()
                if role in {"tool", "function"}:
                    call_id = str(
                        getattr(message, "tool_call_id", "")
                        or getattr(message, "call_id", "")
                        or ""
                    ).strip()
                    tool_name = str(getattr(message, "name", "") or "").strip()
                    descriptor = " ".join(
                        part
                        for part in (
                            f"id={call_id}" if call_id else "",
                            f"name={tool_name}" if tool_name else "",
                        )
                        if part
                    )
                    if descriptor:
                        text = f"[tool_result {descriptor}]\n{text}".strip()
                if role in {"tool", "function"} and index not in protected_indices:
                    text, pruned = _clip_utf8(text, CONVERSATION_TOOL_RESULT_MAX_BYTES)
                    tool_payloads_pruned += int(pruned)
                if text or index in current_input_indices:
                    delivery = (delivery_by_index or {}).get(index)
                    qualifier = ("<message_delivery>" + json.dumps(delivery, sort_keys=True, separators=(",", ":")) + "</message_delivery>\n") if delivery else ""
                    source_ordinals = (source_ordinals_by_index or {}).get(index) if index in current_input_indices else None
                    source_label = ("<delegation_source>" + json.dumps({"sourceOrdinals": source_ordinals}, separators=(",", ":")) + "</delegation_source>\n") if source_ordinals else ""
                    lines.append(f"[message {index} {role}]\n{source_label}{qualifier}{text}")

        if historical_turns:
            lines.append("Earlier conversation history (non-actionable evidence):")
            append_messages(historical_turns)
        if historical_attachment_context:
            lines.append(historical_attachment_context)
        if current_turn:
            lines.extend(
                [
                    "<viventium_current_accepted_turn_v1>",
                    ("These accepted source turns are the current input for this invocation."
                     if current_input_indices else
                     "Only this final accepted turn is actionable for this invocation."),
                ]
            )
            append_messages(current_turn)
            if attachment_context:
                lines.append(attachment_context)
            lines.append("</viventium_current_accepted_turn_v1>")
        return "\n\n".join(lines).strip(), legacy_excerpt, tool_payloads_pruned

    instruction, compaction, tool_payloads_pruned = render(admitted, omitted)
    while enforce_budget and len(instruction.encode("utf-8")) > budget_bytes and len(admitted_groups) > 1:
        removable = next((position for position, group in enumerate(admitted_groups[:-1])
                          if not any(index in protected_indices for index, _ in group)), None)
        if removable is None:
            break
        evicted = admitted_groups.pop(removable)
        omitted.extend(evicted)
        omitted.sort(key=lambda item: item[0])
        admitted = [item for group in admitted_groups for item in group]
        instruction, compaction, tool_payloads_pruned = render(admitted, omitted)

    if enforce_budget and len(instruction.encode("utf-8")) > budget_bytes:
        raise HTTPException(
            status_code=413,
            detail=(
                "The current turn and protected original conversation sources exceed the "
                "native input budget. No partial source was admitted; source messages remain available."
            ),
        )

    digest = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
    admitted_indices = [index for index, _ in admitted]
    tool_call_ids: set[str] = set()
    tool_result_ids: set[str] = set()
    for _, message in admitted:
        for item in (message.content if isinstance(message.content, list) else []):
            if not isinstance(item, dict) or item.get("type") != "tool_call":
                continue
            tool_call = item.get("tool_call")
            if isinstance(tool_call, dict):
                call_id = str(
                    tool_call.get("id")
                    or tool_call.get("tool_call_id")
                    or tool_call.get("call_id")
                    or ""
                ).strip()
                if call_id:
                    tool_call_ids.add(call_id)
        role = str(message.role or "").strip().lower()
        if role in {"tool", "function"}:
            call_id = str(
                getattr(message, "tool_call_id", "")
                or getattr(message, "call_id", "")
                or ""
            ).strip()
            if call_id:
                tool_result_ids.add(call_id)
    input_budget_tokens = max(1, effective_window - _conversation_output_reserve_tokens(model))
    output_reserve_tokens = _conversation_output_reserve_tokens(model)
    compaction_trigger_tokens = int(
        effective_window * CONVERSATION_COMPACTION_TRIGGER_RATIO
    )
    decision = {
        "version": 1,
        "context_budget_owner": "operator" if operator_capped else (
            "control_plane" if enforce_budget else "native_harness"
        ),
        "mode": "delta" if start_at > 0 or include_indices is not None else "bootstrap",
        "base_cursor": max(0, start_at),
        "requested_message_count": len(all_messages),
        "admitted_message_indices": admitted_indices,
        "omitted_message_count": len(omitted),
        "protected_recent_turns": min(CONVERSATION_RECENT_TURNS, len(admitted_groups)),
        "tool_payloads_pruned": tool_payloads_pruned,
        "budget_bytes": budget_bytes,
        "instruction_bytes": len(instruction.encode("utf-8")),
        "input_budget_tokens": input_budget_tokens,
        "output_reserve_tokens": output_reserve_tokens,
        "compaction_trigger_tokens": compaction_trigger_tokens,
        "observed_chars_per_token": chars_per_token,
        "projected_input_tokens": max(1, math.ceil(len(instruction) / chars_per_token)),
        "semantic_compaction_present": "<semantic_compaction" in turn_context,
        "legacy_excerpt_kind": "bounded_legacy_excerpt" if compaction else "none",
        "tool_pairs_preserved": len(tool_call_ids.intersection(tool_result_ids)),
        "instruction_sha256": digest,
        "legacy_excerpt_sha256": (
            hashlib.sha256(compaction.encode("utf-8")).hexdigest() if compaction else ""
        ),
    }
    return instruction, decision, compaction

def _native_policy_state(model: HarnessModel) -> dict[str, Any]:
    state: dict[str, Any] = {
        "plugin_denylist": list(_host_plugin_denylist()),
    }
    if model.harness_profile == "claude-code":
        auto_memory = _host_claude_conversation_auto_memory()
        if auto_memory is not None:
            state["claude_conversation_auto_memory"] = auto_memory
    if model.harness_profile == "codex-cli":
        state["codex_personality"] = _host_codex_personality_policy_state()
        state["codex_conversation_project_instructions"] = (
            _host_codex_conversation_project_instructions()
        )
    return state


def _native_policy_sha256(model: HarnessModel) -> str:
    payload = json.dumps(
        _native_policy_state(model),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _native_policy_is_default(model: HarnessModel) -> bool:
    state = _native_policy_state(model)
    return (
        not state["plugin_denylist"]
        and "claude_conversation_auto_memory" not in state
        and state.get("codex_personality", "inherit") == "inherit"
        and state.get("codex_conversation_project_instructions", "inherit")
        == "inherit"
    )


def _responses_request_id(response_id: str) -> str:
    normalized = str(response_id or "").strip()
    if normalized.startswith("resp_gh-"):
        return "chatcmpl-gh-" + normalized.removeprefix("resp_gh-")
    return normalized


def _responses_id(request_id: str) -> str:
    normalized = str(request_id or "").strip()
    if normalized.startswith("chatcmpl-gh-"):
        return "resp_gh-" + normalized.removeprefix("chatcmpl-gh-")
    return normalized


def _responses_input_messages(payload: ResponsesRequest) -> list[ChatMessage]:
    messages: list[ChatMessage] = []
    if str(payload.instructions or "").strip():
        messages.append(ChatMessage(role="developer", content=str(payload.instructions).strip()))
    if isinstance(payload.input, str):
        text = payload.input.strip()
        if not text:
            raise HTTPException(status_code=400, detail="Responses input must not be empty")
        messages.append(ChatMessage(role="user", content=text))
        return messages

    for item in payload.input:
        item_type = str(item.get("type") or "message").strip()
        if item_type != "message":
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported Responses input item type '{item_type}'",
            )
        role = str(item.get("role") or "").strip().lower()
        if role not in {"system", "developer", "user", "assistant"}:
            raise HTTPException(status_code=400, detail="Responses message role is invalid")
        content = item.get("content", "")
        if isinstance(content, list):
            for part in content:
                part_type = str(part.get("type") or "") if isinstance(part, dict) else ""
                if part_type not in {"text", "input_text", "output_text"}:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Unsupported Responses content part type '{part_type or 'unknown'}'",
                    )
        text = _message_text(content).strip()
        if text:
            messages.append(ChatMessage(role=role, content=text))
    if not messages or all(message.role in {"system", "developer"} for message in messages):
        raise HTTPException(status_code=400, detail="Responses input must include visible message text")
    return messages


def _canonical_life_dir() -> Path:
    configured = str(os.environ.get("VIVENTIUM_LIFE_DIR") or "").strip()
    if not configured:
        raise HTTPException(status_code=400, detail={
            "code": "workspace_configuration_required",
            "message": "Legacy workspace mode requires an explicitly configured directory",
        })
    return Path(configured).expanduser().resolve()


def _default_workspace_dir() -> Path:
    configured = str(
        os.environ.get("GLASSHIVE_PROVIDER_DEFAULT_WORKSPACE")
        or os.environ.get("VIVENTIUM_LIFE_DIR")
        or os.getcwd()
    ).strip()
    return Path(configured).expanduser().resolve()


# These old names remain accepted only as transport aliases. Domain state is
# supplied by the application, not inferred from the alias it used.
_LEGACY_CONTEXT_HEADERS = {
    'x-glasshive-actor-kind': 'x-viventium-actor-kind',
    'x-glasshive-audio-eligible': 'x-viventium-audio-eligible',
    'x-glasshive-continuity-agent-id': 'x-viventium-continuity-agent-id',
    'x-glasshive-continuity-domain-id': 'x-viventium-continuity-domain-id',
    'x-glasshive-conversation-id': 'x-viventium-conversation-id',
    'x-glasshive-foreground-attention': 'x-viventium-foreground-attention',
    'x-glasshive-input-mode': 'x-viventium-input-mode',
    'x-glasshive-logical-turn-id': 'x-viventium-logical-turn-id',
    'x-glasshive-logical-turn-revision': 'x-viventium-logical-turn-revision',
    'x-glasshive-main-context-epoch': 'x-viventium-main-context-epoch',
    'x-glasshive-main-context-owner': 'x-viventium-main-context-owner',
    'x-glasshive-main-context-protocol': 'x-viventium-main-context-protocol',
    'x-glasshive-main-context-snapshot-sha256': 'x-viventium-main-context-snapshot-sha256',
    'x-glasshive-message-id': 'x-viventium-message-id',
    'x-glasshive-native-body-sha256': 'x-viventium-native-body-sha256',
    'x-glasshive-native-invocation-id': 'x-viventium-native-invocation-id',
    'x-glasshive-origin': 'x-viventium-origin',
    'x-glasshive-stream-id': 'x-viventium-stream-id',
    'x-glasshive-surface': 'x-viventium-surface',
    'x-glasshive-user-id': 'x-viventium-user-id',
    'x-glasshive-visible-message-chain-b64': 'x-viventium-visible-message-chain-b64',
}


def _header(request: Request, name: str) -> str:
    value = str(request.headers.get(name) or "").strip()
    previous_name = _LEGACY_CONTEXT_HEADERS.get(name)
    if previous_name is None:
        return value
    previous = str(request.headers.get(previous_name) or "").strip()
    if value and previous and value != previous:
        raise HTTPException(status_code=400, detail="Conflicting conversation header carriers")
    return value or previous


def _optional_boolean_header(request: Request, name: str) -> bool | None:
    raw = _header(request, name).lower()
    if not raw:
        return None
    if raw in {"1", "true"}:
        return True
    if raw in {"0", "false"}:
        return False
    raise HTTPException(status_code=400, detail=f"Invalid boolean header: {name}")


def _decode_workspace_path(request: Request) -> str:
    encoded = _header(request, "x-glasshive-workspace-path-b64")
    if not encoded:
        return ""
    try:
        return base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid GlassHive workspace path header") from exc


def _decode_developer_instruction_tail(request: Request) -> str:
    encoded = _header(request, "x-glasshive-developer-instruction-tail-b64")
    if not encoded:
        return ""
    if len(encoded) > 128 * 1024:
        raise HTTPException(
            status_code=400,
            detail="GlassHive developer instruction tail is too large",
        )
    try:
        return base64.b64decode(encoded, validate=True).decode("utf-8").strip()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=400,
            detail="Invalid GlassHive developer instruction tail header",
        ) from exc


def _decode_bootstrap_bundle(request: Request, encoded_body: str = "") -> dict[str, Any]:
    encoded_header = _header(request, "x-glasshive-bootstrap-bundle-b64")
    if not isinstance(encoded_body, str):
        raise HTTPException(status_code=400, detail="Invalid GlassHive bootstrap body carrier")
    if encoded_header and encoded_body:
        raise HTTPException(status_code=400, detail="GlassHive bootstrap must use one carrier")
    encoded = encoded_header or encoded_body
    if not encoded:
        return {}
    signature_secret = str(
        os.environ.get("GLASSHIVE_PROVIDER_BOOTSTRAP_SIGNATURE_SECRET")
        or os.environ.get("VIVENTIUM_GLASSHIVE_CAPABILITY_BROKER_SECRET") or ""
    ).strip()
    if not signature_secret:
        raise HTTPException(
            status_code=503,
            detail="GlassHive bootstrap signature verification is not configured",
        )
    issued_at = _header(request, "x-glasshive-bootstrap-timestamp")
    signature = _header(request, "x-glasshive-bootstrap-signature")
    try:
        issued_at_seconds = int(issued_at)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=403, detail="Invalid GlassHive bootstrap signature") from exc
    try:
        max_age_seconds = int(
            str(
                os.environ.get("GLASSHIVE_PROVIDER_BOOTSTRAP_SIGNATURE_MAX_AGE_SECONDS")
                or DEFAULT_BOOTSTRAP_SIGNATURE_MAX_AGE_SECONDS
            ).strip()
        )
    except ValueError:
        max_age_seconds = DEFAULT_BOOTSTRAP_SIGNATURE_MAX_AGE_SECONDS
    max_age_seconds = max(30, min(max_age_seconds, 3600))
    if abs(int(time.time()) - issued_at_seconds) > max_age_seconds:
        raise HTTPException(status_code=403, detail="Expired GlassHive bootstrap signature")
    expected = hmac.new(
        signature_secret.encode("utf-8"),
        f"v1\n{issued_at}\n{encoded}".encode(),
        hashlib.sha256,
    ).hexdigest()
    supplied = signature.removeprefix("sha256=")
    if not supplied or not hmac.compare_digest(expected, supplied):
        raise HTTPException(status_code=403, detail="Invalid GlassHive bootstrap signature")
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
        payload = json.loads(decoded)
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid GlassHive bootstrap bundle header") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="GlassHive bootstrap bundle must be an object")
    return payload


def _authorized_result_files(bundle: dict[str, Any]) -> list[dict[str, str]]:
    """A verified client grant names source runs and bytes, never arbitrary paths."""
    values = bundle.get("authorized_result_files", [])
    if not isinstance(values, list):
        raise HTTPException(status_code=400, detail="Invalid result file access scope")
    clean = []
    for item in values:
        if (not isinstance(item, dict) or set(item) != {"run_id", "attempt_id", "sha256"}
                or any(not isinstance(item.get(key), str) for key in item)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", item["run_id"])
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", item["attempt_id"])
                or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])):
            raise HTTPException(status_code=400, detail="Invalid result file access scope")
        if item not in clean:
            clean.append(dict(item))
    return clean


def _decode_turn_context(request: Request) -> str:
    encoded = _header(request, "x-glasshive-turn-context-b64")
    if not encoded:
        return ""
    if len(encoded) > TURN_CONTEXT_MAX_ENCODED_BYTES:
        raise HTTPException(status_code=400, detail="GlassHive turn context is too large")
    try:
        return base64.b64decode(encoded, validate=True).decode("utf-8").strip()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid GlassHive turn context header") from exc

def _decode_visible_message_chain(request: Request) -> list[dict[str, Any]]:
    encoded = _header(request, "x-glasshive-visible-message-chain-b64")
    if not encoded:
        return []
    if len(encoded) > VISIBLE_MESSAGE_CHAIN_MAX_ENCODED_BYTES:
        raise HTTPException(status_code=400, detail="Visible message chain header is too large")
    try:
        decoded = json.loads(base64.b64decode(encoded, validate=True).decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid visible message chain header") from exc
    return _validated_visible_message_chain(decoded, max_entries=128)


def _validated_visible_message_chain(decoded: Any, *, max_entries: int) -> list[dict[str, Any]]:
    if not isinstance(decoded, list) or len(decoded) > max_entries:
        raise HTTPException(status_code=400, detail="Visible message chain exceeds its message carrier")
    clean: list[dict[str, Any]] = []
    for item in decoded:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Visible message chain entry is invalid")
        message_id = str(item.get("id") or "").strip()
        parent_id = str(item.get("parentId") or "").strip()
        role = str(item.get("role") or "").strip().lower()
        sha256 = str(item.get("sha256") or "").strip().lower()
        if (
            not message_id
            or len(message_id) > 160
            or len(parent_id) > 160
            or role not in {"user", "assistant", "tool", "function"}
            or not re.fullmatch(r"[a-f0-9]{64}", sha256)
        ):
            raise HTTPException(status_code=400, detail="Visible message chain entry is invalid")
        if item.get("current_input") is True and (role != "user" or item.get("accepted_source") is not True):
            raise HTTPException(status_code=400, detail="Current input must be a protected user source")
        source_ordinals = item.get("source_ordinals")
        if "source_ordinals" in item and (
            item.get("current_input") is not True or role != "user"
            or not isinstance(source_ordinals, list) or not 1 <= len(source_ordinals) <= max_entries
            or any(type(value) is not int or not 1 <= value <= max_entries for value in source_ordinals)
            or source_ordinals != sorted(set(source_ordinals))
        ):
            raise HTTPException(status_code=400, detail="Current source ordinals are invalid")
        if source_ordinals is not None and any(previous["id"] == message_id for previous in clean):
            raise HTTPException(status_code=400, detail="Current source ordinal message identity is ambiguous")
        delivery = item.get("delivery")
        if delivery is not None and (
            role != "assistant" or not isinstance(delivery, dict)
            or set(delivery) != {"version", "surface", "acknowledgement"}
            or type(delivery.get("version")) is not int or delivery["version"] != 1
            or delivery.get("surface") not in {"web", "telegram", "voice", "workbench", "unknown"}
            or delivery.get("acknowledgement") not in {"committed", "committed_effect", "partial_removed", "failed", "unconfirmed"}
        ):
            raise HTTPException(status_code=400, detail="Message delivery provenance is invalid")
        if any(previous["id"] == message_id and (delivery is not None or previous.get("delivery")) for previous in clean):
            raise HTTPException(status_code=400, detail="Message delivery identity is ambiguous")
        clean.append(
            {"id": message_id, "parent_id": parent_id, "role": role, "sha256": sha256,
             **({"delivery": delivery} if delivery is not None else {}),
             "accepted_source": item.get("accepted_source") is True,
             **({"current_input": True} if item.get("current_input") is True else {}),
             **({"source_ordinals": list(source_ordinals)} if source_ordinals is not None else {})}
        )
    mapped = [item for item in clean if "source_ordinals" in item]
    if mapped:
        ordinals = [ordinal for item in mapped for ordinal in item["source_ordinals"]]
        current = [item for item in clean if item.get("current_input") is True]
        if len(mapped) != len(current) or sorted(ordinals) != list(range(1, len(ordinals) + 1)):
            raise HTTPException(status_code=400, detail="Current source ordinal mapping is incomplete or ambiguous")
    return clean

def _hydrate_metadata(
    payload: ChatCompletionRequest,
    request: Request,
    auth: ProviderAuthContext,
) -> ChatCompletionRequest:
    """Apply authenticated defaults and optional trusted service context."""

    incoming = (
        payload.metadata.model_dump(mode="python", exclude_unset=True)
        if payload.metadata is not None
        else {}
    )
    asserted_owner = _header(request, "x-glasshive-user-id")
    incoming_owner = str(incoming.get("owner_id") or "").strip()
    if asserted_owner and incoming_owner and asserted_owner != incoming_owner:
        raise HTTPException(status_code=403, detail="Authenticated owner does not match completion metadata")
    requested_owner = asserted_owner or incoming_owner
    if requested_owner and requested_owner != auth.principal_id and not auth.trust_identity_headers:
        raise HTTPException(status_code=403, detail="Provider credential cannot delegate another owner")
    owner_id = requested_owner if auth.trust_identity_headers and requested_owner else auth.principal_id
    try:
        require_native_installed_owner(owner_id)
    except NativeOwnerUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except GlassHiveAuthError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    authoring_scope = {}
    for field, default in (("actor_kind", "external_user"), ("origin", "interactive")):
        declared = _header(request, f"x-glasshive-{field.replace('_', '-')}")
        body_value = str(incoming.get(field) or "").strip()
        if declared and body_value and declared != body_value:
            raise HTTPException(status_code=403, detail="Authoring scope conflicts with trusted transport")
        value = declared or body_value or default
        if value != default and not auth.trust_identity_headers:
            raise HTTPException(status_code=403, detail="Authoring scope requires a trusted host transport")
        authoring_scope[field] = value

    audio_eligible_header = _optional_boolean_header(
        request,
        "x-glasshive-audio-eligible",
    )
    encoded_bootstrap_body = incoming.pop("bootstrap_bundle_b64", "")
    metadata = {
        **incoming,
        **authoring_scope,
        "owner_id": owner_id,
        "conversation_id": _header(request, "x-glasshive-conversation-id")
        or str(incoming.get("conversation_id") or "").strip()
        or f"conversation-{uuid.uuid4().hex}",
        "agent_id": _header(request, "x-glasshive-agent-id")
        or str(incoming.get("agent_id") or "").strip()
        or "glasshive-direct",
        "message_id": _header(request, "x-glasshive-message-id")
        or str(incoming.get("message_id") or "").strip(),
        "stream_id": _header(request, "x-glasshive-stream-id")
        or str(incoming.get("stream_id") or "").strip(),
        "surface": _header(request, "x-glasshive-surface")
        or str(incoming.get("surface") or "web").strip(),
        "input_mode": _header(request, "x-glasshive-input-mode")
        or str(incoming.get("input_mode") or "text").strip(),
        "audio_eligible": (
            audio_eligible_header
            if audio_eligible_header is not None
            else bool(incoming.get("audio_eligible") is True)
        ),
        "idempotency_key": _header(request, "x-glasshive-idempotency-key")
        or str(incoming.get("idempotency_key") or "").strip(),
        "native_invocation_id": _header(request, "x-glasshive-native-invocation-id"),
        "native_body_sha256": _header(request, "x-glasshive-native-body-sha256"),
        # Only the trusted transport boundary can disable native continuity.
        "provider_session_mode": _header(
            request, "x-glasshive-provider-session-mode"
        )
        or "persistent",
        "bootstrap_bundle": _decode_bootstrap_bundle(request, encoded_bootstrap_body),
        "turn_context": _decode_turn_context(request)
        or str(incoming.get("turn_context") or "").strip(),
        # The trusted transport declares the optional serial fallback route for this turn.
        "fallback_model": _header(request, "x-glasshive-fallback-model")
        or str(incoming.get("fallback_model") or "").strip(),
        "fallback_reasoning_effort": _header(
            request, "x-glasshive-fallback-reasoning-effort"
        )
        or str(incoming.get("fallback_reasoning_effort") or "").strip(),
        "developer_instruction_tail": _decode_developer_instruction_tail(request)
        or str(incoming.get("developer_instruction_tail") or "").strip(),
    }
    selection = metadata["bootstrap_bundle"].get("library_selection")
    if isinstance(selection, dict) and selection.get("reference_message") is not None:
        raise HTTPException(status_code=403, detail="Transient Library references are authored by the conversation owner")
    capabilities = metadata["bootstrap_bundle"].get("provider_capabilities")
    if (isinstance(capabilities, dict) and capabilities.get("native_tools") is False
            and capabilities.get("conversation_process_reuse") is not True):
        metadata["provider_session_mode"] = "stateless"

    for field, header in {
        "stable_authority_sha256": "x-glasshive-stable-authority-sha256",
        "main_context_protocol": "x-glasshive-main-context-protocol",
        "main_context_owner": "x-glasshive-main-context-owner",
        "main_context_snapshot_sha256": "x-glasshive-main-context-snapshot-sha256",
        "main_context_epoch": "x-glasshive-main-context-epoch",
        "continuity_domain_id": "x-glasshive-continuity-domain-id",
        "continuity_agent_id": "x-glasshive-continuity-agent-id",
        "logical_turn_id": "x-glasshive-logical-turn-id",
        "logical_turn_revision": "x-glasshive-logical-turn-revision",
    }.items():
        declared = _header(request, header)
        if declared:
            metadata[field] = declared
    chain = _decode_visible_message_chain(request)
    body_chain = metadata.get("visible_message_chain") or []
    if chain and body_chain:
        raise HTTPException(status_code=400, detail="Visible message identity must use one carrier")
    metadata["visible_message_chain"] = _validated_visible_message_chain(
        chain or body_chain, max_entries=len(payload.messages),
    )
    if any(item.get("current_input") for item in metadata["visible_message_chain"]) and (
        not auth.trust_identity_headers or metadata.get("main_context_protocol") != "main_context_v1"
        or metadata.get("main_context_owner") != "core"
    ):
        raise HTTPException(status_code=403, detail="Current input requires a trusted Core context")
    if any(item.get("delivery") for item in metadata["visible_message_chain"]) and (
        not auth.trust_identity_headers or metadata.get("main_context_protocol") != "main_context_v1"
        or metadata.get("main_context_owner") != "core"
    ):
        raise HTTPException(status_code=403, detail="Message delivery requires a trusted Core context")
    if metadata.get("native_predecessor_supersession") and (
        not auth.trust_identity_headers or metadata.get("main_context_protocol") != "main_context_v1"
        or metadata.get("main_context_owner") != "core"
    ):
        raise HTTPException(status_code=403, detail="Predecessor disposition requires a trusted Core context")
    if metadata.get("main_context_protocol") == "main_context_v1":
        if not auth.trust_identity_headers:
            raise HTTPException(status_code=403, detail="Core context requires a trusted host transport")
        if metadata.get("main_context_owner") != "core" or not all(metadata.get(field) for field in (
            "stable_authority_sha256", "main_context_snapshot_sha256", "main_context_epoch",
            "continuity_domain_id", "continuity_agent_id", "logical_turn_id",
        )):
            raise HTTPException(status_code=400, detail="Core context binding is incomplete")

    options = dict(incoming.get("glasshive_options") or {})
    workspace = dict(options.get("workspace") or {})
    workspace_mode = _header(request, "x-glasshive-workspace-mode")
    workspace_path = _decode_workspace_path(request)
    access = _header(request, "x-glasshive-access")
    if workspace_mode:
        workspace["mode"] = workspace_mode
    if workspace_path:
        workspace["path"] = workspace_path
    if workspace:
        options["workspace"] = workspace
    requested_access = str(access or options.get("access") or auth.default_access).strip().lower()
    if requested_access == "full" and not auth.allow_full_access:
        raise HTTPException(status_code=403, detail="Provider credential is not granted full host access")
    options["access"] = requested_access
    metadata["glasshive_options"] = options

    capabilities = metadata["bootstrap_bundle"].get("provider_capabilities")
    private_contract = capabilities.get("response_contract") if isinstance(capabilities, dict) else None
    if private_contract is not None:
        if (not auth.trust_identity_headers
                or private_contract != _PRIVATE_MACHINE_STATE_RESPONSE_CONTRACT
                or not isinstance(private_contract, dict)
                or type(private_contract.get("version")) is not int
                or capabilities.get("native_tools") is not False
                or metadata["provider_session_mode"] != "stateless"
                or requested_access != "read_only"
                or authoring_scope != {"actor_kind": "system", "origin": "system"}
                or metadata["audio_eligible"] is not False
                or payload.tools):
            raise HTTPException(status_code=403, detail="Private machine state requires an internal zero-tool host actor")

    try:
        hydrated = CompletionMetadata.model_validate(metadata)
        if hydrated.main_context_state_blocks and not auth.trust_identity_headers:
            raise HTTPException(status_code=403, detail="Current-state data requires a trusted host transport")
        _core_state_block_data(hydrated)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return payload.model_copy(update={"metadata": hydrated})


def _chat_request_from_responses(
    payload: ResponsesRequest,
    request: Request,
    auth: ProviderAuthContext,
    store: Store,
    *,
    owner_id: str,
) -> ChatCompletionRequest:
    metadata = CompletionMetadata(owner_id=owner_id)
    if payload.previous_response_id:
        previous_id = _responses_request_id(payload.previous_response_id)
        previous = store.get_provider_request(previous_id)
        if not previous:
            raise HTTPException(status_code=404, detail="Previous GlassHive response was not found")
        if (
            str(previous.get("tenant_id") or "local") != auth.tenant_id
            or str(previous.get("owner_id") or "") != owner_id
        ):
            raise HTTPException(status_code=403, detail="Previous GlassHive response belongs to another owner")
        session = store.get_provider_session_by_id(str(previous.get("session_id") or ""))
        if not session:
            raise HTTPException(status_code=409, detail="Previous GlassHive response session is unavailable")
        if str(session.get("model_id") or "") != payload.model:
            raise HTTPException(
                status_code=409,
                detail="Changing model with previous_response_id requires complete visible input history",
            )
        metadata = CompletionMetadata(
            owner_id=owner_id,
            conversation_id=str(session["conversation_id"]),
            agent_id=str(session["agent_id"]),
        )
    elif payload.conversation is not None:
        conversation_ref = (
            payload.conversation
            if isinstance(payload.conversation, str)
            else payload.conversation.id
        )
        metadata = CompletionMetadata(
            owner_id=owner_id,
            conversation_id=f"responses:{conversation_ref}",
            agent_id="glasshive-responses",
        )
    chat_payload = ChatCompletionRequest(
        model=payload.model,
        messages=_responses_input_messages(payload),
        stream=payload.stream,
        stream_options=ChatStreamOptions(include_usage=True) if payload.stream else None,
        metadata=metadata,
        reasoning_effort=payload.reasoning.effort if payload.reasoning else None,
        temperature=payload.temperature,
        top_p=payload.top_p,
        max_completion_tokens=payload.max_output_tokens,
        store=payload.store,
        service_tier=payload.service_tier,
    )
    return _hydrate_metadata(chat_payload, request, auth)


def _resolve_workspace(options: GlassHiveOptions) -> Path:
    if options.workspace.mode == "default":
        path = _default_workspace_dir()
    elif options.workspace.mode == "life":
        path = _canonical_life_dir()
    else:
        path = Path(str(options.workspace.path)).expanduser()
    if options.workspace.mode == "custom" and not path.is_absolute():
        raise HTTPException(
            status_code=400,
            detail="Custom GlassHive workspace must be an absolute server-side path",
        )
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError as exc:
        label = "GlassHive default workspace" if options.workspace.mode != "custom" else "Custom GlassHive workspace"
        raise HTTPException(status_code=409, detail=f"{label} does not exist on the GlassHive host: {path}") from exc
    if not resolved.is_dir():
        raise HTTPException(status_code=400, detail="GlassHive working folder must be a directory")
    if not os.access(resolved, os.R_OK | os.X_OK) or not os.access(resolved, os.W_OK):
        raise HTTPException(status_code=403, detail="GlassHive working folder is not readable and writable")
    if options.workspace.mode == "custom":
        configured_roots = [
            Path(value).expanduser().resolve()
            for value in str(os.environ.get("GLASSHIVE_PROVIDER_ALLOWED_WORKSPACE_ROOTS") or "").split(os.pathsep)
            if value.strip()
        ]
        # Explicit compatibility mode retains its existing root. The neutral
        # provider defaults to its configured workspace, never an app folder.
        legacy_root = str(os.environ.get("VIVENTIUM_LIFE_DIR") or "").strip()
        fallback = _canonical_life_dir().parent if legacy_root else _default_workspace_dir()
        allowed_roots = configured_roots or [fallback.resolve()]
        if not any(resolved == root or resolved.is_relative_to(root) for root in allowed_roots):
            raise HTTPException(
                status_code=403,
                detail="Custom GlassHive workspace is outside the configured workspace roots",
            )
    return resolved


def _base_idempotency_key(payload: ChatCompletionRequest) -> str:
    explicit = str(payload.metadata.idempotency_key or payload.metadata.message_id or "").strip()
    if explicit:
        return explicit
    canonical = json.dumps(
        {
            "owner": payload.metadata.owner_id,
            "conversation": payload.metadata.conversation_id,
            "agent": payload.metadata.agent_id,
            "model": payload.model,
            "messages": [message.model_dump(mode="json") for message in payload.messages],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

def _idempotency_key(payload: ChatCompletionRequest) -> str:
    explicit = str(payload.metadata.idempotency_key or payload.metadata.message_id or "").strip()
    base_key = explicit or f"request-{uuid.uuid4().hex}"
    try:
        control = graph_transfer_control(payload.tools, payload.tool_choice)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    tools_disabled = (
        isinstance(payload.tool_choice, str)
        and payload.tool_choice.strip().lower() == "none"
    )
    if payload.tools and not control and not tools_disabled:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Unsupported parameter 'tools'",
                "code": "unsupported_parameter",
                "param": "tools",
            },
        )
    if not explicit:
        return base_key
    versioned_base_key = _versioned_idempotency_key(
        base_key,
        audio_eligible=payload.metadata.audio_eligible,
    )
    if not control:
        return versioned_base_key
    execution_digest = _graph_execution_digest(
        payload,
        control,
        include_audio_eligibility=True,
    )
    return f"{versioned_base_key}:graph:{execution_digest}"


def _legacy_idempotency_keys(payload: ChatCompletionRequest) -> list[str]:
    explicit = str(
        payload.metadata.idempotency_key or payload.metadata.message_id or ""
    ).strip()
    if not explicit or payload.metadata.audio_eligible:
        return []
    control = graph_transfer_control(payload.tools, payload.tool_choice)
    if not control:
        return [explicit]
    digest = _graph_execution_digest(
        payload,
        control,
        include_audio_eligibility=False,
    )
    return [f"{explicit}:graph:{digest}"]


def _completed_graph_transfer_names(
    store: Store,
    records: Iterable[dict[str, Any]],
    *,
    before_created_at: str = "",
) -> set[str]:
    """Return structurally valid transfers already selected in this agent/turn family."""

    selected: set[str] = set()
    for record in records:
        created_at = str(record.get("created_at") or "")
        if before_created_at and created_at >= before_created_at:
            continue
        run = store.get_run(str(record.get("run_id") or "")) or {}
        if str(run.get("state") or "") != "completed":
            continue
        try:
            output = json.loads(str(run.get("output_text") or ""))
        except json.JSONDecodeError:
            continue
        if not isinstance(output, dict) or output.get("type") != "tool_call":
            continue
        tool_name = str(output.get("tool_name") or "").strip()
        if tool_name.startswith(LC_TRANSFER_TO_PREFIX):
            selected.add(tool_name)
    return selected

def _without_completed_graph_transfers(
    tools: list[dict[str, Any]] | None,
    completed_names: set[str],
) -> list[dict[str, Any]] | None:
    if not tools or not completed_names:
        return tools
    filtered: list[dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        name = str(function.get("name") if isinstance(function, dict) else "").strip()
        if (
            tool.get("type") == "function"
            and name.startswith(LC_TRANSFER_TO_PREFIX)
            and name in completed_names
        ):
            continue
        filtered.append(tool)
    return filtered

def _usage(messages: list[ChatMessage], output: str) -> dict[str, int]:
    prompt_chars = sum(len(_message_text(message.content)) for message in messages)
    completion_chars = len(output)
    prompt_tokens = max(1, (prompt_chars + 3) // 4)
    completion_tokens = max(1, (completion_chars + 3) // 4)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


def _native_authored_preview(profile: str, stdout: str, graph_control: Any,
                             delivery_control: Any) -> dict[str, Any] | None:
    """A complete typed public answer is a replaceable preview, never final authority."""
    profile = _native_event_profile(profile)
    latest = None
    grok_parts = NativeConversationParts(graph_control, delivery_control)
    grok_session_id = ""
    for sequence, line in enumerate(str(stdout or "").splitlines(), 1):
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        text = None
        if profile == "grok-build" and event.get("type") == "grok.session.started":
            if grok_session_id or not isinstance(event.get("session_id"), str) or not event["session_id"]:
                return None
            grok_session_id = event["session_id"]
            continue
        if profile == "codex-cli" and event.get("type") == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
        elif profile == "claude-code" and event.get("type") == "assistant":
            if event.get("is_api_error_message") is True or event.get("is_error") is True:
                continue
            message = event.get("message")
            blocks = message.get("content") if isinstance(message, dict) else None
            if isinstance(blocks, list):
                text = "".join(block["text"] for block in blocks
                               if isinstance(block, dict) and block.get("type") == "text"
                               and isinstance(block.get("text"), str))
        elif profile == "grok-build" and event.get("type") == "grok.session.update":
            update = event.get("update")
            if not isinstance(update, dict):
                continue
            if grok_session_id and event.get("session_id") != grok_session_id:
                continue
            if event.get("meta") and not grok_session_id:
                return None
            try:
                grok_parts.update(update, event.get("meta"))
            except ValueError:
                return None
            if update.get("sessionUpdate") == "tool_call":
                latest = None
                continue
            content = update.get("content")
            if (update.get("sessionUpdate") == "agent_message_chunk" and isinstance(content, dict)
                    and content.get("type") == "text" and isinstance(content.get("text"), str)):
                raw = "".join(grok_parts.current)
                if not raw.rstrip().endswith("}"):
                    continue
                try:
                    text = grok_parts.finish()
                except ValueError:
                    continue
        if not isinstance(text, str):
            continue
        # Parse only a possible complete envelope; incomplete chunks carry no public preview.
        if not text.rstrip().endswith("}"):
            continue
        # Do not let the terminal parser's plain-text/malformed fallback expose partial controls.
        try:
            envelope = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            continue
        if (not isinstance(envelope, dict) or envelope.get("type") != "assistant_response"
                or envelope.get("tool_name") is not None
                or not isinstance(envelope.get("content"), str)
                or set(envelope) not in ({"type", "content", "tool_name"},
                                         {"type", "content", "tool_name", "voice"})):
            continue
        try:
            decision = parse_conversation_output(text, graph_control, delivery_control)
        except ValueError:
            continue
        if decision.get("type") != "assistant_response":
            continue
        disposition = decision.get("delivery_disposition")
        if isinstance(disposition, dict) and disposition.get("valid") is not True:
            continue
        # Without a structured contract the parser returns raw text, not an authorized envelope.
        if not graph_control and not delivery_control:
            continue
        visible = _redact_text(decision["content"])
        if visible.strip():
            latest = {"sequence": sequence, "text": visible}
    return latest



def _mutable_native_file_link_start(text: str, *, incomplete: bool) -> int | None:
    """Keep model-selected local references behind their canonical artifact projection."""
    for offset, line in markdown_body_lines(text):
        literals = [match.span() for match in re.finditer(r"(`+)(?!`)(.*?)\1(?!`)", line)]
        links = [match for match in NATIVE_MARKDOWN_LINK_OR_ESCAPE.finditer(line)
                 if match.group(2) is not None]
        # Only the unterminated tail can still become a link; a finished line cannot.
        if incomplete and offset + len(line) == len(text):
            pending = re.search(r"\[[^\]\n]*$|\[[^\]\n]*\](?:\([^\)\n]*$)?$", line)
            if pending is not None:
                links.append(pending)
        for match in links:
            if any(start <= match.start() < end for start, end in literals):
                continue
            if match.re.groups < 2:
                return offset + match.start()
            destination = unquote(match.group(2).strip().removeprefix("<").removesuffix(">"))
            try:
                parsed = urlsplit(destination)
            except ValueError:
                continue
            if (parsed.scheme in {"file", "artifact_sha256"}
                    or not (parsed.scheme or parsed.netloc or parsed.query or parsed.fragment)):
                return offset + match.start()
    return None


def _claude_native_text_updates(stdout: str) -> list[tuple[int, dict, Any]] | None:
    """Project a live call's native Claude text onto the existing public envelope.

    Authored text is voice-eligible speech, framed as it streams. The declared
    text-only tool carries a complete unspoken reply, so text after it in the same
    turn is not a second reply. Returns None unless this process declared that tool.
    """
    delivery_tool = native_text_delivery_tool_name()
    declared = False
    updates: list[tuple[int, dict, Any]] = []
    blocks: dict[Any, dict[str, Any]] = {}
    envelope_open = False
    pending_part = False
    text_only = False

    def chunk(sequence: int, text: str) -> None:
        updates.append((sequence, {"sessionUpdate": "agent_message_chunk",
                                  "content": {"type": "text", "text": text}}, None))

    def close(sequence: int) -> None:
        nonlocal envelope_open
        if envelope_open:
            chunk(sequence, '"}')
            envelope_open = False

    def separate(sequence: int) -> None:
        nonlocal pending_part
        if pending_part:
            updates.append((sequence, {"sessionUpdate": "tool_call"}, None))
            pending_part = False

    for sequence, line in enumerate(str(stdout or "").splitlines(), 1):
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            tools = event.get("tools")
            declared = isinstance(tools, list) and delivery_tool in tools
            continue
        if not declared:
            continue
        if kind == "result":
            close(sequence)
            continue
        if kind != "stream_event" or event.get("parent_tool_use_id"):
            continue
        inner = event.get("event")
        if not isinstance(inner, dict):
            continue
        step, index = inner.get("type"), inner.get("index")
        if step == "content_block_start":
            block = inner.get("content_block")
            block = block if isinstance(block, dict) else {}
            if block.get("type") == "text":
                blocks[index] = {"kind": "text"}
            elif block.get("type") == "tool_use":
                close(sequence)
                if block.get("name") == delivery_tool:
                    blocks[index] = {"kind": "delivery", "json": []}
                else:
                    blocks[index] = {"kind": "tool"}
                    separate(sequence)
        elif step == "content_block_delta":
            delta = inner.get("delta")
            delta = delta if isinstance(delta, dict) else {}
            state = blocks.get(index) or {}
            if delta.get("type") == "text_delta" and state.get("kind") == "text":
                text = delta.get("text")
                if not isinstance(text, str) or not text or text_only:
                    continue
                if not envelope_open:
                    separate(sequence)
                    chunk(sequence, native_text_envelope_open("eligible"))
                    envelope_open = pending_part = True
                chunk(sequence, json.dumps(text, ensure_ascii=False)[1:-1])
            elif delta.get("type") == "input_json_delta" and state.get("kind") == "delivery":
                state["json"].append(str(delta.get("partial_json") or ""))
        elif step == "content_block_stop":
            state = blocks.pop(index, None) or {}
            if state.get("kind") != "delivery":
                continue
            try:
                content = json.loads("".join(state["json"]) or "{}").get("content")
            except (TypeError, ValueError, AttributeError):
                content = None
            if not isinstance(content, str):
                continue
            separate(sequence)
            chunk(sequence, native_text_envelope(content, "skip"))
            pending_part = text_only = True
    return updates if declared else None


def _native_public_updates(profile: str, stdout: str) -> list[tuple[int, dict, Any]] | None:
    """Normalize declared native message identities, never commentary or prose."""
    profile = _native_event_profile(profile)
    if profile == "claude-code":
        return _claude_native_text_updates(stdout)
    session_id = ""
    turn_id = ""
    items: dict[str, dict] = {}
    current_item = ""
    updates = []
    for sequence, line in enumerate(str(stdout or "").splitlines(), 1):
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == ("grok.session.started" if profile == "grok-build" else "thread.started"):
            identity = event.get("session_id" if profile == "grok-build" else "thread_id")
            if session_id or not isinstance(identity, str) or not identity:
                return None
            session_id = identity
            continue
        if profile == "grok-build":
            if kind == "grok.session.update" and session_id and event.get("session_id") == session_id:
                update = event.get("update")
                if isinstance(update, dict):
                    updates.append((sequence, update, event.get("meta")))
            continue
        if kind == "turn.started":
            if not session_id or event.get("thread_id") != session_id or turn_id:
                return None
            turn_id = event.get("turn_id")
            if not isinstance(turn_id, str) or not turn_id:
                return None
            continue
        if (not session_id or not turn_id or event.get("thread_id") != session_id
                or event.get("turn_id") != turn_id or kind not in {
                    "codex.message.started", "codex.message.delta", "codex.message.completed"}):
            continue
        item_id = event.get("item_id")
        if not isinstance(item_id, str) or not item_id:
            return None
        if kind == "codex.message.started":
            if item_id in items:
                return None
            items[item_id] = {"phase": event.get("phase"), "text": "", "complete": False}
            continue
        state = items.get(item_id)
        if not state:
            return None
        if state["complete"]:
            continue
        if kind == "codex.message.delta":
            if state["phase"] != "final_answer" or event.get("phase") != "final_answer":
                return None
            text = event.get("delta")
        else:
            if state["phase"] not in {None, "final_answer"} or event.get("phase") not in {None, "final_answer"}:
                continue
            authoritative = event.get("text")
            if not isinstance(authoritative, str) or not authoritative.startswith(state["text"]):
                return None
            text = authoritative[len(state["text"]):]
            state["complete"] = True
        if not isinstance(text, str):
            return None
        if current_item and item_id != current_item:
            if not items[current_item]["complete"]:
                return None
            updates.append((sequence, {"sessionUpdate": "tool_call"}, None))
        current_item = item_id
        state["text"] += text
        updates.append((sequence, {"sessionUpdate": "agent_message_chunk",
                                  "content": {"type": "text", "text": text}}, None))
    return updates if session_id else None


def _native_spoken_content(profile: str, stdout: str, graph_control: Any,
                           delivery_control: Any) -> dict[str, Any] | None:
    """Use the same public envelope owner for bound ACP and Codex final items."""
    profile = _native_event_profile(profile)
    if profile not in {"grok-build", "codex-cli", "claude-code"} or not delivery_control:
        return None
    updates = _native_public_updates(profile, stdout)
    if updates is None:
        return None
    parts = NativeConversationParts(graph_control, delivery_control)
    candidate = None
    completed_parts: dict[int, int] = {}
    completed_dispositions: dict[int, dict[str, Any]] = {}
    presentation_parts: dict[int, dict[str, Any]] = {}
    for sequence, update, meta in updates:
        try:
            parts.update(update, meta)
        except ValueError:
            return None
        if update.get("sessionUpdate") == "tool_call":
            continue
        content = update.get("content")
        if (update.get("sessionUpdate") != "agent_message_chunk" or not isinstance(content, dict)
                or content.get("type") != "text" or not isinstance(content.get("text"), str)):
            continue
        try:
            prefix = parts.prefix()
        except ValueError:
            return None
        if prefix is None:
            continue
        text = "\n\n".join([*parts.parts, *([] if prefix.get("duplicate") else [prefix["text"]])])
        # Terminal sanitation is the public projection owner. A citation suffix
        # needs its native source receipt, so only the preceding prose is stable
        # before terminal reconciliation. Do not emit provider-private markers.
        full_text = text
        artifact = _PRIVATE_CITATION_WRAPPER_RE.search(text)
        if artifact:
            text = text[:artifact.start()]
        file_link_start = _mutable_native_file_link_start(text, incomplete=not prefix["complete"])
        if file_link_start is not None:
            text = text[:file_link_start]
        word_boundary = bool(text and text[-1].isspace()) or prefix["complete"]
        # Preserve canonical leading bytes; only the unfinished trailing tail waits.
        text = _sanitize_user_visible_text(text).rstrip()
        if text:
            # Completion belongs to this validated public envelope, not a sentence
            # or the entire run. A mutable file/citation projection cannot seal it.
            if (prefix["complete"] and artifact is None and file_link_start is None
                    and text == _sanitize_user_visible_text(full_text).rstrip()):
                try:
                    envelope = json.loads("".join(parts.current))
                except (TypeError, ValueError):
                    envelope = None
                if (prefix["delivery_disposition"]["audio"] == "eligible"
                        and isinstance(envelope, dict) and envelope.get("type") in {"assistant_response", "tool_call"}
                        and not prefix.get("duplicate")):
                    completed_parts[parts.part_index] = len(text)
                    completed_dispositions[parts.part_index] = prefix["delivery_disposition"]
                if isinstance(envelope, dict) and envelope.get("type") in {"assistant_response", "tool_call"}:
                    presentation_parts[parts.part_index] = {"part_index": parts.part_index,
                        "text_end": len(text), "delivery_disposition": prefix["delivery_disposition"]}
            candidate = {"sequence": sequence, "text": text, "part_complete": prefix["complete"],
                         "word_boundary": word_boundary,
                         "completed_parts": [{"part_index": index, "text_end": end}
                             for index, end in completed_parts.items() if end <= len(text)],
                         "completed_part_dispositions": completed_dispositions,
                         "presentation_parts": list(presentation_parts.values()),
                         "delivery_disposition": prefix["delivery_disposition"]}
    return candidate


def _native_terminal_text(profile: str, stdout: str, graph_control: Any = None,
                          delivery_control: Any = None, response_contract: Any = None) -> str | None:
    """Keep a completed empty authored terminal distinct from an absent terminal."""
    profile = _native_event_profile(profile)
    private_state = private_machine_state_output_schema(response_contract) is not None

    assistant_parts: list[str] = []
    result_parts: list[str] = []
    codex_last_item_text: str | None = None
    codex_terminal_text: str | None = None
    codex_authored_parts: list[str] = []
    grok_session_id = ""
    grok_results: list[str] = []
    claude_result_seen = False
    for raw_line in str(stdout or "").splitlines():
        try:
            event = json.loads(raw_line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        if profile == "grok-build":
            if event.get("type") == "grok.session.started":
                session_id = event.get("session_id")
                if not isinstance(session_id, str) or not session_id or grok_session_id:
                    return None
                grok_session_id = session_id
            elif event.get("type") == "grok.result":
                if (not grok_session_id or event.get("session_id") != grok_session_id
                        or event.get("stop_reason") != "end_turn"
                        or not isinstance(event.get("output"), str)):
                    return None
                grok_results.append(event["output"])
            continue
        if profile == "codex-cli":
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            event_type = event.get("type")
            if event_type == "turn.failed":
                return None
            if event_type == "turn.started":
                codex_authored_parts = []
            if (event_type in {"turn.started", "item.started"}
                    or (event_type == "item.updated" and item.get("type") != "agent_message")):
                codex_last_item_text = None
                codex_terminal_text = None
            elif event_type == "item.completed":
                codex_last_item_text = (
                    item["text"]
                    if item.get("type") == "agent_message" and isinstance(item.get("text"), str)
                    else None
                )
                codex_terminal_text = None
                if codex_last_item_text is not None:
                    codex_authored_parts.append(codex_last_item_text)
            elif event_type == "turn.completed":
                codex_terminal_text = codex_last_item_text
            continue
        if profile != "claude-code":
            continue
        if event.get("is_api_error_message") is True or event.get("is_error") is True:
            continue
        if event.get("type") == "stream_event":
            continue
        if event.get("type") == "result":
            claude_result_seen = True
            text = str(event.get("result") or "")
            if text.strip():
                result_parts.append(text)
            continue
        if event.get("type") != "assistant":
            continue
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        content = message.get("content") if isinstance(message.get("content"), list) else []
        text = "".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
        if text.strip():
            assistant_parts.append(text)
    # Every harness answers with its user-facing report, as worker results do: the narration
    # before a FINAL REPORT section, and the marker itself, are not part of the reply.
    if profile == "claude-code" and normalized_messaging_delivery_control(delivery_control):
        updates = _claude_native_text_updates(stdout)
        if updates is not None:
            # Native text delivery: the same projection that streamed the speech owns the terminal.
            if not claude_result_seen:
                return None
            authored = NativeConversationParts(graph_control, delivery_control)
            try:
                for _sequence, update, meta in updates:
                    authored.update(update, meta)
                return authored.finish() or native_text_envelope("", "skip")
            except ValueError:
                return None
    if profile == "claude-code":
        # Each Claude `result` ends one authored turn. A later turn (one a finished background
        # task starts, for example) may refer to an earlier one, so the reply carries every turn.
        return "\n\n".join(part if private_state else _select_user_facing_agent_output([part])
                           for part in result_parts) or None
    if profile == "codex-cli" and codex_terminal_text is not None:
        if normalized_messaging_delivery_control(delivery_control):
            terminal = parse_conversation_output(codex_terminal_text, graph_control, delivery_control)
            choice = terminal.get("delivery_disposition") or {}
            if (terminal.get("type") == "assistant_response" and not terminal.get("content", "").strip()
                    and choice.get("valid") is True and choice.get("audio") == "skip"):
                public_parts = []
                dispositions = []
                for raw in codex_authored_parts[:-1]:
                    try:
                        authored = parse_conversation_output(raw, graph_control, delivery_control)
                    except ValueError:
                        continue
                    disposition = authored.get("delivery_disposition") or {}
                    if (authored.get("type") == "assistant_response" and authored.get("content", "").strip()
                            and disposition.get("valid") is True):
                        public_parts.append(authored["content"])
                        dispositions.append(disposition)
                return ordered_conversation_output(public_parts, codex_terminal_text,
                    graph_control, delivery_control, part_dispositions=dispositions)
        return codex_terminal_text if private_state else _select_user_facing_agent_output([codex_terminal_text])
    if profile == "grok-build" and len(grok_results) == 1:
        return (grok_results[0] if private_state else _select_user_facing_agent_output(grok_results)) or None
    return None


def native_safety_stop(profile: str, stdout: str) -> dict[str, str] | None:
    """The AI provider's own safety check stopped a response in this native run: its typed ``refusal`` stop in
    Claude's stream, with the category it gives. Read only from the stream's fields, never from any text."""
    if profile != "claude-code":
        return None
    for raw_line in str(stdout or "").splitlines():
        try:
            event = json.loads(raw_line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        stop = None
        if event.get("type") == "stream_event" and isinstance(event.get("event"), dict):
            inner = event["event"]
            if inner.get("type") == "message_delta" and isinstance(inner.get("delta"), dict):
                stop = inner["delta"]
        elif event.get("type") == "assistant" and isinstance(event.get("message"), dict):
            stop = event["message"]
        if stop and stop.get("stop_reason") == "refusal":
            details = stop.get("stop_details") if isinstance(stop.get("stop_details"), dict) else {}
            return {"category": str(details.get("category") or "")[:40]}
    return None


def _native_visible_text(profile: str, stdout: str) -> str:
    """Extract only user-visible assistant text from complete native JSONL events."""

    return _native_terminal_text(profile, stdout) or ""


def _native_commentary_events(log: str, run: dict[str, Any]) -> list[dict[str, Any]]:
    """Project complete public commentary separately from final/voice output."""
    run_id, attempt_id = str(run.get("run_id") or ""), str(run.get("active_attempt_id") or "")
    if not run_id or not attempt_id:
        return []
    events = []
    for line in log.splitlines():
        try:
            event = json.loads(line)
            payload = event["payload"]
            parts = payload["content"]
            if (event.get("type") != "response_item" or payload.get("type") != "message"
                    or payload.get("role") != "assistant" or payload.get("phase") != "commentary"
                    or not event.get("native_turn_id") or not event.get("native_item_id")
                    or not isinstance(parts, list) or not parts
                    or not all(isinstance(part, dict) and part.get("type") == "output_text"
                               and isinstance(part.get("text"), str) for part in parts)):
                continue
            text = "".join(part["text"] for part in parts)
            if not text.strip():
                continue
            identity = json.dumps([run_id, attempt_id, event["native_turn_id"], event["native_item_id"]],
                                  ensure_ascii=False, separators=(",", ":"))
            progress_id = hashlib.sha256(identity.encode()).hexdigest()
            events.append({"source_event_id": progress_id, "run_id": run_id, "attempt_id": attempt_id,
                           "progress_id": progress_id, "progress_digest": "sha256:" + hashlib.sha256(text.encode()).hexdigest(),
                           "progress_text": text})
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return events


def _provider_log_worker(worker: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    """Bind native evidence to the persisted exact attempt of this run."""
    attempt_id = str(run.get("active_attempt_id") or "").strip()
    return {**worker, "_provider_activity_attempt_id": attempt_id} if attempt_id else worker


def _claude_usage_totals(value: Any) -> dict[str, int] | None:
    """Normalize one Claude usage object; cache creation buckets are alternatives, not sums."""
    if not isinstance(value, dict):
        return None
    def count(item: Any) -> int | None:
        if isinstance(item, bool) or not isinstance(item, (int, str)):
            return None
        try:
            result = int(item)
        except ValueError:
            return None
        return result if result >= 0 else None
    if "prompt_tokens" in value:
        prompt = count(value["prompt_tokens"])
    elif any(key in value for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "cache_creation")):
        creation = value.get("cache_creation_input_tokens", 0)
        if "cache_creation_input_tokens" not in value and isinstance(value.get("cache_creation"), dict):
            nested = value["cache_creation"]
            buckets = [count(nested.get(key, 0)) for key in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")]
            creation = sum(buckets) if all(item is not None for item in buckets) else None
        buckets = [count(value.get("input_tokens", 0)), count(value.get("cache_read_input_tokens", 0)), count(creation)]
        prompt = sum(buckets) if all(item is not None for item in buckets) else None
    else:
        return None
    output = count(value.get("output_tokens", value.get("completion_tokens", 0)))
    if prompt is None or output is None or not (prompt or output):
        return None
    return {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output}


def _native_usage(profile: str, stdout: str) -> dict[str, int] | None:
    profile = _native_event_profile(profile)
    if profile == "codex-cli":
        usage = _codex_usage_from_output(str(stdout or ""))
        if not usage:
            return None
        prompt_tokens = sum(usage[key] for key in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
        ))
        completion_tokens = usage["output_tokens"]
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
    latest: dict[str, Any] | None = None
    for raw_line in str(stdout or "").splitlines():
        try:
            event = json.loads(raw_line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        candidate = event.get("usage")
        if isinstance(candidate, dict):
            latest = candidate
    if not latest:
        return None
    if profile == "claude-code":
        return _claude_usage_totals(latest)
    prompt_tokens = int(
        latest.get("input_tokens")
        or latest.get("prompt_tokens")
        or 0
    )
    completion_tokens = int(
        latest.get("output_tokens")
        or latest.get("completion_tokens")
        or 0
    )
    if prompt_tokens <= 0 and completion_tokens <= 0:
        return None
    return {
        "prompt_tokens": max(0, prompt_tokens),
        "completion_tokens": max(0, completion_tokens),
        "total_tokens": max(0, prompt_tokens) + max(0, completion_tokens),
    }


def _native_context_usage(
    profile: str, stdout: str, billing_usage: dict[str, int] | None, *, context_window: int,
) -> tuple[dict[str, int] | None, str]:
    if profile == "claude-code":
        assistant_usage = None
        terminal_usage = None
        for line in str(stdout or "").splitlines():
            try:
                event = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "assistant" and isinstance(event.get("message"), dict):
                assistant_usage = event["message"].get("usage")
            elif event.get("type") == "result" and isinstance(event.get("usage"), dict):
                terminal_usage = event["usage"]
        iterations = terminal_usage.get("iterations") if isinstance(terminal_usage, dict) else None
        last_iteration = next((item for item in reversed(iterations) if isinstance(item, dict)
            and item.get("type", "message") == "message"), None) if isinstance(iterations, list) else None
        cached_run = isinstance(terminal_usage, dict) and any(
            key in terminal_usage for key in ("cache_read_input_tokens", "cache_creation_input_tokens", "cache_creation"))
        for response_usage in (last_iteration, assistant_usage):
            # A legacy partial snapshot cannot disprove cache usage measured for the run.
            partial_cache = (cached_run and isinstance(response_usage, dict)
                and "prompt_tokens" not in response_usage and not any(key in response_usage
                    for key in ("cache_read_input_tokens", "cache_creation_input_tokens", "cache_creation")))
            measured = None if partial_cache else _claude_usage_totals(response_usage)
            if (measured and measured["prompt_tokens"] > 0 and (billing_usage is None or
                    (measured["prompt_tokens"] <= billing_usage["prompt_tokens"] and
                     measured["completion_tokens"] <= billing_usage["completion_tokens"]))):
                return measured, "native_prompt_tokens"
        # Aggregate accounting sums requests. It bounds context but is not the last prompt.
        bound = billing_usage if billing_usage and billing_usage.get("prompt_tokens", 0) > 0 else (
            {"prompt_tokens": context_window, "completion_tokens": 0, "total_tokens": context_window}
            if context_window > 0 else None)
        return bound, "native_prompt_tokens_upper_bound"
    if profile not in DIRECT_PROFILES:
        if profile == "codex-cli" and billing_usage:
            for line in reversed(str(stdout or "").splitlines()):
                try:
                    event = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") in {"turn.started", "turn.failed"}:
                    break
                if event.get("type") != "turn.completed":
                    continue
                window = event.get("context_window_tokens")
                if type(window) is int and window > 0:
                    return {**billing_usage, "context_window_tokens": window}, "native_prompt_tokens"
                break
        return billing_usage, "native_prompt_tokens"
    terminal = None
    for line in reversed(str(stdout or "").splitlines()):
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(event, dict) and event.get("type") == "grok.result":
            terminal = event
            break
    measured = terminal.get("context_usage") if isinstance(terminal, dict) else None
    unmeasured_tools = isinstance(measured, dict) and measured.get("unmeasured_tool_results") is True
    if (isinstance(measured, dict) and not unmeasured_tools and terminal.get("executor") == "direct"
            and measured.get("source") == "sdk_last_response"):
        prompt, output = measured.get("input_tokens"), measured.get("output_tokens")
        if (type(prompt) is int and prompt > 0 and type(output) is int and output >= 0
                and (billing_usage is None or (prompt <= billing_usage["prompt_tokens"]
                    and output <= billing_usage["completion_tokens"]))):
            return {"prompt_tokens": prompt, "completion_tokens": output,
                    "total_tokens": prompt + output}, "native_prompt_tokens"
    # Run usage sums its request inputs, so it is only an upper bound on the last
    # materialized request. An absent bound uses the selected window, never zero.
    upper_bound = billing_usage if not unmeasured_tools and billing_usage and billing_usage.get("prompt_tokens", 0) > 0 else (
        {"prompt_tokens": context_window, "completion_tokens": 0, "total_tokens": context_window}
        if context_window > 0 else None
    )
    return upper_bound, "native_prompt_tokens_upper_bound"


def _native_log_excluded_prefix_bytes(stdout: str) -> int:
    first_line = str(stdout or "").splitlines()[0] if str(stdout or "") else ""
    try:
        event = json.loads(first_line)
    except (json.JSONDecodeError, TypeError):
        return 0
    if not isinstance(event, dict) or event.get("type") != "glasshive.log_compacted":
        return 0
    try:
        return max(0, int(event.get("excluded_prefix_bytes") or 0))
    except (TypeError, ValueError):
        return 0


def _activity_status(value: Any) -> str:
    status = str(value or "").strip().lower()
    return status if status in {"started", "running", "completed", "failed", "cancelled"} else ""


def _public_connected_tool_task(value: Any) -> str:
    """Return a bounded product-language operation without broker/provider plumbing."""

    raw = value if isinstance(value, str) else ""
    candidate = raw.strip()
    if not candidate:
        return "connected operation"
    if "_mcp_" in candidate:
        candidate = candidate.split("_mcp_", 1)[0]
    for delimiter in ("__", "/", ":"):
        if delimiter in candidate:
            candidate = candidate.rsplit(delimiter, 1)[-1]
    candidate = re.sub(r"[^A-Za-z0-9]+", " ", candidate).strip().lower()
    if not candidate:
        return "connected operation"
    return candidate[:80].rstrip()

def _connected_tool_activity_summary(task: str, status: str) -> str:
    action = {
        "started": "invoked",
        "running": "running",
        "completed": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
    }.get(status, "used")
    return f"Connected tool {action}: {task}."

def _native_tool_result_failed(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    if "Err" in result or "err" in result:
        return True
    ok = result.get("Ok", result.get("ok"))
    envelope = ok if isinstance(ok, dict) else result
    structured = envelope.get("structured_content", envelope.get("structuredContent"))
    structured = structured if isinstance(structured, dict) else {}
    failure_statuses = {"blocked", "cancelled", "denied", "error", "failed", "rejected"}
    envelope_status = str(envelope.get("status") or "").strip().lower()
    structured_status = str(structured.get("status") or "").strip().lower()
    if envelope_status in failure_statuses or structured_status in failure_statuses:
        return True
    if (
        envelope.get("isError") is True
        or envelope.get("is_error") is True
        or envelope.get("success") is False
        or structured.get("isError") is True
        or structured.get("is_error") is True
        or structured.get("success") is False
    ):
        return True
    if (
        envelope.get("isError") is False
        or envelope.get("is_error") is False
        or envelope.get("success") is True
        or structured.get("isError") is False
        or structured.get("is_error") is False
        or structured.get("success") is True
    ):
        return False
    if (
        ("error" in envelope and envelope.get("error") not in (None, "", False))
        or ("error" in structured and structured.get("error") not in (None, "", False))
    ):
        return True
    for block in envelope.get("content") or []:
        if not isinstance(block, dict) or str(block.get("type") or "") != "text":
            continue
        text = str(block.get("text") or "")
        if (
            re.search(r"\b\d+ validation errors? for call\b", text, re.IGNORECASE)
            and re.search(r"\[type=[a-z_]+", text, re.IGNORECASE)
            and "errors.pydantic.dev/" in text
        ):
            return True
    return False

_PUBLIC_ACTIVITY_PAYLOAD_KEYS = ("tool", "task", "status")


def _public_activity_delta_fields(event: dict[str, Any]) -> dict[str, Any]:
    """Structured, public-safe activity identity for the chat stream.

    The reasoning channel already carries the human summary; clients that must react to what
    happened (for example a connected tool that completed and will deliver later) need the
    event kind and the bounded public tool fields, never native payloads, arguments, or ids.
    """
    event_type = str(event.get("event_type") or "").strip()
    if not event_type:
        return {}
    try:
        payload = json.loads(str(event.get("payload_json") or "{}"))
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    activity: dict[str, Any] = {"event": event_type}
    for key in _PUBLIC_ACTIVITY_PAYLOAD_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            activity[key] = value.strip()[:80]
    # Typed anchor: only a GlassHive run-dispatching tool delivers a deferred Worker callback.
    if payload.get("expects_deferred_callback") is True:
        activity["expects_deferred_callback"] = True
    # Ride the provider-specific namespace that the OpenAI-compatible client adapters preserve
    # into the message chunk (`additional_kwargs.provider_specific_fields`); a bespoke top-level
    # delta key is dropped by those adapters before the host can read it.
    return {"provider_specific_fields": {"viventium": {"activity": activity}}}


def _normalized_harness_activity(profile: str, stdout: str) -> list[dict[str, Any]]:
    """Convert native JSONL into safe observable steps, never model chain-of-thought or tool inputs."""
    profile = _native_event_profile(profile)

    normalized: list[dict[str, Any]] = []
    codex_terminal_tool_calls: set[str] = set()
    absolute_offset = 0
    for raw_segment in str(stdout or "").splitlines(keepends=True):
        raw_line = raw_segment.rstrip("\r\n")
        try:
            event = json.loads(raw_line)
        except (json.JSONDecodeError, TypeError):
            absolute_offset += len(raw_segment.encode("utf-8"))
            continue
        if not isinstance(event, dict):
            absolute_offset += len(raw_segment.encode("utf-8"))
            continue
        if event.get("type") == "glasshive.log_compacted":
            absolute_offset = _native_log_excluded_prefix_bytes(raw_line)
            continue
        source_line_id = hashlib.sha256(
            f"{absolute_offset}:".encode() + raw_line.encode("utf-8")
        ).hexdigest()[:20]
        absolute_offset += len(raw_segment.encode("utf-8"))

        if profile == "codex-cli":
            if str(event.get("type") or "") == "event_msg":
                payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                payload_type = str(payload.get("type") or "").strip().lower()
                if payload_type in {"mcp_tool_call_begin", "mcp_tool_call_end"}:
                    invocation = (
                        payload.get("invocation")
                        if isinstance(payload.get("invocation"), dict)
                        else {}
                    )
                    raw_tool = invocation.get("tool") or payload.get("tool")
                    task = _public_connected_tool_task(raw_tool)
                    deferred_callback = connected_tool_expects_deferred_callback(
                        raw_tool, server=invocation.get("server")
                    )
                    call_id = str(payload.get("call_id") or "").strip()
                    status = (
                        "failed"
                        if payload_type == "mcp_tool_call_end"
                        and _native_tool_result_failed(payload.get("result"))
                        else "completed"
                        if payload_type == "mcp_tool_call_end"
                        else "started"
                    )
                    if status in {"completed", "failed", "cancelled"} and call_id:
                        if call_id in codex_terminal_tool_calls:
                            continue
                        codex_terminal_tool_calls.add(call_id)
                    normalized.append(
                        {
                            "event_type": "tool",
                            "summary": _connected_tool_activity_summary(task, status),
                            "payload": {
                                "source_event_id": f"codex-cli:{source_line_id}:0",
                                "tool": "connected_tool",
                                "task": task,
                                "status": status,
                                **({"expects_deferred_callback": True} if deferred_callback else {}),
                            },
                        }
                    )
                continue
            if str(event.get("type") or "") != "item.completed":
                continue
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            item_type = str(item.get("type") or "").strip().lower()
            event_type = ""
            summary = ""
            payload: dict[str, Any] = {}
            if item_type == "reasoning":
                event_type = "reasoning-summary"
                summary = "The harness completed a reasoning step."
            elif item_type in {"todo_list", "plan"}:
                event_type = "plan"
                summary = "The harness updated its plan."
                entries = item.get("items") or item.get("steps") or []
                if isinstance(entries, list):
                    payload["step_count"] = len(entries)
            elif item_type == "command_execution":
                event_type = "tool"
                summary = "The harness ran a shell command."
                payload["tool"] = "shell"
                status = _activity_status(item.get("status"))
                if status:
                    payload["status"] = status
                if isinstance(item.get("exit_code"), int):
                    payload["exit_code"] = item["exit_code"]
            elif item_type in {"mcp_tool_call", "dynamic_tool_call"}:
                event_type = "tool"
                raw_tool = item.get("tool") or item.get("name")
                task = _public_connected_tool_task(raw_tool)
                item_server = item.get("server")
                status = (
                    "failed"
                    if _native_tool_result_failed(item.get("result"))
                    else _activity_status(item.get("status"))
                )
                if not status:
                    status = "failed" if item.get("error") else "completed"
                summary = _connected_tool_activity_summary(task, status)
                payload["tool"] = "connected_tool"
                payload["task"] = task
                payload["status"] = status
                if connected_tool_expects_deferred_callback(raw_tool, server=item_server):
                    payload["expects_deferred_callback"] = True
            elif item_type in {"web_search", "web_search_call"}:
                event_type = "tool"
                summary = "The harness searched the web."
                payload["tool"] = "web_search"
            elif item_type in {"file_change", "file_changes"}:
                event_type = "file"
                summary = "The harness updated workspace files."
                payload["tool"] = "file"
                changes = item.get("changes") or []
                if isinstance(changes, list):
                    payload["change_count"] = len(changes)
                status = _activity_status(item.get("status"))
                if status:
                    payload["status"] = status
            if event_type:
                if payload.get("tool") == "connected_tool" and payload.get("status") in {
                    "completed",
                    "failed",
                    "cancelled",
                }:
                    call_id = str(item.get("call_id") or item.get("id") or "").strip()
                    if call_id:
                        if call_id in codex_terminal_tool_calls:
                            continue
                        codex_terminal_tool_calls.add(call_id)
                normalized.append(
                    {
                        "event_type": event_type,
                        "summary": summary,
                        "payload": {
                            "source_event_id": f"codex-cli:{source_line_id}:0",
                            **payload,
                        },
                    }
                )
            continue

        if profile != "claude-code" or str(event.get("type") or "") != "assistant":
            continue
        if event.get("is_api_error_message") is True or event.get("is_error") is True:
            continue
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        content = message.get("content") if isinstance(message.get("content"), list) else []
        for content_index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "")
            if block_type in {"text", "thinking"}:
                value = block.get(block_type)
                if isinstance(value, str) and value.strip():
                    normalized.append({
                        "event_type": "authored-response" if block_type == "text" else "reasoning-summary",
                        "summary": "The harness authored response text." if block_type == "text"
                            else "The harness completed a reasoning step.",
                        "payload": {"source_event_id": f"claude-code:{source_line_id}:{content_index}"},
                    })
                continue
            if block_type != "tool_use":
                continue
            tool_name = str(block.get("name") or "").strip().lower()
            if tool_name in {"edit", "multiedit", "write", "notebookedit", "read", "glob", "grep"}:
                event_type = "file"
                summary = "The harness used a file tool."
                tool_category = "file"
            elif tool_name in {"websearch", "webfetch"}:
                event_type = "tool"
                summary = "The harness used a web tool."
                tool_category = "web_search"
            elif tool_name in {"bash", "shell"}:
                event_type = "tool"
                summary = "The harness ran a shell command."
                tool_category = "shell"
            else:
                event_type = "tool"
                summary = "The harness used a connected tool."
                tool_category = "connected_tool"
            claude_payload: dict[str, Any] = {
                "source_event_id": f"claude-code:{source_line_id}:{content_index}",
                "tool": tool_category,
            }
            if tool_category == "connected_tool" and connected_tool_expects_deferred_callback(
                block.get("name")
            ):
                claude_payload["expects_deferred_callback"] = True
            normalized.append(
                {
                    "event_type": event_type,
                    "summary": summary,
                    "payload": claude_payload,
                }
            )
    return normalized


def _codex_async_question_content(stdout: str, content: str) -> str:
    """Carry accepted native conversational questions, not permission or worker ACKs."""
    calls: dict[str, dict[str, Any]] = {}
    outputs: dict[str, Any] = {}
    invalid: set[str] = set()
    for line in stdout.splitlines():
        try:
            event = json.loads(line, object_pairs_hook=_unique_json_object)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "glasshive.tool_evidence_unavailable":
            return content
        payload = event.get("payload")
        if event.get("type") != "response_item" or not isinstance(payload, dict):
            continue
        call_id = payload.get("call_id")
        if not isinstance(call_id, str) or not call_id or len(call_id) > 256:
            continue
        if payload.get("type") == "function_call":
            if call_id in calls:
                invalid.add(call_id)
            calls[call_id] = payload
        elif payload.get("type") == "function_call_output":
            if call_id in outputs or call_id not in calls:
                invalid.add(call_id)
            outputs[call_id] = payload.get("output")
    blocks: list[str] = []
    count = 0
    for call_id, call in calls.items():
        if call_id in invalid or call.get("name") != "request_user_input_async":
            continue
        try:
            accepted = json.loads(outputs.get(call_id), object_pairs_hook=_unique_json_object)
            arguments = json.loads(call.get("arguments"), object_pairs_hook=_unique_json_object)
        except (ValueError, TypeError):
            continue
        if accepted != {"accepted": True} or accepted.get("accepted") is not True:
            continue
        if not isinstance(arguments, dict) or set(arguments) != {"questions"}:
            continue
        questions = arguments["questions"]
        if not isinstance(questions, list) or not 1 <= len(questions) <= 16:
            continue
        selected: list[str] = []
        for question in questions:
            if (not isinstance(question, dict) or set(question) - {"title", "options"}
                    or not isinstance(question.get("title"), str)
                    or not question["title"].strip() or len(question["title"]) > 8000):
                break
            options = question.get("options")
            if options is not None and (not isinstance(options, list) or not 1 <= len(options) <= 16
                    or any(not isinstance(option, str) or not option.strip() or len(option) > 160
                           for option in options) or len(set(options)) != len(options)):
                break
            text = _sanitize_user_visible_text(_redact_text(question["title"])).strip()
            labels = [_sanitize_user_visible_text(_redact_text(option)).strip() for option in options or []]
            if not text or any(not label for label in labels):
                break
            selected.append("\n".join([text, *(f"- {label}" for label in labels)]))
        else:
            count += len(selected)
            if count > 16:
                return content
            blocks.extend(block for block in selected if block not in blocks)
    presentation = "\n\n".join(blocks)
    if len(presentation.encode("utf-8")) > 8000:
        return content
    suffix = [block for block in blocks if block not in content]
    return "\n\n".join([content, *suffix]) if content else "\n\n".join(suffix)


def _native_tool_evidence(profile: str, stdout: str) -> dict[str, Any]:
    """Project only this run's native tool records, with the existing replay output bounds."""
    profile = _native_event_profile(profile)
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    pending: dict[str, dict[str, Any]] = {}
    grok_session_id = ""
    remaining = CONVERSATION_REPLAY_MAX_BYTES_DEFAULT
    omitted_results = 0

    def bounded(value: Any) -> dict[str, Any]:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        clean = _redact_text(text)
        encoded = clean.encode("utf-8")
        content, clipped = _clip_utf8(clean, CONVERSATION_TOOL_RESULT_MAX_BYTES)
        return {"text": content, "bytes": len(encoded), "sha256": hashlib.sha256(encoded).hexdigest(),
                "redacted": clean != text,
                "omitted_bytes": len(encoded) - len(content.encode("utf-8")) if clipped else 0}

    def append(call_id: str, name: str, arguments: Any, output: Any, status: str,
               exit_code: int | None = None) -> None:
        nonlocal remaining, omitted_results
        if call_id and call_id in seen:
            return
        seen.add(call_id)
        if (not call_id or not name or len(call_id) > 256 or len(name) > 256
                or status not in {"completed", "failed", "cancelled"}):
            omitted_results += 1
            return
        result = {"id": call_id, "name": name, "status": status,
                  "arguments": bounded(arguments), "output": bounded(output)}
        if exit_code is not None:
            result["exit_code"] = exit_code
        size = len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
        if size > remaining:
            omitted_results += 1
            return
        results.append(result)
        remaining -= size

    for line in str(stdout or "").splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        if profile == "grok-build":
            if event.get("type") == "grok.session.started":
                supplied = event.get("session_id")
                if grok_session_id or not isinstance(supplied, str) or not supplied:
                    return {"results": [], "omitted_results": len(results) + len(pending) + 1,
                            "excluded_log_prefix_bytes": _native_log_excluded_prefix_bytes(stdout)}
                grok_session_id = supplied
                continue
            if event.get("type") != "grok.session.update":
                continue
            update = event.get("update")
            if not isinstance(update, dict) or update.get("sessionUpdate") not in {"tool_call", "tool_call_update"}:
                continue
            if not grok_session_id:
                if update.get("status") in {"completed", "failed", "cancelled"}:
                    omitted_results += 1
                continue
            if event.get("session_id") != grok_session_id:
                continue
            call_id = update.get("toolCallId")
            if not isinstance(call_id, str) or not call_id or len(call_id) > 256:
                if update.get("status") in {"completed", "failed", "cancelled"}:
                    omitted_results += 1
                continue
            if call_id in seen:
                continue
            call = pending.setdefault(call_id, {})
            meta = update.get("_meta")
            tool = meta.get("x.ai/tool") if isinstance(meta, dict) else None
            if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                name = tool["name"]
                if "name" in call and call["name"] != name:
                    call["identity_conflict"] = True
                call["name"] = name
            if "rawInput" in update:
                call["arguments"] = update["rawInput"]
            elif isinstance(tool, dict) and "input" in tool:
                call["arguments"] = tool["input"]
            status = update.get("status")
            if status not in {"completed", "failed", "cancelled"}:
                continue
            pending.pop(call_id)
            if (call.get("identity_conflict") or not call.get("name")
                    or "arguments" not in call or "rawOutput" not in update):
                seen.add(call_id)
                omitted_results += 1
                continue
            output = update["rawOutput"]
            observed_result = output
            if isinstance(output, dict) and output.get("type") == "MCP":
                native_result = output.get("output")
                if isinstance(native_result, dict) and "ErrorOutput" in native_result:
                    status = "failed"
                elif isinstance(native_result, dict) and "OkayOutput" in native_result:
                    observed_result = native_result["OkayOutput"]
                    if isinstance(observed_result, str):
                        try:
                            observed_result = json.loads(observed_result)
                        except (ValueError, TypeError):
                            pass
            exit_code = output.get("exit_code") if isinstance(output, dict) else None
            exit_code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None
            if status == "completed" and (_native_tool_result_failed(observed_result)
                    or exit_code not in (None, 0) or isinstance(output, dict) and output.get("timed_out") is True):
                status = "failed"
            append(call_id, call["name"], call["arguments"], output, status, exit_code)
        elif profile == "codex-cli" and event.get("type") == "item.completed":
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            kind = item.get("type")
            call_id = str(item.get("call_id") or item.get("id") or "")
            if kind == "command_execution":
                append(call_id, kind, {"command": item.get("command")}, item.get("aggregated_output", ""),
                       "failed" if item.get("exit_code") not in (None, 0) else str(item.get("status") or "completed"),
                       item.get("exit_code") if isinstance(item.get("exit_code"), int) else None)
            elif kind in {"mcp_tool_call", "dynamic_tool_call"}:
                name = str(item.get("tool") or item.get("name") or "")
                server = str(item.get("server") or "")
                append(call_id, f"{server}/{name}" if server else name, item.get("arguments", {}),
                       (item["result"] if "result" in item else {"error": item.get("error")}), "failed" if item.get("error") or _native_tool_result_failed(item.get("result"))
                       else str(item.get("status") or "completed"))
            elif kind in {"web_search", "web_search_call"}:
                output = {key: item[key] for key in ("sources", "result") if key in item}
                if output:
                    append(call_id, kind, {"query": item.get("query"), "action": item.get("action")},
                           output, _activity_status(item.get("status")) or "completed")
                else:
                    omitted_results += 1
            elif kind in {"file_change", "file_changes"}:
                append(call_id, kind, {}, {"changes": item.get("changes", [])},
                       _activity_status(item.get("status")) or "completed")
        elif profile == "codex-cli" and event.get("type") == "event_msg":
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            if payload.get("type") != "mcp_tool_call_end":
                continue
            invocation = payload.get("invocation") if isinstance(payload.get("invocation"), dict) else {}
            name = str(invocation.get("tool") or payload.get("tool") or "")
            server = str(invocation.get("server") or "")
            append(str(payload.get("call_id") or ""), f"{server}/{name}" if server else name,
                   invocation.get("arguments", {}), payload.get("result"),
                   "failed" if _native_tool_result_failed(payload.get("result")) else "completed")
        elif profile == "codex-cli" and event.get("type") == "response_item":
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            kind = payload.get("type")
            call_id = str(payload.get("call_id") or "")
            if kind in {"custom_tool_call", "function_call"} and call_id:
                pending[call_id] = payload
            elif kind in {"custom_tool_call_output", "function_call_output"}:
                call = pending.pop(call_id, None)
                if call and "output" in payload:
                    append(call_id, str(call.get("name") or ""),
                           call.get("input") if "input" in call else call.get("arguments", {}),
                           payload["output"], "failed" if (
                               _native_tool_result_failed(payload)
                               or _native_tool_result_failed(payload["output"]))
                           else str(call.get("status") or "completed"))
                else:
                    omitted_results += 1
        elif event.get("type") == "glasshive.tool_evidence_unavailable":
            omitted_results += 1
        elif profile == "claude-code":
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
                if not isinstance(block, dict):
                    continue
                if event.get("type") == "assistant" and block.get("type") == "tool_use":
                    pending[str(block.get("id") or "")] = block
                elif event.get("type") == "user" and block.get("type") == "tool_result":
                    call_id = str(block.get("tool_use_id") or "")
                    call = pending.pop(call_id, None)
                    if call:
                        append(call_id, str(call.get("name") or ""), call.get("input", {}),
                               block.get("content", ""), "failed" if block.get("is_error") else "completed")
    return {"results": results, "omitted_results": omitted_results + len(pending),
            "excluded_log_prefix_bytes": _native_log_excluded_prefix_bytes(stdout)}


def _is_transient_store_contention(error: BaseException) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    return (isinstance(error, sqlite3.OperationalError) and isinstance(code, int)
            and (code & 0xff) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})


def _provider_admission_event(payload, phase, started_ns, *, status="completed", identity=None):
    if started_ns is None:
        return
    turn_id, invocation_id = identity or (
        getattr(payload.metadata, "message_id", ""),
        getattr(payload.metadata, "native_invocation_id", ""),
    )
    native_timing_event(
        "provider_admission_" + phase,
        turnHash=native_timing_hash("turn", turn_id),
        invocationHash=native_timing_hash("invocation", invocation_id),
        status=status, durationMs=(time.monotonic_ns() - started_ns) / 1_000_000,
    )


@contextmanager
def _provider_admission_phase(payload, phase, *, identity=None):
    started_ns = time.monotonic_ns() if native_timing_enabled() else None
    status = "failed"
    try:
        yield
        status = "completed"
    finally:
        _provider_admission_event(payload, phase, started_ns, status=status, identity=identity)


class ConversationProvider:
    def __init__(self, store: Store, service: WorkersProjectsService) -> None:
        self.store = store
        self.service = service
        # The provider runs as one local API process. Serialize session reservation and request
        # creation so concurrent transport retries cannot create orphan workers before SQLite's
        # idempotency uniqueness check runs.
        self._start_lock = threading.RLock()
        # Starts for one durable conversation are serialized, while unrelated
        # conversations proceed independently. SQLite still owns idempotency
        # uniqueness and admission conflicts across processes.
        self._session_start_locks: dict[tuple[str, ...], threading.RLock] = {}
        self._session_start_locks_guard = threading.Lock()
        self._request_local_bundles: dict[str, dict[str, Any]] = {}
        self._request_local_bundles_lock = threading.Lock()
        self._sync_lock = threading.RLock()
        self._detached_reconciliation_lock = threading.Lock()
        self._detached_reconciliations: set[str] = set()
        self._detached_reconciliation_thread: threading.Thread | None = None
        self._detached_reconciliation_stop = threading.Event()
        self._retention_thread: threading.Thread | None = None
        self._last_retention_monotonic = 0.0
        self.service.set_provider_request_reconciler(
            self._reconcile_terminal_provider_requests
        )
        self.service.set_provider_run_start_fence(self._fence_native_run_start)
        self._apply_retention_policy()
        self._reconcile_terminal_provider_requests("")
        self._resume_nonterminal_request_reconciliation()

    def _reconcile_terminal_provider_requests(
        self,
        run_id: str,
        *,
        limit: int = 64,
    ) -> int:
        """Settle or resume provider projections after their native run stopped."""

        if str(run_id or "").strip():
            request_record = self.store.get_provider_request_for_run(str(run_id))
            if request_record and bool(request_record.get("restore_hold")):
                return 0
            run = self.store.get_run(str(run_id))
            request_state = str((request_record or {}).get("state") or "")
            terminal_activity_exists = bool(
                request_record
                and request_state in TERMINAL_REQUEST_STATES
                and any(
                    str(item.get("event_type") or "") == request_state
                    for item in self.store.list_provider_activity(
                        str(request_record["request_id"])
                    )
                )
            )
            pending = (
                [request_record]
                if request_record
                and run
                and str(run.get("state") or "")
                in {*TERMINAL_RUN_STATES, "needs_input"}
                and (
                    request_state not in TERMINAL_REQUEST_STATES
                    or not terminal_activity_exists
                )
                else []
            )
            if pending and str(run.get("state") or "") == "failed":
                activity_types = {
                    str(item.get("event_type") or "")
                    for item in self.store.list_provider_activity(
                        str(request_record["request_id"])
                    )
                }
                if self._context_recovery_eligible(
                    request_record,
                    run,
                    activity_types,
                ) or self._serial_fallback_eligible(
                    request_record,
                    run,
                    activity_types,
                ):
                    pending = []
        else:
            try:
                pending = self.store.list_provider_requests_pending_terminal_reconciliation(
                    limit=limit
                )
            except (OSError, RuntimeError, ValueError):
                return 0
        reconciled = 0
        for request_record in pending:
            before_run_id = str(request_record.get("run_id") or "")
            try:
                result = self._sync(request_record)
            except Exception as exc:
                LOGGER.warning(
                    "provider_terminal_reconciliation_failed request_id_sha256=%s error_type=%s",
                    hashlib.sha256(
                        str(request_record.get("request_id") or "").encode("utf-8")
                    ).hexdigest()[:16],
                    type(exc).__name__,
                )
                continue
            if (
                str(result.get("state") or "") in TERMINAL_REQUEST_STATES
                or str(result.get("run_id") or "") != before_run_id
            ):
                reconciled += 1
        return reconciled

    def _resume_nonterminal_request_reconciliation(self) -> None:
        """Reconnect durable provider requests to their native runs after an API restart."""

        try:
            records = self.store.list_provider_requests_by_state({"queued", "running"}, limit=500)
            records += self.store.list_provider_completed_without_response(limit=500)
        except (OSError, RuntimeError, ValueError):
            return
        for record in records:
            if bool(record.get("restore_hold")):
                continue
            request_id = str(record.get("request_id") or "").strip()
            if request_id:
                self._ensure_detached_reconciliation(request_id)

    def _apply_retention_policy(self) -> None:
        """Bound private provider state without ever pruning an active conversation turn."""

        try:
            request_days = max(
                1,
                int(os.environ.get("GLASSHIVE_PROVIDER_REQUEST_RETENTION_DAYS", "30") or "30"),
            )
            session_days = max(
                request_days,
                int(os.environ.get("GLASSHIVE_PROVIDER_SESSION_RETENTION_DAYS", "90") or "90"),
            )
        except ValueError:
            request_days, session_days = 30, 90

        now = datetime.now(UTC)
        request_cutoff = (now - timedelta(days=request_days)).isoformat()
        session_cutoff = (now - timedelta(days=session_days)).isoformat()
        try:
            self.store.prune_terminal_provider_requests(updated_before=request_cutoff)
            stale_sessions = self.store.list_stale_provider_sessions(updated_before=session_cutoff)
            for session in stale_sessions:
                if self._detached_reconciliation_stop.is_set():
                    break
                self._prune_idle_session(session, session_cutoff)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            # Retention is housekeeping and must not make the authenticated provider unavailable.
            LOGGER.warning("provider_retention_failed error_type=%s", type(exc).__name__)
        finally:
            self._last_retention_monotonic = time.monotonic()

    def _prune_idle_session(self, session: dict[str, Any], cutoff: str) -> None:
        key = tuple(str(session.get(field) or "") for field in (
            "tenant_id", "owner_id", "conversation_id", "agent_id", "actor_kind", "origin",
        ))
        lock = self._session_identity_lock(key)
        if not lock.acquire(blocking=False):
            return
        try:
            session_id, worker_id = str(session["session_id"]), str(session["worker_id"])
            # A request may have reused this session since the sweep took its snapshot.
            if not self.store.provider_session_retention_eligible(
                session_id=session_id, worker_id=worker_id, updated_before=cutoff,
            ):
                return
            worker = self.store.get_worker(worker_id)
            if worker and worker.get("state") != "terminated":
                if self.service.terminate_worker(worker_id, _only_if_idle=True).get("state") != "terminated":
                    return
            self.store.delete_provider_sessions([session_id])
        finally:
            lock.release()

    def _maybe_apply_retention_policy(self) -> None:
        try:
            interval = max(
                60,
                int(os.environ.get("GLASSHIVE_PROVIDER_RETENTION_INTERVAL_SECONDS", "3600") or "3600"),
            )
        except ValueError:
            interval = 3600
        if time.monotonic() - self._last_retention_monotonic < interval:
            return
        with self._detached_reconciliation_lock:
            if (
                self._detached_reconciliation_stop.is_set()
                or (self._retention_thread is not None and self._retention_thread.is_alive())
                or time.monotonic() - self._last_retention_monotonic < interval
            ):
                return
            # Coalesce requests without using the native execution pool or delaying admission.
            self._retention_thread = threading.Thread(
                target=self._apply_retention_policy, daemon=True, name="glasshive-provider-retention",
            )
            try:
                self._retention_thread.start()
            except RuntimeError as exc:
                self._retention_thread = None
                self._last_retention_monotonic = time.monotonic()
                LOGGER.warning("provider_retention_start_failed error_type=%s", type(exc).__name__)

    def _selected_grok_model(self, tenant_id: str = "local", owner_id: str = "") -> HarnessModel | None:
        try:
            selected, _ = selected_grok_model(getattr(self, "store", None), tenant_id, owner_id)
        except ModelConfigurationRequired:
            return None
        return _configured_grok_conversation_model(selected)

    def models_payload(
        self, *, tenant_id: str = "local", owner_id: str = "", check_readiness: bool = False,
    ) -> dict[str, Any]:
        configured_grok = self._selected_grok_model(tenant_id, owner_id)
        models = list(GLASSHIVE_MODELS.values())
        models.extend(self._bedrock_models(tenant_id, owner_id))
        if configured_grok is not None and configured_grok.id not in GLASSHIVE_MODELS:
            models.append(configured_grok)
        # Discovery describes model contracts, not live account authentication. Starting every
        # native harness here delays unrelated metadata consumers and does not prove that the
        # account selected for a later request can run. Connections and admission own that check.
        readiness_by_profile = {}
        if check_readiness:
            for model in models:
                if model.harness_profile not in readiness_by_profile:
                    readiness_by_profile[model.harness_profile] = _harness_readiness(model.harness_profile)
        unchecked = {
            "status": "not_checked",
            "detail": "Catalog metadata only; account and runtime readiness are checked separately.",
        }
        return {"object": "list", "data": [
            model.api_payload(readiness=readiness_by_profile.get(model.harness_profile, unchecked))
            for model in models
        ]}

    def _bedrock_models(self, tenant_id: str, owner_id: str) -> list[HarnessModel]:
        control = getattr(getattr(self, "service", None), "control_plane_store", None)
        from .bedrock_connections import declared_conversation_models
        return declared_conversation_models(control, tenant_id, owner_id)

    def _model(self, model_id: str, *, tenant_id: str = "local", owner_id: str = "",
               trusted_history: bool = False) -> HarnessModel:
        clean_id = str(model_id or "").strip()
        model = GLASSHIVE_MODELS.get(clean_id)
        if model is not None:
            return model
        declared_bedrock = next((item for item in self._bedrock_models(tenant_id, owner_id) if item.id == clean_id), None)
        if declared_bedrock is not None:
            return declared_bedrock
        configured_grok = self._selected_grok_model(tenant_id, owner_id)
        if trusted_history and clean_id.startswith("grok-build:"):
            historical = _configured_grok_conversation_model(clean_id.removeprefix("grok-build:"))
            if historical is not None:
                return historical
        model = configured_grok if configured_grok is not None and configured_grok.id == clean_id else None
        # Discovery may use the service catalog. A turn must use the selected worker's
        # actual ACP account options; optional Fast absence selects Standard before output.
        if model is None:
            if clean_id.startswith("grok-build:") and configured_grok is None:
                raise ModelConfigurationRequired("Choose an exact Grok model in Connections, or set --model grok-build=<id> when starting xPerfect.")
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported GlassHive model '{model_id}'. Select an exact ID from GET /v1/models.",
            )
        return model

    def _effort(self, payload: ChatCompletionRequest, model: HarnessModel) -> str:
        effort = str(payload.reasoning_effort or model.recommended_effort).strip().lower()
        if effort not in model.effort_choices:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported effort '{effort}' for {model.id}; choose one of {', '.join(model.effort_choices)}.",
            )
        return effort

    def _assert_duplicate_request_authority(
        self,
        request_record: dict[str, Any],
        payload: ChatCompletionRequest,
        model: HarnessModel,
        effort: str,
    ) -> None:
        """Fail closed before replaying any retained request, including rows without a run."""
        try:
            decision = json.loads(str(request_record.get("replay_decision_json") or "{}"))
        except (TypeError, ValueError):
            decision = {}
        stored_authority = (
            str(decision.get("request_authority_sha256") or "").strip()
            if isinstance(decision, dict)
            else ""
        )
        session_id = str(request_record.get("session_id") or "").strip()
        if not stored_authority or not session_id:
            raise HTTPException(
                status_code=409,
                detail="The request authority is unavailable; use a new logical turn",
            )
        current_authority = self._request_authority_sha256(
            payload,
            model,
            effort,
            session_id=session_id,
        )
        if not hmac.compare_digest(stored_authority, current_authority):
            raise HTTPException(
                status_code=409,
                detail="The request authority changed; use a new logical turn",
            )

    def _worker_file_delivery_bundle(self, bundle: dict[str, Any], worker: dict[str, Any]) -> dict[str, Any]:
        resolver = getattr(self.service.runtime, "provider_file_delivery_roots", None)
        if (str(worker.get("execution_mode") or "host") != "host"
                or _native_tools_disabled(bundle) or not callable(resolver)):
            return bundle
        roots = resolver(worker)
        if roots is None:
            return bundle
        bundle = dict(bundle)
        bundle["developer_instructions"] = _pin_developer_instruction_tail(
            _merge_developer_instructions(
                str(bundle.get("application_developer_instructions") or ""),
                _bootstrap_developer_instructions(bundle, str(worker.get("profile") or "")),
                _conversation_file_delivery_instructions(bundle, None, roots),
            ),
            str(bundle.get("declared_developer_instruction_tail") or ""),
        )
        return bundle

    def _native_bundle(
        self,
        payload: ChatCompletionRequest,
        model: HarnessModel,
        effort: str,
        *,
        graph_control: Any = _GRAPH_CONTROL_UNSET,
        project_completed_graph: bool = True,
    ) -> dict[str, Any]:
        incoming = dict(payload.metadata.bootstrap_bundle or {})
        _require_native_access_support(
            payload.metadata.glasshive_options.access, model,
            native_tools_disabled=_native_tools_disabled(incoming),
        )
        incoming_env = (
            dict(incoming.get("env"))
            if isinstance(incoming.get("env"), dict)
            else {}
        )
        # Invocation authority is memory-only; the stable worker bundle carries descriptors.
        incoming_env.pop("GLASSHIVE_CAPABILITY_BROKER_TOKEN", None)
        incoming_env.pop(GLASSHIVE_PROVIDER_SESSION_MODE_ENV, None)
        incoming_env.pop(GLASSHIVE_PROVIDER_SESSION_EPOCH_ENV, None)
        if payload.metadata.provider_session_mode == "stateless":
            incoming_env[GLASSHIVE_PROVIDER_SESSION_MODE_ENV] = "stateless"
        effort_env = (
            {"WPR_CODEX_CLI_REASONING_EFFORT": effort}
            if model.harness_profile in {"codex-cli", "direct-openai"} else
            {"WPR_CLAUDE_CODE_EFFORT": effort}
            if model.harness_profile in {"claude-code", "direct-anthropic"} else
            {"WPR_GROK_REASONING_EFFORT": effort}
            if model.harness_profile in {"grok-build", "direct-xai"} and effort != "default" else {}
        )
        bootstrap_instructions = _bootstrap_developer_instructions(
            incoming, model.harness_profile
        )
        application_instructions = _developer_instruction_snapshot(payload)
        declared_tail = (
            str(payload.metadata.developer_instruction_tail or "").strip()
            if application_instructions
            else ""
        )
        if graph_control is _GRAPH_CONTROL_UNSET:
            try:
                graph_control_builder = getattr(self, "_graph_transfer_control", None)
                if callable(graph_control_builder):
                    agent_builder_control = graph_control_builder(
                        payload,
                        project_completed_graph=project_completed_graph,
                    )
                else:
                    agent_builder_control = graph_transfer_control(
                        payload.tools,
                        payload.tool_choice,
                    )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            agent_builder_control = copy.deepcopy(graph_control)
        incoming_capabilities = incoming.get("provider_capabilities")
        native_tools = not (
            isinstance(incoming_capabilities, dict)
            and incoming_capabilities.get("native_tools") is False
        )
        if not native_tools and model.harness_profile not in {"codex-cli", "grok-build", "claude-code", *DIRECT_PROFILES}:
            raise HTTPException(status_code=400, detail="Native tool restriction is unsupported by this harness")
        reuse_process = isinstance(incoming_capabilities, dict) and incoming_capabilities.get("conversation_process_reuse") is True
        if reuse_process and (native_tools or model.harness_profile != "claude-code"
                              or payload.metadata.provider_session_mode != "persistent"):
            raise HTTPException(status_code=400, detail="Retained native conversations require a supported coordination-only persistent route")
        if not native_tools and not reuse_process:
            incoming_env[GLASSHIVE_PROVIDER_SESSION_MODE_ENV] = "stateless"
        # An Expert's speaking Queen keeps her session and her own tools, with every
        # built-in file, shell and web tool off.
        coordination_only = (isinstance(incoming_capabilities, dict)
                             and incoming_capabilities.get("coordination_only") is True)
        if coordination_only and not native_tools:
            raise HTTPException(status_code=400, detail="A coordination-only turn keeps its own tool server")
        # Only Claude Code can switch off its built-in tools while keeping its own tool server.
        # Another speaking harness (a Codex Queen, or a backup) keeps its tools; that difference is shown.
        coordination_only = coordination_only and model.harness_profile == "claude-code"
        provider_capabilities = {
            "self_delegation": False,
            "native_tools": native_tools,
            **({"conversation_process_reuse": True} if reuse_process else {}),
            **({"coordination_only": True} if coordination_only else {}),
        }
        private_contract = _private_machine_state_response_contract(payload.metadata)
        if private_machine_state_output_schema(private_contract) is not None:
            provider_capabilities["response_contract"] = private_contract
        delivery_control = messaging_delivery_control(
            audio_eligible=payload.metadata.audio_eligible,
        )
        if agent_builder_control:
            provider_capabilities.update(
                {
                    "graph_control_transport": "openai_tool_call",
                    "graph_control_tools": [
                        tool["name"] for tool in agent_builder_control.get("tools", [])
                    ],
                }
            )
        if delivery_control:
            provider_capabilities["messaging_delivery_control"] = "structured_output"
        bundle = {
            **incoming,
            "run_mode": "conversation",
            "surface": payload.metadata.surface,
            # Capacity follows authenticated invocation identity, not prompt/model labels.
            "conversation_origin": {"actor_kind": payload.metadata.actor_kind,
                                    "origin": payload.metadata.origin},
            "provider_model": model.native_model,
            "access_mode": payload.metadata.glasshive_options.access,
            # Mutable application authority stays in Codex's native developer role. It must never
            # be flattened into the user-authored conversation instruction.
            "application_developer_instructions": application_instructions,
            "declared_developer_instruction_tail": declared_tail,
            "env": {**incoming_env, **effort_env},
            "provider_capabilities": provider_capabilities,
        }
        # Per-invocation file authority lives only in the saved request contract.
        bundle.pop("authorized_result_files", None)
        bundle.pop("direct_core_state", None)
        state_projection = _direct_core_state_projection(payload, model)
        if state_projection is not None:
            bundle["direct_core_state"] = state_projection
        bundle.pop("direct_core_archive", None)
        archive_projection = _direct_core_archive_projection(payload, model)
        if archive_projection is not None:
            bundle["direct_core_archive"] = archive_projection
        if model.harness_profile in DIRECT_PROFILES:
            settings = dict(incoming.get("direct_model_settings") or {})
            for key in ("temperature", "top_p", "parallel_tool_calls", "presence_penalty", "frequency_penalty", "seed"):
                value = getattr(payload, key)
                if value is not None:
                    settings[key] = value
            limit = payload.max_completion_tokens if payload.max_completion_tokens is not None else payload.max_tokens
            if limit is not None:
                settings["max_tokens"] = limit
            if payload.stop is not None:
                settings["stop_sequences"] = [payload.stop] if isinstance(payload.stop, str) else payload.stop
            if payload.service_tier is not None:
                settings["service_tier"] = payload.service_tier
            bundle["direct_model_settings"] = settings
        # Speed is an explicit native turn option, separate from model/effort.
        bundle.pop("service_tier", None)
        if model.harness_profile == "codex-cli" and payload.service_tier is not None:
            tier = payload.service_tier
            if not tier or not tier.isascii() or not tier.replace("_", "").isalnum():
                raise HTTPException(status_code=400, detail="Invalid native service tier")
            bundle["service_tier"] = "priority" if tier == "fast" else tier
        origin_scope = payload.metadata.allowed_ai_origin_scope
        connection_id = _selected_foreground_account_id(bundle, origin_scope, model)
        if connection_id:
            # A configured ID is not account authority. Resolve it through the
            # authenticated owner's account store before any native start.
            control_plane = getattr(self.service, "control_plane_store", None)
            account = (
                control_plane.get_provider_account_record(
                    account_id=connection_id,
                    tenant_id=str(payload.metadata.tenant_id or "local"),
                    owner_id=str(payload.metadata.owner_id or ""),
                )
                if control_plane is not None else None
            )
            if account is None:
                raise HTTPException(
                    status_code=409,
                    detail="Selected foreground provider account is unavailable",
                )
            bundle["connection_id"] = connection_id
            bundle["provider_account"] = {
                "policy": "personal_required",
                "account_id": connection_id,
            }
        bundle["developer_instructions"] = _developer_instruction_snapshot(
            payload,
            bootstrap_instructions,
            _conversation_file_delivery_instructions(bundle, origin_scope),
        )
        projected = (
            self._projected_request_uploads(payload) if self is not None else []
        )
        if projected:
            bundle["files"] = merge_projected_upload_files(bundle.get("files"), projected)
        # This descriptor is authored from this authenticated request's image bytes.
        # A caller-supplied bootstrap path never grants a native image read.
        bundle.pop("native_input_images", None)
        try:
            inline_images = project_inline_image_files(payload.messages, archive=True)
            current_images = project_inline_image_files(_current_image_messages(payload))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        existing_files = bundle.get("files") if isinstance(bundle.get("files"), list) else []
        existing_files = [item for item in existing_files if not (
            isinstance(item, dict) and str(item.get("path") or "").startswith("uploads/native-images/")
        )]
        if inline_images:
            provider_capabilities["native_image_output"] = "artifact_sha256"
            bundle["files"] = [*existing_files, *inline_images]
            bundle["native_input_images"] = [
                {key: item[key] for key in ("path", "type", "sha256", "bytes")}
                for item in current_images
            ]
        elif "files" in bundle:
            bundle["files"] = existing_files
        if agent_builder_control:
            bundle["agent_builder_control"] = agent_builder_control
        else:
            bundle.pop("agent_builder_control", None)
        if delivery_control:
            bundle["messaging_delivery_control"] = delivery_control
        else:
            bundle.pop("messaging_delivery_control", None)
        return bundle

    def _graph_transfer_tools(
        self,
        payload: ChatCompletionRequest,
    ) -> list[dict[str, Any]] | None:
        """Project completed graph targets out of this exact admitted turn family.

        The durable provider request family is the existing idempotency boundary.  Scope the
        historical read to the already-authenticated provider session and, when Core supplies
        it, the exact snapshot/turn authority.  A retry keeps its own admitted request envelope;
        only a new graph child can see the completed-target exclusion.
        """

        if payload.metadata is None:
            return payload.tools
        explicit_key = str(
            payload.metadata.idempotency_key or payload.metadata.message_id or ""
        ).strip()
        if not explicit_key:
            return payload.tools
        store = getattr(self, "store", None)
        if store is None:
            return payload.tools
        get_session = getattr(store, "get_provider_session", None)
        list_family = getattr(
            store, "list_provider_requests_by_idempotency_family", None
        )
        if not callable(get_session) or not callable(list_family):
            return payload.tools
        session = get_session(
            tenant_id=str(payload.metadata.tenant_id or "local"),
            owner_id=str(payload.metadata.owner_id or ""),
            conversation_id=str(payload.metadata.conversation_id or ""),
            agent_id=str(payload.metadata.agent_id or ""),
            actor_kind=str(payload.metadata.actor_kind or "external_user"),
            origin=str(payload.metadata.origin or "interactive"),
        )
        if not session:
            return payload.tools
        family_base = _versioned_idempotency_key(
            _base_idempotency_key(payload),
            audio_eligible=bool(payload.metadata.audio_eligible),
        )
        current_key = _idempotency_key(payload)
        current_stable = payload.metadata.main_context_protocol == "main_context_v1" and (
            payload.metadata.main_context_owner == "core"
        )
        scope_keys = (
            "main_context_protocol",
            "main_context_owner",
            "main_context_snapshot_sha256",
            "context_epoch",
            "logical_turn_id",
            "logical_turn_revision",
        )
        scoped: list[dict[str, Any]] = []
        for record in list_family(
            tenant_id=str(payload.metadata.tenant_id or "local"),
            owner_id=str(payload.metadata.owner_id or ""),
            base_idempotency_key=family_base,
        ):
            # The request being retried already owns its admitted envelope. Recomputing its
            # control from a later terminal receipt would make an exact replay authoritative.
            if str(record.get("idempotency_key") or "") == current_key:
                continue
            if str(record.get("session_id") or "") != str(session.get("session_id") or ""):
                continue
            try:
                decision = json.loads(str(record.get("replay_decision_json") or "{}"))
            except (TypeError, ValueError):
                continue
            if not isinstance(decision, dict):
                continue
            record_stable = (
                str(decision.get("main_context_protocol") or "") == "main_context_v1"
                and str(decision.get("main_context_owner") or "") == "core"
            )
            if current_stable:
                if not record_stable or any(
                    str(decision.get(key) or "")
                    != str(
                        getattr(
                            payload.metadata,
                            "main_context_epoch" if key == "context_epoch" else key,
                            "",
                        )
                        or ""
                    )
                    for key in scope_keys
                ):
                    continue
            elif record_stable:
                # An unbound/legacy request must never inherit a Core-owned completion.
                continue
            scoped.append(record)
        completed = _completed_graph_transfer_names(store, scoped)
        return _without_completed_graph_transfers(payload.tools, completed)

    def _graph_transfer_control(
        self,
        payload: ChatCompletionRequest,
        *,
        project_completed_graph: bool = True,
    ) -> dict[str, Any] | None:
        # Coordinators use their signed work controls. A host's legacy synchronous
        # graph must not add a second action menu beside that role's MCP catalog.
        bootstrap_bundle = payload.metadata.bootstrap_bundle if payload.metadata else None
        coordination = (bootstrap_bundle or {}).get("conversation_tool_mode") == "coordination"
        tools = [] if coordination else (
            self._graph_transfer_tools(payload)
            if project_completed_graph
            else payload.tools
        )
        return graph_transfer_control(tools, payload.tool_choice)

    @staticmethod
    def _session_manifest(session: dict[str, Any] | None) -> dict[str, Any]:
        try:
            value = json.loads(str((session or {}).get("context_manifest_json") or "{}"))
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _native_occupancy_projection(
        model: HarnessModel,
        manifest: dict[str, Any],
        decision: dict[str, Any],
    ) -> dict[str, Any]:
        """Project the next native prompt from the last measured prompt and this delta."""

        previous_prompt_tokens = max(
            0, int(manifest.get("latest_native_prompt_tokens") or 0)
        )
        observed = manifest.get("observed_chars_per_token")
        try:
            chars_per_token = _normalized_chars_per_token(float(observed))
        except (TypeError, ValueError):
            chars_per_token = CONVERSATION_DEFAULT_CHARS_PER_TOKEN
        seed_tokens = (math.ceil(max(0, int(manifest.get("native_context_seed_bytes") or 0)) / chars_per_token)
            if previous_prompt_tokens == 0 else 0)
        instruction_bytes = max(0, int(decision.get("instruction_bytes") or 0))
        admitted_delta_tokens = max(
            1, math.ceil(instruction_bytes / chars_per_token)
        ) if instruction_bytes else 0
        projected_input_tokens = max(
            admitted_delta_tokens,
            int(decision.get("projected_input_tokens") or 0),
        )
        carrier_overhead_tokens = max(
            0, projected_input_tokens - admitted_delta_tokens
        )
        output_reserve_tokens = max(
            0, int(decision.get("output_reserve_tokens") or 0)
        )
        effective_window, observed_window_valid = _effective_native_context_window(model, manifest)
        trigger_tokens = int(effective_window * CONVERSATION_COMPACTION_TRIGGER_RATIO)
        projected_occupancy_tokens = (
            previous_prompt_tokens
            + seed_tokens
            + admitted_delta_tokens
            + carrier_overhead_tokens
            + output_reserve_tokens
        )
        if previous_prompt_tokens <= 0 and not seed_tokens:
            state = "unmeasured"
        elif projected_occupancy_tokens >= trigger_tokens:
            state = "pressure"
        else:
            state = "healthy"
        return {
            "version": 1,
            "state": state,
            "previous_native_prompt_tokens": previous_prompt_tokens,
            "retained_tool_seed_tokens": seed_tokens,
            "admitted_delta_tokens": admitted_delta_tokens,
            "carrier_overhead_tokens": carrier_overhead_tokens,
            "output_reserve_tokens": output_reserve_tokens,
            "projected_occupancy_tokens": projected_occupancy_tokens,
            "trigger_tokens": trigger_tokens,
            "effective_context_window_tokens": effective_window,
            "context_window_source": "native_observed" if observed_window_valid else "model_catalog",
            "chars_per_token": chars_per_token,
            "measurement_scope": str(
                manifest.get("native_occupancy_scope")
                or manifest.get("usage_calibration_scope")
                or "unmeasured_native_prompt"
            ),
        }

    @staticmethod
    def _native_source_coverage_proven(
        session_manifest: dict[str, Any],
        admission_state: dict[str, Any],
        visible_keys: dict[int, str],
        *,
        new_native_session: bool,
    ) -> bool:
        """Prove that the current payload carries the session's accepted source keys."""

        if new_native_session:
            return True
        persisted_keys = {
            str(value)
            for value in list(session_manifest.get("accepted_visible_message_keys") or [])
            if str(value).strip()
        }
        persisted_keys.update(
            str(value)
            for value in list(
                (admission_state or {}).get("accepted_visible_message_keys") or []
            )
            if str(value).strip()
        )
        current_keys = {str(value) for value in visible_keys.values() if str(value).strip()}
        # The content digest is part of every durable visible-message key. A matching
        # message id with changed content is not proof that the previously admitted
        # source survived. A completed response has historically also left a bare
        # response key; accept that legacy marker only when its durable content-key
        # companion is present. A bare key without that companion remains unproven.
        def has_content_digest(key: str) -> bool:
            suffix = key.rsplit(":", 1)[-1]
            return len(suffix) == 64 and all(
                character in "0123456789abcdef" for character in suffix
            )

        persisted_keys = {
            key
            for key in persisted_keys
            if has_content_digest(key)
            or not any(
                candidate != key
                and candidate.startswith(f"{key}:")
                and has_content_digest(candidate)
                for candidate in persisted_keys
            )
        }
        return bool(persisted_keys) and persisted_keys.issubset(current_keys)

    def _native_tool_evidence_coverage_proven(
        self,
        session: dict[str, Any],
        session_manifest: dict[str, Any],
        *, direct_replay_proof: dict[str, Any] | None = None,
    ) -> bool:
        """Keep the native epoch when an older authorized run has unreplayed tool evidence.

        Visible message keys do not represent completed native tools.  Read the existing
        terminal run logs for every accepted request in the current native epoch. If a
        bounded tool projection exists but the new payload has no typed replay carrier for
        it, defer the rotation so the old native context remains recoverable.  This deliberately
        does not add a second history ledger or copy raw tool output into the prompt.
        """

        previous_request_id = str(
            session_manifest.get("last_accepted_request_id")
            or session_manifest.get("last_request_id")
            or ""
        ).strip()
        if not previous_request_id:
            return True
        previous = self.store.get_provider_request(previous_request_id)
        if not previous:
            return False
        if (
            str(previous.get("session_id") or "") != str(session.get("session_id") or "")
            or str(previous.get("tenant_id") or "local") != str(session.get("tenant_id") or "local")
            or str(previous.get("owner_id") or "") != str(session.get("owner_id") or "")
            or str(previous.get("state") or "") not in TERMINAL_REQUEST_STATES
        ):
            return False
        tool_collector = getattr(self.service.runtime, "provider_tool_evidence_log", None)
        activity_collector = getattr(self.service.runtime, "provider_activity_log", None)
        collector = tool_collector or activity_collector
        if not callable(collector):
            return False
        accepted_advancements = {
            str(value)
            for value in list(session_manifest.get("accepted_advancement_keys") or [])
            if str(value).strip()
        }
        list_session = getattr(
            self.store, "list_provider_session_requests_for_native_coverage", None
        )
        if not callable(list_session):
            return False
        try:
            requests, complete = list_session(
                str(session.get("session_id") or ""),
                tenant_id=str(session.get("tenant_id") or "local"),
                owner_id=str(session.get("owner_id") or ""),
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            return False
        if not complete or not any(
            str(record.get("request_id") or "") == previous_request_id
            for record in requests
        ):
            return False
        current_epoch = str(session_manifest.get("native_context_epoch") or "")
        found_advancements: set[str] = set()
        candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for record in requests:
            try:
                decision = json.loads(str(record.get("replay_decision_json") or "{}"))
            except (json.JSONDecodeError, TypeError):
                return False
            if not isinstance(decision, dict):
                return False
            if str(record.get("state") or "") in TERMINAL_REQUEST_STATES:
                found_advancements.add(str(decision.get("advancement_key") or ""))
            record_epoch = str(decision.get("native_context_epoch") or "")
            if str(record.get("request_id") or "") == previous_request_id and record_epoch != current_epoch:
                return False
            if record_epoch != current_epoch:
                continue
            if str(record.get("run_id") or "").strip():
                if str(record.get("state") or "") not in TERMINAL_REQUEST_STATES or record.get("restore_hold"):
                    return False
                candidates.append((record, decision))
        if not accepted_advancements.issubset(found_advancements):
            return False
        worker_id = str(session.get("worker_id") or "")
        worker = self.store.get_worker(worker_id, owner_id=str(session.get("owner_id") or ""))
        if not worker:
            return False
        direct_replay = None
        if str(worker.get("profile") or "") in DIRECT_PROFILES:
            if self.store.list_nonterminal_runs_for_worker(worker_id):
                return False
            resolver = getattr(self.service.runtime, "provider_context_replay", None)
            try:
                direct_replay = resolver(worker) if callable(resolver) else None
            except (OSError, RuntimeError, ValueError, TypeError):
                return False
            if not isinstance(direct_replay, dict) or direct_replay.get("source_epoch") != current_epoch:
                return False
            if direct_replay_proof is not None:
                direct_replay_proof.update(direct_replay)
        for candidate, decision in candidates:
            run_id = str(candidate.get("run_id") or "").strip()
            run = self.store.get_run(run_id)
            if (
                not run
                or str(run.get("worker_id") or "") != worker_id
                or str(run.get("state") or "") not in TERMINAL_RUN_STATES
            ):
                return False
            try:
                kwargs = (
                    {"instruction_sha256": str(decision.get("instruction_sha256") or "")}
                    if callable(tool_collector)
                    else {}
                )
                profile, stdout = collector(_provider_log_worker(worker, run), run_id, **kwargs)
            except (OSError, RuntimeError, ValueError, TypeError):
                return False
            if str(profile or "") not in {"codex-cli", "claude-code", *DIRECT_PROFILES} or not str(stdout or "").strip():
                return False
            evidence = _native_tool_evidence(str(profile), str(stdout))
            if str(profile or "") in DIRECT_PROFILES:
                if direct_replay is None or any(
                    result.get("id") not in direct_replay["tool_call_ids"]
                    for result in evidence.get("results", [])
                ):
                    return False
            elif evidence.get("results"):
                return False
            if (
                int(evidence.get("omitted_results") or 0) > 0
                or int(evidence.get("excluded_log_prefix_bytes") or 0) > 0
                or not _native_visible_text(str(profile), str(stdout))
            ):
                return False
        return True

    def _advance_native_context_epoch_for_pressure(
        self,
        session: dict[str, Any],
        payload: ChatCompletionRequest,
        model: HarnessModel,
        effort: str,
        manifest: dict[str, Any],
        *, direct_replay_proof: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Advance the existing private native epoch without replacing its worker."""

        response_key = f"msg:{payload.metadata.message_id}" if payload.metadata.message_id else ""
        transition_key = str(
            payload.metadata.message_id or payload.metadata.idempotency_key or ""
        )
        old_epoch = str(manifest.get("native_context_epoch") or "")
        generation = max(0, int(manifest.get("context_generation") or 0)) + 1
        new_epoch = hashlib.sha256(
            json.dumps(
                [session["session_id"], old_epoch, transition_key, generation],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        bundle = self._native_bundle(payload, model, effort)
        bound_worker = self.store.get_worker(str(session["worker_id"]))
        if bound_worker:
            bundle = self._worker_file_delivery_bundle(bundle, bound_worker)
        replay = None
        if model.harness_profile in DIRECT_PROFILES:
            try:
                worker = self.store.get_worker(str(session["worker_id"]), owner_id=str(session.get("owner_id") or ""))
                if self.store.list_nonterminal_runs_for_worker(str(session["worker_id"])):
                    return session, old_epoch
                replay = direct_replay_proof or self.service.runtime.provider_context_replay(worker)
                if not replay or replay.get("source_epoch") != old_epoch:
                    return session, old_epoch
                frozen = self.service.runtime.freeze_provider_context_replay(worker, replay)
                if not frozen:
                    return session, old_epoch
            except (OSError, RuntimeError, ValueError, TypeError):
                return session, old_epoch
            bundle["direct_context_replay"] = {**frozen, "target_epoch": new_epoch}
        bundle.setdefault("env", {})[GLASSHIVE_PROVIDER_SESSION_EPOCH_ENV] = new_epoch
        self.store.update_worker(
            str(session["worker_id"]),
            bootstrap_bundle_json=json.dumps(bundle, sort_keys=True),
            model=model.native_model,
            workspace_dir=str(session["workspace_dir"]),
        )
        next_manifest = {
            **manifest,
            "native_context_epoch": new_epoch,
            "native_context_epoch_state": "pending_bootstrap",
            "native_context_epoch_bootstrap_key": transition_key,
            "context_generation": generation,
            "last_rotation_reason": "native_occupancy_pressure",
            "previous_native_context_epoch": old_epoch,
            "native_context_seed_bytes": int((replay or {}).get("bytes") or 0),
            # Old-epoch usage cannot be charged to the new context.
            "latest_native_prompt_tokens": 0,
            "latest_native_total_tokens": 0,
            "native_context_window_tokens": 0,
        }
        updated = self.store.update_provider_session_history(
            str(session["session_id"]),
            history_count=int(session.get("history_count") or 0),
            context_manifest=next_manifest,
        )
        return updated or {**session, "context_manifest_json": json.dumps(next_manifest)}, new_epoch

    def assert_request_owner(self, request_id: str, owner_id: str) -> dict[str, Any]:
        record = self.store.get_provider_request(request_id)
        if not record:
            raise HTTPException(status_code=404, detail="GlassHive request not found")
        if str(record.get("owner_id") or "") != str(owner_id or "").strip():
            raise HTTPException(status_code=403, detail="GlassHive request belongs to another owner")
        return record

    def _conversation_worker_placement(
        self, *, project_id: str, tenant_id: str, owner_id: str,
        execution_mode: str, requested_workspace: Path,
        host_bootstrap_profile: str = "glasshive-conversation-v1",
    ) -> dict[str, Any]:
        if execution_mode == "docker":
            member = self.store.create_execution_workspace(
                project_id=project_id, tenant_id=tenant_id, owner_id=owner_id,
                execution_mode="docker", mode="shared", file_placement="member_private",
            )
            return {
                "workspace_id": member["workspace_id"],
                "workspace_root": None,
                "bootstrap_profile": "none",
            }
        return {
            "workspace_root": str(requested_workspace),
            "bootstrap_profile": host_bootstrap_profile,
        }

    def _bind_selected_library_files(self, payload, model, worker_id):
        """Use normal owner Files binding before Native conversation admission."""
        if model.harness_profile in DIRECT_PROFILES:
            return
        selection = payload.metadata.bootstrap_bundle.get("library_selection")
        if not isinstance(selection, dict) or not selection.get("upload_ids"):
            return
        from .library_context_metadata import canonical_library_selection
        selected = canonical_library_selection(selection)
        ids, revisions = selected["upload_ids"], selected["upload_revisions"]
        if len(ids) != len(revisions):
            raise HTTPException(status_code=409, detail="Selected Library file versions are unavailable; select the sources again")
        identity = hashlib.sha256(json.dumps([ids,revisions], separators=(",", ":")).encode()).hexdigest()
        started, status = time.monotonic_ns(), "failed"
        try:
            self.service.files.bind(worker_id, str(payload.metadata.tenant_id or "local"),
                payload.metadata.owner_id, ids, "conversation-library-"+identity, revisions=revisions)
            status = "completed"
        finally:
            native_timing_event("conversation_library_bind", workerHash=native_timing_hash("worker", worker_id),
                elapsedMs=(time.monotonic_ns()-started)/1_000_000, status=status, files=len(ids))

    def _create_native_session(
        self,
        payload: ChatCompletionRequest,
        model: HarnessModel,
        workspace: Path,
        effort: str,
        *,
        tenant_id: str,
    ) -> dict[str, Any]:
        metadata = payload.metadata
        bundle = self._native_bundle(payload, model, effort)
        selected_account = bundle.get("provider_account")
        origin_scope = metadata.allowed_ai_origin_scope
        origin_mode = (
            str(origin_scope.get("execution_mode") or "").strip().lower()
            if isinstance(origin_scope, dict) else ""
        )
        execution_mode = "host"
        if isinstance(selected_account, dict) and selected_account.get("account_id"):
            if origin_mode == "docker":
                execution_mode = "docker"
            elif str(os.environ.get("GLASSHIVE_SECURITY_MODE") or "").strip().lower() == "multi_user":
                raise HTTPException(
                    status_code=409,
                    detail="Selected foreground account requires an isolated Docker origin",
                )
        if execution_mode == "docker" and metadata.glasshive_options.workspace.mode != "default":
            raise HTTPException(
                status_code=409,
                detail="Selected container account cannot use a server-side workspace path; attach files through Files",
            )
        _require_native_access_support(
            metadata.glasshive_options.access, model, execution_mode,
            native_tools_disabled=_native_tools_disabled(bundle),
        )
        project = self.service.create_project(
            metadata.owner_id,
            f"xPerfect conversation {metadata.conversation_id}",
            "Persistent xPerfect conversation session",
            model.harness_profile,
            tenant_id=tenant_id,
            origin_scope=(
                metadata.allowed_ai_origin_scope
                if metadata.allowed_ai_origin_scope
                else None
            ),
        )
        placement = self._conversation_worker_placement(
            project_id=str(project["project_id"]), tenant_id=tenant_id,
            owner_id=metadata.owner_id, execution_mode=execution_mode,
            requested_workspace=workspace,
        )
        worker = self.service.create_worker(
            project_id=project["project_id"],
            owner_id=metadata.owner_id,
            name=_conversation_worker_name(metadata.agent_id, str(project.get("created_at") or "")),
            role="conversation-agent",
            profile=model.harness_profile,
            backend="",
            execution_mode=execution_mode,
            alias=f"conversation-{metadata.conversation_id}-{metadata.agent_id}",
            **placement,
            bootstrap_bundle=bundle,
            tenant_id=tenant_id,
            start_synchronously=False,
            _trusted_run_lane="conversation",
        )
        worker = self.store.update_worker(
            str(worker["worker_id"]), model=model.native_model,
            **({"workspace_dir": str(workspace)} if execution_mode == "host" else {}),
        ) or worker
        bundle = self._worker_file_delivery_bundle(bundle, worker)
        worker = self.store.update_worker(str(worker["worker_id"]),
            bootstrap_bundle_json=json.dumps(bundle, sort_keys=True)) or worker
        session = self.store.upsert_provider_session(
            tenant_id=tenant_id,
            owner_id=metadata.owner_id,
            conversation_id=metadata.conversation_id,
            agent_id=metadata.agent_id,
            actor_kind=metadata.actor_kind,
            origin=metadata.origin,
            model_id=model.id,
            project_id=project["project_id"],
            worker_id=worker["worker_id"],
            workspace_dir=str(worker["workspace_dir"]),
            access_mode=metadata.glasshive_options.access,
            history_count=0,
            context_manifest={
                "messages": 0,
                "excluded": [],
                "compactions": [],
                "effort": effort,
                "requested_workspace_dir": str(workspace),
                "system_snapshot_sha256": hashlib.sha256(
                    _developer_instruction_snapshot(payload).encode("utf-8")
                ).hexdigest(),
                "native_policy_sha256": _native_policy_sha256(model),
                "stable_authority_sha256": _stable_authority_sha256(payload),
                "native_context_response_key": f"msg:{metadata.message_id}" if metadata.message_id else "",
                "allowed_ai_origin_scope": (
                    dict(metadata.allowed_ai_origin_scope)
                    if metadata.allowed_ai_origin_scope
                    else {}
                ),
            },
        )
        self._bind_selected_library_files(payload, model, str(worker["worker_id"]))
        # The provider-session row is the durable authority that changes this host worker from
        # the isolated mission lane to the conversation lane. Start compute only after that link
        # exists so the isolation gate remains fail-closed for every untrusted caller.
        worker = self.service.resume_worker(str(worker["worker_id"]))
        if str(worker.get("state") or "") == "failed":
            raise HTTPException(
                status_code=409,
                detail=str(worker.get("last_error") or "GlassHive harness is not ready"),
            )
        return session

    def _verified_predecessor(self, payload: ChatCompletionRequest, session: dict[str, Any],
                              manifest: dict[str, Any], previous_response: str,
                              visible_keys: dict[int, str]) -> str:
        proof = payload.metadata.native_predecessor_supersession
        if not proof or previous_response != f"msg:{proof.previous_response_message_id}":
            return ""
        predecessor_id = str(manifest.get("last_native_admission_request_id") or "")
        predecessor = self.store.get_provider_request(predecessor_id) if predecessor_id else None
        if not predecessor or predecessor.get("session_id") != session["session_id"]:
            return ""
        run = self.store.get_run(str(predecessor.get("run_id") or ""))
        if (predecessor.get("state") not in {"completed", "cancelled", "failed"}
                or not run or run.get("state") not in TERMINAL_RUN_STATES):
            return ""
        if self.store.get_active_host_run_lease_for_run(str(run["run_id"])):
            raise HTTPException(status_code=409, detail="The predecessor runtime has not released its execution lease")
        decision = json.loads(str(predecessor.get("replay_decision_json") or "{}"))
        if (decision.get("response_message_key") != previous_response
                or decision.get("logical_turn_id") != proof.logical_turn_id
                or proof.logical_turn_id != payload.metadata.logical_turn_id
                or decision.get("logical_turn_revision") != proof.previous_revision
                or not (0 < proof.revision - proof.previous_revision <= 9)
                or proof.unadmitted_revisions != list(range(proof.previous_revision + 1, proof.revision))
                or proof.revision != payload.metadata.logical_turn_revision
                or decision.get("context_epoch") != payload.metadata.main_context_epoch
                or decision.get("native_context_epoch", "") != manifest.get("native_context_epoch", "")):
            return ""
        previous_keys = decision.get("input_visible_message_keys")
        sources = decision.get("input_accepted_sources")
        if not previous_keys or not sources or sources != [item.model_dump() for item in proof.accepted_sources]:
            return ""
        current_keys = list(visible_keys.values())
        if current_keys[:len(previous_keys)] != previous_keys:
            return ""
        current_sources = {(item.get("id"), item.get("sha256")) for item in payload.metadata.visible_message_chain
                           if item.get("role") == "user" and item.get("accepted_source")}
        if any((item["id"], item["sha256"]) not in current_sources for item in sources):
            return ""
        return predecessor_id

    def _session_conflict_detail(
        self, session: dict[str, Any], blocking_runs: list[dict[str, Any]], message: str,
        *, cancelled_attention: bool = False,
    ) -> dict[str, Any]:
        """Keep released foreground attention distinct from transient native occupancy."""
        worker_id = str(session.get("worker_id") or "")
        worker = self.store.get_worker(worker_id) or {}
        foreground_attention = bool(
            blocking_runs
            and session.get("actor_kind") == "external_user"
            and session.get("origin") == "interactive"
            and worker.get("trusted_run_lane") == "conversation"
            and worker.get("owner_id") == session.get("owner_id")
            and worker.get("tenant_id") == session.get("tenant_id")
            and not worker.get("compute_release_token")
            and not worker.get("work_stop_id")
            and worker.get("state") not in {
                "paused", "stopping", "terminating", "termination_failed", "terminated",
            }
            and not self.store.has_active_operator_pause(worker_id)
            and self.store.worker_native_compute_is_released(worker_id)
        )
        for run in blocking_runs if foreground_attention else []:
            previous = self.store.get_provider_request_for_run(str(run.get("run_id") or "")) or {}
            try:
                decision = json.loads(str(previous.get("replay_decision_json") or "{}"))
            except (TypeError, ValueError):
                decision = {}
            if (
                run.get("worker_id") != worker_id or run.get("state") != "needs_input"
                or run.get("failure_class") != "provider_progress_stalled"
                or not run.get("failure_structured") or not run.get("provider_liveness_route_locked")
                or previous.get("state") not in ({"failed", "cancelled"} if cancelled_attention else {"failed"})
                or previous.get("restore_hold")
                or previous.get("session_id") != session.get("session_id")
                or previous.get("owner_id") != session.get("owner_id")
                or previous.get("tenant_id") != session.get("tenant_id")
                or not isinstance(decision, dict) or decision.get("provider_session_mode") != "persistent"
            ):
                foreground_attention = False
                break
        if foreground_attention:
            return {"code": "provider_progress_stalled", "message": (
                "The earlier model reply stopped making progress and needs attention "
                "before this conversation can continue."
            ), **({"foregroundAttention": {"version": 1,
                "responseMessageId": str(previous["message_id"])}}
                if len(blocking_runs) == 1 and previous.get("message_id") else {})}
        return {"code": "conversation_session_authority_conflict", "message": message}

    def foreground_attention_control(self, record: dict[str, Any]) -> dict[str, Any]:
        """Observe exact released foreground authority without synchronizing or resuming it."""
        released = self._family_capacity_released([record])
        run = self.store.get_run(str(record.get("run_id") or "")) or {}
        session = self.store.get_provider_session_by_id(str(record.get("session_id") or "")) or {}
        worker_id = str(run.get("worker_id") or "")
        worker = self.store.get_worker(worker_id) or {}
        blockers = self.store.list_nonterminal_runs_for_worker(worker_id) if worker_id else []
        detail = self._session_conflict_detail(session, blockers, "", cancelled_attention=True)
        can_cancel = bool(
            record.get("native_invocation_id") and record.get("native_body_sha256")
            and worker.get("last_run_id") == run.get("run_id")
            and session.get("worker_id") == worker_id
            and len(blockers) == 1 and blockers[0].get("run_id") == record.get("run_id")
            and detail.get("foregroundAttention", {}).get("responseMessageId") == record.get("message_id")
        )
        return {"version": 1, "can_cancel": can_cancel, "capacity_released": released}

    def _session(
        self,
        payload: ChatCompletionRequest,
        model: HarnessModel,
        workspace: Path,
        effort: str,
        *,
        tenant_id: str,
    ) -> tuple[dict[str, Any], bool]:
        metadata = payload.metadata
        existing = self.store.get_provider_session(
            tenant_id=tenant_id,
            owner_id=metadata.owner_id,
            conversation_id=metadata.conversation_id,
            agent_id=metadata.agent_id,
            actor_kind=metadata.actor_kind,
            origin=metadata.origin,
        )
        expected_access = metadata.glasshive_options.access
        existing_worker = (
            self.store.get_worker(str(existing["worker_id"])) if existing else None
        )
        if (existing and existing_worker and existing_worker.get("state") in {"needs_input", "failed"}
                and self.service.settle_unstarted_provider_invocations(
            str(existing["session_id"]), tenant_id=tenant_id, owner_id=metadata.owner_id,
        )):
            existing_worker = self.store.get_worker(str(existing["worker_id"]))
        if existing_worker and existing_worker.get("state") == "failed":
            try:
                recovered = self.service.release_provider_deadline_compute(
                    str(existing_worker["worker_id"]), str(existing_worker.get("last_run_id") or ""),
                )
                existing_worker = recovered or existing_worker
            except Exception as exc:
                # Unproven compute or another lifecycle owner keeps the normal conflict.
                LOGGER.warning("provider_deadline_cleanup_retry_unavailable error_type=%s", type(exc).__name__)
        existing_manifest = self._session_manifest(existing)
        previous_origin_scope = existing_manifest.get("allowed_ai_origin_scope")
        requested_origin_scope = metadata.allowed_ai_origin_scope or {}
        try:
            previous_bundle = json.loads(str((existing_worker or {}).get("bootstrap_bundle_json") or "{}"))
        except (TypeError, ValueError):
            previous_bundle = {}
        requested_bundle = metadata.bootstrap_bundle or {}
        previous_account = previous_bundle.get("provider_account") if isinstance(previous_bundle, dict) else None
        requested_account = requested_bundle.get("provider_account") if isinstance(requested_bundle, dict) else None
        previous_connection_id = str(
            (previous_account.get("account_id") if isinstance(previous_account, dict) else "")
            or (previous_bundle.get("connection_id") if isinstance(previous_bundle, dict) else "")
            or ""
        ).strip()
        requested_connection_id = str(
            requested_origin_scope.get("connection_id")
            or (requested_account.get("account_id") if isinstance(requested_account, dict) else "")
            or (requested_bundle.get("connection_id") if isinstance(requested_bundle, dict) else "")
            or ""
        ).strip()
        current_policy_sha256 = _native_policy_sha256(model)
        previous_policy_sha256 = str(
            existing_manifest.get("native_policy_sha256") or ""
        ).strip()
        requested_system_snapshot = _developer_instruction_snapshot(payload)
        authority_update_present = bool(requested_system_snapshot)
        previous_system_sha256 = str(
            existing_manifest.get("system_snapshot_sha256") or ""
        ).strip()
        current_system_sha256 = (
            hashlib.sha256(requested_system_snapshot.encode("utf-8")).hexdigest()
            if authority_update_present
            else previous_system_sha256
            or hashlib.sha256(b"").hexdigest()
        )
        policy_changed = bool(
            existing
            and (
                previous_policy_sha256 != current_policy_sha256
                if previous_policy_sha256
                else not _native_policy_is_default(model)
            )
        )
        system_state_changed = bool(
            existing
            and authority_update_present
            and (
                str(existing_manifest.get("stable_authority_sha256") or "")
                != _stable_authority_sha256(payload)
                if metadata.main_context_protocol == "main_context_v1"
                or metadata.developer_instruction_tail
                or previous_bundle.get("declared_developer_instruction_tail")
                else previous_system_sha256 != current_system_sha256
            )
        )
        # Append-only native developer items cannot revoke an absent authority unit.
        # Use the existing rebind/history-seed path only for that structural removal.
        authority_removed = False
        if existing and authority_update_present and model.harness_profile == "codex-cli":
            previous_tail = str(previous_bundle.get("declared_developer_instruction_tail") or "")
            current_tail = str(metadata.developer_instruction_tail or "")
            previous_opaque = opaque_application_context(previous_bundle)
            current_opaque = opaque_application_context(requested_bundle)
            authority_removed = bool(previous_tail and not current_tail)
            if previous_opaque != current_opaque:
                authority_removed = True
            elif not current_opaque:
                _, previous_capsules = _split_viventium_feeling_capsules(previous_tail)
                _, current_capsules = _split_viventium_feeling_capsules(current_tail)
                authority_removed = authority_removed or bool(previous_capsules and not current_capsules)
        # Retained native sessions replace application authority on every admitted turn.
        # Identity, access, model and native policy changes still rebind normally.
        from .claude_conversation import enabled as retained_claude_enabled
        if (model.harness_profile == "claude-code"
                and retained_claude_enabled(requested_bundle)
                and retained_claude_enabled(previous_bundle)):
            system_state_changed = False

        released_failure_reuse = bool(
            existing and existing_worker and existing_worker.get("state") == "failed"
            and metadata.provider_session_mode == "stateless"
            and self.store.can_reactivate_released_stateless_provider_session(
                str(existing["session_id"]), tenant_id=tenant_id, owner_id=metadata.owner_id,
            )
        )
        binding_changed = bool(
            existing
            and (
                existing["model_id"] != model.id
                or previous_connection_id != requested_connection_id
                or (previous_origin_scope if isinstance(previous_origin_scope, dict) else {})
                != requested_origin_scope
                or Path(str(
                    existing_manifest.get("requested_workspace_dir")
                    if str((existing_worker or {}).get("execution_mode") or "") == "docker"
                    else existing["workspace_dir"]
                )).resolve() != workspace
                or existing["access_mode"] != expected_access
                or not existing_worker
                or (str(existing_worker.get("state") or "")
                    in {"failed", "terminating", "termination_failed", "terminated"}
                    and not released_failure_reuse)
                or policy_changed
                or system_state_changed
                or authority_removed
            )
        )
        if native_timing_enabled():
            native_timing_event(
                "session_binding_decision",
                decision="rebind" if binding_changed else "reuse" if existing else "create",
                sessionHash=native_timing_hash("session", existing.get("session_id")) if existing else None,
                workerHash=native_timing_hash("worker", existing.get("worker_id")) if existing else None,
                turnHash=native_timing_hash("turn", metadata.message_id),
                conversationHash=native_timing_hash("conversation", metadata.conversation_id),
                policyChanged=policy_changed, stableAuthorityChanged=system_state_changed,
                modelChanged=bool(existing and existing["model_id"] != model.id),
                accountChanged=bool(existing and previous_connection_id != requested_connection_id),
                originChanged=bool(existing and (previous_origin_scope if isinstance(previous_origin_scope, dict) else {})
                                   != requested_origin_scope),
                accessChanged=bool(existing and existing["access_mode"] != expected_access),
                workerMissing=bool(existing and not existing_worker),
                workerTerminal=bool(existing_worker and str(existing_worker.get("state") or "")
                                    in {"failed", "terminating", "termination_failed", "terminated"}),
                workspaceHash=native_timing_hash("workspace", str(workspace)),
                accountHash=native_timing_hash("account", requested_connection_id),
                originHash=native_timing_hash("origin", requested_origin_scope),
                modelHash=native_timing_hash("model", model.id),
            )
        if existing and not binding_changed:
            previous_response = str(existing_manifest.get("native_context_response_key") or
                existing_manifest.get("last_accepted_replay_decision_v1", {}).get("response_message_key") or "")
            response_key = f"msg:{metadata.message_id}" if metadata.message_id else ""
            visible_keys = _visible_message_keys(payload.messages, metadata.visible_message_chain)
            branch_changed = bool(
                metadata.main_context_protocol == "main_context_v1"
                and metadata.main_context_owner == "core" and metadata.visible_message_chain
                and previous_response and response_key and response_key != previous_response
                and not any(key == previous_response or key.startswith(previous_response + ":")
                            for key in visible_keys.values())
            )
            predecessor_id = (self._verified_predecessor(payload, existing, existing_manifest,
                                                       previous_response, visible_keys)
                              if branch_changed else "")
            blocking_runs = (self.store.list_nonterminal_runs_for_worker(str(existing["worker_id"]))
                             if branch_changed else [])
            if (branch_changed and blocking_runs
                    and not (metadata.provider_session_mode == "stateless"
                        and self.store.can_reselect_stateless_provider_session_branch(
                            str(existing["session_id"]), tenant_id=tenant_id, owner_id=metadata.owner_id,
                        ))):
                raise HTTPException(status_code=409, detail=self._session_conflict_detail(
                    existing, blocking_runs,
                    "The native conversation is active; retry the selected branch after it finishes",
                ))
            if predecessor_id:
                branch_changed = False
            native_epoch = str(existing_manifest.get("native_context_epoch") or "")
            if branch_changed:
                native_epoch = hashlib.sha256(json.dumps(
                    [existing["session_id"], response_key, list(visible_keys.values())],
                    separators=(",", ":"),
                ).encode()).hexdigest()
            bundle = self._native_bundle(payload, model, effort)
            if native_epoch:
                bundle.setdefault("env", {})[GLASSHIVE_PROVIDER_SESSION_EPOCH_ENV] = native_epoch
            try:
                existing_bundle = json.loads(str((existing_worker or {}).get("bootstrap_bundle_json") or "{}"))
            except json.JSONDecodeError:
                existing_bundle = {}
            replay = existing_bundle.get("direct_context_replay")
            if (not branch_changed and model.harness_profile in DIRECT_PROFILES
                    and isinstance(replay, dict) and replay.get("target_epoch") == native_epoch):
                bundle["direct_context_replay"] = replay
            if not authority_update_present and existing_worker:
                application_instructions = str(
                    (existing_bundle.get("application_developer_instructions")
                     if "application_developer_instructions" in existing_bundle
                     else existing_bundle.get("developer_instructions"))
                    or ""
                ).strip()
                declared_tail = str(
                    payload.metadata.developer_instruction_tail
                    or existing_bundle.get("declared_developer_instruction_tail")
                    or ""
                ).strip()
                bundle["application_developer_instructions"] = application_instructions
                bundle["developer_instructions"] = _merge_developer_instructions(
                    application_instructions,
                    _bootstrap_developer_instructions(bundle, model.harness_profile),
                    _conversation_file_delivery_instructions(
                        bundle, metadata.allowed_ai_origin_scope
                    ),
                )
                bundle["developer_instructions"] = _pin_developer_instruction_tail(
                    bundle["developer_instructions"], declared_tail
                )
                bundle["declared_developer_instruction_tail"] = declared_tail
            bundle = self._worker_file_delivery_bundle(bundle, existing_worker)
            self.store.update_worker(
                str(existing["worker_id"]),
                bootstrap_bundle_json=json.dumps(bundle, sort_keys=True),
                model=model.native_model,
                **({"workspace_dir": str(workspace)}
                   if str((existing_worker or {}).get("execution_mode") or "host") == "host"
                   else {}),
            )
            self._bind_selected_library_files(payload, model, str(existing["worker_id"]))
            current_manifest = {
                **existing_manifest,
                "effort": effort,
                "system_snapshot_sha256": current_system_sha256,
                "native_policy_sha256": current_policy_sha256,
                "stable_authority_sha256": _stable_authority_sha256(payload),
                "native_context_response_key": response_key,
                "native_context_epoch": native_epoch,
                "continued_predecessor_request_id": predecessor_id,
                **({"accepted_visible_message_keys": [], "last_accepted_replay_decision_v1": {}}
                   if branch_changed else {}),
            }
            updated_session = self.store.update_provider_session_history(
                str(existing["session_id"]),
                history_count=0 if branch_changed else int(existing.get("history_count") or 0),
                context_manifest=current_manifest,
            )
            if native_timing_enabled():
                native_timing_event("session_reused", sessionHash=native_timing_hash("session", existing["session_id"]),
                                    turnHash=native_timing_hash("turn", metadata.message_id),
                                    branchChanged=branch_changed, predecessorContinued=bool(predecessor_id))
            return updated_session or existing, branch_changed
        if existing:
            old_worker = self.store.get_worker(str(existing["worker_id"]))
            if old_worker and old_worker.get("state") != "terminated":
                active_runs = self.store.list_nonterminal_runs_for_worker(
                    str(existing["worker_id"])
                )
                if active_runs:
                    raise HTTPException(
                        status_code=409,
                        detail=self._session_conflict_detail(existing, active_runs,
                            "The conversation session authority conflicts with an active turn; "
                            "retry after it finishes"),
                    )
                self.service.terminate_worker(str(existing["worker_id"]))
        return self._create_native_session(payload, model, workspace, effort, tenant_id=tenant_id), True

    def _session_start_lock(self, payload: ChatCompletionRequest, tenant_id: str):
        metadata = getattr(payload, "metadata", None)
        if metadata is None:
            return nullcontext()
        key = (
            str(tenant_id or "local"),
            str(getattr(metadata, "owner_id", "") or ""),
            str(getattr(metadata, "conversation_id", "") or ""),
            str(getattr(metadata, "agent_id", "") or ""),
            str(getattr(metadata, "actor_kind", "") or ""),
            str(getattr(metadata, "origin", "") or ""),
        )
        return self._session_identity_lock(key)

    def _session_identity_lock(self, key: tuple[str, ...]):
        with self._session_start_locks_guard:
            lock = self._session_start_locks.setdefault(key, threading.RLock())
        return lock

    def _start_assigned_run_before_deadline(
        self, request_id: str, *, run_id: str, worker_id: str
    ) -> tuple[dict[str, Any], bool]:
        """Fence a queued exact run against cancellation and its ingress deadline."""

        timing_started = time.monotonic_ns() if native_timing_enabled() else None
        with self._start_lock:
            timing_acquired = time.monotonic_ns() if timing_started is not None else None
            if timing_acquired is not None:
                native_timing_event("start_lock_acquired", requestHash=native_timing_hash("request", request_id),
                                    runHash=native_timing_hash("run", run_id),
                                    waitMs=(timing_acquired - timing_started) / 1_000_000)
            try:
                current = self.store.get_provider_request(request_id)
                if current is None:
                    raise HTTPException(status_code=404, detail="GlassHive request not found")
                run = self.store.get_run(run_id)
                if (
                    str(current.get("run_id") or "") != run_id
                    or str(current.get("state") or "") not in {"queued", "running"}
                    or bool(current.get("restore_hold"))
                    or not run
                    or str(run.get("worker_id") or "") != worker_id
                    or str(run.get("state") or "") in TERMINAL_RUN_STATES
                ):
                    return current, False
                expired = self._deadline_reached(current)
                if not expired:
                    worker = self.store.get_worker(worker_id) or {}
                    if worker.get("state") not in {"needs_input", "failed", "paused"}:
                        self.service.start_assigned_run(worker_id)
                        return current, True
                    if (
                        not worker.get("compute_released_at")
                        or worker.get("compute_release_token")
                        or worker.get("work_stop_id")
                        or self.store.has_active_operator_pause(worker_id)
                        or self.store.has_unconfirmed_host_run_start(worker_id)
                    ):
                        return current, False
            finally:
                if timing_acquired is not None:
                    native_timing_event("start_lock_pre_release", requestHash=native_timing_hash("request", request_id),
                                        runHash=native_timing_hash("run", run_id),
                                        heldUntilPreReleaseMs=(time.monotonic_ns() - timing_acquired) / 1_000_000)
        if expired:
            return self._expire_response_deadline(current)[0], False

        # Readiness owns its existing worker lifecycle lock, never the provider-wide
        # admission lock. Unrelated starts, Stop and deadline arbitration remain free.
        activated = self.service.activate_prepared_conversation_worker(worker_id)
        with self._start_lock:
            current = self.store.get_provider_request(request_id) or current
            run = self.store.get_run(run_id)
            worker = self.store.get_worker(worker_id) or {}
            if (
                str(current.get("run_id") or "") != run_id
                or str(current.get("state") or "") not in {"queued", "running"}
                or bool(current.get("restore_hold"))
                or not run
                or str(run.get("worker_id") or "") != worker_id
                or str(run.get("state") or "") in TERMINAL_RUN_STATES
            ):
                return current, False
            expired = self._deadline_reached(current)
            if not expired:
                if activated.get("state") != "ready" or worker.get("state") not in {"ready", "running"}:
                    return current, False
                self.service.start_assigned_run(worker_id)
                return current, True
        return self._expire_response_deadline(current)[0], False

    @staticmethod
    def _pre_run_admission_retryable(exc: Exception) -> bool:
        """Retry only typed transient failures before a native run exists."""

        if isinstance(exc, (ConnectionError, TimeoutError)):
            return True
        return str(
            getattr(exc, "code", "") or getattr(exc, "reason_code", "")
            or getattr(exc, "failure_class", "")
        ) in {
            "host_capacity",
            "provider_account_busy",
            "provider_rate_limited",
            "provider_unavailable",
            "provider_upstream_unavailable",
            "native_network_membership_unverified",
            "shared_substrate_proof_unavailable",
        }

    def _assign_pre_run_request(
        self,
        request_record: dict[str, Any],
        *,
        worker_id: str,
        run_local_bundle: dict[str, Any],
    ) -> dict[str, Any]:
        """Attach one exact run to an already accepted provider request.

        The request's absolute deadline and admitted instruction are immutable across
        explicit retries. Store.create_and_attach_provider_run is the cross-process
        idempotency fence; the session start lock alone is not sufficient.
        """

        request_id = str(request_record["request_id"])
        current = self.store.get_provider_request(request_id) or request_record
        if self._deadline_reached(current):
            return self._expire_response_deadline(current)[0]
        if str(current.get("state") or "") not in {"queued", "running"} or bool(current.get("restore_hold")):
            return current
        if not str(current.get("admitted_instruction") or "").strip():
            raise HTTPException(status_code=409, detail="The accepted instruction is unavailable")
        try:
            run = self.service.assign_run(
                worker_id,
                str(current.get("admitted_instruction") or ""),
                start_processor=False,
                run_local_bundle=({key: value for key, value in run_local_bundle.items()
                                   if key != "_authority_recovery_source"}
                                  if run_local_bundle is not None else None),
                provider_request_id=request_id,
                resume_paused_worker=False,
            )
        except Exception as exc:
            # Assignment can fail after the store committed the exact attachment.
            # Never turn that accepted run into a terminal no-run request.
            latest = self.store.get_provider_request(request_id) or current
            if str(latest.get("run_id") or ""):
                raise
            if self._deadline_reached(latest):
                return self._expire_response_deadline(latest)[0]
            if self._pre_run_admission_retryable(exc):
                if str(latest.get("state") or "") in {"queued", "running"}:
                    typed_class = str(
                        getattr(exc, "code", "") or getattr(exc, "reason_code", "")
                        or getattr(exc, "failure_class", "")
                    )
                    self.store.add_provider_activity(
                        request_id, "waiting", ACTIVITY_SUMMARIES["waiting"],
                        {"failure_class": (
                            typed_class if typed_class in {
                                "host_capacity", "provider_account_busy", "provider_rate_limited",
                                "provider_unavailable", "provider_upstream_unavailable",
                                "native_network_membership_unverified",
                                "shared_substrate_proof_unavailable",
                            } else type(exc).__name__
                        )},
                    )
                raise
            with self.store._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                changed = conn.execute(
                    "UPDATE provider_requests SET state='failed', updated_at=? "
                    "WHERE request_id=? AND restore_hold=0 AND state IN ('queued','running') "
                    "AND (run_id IS NULL OR run_id='')",
                    (datetime.now(timezone.utc).isoformat(), request_id),
                ).rowcount
            if changed:
                self.store.add_provider_activity(
                    request_id, "failed", ACTIVITY_SUMMARIES["failed"],
                    {"failure_class": type(exc).__name__},
                )
            raise
        preparation_started = time.monotonic_ns() if native_timing_enabled() else None
        preparation_status = "failed"
        try:
            self._remember_request_local_bundle(request_id, str(run["run_id"]), run_local_bundle)
            preparation_status = "completed"
        finally:
            if preparation_started is not None:
                native_timing_event(
                    "request_local_bundle_copy", requestHash=native_timing_hash("request", request_id),
                    runHash=native_timing_hash("run", run["run_id"]), status=preparation_status,
                    durationMs=(time.monotonic_ns() - preparation_started) / 1_000_000,
                )
        preparation_started = time.monotonic_ns() if native_timing_enabled() else None
        preparation_status = "failed"
        try:
            self.service.reconcile_restart_authority_backlog_once()
            preparation_status = "completed"
        finally:
            if preparation_started is not None:
                native_timing_event(
                    "restart_authority_reconcile", requestHash=native_timing_hash("request", request_id),
                    runHash=native_timing_hash("run", run["run_id"]), status=preparation_status,
                    durationMs=(time.monotonic_ns() - preparation_started) / 1_000_000,
                )
        self._start_assigned_run_before_deadline(
            request_id, run_id=str(run["run_id"]), worker_id=str(run["worker_id"]),
        )
        return self.store.get_provider_request(request_id) or current

    def start(self, payload: ChatCompletionRequest, *, tenant_id: str = "local") -> dict[str, Any]:
        received_at = datetime.now(timezone.utc)
        with _provider_admission_phase(payload, "start_total"):
            lock_started = time.monotonic_ns() if native_timing_enabled() else None
            with self._session_start_lock(payload, tenant_id):
                _provider_admission_event(payload, "session_lock_acquired", lock_started)
                if _ADMISSION_ROUTE_MODE == "enforce":
                    admitted, route_skip = self._admission_route(payload, tenant_id=tenant_id)
                else:
                    admitted, route_skip = payload, None
                    try:  # the trial observes a turn and must never fail it
                        candidate, trial_skip = self._admission_route(payload, tenant_id=tenant_id)
                        if trial_skip:
                            self._trial_admission_route(candidate, tenant_id=tenant_id)
                    except Exception as exc:
                        LOGGER.warning(
                            "admission_route_trial outcome=error detail=%s", type(exc).__name__
                        )
                record = self._start_impl(
                    admitted, tenant_id=tenant_id, received_at=received_at,
                    # Provenance comes from this route decision, never metadata extras.
                    requested_model=payload.model if admitted.model != payload.model else "",
                )
                if route_skip and isinstance(record, dict) and record.get("request_id"):
                    self.store.add_provider_activity_once(
                        str(record["request_id"]),
                        "route-skipped",
                        "Skipped a known-unhealthy provider route before invocation.",
                        route_skip,
                    )
                return record

    def _accepted_admission_request(
        self,
        variants: tuple[ChatCompletionRequest, ...],
        *,
        tenant_id: str,
    ) -> dict[str, Any] | None:
        """Find the already accepted request for this turn under either admission route."""
        metadata = variants[0].metadata
        owner_id = str(metadata.owner_id or "")
        if metadata.native_invocation_id:
            accepted = self.store.get_provider_request(
                tenant_id=tenant_id,
                owner_id=owner_id,
                native_invocation_id=metadata.native_invocation_id,
            )
            if accepted:
                return accepted
        if not str(metadata.idempotency_key or metadata.message_id or "").strip():
            return None
        for variant in variants:
            for key in (_idempotency_key(variant), *_legacy_idempotency_keys(variant)):
                accepted = self.store.get_provider_request(
                    tenant_id=tenant_id, owner_id=owner_id, idempotency_key=key,
                )
                if accepted:
                    return accepted
        return None

    @staticmethod
    def _route_portable_bootstrap_bundle(bundle: Any, model: HarnessModel) -> Any:
        """Drop the retained-process declaration that only the claude-code harness can honor.

        The application declares it only for a claude-code target; a turn admitted on another
        harness carries the bundle the application sends for that harness.
        """
        capabilities = bundle.get("provider_capabilities") if isinstance(bundle, dict) else None
        if (
            model.harness_profile == "claude-code"
            or not isinstance(capabilities, dict)
            or "conversation_process_reuse" not in capabilities
        ):
            return bundle
        portable = copy.deepcopy(bundle)
        portable["provider_capabilities"].pop("conversation_process_reuse", None)
        return portable

    def _trial_admission_route(
        self,
        candidate: ChatCompletionRequest,
        *,
        tenant_id: str,
    ) -> None:
        """Validate the fallback admission of a real request without admitting anything on it."""
        outcome, detail = "ok", ""
        try:
            model = self._model(
                candidate.model, tenant_id=tenant_id, owner_id=candidate.metadata.owner_id
            )
            effort = self._effort(candidate, model)
            self._native_bundle(candidate, model, effort)
            self._native_bundle(candidate, model, effort, project_completed_graph=False)
            _idempotency_key(candidate)
            self._completion_contract(candidate)
        except HTTPException as exc:
            outcome, detail = f"rejected_{exc.status_code}", str(exc.detail)[:200]
        except Exception as exc:  # the trial must never fail the turn it observes
            outcome, detail = "error", type(exc).__name__
        LOGGER.warning(
            "admission_route_trial outcome=%s model=%s agent=%s surface=%s origin=%s detail=%s",
            outcome, candidate.model, candidate.metadata.agent_id, candidate.metadata.surface,
            candidate.metadata.origin, detail,
        )

    def _admission_route(
        self,
        payload: ChatCompletionRequest,
        *,
        tenant_id: str = "local",
    ) -> tuple[ChatCompletionRequest, dict[str, Any] | None]:
        """Admit a turn on its armed fallback while the primary route's cooldown is open.

        A claimed run on a route in quota or rate-limit cooldown is skipped and the turn continues
        on the armed fallback. Deciding that here, before the session is rebound, reaches the same
        route without provisioning a primary worker that cannot run. An accepted turn keeps the
        route it was admitted on, so a duplicate reproduces the same authoring input.
        """
        metadata = getattr(payload, "metadata", None)
        if not str(getattr(metadata, "fallback_model", "") or "").strip():
            return payload, None
        origin_scope = metadata.allowed_ai_origin_scope
        if (
            isinstance(origin_scope, dict)
            and str(origin_scope.get("execution_mode") or "").strip().lower() == "docker"
        ) or str(os.environ.get("GLASSHIVE_SECURITY_MODE") or "").strip().lower() == "multi_user":
            return payload, None
        try:
            model = self._model(payload.model, tenant_id=tenant_id, owner_id=metadata.owner_id)
            fallback_model, fallback_effort = self._fallback_selection(
                payload, model, tenant_id=tenant_id
            )
            if fallback_model is None:
                return payload, None
            fallback_payload = payload.model_copy(update={
                "model": fallback_model.id,
                "reasoning_effort": fallback_effort,
                "service_tier": None,
                "metadata": metadata.model_copy(update={
                    "fallback_model": "",
                    "fallback_reasoning_effort": "",
                    "bootstrap_bundle": self._route_portable_bootstrap_bundle(
                        metadata.bootstrap_bundle, fallback_model
                    ),
                }),
            })
            accepted = self._accepted_admission_request(
                (fallback_payload, payload), tenant_id=tenant_id
            )
        except (HTTPException, ModelConfigurationRequired, ValueError):
            # Request validation belongs to the ordinary start path and its own status codes.
            return payload, None
        if accepted is not None:
            contract = self._saved_completion_contract(accepted) or {}
            if str(contract.get("model") or "") == fallback_model.id:
                return fallback_payload, None
            return payload, None
        try:
            # Each route cools under the account its turn would run on, as its Worker records it.
            primary_account = _selected_foreground_account_id(
                dict(metadata.bootstrap_bundle or {}), origin_scope, model
            )
            fallback_account = _selected_foreground_account_id(
                dict(fallback_payload.metadata.bootstrap_bundle or {}), origin_scope, fallback_model
            )
        except HTTPException:
            # A conflicting account selection is refused by the ordinary start path.
            return payload, None

        def open_cooldown(candidate: HarnessModel, account_id: str) -> dict[str, Any] | None:
            return self.store.get_provider_route_health(
                tenant_id=tenant_id,
                owner_id=self.service._provider_route_owner_key(metadata.owner_id, account_id),
                profile=candidate.harness_profile,
                runtime=self.service._initial_runtime_label(candidate.harness_profile, "host"),
                model=candidate.native_model,
            )

        if open_cooldown(fallback_model, fallback_account):
            return payload, None
        health = open_cooldown(model, primary_account)
        if health and str(health.get("failure_class") or "") in _PRESELECTABLE_ROUTE_FAILURES:
            failure_class, runtime_label = str(health.get("failure_class") or ""), str(health.get("runtime") or "")
        else:
            # A primary whose sign-in is gone on this computer refuses the turn before anything starts.
            # Deciding here keeps the conversation's current Worker instead of replacing it with one
            # that cannot run. The next turn checks again, so a sign-in returns the turn to its primary.
            scope = origin_scope if isinstance(origin_scope, dict) else {}
            execution_mode = str(scope.get("execution_mode") or "host").strip().lower()
            if (self._route_preflight_code(model, execution_mode) != "provider_auth_missing"
                    or self._route_preflight_code(fallback_model, execution_mode)):
                return payload, None
            health = {}
            failure_class = "provider_auth_missing"
            runtime_label = self.service._initial_runtime_label(model.harness_profile, execution_mode)
        return fallback_payload, {
            "profile": model.harness_profile,
            "runtime": runtime_label,
            "model": model.native_model,
            "failureClass": failure_class,
            "cooldownUntil": str(health.get("cooldown_until") or ""),
            "fallbackEligible": True,
            "fallbackProfile": fallback_model.harness_profile,
            "fallbackModel": fallback_model.native_model,
            "requestedModel": model.id,
            "decidedBeforeAdmission": True,
        }

    def _route_preflight_code(self, model: HarnessModel, execution_mode: str) -> str:
        """The typed reason the runtime's own start check refuses this route now; empty when it can start."""
        try:
            self.service._ensure_runtime_available(model.harness_profile, execution_mode)
        except Exception as exc:  # any refusal means this route cannot take the turn
            return str(getattr(exc, "code", "") or getattr(exc, "failure_class", "") or type(exc).__name__)
        return ""

    def _start_impl(
        self,
        payload: ChatCompletionRequest,
        *,
        tenant_id: str = "local",
        received_at: datetime,
        requested_model: str = "",
    ) -> dict[str, Any]:
        # Deadline/cancel paths retain their narrow lock below. Request start
        # uses the per-session guard above plus durable Store uniqueness, so one
        # blocked conversation cannot hold unrelated starts at model selection.
        with nullcontext():
            with _provider_admission_phase(payload, "retention_check"):
                self._maybe_apply_retention_policy()
            with _provider_admission_phase(payload, "model_fallback_selection"):
                model = self._model(payload.model, tenant_id=tenant_id, owner_id=payload.metadata.owner_id)
                effort = self._effort(payload, model)
                fallback_model, fallback_effort = self._fallback_selection(payload, model, tenant_id=tenant_id)
            identity_started = time.monotonic_ns() if native_timing_enabled() else None
            idempotency_key = _idempotency_key(payload)
            base_key = _versioned_idempotency_key(
                str(payload.metadata.idempotency_key or payload.metadata.message_id or idempotency_key),
                audio_eligible=payload.metadata.audio_eligible,
            )
            if self.store.is_provider_stop_tombstone_active(
                tenant_id=tenant_id,
                owner_id=payload.metadata.owner_id,
                idempotency_keys=(idempotency_key, base_key),
            ):
                raise HTTPException(
                    status_code=409,
                    detail="GlassHive request was cancelled before native execution started",
                )
            for candidate_key in [
                idempotency_key,
                *_legacy_idempotency_keys(payload),
            ]:
                duplicate = self.store.get_provider_request(
                    tenant_id=tenant_id,
                    owner_id=payload.metadata.owner_id,
                    idempotency_key=candidate_key,
                )
                if duplicate:
                    if payload.metadata.native_invocation_id or duplicate.get("native_invocation_id"):
                        expected = {
                            "tenant_id": tenant_id, "owner_id": payload.metadata.owner_id,
                            "session_id": duplicate["session_id"], "idempotency_key": idempotency_key,
                            "message_id": payload.metadata.message_id, "stream_id": payload.metadata.stream_id,
                            "native_invocation_id": payload.metadata.native_invocation_id,
                            "native_body_sha256": payload.metadata.native_body_sha256,
                            "replay_decision_json": json.dumps({"request_authority_sha256":
                                self._request_authority_sha256(payload, model, effort,
                                    session_id=str(duplicate["session_id"]))}),
                        }
                        try:
                            self.store.assert_provider_invocation_matches(duplicate, expected)
                        except ProviderInvocationConflictError as exc:
                            raise HTTPException(status_code=409, detail=str(exc)) from exc
                    self._assert_duplicate_request_authority(
                        duplicate, payload, model, effort
                    )
                    if bool(duplicate.get("restore_hold")):
                        return duplicate
                    run_id = str(duplicate.get("run_id") or "")
                    run = self.store.get_run(run_id) if run_id else None
                    saved_graph_control = self._saved_graph_control(duplicate)
                    if saved_graph_control is _GRAPH_CONTROL_UNSET:
                        saved_graph_control = self._graph_transfer_control(
                            payload,
                            project_completed_graph=False,
                        )
                    bundle = self._run_local_native_bundle(
                        payload,
                        model,
                        effort,
                        saved_graph_control,
                        worker_id=str((run or {}).get("worker_id") or ""),
                    )
                    if run and self.service.attach_run_local_bundle(
                        run_id, bundle, provider_request_id=str(duplicate["request_id"]),
                        response_timeout_s=self._response_timeout_seconds(payload),
                        response_deadline_at=self._deadline_timestamp(
                            self._response_timeout_seconds(payload),
                            started_at=self._response_started_at(payload, received_at),
                        ),
                    ):
                        self._remember_request_local_bundle(str(duplicate["request_id"]), run_id, bundle)
                        self.service.reconcile_restart_authority_backlog_once()
                        self._start_assigned_run_before_deadline(
                            str(duplicate["request_id"]), run_id=run_id,
                            worker_id=str(run["worker_id"]),
                        )
                        duplicate = self.store.get_provider_request(str(duplicate["request_id"])) or duplicate
                    elif not run and str(duplicate.get("state") or "") in {"queued", "running"}:
                        session = self.store.get_provider_session_by_id(str(duplicate["session_id"]))
                        worker = self.store.get_worker(str((session or {}).get("worker_id") or ""))
                        if (
                            not session or not worker
                            or str(session.get("tenant_id") or "local") != tenant_id
                            or str(session.get("owner_id") or "") != payload.metadata.owner_id
                            or str(worker.get("tenant_id") or "local") != tenant_id
                            or str(worker.get("owner_id") or "") != payload.metadata.owner_id
                        ):
                            raise HTTPException(status_code=409, detail="The accepted request owner is unavailable")
                        duplicate = self._assign_pre_run_request(
                            duplicate, worker_id=str(worker["worker_id"]),
                            run_local_bundle=bundle,
                        )
                    return duplicate
            response_timeout_s = self._response_timeout_seconds(payload)
            response_deadline_at = self._deadline_timestamp(
                response_timeout_s,
                started_at=self._response_started_at(payload, received_at),
            )
            if response_deadline_at and (
                datetime.fromisoformat(response_deadline_at) <= datetime.now(timezone.utc)
            ):
                # A successor that waited for its predecessor's release keeps its original
                # deadline; once it has passed, nothing is admitted and nothing runs.
                raise HTTPException(status_code=409, detail={
                    "code": PROVIDER_RESPONSE_DEADLINE_FAILURE_CLASS,
                    "message": "The turn reached its response deadline before native execution started",
                })
            keys = _visible_message_keys(payload.messages, payload.metadata.visible_message_chain)
            protected = _protected_source_indices(payload, keys)
            current_input = _protected_source_indices(payload, keys, current_input=True)
            workspace = _resolve_workspace(payload.metadata.glasshive_options)
            _provider_admission_event(payload, "identity_source_prepared", identity_started)
            session_started = time.monotonic_ns() if native_timing_enabled() else None
            session_status = "failed"
            try:
                # Reject measured resource pressure before any new session/source effects.
                # Slot contention and unavailable probes retain native durable queue ownership.
                pressure = self.service._host_resource_capacity_error(docker_cached_only=True)
                if pressure is not None and pressure.capacity_class == "resource_pressure":
                    raise pressure
                session, new_native_session = self._session(
                    payload,
                    model,
                    workspace,
                    effort,
                    tenant_id=tenant_id,
                )
                session_status = "completed"
            except HostCapacityError as exc:
                metadata = payload.metadata
                if (metadata.native_invocation_id and metadata.native_body_sha256
                        and metadata.stream_id and metadata.message_id):
                    try:
                        accepted = self.store.get_provider_request(
                            tenant_id=tenant_id, owner_id=metadata.owner_id,
                            native_invocation_id=metadata.native_invocation_id,
                        )
                    except Exception:
                        accepted = True
                    if accepted is None:
                        exc.native_admission = {
                            "version": 1, "accepted": False,
                            "invocation_id": metadata.native_invocation_id,
                            "body_sha256": metadata.native_body_sha256,
                            "stream_id": metadata.stream_id,
                            "message_id": metadata.message_id,
                        }
                raise
            finally:
                _provider_admission_event(payload, "session_ready", session_started, status=session_status)
            context_started = time.monotonic_ns() if native_timing_enabled() else None
            turn_context = str(getattr(payload.metadata, "turn_context", "") or "")
            attachment_context = self._request_attachment_context(payload)
            historical_attachment_context = self._request_attachment_context(payload, historical=True)
            # Bounded admission: the same durable decision (ReplayDecisionV1) and the admitted
            # instruction are created atomically with the request row, so a rapid second turn or
            # a restart never observes a request without its admitted context.
            source_ordinals_by_index = {
                index: list(item["source_ordinals"])
                for item in payload.metadata.visible_message_chain if "source_ordinals" in item
                for index, key in keys.items()
                if index in current_input and key.startswith(f"msg:{item['id']}:")
            }
            stable_admission = payload.metadata.main_context_protocol == "main_context_v1"
            advancement_key = f"{payload.metadata.logical_turn_id}:{payload.metadata.logical_turn_revision}"
            session_manifest = self._session_manifest(session)
            native_context_epoch = str(session_manifest.get("native_context_epoch") or "")
            predecessor_id = str(session_manifest.get("continued_predecessor_request_id") or "")
            if native_context_epoch:
                advancement_key = f"{advancement_key}:{native_context_epoch}"
            pressure_projection: dict[str, Any] | None = None
            pressure_transition: dict[str, Any] | None = None
            for admission_attempt in range(3):
                current_session = self.store.get_provider_session_by_id(str(session["session_id"])) or session
                previous_history_count = int(current_session.get("history_count") or 0)
                state = self.store.get_provider_session_admission_state(
                    str(session["session_id"]), candidate_keys=keys.values(),
                ) if stable_admission else {}
                accepted_keys = set(state.get("accepted_visible_message_keys", []))
                unavailable = accepted_keys | set(state.get("reserved_visible_message_keys", []))
                visible_source_coverage_proven = self._native_source_coverage_proven(
                    session_manifest,
                    state,
                    keys,
                    new_native_session=new_native_session,
                )
                direct_replay_proof: dict[str, Any] = {}
                native_tool_evidence_coverage_proven = (
                    self._native_tool_evidence_coverage_proven(session, session_manifest,
                        direct_replay_proof=direct_replay_proof)
                )
                source_coverage_proven = (
                    visible_source_coverage_proven
                    and native_tool_evidence_coverage_proven
                )
                include_indices = (
                    {index for index, key in keys.items()
                     if key not in accepted_keys}
                    if stable_admission and not new_native_session else None
                )
                force_bootstrap = bool(
                    session_manifest.get("native_context_epoch_bootstrap_key")
                    or payload.metadata.provider_session_mode == "stateless"
                    or (
                        isinstance(payload.metadata.bootstrap_bundle.get("provider_capabilities"), dict)
                        and payload.metadata.bootstrap_bundle["provider_capabilities"].get("native_tools") is False
                        and payload.metadata.bootstrap_bundle["provider_capabilities"].get("conversation_process_reuse") is not True
                    )
                )
                if force_bootstrap:
                    include_indices = None
                start_at = (0 if force_bootstrap else previous_history_count
                            if not new_native_session and len(payload.messages) > previous_history_count else 0)
                instruction, replay_decision, _compaction = _admit_conversation_history(
                    payload.messages, start_at=start_at, turn_context=turn_context, model=model,
                    observed_chars_per_token=session_manifest.get("observed_chars_per_token"),
                    context_window=_effective_native_context_window(model, session_manifest)[0],
                    include_indices=include_indices, protected_indices=protected,
                    current_input_indices=current_input, source_ordinals_by_index=source_ordinals_by_index, attachment_context=attachment_context,
                    historical_attachment_context=historical_attachment_context,
                    delivery_by_index=_message_delivery_indices(payload, keys),
                )
                occupancy = self._native_occupancy_projection(
                    model, session_manifest, replay_decision
                )
                if occupancy["state"] == "pressure" and pressure_transition is None:
                    pressure_projection = occupancy
                    if source_coverage_proven:
                        # Only a coverage-proved rotation consumes a complete replay. An
                        # unproved delta keeps its existing native history; an unused larger
                        # replay must not reject that already-bounded admission.
                        replay_instruction, replay_source_decision, replay_compaction = (
                            _admit_conversation_history(
                                payload.messages,
                                start_at=0,
                                turn_context=turn_context,
                                model=model,
                                observed_chars_per_token=session_manifest.get(
                                    "observed_chars_per_token"
                                ),
                                context_window=_effective_native_context_window(model, session_manifest)[0],
                                include_indices=None,
                                protected_indices=protected,
                                current_input_indices=current_input,
                                source_ordinals_by_index=source_ordinals_by_index,
                                attachment_context=attachment_context,
                                historical_attachment_context=historical_attachment_context,
                                delivery_by_index=_message_delivery_indices(payload, keys),
                            )
                        )
                    tool_seed_pressure = False
                    if source_coverage_proven and model.harness_profile in DIRECT_PROFILES:
                        tool_seed_pressure = self._native_occupancy_projection(model, {
                            "native_context_seed_bytes": int(direct_replay_proof.get("bytes") or 0),
                            "observed_chars_per_token": session_manifest.get("observed_chars_per_token"),
                        }, replay_source_decision)["state"] == "pressure"
                    if not source_coverage_proven or tool_seed_pressure:
                        # A delta admission carries only the new turn. Rotating the native
                        # epoch here would discard the already accepted source, so leave the
                        # current context in place until the authenticated visible-message
                        # chain and native tool-evidence projection prove that the complete
                        # accepted source is present. Message count, renderer mode, and a
                        # force-bootstrap marker do not prove it.
                        replay_decision = {
                            **replay_decision,
                            "native_context_pressure_deferred": True,
                            "native_context_pressure_deferred_reason": (
                                "retained_tool_evidence_pressure" if tool_seed_pressure else "source_coverage_unproven"
                            ),
                        }
                    else:
                        prior_epoch = native_context_epoch
                        session, native_context_epoch = self._advance_native_context_epoch_for_pressure(
                            session, payload, model, effort, session_manifest,
                            direct_replay_proof=direct_replay_proof,
                        )
                        if native_context_epoch == prior_epoch:
                            replay_decision = {**replay_decision,
                                "native_context_pressure_deferred": True,
                                "native_context_pressure_deferred_reason": "context_replay_unavailable"}
                        else:
                            session_manifest = self._session_manifest(session)
                            advancement_key = (
                                f"{payload.metadata.logical_turn_id}:{payload.metadata.logical_turn_revision}"
                            )
                            if native_context_epoch:
                                advancement_key = f"{advancement_key}:{native_context_epoch}"
                            pressure_transition = {
                                "version": 1,
                                "reason": "native_occupancy_pressure",
                                "from_epoch": prior_epoch,
                                "to_epoch": native_context_epoch,
                                "worker_id": str(session.get("worker_id") or ""),
                            }
                            instruction, replay_decision, _compaction = (
                                replay_instruction,
                                replay_source_decision,
                                replay_compaction,
                            )
                            occupancy = self._native_occupancy_projection(
                                model, session_manifest, replay_decision
                            )
                predecessor_qualifier = ""
                if predecessor_id and payload.metadata.native_predecessor_supersession:
                    disposition = {"version": 1, "message_id": payload.metadata.native_predecessor_supersession.previous_response_message_id,
                                   "acknowledgement": "partial_removed", "surface": payload.metadata.surface}
                    predecessor_qualifier = "<message_delivery>" + json.dumps(disposition, sort_keys=True, separators=(",", ":")) + "</message_delivery>\n\n"
                    instruction = predecessor_qualifier + instruction
                replay_decision = {
                    **replay_decision,
                    "base_cursor": previous_history_count,
                    "provider_session_mode": payload.metadata.provider_session_mode,
                    "native_context_epoch": native_context_epoch,
                    "native_occupancy": pressure_projection or occupancy,
                    "native_context_transition": pressure_transition or {},
                    "native_source_coverage": (
                        "complete" if source_coverage_proven else "unproven"
                    ),
                    "native_tool_evidence_coverage": (
                        "complete"
                        if native_tool_evidence_coverage_proven
                        else "unproven"
                    ),
                    "completion_contract_v1": self._completion_contract(
                        payload, requested_model=requested_model,
                    ),
                    "request_authority_sha256": self._request_authority_sha256(
                        payload, model, effort, session_id=str(session["session_id"]),
                    ),
                }
                replay_decision.update({
                    "admitted_visible_message_keys": [
                        keys[index] for index in replay_decision["admitted_message_indices"]
                        if index in keys and keys[index] not in unavailable
                    ],
                    "input_visible_message_keys": list(keys.values()),
                })
                # Only an explicit provider-owned context declaration enables this path.
                # Core follow-ups may omit Core headers; omission is not provider authority.
                if not stable_admission and payload.metadata.main_context_owner == "provider_legacy":
                    replay_decision["main_context_owner"] = "provider_legacy"
                if stable_admission:
                    replay_decision.update({
                        "main_context_protocol": payload.metadata.main_context_protocol,
                        "main_context_owner": payload.metadata.main_context_owner,
                        "main_context_snapshot_sha256": payload.metadata.main_context_snapshot_sha256,
                        "context_epoch": payload.metadata.main_context_epoch,
                        "advancement_key": advancement_key,
                        "logical_turn_id": payload.metadata.logical_turn_id,
                        "logical_turn_revision": payload.metadata.logical_turn_revision,
                        "input_accepted_sources": [{"id": item["id"], "sha256": item["sha256"]}
                            for item in payload.metadata.visible_message_chain
                            if item.get("role") == "user" and item.get("accepted_source")],
                        **({"predecessor_request_id": predecessor_id,
                            "predecessor_supersession": payload.metadata.native_predecessor_supersession.model_dump()}
                           if predecessor_id and payload.metadata.native_predecessor_supersession else {}),
                        "response_message_key": f"msg:{payload.metadata.message_id}" if payload.metadata.message_id else "",
                        "request_authority_sha256": self._request_authority_sha256(
                            payload, model, effort, session_id=str(session["session_id"]),
                        ),
                    })
                fallback_instruction = ""
                if fallback_model is not None:
                    fallback_instruction, _fallback_decision, _fallback_compaction = _admit_conversation_history(
                        payload.messages, start_at=0, turn_context=turn_context, model=fallback_model,
                        observed_chars_per_token=session_manifest.get("observed_chars_per_token"),
                        context_window=_effective_native_context_window(fallback_model, session_manifest)[0],
                        protected_indices=protected,
                        current_input_indices=current_input,
                        source_ordinals_by_index=source_ordinals_by_index,
                        attachment_context=attachment_context,
                        historical_attachment_context=historical_attachment_context,
                        delivery_by_index=_message_delivery_indices(payload, keys),
                    )
                    fallback_instruction = predecessor_qualifier + fallback_instruction
                _provider_admission_event(payload, "context_admission_prepared", context_started)
                try:
                    with _provider_admission_phase(payload, "request_record_write"):
                        request_record, created = self.store.create_provider_request(
                            tenant_id=tenant_id, owner_id=payload.metadata.owner_id,
                            session_id=session["session_id"], idempotency_key=idempotency_key,
                            message_id=payload.metadata.message_id, stream_id=payload.metadata.stream_id,
                            requested_history_count=_caller_history_count(payload),
                            fallback_model_id=fallback_model.id if fallback_model is not None else "",
                            fallback_reasoning_effort=fallback_effort if fallback_model is not None else "",
                            fallback_instruction=fallback_instruction, replay_decision=replay_decision,
                            admitted_instruction=instruction, base_idempotency_key=base_key,
                            native_invocation_id=payload.metadata.native_invocation_id,
                            native_body_sha256=payload.metadata.native_body_sha256,
                            response_timeout_s=response_timeout_s,
                            response_deadline_at=response_deadline_at,
                        )
                    break
                except (ProviderInvocationConflictError, ProviderFamilyStoppedError) as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except ProviderAdmissionConflictError as exc:
                    context_started = time.monotonic_ns() if native_timing_enabled() else None
                    if admission_attempt == 2:
                        raise HTTPException(status_code=409, detail="The accepted source context advanced during admission") from exc
            if not created:
                self._assert_duplicate_request_authority(
                    request_record, payload, model, effort
                )
                return request_record
            if self._deadline_reached(request_record):
                expired_request, _ = self._expire_response_deadline(request_record)
                return expired_request
            if pressure_transition:
                current_session = self.store.get_provider_session_by_id(
                    str(session["session_id"])
                ) or session
                current_manifest = self._session_manifest(current_session)
                transition_key = str(
                    current_manifest.get("native_context_epoch_bootstrap_key") or ""
                )
                expected_transition_key = str(
                    payload.metadata.message_id or payload.metadata.idempotency_key or ""
                )
                if transition_key and transition_key == expected_transition_key:
                    current_manifest.pop("native_context_epoch_bootstrap_key", None)
                    current_manifest["native_context_epoch_state"] = "active"
                    self.store.update_provider_session_history(
                        str(current_session["session_id"]),
                        history_count=int(current_session.get("history_count") or 0),
                        context_manifest=current_manifest,
                    )
            self.store.add_provider_activity(
                request_record["request_id"],
                "queued",
                ACTIVITY_SUMMARIES["queued"],
                {"surface": payload.metadata.surface, "input_mode": payload.metadata.input_mode},
            )
            run_local_bundle = self._run_local_native_bundle(
                payload, model, effort, worker_id=str(session["worker_id"]))
            if model.harness_profile == "codex-cli" and source_coverage_proven:
                # Only the authenticated complete source can seed a fresh session after
                # authority preflight failed. Retain it in the existing ephemeral exact-run
                # bundle; render on failure, not on the normal critical path.
                run_local_bundle["_authority_recovery_source"] = {
                    "messages": [message.model_dump() for message in payload.messages],
                    "turn_context": turn_context,
                    "observed_chars_per_token": session_manifest.get("observed_chars_per_token"),
                    "protected_indices": list(protected),
                    "current_input_indices": list(current_input),
                    "source_ordinals_by_index": source_ordinals_by_index,
                    "attachment_context": attachment_context,
                    "historical_attachment_context": historical_attachment_context,
                    "delivery_by_index": _message_delivery_indices(payload, keys),
                    "predecessor_qualifier": predecessor_qualifier,
                }
            return self._assign_pre_run_request(
                request_record, worker_id=str(session["worker_id"]),
                run_local_bundle=run_local_bundle,
            )

    def _sync(self, request_record: dict[str, Any]) -> dict[str, Any]:
        # Streaming, activity polling, and detached reconciliation can observe the same
        # request concurrently. Serialize the idempotent transition so terminal activity and
        # session history are each committed exactly once.
        before = dict(request_record)
        timeout = self._request_timeout_seconds(request_record)
        if timeout is None or timeout <= 0:
            timeout = self._configured_response_timeout_seconds()
        request_record, _, _ = self._arbitrate_deadline_if_needed(
            request_record,
            timeout_seconds=timeout,
        )
        with self._sync_lock:
            outcome = self._sync_locked(request_record, defer_fallback=True)
        if isinstance(outcome, DeferredFallbackStart):
            # Start the serial fallback outside the sync lock: provisioning the fallback worker
            # must not block concurrent pollers, and the durable claim already elected one starter.
            self._notify_request_transition(before, outcome.request_record)
            outcome = self._start_serial_fallback(
                outcome.request_record,
                outcome.run,
                claimed_request=outcome.request_record,
            )
        elif isinstance(outcome, DeferredContextRecoveryStart):
            self._notify_request_transition(before, outcome.request_record)
            outcome = self._start_context_recovery(
                outcome.request_record,
                outcome.run,
                claimed_request=outcome.request_record,
            )
        self._notify_request_transition(before, outcome)
        return outcome

    def _notify_request_transition(self, before: dict[str, Any], after: dict[str, Any]) -> None:
        """Wake attached readers after a durable lifecycle change, including replacement runs."""
        keys = ("run_id", "state", "fallback_state")
        if tuple(before.get(key) for key in keys) == tuple(after.get(key) for key in keys):
            return
        notifications = getattr(self.service, "run_notifications", None)
        if notifications is not None:
            for run_id in {str(before.get("run_id") or ""), str(after.get("run_id") or "")} - {""}:
                notifications.notify(run_id)

    @staticmethod
    def _fallback_claim_stale(request_record: dict[str, Any]) -> bool:
        if str(request_record.get("fallback_state") or "") != "claimed":
            return False
        raw = str(request_record.get("updated_at") or "").strip()
        try:
            claimed_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return True
        if claimed_at.tzinfo is None:
            claimed_at = claimed_at.replace(tzinfo=UTC)
        return datetime.now(UTC) >= claimed_at.astimezone(UTC) + timedelta(
            seconds=SERIAL_FALLBACK_CLAIM_TIMEOUT_SEC
        )

    def _sync_locked(
        self,
        request_record: dict[str, Any],
        *,
        defer_fallback: bool = False,
    ) -> dict[str, Any] | DeferredFallbackStart | DeferredContextRecoveryStart:
        request_id = str(request_record["request_id"])
        request_record = self.store.get_provider_request(request_id) or request_record
        if bool(request_record.get("restore_hold")):
            return request_record
        # Cancellation is an irreversible authoring boundary. In particular, a host process
        # that exits after an interrupt must never resurrect the client-visible request.
        if str(request_record.get("state") or "") in {"cancelled", "failed"}:
            return request_record
        # The pass that commits a turn's response settles that turn's session. A later pass
        # (the run processor, an activity read, a same-key retry) may run after newer turns
        # wrote the session, so it must not write this turn's older view of it.
        settled_before_this_pass = str(request_record.get("state") or "") == "completed" and bool(
            str(request_record.get("response_json") or "").strip()
        )
        run_id = str(request_record.get("run_id") or "")
        if not run_id:
            return request_record
        run = self.store.get_run(run_id)
        if not run:
            return request_record
        activities = self.store.list_provider_activity(request_id)
        activity_types = {str(item["event_type"]) for item in activities}
        run_state = str(run.get("state") or "queued")
        if run_state == "completed" and not request_record.get("response_json") and callable(
            getattr(self.service.runtime, "provider_activity_log", None)
        ):
            native_output = self._native_terminal_output_snapshot(request_record, run)
            if native_output is None:
                failure_text = "Harness exited without a terminal authored response event"
                self.store.update_run(
                    run_id,
                    state="failed",
                    error_text=failure_text,
                    failure_class="missing_terminal_response",
                    failure_user_message=failure_text,
                    failure_retryable=0,
                )
                run = self.store.get_run(run_id) or run
                run_state = "failed"
        execution_started = bool(run.get("started_at") or run_state != "queued")
        if execution_started and "started" not in activity_types:
            self.store.add_provider_activity_once(
                request_id, "started", ACTIVITY_SUMMARIES["started"]
            )
        # A harness log can become readable just before the processor's durable
        # run-state update is visible. Never publish native tool/file activity
        # ahead of the normalized `started` event.
        if execution_started:
            self._sync_native_activity(request_record, run)
        activities = self.store.list_provider_activity(request_id)
        activity_types = {str(item["event_type"]) for item in activities}
        if run_state == "queued" and run.get("retry_after") and "waiting" not in activity_types:
            self.store.add_provider_activity(
                request_id,
                "waiting",
                ACTIVITY_SUMMARIES["waiting"],
                {"retry_after": run.get("retry_after")},
            )
        if run_state == "needs_input":
            updated = self.store.commit_provider_request_terminal(
                request_id, expected_run_id=run_id, state="failed",
                summary=ACTIVITY_SUMMARIES["failed"], activity_payload={
                    "failure_class": str(run.get("failure_class") or "needs_input"),
                    "failure_retryable": bool(run.get("failure_retryable")),
                    "failure_structured": bool(run.get("failure_structured")),
                    "needs_input": True,
                },
            ) or request_record
            self._forget_request_local_bundle(request_id)
            self.service.reconcile_restart_authority_backlog_once()
            return updated
        if run_state not in TERMINAL_RUN_STATES:
            desired_state = "running" if run_state == "running" else "queued"
            if str(request_record.get("state") or "") == desired_state:
                # Polls do not renew a request/control clock. Refresh at this boundary so a
                # concurrent Stop, deadline or restore hold wins over the observed run state.
                return self.store.get_provider_request(request_id) or request_record
            return self.store.update_provider_request_if_state(
                request_id, ("queued", "running"),
                state=desired_state,
            ) or self.store.get_provider_request(request_id) or request_record

        fallback_state = str(request_record.get("fallback_state") or "")
        if fallback_state == "claimed" and self._fallback_claim_stale(request_record):
            failed_claim = self.store.fail_stale_provider_request_fallback(
                request_id,
                claimed_before=str(request_record.get("updated_at") or ""),
            )
            if failed_claim:
                self.store.add_provider_activity_once(
                    request_id,
                    "failed",
                    ACTIVITY_SUMMARIES["failed"],
                    {"failure_class": "provider_fallback_claim_expired"},
                )
                self._forget_request_local_bundle(request_id)
                return failed_claim
            request_record = self.store.get_provider_request(request_id) or request_record
            fallback_state = str(request_record.get("fallback_state") or "")
        if fallback_state in {"claimed", "context_recovery_claimed"}:
            # Another observer already owns the serial transition outside this lock. Its old
            # failed run must not become a terminal request while the replacement is attaching.
            return request_record

        if run_state == "failed" and self._context_recovery_eligible(
            request_record, run, activity_types
        ):
            if defer_fallback:
                claimed = self.store.claim_provider_request_context_recovery(
                    request_id,
                    expected_run_id=run_id,
                )
                if not claimed:
                    return self.store.get_provider_request(request_id) or request_record
                return DeferredContextRecoveryStart(claimed, run)
            return self._start_context_recovery(request_record, run)

        if run_state == "failed" and self._serial_fallback_eligible(request_record, run, activity_types):
            # A structured provider quota/rate-limit failure of the primary continues this exact
            # turn on the armed fallback model instead of failing the request.
            if defer_fallback:
                claimed = self.store.claim_provider_request_fallback(
                    request_id,
                    expected_run_id=run_id,
                )
                if not claimed:
                    return self.store.get_provider_request(request_id) or request_record
                return DeferredFallbackStart(claimed, run)
            return self._start_serial_fallback(request_record, run)
        involuntary_interruption = (
            run_state == "interrupted"
            and bool(run.get("failure_retryable"))
            and bool(run.get("failure_structured"))
        )
        final_state = (
            "completed"
            if run_state == "completed"
            else "failed"
            if involuntary_interruption
            else "cancelled"
            if run_state in {"cancelled", "interrupted"}
            else "failed"
        )
        contract = self._saved_completion_contract(request_record)
        response_json = str(request_record.get("response_json") or "")
        if final_state == "completed" and contract and not response_json:
            try:
                response_json = json.dumps(
                    self._build_canonical_response(request_record, run, contract), separators=(",", ":"),
                )
            except HTTPException as exc:
                final_state = "failed"
                if isinstance(exc.detail, dict) and exc.detail.get("code") == "provider_response_failed":
                    # An authored empty answer is a provider result failure, not completed work.
                    # Keep the raw native output for audit; the host owns its configured fallback.
                    self.store.update_run(
                        run_id, state="failed", failure_class="provider_response_failed",
                        failure_user_message=str(exc.detail["message"]),
                        failure_retryable=1, failure_structured=1,
                    )
                    run = self.store.get_run(run_id) or run
                elif isinstance(exc.detail, dict) and exc.detail.get("code") == "native_output_files_identity_unavailable":
                    self.store.update_run(
                        run_id, failure_class=exc.detail["code"],
                        failure_user_message=str(exc.detail["message"]),
                        failure_retryable=0, failure_structured=1,
                    )
                    run = self.store.get_run(run_id) or run
                else:
                    self.store.update_run(run_id, failure_class="invalid_agent_builder_control_output",
                        failure_user_message="GlassHive harness returned invalid Agent Builder graph control output")
        if final_state == "completed" and not response_json:
            # Legacy records have no retained parser contract. Connected callers may still
            # finish them with their original payload; result lookup never guesses one.
            updated = self.store.update_provider_request_if_state(
                request_id, ("queued", "running"), state=final_state,
            ) or self.store.get_provider_request(request_id) or request_record
            if final_state not in activity_types:
                self.store.add_provider_activity_once(
                    request_id, final_state, ACTIVITY_SUMMARIES[final_state]
                )
        else:
            updated = self.store.commit_provider_request_terminal(
                request_id, expected_run_id=run_id, state=final_state, response_json=response_json,
                summary=ACTIVITY_SUMMARIES[final_state],
                activity_payload={"failure_class": str(run.get("failure_class") or "")} if final_state == "failed" else {},
            ) or request_record
        final_state = str(updated.get("state") or "")
        if final_state == "completed":
            current_session = self.store.get_provider_session_by_id(
                str(request_record["session_id"])
            ) or {}
            visible_history_count = max(
                int(current_session.get("history_count") or 0),
                int(request_record.get("requested_history_count") or 0) + 1,
            )
            current_manifest = self._session_manifest(current_session)
            decision = json.loads(str(request_record.get("replay_decision_json") or "{}"))
            next_manifest = {
                **current_manifest,
                "messages": visible_history_count,
                "last_request_id": request_id,
                "last_accepted_replay_decision_v1": decision,
            }
            response_text = self._native_output_snapshot(request_record, run)
            if not response_text and response_json:
                try:
                    saved_response = json.loads(response_json)
                    saved_message = (
                        saved_response.get("choices", [{}])[0].get("message", {})
                        if isinstance(saved_response, dict)
                        else {}
                    )
                    response_text = _message_text(
                        saved_message.get("content")
                        if isinstance(saved_message, dict)
                        else ""
                    )
                except (IndexError, TypeError, ValueError, json.JSONDecodeError):
                    response_text = ""
            if decision.get("main_context_protocol") == "main_context_v1":
                response_key = str(decision.get("response_message_key") or "")
                response_content_key = (
                    f"{response_key}:{_visible_content_sha256(ChatMessage(role='assistant', content=response_text))}"
                    if response_key and response_text else ""
                )
                next_manifest["accepted_visible_message_keys"] = list(dict.fromkeys([
                    *current_manifest.get("accepted_visible_message_keys", []),
                    *decision.get("admitted_visible_message_keys", []),
                    *([response_key] if response_key else []),
                    *([response_content_key] if response_content_key else []),
                ]))
                self.store.advance_provider_session_history(
                    str(request_record["session_id"]), request_id=request_id,
                    advancement_key=str(decision["advancement_key"]),
                    expected_history_count=int(decision.get("base_cursor") or 0),
                    history_count=visible_history_count, context_manifest=next_manifest,
                )
            else:
                response_key = ""
                if response_text:
                    prefix = (
                        "fpv2:assistant:"
                        + _visible_content_sha256(
                            ChatMessage(role="assistant", content=response_text)
                        )
                        + ":"
                    )
                    prior_occurrences = [
                        int(key[len(prefix):])
                        for key in decision.get("input_visible_message_keys", [])
                        if isinstance(key, str) and key.startswith(prefix)
                        and key[len(prefix):].isdigit()
                    ]
                    response_key = prefix + str(max(prior_occurrences, default=0) + 1)
                next_manifest["accepted_visible_message_keys"] = list(dict.fromkeys([
                    *current_manifest.get("accepted_visible_message_keys", []),
                    *decision.get("admitted_visible_message_keys", []),
                    *([response_key] if response_key else []),
                ]))
                # This write replaces the whole manifest. Main-context turns above advance
                # through a transaction fenced by their accepted advancement key instead.
                if not settled_before_this_pass:
                    self.store.update_provider_session_history(
                        str(request_record["session_id"]), history_count=visible_history_count,
                        context_manifest=next_manifest,
                    )
        return updated

    def _reconcile_detached_request_once(self, request_id: str) -> bool:
        record = self.store.get_provider_request(request_id)
        repair_saved_result = bool(record and record.get("state") == "completed"
                                   and not record.get("response_json") and self._saved_completion_contract(record))
        if not record or (str(record.get("state") or "") in TERMINAL_REQUEST_STATES and not repair_saved_result):
            return False
        run_id = str(record.get("run_id") or "").strip()
        if not run_id:
            if not str(record.get("admitted_instruction") or "").strip():
                # Older interrupted rows lack the durable instruction needed
                # for exact retry. Keep their original terminal behavior.
                with self.store._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    changed = conn.execute(
                        "UPDATE provider_requests SET state='failed',updated_at=? "
                        "WHERE request_id=? AND restore_hold=0 AND state IN ('queued','running') "
                        "AND (run_id IS NULL OR run_id='')",
                        (datetime.now(timezone.utc).isoformat(), request_id),
                    ).rowcount
                if changed:
                    self.store.add_provider_activity(
                        request_id, "failed", ACTIVITY_SUMMARIES["failed"],
                        {"failure_class": "prestart_interrupted"},
                    )
                return False
            # The exact admitted instruction and absolute deadline are durable.
            # No native invocation exists to resume in the background, and its
            # invocation-local grants must arrive with an authorized same-key
            # retry. Keep the request queued until then or until its deadline.
            if self._deadline_reached(record):
                self._expire_response_deadline(record)
            elif "waiting" not in {
                str(item.get("event_type") or "")
                for item in self.store.list_provider_activity(request_id)
            }:
                current = self.store.get_provider_request(request_id) or {}
                if str(current.get("state") or "") in {"queued", "running"} and not current.get("run_id"):
                    self.store.add_provider_activity(
                        request_id, "waiting", ACTIVITY_SUMMARIES["waiting"],
                        {"failure_class": "prestart_retry_required"},
                    )
            # Keep the detached deadline observer alive after restart. A
            # request with no native run still becomes terminal at its
            # original absolute deadline, even without a polling client.
            return bool(
                str(record.get("response_deadline_at") or "").strip()
                and str((self.store.get_provider_request(request_id) or {}).get("state") or "")
                in {"queued", "running"}
            )
        run = self.store.get_run(run_id) if run_id else None
        if not run:
            if "failed" not in {
                str(item.get("event_type") or "")
                for item in self.store.list_provider_activity(request_id)
            }:
                self.store.add_provider_activity(
                    request_id,
                    "failed",
                    ACTIVITY_SUMMARIES["failed"],
                    {"failure_class": "durable_run_missing"},
                )
            self.store.update_provider_request(request_id, state="failed")
            return False
        if run and str(run.get("state") or "") == "running":
            session = self.store.get_provider_session_by_id(str(record.get("session_id") or ""))
            worker_id = str((session or {}).get("worker_id") or "").strip()
            if worker_id:
                # The original queue processor is process-local. After an API restart,
                # heal_worker recovers a completed native transcript and finalizes the
                # durable run without starting a second authoring process.
                self.service.heal_worker(worker_id)
        self._sync(record)
        record = self.store.get_provider_request(request_id)
        return bool(record and str(record.get("state") or "") not in TERMINAL_REQUEST_STATES)

    def _detached_reconciliation_loop(self) -> None:
        try:
            while not self._detached_reconciliation_stop.is_set():
                with self._detached_reconciliation_lock:
                    request_ids = sorted(self._detached_reconciliations)
                    if not request_ids:
                        self._detached_reconciliation_thread = None
                        return
                for request_id in request_ids:
                    if self._detached_reconciliation_stop.is_set():
                        return
                    try:
                        keep = self._reconcile_detached_request_once(request_id)
                    except Exception as error:
                        # One malformed durable record must not terminate reconciliation for every
                        # other active request. Log only the request id and error class; request
                        # content and private paths never belong in provider logs.
                        logger.warning(
                            "GlassHive detached request reconciliation failed",
                            extra={
                                "request_id": request_id,
                                "error_type": type(error).__name__,
                            },
                        )
                        keep = _is_transient_store_contention(error)
                    if not keep:
                        with self._detached_reconciliation_lock:
                            self._detached_reconciliations.discard(request_id)
                self._detached_reconciliation_stop.wait(0.2)
        finally:
            with self._detached_reconciliation_lock:
                if self._detached_reconciliation_thread is threading.current_thread():
                    self._detached_reconciliation_thread = None

    def _ensure_detached_reconciliation(self, request_id: str) -> None:
        with self._detached_reconciliation_lock:
            if self._detached_reconciliation_stop.is_set():
                return
            self._detached_reconciliations.add(request_id)
            if not self._detached_reconciliation_thread or not self._detached_reconciliation_thread.is_alive():
                thread_to_start = threading.Thread(
                    target=self._detached_reconciliation_loop,
                    daemon=True,
                    name="glasshive-provider-reconcile",
                )
                self._detached_reconciliation_thread = thread_to_start
                # Publish only a started thread. The reconciliation target acquires this same
                # lock before doing work, so it cannot race ahead of the owning state update.
                thread_to_start.start()

    def shutdown(self, *, timeout_seconds: float = 10.0) -> None:
        """Stop provider background work before its Store and service dependencies close."""

        with self._detached_reconciliation_lock:
            self._detached_reconciliation_stop.set()
            thread = self._detached_reconciliation_thread
            retention_thread = self._retention_thread
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        for owned_thread, label in (
            (thread, "detached reconciliation"), (retention_thread, "provider retention"),
        ):
            if owned_thread is None:
                continue
            if owned_thread is threading.current_thread():
                raise RuntimeError(f"GlassHive {label} cannot join itself")
            owned_thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if owned_thread.is_alive():
                raise RuntimeError(f"GlassHive {label} did not stop")
        with self._detached_reconciliation_lock:
            self._detached_reconciliations.clear()
            if self._detached_reconciliation_thread is thread:
                self._detached_reconciliation_thread = None
            self._retention_thread = None

    def _sync_native_activity(self, request_record: dict[str, Any], run: dict[str, Any]) -> None:
        collector = getattr(self.service.runtime, "provider_activity_log", None)
        if not callable(collector):
            return
        session = self.store.get_provider_session_by_id(str(request_record["session_id"]))
        if not session:
            return
        worker = self.store.get_worker(str(run.get("worker_id") or ""))
        if not worker:
            return
        try:
            profile, stdout = collector(_provider_log_worker(worker, run), str(run.get("run_id") or ""))
        except (OSError, RuntimeError, ValueError):
            return
        excluded_prefix_bytes = _native_log_excluded_prefix_bytes(str(stdout or ""))
        if excluded_prefix_bytes:
            manifest = self._session_manifest(session)
            compactions = list(manifest.get("compactions") or [])
            compaction = {
                "kind": "native_log_window",
                "excluded_prefix_bytes": excluded_prefix_bytes,
            }
            if not compactions or compactions[-1] != compaction:
                compactions.append(compaction)
                self.store.update_provider_session_history(
                    str(session["session_id"]),
                    history_count=int(session.get("history_count") or 0),
                    context_manifest={**manifest, "compactions": compactions[-20:]},
                )
        existing_source_ids: set[str] = set()
        for activity in self.store.list_provider_activity(str(request_record["request_id"])):
            try:
                activity_payload = json.loads(str(activity.get("payload_json") or "{}"))
            except json.JSONDecodeError:
                continue
            if isinstance(activity_payload, dict) and activity_payload.get("source_event_id"):
                existing_source_ids.add(str(activity_payload["source_event_id"]))
        for event in _normalized_harness_activity(str(profile or ""), str(stdout or "")):
            source_event_id = str(event["payload"].get("source_event_id") or "")
            if not source_event_id or source_event_id in existing_source_ids:
                continue
            self.store.add_provider_activity(
                str(request_record["request_id"]),
                str(event["event_type"]),
                str(event["summary"]),
                dict(event["payload"]),
            )
            existing_source_ids.add(source_event_id)
        commentary = getattr(self.service.runtime, "provider_commentary_log", None)
        if callable(commentary) and run.get("state") == "running":
            try:
                admission = json.loads(request_record.get("replay_decision_json") or "{}")
                _, public_log = commentary(_provider_log_worker(worker, run), str(run["run_id"]),
                    instruction_sha256=str(admission.get("instruction_sha256") or ""))
                for event in _native_commentary_events(public_log, run):
                    if event["source_event_id"] not in existing_source_ids:
                        self.store.add_provider_activity(str(request_record["request_id"]),
                            "public-commentary", "Native public progress", event)
                        existing_source_ids.add(event["source_event_id"])
            except (OSError, RuntimeError, TypeError, ValueError):
                pass

    def _native_output_snapshot(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
    ) -> str:
        return self._native_terminal_output_snapshot(request_record, run) or ""

    def _native_delivery_ranges(self, request_record, run, visible_output):
        """Carry exact native part choices through the existing public-output projection."""
        collector = getattr(self.service.runtime, "provider_activity_log", None)
        worker = self.store.get_worker(str(run.get("worker_id") or ""))
        if not callable(collector) or not worker:
            return None
        try:
            profile, stdout = collector(_provider_log_worker(worker, run), str(run.get("run_id") or ""))
            raw = _native_terminal_text(profile, stdout) if _native_event_profile(profile) == "grok-build" else None
            if raw is None:
                return None
            event = next((json.loads(line) for line in reversed(stdout.splitlines())
                if line.startswith('{') and json.loads(line).get("type") == "grok.result"), None)
            if not event or "deliveryDispositionRanges" not in event:
                return None
            ranges = event["deliveryDispositionRanges"]
            source = json.loads(raw, object_pairs_hook=_unique_json_object)
            text = source["content"]
            encoded = text.encode("utf-16-le")
            if not isinstance(ranges, list):
                return []
            sources = (self._native_citation_sources_snapshot(request_record, run)
                       if _PRIVATE_CITATION_RUN_RE.search(text) else ())
            projected = []
            cursor = public_cursor = 0
            for item in ranges:
                choice = item.get("disposition") if isinstance(item, dict) else None
                end = item.get("end") if isinstance(item, dict) else None
                if (not isinstance(item, dict) or set(item) != {"start", "end", "disposition"}
                        or type(item.get("start")) is not int or item["start"] != cursor
                        or type(end) is not int or end <= cursor or end * 2 > len(encoded)
                        or not isinstance(choice, dict)
                        or set(choice) != {"version", "audio", "required", "valid", "source"}
                        or type(choice.get("version")) is not int or choice["version"] != 1
                        or choice.get("audio") not in {"eligible", "skip"}
                        or choice.get("required") is not True or choice.get("valid") is not True
                        or choice.get("source") != "model"):
                    return []
                prefix = encoded[:end * 2].decode("utf-16-le")
                envelope = json.dumps({**source, "content": prefix}, ensure_ascii=False)
                rendered = _redact_provider_output(self.service.render_provider_native_images(
                    request_record, run, envelope, include_captured_files=False), sources)
                public_prefix = json.loads(rendered)["content"]
                public_end = len(public_prefix.encode("utf-16-le")) // 2
                if not visible_output.startswith(public_prefix) or public_end < public_cursor:
                    return []
                if public_end > public_cursor:
                    projected.append({"start": public_cursor, "end": public_end, "disposition": choice})
                cursor, public_cursor = end, public_end
            return projected if cursor * 2 == len(encoded) and public_cursor * 2 == len(visible_output.encode("utf-16-le")) else []
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            return []

    def _native_terminal_output_snapshot(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
    ) -> str | None:
        collector = getattr(self.service.runtime, "provider_activity_log", None)
        if not callable(collector):
            return None
        session = self.store.get_provider_session_by_id(str(request_record["session_id"]))
        if not session:
            return None
        worker = self.store.get_worker(str(run.get("worker_id") or ""))
        if not worker:
            return None
        try:
            profile, stdout = collector(_provider_log_worker(worker, run), str(run.get("run_id") or ""))
        except (OSError, RuntimeError, ValueError):
            return None
        contract = self._saved_completion_contract(request_record) or {}
        return _native_terminal_text(str(profile or ""), str(stdout or ""),
            contract.get("graph_control"), contract.get("delivery_control"), contract.get("response_contract"))

    def safety_stop(self, request_id: str) -> dict[str, str] | None:
        """Whether the provider's safety check stopped a response of this request's own native run."""
        record = self.store.get_provider_request(str(request_id)) if request_id else None
        run = self.store.get_run(str(record.get("run_id") or "")) if record and record.get("run_id") else None
        worker = self.store.get_worker(str(run.get("worker_id") or "")) if run else None
        collector = getattr(self.service.runtime, "provider_activity_log", None)
        if not run or not worker or not callable(collector):
            return None
        try:
            profile, stdout = collector(_provider_log_worker(worker, run), str(run["run_id"]))
        except (OSError, RuntimeError, ValueError):
            return None
        return native_safety_stop(str(profile or ""), str(stdout or ""))

    def _native_effective_model(
        self, record: dict[str, Any], run: dict[str, Any], contract: dict[str, Any],
    ) -> str | None:
        """Read actual selection under this attempt's primary or elected fallback authority."""
        original = str(contract.get("model") or "")
        fallback_started = str(record.get("fallback_state") or "") == "started"
        configured = str(record.get("fallback_model_id") or "") if fallback_started else original
        sealed = record.get("state") == "completed" and bool(record.get("response_json"))
        if configured != "grok-build:grok-4.7-build-fast" and not fallback_started:
            return configured
        if not run.get("run_id"):
            return None
        session = self.store.get_provider_session_by_id(str(record["session_id"])) or {}
        worker = self.store.get_worker(str(run.get("worker_id") or "")) or {}
        profile, separator, native_model = configured.partition(":")
        # The elected Worker runs the catalog's native model for this id, which is not always the
        # text after the colon: Codex's usual model ("codex-cli:native-default") has none (no -m).
        catalog = GLASSHIVE_MODELS.get(configured)
        worker_model = catalog.native_model if catalog is not None else native_model
        if (session.get("owner_id") != record.get("owner_id")
                or worker.get("owner_id") != record.get("owner_id")
                or str(record.get("run_id") or "") != str(run.get("run_id") or "")
                or (fallback_started and (
                    not separator or not native_model
                    or not record.get("fallback_from_run_id")
                    or str(record["fallback_from_run_id"]) == str(run["run_id"])
                    # Later turns can move the session pointer. Sealed replay retains
                    # the exact elected run/worker, source and canonical model authority.
                    or (not sealed and (session.get("model_id") != configured
                        or session.get("worker_id") != worker.get("worker_id")))
                    or worker.get("profile") != profile
                    or worker.get("model") != worker_model))):
            raise HTTPException(status_code=502, detail="Native model selection identity is unavailable")
        if sealed:
            canonical = json.loads(record["response_json"])
            actual = str(canonical.get("model") or "")
            requested = (canonical.get("glasshive") or {}).get("requested_model", actual)
            if (requested != str(contract.get("requested_model") or original)
                    or not (actual == configured or (
                        configured == "grok-build:grok-4.7-build-fast"
                        and actual == "grok-build:grok-4.7"))):
                raise HTTPException(status_code=502, detail="Saved native model selection is invalid")
            return actual
        if profile != "grok-build":
            return configured
        collector = getattr(self.service.runtime, "provider_activity_log", None)
        if not callable(collector):
            return configured
        observed_profile, stdout = collector(_provider_log_worker(worker, run), str(run["run_id"]))
        if observed_profile != profile:
            raise HTTPException(status_code=502, detail="Native model selection profile does not match its authority")
        selected = []
        for line in str(stdout or "").splitlines():
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(event, dict) and event.get("type") == "grok.session.started":
                selected.append(event)
        if not selected:
            return None
        effective = validated_session_model(selected[0], native_model)
        if (len(selected) != 1 or effective is None
                or not isinstance(selected[0].get("session_id"), str) or not selected[0]["session_id"]
                or (run.get("native_session_id")
                    and run["native_session_id"] != selected[0]["session_id"])):
            raise HTTPException(status_code=502, detail="Native model selection does not match its authored choice")
        return "grok-build:" + effective

    def _native_preview_snapshot(self, record: dict[str, Any], run: dict[str, Any],
                                 payload: ChatCompletionRequest, graph_control: Any,
                                 delivery_control: Any) -> dict[str, Any] | None:
        metadata = payload.metadata
        if (not metadata or metadata.actor_kind != "external_user" or metadata.origin != "interactive"
                or not record.get("native_invocation_id") or not record.get("message_id")
                or record.get("state") in TERMINAL_REQUEST_STATES
                or str(record.get("run_id") or "") != str(run.get("run_id") or "")):
            return None
        collector = getattr(self.service.runtime, "provider_activity_log", None)
        session = self.store.get_provider_session_by_id(str(record["session_id"]))
        worker = self.store.get_worker(str(run.get("worker_id") or "")) if session else None
        if (not callable(collector) or not worker or worker.get("owner_id") != record.get("owner_id")
                or session.get("owner_id") != record.get("owner_id")):
            return None
        try:
            profile, stdout = collector(_provider_log_worker(worker, run), str(run["run_id"]))
        except (OSError, RuntimeError, ValueError):
            return None
        preview = _native_authored_preview(str(profile), str(stdout), graph_control, delivery_control)
        if preview is None:
            return None
        return {"version": 1, "invocation_id": record["native_invocation_id"],
                "message_id": record["message_id"], **preview}

    def _accepted_spoken_family(self, record: dict[str, Any]) -> bool:
        """Reuse the current Core reservation's accepted native family without inventing an invocation."""
        def decision(value: dict[str, Any]) -> dict[str, Any]:
            try:
                parsed = json.loads(str(value.get("replay_decision_json") or "{}"))
            except (TypeError, ValueError):
                return {}
            return parsed if isinstance(parsed, dict) else {}

        def accepted(value: dict[str, Any]) -> bool:
            return (value.get("admission_state") == "accepted"
                    and value.get("main_context_protocol") == "main_context_v1"
                    and value.get("main_context_owner") == "core")

        current = decision(record)
        if (current.get("admission_state") != "reserved"
                or current.get("main_context_protocol") != "main_context_v1"
                or current.get("main_context_owner") != "core"
                or current.get("family_continuation_v1") is not True
                or not record.get("request_id")):
            return False
        fresh = self.store.get_provider_request(str(record["request_id"]))
        if (not fresh or fresh.get("state") not in {"queued", "running"}
                or fresh.get("run_id") != record.get("run_id")
                or fresh.get("replay_decision_json") != record.get("replay_decision_json")
                or fresh.get("restore_hold")):
            return False
        session = self.store.get_provider_session_by_id(str(record.get("session_id") or "")) or {}
        manifest = self._session_manifest(session)
        if (session.get("owner_id") != record.get("owner_id")
                or manifest.get("last_native_admission_request_id") != record["request_id"]
                or type(current.get("admission_sequence")) is not int
                or current["admission_sequence"] <= 0
                or manifest.get("admission_sequence") != current["admission_sequence"]):
            return False
        record_keys = ("tenant_id", "owner_id", "session_id", "message_id", "stream_id")
        decision_keys = ("logical_turn_id", "logical_turn_revision", "context_epoch",
                         "main_context_snapshot_sha256", "advancement_key", "response_message_key")
        if (any(not record.get(key) for key in record_keys)
                or any(not current.get(key) for key in decision_keys)
                or type(current["logical_turn_revision"]) is not int
                or current["logical_turn_revision"] <= 0
                or current["response_message_key"] != f"msg:{record['message_id']}"):
            return False
        seen = {str(record.get("request_id") or "")}
        while current.get("family_continuation_v1") is True:
            parent_id = str(current.get("family_continuation_of_request_id") or "")
            if not parent_id or parent_id in seen:
                return False
            seen.add(parent_id)
            parent = self.store.get_provider_request(parent_id)
            if (not parent or parent.get("request_id") != parent_id
                    or parent.get("state") != "completed" or not parent.get("response_json")
                    or any(parent.get(key) != record.get(key) for key in record_keys)):
                return False
            prior = decision(parent)
            if (not accepted(prior)
                    or any(prior.get(key) != current.get(key) for key in decision_keys)):
                return False
            if parent.get("native_invocation_id") and parent.get("native_body_sha256"):
                return True
            current = prior
        return False

    def _provider_owned_spoken_request(self, record: dict[str, Any], run: dict[str, Any],
                                      payload: ChatCompletionRequest) -> bool:
        """Use native API admission, never the absence of a Core invocation, as speech authority."""
        metadata = payload.metadata
        try:
            decision = json.loads(str(record.get("replay_decision_json") or "{}"))
        except (TypeError, ValueError):
            return False
        if (not isinstance(decision, dict) or decision.get("main_context_owner") != "provider_legacy"
                or decision.get("main_context_protocol") or decision.get("family_continuation_v1")
                or record.get("native_invocation_id") or record.get("native_body_sha256")
                or not metadata or metadata.main_context_protocol
                or metadata.main_context_owner != "provider_legacy"
                or metadata.audio_eligible is not True
                or metadata.owner_id != record.get("owner_id")
                or not record.get("message_id") or metadata.message_id != record["message_id"]
                or not record.get("stream_id") or metadata.stream_id != record["stream_id"]
                or not decision.get("request_authority_sha256")):
            return False
        contract = decision.get("completion_contract_v1")
        if (not isinstance(contract, dict) or contract.get("version") != 1
                or contract.get("surface") != "voice"
                or contract.get("delivery_control") != {"version": 1, "audio_eligible": True}):
            return False
        lookup = getattr(self.store, "current_provider_speech_request", None)
        if not callable(lookup):
            return False
        fresh = lookup(str(record.get("request_id") or ""), str(run.get("run_id") or ""),
                       str(run.get("active_attempt_id") or ""))
        keys = ("request_id", "run_id", "tenant_id", "owner_id", "session_id", "message_id",
                "stream_id", "replay_decision_json", "native_invocation_id", "native_body_sha256")
        return bool(fresh and all(fresh.get(key) == record.get(key) for key in keys)
                    and fresh.get("speech_conversation_id") == metadata.conversation_id
                    and fresh.get("speech_agent_id") == metadata.agent_id)

    def _native_spoken_snapshot(self, record: dict[str, Any], run: dict[str, Any],
                                payload: ChatCompletionRequest, graph_control: Any,
                                delivery_control: Any) -> dict[str, Any] | None:
        metadata = payload.metadata
        if (not delivery_control or not metadata or metadata.actor_kind != "external_user"
                or metadata.origin != "interactive"
                or not record.get("message_id") or record.get("state") in TERMINAL_REQUEST_STATES
                or str(record.get("run_id") or "") != str(run.get("run_id") or "")):
            return None
        family = not record.get("native_invocation_id")
        def current_owner():
            return (self._accepted_spoken_family(record)
                    or self._provider_owned_spoken_request(record, run, payload))
        if family and not current_owner():
            return None
        spoken = self._native_spoken_content_snapshot(record, run, graph_control, delivery_control)
        # The transcript projection may race newer input; recheck its existing admission owner.
        if spoken and family and not current_owner():
            return None
        return spoken

    def _native_spoken_content_snapshot(self, record: dict[str, Any], run: dict[str, Any],
                                        graph_control: Any, delivery_control: Any) -> dict[str, Any] | None:
        if not delivery_control:
            return None
        collector = getattr(self.service.runtime, "provider_activity_log", None)
        session = self.store.get_provider_session_by_id(str(record["session_id"]))
        worker = self.store.get_worker(str(run.get("worker_id") or "")) if session else None
        if (not callable(collector) or not worker or worker.get("owner_id") != record.get("owner_id")
                or session.get("owner_id") != record.get("owner_id")):
            return None
        try:
            profile, stdout = collector(_provider_log_worker(worker, run), str(run["run_id"]))
        except (OSError, RuntimeError, ValueError):
            return None
        if profile == "codex-cli" and (self._saved_completion_contract(record) or {}).get("surface") != "voice":
            return None
        return _native_spoken_content(str(profile), str(stdout), graph_control, delivery_control)

    def _native_usage_snapshot(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
    ) -> dict[str, int] | None:
        return self._native_usage_snapshots(request_record, run)[0]

    def _native_usage_snapshots(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
    ) -> tuple[dict[str, int] | None, dict[str, int] | None, str]:
        collector = getattr(self.service.runtime, "provider_activity_log", None)
        if not callable(collector):
            return None, None, ""
        session = self.store.get_provider_session_by_id(str(request_record["session_id"]))
        if not session:
            return None, None, ""
        worker = self.store.get_worker(str(run.get("worker_id") or ""))
        if not worker:
            return None, None, ""
        try:
            profile, stdout = collector(_provider_log_worker(worker, run), str(run.get("run_id") or ""))
        except (OSError, RuntimeError, ValueError):
            return None, None, ""
        billing = _native_usage(str(profile or ""), str(stdout or ""))
        model = GLASSHIVE_MODELS.get(str(session.get("model_id") or ""))
        context, scope = _native_context_usage(str(profile or ""), str(stdout or ""), billing,
            context_window=model.context_window if model else 0)
        return billing, context, scope

    def _conversation_output(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
        *, output_files: list[dict] | None = None,
        output_rejections: list[dict] | None = None,
        allow_unavailable_files: bool = False,
        authorized_result_files: list[dict[str, str]] | None = None,
    ) -> str:
        native = self._native_output_snapshot(request_record, run)
        output = native if callable(getattr(self.service.runtime, "provider_activity_log", None)) else str(run.get("output_text") or "")
        try:
            decoded = json.loads(output, object_pairs_hook=_unique_json_object)
            public_text = decoded.get("content", output) if isinstance(decoded, dict) else output
        except (ValueError, TypeError):
            public_text = output
        sources = (self._native_citation_sources_snapshot(request_record, run)
                   if isinstance(public_text, str) and _PRIVATE_CITATION_RUN_RE.search(public_text) else ())
        from .coordinator import project_coordinator_output
        rendered = self.service.render_provider_native_images(
            request_record, run, output, output_files=output_files, output_rejections=output_rejections,
            include_captured_files=output_files is not None,
            allow_unavailable_files=allow_unavailable_files,
            authorized_result_files=authorized_result_files)
        return _redact_provider_output(project_coordinator_output(self.service, request_record, rendered), sources)

    def _completion_usage(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
        payload: ChatCompletionRequest,
        output: str,
    ) -> tuple[dict[str, int], str]:
        native = self._native_usage_snapshot(request_record, run)
        if native:
            return native, "native"
        return _usage(payload.messages, output), "estimated"

    def wait(self, request_id: str, *, timeout: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        record = self.store.get_provider_request(request_id)
        if not record:
            raise HTTPException(status_code=404, detail="GlassHive request not found")
        effective_timeout = timeout
        if effective_timeout is None:
            effective_timeout = self._request_timeout_seconds(record)
        if effective_timeout is None:
            effective_timeout = self._configured_response_timeout_seconds()
        deadline = (time.monotonic() + max(0.0, float(effective_timeout))
                    if effective_timeout is not None else None)
        while True:
            record = self.store.get_provider_request(request_id)
            if not record:
                raise HTTPException(status_code=404, detail="GlassHive request not found")
            record, arbitrated_run = self._sync_for_wait(record, timeout_seconds=effective_timeout)
            if record["state"] in TERMINAL_REQUEST_STATES:
                run = self.store.get_run(str(record.get("run_id") or "")) or arbitrated_run
                return record, run
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                break
            time.sleep(min(0.2, remaining) if remaining is not None else 0.2)
        record = self.store.get_provider_request(request_id)
        if not record:
            raise HTTPException(status_code=404, detail="GlassHive request not found")
        record, arbitrated_run = self._sync_for_wait(record, timeout_seconds=effective_timeout)
        if record["state"] in TERMINAL_REQUEST_STATES:
            run = self.store.get_run(str(record.get("run_id") or "")) or arbitrated_run
            return record, run
        raise HTTPException(status_code=504, detail="GlassHive request is still running; reconnect with the same idempotency key")

    def _sync_for_wait(
        self,
        record: dict[str, Any],
        *,
        timeout_seconds: float | None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        synced = self._sync(record)
        record, arbitrated_run, _ = self._arbitrate_deadline_if_needed(
            synced,
            timeout_seconds=(self._request_timeout_seconds(synced)
                             or self._configured_response_timeout_seconds()),
        )
        if record["state"] == "completed" and synced["state"] != "completed":
            # Deadline arbitration reads outside the sync lock, which the run processor
            # holds from its terminal commit through the accepted-turn advancement.
            # Finish that serialized transition before the caller can see the response.
            record = self._sync(record)
        return record, arbitrated_run

    def response_payload(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
        payload: ChatCompletionRequest,
    ) -> dict[str, Any]:
        request_record = self.store.get_provider_request(str(request_record["request_id"])) or request_record
        if request_record["state"] != "completed":
            current_run = self.store.get_run(str(request_record.get("run_id") or "")) or run
            detail = str(current_run.get("failure_user_message") or current_run.get("error_text") or "GlassHive harness run failed")
            _error_type, error_code = _provider_failure_error(current_run)
            raise HTTPException(
                status_code=_provider_failure_http_status(current_run),
                detail={"message": _redact_text(detail), "code": error_code,
                        **_run_host_capacity_fields(current_run)},
            )
        cached = str(request_record.get("response_json") or "").strip()
        if cached:
            try:
                parsed = json.loads(cached)
                if isinstance(parsed, dict):
                    from .coordinator import project_coordinator_response
                    return project_coordinator_response(self.service, str(request_record.get("tenant_id") or ""),
                        str(request_record.get("owner_id") or ""), str(request_record["request_id"]), parsed)
            except json.JSONDecodeError:
                pass
        contract = self._saved_completion_contract(request_record) or self._completion_contract(payload)
        response = self._build_canonical_response(request_record, run, contract)
        winner = self.store.commit_provider_request_terminal(
            str(request_record["request_id"]), expected_run_id=str(run["run_id"]),
            state="completed", response_json=json.dumps(response, separators=(",", ":")),
        )
        if not winner or winner.get("state") != "completed" or not winner.get("response_json"):
            raise HTTPException(status_code=409, detail="Native completion lost its terminal authority")
        from .coordinator import project_coordinator_response
        return project_coordinator_response(self.service, str(request_record.get("tenant_id") or ""),
            str(request_record.get("owner_id") or ""), str(request_record["request_id"]),
            json.loads(winner["response_json"]))

    def _completion_contract(
        self, payload: ChatCompletionRequest, *, requested_model: str = "",
    ) -> dict[str, Any]:
        private_contract = _private_machine_state_response_contract(payload.metadata)
        return {
            "version": 1, "model": payload.model,
            **({"requested_model": requested_model} if requested_model else {}),
            "authorized_result_files": _authorized_result_files(
                payload.metadata.bootstrap_bundle if payload.metadata else {}),
            **({"response_contract": private_contract} if private_contract else {}),
            "reasoning_effort": payload.reasoning_effort,
            "surface": payload.metadata.surface if payload.metadata else "web",
            "graph_control": self._graph_transfer_control(payload),
            "delivery_control": messaging_delivery_control(
                audio_eligible=bool(payload.metadata and payload.metadata.audio_eligible)
            ),
            "prompt_tokens": _usage(payload.messages, "")["prompt_tokens"],
            "output_file_identity": {
                "logical_turn_id": payload.metadata.logical_turn_id if payload.metadata else "",
                "logical_turn_revision": payload.metadata.logical_turn_revision if payload.metadata else 1,
                "invocation_id": payload.metadata.native_invocation_id if payload.metadata else "",
            },
        }

    @staticmethod
    def _saved_completion_contract(request_record: dict[str, Any]) -> dict[str, Any] | None:
        try:
            contract = json.loads(request_record.get("replay_decision_json") or "{}").get("completion_contract_v1")
        except (ValueError, TypeError, AttributeError):
            return None
        return contract if isinstance(contract, dict) and contract.get("version") == 1 else None

    @staticmethod
    def _saved_graph_control(request_record: dict[str, Any]) -> Any:
        """Return the admitted graph envelope for an exact duplicate, if present."""

        try:
            decision = json.loads(request_record.get("replay_decision_json") or "{}")
            contract = decision.get("completion_contract_v1")
        except (TypeError, ValueError, AttributeError):
            return _GRAPH_CONTROL_UNSET
        if not isinstance(contract, dict) or contract.get("version") != 1:
            return _GRAPH_CONTROL_UNSET
        return copy.deepcopy(contract.get("graph_control"))

    def _build_canonical_response(
        self, request_record: dict[str, Any], run: dict[str, Any], contract: dict[str, Any],
    ) -> dict[str, Any]:
        output_files: list[dict] = []
        output_rejections: list[dict] = []
        session = self.store.get_provider_session_by_id(str(request_record["session_id"])) or {}
        if contract.get("response_contract") == _PRIVATE_MACHINE_STATE_RESPONSE_CONTRACT:
            worker = self.store.get_worker(str(run.get("worker_id") or "")) or {}
            if (not request_record.get("owner_id") or not request_record.get("tenant_id")
                    or not request_record.get("run_id")
                    or request_record.get("state") in {"cancelled", "failed"}
                    or session.get("owner_id") != request_record.get("owner_id")
                    or worker.get("owner_id") != request_record.get("owner_id")
                    or worker.get("tenant_id") != request_record.get("tenant_id")
                    or session.get("tenant_id") != request_record.get("tenant_id")
                    or session.get("actor_kind") != "system" or session.get("origin") != "system"
                    or str(run.get("run_id") or "") != str(request_record.get("run_id") or "")
                    or run.get("state") != "completed"):
                raise HTTPException(status_code=403, detail="Private machine state ownership is unavailable")
            output = self._native_terminal_output_snapshot(request_record, run)
            try:
                # Match the continuity consumer's one complete optional JSON fence.
                # Validate its object body while preserving the original terminal bytes.
                raw_state = output.strip() if isinstance(output, str) else output
                fenced_state = (
                    re.fullmatch(r"```(?:json)?\s*\n([\s\S]*?)\n```", raw_state, re.IGNORECASE)
                    if isinstance(raw_state, str) else None
                )
                state_body = fenced_state.group(1).strip() if fenced_state else raw_state
                state = json.loads(state_body, object_pairs_hook=_unique_json_object)
                if not isinstance(state, dict):
                    raise ValueError("Machine state must be an object")
            except (ValueError, TypeError) as exc:
                raise HTTPException(status_code=502, detail="Native private machine state is not a complete JSON object") from exc
        else:
            try:
                output = self._conversation_output(
                    request_record, run, output_files=output_files, output_rejections=output_rejections,
                    authorized_result_files=contract.get("authorized_result_files"),
                    allow_unavailable_files=True,
                )
            except NativeFilePublicationUnavailable as exc:
                raise HTTPException(status_code=409, detail={
                    "code": "native_output_files_identity_unavailable",
                    "message": "The selected files are unavailable for this response.",
                }) from exc
        try:
            decision = parse_conversation_output(
                output,
                contract.get("graph_control"),
                contract.get("delivery_control"),
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=502,
                detail="GlassHive harness returned invalid Agent Builder graph control output",
            ) from exc
        visible_output = str(decision.get("content") or "")
        disposition = decision.get("delivery_disposition")
        if (session.get("actor_kind") == "external_user" and session.get("origin") == "interactive"
                and decision["type"] == "assistant_response" and not visible_output.strip()
                and not (isinstance(disposition, dict) and disposition.get("valid") is True
                         and disposition.get("audio") == "skip")):
            raise HTTPException(status_code=502, detail={
                "code": "provider_response_failed",
                "message": "The model returned no answer. Please retry this turn.",
            })
        usage, context_usage, context_scope = self._native_usage_snapshots(request_record, run)
        usage_source = "native" if usage else "estimated"
        if not usage:
            prompt_tokens = max(1, int(contract.get("prompt_tokens") or 1))
            completion_tokens = max(1, (len(visible_output) + 3) // 4)
            usage = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                     "total_tokens": prompt_tokens + completion_tokens}
        if context_usage:
            self._record_native_usage_calibration(request_record, context_usage, measurement_scope=context_scope)
        if decision["type"] == "tool_call":
            tool_name = str(decision["tool_name"])
            message = {
                "role": "assistant",
                "content": visible_output or None,
                "reasoning_content": "",
                "tool_calls": [
                    {
                        "id": self._graph_transfer_call_id(request_record, tool_name),
                        "type": "function",
                        "function": {"name": tool_name, "arguments": "{}"},
                    }
                ],
            }
            finish_reason = "tool_calls"
        else:
            message = {
                "role": "assistant",
                "content": visible_output,
                "reasoning_content": "",
            }
            finish_reason = "stop"
        delivery_disposition = decision.get("delivery_disposition")
        if isinstance(delivery_disposition, dict):
            message["provider_specific_fields"] = {
                "viventium": {"delivery_disposition": delivery_disposition}
            }
            ranges = self._native_delivery_ranges(request_record, run, visible_output)
            if ranges is not None:
                message["provider_specific_fields"]["viventium"]["deliveryDispositionRanges"] = ranges
        effective_model = self._native_effective_model(request_record, run, contract)
        if effective_model is None:
            raise HTTPException(status_code=502, detail="Native model selection is not yet available")
        response = {
            "id": request_record["request_id"],
            "object": "chat.completion",
            "created": int(time.time()),
            "model": effective_model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish_reason,
                }
            ],
            "usage": usage,
            "glasshive": {
                "request_id": request_record["request_id"],
                "activity_url": f"/v1/requests/{request_record['request_id']}/activity",
                "usage_source": usage_source,
                "usage_receipt_ids": (run.get("usage") or {}).get("receipt_ids", []),
                "usage_coverage": (run.get("usage") or {}).get("coverage", "unknown"),
            },
        }
        if contract.get("requested_model"):
            response["glasshive"]["requested_model"] = contract["requested_model"]
        elif effective_model != contract["model"]:
            response["glasshive"]["requested_model"] = contract["model"]
        # Selected publication metadata also belongs to a completed graph transfer. The host
        # retains it until the visible final response without emitting this intermediate answer.
        output_identity_available = bool(
            session and session.get("owner_id") == request_record.get("owner_id")
            and request_record.get("message_id") and request_record.get("stream_id")
        )
        if (output_files or output_rejections) and (
                decision["type"] == "assistant_response" or output_identity_available):
            if not output_identity_available:
                raise HTTPException(status_code=409, detail={"code": "native_output_files_identity_unavailable",
                    "message": "The selected files could not be bound to this response."})
            identity = contract.get("output_file_identity") or {}
            envelope = {
                "version": 1, "owner_id": str(request_record["owner_id"]),
                "conversation_id": str(session["conversation_id"]),
                "agent_id": str(session["agent_id"]), "message_id": str(request_record["message_id"]),
                "stream_id": str(request_record["stream_id"]), "request_id": str(request_record["request_id"]),
                "run_id": str(run["run_id"]), "attempt_id": str(run.get("active_attempt_id") or ""),
                "logical_turn_id": str(identity.get("logical_turn_id") or ""),
                "logical_turn_revision": int(identity.get("logical_turn_revision") or 1),
                "invocation_id": str(identity.get("invocation_id") or request_record.get("native_invocation_id") or ""),
                "files": output_files,
            }
            if output_rejections:
                envelope["rejected"] = output_rejections
            # Canonical response_json owns duplicate/recovery authority. The raw message carrier
            # also lets non-streaming OpenAI-compatible clients retain the same typed envelope.
            response["glasshive"]["output_files"] = envelope
            message.setdefault("provider_specific_fields", {}).setdefault("viventium", {})["output_files"] = envelope
        collector = (getattr(self.service.runtime, "provider_tool_evidence_log", None)
                     or getattr(self.service.runtime, "provider_activity_log", None))
        worker = self.store.get_worker(str(run.get("worker_id") or "")) if session else None
        if (callable(collector) and worker and session
                and request_record.get("native_invocation_id") and request_record.get("message_id")
                and session.get("conversation_id")
                and str(run.get("run_id") or "") == str(request_record.get("run_id") or "")
                and worker.get("owner_id") == request_record.get("owner_id")):
            try:
                admission = json.loads(request_record.get("replay_decision_json") or "{}")
                kwargs = {"instruction_sha256": str(admission.get("instruction_sha256") or "")} if callable(
                    getattr(self.service.runtime, "provider_tool_evidence_log", None)) else {}
                profile, stdout = collector(_provider_log_worker(worker, run), str(run["run_id"]), **kwargs)
                if profile not in {"codex-cli", "claude-code", "grok-build", *DIRECT_PROFILES} or not stdout:
                    return response
                evidence = _native_tool_evidence(str(profile), str(stdout))
                response["glasshive"]["tool_evidence"] = {
                    "version": 1, "owner_id": str(request_record["owner_id"]),
                    "conversation_id": str(session["conversation_id"]),
                    "message_id": str(request_record["message_id"]),
                    "invocation_id": str(request_record.get("native_invocation_id") or ""),
                    "request_id": str(request_record["request_id"]), "run_id": str(run["run_id"]),
                    **evidence,
                }
                if (profile == "codex-cli" and callable(getattr(
                        self.service.runtime, "provider_tool_evidence_log", None))
                        and decision["type"] == "assistant_response"
                        and not (isinstance(disposition, dict) and disposition.get("valid") is False)
                        and contract.get("response_contract") != _PRIVATE_MACHINE_STATE_RESPONSE_CONTRACT
                        and session.get("actor_kind") == "external_user"
                        and session.get("origin") == "interactive"
                        and session.get("owner_id") == request_record.get("owner_id")
                        and session.get("tenant_id") == request_record.get("tenant_id")
                        and worker.get("tenant_id") == request_record.get("tenant_id")
                        and run.get("state") == "completed"
                        and request_record.get("state") not in {"failed", "cancelled"}):
                    message["content"] = _codex_async_question_content(
                        str(stdout), str(message.get("content") or ""),
                    )
            except (OSError, RuntimeError, ValueError):
                # A missing native log cannot become invented tool success.
                pass
        return response

    def graph_tool_evidence(self, anchor: dict[str, Any]) -> dict[str, Any] | None:
        """Read native evidence without executing, synchronizing, or taking graph answer ownership."""
        try:
            context = json.loads(anchor.get("replay_decision_json") or "{}")
        except (ValueError, TypeError):
            return None
        keys = ("main_context_snapshot_sha256", "context_epoch", "logical_turn_id", "logical_turn_revision")
        if (not isinstance(context, dict) or context.get("main_context_protocol") != "main_context_v1"
                or context.get("main_context_owner") != "core" or not all(context.get(k) for k in keys)
                or not anchor.get("native_invocation_id")):
            return None
        session = self.store.get_provider_session_by_id(str(anchor["session_id"])) or {}
        if not session.get("conversation_id"):
            return None
        records, omitted = self.store.list_provider_graph_requests(anchor, context)
        requests = []
        remaining = CONVERSATION_REPLAY_MAX_BYTES_DEFAULT
        collector = (getattr(self.service.runtime, "provider_tool_evidence_log", None)
                     or getattr(self.service.runtime, "provider_activity_log", None))
        for record in records:
            selected = self.store.get_provider_session_by_id(str(record["session_id"])) or {}
            run = self.store.get_run(str(record.get("run_id") or "")) or {}
            worker = self.store.get_worker(str(run.get("worker_id") or "")) or {}
            if (record.get("owner_id") != anchor["owner_id"] or worker.get("owner_id") != anchor["owner_id"]
                    or selected.get("conversation_id") != session["conversation_id"]
                    or run.get("worker_id") != worker.get("worker_id")
                    or run.get("run_id") != record.get("run_id")):
                omitted += 1
                continue
            decision = json.loads(record["replay_decision_json"])
            if not decision.get("request_authority_sha256") or not decision.get("instruction_sha256"):
                omitted += 1
                continue
            evidence = {"results": [], "omitted_results": 0, "excluded_log_prefix_bytes": 0}
            available = False
            if callable(collector) and record["state"] in {"completed", "failed", "cancelled"}:
                try:
                    kwargs = {"instruction_sha256": str(decision["instruction_sha256"])} if callable(
                        getattr(self.service.runtime, "provider_tool_evidence_log", None)) else {}
                    profile, stdout = collector(_provider_log_worker(worker, run), str(run["run_id"]), **kwargs)
                    if profile in {"codex-cli", "claude-code", "grok-build", *DIRECT_PROFILES} and stdout:
                        evidence = _native_tool_evidence(profile, stdout)
                        available = True
                except (OSError, RuntimeError, ValueError):
                    pass
            item = {"request_id": record["request_id"], "run_id": record["run_id"],
                    "agent_id": selected.get("agent_id") or "", "state": record["state"],
                    "instruction_sha256": decision["instruction_sha256"],
                    "authority_sha256": decision["request_authority_sha256"],
                    "evidence_available": available, **evidence}
            size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
            if size > remaining:
                omitted += 1
                continue
            remaining -= size
            requests.append(item)
        return {"version": 1, "owner_id": anchor["owner_id"],
                "conversation_id": session["conversation_id"], "message_id": anchor["message_id"],
                "stream_id": anchor["stream_id"], "anchor_invocation_id": anchor["native_invocation_id"],
                **{key: context[key] for key in keys}, "requests": requests, "omitted_requests": omitted}

    @staticmethod
    def _graph_transfer_call_id(
        request_record: dict[str, Any],
        tool_name: str,
    ) -> str:
        digest = hashlib.sha256(
            f"{request_record['request_id']}\n{tool_name}".encode("utf-8")
        ).hexdigest()[:24]
        return f"call_{digest}"

    async def stream(
        self,
        request_record: dict[str, Any],
        payload: ChatCompletionRequest,
        request: Request,
    ):
        request_id = str(request_record["request_id"])
        try:
            async for chunk in self._stream_chunks(request_record, payload, request):
                yield chunk
        finally:
            # Transport lifetime must not own durable request lifetime. A refresh, relay timeout,
            # or network loss detaches the consumer while the harness continues; reconcile its
            # terminal run in the provider process so reattachment and persisted state are correct.
            record = self.store.get_provider_request(request_id)
            if record and str(record.get("state") or "") not in TERMINAL_REQUEST_STATES:
                self._ensure_detached_reconciliation(request_id)

    async def _stream_chunks(
        self,
        request_record: dict[str, Any],
        payload: ChatCompletionRequest,
        request: Request,
    ):
        notifications = getattr(self.service, "run_notifications", None)
        subscription = notifications.subscribe() if notifications is not None else None
        tracing = subscription is not None and native_timing_enabled()
        started = time.monotonic() if tracing else 0.0
        if tracing:
            subscription.metrics = {"observationPasses": 0, "deliveredHints": 0,
                "coalescedHints": 0, "hintWokenWaits": 0, "timedOutWaits": 0, "waitMs": 0}
        try:
            async for chunk in self._stream_chunks_observed(request_record, payload, request, subscription):
                yield chunk
        finally:
            if subscription is not None:
                subscription.close()
                if tracing:
                    native_timing_event("stream_observation_completed",
                        requestHash=native_timing_hash("request", request_record["request_id"]),
                        elapsedMs=(time.monotonic() - started) * 1000,
                        **subscription.metrics)

    async def _stream_chunks_observed(
        self,
        request_record: dict[str, Any],
        payload: ChatCompletionRequest,
        request: Request,
        subscription,
    ):
        request_id = str(request_record["request_id"])
        try:
            agent_builder_control = self._graph_transfer_control(payload)
        except ValueError:
            agent_builder_control = None
        audio_eligible = bool(payload.metadata and payload.metadata.audio_eligible)
        delivery_control = messaging_delivery_control(
            audio_eligible=audio_eligible,
        )
        delivery_disposition: dict[str, Any] | None = None
        effective_model = str((self._saved_completion_contract(request_record) or {}).get("model") or payload.model)
        if request_record.get("state") == "completed" and request_record.get("response_json"):
            effective_model = str(json.loads(request_record["response_json"]).get("model") or effective_model)
        elif request_record.get("fallback_state") == "started":
            initial_run = await asyncio.to_thread(self.store.get_run, str(request_record.get("run_id") or "")) or {}
            effective_model = (await asyncio.to_thread(self._native_effective_model, request_record,
                initial_run, self._saved_completion_contract(request_record) or {"model": payload.model})
                or str(request_record.get("fallback_model_id") or effective_model))
        # Reattachment retains this accepted request's stream identity, including
        # its timestamp; transport emission time is not a new completion.
        created = int(datetime.fromisoformat(str(request_record["created_at"])).timestamp())
        initial = {
            "id": request_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": effective_model,
            **({"glasshive": {"requested_model": payload.model}} if effective_model != payload.model else {}),
            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(initial, separators=(',', ':'))}\n\n"
        emitted_activities: set[int] = set()
        emitted_preview_sequence = 0
        redactor = StreamingRedactor(overlap=0 if delivery_control else 64)
        native_snapshot = ""
        emitted_public_parts: set[tuple[str, int]] = set()
        emitted_content = ""
        first_voice_public_seen = False
        execution_started_seen = False
        last_heartbeat = time.monotonic()
        while True:
            if subscription is not None:
                subscription.observe(str(request_record.get("run_id") or ""))
                if subscription.metrics is not None:
                    subscription.metrics["observationPasses"] += 1
            if await request.is_disconnected():
                # A browser/SSE disconnect is not cancellation. The same idempotency key can
                # reattach while the native run continues.
                return
            record = await asyncio.to_thread(self.store.get_provider_request, request_id)
            if not record:
                break
            try:
                record = await asyncio.to_thread(self._sync, record)
            except sqlite3.OperationalError as error:
                if not _is_transient_store_contention(error):
                    raise
                # Observation contention does not end the admitted inference or authorize a
                # new invocation. The next existing loop pass rechecks its original deadline.
                logger.warning("GlassHive native observation deferred for local store contention",
                    extra={"sqlite_errorcode": error.sqlite_errorcode})
                yield ": heartbeat\n\n"
                last_heartbeat = time.monotonic()
                await self._wait_for_stream_update(subscription)
                continue
            if subscription is not None and subscription.run_id != str(record.get("run_id") or ""):
                # Fallback can move this request to a new run. Subscribe before its content read.
                subscription.observe(str(record.get("run_id") or ""))
            request_record = record
            model_contract = self._saved_completion_contract(record) or {"model": payload.model}
            run = await asyncio.to_thread(
                self.store.get_run,
                str(record.get("run_id") or ""),
            ) or {}
            selected_model = await asyncio.to_thread(self._native_effective_model, record, run, model_contract)
            effective_model = selected_model or str(
                record["fallback_model_id"] if record.get("fallback_state") == "started"
                else model_contract["model"])
            requested_model = str(model_contract.get("requested_model") or model_contract["model"])
            model_metadata = ({"glasshive": {"requested_model": requested_model}}
                              if effective_model != requested_model else {})
            private_machine_state = model_contract.get("response_contract") == _PRIVATE_MACHINE_STATE_RESPONSE_CONTRACT
            # Keep pre-open lifecycle/heartbeat visibility. Public bytes require the
            # native requested/effective selection from this exact invocation.
            spoken = (await asyncio.to_thread(self._native_spoken_snapshot, record, run, payload,
                                              agent_builder_control, delivery_control)
                      if selected_model is not None and not private_machine_state else None)
            if spoken and spoken["text"].startswith(native_snapshot):
                # Preserve word streaming, then seal each complete public part in
                # order, including a completion-only observation on the next poll.
                cursor = len(native_snapshot)
                pending_redactor = copy.copy(redactor)
                pending_public_parts: set[tuple[str, int]] = set()
                pieces: list[tuple[str, dict[str, Any] | None, dict[str, Any]]] = []
                for part in (spoken.get("presentation_parts", spoken.get("completed_parts", []))
                             if record.get("message_id") and record.get("stream_id") else []):
                    end = part["text_end"]
                    key = (str(run["run_id"]), part["part_index"])
                    if key in emitted_public_parts or end < cursor:
                        continue
                    visible = pending_redactor.feed(spoken["text"][cursor:end], word_boundary=True)
                    visible += pending_redactor.flush()
                    cursor = end
                    pending_public_parts.add(key)
                    disposition = part.get("delivery_disposition") or spoken.get("completed_part_dispositions", {}).get(part["part_index"], spoken["delivery_disposition"])
                    completion = {"version": 1, "complete": True,
                        "request_id": request_id, "run_id": str(run["run_id"]),
                        "part_id": f"{run['run_id']}:{part['part_index']}",
                        "message_id": str(record["message_id"]), "stream_id": str(record["stream_id"])} if disposition["audio"] == "eligible" else None
                    pieces.append((visible, completion, disposition))
                visible = pending_redactor.feed(spoken["text"][cursor:], word_boundary=spoken["word_boundary"])
                if spoken["part_complete"]:
                    visible += pending_redactor.flush()
                if visible:
                    pieces.append((visible, None, spoken["delivery_disposition"]))
                if not emitted_content and any(visible_delta for visible_delta, _, _ in pieces):
                    try:
                        await asyncio.to_thread(self.store.add_provider_activity_once, request_id,
                            "authored-response", "The model authored public response text.",
                            {"run_id": run["run_id"], "sequence": spoken["sequence"]})
                    except sqlite3.OperationalError as error:
                        if not _is_transient_store_contention(error):
                            raise
                        # The durable authoring receipt fences fallback. Commit no public
                        # cursor or redactor state until it succeeds on this same request.
                        logger.warning("GlassHive public authoring observation deferred for local store contention",
                            extra={"sqlite_errorcode": error.sqlite_errorcode})
                        yield ": heartbeat\n\n"
                        last_heartbeat = time.monotonic()
                        await self._wait_for_stream_update(subscription)
                        continue
                redactor = pending_redactor
                emitted_public_parts.update(pending_public_parts)
                native_snapshot = spoken["text"]
                for visible_delta, completion, part_disposition in pieces:
                    if (not first_voice_public_seen and visible_delta
                            and payload.metadata and payload.metadata.surface == "voice"
                            and part_disposition and part_disposition.get("audio") == "eligible"):
                        first_voice_public_seen = True
                        native_timing_event("public_voice_text_emitted",
                            requestHash=native_timing_hash("request", request_id),
                            runHash=native_timing_hash("run", run["run_id"]),
                            charCount=len(visible_delta))
                    emitted_content += visible_delta
                    yield "data: " + json.dumps({
                        "id": request_id, "object": "chat.completion.chunk", "created": created,
                        **model_metadata,
                        "model": effective_model, "choices": [{"index": 0,
                            "delta": {"content": visible_delta, "provider_specific_fields": {"viventium": {
                                "delivery_disposition": part_disposition,
                                **({"public_part_complete": completion} if completion else {})}}},
                            "finish_reason": None}],
                    }, separators=(",", ":")) + "\n\n"
                    last_heartbeat = time.monotonic()
            preview = (await asyncio.to_thread(self._native_preview_snapshot, record, run, payload,
                                               agent_builder_control, delivery_control)
                       if selected_model is not None and not private_machine_state else None)
            if preview and preview["sequence"] > emitted_preview_sequence:
                emitted_preview_sequence = preview["sequence"]
                yield "data: " + json.dumps({
                    "id": request_id, "object": "chat.completion.chunk", "created": created,
                    **model_metadata,
                    "model": effective_model, "choices": [{"index": 0,
                        "delta": {"provider_specific_fields": {"viventium": {
                            "assistant_preview": preview}}}, "finish_reason": None}],
                }, separators=(",", ":")) + "\n\n"
                last_heartbeat = time.monotonic()
            latest_native = (await asyncio.to_thread(
                self._native_output_snapshot,
                record,
                run,
            ) if selected_model is not None and not agent_builder_control and not delivery_control and not private_machine_state else "")
            if record["state"] == "completed" and record.get("response_json") and not private_machine_state:
                latest_native = str(json.loads(record["response_json"])["choices"][0]["message"].get("content") or "")
            elif latest_native:
                # Plain native text uses the same public projection. Mutable citation
                # and file references still wait for canonical terminal provenance.
                citation = _PRIVATE_CITATION_WRAPPER_RE.search(latest_native)
                file_start = _mutable_native_file_link_start(latest_native, incomplete=False)
                withheld = min((start for start in (
                    citation.start() if citation else None, file_start) if start is not None), default=None)
                if withheld is not None:
                    latest_native = latest_native[:withheld]
                latest_native = _sanitize_user_visible_text(latest_native).rstrip()
            if (
                not private_machine_state
                and not agent_builder_control
                and not delivery_control
                and latest_native.startswith(native_snapshot)
            ):
                raw_delta = latest_native[len(native_snapshot) :]
                native_snapshot = latest_native
                visible_delta = redactor.feed(raw_delta)
                if visible_delta:
                    emitted_content += visible_delta
                    content_chunk = {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        **model_metadata,
                        "model": effective_model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": visible_delta},
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(content_chunk, separators=(',', ':'))}\n\n"
                    last_heartbeat = time.monotonic()
            for event in await asyncio.to_thread(self.store.list_provider_activity, request_id):
                sequence = int(event["sequence_id"])
                event_type = str(event["event_type"])
                if sequence in emitted_activities or event_type in {"completed", "failed", "cancelled", "authored-response"}:
                    continue
                emitted_activities.add(sequence)
                if event_type == "started":
                    execution_started_seen = True
                if not execution_started_seen or event_type in {"queued", "waiting"}:
                    # The dedicated activity endpoint retains pre-start queue/wait visibility.
                    # The chat reasoning channel begins only at native execution start so its
                    # first delta is a truthful duplicate-author/fallback commit point.
                    continue
                summary = f"{_redact_text(str(event['summary']))}\n"
                activity_delta: dict[str, Any] = {
                    "reasoning_content": summary,
                    **_public_activity_delta_fields(event),
                }
                summary_chunk = {
                    "id": request_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    **model_metadata,
                    "model": effective_model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": activity_delta,
                            "finish_reason": None,
                        }
                    ],
                }
                yield f"data: {json.dumps(summary_chunk, separators=(',', ':'))}\n\n"
                last_heartbeat = time.monotonic()
            if record["state"] in TERMINAL_REQUEST_STATES:
                if record["state"] == "completed":
                    canonical = await asyncio.to_thread(self.response_payload, record, run, payload)
                    choice = canonical["choices"][0]
                    message = choice["message"]
                    output = str(message.get("content") or "")
                    finish_reason = choice["finish_reason"]
                    delivery_disposition = (
                        message.get("provider_specific_fields", {}).get("viventium", {}).get("delivery_disposition")
                    )
                    if (private_machine_state or agent_builder_control or delivery_control) and not emitted_content:
                        terminal_delta = output
                    else:
                        flushed = redactor.flush()
                        if flushed:
                            emitted_content += flushed
                        remaining = output[len(emitted_content):] if output.startswith(emitted_content) else ""
                        terminal_delta = flushed + remaining
                        if emitted_content and not output.startswith(emitted_content):
                            if delivery_control:
                                yield "data: " + json.dumps({
                                    "id": request_id, "object": "chat.completion.chunk", "created": created,
                                    "model": canonical["model"], "choices": [], "error": {
                                        "message": "The native response changed an accepted public prefix.",
                                        "type": "glasshive_runtime_error", "code": "provider_response_failed",
                                    },
                                }, separators=(",", ":")) + "\n\n"
                                yield "data: [DONE]\n\n"
                                return
                            terminal_delta = "\n\n[The harness corrected its final response after terminal reconciliation.]\n" + output
                    if terminal_delta:
                        terminal_completion = None
                        if (not private_machine_state and audio_eligible
                                and payload.metadata.actor_kind == "external_user"
                                and payload.metadata.origin == "interactive"
                                and record.get("message_id") and record.get("stream_id")
                                and str(run.get("run_id") or "") == str(record.get("run_id") or "")
                                and isinstance(delivery_disposition, dict)
                                and delivery_disposition.get("audio") == "eligible"
                                and delivery_disposition.get("valid") is True
                                and delivery_disposition.get("source") == "model"):
                            terminal_part_index = 1 + max(
                                (index for part_run, index in emitted_public_parts
                                 if part_run == str(run["run_id"])), default=-1)
                            terminal_completion = {"version": 1, "complete": True,
                                "request_id": request_id, "run_id": str(run["run_id"]),
                                "part_id": f"{run['run_id']}:{terminal_part_index}",
                                "message_id": str(record["message_id"]),
                                "stream_id": str(record["stream_id"])}
                        yield "data: " + json.dumps({
                            "id": request_id, "object": "chat.completion.chunk", "created": created,
                            **model_metadata,
                            "model": canonical["model"], "choices": [{"index": 0,
                                "delta": {"content": terminal_delta, **({
                                    "provider_specific_fields": {"viventium": {
                                        "delivery_disposition": delivery_disposition,
                                        **({"public_part_complete": terminal_completion} if terminal_completion else {}),
                                        **({"deliveryDispositionRanges": message["provider_specific_fields"]["viventium"]["deliveryDispositionRanges"],
                                            "delivery_range_text": output}
                                           if "deliveryDispositionRanges" in message.get("provider_specific_fields", {}).get("viventium", {}) else {})}}
                                } if delivery_disposition is not None else {})}, "finish_reason": None}],
                        }, separators=(",", ":")) + "\n\n"
                    if message.get("tool_calls"):
                        yield "data: " + json.dumps({
                            "id": request_id, "object": "chat.completion.chunk", "created": created,
                            **model_metadata,
                            "model": canonical["model"], "choices": [{"index": 0,
                                "delta": {"tool_calls": [
                                    {"index": index, **call}
                                    for index, call in enumerate(message["tool_calls"])
                                ]}, "finish_reason": None}],
                        }, separators=(",", ":")) + "\n\n"
                else:
                    error = _redact_text(str(run.get("failure_user_message") or run.get("error_text") or "GlassHive run failed"))
                    error_type, error_code = _provider_failure_error(run)
                    error_chunk = {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        **model_metadata,
                        "model": effective_model,
                        "error": {
                            "message": error,
                            "type": error_type,
                            "code": error_code,
                            **_run_host_capacity_fields(run),
                        },
                        "choices": [],
                    }
                    yield f"data: {json.dumps(error_chunk, separators=(',', ':'))}\n\n"
                    finish_reason = "stop"
                if record["state"] == "completed":
                    usage = canonical["usage"]
                    usage_source = canonical["glasshive"]["usage_source"]
                else:
                    usage, usage_source = await asyncio.to_thread(
                        self._completion_usage,
                        record,
                        run,
                        payload,
                        "",
                    )
                terminal_fields = {}
                if delivery_disposition is not None:
                    terminal_fields["delivery_disposition"] = delivery_disposition
                if record["state"] == "completed":
                    ranges = message.get("provider_specific_fields", {}).get("viventium", {}).get("deliveryDispositionRanges")
                    if ranges is not None:
                        terminal_fields["deliveryDispositionRanges"] = ranges
                        terminal_fields["delivery_range_text"] = str(message.get("content") or "")
                if record["state"] == "completed" and canonical["glasshive"].get("output_files"):
                    terminal_fields["output_files"] = canonical["glasshive"]["output_files"]
                final_chunk = {
                    "id": request_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    **model_metadata,
                    "model": canonical["model"] if record["state"] == "completed" else effective_model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": (
                                {"provider_specific_fields": {"viventium": terminal_fields}}
                                if terminal_fields else {}
                            ),
                            "finish_reason": finish_reason,
                        }
                    ],
                }
                yield f"data: {json.dumps(final_chunk, separators=(',', ':'))}\n\n"
                if payload.stream_options and payload.stream_options.include_usage:
                    usage_chunk = {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": effective_model,
                        "choices": [],
                        "usage": usage,
                        "glasshive": {"usage_source": usage_source, **model_metadata.get("glasshive", {})},
                    }
                    yield f"data: {json.dumps(usage_chunk, separators=(',', ':'))}\n\n"
                yield "data: [DONE]\n\n"
                return
            if time.monotonic() - last_heartbeat >= 15:
                yield ": heartbeat\n\n"
                last_heartbeat = time.monotonic()
            await self._wait_for_stream_update(subscription)

    @staticmethod
    async def _wait_for_stream_update(subscription) -> None:
        if subscription is None:
            await asyncio.sleep(0.2)
        else:
            await subscription.wait()

    def activity_payload(self, request_id: str, *, after_sequence: int = 0) -> dict[str, Any]:
        record = self.store.get_provider_request(request_id)
        if not record:
            raise HTTPException(status_code=404, detail="GlassHive request not found")
        self._sync(record)
        data = []
        for item in self.store.list_provider_activity(request_id, after_sequence=after_sequence):
            try:
                payload = json.loads(str(item.get("payload_json") or "{}"))
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, dict):
                payload.pop("source_event_id", None)
            data.append(
                {
                    "id": int(item["sequence_id"]),
                    "event": item["event_type"],
                    "summary": _redact_text(str(item["summary"])),
                    "data": _redact_json_value(payload) if isinstance(payload, dict) else {},
                    "created_at": item["created_at"],
                }
            )
        return {"object": "list", "request_id": request_id, "data": data}

    def _cancel_request_run(self, record: dict[str, Any]) -> None:
        run_id = str(record.get("run_id") or "").strip()
        if not run_id:
            return
        run = self.store.get_run(run_id, tenant_id=str(record["tenant_id"]))
        if not run:
            return
        worker = self.store.get_worker(str(run["worker_id"]))
        if not worker or worker["owner_id"] != record["owner_id"]:
            return
        # A session can move to a replacement worker after provider recovery.
        # The persisted run retains the original execution and cancellation target.
        self.service.cancel_run(str(run["worker_id"]), run_id)

    def _failed_request_has_resumable_run(self, record: dict[str, Any]) -> bool:
        if record.get("state") != "failed" or not record.get("run_id"):
            return False
        run = self.store.get_run(
            str(record["run_id"]), tenant_id=str(record["tenant_id"])
        )
        if not run or run.get("state") != "needs_input":
            return False
        worker = self.store.get_worker(str(run["worker_id"]))
        return bool(worker and worker["owner_id"] == record["owner_id"])

    def cancel(self, request_id: str) -> dict[str, Any]:
        with self._start_lock:
            record = self.store.get_provider_request(request_id)
            if not record:
                raise HTTPException(status_code=404, detail="GlassHive request not found")
            run = self.store.get_run(str(record.get("run_id") or ""))
            # Preflight produced no model output. Persist Stop before sync could elect
            # its fresh-session recovery or project the unconfirmed-authority failure.
            stopping_authority_preflight = bool(
                str(record.get("state") or "") in {"queued", "running"}
                and str((run or {}).get("failure_class") or "") == "authority_update_unconfirmed"
            )
            if not stopping_authority_preflight:
                record = self._sync(record)
            if (record["state"] in TERMINAL_REQUEST_STATES
                    and not self._failed_request_has_resumable_run(record)):
                if record["state"] == "cancelled":
                    # The durable request may have won before its exact run was
                    # settled. Repeated Stop must finish that interrupted handoff.
                    self._cancel_request_run(record)
                return record
            # Persist client intent before touching the runtime so concurrent poll/reconnect
            # paths observe an irreversible cancellation boundary.
            updated = self.store.update_provider_request(request_id, state="cancelled") or record
            self._notify_request_transition(record, updated)
            existing_types = {
                item["event_type"]
                for item in self.store.list_provider_activity(request_id)
            }
            if "cancelled" not in existing_types:
                self.store.add_provider_activity(
                    request_id,
                    "cancelled",
                    ACTIVITY_SUMMARIES["cancelled"],
                )
            self._cancel_request_run(record)
            return updated

    def cancel_by_idempotency(
        self,
        idempotency_key: str,
        owner_id: str,
        *,
        tenant_id: str = "local",
    ) -> dict[str, Any]:
        owner_id = str(owner_id or "").strip()
        normalized_key = str(idempotency_key or "").strip()
        if not normalized_key:
            raise HTTPException(status_code=400, detail="GlassHive idempotency key is required")
        candidate_keys = [
            _versioned_idempotency_key(normalized_key, audio_eligible=False),
            _versioned_idempotency_key(normalized_key, audio_eligible=True),
            normalized_key,
        ]
        if not normalized_key.endswith(LEGACY_DELIVERY_IDEMPOTENCY_SUFFIX):
            candidate_keys.append(
                f"{normalized_key}{LEGACY_DELIVERY_IDEMPOTENCY_SUFFIX}"
            )
        with self._start_lock:
            records_by_id: dict[str, dict[str, Any]] = {}
            for candidate_key in dict.fromkeys(candidate_keys):
                # Stop owns the whole participant turn, including graph children that
                # arrive after an earlier child finishes or this process restarts.
                self.store.upsert_provider_stop_tombstone(
                    tenant_id=tenant_id,
                    owner_id=owner_id,
                    base_idempotency_key=candidate_key,
                    ttl_seconds=self._configured_request_retention_days() * 24 * 60 * 60,
                )
                for record in self.store.list_provider_requests_by_idempotency_family(
                    tenant_id=tenant_id,
                    owner_id=owner_id,
                    base_idempotency_key=candidate_key,
                ):
                    records_by_id[str(record["request_id"])] = record
            records = list(records_by_id.values())
            active_records = [
                record
                for record in records
                if str(record.get("state") or "") not in TERMINAL_REQUEST_STATES
                or record.get("state") == "cancelled"
                or self._failed_request_has_resumable_run(record)
            ]
            if active_records:
                cancelled = [
                    self.cancel(str(record["request_id"]))
                    for record in active_records
                ]
                result = cancelled[-1]
            elif records:
                result = records[-1]
            else:
                result = {"request_id": "", "state": "cancelled"}
            # Re-read the whole family after Stop: release covers every exact request and run.
            current: dict[str, dict[str, Any]] = {}
            for candidate_key in dict.fromkeys(candidate_keys):
                for record in self.store.list_provider_requests_by_idempotency_family(
                    tenant_id=tenant_id,
                    owner_id=owner_id,
                    base_idempotency_key=candidate_key,
                ):
                    current[str(record["request_id"])] = record
            return {
                **result,
                "capacity_released": self._family_capacity_released(list(current.values())),
            }

    def _family_capacity_released(self, records: list[dict[str, Any]]) -> bool:
        """Release requires every exact request and run terminal with no retained lease."""

        for record in records:
            if str(record.get("state") or "") not in TERMINAL_REQUEST_STATES:
                return False
            run_id = str(record.get("run_id") or "").strip()
            if not run_id:
                # Stopped before any run existed: the start fence keeps it from starting later.
                continue
            run = self.store.get_run(run_id, tenant_id=str(record.get("tenant_id") or "local"))
            # A named run must itself prove terminal execution; a missing one proves nothing.
            if not run or str(run.get("state") or "") not in TERMINAL_RUN_STATES:
                return False
            if self.store.get_active_host_run_lease_for_run(run_id):
                return False
        return True

    def effective_response_timeout_seconds(self) -> float:
        """The provider response budget this runtime applies when a request names none."""

        return float(self._configured_response_timeout_seconds() or 660.0)


    def _remember_request_local_bundle(
        self,
        request_id: str,
        run_id: str,
        bundle: dict[str, Any] | None,
    ) -> None:
        clean_request_id = str(request_id or "").strip()
        clean_run_id = str(run_id or "").strip()
        if not clean_request_id or not clean_run_id or not isinstance(bundle, dict):
            return
        with self._request_local_bundles_lock:
            self._request_local_bundles[clean_request_id] = (
                clean_run_id,
                copy.deepcopy(bundle),
            )

    def _request_local_bundle(
        self,
        request_id: str,
        *,
        expected_run_id: str,
    ) -> dict[str, Any] | None:
        with self._request_local_bundles_lock:
            entry = self._request_local_bundles.get(str(request_id or "").strip())
            if not entry or entry[0] != str(expected_run_id or "").strip():
                return None
            return copy.deepcopy(entry[1])

    def _forget_request_local_bundle(self, request_id: str) -> None:
        with self._request_local_bundles_lock:
            self._request_local_bundles.pop(str(request_id or "").strip(), None)

    def _reconcile_completed_main_admissions(
        self,
        *,
        tenant_id: str = "",
        owner_id: str = "",
    ) -> int:
        """Finish accepted-turn commits abandoned after native completion."""

        reconciled = 0
        try:
            pending = self.store.list_completed_provider_requests_pending_acceptance(
                tenant_id=tenant_id,
                owner_id=owner_id,
            )
        except (OSError, RuntimeError, ValueError):
            return 0
        for request_record in pending:
            try:
                result = self._sync(request_record)
            except (OSError, RuntimeError, ValueError):
                continue
            try:
                decision = json.loads(str(result.get("replay_decision_json") or "{}"))
            except (json.JSONDecodeError, TypeError):
                decision = {}
            if isinstance(decision, dict) and decision.get("admission_state") == "accepted":
                reconciled += 1
        return reconciled

    @staticmethod
    def _configured_request_retention_days() -> int:
        """Return the lifecycle that owns both request records and same-turn Stop fences."""

        return max(
            1,
            int(os.environ.get("GLASSHIVE_PROVIDER_REQUEST_RETENTION_DAYS", "30") or "30"),
        )

    @staticmethod
    def _configured_response_timeout_seconds() -> float | None:
        raw = str(os.environ.get("GLASSHIVE_PROVIDER_RESPONSE_TIMEOUT_S") or "").strip()
        if not raw:
            return None
        try:
            value = float(raw)
        except ValueError as exc:
            raise HTTPException(
                status_code=503,
                detail="GLASSHIVE_PROVIDER_RESPONSE_TIMEOUT_S must be a positive number",
            ) from exc
        if not math.isfinite(value) or value <= 0:
            raise HTTPException(
                status_code=503,
                detail="GLASSHIVE_PROVIDER_RESPONSE_TIMEOUT_S must be a positive number",
            )
        return value

    def _response_timeout_seconds(self, payload: ChatCompletionRequest) -> float | None:
        configured = self._configured_response_timeout_seconds()
        requested = payload.metadata.response_timeout_s if payload.metadata else None
        if configured is None:
            if requested is not None:
                return float(requested)
            private_contract = _private_machine_state_response_contract(payload.metadata)
            return (self.effective_response_timeout_seconds()
                if private_machine_state_output_schema(private_contract) is not None else None)
        return min(configured, float(requested)) if requested is not None else configured

    @staticmethod
    def _deadline_timestamp(
        timeout_seconds: float | None,
        *,
        started_at: datetime | None = None,
    ) -> str:
        if timeout_seconds is None:
            return ""
        return (
            (started_at or datetime.now(timezone.utc))
            + timedelta(seconds=float(timeout_seconds))
        ).isoformat()

    @staticmethod
    def _response_started_at(payload: ChatCompletionRequest, received_at: datetime) -> datetime:
        """Return the logical revision start that anchors this request's deadline."""

        raw = str(getattr(payload.metadata, "response_started_at", "") or "").strip()
        if not raw:
            return received_at
        try:
            started_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return received_at
        if started_at.tzinfo is None:
            return received_at
        # A declared start can only make the deadline earlier, never later than arrival.
        return min(started_at, received_at)

    @staticmethod
    def _request_timeout_seconds(request_record: dict[str, Any]) -> float | None:
        try:
            stored_timeout = float(request_record.get("response_timeout_s"))
        except (TypeError, ValueError):
            stored_timeout = 0.0
        if stored_timeout > 0:
            return stored_timeout
        try:
            created_at = datetime.fromisoformat(str(request_record.get("created_at") or ""))
            deadline_at = datetime.fromisoformat(
                str(request_record.get("response_deadline_at") or "")
            )
        except ValueError:
            return None
        return max(0.0, (deadline_at - created_at).total_seconds())

    @staticmethod
    def _deadline_reached(request_record: dict[str, Any]) -> bool:
        raw = str(request_record.get("response_deadline_at") or "").strip()
        if not raw:
            return False
        try:
            deadline = datetime.fromisoformat(raw)
        except ValueError:
            return True
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= deadline

    def _fence_native_run_start(self, run_id: str) -> bool:
        """Settle an expired exact provider turn before its final native launch."""

        request = self.store.get_provider_request_for_run(run_id)
        if request is None:
            return True
        if str(request.get("run_id") or "") != str(run_id):
            return False
        if (
            str(request.get("state") or "") not in {"queued", "running"}
            or bool(request.get("restore_hold"))
        ):
            return False
        if not self._deadline_reached(request):
            return True
        timeout = (
            self._request_timeout_seconds(request)
            or self._configured_response_timeout_seconds()
        )
        arbitration = self.store.arbitrate_provider_request_deadline(
            str(request["request_id"]),
            default_timeout_s=timeout,
            failure_class=PROVIDER_RESPONSE_DEADLINE_FAILURE_CLASS,
            failure_user_message=self._deadline_message(timeout),
            failure_recommended_recovery=(
                "Retry the same turn. If the timeout repeats, inspect the native provider "
                "and connected-tool health before increasing the foreground response budget."
            ),
            failure_diagnostic_summary=(
                "The provider response deadline expired before a terminal native result."
            ),
        )
        settled = arbitration.get("request") or {}
        if settled:
            self._notify_request_transition(request, settled)
        if arbitration.get("newly_expired"):
            self.store.add_provider_activity(
                str(request["request_id"]), "failed", ACTIVITY_SUMMARIES["failed"],
                {
                    "failure_class": str((arbitration.get("run") or {}).get("failure_class")
                                         or PROVIDER_RESPONSE_DEADLINE_FAILURE_CLASS),
                    "timeout_seconds": timeout,
                    "native_cleanup": "not_started",
                },
            )
        return (
            str(settled.get("run_id") or "") == str(run_id)
            and str(settled.get("state") or "") in {"queued", "running"}
            and not bool(settled.get("restore_hold"))
            and not arbitration.get("deadline_exceeded")
        )

    def _deadline_arbitration_needed(
        self,
        request_record: dict[str, Any],
        *,
        timeout_seconds: float | None,
    ) -> bool:
        effective_timeout = self._request_timeout_seconds(request_record) or timeout_seconds
        if effective_timeout is None or effective_timeout <= 0:
            return False
        if not str(request_record.get("response_deadline_at") or "").strip():
            return True
        if self._deadline_reached(request_record):
            return True
        if str(request_record.get("state") or "") == "completed":
            return True
        run_id = str(request_record.get("run_id") or "").strip()
        run = self.store.get_run(run_id) if run_id else None
        return str((run or {}).get("state") or "") in TERMINAL_RUN_STATES

    def _arbitrate_deadline_if_needed(
        self,
        request_record: dict[str, Any],
        *,
        timeout_seconds: float | None,
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        if self._deadline_arbitration_needed(
            request_record,
            timeout_seconds=timeout_seconds,
        ):
            request, run = self._expire_response_deadline(
                request_record,
                timeout_seconds=timeout_seconds,
            )
            return request, run, True
        run_id = str(request_record.get("run_id") or "").strip()
        run = self.store.get_run(run_id) if run_id else None
        return request_record, run or {}, False

    @staticmethod
    def _deadline_message(timeout_seconds: float | None) -> str:
        rendered = f"{float(timeout_seconds):g}" if timeout_seconds is not None else "configured"
        return (
            f"The response exceeded its {rendered}-second deadline. "
            "This turn has ended; retry the same turn."
        )

    def _expire_response_deadline(
        self,
        request_record: dict[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Fail one provider turn durably, then stop only its exact native run."""

        request_id = str(request_record["request_id"])
        with self._start_lock:
            current = self.store.get_provider_request(request_id) or request_record
            effective_timeout = self._request_timeout_seconds(current)
            if effective_timeout is None or effective_timeout <= 0:
                effective_timeout = timeout_seconds
            if effective_timeout is None or effective_timeout <= 0:
                effective_timeout = self._configured_response_timeout_seconds()
            if effective_timeout is None or effective_timeout <= 0:
                run_id = str(current.get("run_id") or "").strip()
                run = self.store.get_run(run_id) if run_id else None
                return current, run or {}
            message = self._deadline_message(effective_timeout)
            recommended_recovery = (
                "Retry the same turn. If the timeout repeats, inspect the native provider "
                "and connected-tool health before increasing the foreground response budget."
            )
            diagnostic_summary = (
                "The provider response deadline expired before a terminal native result."
            )
            observed_run_id = str(current.get("run_id") or "")
            observed_run = self.store.get_run(observed_run_id) if observed_run_id else None
            native_owned_before = bool(observed_run and (
                observed_run.get("runtime_invoked_at") or observed_run.get("started_at")
                or observed_run.get("active_attempt_id")
                or self.store.get_active_host_run_lease_for_run(observed_run_id)
                or self.store.has_unconfirmed_host_run_start(str(observed_run["worker_id"]))
            ))
            arbitration = self.store.arbitrate_provider_request_deadline(
                request_id,
                default_timeout_s=effective_timeout,
                failure_class=PROVIDER_RESPONSE_DEADLINE_FAILURE_CLASS,
                failure_user_message=message,
                failure_recommended_recovery=recommended_recovery,
                failure_diagnostic_summary=diagnostic_summary,
            )
            claimed = arbitration.get("request") or current
            run = arbitration.get("run") or {}
            self._notify_request_transition(current, claimed)
            if not arbitration.get("deadline_exceeded"):
                return claimed, run
            newly_expired = bool(arbitration.get("newly_expired"))
            run_id = str(claimed.get("run_id") or "").strip()
            # A serial recovery can rebind the session. Deadline cleanup owns only the
            # exact expired run, never the session's newer worker.
            worker = self.store.get_worker(str(run.get("worker_id") or "")) if run else None

        # Native process teardown can take seconds on a stuck CLI. The durable
        # request/run terminal claims above fence late output; do not hold the
        # admission lock while waiting for process cleanup.
        cleanup_succeeded = False
        if worker and run_id:
            never_invoked = (
                observed_run is not None and observed_run_id == run_id and not native_owned_before
                and not run.get("runtime_invoked_at") and not run.get("started_at")
                and not run.get("active_attempt_id")
                and not self.store.get_active_host_run_lease_for_run(run_id)
                and not self.store.has_unconfirmed_host_run_start(str(worker["worker_id"]))
            )
            if never_invoked:
                cleanup_succeeded = True
            else:
                try:
                    cleanup_succeeded = bool(
                        self.service.release_provider_deadline_compute(str(worker["worker_id"]), run_id)
                    )
                except Exception:
                    # A newer run or operator control must keep its state. Failed proof
                    # leaves the exact cleanup claim as the durable retry fence.
                    with self.service._worker_compute_release_lock(str(worker["worker_id"])):
                        latest = self.store.get_worker(str(worker["worker_id"])) or {}
                        if (latest.get("last_run_id") == run_id
                                and not latest.get("work_stop_id")
                                and (not latest.get("compute_release_token") or (
                                    latest.get("compute_release_kind") == "interrupt_run"
                                    and latest.get("compute_release_target_run_id") == run_id
                                    and latest.get("compute_release_owner") == self.service._executor_id))
                                and latest.get("state") not in {"paused", "stopping", "terminating", "termination_failed", "terminated"}):
                            self.store.update_worker_state(
                                str(worker["worker_id"]), "failed",
                                last_error="GlassHive could not confirm native deadline cleanup",
                            )

        existing_types = (
            {
                str(item["event_type"])
                for item in self.store.list_provider_activity(request_id)
            }
            if newly_expired
            else set()
        )
        if newly_expired and "failed" not in existing_types:
            self.store.add_provider_activity(
                request_id,
                "failed",
                ACTIVITY_SUMMARIES["failed"],
                {
                    "failure_class": str(run.get("failure_class") or PROVIDER_RESPONSE_DEADLINE_FAILURE_CLASS),
                    "timeout_seconds": effective_timeout,
                    "native_cleanup": "accepted" if cleanup_succeeded else "unconfirmed",
                },
            )
        return claimed, run

    def deadline_error_payload(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
    ) -> dict[str, Any]:
        timeout_seconds = self._request_timeout_seconds(request_record)
        return {
            "error": {
                "message": _redact_text(
                    str(run.get("failure_user_message") or self._deadline_message(timeout_seconds))
                ),
                "type": "glasshive_runtime_error" if run.get("failure_class") == "host_capacity" else "glasshive_timeout_error",
                "code": "host_capacity" if run.get("failure_class") == "host_capacity" else PROVIDER_RESPONSE_DEADLINE_FAILURE_CLASS,
                "request_id": str(request_record["request_id"]),
                "timeout_seconds": timeout_seconds,
                **_run_host_capacity_fields(run),
            }
        }

    def _fallback_selection(
        self,
        payload: ChatCompletionRequest,
        primary_model: HarnessModel,
        *, tenant_id: str = "local",
    ) -> tuple[HarnessModel | None, str]:
        model_id = str(payload.metadata.fallback_model or "").strip()
        if not model_id:
            return None, ""
        fallback_model = self._model(model_id, tenant_id=tenant_id, owner_id=payload.metadata.owner_id)
        if fallback_model.id == primary_model.id:
            raise HTTPException(
                status_code=400,
                detail="GlassHive fallback model must differ from the primary model",
            )
        effort = str(
            payload.metadata.fallback_reasoning_effort
            or fallback_model.recommended_effort
        ).strip().lower()
        if effort not in fallback_model.effort_choices:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unsupported fallback effort '{effort}' for {fallback_model.id}; choose one of "
                    f"{', '.join(fallback_model.effort_choices)}."
                ),
            )
        return fallback_model, effort

    def _assert_owner(self, payload: ChatCompletionRequest, request: Request) -> None:
        asserted = _header(request, "x-glasshive-user-id")
        if not asserted:
            raise HTTPException(status_code=401, detail="X-GlassHive-User-Id is required")
        if asserted != payload.metadata.owner_id:
            raise HTTPException(status_code=403, detail="Authenticated owner does not match completion metadata")

    @staticmethod
    def _projected_request_uploads(payload: ChatCompletionRequest) -> list[dict[str, Any]]:
        incoming = payload.metadata.bootstrap_bundle or {}
        upload_context = incoming.get("viventium_upload_context")
        if not isinstance(upload_context, dict):
            return []
        selected = trusted_selected_files(incoming)
        records = intersect_upload_records(upload_context, selected)
        return project_upload_files(
            {"selected_uploads": records},
            tenant_id=payload.metadata.tenant_id,
            owner_id=payload.metadata.owner_id,
            storage_owner_id=payload.metadata.owner_id,
        )

    @staticmethod
    def _selected_request_bundle(
        incoming: dict[str, Any],
    ) -> dict[str, Any]:
        selected = trusted_selected_files(incoming)
        if selected is None:
            return incoming
        scoped = dict(incoming)
        upload_context = incoming.get("viventium_upload_context")
        intersect_upload_records(
            [incoming.get("files"), upload_context], selected, require_all=True
        )
        records = intersect_upload_records(upload_context, selected)
        public_records = public_upload_ledger(records)
        if public_records:
            scoped["viventium_upload_context"] = {
                "selected_uploads": public_records,
                **({"current_upload_ids": upload_context["current_upload_ids"]}
                   if isinstance(upload_context, dict) and "current_upload_ids" in upload_context else {}),
            }
        else:
            scoped.pop("viventium_upload_context", None)
        scoped.pop("glasshive_upload_context", None)
        existing_files = intersect_upload_records(incoming.get("files"), selected)
        if existing_files:
            scoped["files"] = existing_files
        else:
            scoped.pop("files", None)
        return scoped

    @classmethod
    def _request_attachment_context(
        cls, payload: ChatCompletionRequest, *, historical: bool = False,
    ) -> str:
        projected = cls._projected_request_uploads(payload)
        incoming = payload.metadata.bootstrap_bundle or {}
        upload_context = incoming.get("viventium_upload_context")
        if not isinstance(upload_context, dict):
            return ""
        current_ids = upload_context.get("current_upload_ids")
        if "current_upload_ids" not in upload_context:
            if historical:
                return ""
        else:
            if (not isinstance(current_ids, list) or len(current_ids) > 64
                    or any(not isinstance(value, str) or not value or len(value) > 256
                           for value in current_ids)):
                raise HTTPException(status_code=400, detail="Invalid current attachment identity projection")
            current_ids = set(current_ids)
            projected = [item for item in projected
                         if (item.get("file_id") in current_ids) is not historical]
        ledger = public_upload_ledger(projected)
        for item, supplied in zip(ledger, projected, strict=True):
            item["inputKind"] = (
                "metadata_only" if supplied.get("upload_blocker")
                else "extracted_text" if supplied.get("source") == "text" or not supplied.get("source_path")
                else "original"
            )
        paths = [
            str(item.get("path") or "").strip().lstrip("/")
            for item in projected
            if isinstance(item, dict) and str(item.get("path") or "").strip()
        ]
        if not paths:
            return ""
        tag = "viventium_historical_workspace_files" if historical else "viventium_attached_workspace_files"
        return "\n".join(
            [
                f'<{tag} version="1">',
                json.dumps({"selected_uploads": ledger}, ensure_ascii=False, separators=(",", ":")),
                "inputKind identifies original bytes, extracted text, or metadata only. "
                "Extracted text does not establish access to original bytes. "
                "Metadata-only entries report unavailable input.",
                *(f"{index}. {path}" for index, path in enumerate(paths, 1)),
                f"</{tag}>",
            ]
        )

    def _run_local_native_bundle(
        self,
        payload: ChatCompletionRequest,
        model: HarnessModel,
        effort: str,
        graph_control: Any = _GRAPH_CONTROL_UNSET,
        *,
        project_completed_graph: bool = True,
        worker_id: str = "",
    ) -> dict[str, Any]:
        incoming = payload.metadata.bootstrap_bundle or {}
        incoming_env = incoming.get("env") if isinstance(incoming.get("env"), dict) else {}
        bearer = str(incoming_env.get("GLASSHIVE_CAPABILITY_BROKER_TOKEN") or "").strip()
        bundle = self._native_bundle(
            payload,
            model,
            effort,
            graph_control=graph_control,
            project_completed_graph=project_completed_graph,
        )
        if worker_id and not _native_tools_disabled(bundle):
            worker = self.store.get_worker(worker_id)
            if worker:
                bundle = self._worker_file_delivery_bundle(bundle, worker)
        if bearer:
            bundle["env"] = {
                **(bundle.get("env") if isinstance(bundle.get("env"), dict) else {}),
                "GLASSHIVE_CAPABILITY_BROKER_TOKEN": bearer,
            }
        return bundle

    @staticmethod
    def _request_authority_bundle_descriptor(
        bundle: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Keep stable capability scope while removing renewable grant identity."""

        descriptor = copy.deepcopy(bundle or {})
        env = dict(descriptor.get("env") or {})
        env.pop("GLASSHIVE_CAPABILITY_BROKER_TOKEN", None)
        descriptor["env"] = env
        broker = descriptor.get("glasshive_capability_broker")
        if isinstance(broker, dict):
            broker = dict(broker)
            for key in ("grant", "grant_id", "grant_expires_at", "grant_token"):
                broker.pop(key, None)
            catalog = broker.get("tool_catalog")
            if isinstance(catalog, dict):
                catalog = dict(catalog)
                for key in ("grant_id", "expires_at"):
                    catalog.pop(key, None)
                broker["tool_catalog"] = catalog
            descriptor["glasshive_capability_broker"] = broker
        authorization = descriptor.get("glasshive_capability_authorization")
        if isinstance(authorization, dict):
            authorization = dict(authorization)
            authorization.pop("authorization_ref", None)
            authorization.pop("max_expires_at", None)
            descriptor["glasshive_capability_authorization"] = authorization
        return descriptor

    def _request_authority_sha256(
        self,
        payload: ChatCompletionRequest,
        model: HarnessModel,
        effort: str,
        *,
        session_id: str,
    ) -> str:
        """Fingerprint immutable authoring authority while excluding refreshable bearers."""

        native_descriptor = self._request_authority_bundle_descriptor(
            self._native_bundle(
                payload,
                model,
                effort,
                project_completed_graph=False,
            )
        )
        native_descriptor.pop("developer_instructions", None)
        authoring_input = payload.model_dump(mode="json")
        authoring_metadata = dict(authoring_input.get("metadata") or {})
        if not authoring_metadata.get("main_context_state_blocks"):
            authoring_metadata.pop("main_context_state_blocks", None)
        # The broker bearer is intentionally invocation-local and may be
        # refreshed for the exact same queued request after restart. Every
        # other authoring input must remain byte-equivalent under one
        # idempotency key, including rapid-turn identity and message content.
        authoring_metadata["bootstrap_bundle"] = (
            self._request_authority_bundle_descriptor(
                authoring_metadata.get("bootstrap_bundle")
            )
        )
        authoring_metadata.pop("stream_id", None)
        authoring_metadata.pop("idempotency_key", None)
        authoring_metadata.pop("response_timeout_s", None)
        authoring_metadata.pop("native_invocation_id", None)
        authoring_metadata.pop("native_body_sha256", None)
        authoring_input["metadata"] = authoring_metadata
        descriptor = {
            "version": 1,
            "session_id": str(session_id or ""),
            "owner_id": payload.metadata.owner_id,
            "conversation_id": payload.metadata.conversation_id,
            "agent_id": payload.metadata.agent_id,
            "model": model.id,
            "reasoning_effort": effort,
            "fallback_model": str(payload.metadata.fallback_model or ""),
            "fallback_reasoning_effort": str(
                payload.metadata.fallback_reasoning_effort or ""
            ),
            "stable_authority_sha256": _stable_authority_sha256(payload),
            "main_context_protocol": payload.metadata.main_context_protocol,
            "main_context_snapshot_sha256": (
                payload.metadata.main_context_snapshot_sha256
            ),
            "main_context_epoch": payload.metadata.main_context_epoch,
            "continuity_domain_id": payload.metadata.continuity_domain_id,
            "continuity_agent_id": payload.metadata.continuity_agent_id,
            "glasshive_options": payload.metadata.glasshive_options.model_dump(
                mode="json"
            ),
            "tools": payload.tools,
            "tool_choice": payload.tool_choice,
            "native_descriptor": native_descriptor,
            "authoring_input": authoring_input,
        }
        encoded = json.dumps(
            descriptor,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _serial_fallback_eligible(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
        activity_types: set[str],
    ) -> bool:
        fallback_model_id = str(request_record.get("fallback_model_id") or "").strip()
        if (
            not fallback_model_id
            or bool(run.get("provider_liveness_route_locked"))
            or str(request_record.get("fallback_state") or "")
            or str(request_record.get("state") or "") == "cancelled"
            or str(run.get("state") or "") != "failed"
            or str(run.get("failure_class") or "")
            not in {"provider_rate_limited", "provider_quota_exhausted"}
            or not bool(run.get("failure_retryable"))
            or not bool(run.get("failure_structured"))
            or int(run.get("retry_attempts") or 0) != 0
            or str(run.get("output_text") or "").strip()
            or str(request_record.get("response_json") or "").strip()
            or not str(request_record.get("fallback_instruction") or "").strip()
        ):
            return False
        if activity_types.intersection(
            {"reasoning-summary", "plan", "tool", "file", "completed", "failed", "cancelled", "fallback", "authored-response"}
        ):
            return False
        session = self.store.get_provider_session_by_id(str(request_record.get("session_id") or ""))
        if not session or str(session.get("model_id") or "") == fallback_model_id:
            return False
        try:
            self._model(fallback_model_id, trusted_history=True)
        except (HTTPException, ModelConfigurationRequired):
            return False
        contract = self._saved_completion_contract(request_record) or {}
        public = self._native_spoken_content_snapshot(request_record, run,
            contract.get("graph_control"), contract.get("delivery_control"))
        return not public and not self._native_output_snapshot(request_record, run).strip()

    @staticmethod
    def _fallback_bundle(
        worker: dict[str, Any],
        model: HarnessModel,
        effort: str,
    ) -> dict[str, Any]:
        try:
            bundle = json.loads(str(worker.get("bootstrap_bundle_json") or "{}"))
        except json.JSONDecodeError:
            bundle = {}
        if not isinstance(bundle, dict):
            bundle = {}
        _require_native_access_support(
            str(bundle.get("access_mode") or "full"), model, str(worker.get("execution_mode") or "host"),
            native_tools_disabled=_native_tools_disabled(bundle),
        )
        incoming_env = bundle.get("env") if isinstance(bundle.get("env"), dict) else {}
        env = dict(incoming_env)
        bundle.pop("service_tier", None)
        env.pop("WPR_CODEX_CLI_REASONING_EFFORT", None)
        env.pop("WPR_CLAUDE_CODE_EFFORT", None)
        env.pop("WPR_GROK_REASONING_EFFORT", None)
        if model.harness_profile in {"codex-cli", "direct-openai"}:
            env["WPR_CODEX_CLI_REASONING_EFFORT"] = effort
        elif model.harness_profile in {"claude-code", "direct-anthropic"}:
            env["WPR_CLAUDE_CODE_EFFORT"] = effort
        elif model.harness_profile in {"grok-build", "direct-xai"} and effort != "default":
            env["WPR_GROK_REASONING_EFFORT"] = effort
        return {
            **bundle,
            "run_mode": "conversation",
            "provider_model": model.native_model,
            "env": env,
        }

    @staticmethod
    def _worker_requires_invocation_bearer(worker: dict[str, Any]) -> bool:
        try:
            bundle = json.loads(str(worker.get("bootstrap_bundle_json") or "{}"))
        except json.JSONDecodeError:
            return False
        broker = bundle.get("glasshive_capability_broker") if isinstance(bundle, dict) else None
        return isinstance(broker, dict)

    @classmethod
    def _fallback_run_local_bundle(
        cls,
        worker: dict[str, Any],
        transient: dict[str, Any] | None,
        model: HarnessModel,
        effort: str,
    ) -> dict[str, Any] | None:
        if not isinstance(transient, dict):
            return None
        persistent = cls._fallback_bundle(worker, model, effort)
        persistent_env = (
            persistent.get("env") if isinstance(persistent.get("env"), dict) else {}
        )
        transient_env = (
            transient.get("env") if isinstance(transient.get("env"), dict) else {}
        )
        merged = {
            **persistent,
            **copy.deepcopy({key: value for key, value in transient.items()
                             if key != "_authority_recovery_source"}),
            "env": {**persistent_env, **transient_env},
        }
        return cls._fallback_bundle(
            {"bootstrap_bundle_json": json.dumps(merged, ensure_ascii=False)},
            model,
            effort,
        )

    def _fail_fallback_needs_fresh_grant(
        self,
        request_id: str,
        primary_run_id: str,
        claimed: dict[str, Any],
    ) -> dict[str, Any]:
        message = (
            "The primary model quota was unavailable, and the connected-tool authorization "
            "must be refreshed before GlassHive can start the fallback model."
        )
        failed = self.store.update_provider_request_if_state(
            request_id,
            ("queued", "running"),
            state="failed",
            fallback_state="needs_input",
        )
        if not failed:
            return self.store.get_provider_request(request_id) or claimed
        self.store.update_run(
            primary_run_id,
            error_text=message,
            failure_class="conversation_capability_grant_required",
            failure_retryable=0,
            failure_structured=1,
            failure_user_message=message,
            failure_recommended_recovery=(
                "Retry the turn so xPerfect can provide a fresh connected-tool authorization."
            ),
            failure_diagnostic_summary=(
                "The invocation-local broker bearer was unavailable after the primary run ended."
            ),
        )
        self.store.add_provider_activity(
            request_id,
            "failed",
            ACTIVITY_SUMMARIES["failed"],
            {
                "failure_class": "conversation_capability_grant_required",
                "needs_input": True,
            },
        )
        self._forget_request_local_bundle(request_id)
        return failed

    def _context_recovery_eligible(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
        activity_types: set[str],
    ) -> bool:
        authority_failure = str(run.get("failure_class") or "") == "authority_update_unconfirmed"
        if authority_failure:
            if self.store.is_provider_stop_tombstone_active(
                tenant_id=str(request_record.get("tenant_id") or "local"),
                owner_id=str(request_record.get("owner_id") or ""),
                idempotency_keys=(str(request_record.get("base_idempotency_key") or ""),
                                  str(request_record.get("idempotency_key") or "")),
            ):
                return False
            transient = self._request_local_bundle(
                str(request_record.get("request_id") or ""),
                expected_run_id=str(run.get("run_id") or ""),
            )
            if not isinstance((transient or {}).get("_authority_recovery_source"), dict):
                return False
        return bool(
            str(request_record.get("state") or "") != "cancelled"
            and str(run.get("state") or "") == "failed"
            and str(run.get("failure_class") or "")
            in {"provider_context_limit_exceeded", "authority_update_unconfirmed"}
            and bool(run.get("failure_structured"))
            and not str(run.get("output_text") or "").strip()
            and not str(request_record.get("response_json") or "").strip()
            and str(request_record.get("admitted_instruction") or "").strip()
            and not str(request_record.get("fallback_state") or "").strip()
            and not str(request_record.get("fallback_from_run_id") or "").startswith(
                "context_recovery:"
            )
            and not activity_types.intersection(
                {
                    "reasoning-summary",
                    "plan",
                    "tool",
                    "file",
                    "completed",
                    "failed",
                    "cancelled",
                    "fallback",
                    "context-recovery",
                    "authored-response",
                }
            )
            and not self._native_spoken_content_snapshot(request_record, run,
                (self._saved_completion_contract(request_record) or {}).get("graph_control"),
                (self._saved_completion_contract(request_record) or {}).get("delivery_control"))
        )

    def _start_context_recovery(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
        *,
        claimed_request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_id = str(request_record["request_id"])
        failed_run_id = str(run["run_id"])
        claimed = claimed_request or self.store.claim_provider_request_context_recovery(
            request_id,
            expected_run_id=failed_run_id,
        )
        if not claimed:
            return self.store.get_provider_request(request_id) or request_record
        session = self.store.get_provider_session_by_id(str(claimed["session_id"]))
        old_worker = (
            self.store.get_worker(str(session.get("worker_id") or "")) if session else None
        )
        new_worker: dict[str, Any] | None = None
        try:
            if not session or not old_worker:
                raise RuntimeError("GlassHive could not load the saturated native session")
            model = self._model(str(session["model_id"]), trusted_history=True)
            current_manifest = self._session_manifest(session)
            effort = str(
                current_manifest.get("effort") or model.recommended_effort
            ).strip()
            transient_bundle = self._request_local_bundle(
                request_id,
                expected_run_id=failed_run_id,
            )
            recovery_instruction = str(claimed["admitted_instruction"])
            recovery_reason = str(run.get("failure_class") or "")
            if recovery_reason == "authority_update_unconfirmed":
                source = (transient_bundle or {}).get("_authority_recovery_source")
                if not isinstance(source, dict):
                    raise RuntimeError("Native authority recovery requires the complete admitted source")
                recovery_instruction, _, _ = _admit_conversation_history(
                    [ChatMessage.model_validate(message) for message in source["messages"]],
                    start_at=0,
                    turn_context=str(source["turn_context"]), model=model,
                    observed_chars_per_token=source.get("observed_chars_per_token"),
                    context_window=_effective_native_context_window(model, current_manifest)[0],
                    protected_indices=set(source["protected_indices"]),
                    current_input_indices=set(source["current_input_indices"]),
                    source_ordinals_by_index=source["source_ordinals_by_index"],
                    attachment_context=str(source["attachment_context"]),
                    historical_attachment_context=str(source.get("historical_attachment_context", "")),
                    delivery_by_index=source["delivery_by_index"],
                )
                recovery_instruction = str(source["predecessor_qualifier"]) + recovery_instruction
                # This source belongs only to the failed attempt's recovery election.
                transient_bundle = {key: value for key, value in transient_bundle.items()
                                    if key != "_authority_recovery_source"}
            run_local_bundle = self._fallback_run_local_bundle(
                old_worker,
                transient_bundle,
                model,
                effort,
            )
            if (
                self._worker_requires_invocation_bearer(old_worker)
                and not str(
                    (
                        run_local_bundle.get("env", {})
                        if isinstance(run_local_bundle, dict)
                        else {}
                    ).get("GLASSHIVE_CAPABILITY_BROKER_TOKEN")
                    or ""
                ).strip()
            ):
                raise RuntimeError("GlassHive context recovery requires a fresh broker grant")
            if str(old_worker.get("state") or "") != "terminated":
                self.service.terminate_worker(str(old_worker["worker_id"]))
            origin_scope = current_manifest.get("allowed_ai_origin_scope")
            if not isinstance(origin_scope, dict) or not str(
                origin_scope.get("project_id") or ""
            ).strip():
                origin_scope = None
            project = self.service.create_project(
                str(session["owner_id"]),
                f"xPerfect conversation {session['conversation_id']}",
                "Persistent xPerfect conversation session",
                model.harness_profile,
                tenant_id=str(session.get("tenant_id") or "local"),
                origin_scope=origin_scope,
            )
            bundle = self._fallback_bundle(old_worker, model, effort)
            execution_mode = (
                "docker" if old_worker.get("execution_mode") == "docker"
                and isinstance(current_manifest.get("allowed_ai_origin_scope"), dict)
                and current_manifest["allowed_ai_origin_scope"].get("execution_mode") == "docker"
                else "host"
            )
            placement = self._conversation_worker_placement(
                project_id=str(project["project_id"]),
                tenant_id=str(session.get("tenant_id") or "local"),
                owner_id=str(session["owner_id"]), execution_mode=execution_mode,
                requested_workspace=Path(str(session["workspace_dir"])),
                host_bootstrap_profile=str(old_worker.get("bootstrap_profile") or "glasshive-conversation-v1"),
            )
            new_worker = self.service.create_worker(
                project_id=project["project_id"],
                owner_id=str(session["owner_id"]),
                name=_conversation_worker_name(str(session["agent_id"]), str(session.get("created_at") or project.get("created_at") or "")),
                role="conversation-agent",
                profile=model.harness_profile,
                backend="",
                execution_mode=execution_mode,
                alias=f"conversation-{session['conversation_id']}-{session['agent_id']}",
                **placement,
                bootstrap_bundle=bundle,
                tenant_id=str(session.get("tenant_id") or "local"),
                start_synchronously=False,
                _trusted_run_lane="conversation",
            )
            if str(new_worker.get("state") or "") == "failed":
                raise RuntimeError(
                    str(
                        new_worker.get("last_error")
                        or "GlassHive compacted recovery harness is not ready"
                    )
                )
            new_worker = self.store.update_worker(
                str(new_worker["worker_id"]),
                model=model.native_model,
                **({"workspace_dir": str(session["workspace_dir"])}
                   if execution_mode == "host" else {}),
            ) or new_worker
            bundle = self._worker_file_delivery_bundle(bundle, new_worker)
            new_worker = self.store.update_worker(str(new_worker["worker_id"]),
                bootstrap_bundle_json=json.dumps(bundle, sort_keys=True)) or new_worker
            context_generation = max(
                1, int(current_manifest.get("context_generation") or 1)
            ) + 1
            authority_epoch = str(
                current_manifest.get("main_context_epoch")
                or current_manifest.get("stable_authority_sha256")
                or ""
            )
            provider_context_epoch = hashlib.sha256(
                f"{authority_epoch}:{context_generation}".encode("utf-8")
            ).hexdigest()
            try:
                replay_decision = json.loads(
                    str(claimed.get("replay_decision_json") or "{}")
                )
            except json.JSONDecodeError:
                replay_decision = {}
            recovery_session = self.store.upsert_provider_session(
                tenant_id=str(session.get("tenant_id") or "local"),
                owner_id=str(session["owner_id"]),
                conversation_id=str(session["conversation_id"]),
                agent_id=str(session["agent_id"]),
                actor_kind=str(session["actor_kind"]),
                origin=str(session["origin"]),
                model_id=model.id,
                project_id=str(project["project_id"]),
                worker_id=str(new_worker["worker_id"]),
                workspace_dir=str(new_worker["workspace_dir"]),
                access_mode=str(session["access_mode"]),
                history_count=0,
                context_manifest={
                    **current_manifest,
                    "messages": 0,
                    "context_generation": context_generation,
                    "provider_context_epoch": provider_context_epoch,
                    "latest_native_prompt_tokens": 0,
                    "latest_native_total_tokens": 0,
                    "native_context_window_tokens": 0,
                    "last_rotation_reason": recovery_reason,
                    "rotated_from_run_id": failed_run_id,
                    "rotated_with_semantic_compaction": bool(
                        isinstance(replay_decision, dict)
                        and replay_decision.get("semantic_compaction_present")
                    ),
                    "context_recovery_attempts": max(
                        0, int(current_manifest.get("context_recovery_attempts") or 0)
                    )
                    + 1,
                },
            )
            activated = self.service.activate_prepared_conversation_worker(
                str(new_worker["worker_id"])
            )
            if str(activated.get("state") or "") == "failed":
                raise RuntimeError(
                    str(
                        activated.get("last_error")
                        or "GlassHive compacted recovery harness is not ready"
                    )
                )
            recovery_run = self.service.assign_run(
                str(new_worker["worker_id"]),
                recovery_instruction,
                start_processor=False,
                run_local_bundle=run_local_bundle,
            )
            started = self.store.start_provider_request_context_recovery(
                request_id,
                expected_run_id=failed_run_id,
                recovery_run_id=str(recovery_run["run_id"]),
                session_id=str(recovery_session["session_id"]),
            )
            if not started:
                self.store.finalize_run_if_state(
                    str(recovery_run["run_id"]),
                    "queued",
                    "cancelled",
                    error_text="Cancelled before compacted context retry started",
                )
                self.service.discard_run_local_bundle(str(recovery_run["run_id"]))
                self.service.terminate_worker(str(new_worker["worker_id"]))
                self._forget_request_local_bundle(request_id)
                return self.store.get_provider_request(request_id) or claimed
            self._remember_request_local_bundle(
                request_id,
                str(recovery_run["run_id"]),
                run_local_bundle,
            )
            started, native_started = self._start_assigned_run_before_deadline(
                request_id, run_id=str(recovery_run["run_id"]),
                worker_id=str(new_worker["worker_id"]),
            )
            if not native_started:
                return started
            self.store.add_provider_activity(
                request_id,
                "context-recovery",
                ACTIVITY_SUMMARIES["context-recovery"],
                {
                    "failure_class": recovery_reason,
                    "attempt": 1,
                    "provider_context_generation": context_generation,
                },
            )
            return started
        except Exception as exc:
            self._forget_request_local_bundle(request_id)
            if new_worker and str(new_worker.get("state") or "") != "terminated":
                try:
                    self.service.terminate_worker(str(new_worker["worker_id"]))
                except Exception:
                    pass
            failed = self.store.update_provider_request_if_state(
                request_id,
                ("queued", "running"),
                state="failed",
                fallback_state="context_recovery_failed",
            )
            if failed:
                self.store.add_provider_activity(
                    request_id,
                    "failed",
                    ACTIVITY_SUMMARIES["failed"],
                    {
                        "failure_class": type(exc).__name__,
                        "context_recovery_start_failed": True,
                    },
                )
            return failed or self.store.get_provider_request(request_id) or claimed

    def _start_serial_fallback(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
        *,
        claimed_request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_id = str(request_record["request_id"])
        primary_run_id = str(run["run_id"])
        claimed = claimed_request or self.store.claim_provider_request_fallback(
            request_id,
            expected_run_id=primary_run_id,
        )
        if not claimed:
            return self.store.get_provider_request(request_id) or request_record
        fallback_model = self._model(str(claimed["fallback_model_id"]), trusted_history=True)
        fallback_effort = str(
            claimed.get("fallback_reasoning_effort")
            or fallback_model.recommended_effort
        ).strip()
        session = self.store.get_provider_session_by_id(str(claimed["session_id"]))
        old_worker = (
            self.store.get_worker(str(session.get("worker_id") or "")) if session else None
        )
        new_worker: dict[str, Any] | None = None
        try:
            if not session or not old_worker:
                raise RuntimeError("GlassHive could not load the primary native session")
            transient_bundle = self._request_local_bundle(
                request_id,
                expected_run_id=primary_run_id,
            )
            requires_invocation_bearer = self._worker_requires_invocation_bearer(
                old_worker
            )
            fallback_run_local_bundle = self._fallback_run_local_bundle(
                old_worker,
                transient_bundle,
                fallback_model,
                fallback_effort,
            )
            fallback_env = (
                fallback_run_local_bundle.get("env")
                if isinstance(fallback_run_local_bundle, dict)
                and isinstance(fallback_run_local_bundle.get("env"), dict)
                else {}
            )
            has_invocation_bearer = bool(
                str(fallback_env.get("GLASSHIVE_CAPABILITY_BROKER_TOKEN") or "").strip()
            )
            if requires_invocation_bearer and not has_invocation_bearer:
                return self._fail_fallback_needs_fresh_grant(
                    request_id,
                    primary_run_id,
                    claimed,
                )
            if str(old_worker.get("state") or "") != "terminated":
                try:
                    self.service.terminate_worker(str(old_worker["worker_id"]))
                except RuntimeErrorBase as exc:
                    if str(exc) != WORKER_COMPUTE_OPERATION_IN_PROGRESS_DETAIL:
                        raise
                    LOGGER.info(
                        "Primary conversation worker retirement deferred until its active compute release completes"
                    )
            current_manifest = self._session_manifest(session)
            origin_scope = current_manifest.get("allowed_ai_origin_scope")
            if not isinstance(origin_scope, dict) or not str(
                origin_scope.get("project_id") or ""
            ).strip():
                origin_scope = None
            project = self.service.create_project(
                str(session["owner_id"]),
                f"xPerfect conversation {session['conversation_id']}",
                "Persistent xPerfect conversation session",
                fallback_model.harness_profile,
                tenant_id=str(session.get("tenant_id") or "local"),
                origin_scope=origin_scope,
            )
            bundle = self._fallback_bundle(old_worker, fallback_model, fallback_effort)
            execution_mode = (
                "docker" if old_worker.get("execution_mode") == "docker"
                and isinstance(current_manifest.get("allowed_ai_origin_scope"), dict)
                and current_manifest["allowed_ai_origin_scope"].get("execution_mode") == "docker"
                else "host"
            )
            placement = self._conversation_worker_placement(
                project_id=str(project["project_id"]),
                tenant_id=str(session.get("tenant_id") or "local"),
                owner_id=str(session["owner_id"]), execution_mode=execution_mode,
                requested_workspace=Path(str(session["workspace_dir"])),
                host_bootstrap_profile=str(old_worker.get("bootstrap_profile") or "glasshive-conversation-v1"),
            )
            new_worker = self.service.create_worker(
                project_id=project["project_id"],
                owner_id=str(session["owner_id"]),
                name=_conversation_worker_name(str(session["agent_id"]), str(session.get("created_at") or project.get("created_at") or "")),
                role="conversation-agent",
                profile=fallback_model.harness_profile,
                backend="",
                execution_mode=execution_mode,
                alias=f"conversation-{session['conversation_id']}-{session['agent_id']}",
                **placement,
                bootstrap_bundle=bundle,
                tenant_id=str(session.get("tenant_id") or "local"),
                start_synchronously=False,
                _trusted_run_lane="conversation",
            )
            if str(new_worker.get("state") or "") == "failed":
                raise RuntimeError(
                    str(new_worker.get("last_error") or "GlassHive fallback harness is not ready")
                )
            new_worker = self.store.update_worker(
                str(new_worker["worker_id"]),
                model=fallback_model.native_model,
                **({"workspace_dir": str(session["workspace_dir"])}
                   if execution_mode == "host" else {}),
            ) or new_worker
            bundle = self._worker_file_delivery_bundle(bundle, new_worker)
            new_worker = self.store.update_worker(str(new_worker["worker_id"]),
                bootstrap_bundle_json=json.dumps(bundle, sort_keys=True)) or new_worker
            fallback_session = self.store.upsert_provider_session(
                tenant_id=str(session.get("tenant_id") or "local"),
                owner_id=str(session["owner_id"]),
                conversation_id=str(session["conversation_id"]),
                agent_id=str(session["agent_id"]),
                actor_kind=str(session["actor_kind"]),
                origin=str(session["origin"]),
                model_id=fallback_model.id,
                project_id=str(project["project_id"]),
                worker_id=str(new_worker["worker_id"]),
                workspace_dir=str(new_worker["workspace_dir"]),
                access_mode=str(session["access_mode"]),
                history_count=0,
                context_manifest={
                    **current_manifest,
                    "messages": 0,
                    "effort": fallback_effort,
                    "serial_fallback_from_model": str(session.get("model_id") or ""),
                    "serial_fallback_from_run_id": primary_run_id,
                },
            )
            activated = self.service.activate_prepared_conversation_worker(
                str(new_worker["worker_id"])
            )
            if str(activated.get("state") or "") == "failed":
                raise RuntimeError(
                    str(
                        activated.get("last_error")
                        or "GlassHive fallback harness is not ready"
                    )
                )
            fallback_run = self.service.assign_run(
                str(new_worker["worker_id"]),
                str(claimed["fallback_instruction"]),
                start_processor=False,
                run_local_bundle=fallback_run_local_bundle,
            )
            started = self.store.start_provider_request_fallback(
                request_id,
                expected_run_id=primary_run_id,
                fallback_run_id=str(fallback_run["run_id"]),
                session_id=str(fallback_session["session_id"]),
            )
            if not started:
                self.store.finalize_run_if_state(
                    str(fallback_run["run_id"]),
                    "queued",
                    "cancelled",
                    error_text="Cancelled before native fallback execution started",
                )
                self.service.discard_run_local_bundle(str(fallback_run["run_id"]))
                self.service.terminate_worker(str(new_worker["worker_id"]))
                self._forget_request_local_bundle(request_id)
                return self.store.get_provider_request(request_id) or claimed
            started, native_started = self._start_assigned_run_before_deadline(
                request_id, run_id=str(fallback_run["run_id"]),
                worker_id=str(new_worker["worker_id"]),
            )
            if not native_started:
                return started
            self._forget_request_local_bundle(request_id)
            self.store.add_provider_activity(
                request_id,
                "fallback",
                ACTIVITY_SUMMARIES["fallback"],
                {
                    "failure_class": str(run.get("failure_class") or ""),
                    "model": fallback_model.id,
                },
            )
            return started
        except Exception as exc:
            self._forget_request_local_bundle(request_id)
            if new_worker and str(new_worker.get("state") or "") != "terminated":
                try:
                    self.service.terminate_worker(str(new_worker["worker_id"]))
                except Exception:
                    pass
            combined_message = (
                "The primary model quota was unavailable, and the configured GlassHive fallback "
                "model could not start. Check the fallback harness sign-in/readiness, then try again."
            )
            failed = self.store.update_provider_request_if_state(
                request_id,
                ("queued", "running"),
                state="failed",
                fallback_state="failed",
            )
            if not failed:
                return self.store.get_provider_request(request_id) or claimed
            self.store.update_run(
                primary_run_id,
                failure_user_message=combined_message,
                failure_recommended_recovery=(
                    "Restore the configured fallback harness authentication/readiness or wait for the "
                    "primary provider quota to reset."
                ),
            )
            self.store.add_provider_activity(
                request_id,
                "failed",
                ACTIVITY_SUMMARIES["failed"],
                {"failure_class": type(exc).__name__, "fallback_start_failed": True},
            )
            return failed

    def _native_citation_sources_snapshot(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
    ) -> list[dict[str, Any]]:
        collector = getattr(self.service.runtime, "provider_citation_sources", None)
        if not callable(collector):
            return []
        session = self.store.get_provider_session_by_id(str(request_record["session_id"]))
        if not session:
            return []
        worker = self.store.get_worker(str(run.get("worker_id") or ""))
        if not worker:
            return []
        try:
            sources = collector(worker, str(run.get("run_id") or ""))
        except (OSError, RuntimeError, ValueError):
            return []
        return [dict(source) for source in sources if isinstance(source, dict)]

    def _graph_control_output(
        self,
        request_record: dict[str, Any],
        run: dict[str, Any],
    ) -> str:
        """Return the runtime's terminal structured result for graph decisions.

        Native JSONL may contain several completed assistant items as a worker
        investigates a request. The runtime parser already selects and stores the
        terminal structured result in ``run.output_text``; concatenating earlier
        progress items produces an invalid graph envelope.
        """

        final_output = str(run.get("output_text") or "").strip()
        if final_output:
            sources = self._native_citation_sources_snapshot(request_record, run)
            return _redact_provider_output(_sanitize_provider_output(
                self.service.render_provider_native_images(request_record, run, final_output), sources
            ))
        return self._conversation_output(request_record, run)

    def _record_native_usage_calibration(
        self,
        request_record: dict[str, Any],
        usage: dict[str, int],
        *, measurement_scope: str = "native_prompt_tokens",
    ) -> None:
        prompt_tokens = max(0, int(usage.get("prompt_tokens") or 0))
        if prompt_tokens <= 0:
            return
        session = self.store.get_provider_session_by_id(
            str(request_record.get("session_id") or "")
        )
        if not session:
            return
        try:
            replay_decision = json.loads(
                str(request_record.get("replay_decision_json") or "{}")
            )
        except json.JSONDecodeError:
            replay_decision = {}
        instruction_bytes = max(
            0,
            int(
                (replay_decision.get("instruction_bytes") or 0)
                if isinstance(replay_decision, dict)
                else 0
            ),
        )
        measured_epoch = str(replay_decision.get("native_context_epoch") or "")
        current_manifest = self._session_manifest(session)
        current_epoch = str(current_manifest.get("native_context_epoch") or "")
        if measured_epoch != current_epoch:
            return
        request_id = str(request_record.get("request_id") or "")
        total_tokens = max(
            prompt_tokens, int(usage.get("total_tokens") or prompt_tokens)
        )
        measurement_created_at = str(request_record.get("created_at") or "")
        # Every authenticated current-epoch native response updates occupancy. A delta
        # response carries no comparable full-source byte sample, so it must not alter
        # chars/token calibration. Full-source proof is the persisted visible-message
        # coverage decision made at admission, never the renderer's mode label.
        self.store.record_provider_session_native_occupancy(
            str(session["session_id"]),
            request_id=request_id,
            prompt_tokens=prompt_tokens,
            total_tokens=total_tokens,
            measurement_epoch=measured_epoch,
            measurement_scope=measurement_scope,
            measurement_created_at=measurement_created_at,
            context_window_tokens=usage.get("context_window_tokens"),
            context_window_model_id=(str(request_record.get("fallback_model_id") or "")
                if request_record.get("fallback_state") == "started"
                else str((self._saved_completion_contract(request_record) or {}).get("model") or "")),
        )
        if (
            measurement_scope == "native_prompt_tokens"
            and str(replay_decision.get("mode") or "") == "bootstrap"
            and str(replay_decision.get("native_source_coverage") or "") == "complete"
            and instruction_bytes > 0
        ):
            observed = _normalized_chars_per_token(instruction_bytes / prompt_tokens)
            self.store.record_provider_session_usage_calibration(
                str(session["session_id"]),
                request_id=request_id,
                prompt_tokens=prompt_tokens,
                total_tokens=total_tokens,
                observed_chars_per_token=observed,
                measurement_epoch=measured_epoch,
                measurement_scope="admitted_instruction_bytes/native_prompt_tokens",
                measurement_created_at=measurement_created_at,
            )


def _responses_usage(chat_usage: dict[str, Any] | None) -> dict[str, Any] | None:
    if not chat_usage:
        return None
    input_tokens = int(chat_usage.get("prompt_tokens") or 0)
    output_tokens = int(chat_usage.get("completion_tokens") or 0)
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": int(chat_usage.get("total_tokens") or input_tokens + output_tokens),
    }


def _responses_payload(
    request_id: str,
    payload: ResponsesRequest,
    *,
    text: str = "",
    status: Literal["in_progress", "completed", "failed", "cancelled"] = "completed",
    usage: dict[str, Any] | None = None,
    created_at: int | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response_id = _responses_id(request_id)
    item_id = f"msg_{response_id.removeprefix('resp_')}"
    output = []
    if status == "completed":
        output = [
            {
                "id": item_id,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": text,
                        "annotations": [],
                        "logprobs": [],
                    }
                ],
                "phase": "final_answer",
            }
        ]
    return {
        "id": response_id,
        "object": "response",
        "created_at": int(created_at or time.time()),
        "status": status,
        "background": False,
        "completed_at": int(time.time()) if status == "completed" else None,
        "error": error,
        "incomplete_details": None,
        "instructions": payload.instructions,
        "max_output_tokens": payload.max_output_tokens,
        "model": payload.model,
        "output": output,
        "output_text": text if status == "completed" else "",
        "parallel_tool_calls": True,
        "previous_response_id": payload.previous_response_id,
        "reasoning": {
            "effort": payload.reasoning.effort if payload.reasoning else None,
            "summary": None,
        },
        "service_tier": payload.service_tier or "default",
        "store": payload.store,
        "temperature": payload.temperature,
        "text": {"format": {"type": "text"}},
        "tool_choice": "auto",
        "tools": [],
        "top_p": payload.top_p,
        "truncation": "disabled",
        "usage": _responses_usage(usage),
        "metadata": payload.metadata or {},
        "glasshive": {
            "request_id": request_id,
            "activity_url": f"/v1/requests/{request_id}/activity",
        },
    }


def _responses_from_chat(
    chat_response: dict[str, Any],
    payload: ResponsesRequest,
) -> dict[str, Any]:
    message = ((chat_response.get("choices") or [{}])[0].get("message") or {})
    response = _responses_payload(
        str(chat_response["id"]),
        payload,
        text=str(message.get("content") or ""),
        status="completed",
        usage=chat_response.get("usage"),
        created_at=int(chat_response.get("created") or time.time()),
    )
    response["glasshive"]["usage_source"] = (
        (chat_response.get("glasshive") or {}).get("usage_source") or "estimated"
    )
    for key in ("usage_receipt_ids", "usage_coverage"):
        if key in (chat_response.get("glasshive") or {}):
            response["glasshive"][key] = chat_response["glasshive"][key]
    response["model"] = str(chat_response.get("model") or payload.model)
    if (chat_response.get("glasshive") or {}).get("requested_model"):
        response["glasshive"]["requested_model"] = chat_response["glasshive"]["requested_model"]
    return response


def _responses_sse(event_type: str, sequence_number: int, **fields: Any) -> str:
    event = {"type": event_type, "sequence_number": sequence_number, **fields}
    return (
        f"event: {event_type}\n"
        f"data: {json.dumps(event, separators=(',', ':'))}\n\n"
    )


async def _responses_stream(
    provider: ConversationProvider,
    request_record: dict[str, Any],
    responses_payload: ResponsesRequest,
    chat_payload: ChatCompletionRequest,
    request: Request,
):
    request_id = str(request_record["request_id"])
    created_at = int(time.time())
    sequence = 0
    initial_response = _responses_payload(
        request_id,
        responses_payload,
        status="in_progress",
        created_at=created_at,
    )
    if request_record.get("state") == "completed" and request_record.get("response_json"):
        initial_response["model"] = str(json.loads(request_record["response_json"]).get("model") or responses_payload.model)
    elif request_record.get("fallback_state") == "started":
        initial_run = await asyncio.to_thread(provider.store.get_run, str(request_record.get("run_id") or "")) or {}
        initial_response["model"] = (await asyncio.to_thread(provider._native_effective_model, request_record,
            initial_run, provider._saved_completion_contract(request_record) or {"model": responses_payload.model})
            or str(request_record.get("fallback_model_id") or responses_payload.model))
    if initial_response["model"] != responses_payload.model:
        initial_response["glasshive"]["requested_model"] = responses_payload.model
    yield _responses_sse("response.created", sequence, response=initial_response)
    sequence += 1
    yield _responses_sse("response.in_progress", sequence, response=initial_response)
    sequence += 1
    response_id = _responses_id(request_id)
    item_id = f"msg_{response_id.removeprefix('resp_')}"
    in_progress_item = {
        "id": item_id,
        "type": "message",
        "status": "in_progress",
        "role": "assistant",
        "content": [],
        "phase": "final_answer",
    }
    yield _responses_sse(
        "response.output_item.added",
        sequence,
        output_index=0,
        item=in_progress_item,
    )
    sequence += 1
    empty_part = {"type": "output_text", "text": "", "annotations": [], "logprobs": []}
    yield _responses_sse(
        "response.content_part.added",
        sequence,
        item_id=item_id,
        output_index=0,
        content_index=0,
        part=empty_part,
    )
    sequence += 1
    output_text = ""
    usage: dict[str, Any] | None = None
    runtime_error: dict[str, Any] | None = None
    effective_model = responses_payload.model
    async for chunk in provider.stream(request_record, chat_payload, request):
        if chunk.startswith(":"):
            yield chunk
            continue
        if not chunk.startswith("data: "):
            continue
        raw = chunk.removeprefix("data: ").strip()
        if raw == "[DONE]":
            break
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        effective_model = str(event.get("model") or effective_model)
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        if isinstance(event.get("error"), dict):
            runtime_error = event["error"]
        choices = event.get("choices") or []
        delta = choices[0].get("delta") if choices else {}
        text_delta = str((delta or {}).get("content") or "")
        if text_delta:
            output_text += text_delta
            yield _responses_sse(
                "response.output_text.delta",
                sequence,
                item_id=item_id,
                output_index=0,
                content_index=0,
                delta=text_delta,
                logprobs=[],
            )
            sequence += 1
    if runtime_error:
        error = {
            "code": str(runtime_error.get("code") or "server_error"),
            "message": _redact_text(str(runtime_error.get("message") or "GlassHive run failed")),
        }
        if error["code"] == "host_capacity":
            error.update(_public_host_capacity_fields(runtime_error))
        yield _responses_sse("error", sequence, **error, param=None)
        sequence += 1
        failed_response = _responses_payload(
            request_id,
            responses_payload,
            status="failed",
            created_at=created_at,
            error=error,
        )
        failed_response["model"] = effective_model
        if effective_model != responses_payload.model:
            failed_response["glasshive"]["requested_model"] = responses_payload.model
        yield _responses_sse("response.failed", sequence, response=failed_response)
        return
    done_part = {
        "type": "output_text",
        "text": output_text,
        "annotations": [],
        "logprobs": [],
    }
    yield _responses_sse(
        "response.output_text.done",
        sequence,
        item_id=item_id,
        output_index=0,
        content_index=0,
        text=output_text,
        logprobs=[],
    )
    sequence += 1
    yield _responses_sse(
        "response.content_part.done",
        sequence,
        item_id=item_id,
        output_index=0,
        content_index=0,
        part=done_part,
    )
    sequence += 1
    completed_item = {**in_progress_item, "status": "completed", "content": [done_part]}
    yield _responses_sse(
        "response.output_item.done",
        sequence,
        output_index=0,
        item=completed_item,
    )
    sequence += 1
    completed_response = _responses_payload(
        request_id,
        responses_payload,
        text=output_text,
        status="completed",
        usage=usage,
        created_at=created_at,
    )
    completed_response["model"] = effective_model
    if effective_model != responses_payload.model:
        completed_response["glasshive"]["requested_model"] = responses_payload.model
    yield _responses_sse("response.completed", sequence, response=completed_response)


def _redact_json_value(value: Any) -> Any:
    """Redact every string in an activity payload before it crosses the provider boundary."""
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_redact_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact_json_value(item) for key, item in value.items()}
    return value


def _is_provider_path(path: str) -> bool:
    return (
        path in {"/v1/models", "/v1/chat/completions", "/v1/responses"}
        or path.startswith(("/v1/responses/", "/v1/requests/"))
    )


def _openai_error(status_code: int, message: str, code: str, *, param: str | None = None,
                  native_admission: dict[str, str | int | bool] | None = None,
                  foreground_attention: dict[str, Any] | None = None,
                  capacity_detail: dict[str, Any] | None = None) -> JSONResponse:
    error_type = "invalid_request_error" if status_code < 500 else "server_error"
    if status_code == 401:
        error_type = "authentication_error"
    elif status_code == 403:
        error_type = "permission_error"
    elif status_code == 429:
        error_type = "rate_limit_error"
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": _redact_text(str(message or "Request failed")),
                "type": error_type,
                "param": param,
                "code": code,
                **(_public_host_capacity_fields(capacity_detail or {}) if code == "host_capacity" else {}),
                **({"native_admission": native_admission} if native_admission is not None else {}),
                **({"foregroundAttention": foreground_attention} if foreground_attention is not None else {}),
            }
        },
    )


def _http_error_code(status_code: int) -> str:
    return {
        400: "invalid_request",
        401: "invalid_api_key",
        403: "permission_denied",
        404: "not_found",
        409: "conflict",
        429: "rate_limit_exceeded",
        503: "service_unavailable",
    }.get(status_code, "server_error" if status_code >= 500 else "invalid_request")


def _admitted_response_headers(record: dict[str, Any]) -> dict[str, str]:
    """Publish only the admitted request owner's stored absolute deadline."""
    headers = {"X-GlassHive-Request-Id": str(record["request_id"])}
    raw = str(record.get("response_deadline_at") or "").strip()
    try:
        deadline = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if deadline.tzinfo is not None and deadline.utcoffset() is not None:
            headers["X-GlassHive-Response-Deadline-At"] = deadline.isoformat()
    except (TypeError, ValueError, OverflowError):
        pass
    return headers


def install_conversation_provider_routes(
    app,
    *,
    store: Store,
    service: WorkersProjectsService,
    provider_token: str,
    provider_principal_id: str = "glasshive-local",
    provider_tenant_id: str = "local",
    trust_identity_headers: bool = False,
    allow_full_access: bool = False,
    default_access: Literal["full", "workspace"] = "workspace",
) -> ConversationProvider:
    provider = ConversationProvider(store, service)
    auth_context = ProviderAuthContext(
        tenant_id=str(provider_tenant_id or "local").strip() or "local",
        principal_id=str(provider_principal_id or "glasshive-local").strip() or "glasshive-local",
        trust_identity_headers=bool(trust_identity_headers),
        allow_full_access=bool(allow_full_access),
        default_access="full" if default_access == "full" else "workspace",
    )

    @app.exception_handler(HTTPException)
    async def provider_http_exception_handler(request: Request, exc: HTTPException):
        if not _is_provider_path(request.url.path):
            return await http_exception_handler(request, exc)
        # Admission diagnostics contain source identity only, never request data or error text.
        origin = "unknown"
        frame = exc.__traceback__
        while frame is not None:
            if frame.tb_frame.f_code.co_filename == __file__:
                origin = f"{frame.tb_frame.f_code.co_name}:{frame.tb_lineno}"
            frame = frame.tb_next
        logger.warning("Provider request rejected status=%s origin=%s", exc.status_code, origin)
        if isinstance(exc.detail, dict):
            message = str(exc.detail.get("message") or "Request failed")
            code = str(exc.detail.get("code") or _http_error_code(exc.status_code))
            param = str(exc.detail.get("param") or "").strip() or None
            return _openai_error(
                exc.status_code,
                message,
                code,
                param=param,
                foreground_attention=(exc.detail.get("foregroundAttention")
                    if code == "provider_progress_stalled" else None),
                capacity_detail=exc.detail if code == "host_capacity" else None,
            )
        return _openai_error(
            exc.status_code,
            str(exc.detail),
            _http_error_code(exc.status_code),
        )

    @app.exception_handler(RequestValidationError)
    async def provider_validation_exception_handler(request: Request, exc: RequestValidationError):
        if not _is_provider_path(request.url.path):
            return await request_validation_exception_handler(request, exc)
        logger.warning("Provider request rejected status=400 origin=request_validation")
        errors = exc.errors()
        extra = next((error for error in errors if error.get("type") == "extra_forbidden"), None)
        if extra is not None:
            param = str(extra.get("loc", [""])[-1] or "")
            return _openai_error(
                400,
                f"Unsupported parameter '{param}'",
                "unsupported_parameter",
                param=param,
            )
        return _openai_error(400, "Invalid GlassHive provider request", "invalid_request")

    def require_provider_auth(request: Request) -> ProviderAuthContext:
        expected = str(provider_token or "").strip()
        if not expected:
            raise HTTPException(
                status_code=503,
                detail="GlassHive provider authentication is not configured",
            )
        auth_header = str(request.headers.get("authorization") or "")
        supplied = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(status_code=401, detail="Unauthorized GlassHive provider request")
        return auth_context

    def owner_for_request(request: Request, auth: ProviderAuthContext) -> str:
        asserted = _header(request, "x-glasshive-user-id")
        if asserted and asserted != auth.principal_id and not auth.trust_identity_headers:
            raise HTTPException(status_code=403, detail="Provider credential cannot delegate another owner")
        owner_id = asserted if asserted and auth.trust_identity_headers else auth.principal_id
        try:
            require_native_installed_owner(owner_id)
        except NativeOwnerUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except GlassHiveAuthError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return owner_id

    def hydrate_application_request(payload, request, *, tenant_id, owner_id):
        if not auth_context.trust_identity_headers:
            raise HTTPException(status_code=403, detail="Application coordinator preparation requires a trusted host")
        delegated = ProviderAuthContext(
            tenant_id=tenant_id, principal_id=owner_id, trust_identity_headers=True,
            allow_full_access=auth_context.allow_full_access, default_access=auth_context.default_access,
        )
        return _hydrate_metadata(payload, request, delegated)

    provider.hydrate_application_request = hydrate_application_request

    @app.get("/v1/models")
    def glasshive_models(request: Request, check_readiness: bool = False) -> dict[str, Any]:
        auth = require_provider_auth(request)
        return provider.models_payload(
            tenant_id=auth.tenant_id, owner_id=owner_for_request(request, auth),
            check_readiness=check_readiness,
        )

    @app.post("/v1/chat/completions")
    async def glasshive_chat_completions(payload: ChatCompletionRequest, request: Request):
        route_started = time.monotonic_ns() if native_timing_enabled() else None
        trace_identity = (
            _header(request, "x-glasshive-message-id") or getattr(payload.metadata, "message_id", ""),
            _header(request, "x-glasshive-native-invocation-id") or getattr(payload.metadata, "native_invocation_id", ""),
        ) if route_started is not None else None
        _provider_admission_event(payload, "route_enter", route_started, status="started", identity=trace_identity)
        with _provider_admission_phase(payload, "auth_hydrate_digest", identity=trace_identity):
            auth = require_provider_auth(request)
            payload = _hydrate_metadata(payload, request, auth)
            if bool(payload.metadata.native_invocation_id) != bool(payload.metadata.native_body_sha256):
                raise HTTPException(status_code=400, detail="Native invocation requires its exact body digest")
            if payload.metadata.native_invocation_id and not hmac.compare_digest(
                hashlib.sha256(await request.body()).hexdigest(), payload.metadata.native_body_sha256,
            ):
                raise HTTPException(status_code=400, detail="Native invocation body digest mismatch")
        with _provider_admission_phase(payload, "thread_dispatch_start", identity=trace_identity):
            record = await asyncio.to_thread(provider.start, payload, tenant_id=auth.tenant_id)
        if payload.stream:
            return StreamingResponse(
                provider.stream(record, payload, request),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache, no-transform",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                    **_admitted_response_headers(record),
                },
            )
        record, run = await asyncio.to_thread(provider.wait, str(record["request_id"]))
        return JSONResponse(provider.response_payload(record, run, payload),
            headers=_admitted_response_headers(record))

    @app.post("/v1/responses")
    async def glasshive_responses(payload: ResponsesRequest, request: Request):
        auth = require_provider_auth(request)
        if _optional_boolean_header(request, "x-glasshive-audio-eligible") is True:
            raise HTTPException(
                status_code=400,
                detail=(
                    "X-Viventium-Audio-Eligible is supported only by "
                    "POST /v1/chat/completions"
                ),
            )
        owner_id = owner_for_request(request, auth)
        chat_payload = _chat_request_from_responses(
            payload,
            request,
            auth,
            store,
            owner_id=owner_id,
        )
        record = await asyncio.to_thread(provider.start, chat_payload, tenant_id=auth.tenant_id)
        if payload.stream:
            return StreamingResponse(
                _responses_stream(provider, record, payload, chat_payload, request),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache, no-transform",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                    **_admitted_response_headers(record),
                },
            )
        record, run = await asyncio.to_thread(provider.wait, str(record["request_id"]))
        chat_response = provider.response_payload(record, run, chat_payload)
        return JSONResponse(_responses_from_chat(chat_response, payload),
            headers=_admitted_response_headers(record))

    @app.post("/v1/requests/by-invocation/{invocation_id}/interject")
    def glasshive_interject(invocation_id: str, payload: NativeInterjectionRequest, request: Request):
        auth = require_provider_auth(request)
        owner = owner_for_request(request, auth)
        record = store.get_provider_request(tenant_id=auth.tenant_id, owner_id=owner,
                                            native_invocation_id=invocation_id)
        if not record:
            raise HTTPException(status_code=404, detail="Native invocation not found")
        if (record["stream_id"] != payload.stream_id or record["message_id"] != payload.message_id
                or record["native_body_sha256"] != payload.body_sha256):
            raise HTTPException(status_code=409, detail="Native interjection identity conflict")
        envelope = {"version": 1, "invocation_id": invocation_id,
                    "delivery_id": payload.delivery_id, "text_sha256": payload.text_sha256}
        session = store.get_provider_session_by_id(str(record["session_id"])) or {}
        session_key = tuple(str(session.get(key) or "") for key in
                            ("tenant_id", "owner_id", "conversation_id", "agent_id", "actor_kind", "origin"))
        # Same admission/Stop locks; control reads never reconcile or start a fallback.
        with provider._session_identity_lock(session_key), provider._start_lock:
            current = store.get_provider_request(tenant_id=auth.tenant_id, owner_id=owner,
                                                native_invocation_id=invocation_id) or {}
            if (current.get("stream_id") != payload.stream_id or current.get("message_id") != payload.message_id
                    or current.get("native_body_sha256") != payload.body_sha256):
                raise HTTPException(status_code=409, detail="Native interjection identity conflict")
            session = store.get_provider_session_by_id(str(current.get("session_id") or "")) or {}
            latest = store.get_latest_provider_session_request(str(current.get("session_id") or ""),
                                                               tenant_id=auth.tenant_id, owner_id=owner) or {}
            run = store.get_run(str(current.get("run_id") or ""), tenant_id=auth.tenant_id) or {}
            worker = store.get_worker(str(run.get("worker_id") or ""),
                                      tenant_id=auth.tenant_id, owner_id=owner) or {}
            active = store.get_active_run(str(worker.get("worker_id") or "")) or {}
            if (current.get("state") != "running" or current.get("restore_hold")
                    or latest.get("request_id") != current.get("request_id")
                    or session.get("tenant_id") != auth.tenant_id or session.get("owner_id") != owner
                    or not worker or session.get("worker_id") != worker.get("worker_id")
                    or run.get("state") != "running" or active.get("run_id") != run.get("run_id")
                    or not active.get("active_attempt_id")
                    or store.is_provider_stop_tombstone_active(tenant_id=auth.tenant_id, owner_id=owner,
                        idempotency_keys=(str(current.get("base_idempotency_key") or ""),
                                          str(current.get("idempotency_key") or "")))):
                return {**envelope, "status": "not_running"}
            # Automatic input needs the admitted output's real framing owner.
            # Audio generations and native terminal graph items have distinct
            # contracts; speech permission is not a native input capability.
            contract = provider._saved_completion_contract(current) or {}
            runtime_worker = service._runtime_worker_for_run(worker, run)
            run_id, attempt_id = str(active["run_id"]), str(active["active_attempt_id"])
            probe = getattr(service.runtime, "supports_native_control", None)
            framed = bool(normalized_messaging_delivery_control(contract.get("delivery_control")))
            graph = normalized_graph_transfer_control(contract.get("graph_control"))
            state_reader = getattr(service.runtime, "native_control_state", None)
            if (not framed and contract.get("delivery_control") is None and graph
                    and callable(probe) and callable(state_reader)
                    and probe(runtime_worker, "interject_graph_output", run_id=run_id, attempt_id=attempt_id)):
                try:
                    native_state = state_reader(runtime_worker, run_id=run_id, attempt_id=attempt_id)
                except (RuntimeError, ValueError, OSError):
                    native_state = {}
                framed = bool(isinstance(native_state, dict)
                    and native_state.get("run_id") == run_id and native_state.get("attempt_id") == attempt_id
                    and normalized_graph_transfer_control(native_state.get("interject_graph_control")) == graph)
            if not framed:
                return {**envelope, "status": "unsupported"}
            if (not callable(getattr(service.runtime, "native_control", None))
                    or (callable(probe) and not probe(runtime_worker, "interject", run_id=run_id, attempt_id=attempt_id))):
                return {**envelope, "status": "unsupported"}
            identity = ["native-interjection-v1", auth.tenant_id, owner, invocation_id,
                        payload.body_sha256, payload.delivery_id]
            control_id = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
            fingerprint = hashlib.sha256(json.dumps({**payload.model_dump(), "invocation_id": invocation_id},
                                        separators=(",", ":"), sort_keys=True).encode()).hexdigest()
            try:
                result = service.native_worker_control(str(worker["worker_id"]), run_id=run_id,
                    attempt_id=attempt_id, action="interject", payload={"text": payload.text,
                        "message_id": control_id, "request_fingerprint": fingerprint})
            except ValueError as exc:
                now = store.get_active_run(str(worker["worker_id"])) or {}
                if (now.get("state") != "running" or now.get("run_id") != run_id
                        or now.get("active_attempt_id") != attempt_id):
                    return {**envelope, "status": "not_running"}
                raise HTTPException(status_code=409, detail="Native interjection refused") from exc
            if (not isinstance(result, dict) or result.get("status") not in {"queued", "pending"}
                    or result.get("message_id", control_id) != control_id):
                raise HTTPException(status_code=409, detail="Native interjection was not acknowledged")
            return {**envelope, "status": result["status"], "run_id": run_id,
                    "attempt_id": attempt_id, "message_id": control_id}

    def saved_native_result(record: dict, *, include_tool_evidence: bool = False) -> dict[str, Any]:
        # Strictly observational: _sync/activity polling can start an armed fallback.
        try:
            decision = json.loads(record.get("replay_decision_json") or "{}")
            if not isinstance(decision, dict):
                decision = {}
        except (ValueError, TypeError):
            decision = {}
        session = store.get_provider_session_by_id(str(record["session_id"])) or {}
        result = {
            "object": "glasshive.request.result", "version": 1,
            "state": record["state"], "invocation_id": record["native_invocation_id"],
            "request_id": record["request_id"], "run_id": record.get("run_id") or "",
            "session_id": record["session_id"], "agent_id": session.get("agent_id") or "",
            "conversation_id": session.get("conversation_id") or "",
            "idempotency_key": record["idempotency_key"],
            "stream_id": record["stream_id"], "message_id": record["message_id"],
            "body_sha256": record["native_body_sha256"],
            "authority_sha256": decision.get("request_authority_sha256") or "",
        }
        if (decision.get("main_context_protocol") == "main_context_v1"
                and session.get("tenant_id") == record.get("tenant_id")
                and session.get("owner_id") == record.get("owner_id")):
            try:
                model = provider._model(str(session.get("model_id") or ""),
                    tenant_id=str(record["tenant_id"]), owner_id=str(record["owner_id"]))
                history_budget = _native_history_budget_receipt(model,
                    provider._session_manifest(session))
                if history_budget:
                    result["native_history_budget_v1"] = history_budget
            except (HTTPException, TypeError, ValueError):
                pass
        if record["state"] in {"failed", "cancelled"} and record.get("run_id"):
            run = store.get_run(str(record["run_id"])) or {}
            failure_class = str(run.get("failure_class") or "")
            if failure_class in _PUBLIC_FAILURE_CODES:
                result["failure_class"] = failure_class
            result["foreground_attention_control"] = provider.foreground_attention_control(record)
        if record["state"] == "completed":
            try:
                response = json.loads(record.get("response_json") or "")
                valid = (response["id"] == record["request_id"]
                         and response["object"] == "chat.completion"
                         and len(response["choices"]) == 1
                         and response["choices"][0]["finish_reason"] in {"stop", "tool_calls"})
            except (ValueError, TypeError, KeyError, IndexError):
                valid = False
            if valid and result["authority_sha256"]:
                result["response"] = response
            else:
                result["state"] = "unsupported"
        if include_tool_evidence:
            result["graph_tool_evidence"] = provider.graph_tool_evidence(record)
        return result

    @app.get("/v1/requests/by-invocation/{invocation_id}/result")
    def glasshive_saved_result(
        invocation_id: str, request: Request, stream_id: str, message_id: str, body_sha256: str,
        include_tool_evidence: bool = False,
    ) -> dict[str, Any]:
        auth = require_provider_auth(request)
        record = store.get_provider_request(
            tenant_id=auth.tenant_id, owner_id=owner_for_request(request, auth),
            native_invocation_id=invocation_id,
        )
        if not record:
            raise HTTPException(status_code=404, detail="Native invocation not found")
        if (record["stream_id"] != stream_id or record["message_id"] != message_id
                or record["native_body_sha256"] != body_sha256):
            raise HTTPException(status_code=409, detail="Native result identity conflict")
        return saved_native_result(record, include_tool_evidence=include_tool_evidence)

    @app.get("/v1/requests/{request_id}/activity")
    async def glasshive_activity(request_id: str, request: Request):
        auth = require_provider_auth(request)
        provider.assert_request_owner(request_id, owner_for_request(request, auth))
        raw_after = str(request.headers.get("last-event-id") or "0").strip()
        try:
            after = max(0, int(raw_after))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Last-Event-ID must be a monotonic integer") from exc
        if "text/event-stream" not in str(request.headers.get("accept") or ""):
            return await asyncio.to_thread(
                provider.activity_payload,
                request_id,
                after_sequence=after,
            )

        async def event_stream():
            cursor = after
            last_heartbeat = time.monotonic()
            while True:
                if await request.is_disconnected():
                    return
                payload = await asyncio.to_thread(
                    provider.activity_payload,
                    request_id,
                    after_sequence=cursor,
                )
                for event in payload["data"]:
                    cursor = int(event["id"])
                    yield f"id: {cursor}\nevent: {event['event']}\ndata: {json.dumps(event, separators=(',', ':'))}\n\n"
                record = store.get_provider_request(request_id)
                if record and record["state"] in TERMINAL_REQUEST_STATES and not payload["data"]:
                    return
                if time.monotonic() - last_heartbeat >= 15:
                    yield ": heartbeat\n\n"
                    last_heartbeat = time.monotonic()
                await asyncio.sleep(0.1)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )


    def native_input_record(idempotency_key, request):
        auth = require_provider_auth(request)
        owner = owner_for_request(request, auth)
        # The host sends its base key; delivery versioning is owned by this provider.
        keys = [idempotency_key, _versioned_idempotency_key(idempotency_key, audio_eligible=False),
                _versioned_idempotency_key(idempotency_key, audio_eligible=True)]
        records = {item["request_id"]: item for key in dict.fromkeys(keys)
                   for item in store.list_provider_requests_by_idempotency_family(
                       tenant_id=auth.tenant_id, owner_id=owner, base_idempotency_key=key)}
        active = [item for item in records.values() if item["state"] not in TERMINAL_REQUEST_STATES]
        candidates = active or list(records.values())
        if not candidates:
            raise HTTPException(404, "Native invocation not found")
        if len(candidates) != 1:
            raise HTTPException(409, "Native invocation is ambiguous")
        return candidates[0]

    @app.get("/v1/requests/by-idempotency/{idempotency_key}/result")
    def glasshive_saved_result_by_idempotency(
        idempotency_key: str, request: Request, stream_id: str, message_id: str,
        conversation_id: str, agent_id: str, include_tool_evidence: bool = False,
    ) -> dict[str, Any]:
        record = native_input_record(idempotency_key, request)
        session = store.get_provider_session_by_id(str(record["session_id"])) or {}
        if (not all((stream_id, message_id, conversation_id, agent_id))
                or record["stream_id"] != stream_id or record["message_id"] != message_id
                or session.get("conversation_id") != conversation_id
                or session.get("agent_id") != agent_id
                or not record.get("native_invocation_id") or not record.get("native_body_sha256")):
            raise HTTPException(status_code=409, detail="Native result identity conflict")
        if bool(record.get("restore_hold")) or store.is_provider_stop_tombstone_active(
            tenant_id=record["tenant_id"], owner_id=record["owner_id"],
            idempotency_keys=(idempotency_key, record["idempotency_key"],
                _versioned_idempotency_key(idempotency_key, audio_eligible=False),
                _versioned_idempotency_key(idempotency_key, audio_eligible=True)),
        ):
            raise HTTPException(status_code=409, detail="Native result recovery is held or stopped")
        return saved_native_result(record, include_tool_evidence=include_tool_evidence)

    @app.get("/v1/requests/by-idempotency/{idempotency_key}/native-input")
    def glasshive_native_input(idempotency_key: str, request: Request):
        return native_input_state(provider, native_input_record(idempotency_key, request))

    @app.post("/v1/requests/by-idempotency/{idempotency_key}/native-input")
    def glasshive_submit_native_input(idempotency_key: str, payload: NativeInputResponse, request: Request):
        return submit_native_input(provider, native_input_record(idempotency_key, request), payload.model_dump())

    @app.post("/v1/requests/{request_id}/cancel")
    def glasshive_cancel(request_id: str, request: Request) -> dict[str, Any]:
        auth = require_provider_auth(request)
        provider.assert_request_owner(request_id, owner_for_request(request, auth))
        foreground_invocation = _header(request, "x-glasshive-foreground-attention")
        with provider._start_lock:
            if not foreground_invocation:
                record = provider.cancel(request_id)
                return {"id": request_id, "object": "glasshive.request", "state": record["state"]}
            current = store.get_provider_request(request_id) or {}
            run = store.get_run(str(current.get("run_id") or "")) or {}
            if not run.get("worker_id"):
                raise HTTPException(409, "Exact foreground attention is unavailable")
            # Admission owns request identity; the existing cross-process lifecycle
            # guard also excludes operator resume and native launch before this effect.
            guard = service._acquire_worker_lifecycle_guard(str(run["worker_id"]), timeout_s=1.0)
            try:
                current = store.get_provider_request(request_id) or {}
                control = provider.foreground_attention_control(current)
                if (current.get("native_invocation_id") != foreground_invocation
                        or not (control["can_cancel"] or (
                            current.get("state") == "cancelled" and control["capacity_released"]))):
                    raise HTTPException(409, "Exact foreground attention is no longer cancellable")
                record = provider.cancel(request_id)
                return {"id": request_id, "object": "glasshive.request", "state": record["state"],
                    "capacityReleased": provider._family_capacity_released([record])}
            finally:
                guard.release()

    @app.post("/v1/requests/by-idempotency/{idempotency_key}/cancel")
    def glasshive_cancel_by_idempotency(
        idempotency_key: str,
        request: Request,
    ) -> dict[str, Any]:
        auth = require_provider_auth(request)
        record = provider.cancel_by_idempotency(
            idempotency_key,
            owner_for_request(request, auth),
            tenant_id=auth.tenant_id,
        )
        return {
            "id": str(record["request_id"]),
            "object": "glasshive.request",
            "state": record["state"],
            "capacityReleased": bool(record.get("capacity_released")),
            # Deadline evidence for a waiting successor, owned here rather than guessed by callers.
            "responseTimeoutS": provider.effective_response_timeout_seconds(),
        }

    return provider
