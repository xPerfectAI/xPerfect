"""A turn whose primary AI is signed out on this computer starts on its armed backup at once."""
import json
import subprocess

import pytest

from workers_projects_runtime.openclaw_runtime import ProviderAuthenticationMissingError, RuntimeDependencyMissingError
from workers_projects_runtime.profile_runtime import HostClaudeCodeRuntime

from test_admission_route_cooldown import FALLBACK, PRIMARY, _cool, _fixture, _runs_by_profile, _turn, _worker_profiles
from test_conversation_provider import lifecycle_owned_test_clients  # noqa: F401  (owns the app lifespan)


def _signed_out(provider, monkeypatch, *profiles, error=ProviderAuthenticationMissingError):
    """The runtime's own start check refuses each named profile, as the host check does when signed out."""
    out = set(profiles)
    runtime = provider.service.runtime
    original = getattr(runtime, "preflight_worker_profile", None)

    def preflight(profile, execution_mode="host"):
        if profile in out:
            raise error("synthetic sign-in unavailable", dependency_label="synthetic authentication")
        return original(profile, execution_mode) if original else None

    monkeypatch.setattr(runtime, "preflight_worker_profile", preflight, raising=False)
    return out


def _skips(store, record):
    return [json.loads(a["payload_json"]) for a in store.list_provider_activity(record["request_id"])
            if a["event_type"] == "route-skipped"]


def test_a_signed_out_primary_starts_the_turn_on_the_backup(tmp_path, monkeypatch):
    provider, store = _fixture(tmp_path, monkeypatch)
    _signed_out(provider, monkeypatch, "claude-code")

    record = provider.start(_turn(tmp_path))

    session, worker = _runs_by_profile(store, record)
    assert session["model_id"] == FALLBACK and worker["profile"] == "codex-cli"
    assert _worker_profiles(store) == ["codex-cli"]
    contract = provider._saved_completion_contract(record)
    assert contract["model"] == FALLBACK and contract["requested_model"] == PRIMARY
    [skip] = _skips(store, record)
    assert skip["failureClass"] == "provider_auth_missing" and skip["requestedModel"] == PRIMARY
    assert skip["fallbackProfile"] == "codex-cli" and skip["decidedBeforeAdmission"] is True
    assert skip["cooldownUntil"] == ""


def test_a_conversation_already_on_its_backup_keeps_that_worker_while_the_primary_is_signed_out(tmp_path, monkeypatch):
    """The live case: an earlier turn moved to the backup; the primary is now signed out. Each turn keeps
    the backup's session and Worker instead of replacing it with a primary Worker that cannot run."""
    provider, store = _fixture(tmp_path, monkeypatch)
    _cool(provider, store, PRIMARY)
    earlier = provider.start(_turn(tmp_path))
    store.update_run(earlier["run_id"], state="completed", output_text="Done.")
    with store._connect() as conn:
        conn.execute("DELETE FROM provider_route_health")
    _signed_out(provider, monkeypatch, "claude-code")

    records = []
    for message_id in ("message-b", "message-c"):
        record = provider.start(_turn(tmp_path, message_id=message_id))
        store.update_run(record["run_id"], state="completed", output_text="Done.")
        records.append(record)

    first_session, first_worker = _runs_by_profile(store, earlier)
    for record in records:
        session, worker = _runs_by_profile(store, record)
        assert session["session_id"] == first_session["session_id"]
        assert worker["worker_id"] == first_worker["worker_id"] and worker["state"] != "terminated"
        assert _skips(store, record)[0]["failureClass"] == "provider_auth_missing"
    assert _worker_profiles(store) == ["codex-cli"]


def test_signing_back_in_returns_the_next_turn_to_the_primary(tmp_path, monkeypatch):
    provider, store = _fixture(tmp_path, monkeypatch)
    out = _signed_out(provider, monkeypatch, "claude-code")
    first = provider.start(_turn(tmp_path))
    store.update_run(first["run_id"], state="completed", output_text="Done.")
    out.clear()

    later = provider.start(_turn(tmp_path, message_id="message-b"))

    assert provider._saved_completion_contract(later)["model"] == PRIMARY
    assert later["fallback_model_id"] == FALLBACK and not _skips(store, later)


