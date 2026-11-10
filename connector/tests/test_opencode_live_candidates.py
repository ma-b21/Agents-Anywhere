"""Pure candidate facts only: no native service, source proof or publication."""

from __future__ import annotations

import copy
import dataclasses
import random
import weakref

import pytest

from connector.runtimes.opencode.live_candidates import (
    CandidateLimits,
    CandidateStep,
    LiveCandidateStore,
)


def prepared(**limits):
    store = LiveCandidateStore(CandidateLimits(**limits))
    handle = store.start_step("ses_one", "msg_one")
    assert handle is not None
    assert store.start_part(handle, "text", 0)
    return store, handle


def part(store, handle, index=0):
    return store.snapshot(handle).parts[index]


def assert_empty(store):
    assert (
        store.session_count,
        store.key_count,
        store.buffered_bytes,
        store.buffered_chunks,
    ) == (0, 0, 0, 0)


def test_interleaved_typed_ordinals_are_candidates_not_timeline_layout():
    store, step = prepared()
    assert store.start_part(step, "reasoning", 0)
    assert store.append_delta(step, "text", 0, "你\n")
    assert store.append_delta(step, "reasoning", 0, "思考")
    assert store.start_part(step, "text", 1)
    assert store.append_delta(step, "text", 1, "second")
    assert store.append_delta(step, "text", 0, "好")
    snapshot = store.snapshot(step)
    assert snapshot.provisional is True
    assert snapshot.version == 7
    assert [
        (p.kind, p.ordinal, p.text, p.ended, p.version) for p in snapshot.parts
    ] == [
        ("text", 0, "你\n好", False, 3),
        ("reasoning", 0, "思考", False, 2),
        ("text", 1, "second", False, 2),
    ]
    assert not hasattr(snapshot, "complete")
    assert not hasattr(snapshot, "order_seq")
    assert store.buffered_bytes == len("你\n好思考second".encode())


@pytest.mark.parametrize("ending", ["", "a", "totally different", "abc", "中文\t\n"])
def test_end_is_full_replacement_including_empty_shorter_nonprefix(ending):
    store, step = prepared()
    assert store.append_delta(step, "text", 0, "a")
    assert store.append_delta(step, "text", 0, "bc")
    before = store.snapshot(step)
    assert store.end_part(step, "text", 0, ending)
    assert part(store, step).text == ending
    assert part(store, step).ended is True
    assert part(store, step).version == 4
    assert store.snapshot(step).version == before.version + 1
    assert store.snapshot(step).provisional is True  # End is not a durable proof.
    assert store.buffered_bytes == len(ending.encode())
    assert store.buffered_chunks == int(bool(ending))
    assert before.parts[0].text == "abc"


def test_empty_deltas_do_not_churn_but_empty_end_changes_state():
    store, step = prepared()
    before = store.snapshot(step)
    for _ in range(10000):
        assert store.append_delta(step, "text", 0, "")
    assert store.snapshot(step) == before
    assert store.buffered_chunks == store.buffered_bytes == 0
    assert store.end_part(step, "text", 0, "")
    assert store.snapshot(step).version == before.version + 1
    assert part(store, step).version == 2


@pytest.mark.parametrize("after", ["delta", "start", "end"])
def test_post_end_facts_retire_entire_step_and_cannot_rebuild_suffix(after):
    store, step = prepared()
    assert store.start_part(step, "reasoning", 0)
    assert store.append_delta(step, "reasoning", 0, "secret")
    assert store.end_part(step, "text", 0, "")
    if after == "delta":
        assert not store.append_delta(step, "text", 0, "suffix")
    elif after == "start":
        assert not store.start_part(step, "text", 0)
    else:
        assert not store.end_part(step, "text", 0, "other")
    assert_empty(store)
    assert not store.append_delta(step, "reasoning", 0, "tail")
    assert not store.end_part(step, "text", 0, "full")
    assert store.snapshot(step) is None


