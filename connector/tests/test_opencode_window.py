from __future__ import annotations

import json
from dataclasses import replace

import pytest

from connector.runtimes.opencode.errors import (
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.window import (
    BufferedEvent,
    LiveEventWindow,
    WindowLimits,
    WindowTicket,
)


def event(text="hello"):
    return {"type": "session.text.delta", "data": {"text": text}}


def opened(**limits):
    window = LiveEventWindow(WindowLimits(**limits))
    window.open()
    return window


def clean(window):
    for session in window.dirty_sessions:
        assert window.mark_session_reconciled(window.begin_session(session))
    assert window.mark_inventory_reconciled(window.begin_inventory())
    assert not window.runtime_dirty


@pytest.mark.parametrize("method", ["begin_session", "begin_inventory", "append"])
def test_no_calibration_before_established_subscription(method):
    window = LiveEventWindow()
    with pytest.raises(OpenCodeTransportError):
        if method == "begin_session":
            window.begin_session("ses1")
        elif method == "append":
            window.append(event(), session_id="ses1")
        else:
            window.begin_inventory()
    assert window.runtime_dirty and not window.connected


def test_session_local_event_invalidates_own_ticket_and_global_inventory():
    window = opened()
    clean(window)
    own = window.begin_session("ses1")
    other = window.begin_session("ses2")
    inventory = window.begin_inventory()
    assert window.append(event(), session_id="ses1")
    assert not window.runtime_dirty  # Session dirtiness is not a full rebase.
    assert not window.is_current(own)
    assert window.is_current(other)
    assert not window.is_current(inventory)
    assert not window.mark_session_reconciled(own)
    assert window.dirty_sessions == ("ses1", "ses2")
    assert window.mark_session_reconciled(other)
    assert window.dirty_sessions == ("ses1",)
    clean(window)


def test_pop_detaches_and_releases_queue_but_does_not_clear_dirty():
    window = opened()
    value = event("private-prompt")
    assert window.append(value, session_id="ses1")
    size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
    assert window.buffered_bytes == size and window.buffered_events == 1
    value["data"]["text"] = "changed"
    buffered = window.pop()
    assert buffered is not None and buffered.session_id == "ses1"
    assert "private-prompt" not in repr(buffered)
    decoded = buffered.decode()
    decoded["data"]["text"] = "changed again"
    assert buffered.decode()["data"]["text"] == "private-prompt"
    assert window.pop() is None
    assert window.buffered_bytes == window.buffered_events == 0
    assert window.dirty_sessions == ("ses1",)
    assert not window.mark_inventory_reconciled(window.begin_inventory())


def test_equal_but_forged_ticket_and_old_aba_ack_cannot_clear_dirty():
    window = opened()
    first = window.begin_session("ses1")
    assert not window.is_current(replace(first))
    assert not window.mark_session_reconciled(replace(first))
    assert window.mark_session_reconciled(first)
    assert not window.is_current(first)
    assert window.append(event(), session_id="ses1")
    second = window.begin_session("ses1")
    assert not window.mark_session_reconciled(first)
    assert window.dirty_sessions == ("ses1",)
    assert window.mark_session_reconciled(second)
    assert window.dirty_sessions == ()


def test_second_scope_ticket_invalidates_first_and_inventory_type_is_distinct():
    window = opened()
    first = window.begin_session("ses1")
    second = window.begin_session("ses1")
    inventory = window.begin_inventory()
    assert not window.is_current(first) and window.is_current(second)
    assert not window.mark_session_reconciled(inventory)
    assert not window.mark_inventory_reconciled(second)
    assert not window.mark_inventory_reconciled(inventory)
    assert window.mark_session_reconciled(second)
    assert window.mark_inventory_reconciled(inventory)
    assert not window.mark_inventory_reconciled(inventory)


def test_second_inventory_ticket_invalidates_first():
    window = opened()
    first = window.begin_inventory()
    second = window.begin_inventory()
    assert not window.mark_inventory_reconciled(first)
    assert window.mark_inventory_reconciled(second)


def test_ticket_lru_is_bounded_and_eviction_does_not_erase_dirty():
    window = opened()
    first = window.begin_session("ses0")
    for i in range(1, 32):
        window.begin_session(f"ses{i}")
    assert window.ticket_count == 32 and window.is_current(first)
    refreshed = window.begin_session("ses0")
    old_second = window._tickets["ses1"]
    window.begin_session("ses32")
    assert window.ticket_count == 32
    assert not window.is_current(first) and not window.is_current(old_second)
    assert window.is_current(refreshed)
    assert len(window.dirty_sessions) == 33
    assert "ses1" in window.dirty_sessions
    clean(window)
    assert window.ticket_count == 0


@pytest.mark.parametrize("by", ["event", "read"])
def test_dirty_cap_promotes_full_rebase_without_unbounded_session_versions(by):
    window = opened()
    clean(window)
    old = window.begin_session("ses0")
    for i in range(1, 1024):
        assert window.append(event(), session_id=f"ses{i}")
    assert len(window.dirty_sessions) == 1024
    epoch = window.epoch
    if by == "event":
        assert window.append(event(), session_id="ses1024")
        assert window.buffered_events == 1
    else:
        assert window.is_current(window.begin_session("ses1024"))
        assert window.buffered_events == 0
    assert window.runtime_dirty and window.epoch == epoch + 1
    assert window.dirty_sessions == ("ses1024",)
    assert not window.is_current(old)


def test_event_count_overflow_drops_current_and_requires_full_rebase():
    window = opened(max_events=2)
    clean(window)
    assert window.append(event(), session_id="ses1")
    assert window.append(event(), session_id="ses1")
    old = window.begin_session("ses1")
    epoch = window.epoch
    assert not window.append(event("lost"), session_id="ses1")
    assert window.epoch == epoch + 1 and window.runtime_dirty
    assert not window.is_current(old)
    assert window.buffered_bytes == window.buffered_events == 0
    assert window.dirty_sessions == ()
    assert window.append(event("next"), session_id="ses1")
    assert window.pop().decode()["data"]["text"] == "next"


def test_byte_budget_exact_boundary_and_utf8_not_character_count():
    payload = event("中文")
    size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())
    window = opened(max_bytes=2 * size)
    assert window.append(payload, session_id="ses1")
    assert window.append(payload, session_id="ses1")
    assert window.buffered_bytes == 2 * size
    assert not window.append(payload, session_id="ses1")
    assert window.runtime_dirty and window.buffered_bytes == 0


