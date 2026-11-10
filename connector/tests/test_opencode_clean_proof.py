from __future__ import annotations

import random
from collections import OrderedDict
from dataclasses import replace

import pytest
from test_opencode_window import event, opened

from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.window import (
    LiveEventWindow,
    SessionCleanProof,
)


def sealed(window, session="ses_one"):
    ticket = window.begin_session(session)
    proof = window.seal_session(ticket)
    assert isinstance(proof, SessionCleanProof) and window.is_sealed(proof)
    return ticket, proof


def test_seal_is_one_time_original_ticket_transfer_not_inventory_readiness():
    window = opened()
    ticket, proof = sealed(window)
    assert (proof.epoch, proof.serial, proof.session_id) == (
        ticket.epoch,
        ticket.serial,
        ticket.session_id,
    )
    assert not window.is_current(ticket)
    assert window.ticket_count == 0 and window.clean_proof_count == 1
    assert window.dirty_sessions == () and window.runtime_dirty
    assert window.seal_session(ticket) is None
    assert not window.mark_session_reconciled(ticket)
    assert not window.invalidate_session(ticket)
    assert window.is_sealed(proof)


@pytest.mark.parametrize(
    "kind", ["copy", "forged", "other_window", "inventory", "none", "text"]
)
def test_copied_forged_foreign_tokens_never_gain_or_revoke_authority(kind):
    window = opened()
    ticket = window.begin_session("ses_one")
    other_window = opened()
    other_ticket = other_window.begin_session("ses_one")
    invalid = {
        "copy": replace(ticket),
        "forged": replace(ticket, serial=ticket.serial + 10),
        "other_window": other_ticket,
        "inventory": window.begin_inventory(),
        "none": None,
        "text": "ses_one",
    }[kind]
    assert window.seal_session(invalid) is None
    assert not window.invalidate_session(invalid)
    assert window.is_current(ticket)
    proof = window.seal_session(ticket)
    assert proof is not None
    for invalid in (
        replace(proof),
        replace(proof, epoch=proof.epoch + 1),
        other_window.seal_session(other_ticket),
        None,
        "ses_one",
    ):
        assert not window.is_sealed(invalid)
        assert not window.invalidate_session(invalid)
        assert window.is_sealed(proof)


@pytest.mark.parametrize("next_clean", ["seal", "legacy"])
def test_local_event_and_reclean_do_not_resurrect_old_proof_aba(next_clean):
    window = opened()
    _, old = sealed(window)
    _, other = sealed(window, "ses_other")
    window.append(event(), session_id="ses_one")
    assert not window.is_sealed(old) and window.is_sealed(other)
    ticket = window.begin_session("ses_one")
    if next_clean == "seal":
        new = window.seal_session(ticket)
        assert new is not None and window.is_sealed(new)
    else:
        assert window.mark_session_reconciled(ticket)
        new = None
    assert "ses_one" not in window.dirty_sessions
    assert not window.is_sealed(old)
    assert not window.invalidate_session(old)
    assert not window.mark_session_reconciled(replace(ticket))
    assert window.is_sealed(other)
    if new is not None:
        assert window.is_sealed(new)


def test_begin_revokes_proof_and_stale_owner_cannot_modify_replacement_owner():
    window = opened()
    old_ticket, old_proof = sealed(window)
    new_ticket = window.begin_session("ses_one")
    assert not window.is_sealed(old_proof)
    for old in (old_ticket, old_proof, replace(new_ticket)):
        assert not window.invalidate_session(old)
        assert window.is_current(new_ticket)
    new_proof = window.seal_session(new_ticket)
    for old in (old_ticket, old_proof, new_ticket):
        assert not window.invalidate_session(old)
        assert window.is_sealed(new_proof)


