from __future__ import annotations

from .secret_redaction import CREDENTIAL_REDACTIONS, RedactionRule

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from .usage_accounting import safe_upstream_request_id

USER_RESUMABLE_FAILURE_CLASSES = frozenset(
    {
        "provider_auth_missing",
        "provider_connected_account_reconnect_required",
        "provider_unauthorized",
        "provider_context_limit_exceeded",
        "native_input_expired",
        "native_input_unanswered",
        "native_input_declined",
        "native_input_cancelled",
    }
)

def is_user_resumable_failure(
    *,
    failure_class: object,
    retryable: object,
    runtime_invoked_at: object = ...,
    started_at: object = ...,
) -> bool:
    """Return whether an explicit user Retry may continue the durable workspace.

    Authentication repair is not an automatic retry condition: it needs a real
    reconnect first.  It is nevertheless explicitly resumable once the user has
    repaired that external prerequisite, so Active Work must not strand the
    existing workspace behind a Dismiss-only terminal card.
    """

    normalized_class = str(failure_class or "").strip().lower()
    # Earlier retry exhaustion cleared retryability. Recover only when the
    # canonical run explicitly records no provider invocation or actual start;
    # absent metadata is unknown, and post-start failures keep their own policy.
    pre_execution_processor_failure = (
        normalized_class == "service_processor_unexpected"
        and runtime_invoked_at is None
        and started_at is None
    )
    return (
        bool(retryable)
        or normalized_class in USER_RESUMABLE_FAILURE_CLASSES
        or pre_execution_processor_failure
    )

@dataclass(frozen=True)
class FailureClassification:
    failure_class: str
    retryable: bool
    user_message: str
    recommended_recovery: str
    diagnostic_summary: str
    personal_account_reconnect: bool = False
    structured: bool = False
    retry_after_s: float | None = None
    provider_event_source: str = ""
    upstream_request_id: str = ""
    failure_status_source: str = "unavailable"
    failure_status_code: int | None = None
    # The provider's own reset time for the limit that stopped the run (ISO, UTC), when its typed
    # failure states one; "" otherwise. It closes the route until then, and is not stored on the run.
    retry_at: str = ""

    def as_store_fields(self) -> dict[str, Any]:
        return {
            "failure_class": self.failure_class,
            "failure_retryable": 1 if self.retryable else 0,
            "failure_structured": 1 if self.structured else 0,
            "failure_user_message": self.user_message,
            "failure_recommended_recovery": self.recommended_recovery,
            "failure_diagnostic_summary": self.diagnostic_summary,
            "upstream_request_id": safe_upstream_request_id(self.upstream_request_id),
            "failure_status_source": self.failure_status_source if isinstance(self.failure_status_source, str) and self.failure_status_source in {
                "http_response", "harness_reported", "adapter_synthesized", "unavailable"} else "unavailable",
            "failure_status_code": self.failure_status_code if type(self.failure_status_code) is int and 100 <= self.failure_status_code <= 599 else None,
        }


def has_structured_failure_evidence(*texts: str) -> bool:
    return any(_collect_structured_failure_evidence(text or "") for text in texts)


def compact_provider_failure_diagnostic(
    *,
    stdout: str,
    stderr: str,
    classification: FailureClassification,
    exit_code: int | None,
) -> str:
    """Return a content-free provider fingerprint for durable operator evidence."""
    stdout, stderr = _latest_native_attempt(stdout, stderr)
    failure_class = str(classification.failure_class or "unknown").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{1,64}", failure_class):
        failure_class = "unknown"

    # Match classifier source precedence: final stdout evidence is authoritative;
    # stderr can contain an earlier invocation without a native attempt marker.
    records = _structured_failure_records(stdout or "") or _structured_failure_records(stderr or "")
    statuses = [
        status
        for record in records
        for key in ("error_status", "api_error_status")
        for status in [_safe_http_status(record.get(key))]
        if status is not None
    ]
    status = statuses[-1] if statuses else None
    failure_text = " ".join(
        text.casefold()
        for record in records
        for text in _failure_record_text(record)
    )
    provider_error = next(
        (
            normalized
            for record in reversed(records)
            for normalized in [_provider_record_error(record)]
            if normalized
        ),
        None,
    )
    if failure_class != "provider_auth_missing":
        provider_error = None

    reason: str | None = None
    operation: str | None = None
    if failure_class == "provider_auth_missing" and records:
        if (
            status == 403
            and "explicit deny" in failure_text
            and "identity-based policy" in failure_text
        ):
            reason = "identity_policy_explicit_deny"
            if "bedrock:invokemodelwithresponsestream" in failure_text:
                operation = "bedrock_invoke_stream"
        elif "not logged in" in failure_text or "please run /login" in failure_text:
            reason = "cli_login_missing"
        elif "invalid api key" in failure_text:
            reason = "invalid_api_key"
        elif (
            "credential" in failure_text or "token" in failure_text
        ) and "expired" in failure_text:
            reason = "credentials_expired"
        else:
            reason = "provider_auth_rejected"

    parts = [f"class={failure_class}"]
    if reason:
        parts.append(f"reason={reason}")
    if status is not None:
        parts.append(f"status={status}")
    if operation:
        parts.append(f"operation={operation}")
    if provider_error:
        parts.append(f"provider_error={provider_error}")
    safe_exit_code = _safe_exit_code(exit_code)
    if safe_exit_code is not None:
        parts.append(f"exit_code={safe_exit_code}")
    summary = "; ".join(parts)
    if len(summary) <= 256:
        return summary
    fallback = [f"class={failure_class}"]
    if status is not None:
        fallback.append(f"status={status}")
    if safe_exit_code is not None:
        fallback.append(f"exit_code={safe_exit_code}")
    return "; ".join(fallback)[:256]