@pytest.mark.parametrize(
    "kind,ordinal",
    [
        ("text", 1),
        ("text", True),
        ("text", -1),
        ("text", 0.0),
        ("text", "0"),
        ("text", 64),
        ("text", 10**400),
        ("tool", 0),
        (None, 0),
        ([], 0),
        ({}, 0),
    ],
    ids=[
        "missing",
        "bool",
        "negative",
        "float",
        "string",
        "cap",
        "huge",
        "tool",
        "null",
        "list",
        "map",
    ],
)
@pytest.mark.parametrize("operation", ["start", "delta", "end"])
def test_missing_or_bad_part_fact_retires_target_only(kind, ordinal, operation):
    store, step = prepared()
    other = store.start_step("ses_other", "msg_other")
    assert store.start_part(other, "text", 0)
    assert store.append_delta(other, "text", 0, "keep")
    if operation == "start":
        # Existing text0: text1 is a valid new start, so force a skipped ordinal.
        if kind == "text" and type(ordinal) is int and ordinal == 1:
            ordinal = 2
        result = store.start_part(step, kind, ordinal)
    elif operation == "delta":
        result = store.append_delta(step, kind, ordinal, "bad")
    else:
        result = store.end_part(step, kind, ordinal, "bad")
    assert result is False
    assert store.snapshot(step) is None
    assert part(store, other).text == "keep"
    assert store.session_count == store.key_count == store.buffered_chunks == 1
    assert store.buffered_bytes == 4


@pytest.mark.parametrize("operation", ["delta", "end"])
@pytest.mark.parametrize(
    "bad",
    [None, 1, True, [], {}, b"bytes", "\ud800", "x" * 65537],
    ids=["null", "int", "bool", "list", "map", "bytes", "surrogate", "large"],
)
def test_bad_body_refuses_and_releases_without_retaining_input(operation, bad):
    store, step = prepared()
    assert store.append_delta(step, "text", 0, "private")
    method = store.append_delta if operation == "delta" else store.end_part
    assert method(step, "text", 0, bad) is False
    assert_empty(store)


def test_bodies_snapshots_and_handles_have_no_content_in_repr_and_are_immutable():
    store, step = prepared()
    assert store.append_delta(step, "text", 0, "private-prompt")
    snapshot = store.snapshot(step)
    for value in (step, snapshot, snapshot.parts[0], store):
        assert "private-prompt" not in repr(value)
        assert "msg_one" not in repr(value)
        assert "ses_one" not in repr(value)
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.parts[0].text = "modified"
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.provisional = False
    assert store.append_delta(step, "text", 0, "-later")
    assert snapshot.parts[0].text == "private-prompt"
    store.reset()
    assert snapshot.parts[0].text == "private-prompt"
    assert_empty(store)


@pytest.mark.parametrize("mode", ["copy", "construct", "foreign", "invalid"])
def test_only_original_handle_can_mutate_or_release_current_step(mode):
    store, step = prepared()
    if mode == "copy":
        stale = copy.copy(step)
    elif mode == "construct":
        stale = CandidateStep(step.session_id, step.message_id)
    elif mode == "foreign":
        stale = LiveCandidateStore().start_step(step.session_id, step.message_id)
    else:
        stale = None
    before = store.snapshot(step)
    assert not store.start_part(stale, "reasoning", 0)
    assert not store.append_delta(stale, "text", 0, "bad")
    assert not store.end_part(stale, "text", 0, "bad")
    assert not store.release(stale)
    assert store.snapshot(stale) is None
    assert store.snapshot(step) == before


def test_repeated_step_start_retires_without_automatic_readmission():
    store, old = prepared()
    assert store.append_delta(old, "text", 0, "old")
    assert store.start_step(old.session_id, "msg_new") is None
    assert_empty(store)
    # Represents a new explicit caller admission after its own revalidation.
    current = store.start_step(old.session_id, "msg_new")
    assert store.start_part(current, "text", 0)
    assert store.append_delta(current, "text", 0, "new")
    assert not store.release(old)
    assert not store.end_part(old, "text", 0, "late-old")
    assert not store.start_part(old, "text", 0)
    assert part(store, current).text == "new"