def test_single_event_budget_exact_boundary_and_oversize_after_clean():
    payload = event("中文")
    size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())
    window = opened(max_event_bytes=size)
    assert window.append(payload, session_id="ses1")
    clean(window)
    assert not window.append(event("中文x"), session_id="ses1")
    assert window.runtime_dirty and window.buffered_events == 0


def test_aggregate_budget_can_be_smaller_than_single_event_budget():
    window = opened(max_bytes=1)
    assert not window.append(event(), session_id="ses1")
    assert window.runtime_dirty and window.buffered_events == 0


def test_global_unknown_event_fences_all_and_retains_only_current_event():
    window = opened()
    clean(window)
    assert window.append(event(), session_id="ses1")
    old = window.begin_session("ses1")
    inventory = window.begin_inventory()
    unknown = {"type": "future.unknown", "data": {"secret": "not-logged"}}
    assert window.append(unknown, session_id=None)
    assert window.runtime_dirty and window.dirty_sessions == ()
    assert not window.is_current(old) and not window.is_current(inventory)
    assert window.buffered_events == 1
    assert window.pop().decode() == unknown
    # Caller must perform full native rebase before acknowledging this ticket.
    assert window.mark_inventory_reconciled(window.begin_inventory())


@pytest.mark.parametrize("reset", ["close", "open", "require_runtime_reconcile"])
def test_lifecycle_reset_invalidates_old_ack_and_releases_all_owned_buffers(reset):
    window = opened()
    assert window.append(event(), session_id="ses1")
    session = window.begin_session("ses1")
    inventory = window.begin_inventory()
    epoch = window.epoch
    getattr(window, reset)()
    assert window.epoch == epoch + 1 and window.runtime_dirty
    assert window.connected == (reset != "close")
    assert window.buffered_events == window.buffered_bytes == window.ticket_count == 0
    assert window.dirty_sessions == ()
    assert not window.mark_session_reconciled(session)
    assert not window.mark_inventory_reconciled(inventory)
    if reset == "close":
        window.require_runtime_reconcile()
        assert not window.connected
        window.open()
    clean(window)
    assert not window.is_current(session)


@pytest.mark.parametrize(
    "value",
    [
        {},
        [],
        {"type": ""},
        {"type": "x"},
        {"type": 1, "data": {}},
        {"type": "x", "data": float("nan")},
        {"type": "x", "data": float("inf")},
        {"type": "x", "data": "\ud800"},
        {"type": "x", "data": {"private-prompt": object()}},
        {"type": "x", "data": 10**5000},
        {"type": "x", "data": {1: "a", "1": "b"}},
    ],
)
def test_invalid_json_is_sanitized_and_invalidates_existing_work(value):
    window = opened()
    ticket = window.begin_session("ses1")
    with pytest.raises(OpenCodeProtocolError) as caught:
        window.append(value, session_id="ses1")
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert "private-prompt" not in repr(caught.value)
    assert not window.is_current(ticket) and window.runtime_dirty
    assert window.buffered_bytes == window.buffered_events == 0