@pytest.mark.parametrize("kind", ["ticket", "proof"])
def test_owned_invalidation_marks_only_that_session_dirty_and_revokes_inventory(kind):
    window = opened()
    _, other = sealed(window, "ses_other")
    token = window.begin_session("ses_one")
    if kind == "proof":
        token = window.seal_session(token)
    inventory = window.begin_inventory()
    epoch = window.epoch
    assert window.invalidate_session(token)
    assert not window.invalidate_session(token)
    assert window.connected and window.epoch == epoch
    assert window.dirty_sessions == ("ses_one",)
    assert not window.is_current(inventory)
    assert window.is_sealed(other)
    assert window.buffered_events == window.buffered_bytes == 0
    new_ticket = window.begin_session("ses_one")
    assert not window.invalidate_session(token) and window.is_current(new_ticket)
    new_proof = window.seal_session(new_ticket)
    assert new_proof is not None
    assert not window.mark_inventory_reconciled(inventory)
    fresh_inventory = window.begin_inventory()
    assert not window.invalidate_session(token)
    assert window.mark_inventory_reconciled(fresh_inventory)
    assert window.is_sealed(new_proof) and window.is_sealed(other)


@pytest.mark.parametrize(
    "kind",
    [
        "close",
        "open",
        "refresh",
        "global",
        "event_overflow",
        "byte_overflow",
        "malformed",
    ],
)
def test_reset_and_overflow_revoke_all_proofs_and_tickets(kind):
    window = opened(max_events=1, max_bytes=200)
    _, proof = sealed(window)
    ticket = window.begin_session("ses_two")
    epoch = window.epoch
    if kind == "close":
        window.close()
    elif kind == "open":
        window.open()
    elif kind == "refresh":
        window.require_runtime_reconcile()
    elif kind == "global":
        window.append(event(), session_id=None)
    elif kind == "event_overflow":
        assert window.append(event(), session_id="ses_other")
        assert not window.append(event(), session_id="ses_other")
    elif kind == "byte_overflow":
        assert not window.append(event("a" * 201), session_id="ses_other")
    else:
        with pytest.raises(OpenCodeProtocolError):
            window.append({"type": "bad"}, session_id="ses_other")
    assert window.epoch > epoch and window.runtime_dirty
    assert not window.is_sealed(proof) and not window.is_current(ticket)
    assert window.clean_proof_count == window.ticket_count == 0
    assert not window.invalidate_session(proof)
    assert not window.invalidate_session(ticket)


def test_dirty_capacity_invalidation_uses_existing_global_rebase_rule():
    window = opened(max_dirty_sessions=1)
    _, proof = sealed(window)
    other = window.begin_session("ses_other")
    epoch = window.epoch
    assert window.invalidate_session(proof)
    assert window.epoch == epoch + 1 and window.runtime_dirty
    assert not window.is_current(other) and not window.is_sealed(proof)
    assert window.dirty_sessions == ("ses_one",)


def test_proof_fifo_and_active_fifo_are_independently_bounded_without_dirty_loop():
    window = opened(max_tickets=2)
    _, first = sealed(window, "ses_first")
    _, second = sealed(window, "ses_second")
    assert window.is_sealed(first)  # Reading does not promote FIFO age.
    _, third = sealed(window, "ses_third")
    assert window.clean_proof_count == 2 and window.dirty_sessions == ()
    assert not window.is_sealed(first)
    assert window.is_sealed(second) and window.is_sealed(third)
    old_active = window.begin_session("ses_a")
    window.begin_session("ses_b")
    current = window.begin_session("ses_c")
    assert window.clean_proof_count == window.ticket_count == 2
    assert not window.is_current(old_active) and window.is_current(current)
    assert window.dirty_sessions == ("ses_a", "ses_b", "ses_c")
    assert window.is_sealed(second) and window.is_sealed(third)
    assert not window.invalidate_session(first)


def test_inventory_clean_retains_current_session_proofs_but_not_active_work():
    window = opened()
    _, proof = sealed(window)
    inventory = window.begin_inventory()
    active = window.begin_session("ses_other")
    assert not window.mark_inventory_reconciled(inventory)
    assert window.mark_session_reconciled(active)
    assert window.mark_inventory_reconciled(inventory)
    assert not window.runtime_dirty and window.is_sealed(proof)
    assert window.clean_proof_count == 1 and window.ticket_count == 0