@pytest.mark.parametrize("release", ["reset", "release", "overflow"])
def test_all_retirement_paths_fence_old_handle_without_tombstone_table(release):
    store, old = prepared(max_key_bytes=3)
    assert store.append_delta(old, "text", 0, "old")
    if release == "reset":
        store.reset()
    elif release == "release":
        assert store.release(old)
    else:
        assert not store.append_delta(old, "text", 0, "!")
    assert_empty(store)
    current = store.start_step("ses_one", "msg_one")
    assert current is not old
    assert store.start_part(current, "text", 0)
    assert store.append_delta(current, "text", 0, "new")
    assert not store.release(old)
    assert not store.append_delta(old, "text", 0, "x")
    assert part(store, current).text == "new"


def test_session_capacity_refuses_new_without_evicting_existing():
    store = LiveCandidateStore()
    steps = [store.start_step(f"ses_{i}", f"msg_{i}") for i in range(4)]
    for step in steps:
        assert store.start_part(step, "text", 0)
        assert store.append_delta(step, "text", 0, "retained")
    assert store.start_step("ses_fifth", "msg_fifth") is None
    assert store.session_count == 4
    assert all(part(store, step).text == "retained" for step in steps)
    assert store.release(steps[0])
    assert not store.release(steps[0])
    assert store.start_step("ses_fifth", "msg_fifth") is not None


@pytest.mark.parametrize("budget", ["max_key_bytes", "max_session_bytes", "max_bytes"])
@pytest.mark.parametrize("operation", ["delta", "end"])
def test_utf8_exact_budget_boundary_and_overflow_retire_whole_step(budget, operation):
    store, step = prepared(**{budget: 6})
    assert store.append_delta(step, "text", 0, "中")
    assert store.append_delta(step, "text", 0, "文")
    assert store.buffered_bytes == 6
    if operation == "delta":
        assert not store.append_delta(step, "text", 0, "!")
    else:
        assert not store.end_part(step, "text", 0, "中文!")
    assert_empty(store)


@pytest.mark.parametrize(
    "budget", ["max_chunks_per_key", "max_chunks_per_session", "max_chunks"]
)
def test_exact_chunk_limits_empty_noop_and_nonempty_overflow(budget):
    store, step = prepared(**{budget: 2})
    for _ in range(2):
        assert store.append_delta(step, "text", 0, "中")
    assert store.append_delta(step, "text", 0, "")
    assert store.buffered_chunks == 2
    assert not store.append_delta(step, "text", 0, "x")
    assert_empty(store)


def test_key_budget_counts_empty_parts_and_allows_independent_typed_zero():
    store, step = prepared(max_keys_per_session=2)
    assert store.start_part(step, "reasoning", 0)
    assert store.key_count == 2
    assert not store.start_part(step, "text", 1)
    assert_empty(store)


@pytest.mark.parametrize("operation", ["delta", "end"])
@pytest.mark.parametrize(
    "budget", ["max_session_bytes", "max_bytes", "max_chunks_per_session", "max_chunks"]
)
def test_aggregate_budgets_span_keys_or_sessions_and_preserve_other_session(
    operation, budget
):
    is_chunks = "chunks" in budget
    store, step = prepared(**{budget: 2})
    assert store.append_delta(step, "text", 0, "a")
    other = None
    if budget in ("max_bytes", "max_chunks"):
        other = store.start_step("ses_other", "msg_other")
        assert store.start_part(other, "text", 0)
        assert store.append_delta(other, "text", 0, "b")
    else:
        assert store.start_part(step, "reasoning", 0)
        assert store.append_delta(step, "reasoning", 0, "b")
    if operation == "delta":
        assert not store.append_delta(step, "text", 0, "c")
    else:
        if is_chunks:
            # Ending a new empty key retains one body chunk as well.
            assert store.start_part(step, "text", 1)
            assert not store.end_part(step, "text", 1, "c")
        else:
            assert not store.end_part(step, "text", 0, "ac")
    assert store.snapshot(step) is None
    if other:
        assert part(store, other).text == "b"
        assert store.buffered_bytes == store.buffered_chunks == 1
    else:
        assert_empty(store)