def test_depth_and_circular_reference_fail_safely():
    deep = event()
    nested = deep
    for _ in range(129):
        nested["nested"] = {}
        nested = nested["nested"]
    circular = event()
    circular["data"] = circular
    for value in (deep, circular):
        window = opened()
        with pytest.raises(OpenCodeProtocolError) as caught:
            window.append(value, session_id="ses1")
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert window.buffered_events == 0


@pytest.mark.parametrize(
    "native_id", ["", "other", "ses\n", "ses\ud800", 1, [], "ses" + "x" * 512]
)
def test_invalid_scope_cannot_leave_old_calibration_valid(native_id):
    window = opened()
    ticket = window.begin_session("ses1")
    with pytest.raises(OpenCodeProtocolError):
        window.append(event(), session_id=native_id)
    assert not window.is_current(ticket) and window.runtime_dirty
    with pytest.raises(OpenCodeProtocolError):
        window.begin_session(native_id)


@pytest.mark.parametrize(
    "ticket", [None, object(), WindowTicket(1, 1, []), WindowTicket(1, 1, "ses1")]
)
def test_unregistered_ticket_is_not_a_completion_credential(ticket):
    window = opened()
    window.begin_session("ses1")
    assert not window.is_current(ticket)
    assert not window.mark_session_reconciled(ticket)
    assert not window.mark_inventory_reconciled(ticket)


@pytest.mark.parametrize(
    "name",
    ["max_events", "max_bytes", "max_event_bytes", "max_dirty_sessions", "max_tickets"],
)
@pytest.mark.parametrize("value", [0, -1, True, 1.0, "1", 10**12])
def test_limits_can_only_lower_positive_hard_caps(name, value):
    with pytest.raises(ValueError):
        WindowLimits(**{name: value})


def test_many_clean_sessions_do_not_leave_historical_ticket_or_dirty_tables():
    window = opened()
    for i in range(3000):
        ticket = window.begin_session(f"ses{i}")
        assert window.mark_session_reconciled(ticket)
    assert window.ticket_count == 0 and window.dirty_sessions == ()
    clean(window)
    assert window.buffered_bytes == window.buffered_events == 0


def test_inventory_completion_releases_consumed_and_unconsumed_event_bytes():
    window = opened()
    assert window.append(event(), session_id="ses1")
    assert window.mark_session_reconciled(window.begin_session("ses1"))
    assert window.buffered_events == 1
    inventory = window.begin_inventory()
    assert window.mark_inventory_reconciled(inventory)
    assert window.buffered_bytes == window.buffered_events == 0
    assert not window.runtime_dirty


def test_buffered_event_decode_rejects_manually_forged_non_object_payload():
    with pytest.raises(OpenCodeProtocolError):
        BufferedEvent(None, b"[]").decode()


def test_inventory_invalidation_only_withdraws_original_without_touching_session_work():
    window = opened()
    clean(window)
    proof = window.seal_session(window.begin_session("ses_clean"))
    window.append(event(), session_id="ses_dirty")
    active = window.begin_session("ses_active")
    inventory = window.begin_inventory()
    before = (
        window.epoch,
        window._serial,
        window.buffered_events,
        window.buffered_bytes,
        window.dirty_sessions,
    )
    assert window.invalidate_inventory(inventory)
    assert window.runtime_dirty and not window.is_current(inventory)
    assert window.is_sealed(proof) and window.is_current(active)
    assert before == (
        window.epoch,
        window._serial,
        window.buffered_events,
        window.buffered_bytes,
        window.dirty_sessions,
    )


@pytest.mark.parametrize(
    "kind", ["copy", "stale", "foreign", "session", "none", "object", "malformed"]
)
def test_inventory_invalidation_cannot_revoke_replacement_or_change_clean_state(kind):
    window = opened()
    clean(window)
    stale = window.begin_inventory()
    current = window.begin_inventory()
    other = opened()
    candidates = {
        "copy": replace(current),
        "stale": stale,
        "foreign": other.begin_inventory(),
        "session": window.begin_session("ses_active"),
        "none": None,
        "object": object(),
        "malformed": WindowTicket(window.epoch, current.serial, []),
    }
    before = (
        window.runtime_dirty,
        window.epoch,
        window._serial,
        window.dirty_sessions,
        window.ticket_count,
    )
    assert not window.invalidate_inventory(candidates[kind])
    assert window.is_current(current)
    assert before == (
        window.runtime_dirty,
        window.epoch,
        window._serial,
        window.dirty_sessions,
        window.ticket_count,
    )