def test_default_hard_cap_is_64_session_tokens_plus_one_inventory_ticket():
    window = opened()
    proofs = [sealed(window, f"ses_clean_{i}")[1] for i in range(33)]
    tickets = [window.begin_session(f"ses_active_{i}") for i in range(33)]
    inventory = window.begin_inventory()
    assert window.clean_proof_count == window.ticket_count == 32
    assert not window.is_sealed(proofs[0]) and not window.is_current(tickets[0])
    assert all(window.is_sealed(proof) for proof in proofs[1:])
    assert all(window.is_current(ticket) for ticket in tickets[1:])
    assert window.is_current(inventory)
    assert len(window.dirty_sessions) == 33


@pytest.mark.parametrize("seed", [19, 53, 101])
def test_bounded_sequence_model_never_resurrects_old_or_copied_owner_proofs(seed):
    randomizer = random.Random(seed)
    window = opened(max_tickets=4)
    active, proofs = OrderedDict(), OrderedDict()
    dirty, saved_proofs = set(), []
    for _ in range(300):
        session = f"ses_{randomizer.randrange(8)}"
        operation = randomizer.choice(
            ("begin", "seal", "legacy", "event", "invalidate", "global")
        )
        if operation == "begin":
            proofs.pop(session, None)
            active.pop(session, None)
            active[session] = window.begin_session(session)
            dirty.add(session)
            if len(active) > 4:
                active.popitem(last=False)
        elif operation in {"seal", "legacy"} and session in active:
            ticket = active.pop(session)
            dirty.discard(session)
            if operation == "seal":
                proof = window.seal_session(ticket)
                proofs[session] = proof
                saved_proofs.append(proof)
                if len(proofs) > 4:
                    proofs.popitem(last=False)
            else:
                assert window.mark_session_reconciled(ticket)
        elif operation == "event":
            window.append(event(), session_id=session)
            active.pop(session, None)
            proofs.pop(session, None)
            dirty.add(session)
        elif operation == "invalidate" and saved_proofs:
            proof = randomizer.choice(saved_proofs)
            valid = proofs.get(proof.session_id) is proof
            assert window.invalidate_session(proof) is valid
            if valid:
                proofs.pop(proof.session_id)
                dirty.add(proof.session_id)
        elif operation == "global":
            window.require_runtime_reconcile()
            active.clear()
            proofs.clear()
            dirty.clear()
        assert window.ticket_count == len(active) <= 4
        assert window.clean_proof_count == len(proofs) <= 4
        assert not (active.keys() & proofs.keys())
        assert set(window.dirty_sessions) == dirty
        assert all(window.is_current(ticket) for ticket in active.values())
        for proof in saved_proofs:
            assert window.is_sealed(proof) is (proofs.get(proof.session_id) is proof)
            assert not window.is_sealed(replace(proof))


def test_closed_window_cannot_grant_forged_clean_proof():
    window = LiveEventWindow()
    assert not window.is_sealed(SessionCleanProof(0, 1, "ses_one"))
    assert window.clean_proof_count == 0 and not window.connected


def test_release_clean_cache_revokes_only_proof_without_inventing_inventory_work():
    window = opened()
    _, proof = sealed(window)
    _, other = sealed(window, "ses_other")
    inventory = window.begin_inventory()
    original = window.epoch, window._serial, window.runtime_dirty, window.dirty_sessions
    assert window.release_session_proof(proof)
    assert not window.is_sealed(proof) and window.is_sealed(other)
    assert original == (
        window.epoch,
        window._serial,
        window.runtime_dirty,
        window.dirty_sessions,
    )
    assert window.is_current(inventory)
    assert window.mark_inventory_reconciled(inventory)
    assert not window.runtime_dirty


@pytest.mark.parametrize("kind", ["copy", "old", "foreign", "ticket", "none"])
def test_failed_release_cannot_revoke_new_owner_or_inventory(kind):
    window = opened()
    _, old = sealed(window)
    ticket, proof = sealed(window)
    foreign = opened()
    _, foreign_proof = sealed(foreign)
    invalid = {
        "copy": replace(proof),
        "old": old,
        "foreign": foreign_proof,
        "ticket": ticket,
        "none": None,
    }[kind]
    inventory = window.begin_inventory()
    assert not window.release_session_proof(invalid)
    assert window.is_sealed(proof) and window.is_current(inventory)
    assert not window.dirty_sessions
