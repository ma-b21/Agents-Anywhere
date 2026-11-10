from __future__ import annotations

import asyncio
import copy
import json

import pytest
from test_opencode_client import fixture
from test_opencode_identity import MemoryKV, admitted

from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.sessions import (
    MAX_SESSION_TEXT,
    MAX_TIMESTAMP_MS,
    model_selection_id,
    parse_native_session,
    project_session_meta,
)
from connector.runtimes.opencode.state import ActivityObservation, project_session_state


def raw(name="session.failed"):
    return fixture(name)["response"]["json"]["data"]


def project(value, activity=None):
    if activity is None:
        activity = ActivityObservation(False, 0, False, True)

    async def run():
        identity, source, _ = await admitted(MemoryKV())
        native = parse_native_session(value)
        kwargs = {"identity": identity, "source": source, "runtime_id": "rti_fixture"}
        return (
            native,
            project_session_meta(native, **kwargs),
            project_session_state(native, activity, **kwargs),
        )

    return asyncio.run(run())


def test_pinned_session_projects_cwd_failure_and_independent_agent_model():
    native, meta, state = project(raw())
    assert meta.external_session_id == native.native_id == "ses_fixture_a"
    assert meta.cwd == "/fixture/workspace/项目"
    assert meta.ordering_time == "2023-11-14T22:13:20.300+00:00"
    assert meta.source_state.availability == "available"
    assert meta.runtime_id == state.runtime_id == "rti_fixture"
    assert meta.session_id == state.session_id
    assert (
        state.status == "error" and state.error["code"] == "opencode_execution_failed"
    )
    assert state.selections == {
        "agent": "plan",
        "model": model_selection_id("fixture-provider", "fixture-model", "fast"),
    }
    assert "permission" not in state.selections
    assert "turnId" not in state.metadata and "executionID" not in state.metadata


def test_native_metadata_permissions_credentials_never_enter_projection():
    value = raw()
    value["metadata"] = {"hidden": "synthetic-secret"}
    value["permissions"] = {"synthetic-secret": "allow"}
    value["password"] = "synthetic-secret"
    before = copy.deepcopy(value)
    native, meta, state = project(value)
    assert "synthetic-secret" not in repr((native, meta, state))
    assert value == before
    assert len(native.revision) == 64


def test_archived_children_are_projected_not_filtered_even_archived_at_zero():
    value = raw()
    value["time"]["archived"] = 0
    value["parentID"] = "ses_parent"
    _, meta, _ = project(value)
    assert meta.source_state.availability == "archived"
    assert meta.metadata["nativeParentId"] == "ses_parent"
    assert meta.metadata["nativeArchivedAt"] == 0


def test_multiline_title_is_not_treated_as_an_identifier():
    data = raw()
    data["title"] = "第一行\r\n第二行\t标题"
    _, meta, _ = project(data)
    assert meta.title == data["title"]
    data["id"] = "ses_bad\nidentifier"
    with pytest.raises(OpenCodeProtocolError):
        parse_native_session(data)


def test_stable_identity_and_generation_fence():
    async def run():
        identity, source, _ = await admitted(MemoryKV())
        native = parse_native_session(raw())
        kwargs = {"identity": identity, "source": source, "runtime_id": "rti_fixture"}
        first = project_session_meta(native, **kwargs)
        changed = raw()
        changed["title"] = "Renamed"
        second = project_session_meta(parse_native_session(changed), **kwargs)
        assert first.session_id == second.session_id
        assert first.metadata["nativeRevision"] != second.metadata["nativeRevision"]
        other, new_source, _ = await admitted(MemoryKV())
        third = project_session_meta(
            native, identity=other, source=new_source, runtime_id="rti_fixture"
        )
        assert first.session_id != third.session_id
        identity.fence()
        with pytest.raises(SourceIdentityError):
            project_session_meta(native, **kwargs)
        with pytest.raises(SourceIdentityError):
            project_session_state(native, ActivityObservation(), **kwargs)

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,value",
    [
        ("busy", True),
        ("idle", None),
        ("updated", float("nan")),
        ("created", float("inf")),
        ("created", -1),
        ("updated", 10**1000),
        ("archived", MAX_TIMESTAMP_MS + 1),
    ],
)
def test_invalid_timestamps_fail_safely(field, value):
    data = raw()
    data["time"][field] = value
    with pytest.raises(OpenCodeProtocolError) as caught:
        parse_native_session(data)
    assert caught.value.__context__ is None and caught.value.__cause__ is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update(id="other"),
        lambda value: value.update(outcome="completed"),
        lambda value: value.update(outcome=[]),
        lambda value: value.update(location=None),
        lambda value: value.update(model=[]),
        lambda value: value["model"].update(variant=None),
        lambda value: value.update(title="x" * (MAX_SESSION_TEXT + 1)),
        lambda value: value.update(title="\ud800"),
        lambda value: value.update(parentID="not-session"),
        lambda value: value.update(agent=True),
    ],
)
def test_malformed_used_fields_are_not_silently_dropped(mutate):
    data = raw()
    mutate(data)
    with pytest.raises(OpenCodeProtocolError):
        parse_native_session(data)