def test_the_same_turn_sent_again_after_signing_in_returns_the_accepted_request(tmp_path, monkeypatch):
    provider, store = _fixture(tmp_path, monkeypatch)
    out = _signed_out(provider, monkeypatch, "claude-code")
    first = provider.start(_turn(tmp_path))
    out.clear()

    again = provider.start(_turn(tmp_path))

    assert again["request_id"] == first["request_id"] and again["run_id"] == first["run_id"]
    assert provider._saved_completion_contract(again)["model"] == FALLBACK
    assert len(_skips(store, first)) == 1


def test_when_the_backup_cannot_start_either_the_primary_sign_in_error_surfaces(tmp_path, monkeypatch):
    provider, store = _fixture(tmp_path, monkeypatch)
    _signed_out(provider, monkeypatch, "claude-code", "codex-cli")

    with pytest.raises(ProviderAuthenticationMissingError):
        provider.start(_turn(tmp_path))

    assert _worker_profiles(store) == []


def test_a_cooling_backup_keeps_the_signed_out_primary_and_its_sign_in_error(tmp_path, monkeypatch):
    provider, store = _fixture(tmp_path, monkeypatch)
    _cool(provider, store, FALLBACK)
    _signed_out(provider, monkeypatch, "claude-code")

    with pytest.raises(ProviderAuthenticationMissingError):
        provider.start(_turn(tmp_path))


@pytest.mark.parametrize("case", ["no_fallback", "docker_origin", "other_refusal"])
def test_every_other_refused_primary_is_left_to_the_ordinary_start_path(tmp_path, monkeypatch, case):
    provider, store = _fixture(tmp_path, monkeypatch)
    extra = {"allowed_ai_origin_scope": {"execution_mode": "docker"}} if case == "docker_origin" else {}
    error = RuntimeDependencyMissingError if case == "other_refusal" else ProviderAuthenticationMissingError
    _signed_out(provider, monkeypatch, "claude-code", error=error)
    turn = _turn(tmp_path, fallback="" if case == "no_fallback" else FALLBACK, **extra)

    admitted, skip = provider._admission_route(turn)

    assert admitted is turn and skip is None


def test_the_host_claude_check_refuses_a_signed_out_computer_with_the_typed_sign_in_code(tmp_path, monkeypatch):
    """The decision keys on this code: the real host check must give it when Claude Code is signed out."""
    monkeypatch.setenv("WPR_CLAUDE_CODE_ENABLE_CHROME", "0")
    monkeypatch.delenv("WPR_CLAUDE_CODE_EFFORT", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr("workers_projects_runtime.profile_runtime.sys.platform", "darwin")
    monkeypatch.setattr("workers_projects_runtime.profile_runtime.shutil.which", lambda binary: f"/usr/bin/{binary}")
    monkeypatch.setattr("workers_projects_runtime.profile_runtime.host_runtime_requirement_issue", lambda *a, **k: None)

    def fake_run(command, **kwargs):
        if command[:2] == ["security", "find-generic-password"]:
            return subprocess.CompletedProcess(command, returncode=44, stdout="", stderr="")
        assert command[1:3] == ["auth", "status"]
        return subprocess.CompletedProcess(
            command, returncode=1, stdout=json.dumps({"loggedIn": False, "authMethod": "none"}), stderr="")

    monkeypatch.setattr("workers_projects_runtime.profile_runtime.subprocess.run", fake_run)
    runtime = HostClaudeCodeRuntime(base_dir=str(tmp_path / "private-state"))

    with pytest.raises(ProviderAuthenticationMissingError) as refused:
        runtime.preflight_worker_profile("claude-code", "host")

    assert refused.value.code == "provider_auth_missing"