def test_replacement_uses_total_minus_old_plus_new_and_frees_chunk_budget():
    store, step = prepared(max_bytes=3, max_chunks=3)
    for letter in "abc":
        assert store.append_delta(step, "text", 0, letter)
    assert store.end_part(step, "text", 0, "xy")
    assert store.buffered_bytes == 2 and store.buffered_chunks == 1
    assert store.start_part(step, "text", 1)
    assert store.append_delta(step, "text", 1, "z")
    assert store.buffered_bytes == 3 and store.buffered_chunks == 2
    assert store.end_part(step, "text", 1, "")
    assert store.buffered_bytes == 2 and store.buffered_chunks == 1
    assert store.release(step)
    assert_empty(store)


@pytest.mark.parametrize("field", [f.name for f in dataclasses.fields(CandidateLimits)])
@pytest.mark.parametrize("mode", ["zero", "negative", "bool", "float", "above"])
def test_limits_accept_only_positive_integers_with_fixed_ceilings(field, mode):
    value = {
        "zero": 0,
        "negative": -1,
        "bool": True,
        "float": 1.0,
        "above": getattr(CandidateLimits(), field) + 1,
    }[mode]
    with pytest.raises(ValueError, match="candidate budget"):
        CandidateLimits(**{field: value})


@pytest.mark.parametrize("bad", [False, 0, {}, 1, "bad"])
def test_invalid_limits_object_not_silently_replaced_with_defaults(bad):
    with pytest.raises(TypeError, match="candidate budget"):
        LiveCandidateStore(bad)


@pytest.mark.parametrize(
    "session,message",
    [
        ("bad", "msg_a"),
        ("ses_/bad", "msg_a"),
        ("ses_a", "bad"),
        ("ses_a", "msg_\ud800"),
        ("ses_a", "msg_" + "x" * 513),
        ([], "msg_a"),
        (None, "msg_a"),
        ("ses_a", {}),
    ],
    ids=["session", "route", "message", "unicode", "length", "list", "null", "map"],
)
def test_start_step_rejects_unbounded_or_invalid_native_ids(session, message):
    store = LiveCandidateStore()
    assert store.start_step(session, message) is None
    assert_empty(store)


def test_no_per_session_retention_after_thousands_of_short_lived_steps():
    store = LiveCandidateStore()
    for i in range(5000):
        step = store.start_step(f"ses_{i}", f"msg_{i}")
        assert store.start_part(step, "text", 0)
        assert store.append_delta(step, "text", 0, "临时")
        assert store.end_part(step, "text", 0, "")
        assert store.release(step)
    assert_empty(store)
    assert not store._steps  # No rejected-ID, invalid or tombstone registry.


def test_store_does_not_retain_snapshots():
    store, step = prepared()
    assert store.append_delta(step, "text", 0, "body")
    snapshot = store.snapshot(step)
    reference = weakref.ref(snapshot)
    del snapshot
    assert reference() is None
    assert store.release(step)
    assert_empty(store)


def test_real_default_key_and_chunk_limits_are_exact_and_bounded():
    store, step = prepared()
    for ordinal in range(1, 64):
        assert store.start_part(step, "text", ordinal)
    assert store.key_count == 64
    assert not store.start_part(step, "reasoning", 0)
    assert_empty(store)
    step = store.start_step("ses_one", "msg_next")
    assert store.start_part(step, "text", 0)
    for _ in range(4096):
        assert store.append_delta(step, "text", 0, "x")
    assert store.buffered_chunks == 4096
    assert not store.append_delta(step, "text", 0, "x")
    assert_empty(store)