def _structured_failure_records(text: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        raw = line.strip()
        if not raw or not raw.startswith("{"):
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        # Claude stream-json may contain arbitrary top-level tool output as well
        # as nested transcript/source content. Only known provider event shapes
        # with a provider status are eligible for a durable fingerprint.
        if isinstance(item, dict) and _is_provider_failure_record(item):
            records.append(item)
    return records


def _is_provider_failure_record(record: dict[str, Any]) -> bool:
    event_type = str(record.get("type") or "").strip().lower()
    has_status = any(
        _safe_http_status(record.get(key)) is not None
        for key in ("error_status", "api_error_status")
    )
    if not has_status:
        return False
    if event_type == "result":
        return record.get("is_error") is True
    return event_type == "system" and str(record.get("subtype") or "").lower() == "api_retry"


def _safe_http_status(value: Any) -> int | None:
    if type(value) is not int and not (isinstance(value, str) and re.fullmatch(r"[1-5][0-9]{2}", value)):
        return None
    try:
        status = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return status if 100 <= status <= 599 else None


def _safe_exit_code(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        exit_code = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return exit_code if -999 <= exit_code <= 999 else None


_SAFE_PROVIDER_ERRORS = frozenset(
    {
        "authentication_failed",
        "invalid_api_key",
        "not_logged_in",
        "token_expired",
    }
)


def _safe_provider_error(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace("-", " ").replace(" ", "_")
    return normalized if normalized in _SAFE_PROVIDER_ERRORS else None


def _provider_record_error(record: dict[str, Any]) -> str | None:
    for key in ("error", "error_code"):
        value = record.get(key)
        direct = _safe_provider_error(value)
        if direct:
            return direct
        if isinstance(value, dict):
            for child_key in ("type", "code"):
                direct = _safe_provider_error(value.get(child_key))
                if direct:
                    return direct
    return None


def _failure_record_text(value: Any, *, key: str = "") -> list[str]:
    results: list[str] = []
    if isinstance(value, dict):
        for child_key in ("detail", "error", "error_code", "message", "result"):
            child = value.get(child_key)
            if isinstance(child, str):
                results.append(child)
            elif isinstance(child, dict):
                for direct_key in ("type", "code", "message", "detail"):
                    direct_value = child.get(direct_key)
                    if isinstance(direct_value, str):
                        results.append(direct_value)
    return results


# Typed stops recorded by the Grok runner when a native request ends the turn.
# The user text is fixed here; runner or provider prose never becomes the message.
GROK_NATIVE_INPUT_STOPS = {
    "native_mcp_unavailable": "The configured tool connection was not ready before the model turn.",
    "native_input_unanswered": "Grok ended before an owner response was recorded.",
    "native_input_expired": "Grok stopped because its request for your response expired without an answer.",
    "native_input_declined": "Grok stopped after you declined its request.",
    "native_input_cancelled": "Grok stopped because you cancelled its request.",
    "native_turn_cancelled": "Grok stopped because its turn was cancelled.",
}


def _grok_native_input_stop(stdout: str) -> str | None:
    terminal: dict[str, Any] | None = None
    for line in str(stdout or "").splitlines():
        raw = line.strip()
        if not raw.startswith("{"):
            continue
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(decoded, dict) and decoded.get("type") in ("grok.error", "grok.result"):
            terminal = decoded
    if terminal and terminal.get("type") == "grok.error" and terminal.get("failure_class") in GROK_NATIVE_INPUT_STOPS:
        return str(terminal["failure_class"])
    return None


def classify_cli_failure(
    *,
    stdout: str,
    stderr: str,
    runtime_name: str,
    exit_code: int | None = None,
) -> FailureClassification:
    """Classify CLI failure evidence without inspecting the user's task text."""
    stdout, stderr = _latest_native_attempt(stdout, stderr)
    evidence = _collect_structured_failure_evidence(stdout)
    if not evidence:
        evidence = _collect_structured_failure_evidence(stderr)
    if not evidence and not stdout.strip():
        evidence = _collect_prefixed_cli_stderr_failure_evidence(stderr)
    diagnostic_source = "\n".join(evidence) if evidence else stderr or stdout
    diagnostic_summary = _redact_failure_text(diagnostic_source.strip(), max_chars=1200)
    lowered = diagnostic_summary.lower()
    structured_authentication_failed = _has_structured_authentication_failed(
        stdout,
        stderr,
    )
    native_stop = _grok_native_input_stop(stdout) if runtime_name == "grok-build" else None
    if native_stop is not None:
        return FailureClassification(
            failure_class=native_stop,
            retryable=False,
            user_message=GROK_NATIVE_INPUT_STOPS[native_stop],
            recommended_recovery=(
                "Check the configured tool connection and retry this work; its files are kept."
                if native_stop == "native_mcp_unavailable" else
                "Send a new instruction to continue in this workspace; its files are kept."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="provider_native",
        )

    if _has_provider_egress_payload_limit(stderr):
        return FailureClassification(
            failure_class="provider_context_limit_exceeded",
            retryable=False,
            user_message=(
                "The worker's model request exceeded the provider context capacity before it "
                "could finish."
            ),
            recommended_recovery=(
                "Resume the same durable workspace with a focused continuation instruction; "
                "xPerfect preserved its files and completed work."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="provider_native",
        )

    if _terminal_native_context_limit(stdout, stderr) is not None:
        return FailureClassification(
            failure_class="provider_context_limit_exceeded",
            retryable=False,
            user_message=(
                "The worker's model request exceeded the provider context capacity before it "
                "could finish."
            ),
            recommended_recovery=(
                "Resume the same durable workspace with a focused continuation instruction; "
                "xPerfect preserved its files and completed work."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="provider_native",
        )
    # The final native result owns recovery when a fallback attempt follows an
    # earlier provider failure. Preserve Core's exact transport contract before
    # applying generic HTTP/provider classification.
    terminal_result = _terminal_native_provider_error(stdout, stderr)
    terminal_diagnostic = diagnostic_summary
    if terminal_result is not None:
        terminal_diagnostic = "; ".join(
            f"{key}: {terminal_result.get(key)}"
            for key in (
                "type",
                "subtype",
                "terminal_reason",
                "api_error_status",
                "error_status",
                "error",
                "code",
                "error_code",
            )
            if terminal_result.get(key) not in (None, "")
        )
    core_proxy_failure = _classify_core_provider_proxy_failure(
        terminal_result,
        diagnostic_summary=terminal_diagnostic,
    )
    if core_proxy_failure is not None:
        return core_proxy_failure
    if terminal_result is not None:
        return _classify_terminal_native_provider_error(
            terminal_result, diagnostic_summary=terminal_diagnostic,
            reset_at=_terminal_provider_reset_at(terminal_result, stdout, stderr),
        )
    if _structured_provider_auth_projection_unavailable(stdout, stderr):
        return FailureClassification(
            failure_class="provider_auth_projection_unavailable",
            retryable=True,
            user_message=(
                "The model account authorization is temporarily unavailable for this mission."
            ),
            recommended_recovery=(
                "xPerfect will retry automatically when the account authorization is available again."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="core_provider_proxy",
        )
    provider_statuses, provider_codes = _structured_provider_signals(stdout, stderr)
    structured_capacity = _structured_provider_capacity_class(stdout, stderr)
    if structured_capacity == "provider_quota_exhausted":
        return FailureClassification(
            failure_class="provider_quota_exhausted",
            retryable=True,
            user_message=(
                "The selected model provider quota was exhausted before the worker could finish."
            ),
            recommended_recovery=(
                "Continue the same untouched mission on the explicitly configured fallback worker, "
                "or restore provider quota; xPerfect preserved its files and completed work."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="provider_native",
        )
    if structured_capacity == "provider_rate_limited":
        return FailureClassification(
            failure_class="provider_rate_limited",
            retryable=True,
            user_message=(
                "The selected model provider rejected the worker turn because its usage quota or "
                "rate limit was reached."
            ),
            recommended_recovery=(
                "Retry after the provider-reported reset, restore provider quota, or authenticate an "
                "account with available quota; then use workspace_continue to resume the same workspace."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            retry_after_s=extract_structured_retry_after_seconds(stdout, stderr),
            provider_event_source="provider_native",
        )
    if _structured_provider_auth_failure(stdout, stderr):
        return FailureClassification(
            failure_class="provider_auth_missing",
            retryable=False,
            user_message="The worker could not use the configured model provider credentials.",
            recommended_recovery=(
                "Fix the provider key, route configuration, or CLI login projected into this "
                "worker, then use workspace_continue to resume the same workspace."
            ),
            diagnostic_summary=diagnostic_summary,
            personal_account_reconnect=structured_authentication_failed,
            structured=True,
            provider_event_source="provider_native",
        )
    if provider_codes & _STRUCTURED_PROVIDER_MODEL_CODES:
        return _model_access_failure(diagnostic_summary)
    if 403 in provider_statuses:
        return _provider_access_denied_failure(diagnostic_summary)
    if "content_filter" in lowered or "content filter" in lowered:
        return FailureClassification(
            failure_class="provider_content_filter",
            retryable=False,
            user_message=(
                "The worker was stopped by the model provider's safety filter before it could finish."
            ),
            recommended_recovery=(
                "Ask xPerfect to continue with a safer, narrower plan that preserves the original "
                "success criteria, or adjust the request if the filter was expected."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=bool(evidence),
        )
    if (
        400 in provider_statuses
        or bool(provider_codes & _STRUCTURED_PROVIDER_REQUEST_CODES)
        or "request rejected" in lowered
        or "invalid_request_error" in lowered
        or "invalid request" in lowered
        or (_has_contextual_status_code(lowered, ("400",)) and "bad request" in lowered)
    ):
        return FailureClassification(
            failure_class="provider_request_rejected",
            retryable=False,
            user_message=(
                "The model provider rejected the worker request before it could finish."
            ),
            recommended_recovery=(
                "Inspect the provider diagnostic and continue the same workspace only after correcting "
                "the provider route, request shape, or unsupported option that caused the rejection."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=400 in provider_statuses or bool(provider_codes & _STRUCTURED_PROVIDER_REQUEST_CODES),
            provider_event_source="provider_native" if provider_statuses or provider_codes else "",
        )
    if structured_capacity == "provider_response_failed":
        return FailureClassification(
            failure_class="provider_response_failed",
            retryable=True,
            user_message=(
                "The model provider was temporarily unavailable or overloaded before the worker could finish."
            ),
            recommended_recovery=(
                "Use workspace_continue to resume from the same workspace after a short wait, preserving "
                "the original task and any files already produced."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="provider_native",
        )
    if structured_authentication_failed:
        return FailureClassification(
            failure_class="provider_auth_missing",
            retryable=False,
            user_message="The worker could not use the configured model provider credentials.",
            recommended_recovery=(
                "Fix the provider key, route configuration, or CLI login projected into this worker, "
                "then use workspace_continue to resume the same workspace."
            ),
            diagnostic_summary=diagnostic_summary,
            personal_account_reconnect=structured_authentication_failed,
        )
    if "response.failed" in lowered or "turn.failed" in lowered:
        stated = provider_stated_reason(stdout, stderr)
        return FailureClassification(
            failure_class="provider_response_failed",
            retryable=True,
            # The provider said why: quote it rather than guess what it means.
            user_message=(
                f"The model provider stopped the worker turn and said: \u201c{stated}\u201d"
                if stated
                else "The model provider ended the worker turn unexpectedly before the task finished."
            ),
            recommended_recovery=(
                "Use workspace_continue to resume from the same workspace and ask the worker to continue "
                "from the current files and notes."
            ),
            diagnostic_summary=diagnostic_summary,
        )
    if _looks_like_sandbox_lifecycle_failure(lowered):
        return FailureClassification(
            failure_class="runtime_sandbox_unavailable",
            retryable=True,
            user_message=(
                "xPerfect could not prepare the selected worker sandbox/workstation before the run started."
            ),
            recommended_recovery=(
                "Use workspace_continue after the sandbox service recovers, or choose another available "
                "execution mode that still gives the worker its native capabilities."
            ),
            diagnostic_summary=diagnostic_summary,
        )
    if _looks_like_runtime_dependency_or_version_failure(lowered):
        return FailureClassification(
            failure_class="runtime_dependency_missing",
            retryable=False,
            user_message=(
                "xPerfect could not complete the run because the selected worker runtime has a "
                "missing, incompatible, or too-old local prerequisite."
            ),
            recommended_recovery=(
                "Use a configured managed dependency, choose another available worker profile, or "
                "use sandbox/workstation execution when that still satisfies the user's request. "
                "Ask the operator to change the host service runtime only when no configured "
                "recovery path is available."
            ),
            diagnostic_summary=diagnostic_summary,
        )
    if exit_code in {143, -15} or "sigterm" in lowered or "terminated" in lowered:
        return FailureClassification(
            failure_class="runtime_terminated",
            retryable=False,
            user_message=(
                "The worker process was terminated before it could finish and report a result."
            ),
            recommended_recovery=(
                "Inspect the existing partial workspace state. Use "
                "workspace_continue only if the work should resume from that state."
            ),
            diagnostic_summary=diagnostic_summary,
        )
    if (
        "stdin is closed" in lowered
        or "write_stdin failed" in lowered
        or "rerun exec_command with tty=true" in lowered
    ):
        return FailureClassification(
            failure_class="runtime_io_failed",
            retryable=True,
            user_message=(
                "The worker made progress, but its command session closed before xPerfect could "
                "capture the final turn cleanly."
            ),
            recommended_recovery=(
                "Use workspace_continue to resume from the same workspace and ask the worker to "
                "verify or finish from the current files."
            ),
            diagnostic_summary=diagnostic_summary,
        )

    suffix = f" exited with code {exit_code}" if exit_code is not None else " failed"
    return FailureClassification(
        failure_class="unknown",
        retryable=False,
        user_message=f"The {runtime_name}{suffix}, but xPerfect could not classify the provider failure safely.",
        recommended_recovery=(
            "Inspect existing run details, then use workspace_continue only if the partial "
            "workspace state is worth preserving."
        ),
        diagnostic_summary=diagnostic_summary,
    )


def classify_runtime_error(
    exc: BaseException,
    *,
    runtime_name: str,
) -> FailureClassification:
    """Classify runtime/control-plane failures without inspecting the user's task text."""
    from .worker_egress import WorkerEgressUnavailable
    if isinstance(exc, WorkerEgressUnavailable):
        return FailureClassification(
            failure_class="worker_network_policy_unavailable", retryable=False,
            user_message="The worker network proof is missing, stale or changed. Ask the operator to refresh it, then continue.",
            recommended_recovery="Ask the operator to refresh the worker network proof, then continue.",
            diagnostic_summary="Worker network proof is unavailable.", structured=True)
    embedded = getattr(exc, "failure_classification", None)
    if isinstance(embedded, FailureClassification):
        return embedded
    message = _redact_failure_text(str(exc or "").strip(), max_chars=1200)
    lowered = message.lower()
    runtime_label = str(getattr(exc, "runtime_name", "") or runtime_name or "worker").strip()
    profile = str(getattr(exc, "profile", "") or "").strip()
    binary = str(getattr(exc, "binary", "") or "").strip()
    dependency_label = str(getattr(exc, "dependency_label", "") or "").strip()
    binary_label = dependency_label or binary.replace("\\", "/").rstrip("/").split("/")[-1] or binary
    required_version = str(getattr(exc, "required_version", "") or "").strip()
    actual_version = str(getattr(exc, "actual_version", "") or "").strip()
    recovery_hint = str(getattr(exc, "recovery_hint", "") or "").strip()

    structured_failure_class = str(getattr(exc, "failure_class", "") or "")
    if structured_failure_class in {"native_route_contract_mismatch", "native_turn_incomplete"}:
        return FailureClassification(
            failure_class=structured_failure_class,
            retryable=False,
            user_message=(
                "The selected native runtime did not match its configured launch contract."
                if structured_failure_class == "native_route_contract_mismatch" else
                "The native process ended without a completed turn and an agent response."
            ),
            recommended_recovery=(
                "Review the configured runtime route and retained run evidence before retrying."
            ),
            diagnostic_summary=message,
            structured=True,
        )
    if structured_failure_class == "host_capacity":
        capacity_class = str(getattr(exc, "capacity_class", "host") or "host")
        return FailureClassification(
            failure_class="host_capacity",
            retryable=True,
            user_message="The worker is waiting for host capacity and will retry.",
            recommended_recovery=(
                "No action is required. xPerfect will continue through the durable capacity queue; "
                "the exact work can also be stopped explicitly."
            ),
            diagnostic_summary=f"host capacity class={capacity_class}: {message}",
            structured=True,
        )
    if structured_failure_class == "provider_rate_limited":
        return FailureClassification(
            failure_class="provider_rate_limited",
            retryable=True,
            user_message=(
                "The model or research provider rate-limited the worker before it could finish."
            ),
            recommended_recovery=(
                "No action is required while xPerfect honors the provider retry window and retries "
                "the same workspace without changing the configured model or effort."
            ),
            diagnostic_summary=message,
            structured=True,
            retry_after_s=float(getattr(exc, "retry_after_s", 0) or 0) or None,
        )
    if structured_failure_class == "provider_quota_exhausted":
        return FailureClassification(
            failure_class="provider_quota_exhausted",
            retryable=True,
            user_message=(
                "The selected model provider quota was exhausted before the worker could finish."
            ),
            recommended_recovery=(
                "xPerfect will continue the same untouched mission with its configured fallback "
                "worker when one is available."
            ),
            diagnostic_summary=message,
            structured=True,
        )
    if structured_failure_class == "provider_auth_missing":
        return FailureClassification(
            failure_class="provider_auth_missing",
            retryable=False,
            user_message="The worker could not use the configured model provider credentials.",
            recommended_recovery=(
                recovery_hint
                or "Fix the provider key, route, or CLI login projected into this worker, then use "
                "workspace_continue to resume the same workspace."
            ),
            diagnostic_summary=message,
            structured=True,
        )
    if not structured_failure_class:
        embedded_capacity = _structured_provider_capacity_class(message)
        if embedded_capacity == "provider_quota_exhausted":
            return FailureClassification(
                failure_class="provider_quota_exhausted",
                retryable=True,
                user_message=(
                    "The selected model provider quota was exhausted before the worker could finish."
                ),
                recommended_recovery=(
                    "Continue the same untouched mission on the explicitly configured fallback "
                    "worker, or restore provider quota; xPerfect preserved its files and completed work."
                ),
                diagnostic_summary=message,
                structured=True,
                provider_event_source="provider_native",
            )
        if embedded_capacity == "provider_rate_limited":
            return FailureClassification(
                failure_class="provider_rate_limited",
                retryable=True,
                user_message=(
                    "The model or research provider rate-limited the worker before it could finish."
                ),
                recommended_recovery=(
                    "Retry the same durable workspace after the provider window resets."
                ),
                diagnostic_summary=message,
                structured=True,
                provider_event_source="provider_native",
            )
    structured_provider_failures = {
        "provider_unavailable": (
            True,
            "The configured model provider is temporarily unavailable.",
            "Continue the same workspace after the provider recovers.",
        ),
        "provider_auth_projection_unavailable": (
            True,
            "The model account authorization is temporarily unavailable for this mission.",
            "Retry the same durable workspace after Core can read the existing authorization.",
        ),
        "provider_connected_account_reconnect_required": (
            False,
            "The connected model account must be reconnected before this mission can continue.",
            "Reconnect the same model account, then resume this durable workspace.",
        ),
        "provider_unauthorized": (
            False,
            "The model provider rejected the configured credentials.",
            "Repair the configured credentials, then resume this durable workspace.",
        ),
        "provider_upstream_unavailable": (
            True,
            "The connected model provider is temporarily unavailable.",
            "Retry the same durable workspace after the provider recovers.",
        ),
        "provider_response_failed": (
            True,
            "The model provider ended the worker continuation unexpectedly before it could finish.",
            "Use workspace_continue to resume from the same durable workspace; xPerfect "
            "preserved the worker session, files, and completed research.",
        ),
        "provider_request_rejected": (
            False,
            "The model provider rejected the worker request before it could finish.",
            "Inspect the provider diagnostic and continue the same workspace only after correcting "
            "the provider route, request shape, or unsupported option.",
        ),
        "provider_content_filter": (
            False,
            "The worker was stopped by the model provider's safety filter before it could finish.",
            "Ask xPerfect to continue with a safer, narrower plan that preserves the original "
            "success criteria, or adjust the request if the filter was expected.",
        ),
        "provider_context_limit_exceeded": (
            False,
            "The worker's model request exceeded the provider context capacity before it could finish.",
            "Reduce the projected tool or evidence context, then resume the same durable workspace "
            "without rewriting the user's request.",
        ),
    }
    if structured_failure_class in structured_provider_failures:
        retryable, user_message, recommended_recovery = structured_provider_failures[
            structured_failure_class
        ]
        return FailureClassification(
            failure_class=structured_failure_class,
            retryable=retryable,
            user_message=user_message,
            recommended_recovery=recommended_recovery,
            diagnostic_summary=message,
            structured=True,
        )

    structured_provider_class = str(getattr(exc, "failure_class", "") or "")
    structured_provider_failures = {
        "provider_unavailable": (
            True,
            "The configured model provider is temporarily unavailable.",
            "Continue the same workspace after the provider recovers.",
        ),
        "provider_auth_projection_unavailable": (
            True,
            "The model account authorization is temporarily unavailable for this mission.",
            "Retry the same durable workspace after Core can read the existing authorization.",
        ),
        "provider_connected_account_reconnect_required": (
            False,
            "The connected model account must be reconnected before this mission can continue.",
            "Reconnect the same model account, then resume this durable workspace.",
        ),
        "provider_unauthorized": (
            False,
            "The model provider rejected the configured credentials.",
            "Repair the configured credentials, then resume this durable workspace.",
        ),
        "provider_upstream_unavailable": (
            True,
            "The connected model provider is temporarily unavailable.",
            "Retry the same durable workspace after the provider recovers.",
        ),
        "provider_response_failed": (
            True,
            "The model provider ended the worker continuation unexpectedly before it could finish.",
            "Use workspace_continue to resume from the same durable workspace; xPerfect "
            "preserved the worker session, files, and completed research.",
        ),
        "provider_request_rejected": (
            False,
            "The model provider rejected the worker request before it could finish.",
            "Inspect the provider diagnostic and continue the same workspace only after correcting "
            "the provider route, request shape, or unsupported option.",
        ),
        "provider_content_filter": (
            False,
            "The worker was stopped by the model provider's safety filter before it could finish.",
            "Ask xPerfect to continue with a safer, narrower plan that preserves the original "
            "success criteria, or adjust the request if the filter was expected.",
        ),
        "provider_context_limit_exceeded": (
            False,
            "The worker's model request exceeded the provider context capacity before it could finish.",
            "Reduce the projected tool or evidence context, then resume the same durable workspace "
            "without rewriting the user's request.",
        ),
    }
    if structured_provider_class in structured_provider_failures:
        retryable, user_message, recommended_recovery = structured_provider_failures[
            structured_provider_class
        ]
        return FailureClassification(
            failure_class=structured_provider_class,
            retryable=retryable,
            user_message=user_message,
            recommended_recovery=recommended_recovery,
            diagnostic_summary=message,
            structured=True,
        )
    if (
        structured_failure_class != "runtime_dependency_missing"
        and _looks_like_sandbox_lifecycle_failure(lowered)
    ):
        return FailureClassification(
            failure_class="runtime_sandbox_unavailable",
            retryable=True,
            user_message=(
                "xPerfect could not prepare the selected worker sandbox/workstation before the run started."
            ),
            recommended_recovery=(
                recovery_hint
                or "Use workspace_continue after the sandbox service recovers, or choose another available "
                "execution mode that still gives the worker its native capabilities."
            ),
            diagnostic_summary=message,
        )
    if (
        structured_failure_class == "runtime_dependency_missing"
        or required_version
        or "not installed" in lowered
        or "not on path" in lowered
        or _looks_like_runtime_dependency_or_version_failure(lowered)
    ):
        binary_hint = f" (`{binary_label}`)" if binary_label else ""
        profile_hint = f" for `{profile}`" if profile else ""
        version_hint = ""
        if required_version:
            version_hint = f" The required version is >= {required_version}."
            if actual_version:
                version_hint += f" Current version: {actual_version}."
        return FailureClassification(
            failure_class="runtime_dependency_missing",
            retryable=False,
            user_message=(
                f"xPerfect could not start the selected worker{profile_hint} because the required "
                f"host runtime dependency{binary_hint} is missing, unavailable, or incompatible."
                f"{version_hint}"
            ),
            recommended_recovery=(
                recovery_hint
                or "Use a configured managed dependency, choose another available worker profile, or use "
                "sandbox/workstation execution when that still satisfies the user's request. Ask the "
                "operator to change the host service runtime only when no configured recovery path is available."
            ),
            diagnostic_summary=message,
            structured=structured_failure_class == "runtime_dependency_missing",
        )
    if "host-native workers are disabled" in lowered:
        return FailureClassification(
            failure_class="unsupported_runtime_configuration",
            retryable=False,
            user_message="xPerfect host-native workers are disabled in this deployment.",
            recommended_recovery=(
                "Use a sandbox/workstation workspace, or ask the operator to enable host-native workers "
                "for this deployment."
            ),
            diagnostic_summary=message,
        )
    if "already has an active worker" in lowered or "one active host worker" in lowered:
        return FailureClassification(
            failure_class="host_worker_busy",
            retryable=True,
            user_message=(
                f"The {runtime_label} host worker is already busy with another active workspace."
            ),
            recommended_recovery=(
                "Wait for the active worker to finish, use workspace_status/workspace_wait to check it, "
                "or launch the task in a sandbox/workstation workspace."
            ),
            diagnostic_summary=message,
        )
    if (
        "stdin is closed" in lowered
        or "write_stdin failed" in lowered
        or "rerun exec_command with tty=true" in lowered
    ):
        return FailureClassification(
            failure_class="runtime_io_failed",
            retryable=True,
            user_message=(
                f"The {runtime_label} worker made progress, but its command session closed before "
                "xPerfect could capture the final turn cleanly."
            ),
            recommended_recovery=(
                "Use workspace_continue to resume from the same workspace and ask the worker to "
                "verify or finish from the current files."
            ),
            diagnostic_summary=message,
        )
    if "glasshive evidence check failed" in lowered:
        return FailureClassification(
            failure_class="glasshive_evidence_check_failed",
            retryable=True,
            user_message=(
                f"The {runtime_label} worker finished a provider turn, but xPerfect verification found "
                "that the result did not satisfy the generic completion or constraint contract."
            ),
            recommended_recovery=(
                "Inspect the existing artifacts/evidence. Use workspace_continue "
                "to ask the same worker to repair the missing or invalid deliverables while preserving "
                "the original request and constraints."
            ),
            diagnostic_summary=message,
        )

    return FailureClassification(
        failure_class="runtime_error",
        retryable=False,
        user_message=f"The {runtime_label} worker failed before xPerfect could complete the task.",
        recommended_recovery=(
            "Inspect existing run details, then use workspace_continue only if the partial "
            "workspace state is worth preserving."
        ),
        diagnostic_summary=message,
    )


def _collect_structured_failure_evidence(text: str) -> list[str]:
    evidence: list[str] = []
    for line in text.splitlines():
        raw = line.strip()
        if not raw or not raw.startswith("{"):
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            evidence.extend(_extract_failure_strings(item))
    return evidence


def _has_provider_egress_payload_limit(stderr: str) -> bool:
    """Recognize only the native provider proxy's exact 413 transport failure."""

    for line in str(stderr or "").splitlines():
        lowered = " ".join(line.strip().lower().split())
        if not lowered.startswith("error:"):
            continue
        if "unexpected status 413" not in lowered or "payload too large" not in lowered:
            continue
        if "url: http://provider-egress:" not in lowered:
            continue
        if "/openai/v1/responses" in lowered or "/anthropic/v1/messages" in lowered:
            return True
    return False


def _has_structured_authentication_failed(*texts: str) -> bool:
    """Recognize the native provider result code, never echoed worker transcript text."""

    for text in texts:
        previous_auth_failure = False
        for line in str(text or "").splitlines():
            raw = line.strip()
            if not raw.startswith("{"):
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            exact_auth_failure = any(
                str(item.get(key) or "").strip().lower() == "authentication_failed"
                for key in ("error", "error_code", "api_error_status")
            )
            if item.get("is_error") is True and (
                exact_auth_failure
                or (previous_auth_failure and item.get("type") == "result")
            ):
                return True
            previous_auth_failure = (
                item.get("type") == "assistant" and exact_auth_failure
            )
    return False


def extract_structured_retry_after_seconds(*texts: str) -> float | None:
    """Read provider Retry-After only from JSONL control events, never prose."""

    delays: list[float] = []

    def parse_delay(value: object) -> float | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            delay = float(value)
        elif isinstance(value, str):
            clean = value.strip()
            try:
                delay = float(clean)
            except ValueError:
                try:
                    parsed = parsedate_to_datetime(clean)
                except (TypeError, ValueError, OverflowError):
                    return None
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                delay = (
                    parsed.astimezone(timezone.utc) - datetime.now(timezone.utc)
                ).total_seconds()
        else:
            return None
        if not (delay > 0):
            return None
        return min(delay, 86_400.0)

    def visit(value: object) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                normalized = re.sub(r"[-_]", "", str(key)).lower()
                if normalized in {"retryafter", "retryafterseconds"}:
                    parsed = parse_delay(child)
                    if parsed is not None:
                        delays.append(parsed)
                if isinstance(child, (dict, list)):
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    for text in texts:
        for line in str(text or "").splitlines():
            raw = line.strip()
            if not raw.startswith("{"):
                continue
            try:
                decoded = json.loads(raw)
            except json.JSONDecodeError:
                continue
            trusted = _trusted_provider_control_event(decoded)
            if trusted is not None:
                visit(trusted)
    return max(delays) if delays else None

_STRUCTURED_RATE_LIMIT_CODES = frozenset(
    {
        "rate_limit",
        "rate_limit_error",
        "rate_limit_exceeded",
        "resource_exhausted",
        "throttled",
        "throttling_error",
    }
)

_STRUCTURED_QUOTA_CODES = frozenset(
    {
        "insufficient_quota",
        "plan_limit_reached",
        "quota_exhausted",
        "usage_limit_reached",
        "weekly_limit_reached",
    }
)

_STRUCTURED_PROVIDER_OUTAGE_CODES = frozenset(
    {
        "overloaded",
        "overloaded_error",
        "provider_unavailable",
        "service_unavailable",
    }
)

_STRUCTURED_PROVIDER_AUTH_CODES = frozenset(
    {
        "authentication_error",
        "authentication_required",
        "expired_token",
        "invalid_api_key",
        "invalid_authentication",
        "invalid_token",
        "not_authenticated",
        "oauth_required",
        "permission_denied",
        "provider_auth_missing",
        "provider_connected_account_reconnect_required",
        "provider_unauthorized",
        "unauthorized",
    }
)

_STRUCTURED_PROVIDER_MODEL_CODES = frozenset({"model_not_found"})


def _model_access_failure(diagnostic_summary: str) -> FailureClassification:
    return FailureClassification(
        failure_class="model_configuration_required",
        retryable=False,
        user_message=(
            "The selected model is not available for this account. Check the account and model "
            "before trying again."
        ),
        recommended_recovery=(
            "Review the AI accounts in Connections. After changing this worker's account or "
            "model configuration, send a new instruction in the same workspace; its files are kept."
        ),
        diagnostic_summary=diagnostic_summary,
        structured=True,
        provider_event_source="provider_native",
    )


def _provider_access_denied_failure(diagnostic_summary: str) -> FailureClassification:
    return FailureClassification(
        failure_class="provider_request_rejected",
        retryable=False,
        user_message="The model provider denied access for this account or project.",
        recommended_recovery=(
            "Review this account's project permissions and model access. After correcting access "
            "or explicitly choosing another account or model, send a new instruction in the same "
            "workspace; its files are kept."
        ),
        diagnostic_summary=diagnostic_summary,
        structured=True,
        provider_event_source="provider_native",
    )


_STRUCTURED_PROVIDER_REQUEST_CODES = frozenset(
    {
        "bad_request",
        "invalid_request",
        "invalid_request_error",
        "request_rejected",
        "unsupported_option",
    }
)

_STRUCTURED_PROVIDER_CONTENT_FILTER_CODES = frozenset(
    {
        "content_filter",
        "content_filter_error",
        "safety_filter",
    }
)

_STRUCTURED_STATUS_KEYS = frozenset(
    {"apierrorstatus", "errorstatus", "httpstatus", "httpstatuscode", "statuscode"}
)

_STRUCTURED_CODE_KEYS = frozenset(
    {"code", "errorcode", "errortype", "type"}
)

_TRUSTED_PROVIDER_CONTROL_EVENT_TYPES = frozenset(
    {"response.failed", "turn.failed"}
)

def _normalized_structured_code(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")

def _trusted_provider_control_event(value: object) -> dict[str, Any] | None:
    """Accept only native terminal/provider-failure schemas, never arbitrary JSON."""

    if not isinstance(value, dict):
        return None
    event_type = str(value.get("type") or "").strip().lower()
    if event_type in _TRUSTED_PROVIDER_CONTROL_EVENT_TYPES:
        error = value.get("error")
        return value if isinstance(error, dict) else None
    if (
        event_type == "system"
        and str(value.get("subtype") or "").strip().lower() == "api_retry"
    ):
        try:
            status = int(value.get("error_status") or 0)
        except (TypeError, ValueError):
            return None
        return value if 400 <= status <= 599 else None
    if event_type == "error":
        code = _normalized_structured_code(
            value.get("code") or value.get("error_code") or value.get("error_type")
        )
        known_codes = (
            _STRUCTURED_RATE_LIMIT_CODES
            | _STRUCTURED_QUOTA_CODES
            | _STRUCTURED_PROVIDER_OUTAGE_CODES
            | _STRUCTURED_PROVIDER_AUTH_CODES
            | _STRUCTURED_PROVIDER_REQUEST_CODES
            | _STRUCTURED_PROVIDER_MODEL_CODES
            | _STRUCTURED_PROVIDER_CONTENT_FILTER_CODES
        )
        return value if code in known_codes or _decoded_native_provider_error(value.get("message")) else None
    if event_type == "result" and value.get("is_error") is True:
        terminal_reason = str(
            value.get("terminal_reason") or ""
        ).strip().lower()
        try:
            status = int(
                value.get("api_error_status") or value.get("error_status") or 0
            )
        except (TypeError, ValueError):
            status = 0
        code = _normalized_structured_code(
            value.get("error")
            or value.get("code")
            or value.get("error_code")
            or value.get("error_type")
        )
        known_codes = (
            _STRUCTURED_RATE_LIMIT_CODES
            | _STRUCTURED_QUOTA_CODES
            | _STRUCTURED_PROVIDER_OUTAGE_CODES
            | _STRUCTURED_PROVIDER_AUTH_CODES
            | _STRUCTURED_PROVIDER_REQUEST_CODES
            | _STRUCTURED_PROVIDER_MODEL_CODES
            | _STRUCTURED_PROVIDER_CONTENT_FILTER_CODES
        )
        if terminal_reason and terminal_reason != "api_error":
            return None
        return value if 400 <= status <= 599 or code in known_codes else None
    return None

def _decoded_native_provider_error(value: object) -> dict[str, Any] | None:
    """Unwrap only the provider error schema inside a trusted native control message."""

    if not isinstance(value, str) or len(value) > 65536:
        return None
    try:
        decoded = json.loads(value)
    except (json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(decoded, dict) or not isinstance(decoded.get("error"), dict):
        return None
    status = _safe_http_status(decoded.get("status"))
    if decoded.get("type") == "error" and status is not None and status >= 400:
        return {**decoded, "api_error_status": status}
    # Codex also wraps the API error body without an outer type or HTTP status.
    error = decoded["error"]
    if (
        "type" not in decoded and "status" not in decoded
        and isinstance(decoded.get("detail"), str)
        and isinstance(error.get("message"), str)
        and error.get("type") == "invalid_request_error"
        and _normalized_structured_code(error.get("code")) in _STRUCTURED_PROVIDER_MODEL_CODES
    ):
        return decoded
    return None


def _structured_provider_signals(*texts: str) -> tuple[set[int], set[str]]:
    """Extract exact provider control fields from JSONL without reading prose."""

    statuses: set[int] = set()
    codes: set[str] = set()

    def visit(value: object, *, decode_message: bool = True) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                normalized_key = re.sub(r"[^a-z0-9]", "", str(key).lower())
                if normalized_key in _STRUCTURED_STATUS_KEYS and not isinstance(child, bool):
                    try:
                        status = int(child)
                    except (TypeError, ValueError):
                        status = 0
                    if 100 <= status <= 599:
                        statuses.add(status)
                if normalized_key in _STRUCTURED_CODE_KEYS:
                    code = _normalized_structured_code(child)
                    if code:
                        codes.add(code)
                if isinstance(child, (dict, list)):
                    visit(child, decode_message=decode_message)
                elif decode_message and normalized_key in {"message", "error"}:
                    decoded = _decoded_native_provider_error(child)
                    if decoded is not None:
                        visit(decoded, decode_message=False)
        elif isinstance(value, list):
            for child in value:
                visit(child, decode_message=decode_message)

    for text in texts:
        for line in str(text or "").splitlines():
            raw = line.strip()
            if not raw.startswith("{"):
                continue
            try:
                decoded = json.loads(raw)
            except json.JSONDecodeError:
                continue
            trusted = _trusted_provider_control_event(decoded)
            if trusted is not None:
                visit(trusted)
        # Native stdout owns the current attempt. Unscoped stderr may contain a
        # prior provider refusal; use it only when stdout has no typed failure.
        if statuses or codes & (
            _STRUCTURED_RATE_LIMIT_CODES
            | _STRUCTURED_QUOTA_CODES
            | _STRUCTURED_PROVIDER_OUTAGE_CODES
            | _STRUCTURED_PROVIDER_AUTH_CODES
            | _STRUCTURED_PROVIDER_REQUEST_CODES
            | _STRUCTURED_PROVIDER_MODEL_CODES
            | _STRUCTURED_PROVIDER_CONTENT_FILTER_CODES
        ):
            break
    return statuses, codes

def _structured_provider_capacity_class(*texts: str) -> str:
    """Map only exact provider/runtime controls into capacity classes.

    Human-readable messages, stderr prose, and user/task output are deliberately
    excluded. Unknown structured failures remain generic provider failures.
    """

    statuses, codes = _structured_provider_signals(*texts)
    if codes & _STRUCTURED_QUOTA_CODES:
        return "provider_quota_exhausted"
    if 429 in statuses or codes & _STRUCTURED_RATE_LIMIT_CODES:
        return "provider_rate_limited"
    if statuses & {503, 529} or codes & _STRUCTURED_PROVIDER_OUTAGE_CODES:
        return "provider_response_failed"
    return ""


def _trusted_terminal_messages(*texts: str) -> list[str]:
    """The provider's own words from its trusted terminal control events, in order.

    Only native terminal/provider-failure events are read, never assistant or task output:
    `_trusted_provider_control_event` rejects anything else. The Codex CLI can also report a
    provider refusal as a top-level stream error event (`{"type": "error", "message": ...}`) and
    then exit without a `turn.failed`. That event is the CLI's own report, not task output (task
    text is carried under assistant/item events), so it is read as well.
    """
    found: list[str] = []
    for text in texts:
        for line in str(text or "").splitlines():
            raw = line.strip()
            if not raw.startswith("{"):
                continue
            try:
                decoded = json.loads(raw)
            except json.JSONDecodeError:
                continue
            trusted = _trusted_provider_control_event(decoded)
            if trusted is None:
                if (
                    isinstance(decoded, dict)
                    and str(decoded.get("type") or "").strip().lower() == "error"
                    and isinstance(decoded.get("message"), str)
                ):
                    trusted = decoded
                else:
                    continue
            messages: list[str] = []
            error = trusted.get("error")
            if isinstance(error, dict):
                for key in ("message", "detail", "description"):
                    value = error.get(key)
                    if isinstance(value, str):
                        messages.append(value)
            elif isinstance(error, str):
                messages.append(error)
            for key in ("message", "result", "detail"):
                value = trusted.get(key)
                if isinstance(value, str):
                    messages.append(value)
            joined = " ".join(message for message in messages if message.strip())
            if joined:
                found.append(joined)
    return found


def _trusted_terminal_capacity_class(*texts: str) -> str:
    """Capacity class from a provider's own trusted terminal event message.

    Some providers (for example the Codex CLI) report a usage/quota or rate-limit exhaustion only as
    prose inside their trusted `turn.failed` / `response.failed` / api-error `result` control event,
    with no typed code or HTTP status. Read that indication only from the trusted terminal control
    event -- never from assistant/task output.
    """
    for message in _trusted_terminal_messages(*texts):
        joined = message.lower()
        if (
            "usage limit" in joined
            or "usage_limit" in joined
            or "quota exceeded" in joined
            or "quota_exceeded" in joined
            or "quota exhausted" in joined
            or "insufficient_quota" in joined
            or "plan limit" in joined
            or "weekly limit" in joined
        ):
            return "provider_quota_exhausted"
    return ""


def provider_stated_reason(*texts: str, limit: int = 300) -> str:
    """The provider's own trusted terminal messages, in order and without repeats, bounded for display.

    They are quoted to the person whose run stopped, never interpreted or used to choose a route.
    """
    distinct: list[str] = []
    for message in _trusted_terminal_messages(*texts):
        line = "".join(character for character in " ".join(message.split()) if character.isprintable())
        if line and line not in distinct:
            distinct.append(line)
    text = " \u2014 ".join(distinct)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def _structured_provider_auth_failure(*texts: str) -> bool:
    """Recognize provider authentication only from exact JSONL control fields."""

    statuses, codes = _structured_provider_signals(*texts)
    return bool(401 in statuses or codes & _STRUCTURED_PROVIDER_AUTH_CODES)

def _terminal_native_provider_error(*texts: str) -> dict[str, Any] | None:
    """Return the final native result error without inspecting assistant or task prose."""

    terminal_result: dict[str, Any] | None = None
    for text in texts:
        for line in str(text or "").splitlines():
            raw = line.strip()
            if not raw.startswith("{"):
                continue
            try:
                decoded = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(decoded, dict)
                and str(decoded.get("type") or "").strip().lower() == "result"
            ):
                terminal_result = decoded
    if not terminal_result or terminal_result.get("is_error") is not True:
        return None
    terminal_reason = str(
        terminal_result.get("terminal_reason") or ""
    ).strip().lower()
    if terminal_reason and terminal_reason != "api_error":
        return None
    try:
        status = int(
            terminal_result.get("api_error_status")
            or terminal_result.get("error_status")
            or 0
        )
    except (TypeError, ValueError):
        status = 0
    code = _normalized_structured_code(
        terminal_result.get("error")
        or terminal_result.get("code")
        or terminal_result.get("error_code")
        or terminal_result.get("error_type")
    )
    known_codes = (
        _STRUCTURED_RATE_LIMIT_CODES
        | _STRUCTURED_QUOTA_CODES
        | _STRUCTURED_PROVIDER_OUTAGE_CODES
        | _STRUCTURED_PROVIDER_AUTH_CODES
        | _STRUCTURED_PROVIDER_REQUEST_CODES
        | _STRUCTURED_PROVIDER_MODEL_CODES
        | _STRUCTURED_PROVIDER_CONTENT_FILTER_CODES
    )
    return (
        terminal_result
        if 400 <= status <= 599 or code in known_codes
        else None
    )

def _terminal_native_context_limit(*texts: str) -> dict[str, Any] | None:
    """Recognize a final native prompt-capacity stop over stale earlier provider failures."""

    terminal_result: dict[str, Any] | None = None
    for text in texts:
        for line in str(text or "").splitlines():
            raw = line.strip()
            if not raw.startswith("{"):
                continue
            try:
                decoded = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(decoded, dict)
                and str(decoded.get("type") or "").strip().lower() == "result"
            ):
                terminal_result = decoded
    if not terminal_result or terminal_result.get("is_error") is not True:
        return None
    terminal_reason = str(terminal_result.get("terminal_reason") or "").strip().lower()
    result = " ".join(str(terminal_result.get("result") or "").lower().split())
    if terminal_reason == "blocking_limit" and result == "prompt is too long":
        return terminal_result
    return None

def _latest_native_attempt(stdout: str, stderr: str) -> tuple[str, str]:
    """Scope multi-invocation native logs to the last structured attempt.

    Codex emits a new ``thread.started`` record for each native invocation but no terminal
    ``result`` envelope. When a harness appends a fallback attempt to the same capture, earlier
    provider failures must not override the final attempt's recovery truth.
    """

    lines = str(stdout or "").splitlines()
    starts: list[int] = []
    for index, line in enumerate(lines):
        raw = line.strip()
        if not raw.startswith("{"):
            continue
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(decoded, dict)
            and str(decoded.get("type") or "").strip().lower() == "thread.started"
        ):
            starts.append(index)
    if len(starts) < 2:
        return stdout, stderr
    # Codex attempt boundaries are emitted on stdout.  stderr has no matching boundary marker, so
    # discarding it loses final-attempt structured auth/capacity evidence and can strand a durable
    # workspace behind an unknown, non-resumable failure.  Keep stderr; scoped final stdout remains
    # the first source consulted by the classifier.
    return "\n".join(lines[starts[-1] :]), stderr

# The furthest ahead a provider's own reset time is believed, as for Codex's typed usage-limit reset.
_PROVIDER_RESET_MAX_AHEAD_S = 400 * 86_400


def _rate_limit_reset_at(params: object, now: datetime | None = None) -> str:
    """``rate_limit_info.resetsAt`` (epoch seconds) of a rejected limit, as an ISO time, or ""."""
    info = params.get("rate_limit_info") if isinstance(params, dict) else None
    if not isinstance(info, dict) or info.get("status") != "rejected":
        return ""
    reset = info.get("resetsAt")
    if not isinstance(reset, int) or isinstance(reset, bool):
        return ""
    current = (now or datetime.now(timezone.utc)).timestamp()
    if not current < reset <= current + _PROVIDER_RESET_MAX_AHEAD_S:
        return ""
    return datetime.fromtimestamp(reset, tz=timezone.utc).isoformat()


def _terminal_provider_reset_at(
    terminal_result: dict[str, Any], *texts: str, now: datetime | None = None
) -> str:
    """The reset time the provider states for the limit that ended the final native result, or "".

    Claude Code states it as ``api_error_params.rate_limit_info`` on the API-error message that the
    final result reports (``is_api_error_message``, with the result's API error status and native
    session); a result may also carry it itself. Only those typed fields are read, never words. A
    time that has passed, or is more than 400 days ahead, is not a reset time.
    """
    status = terminal_result.get("api_error_status")
    sources: list[dict[str, Any]] = [terminal_result]
    for text in texts:
        for line in str(text or "").splitlines():
            raw = line.strip()
            if not raw.startswith("{") or '"is_api_error_message"' not in raw:
                continue
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if (isinstance(event, dict) and event.get("type") == "assistant"
                    and event.get("is_api_error_message") is True and status is not None
                    and event.get("api_error_status") == status
                    and event.get("session_id") == terminal_result.get("session_id")):
                sources.insert(1, event)  # the latest message comes right after the result itself
    for source in sources:
        reset = _rate_limit_reset_at(source.get("api_error_params"), now)
        if reset:
            return reset
    return ""


def _classify_terminal_native_provider_error(
    terminal_result: dict[str, Any],
    *,
    diagnostic_summary: str,
    reset_at: str = "",
) -> FailureClassification:
    """Classify the final provider attempt without inheriting stale earlier failures."""

    statuses, codes = _structured_provider_signals(json.dumps(terminal_result))
    terminal_code = _normalized_structured_code(
        terminal_result.get("error")
        or terminal_result.get("code")
        or terminal_result.get("error_code")
        or terminal_result.get("error_type")
    )
    if terminal_code:
        codes.add(terminal_code)

    if 401 in statuses or codes & _STRUCTURED_PROVIDER_AUTH_CODES:
        return FailureClassification(
            failure_class="provider_auth_missing",
            retryable=False,
            user_message="The worker could not use the configured model provider credentials.",
            recommended_recovery=(
                "Fix the provider key, route configuration, or CLI login projected into this "
                "worker, then use workspace_continue to resume the same workspace."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="provider_native",
        )
    if codes & _STRUCTURED_PROVIDER_CONTENT_FILTER_CODES:
        return FailureClassification(
            failure_class="provider_content_filter",
            retryable=False,
            user_message=(
                "The worker was stopped by the model provider's safety filter before it could "
                "finish."
            ),
            recommended_recovery=(
                "Ask xPerfect to continue with a safer, narrower plan that preserves the original "
                "success criteria, or adjust the request if the filter was expected."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="provider_native",
        )
    if codes & _STRUCTURED_QUOTA_CODES:
        return FailureClassification(
            failure_class="provider_quota_exhausted",
            retryable=True,
            user_message=(
                "The selected model provider quota was exhausted before the worker could finish."
            ),
            recommended_recovery=(
                "Keep the same configured model and effort queued until its provider quota resets, "
                "unless the user explicitly chooses a different model."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="provider_native",
            retry_at=reset_at,
        )
    if 429 in statuses or codes & _STRUCTURED_RATE_LIMIT_CODES:
        return FailureClassification(
            failure_class="provider_rate_limited",
            retryable=True,
            user_message=(
                "The model or research provider rate-limited the worker before it could finish."
            ),
            recommended_recovery=(
                "Use workspace_continue to resume the same workspace after a short wait, preserving "
                "the original task and any files already produced."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
            provider_event_source="provider_native",
            retry_at=reset_at,
        )
    if codes & _STRUCTURED_PROVIDER_MODEL_CODES:
        return _model_access_failure(diagnostic_summary)
    if 403 in statuses:
        return _provider_access_denied_failure(diagnostic_summary)
    if 400 in statuses or codes & _STRUCTURED_PROVIDER_REQUEST_CODES:
        return FailureClassification(
            failure_class="provider_request_rejected",
            retryable=False,
            user_message=(
                "The model provider rejected the worker request before it could finish."
            ),
            recommended_recovery=(
                "Inspect the provider diagnostic, correct the route, request shape, or unsupported "
                "option, then use workspace_continue on the same durable workspace."
            ),
            diagnostic_summary=diagnostic_summary,
            structured=True,
        )

    return FailureClassification(
        failure_class="provider_response_failed",
        retryable=True,
        user_message=(
            "The model provider ended the worker continuation unexpectedly before it could finish."
        ),
        recommended_recovery=(
            "Use workspace_continue to resume from the same durable workspace; xPerfect preserved "
            "the worker session, files, and completed research."
        ),
        diagnostic_summary=diagnostic_summary,
        structured=True,
    )

_CORE_PROVIDER_PROXY_MESSAGES = {
    (409, "connect the configured model account, then resume this work."): (
        "provider_auth_missing",
        False,
        "The worker could not use the configured model provider credentials.",
        "Connect the configured model account, then resume this durable workspace.",
    ),
    (409, "reconnect the connected model account, then resume this work."): (
        "provider_connected_account_reconnect_required",
        False,
        "The connected model account must be reconnected before this mission can continue.",
        "Reconnect the same model account, then resume this durable workspace.",
    ),
    (409, "the model provider rejected the configured credentials."): (
        "provider_unauthorized",
        False,
        "The model provider rejected the configured credentials.",
        "Repair the configured credentials, then resume this durable workspace.",
    ),
    (409, "the connected model account is unavailable for this mission."): (
        "provider_auth_projection_unavailable",
        True,
        "The model account authorization is temporarily unavailable for this mission.",
        "xPerfect will retry automatically when the account authorization is available again.",
    ),
    (503, "the model account authorization could not be read for this mission."): (
        "provider_auth_projection_unavailable",
        True,
        "The model account authorization is temporarily unavailable for this mission.",
        "xPerfect will retry automatically when the account authorization is available again.",
    ),
    (502, "the connected model provider is temporarily unavailable."): (
        "provider_upstream_unavailable",
        True,
        "The connected model provider is temporarily unavailable.",
        "xPerfect will retry the same durable workspace after the provider recovers.",
    ),
}

def _classify_core_provider_proxy_failure(
    terminal_result: dict[str, Any] | None,
    *,
    diagnostic_summary: str,
) -> FailureClassification | None:
    """Preserve Core's exact provider contract from the final native result only."""

    if not terminal_result:
        return None
    try:
        status = int(terminal_result.get("api_error_status") or 0)
    except (TypeError, ValueError):
        return None
    result = " ".join(str(terminal_result.get("result") or "").strip().lower().split())
    for prefix in (f"api error: {status} ", f"api error: {status}: "):
        if result.startswith(prefix):
            result = result[len(prefix) :]
            break
    contract = _CORE_PROVIDER_PROXY_MESSAGES.get((status, result))
    if contract is None:
        return None
    failure_class, retryable, user_message, recommended_recovery = contract
    return FailureClassification(
        failure_class=failure_class,
        retryable=retryable,
        user_message=user_message,
        recommended_recovery=recommended_recovery,
        diagnostic_summary=diagnostic_summary,
        structured=True,
        provider_event_source="core_provider_proxy",
    )

def _structured_provider_auth_projection_unavailable(*texts: str) -> bool:
    """Recognize Core's exact clean-room auth blocker in a native result envelope.

    A fallback profile can append its result after the primary provider's quota event in the same
    durable run log. The terminal native result is authoritative; ordinary assistant/task prose is
    never inspected by this classifier.
    """

    terminal_result = _terminal_native_provider_error(*texts)
    if terminal_result:
        try:
            status = int(terminal_result.get("api_error_status") or 0)
        except (TypeError, ValueError):
            status = 0
        result = " ".join(str(terminal_result.get("result") or "").lower().split())
        if (
            status == 409
            and str(terminal_result.get("terminal_reason") or "").strip().lower()
            == "api_error"
            and result
            == "api error: 409 the connected model account is unavailable for this mission."
        ):
            return True

    # Compatibility for the older Core proxy, which returned its fixed 409
    # contract through Codex's trusted runtime error channel before native
    # result envelopes were available. Match the complete transport contract;
    # never inspect assistant, tool, or user-authored text.
    expected = "the connected model account is unavailable for this mission."
    for text in texts:
        for line in str(text or "").splitlines():
            raw = line.strip()
            if not raw.startswith("{"):
                continue
            try:
                decoded = json.loads(raw)
            except json.JSONDecodeError:
                continue
            trusted = _trusted_provider_control_event(decoded)
            if trusted is None:
                if (
                    isinstance(decoded, dict)
                    and str(decoded.get("type") or "").strip().lower() == "error"
                ):
                    trusted = decoded
                else:
                    continue
            error = trusted.get("error")
            message = (
                str(error.get("message") or "")
                if isinstance(error, dict)
                else str(trusted.get("message") or error or "")
            )
            normalized = " ".join(message.lower().split())
            if "409 conflict" in normalized and expected in normalized:
                return True
    return False

def _collect_prefixed_cli_stderr_failure_evidence(text: str) -> list[str]:
    """Collect native-CLI control errors without treating ordinary task prose as evidence."""

    return [line.strip() for line in text.splitlines() if line.lstrip().startswith("ERROR:")]

def _extract_failure_strings(value: Any, *, path: str = "", failure_context: bool = False) -> list[str]:
    results: list[str] = []
    if isinstance(value, dict):
        event_type = str(value.get("type") or value.get("event") or value.get("name") or "")
        status = str(value.get("status") or value.get("code") or value.get("error_code") or "")
        event_is_failure = bool(event_type and _looks_failure_related(event_type))
        # Agent transcripts can contain failed exploratory sub-steps (for example a
        # shell command probing whether a path exists) even when the overall turn
        # completes successfully. Those are not provider/runtime failures; the
        # run evidence verifier separately checks final output, artifacts, and
        # constraints.
        status_is_failure = bool(
            status
            and _looks_failure_related(status)
            and not _is_agent_substep_status(value, event_type=event_type, path=path)
        )
        if event_is_failure:
            results.append(f"{path or 'event'} type={event_type}")
        if status_is_failure:
            results.append(f"{path or 'event'} status={status}")
        child_context = failure_context or event_is_failure or status_is_failure or _dict_has_failure_signal(value)
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            key_context = child_context or _failure_key_creates_context(key)
            if isinstance(child, str):
                if key_context and (_looks_failure_field(key) or _looks_failure_related(child)):
                    if _looks_failure_field(key) and not _failure_scalar_has_value(child):
                        continue
                    results.append(f"{child_path}: {child}")
            elif _looks_failure_field(key) and _failure_scalar_has_value(child):
                results.append(f"{child_path}: {child}")
            elif isinstance(child, (dict, list)):
                results.extend(_extract_failure_strings(child, path=child_path, failure_context=key_context))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            results.extend(_extract_failure_strings(child, path=f"{path}[{index}]", failure_context=failure_context))
    return results


def _is_agent_substep_status(value: dict[str, Any], *, event_type: str, path: str) -> bool:
    if not path:
        return False
    item_type = event_type.lower()
    if item_type not in {
        "command_execution",
        "file_change",
        "tool_call",
        "tool_result",
        "browser_action",
        "computer_action",
    }:
        return False
    if "item" not in path.split("."):
        return False
    # Keep structured provider errors visible even when nested.
    return not _dict_has_failure_signal(value)


def _dict_has_failure_signal(value: dict[str, Any]) -> bool:
    if value.get("is_error") is True:
        return True
    for key in ("error_status", "api_error_status", "status_code", "error_code"):
        if _failure_scalar_has_value(value.get(key)):
            return True
    return any(key in value and _failure_scalar_has_value(value.get(key)) for key in ("error", "failure"))


def _failure_scalar_has_value(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip()) and value.strip().lower() not in {"false", "0", "no", "none", "null"}
    return True


def _failure_key_creates_context(key: str) -> bool:
    return key.lower() in {
        "error_status",
        "api_error_status",
        "detail",
        "error",
        "error_code",
        "failure",
        "is_error",
        "status_code",
    }


def _looks_failure_field(key: str) -> bool:
    lowered = key.lower()
    return lowered in {
        "error_status",
        "api_error_status",
        "detail",
        "error",
        "error_code",
        "failure",
        "is_error",
        "message",
        "result",
        "status_code",
    }


def _looks_like_provider_service_failure(lowered: str, *, structured: bool = False) -> bool:
    if (
        ("error_status" in lowered or "api_error_status" in lowered)
        and "529" in lowered
    ) or (
        "529" in lowered and "overloaded" in lowered
    ) or (
        "503" in lowered and ("service unavailable" in lowered or "temporarily unavailable" in lowered)
    ):
        return True
    if not structured:
        return False
    return (
        "overloaded" in lowered
        or "server-side issue" in lowered
        or "service unavailable" in lowered
        or "temporarily unavailable" in lowered
    )


def _has_contextual_status_code(lowered: str, codes: tuple[str, ...]) -> bool:
    for code in codes:
        status_after_label = re.search(
            rf"\b(?:error_status|api_error_status|status_code|status\s+code|http\s+status|response\s+status|http|status|code)"
            rf"\D{{0,24}}{re.escape(code)}\b",
            lowered,
        )
        status_before_reason = re.search(
            rf"\b{re.escape(code)}\b\D{{0,48}}"
            r"(?:unauthorized|forbidden|bad request|invalid request|too many requests|rate limit|"
            r"overloaded|service unavailable|temporarily unavailable)",
            lowered,
        )
        if status_after_label or status_before_reason:
            return True
    return False


def _looks_like_rate_limit_failure(lowered: str) -> bool:
    return (
        "too many requests" in lowered
        or "rate limit" in lowered
        or "rate_limit" in lowered
        or "usage limit" in lowered
        or "usage_limit" in lowered
        or "quota exceeded" in lowered
        or "quota_exceeded" in lowered
        or "insufficient_quota" in lowered
        or _has_contextual_status_code(lowered, ("429",))
    )


def _looks_like_provider_auth_failure(
    lowered: str,
    *,
    structured_authentication_failed: bool = False,
) -> bool:
    return (
        "unauthorized" in lowered
        or "forbidden" in lowered
        or structured_authentication_failed
        or "invalid api key" in lowered
        or "not logged in" in lowered
        or "please run /login" in lowered
        or "please run login" in lowered
        or _has_contextual_status_code(lowered, ("401", "403"))
    )


def _looks_like_runtime_dependency_or_version_failure(lowered: str) -> bool:
    return (
        "requires node" in lowered
        or "needs node" in lowered
        or "node.js v" in lowered
        or "node v" in lowered
        or "unsupported engine" in lowered
        or "minimum node" in lowered
        or "minimum version" in lowered
        or "version mismatch" in lowered
        or "too old" in lowered
        or "exited with code 127" in lowered
        or "executable file not found" in lowered
        or "modulenotfounderror" in lowered
        or "no module named" in lowered
    )


def _looks_like_sandbox_lifecycle_failure(lowered: str) -> bool:
    return (
        "failed to prepare writable sandbox paths" in lowered
        or "failed to create worker sandbox" in lowered
        or "failed to start worker sandbox" in lowered
        or ("worker sandbox" in lowered and "is not running" in lowered)
        or "no such container" in lowered
        or ("docker daemon" in lowered and "not running" in lowered)
    )


def _looks_failure_related(value: str) -> bool:
    lowered = value.lower()
    markers = (
        "error",
        "failed",
        "failure",
        "content_filter",
        "content filter",
        "too many requests",
        "rate limit",
        "rate_limit",
        "usage limit",
        "usage_limit",
        "quota exceeded",
        "quota_exceeded",
        "insufficient_quota",
        "unauthorized",
        "forbidden",
        "invalid api key",
        "response.failed",
        "turn.failed",
        "api error",
        "error_status",
        "api_error_status",
        "overloaded",
        "server-side issue",
        "service unavailable",
        "temporarily unavailable",
    )
    return any(marker in lowered for marker in markers) or _has_contextual_status_code(
        lowered,
        ("400", "401", "403", "503", "529"),
    )


_FAILURE_REDACTIONS: tuple[RedactionRule, ...] = (
    *CREDENTIAL_REDACTIONS,
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd|pwd)\s*[:=]\s*)[^\s\"']{6,}"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "sk-[REDACTED]"),
    (re.compile(r"\b(?:wrk|run|prj)_[A-Za-z0-9_-]{6,}\b"), "[glasshive-id]"),
    (re.compile(r"(?:~\/|\/Users\/|\/home\/|\/private\/var\/|\/var\/folders\/|[A-Za-z]:\\Users\\)[^\s`'\"<>]+"), "[local path]"),
    (re.compile(r"(?i)data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{256,}"), "[REDACTED_IMAGE_BASE64]"),
    (re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{512,}={0,2}(?![A-Za-z0-9+/=])"), "[REDACTED_LONG_BASE64]"),
)


def _redact_failure_text(value: str, max_chars: int | None = None) -> str:
    text = value
    for pattern, replacement in _FAILURE_REDACTIONS:
        text = pattern.sub(replacement, text)
    if max_chars is not None and len(text) > max_chars:
        return text[-max_chars:]
    return text