def test_detail_envelope_wrong_binding_and_fractional_timestamps():
    with pytest.raises(OpenCodeProtocolError):
        parse_native_session({"data": raw()})
    with pytest.raises(OpenCodeProtocolError):
        parse_native_session(raw(), expected_id="ses_other")
    data = raw()
    data["time"]["updated"] = 0.125
    _, meta, _ = project(data)
    assert meta.ordering_time == "1970-01-01T00:00:00.000+00:00"
    assert meta.metadata["nativeStamp"]["updated"] == 0.125


def test_model_tuple_does_not_collide_on_delimiters_missing_variant_or_unicode():
    tuples = [
        ("a/b", "c", None),
        ("a", "b/c", None),
        ("a", "b", "c"),
        ("a", "b", None),
        ("中", "文", "高"),
    ]
    encoded = [model_selection_id(*value) for value in tuples]
    assert len(set(encoded)) == len(tuples)
    assert [json.loads(value.removeprefix("opencode-model:")) for value in encoded] == [
        list(value) for value in tuples
    ]


@pytest.mark.parametrize(
    "activity",
    [
        ActivityObservation(),
        ActivityObservation(False, 0, False, False),
        ActivityObservation(None, 0, False, True),
        ActivityObservation(False, None, False, True),
        ActivityObservation(False, 0, None, True),
    ],
)
def test_incomplete_or_dirty_window_never_fabricates_terminal_state(activity):
    _, _, state = project(raw(), activity)
    assert state.status == "disconnected"
    assert state.status_reason == "opencode_state_uncertain"
    assert state.metadata["stateCalibrated"] is False
    assert state.error is None


@pytest.mark.parametrize("active", [False, True])
def test_old_idle_and_outcome_cannot_override_new_busy(active):
    _, _, state = project(
        raw("session.running_with_old_idle"),
        ActivityObservation(active, 0, False, True),
    )
    assert state.status == "running" and state.error is None


@pytest.mark.parametrize(
    "active,inbox,blocking,expected",
    [
        (False, 0, True, "waiting_approval"),
        (True, 3, True, "waiting_approval"),
        (True, 3, False, "running"),
        (False, 3, False, "pending"),
        (False, 0, False, "error"),
    ],
)
def test_pending_active_inbox_take_priority_over_historical_failure(
    active, inbox, blocking, expected
):
    _, _, state = project(raw(), ActivityObservation(active, inbox, blocking, True))
    assert state.status == expected
    if expected != "error":
        assert state.error is None


@pytest.mark.parametrize("outcome", ["succeeded", "interrupted", None])
def test_terminal_and_never_started_sessions_are_idle(outcome):
    data = raw()
    if outcome is None:
        data.pop("outcome")
        data["time"].pop("busy")
        data["time"].pop("idle")
    else:
        data["outcome"] = outcome
    _, _, state = project(data)
    assert state.status == "idle" and state.error is None


def test_unanchored_outcome_without_idle_is_uncertain():
    data = raw()
    data["time"].pop("busy")
    data["time"].pop("idle")
    _, _, state = project(data)
    assert state.status == "disconnected"
    assert state.metadata["stateCalibrated"] is False


@pytest.mark.parametrize("outcome", ["failed", "succeeded", "interrupted", None])
@pytest.mark.parametrize(
    "active,inbox,blocking,expected",
    [
        (False, 0, False, "disconnected"),
        (True, 0, False, "running"),
        (False, 2, False, "pending"),
        (False, 0, True, "waiting_approval"),
    ],
)
def test_equal_millisecond_stamps_never_prove_execution_completed(
    outcome, active, inbox, blocking, expected
):
    data = raw()
    data["time"]["busy"] = data["time"]["idle"]
    if outcome is None:
        data.pop("outcome")
    else:
        data["outcome"] = outcome
    _, _, state = project(data, ActivityObservation(active, inbox, blocking, True))
    assert state.status == expected
    assert state.error is None
    assert state.metadata["stateCalibrated"] is (expected != "disconnected")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"active": 1},
        {"blocking_pending": "false"},
        {"inbox_count": True},
        {"inbox_count": -1},
        {"inbox_count": 100001},
        {"stable_window": 1},
    ],
)
def test_invalid_activity_facts_fail_closed(kwargs):
    with pytest.raises(OpenCodeProtocolError):
        ActivityObservation(**kwargs)