def test_real_default_aggregate_chunk_limit_refuses_without_damaging_others():
    store = LiveCandidateStore()
    steps = []
    for session in range(4):
        step = store.start_step(f"ses_{session}", f"msg_{session}")
        steps.append(step)
        for ordinal in range(2):
            assert store.start_part(step, "text", ordinal)
            for _ in range(4096):
                assert store.append_delta(step, "text", ordinal, "x")
    assert store.buffered_chunks == store.buffered_bytes == 32768
    # New key itself has room, but session/global chunks are both exactly full.
    assert store.start_part(steps[-1], "text", 2)
    assert not store.append_delta(steps[-1], "text", 2, "x")
    assert store.session_count == 3
    assert store.buffered_chunks == store.buffered_bytes == 24576
    assert all(store.snapshot(step) is not None for step in steps[:-1])
    store.reset()
    assert_empty(store)


def test_real_default_utf8_body_limits_and_end_replacement_release():
    store = LiveCandidateStore()
    steps = []
    body = "中" * (65536 // 3) + "x"
    assert len(body.encode()) == 65536
    for session in range(4):
        step = store.start_step(f"ses_{session}", f"msg_{session}")
        steps.append(step)
        for ordinal in range(4):
            assert store.start_part(step, "reasoning", ordinal)
            assert store.append_delta(step, "reasoning", ordinal, body)
    assert store.buffered_bytes == 1024 * 1024
    assert store.buffered_chunks == 16
    assert store.end_part(steps[-1], "reasoning", 0, "")
    assert store.buffered_bytes == 15 * 65536
    assert store.start_part(steps[-1], "reasoning", 4)
    assert store.append_delta(steps[-1], "reasoning", 4, body)
    assert store.start_part(steps[-1], "reasoning", 5)
    assert not store.append_delta(steps[-1], "reasoning", 5, "!")
    assert store.session_count == 3
    assert store.buffered_bytes == 3 * 256 * 1024
    assert store.buffered_chunks == 12
    store.reset()
    assert_empty(store)


def test_seeded_mixed_operations_keep_accounting_exact_without_retaining_dead_steps():
    rng = random.Random(1446)
    store = LiveCandidateStore(
        CandidateLimits(
            max_key_bytes=32,
            max_session_bytes=48,
            max_bytes=96,
            max_chunks_per_key=4,
            max_chunks_per_session=6,
            max_chunks=12,
        )
    )
    handles = []  # Test-owned stale handles must not become store-owned state.
    for i in range(10000):
        operation = rng.randrange(7)
        if not handles or operation == 0:
            handle = store.start_step(f"ses_{rng.randrange(8)}", f"msg_{i}")
            if handle is not None:
                handles.append(handle)
        else:
            handle = rng.choice(handles[-20:])
            kind = rng.choice(["text", "reasoning"])
            ordinal = rng.randrange(3)
            if operation == 1:
                store.start_part(handle, kind, ordinal)
            elif operation in (2, 3):
                store.append_delta(
                    handle, kind, ordinal, rng.choice(["", "中", "a" * 16])
                )
            elif operation == 4:
                store.end_part(
                    handle, kind, ordinal, rng.choice(["", "不同", "x" * 33])
                )
            elif operation == 5:
                store.release(handle)
            else:
                store.reset()
        bodies = [p for step in store._steps.values() for p in step.parts.values()]
        assert store.buffered_chunks == sum(len(p.chunks) for p in bodies)
        assert store.buffered_bytes == sum(
            len("".join(p.chunks).encode()) for p in bodies
        )
        assert store.key_count == len(bodies)
        assert 0 <= store.buffered_chunks <= 12
        assert 0 <= store.buffered_bytes <= 96
        assert 0 <= store.session_count <= 4
    store.reset()
    assert_empty(store)
